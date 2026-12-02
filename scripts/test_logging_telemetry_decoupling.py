"""
The logging package can signal telemetry without importing it.

# hyper-test: unit

What was wrong
--------------
`hyperdjango.telemetry` imports `hyperdjango.logging` during its own
bootstrap — `telemetry/setup.py` logs through the platform logger, and
`telemetry/__init__` imports `setup`. So an import in the other direction
closes a cycle: importing `hyperdjango.logging` first would re-enter a
half-initialised telemetry package and fail at import time.

That one-way dependency made an entire class of signal unreachable. Anything
the logging package knows and the observability layer needs could not be
published, because publishing means touching a metric. The concrete casualty
was the `observability/request_log` doctor check: whether a process installed
`AccessLogMiddleware` is a fact only the logging package holds, the doctor's
own process never builds the application's middleware stack, and the check had
to ship NOT DONE alongside the five that could read theirs from the scrape.

A deployment with no request logger therefore had no per-request record at
all — only aggregate rates — and nothing anywhere said so. That is the state
every bundled service ships in.

What this proves
----------------
* Importing `hyperdjango.logging` on its own does not drag in
  `hyperdjango.telemetry`: the dependency still runs one way, which is the
  property the hook exists to preserve.
* An observer registered before the middleware is built learns of it when it
  is built; an observer registered after learns of it immediately. Neither
  order loses the signal, which is the reason a hook rather than a one-shot
  read at bootstrap.
* Registration is idempotent on identity, so a repeated
  `configure_from_settings` does not fan one event out twice.
* Constructing `AccessLogMiddleware` moves the gauge telemetry publishes, and
  the gauge reaches the Prometheus exposition.
* The `observability/request_log` doctor check reads that series: PASS when
  the process logs its requests, WARN when it does not (naming the one-line
  fix), and SKIP rather than a guess when there is no scrape to read or the
  scrape predates the series.

Reverting the observer registry (or the `mark_request_log_installed` call in
the middleware constructor) leaves the gauge at zero: the presence checks and
the doctor PASS check fail, and the middleware's arrival is never observed.
"""

import subprocess
import sys
from pathlib import Path

from hyperdjango.doctor._checks_observability import (
    _REQUEST_LOG_SERIES,
    check_request_log,
)
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.logging import _core as _log_core
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.telemetry.setup import _observe_request_log
from hyperdjango.testkit import check, finish, run_main

_IMPORT_PROBE = Path(__file__).with_name("_logging_import_probe.py")


def _series_value(name: str) -> float | None:
    text = collect_prometheus_text().decode("utf-8")
    prefix = name + " "
    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return None


def test_logging_does_not_import_telemetry() -> None:
    """A fresh interpreter importing logging must not pull telemetry in."""
    result = subprocess.run(
        [sys.executable, str(_IMPORT_PROBE)],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "the import probe ran",
        result.returncode == 0,
        f"exit {result.returncode}: {result.stderr[-500:]}",
    )
    loaded = result.stdout.strip()
    check(
        "importing hyperdjango.logging does not import hyperdjango.telemetry",
        loaded == "absent",
        f"sys.modules said: {loaded!r}",
    )


def test_observer_sees_both_orders() -> None:
    seen: list[bool] = []

    def observer(installed: bool) -> None:
        seen.append(installed)

    # Registering first: the observer is told the current state immediately,
    # then told again when a middleware is built.
    _log_core._request_log_presence.installed = False
    _log_core._request_log_observers.clear()
    _log_core.register_request_log_observer(observer)
    check(
        "an observer is told the current state on registration",
        seen == [False],
        f"got {seen}",
    )
    AccessLogMiddleware()
    check(
        "an observer registered first hears the middleware arrive",
        seen == [False, True],
        f"got {seen}",
    )

    # Registering second: the observer is told immediately, with the state
    # that was already true.
    late: list[bool] = []
    _log_core.register_request_log_observer(late.append)
    check(
        "an observer registered after the middleware still learns of it",
        late == [True],
        f"got {late}",
    )

    # Idempotent on identity.
    before = len(_log_core._request_log_observers)
    _log_core.register_request_log_observer(observer)
    check(
        "registering the same observer twice holds it once",
        len(_log_core._request_log_observers) == before,
        f"{before} -> {len(_log_core._request_log_observers)}",
    )


def test_gauge_tracks_the_middleware() -> None:
    _log_core._request_log_presence.installed = False
    _log_core._request_log_observers.clear()
    enable()
    try:
        _log_core.register_request_log_observer(_observe_request_log)
        check(
            "with no request logger the gauge reads zero",
            _series_value(_REQUEST_LOG_SERIES) == 0.0,
            f"got {_series_value(_REQUEST_LOG_SERIES)}",
        )
        AccessLogMiddleware()
        check(
            "building the middleware moves the gauge to one",
            _series_value(_REQUEST_LOG_SERIES) == 1.0,
            f"got {_series_value(_REQUEST_LOG_SERIES)}",
        )
    finally:
        disable()


def test_doctor_check_reads_the_series() -> None:
    ctx = DoctorContext()
    check(
        "no scrape means SKIP, not a guess",
        check_request_log(ctx)[0].status is CheckStatus.SKIP,
    )

    ctx.metrics_text = 'hyperdjango_http_requests_total{method="GET"} 3\n'
    check(
        "a scrape without the series means SKIP",
        check_request_log(ctx)[0].status is CheckStatus.SKIP,
    )

    ctx.metrics_text = f"{_REQUEST_LOG_SERIES} 0\n"
    result = check_request_log(ctx)[0]
    check(
        "a process with no request logger WARNs",
        result.status is CheckStatus.WARN,
        f"got {result.status}",
    )
    check(
        "the warning names the fix",
        "AccessLogMiddleware" in (result.hint or ""),
        f"got {result.hint!r}",
    )

    ctx.metrics_text = f"{_REQUEST_LOG_SERIES} 1\n"
    check(
        "a process that logs its requests PASSes",
        check_request_log(ctx)[0].status is CheckStatus.PASS,
    )


def main() -> bool:
    test_logging_does_not_import_telemetry()
    test_observer_sees_both_orders()
    test_gauge_tracks_the_middleware()
    test_doctor_check_reads_the_series()
    return finish()


if __name__ == "__main__":
    run_main(main)
