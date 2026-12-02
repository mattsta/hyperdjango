# hyper-test: unit
"""A parse of a number from text accepts ASCII digits only.

What was wrong: ``str.isdigit()`` is True for every Unicode digit, and
``int()`` either refuses them (``"²"``, a ValueError) or reads them
(``"٣"`` is 3). Hand parsers gated ``int(raw)`` on ``raw.isdigit()``:
marketplace's analytics ``page_limit`` and public ``_public_limit`` answered
``?limit=²`` with a 500, and ``keybuilder.injective_split`` — whose contract is
one spelling per key — read ``"٣:abc"`` as the same component list as
``"3:abc"``.

What the fix is: ``hyperdjango.digits.ascii_digits`` (``isascii() and
isdigit()``), used by every digit check in ``hyperdjango/`` and ``services/``;
``tests/test_digit_checks_are_ascii.py`` refuses a bare one.

What this proves: the helper's answers; the two limit readers refuse ``²``
and ``٣`` by name (a refusal, not a raise); ``injective_split`` refuses a
non-ASCII length prefix and still splits the ASCII one.

Peak RSS: about 90 MB.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import string

from hyperdjango.digits import ascii_digits  # noqa: E402
from hyperdjango.keybuilder import injective_join, injective_split  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.analytics_public import _public_limit  # noqa: E402
from services.marketplace.analytics_read import (  # noqa: E402
    AnalyticsQueryRefused,
    page_limit,
)

_UNICODE_DIGITS = ("²", "٣", "１", "߅")


def _refused(fn, raw: str) -> str:
    try:
        fn(raw)
    except AnalyticsQueryRefused as exc:
        return str(exc)
    return ""


def test_the_helper() -> None:
    print("\n── ascii_digits ──")
    check("ASCII digits are digits", ascii_digits(string.digits))
    check("the empty string is not", not ascii_digits(""))
    check("a sign is not", not ascii_digits("-1"))
    for raw in _UNICODE_DIGITS:
        check(
            f"{raw!r} is a Unicode digit, not an ASCII one",
            raw.isdigit() and not ascii_digits(raw),
        )


def test_limit_readers() -> None:
    print("\n── ?limit= readers ──")
    for raw in _UNICODE_DIGITS:
        check(
            f"page_limit({raw!r}) is refused by name",
            "limit" in _refused(page_limit, raw),
        )
        check(
            f"_public_limit({raw!r}) is refused by name",
            "limit" in _refused(_public_limit, raw),
        )
    check(
        "an ASCII limit still reads", page_limit("7") == 7 and _public_limit("7") == 7
    )


def test_injective_split() -> None:
    print("\n── injective_split ──")
    key = injective_join(["abc", "d"])
    check("an ASCII length prefix splits", injective_split(key) == ["abc", "d"])
    for prefix in ("٣", "３"):
        forged = key.replace("3", prefix, 1)
        try:
            parts = injective_split(forged)
        except ValueError:
            parts = None
        check(
            f"a {prefix!r} length prefix is refused, not read as 3",
            parts is None,
            repr(parts),
        )


def main() -> int:
    test_the_helper()
    test_limit_readers()
    test_injective_split()
    return finish()


if __name__ == "__main__":
    run_main(main)
