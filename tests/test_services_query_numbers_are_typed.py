"""Validation gate: a service reads a number from the query through a typed reader.

What was wrong. Services read query numbers by hand: hyperticket's ticket list
did ``int(request.GET.get("state_id"))`` (``?state_id=x`` was a 500, an id
past INT4 a bind error), multi_tenant's task list ``int(project_id)`` after
``project_id = request.query("project_id")``, hypermanager kept a private
bounded-int parser that turned garbage into 0. A query string is declared by
a model now (``hyperdjango.body.QueryParams``, read before the handler runs;
``read_query`` for a handler that answers its own refusal), and a single
number a handler reads itself goes through ``limits.bounded_int`` — both
refuse by name, bound the value, and accept ASCII digits only.

What this holds, over every module under ``services/``: no ``int(...)`` whose
argument is a request query read (``request.query(...)``,
``request.GET[...]`` / ``.get(...)``, ``request.query_params...``) or a name
the same function assigned from one.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

_SERVICES = _ROOT / "services"
_QUERY_ATTRS = frozenset({"GET", "query_params"})


def _is_query_read(node: ast.AST) -> bool:
    """``request.query(...)``, or anything read off ``request.GET`` /
    ``request.query_params`` (a subscript, a ``.get(...)``)."""
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "query"
            and isinstance(sub.func.value, ast.Name)
            and sub.func.value.id == "request"
        ):
            return True
        if (
            isinstance(sub, ast.Attribute)
            and sub.attr in _QUERY_ATTRS
            and isinstance(sub.value, ast.Name)
            and sub.value.id == "request"
        ):
            return True
    return False


def findings(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        tainted: set[str] = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Assign) and _is_query_read(node.value):
                tainted.update(t.id for t in node.targets if isinstance(t, ast.Name))
        for node in ast.walk(func):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "int"
                and node.args
            ):
                continue
            arg = node.args[0]
            if _is_query_read(arg) or (isinstance(arg, ast.Name) and arg.id in tainted):
                found.append((node.lineno, f"{func.name}(): int({ast.unparse(arg)})"))
    return found


def test_no_service_hand_parses_a_query_number() -> None:
    tracked = repo_files(_ROOT)
    offenders: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        offenders += [
            f"{rel}:{line}: {what}"
            for line, what in findings(ast.parse(source, filename=str(path)))
        ]
    assert not offenders, (
        "declare the query with hyperdjango.body.QueryParams, or read one number "
        "with limits.bounded_int:\n" + "\n".join(offenders)
    )


def test_the_detector_sees_each_shape() -> None:
    source = (
        "async def direct(request):\n"
        "    return int(request.query('limit'))\n"
        "async def via_get(request):\n"
        "    return int(request.GET.get('id', '0'))\n"
        "async def assigned(request):\n"
        "    raw = request.query('page', '1')\n"
        "    return int(raw)\n"
        "async def fine(request, q):\n"
        "    raw = request.path_params['id']\n"
        "    return int(raw) + int(q.limit)\n"
    )
    assert sorted(what for _, what in findings(ast.parse(source))) == [
        "assigned(): int(raw)",
        "direct(): int(request.query('limit'))",
        "via_get(): int(request.GET.get('id', '0'))",
    ]
