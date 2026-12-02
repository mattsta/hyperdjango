"""A number in a template is read the way the reference reads it, or refused.

# hyper-test: unit

Run: uv run hyper-test template_number_lexer

What was wrong
--------------
The expression lexer read a number as a bare run of digits. Two spellings the
reference implementation (Jinja2, following Python) treats differently came out
as a DIFFERENT number, silently:

* ``{{ 1_000 }}`` rendered ``1``. The digit run stopped at the underscore, the
  rest lexed as the name ``_000``, and the parser rendered the first operand
  and dropped the name. Jinja2 renders ``1000``: ``_`` between two digits is a
  separator in the integer part, the fraction and the exponent alike.
* ``{{ 007 }}`` rendered ``7``. Jinja2 refuses it (``expected token 'end of
  print statement', got 'integer'``), as Python 3 refuses ``007`` — a leading
  zero on an integer is not decimal there.

A template written against either engine meant something else in the other,
and nothing said so.

What the fix is
---------------
The lexer takes ``\\d+(_\\d+)*`` for every digit run of a literal. A ``_`` that
is not between two digits — trailing, doubled, in front of a fraction or an
exponent — is refused with the offset of the literal and of the underscore,
instead of ending the number and leaving the rest to lex as a name. An integer
literal (no fraction, no exponent) whose first digit is ``0`` and that is not
zero is refused with its offset. ``0``, ``00``, ``0_0``, ``0.5``, ``0e1``,
``007.5`` and ``007e1`` stay legal, as in the reference; ``1._5`` is still the
integer ``1``, a dot, and the name ``_5``. The separators are removed where the
digits are read (the i64 parse, the Python-integer parse, the float parse), so
the value is the digits' own. The bytecode cache format is bumped: an artifact
written before this holds ``1_000`` as ``1``.

What this proves
----------------
* Every legal separator position renders its exact value and matches Jinja2:
  integer part, fraction, exponent, signed exponent, a literal past i64, inside
  arithmetic, a list, ``{% if %}`` and ``{% set %}``. Integers and floats
  alike are compared as text: the engine writes a float the way Python's
  ``str()`` does.
* Every illegal separator position refuses, naming the literal's offset and the
  underscore's, and Jinja2 refuses the same template.
* A leading zero on an integer refuses with its offset; the legal zero forms
  render what Jinja2 renders.
* ``1._5`` and ``_1`` are what they were: attribute access and a name.
* The corrected values survive the bytecode cache.
* Hostile lengths — a hundred kilobytes of ``1_`` with and without the final
  digit, and the same shapes in a float and a zero — are refused with a
  position or rendered exactly, never a crash and never a truncated number,
  under the Debug build as well as the release one.

Reverting the fix fails this: with the old digit-run lexer back,
``1_000 renders 1000`` reports ``'1'`` and ``007 is refused`` reports a render
of ``7``.

Memory: the widest input is one template source of about 100 KB, built one at a
time and dropped before the next. The run JSON records a peak RSS of 0.0 MB for
this file — it finishes inside the sampler's first tick.
"""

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

#: The largest input here is about 100 KB. 512 MiB is far above that and far
#: below the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

#: Length of the hostile ``1_`` repetitions: 50 000 pairs is 100 000 bytes.
HOSTILE_PAIRS = 50_000

cap_own_data(SELF_DATA_BUDGET_BYTES)

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data

#: Legal spellings and the exact text each renders. Every one is also rendered
#: by Jinja2 and must agree.
LEGAL: tuple[tuple[str, str], ...] = (
    ("{{ 1_000 }}", "1000"),
    ("{{ 1_0_0_0 }}", "1000"),
    ("{{ 12_34_56 }}", "123456"),
    ("{{ 9_223_372_036_854_775_807 }}", "9223372036854775807"),
    ("{{ 9_223_372_036_854_775_808 }}", "9223372036854775808"),
    ("{{ 100_000_000_000_000_000_000 }}", "100000000000000000000"),
    ("{{ 1_000.5 }}", "1000.5"),
    ("{{ 1_000.000_1 }}", "1000.0001"),
    ("{{ 0.000_1 }}", "0.0001"),
    ("{{ 1e1_0 }}", "10000000000.0"),
    ("{{ 1_0e1_0 }}", "100000000000.0"),
    ("{{ 1_0.2_5e+0_2 }}", "1025.0"),
    ("{{ 2_5e-0_1 }}", "2.5"),
    ("{{ 1_000 + 1 }}", "1001"),
    ("{{ 2 * 1_000 }}", "2000"),
    ("{{ [1_000, 2_000]|sum }}", "3000"),
    ("{% if 1_000 > 999 %}yes{% else %}no{% endif %}", "yes"),
    ("{% set x = 1_000 %}{{ x + 1 }}", "1001"),
    ("{{ 1_000 is integer }}", "True"),
    ("{{ 1_0.5 is float }}", "True"),
    # The zero forms and the decimal forms a leading zero may start.
    ("{{ 0 }}", "0"),
    ("{{ 00 }}", "0"),
    ("{{ 0_0 }}", "0"),
    ("{{ 000_000 }}", "0"),
    ("{{ 0.5 }}", "0.5"),
    ("{{ 0e1 }}", "0.0"),
    ("{{ 007.5 }}", "7.5"),
    ("{{ 007e1 }}", "70.0"),
    ("{{ 0_0.5 }}", "0.5"),
    ("{{ 10 }}", "10"),
    ("{{ 100 }}", "100"),
)

