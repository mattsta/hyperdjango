"""Gate: the job engine's operator verbs answer one shape, operating's.

Operator verbs answered six shapes: ``AdminAPI.cancel_job`` / ``retry_job``
answered ``{"job_id", "status"}`` and folded "no such job" into the refusal
status, ``delete_job`` a ``bool``, the web compensated per route (a
``job_or_404`` read before the verb), schedule enable/disable/delete answered
the whole listing, and ``--json`` was on nine mutating CLI verbs out of 25.
After that, the application's client (``JobClient``) still answered
``{"job_id", "status"}``, a count or a bool for the same verbs, the live
feed ran the priority statement itself, queue pause/resume/limits answered
a row dict, a circuit reset a bool and a schedule enable/disable a dict, and
the dead-letter retry and fork routes read the row first; and last the
client's fork answered the fork dict and its bulk delete and bulk
re-prioritise a count (the latter running the many-job statement itself).

Now each verb answers an outcome dataclass with ``.to_json()``
(``hyperdjango.jobs.operating``: ``CancelOutcome``, ``RequeueOutcome``,
``DeleteOutcome``, ``EditOutcome``, ``ForkOutcome``, ``ManyOutcome``, the
run outcomes; the admin API's ``ScheduleDeleted``, ``ScheduleSwitched``,
``CircuitReset``, ``QueueControlOutcome``) and refuses with a named exception
mapped to its status once (``JobNotFound``/``DagRunNotFound``/
``ScheduleNotFound``/``CircuitNotFound`` 404, ``OperatingRefused`` 400, by
``register_exception_status``).

Refused:

* an ``AdminAPI`` operator verb, or a ``JobClient`` / ``SyncJobClient`` job
  verb, annotated to answer a ``dict``, a ``bool``, an ``int`` or a list;
* a refusal status string (``not_cancellable``, ``not_retriable``,
  ``not_rerunnable``) in the admin API, the client, the front or the CLI;
* a job statement (``CANCEL_SQL``, ``UPDATE_PRIORITY_SQL``,
  ``UPDATE_PRIORITY_MANY_SQL``,
  ``UPDATE_APP_VERSION_SQL``) named outside ``db`` and ``operating`` -- every
  surface goes through the operator verb;
* a web write route reading ``job_or_404`` / ``schedule_or_404`` before the
  verb (``COMPENSATING`` is empty and stays so);
* a mutating ``hyper jobs`` command without ``--json`` (``JsonFlag``).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "hyperdjango" / "jobs"

#: The AdminAPI operator verbs that answer an outcome.
OUTCOME_VERBS: frozenset[str] = frozenset(
    {
        "cancel_job",
        "cancel_jobs",
        "retry_job",
        "retry_jobs",
        "retry_dead_letter",
        "rerun_job",
        "delete_job",
        "fork_job",
        "fork_job_from_failure",
        "set_priority",
        "update_job_app_version",
        "clear_dag_run",
        "rerun_dag_run",
        "mark_job",
        "mark_dag_node",
        "cancel_dag_run",
        "delete_schedule",
        "enable_schedule",
        "disable_schedule",
        "pause_queue",
        "resume_queue",
        "set_queue_control",
        "reset_circuit",
    }
)

#: The application client's job verbs: the same verbs, the same outcomes.
CLIENT_OUTCOME_VERBS: frozenset[str] = frozenset(
    {
        "cancel_job",
        "cancel_jobs",
        "retry_job",
        "retry_jobs",
        "rerun_job",
        "delete_job",
        "bulk_delete",
        "bulk_update_priority",
        "fork_job",
        "fork_job_from_failure",
        "set_priority",
        "update_job_app_version",
    }
)
CLIENT_CLASSES = ("JobClient", "SyncJobClient")

#: The job statements: the operator verbs run them, nobody else.
ONE_JOB_STATEMENTS = frozenset(
    {
        "CANCEL_SQL",
        "UPDATE_PRIORITY_SQL",
        "UPDATE_PRIORITY_MANY_SQL",
        "UPDATE_APP_VERSION_SQL",
    }
)
STATEMENT_OWNERS = frozenset({"db.py", "operating.py"})

#: Annotations an outcome is never: a status dict, a flag, a count, a list.
NOT_AN_OUTCOME = ("dict", "list")
NOT_AN_OUTCOME_EXACT = frozenset({"bool", "int", ""})

REFUSAL_STATUSES = ("not_cancellable", "not_retriable", "not_rerunnable")
NO_STATUS_FILES = ("admin_api.py", "web_admin.py", "cli.py", "client.py")

#: Write routes that still read the row before their verb: empty, stays so.
COMPENSATING: frozenset[str] = frozenset()
COMPENSATORS = frozenset({"job_or_404", "schedule_or_404"})
WRITE_VERBS = frozenset({"post", "patch", "delete", "put"})

#: The last word of a ``hyper jobs`` command that changes something.
MUTATING: frozenset[str] = frozenset(
    {
        "enqueue",
        "cancel",
        "delete",
        "rerun",
        "fork",
        "set-priority",
        "set-app-version",
        "mark",
        "clear",
        "pause",
        "resume",
        "limits",
        "reset",
        "add",
        "enable",
        "disable",
        "run",
        "retry",
        "purge",
        "trigger",
        "backfill",
        "cancel-backfill",
        "revoke",
        "mint",
        "observe",
        "add-partitions",
        "materialize",
    }
)
COMMAND_MODULES = ("cli.py", "asset_commands.py", "key_commands.py")


def _tree(name: str) -> ast.Module:
    return ast.parse((JOBS / name).read_text(encoding="utf-8"))


def _not_an_outcome(item: ast.AsyncFunctionDef | ast.FunctionDef) -> str | None:
    """The annotation when it is not an outcome's, else None."""
    returns = "" if item.returns is None else ast.unparse(item.returns)
    if returns in NOT_AN_OUTCOME_EXACT or any(
        returns.startswith(shape) for shape in NOT_AN_OUTCOME
    ):
        return returns
    return None


