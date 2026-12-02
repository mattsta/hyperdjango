"""Whether text is ASCII digits: the check a parse of a number from text needs.

``str.isdigit()`` is True for every Unicode digit — ``"²".isdigit()`` is True
and ``int("²")`` raises — and ``str.isdecimal()`` admits ``"٣"``, which
``int()`` reads as 3, so a check meant to guard ``int()`` or to make a parse
injective (one spelling per number) does neither. This module imports
nothing, so every module that reads digits from text — the settings loader
included — can use it. ``tests/test_digit_checks_are_ascii.py`` holds every
digit check in ``hyperdjango/`` and ``services/`` to it.
"""

__all__ = ["ascii_digits"]


def ascii_digits(text: str) -> bool:
    """True when ``text`` is one or more of ``0``-``9`` and nothing else."""
    return text.isascii() and text.isdigit()
