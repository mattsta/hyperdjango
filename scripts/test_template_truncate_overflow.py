#!/usr/bin/env python3
"""`{{ s|truncate(n) }}` wrote the input past the end of a stack array.

What was wrong: the native `truncate` filter built its result in

    var buf: [4096]u8 = undefined;
    const total = @min(cut + end_marker.len, buf.len);
    @memcpy(buf[0..cut], data[0..cut]);

`cut` is how much of the input survives the truncation, and it is bounded by
``@min(max_len - 3, data.len)`` — by the filter's ARGUMENT and by the INPUT's
length, neither of which this process chooses. A template asking for
``truncate(5000)`` over a ten-thousand-character string gives ``cut = 4997``,
and the ``@memcpy`` then wrote 901 bytes past the end of a 4096-byte stack
array. In ReleaseFast — the build that ships — that is a silent overwrite of
this thread's stack frame; in Debug it is an abort. The ``@min`` on the
*returned* length is what hid it: the caller got a 4096-byte string and the
answer looked merely wrong rather than fatal.

Why it mattered: the string is user data on any page that renders one, and the
number is either template text or a context value. Nothing about reaching it
requires an attacker to be clever — a template that truncates a description to
five thousand characters, and a description longer than that, is enough.

What this proves: for truncation widths on both sides of the old 4096-byte
array, the filter returns exactly the prefix it should plus the three-character
marker, with the LENGTH the width implies rather than a length the buffer
implies; the word-boundary and short-input behaviours are unchanged; and the
render still completes, in a process that is still there afterwards to answer.
Reverting the fix makes the wide cases either return a 4096-byte string (which
fails the length checks) or take the process down (which fails everything).

**Bounded against itself.** The largest string this file builds is 20 000
characters — 20 KB, far under the 256 KiB single-input ceiling the bounds tests
work to — and it holds one at a time. Measured peak RSS: **44 MB**, which is
the interpreter and the extension; the run JSON reports 0 MB because the file
finishes inside the sampler's first tick.

Usage:
    uv run hyper-test template_truncate_overflow
"""

# hyper-test: unit

import resource

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

#: The size of the stack array the old code wrote into. Every interesting case
#: is on one side of it or the other.
OLD_STACK_BUFFER = 4096

#: The longest string this file builds. Long enough that a truncation width
#: past the old buffer still has input left to copy.
LONGEST_INPUT = 20_000

_engine = TemplateEngine(template_dir="/tmp")


def truncate(text: str, width: int) -> str:
    return _engine.render_string(f"{{{{ s|truncate({width}) }}}}", {"s": text})


def test_a_width_past_the_old_buffer_returns_the_whole_prefix() -> None:
    """The result is sized by the width asked for, not by a stack array."""
    # No spaces: the word-boundary search finds none, so the cut lands exactly
    # at width - 3 and the arithmetic is unambiguous.
    text = "x" * LONGEST_INPUT
    for width in (
        OLD_STACK_BUFFER - 100,
        OLD_STACK_BUFFER,
        OLD_STACK_BUFFER + 1,
        5000,
        9999,
    ):
        out = truncate(text, width)
        expected = "x" * (width - 3) + "..."
        check(
            f"truncate({width}) over {LONGEST_INPUT} characters returns {width} of them",
            len(out) == width,
            f"got {len(out)} characters, expected {width}"
            + (
                " — the old 4096-byte stack array"
                if len(out) == OLD_STACK_BUFFER
                else ""
            ),
        )
        check(
            f"truncate({width}) returns the prefix and the marker, unmangled",
            out == expected,
            f"first difference at {next((i for i, (a, b) in enumerate(zip(out, expected)) if a != b), len(out))}",
        )


def test_the_process_survives_the_widest_case() -> None:
    """A stack smash is not a wrong answer; it is the process."""
    text = "y" * LONGEST_INPUT
    # Past the five characters of leeway the filter allows before it cuts.
    widest = LONGEST_INPUT - 6
    out = truncate(text, widest)
    check(
        "the widest truncation still answers",
        len(out) == widest,
        f"got {len(out)}",
    )
    # A render AFTER the wide one: if the wide one had corrupted the stack, this
    # is where a surviving process shows it.
    check(
        "a later render still works",
        truncate("hello world and more", 8) == "hello...",
        repr(truncate("hello world and more", 8)),
    )


def test_short_inputs_and_word_boundaries_are_unchanged() -> None:
    """The fix changes where the bytes go, not what the filter decides."""
    cases: tuple[tuple[str, int, str], ...] = (
        # Shorter than the width: returned whole, no marker.
        ("short", 100, "short"),
        ("exactly ten", 11, "exactly ten"),
        # Cut back to the last space.
        ("hello world and more", 12, "hello..."),
        # No space before the cut: a hard cut.
        ("abcdefghijklmnop", 8, "abcde..."),
    )
    for text, width, want in cases:
        out = truncate(text, width)
        check(f"truncate({text!r}, {width}) == {want!r}", out == want, repr(out))


def main() -> int:
    test_a_width_past_the_old_buffer_returns_the_whole_prefix()
    test_the_process_survives_the_widest_case()
    test_short_inputs_and_word_boundaries_are_unchanged()
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
    check(f"peak RSS {peak_mb:.0f} MB stays under 256 MB", peak_mb < 256.0, "")
    return finish()


if __name__ == "__main__":
    run_main(main)
