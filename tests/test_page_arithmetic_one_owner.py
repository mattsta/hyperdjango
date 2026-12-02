"""Gate: page-number arithmetic is written once, in ``hyperdjango/paginator.py``.

``Paginator.page`` computed ``(number - 1) * per_page`` and the page count
(raising ``EmptyPage`` past the end); the admin changelist computed both
again for its raw SQL (clamping to the last page); REST's native JSON page
copied ``Paginator.page`` line for line; and the sitemap paginator had a
fourth copy. Four arithmetics drift: a fix to one (orphans, an empty first
page, the OFFSET bound) reaches only that one.

The owner is the paginator module: ``page_offset`` (the arithmetic),
``count_pages`` (how many pages a count makes) and ``page_window`` (number,
pages, OFFSET and LIMIT of one page; ``clamp=True`` reads a stale UI link
past the end as the last page — the admin changelist — where a listing that
is asked for a page that does not exist refuses it). ``Paginator.window`` is
the page without the read.

Refused in ``hyperdjango/`` and ``services/`` (their test directories aside),
with no allowlist: ``(<page or number> - 1) *`` anywhere but
``hyperdjango/paginator.py``. At runtime: the window's rules.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from hyperdjango.paginator import EmptyPage, PageWindow, count_pages, page_window

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/paginator.py"

#: ``(page - 1) *``, ``(self.number - 1) *``, ``(page_num - 1) *`` …
PAGE_ARITHMETIC = re.compile(
    r"\(\s*(?:[A-Za-z_]\w*\.)*(?:\w*page\w*|number)\s*-\s*1\s*\)\s*\*"
)


def arithmetic_in(source: str, label: str) -> list[str]:
    return [
        f"{label}:{number}: {line.strip()}"
        for number, line in enumerate(source.splitlines(), start=1)
        if PAGE_ARITHMETIC.search(line)
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            label = str(path.relative_to(REPO_ROOT))
            if label == OWNER or _TEST_DIRS & set(path.relative_to(REPO_ROOT).parts):
                continue
            source = read_source(path)
            if source is not None:
                found += arithmetic_in(source, label)
    return found


def test_the_gate_finds_page_arithmetic() -> None:
    assert arithmetic_in("offset = (page - 1) * per_page\n", "a.py")
    assert arithmetic_in("start = (self.number - 1) * self.per_page\n", "b.py")
    assert arithmetic_in("o = (page_num-1)*size\n", "c.py")
    assert not arithmetic_in("rate = (row.out_gen - 1) * 1_000\n", "d.py")


def test_the_owner_holds_it() -> None:
    source = read_source(REPO_ROOT / OWNER)
    assert source is not None
    assert arithmetic_in(source, OWNER), "the owner writes the arithmetic"


def test_page_arithmetic_lives_only_in_the_paginator() -> None:
    found = _scan()
    assert not found, (
        "page arithmetic outside hyperdjango/paginator.py -- use page_offset, "
        "count_pages or page_window:\n" + "\n".join(found)
    )


def test_a_window() -> None:
    assert page_window(2, 53, 10) == PageWindow(2, 6, 10, 10)
    assert page_window(6, 53, 10) == PageWindow(6, 6, 50, 3)
    # Orphans fold the short last page into the one before it.
    assert page_window(5, 53, 10, orphans=3) == PageWindow(5, 5, 40, 13)


def test_past_the_end_is_refused_unless_clamped() -> None:
    with pytest.raises(EmptyPage):
        page_window(7, 53, 10)
    assert page_window(7, 53, 10, clamp=True) == PageWindow(6, 6, 50, 3)
    assert page_window(10**9, 53, 10, clamp=True).offset == 50


def test_an_empty_listing() -> None:
    assert page_window(1, 0, 10) == PageWindow(1, 1, 0, 0)
    assert page_window(4, 0, 10, clamp=True) == PageWindow(1, 1, 0, 0)
    assert count_pages(0, 10, allow_empty_first_page=False) == 0
    with pytest.raises(EmptyPage):
        page_window(1, 0, 10, allow_empty_first_page=False)
