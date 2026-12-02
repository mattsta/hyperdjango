"""Gate: a value's canonical JSON -- and its content digest -- is written
once, in ``hyperdjango/canonical.py``.

Six functions turned a value into "the one byte string" whose SHA-256 names
it: ``jws.jcs`` (RFC 8785), ``jobs/dags.canonical_json`` (ASCII escapes),
hyperpager's rule-set ``canonical_bytes`` (UTF-8), marketplace's
``request_digest`` and ``prices_digest`` (NaN accepted) and the migration
snapshot's ``compute_checksum`` (spaces). Each was stable on its own; they
differed on key order for astral characters, float spelling (``1e+21`` /
``1e21``), non-ASCII text and NaN, so two components digesting "the same"
value could disagree.

The owner is :mod:`hyperdjango.canonical`: ``jcs`` (RFC 8785) and
``content_digest(value, length=)``.

Refused in ``hyperdjango/`` and ``services/`` (their test directories
aside): ``json.dumps(..., sort_keys=True, ...)`` -- a canonical writer of
its own -- except the writers below, which produce text that is not a
digest's input.
"""

from __future__ import annotations

import ast
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from hyperdjango.canonical import NotCanonical, content_digest, jcs
from hyperdjango.native._crypto import sha256_hex

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/canonical.py"

#: Sorted-key JSON that is not a digest's input, each with why.
NOT_A_DIGEST: frozendict[str, str] = frozendict(
    {
        "hyperdjango/models.py": (
            "a JSON column default's SQL literal in the emitted DDL: text the "
            "schema differ compares, not a digest"
        ),
        "hyperdjango/signing.py": (
            "a data token's body: the signed wire bytes the token engine "
            "decodes, not a digest"
        ),
    }
)


def _is_sorted_dumps(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "dumps"
        and any(
            keyword.arg == "sort_keys"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is True
            for keyword in node.keywords
        )
    )


def writers_in(source: str, label: str) -> list[str]:
    return [
        f"{label}:{node.lineno}: {ast.unparse(node)[:80]}"
        for node in ast.walk(ast.parse(source))
        if _is_sorted_dumps(node)
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT)
            label = str(rel)
            if label == OWNER or label in NOT_A_DIGEST or _TEST_DIRS & set(rel.parts):
                continue
            source = read_source(path)
            if source is not None:
                found += writers_in(source, label)
    return found


def test_the_gate_finds_a_canonical_writer() -> None:
    assert writers_in("json.dumps(v, sort_keys=True)\n", "a.py")
    assert writers_in(
        "_j.dumps(v, separators=(',', ':'), sort_keys=True, ensure_ascii=False)\n",
        "b.py",
    )
    assert not writers_in("json.dumps(v, separators=(',', ':'))\n", "c.py")


def test_every_exemption_is_still_needed() -> None:
    for label in NOT_A_DIGEST:
        source = read_source(REPO_ROOT / label)
        assert source is not None, f"{label} is gone; drop its exemption"
        assert writers_in(source, label), f"{label} writes none now; drop it"


def test_canonical_json_lives_only_in_the_owner() -> None:
    found = _scan()
    assert not found, (
        "a canonical JSON writer outside hyperdjango/canonical.py -- use "
        "jcs() or content_digest():\n" + "\n".join(found)
    )


def test_one_byte_string_per_value() -> None:
    a = {"b": [1, 2.5, None, True], "a": "é\U0001f600", "דּ": 1e21}
    b = {"דּ": 1e21, "a": "é\U0001f600", "b": [1, 2.5, None, True]}
    assert jcs(a) == jcs(b)
    assert jcs(a) == ('{"a":"é\U0001f600","b":[1,2.5,null,true],"דּ":1e+21}'.encode())
    assert content_digest(a) == sha256_hex(jcs(a))
    assert content_digest(a, length=16) == content_digest(b)[:16]


@pytest.mark.parametrize(
    "value",
    [2**53, float("nan"), float("inf"), Decimal("1.5"), {1: 2}, "\ud800", object()],
)
def test_no_canonical_form_is_refused_by_name(value: object) -> None:
    with pytest.raises(NotCanonical):
        jcs(value)  # type: ignore[arg-type]  # the refusals are the point


def test_a_digest_takes_every_integer_a_value_carries() -> None:
    # jcs refuses an integer an IEEE double cannot hold (a peer would read it
    # as one); a digest is compared only with its own kind, and a DAG node's
    # int64 argument must have one.
    assert content_digest({"n": 2**63 - 1}) != content_digest({"n": 2**63 - 2})
    assert content_digest({"n": 7}) == sha256_hex(jcs({"n": 7}))
    with pytest.raises(NotCanonical):
        jcs({"n": 2**63 - 1})
    with pytest.raises(NotCanonical):
        content_digest({"n": 10**5000})
