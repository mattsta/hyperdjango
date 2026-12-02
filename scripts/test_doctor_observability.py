"""
`hyper doctor` now asks whether the deployment can be operated.

# hyper-test: unit

What was wrong
--------------
The doctor had forty-five checks in seven categories and not one of them was
about observability. Every misconfiguration that makes a service unwatchable
passed green: telemetry enabled with no sink, telemetry enabled with nothing
serving the scrape, a span ring sized for one-percent sampling while the ratio
was set to one, no security audit log at all, and the stdlib logging bridge
switched off. A service was deployed, the doctor said it was healthy, and the
first production incident was also the first discovery that nothing had been
collected.

Underneath that sat a second defect: the runner iterated a hand-maintained
list of category names, while the decorator accepted any category string. A
check registered under a category missing from that list registered fine and
then never ran — so a whole file of checks could ship, import cleanly, and
report nothing at all. That is precisely how the new category would have
failed, silently.

What this proves
----------------
* The observability checks actually EXECUTE — the report carries their
  results, not merely a registry entry.
* Telemetry enabled with an empty sink list FAILs, naming the setting.
* A span ring too small for one drain interval WARNs and shows the
  arithmetic, so the reader can see which of the three inputs to change.
* The stdlib-bridge opt-out WARNs.
* A check registered under a category the display-order list does not know
  still runs, which is the regression that would otherwise hide any future
  category the same way.
"""

import os
from unittest.mock import patch

from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.doctor import run_doctor
from hyperdjango.doctor._checks_observability import (
    check_log_autoinit,
    check_metrics_endpoint,
    check_security_log,
    check_span_ring_size,
    check_telemetry_sink,
)
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
    get_all_categories,
    get_checks,
)
from hyperdjango.testkit import check, finish, run_main

UNKNOWN_CATEGORY = "k5_unlisted_category"


@doctor_check(UNKNOWN_CATEGORY, "runs_even_though_unlisted", order=10)
def _unlisted_check(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name="runs_even_though_unlisted",
            category=UNKNOWN_CATEGORY,
            status=CheckStatus.PASS,
            message="registered under a category the order list never knew",
        )
    ]


def _statuses(report, category: str) -> dict[str, CheckStatus]:
    for summary in report.categories:
        if summary.name == category:
            return {r.name: r.status for r in summary.checks}
    return {}


def _check_category_runs() -> None:
    check(
        "the observability category is registered",
        "observability" in get_all_categories(),
        repr(get_all_categories()),
    )
    check(
        "it has checks",
        len(get_checks("observability")) >= 6,
        f"got {len(get_checks('observability'))}",
    )

    report = run_doctor(
        skip_db=True, output_format="json", category_filter="observability"
    )
    results = _statuses(report, "observability")
    check(
        "the observability checks actually ran",
        len(results) >= 6,
        repr(results),
    )
    for name in (
        "telemetry_enabled",
        "telemetry_sink",
        "metrics_endpoint",
        "security_log",
        "span_ring_size",
        "log_autoinit",
    ):
        check(f"{name} produced a result", name in results, repr(sorted(results)))


def _check_unlisted_category_runs() -> None:
    report = run_doctor(
        skip_db=True, output_format="json", category_filter=UNKNOWN_CATEGORY
    )
    results = _statuses(report, UNKNOWN_CATEGORY)
    check(
        "a check under an unlisted category still runs",
        results.get("runs_even_though_unlisted") == CheckStatus.PASS,
        repr(results),
    )


def _check_sink_required() -> None:
    ctx = DoctorContext()
    with patch.dict(
        DEFAULTS, {"TELEMETRY_ENABLED": True, "TELEMETRY_SINKS": []}, clear=False
    ):
        results = check_telemetry_sink(ctx)
    check(
        "telemetry with no sink FAILs",
        results[0].status == CheckStatus.FAIL,
        results[0].message,
    )
    check(
        "the failure names the setting to change",
        "TELEMETRY_SINKS" in results[0].hint,
        results[0].hint,
    )

    with patch.dict(
        DEFAULTS,
        {"TELEMETRY_ENABLED": True, "TELEMETRY_SINKS": ["prometheus"]},
        clear=False,
    ):
        results = check_telemetry_sink(ctx)
    check(
        "telemetry with a sink passes",
        results[0].status == CheckStatus.PASS,
        results[0].message,
    )


