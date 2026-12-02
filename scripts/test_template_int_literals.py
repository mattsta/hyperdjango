"""An integer literal wider than the native type is the number it says, not zero.

# hyper-test: unit

Run: uv run hyper-test template_int_literals

What was wrong
--------------
The expression parser read an integer literal with ``parseInt(i64, …) catch 0``.
A literal that did not fit a signed 64-bit integer therefore became **zero**,
silently, and nothing anywhere said so: ``{{ 9223372036854775808 }}`` rendered
``0``, ``{{ 99999999999999999999 }}`` rendered ``0``, and
``{{ -9223372036854775808 }}`` — whose digits are 2**63, one past the positive
limit — rendered ``0`` as well.

The zero was not confined to the literal. It was the operand handed to every
expression built on it, so ``{{ 9223372036854775808 + 1 }}`` was ``1``,
``{{ 9223372036854775808 * 2 }}`` was ``0``, ``{{ 9223372036854775808 % 7 }}``
was ``0``, and ``{% if 9223372036854775808 > 9223372036854775807 %}`` took the
false branch. Jinja2 renders and computes every one of those exactly, because a
Python integer has no width. A snowflake id, a 2**64 mask, a hash constant or a
currency amount in the smallest unit written into a template came out as a
number that was wrong all the way down, with no error in the render, in the log
or in the compile.

What the fix is
---------------
The parser tries the native width first and keeps a literal that fits exactly
where it was. One that does not fit keeps its DIGITS instead, on a new
expression kind whose value is a Python integer built from them — the same
constant fold every other literal goes through, so a compiled template carries
one shared object and the render path only takes it. Arithmetic and comparison
already went through Python's number protocol on real objects, and the
comparison fast path that works in native ints declines a literal of this kind
rather than narrowing it, so every operation on one is Python's own.

Python is what decides whether a digit run is an integer at all: it refuses one
longer than ``sys.get_int_max_str_digits()`` (4300 by default). The parser asks
it while the literal's offset is still known, and turns a refusal into a
template that does not compile, naming the offset and the digit count. A leaf
that evaluated to nothing on every render would have been the same silence
again.

What this proves
----------------
* **Exact values.** ``2**63-1``, ``2**63``, ``2**64``, ``10**20``, ``-2**63``,
  ``-2**63-1`` and a three-hundred-digit literal each render their own digits,
  and each matches what Jinja2 renders for the same template.
* **Exact arithmetic.** ``+ 1``, ``* 2``, ``// 2``, ``% 7``, ``- ``, ``**`` and
  mixed arithmetic against a context value, each against Jinja2.
* **Exact comparison.** All six operators against the adjacent literal and
  against a context integer — the pair ``2**63`` and ``2**63-1`` is the one a
  double cannot separate, so a float-shaped comparison would fail here.
* **Filters and tags.** ``|int``, ``|string``, ``|abs``, ``|float``,
  ``{% if %}``, ``{% set %}``, a list literal, a macro argument, a filter
  argument, a dict value.
* **It survives the bytecode cache.** Compile, serialize, deserialize, render:
  the same digits. The cache format version is bumped, so an artifact written
  before this change is not read back into the zero it recorded.
* **Hostile lengths are refused, not answered wrongly.** A 100 KB digit run is
  refused with its offset and its digit count; so is one digit past the
  interpreter's own limit, while the literal exactly at the limit renders
  exactly. Jinja2 refuses the same ones. Under the Debug build as well as the
  release one, where Zig's safety checks trap what ReleaseFast accepts.
* **What the lexer takes matches the reference.** A leading zero on an integer
  is refused, as Jinja2 and Python refuse it (``{{ 007 }}``, and
  ``{{ 00009223372036854775808 }}`` in front of a wide literal). A sign is a
  unary operator and never part of the literal, which is why
  ``-9223372036854775808`` is the 2**63 case. An underscore between digits is a
  separator, so ``{{ 9_223_372_036_854_775_808 }}`` is 2**63 exactly — the
  separators are taken out before the digits reach either parse.
  ``scripts/test_template_number_lexer.py`` covers the lexer's own contract.

Reverting the fix fails this: put ``parseInt(i64, tok.value, 10) catch 0`` back
and the exact-value checks report ``0`` where the literal's own digits belong,
starting with ``9223372036854775808 renders 9223372036854775808``.

Memory: the widest input is one template source of about 100 KB, built one at a
time and dropped before the next. The run JSON records a peak RSS of 0.0 MB for
this file — it finishes inside the sampler's first tick.
"""

