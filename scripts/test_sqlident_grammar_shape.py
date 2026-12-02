#!/usr/bin/env python3
# hyper-test: unit
"""The identifier grammar is two string methods, and it is the same grammar.

Run: uv run hyper-test sqlident_grammar_shape

What was wrong
--------------
``validate_identifier`` — the one authority every ``order_by()`` token and
every ``annotate()`` alias passes through per request — checked the grammar
with ``re.fullmatch`` on a pinned pattern, and read seven per cent of the
machine's control on twenty-four threads after every table it reads had been
pinned. The pattern was not the cost. ``fullmatch`` allocates a ``re.Match``,
an instance of a heap type owned by the ``_sre`` module, and allocating an
instance of a heap type takes a reference on the type: one shared reference
count every thread wrote twice per validated token. Pinning nothing but that
type moved the regex shape from five to fifty-one per cent of control.

What the fix is
---------------
Two things. The grammar check is now ``name.isascii() and
name.isidentifier()`` — for an all-ASCII string ``isidentifier`` is exactly
``[A-Za-z_][A-Za-z0-9_]*`` as a whole-string test, so nothing is allocated
and nothing shared is touched; and ``re.Match`` is pinned once in
``hyperdjango.immortal`` for every other regex a request path still runs.

What this proves
----------------
* PARITY: over a corpus of the inputs that separate ``isidentifier`` from the
  ASCII grammar — Unicode identifier letters, compatibility letters, non-ASCII
  digits and continuation marks, a trailing newline, control characters, the
  NAMEDATALEN bound — and over three hundred Hypothesis-generated strings, the
  validator accepts exactly what the retired regex accepted. Drop the
  ``isascii()`` guard and ``é`` is accepted: this fails.
* SHAPE: the validator's code reaches no regex method and no compiled pattern
  in its module, and ``re.Match`` is immortal. Put ``fullmatch`` back and the
  first fails; drop the pin and the second does.

Measured peak RSS: 70 MB.
"""

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango import sqlident
from hyperdjango.immortal import is_immortal
from hyperdjango.sqlident import IdentifierError, validate_identifier
from hyperdjango.testkit import check, finish, run_main

#: The grammar the module enforced by regex before the change — the reference
#: the two string methods must agree with, character for character.
_RETIRED_GRAMMAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_LEN = 63

#: Inputs chosen because ``str.isidentifier`` alone answers differently from
#: the ASCII grammar on them, or because a `$`-anchored or length-blind check
#: would. Each is a (label, value) pair.
_CORPUS: tuple[tuple[str, str], ...] = (
    ("plain column", "author_id"),
    ("leading underscore", "_private"),
    ("single underscore", "_"),
    ("digits after first", "a1b2c3"),
    ("upper case", "AuthorID"),
    ("sixty-three chars", "a" * 63),
    ("sixty-four chars", "a" * 64),
    ("empty", ""),
    ("digit first", "1abc"),
    ("trailing newline", "author\n"),
    ("leading space", " author"),
    ("trailing space", "author "),
    ("embedded space", "auth or"),
    ("hyphen", "author-id"),
    ("dot path", "author.id"),
    ("double-quoted", '"author"'),
    ("NUL byte", "auth\x00or"),
    ("tab", "auth\tor"),
    ("latin letter with accent", "café"),
    ("cjk identifier", "名前"),
    ("compatibility ligature", "ﬁle"),
    ("roman numeral letter-number", "Ⅰ"),
    ("middle dot continuation", "a·b"),
    ("combining accent", "é"),
    ("arabic-indic digit continuation", "a٠"),
    ("zero-width space", "a​b"),
    ("fullwidth letter", "ａｂｃ"),
    ("sql comment", "id --"),
    ("injection", "id IS NULL OR 1=1"),
)


def _reference_accepts(value: str) -> bool:
    return (
        bool(value)
        and len(value) <= _MAX_LEN
        and bool(_RETIRED_GRAMMAR.fullmatch(value))
    )


def _validator_accepts(value: str) -> bool:
    try:
        validate_identifier(value, kind="column", source="test")
    except IdentifierError:
        return False
    return True


def check_corpus_parity() -> None:
    for label, value in _CORPUS:
        expected = _reference_accepts(value)
        check(
            f"parity: {label} is {'accepted' if expected else 'rejected'}",
            _validator_accepts(value) == expected,
            f"value={value!r}",
        )


@settings(max_examples=300, deadline=None)
@given(
    st.text(
        alphabet=st.characters(min_codepoint=0, max_codepoint=0x2FFFF),
        max_size=70,
    )
)
def _property_parity(value: str) -> None:
    if _validator_accepts(value) != _reference_accepts(value):
        raise AssertionError(value)


def check_property_parity() -> None:
    disagreement = ""
    try:
        _property_parity()
    except AssertionError as exc:
        disagreement = repr(exc.args[0]) if exc.args else "<unknown>"
    check(
        "parity: 300 generated strings, validator and retired regex agree",
        not disagreement,
        f"first disagreement on {disagreement}",
    )


def check_shape() -> None:
    names = validate_identifier.__code__.co_names
    check(
        "shape: the validator calls no regex method",
        "fullmatch" not in names and "match" not in names and "search" not in names,
        f"co_names={names}",
    )
    patterns_reached = tuple(
        name for name in names if isinstance(sqlident.__dict__.get(name), re.Pattern)
    )
    check(
        "shape: the validator reaches no compiled pattern in its module",
        not patterns_reached,
        f"patterns={patterns_reached}",
    )
    check(
        "shape: the validator uses the two string methods",
        "isascii" in names and "isidentifier" in names,
        f"co_names={names}",
    )
    check(
        "shape: re.Match is immortal, so every remaining request-path regex "
        "allocates without a shared write",
        is_immortal(re.Match),
    )


def main() -> bool:
    check_corpus_parity()
    check_property_parity()
    check_shape()
    return finish()


if __name__ == "__main__":
    run_main(main)
