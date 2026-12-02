"""Gate: a service handler that answers htmx differently says it varies.

A handler that returns a fragment to htmx (``HX-Request: true``) and a page or
redirect to everything else answers one URL two ways. Unless every response
it returns carries ``Vary: HX-Request``, a cache keyed by URL stores one and
serves it for the other — the fragment as the page. Three services branched
on the header by hand and none said so.

The scan walks every module under ``services/`` and refuses a hand read of
the header (``headers.get("hx-request")`` in any case) — the branch is
``hyperdjango.htmx.is_htmx(request)`` — and a function that calls
``is_htmx`` without the ``@vary_on_htmx`` decorator.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_SERVICES = REPO_ROOT / "services"


def _own_nodes(fn: ast.AST) -> list[ast.AST]:
    """``fn``'s body, not the bodies of functions defined inside it: a route
    installer that defines a decorated handler does not itself branch."""
    found: list[ast.AST] = []
    pending = list(ast.iter_child_nodes(fn))
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef | ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))
    return found


def _calls(node: ast.AST, name: str) -> bool:
    for inner in _own_nodes(node):
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        if (isinstance(func, ast.Name) and func.id == name) or (
            isinstance(func, ast.Attribute) and func.attr == name
        ):
            return True
    return False


def _decorated_with(fn: ast.AsyncFunctionDef | ast.FunctionDef, name: str) -> bool:
    for deco in fn.decorator_list:
        target = deco.func if isinstance(deco, ast.Call) else deco
        if (isinstance(target, ast.Name) and target.id == name) or (
            isinstance(target, ast.Attribute) and target.attr == name
        ):
            return True
    return False


def _hand_reads(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if first.value.lower() == "hx-request":
                lines.append(node.lineno)
    return lines


def _undeclared_branches(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            if _calls(node, "is_htmx") and not _decorated_with(node, "vary_on_htmx"):
                lines.append(node.lineno)
    return lines


def _scan() -> list[str]:
    found: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        tree = ast.parse(source)
        rel = path.relative_to(REPO_ROOT).as_posix()
        found += [f"{rel}:{n} reads HX-Request by hand" for n in _hand_reads(tree)]
        found += [
            f"{rel}:{n} branches on is_htmx without @vary_on_htmx"
            for n in _undeclared_branches(tree)
        ]
    return found


def test_the_scan_recognises_both_shapes() -> None:
    source = (
        "async def a(request):\n"
        "    if request.headers.get('HX-Request'):\n"
        "        pass\n"
        "async def b(request):\n"
        "    return is_htmx(request)\n"
        "@vary_on_htmx\n"
        "async def c(request):\n"
        "    return is_htmx(request)\n"
        "def install(app):\n"
        "    @vary_on_htmx\n"
        "    async def d(request):\n"
        "        return is_htmx(request)\n"
        "    async def e(request):\n"
        "        return is_htmx(request)\n"
    )
    tree = ast.parse(source)
    assert _hand_reads(tree) == [2]
    # The installer is not flagged for the handlers it defines; its
    # undecorated handler is.
    assert _undeclared_branches(tree) == [4, 13]


def test_service_htmx_branches_declare_their_vary() -> None:
    offenders = _scan()
    assert offenders == [], (
        "branch on hyperdjango.htmx.is_htmx(request) and decorate the handler "
        "with @vary_on_htmx, so a cache never serves the fragment as the page:\n"
        + "\n".join(offenders)
    )
