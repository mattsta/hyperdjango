"""Render the job engine's code-owned lists into its documentation.

The job engine's pages in ``services/pyjobby/docs/`` name things the code
owns: the tables ``hyper setup`` creates for the engine
(``hyperdjango.jobs.schema.TABLES``), the checks of the platform doctor's
``jobs`` category (the ``@doctor_check`` registry ``hyper doctor --list``
reads) and the help ``hyper jobs doctor --help`` prints. A hand copy of each
drifted the first release after it was written, so each one is a marked
region of its page rendered from the code here, and
``tests/test_jobs_doc_references_are_generated.py`` fails when a page and the
code disagree.

What the code cannot know is which section of the troubleshooting guide takes
a check from WARN to a fix: :data:`TROUBLESHOOTING_SECTIONS` is that routing,
and rendering refuses a registered check it does not route and a route for a
check that is not registered.

Usage:
    uv run python scripts/gen_jobs_doc_references.py            # print the regions
    uv run python scripts/gen_jobs_doc_references.py --write    # rewrite the docs
    uv run python scripts/gen_jobs_doc_references.py --check    # exit 1 if stale
"""

from __future__ import annotations

import re

from _generated_block import REPO_ROOT, GeneratedBlock, run_generator

import hyperdjango.jobs.commands  # noqa: F401 — registers the `hyper jobs` commands
from hyperdjango.commands import format_help, get_command
from hyperdjango.doctor import CheckDescription, list_checks
from hyperdjango.jobs.schema import TABLES

JOBS_DOCS = REPO_ROOT / "services" / "pyjobby" / "docs"
REGENERATE = "uv run python scripts/gen_jobs_doc_references.py --write"

#: The doctor category the job engine's checks are registered under.
JOBS_CATEGORY = "jobs"

# reStructuredText inline literals (``x``) as Markdown code spans (`x`).
_RST_LITERAL = re.compile(r"``([^`]+?)``")


#: Each jobs check and the place in the docs that takes its WARN or FAIL to a
#: fix (a link relative to TROUBLESHOOTING.md, with its label).
TROUBLESHOOTING_SECTIONS: dict[str, tuple[str, str]] = {
    "database": (
        "Config and connection",
        "#the-database-is-unreachable-or-the-config-is-wrong",
    ),
    "config": (
        "Config and connection",
        "#the-database-is-unreachable-or-the-config-is-wrong",
    ),
    "schema": ("Schema is missing or stale", "#the-schema-is-missing-or-stale"),
    "triggers": ("Schema is missing or stale", "#the-schema-is-missing-or-stale"),
    "notify_queue": ("NOTIFY queue saturation", "#notify-queue-saturation"),
    "workers": ("Nothing is being claimed", "#nothing-is-being-claimed"),
    "job_threads": (
        "A worker is alive and doing nothing",
        "#a-worker-is-alive-heartbeating-and-doing-nothing",
    ),
    "queues": ("The backlog is growing", "#the-backlog-is-growing"),
    "lane_limits": (
        "One lane is backed up",
        "#one-lane-is-backed-up-and-the-rest-of-the-queue-is-fine",
    ),
    "backfill": ("A schedule is not firing", "#a-schedule-is-not-firing"),
    "unclaimable": (
        "Jobs sit queued forever",
        "#jobs-sit-queued-forever-and-nothing-is-wrong-with-the-workers",
    ),
    "blocked_waiters": (
        "Jobs are landing in the dead letters",
        "#jobs-are-landing-in-the-dead-letters",
    ),
    "dag_runs": ("DAGS.md § The run's gate", "DAGS.md#the-runs-gate-and-its-outcome"),
    "parked_waits": (
        "DXE.md § Parked waits",
        "DXE.md#parked-waits-waiting-that-holds-no-worker",
    ),
    "sla_misses": (
        "DAGS.md § Run policies",
        "DAGS.md#run-policies-callbacks-slas-run-timeout",
    ),
    "run_deadlines": (
        "DAGS.md § Run policies",
        "DAGS.md#run-policies-callbacks-slas-run-timeout",
    ),
    "asset_freshness": ("ASSETS.md § Freshness", "ASSETS.md#freshness"),
    "asset_checks": ("ASSETS.md § Checks", "ASSETS.md#checks"),
    "asset_automation": (
        "ASSETS.md § Automation",
        "ASSETS.md#automation-assets-and-dags-scheduled-on-data",
    ),
    "mailbox": ("STATECHARTS.md § Waiting", "STATECHARTS.md#waiting"),
    "dead_letters": (
        "Jobs are landing in the dead letters",
        "#jobs-are-landing-in-the-dead-letters",
    ),
    "schedules": ("A schedule is not firing", "#a-schedule-is-not-firing"),
    "circuits": (
        "OPERATIONS.md § A circuit is open",
        "OPERATIONS.md#runbook-a-circuit-is-open",
    ),
    "housekeeping": ("A schedule is not firing", "#a-schedule-is-not-firing"),
}


