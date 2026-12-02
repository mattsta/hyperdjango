"""Gate: a CLI verb means one thing.

``clear`` deleted work in ``hyper jobs queues clear`` and re-ran it (side
effects included) in ``hyper jobs dags clear``; ``list`` listed declarations
in ``assets list`` and runs in ``dags list`` (the declarations were ``dags
definitions``); a schedule was enabled and disabled but the code refused a
"paused" one; and ``hyper orgs`` ended a member's suspension with
``reactivate`` -- the verb that ends an organization's DEACTIVATION -- while
an organization's suspension ended with ``unsuspend``.

Now each verb has one meaning, chosen for what Airflow and Dagster users
expect:

* ``clear`` re-runs (Airflow's ``tasks clear``): ``dags clear`` only. A
  command that deletes work is ``purge`` (``queues purge``, ``dead-letters
  purge``; ``JobClient.purge_queue``).
* ``list`` lists the things the group is named for (Airflow's ``dags list``
  lists DAGs): ``dags list`` the declared DAGs, ``assets list`` the assets;
  a DAG's runs are ``dags runs`` (Airflow's ``dags list-runs``).
* A schedule is ``enable`` / ``disable`` and is never called paused (pause
  is a queue's verb).
* ``unsuspend`` ends a suspension (an organization's, a member's);
  ``reactivate`` ends an organization's deactivation and nothing else.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from hyperdjango.orgs.cli import COMMANDS as ORGS_COMMANDS

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "hyperdjango" / "jobs"
COMMAND_MODULES = ("cli.py", "asset_commands.py", "key_commands.py")

#: Each verb and the only commands that may carry it.
VERB_OWNERS: dict[str, frozenset[str]] = {
    "clear": frozenset({"dags clear"}),
    "purge": frozenset({"queues purge", "dead-letters purge"}),
}
#: Commands the renaming removed: none may come back.
GONE: frozenset[str] = frozenset({"queues clear", "dags definitions"})
#: The listings that must exist under their one meaning.
LISTINGS: frozenset[str] = frozenset({"dags list", "dags runs", "assets list"})

#: A schedule called paused, in the operator-facing text of the job engine.
PAUSED_SCHEDULE = re.compile(r"[Ss]chedule\b[^\n]*\bpaused\b|\bpaused schedule")
SCHEDULE_TEXT_FILES = ("admin_api.py", "cli.py", "web_admin.py", "scheduler.py")

#: The orgs verbs: a suspension ends with unsuspend, a deactivation with
#: reactivate.
ORGS_PAIRS: tuple[tuple[str, str], ...] = (
    ("suspend", "unsuspend"),
    ("members-suspend", "members-unsuspend"),
    ("deactivate", "reactivate"),
)


def _command_names() -> set[str]:
    names: set[str] = set()
    for module in COMMAND_MODULES:
        tree = ast.parse((JOBS / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for deco in node.decorator_list:
                if not (
                    isinstance(deco, ast.Call)
                    and isinstance(deco.func, ast.Name)
                    and deco.func.id == "command"
                ):
                    continue
                for keyword in deco.keywords:
                    if keyword.arg == "name" and isinstance(
                        keyword.value, ast.JoinedStr
                    ):
                        names.add(
                            "".join(
                                part.value
                                for part in keyword.value.values
                                if isinstance(part, ast.Constant)
                                and isinstance(part.value, str)
                            ).strip()
                        )
    return names


def test_each_jobs_verb_belongs_to_its_commands() -> None:
    names = _command_names()
    assert names, "no commands found: the scan is broken"
    offenders = sorted(
        name
        for name in names
        for verb, owners in VERB_OWNERS.items()
        if name.split()[-1] == verb and name not in owners
    )
    assert not offenders, "clear re-runs a DAG run's work, purge deletes: " + ", ".join(
        offenders
    )
    missing = sorted(
        owner
        for owners in VERB_OWNERS.values()
        for owner in owners
        if owner not in names
    )
    assert not missing, f"renamed away: {missing}"


def test_list_lists_what_the_group_is_named_for() -> None:
    names = _command_names()
    assert names >= LISTINGS, sorted(LISTINGS - names)
    assert not (GONE & names), sorted(GONE & names)


def test_a_schedule_is_never_called_paused() -> None:
    offenders: list[str] = []
    for module in SCHEDULE_TEXT_FILES:
        tree = ast.parse((JOBS / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and PAUSED_SCHEDULE.search(node.value)
            ):
                offenders.append(f"{module}:{node.lineno} {node.value[:60]!r}")
    assert not offenders, (
        "a schedule is enabled or disabled (pause is a queue's): "
        + ", ".join(offenders)
    )


def test_orgs_verbs_have_one_meaning() -> None:
    commands = set(ORGS_COMMANDS)
    missing = sorted(
        verb for pair in ORGS_PAIRS for verb in pair if verb not in commands
    )
    assert not missing, f"orgs verbs missing: {missing}"
    assert "members-reactivate" not in commands, (
        "a member's suspension ends with unsuspend; reactivate ends an "
        "organization's deactivation"
    )
