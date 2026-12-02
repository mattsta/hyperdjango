"""Gate: the platform's queued subsystems give up in one vocabulary and are
operated through one protocol.

The give-up state had three names -- ``dead_lettered`` (jobs, tasks,
messaging, outcalls, webhooks), ``failed`` (the deadline ledger; the word
messaging uses for "the provider accepted it, then said it never arrived")
and ``parked`` (the change feed) -- and the not-yet-attempted state two:
``queued`` (jobs, tasks, messaging, outcalls) and ``pending`` (deadlines,
the change feed, webhooks). And the dead letters had one command line over
five Python APIs: list verbs ``dead_letters`` / ``dead_calls`` /
``failed_deadlines`` / ``parked`` / ``list_dead_letters``, retry verbs
``retry_dead_letters`` / ``retry_call`` / ``retry_failed`` /
``requeue_parked`` answering ``list[int]``, one ``OutboundCall`` or a count,
``db`` required, optional or absent, an actor asked for by one of them; a
caller wanting "which ids were not taken" could ask four and not the fifth.

Now:

* every queued subsystem's state enum draws ``QUEUED`` and ``DEAD_LETTERED``
  from ``hyperdjango.deadletters``, and none keeps a ``PENDING`` /
  ``PARKED`` member or a ``FAILED`` one that means "gave up" (messaging's
  ``FAILED`` is its receipt's verdict, a different thing, named here);
* every subsystem implements ``deadletters.DeadLetters`` -- an object bound
  to its store, ``list(*, of, limit)``, ``retry(ids, *, of, actor,
  dry_run) -> RetryOutcome``, ``describe(row)``, its ``FILTER`` / ``ORDER``
  / ``NOUN`` -- with the same parameter names;
* no private list or retry verb is left (the retired names are refused
  anywhere in the platform and the services), and any class that offers
  ``list`` and ``retry`` coroutines answers ``RetryOutcome`` from ``retry``;
* ``hyper <group> dead-letters`` is built from one table
  (``deadletter_commands.GROUPS``) whose filter spelling is each object's
  ``FILTER``.
"""

import ast
import inspect
import sys
from annotationlib import Format, get_annotations
from enum import Enum
from pathlib import Path

from hyperdjango import (
    changefeed,
    deadletter_commands,
    deadletters,
    deadlines,
    messaging,
    outcalls,
    tasks,
    webhooks,
)
from hyperdjango.commands import get_command
from hyperdjango.jobs import db as jobsdb
from hyperdjango.jobs.admin_api import JobDeadLetters

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCANNED = (ROOT / "hyperdjango", ROOT / "services")

#: Each queued subsystem's state enum.
STATE_ENUMS: tuple[type[Enum], ...] = (
    jobsdb.JobState,
    tasks.TaskState,
    messaging.DeliveryState,
    outcalls.CallState,
    webhooks.DeliveryState,
    changefeed.ChangeState,
    deadlines.DeadlineState,
)

#: Spellings of the two states that are gone.
RETIRED_MEMBERS = frozenset({"PENDING", "PARKED"})

#: ``FAILED`` members that do not mean "gave up": messaging's is a receipt
#: saying an accepted message never arrived.
OTHER_FAILED: frozenset[type[Enum]] = frozenset({messaging.DeliveryState})

#: Every implementation of the protocol.
IMPLEMENTATIONS: tuple[type, ...] = (
    JobDeadLetters,
    tasks.TaskDeadLetters,
    messaging.MessageDeadLetters,
    outcalls.OutcallDeadLetters,
    webhooks.WebhookDeadLetters,
    changefeed.ChangeFeedDeadLetters,
    deadlines.DeadlineDeadLetters,
)

#: The command line's groups and the object each drives.
COMMAND_GROUPS: dict[str, type] = {
    "messaging": messaging.MessageDeadLetters,
    "outcalls": outcalls.OutcallDeadLetters,
    "webhooks": webhooks.WebhookDeadLetters,
    "changefeed": changefeed.ChangeFeedDeadLetters,
    "deadlines": deadlines.DeadlineDeadLetters,
}

#: The private verbs the protocol replaced: no coroutine carries these names.
RETIRED_VERBS = frozenset(
    {
        "dead_letters",
        "retry_dead_letters",
        "list_dead_letters",
        "dead_calls",
        "retry_call",
        "failed_deadlines",
        "retry_failed",
        "parked",
        "requeue_parked",
    }
)

#: The parameters every implementation's two verbs take (an implementation
#: may add keyword-only ones of its own after them, as the job engine's
#: ``job_name`` and ``reason``).
LIST_PARAMETERS = ("of", "limit")
RETRY_PARAMETERS = ("ids", "of", "actor", "dry_run")


