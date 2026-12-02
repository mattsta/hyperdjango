"""The job engine's alerting rules name only series that exist, as declared.

``services/pyjobby/alerts/jobs.rules.yml`` is the rule file an operator loads
into the Prometheus that scrapes the engine's series, beside HyperPager's.
The checks are the shared rule-file gate (``scripts/_alert_rules.py``): the
file is rule-group YAML, every alert names a section of
``services/pyjobby/docs/OPERATIONS.md`` as its runbook, and every series and
label it names is one the engine registers (an in-process counter with its
declared labels, or a scrape-time family of ``hyperdjango/jobs/metrics.py``).
It also holds that the file covers the engine's failure counters an operator
must hear about, and that OPERATIONS.md's table lists every alert.

Peak RSS: under 80 MB.

Run: uv run hyper-test jobs_alert_rules
"""

# hyper-test: unit

from __future__ import annotations

import yaml
from _alert_rules import ROOT, check_rule_file

from hyperdjango.testkit import check, finish, run_main

RULES = ROOT / "services" / "pyjobby" / "alerts" / "jobs.rules.yml"
OPERATIONS = ROOT / "services" / "pyjobby" / "docs" / "OPERATIONS.md"
SOURCES = (ROOT / "hyperdjango",)

#: The failure series a deployment must be alerted on.
COVERED = (
    "hyperdjango_jobs_circuits_open",
    "hyperdjango_jobs_housekeeping_pass_failures_total",
    "hyperdjango_jobs_monitor_sweep_failures_total",
    "hyperdjango_jobs_schedules_disabled_total",
    "hyperdjango_jobs_schedule_firing_failures_total",
    "hyperdjango_jobs_fleet_worker_deaths_total",
    "hyperdjango_jobs_hook_errors_total",
    "hyperdjango_jobs_owner_admission_timeouts_total",
    'hyperdjango_jobs_claimed_total{how="reclaimed"}',
    "hyperdjango_jobs_sla_missed_total",
    "hyperdjango_jobs_dag_runs_timed_out_total",
    "hyperdjango_jobs_attempt_log_write_failures_total",
    "hyperdjango_jobs_asset_freshness_missed_total",
    'hyperdjango_jobs_asset_checks_total{outcome="blocked"}',
)


def main() -> bool:
    check_rule_file(RULES, OPERATIONS, SOURCES)
    text = RULES.read_text(encoding="utf-8")
    check(
        "the rules cover every failure series an operator must hear about",
        all(series in text for series in COVERED),
        str([s for s in COVERED if s not in text]),
    )
    alerts = [
        rule["alert"]
        for group in yaml.safe_load(text)["groups"]
        for rule in group["rules"]
    ]
    page = OPERATIONS.read_text(encoding="utf-8")
    check(
        "OPERATIONS.md's alerting table lists every alert",
        all(f"`{alert}`" in page for alert in alerts),
        str([a for a in alerts if f"`{a}`" not in page]),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