import sys

import jinja2
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)

from hyperdjango.templating import TemplateEngine, _fnv1a_64
from hyperdjango.testkit import check, finish, run_main

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data

#: Integers at and past the edges of the native width, plus one nobody could
#: hold in any fixed width at all.
CORPUS: tuple[str, ...] = (
    "9223372036854775807",  # 2**63 - 1, the widest that still fits
    "9223372036854775808",  # 2**63, the first that does not
    "9223372036854775809",
    "18446744073709551615",  # 2**64 - 1
    "18446744073709551616",  # 2**64
    "100000000000000000000",  # 10**20
    "99999999999999999999",
    "1" + "0" * 299,  # a three-hundred-digit literal
)

#: Written with a leading minus, which is a unary operator and not part of the
#: literal — so the DIGITS the parser sees are 2**63 and 2**63 + 1, both past
#: the positive limit even though the values are inside the negative one.
NEGATIVE: tuple[str, ...] = (
    "-9223372036854775808",  # -2**63, the most negative i64
    "-9223372036854775809",  # -2**63 - 1, one past it
    "-18446744073709551616",
)

#: Arithmetic whose result depends on the literal being its own value.
ARITHMETIC: tuple[str, ...] = (
    "9223372036854775808 + 1",
    "9223372036854775808 - 1",
    "9223372036854775808 * 2",
    "9223372036854775808 // 2",
    "9223372036854775808 % 7",
    "9223372036854775808 + 9223372036854775808",
    "-9223372036854775808 - 1",
    "2 ** 70",
    "18446744073709551616 // 4294967296",
    "100000000000000000000 - 99999999999999999999",
)

#: The one pair a double cannot tell apart: both round to the same f64.
ADJACENT: tuple[tuple[str, str], ...] = (
    ("9223372036854775808", "9223372036854775807"),
    ("18446744073709551616", "18446744073709551615"),
)

OPERATORS: tuple[str, ...] = ("==", "!=", "<", ">", "<=", ">=")

#: The literal 2**64 in every position an expression can hold a number.
IN_CONTEXT: tuple[tuple[str, str], ...] = (
    ("{{ 18446744073709551616 }}", "18446744073709551616"),
    ("{{ 18446744073709551616|int }}", "18446744073709551616"),
    ("{{ 18446744073709551616|string }}", "18446744073709551616"),
    ("{{ 18446744073709551616|abs }}", "18446744073709551616"),
    ("{{ -18446744073709551616|abs }}", "18446744073709551616"),
    ("{% set v = 18446744073709551616 %}{{ v }}", "18446744073709551616"),
    (
        "{% if 18446744073709551616 > 0 %}18446744073709551616{% endif %}",
        "18446744073709551616",
    ),
    ("{{ [18446744073709551616]|first }}", "18446744073709551616"),
    ("{{ [18446744073709551616, 1]|sum }}", "18446744073709551617"),
    ("{{ {'k': 18446744073709551616}['k'] }}", "18446744073709551616"),
    (
        "{% macro show(x) %}{{ x }}{% endmacro %}{{ show(18446744073709551616) }}",
        "18446744073709551616",
    ),
    (
        "{% macro show(x) %}{{ x }}{% endmacro %}{{ show(x=18446744073709551616) }}",
        "18446744073709551616",
    ),
    ("{{ [1, 2]|join(18446744073709551616) }}", "1184467440737095516162"),
    ("{{ none|default(18446744073709551616, true) }}", "18446744073709551616"),
)


def _render(source: str, context: dict[str, int] | None = None) -> str:
    return ENGINE.render_string(source, context or {})


def _reference(source: str, context: dict[str, int] | None = None) -> str:
    return JINJA.from_string(source).render(**(context or {}))


def _refusal(source: str) -> str:
    """The refusal message for a template that must not compile, or ""."""
    try:
        _render(source)
    # blind-except: the engine raises RuntimeError for a compile failure and the
    # message text is the outcome under test, not the exception class.
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return ""


