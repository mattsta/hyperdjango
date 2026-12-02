"""Scrape-time collectors: a query evaluated when ``/metrics`` is scraped.

``hyperdjango.telemetry.collectors`` lets a value that is a query over durable
state (jobs per state, a table's size) be a metric without a sampler polling
it every second or a second, hand-written exposition. What this file holds:

- families render as Prometheus text (HELP and TYPE lines, escaped label
  values and help, integer / float / NaN / ±Inf values), and the Prometheus
  sink's handler serves them after the registry's own series;
- a name that is not a Prometheus name, an unknown type, a bad timeout or
  ttl, and a second collector of one name are refused;
- within its ttl a collector is evaluated once however often it is scraped;
- concurrent scrapes that find it stale share ONE evaluation, from one event
  loop and from several threads each running its own;
- a collector that raises or outlasts its timeout contributes no series and
  is counted (``hyperdjango_telemetry_collector_errors_total{collector,
  reason}``), the scrape still answers, the other collectors still report,
  and the failure is not cached;
- a scrape cancelled while it owns an evaluation still releases the callers
  sharing it.

Peak RSS: under 100 MB.

Run: uv run hyper-test telemetry_collectors
"""

# hyper-test: unit

from __future__ import annotations

import asyncio
import threading

from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.collectors import (
    Collector,
    MetricFamily,
    Sample,
    collect_text,
    register_collector,
    render_families,
    unregister_collector,
)
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
from hyperdjango.testkit import check, event_wait_ceiling, finish, run_main


def _family(name: str, value: float = 1.0, labels=()) -> MetricFamily:
    return MetricFamily(
        name, f"help for {name}", "gauge", (Sample(tuple(labels), value),)
    )


