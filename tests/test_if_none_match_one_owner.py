"""Gate: If-None-Match is read by one owner, ``cachecontrol.not_modified``.

Five readers of the header answered three ways: ``response`` and ``app``
(identical copies, one documented as a copy kept to dodge an import cycle)
split the list and handled weak tags and ``*``; ``rest.CacheableMixin`` split
it but never honoured ``*``; ``syndication`` compared the whole header to
the ETag, so a client sending two tags or a weak one never got a 304; and
``staticfiles`` tested for a substring, so ``"1"`` matched ``"12"``.

``hyperdjango.cachecontrol.not_modified(headers, etag)`` is now the one
reader (RFC 9110 §13.1.2): ``*``, a member list read tag by tag (a quoted tag
may hold a comma), weak comparison with ``W/`` ignored on both sides. Refused
in ``hyperdjango/`` and ``services/`` (their test directories aside), with
no allowlist: a string literal naming the header anywhere but
``hyperdjango/cachecontrol.py``. At runtime: the comparison's every rule.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from hyperdjango.cachecontrol import IF_NONE_MATCH, not_modified

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/cachecontrol.py"


def header_reads_in(source: str, label: str) -> list[str]:
    """Every string literal in ``source`` that names the If-None-Match header."""
    return [
        f"{label}:{node.lineno}: {node.value!r}"
        for node in ast.walk(ast.parse(source, filename=label))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.strip().lower() == IF_NONE_MATCH
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            label = str(path.relative_to(REPO_ROOT))
            if label == OWNER or _TEST_DIRS & set(path.relative_to(REPO_ROOT).parts):
                continue
            source = read_source(path)
            if source is not None:
                found += header_reads_in(source, label)
    return found


def test_the_gate_finds_a_reader() -> None:
    assert header_reads_in('h = request.headers.get("if-none-match")\n', "a.py")
    assert header_reads_in('h = headers["If-None-Match"]\n', "b.py")
    assert not header_reads_in('"""Honours If-None-Match."""\n', "c.py")


def test_the_owner_reads_it() -> None:
    source = read_source(REPO_ROOT / OWNER)
    assert source is not None
    assert header_reads_in(source, OWNER), "the owner names the header"


def test_if_none_match_is_read_only_by_its_owner() -> None:
    found = _scan()
    assert not found, (
        "If-None-Match read outside hyperdjango.cachecontrol -- ask "
        "not_modified(request.headers, etag), the one RFC 9110 reader:\n"
        + "\n".join(found)
    )


@pytest.mark.parametrize(
    ("sent", "etag", "matched"),
    [
        ('"abc"', '"abc"', True),
        ("*", '"abc"', True),
        (" * ", 'W/"abc"', True),
        ('"x", "abc"', '"abc"', True),
        ('"x","abc"', '"abc"', True),
        ('W/"abc"', '"abc"', True),
        ('"abc"', 'W/"abc"', True),
        ('W/"abc"', 'W/"abc"', True),
        ('"1"', '"12"', False),
        ('"12"', '"1"', False),
        ('"a,b"', '"a,b"', True),
        ('"a,b"', '"a"', False),
        ('"x", "y"', '"abc"', False),
        ("", '"abc"', False),
        ("abc", '"abc"', False),
        ('"abc', '"abc"', False),
        ('"x" junk "abc"', '"abc"', False),
    ],
)
def test_the_comparison(sent: str, etag: str, matched: bool) -> None:
    assert not_modified({IF_NONE_MATCH: sent}, etag) is matched


def test_no_header_is_no_match() -> None:
    assert not_modified({}, '"abc"') is False