def _check_span_ring_arithmetic() -> None:
    ctx = DoctorContext()
    # Sampling everything, draining rarely, into the smallest legal ring.
    with patch.dict(
        DEFAULTS,
        {
            "TELEMETRY_ENABLED": True,
            "TELEMETRY_SAMPLE_RATIO": 1.0,
            "TELEMETRY_DRAIN_INTERVAL_SECONDS": 30.0,
            "TELEMETRY_SPAN_RING_CAPACITY": 256,
            "THREAD_POOL_SIZE": 24,
        },
        clear=False,
    ):
        results = check_span_ring_size(ctx)
    check(
        "an undersized span ring WARNs",
        results[0].status == CheckStatus.WARN,
        results[0].message,
    )
    check(
        "the warning shows the arithmetic",
        "24 threads" in results[0].detail and "30s drain" in results[0].detail,
        results[0].detail,
    )

    with patch.dict(
        DEFAULTS,
        {
            "TELEMETRY_ENABLED": True,
            "TELEMETRY_SAMPLE_RATIO": 0.01,
            "TELEMETRY_DRAIN_INTERVAL_SECONDS": 1.0,
            "TELEMETRY_SPAN_RING_CAPACITY": 16384,
            "THREAD_POOL_SIZE": 24,
        },
        clear=False,
    ):
        results = check_span_ring_size(ctx)
    check(
        "a ring with headroom passes",
        results[0].status == CheckStatus.PASS,
        results[0].message,
    )


def _check_log_autoinit() -> None:
    ctx = DoctorContext()
    with patch.dict(os.environ, {"HYPERDJANGO_LOG_AUTOINIT": "0"}, clear=False):
        results = check_log_autoinit(ctx)
    check(
        "the stdlib-bridge opt-out WARNs",
        results[0].status == CheckStatus.WARN,
        results[0].message,
    )
    check(
        "the warning names the consequence",
        "stdlib" in results[0].detail,
        results[0].detail,
    )

    with patch.dict(os.environ, {"HYPERDJANGO_LOG_AUTOINIT": "1"}, clear=False):
        results = check_log_autoinit(ctx)
    check(
        "the default passes",
        results[0].status == CheckStatus.PASS,
        results[0].message,
    )


def _check_audit_log_verdict() -> None:
    # The scrape from a server that never installed an audit log. DEBUG is
    # forced off through the environment rather than the defaults dict,
    # because an env override wins over a default and the test runner sets
    # one — patching the dict alone would silently measure the DEBUG branch.
    ctx = DoctorContext(metrics_text="hyperdjango_security_log_configured 0\n")
    with patch.dict(os.environ, {"HYPER_DEBUG": "0"}, clear=False):
        clear_settings_cache()
        results = check_security_log(ctx)
    clear_settings_cache()
    check(
        "a running process with no audit log FAILs",
        results[0].status == CheckStatus.FAIL,
        f"{results[0].status} — {results[0].message}",
    )
    check(
        "the failure names the call that fixes it",
        "set_security_log" in results[0].hint,
        results[0].hint,
    )

    ctx = DoctorContext(metrics_text="hyperdjango_security_log_configured 1\n")
    results = check_security_log(ctx)
    check(
        "a configured audit log passes",
        results[0].status == CheckStatus.PASS,
        results[0].message,
    )

    # No server to ask: a verdict must not be invented.
    results = check_security_log(DoctorContext())
    check(
        "with no scrape the audit-log check SKIPs rather than guessing",
        results[0].status == CheckStatus.SKIP,
        results[0].message,
    )


def _check_metrics_probe_skips_offline() -> None:
    ctx = DoctorContext()
    # Port 0 means "no server to probe"; the check must not invent a verdict.
    with patch.dict(DEFAULTS, {"TELEMETRY_ENABLED": True, "PORT": 0}, clear=False):
        results = check_metrics_endpoint(ctx)
    check(
        "an offline doctor run SKIPs the scrape check",
        results[0].status == CheckStatus.SKIP,
        results[0].message,
    )
    check(
        "the skip says how to get an answer",
        "hyper start" in results[0].hint,
        results[0].hint,
    )


def main() -> bool:
    _check_category_runs()
    _check_unlisted_category_runs()
    _check_sink_required()
    _check_span_ring_arithmetic()
    _check_log_autoinit()
    _check_audit_log_verdict()
    _check_metrics_probe_skips_offline()
    return finish()


if __name__ == "__main__":
    run_main(main)
