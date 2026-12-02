"""Gate: the platform's two queues have one set of enqueue rules.

The in-process task queue (``hyperdjango.tasks``) and the job engine
(``hyperdjango.jobs``) shared option names, not meanings: ``priority`` on two
scales (a task's NORMAL was 20, a job's default 100), ``max_attempts``
defaulting to 1 and to 10, ``timeout_seconds`` fractional for a task and whole
seconds for a job, ``idempotent`` False and True, and a task's retry delay its
own uncapped ``1 s x 2 ** n`` with no validation (a negative delay reached the
retry thread's sleep).

Now every one of them is the job engine's: ``hyperdjango.jobs.enqueue_rules``
(the priority scale and default, the timeout check, the idempotent default)
and ``hyperdjango.jobs.retry_strategies`` (the retry defaults, their check,
and the delay calculator). Refused in ``hyperdjango/tasks.py``: a literal
default for any of those options, a priority member that is not on the
engine's scale, a timeout comparison of its own, a ``**`` (a backoff formula)
or a jitter draw of its own; and each front door's defaults must equal the
engine's.
"""

from __future__ import annotations

import ast
import inspect
import math
import sys
from dataclasses import MISSING, fields
from pathlib import Path

import pytest

from hyperdjango.jobs import enqueue_rules, retry_strategies
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.enqueue_rules import (
    DEFAULT_IDEMPOTENT,
    DEFAULT_PRIORITY,
    DEFAULT_PRIORITY_CEILING,
    MAX_TIMEOUT_SECONDS,
    check_timeout_seconds,
)
from hyperdjango.jobs.pj import Job
from hyperdjango.jobs.retry_strategies import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_RETRY_DELAY_SECONDS,
    DEFAULT_RETRY_BACKOFF,
    DEFAULT_RETRY_DELAY_SECONDS,
)
from hyperdjango.tasks import (
    TaskDecorator,
    TaskMessage,
    TaskPolicy,
    TaskPriority,
    TaskQueue,
    task,
)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source  # noqa: E402

TASKS = ROOT / "hyperdjango" / "tasks.py"

#: Each shared option and the name of the engine constant its default must be.
SHARED_DEFAULTS: dict[str, str] = {
    "max_attempts": "DEFAULT_MAX_ATTEMPTS",
    "retry_delay_seconds": "DEFAULT_RETRY_DELAY_SECONDS",
    "max_retry_delay_seconds": "DEFAULT_MAX_RETRY_DELAY_SECONDS",
    "retry_backoff": "DEFAULT_RETRY_BACKOFF",
    "idempotent": "DEFAULT_IDEMPOTENT",
}

#: The value each of those constants holds, for the runtime check.
SHARED_VALUES: dict[str, object] = {
    "max_attempts": DEFAULT_MAX_ATTEMPTS,
    "retry_delay_seconds": DEFAULT_RETRY_DELAY_SECONDS,
    "max_retry_delay_seconds": DEFAULT_MAX_RETRY_DELAY_SECONDS,
    "retry_backoff": DEFAULT_RETRY_BACKOFF,
    "idempotent": DEFAULT_IDEMPOTENT,
    "priority": DEFAULT_PRIORITY,
}

#: The engine functions tasks.py must route through, by name.
REQUIRED_CALLS: frozenset[str] = frozenset(
    {
        "validate_priority",
        "check_retry_policy",
        "check_timeout_seconds",
        "calculate_retry_delay",
    }
)


def _tree() -> ast.Module:
    text = read_source(TASKS)
    assert text is not None, TASKS
    return ast.parse(text)


