"""Validation gate: a route that needs a signed-in caller says so with a guard.

What was wrong. Services decided "signed in or not" by hand inside the
handler: full_stack's ``_require_auth`` / ``_get_current_user`` (a database
read per request to learn what the session already said), hyperai's and
org_saas's ``/api/me``, org_saas's dashboard and onboarding pages —
``if user is None or not user.is_authenticated: raise HTTPException(401)`` or
``return Response.redirect("/login")``. A hand check is invisible to the
guard machinery: no ``hyperdjango_guard_denials_total`` count, no security
log entry, nothing for OpenAPI to describe, and a copy per handler to get
wrong. ``@guard(Require.authenticated())`` is that check (with
``redirect_url=`` for a page).

What this holds, over every module under ``services/``: no function — a
route, or a helper a route calls (hyperai's ``_actor_id`` re-checked sign-in
behind routes already guarded) — holds an ``if`` that tests
``.is_authenticated`` and whose whole branch is a 401 (``HTTPException(401)``
or ``status=401``, ``Response.error(401)``, ``Response(status=401)``) or a
``Response.redirect`` — the shape of a guard written by hand. A handler that reads ``is_authenticated`` to choose
WHAT to show (a signed-in and an anonymous view of one page) is not refused.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

_SERVICES = _ROOT / "services"

_ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "route"})


def _is_route(func: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    for decorator in func.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr in _ROUTE_METHODS:
            return True
    return False


def _tests_authentication(test: ast.expr) -> bool:
    return any(
        isinstance(n, ast.Attribute) and n.attr == "is_authenticated"
        for n in ast.walk(test)
    )


def _status_is_401(call: ast.Call) -> bool:
    """The call states 401 — as its first argument, or as ``status=`` /
    ``status_code=``."""
    first = call.args[0] if call.args else None
    if isinstance(first, ast.Constant) and first.value == 401:
        return True
    return any(
        kw.arg in ("status", "status_code")
        and isinstance(kw.value, ast.Constant)
        and kw.value.value == 401
        for kw in call.keywords
    )


def _is_refusal(stmt: ast.stmt) -> bool:
    """A 401 raised (``HTTPException``) or answered (``Response.error``,
    ``Response(status=401)``), or a redirect returned."""
    if isinstance(stmt, ast.Raise) and isinstance(stmt.exc, ast.Call):
        func = stmt.exc.func
        name = func.id if isinstance(func, ast.Name) else ""
        return name == "HTTPException" and _status_is_401(stmt.exc)
    if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        if isinstance(func, ast.Attribute) and func.attr == "redirect":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "error":
            return _status_is_401(stmt.value)
        if isinstance(func, ast.Name) and func.id == "Response":
            return _status_is_401(stmt.value)
    return False


def hand_guards(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        for stmt in ast.walk(node):
            if (
                isinstance(stmt, ast.If)
                and _tests_authentication(stmt.test)
                and len(stmt.body) == 1
                and _is_refusal(stmt.body[0])
            ):
                found.append((stmt.lineno, node.name))
    return found


def test_no_route_writes_its_own_sign_in_check() -> None:
    offenders = []
    tracked = repo_files(_ROOT)
    for path in sorted(shipped(_SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        tree = ast.parse(source, filename=str(path))
        offenders += [
            f"{path.relative_to(_ROOT)}:{line}: {name}"
            for line, name in hand_guards(tree)
        ]
    assert not offenders, (
        "a route that needs a signed-in caller declares "
        "@guard(Require.authenticated(...)):\n" + "\n".join(offenders)
    )


def test_the_detector() -> None:
    tree = ast.parse(
        '@app.get("/me")\n'
        "async def me(request):\n"
        "    if request.user is None or not request.user.is_authenticated:\n"
        "        raise HTTPException(401, 'Login required')\n"
        '@app.get("/")\n'
        "async def page(request):\n"
        "    if not request.user.is_authenticated:\n"
        "        return Response.redirect('/login')\n"
        '@app.get("/home")\n'
        "async def home(request):\n"
        "    if request.user.is_authenticated:\n"
        "        return render('member.html')\n"
        "    return render('visitor.html')\n"
        "def helper(request):\n"
        "    if not request.user.is_authenticated:\n"
        "        raise HTTPException(401, 'x')\n"
    )
    assert [name for _, name in hand_guards(tree)] == ["me", "page", "helper"]
