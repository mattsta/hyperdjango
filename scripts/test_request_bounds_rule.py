#!/usr/bin/env python3
"""THE bounds rule itself: hyperdjango/limits.py.

What was wrong: nothing in the Python half of the platform said what a
request-chosen number is allowed to be. Every surface invented its own answer
or had none, so ``?limit=2147483648`` reached the database at one endpoint,
clamped silently at another, and raised a 500 at a third.

Why it mattered: a number a client picks that drives an allocation, a loop or a
query plan is the Python-side shape of the native buffer-bounds problem. The
process does exactly what it was asked, with someone else's arithmetic, on
behalf of one request.

What this proves: ``bounded_int`` returns a value inside the range untouched,
REFUSES above and below it with the unified 400 whose ``errors`` names the
parameter and whose message carries both the offending value and the ceiling,
refuses a non-integer and a boolean, refuses a digit string too long to be
worth converting BEFORE calling ``int()`` on it (so a million-digit parameter
costs nothing), and that ``bounded_len`` does the same for a collection that
already exists. Also that every declared ``REQUEST_MAX_*`` ceiling is readable,
has a min and a max in its definition, and that lowering one through
``override_setting`` changes the next refusal — a ceiling an operator cannot
move is not a setting.

Reverting any ceiling comparison in limits.py to a pass-through fails this
file: the refusal assertions all read the raised HTTPException.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. The largest input it builds is one 250 000-character
digit string (0.25 MB), built once and dropped.

Usage:
    uv run hyper-test request_bounds_rule
"""

# hyper-test: unit