def test_a_wide_literal_renders_its_own_digits() -> None:
    """Every literal in the corpus renders exactly, and matches the reference."""
    for literal in CORPUS + NEGATIVE:
        source = "{{ " + literal + " }}"
        text = _render(source)
        check(f"{literal} renders {literal}", text == literal, f"-> {text!r}")
        check(
            f"{literal} matches the reference",
            text == _reference(source),
            f"native={text!r} reference={_reference(source)!r}",
        )


def test_arithmetic_on_a_wide_literal_is_exact() -> None:
    """The literal is the operand, so the answer is Python's."""
    for expression in ARITHMETIC:
        source = "{{ " + expression + " }}"
        text = _render(source)
        want = _reference(source)
        check(f"{expression} = {want}", text == want, f"-> {text!r}")


def test_arithmetic_against_a_context_value_is_exact() -> None:
    """A wide literal and a context integer meet in the same number protocol."""
    context: dict[str, int] = {"n": 3, "big": 2**64}
    cases: tuple[str, ...] = (
        "18446744073709551616 + n",
        "n * 18446744073709551616",
        "18446744073709551616 // n",
        "big + 18446744073709551616",
        "big - 18446744073709551615",
    )
    for expression in cases:
        source = "{{ " + expression + " }}"
        text = _render(source, context)
        want = _reference(source, context)
        check(f"{expression} = {want}", text == want, f"-> {text!r}")


def test_comparison_separates_adjacent_wide_integers() -> None:
    """Both sides of each pair round to the same double; the answer must not."""
    for high, low in ADJACENT:
        for op in OPERATORS:
            source = (
                "{% if " + high + " " + op + " " + low + " %}yes{% else %}no{% endif %}"
            )
            text = _render(source)
            want = _reference(source)
            check(f"{high} {op} {low} is {want}", text == want, f"-> {text!r}")


def test_comparison_against_a_context_value_is_exact() -> None:
    """A context integer of the same magnitude compares exactly too."""
    context: dict[str, int] = {"n": 2**63}
    for op in OPERATORS:
        for literal in ("9223372036854775808", "9223372036854775807"):
            source = "{% if n " + op + " " + literal + " %}yes{% else %}no{% endif %}"
            text = _render(source, context)
            want = _reference(source, context)
            check(f"n {op} {literal} is {want}", text == want, f"-> {text!r}")


def test_a_wide_literal_works_everywhere_a_number_works() -> None:
    """Filters, tags, containers, macro arguments, filter arguments."""
    for source, expected in IN_CONTEXT:
        text = _render(source)
        check(f"{source}: {expected}", text == expected, f"-> {text!r}")


def test_a_wide_literal_survives_the_bytecode_cache() -> None:
    """Compile, serialize, deserialize, render: the same digits."""
    for literal in ("9223372036854775808", "100000000000000000000"):
        source = "{{ " + literal + " }} {{ " + literal + " + 1 }}"
        want = _render(source)
        capsule = _template_compile(source, "<int-literals>")
        artifact = _template_serialize(capsule, source)
        check(
            f"{literal} serializes",
            isinstance(artifact, bytes) and len(artifact) > 20,
            f"-> {type(artifact)}",
        )
        restored = _template_deserialize(artifact, _fnv1a_64(source.encode()))
        check(f"{literal} deserializes", restored is not None)
        if restored is None:
            continue
        raw = _template_render(restored, {})
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        check(
            f"{literal} renders the same from the cache",
            text == want,
            f"cached={text!r} fresh={want!r}",
        )


def test_the_interpreters_own_limit_is_where_a_literal_is_refused() -> None:
    """At the limit it renders exactly; one digit past it the template refuses."""
    limit = sys.get_int_max_str_digits()
    at_limit = "1" + "0" * (limit - 1)
    text = _render("{{ " + at_limit + " }}")
    check(
        f"a {limit}-digit literal renders exactly",
        text == at_limit,
        f"-> {text[:32]!r} (len {len(text)})",
    )
    del at_limit

    past_limit = "1" + "0" * limit
    message = _refusal("{{ " + past_limit + " }}")
    check(
        f"a {limit + 1}-digit literal is refused",
        "integer literal at offset" in message,
        message[:160],
    )
    check(
        "and the refusal names the digit count",
        f"is {limit + 1} digits long" in message,
        message[:200],
    )
    check(
        "and the reference refuses it too",
        _refusal_in_reference("{{ " + past_limit + " }}"),
    )
    del past_limit


