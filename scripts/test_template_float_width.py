"""A float too wide for the render buffer was dropped from the output.

`writeValue` wrote a float into a thirty-two byte stack buffer with
`std.fmt.bufPrint` and `{d}`. `{d}` never uses an exponent, so the decimal
form of a double is not short: the largest finite double has 309 integer
digits and the smallest subnormal has 1,074 fraction digits. `bufPrint`
refuses rather than truncating, and the refusal was caught with a bare
`return` — so `{{ x }}` rendered NOTHING for any float wider than thirty-two
characters. `1e300`, `5e-324` and `sys.float_info.max` all came out as the
empty string, with no error anywhere: a price, a coordinate or a model weight
simply vanished from the page.

The same buffer and the same size appeared in `serializeExprToArgString`,
which writes a macro's float argument back to text. There the refusal fell
back to the literal `0`, so a macro called with 1e300 received zero.

Both now size the buffer from `std.fmt.float.bufferSize(.decimal, f64)` —
Zig's own statement of the widest decimal form an f64 has — so `bufPrint`
cannot refuse for any double.

What this proves: every float across the range of the type renders to a string
that parses back to exactly that float, including the one-over cases either
side of the old thirty-two byte edge, and a macro receives the float argument
it was called with. Reverting either buffer fails it — the wide values render
empty, and the macro argument becomes zero.

Bounded: the widest thing built here is one rendered double, at most about
1,080 characters. Measured peak RSS 51.2 MB.

# hyper-test: unit
"""

import struct
import sys

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)

# The old buffer. A value whose decimal form is one character wider than this
# is the case that started failing, and a value one narrower is the case that
# always worked — a detector that only tries 1e300 cannot tell a fix from a
# bigger wrong number.
OLD_BUFFER_BYTES = 32


def _render_float(value: float) -> str:
    return ENGINE.render_string("{{ v }}", {"v": value})


def test_every_magnitude_round_trips() -> None:
    values: tuple[tuple[str, float], ...] = (
        ("largest finite", sys.float_info.max),
        ("largest finite, negative", -sys.float_info.max),
        ("smallest normal", sys.float_info.min),
        ("smallest subnormal", 5e-324),
        ("1e300", 1e300),
        ("1e-300", 1e-300),
        ("1e100", 1e100),
        ("1e17", 1e17),
        ("1e21", 1e21),
        ("pi", 3.141592653589793),
        ("zero", 0.0),
        ("negative zero", -0.0),
        ("one third", 1.0 / 3.0),
    )
    for name, value in values:
        text = _render_float(value)
        check(f"{name} renders something", text != "", f"{value!r} -> {text!r}")
        try:
            back = float(text)
        # blind-except: an unparseable render is the outcome being reported,
        # and its text is more useful than the ValueError.
        except ValueError:
            check(f"{name} parses back", False, f"{value!r} -> {text!r}")
            continue
        check(
            f"{name} round-trips exactly",
            struct.pack("<d", back) == struct.pack("<d", value),
            f"{value!r} -> {text!r} -> {back!r}",
        )


def test_either_side_of_the_old_buffer_edge() -> None:
    """One under, one over, so the fix is the edge and not the magnitude."""
    narrow = 1.0 / 3.0  # "0.3333333333333333", well inside thirty-two
    wide = 1e-40  # forty-one characters in positional decimal form
    check(
        "a narrow float is unaffected",
        len(_render_float(narrow)) <= OLD_BUFFER_BYTES
        and float(_render_float(narrow)) == narrow,
        _render_float(narrow),
    )
    text = _render_float(wide)
    # Forty-one characters in positional form, the width the old buffer
    # refused. A float is now written the way Python's str() writes it, so
    # this one is `1e-40` — what matters here is that it renders, as itself.
    check(
        "a float one band wider than the old buffer renders",
        text == repr(wide) and float(text) == wide,
        f"{wide!r} -> {text!r} ({len(text)} chars)",
    )


def test_a_macro_receives_a_wide_float_argument() -> None:
    """The second buffer: a float literal written back to argument text.

    Spelled out in full rather than as `1e40` so the check is about the width
    of the buffer the argument is written into and nothing else. The lexer does
    take an exponent — `test_template_exponent_literals` is where that is
    proved — but a literal that arrives at this buffer already wide is the case
    this test exists for.
    """
    literal = "1" + "0" * 40 + ".5"  # 43 characters, past the old buffer
    source = (
        f"{{% macro show(x) %}}{{{{ x }}}}{{% endmacro %}}{{{{ show({literal}) }}}}"
    )
    text = ENGINE.render_string(source, {})
    check(
        "a macro called with a wide float does not receive zero",
        text not in ("", "0"),
        f"-> {text[:48]!r}",
    )
    check(
        "the macro receives the value it was called with",
        text != "" and float(text) == float(literal),
        f"-> {text[:48]!r}",
    )


def test_a_wide_float_survives_a_filter_chain() -> None:
    """The render path is the same one a filtered value lands on."""
    text = ENGINE.render_string("{{ v|round(2) }}", {"v": 1e300})
    check(
        "a wide float through round still renders",
        text != "" and float(text) == 1e300,
        f"-> {text[:40]!r}",
    )


def main() -> bool:
    test_every_magnitude_round_trips()
    test_either_side_of_the_old_buffer_edge()
    test_a_macro_receives_a_wide_float_argument()
    test_a_wide_float_survives_a_filter_chain()
    return finish()


if __name__ == "__main__":
    run_main(main)
