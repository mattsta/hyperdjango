"""Gate: a request's cookies are read by the one parser, the session cookie
under the one name.

WebSocket session authentication was implemented three times with three
cookie parsers: ``@ws_authenticated`` split the Cookie header on ``;`` and
looked for the literal ``"sessionid"``, ``guard_websocket`` and the upgrade
guard split it again under ``SessionAuth.cookie_name``, and ``ws.cookies``
went through ``native.parse_cookies``. Renaming the cookie
(``SESSION_COOKIE_NAME``) kept HTTP and the upgrade guard working and closed
every ``@ws_authenticated`` socket 4001. A semicolon split also skips the
percent-decoding and the UTF-8 rule the native parser applies, so a cookie
read that way can mean something else than the HTTP path reads.

Now: a Cookie header is parsed by ``hyperdjango.native.parse_cookies`` (what
``Request.cookies``, ``ws.cookies`` and ``websocket.handshake_cookies`` read
through), and the session cookie is found by ``SessionAuth.session_cookie``
under ``SessionAuth.cookie_name``.

Refused in ``hyperdjango/`` and ``services/``:

* a function that names the ``Cookie`` header (a string constant ``cookie``,
  any case) and splits something on ``";"`` -- a hand-written cookie parser;
* the string ``"sessionid"`` anywhere but ``hyperdjango/conf.py`` (the
  setting's default): the session cookie's name is a setting, not a literal.

The behaviour (a renamed cookie authenticates on every WebSocket path) is
proven by ``scripts/test_ws_session_cookie_name.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")

#: Where the session cookie's default name is declared.
_SETTING_OWNER = "hyperdjango/conf.py"

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _splits_on_semicolon(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"split", "rsplit"}
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == ";"
    )


def _names_cookie_header(node: ast.AST) -> bool:
    """An expression that reads the request's ``Cookie`` header: it holds
    the string ``cookie`` (any case) -- ``headers.get("cookie")``,
    ``headers["Cookie"]``."""
    return any(
        isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and n.value.lower() == "cookie"
        for n in ast.walk(node)
    )


def _cookie_word(name: str) -> bool:
    """An identifier about the request's cookies (not a Set-Cookie line)."""
    lowered = name.lower()
    return (
        "cookie" in lowered
        and "set_cookie" not in lowered
        and "setcookie" not in lowered
    )


def violations_in(source: str, label: str) -> list[str]:
    """Every hand-written Cookie-header split and ``"sessionid"`` literal.

    A ``.split(";")`` is a cookie parser when what it splits is the Cookie
    header read in place, a name assigned from it (or named for cookies) in
    the same function, or anything at all inside a function named for
    cookies.
    """
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for scope in ast.walk(tree):
        if not isinstance(scope, _SCOPES):
            continue
        nodes = list(ast.walk(scope))
        where = "lambda" if isinstance(scope, ast.Lambda) else scope.name
        # A function that reads a response's Set-Cookie lines (a test
        # client's jar) is about the cookies a server SET, not a request's.
        reads_set_cookie = any(
            isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and n.value.lower() == "set-cookie"
            for n in nodes
        )
        cookie_scope = _cookie_word(where) and not reads_set_cookie
        from_header = {
            target.id
            for n in nodes
            if isinstance(n, ast.Assign) and _names_cookie_header(n.value)
            for target in n.targets
            if isinstance(target, ast.Name)
        }
        for n in nodes:
            if not _splits_on_semicolon(n):
                continue
            receiver = n.func.value
            if (
                cookie_scope
                or _names_cookie_header(receiver)
                or (
                    isinstance(receiver, ast.Name)
                    and (receiver.id in from_header or _cookie_word(receiver.id))
                )
            ):
                found.append(
                    f"{label}:{n.lineno}: Cookie header split on ';' in {where}"
                )
    if label != _SETTING_OWNER:
        found += [
            f"{label}:{n.lineno}: the literal 'sessionid' (read SessionAuth.cookie_name)"
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and n.value == "sessionid"
        ]
    # One scope nested in another is walked twice; a site is one finding.
    return sorted(set(found))


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, str(path.relative_to(REPO_ROOT)))
    return out


def test_the_gate_refuses_a_hand_written_cookie_parser() -> None:
    """The detector, on planted source."""
    split = (
        "def session(ws):\n"
        "    for part in ws.headers.get('cookie', '').split(';'):\n"
        "        name, _, value = part.partition('=')\n"
    )
    assert violations_in(split, "a.py"), "a semicolon split of the Cookie header"
    literal = "def name(ws, cookie_name='sessionid'):\n    return cookie_name\n"
    assert violations_in(literal, "b.py"), "the literal session cookie name"
    assert not violations_in(literal, _SETTING_OWNER)
    set_cookie = (
        "def jar(resp):\n    return resp.headers.get('set-cookie', '').split(';')[0]\n"
    )
    assert not violations_in(set_cookie, "c.py"), (
        "a Set-Cookie line is not a Cookie header"
    )
    content_type = "def ct(h):\n    return h.get('content-type', '').split(';')[0]\n"
    assert not violations_in(content_type, "d.py")
    helper = (
        "def _parse_cookie(header, name):\n"
        "    for part in header.split(';'):\n"
        "        pass\n"
    )
    assert violations_in(helper, "e.py"), "a function named for cookies"
    named = "def f(cookie_header):\n    return cookie_header.split(';')\n"
    assert violations_in(named, "f.py"), "a value named for cookies"


def test_cookies_are_read_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} hand-written cookie read(s). Parse a Cookie header with "
        "hyperdjango.native.parse_cookies (request.cookies / ws.cookies / "
        "websocket.handshake_cookies) and find the session cookie with "
        "SessionAuth.session_cookie:\n" + "\n".join(found)
    )
