"""Gate: who acted on the job engine is one shape, ``audit.Actor``.

"Who did it" was five shapes: ``jorb_history.actor`` free text --
``cli:<OS login>`` from the CLI, the signed-in username (a mutable name, not
the account) on the web, and nothing at all for a job's cancel, retry and
rerun -- while ``created_by`` on schedules and backfills was a username, the
literal ``"cli"``, ``"declared"``, or absent; the platform's answer
(``hyperdjango.audit.Actor(id, via)``) was used by the dead-letter CLI and
outcalls only.

Now every operator verb takes an ``Actor`` -- ``audit.actor_of(request)`` on
the web, ``audit.CLI_ACTOR`` from the CLI, ``audit.SYSTEM_ACTOR`` for code --
and the engine records its account id and ``via`` (``jorb_history.actor_id``
/ ``actor_via``, ``created_by_id`` / ``created_by_via``) through
``operating.acting``, the one writer of the transaction's ``jorb.actor_*``
settings.

Refused:

* an ``AdminAPI`` verb that moves a job, edits its claim gates (priority,
  app version), makes one by hand (enqueue, fork), or creates a schedule or backfill,
  without a keyword-only ``actor: Actor`` / ``created_by: Actor`` that has no
  default;
* an ``actor`` / ``created_by`` annotated as text, or passed a string literal
  or ``request.user.username``, anywhere in the job engine;
* the ``jorb.actor_*`` settings written outside ``operating.acting``;
* a text ``actor`` / ``created_by`` column on the engine's models.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ADMIN_API = ROOT / "hyperdjango" / "jobs" / "admin_api.py"
JOBS = ROOT / "hyperdjango" / "jobs"

#: The AdminAPI verbs that move a job (recorded in jorb_history) and the
#: parameter naming who acted. (A dead-letter retry is the dead-letter
#: protocol's -- ``AdminAPI.dead_letters.retry`` -- whose actor
#: tests/test_dead_letters_one_protocol.py holds on every implementation.)
ACTING_VERBS: dict[str, str] = {
    "cancel_job": "actor",
    "cancel_jobs": "actor",
    "retry_job": "actor",
    "retry_jobs": "actor",
    "rerun_job": "actor",
    "cancel_backfill": "actor",
    "clear_dag_run": "actor",
    "rerun_dag_run": "actor",
    "mark_job": "actor",
    "mark_dag_node": "actor",
    "cancel_dag_run": "actor",
    # edits of a claim gate (recorded as priority_set / app_version_set) and
    # the verbs that make a job by hand (recorded on its enqueued row)
    "set_priority": "actor",
    "update_job_app_version": "actor",
    "retry_dead_letter": "actor",
    "fork_job": "actor",
    "fork_job_from_failure": "actor",
    "enqueue_job": "actor",
    "create_schedule": "created_by",
    "create_backfill": "created_by",
    "backfill_assets": "created_by",
}

#: The only module that writes the transaction's actor settings.
SETTINGS_WRITER = "hyperdjango/jobs/operating.py"
#: Modules that may NAME the settings, and why.
SETTINGS_NAMED: frozenset[str] = frozenset(
    {
        SETTINGS_WRITER,
        "hyperdjango/jobs/models.py",  # the columns' descriptions say where they come from
    }
)
ACTOR_SETTING = re.compile(r"jorb\.actor")


def _admin_methods() -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(ADMIN_API.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "AdminAPI":
            return {
                item.name: item
                for item in node.body
                if isinstance(item, ast.AsyncFunctionDef)
            }
    raise AssertionError("no AdminAPI class: the scan is broken")


def test_every_acting_verb_takes_an_actor() -> None:
    methods = _admin_methods()
    problems: list[str] = []
    for verb, param in ACTING_VERBS.items():
        node = methods.get(verb)
        if node is None:
            problems.append(f"{verb}: not an AdminAPI method any more")
            continue
        args = node.args
        found = next((a for a in args.kwonlyargs if a.arg == param), None)
        if found is None:
            problems.append(f"{verb}: no keyword-only {param}")
            continue
        default = args.kw_defaults[args.kwonlyargs.index(found)]
        if default is not None:
            problems.append(f"{verb}: {param} has a default")
        if ast.unparse(found.annotation) != "Actor":
            problems.append(f"{verb}: {param} is {ast.unparse(found.annotation)}")
    assert not problems, "an operator verb names who acted: " + "; ".join(problems)


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_username(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "username"


def test_no_text_actor_in_the_engine() -> None:
    offenders: list[str] = []
    for path in shipped(JOBS, "*.py"):
        text = read_source(path)
        if text is None:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.arg) and node.arg in ("actor", "created_by"):
                annotation = (
                    "" if node.annotation is None else ast.unparse(node.annotation)
                )
                if "str" in annotation:
                    offenders.append(f"{rel}:{node.lineno} {node.arg}: {annotation}")
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id in ("actor", "created_by") and "str" in ast.unparse(
                    node.annotation
                ):
                    offenders.append(f"{rel}:{node.lineno} column {node.target.id}")
            if isinstance(node, ast.keyword) and node.arg in ("actor", "created_by"):
                if _is_text(node.value) or _is_username(node.value):
                    offenders.append(
                        f"{rel}:{node.value.lineno} {node.arg}={ast.unparse(node.value)}"
                    )
            if isinstance(node, ast.Name) and node.id == "cli_actor":
                offenders.append(f"{rel}:{node.lineno} cli_actor")
    assert not offenders, (
        "who acted is an audit.Actor (actor_of(request), CLI_ACTOR, "
        "SYSTEM_ACTOR), never a name: " + ", ".join(offenders)
    )


def test_the_actor_settings_are_written_by_acting_alone() -> None:
    offenders: list[str] = []
    for path in shipped(JOBS, "*.py"):
        rel = path.relative_to(ROOT).as_posix()
        text = read_source(path)
        if text is None or rel in SETTINGS_NAMED:
            continue
        for match in ACTOR_SETTING.finditer(text):
            offenders.append(f"{rel}:{text.count(chr(10), 0, match.start()) + 1}")
    assert not offenders, (
        "the jorb.actor_* settings are operating.acting's: " + ", ".join(offenders)
    )
    writer = read_source(ROOT / SETTINGS_WRITER)
    assert writer is not None and "async def acting(" in writer