#: Misplaced separators: (source, offset of the literal, offset of the ``_``).
#: Offsets are into the expression, i.e. after the ``{{`` and its whitespace.
MISPLACED: tuple[tuple[str, int, int], ...] = (
    ("{{ 1_ }}", 0, 1),
    ("{{ 1__0 }}", 0, 1),
    ("{{ 1_000_ }}", 0, 5),
    ("{{ 1_.5 }}", 0, 1),
    ("{{ 1.5_ }}", 0, 3),
    ("{{ 1.0__1 }}", 0, 3),
    ("{{ 1_e5 }}", 0, 1),
    ("{{ 1e5_ }}", 0, 3),
    ("{{ 1e1__0 }}", 0, 3),
    ("{{ 1.5e+1_ }}", 0, 6),
    ("{{ 2 + 1_ }}", 4, 5),
    ("{{ [1, 2__3] }}", 4, 5),
)

#: Integers with a leading zero: (source, literal offset, first non-zero digit).
LEADING_ZERO: tuple[tuple[str, int, int], ...] = (
    ("{{ 007 }}", 0, 2),
    ("{{ 01 }}", 0, 1),
    ("{{ 0_7 }}", 0, 2),
    ("{{ 00_1 }}", 0, 3),
    ("{{ 00009223372036854775808 }}", 0, 4),
    ("{{ 1 + 08 }}", 4, 5),
)


def _render(source: str) -> str:
    """What the template renders, or a ``<refused: …>`` marker if it will not.

    A legal spelling the engine refuses is a failed check, not an aborted run.
    """
    message = _refusal(source)
    if message:
        return f"<refused: {message[:160]}>"
    return ENGINE.render_string(source, {})


def _refusal(source: str) -> str:
    """The refusal message for a template that must not compile, or ""."""
    try:
        ENGINE.render_string(source, {})
    # blind-except: the engine raises RuntimeError for a compile failure and the
    # message text is the outcome under test, not the exception class.
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return ""


def _reference(source: str) -> str:
    return JINJA.from_string(source).render()


def _reference_refuses(source: str) -> bool:
    try:
        JINJA.from_string(source).render()
    # blind-except: any refusal from the reference is the outcome; which class
    # it chose is the reference's business.
    except Exception:  # noqa: BLE001
        return True
    return False


def test_legal_separators_render_exactly() -> None:
    """Every legal spelling renders its exact value, and Jinja2 agrees."""
    for source, expected in LEGAL:
        text = _render(source)
        reference = _reference(source)
        check(f"{source} renders {expected}", text == expected, f"-> {text!r}")
        check(
            f"{source} matches Jinja2",
            text == reference,
            f"ours={text!r} jinja2={reference!r}",
        )


def test_misplaced_separators_are_refused_with_offsets() -> None:
    """A ``_`` not between two digits refuses, naming both positions."""
    for source, literal_at, underscore_at in MISPLACED:
        message = _refusal(source)
        check(
            f"{source} is refused",
            "misplaced digit separator" in message,
            message[:200] or "rendered " + repr(_render(source)),
        )
        check(
            f"{source} names the literal at offset {literal_at}",
            f"literal at offset {literal_at} " in message,
            message[:200],
        )
        check(
            f"{source} names the underscore at offset {underscore_at}",
            f"separator at offset {underscore_at} " in message,
            message[:200],
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))
    # An exponent marker followed by a separator has no exponent digits.
    message = _refusal("{{ 1e_5 }}")
    check(
        "1e_5 is refused as an exponent with no digits",
        "exponent with no digits" in message and "at offset 2)" in message,
        message[:200],
    )
    check("1e_5 is refused by Jinja2 too", _reference_refuses("{{ 1e_5 }}"))


