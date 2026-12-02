"""Gate: a job-admin write route answers JSON unless the caller asked for HTML.

``POST /api/schedules`` answered the schedules page's HTML fragment to every
caller, so an API client creating a schedule could not parse the answer. A
write route (POST/PATCH/DELETE) that renders a fragment must branch on
``format`` (``Format.HTML``) -- the page's htmx forms ask with
``?format=html`` -- and answer JSON otherwise.

``NOT_YET_CONVERGED`` names the write routes that still answer a fragment
whatever the caller asked; it is empty (schedule enable/disable/delete
answer their outcome JSON since the rest of finding B9) and stays so.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB_ADMIN = ROOT / "hyperdjango" / "jobs" / "web_admin.py"
WRITE_VERBS = frozenset({"post", "patch", "delete", "put"})
RENDERERS = frozenset(
    {"fragment", "schedules_table", "schedules_listing", "queues_table", "queue_row"}
)

#: Write routes still answering a fragment to every caller: shrink only.
NOT_YET_CONVERGED: frozenset[str] = frozenset()


def _write_routes() -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(WEB_ADMIN.read_text(encoding="utf-8"))
    routes: dict[str, ast.AsyncFunctionDef] = {}
    for node in ast.walk(tree):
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


def _renders(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id in RENDERERS
        for n in ast.walk(node)
    )


def _asks_format(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Attribute)
        and n.attr == "HTML"
        and isinstance(n.value, ast.Name)
        and n.value.id == "Format"
        for n in ast.walk(node)
    )


def test_a_write_route_answers_json_unless_html_was_asked() -> None:
    routes = _write_routes()
    assert routes, "no write routes found: the scan is broken"
    offenders = sorted(
        name
        for name, node in routes.items()
        if _renders(node) and not _asks_format(node) and name not in NOT_YET_CONVERGED
    )
    assert not offenders, (
        "a write route rendering a fragment answers JSON unless format=html "
        "was asked: " + ", ".join(offenders)
    )


def test_the_not_yet_converged_list_is_live() -> None:
    routes = _write_routes()
    stale = sorted(
        name
        for name in NOT_YET_CONVERGED
        if name not in routes
        or not _renders(routes[name])
        or _asks_format(routes[name])
    )
    assert not stale, f"converged (or gone): drop from NOT_YET_CONVERGED: {stale}"
