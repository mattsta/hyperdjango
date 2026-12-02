"""Gate: HTML is escaped by one function, the native ``html_escape``.

``forms._escape`` and ``admin/utils._escape_html`` were byte-identical
``.replace("&", "&amp;")...`` chains with nineteen call sites between them,
and the debug pages, the OpenAPI page, the password-reset mail and the Django
template bridge called the stdlib ``html.escape`` -- four spellings of the
one function the platform already has natively (SIMD, the template engine's
own). They agree today (``& < > " '``, the apostrophe as ``&#x27;``); a fix
or a change to one would not reach the others.

The owner is :func:`hyperdjango.native.html_escape`.

Refused in ``hyperdjango/`` and ``services/`` (their test directories
aside): a ``.replace("&", "&amp;")`` chain and any ``html.escape`` call,
except where the escape is not HTML's (listed with why).
"""

from __future__ import annotations

import ast
import html
import sys
from pathlib import Path

from hyperdjango.native import html_escape

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/native/__init__.py"

#: Escapes that are not HTML's, each with why.
NOT_HTML: frozendict[str, str] = frozendict(
    {
        "services/hyperpager/chat.py": (
            "Slack's mrkdwn escape: only & < > are entities there, and a "
            "quote escaped as &quot; would show literally in the message"
        ),
    }
)


def _is_amp_replace(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
        and len(node.args) == 2
        and all(isinstance(arg, ast.Constant) for arg in node.args)
        and [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
        == ["&", "&amp;"]
    )


def _is_stdlib_escape(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "escape"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in {"html", "_html", "_html_stdlib"}
    )


def escapers_in(source: str, label: str) -> list[str]:
    return [
        f"{label}:{node.lineno}: {ast.unparse(node)[:70]}"
        for node in ast.walk(ast.parse(source))
        if _is_amp_replace(node) or _is_stdlib_escape(node)
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT)
            label = str(rel)
            if label == OWNER or label in NOT_HTML or _TEST_DIRS & set(rel.parts):
                continue
            source = read_source(path)
            if source is not None:
                found += escapers_in(source, label)
    return found


def test_the_gate_finds_an_escaper() -> None:
    assert escapers_in('s.replace("&", "&amp;").replace("<", "&lt;")\n', "a.py")
    assert escapers_in("html.escape(s)\n", "b.py")
    assert escapers_in("_html.escape(s, quote=True)\n", "c.py")
    assert not escapers_in('s.replace("&", "and")\n', "d.py")


def test_every_exemption_is_still_needed() -> None:
    for label in NOT_HTML:
        source = read_source(REPO_ROOT / label)
        assert source is not None, f"{label} is gone; drop its exemption"
        assert escapers_in(source, label), f"{label} escapes nothing now; drop it"


def test_html_is_escaped_only_by_the_native_function() -> None:
    found = _scan()
    assert not found, (
        "an HTML escaper outside hyperdjango.native.html_escape:\n" + "\n".join(found)
    )


def test_the_native_escape_is_the_stdlib_one() -> None:
    for text in ("", "plain", "<a href=\"x\">'Tom' & Jerry</a>", "é\U0001f600<"):
        assert html_escape(text) == html.escape(text), text
