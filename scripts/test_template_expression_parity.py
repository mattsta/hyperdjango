"""An expression is read whole, a prefixed integer is its value, a float is written as Python writes it.

# hyper-test: unit

Run: uv run hyper-test template_expression_parity

What was wrong
--------------
Three silent wrong values, each against the reference implementation (Jinja2):

* **The parser dropped what it did not read.** ``parseExpressionFull`` ran the
  descent and returned, with no check that the tokens were used up. The descent
  stops at the first token no rule wants, so the rest of the expression simply
  vanished: ``{{ 1 foo }}`` and ``{{ 1abc }}`` rendered ``1``, ``{{ -1 2 }}``
  rendered ``-1``. Jinja2 refuses all of them (``expected token 'end of print
  statement'``). The statement tags had the same defect in text form: each was
  split on its keywords and read only as far as it needed, so ``{% endfor foo
  %}``, ``{% else foo %}``, ``{% macro m(a) foo %}``, ``{% call m() foo %}`` and
  ``{% include "x" foo %}`` compiled; ``{% with y = 1 2 %}`` bound nothing,
  because a binding's value was only parsed at render, where the failure was
  swallowed; ``{% macro m(a=[1, 2]) %}`` split its parameters on every comma
  and defaulted ``a`` to ``[1``; ``{% include ".icons/" ~ icon %}`` included the
  directory ``.icons/``. Around those: a missing operand became an invented
  empty string (``{{ 1 + }}``), ``{{ x | }}`` was a filter named ``""``,
  ``{{ x is }}`` a test named after the end of input, a character no rule reads
  (``$``, ``@``) was skipped, ``items[0:1 2]`` glued the bound into ``[0:12]``,
  and an unclosed string lost its last character (``{{ 'abc }}`` → ``ab``) or,
  as a lone quote, sliced past its own start and aborted the process under the
  Debug and ReleaseSafe builds.
* **``0x10``, ``0o17``, ``0b11`` were zero.** The lexer had no prefixed forms:
  ``0`` was an integer and ``x10`` a name the parser then dropped. Jinja2
  renders 16, 15 and 3.
* **A whole-valued float lost its ``.0``.** ``writeValue`` wrote floats with
  Zig's ``{d}``, so ``{{ 3.0 }}``, ``{{ 10 / 2 }}`` and ``{{ x|round }}``
  rendered like integers, ``1e16`` as seventeen digits, ``1e-05`` as
  ``0.00001`` and ``-0.0`` as ``-0``. Jinja2 writes Python's ``str(float)``. A
  float literal passed to a macro was written back to text the same way, so
  ``m(3.0)`` received the INTEGER 3.

What this proves
----------------
* Every leftover-token form is refused, names the offset of the first token
  left over, and Jinja2 refuses it too; so is every statement-tag site the
  audit found (``if``/``elif``, ``for`` and its filter, ``set`` and the block
  ``set``, ``with``, ``include`` and its bindings, ``extends``, ``macro``
  parameters and defaults, ``call`` and its arguments, ``do``, ``import``,
  ``from``, ``block``/``endblock``, end tags, slice bounds, filter and test
  names and arguments).
* What the reference accepts still renders what it renders: a bare tuple
  (``{{ 1, 2 }}``, ``{% set x = 1, 2 %}``, ``{% for x in 1, 2 %}``), ``()``,
  ``x is divisibleby 3``, ``(a, b)`` loop targets, a string-led include
  expression, a macro default holding a comma.
* Prefixed integers are exact against Jinja2 in both cases and with ``_``,
  through i64's edge into the wide-integer path; a separator in the wrong
  place is refused with its offset, and an invalid digit is left over and
  refused as the reference refuses it.
* Floats render byte-identical to Jinja2 over a corpus of whole, fractional,
  exponent, huge, tiny and signed values, ``inf``, ``nan`` and ``-0.0``, as
  literals, as context values and through filters; and 20 000 floats drawn from
  random bit patterns render exactly as ``repr``.
* The corrected values survive the bytecode cache.
* Hostile lengths — 100 KB of leftover tokens, of hex digits, of separators,
  an unclosed 100 KB string, 100 KB of slice parts — are refused with a
  position or rendered exactly, under the Debug build as well as the release
  one.

Reverting any one fix fails this: without the end-of-expression check
``{{ 1 foo }}`` renders ``1``; without the prefixed lexer ``{{ 0x10 }}`` is
refused for its leftover ``x10`` (and renders ``0`` with the check reverted
too); without the float writer ``{{ 3.0 }}`` renders ``3``.

Memory: the widest input is one template source of about 100 KB, or one list of
20 000 floats, built one at a time. The run JSON records a peak RSS of 84 MB
for this file under the Debug build and less than 40 MB under ReleaseFast.
"""