def test_a_leading_zero_integer_is_refused() -> None:
    """``007`` refuses with its offset; Jinja2 refuses the same."""
    for source, literal_at, digit_at in LEADING_ZERO:
        message = _refusal(source)
        check(
            f"{source} is refused",
            "has a leading zero" in message,
            message[:200] or "rendered " + repr(_render(source)),
        )
        check(
            f"{source} names the literal at offset {literal_at}",
            f"integer literal at offset {literal_at} " in message,
            message[:200],
        )
        check(
            f"{source} names the non-zero digit at offset {digit_at}",
            f"non-zero digit at offset {digit_at})" in message,
            message[:200],
        )
        check(f"{source} is refused by Jinja2 too", _reference_refuses(source))


def test_what_is_not_a_number_is_unchanged() -> None:
    """``1._5`` is attribute access and ``_1`` a name, in both engines."""
    for source in ("{{ 1._5 }}", "{{ _1 }}", "{{ 1.real }}"):
        text = _render(source)
        reference = _reference(source)
        check(
            f"{source} matches Jinja2",
            text == reference,
            f"ours={text!r} jinja2={reference!r}",
        )


def test_corrected_values_survive_the_bytecode_cache() -> None:
    """Compile, serialize, deserialize, render: the separated value."""
    for literal in ("1_000", "100_000_000_000_000_000_000", "1_0.2_5"):
        source = "{{ " + literal + " }}"
        want = literal.replace("_", "")
        refused = _refusal(source)
        check(f"{literal} compiles", refused == "", refused[:160])
        if refused:
            continue
        capsule = _template_compile(source, "<number-lexer>")
        artifact = _template_serialize(capsule, source)
        restored = _template_deserialize(artifact, _fnv1a_64(source.encode()))
        check(f"{literal} deserializes", restored is not None)
        if restored is None:
            continue
        raw = _template_render(restored, {})
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        if "." in want:
            want = str(float(want))
        check(
            f"{literal} renders {want} from the cache",
            text == want,
            f"-> {text!r}",
        )


def test_hostile_lengths_refuse_or_render_exactly() -> None:
    """A hundred kilobytes of ``1_``: a position or the exact value, no crash."""
    trailing = "1_" * HOSTILE_PAIRS
    message = _refusal("{{ " + trailing + " }}")
    check(
        "100 KB of 1_ ending in _ is refused at the last underscore",
        f"separator at offset {2 * HOSTILE_PAIRS - 1} " in message,
        message[:200],
    )
    del trailing

    closed = "1_" * HOSTILE_PAIRS + "1"
    message = _refusal("{{ " + closed + " }}")
    check(
        "100 KB of 1_ closed by a digit refuses by its digit count, not its length",
        f"is {HOSTILE_PAIRS + 1} digits long" in message,
        message[:200],
    )
    check(
        "and Jinja2 refuses it too",
        _reference_refuses("{{ " + closed + " }}"),
    )
    del closed

    doubled = "1_" * HOSTILE_PAIRS + "_1"
    message = _refusal("{{ " + doubled + " }}")
    check(
        "a doubled separator at the end of 100 KB is found where it is",
        f"separator at offset {2 * HOSTILE_PAIRS - 1} " in message,
        message[:200],
    )
    del doubled

    hostile_float = "1_" * HOSTILE_PAIRS + "1.5"
    text = _render("{{ " + hostile_float + " }}")
    reference = _reference("{{ " + hostile_float + " }}")
    check(
        "100 KB of separated digits in a float renders what Jinja2 renders",
        text == reference,
        f"ours={text[:40]!r} jinja2={reference[:40]!r}",
    )
    del hostile_float

    zero = "0_" * HOSTILE_PAIRS + "0"
    text = _render("{{ " + zero + " }}")
    check("100 KB of separated zeros is zero", text == "0", f"-> {text[:40]!r}")
    del zero

    leading = "0" * (2 * HOSTILE_PAIRS) + "7"
    message = _refusal("{{ " + leading + " }}")
    check(
        "100 KB of leading zeros refuses at the first non-zero digit",
        f"non-zero digit at offset {2 * HOSTILE_PAIRS})" in message,
        message[:200],
    )
    del leading


def main() -> bool:
    print("=" * 70)
    print("Template number lexer: separators and leading zeros")
    print("=" * 70)
    test_legal_separators_render_exactly()
    test_misplaced_separators_are_refused_with_offsets()
    test_a_leading_zero_integer_is_refused()
    test_what_is_not_a_number_is_unchanged()
    test_corrected_values_survive_the_bytecode_cache()
    test_hostile_lengths_refuse_or_render_exactly()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
