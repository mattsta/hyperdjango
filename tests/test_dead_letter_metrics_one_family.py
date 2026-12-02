"""Gate: dead letters are counted in one metric family, and a module's metrics
share one name prefix.

Dead letters were counted seven ways: ``hyperdjango_jobs_attempts_total
{outcome="dead_lettered"}`` beside a ``hyperdjango_jobs_dead_lettered_per_second``
gauge, ``hyperdjango_tasks_dead_lettered_total{func}`` and a
``hyperdjango_tasks_dead_letters`` gauge, ``hyperdjango_webhook_deliveries_total
{result="dead_lettered"}`` and a ``hyperdjango_webhook_dead_letters`` gauge,
``hyperdjango_outcall_dead_total{kind,reason}``, ``hyperdjango_deadlines_total
{outcome}``, ``hyperdjango_changefeed_posts_total{outcome="refused"}`` and,
for messaging, nothing. ``retried_total`` meant automatic retries in tasks
and a person's re-arm in outcalls. The deadline ledger registered
``hyperdjango_deadlines_*`` beside ``hyperdjango_deadline_*``.

Now ``hyperdjango.deadletters`` owns ``hyperdjango_dead_letters_total
{subsystem}``, ``hyperdjango_dead_letters_requeued_total{subsystem}`` (an
operator's re-arm) and ``hyperdjango_dead_letters{subsystem}`` (held now),
``subsystem`` a fixed enum every ``DeadLetters`` implementation names. The
gate, over every metric registration in ``hyperdjango/`` and ``services/``:

* no other series counts dead letters (``dead_letter`` / ``dead_total``);
* no ``*_requeued_total`` but the platform's, and no ``*_retried_total``
  whose help says a person did it;
* no series is a ``*_per_second`` rate -- a scraper takes ``rate()`` of the
  counter;
* within one module, no two prefixes that differ by a trailing ``s``
  (``hyperdjango_deadline_`` beside ``hyperdjango_deadlines_``);
* every ``DeadLetters`` implementation's ``SUBSYSTEM`` is a distinct member,
  and together they are every member.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from hyperdjango.changefeed import ChangeFeedDeadLetters
from hyperdjango.deadletters import DeadLetterSubsystem
from hyperdjango.deadlines import DeadlineDeadLetters
from hyperdjango.jobs.admin_api import JobDeadLetters
from hyperdjango.messaging import MessageDeadLetters
from hyperdjango.outcalls import OutcallDeadLetters
from hyperdjango.tasks import TaskDeadLetters
from hyperdjango.webhooks import WebhookDeadLetters

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

TREES = ("hyperdjango", "services")
OWNER = "hyperdjango/deadletters.py"

#: The constructors a series is registered with (``_tel_metrics.Counter``...)
#: and the scrape-time family builders of the job engine's exposition.
REGISTRARS: frozenset[str] = frozenset(
    {
        "Counter",
        "CounterVec",
        "Gauge",
        "GaugeVec",
        "Histogram",
        "HistogramVec",
        "_gauge",
        "_scalar",
        "_counter",
    }
)

FAMILY: frozenset[str] = frozenset(
    {
        "hyperdjango_dead_letters_total",
        "hyperdjango_dead_letters_requeued_total",
        "hyperdjango_dead_letters",
    }
)

#: A help text that says a person did it.
PERSON_WORDS: tuple[str, ...] = ("person", "operator", "re-arm", "rearm")

IMPLEMENTATIONS = (
    TaskDeadLetters,
    WebhookDeadLetters,
    OutcallDeadLetters,
    DeadlineDeadLetters,
    ChangeFeedDeadLetters,
    MessageDeadLetters,
    JobDeadLetters,
)


def _text(node: ast.expr | None) -> str:
    """A string constant, or adjacent constants Python joined."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    return ""


def _registrations() -> list[tuple[str, int, str, str]]:
    """(module, line, name, help) of every literal-named registration."""
    found: list[tuple[str, int, str, str]] = []
    for tree in TREES:
        for path in shipped(ROOT / tree, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "pyjobby_tests" in path.parts:
                continue
            source = read_source(path)
            if source is None or "hyperdjango_" not in source:
                continue
            for node in ast.walk(ast.parse(source, filename=rel)):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                func = node.func
                callee = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                if callee not in REGISTRARS:
                    continue
                name = _text(node.args[0])
                if not name.startswith("hyperdjango_"):
                    continue
                help_text = _text(node.args[1]) if len(node.args) > 1 else ""
                found.append((rel, node.lineno, name, help_text))
    return found


REGISTRATIONS = _registrations()


def test_the_family_is_registered_once() -> None:
    owned = {name for rel, _, name, _ in REGISTRATIONS if rel == OWNER}
    assert owned == FAMILY, sorted(owned)


def test_no_other_series_counts_dead_letters() -> None:
    offenders = [
        f"{rel}:{line} {name}"
        for rel, line, name, _ in REGISTRATIONS
        if rel != OWNER and ("dead_letter" in name or name.endswith("_dead_total"))
    ]
    assert not offenders, (
        "a dead letter is counted in hyperdjango_dead_letters_total{subsystem} "
        "(hyperdjango.deadletters.count_dead_lettered): " + ", ".join(offenders)
    )


def test_a_reArm_is_requeued_and_a_retry_is_automatic() -> None:
    offenders = [
        f"{rel}:{line} {name}"
        for rel, line, name, help_text in REGISTRATIONS
        if (name.endswith("_requeued_total") and rel != OWNER)
        or (
            name.endswith("_retried_total")
            and any(word in help_text.lower() for word in PERSON_WORDS)
        )
    ]
    assert not offenders, (
        "an operator's re-arm is hyperdjango_dead_letters_requeued_total; "
        "*_retried_total is automatic retries only: " + ", ".join(offenders)
    )


def test_no_rate_is_a_gauge() -> None:
    offenders = [
        f"{rel}:{line} {name}"
        for rel, line, name, _ in REGISTRATIONS
        if name.endswith("_per_second")
    ]
    assert not offenders, (
        "a rate is rate() of an exported counter, not a gauge: " + ", ".join(offenders)
    )


def test_one_prefix_per_subsystem_in_a_module() -> None:
    by_module: dict[str, set[str]] = {}
    for rel, _, name, _ in REGISTRATIONS:
        token = name.removeprefix("hyperdjango_").split("_", 1)[0]
        by_module.setdefault(rel, set()).add(token)
    offenders = [
        f"{rel}: {token} and {token}s"
        for rel, tokens in sorted(by_module.items())
        for token in sorted(tokens)
        if f"{token}s" in tokens
    ]
    assert not offenders, "one prefix per subsystem: " + ", ".join(offenders)


def test_every_subsystem_names_itself_once() -> None:
    named = [impl.SUBSYSTEM for impl in IMPLEMENTATIONS]
    assert all(isinstance(s, DeadLetterSubsystem) for s in named), named
    assert len(set(named)) == len(named), named
    assert set(named) == set(DeadLetterSubsystem), sorted(named)