def render_tables() -> str:
    """Every table the job engine's models declare, in creation order."""
    return "\n".join(f"- `{table}`" for table in TABLES)


def jobs_checks() -> tuple[CheckDescription, ...]:
    """The registered checks of the ``jobs`` category, in run order."""
    listing = list_checks(JOBS_CATEGORY)
    if listing.failures:
        raise SystemExit(
            "check modules failed to load, so the list would be incomplete: "
            + "; ".join(f"{f.name}: {f.message}" for f in listing.failures)
        )
    return tuple(listing.checks)


def _cell(text: str) -> str:
    """A docstring paragraph as one Markdown table cell."""
    return " ".join(_RST_LITERAL.sub(r"`\1`", text).split()).replace("|", "\\|")


def render_doctor_checks() -> str:
    """The troubleshooting guide's check table: each registered jobs check,
    its own summary, and the section that takes it to a fix."""
    checks = jobs_checks()
    names = [check.name for check in checks]
    unrouted = [name for name in names if name not in TROUBLESHOOTING_SECTIONS]
    stale = sorted(set(TROUBLESHOOTING_SECTIONS) - set(names))
    if unrouted or stale:
        raise SystemExit(
            "TROUBLESHOOTING_SECTIONS does not match the registered jobs checks: "
            f"no section for {unrouted or 'none'}; routes a check that is not "
            f"registered: {stale or 'none'}"
        )
    lines = ["| Check | What it asks | Go to |", "| ----- | ------------ | ----- |"]
    for check in checks:
        label, target = TROUBLESHOOTING_SECTIONS[check.name]
        lines.append(
            f"| `{check.name}` | {_cell(check.summary)} | [{label}]({target}) |"
        )
    return "\n".join(lines)


def render_doctor_help() -> str:
    """``hyper jobs doctor --help``, as the command prints it."""
    cmd = get_command(f"{JOBS_CATEGORY} doctor")
    if cmd is None:
        raise SystemExit("`hyper jobs doctor` is not registered")
    return "\n".join(
        ["```console", "$ hyper jobs doctor --help", format_help(cmd), "```"]
    )


BLOCKS: tuple[GeneratedBlock, ...] = (
    GeneratedBlock(
        path=JOBS_DOCS / "deployment-guide.md",
        name="jobs schema tables",
        render=render_tables,
        regenerate=REGENERATE,
    ),
    GeneratedBlock(
        path=JOBS_DOCS / "TROUBLESHOOTING.md",
        name="jobs doctor checks",
        render=render_doctor_checks,
        regenerate=REGENERATE,
    ),
    GeneratedBlock(
        path=JOBS_DOCS / "ADMIN_TOOLS.md",
        name="jobs doctor help",
        render=render_doctor_help,
        regenerate=REGENERATE,
    ),
)


if __name__ == "__main__":
    raise SystemExit(run_generator(BLOCKS, __doc__ or ""))