import math
import random
import struct

import jinja2
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)

from hyperdjango.templating import TemplateEngine, _fnv1a_64
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The widest input here is about 100 KB of source or 20 000 floats.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

#: The hostile inputs' length, in characters.
HOSTILE_LENGTH = 100_000

#: How many random doubles the repr corpus draws.
RANDOM_FLOATS = 20_000

cap_own_data(SELF_DATA_BUDGET_BYTES)

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment(extensions=["jinja2.ext.do"])  # noqa: S701 - parity reference

CONTEXT: dict[str, object] = {
    "x": 1,
    "items": [1, 2, 3],
    "icon": "star",
    "f": 3.0,
    "fl": [1.0, 2.5],
    "neg_zero": -0.0,
    "big": 1e16,
    "tiny": 1e-05,
    "inf": math.inf,
    "nan": math.nan,
}

#: Print statements with tokens left over: (source, offset of the first one).
LEFTOVER: tuple[tuple[str, int], ...] = (
    ("{{ 1 foo }}", 2),
    ("{{ 1abc }}", 1),
    ("{{ x x }}", 2),
    ("{{ x|upper foo }}", 8),
    ("{{ x if x else 1 2 }}", 14),
    ("{{ 1 2 3 4 5 }}", 2),
    ("{{ -1 2 }}", 3),
    ("{{ not x y }}", 6),
    ("{{ x.y z }}", 4),
    ("{{ 1 ) }}", 2),
    ("{{ 1 ] }}", 2),
    ("{{ (1) 2 }}", 4),
    ("{{ 'a' x }}", 4),
    ("{{ 1.5 x }}", 4),
    ("{{ 0x }}", 1),
    ("{{ 0xg }}", 1),
    ("{{ 0b2 }}", 1),
    ("{{ 0o8 }}", 1),
    ("{{ 0b12 }}", 3),
)

#: Missing or misplaced pieces inside an expression: (source, offset).
INCOMPLETE: tuple[tuple[str, int], ...] = (
    ("{{ }}", 0),
    ("{{ 1 + }}", 3),
    ("{{ 1 if x else }}", 11),
    ("{{ x is }}", 4),
    ("{{ x | }}", 3),
    ("{{ x | 1 }}", 4),
    ("{{ x. }}", 2),
    ("{{ 3 is divisibleby(3 }}", 18),
    ("{{ 3 is divisibleby(3, 4) }}", 18),
    ("{{ items[0:1 2] }}", 10),
    ("{{ items[0:1:1:1] }}", 11),
)

#: Characters no rule reads: (source, offset).
UNEXPECTED_CHARACTER: tuple[tuple[str, int], ...] = (
    ("{{ 1 @ 2 }}", 2),
    ("{{ x $ }}", 2),
    ("{{ x ! }}", 2),
    ("{{ 1 ; }}", 2),
)

