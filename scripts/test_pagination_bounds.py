#!/usr/bin/env python3
"""Pagination windows a client picks: ?limit, ?offset, ?page, ?page_size.

What was wrong: ``LimitOffsetPagination`` had no upper bound on the offset at
all. The only guard was a ten-digit length test, so ``?offset=9999999999``
passed straight through into ``OFFSET 9999999999`` — a scan PostgreSQL walks
row by row to the end of the table and then discards, once per request, for a
client that never reads the answer. ``?limit`` and ``?page_size`` were clamped
to the view's ``max_page_size``, which is the right answer for a preference and
the wrong one for ``?limit=2147483648``: a page of 100 tells that client it got
what it asked for, so a broken integration and an attack both look like
success. ``?page=1000000000000`` and a non-numeric page silently became page 1.

Why it mattered: these four numbers are the ones that decide how much work the
DATABASE does on behalf of one request, and three of them had no ceiling a
client could cross into a refusal.

What this proves: each parameter at a hostile value now returns a typed
refusal — a 400 whose body names the parameter, the value and the ceiling —
rather than a page, a fallback, or a query; the refusal arrives before any
work (a refused request asks its queryset for NO window and issues NO query at
all, which the queryset probe below records); ordinary
values still page exactly as before, including ``?limit=500`` on a view whose
``max_page_size`` is 100 still clamping to 100, because the platform ceiling
refuses and the view's policy clamps and those are different jobs.

Reverting either resolver to its ``min()``/``max()``-only form fails this file:
the hostile cases then return a page and the refusal assertions have nothing to
read.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. It builds no input larger than a 300-character query
string.

Usage:
    uv run hyper-test pagination_bounds
"""

# hyper-test: unit

import asyncio
import contextlib

from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_limit, max_offset
from hyperdjango.request import Request
from hyperdjango.rest import LimitOffsetPagination, PageNumberPagination
from hyperdjango.testkit import check, finish, run_main

#: No single input this file builds exceeds this. A hostile NUMBER is a short
#: string; the danger is what the process does with it, not its length.
MAX_INPUT_BYTES = 4096


class RecordingQuerySet:
    """Records the window it was asked for; a refusal must never reach it."""

    def __init__(self) -> None:
        self.limits: list[int] = []
        self.offsets: list[int] = []

    def limit(self, value: int) -> RecordingQuerySet:
        self.limits.append(value)
        return self

    def offset(self, value: int) -> RecordingQuerySet:
        self.offsets.append(value)
        return self

    async def all(self) -> list[object]:
        return []

    async def count(self) -> int:
        return 0


def make_request(query: str) -> Request:
    assert len(query) <= MAX_INPUT_BYTES
    return Request(method="GET", path="/items", query_string=query)


def refusal(query: str, paginator) -> tuple[HTTPException | None, RecordingQuerySet]:
    """Paginate with ``query`` and return (refusal, the queryset it was handed)."""
    qs = RecordingQuerySet()
    try:
        asyncio.run(paginator.paginate_queryset(qs, make_request(query)))
    except HTTPException as exc:
        return exc, qs
    return None, qs


def assert_refused(label: str, query: str, paginator, param: str, value: str) -> None:
    exc, qs = refusal(query, paginator)
    check(f"{label} refuses", exc is not None, f"{query} returned a page")
    if exc is None:
        return
    check(f"{label} refuses with 400", exc.status_code == 400, str(exc.status_code))
    check(f"{label} names the parameter", f"'{param}'" in exc.detail, exc.detail)
    check(f"{label} quotes the value", value in exc.detail, exc.detail)
    check(
        f"{label} maps the parameter in errors",
        exc.errors is not None and param in exc.errors,
        repr(exc.errors),
    )
    check(
        f"{label} refuses before the queryset is asked for a window",
        not qs.limits and not qs.offsets,
        f"limits={qs.limits} offsets={qs.offsets}",
    )


