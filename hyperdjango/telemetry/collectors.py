"""Scrape-time collectors: metrics whose value is a query.

Most metrics are kept in the process as they happen (``Counter``, ``Gauge``,
``Histogram``), and samplers refresh the rest once per drain tick. Neither
fits a value that is a QUERY over durable state — the jobs in each state, the
rows past a deadline, a table's size. A sampler would run that query every
second whether anyone scrapes or not, and a hand-written ``/metrics`` handler
is a second exposition the platform's sink knows nothing about.

A collector is that query, registered once and evaluated when the Prometheus
sink is scraped::

    async def job_states() -> tuple[MetricFamily, ...]:
        rows = await db.query("SELECT queue, state, count(*) AS n FROM jobs GROUP BY 1, 2")
        return (
            MetricFamily(
                name="myapp_jobs_by_state",
                help="Jobs per queue and state.",
                type="gauge",
                samples=tuple(
                    Sample((("queue", r["queue"]), ("state", r["state"])), r["n"])
                    for r in rows
                ),
            ),
        )

    register_collector(Collector("job_states", job_states, timeout=5, ttl=10))

What a scrape gets, and what protects the database from it:

- each collector's families are rendered after the registry's own series,
  with their HELP and TYPE lines;
- a collector is evaluated at most once per ``ttl`` seconds, and concurrent
  scrapes that find it stale share ONE evaluation (single flight, across the
  native server's per-thread event loops), so a scrape storm is one query;
- a collector that raises or outlasts ``timeout`` contributes no series (a
  stale value served as current would mislead) and is counted in
  ``hyperdjango_telemetry_collector_errors_total{collector, reason}``; the
  scrape itself still succeeds, and the other collectors still answer.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import math
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.telemetry import metrics as _tel_metrics

#: A Prometheus metric or label name.
_METRIC_NAME = immortal(re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*\Z"))
_LABEL_NAME = immortal(re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z"))

_collector_errors_total = _tel_metrics.CounterVec(
    "hyperdjango_telemetry_collector_errors_total",
    "Scrape-time collectors that did not answer: reason=error (it raised) or "
    "timeout (it outlasted its bound). Its series are absent from that scrape "
    "rather than served stale.",
    label_names=("collector", "reason"),
)


@dataclass(frozen=True, slots=True)
class Sample:
    """One series of a family: its label pairs, in order, and its value."""

    labels: tuple[tuple[str, str], ...]
    value: float

    def __post_init__(self) -> None:
        for name, _value in self.labels:
            if not _LABEL_NAME.match(name):
                raise ValueError(f"label name {name!r} is not a Prometheus label name")


@dataclass(frozen=True, slots=True)
class MetricFamily:
    """A metric a collector reports: name, help, type and its samples."""

    name: str
    help: str
    type: Literal["gauge", "counter"]
    samples: tuple[Sample, ...]

    def __post_init__(self) -> None:
        if not _METRIC_NAME.match(self.name):
            raise ValueError(
                f"metric name {self.name!r} is not a Prometheus metric name"
            )
        if self.type not in ("gauge", "counter"):
            raise ValueError(f"metric {self.name}: type {self.type!r}")


@dataclass(frozen=True, slots=True)
class Collector:
    """A query evaluated when the Prometheus sink is scraped."""

    name: str
    fn: Callable[[], Awaitable[tuple[MetricFamily, ...]]]
    timeout_seconds: float = 5.0
    ttl_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not _LABEL_NAME.match(self.name):
            raise ValueError(f"collector name {self.name!r} is not an identifier")
        if not (math.isfinite(self.timeout_seconds) and self.timeout_seconds > 0):
            raise ValueError(f"collector {self.name}: timeout must be > 0")
        if not (math.isfinite(self.ttl_seconds) and self.ttl_seconds >= 0):
            raise ValueError(f"collector {self.name}: ttl must be >= 0")


@dataclass(slots=True)
class _CollectorState:
    """A collector's last answer and the evaluation in flight, if any."""

    text: bytes = b""
    at: float = -math.inf
    inflight: concurrent.futures.Future[bytes] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_collectors: Registry[str, Collector] = Registry(
    subject="telemetry collector", call="register_collector"
)
_states: dict[str, _CollectorState] = {}
_states_lock = threading.Lock()


def register_collector(collector: Collector, *, replace: bool = False) -> Collector:
    """Register ``collector``; a second one of the same name is refused
    unless ``replace``."""
    _collectors.register(collector.name, collector, replace=replace)
    with _states_lock:
        _states[collector.name] = _CollectorState()
    return collector


def unregister_collector(name: str) -> bool:
    with _states_lock:
        _states.pop(name, None)
    return _collectors.unregister(name)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _render_value(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value)) if not float(value).is_integer() else str(int(value))


def render_families(families: tuple[MetricFamily, ...]) -> bytes:
    """Prometheus text exposition (0.0.4) of ``families``."""
    lines: list[str] = []
    for family in families:
        lines.append(f"# HELP {family.name} {_escape_help(family.help)}")
        lines.append(f"# TYPE {family.name} {family.type}")
        for sample in family.samples:
            labels = ",".join(f'{k}="{_escape_label(v)}"' for k, v in sample.labels)
            series = f"{family.name}{{{labels}}}" if labels else family.name
            lines.append(f"{series} {_render_value(sample.value)}")
    return ("\n".join(lines) + "\n").encode() if lines else b""


async def _evaluate(collector: Collector) -> bytes:
    families = await asyncio.wait_for(collector.fn(), timeout=collector.timeout_seconds)
    return render_families(tuple(families))


async def _collect_one(collector: Collector, state: _CollectorState) -> bytes:
    """``collector``'s text: the cached answer within its ttl, else one
    evaluation shared by every caller that finds it stale."""
    with state.lock:
        if time.monotonic() - state.at < collector.ttl_seconds:
            return state.text
        owner = state.inflight is None
        if owner:
            state.inflight = concurrent.futures.Future()
        shared = state.inflight
    if not owner:
        return await asyncio.wrap_future(shared)
    text = b""
    try:
        text = await _evaluate(collector)
    except TimeoutError:
        _collector_errors_total.inc_tuple((collector.name, "timeout"))
    # blind-except: a collector is application code; whatever it raises must cost only its own series, never the scrape every other collector and the registry answer in
    except Exception:
        _collector_errors_total.inc_tuple((collector.name, "error"))
    finally:
        # Resolved however the owner ends -- a cancelled scrape included --
        # so no caller sharing this evaluation waits on it forever.
        with state.lock:
            if text:
                state.text = text
                state.at = time.monotonic()
            else:
                # A failure is not cached: the next scrape asks again.
                state.text = b""
                state.at = -math.inf
            state.inflight = None
        shared.set_result(text)
    return text


async def collect_text() -> bytes:
    """Every registered collector's exposition text, in registration order.
    The collectors are evaluated concurrently: a slow one delays the scrape
    by its own bound, never by the sum of everyone's."""
    pending: list[Awaitable[bytes]] = []
    for name in _collectors.names():
        collector = _collectors.get(name)
        with _states_lock:
            state = _states.get(name)
        if collector is not None and state is not None:
            pending.append(_collect_one(collector, state))
    return b"".join(await asyncio.gather(*pending))


__all__ = [
    "Collector",
    "MetricFamily",
    "Sample",
    "collect_text",
    "register_collector",
    "render_families",
    "unregister_collector",
]
