"""keyset_page: one keyset implementation, public, bound to its listing.

What was wrong. Keyset paging existed only inside ``rest.CursorPagination``,
so a template view had nothing to call: hypernews imported the private
``_encode_cursor`` / ``_decode_cursor`` and wrote its own row-value SQL per
tab. When the codec changed shape (a tuple of type-tagged values in, a
``CursorPayload`` out) the service kept passing a string and indexing the
result, and every hypernews ``?cursor=`` request raised; nothing on the
private surface said it had changed. Its cursors were also not tied to the
listing they came from — every tab of the front page orders by a float and
the id, so a "hot" cursor replayed on "rising" would seek into the wrong
column's order.

What the platform does now. ``hyperdjango.keyset.keyset_page(qs, ordering=,
cursor=, limit=)`` (re-exported by ``hyperdjango.paginator``) returns a
``KeysetPage`` with signed next/prev cursors; ``rest.CursorPagination`` is a
thin adapter over it. The cursor's HMAC covers the table and the resolved
ordering.

What this proves, against a live table with ties on the sort column: walking
``next_cursor`` returns every row exactly once in order; ``prev_cursor`` from
any page returns exactly the page before it; the first and last pages report
no previous / no next; a key that names an ``annotate()`` alias pages
exactly; a limit below one is refused; and ``CursorPagination`` returns the
same page and a cursor bound to the same listing.

``keyset_batches`` is the same walk in process: every row once, in order,
``size`` at a time, the boundary kept in the process (no cursor); a
``values()`` queryset walks by its dict rows.

A present cursor is never the first page. A cursor that did not verify —
tampered, from another ordering, from another owner's listing, garbage — was
read as absent, and the reader got page one: a client paging forward got page
one as page N+1 and could not tell. ``decode_cursor`` now raises
``CursorRefused`` naming the reason (malformed, too_long, signature, stale),
registered as a 400. Proven: each of those is refused with its reason by
``keyset_page``, and through ``CursorPagination`` it answers 400 with the
unified body naming the reason; an absent cursor (None, ``""``) is still the
first page.

An annotation key beside a join. The boundary condition restated an
annotation with ``expression.as_sql(0)``, its columns bare: over a queryset
that joins a table with a column of the same name (``join_related``,
``select_related``) the second page's WHERE named an ambiguous ``"hot"`` and
the query failed — the first page worked, so nothing said so until a reader
followed ``next_cursor``. The expression is now bound to the queried table
before it is rendered. Proven: walking such a listing returns every row once
in order, exactly as the unjoined listing does; and an annotation the
condition cannot restate — over a traversed column — is refused by name on
the first page, not the second.

One listing binding per model and ordering. Every page re-derived what its
cursors are bound to — the total-order test, identifier validation, the
``table:ordering`` scope and a CRC32 of it for each cursor signed or
verified — though all of it is a function of the model and the ordering.
``keyset_listing`` resolves it once and reads it back. Proven: two querysets
of one model and ordering get the same ``KeysetListing`` object, whose
fingerprint is the scope's; a cursor it mints verifies under the public
``decode_cursor(token, scope)``; and the part that depends on the queryset
is still checked on a cached listing — the same ordering over an annotation
of a traversed column is refused.

A listing read per owner. One table and ordering listed per organization
(its roster, its audit trail) or per user (an inbox) bound its cursors to
the table and ordering only, so one organization's cursor verified on
another's listing. ``keyset_page(scope=)`` signs the owner in beside the
listing. Proven: within its scope a cursor continues the listing; in another
scope (another organization's), or without one, it is refused (signature).
And a unique index with no predicate is a key of the table: an ordering over
its columns is total and gets no tiebreaker, while a partial one does not.

# hyper-test: db_isolated
"""

import asyncio
import base64

