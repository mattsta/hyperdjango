#!/usr/bin/env python3
"""Live-PostgreSQL proof that keyset pagination loses no rows at a tie.

CursorPagination advances a page by comparing the boundary row's sort key
against the remaining rows. When the configured ordering is not by itself total
— a plain ``-published_at`` over a column many rows share — the comparison is
ambiguous: a strict compare skips the whole tie group. The paginator therefore
appends the primary key as a tiebreaker and compares the resulting composite key
with PostgreSQL's row-value form.

These tests page a real table end to end and assert the union of all pages is
exactly the table, with no duplicate and no omission, for orderings that tie:

  * ``-published_at``            (auto tiebreaker, uniform DESC → row-value form)
  * ``("-published_at", "-id")`` (explicit composite, same shape)
  * ``("published_at", "-id")``  (mixed directions → lexicographic OR-chain)

plus backward paging, the emitted SQL shape, and a total ordering that is left
untouched.

Usage:
    uv run hyper-test cursor_keyset
"""

# hyper-test: db_isolated

import asyncio
import datetime
import sys

from hyperdjango.database import Database, set_db
from hyperdjango.keyset import apply_keyset
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.request import Request
from hyperdjango.rest import CursorPagination
from hyperdjango.testkit import isolated_database_url

DB_URL = isolated_database_url()

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, details: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}" + (f" — {details}" if details else ""))


class KeysetRow(TimestampMixin, Model):
    """30 rows, 5 of which share one ``published_at`` value."""

    class Meta:
        table = "test_cursor_keyset_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    published_at: datetime.datetime = Field()


TOTAL_ROWS = 30
TIE_GROUP = 5
# An instant: the column is timestamptz, and the ORM refuses a naive datetime
# for it rather than let PostgreSQL read it in the session zone.
BASE = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)


def make_request(cursor: str | None) -> Request:
    return Request(
        method="GET",
        path="/rows",
        query_string=f"cursor={cursor}" if cursor else "",
        body=b"",
        headers={},
        path_params={},
    )


async def seed() -> None:
    """Seed through the ORM so TimestampMixin and validation run as in production."""
    for i in range(TOTAL_ROWS):
        # The first TIE_GROUP rows deliberately share one timestamp: the exact
        # shape that a single-column strict keyset comparison drops.
        stamp = BASE if i < TIE_GROUP else BASE + datetime.timedelta(minutes=i)
        await KeysetRow(label=f"row_{i}", published_at=stamp).save()


async def walk(
    ordering: str | tuple[str, ...], page_size: int
) -> tuple[list[int], int]:
    """Page forward to exhaustion; return every id seen and the page count."""
    seen: list[int] = []
    cursor: str | None = None
    pages = 0
    while pages < 200:
        pages += 1
        pag = CursorPagination()
        pag.page_size = page_size
        pag.ordering = ordering
        rows = await pag.paginate_queryset(KeysetRow.objects, make_request(cursor))
        seen.extend(row.id for row in rows)
        if not pag._has_next or pag._next_cursor is None:
            break
        cursor = pag._next_cursor
    return seen, pages


async def assert_complete(ordering: str | tuple[str, ...], label: str) -> None:
    seen, pages = await walk(ordering, 3)
    check(f"{label}: paged in more than one page", pages > 1, f"pages={pages}")
    check(
        f"{label}: no duplicate rows across pages",
        len(seen) == len(set(seen)),
        f"{len(seen)} ids, {len(set(seen))} unique",
    )
    check(
        f"{label}: every row is returned exactly once",
        sorted(seen) == list(range(1, TOTAL_ROWS + 1)),
        f"missing={sorted(set(range(1, TOTAL_ROWS + 1)) - set(seen))}",
    )


async def test_tied_column_orderings() -> None:
    print("\n── keyset paging over a tied sort column ──")
    # A bare tied column: the ordering the paginator has to repair itself.
    await assert_complete("-published_at", "-published_at")
    # The same shape written out by hand.
    await assert_complete(("-published_at", "-id"), "(-published_at, -id)")
    # Mixed directions cannot use a row-value comparison; the OR-chain must be
    # just as complete.
    await assert_complete(("published_at", "-id"), "(published_at, -id)")
    # An already-total ordering must keep working untouched.
    await assert_complete("-id", "-id")


async def test_page_boundary_covers_the_tie_group() -> None:
    print("\n── the tie group itself straddles a page boundary ──")
    # DESC on published_at puts the 5 tied rows last; page_size=2 guarantees a
    # page boundary lands inside them.
    seen, _ = await walk("-published_at", 2)
    tied_ids = set(range(1, TIE_GROUP + 1))
    check(
        "every member of the tie group survives paging",
        tied_ids <= set(seen),
        f"missing={sorted(tied_ids - set(seen))}",
    )
    check(
        "the tie group is contiguous at the end of the DESC scan",
        set(seen[-TIE_GROUP:]) == tied_ids,
        f"tail={seen[-TIE_GROUP:]}",
    )


async def test_backward_paging() -> None:
    print("\n── backward paging returns the preceding page ──")
    first = CursorPagination()
    first.page_size = 3
    first.ordering = "-published_at"
    page1 = [
        r.id
        for r in await first.paginate_queryset(KeysetRow.objects, make_request(None))
    ]

    second = CursorPagination()
    second.page_size = 3
    second.ordering = "-published_at"
    page2 = [
        r.id
        for r in await second.paginate_queryset(
            KeysetRow.objects, make_request(first._next_cursor)
        )
    ]
    check("page 2 is disjoint from page 1", not set(page1) & set(page2))
    check("page 2 offers a previous cursor", second._prev_cursor is not None)

    back = CursorPagination()
    back.page_size = 3
    back.ordering = "-published_at"
    page_back = [
        r.id
        for r in await back.paginate_queryset(
            KeysetRow.objects, make_request(second._prev_cursor)
        )
    ]
    check("prev cursor returns page 1 exactly", page_back == page1, f"{page_back}")


async def test_emitted_sql_shape() -> None:
    print("\n── the boundary comparison PostgreSQL actually receives ──")
    pag = CursorPagination()
    pag.ordering = "-published_at"
    keys = pag._resolve_keys(KeysetRow.objects)
    check(
        "the PK is appended as the tiebreaker",
        tuple(k.column for k in keys) == ("published_at", "id"),
    )

    filtered = apply_keyset(KeysetRow.objects, keys, (BASE, 5), False)
    compiled = filtered.to_sql()
    check(
        "uniform DESC keys compile to a row-value comparison",
        "(test_cursor_keyset_rows.published_at, test_cursor_keyset_rows.id) < ($1, $2)"
        in compiled.sql,
        compiled.sql,
    )
    check("the boundary values are bound, not inlined", compiled.params == [BASE, 5])

    # And the row-value comparison really is a valid PostgreSQL predicate.
    rows = await filtered.order_by("-published_at", "-id").all()
    check(
        "the row-value predicate executes and excludes the boundary row",
        all(r.id != 5 for r in rows) and len(rows) == 4,
        f"{[r.id for r in rows]}",
    )


async def main() -> int:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(KeysetRow, db=db, drop=True)
        await seed()
        await test_tied_column_orderings()
        await test_page_boundary_covers_the_tie_group()
        await test_backward_paging()
        await test_emitted_sql_shape()
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KeysetRow._meta.table} CASCADE")
        await db.disconnect()

    total = PASSED + FAILED
    print("\n" + "=" * 60)
    print(f"Keyset cursor DB tests: {PASSED} passed, {FAILED} failed ({total} total)")
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