#: Statement tags with something the grammar does not allow, each refused here
#: and by Jinja2: (source, a fragment the message must contain).
STATEMENT_REFUSALS: tuple[tuple[str, str], ...] = (
    ("{% if x foo %}a{% endif %}", "offset 2 of the expression"),
    ("{% if x %}a{% elif x foo %}b{% endif %}", "offset 2 of the expression"),
    ("{% if x %}a{% else foo %}b{% endif %}", "'else' tag takes nothing"),
    ("{% if x %}a{% endif foo %}", "'endif' tag takes nothing"),
    ("{% for i in items foo %}{{ i }}{% endfor %}", "offset 6 of the expression"),
    ("{% for i in items if i foo %}{% endfor %}", "offset 2 of the expression"),
    ("{% for i in items %}{% endfor foo %}", "'endfor' tag takes nothing"),
    ("{% for 1 in items %}{% endfor %}", "'for' tag can only bind names"),
    ("{% for a b in items %}{% endfor %}", "'for' tag can only bind names"),
    ("{% set y = 1 2 %}", "offset 2 of the expression"),
    ("{% set 1 = 2 %}", "'set' tag can only bind names"),
    ("{% set a b = 2 %}", "'set' tag can only bind names"),
    ("{% set x foo %}a{% endset %}", "'set' tag captures into one name"),
    ("{% with y = 1 2 %}{{ y }}{% endwith %}", "offset 2 of the expression"),
    ("{% with y %}{{ y }}{% endwith %}", "'with' tag binding needs"),
    ("{% with 1 = 2 %}{% endwith %}", "'with' tag can only bind a name"),
    ("{% do x 2 %}", "offset 2 of the expression"),
    ("{% macro m(a=1 2) %}{% endmacro %}", "offset 2 of the expression"),
    ("{% macro m(a b) %}{% endmacro %}", "'macro' tag parameter must be a name"),
    ("{% macro m(a) foo %}{% endmacro %}", "'macro' tag takes nothing after"),
    ("{% macro m a %}{% endmacro %}", "'macro' tag takes a name"),
    (
        "{% macro m() %}{% endmacro %}{% call m() foo %}x{% endcall %}",
        "'call' tag takes nothing after",
    ),
    (
        "{% macro m(a) %}{% endmacro %}{% call m(1 2) %}x{% endcall %}",
        "offset 2 of the expression",
    ),
    ("{% include x foo %}", "offset 2 of the expression"),
    ('{% include "a.html" foo %}', "offset 9 of the expression"),
    ("{% extends x foo %}", "offset 2 of the expression"),
    ('{% extends "a.html" foo %}', "offset 9 of the expression"),
    ('{% import "x.html" as m foo %}', "'import' tag binds one name"),
    ('{% from "x.html" import a b %}', "'from' tag imports names only"),
    ("{% block a %}x{% endblock b %}", "'endblock' tag may repeat only"),
    ("{% block a b %}x{% endblock %}", "'block' tag takes one name"),
)

#: Tag sites the reference also reads, refused here only because this engine
#: does not support the form — loudly now, where they compiled to something
#: else before: (source, fragment).
UNSUPPORTED_REFUSALS: tuple[tuple[str, str], ...] = (
    ("{% set x | upper %}a{% endset %}", "'set' tag captures into one name"),
    (
        "{% macro m() %}{% endmacro %}{% call(u) m() %}x{% endcall %}",
        "caller parameters",
    ),
    ('{% from "x.html" import a as b %}', "'from' tag imports names only"),
)

#: Spellings the reference accepts, which must still render what it renders.
ACCEPTED: tuple[str, ...] = (
    "{{ 1, 2 }}",
    "{{ 1, }}",
    "{{ () }}",
    "{{ (1,) }}",
    "{% set t = 1, 2 %}{{ t }}",
    "{% set a, b = 1, 2 %}{{ a }}{{ b }}",
    "{% for v in 1, 2 %}{{ v }}{% endfor %}",
    "{% for (a, b) in [(1, 2)] %}{{ a }}{{ b }}{% endfor %}",
    "{% if 1, 2 %}y{% endif %}",
    "{{ 3 is divisibleby 3 }}",
    "{{ 4 is divisibleby(3) }}",
    "{{ x is sameas 1 }}",
    "{{ x is not none }}",
    "{{ items[:2] }}",
    "{{ items[1:] }}",
    "{{ items[::-1] }}",
    "{{ items[: 1 if x else 2] }}",
    "{{ items[:items|length] }}",
    "{{ items[:(x + 1)] }}",
    "{{ items[:items[0]] }}",
    "{{ 'abc'[1:] }}",
    "{{ items.0 }}",
    "{{ x.if }}",
    "{{ ',' if not x }}",
    "{{ 'a' 'b' }}",
    "{% macro m(a=[1, 2]) %}{{ a }}{% endmacro %}{{ m() }}",
    "{% macro m(a=f) %}{{ a }}{% endmacro %}{{ m() }}",
    "{% macro m(a, b) %}{{ a }}{{ b }}{{ caller() }}{% endmacro %}{% call m([1, 2], 'x,y') %}c{% endcall %}",
    "{% with y = 1, z = [2, 3] %}{{ y }}{{ z }}{% endwith %}",
    "{% block a %}x{% endblock a %}",
    "{{ café }}",
    "{{ 1\x0c+\x0b1 }}",
)