from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import exception_to_response
from hyperdjango.expressions import F
from hyperdjango.keyset import (
    CURSOR_MAX_LENGTH,
    CursorRefused,
    KeysetError,
    decode_cursor,
    encode_cursor,
    keyset_batches,
    keyset_listing,
    keyset_scope,
    listing_fingerprint,
    resolve_keys,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model, create_table_for_model
from hyperdjango.native import fast_json_loads
from hyperdjango.paginator import KeysetPage, keyset_page
from hyperdjango.request import Request
from hyperdjango.rest import CursorPagination
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ROWS = 23
PAGE = 5


class KpItem(TimestampMixin, Model):
    class Meta:
        table = "kp_items"

    id: int = Field(primary_key=True, auto=True)
    hot: float = Field(default=0.0)
    rising: float = Field(default=0.0)


class KpOwner(TimestampMixin, Model):
    """A joined table with a ``hot`` column of its own."""

    class Meta:
        table = "kp_owners"

    id: int = Field(primary_key=True, auto=True)
    hot: float = Field(default=0.0)


class KpEntry(TimestampMixin, Model):
    class Meta:
        table = "kp_entries"

    id: int = Field(primary_key=True, auto=True)
    hot: float = Field(default=0.0)
    owner_id: int = Field(foreign_key=KpOwner)


class KpSlot(TimestampMixin, Model):
    """Keyed by a unique index over two columns (and a partial one beside)."""

    class Meta:
        table = "kp_slots"
        indexes = [
            Index(fields=("grp", "rank"), unique=True, name="uq_kp_slots_grp_rank"),
            Index(
                fields=("grp", "label"),
                unique=True,
                where="rank > 0",
                name="uq_kp_slots_grp_label_ranked",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    grp: int = Field(default=0)
    rank: int = Field(default=0)
    label: str = Field(default="")


def _expected_by_hot() -> list[int]:
    """Ids in (hot DESC, id DESC) order, as seeded (hot = (i - 1) % 4)."""
    return sorted(range(1, ROWS + 1), key=lambda i: (-((i - 1) % 4), -i))


async def _walk(qs, ordering: tuple[str, ...]) -> tuple[list[int], list[KeysetPage]]:
    seen: list[int] = []
    pages: list[KeysetPage] = []
    cursor: str | None = None
    while len(pages) < 50:
        page = await keyset_page(qs, ordering=ordering, cursor=cursor, limit=PAGE)
        pages.append(page)
        seen.extend(item.id for item in page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    return seen, pages


async def test_batches() -> None:
    """keyset_batches: the in-process walk, same order, no cursor."""
    for size in (1, PAGE, ROWS, ROWS + 7):
        batches = [
            batch
            async for batch in keyset_batches(
                KpItem.objects, ordering=("-hot",), size=size
            )
        ]
        seen = [item.id for batch in batches for item in batch]
        check(
            f"keyset_batches(size={size}) walks every row once, in (hot, id) "
            f"order, across tied values, {size} at a time",
            seen == _expected_by_hot()
            and all(len(batch) <= size for batch in batches)
            and len(batches) == -(-ROWS // size),
            ([len(b) for b in batches], seen),
        )
    ids = [
        row["id"]
        async for batch in keyset_batches(
            KpItem.objects.values("id"), ordering="id", size=4
        )
        for row in batch
    ]
    check(
        "a values() queryset walks by its dict rows",
        ids == list(range(1, ROWS + 1)),
        ids,
    )
    refused = ""
    try:
        async for _ in keyset_batches(KpItem.objects, ordering="id", size=0):
            pass
    except KeysetError as exc:
        refused = str(exc)
    check("a batch below one row is refused", "at least one row" in refused)


async def test_forward_and_back() -> None:
    seen, pages = await _walk(KpItem.objects, ("-hot",))
    check(
        "every row once, in (hot, id) order, across tied values",
        seen == _expected_by_hot(),
        seen,
    )
    check(
        "the first page has no previous, the last no next",
        not pages[0].has_previous
        and pages[0].prev_cursor is None
        and not pages[-1].has_next
        and pages[-1].next_cursor is None,
    )
    back_ok = True
    for index in range(1, len(pages)):
        previous = await keyset_page(
            KpItem.objects,
            ordering=("-hot",),
            cursor=pages[index].prev_cursor,
            limit=PAGE,
        )
        if [i.id for i in previous.items] != [i.id for i in pages[index - 1].items]:
            back_ok = False
    check("prev_cursor returns exactly the page before", back_ok)


async def _refusal(queryset, ordering, cursor: str, scope: str = "") -> str:
    """The reason ``keyset_page`` refuses ``cursor`` with (``""``: a page)."""
    try:
        await keyset_page(
            queryset, ordering=ordering, cursor=cursor, limit=PAGE, scope=scope
        )
    except CursorRefused as exc:
        return exc.reason.value
    return ""


def _tamper(token: str) -> str:
    """``token`` with its direction flipped under the same signature."""
    frame = base64.urlsafe_b64decode(token).decode()
    flipped = frame.replace("next:", "prev:", 1)
    return base64.urlsafe_b64encode(flipped.encode()).decode()


async def test_cursor_bound_to_listing() -> None:
    first = await keyset_page(
        KpItem.objects, ordering=("-hot",), cursor=None, limit=PAGE
    )
    check(
        "a cursor from another ordering of the same shape is refused (signature)",
        await _refusal(KpItem.objects, ("-rising",), first.next_cursor) == "signature",
    )
    token = first.next_cursor
    check(
        "a tampered cursor is refused (signature), never the first page",
        await _refusal(KpItem.objects, ("-hot",), _tamper(token)) == "signature",
    )
    for garbage in ("x", "%%%", "not-even-base64!!!", "QUJD"):
        check(
            f"text that is no cursor ({garbage!r}) is refused (malformed)",
            await _refusal(KpItem.objects, ("-hot",), garbage) == "malformed",
        )
    check(
        "a cursor past CURSOR_MAX_LENGTH is refused before it is decoded",
        await _refusal(KpItem.objects, ("-hot",), "A" * (CURSOR_MAX_LENGTH + 1))
        == "too_long",
    )
    wide = encode_cursor(
        "next",
        (1.0, 2, 3),
        keyset_scope(
            KpItem.objects, keyset_listing(KpItem.objects, ("-hot",), "test").keys
        ),
    )
    check(
        "a verified cursor with the wrong number of values is refused (stale)",
        await _refusal(KpItem.objects, ("-hot",), wide) == "stale",
    )
    for absent in (None, ""):
        page = await keyset_page(
            KpItem.objects, ordering=("-hot",), cursor=absent, limit=PAGE
        )
        check(
            f"an absent cursor ({absent!r}) is the first page",
            [i.id for i in page.items] == [i.id for i in first.items]
            and not page.has_previous,
        )
    keys = resolve_keys(KpItem.objects, ("-hot",), "test")
    decode_cursor(token, keyset_scope(KpItem.objects, keys))
    unbound = ""
    try:
        decode_cursor(token)
    except CursorRefused as exc:
        unbound = exc.reason.value
    check(
        "the cursor verifies only under its own listing's scope",
        unbound == "signature",
        unbound,
    )


async def test_cursor_bound_to_scope() -> None:
    """A listing read per owner binds its cursors to the owner: the same
    table and ordering in another scope (another organization's listing,
    ``organization:<id>``) refuses it."""
    evens = KpItem.objects.filter(id__in=list(range(2, ROWS + 1, 2)))
    odds = KpItem.objects.filter(id__in=list(range(1, ROWS + 1, 2)))
    first = await keyset_page(
        evens, ordering=("-id",), cursor=None, limit=PAGE, scope="organization:2"
    )
    following = await keyset_page(
        evens,
        ordering=("-id",),
        cursor=first.next_cursor,
        limit=PAGE,
        scope="organization:2",
    )
    check(
        "within its scope the cursor continues the listing",
        following.has_previous and following.items[0].id == first.items[-1].id - 2,
        ([i.id for i in first.items], [i.id for i in following.items]),
    )
    check(
        "another organization's cursor is refused (signature), never its first page",
        await _refusal(odds, ("-id",), first.next_cursor, scope="organization:1")
        == "signature",
    )
    check(
        "and so is it read without the scope it was minted in",
        await _refusal(evens, ("-id",), first.next_cursor) == "signature",
    )


def test_unique_index_is_a_key() -> None:
    """A unique index with no predicate is a key of the table: an ordering
    naming its columns is total, and needs no tiebreaker. A partial one is
    not (rows outside its predicate repeat freely)."""
    check(
        "an ordering over a unique index's columns is total",
        KpSlot.objects.is_totally_ordered(("grp", "-rank")),
    )
    check(
        "so the keyset appends no primary key",
        [k.column for k in resolve_keys(KpSlot.objects, ("grp", "rank"), "test")]
        == ["grp", "rank"],
    )
    check(
        "a partial unique index orders nothing totally",
        not KpSlot.objects.is_totally_ordered(("grp", "label")),
    )


async def test_annotation_key() -> None:
    qs = KpItem.objects.annotate(weighted=F("hot") * 3 + F("rising"))
    seen, _pages = await _walk(qs, ("-weighted",))
    rows = await KpItem.objects.all()
    expected = [
        r.id for r in sorted(rows, key=lambda r: (-(r.hot * 3 + r.rising), -r.id))
    ]
    check(
        "an annotation sort key pages every row once, in order", seen == expected, seen
    )


async def test_annotation_key_beside_a_join() -> None:
    owner = KpOwner(hot=100.0)
    await owner.save()
    for i in range(1, ROWS + 1):
        await KpEntry(hot=float((i * 5) % 7), owner_id=owner.id).save()
    plain = KpEntry.objects.annotate(weighted=F("hot") * 3)
    joined = KpEntry.objects.join_related(owner="owner_id").annotate(
        weighted=F("hot") * 3
    )
    expected, _ = await _walk(plain, ("-weighted",))
    # Before the fix the second page raised (column reference "hot" is
    # ambiguous); the walk reaching the end is part of what is checked.
    walked, pages = await _walk(joined, ("-weighted",))
    rows = await KpEntry.objects.all()
    by_weight = [r.id for r in sorted(rows, key=lambda r: (-(r.hot * 3), -r.id))]
    check(
        "an annotation key pages a joined listing: every row once, in order",
        walked == expected == by_weight and len(pages) > 1,
        walked,
    )
    traversed = KpEntry.objects.join_related(owner="owner_id").annotate(
        owner_heat=F("owner_id__hot") + F("hot")
    )
    refused = ""
    try:
        await keyset_page(traversed, ordering=("-owner_heat",), cursor=None, limit=PAGE)
    except KeysetError as exc:
        refused = str(exc)
    check(
        "an annotation over a traversed column is refused by name, on page one",
        "owner_heat" in refused and "owner_id__hot" in refused,
        refused,
    )


async def test_listing_resolved_once() -> None:
    first = keyset_listing(KpItem.objects, ("-hot",), "test")
    again = keyset_listing(KpItem.objects.filter(rising__gte=0), ("-hot",), "test")
    keys = resolve_keys(KpItem.objects, ("-hot",), "test")
    scope = keyset_scope(KpItem.objects, keys)
    check(
        "one listing object per model and ordering, bound to its scope",
        first is again
        and first.keys == keys
        and first.scope == scope
        and first.fingerprint == listing_fingerprint(scope),
        first,
    )
    page = await keyset_page(
        KpItem.objects, ordering=("-hot",), cursor=None, limit=PAGE
    )
    check(
        "a cursor minted from the cached listing verifies under its scope",
        decode_cursor(page.next_cursor, scope) is not None,
    )
    plain = KpEntry.objects.annotate(heat=F("hot") * 2)
    await keyset_page(plain, ordering=("-heat",), cursor=None, limit=PAGE)
    traversed = KpEntry.objects.join_related(owner="owner_id").annotate(
        heat=F("owner_id__hot")
    )
    refused = ""
    try:
        await keyset_page(traversed, ordering=("-heat",), cursor=None, limit=PAGE)
    except KeysetError as exc:
        refused = str(exc)
    check(
        "a cached listing still checks the queryset's annotation keys",
        "owner_id__hot" in refused,
        refused,
    )


async def test_refusals_and_rest() -> None:
    refused = ""
    try:
        await keyset_page(KpItem.objects, ordering=("-hot",), cursor=None, limit=0)
    except KeysetError as exc:
        refused = str(exc)
    check("a limit below one is refused", "at least one row" in refused, refused)

    pag = CursorPagination()
    pag.page_size = PAGE
    pag.ordering = "-hot"
    request = Request(
        method="GET",
        path="/items",
        query_string="",
        body=b"",
        headers={},
        path_params={},
    )
    items = await pag.paginate_queryset(KpItem.objects, request)
    page = await keyset_page(KpItem.objects, ordering="-hot", cursor=None, limit=PAGE)
    keys = resolve_keys(KpItem.objects, "-hot", "test")
    check(
        "CursorPagination returns keyset_page's page and a cursor of the same listing",
        [i.id for i in items] == [i.id for i in page.items]
        and decode_cursor(pag._next_cursor, keyset_scope(KpItem.objects, keys))
        is not None,
    )
    tampered = _tamper(pag._next_cursor)
    for raw, reason in ((tampered, "signature"), ("garbage", "malformed")):
        bad = Request(
            method="GET",
            path="/items",
            query_string=f"cursor={raw}",
            body=b"",
            headers={},
            path_params={},
        )
        answer = None
        try:
            await CursorPagination().paginate_queryset(KpItem.objects, bad)
        except CursorRefused as exc:
            answer = exception_to_response(exc)
        body = fast_json_loads(answer.body) if answer is not None else {}
        check(
            f"CursorPagination answers a {reason} cursor 400 with the unified "
            f"body naming the reason, never a page",
            answer is not None
            and answer.status == 400
            and body["status"] == 400
            and f"cursor {reason}" in body["detail"],
            body,
        )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(KpItem, db=db, drop=True)
        await create_table_for_model(KpOwner, db=db, drop=True)
        await create_table_for_model(KpEntry, db=db, drop=True)
        for i in range(1, ROWS + 1):
            await KpItem(hot=float((i - 1) % 4), rising=float((i * 7) % 5)).save()
        await test_forward_and_back()
        await test_batches()
        await test_cursor_bound_to_listing()
        await test_cursor_bound_to_scope()
        test_unique_index_is_a_key()
        await test_annotation_key()
        await test_annotation_key_beside_a_join()
        await test_listing_resolved_once()
        await test_refusals_and_rest()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
