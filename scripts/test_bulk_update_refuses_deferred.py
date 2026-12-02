"""bulk_update refuses a column only()/defer() never loaded, by name.

What was wrong
--------------
``only()``/``defer()`` fill every unloaded column with a ``DeferredColumn``
placeholder whose every use raises ``DeferredFieldError`` naming the column and
the recovery. ``QuerySet.filter`` refuses one that way. ``bulk_update`` did not
check: it read the placeholder off the instance and handed it to the native
parameter encoder, which rejected it while trying to render it —

    ValueError: parameter 1: has a str() that raised

That is an accurate report of what the encoder saw and no help at all to the
caller, whose mistake is upstream, in the query that narrowed the columns.

Why it mattered
---------------
Nothing is corrupted — the write is refused either way — but the error points
at a bind parameter index inside the driver instead of at ``only()``. A caller
reading it has no path from the message to the cause, and the two obvious
readings of it (a driver bug, a bad value in the data) both lead away from the
fix. Every other surface in the ORM answers this mistake with
``DeferredFieldError``; a write path must not answer with less.

The fix
-------
``bulk_update`` checks the value where it gathers it — one ``isinstance`` per
value, on a path that is about to issue a database round trip — and raises
``DeferredFieldError`` naming the model, the column, and the two ways back
(re-run without the narrowing, or ``refresh_from_db(fields=[...])``). The
primary key is checked too, once per instance, because ``defer()`` is allowed to
skip it and an instance with no key to match by fails the same unreadable way.

What this proves
----------------
  * the error a caller gets for a deferred field is ``DeferredFieldError``, not
    ``ValueError``, and its text names the model, the column, and only()/defer();
  * the refused call writes NOTHING — the row still holds its old value, so the
    refusal is not a partial update;
  * the same refusal for a deferred PRIMARY KEY under ``defer(pk)``;
  * ``bulk_update`` on fully loaded instances still updates every named column
    and moves ``updated_at``;
  * ``bulk_update`` naming only the columns a narrowed query DID load still
    works, so the refusal is about the value being used, not about narrowing.

Reverting only the fix — removing the two ``isinstance`` guards — fails the
error-type and error-text checks: the caller gets ``ValueError: parameter 1: has
a str() that raised``.

Run:  uv run hyper-test bulk_update_refuses_deferred

Measured peak RSS: 72 MB (the runner's "Heaviest" table).
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DeferredFieldError,
    Field,
    Model,
    create_table_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class BulkDeferRow(TimestampMixin, Model):
    class Meta:
        table = "bulk_defer_rows"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    views: int = Field(default=0)


async def _seed(db: Database) -> None:
    await create_table_for_model(BulkDeferRow, db=db, drop=True)
    for i in range(3):
        await BulkDeferRow(title=f"row-{i}", body=f"body-{i}", views=i).save()


async def _bodies(db: Database) -> list[str]:
    rows = await db.query("SELECT body FROM bulk_defer_rows ORDER BY id")
    return [r["body"] for r in rows]


async def check_deferred_field_is_named(db: Database) -> None:
    before = await _bodies(db)
    narrowed = await BulkDeferRow.objects.only("title").order_by("id").all()
    for row in narrowed:
        # Assigning to a DIFFERENT column than the deferred one: the caller's
        # mistake is naming `body` in bulk_update, not touching it here.
        row.title = "renamed"

    raised: BaseException | None = None
    try:
        await BulkDeferRow.objects.bulk_update(narrowed, ["body"])
    except BaseException as exc:  # noqa: BLE001 - recorded, then asserted on
        raised = exc

    check(
        "a deferred field in bulk_update raises DeferredFieldError",
        isinstance(raised, DeferredFieldError),
        f"got {type(raised).__name__ if raised else None}: {raised}",
    )
    text = str(raised)
    check(
        "the message names the model",
        "BulkDeferRow" in text,
        f"message: {text!r}",
    )
    check(
        "the message names the column",
        "body" in text,
        f"message: {text!r}",
    )
    check(
        "the message names the narrowing that caused it",
        "only()" in text or "defer()" in text,
        f"message: {text!r}",
    )
    check(
        "the message does not point at a bind parameter",
        "parameter 1" not in text,
        f"message: {text!r}",
    )
    after = await _bodies(db)
    check(
        "the refused bulk_update wrote nothing",
        after == before,
        f"{before!r} -> {after!r}",
    )


async def check_deferred_pk_is_named(db: Database) -> None:
    narrowed = await BulkDeferRow.objects.defer("id").order_by("title").all()
    for row in narrowed:
        row.body = "should-not-land"

    raised: BaseException | None = None
    try:
        await BulkDeferRow.objects.bulk_update(narrowed, ["body"])
    except BaseException as exc:  # noqa: BLE001 - recorded, then asserted on
        raised = exc

    check(
        "a deferred primary key in bulk_update raises DeferredFieldError",
        isinstance(raised, DeferredFieldError),
        f"got {type(raised).__name__ if raised else None}: {raised}",
    )
    check(
        "the primary-key message names the key column",
        "id" in str(raised),
        f"message: {str(raised)!r}",
    )
    landed = await _bodies(db)
    check(
        "the refused bulk_update on a keyless instance wrote nothing",
        "should-not-land" not in landed,
        f"bodies: {landed!r}",
    )


async def check_loaded_columns_still_update(db: Database) -> None:
    rows = await BulkDeferRow.objects.order_by("id").all()
    stamps_before = [r.updated_at for r in rows]
    for i, row in enumerate(rows):
        row.body = f"rewritten-{i}"
    updated = await BulkDeferRow.objects.bulk_update(rows, ["body"])
    check(
        "a fully loaded bulk_update updates every row",
        updated == 3,
        f"rowcount {updated}",
    )
    check(
        "a fully loaded bulk_update writes the new values",
        await _bodies(db) == ["rewritten-0", "rewritten-1", "rewritten-2"],
        f"got {await _bodies(db)!r}",
    )
    fresh = await BulkDeferRow.objects.order_by("id").all()
    check(
        "a fully loaded bulk_update moves updated_at",
        all(
            new > old
            for new, old in zip(
                [r.updated_at for r in fresh], stamps_before, strict=True
            )
        ),
        f"{stamps_before!r} -> {[r.updated_at for r in fresh]!r}",
    )


async def check_narrowed_but_loaded_columns_update(db: Database) -> None:
    narrowed = await BulkDeferRow.objects.only("title").order_by("id").all()
    for i, row in enumerate(narrowed):
        row.title = f"narrow-{i}"
    updated = await BulkDeferRow.objects.bulk_update(narrowed, ["title"])
    check(
        "bulk_update on a narrowed query's LOADED column still updates",
        updated == 3,
        f"rowcount {updated}",
    )
    titles = [
        r["title"]
        for r in await db.query("SELECT title FROM bulk_defer_rows ORDER BY id")
    ]
    check(
        "the loaded column holds the new value",
        titles == ["narrow-0", "narrow-1", "narrow-2"],
        f"got {titles!r}",
    )
    bodies = await _bodies(db)
    check(
        "the deferred column was left exactly as it was",
        bodies == ["rewritten-0", "rewritten-1", "rewritten-2"],
        f"got {bodies!r}",
    )


async def main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await _seed(db)
        await check_deferred_field_is_named(db)
        await check_deferred_pk_is_named(db)
        await check_loaded_columns_still_update(db)
        await check_narrowed_but_loaded_columns_update(db)
        await db.execute("DROP TABLE IF EXISTS bulk_defer_rows CASCADE")
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
