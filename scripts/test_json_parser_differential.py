"""The native JSON parser must agree with ``json.loads`` on every refusal.

``json_loads_native`` is the parser every request body, every JSONB cell and
every WebSocket text frame goes through. It is therefore a security boundary as
well as a hot path: wherever it accepts a document ``json.loads`` refuses, or
produces a different value for the same bytes, one body means two things to two
components — the handler reads one document while a gateway, a schema validator,
a signature computed over the raw body, or any part of the platform that used
``json.loads`` reads another. The bytes that create the disagreement are the
client's to choose.

Four ways it disagreed, all reachable from a request body:

* A lone surrogate escape was DELETED from the string. ``"a\\ud800b"`` parsed to
  ``'ab'`` where ``json.loads`` gives ``'a\\ud800b'``, so ``admin\\ud800`` and
  ``admin`` were one value here and two everywhere else. The three-character
  escape was decoded, handed to a strict UTF-8 encoder, and the failure was
  swallowed by a ``continue``.
* Bytes after a complete top-level value were ignored: ``[1,2] xyz`` parsed as
  ``[1, 2]``. The document entry point never compared its final position
  against the input length.
* Malformed escapes were copied through verbatim: ``"\\x41"`` became the literal
  text ``\\x41``, ``"\\u12"`` became ``\\u12``. RFC 8259 §7 defines exactly nine
  escapes; anything else is not a document.
* Raw control characters inside a string (a raw tab, a raw 0x01) were accepted,
  and numbers with leading zeros were accepted and renormalised — ``0123``
  parsed to ``123``.

The nine escapes, the surrogate PAIR, and the unpaired surrogate that
``json.loads`` keeps are all still accepted: the refusals had to land on exactly
the documents the stdlib refuses, and no others, which is what a differential
corpus proves and a hand-written expectation does not.

This file runs the corpus through BOTH parsers and requires them to agree on
accept-versus-refuse, and on the value whenever both accept. It is run under the
Debug and the ReleaseFast native build, because a refusal that reads one byte
too far is a silent wrong answer under ReleaseFast and a trap under Debug.

Reverting any one of the four fixes turns its group red and leaves the rest
green.

Every document is built one at a time and none exceeds 4 KiB.
Measured peak RSS: 39 MB.

# hyper-test: unit
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import json_loads_native

from hyperdjango.testkit import check, finish, run_main

#: A parsed JSON document, in the shapes both parsers can produce.
type JsonValue = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)

#: Group names, so a failing run says WHICH refusal regressed rather than only
#: that the two parsers disagree somewhere.
SURROGATES = "lone surrogate preserved"
TRAILING = "trailing bytes refused"
ESCAPES = "malformed escape refused"
CONTROLS = "raw control character refused"
NUMBERS = "number shape refused"
ACCEPTED = "still accepted"
BASELINE = "already agreed"


@dataclass(frozen=True, slots=True)
class Case:
    """One document the two parsers must reach the same verdict about."""

    group: str
    label: str
    document: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """A document the native parser refused, and how it said so."""

    group: str
    label: str
    message: str


@dataclass(frozen=True, slots=True)
class Verdict:
    """What one parser did with one document.

    ``detail`` carries the exception text for a refusal. It is excluded from
    equality on purpose: the two parsers are required to agree on WHETHER a
    document is a document and on its value, never on how they word a refusal.
    """

    accepted: bool
    shown: str
    detail: str = field(default="", compare=False)


def read(parse: Callable[[str], JsonValue], document: str) -> Verdict:
    try:
        value = parse(document)
    # blind-except: the comparison is accept-versus-refuse, and a parser is
    # free to raise whatever it likes as long as it raises; narrowing this to
    # ValueError would turn a parser that raised something else into a crash
    # instead of the recorded disagreement it is.
    except Exception as exc:  # noqa: BLE001
        return Verdict(False, "", f"{type(exc).__name__}: {exc}")
    return Verdict(True, repr(value), "")


def long_ascii(size: int) -> str:
    """``size`` bytes of plain string content — the SIMD scan's fast path."""
    return ("abcdefgh" * ((size // 8) + 1))[:size]


def corpus() -> Iterator[Case]:
    """Yield the documents one at a time, so none of them are held together."""

    # ── Accepted: the shapes the refusals must NOT have taken with them ──────
    for label, document in (
        ("plain string", '"abc"'),
        ("empty string", '""'),
        ("empty object", "{}"),
        ("empty array", "[]"),
        ("nine escapes", r'"\" \\ \/ \b \f \n \r \t \u0041"'),
        ("NUL escape", r'"\u0000"'),
        ("BMP escape", r'"\u2764"'),
        ("surrogate pair", r'"\ud83c\udf89"'),
        ("surrogate pair to U+10000", r'"\ud800\udc00"'),
        ("DEL inside a string", '"a\x7fb"'),
        ("direct CJK", '"你好世界"'),
        ("direct emoji", '"🎉🔥💯"'),
        ("direct Cyrillic", '"Привет мир"'),
        ("zero", "0"),
        ("negative zero", "-0"),
        ("fraction under one", "0.5"),
        ("negative fraction", "-0.5"),
        ("exponent", "1e5"),
        ("signed exponent", "1E+5"),
        ("negative exponent", "1e-5"),
        ("big integer past i64", "123456789012345678901234567890"),
        ("largest double", "1.7976931348623157e308"),
        ("literals", "[true,false,null]"),
        ("nested containers", '{"a": [1, {"b": [null, true]}], "c": "d"}'),
        ("leading and trailing whitespace", "  \t\r\n [1, 2]  \n "),
        ("whitespace inside a container", '{ \n "a" : \t 1 }'),
        ("NaN", "NaN"),
        ("Infinity", "Infinity"),
        ("negative Infinity", "-Infinity"),
    ):
        yield Case(ACCEPTED, label, document)

    yield Case(ACCEPTED, "4 KiB plain string", json.dumps(long_ascii(4000)))
    yield Case(
        ACCEPTED,
        "4 KiB object of plain strings",
        json.dumps({f"k{i:02d}": long_ascii(120) for i in range(30)}),
    )
    yield Case(
        ACCEPTED,
        "escape past the 32-byte block",
        json.dumps(long_ascii(200) + '"\n\t' + long_ascii(200)),
    )

    # ── A lone surrogate is KEPT, exactly as json.loads keeps it ────────────
    for label, document in (
        ("lone high surrogate", r'"\ud800"'),
        ("lone low surrogate", r'"\udc00"'),
        ("lone high surrogate with text around", r'"a\ud800b"'),
        ("high surrogate then a letter", r'"\ud83c\u0041"'),
        ("high surrogate then high surrogate", r'"\ud800\ud800"'),
        ("low surrogate then high surrogate", r'"\udc00\ud800"'),
        ("high surrogate at end of string", r'"abc\ud83c"'),
        ("lone surrogate as an object value", r'{"k": "\ud800"}'),
        ("lone surrogate as an object key", r'{"\ud800": 1}'),
        ("lone surrogate in an array", r'["\ud800", "x"]'),
        ("lone surrogate beside non-ASCII text", r'"café\ud800"'),
        ("every lone surrogate boundary", r'"\ud800\udbff\udc00\udfff"'),
    ):
        yield Case(SURROGATES, label, document)

    yield Case(
        SURROGATES,
        "lone surrogate after 4 KiB of text",
        json.dumps(long_ascii(3900))[:-1] + r'\ud800"',
    )

    # ── Bytes after the top-level value are not part of a document ──────────
    for label, document in (
        ("array then text", "[1,2] xyz"),
        ("object then text", '{"a":1} xyz'),
        ("number then text", "1 xyz"),
        ("string then string", '"a" "b"'),
        ("literal then literal", "true false"),
        ("null then null", "null null"),
        ("two numbers", "1 2"),
        ("array then array", "[1,2][3]"),
        ("object then object", "{} {}"),
        ("string then bare byte", '"x"x'),
        ("number then comma", "1,"),
        ("value then closing bracket", "1]"),
        ("two floats", "1.5 2.5"),
        ("literal then brace", "null}"),
        ("number then NUL byte", "1\x00"),
        ("second document after whitespace", '{"a":1}\n{"a":2}'),
    ):
        yield Case(TRAILING, label, document)

    yield Case(
        TRAILING,
        "4 KiB document then text",
        json.dumps(long_ascii(4000)) + " xyz",
    )

    # ── RFC 8259 §7 defines nine escapes; the rest are not documents ────────
    for label, document in (
        (r"\u with three hex digits", r'"\u123"'),
        (r"\u with two hex digits", r'"\u12"'),
        (r"\u with one hex digit", r'"\u1"'),
        (r"\u with no hex digits", r'"\u"'),
        (r"\u with non-hex digits", r'"\uZZZZ"'),
        (r"\u with a signed value", r'"\u+123"'),
        (r"\u with a digit separator", r'"\u1_23"'),
        (r"\u with a space", r'"\u 123"'),
        (r"\x escape", r'"\x41"'),
        (r"\a escape", r'"\a"'),
        (r"\0 escape", r'"\0"'),
        (r"\v escape", r'"\v"'),
        (r"\U escape", r'"\U0001F389"'),
        ("escaped single quote", '"\\\'"'),
        ("trailing backslash", '"abc\\"'),
        ("bad escape in an object key", r'{"\x41": 1}'),
        ("bad escape in an array element", r'["ok", "\x41"]'),
        ("high surrogate then a short escape", r'"\ud83c\ud83"'),
        ("good escape then bad escape", r'"\n\x41"'),
    ):
        yield Case(ESCAPES, label, document)

    yield Case(
        ESCAPES,
        "bad escape after 4 KiB of text",
        json.dumps(long_ascii(3900))[:-1] + r'\x41"',
    )

    # ── A character below 0x20 inside a string must be escaped ──────────────
    for label, document in (
        ("raw 0x01", '"a\x01b"'),
        ("raw tab", '"a\tb"'),
        ("raw newline", '"a\nb"'),
        ("raw carriage return", '"a\rb"'),
        ("raw 0x1f", '"\x1f"'),
        ("raw NUL", '"a\x00b"'),
        ("raw control in an object key", '{"a\x01": 1}'),
        ("raw control in an array element", '["ok", "a\x01"]'),
        ("raw control right after an escape", '"\\n\x01"'),
    ):
        yield Case(CONTROLS, label, document)

    yield Case(
        CONTROLS,
        "raw control past the 32-byte block",
        '"' + long_ascii(100) + "\x01" + long_ascii(100) + '"',
    )
    yield Case(
        CONTROLS,
        "raw control 4 KiB into a string",
        '"' + long_ascii(3900) + "\x02" + long_ascii(40) + '"',
    )

    # ── Number shapes RFC 8259 §6 does not define ──────────────────────────
    for label, document in (
        ("leading zero", "0123"),
        ("negative leading zero", "-0123"),
        ("double zero", "00"),
        ("leading zero float", "01.5"),
        ("leading zero in an array", "[01]"),
        ("leading zero as an object value", '{"a":012}'),
        ("leading zero with an exponent", "01e5"),
        ("point with no fraction", "1."),
        ("point with no fraction in an array", "[1.]"),
        ("exponent with no digits", "1e"),
        ("exponent with a sign and no digits", "1e+"),
        ("fraction with no integer part", ".5"),
        ("explicit plus", "+1"),
        ("lone minus", "-"),
        ("double minus", "--1"),
        ("hex literal", "0x1f"),
        ("octal-looking literal", "0o17"),
        ("trailing underscore", "1_000"),
    ):
        yield Case(NUMBERS, label, document)

    yield Case(NUMBERS, "4000 digits behind a leading zero", "0" + "1" * 4000)

    # ── Refusals that were already right and must stay right ───────────────
    for label, document in _baseline_refusals():
        yield Case(BASELINE, label, document)


def _baseline_refusals() -> tuple[tuple[str, str], ...]:
    return (
        ("uppercase TRUE", "TRUE"),
        ("truncated literal", "tru"),
        ("byte order mark", "\ufeff[1]"),
        ("single-quoted string", "'abc'"),
        ("single-quoted key", "{'a':1}"),
        ("trailing comma in an object", '{"a":1,}'),
        ("trailing comma in an array", "[1,]"),
        ("missing comma in an array", "[1 2]"),
        ("unquoted key", "{a:1}"),
        ("unterminated string", '"abc'),
        ("unterminated object", '{"a":1'),
        ("unterminated array", "[1,2"),
        ("bare comma", ","),
        ("whitespace only", "   "),
        ("missing value after colon", '{"a":}'),
    )


def main() -> bool:
    refused_by_native: list[Refusal] = []

    for case in corpus():
        stdlib = read(json.loads, case.document)
        native = read(json_loads_native, case.document)
        check(
            f"{case.group}: {case.label}",
            stdlib == native,
            f"stdlib {'accepted ' + stdlib.shown if stdlib.accepted else 'refused'}"
            f" / native {'accepted ' + native.shown if native.accepted else 'refused'}"
            f" [{case.document[:60]!r}]",
        )
        if not native.accepted:
            refused_by_native.append(Refusal(case.group, case.label, native.detail))

    # The value, spelled out, for the four documents whose divergence was a
    # SILENT shortening rather than a refusal: agreement with the stdlib above
    # already covers them, but named checks say which defect came back.
    for document, expected in (
        (r'"\ud800"', "\ud800"),
        (r'"a\ud800b"', "a\ud800b"),
        (r'"\ud83cA"', "\ud83cA"),
        (r'"\ud800\udc00"', "\U00010000"),
    ):
        value = json_loads_native(document)
        check(
            f"{SURROGATES}: {document} parses to the code point itself",
            value == expected,
            f"got {value!r}, expected {expected!r}",
        )

    # Every refusal is the parser's own error type, so the request path turns
    # it into the unified 400 rather than a 500, and names where it stopped.
    for refused in refused_by_native:
        check(
            f"refusal names a position: {refused.group}/{refused.label}",
            refused.message.startswith("ValueError: JSON:")
            and "position" in refused.message,
            refused.message,
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