def _refusal_in_reference(source: str) -> bool:
    try:
        JINJA.from_string(source).render()
    # blind-except: any refusal from the reference is the outcome; which class
    # it chose is the reference's business.
    except Exception:  # noqa: BLE001
        return True
    return False


def test_hostile_lengths_are_refused_with_their_position() -> None:
    """A hundred kilobytes of digits refuses, and says where and how many."""
    hostile = "9" * 100_000
    message = _refusal("{{ " + hostile + " }}")
    check(
        "a hundred-kilobyte digit run is refused",
        "integer literal at offset" in message,
        message[:160],
    )
    check(
        "and the message names the digit count",
        "is 100000 digits long" in message,
        message[:200],
    )
    check(
        "and it names the offset in the expression",
        "offset 0" in message,
        message[:200],
    )
    del hostile

    offset_hostile = "1 + " + "9" * 100_000
    message = _refusal("{{ " + offset_hostile + " }}")
    check(
        "a hostile literal further into the expression names its own offset",
        "offset 4" in message,
        message[:200],
    )
    del offset_hostile

    inside_tag = "{% if " + "7" * 100_000 + " %}x{% endif %}"
    message = _refusal(inside_tag)
    check(
        "a hostile literal inside a tag is refused as well",
        "integer literal at offset" in message,
        message[:160],
    )
    del inside_tag


def test_what_the_lexer_takes_matches_the_reference() -> None:
    """Leading zeros, a sign, an underscore: the lexer's side of a wide literal."""
    for source in ("{{ 007 }}", "{{ 00009223372036854775808 }}"):
        message = _refusal(source)
        check(
            f"{source}: a leading zero on an integer is refused",
            "has a leading zero" in message,
            message[:160] or "rendered " + repr(_render(source)),
        )
        check(
            f"{source}: and the reference refuses it too",
            _refusal_in_reference(source),
        )
    check(
        "a leading zero in front of a fraction is still decimal",
        _render("{{ 007.5 }}") == "7.5",
        _render("{{ 007.5 }}"),
    )
    check(
        "a sign is a unary operator, not part of the literal",
        _render("{{ - 9223372036854775808 }}") == "-9223372036854775808",
        _render("{{ - 9223372036854775808 }}"),
    )
    check(
        "an underscore separator is part of a number",
        _render("{{ 1_000 }}") == "1000",
        _render("{{ 1_000 }}"),
    )
    source = "{{ 9_223_372_036_854_775_808 }}"
    check(
        "separators in a wide literal keep its exact value",
        _render(source) == "9223372036854775808" == _reference(source),
        _render(source),
    )


def test_a_literal_that_fits_is_untouched() -> None:
    """The native path still answers for every width it always answered for."""
    plain: tuple[str, ...] = (
        "0",
        "1",
        "42",
        "1000000",
        "9223372036854775806",
        "9223372036854775807",
    )
    for literal in plain:
        source = "{{ " + literal + " }}"
        text = _render(source)
        check(f"{literal} still renders {literal}", text == literal, f"-> {text!r}")
    check(
        "a literal that fits is still an integer",
        _render("{% if 42 is integer %}yes{% else %}no{% endif %}") == "yes",
    )
    check(
        "and so is one that does not",
        _render("{% if 18446744073709551616 is integer %}yes{% else %}no{% endif %}")
        == "yes",
    )


def main() -> bool:
    print("=" * 70)
    print(
        f"Template integer literals past the native width ({sys.implementation.name})"
    )
    print("=" * 70)
    test_a_wide_literal_renders_its_own_digits()
    test_arithmetic_on_a_wide_literal_is_exact()
    test_arithmetic_against_a_context_value_is_exact()
    test_comparison_separates_adjacent_wide_integers()
    test_comparison_against_a_context_value_is_exact()
    test_a_wide_literal_works_everywhere_a_number_works()
    test_a_wide_literal_survives_the_bytecode_cache()
    test_the_interpreters_own_limit_is_where_a_literal_is_refused()
    test_hostile_lengths_are_refused_with_their_position()
    test_what_the_lexer_takes_matches_the_reference()
    test_a_literal_that_fits_is_untouched()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