def _defaults(tree: ast.Module) -> list[tuple[str, int, ast.expr]]:
    """Every default tasks.py gives a parameter or a dataclass field, as
    (name, line, default expression)."""
    out: list[tuple[str, int, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            for arg, default in zip(
                positional[len(positional) - len(args.defaults) :],
                args.defaults,
                strict=True,
            ):
                out.append((arg.arg, default.lineno, default))
            for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                if default is not None:
                    out.append((arg.arg, default.lineno, default))
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.value is not None
                ):
                    out.append((stmt.target.id, stmt.lineno, stmt.value))
    return out


def test_shared_option_defaults_are_the_engines_constants() -> None:
    wrong = [
        f"tasks.py:{line} {name} = {ast.unparse(default)}"
        for name, line, default in _defaults(_tree())
        if name in SHARED_DEFAULTS
        and not (isinstance(default, ast.Name) and default.id == SHARED_DEFAULTS[name])
    ]
    assert wrong == [], (
        "a shared enqueue option's default is the job engine's constant "
        f"(enqueue_rules / retry_strategies), not tasks.py's own: {wrong}"
    )


def test_priority_defaults_are_normal_on_the_engines_scale() -> None:
    wrong = [
        f"tasks.py:{line} priority = {ast.unparse(default)}"
        for name, line, default in _defaults(_tree())
        if name == "priority" and ast.unparse(default) != "TaskPriority.NORMAL"
    ]
    assert wrong == [], wrong
    members = {
        stmt.targets[0].id: stmt.value
        for node in ast.walk(_tree())
        if isinstance(node, ast.ClassDef) and node.name == "TaskPriority"
        for stmt in node.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
    }
    normal = members["NORMAL"]
    assert isinstance(normal, ast.Name) and normal.id == "DEFAULT_PRIORITY", (
        "TaskPriority.NORMAL is the job engine's default priority by name, "
        f"not a number of its own: {ast.unparse(normal)}"
    )
    assert TaskPriority.NORMAL == DEFAULT_PRIORITY
    values = [member.value for member in TaskPriority]
    assert values == sorted(values), "CRITICAL < HIGH < NORMAL < LOW"
    low, high = enqueue_rules.PRIO_RANGE
    assert all(low <= v <= DEFAULT_PRIORITY_CEILING <= high for v in values), (
        f"every level is one a default worker fleet claims: {values}"
    )


def test_no_rule_of_its_own() -> None:
    tree = _tree()
    pows = [
        f"tasks.py:{node.lineno} {ast.unparse(node)}"
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow)
    ]
    assert pows == [], (
        "a backoff formula of its own: the retry delay is "
        f"retry_strategies.calculate_retry_delay -- {pows}"
    )
    timeout_compares = [
        f"tasks.py:{node.lineno} {ast.unparse(node)}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(
            isinstance(side, ast.Name | ast.Attribute)
            and ast.unparse(side).endswith("timeout_seconds")
            for side in (node.left, *node.comparators)
        )
        and any(
            isinstance(side, ast.Constant) and side.value is not None
            for side in (node.left, *node.comparators)
        )
    ]
    assert timeout_compares == [], (
        "a timeout check of its own: timeout_seconds is checked by "
        f"enqueue_rules.check_timeout_seconds -- {timeout_compares}"
    )
    jitter = [
        f"tasks.py:{node.lineno} {ast.unparse(node)}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and any(alias.name == "random_uniform" for alias in node.names)
    ]
    assert jitter == [], f"a jitter draw of its own: {jitter}"
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert called >= REQUIRED_CALLS, sorted(REQUIRED_CALLS - called)


def _signature_defaults(fn: object) -> dict[str, object]:
    return {
        name: param.default
        for name, param in inspect.signature(fn).parameters.items()
        if param.default is not inspect.Parameter.empty
    }


@pytest.mark.parametrize(
    "front_door",
    [TaskQueue.enqueue, TaskDecorator.__init__, task],
    ids=["TaskQueue.enqueue", "TaskDecorator", "task"],
)
def test_every_front_door_defaults_to_the_engines_values(front_door: object) -> None:
    defaults = _signature_defaults(front_door)
    assert {name: defaults[name] for name in SHARED_VALUES} == SHARED_VALUES
    assert defaults["timeout_seconds"] is None


@pytest.mark.parametrize("record", [TaskMessage, TaskPolicy])
def test_every_record_defaults_to_the_engines_values(record: type) -> None:
    defaults = {f.name: f.default for f in fields(record) if f.default is not MISSING}
    assert {name: defaults[name] for name in SHARED_VALUES} == SHARED_VALUES


def test_the_two_queues_agree_where_both_say() -> None:
    assert _signature_defaults(JobClient.enqueue)["priority"] == DEFAULT_PRIORITY
    assert Job.idempotent is DEFAULT_IDEMPOTENT
    assert retry_strategies.DEFAULT_MAX_ATTEMPTS == DEFAULT_MAX_ATTEMPTS


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.5, 0.5), (1, 1.0), (2.25, 2.25), (MAX_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS)],
)
def test_a_timeout_is_fractional_seconds(value: float, expected: float) -> None:
    checked = check_timeout_seconds(value, "timeout_seconds")
    assert checked == expected and isinstance(checked, float)


@pytest.mark.parametrize(
    "value",
    [
        0,
        0.0,
        -1,
        -0.5,
        math.nan,
        math.inf,
        -math.inf,
        True,
        False,
        MAX_TIMEOUT_SECONDS + 1,
        10**400,
        "1",
    ],
)
def test_a_timeout_that_is_no_deadline_is_refused_by_name(
    value: float | int | str,
) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        check_timeout_seconds(value, "timeout_seconds")  # type: ignore[arg-type]


def test_none_is_no_timeout() -> None:
    assert check_timeout_seconds(None, "timeout_seconds") is None