def _class_methods(
    name: str, cls: str
) -> dict[str, ast.AsyncFunctionDef | ast.FunctionDef]:
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            return {
                item.name: item
                for item in node.body
                if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef))
            }
    raise AssertionError(f"no {cls} in {name}: the scan is broken")


def test_operator_verbs_answer_an_outcome() -> None:
    methods = _class_methods("admin_api.py", "AdminAPI")
    offenders = [
        f"{verb} -> {methods[verb].returns and ast.unparse(methods[verb].returns)}"
        if verb in methods
        else f"{verb}: not an AdminAPI method any more"
        for verb in sorted(OUTCOME_VERBS)
        if verb not in methods or _not_an_outcome(methods[verb]) is not None
    ]
    assert not offenders, (
        "an operator verb answers its outcome dataclass (refusing by named "
        "exception), never a status dict, a bool or a count: " + ", ".join(offenders)
    )


def test_client_verbs_answer_the_same_outcome() -> None:
    offenders: list[str] = []
    for cls in CLIENT_CLASSES:
        methods = _class_methods("client.py", cls)
        for verb in sorted(CLIENT_OUTCOME_VERBS):
            item = methods.get(verb)
            if item is None:
                offenders.append(f"{cls}.{verb}: gone")
                continue
            shape = _not_an_outcome(item)
            if shape is not None:
                offenders.append(f"{cls}.{verb} -> {shape}")
    assert not offenders, (
        "the application's client answers the operator verb's outcome and "
        "raises its refusals: " + ", ".join(offenders)
    )


def test_one_job_statements_run_through_the_verbs() -> None:
    offenders: list[str] = []
    for path in sorted(JOBS.glob("*.py")):
        if path.name in STATEMENT_OWNERS:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            named = (
                node.attr
                if isinstance(node, ast.Attribute)
                else node.id
                if isinstance(node, ast.Name)
                else None
            )
            if named in ONE_JOB_STATEMENTS:
                offenders.append(f"{path.name}:{node.lineno} {named}")
    assert not offenders, (
        "a one-job statement is run by its operator verb (operating), so "
        "every surface answers and records alike: " + ", ".join(offenders)
    )


def test_no_refusal_status_strings() -> None:
    offenders: list[str] = []
    for name in NO_STATUS_FILES:
        for node in ast.walk(_tree(name)):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in REFUSAL_STATUSES
            ):
                offenders.append(f"{name}:{node.lineno} {node.value!r}")
    assert not offenders, (
        "a refused verb raises JobNotFound / OperatingRefused, never answers "
        "a status: " + ", ".join(offenders)
    )


def _write_routes() -> dict[str, ast.AsyncFunctionDef]:
    routes: dict[str, ast.AsyncFunctionDef] = {}
    for node in ast.walk(_tree("web_admin.py")):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for deco in node.decorator_list:
            if (
                isinstance(deco, ast.Call)
                and isinstance(deco.func, ast.Attribute)
                and deco.func.attr in WRITE_VERBS
                and isinstance(deco.func.value, ast.Name)
                and deco.func.value.id == "app"
            ):
                routes[node.name] = node
    return routes


def _compensates(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id in COMPENSATORS
        for n in ast.walk(node)
    )


def test_write_routes_let_the_verb_refuse() -> None:
    routes = _write_routes()
    assert routes, "no write routes found: the scan is broken"
    offenders = sorted(
        name
        for name, node in routes.items()
        if _compensates(node) and name not in COMPENSATING
    )
    assert not offenders, (
        "a write route lets its verb raise the 404 (registered once), never "
        "reads the row first: " + ", ".join(offenders)
    )
    stale = sorted(
        name
        for name in COMPENSATING
        if name not in routes or not _compensates(routes[name])
    )
    assert not stale, f"converged (or gone): drop from COMPENSATING: {stale}"


def _command_name(deco: ast.expr) -> str | None:
    if not (
        isinstance(deco, ast.Call)
        and isinstance(deco.func, ast.Name)
        and deco.func.id == "command"
    ):
        return None
    for keyword in deco.keywords:
        if keyword.arg == "name" and isinstance(keyword.value, ast.JoinedStr):
            return "".join(
                part.value
                for part in keyword.value.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ).strip()
    return None


def test_every_mutating_command_takes_json() -> None:
    found = 0
    offenders: list[str] = []
    for module in COMMAND_MODULES:
        for node in ast.walk(_tree(module)):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for deco in node.decorator_list:
                name = _command_name(deco)
                if name is None or name.split()[-1] not in MUTATING:
                    continue
                found += 1
                params = {
                    a.arg: ("" if a.annotation is None else ast.unparse(a.annotation))
                    for a in (*node.args.args, *node.args.kwonlyargs)
                }
                if params.get("output_json") != "JsonFlag":
                    offenders.append(f"{module}: {name}")
    assert found, "no mutating commands found: the scan is broken"
    assert not offenders, (
        "a mutating `hyper jobs` command takes --json (JsonFlag) and prints "
        "its outcome through echo_json: " + ", ".join(offenders)
    )