#: Prefixed integers the reference reads, as literals.
PREFIXED: tuple[str, ...] = (
    "0x10",
    "0X1F",
    "0xff",
    "0xFF",
    "0xDeadBeef",
    "0o17",
    "0O7",
    "0b11",
    "0B1",
    "0x_1",
    "0x1_0",
    "0b1_0_1",
    "0o_7_7",
    "0x0",
    "0b0",
    "0x1e5",
    "0x7FFFFFFFFFFFFFFF",
    "0x8000000000000000",
    "0xFFFFFFFFFFFFFFFF",
    "0x10000000000000000",
    "0xFFFFFFFFFFFFFFFFFFFF",
    "0b" + "1" * 64,
    "0b1" + "0" * 63,
    "0o" + "7" * 30,
)

#: Prefixed integers inside the grammar, compared with the reference.
PREFIXED_IN_CONTEXT: tuple[str, ...] = (
    "{{ 0x10 + 1 }}",
    "{{ -0x10 }}",
    "{{ 0xFFFFFFFFFFFFFFFF + 1 }}",
    "{{ 0x10 == 16 }}",
    "{{ [0x1, 0b10, 0o3]|sum }}",
    "{% set v = 0x10 %}{{ v * 2 }}",
    "{% if 0b101 is odd %}odd{% endif %}",
    "{{ items[0b1] }}",
    "{{ 0x1.real }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(0x10) }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(0x10000000000000000) }}",
)

#: Misplaced separators in a prefixed literal: (source, literal, underscore).
PREFIXED_MISPLACED: tuple[tuple[str, int, int], ...] = (
    ("{{ 0x1__0 }}", 0, 3),
    ("{{ 0x10_ }}", 0, 4),
    ("{{ 0b1_ }}", 0, 3),
    ("{{ 1 + 0o7_ }}", 4, 7),
)

#: Float literals, compared as text with the reference.
FLOAT_LITERALS: tuple[str, ...] = (
    "3.0",
    "0.0",
    "-0.0",
    "1000.0",
    "1.5",
    "0.1",
    "0.0001",
    "0.00001",
    "1e16",
    "1e15",
    "9999999999999998.0",
    "1e-05",
    "1e300",
    "1.7976931348623157e308",
    "5e-324",
    "2.2250738585072014e-308",
    "123456789.123",
    "1e22",
    "1e999",
    "1_000.5",
    "0.1 + 0.2",
    "10 / 2",
    "1 / 3",
    "2 ** 0.5",
    "1e300 * 1e300",
    "-(1e300 * 1e300)",
)

