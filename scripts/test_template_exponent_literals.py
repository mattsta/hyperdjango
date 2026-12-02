"""A numeric literal may be written with an exponent, the way the reference writes one.

# hyper-test: unit

Run: uv run hyper-test template_exponent_literals

What was wrong
--------------
The expression lexer read digits, then an optional fraction, and stopped. An
exponent was not part of a number, so ``{{ 1e300 }}`` lexed as the integer 1
followed by the name ``e300`` and the template did not compile:
``RuntimeError: Failed to compile template``. Jinja2 accepts ``1e300``,
``1E5``, ``2.5e-3`` and ``1e+3``, and the exponent is how anyone writes a
number that large or that small — so a template that came from the reference,
or from someone who writes numbers the ordinary way, was a template this engine
called broken without saying which part it could not read. The detector for the
float RENDER width had to spell its wide literal out as forty-one digits for
exactly this reason.

What the fix is
---------------
The number lexer takes an optional exponent after the digits and the optional
fraction: ``[eE]``, an optional sign, and at least one digit. A literal with an
exponent is a float, the way ``1e5`` is a float and not the integer 100000 in
the reference — the marker decides the type, not the magnitude. A marker with
no digits after it (``1e``, ``1e+``, ``1.5e``) is still a compile error, and
now it is a loud one that names the offset of the literal and the offset where
a digit was expected, instead of failing somewhere else in the expression about
a name the caller never wrote.

What this proves
----------------
* **Every accepted form renders its value.** The rendered text is exactly
  ``str(float(literal))`` — the engine writes a float the way Python does —
  so the value and its spelling are both checked. The corpus is the
  float-width detector's — the extremes of the type — now spelled the way
  they are normally written.
* **Parity with the reference.** Each accepted form renders the same text
  Jinja2 renders for the same template.
* **An exponent makes a float.** ``1e5 is float`` is true here and in Jinja2,
  and ``10 is float`` is false in both: the literal's type follows the marker.
* **The unfinished forms are still refused, and say where.** ``1e``, ``1e+``,
  ``1e-``, ``1.5e`` and ``3E`` raise, the message names both offsets, and the
  offsets are the ones in the source. Jinja2 refuses all five as well.
* **It works everywhere a number works.** Filter argument, macro argument,
  arithmetic, comparison, ``{% set %}``, list literal.
* **Hostile lengths do not change the answer.** A three-hundred-digit exponent
  and a hundred-kilobyte exponent both overflow to infinity, which is what
  Python's ``float()`` does with them; a hundred-kilobyte fraction renders the
  double it rounds to. Under the Debug build as well as the release one, where
  Zig's safety checks trap what ReleaseFast accepts.

Reverting the fix fails this: put the lexer's number rule back and every
accepted form raises ``Failed to compile template`` instead of rendering, and
the refusal checks stop finding an offset in the message.

Memory: the widest input is one template source of about 100 KB, built one at
a time and dropped before the next. The run JSON records a peak RSS of 0.0 MB
for this file — it finishes inside the sampler's first tick.
"""

import struct
import sys

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data

#: The float-width detector's corpus — the extremes of the type — written the
#: way they are normally written rather than spelled out in full.
CORPUS: tuple[str, ...] = (
    "1e300",
    "1e-300",
    "1e100",
    "1e17",
    "1e21",
    "5e-324",
    "1.7976931348623157e308",
    "2.2250738585072014e-308",
    "1E5",
    "2.5e-3",
    "1e+3",
    "1e0",
    "0e0",
    "1.5E+10",
    "7e-7",
    "9.999e-5",
)

#: A marker with nothing after it that could be a number, and the offset in the
#: expression at which a digit was expected.
UNFINISHED: tuple[tuple[str, int], ...] = (
    ("1e", 2),
    ("1e+", 3),
    ("1e-", 3),
    ("1.5e", 4),
    ("3E", 2),
    ("2.5E-", 5),
)

#: The literal 1e3 in every position an expression can hold a number.
IN_CONTEXT: tuple[tuple[str, str], ...] = (
    ("{{ 1e3 }}", "1000.0"),
    ("{{ 1e3 + 1 }}", "1001.0"),
    ("{{ 2 * 1e3 }}", "2000.0"),
    ("{{ 1e3|round(1) }}", "1000.0"),
    ("{% set v = 1e3 %}{{ v }}", "1000.0"),
    ("{% if 1e3 > 999 %}yes{% else %}no{% endif %}", "yes"),
    ("{{ [1e3, 2e3]|sum }}", "3000.0"),
    ("{% macro show(x) %}{{ x }}{% endmacro %}{{ show(1e3) }}", "1000.0"),
    ("{% macro show(x) %}{{ x }}{% endmacro %}{{ show(x=1e3) }}", "1000.0"),
)


def _render(source: str) -> str:
    return ENGINE.render_string(source, {})


def _bits(value: float) -> bytes:
    return struct.pack("<d", value)


def test_every_accepted_form_renders_its_value() -> None:
    """The rendered text parses back to exactly the double the literal names."""
    for literal in CORPUS:
        want = float(literal)
        text = _render("{{ " + literal + " }}")
        check(f"{literal} renders something", text != "", f"-> {text!r}")
        try:
            got = float(text)
        # blind-except: the unparseable text is the outcome being reported and
        # is more useful here than the ValueError's own message.
        except ValueError:
            check(f"{literal} parses back", False, f"-> {text!r}")
            continue
        check(
            f"{literal} renders exactly {want!r}",
            _bits(got) == _bits(want),
            f"-> {text[:48]!r} -> {got!r}",
        )
        check(
            f"{literal} is written as Python writes {want!r}",
            text == str(want),
            f"-> {text[:48]!r}",
        )