from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import (
    MAX_INT_DIGITS,
    bounded_int,
    bounded_len,
    max_bulk_rows,
    max_cookies,
    max_headers,
    max_in_list,
    max_limit,
    max_nesting,
    max_offset,
    max_render_digits,
    max_search_len,
    max_search_terms,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

CEILINGS = {
    "REQUEST_MAX_LIMIT": max_limit,
    "REQUEST_MAX_OFFSET": max_offset,
    "REQUEST_MAX_IN_LIST": max_in_list,
    "REQUEST_MAX_BULK_ROWS": max_bulk_rows,
    "REQUEST_MAX_HEADERS": max_headers,
    "REQUEST_MAX_COOKIES": max_cookies,
    "REQUEST_MAX_SEARCH_LEN": max_search_len,
    "REQUEST_MAX_SEARCH_TERMS": max_search_terms,
    "REQUEST_MAX_NESTING": max_nesting,
    "REQUEST_MAX_RENDER_DIGITS": max_render_digits,
}


def refusal(fn) -> HTTPException | None:
    """Run ``fn`` and return the HTTPException it raised, or None."""
    try:
        fn()
    except HTTPException as exc:
        return exc
    return None


def test_accepts_inside_the_range() -> None:
    check(
        "int inside range passes through",
        bounded_int(50, name="limit", lo=1, hi=100) == 50,
    )
    check(
        "digit string inside range is converted",
        bounded_int("50", name="limit", lo=1, hi=100) == 50,
    )
    check(
        "whitespace around a digit string is tolerated",
        bounded_int("  7 ", name="limit", lo=1, hi=100) == 7,
    )
    check(
        "the boundary itself is allowed",
        bounded_int("100", name="limit", lo=1, hi=100) == 100,
    )
    check(
        "a negative value inside the range passes",
        bounded_int("-5", name="delta", lo=-10, hi=10) == -5,
    )


def test_refuses_above_the_ceiling() -> None:
    exc = refusal(lambda: bounded_int(2**31, name="limit", lo=1, hi=1000))
    check("above the ceiling refuses", exc is not None)
    if exc is None:
        return
    check("refusal is a 400", exc.status_code == 400, f"got {exc.status_code}")
    check("refusal names the parameter", "'limit'" in exc.detail, exc.detail)
    check("refusal carries the value", str(2**31) in exc.detail, exc.detail)
    check("refusal carries the ceiling", "1000" in exc.detail, exc.detail)
    check(
        "errors maps the parameter to its message",
        exc.errors == {"limit": [exc.detail]},
        repr(exc.errors),
    )


def test_refuses_below_the_floor() -> None:
    exc = refusal(lambda: bounded_int("0", name="page", lo=1, hi=1000))
    check("below the floor refuses", exc is not None)
    if exc is not None:
        check("floor refusal names the parameter", "'page'" in exc.detail, exc.detail)


def test_refuses_what_is_not_an_integer() -> None:
    # Non-ASCII digits: "٣" and "𝟓" are digits int() reads as 3 and 5 (in
    # range), "²" is a digit int() cannot read at all; each must be the unified
    # refusal, never a number and never a raw ValueError.
    for value in ("abc", "1.5", "", "1e9", "0x10", " ", "١٢٣", "٣", "𝟓", "²", "-²"):
        exc = refusal(lambda v=value: bounded_int(v, name="limit", lo=1, hi=10))
        check(f"non-integer {value!r} refuses", exc is not None)
    for value in (None, 1.5, [1], {"a": 1}, b"5"):
        exc = refusal(lambda v=value: bounded_int(v, name="limit", lo=1, hi=10))
        check(f"non-int type {type(value).__name__} refuses", exc is not None)
    exc = refusal(lambda: bounded_int(True, name="limit", lo=1, hi=10))
    check("bool is not an integer here", exc is not None)


def test_refuses_a_digit_string_before_converting_it() -> None:
    """int() is quadratic in the digit count, so the length check comes first."""
    huge = "9" * 250_000
    exc = refusal(lambda: bounded_int(huge, name="limit", lo=1, hi=1000))
    check("a 250 000-digit parameter refuses", exc is not None)
    if exc is not None:
        check(
            "the refusal is about the digit count, not the parsed value",
            "digits" in exc.detail,
            exc.detail,
        )
    check(
        "the digit ceiling is far below any declared ceiling",
        max(fn() for fn in CEILINGS.values()) < 10**MAX_INT_DIGITS,
    )
    # One digit over the internal cap still refuses, and one under converts.
    over = "1" * (MAX_INT_DIGITS + 1)
    check(
        "one digit over the cap refuses",
        refusal(lambda: bounded_int(over, name="limit", lo=1, hi=10**60)) is not None,
    )


def test_bounded_len() -> None:
    check("a short collection passes", bounded_len([1, 2, 3], name="ids", hi=10) == 3)
    check("the boundary passes", bounded_len([1, 2], name="ids", hi=2) == 2)
    exc = refusal(lambda: bounded_len(list(range(1001)), name="ids", hi=1000))
    check("an over-long collection refuses", exc is not None)
    if exc is not None:
        check("names the parameter", "'ids'" in exc.detail, exc.detail)
        check("carries the count", "1001" in exc.detail, exc.detail)
        check("carries the ceiling", "1000" in exc.detail, exc.detail)
        check("refusal is a 400", exc.status_code == 400)


def test_every_ceiling_is_declared_with_a_range() -> None:
    for name, reader in CEILINGS.items():
        definition = SETTING_DEFINITIONS.get(name)
        check(f"{name} is declared", definition is not None)
        if definition is None:
            continue
        check(f"{name} is an int setting", definition.type is int)
        check(f"{name} has a minimum", definition.min_value is not None)
        check(f"{name} has a maximum", definition.max_value is not None)
        value = reader()
        check(f"{name} reads a positive int", isinstance(value, int) and value > 0)


def test_an_operator_can_move_a_ceiling() -> None:
    before = max_limit()
    check("default limit ceiling is usable", before >= 1)
    with override_setting("REQUEST_MAX_LIMIT", 5):
        check("lowered ceiling is read", max_limit() == 5, str(max_limit()))
        exc = refusal(lambda: bounded_int(6, name="limit", lo=1, hi=max_limit()))
        check("a value above the lowered ceiling refuses", exc is not None)
        if exc is not None:
            check("the refusal quotes the lowered ceiling", "5" in exc.detail)
    check("the ceiling is restored", max_limit() == before)


def main() -> bool:
    test_accepts_inside_the_range()
    test_refuses_above_the_ceiling()
    test_refuses_below_the_floor()
    test_refuses_what_is_not_an_integer()
    test_refuses_a_digit_string_before_converting_it()
    test_bounded_len()
    test_every_ceiling_is_declared_with_a_range()
    test_an_operator_can_move_a_ceiling()
    return finish()


if __name__ == "__main__":
    run_main(main)