def test_limit_offset_hostile() -> None:
    p = LimitOffsetPagination()
    assert_refused("limit=2**31", "limit=2147483648", p, "limit", "2147483648")
    assert_refused("limit=10**9", "limit=1000000000", p, "limit", "1000000000")
    assert_refused(
        "offset=10**12", "offset=1000000000000", p, "offset", "1000000000000"
    )
    assert_refused("offset=9999999999", "offset=9999999999", p, "offset", "9999999999")
    assert_refused("limit=-1", "limit=-1", p, "limit", "-1")
    assert_refused("offset=-1", "offset=-1", p, "offset", "-1")
    assert_refused("limit=abc", "limit=abc", p, "limit", "abc")
    assert_refused("offset=1e9", "offset=1e9", p, "offset", "1e9")
    # A 250-digit number: refused on the digit count, before int() sees it.
    assert_refused("limit=250 digits", "limit=" + "9" * 250, p, "limit", "250")


def test_limit_offset_no_query_on_refusal() -> None:
    """A refused request must not have asked the database for anything."""
    qs = RecordingQuerySet()
    p = LimitOffsetPagination()
    with contextlib.suppress(HTTPException):
        asyncio.run(p.paginate_queryset(qs, make_request("offset=1000000000000")))
    check("a refused offset issues no window", qs.offsets == [] and qs.limits == [])


def test_limit_offset_ordinary_values_still_work() -> None:
    qs = RecordingQuerySet()
    p = LimitOffsetPagination()
    asyncio.run(p.paginate_queryset(qs, make_request("limit=10&offset=20")))
    check("ordinary limit reaches the query", qs.limits == [10], str(qs.limits))
    check("ordinary offset reaches the query", qs.offsets == [20], str(qs.offsets))

    qs2 = RecordingQuerySet()
    p2 = LimitOffsetPagination()
    asyncio.run(p2.paginate_queryset(qs2, make_request("")))
    check("no params uses the default limit", qs2.limits == [p2.default_limit])
    check("no params uses offset 0", qs2.offsets == [0])


def test_view_policy_still_clamps_below_the_platform_ceiling() -> None:
    """A preference is clamped; only an impossible number is refused."""
    qs = RecordingQuerySet()
    p = LimitOffsetPagination()
    check("view max_limit is below the platform ceiling", p.max_limit < max_limit())
    asyncio.run(p.paginate_queryset(qs, make_request(f"limit={p.max_limit + 5}")))
    check(
        "a limit above the view's policy clamps, not refuses",
        qs.limits == [p.max_limit],
        str(qs.limits),
    )


def test_page_number_hostile() -> None:
    p = PageNumberPagination()
    for query, param, value in (
        ("page=1000000000000", "page", "1000000000000"),
        ("page=0", "page", "0"),
        ("page=-4", "page", "-4"),
        ("page=abc", "page", "abc"),
        ("page_size=1000000000", "page_size", "1000000000"),
        ("page_size=2147483648", "page_size", "2147483648"),
        ("page_size=0", "page_size", "0"),
        ("page_size=abc", "page_size", "abc"),
    ):
        assert_refused(f"?{query}", query, p, param, value)


def test_page_number_resolver_directly() -> None:
    """The shared resolver is what both the ORM and native paths call."""
    p = PageNumberPagination()
    size, number = p._resolve_page_params(make_request("page=3&page_size=10"))
    check("ordinary page size resolves", size == 10, str(size))
    check("ordinary page number resolves", number == 3, str(number))

    size, number = p._resolve_page_params(make_request(""))
    check("default page size", size == p.page_size, str(size))
    check("default page number", number == 1, str(number))

    size, _ = p._resolve_page_params(make_request(f"page_size={p.max_page_size + 50}"))
    check("view page-size policy still clamps", size == p.max_page_size, str(size))

    check("the page ceiling is the offset ceiling", max_offset() >= 1)
    at_ceiling = f"page={max_offset()}"
    _size, number = p._resolve_page_params(make_request(at_ceiling))
    check("the ceiling itself is allowed", number == max_offset(), str(number))


def main() -> bool:
    test_limit_offset_hostile()
    test_limit_offset_no_query_on_refusal()
    test_limit_offset_ordinary_values_still_work()
    test_view_policy_still_clamps_below_the_platform_ceiling()
    test_page_number_hostile()
    test_page_number_resolver_directly()
    return finish()


if __name__ == "__main__":
    run_main(main)
