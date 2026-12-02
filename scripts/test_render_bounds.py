#!/usr/bin/env python3
"""Numbers on their way to being RENDERED, and the page size they size.

What was wrong: every numeric humanize filter formatted whatever it was given.
A JSON body may carry an integer of any size — ``{"n": <6000 digits>}`` parses
into a Python int without complaint — and a value that reached a template came
from outside this process. ``str()`` of an int that large is quadratic and
CPython refuses it outright above ``sys.get_int_max_str_digits()``, while
``float()`` of one raises OverflowError. So ``{{ n|intcomma }}`` raised
ValueError from inside the render with a message about interpreter internals,
``{{ n|filesizeformat }}`` raised OverflowError, and both became a 500 in the
middle of a page that was already half written. The filter, not the number, was
what ended the response.

``Paginator.per_page`` had a floor and no ceiling — ``max(1, per_page)`` — so a
per-page taken from a form field became ``LIMIT 1000000000`` and a result set no
process has the memory for. Every caller that reads a page size from a request
constructs one of these.

What this proves: each of the five numeric filters refuses a number too large
to render, with the unified 400 naming the filter and the digit ceiling and
WITHOUT rendering the value into its own message (rendering it is the operation
being refused); ordinary numbers, floats, strings and None still format exactly
as before; and a Paginator built with an impossible per_page is refused while
per_page=0 still clamps up to 1, which is a caller who meant one page.

Reverting the guard in humanize.py turns the hostile cases back into ValueError
and OverflowError, and reverting the Paginator ceiling lets the billion through
— either fails this file.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. It holds one 20 000-digit integer at a time (about
8 KB), never a collection of them.

Usage:
    uv run hyper-test render_bounds
"""

# hyper-test: unit

from hyperdjango import humanize
from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_limit, max_render_digits
from hyperdjango.paginator import Paginator
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation

#: The largest number this file builds, in digits. 10**20000 is about 8 KB of
#: int limbs — hostile to render, harmless to hold.
MAX_TEST_DIGITS = 20_000

#: The most a refusal may hold at once. Rendering the refused number is a
#: string of MAX_TEST_DIGITS characters — twice this — so a refusal under it
#: did not render the value first (what was built, never how fast the machine
#: is).
REFUSAL_ALLOCATION_BYTES = MAX_TEST_DIGITS // 2

NUMERIC_FILTERS = ("ordinal", "intcomma", "intword", "apnumber", "filesizeformat")


def refusal(fn) -> tuple[HTTPException | None, int, str]:
    """Return (refusal, the most bytes held at once, other-exception-text)."""
    measured = measure_allocation(fn)
    match measured.raised:
        case HTTPException() as exc:
            return exc, measured.peak_bytes, ""
        case ValueError() | OverflowError() | TypeError() as exc:
            return None, measured.peak_bytes, f"{type(exc).__name__}: {exc}"
        case None:
            return None, measured.peak_bytes, ""
        case other:
            raise other


def test_filters_refuse_an_unrenderable_number() -> None:
    assert max_render_digits() < MAX_TEST_DIGITS
    huge = 10**MAX_TEST_DIGITS
    for name in NUMERIC_FILTERS:
        fn = humanize.HUMANIZE_FILTERS[name]
        exc, held, other = refusal(lambda f=fn, v=huge: f(v))
        check(
            f"{name} refuses a {MAX_TEST_DIGITS}-digit number",
            exc is not None,
            other or "it rendered the number instead",
        )
        if exc is None:
            continue
        check(f"{name} refuses with 400", exc.status_code == 400, str(exc.status_code))
        check(f"{name} names the filter", f"'{name}'" in exc.detail, exc.detail)
        check(
            f"{name} quotes the digit ceiling",
            str(max_render_digits()) in exc.detail,
            exc.detail,
        )
        check(
            f"{name} does not render the value into its own message",
            len(exc.detail) < 200,
            f"message is {len(exc.detail)} characters",
        )
        check(
            f"{name} refuses before rendering the number",
            held < REFUSAL_ALLOCATION_BYTES,
            f"held {held} bytes",
        )
        # The negative of the same number is the same amount of rendering.
        neg, _, other_neg = refusal(lambda f=fn, v=-huge: f(v))
        check(f"{name} refuses the negative too", neg is not None, other_neg)


def test_the_ceiling_itself_renders() -> None:
    """A number at the ceiling is still formatted, not refused."""
    at_ceiling = 10 ** (max_render_digits() - 1)
    for name in NUMERIC_FILTERS:
        fn = humanize.HUMANIZE_FILTERS[name]
        exc, _held, other = refusal(lambda f=fn, v=at_ceiling: f(v))
        check(f"{name} renders a number at the ceiling", exc is None, other or str(exc))


def test_ordinary_values_are_untouched() -> None:
    check("ordinal(1)", humanize.ordinal(1) == "1st")
    check("ordinal(11)", humanize.ordinal(11) == "11th")
    check("intcomma(1000)", humanize.intcomma(1000) == "1,000")
    check("intcomma(1234567.89)", humanize.intcomma(1234567.89) == "1,234,567.89")
    check("intword(1000000)", humanize.intword(1000000) == "1 million")
    check("apnumber(3)", humanize.apnumber(3) == "three")
    check("apnumber(42)", humanize.apnumber(42) == "42")
    check("filesizeformat(1000)", humanize.filesizeformat(1000) == "1.0 kB")
    check("filesizeformat(1)", humanize.filesizeformat(1) == "1 byte")
    # Non-numeric input still falls through the way it always did.
    check("intcomma('abc')", humanize.intcomma("abc") == "abc")
    check("ordinal('abc')", humanize.ordinal("abc") == "abc")
    check("apnumber(None)", humanize.apnumber(None) == "None")
    check("intword(1.5)", humanize.intword(1.5) == "1")
    # A bool is an int in Python and must not be treated as one here.
    check("ordinal(True)", humanize.ordinal(True) == "1st")


def test_paginator_per_page() -> None:
    # Constructing a Paginator builds nothing sized by per_page — the page is
    # read later — so the refusal naming the ceiling is the whole proof.
    exc, _held, other = refusal(lambda: Paginator(None, per_page=10**9))
    check("per_page=10**9 refuses", exc is not None, other or "it was accepted")
    if exc is not None:
        check("per_page refusal is a 400", exc.status_code == 400)
        check("per_page refusal names the parameter", "'per_page'" in exc.detail)
        check("per_page refusal quotes the ceiling", str(max_limit()) in exc.detail)
    exc2, _, _ = refusal(lambda: Paginator(None, per_page=2**31))
    check("per_page=2**31 refuses", exc2 is not None)

    # The floor still clamps: 0 and a negative mean "one page", not a refusal.
    check("per_page=0 clamps to 1", Paginator(None, per_page=0).per_page == 1)
    check("per_page=-5 clamps to 1", Paginator(None, per_page=-5).per_page == 1)
    check(
        "per_page at the ceiling is allowed",
        Paginator(None, per_page=max_limit()).per_page == max_limit(),
    )
    check("an ordinary per_page passes", Paginator(None, per_page=25).per_page == 25)


def main() -> bool:
    test_filters_refuse_an_unrenderable_number()
    test_the_ceiling_itself_renders()
    test_ordinary_values_are_untouched()
    test_paginator_per_page()
    return finish()


if __name__ == "__main__":
    run_main(main)
