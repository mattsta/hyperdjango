"""``to_sql(kind="update")`` shows the statement ``update()`` sends.

``QuerySet.to_sql(kind="update", update_values=...)`` compiled its preview by
calling ``_build_update`` on the values it was handed. ``update()`` first runs
the values through ``_checked_update_values`` — the write authority's and the
tenant column's refusals, each literal through its field's validator, and
TimestampMixin's ``updated_at`` stamp added to the SET — and only then
compiles. So the preview of a TimestampMixin model showed a SET without
``updated_at``: a different statement, a different compiled-SQL cache entry,
and a value ``update()`` refuses previewed as if it were written. A debug
surface that shows something other than what runs is worse than none, since
it is read exactly when the ORM's behaviour is in question. A versioned
queryset's ``update()`` sends a superseding statement that keeps the replaced
version; its preview showed the plain in-place UPDATE.

What this proves, against a live database with every round trip captured by
the wire-call counter: for a TimestampMixin model the preview's SQL is the
SQL ``update()`` sends (with and without RETURNING), its SET names
``updated_at``, and its bind values carry the stamp as a datetime beside the
same user values; after ``update()`` compiled the statement, the preview is
that cache entry (the cache does not grow); a caller who names ``updated_at``
gets the same unstamped statement from both; a value the field refuses is
refused by the preview with the same errors ``update()`` raises, and no row
changes; and a versioned model's preview is the superseding statement its
``update()`` sends.

# hyper-test: db_isolated
"""

import asyncio
from datetime import datetime

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F
from hyperdjango.mixins import TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import _compiled_sql_cache
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.wirecalls import WireLog, watch_wire_calls
from hyperdjango.validation.core.validator import ValidationErrors

DB_URL = isolated_database_url()


class PvBook(TimestampMixin, Model):
    class Meta:
        table = "pv_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)
    score: int = Field(default=0, ge=0)


class PvDoc(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "pv_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)


def _update_calls(log: WireLog) -> list[str]:
    return [
        c.sql
        for c in log.calls
        if not c.is_transaction_control and "UPDATE" in c.sql.upper()
    ]


async def _sent(coro_factory) -> list[str]:
    log = WireLog()
    with watch_wire_calls(log):
        await coro_factory()
    return _update_calls(log)


async def test_timestamped(db: Database) -> None:
    print("\n── TimestampMixin update ──")
    book = PvBook(title="a", score=1)
    await book.save()
    qs = PvBook.objects.filter(title="a")

    sent = await _sent(lambda: qs.update(score=2))
    preview = qs.to_sql(kind="update", update_values={"score": 2})
    check(
        "preview SQL is the SQL update() sent",
        sent == [preview.sql],
        f"{sent} vs {preview.sql}",
    )
    check("preview SET names updated_at", '"updated_at"' in preview.sql, preview.sql)
    check(
        "preview binds the user value and the stamp as a datetime",
        preview.params[0] == 2
        and any(isinstance(p, datetime) for p in preview.params)
        and "a" in preview.params,
        repr(preview.params),
    )

    entries = len(_compiled_sql_cache)
    again = qs.to_sql(kind="update", update_values={"score": 2})
    check(
        "preview after update() is that cache entry",
        len(_compiled_sql_cache) == entries and again.sql == sent[0],
    )

    sent = await _sent(lambda: qs.update(score=3, returning=["id", "score"]))
    preview = qs.to_sql(
        kind="update", update_values={"score": 3}, update_returning=["id", "score"]
    )
    check(
        "RETURNING preview is the statement update(returning=) sent",
        sent == [preview.sql],
        f"{sent} vs {preview.sql}",
    )

    kept = F("updated_at")
    sent = await _sent(lambda: qs.update(score=4, updated_at=kept))
    preview = qs.to_sql(kind="update", update_values={"score": 4, "updated_at": kept})
    check(
        "naming updated_at: both keep it, same statement",
        sent == [preview.sql]
        and not any(isinstance(p, datetime) for p in preview.params),
        f"{sent} vs {preview.sql} {preview.params!r}",
    )

    write_error = ""
    try:
        await qs.update(score=-5)
    except ValidationErrors as exc:
        write_error = str(exc)
    preview_error = ""
    try:
        qs.to_sql(kind="update", update_values={"score": -5})
    except ValidationErrors as exc:
        preview_error = str(exc)
    check(
        "an invalid value is refused by the preview as by update()",
        write_error != "" and preview_error == write_error,
        f"write={write_error!r} preview={preview_error!r}",
    )
    row = await db.query_one("SELECT score FROM pv_books WHERE id = $1", book.id)
    check("the refused write changed nothing", row["score"] == 4, repr(row))


async def test_versioned(db: Database) -> None:
    print("\n── versioned update ──")
    doc = PvDoc(title="v1")
    await doc.save()
    qs = PvDoc.objects.filter(title="v1")
    sent = await _sent(lambda: qs.update(title="v2"))
    preview = PvDoc.objects.filter(title="v1").to_sql(
        kind="update", update_values={"title": "v2"}
    )
    check(
        "versioned preview is the superseding statement update() sent",
        sent == [preview.sql],
        f"{sent} vs {preview.sql}",
    )
    refused = ""
    try:
        qs.to_sql(kind="update", update_values={"version": 9})
    except ValueError as exc:
        refused = str(exc)
    check(
        "versioned preview refuses the bookkeeping columns as update() does",
        "cannot set ['version']" in refused,
        refused,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        for model in (PvBook, PvDoc):
            await create_table_for_model(model, db=db, drop=True)
        await test_timestamped(db)
        await test_versioned(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
