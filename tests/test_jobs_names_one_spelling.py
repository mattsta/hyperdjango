"""Gate: one name for each job-engine concept, on every surface.

The engine's knobs were spelled by whoever added a surface: the priority
ceiling was ``priority_ceiling`` for the deployment, ``max_priority`` for a
worker (and the same word a filter bound in ``search_jobs``), ``max_ceiling``
in the explain rows; "how many at once" was ``max_concurrency`` on a queue,
``max_concurrent`` on a schedule (where, on a DAG schedule, it counted exactly
what a DAG's ``max_active_runs`` counts) and ``max_active_runs`` /
``max_active_jobs`` on a DAG; a CLI flag renamed the parameter it feeds (``--logical-date`` for
``logical_at``, ``--circuit-threshold`` for ``circuit_failure_threshold``).
Each concept now has the name the platform uses most, in code, columns,
settings, flags, templates and docs; this gate refuses the retired
spellings coming back.

Scanned: ``hyperdjango/``, ``services/pyjobby/``, ``docs/``, ``scripts/``,
``tests/`` (this file excepted) -- text, so a flag in a doc or a key in a
template counts as much as an identifier.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

import hyperdjango.deadletter_commands  # noqa: E402, F401  (registers the groups)
import hyperdjango.jobs.cli  # noqa: E402, F401
from hyperdjango.commands import list_commands  # noqa: E402

#: Retired spelling -> the one name, and the finding that unified it.
RETIRED: dict[str, str] = {
    # B19: the priority ceiling.
    "max_priority": "priority_ceiling",
    "max-priority": "priority-ceiling",
    "MAX_PRIORITY": "PRIORITY_CEILING",
    "max_ceiling": "live_priority_ceiling",
    "max_live_ceiling": "live_priority_ceiling",
    "min_priority": "priority_min (a search filter bound)",
    # B18: how many at once, named by what is counted.
    "max_concurrency": "max_active_jobs (a queue's claimed+running jobs)",
    "max-concurrency": "max-active-jobs",
    "max_concurrent": "max_active_runs (a schedule's live runs)",
    "max-concurrent": "max-active-runs",
    "MAX_CONCURRENT": "MAX_ACTIVE_RUNS",
    # B24/B25: a flag spells the parameter it feeds.
    "logical_date": "logical_at",
    "logical-date": "logical-at",
    "circuit_threshold": "circuit_failure_threshold",
    "circuit-threshold": "circuit-failure-threshold",
    "circuit_window_seconds": "circuit_failure_window_seconds",
    "circuit-window-seconds": "circuit-failure-window-seconds",
}

#: Files that may carry a retired spelling with another meaning: path ->
#: the spellings, and why.
ELSEWHERE: dict[str, frozenset[str]] = {
    # A promotion's priority range in the marketplace: not the job engine.
    "services/marketplace/promotions.py": frozenset({"MAX_PRIORITY"}),
    # A test's own overlap counter for a REST fetch, not the job engine.
    "scripts/test_rest_ws19.py": frozenset({"max_concurrent"}),
    # Prose about one pinned database handle's overlap, not the job engine.
    "scripts/test_db_tx_race_r13.py": frozenset({"max-concurrency"}),
}

SCANNED = ("hyperdjango", "services/pyjobby", "docs", "scripts", "tests")
SUFFIXES = frozenset({".py", ".md", ".html", ".toml", ".plpgsql", ".sql", ".js"})
SELF = Path(__file__).resolve()


def _files() -> list[Path]:
    found: list[Path] = []
    for tree in SCANNED:
        for path in shipped(ROOT / tree, "*"):
            if path.suffix in SUFFIXES and path.resolve() != SELF:
                found.append(path)
    return found


def test_no_retired_spelling() -> None:
    # A substring, not a word: a compound keeps the old name alive as surely
    # as the bare one (`queue_at_max_concurrency`, `Q(max_concurrency__gt=0)`,
    # jorb_claim's `p_max_priority`).
    patterns = {old: re.compile(re.escape(old)) for old in RETIRED}
    offenders: list[str] = []
    for path in _files():
        text = read_source(path)
        if text is None:
            continue
        rel = path.relative_to(ROOT).as_posix()
        allowed = ELSEWHERE.get(rel, frozenset())
        for old, pattern in patterns.items():
            if old in allowed:
                continue
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{rel}:{line} {old} -> {RETIRED[old]}")
    assert not offenders, "retired job-engine spellings:\n" + "\n".join(offenders)


def test_a_dead_letter_option_means_one_thing_in_every_group() -> None:
    """``hyper <subsystem> dead-letters <verb>`` is one verb shape over six
    subsystems, so an option spelled the same names the same thing in each:
    ``--queue`` was a FILTER on ``hyper jobs`` ("only those on this queue")
    and the DESTINATION of the re-send on messaging/outcalls/webhooks. The
    destination is ``--send-queue``. One help text per option per verb; a
    filter on the group's own subject (``--kind``: "Only calls of this kind" /
    "Only deadlines of this kind") is the one difference allowed."""
    helps: dict[tuple[str, str], dict[str, str]] = {}
    for cmd in list_commands():
        if " dead-letters " not in cmd.name:
            continue
        verb = cmd.name.rsplit(" ", 1)[1]
        for arg in cmd.args:
            if not arg.positional_only:
                helps.setdefault((verb, arg.option), {})[cmd.name] = arg.help
    drifted = [
        f"{verb} {option}: {by}"
        for (verb, option), by in sorted(helps.items())
        if len(set(by.values())) > 1
        and not all(text.startswith("Only ") for text in by.values())
    ]
    assert not drifted, "one meaning per dead-letter option:\n" + "\n".join(drifted)
    for (verb, option), by in helps.items():
        if option == "--queue":
            assert all(text.startswith("Only ") for text in by.values()), (
                f"--queue filters; the re-send's destination is --send-queue: {by}"
            )