def test_value_parity_with_the_reference() -> None:
    """Each accepted form names the same double the reference gives it."""
    for literal in CORPUS:
        source = "{{ " + literal + " }}"
        native = _render(source)
        reference = JINJA.from_string(source).render()
        check(
            f"{literal} matches the reference",
            native == reference,
            f"native={native[:48]!r} reference={reference[:48]!r}",
        )


def test_an_exponent_makes_a_float() -> None:
    """The marker decides the type, not the magnitude."""
    cases: tuple[tuple[str, str], ...] = (
        ("{% if 1e5 is float %}yes{% else %}no{% endif %}", "yes"),
        ("{% if 1e5 is integer %}yes{% else %}no{% endif %}", "no"),
        ("{% if 10 is float %}yes{% else %}no{% endif %}", "no"),
        ("{% if 10 is integer %}yes{% else %}no{% endif %}", "yes"),
    )
    for source, expected in cases:
        check(f"{source}: {expected}", _render(source) == expected, _render(source))
        check(
            f"{source}: the reference agrees",
            JINJA.from_string(source).render() == expected,
            JINJA.from_string(source).render(),
        )


def test_an_unfinished_exponent_is_refused_and_says_where() -> None:
    """A marker with no digits raises, naming the offsets in the expression."""
    for literal, digit_offset in UNFINISHED:
        source = "{{ " + literal + " }}"
        message = ""
        try:
            _render(source)
        # blind-except: the engine raises RuntimeError for a compile failure and
        # the message text is the outcome under test.
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
        check(
            f"{literal!r} is refused",
            message != "",
            "it compiled",
        )
        check(
            f"{literal!r} is refused for the exponent, not by the generic path",
            "exponent with no digits" in message,
            message,
        )
        check(
            f"{literal!r} names the offset a digit was expected at",
            f"offset {digit_offset}" in message,
            message,
        )
        check(
            f"{literal!r} names the offset the literal starts at",
            "offset 0" in message,
            message,
        )
        reference_refused = False
        try:
            JINJA.from_string(source).render()
        # blind-except: any refusal from the reference is the parity being
        # reported; its type is jinja2's business, not this test's.
        except Exception:  # noqa: BLE001
            reference_refused = True
        check(f"{literal!r}: the reference refuses it too", reference_refused)


def test_a_number_works_everywhere_a_number_works() -> None:
    """The literal is a number in every position the expression grammar has one."""
    for source, expected in IN_CONTEXT:
        text = _render(source)
        check(f"{source} -> {expected}", text == expected, f"-> {text!r}")


def test_plain_numbers_are_unchanged() -> None:
    """Integers stay integers and a fraction with no exponent stays as it was."""
    cases: tuple[tuple[str, str], ...] = (
        ("{{ 10 }}", "10"),
        ("{{ 0 }}", "0"),
        ("{{ 1.5 }}", "1.5"),
        ("{{ 1.5 + 1 }}", "2.5"),
        ("{{ 3 }}", "3"),
        ("{% if 10 is odd %}yes{% else %}no{% endif %}", "no"),
    )
    for source, expected in cases:
        check(f"{source} -> {expected}", _render(source) == expected, _render(source))


def test_hostile_lengths_give_the_same_answer_python_does() -> None:
    """A huge exponent overflows to infinity; a huge fraction rounds."""
    long_exponent = "1e" + "9" * 300
    check(
        "a three-hundred-digit exponent renders infinity",
        _render("{{ " + long_exponent + " }}") == "inf",
        _render("{{ " + long_exponent + " }}"),
    )
    check(
        "and that is what Python's float does with it",
        float(long_exponent) == float("inf"),
    )
    del long_exponent

    huge_exponent = "1e" + "9" * 100_000
    check(
        "a hundred-kilobyte exponent renders infinity",
        _render("{{ " + huge_exponent + " }}") == "inf",
    )
    del huge_exponent

    huge_negative = "1e-" + "9" * 100_000
    check(
        "a hundred-kilobyte negative exponent renders zero",
        _render("{{ " + huge_negative + " }}") == "0.0",
    )
    del huge_negative

    huge_fraction = "1." + "5" * 100_000
    text = _render("{{ " + huge_fraction + " }}")
    check(
        "a hundred-kilobyte fraction renders the double it rounds to",
        text == str(float(huge_fraction)),
        f"-> {text[:32]!r}",
    )
    del huge_fraction

    unfinished_huge = "1" * 100_000 + "e"
    message = ""
    try:
        _render("{{ " + unfinished_huge + " }}")
    # blind-except: the refusal's message text is the outcome under test.
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
    check(
        "a hundred-kilobyte literal with an unfinished exponent is refused",
        "exponent with no digits" in message,
        message[:120],
    )
    check(
        "and the message still names the offsets",
        "offset 100001" in message,
        message[:160],
    )
    del unfinished_huge


def main() -> bool:
    print("=" * 70)
    print(f"Template exponent literals ({sys.implementation.name})")
    print("=" * 70)
    test_every_accepted_form_renders_its_value()
    test_value_parity_with_the_reference()
    test_an_exponent_makes_a_float()
    test_an_unfinished_exponent_is_refused_and_says_where()
    test_a_number_works_everywhere_a_number_works()
    test_plain_numbers_are_unchanged()
    test_hostile_lengths_give_the_same_answer_python_does()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