#: Floats through the grammar and the filters, compared with the reference.
FLOAT_IN_CONTEXT: tuple[str, ...] = (
    "{{ f }}",
    "{{ neg_zero }}",
    "{{ big }}",
    "{{ tiny }}",
    "{{ inf }}",
    "{{ -inf }}",
    "{{ nan }}",
    "{{ f|round }}",
    "{{ 2.567|round(2) }}",
    "{{ f|abs }}",
    "{{ f|float }}",
    "{{ 3|float }}",
    "{{ fl|first }}",
    "{{ fl|last }}",
    "{{ fl|max }}",
    "{{ fl|sum }}",
    "{{ fl|join(',') }}",
    "{{ f|string }}",
    "{{ f ~ '' }}",
    "{{ [f] }}",
    "{{ {'a': f} }}",
    "{{ undefined_name|default(3.0) }}",
    "{{ f|default(1) }}",
    "{{ f * 2 }}",
    "{{ f if x else 0 }}",
    "{% set v = f %}{{ v }}",
    "{% for v in fl %}{{ v }};{% endfor %}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(3.0) }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(1e16) }}",
    "{% macro m(a=3.0) %}{{ a }}{% endmacro %}{{ m() }}",
    "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(a=2.0) }}",
)


def _render(source: str, context: dict[str, object] | None = None) -> str:
    return ENGINE.render_string(source, CONTEXT if context is None else context)


def _refusal(source: str) -> str:
    """The refusal message for a template that must not compile, or ""."""
    try:
        _render(source)
    # blind-except: the engine raises RuntimeError for a compile failure and the
    # message text is the outcome under test, not the exception class.
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return ""


def _shown(source: str) -> str:
    """What the engine does with ``source``, for a failure's detail line."""
    message = _refusal(source)
    return (
        f"refused: {message[:200]}" if message else f"rendered {_render(source)[:60]!r}"
    )


def _reference(source: str) -> str:
    return JINJA.from_string(source).render(**CONTEXT)


def _reference_refuses(source: str) -> bool:
    try:
        _reference(source)
    # blind-except: any refusal from the reference is the outcome; which class
    # it chose is the reference's business.
    except Exception:  # noqa: BLE001
        return True
    return False


