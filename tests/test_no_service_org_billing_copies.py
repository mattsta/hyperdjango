"""Validation gate: no bundled service re-implements the organization billing kit.

Four services each translated a quota decision into a refusal by hand
(``if decision.allowed or decision.action != "reject": return; raise
HTTPException(429, headers={"retry-after": "3600"})`` — an hour's wait on a
monthly cap, no RateLimit headers), three computed "this month" with
``datetime.now(UTC).replace(day=1, …)``, three looked usernames up with their
own ``_usernames``, and five wrote ``current_org() or 403``. The platform owns
each now: ``metering.enforce_quota`` / ``QuotaExceeded``,
``metering.period_window``, ``auth.user.usernames_for`` and
``orgs.require_org_id``, with ``orgs.usage_report`` and
``pricing.PriceList`` for the report they fed.

This gate holds services to that. Under ``services/`` it refuses:

- a comparison against the literal ``"reject"`` — a quota decision read by
  hand instead of raised by ``enforce_quota``;
- a ``"retry-after"`` header written by hand (any case) — the refusal carries
  the period's real reset time;
- ``.replace(day=1, …)`` — a month window computed by hand instead of
  ``period_window``;
- a function named ``_usernames``, or one that takes no arguments, calls
  ``current_org()`` and raises — the organization id helper;
- a function whose whole body returns ``current_plan(...)`` — a wrapper that
  names the plan registry and database a second time where
  ``current_plan(org_id, PLANS)`` already says both.

The allowlist is empty and stays that way.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: Helper names that are a copy whatever their body does.
_COPY_NAMES = frozenset({"_usernames", "usernames", "_month_window"})


@dataclass(frozen=True, slots=True)
class Copy:
    """One site under ``services/`` that re-implements a platform verb."""

    path: str
    line: int
    what: str


def _is_org_id_helper(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    arguments = node.args
    if arguments.args or arguments.kwonlyargs or arguments.vararg or arguments.kwarg:
        return False
    calls_current_org = any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Name)
        and inner.func.id == "current_org"
        for inner in ast.walk(node)
    )
    raises = any(isinstance(inner, ast.Raise) for inner in ast.walk(node))
    return calls_current_org and raises


def _is_plan_wrapper(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = node.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return False
    value = body[0].value
    if isinstance(value, ast.Await):
        value = value.value
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "current_plan"
    )


def copies_in(source: str, path: str) -> list[Copy]:
    """Every hand-built copy of a billing-kit verb ``source`` holds."""
    found: list[Copy] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in _COPY_NAMES:
                found.append(Copy(path, node.lineno, f"helper {node.name}"))
            elif _is_org_id_helper(node):
                found.append(Copy(path, node.lineno, f"org id helper {node.name}"))
            elif _is_plan_wrapper(node):
                found.append(Copy(path, node.lineno, f"plan wrapper {node.name}"))
        elif isinstance(node, ast.Compare):
            for side in (node.left, *node.comparators):
                if isinstance(side, ast.Constant) and side.value == "reject":
                    found.append(Copy(path, node.lineno, 'comparison with "reject"'))
                    break
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.lower() == "retry-after":
                found.append(Copy(path, node.lineno, "hand-written retry-after"))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "replace"
            and any(
                keyword.arg == "day"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value == 1
                for keyword in node.keywords
            )
        ):
            found.append(Copy(path, node.lineno, "month window by .replace(day=1)"))
    return found


def _service_copies() -> list[Copy]:
    tracked = repo_files(REPO_ROOT)
    found: list[Copy] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(copies_in(source, path.relative_to(SERVICES).as_posix()))
    return found


def test_no_service_rebuilds_the_org_billing_kit() -> None:
    offenders = [f"services/{c.path}:{c.line}: {c.what}" for c in _service_copies()]
    assert offenders == [], (
        "a service uses the platform's organization billing verbs: "
        "metering.enforce_quota (raises QuotaExceeded with the real reset), "
        "metering.period_window, orgs.usage_report, auth.user.usernames_for, "
        "orgs.require_org_id, orgs.current_plan:\n  " + "\n  ".join(offenders)
    )


def test_the_gate_sees_each_shape() -> None:
    source = (
        "def _org_id():\n"
        "    org = current_org()\n"
        "    if org is None:\n"
        "        raise HTTPException(403, 'x')\n"
        "    return org.tenant_id\n"
        "async def _usernames(ids):\n"
        "    return {}\n"
        "def window(now):\n"
        "    return now.replace(day=1, hour=0)\n"
        "def refuse(decision):\n"
        "    if decision.action != 'reject':\n"
        "        return\n"
        "    raise HTTPException(429, headers={'Retry-After': '3600'})\n"
        "async def _plan_of(org_id):\n"
        '    """The plan."""\n'
        "    return await current_plan(org_id, PLANS, db=get_db())\n"
    )
    whats = sorted(c.what for c in copies_in(source, "x.py"))
    assert whats == sorted(
        [
            "org id helper _org_id",
            "helper _usernames",
            "month window by .replace(day=1)",
            'comparison with "reject"',
            "hand-written retry-after",
            "plan wrapper _plan_of",
        ]
    ), whats
    clean = (
        "def handler(request):\n    return require_org_id()\n"
        "async def page(org_id):\n"
        "    plan = await current_plan(org_id, PLANS)\n"
        "    return plan.name\n"
    )
    assert copies_in(clean, "y.py") == []