def _series(text: str, name: str, labels: str = "") -> float | None:
    head = f"{name}{{{labels}}}" if labels else name
    for line in text.splitlines():
        if line.startswith(head + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def check_render() -> None:
    text = render_families(
        (
            MetricFamily(
                "app_jobs",
                "Jobs\nper state",
                "gauge",
                (
                    Sample((("state", 'que"ued'), ("q", "a\\b")), 3),
                    Sample((("state", "running"),), 2.5),
                ),
            ),
            MetricFamily("app_ratio", "r", "gauge", (Sample((), float("nan")),)),
            MetricFamily("app_top", "t", "counter", (Sample((), float("inf")),)),
        )
    ).decode()
    check(
        "families render as Prometheus text, escaped",
        "# HELP app_jobs Jobs\\nper state\n# TYPE app_jobs gauge\n" in text
        and 'app_jobs{state="que\\"ued",q="a\\\\b"} 3\n' in text
        and 'app_jobs{state="running"} 2.5\n' in text
        and "app_ratio NaN\n" in text
        and "# TYPE app_top counter\napp_top +Inf\n" in text,
        text,
    )
    for what, build in (
        ("a bad metric name", lambda: _family("bad name")),
        ("a bad label name", lambda: _family("ok", labels=(("bad-label", "x"),))),
        ("an unknown type", lambda: MetricFamily("ok", "h", "summary", ())),
        ("a zero timeout", lambda: Collector("c", _ok_fn, timeout_seconds=0)),
        ("a negative ttl", lambda: Collector("c", _ok_fn, ttl_seconds=-1)),
    ):
        try:
            build()
            refused = False
        except ValueError:
            refused = True
        check(f"refused: {what}", refused, "accepted")


async def _ok_fn() -> tuple[MetricFamily, ...]:
    return (_family("app_ok"),)


async def check_ttl_and_sink() -> None:
    calls = 0

    async def counted() -> tuple[MetricFamily, ...]:
        nonlocal calls
        calls += 1
        return (_family("app_counted", calls),)

    register_collector(Collector("counted", counted, ttl_seconds=3600))
    try:
        try:
            register_collector(Collector("counted", counted))
            duplicate_refused = False
        except ValueError:
            duplicate_refused = True
        check(
            "a second collector of one name is refused", duplicate_refused, "accepted"
        )
        first = await collect_text()
        second = await collect_text()
        check(
            "within its ttl a collector is evaluated once",
            calls == 1
            and first == second
            and _series(first.decode(), "app_counted") == 1,
            f"calls={calls}",
        )
        response = await PrometheusSink().handler(None)
        check(
            "the Prometheus sink serves collector series after the registry's",
            b"app_counted 1" in response.body,
            response.body[-200:].decode(errors="replace"),
        )
    finally:
        unregister_collector("counted")


async def check_single_flight() -> None:
    calls = 0
    release = threading.Event()

    async def slow() -> tuple[MetricFamily, ...]:
        nonlocal calls
        calls += 1
        while not release.is_set():
            await asyncio.sleep(0.01)
        return (_family("app_slow"),)

    # A long ttl: a scrape that arrives after the shared evaluation finished
    # is served its answer from the cache, so exactly one evaluation is the
    # outcome however the threads interleave.
    register_collector(Collector("slow", slow, timeout_seconds=30, ttl_seconds=3600))
    try:
        scrapes = [asyncio.ensure_future(collect_text()) for _ in range(8)]
        results: list[bytes] = []

        def other_loop() -> None:
            results.append(asyncio.run(collect_text()))

        threads = [threading.Thread(target=other_loop) for _ in range(3)]
        for t in threads:
            t.start()
        release.set()
        local = await asyncio.gather(*scrapes)
        for t in threads:
            t.join()
        check(
            "concurrent scrapes, from one loop and from other threads, share one evaluation",
            calls == 1 and all(b"app_slow 1" in r for r in (*local, *results)),
            f"calls={calls}",
        )
    finally:
        unregister_collector("slow")


async def check_failures() -> None:
    enable()
    try:
        boom_calls = 0

        async def boom() -> tuple[MetricFamily, ...]:
            nonlocal boom_calls
            boom_calls += 1
            raise RuntimeError("the query failed")

        async def stuck() -> tuple[MetricFamily, ...]:
            await asyncio.sleep(30)
            return (_family("app_stuck"),)

        register_collector(Collector("boom", boom, ttl_seconds=3600))
        register_collector(Collector("stuck", stuck, timeout_seconds=0.05))
        register_collector(Collector("fine", _ok_fn))
        try:
            text = (await collect_text()).decode()
            again = (await collect_text()).decode()
            errors = collect_prometheus_text().decode()
            check(
                "a failing or timed-out collector contributes no series; the others answer",
                "app_stuck" not in text and "app_ok 1" in text,
                text,
            )
            check(
                "a failure is not cached: the next scrape asks again",
                boom_calls == 2 and "app_ok 1" in again,
                f"boom_calls={boom_calls}",
            )
            check(
                "both are counted by collector and reason",
                (
                    _series(
                        errors,
                        "hyperdjango_telemetry_collector_errors_total",
                        'collector="boom",reason="error"',
                    )
                    or 0
                )
                >= 2
                and (
                    _series(
                        errors,
                        "hyperdjango_telemetry_collector_errors_total",
                        'collector="stuck",reason="timeout"',
                    )
                    or 0
                )
                >= 1,
                "\n".join(l for l in errors.splitlines() if "collector_errors" in l),
            )
        finally:
            for name in ("boom", "stuck", "fine"):
                unregister_collector(name)
    finally:
        disable()


async def check_cancelled_owner() -> None:
    started = asyncio.Event()

    async def hangs() -> tuple[MetricFamily, ...]:
        started.set()
        await asyncio.sleep(30)
        return (_family("app_hangs"),)

    register_collector(Collector("hangs", hangs, timeout_seconds=30, ttl_seconds=0))
    try:
        # Both tasks are created before this coroutine waits: asyncio runs
        # ready tasks in order, so the owner enters `hangs` (setting
        # `started`), then the waiter runs to its await on the shared
        # evaluation, and only then does this coroutine wake to cancel.
        owner = asyncio.ensure_future(collect_text())
        waiter = asyncio.ensure_future(collect_text())
        await started.wait()
        owner.cancel()
        result = await asyncio.wait_for(waiter, timeout=event_wait_ceiling())
        check(
            "a cancelled owner still releases the scrapes sharing its evaluation",
            result == b"",
            f"{result!r}",
        )
    finally:
        unregister_collector("hangs")


async def main_async() -> bool:
    check_render()
    await check_ttl_and_sink()
    await check_single_flight()
    await check_failures()
    await check_cancelled_owner()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