def test_leftover_tokens_are_refused_with_their_offset() -> None:
    """``{{ 1 foo }}`` names ``foo``'s offset; Jinja2 refuses it too."""
    for source, offset in LEFTOVER:
        message = _refusal(source)
        check(
            f"{source} is refused",
            "TemplateSyntaxError" in message,
            _shown(source),
        )
        check(
            f"{source} names offset {offset}",
            f"at offset {offset} of the expression" in message,
            message[:200],
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_incomplete_expressions_are_refused_with_their_offset() -> None:
    """A missing operand, name or bracket is named where it is missing."""
    for source, offset in INCOMPLETE:
        message = _refusal(source)
        check(f"{source} is refused", "TemplateSyntaxError" in message, _shown(source))
        check(
            f"{source} names offset {offset}",
            f"at offset {offset} of the expression" in message,
            message[:200],
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_unknown_characters_are_refused_with_their_offset() -> None:
    for source, offset in UNEXPECTED_CHARACTER:
        message = _refusal(source)
        check(
            f"{source} is refused for the character",
            f"unexpected character at offset {offset} " in message,
            _shown(source),
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_unclosed_strings_are_refused() -> None:
    """A lone quote no longer slices past its own start."""
    for source in ("{{ ' }}", "{{ 'abc }}", '{{ "a\\" }}', "{{ x ~ 'y }}"):
        message = _refusal(source)
        check(f"{source} is refused", "is never closed" in message, _shown(source))
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_statement_tag_sites_are_refused() -> None:
    """Every statement-tag site the audit found refuses what it used to drop."""
    for source, fragment in STATEMENT_REFUSALS:
        message = _refusal(source)
        check(f"{source} is refused", message != "", _shown(source))
        check(f"{source} says why", fragment in message, message[:200])
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))
    for source, fragment in UNSUPPORTED_REFUSALS:
        message = _refusal(source)
        check(
            f"{source} is refused, not compiled to something else",
            fragment in message,
            _shown(source),
        )


def test_accepted_forms_render_what_the_reference_renders() -> None:
    for source in ACCEPTED:
        text = "" if _refusal(source) else _render(source)
        check(
            f"{source} matches Jinja2",
            text == _reference(source),
            f"ours={_shown(source)} jinja2={_reference(source)!r}",
        )
    # `{% include %}` of a string-led expression is an expression, not the
    # string it starts with.
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    text = engine.render_string(
        "{% include 'part_' ~ which ~ '.html' ignore missing %}done",
        {"which": "b"},
    )
    check(
        "a string-led include expression compiles and resolves at render",
        text == "done",
        text,
    )


def test_prefixed_integers_are_their_value() -> None:
    for literal in PREFIXED:
        source = "{{ " + literal + " }}"
        want = str(int(literal, 0))
        text = _render(source) if not _refusal(source) else _shown(source)
        check(f"{literal} renders {want[:24]}", text == want, f"-> {text[:80]!r}")
        check(
            f"{literal} matches Jinja2",
            text == _reference(source),
            f"ours={text[:40]!r}",
        )
    for source in PREFIXED_IN_CONTEXT:
        text = _render(source) if not _refusal(source) else _shown(source)
        check(
            f"{source} matches Jinja2",
            text == _reference(source),
            f"ours={text[:80]!r} jinja2={_reference(source)!r}",
        )
    # Not a prefix: the reference reads the integer 0 and then the name.
    check(
        "0or 1 is 0 or 1, as in the reference",
        _render("{{ 0or 1 }}") == _reference("{{ 0or 1 }}"),
        _shown("{{ 0or 1 }}"),
    )


def test_misplaced_prefixed_separators_are_refused() -> None:
    for source, literal_at, underscore_at in PREFIXED_MISPLACED:
        message = _refusal(source)
        check(
            f"{source} is refused",
            "misplaced digit separator" in message,
            _shown(source),
        )
        check(
            f"{source} names the literal at {literal_at} and the _ at {underscore_at}",
            f"literal at offset {literal_at} " in message
            and f"separator at offset {underscore_at} " in message,
            message[:200],
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_floats_render_as_python_writes_them() -> None:
    for literal in FLOAT_LITERALS:
        source = "{{ " + literal + " }}"
        text = _render(source) if not _refusal(source) else _shown(source)
        check(
            f"{literal} matches Jinja2",
            text == _reference(source),
            f"ours={text!r} jinja2={_reference(source)!r}",
        )
    for source in FLOAT_IN_CONTEXT:
        text = _render(source) if not _refusal(source) else _shown(source)
        check(
            f"{source} matches Jinja2",
            text == _reference(source),
            f"ours={text!r} jinja2={_reference(source)!r}",
        )
    # `m(1e999)`: the reference writes `inf` into its generated code and fails
    # with a NameError; this engine passes the infinity it was given.
    text = _render("{% macro m(a) %}{{ a }}{% endmacro %}{{ m(1e999) }}")
    check("a macro called with 1e999 receives infinity", text == "inf", text)


def test_random_doubles_render_exactly_as_repr() -> None:
    """Twenty thousand doubles from random bit patterns, one render."""
    rng = random.Random(0x5EED)
    values: list[float] = []
    while len(values) < RANDOM_FLOATS:
        value = struct.unpack("<d", rng.getrandbits(64).to_bytes(8, "little"))[0]
        if not math.isnan(value):
            values.append(value)
    # Plus the decade edges where the layout switches between forms.
    for exp in range(-8, 24):
        for base in (1.0, 9.999999999999999, 1.0000000000000002):
            values.append(base * 10.0**exp)
            values.append(-base * 10.0**exp)
    text = _render("{% for v in vs %}{{ v }}\n{% endfor %}", {"vs": values})
    lines = text.split("\n")[:-1]
    mismatches = [
        (v, got) for v, got in zip(values, lines, strict=True) if got != repr(v)
    ]
    check(
        f"{len(values)} doubles render exactly as repr",
        not mismatches,
        f"{len(mismatches)} differ, first {mismatches[:3]!r}",
    )


def test_corrected_values_survive_the_bytecode_cache() -> None:
    cases: tuple[tuple[str, str], ...] = (
        ("{{ 0x10 }}", "16"),
        ("{{ 0xFFFFFFFFFFFFFFFFFFFF }}", str(0xFFFFFFFFFFFFFFFFFFFF)),
        ("{{ 3.0 }}", "3.0"),
        ("{{ 1, 2 }}", "(1, 2)"),
        ("{% macro m(a) %}{{ a }}{% endmacro %}{{ m(3.0) }}", "3.0"),
    )
    for source, want in cases:
        refused = _refusal(source)
        check(f"{source} compiles", refused == "", refused[:160])
        if refused:
            continue
        capsule = _template_compile(source, "<expression-parity>")
        artifact = _template_serialize(capsule, source)
        restored = _template_deserialize(artifact, _fnv1a_64(source.encode()))
        check(f"{source} deserializes", restored is not None)
        if restored is None:
            continue
        raw = _template_render(restored, {})
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        check(f"{source} renders {want} from the cache", text == want, f"-> {text!r}")


def test_hostile_lengths_refuse_or_render_exactly() -> None:
    """100 KB shapes: a position or the exact value, never a crash."""
    leftover = "1 " + "x " * (HOSTILE_LENGTH // 2)
    message = _refusal("{{ " + leftover + " }}")
    check(
        "100 KB of leftover names is refused at offset 2",
        "at offset 2 of the expression" in message,
        message[:200],
    )
    del leftover

    hex_digits = "0x" + "f" * HOSTILE_LENGTH
    message = _refusal("{{ " + hex_digits + " }}")
    check(
        "a 100 KB hex literal is refused as past what Python writes in decimal",
        "past what Python writes in decimal" in message and "offset 0 " in message,
        _shown("{{ " + hex_digits + " }}")[:200],
    )
    del hex_digits

    hex_wide = "0x" + "f" * 3000
    text = _render("{{ " + hex_wide + " }}")
    check(
        "a 3000-digit hex literal renders its exact value",
        text == str(int(hex_wide, 16)),
        text[:40],
    )
    del hex_wide

    separated = "0x" + "1_" * (HOSTILE_LENGTH // 2)
    message = _refusal("{{ " + separated + " }}")
    check(
        "100 KB of hex 1_ ending in _ is refused at the last underscore",
        f"separator at offset {len(separated) - 1} " in message,
        message[:200],
    )
    del separated

    unclosed = "'" + "a" * HOSTILE_LENGTH
    message = _refusal("{{ " + unclosed + " }}")
    check(
        "an unclosed 100 KB string is refused at offset 0",
        "string literal at offset 0 " in message,
        message[:200],
    )
    del unclosed

    slices = "items[" + ":" * (HOSTILE_LENGTH // 2) + "]"
    message = _refusal("{{ " + slices + " }}")
    check(
        "100 KB of slice colons is refused at the fourth part",
        "at offset 8 of the expression" in message,
        message[:200],
    )
    del slices

    unknown = "x" + " $" * (HOSTILE_LENGTH // 2)
    message = _refusal("{{ " + unknown + " }}")
    check(
        "100 KB of unknown characters is refused at the first",
        "unexpected character at offset 2 " in message,
        message[:200],
    )
    del unknown

    trailing_tuple = "1," * (HOSTILE_LENGTH // 2)
    text = _render("{{ (" + trailing_tuple + ")|length }}")
    check(
        "a 50 000-element tuple literal renders its length",
        text == str(HOSTILE_LENGTH // 2),
        text[:40],
    )
    del trailing_tuple


def main() -> bool:
    print("=" * 70)
    print("Template expression parity: whole expressions, prefixed integers, floats")
    print("=" * 70)
    test_leftover_tokens_are_refused_with_their_offset()
    test_incomplete_expressions_are_refused_with_their_offset()
    test_unknown_characters_are_refused_with_their_offset()
    test_unclosed_strings_are_refused()
    test_statement_tag_sites_are_refused()
    test_accepted_forms_render_what_the_reference_renders()
    test_prefixed_integers_are_their_value()
    test_misplaced_prefixed_separators_are_refused()
    test_floats_render_as_python_writes_them()
    test_random_doubles_render_exactly_as_repr()
    test_corrected_values_survive_the_bytecode_cache()
    test_hostile_lengths_refuse_or_render_exactly()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