def test_every_queued_subsystem_names_the_two_states_alike() -> None:
    offenders: list[str] = []
    for states in STATE_ENUMS:
        members = states.__members__
        for name, wanted in (
            ("QUEUED", deadletters.QUEUED),
            ("DEAD_LETTERED", deadletters.DEAD_LETTERED),
        ):
            member = members.get(name)
            if member is None or member.value != wanted:
                offenders.append(f"{states.__qualname__}.{name} is not {wanted!r}")
        offenders.extend(
            f"{states.__qualname__}.{name}: retired spelling"
            for name in members
            if name in RETIRED_MEMBERS
        )
        if "FAILED" in members and states not in OTHER_FAILED:
            offenders.append(
                f"{states.__qualname__}.FAILED: the give-up state is DEAD_LETTERED"
            )
    assert not offenders, (
        "a queued subsystem's waiting state is deadletters.QUEUED and its "
        "give-up state deadletters.DEAD_LETTERED: " + ", ".join(offenders)
    )


def _parameters(function: object) -> tuple[str, ...]:
    return tuple(
        name for name in inspect.signature(function).parameters if name != "self"
    )


def test_every_subsystem_implements_the_protocol() -> None:
    offenders: list[str] = []
    for cls in IMPLEMENTATIONS:
        name = cls.__qualname__
        for attribute in ("FILTER", "ORDER", "NOUN"):
            if attribute not in vars(cls):
                offenders.append(f"{name}.{attribute} is not declared")
        if not isinstance(vars(cls).get("ORDER"), deadletters.ListOrder):
            offenders.append(f"{name}.ORDER is not a ListOrder")
        for verb in ("list", "retry"):
            if not inspect.iscoroutinefunction(vars(cls).get(verb)):
                offenders.append(f"{name}.{verb} is not a coroutine")
        if _parameters(cls.list)[: len(LIST_PARAMETERS)] != LIST_PARAMETERS:
            offenders.append(f"{name}.list takes {_parameters(cls.list)}")
        retry = _parameters(cls.retry)
        if (
            retry[:2] != RETRY_PARAMETERS[:2]
            or "actor" not in retry
            or "dry_run" not in retry
        ):
            offenders.append(f"{name}.retry takes {retry}")
        actor = get_annotations(cls.retry, format=Format.STRING).get("actor", "")
        if actor != "Actor":
            offenders.append(f"{name}.retry's actor is {actor!r}, not Actor")
        if "describe" not in vars(cls):
            offenders.append(f"{name}.describe is missing")
    assert not offenders, (
        "every subsystem's dead letters are deadletters.DeadLetters, with the "
        "same parameter names: " + ", ".join(offenders)
    )


def _defs(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _sources() -> list[tuple[Path, ast.Module]]:
    """The platform's and the services' modules -- not their test suites,
    whose fixtures name things freely (a WebSocket test's ``parked``)."""
    trees: list[tuple[Path, ast.Module]] = []
    for base in SCANNED:
        for path in shipped(base, "*.py"):
            if path.name.startswith("test_") or any(
                part.endswith("_tests") for part in path.parts
            ):
                continue
            source = read_source(path)
            if source:
                trees.append((path, ast.parse(source)))
    return trees


def test_no_private_list_or_retry_verb_is_left() -> None:
    offenders: list[str] = []
    for path, tree in _sources():
        for node in _defs(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in RETIRED_VERBS:
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}")
    assert not offenders, (
        "a subsystem's dead letters are listed and retried through "
        "deadletters.DeadLetters, never a verb of its own: " + ", ".join(offenders)
    )


def test_every_retry_beside_a_list_answers_a_retry_outcome() -> None:
    found = 0
    offenders: list[str] = []
    for path, tree in _sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            verbs = {
                item.name: item
                for item in node.body
                if isinstance(item, ast.AsyncFunctionDef)
            }
            if "list" not in verbs or "retry" not in verbs:
                continue
            found += 1
            returns = verbs["retry"].returns
            answer = "" if returns is None else ast.unparse(returns)
            if not answer.startswith("RetryOutcome"):
                offenders.append(
                    f"{path.relative_to(ROOT)}:{node.lineno} {node.name}.retry "
                    f"-> {answer or 'unannotated'}"
                )
    assert found >= len(IMPLEMENTATIONS), "the scan found too few: it is broken"
    assert not offenders, (
        "a dead-letter retry answers deadletters.RetryOutcome (taken, refused): "
        + ", ".join(offenders)
    )


def test_the_command_line_is_one_table_over_the_protocol() -> None:
    groups = {spec.group: spec for spec in deadletter_commands.GROUPS}
    assert set(groups) == set(COMMAND_GROUPS), (
        f"deadletter_commands.GROUPS is {sorted(groups)}, not {sorted(COMMAND_GROUPS)}"
    )
    offenders: list[str] = []
    for group, cls in COMMAND_GROUPS.items():
        spec = groups[group]
        if spec.filter != vars(cls)["FILTER"]:
            offenders.append(f"{group}: --{spec.filter} is not {cls.__name__}.FILTER")
        for verb in ("list", "retry"):
            if get_command(f"{group} dead-letters {verb}") is None:
                offenders.append(f"{group} dead-letters {verb} is not registered")
    assert not offenders, ", ".join(offenders)
