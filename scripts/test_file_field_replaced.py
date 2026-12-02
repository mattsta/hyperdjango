"""Writing a new path into a file column removes the replaced file after COMMIT.

What was wrong
--------------
Only a DELETE removed stored files (``discard_deleted_row_files``). A row
whose FileField/ImageField column was written with a new path — a user
replacing their avatar through ``save_uploaded_file`` + ``save()``, a
set-based ``update(document=...)``, a ``bulk_update`` — kept the old path in
nothing and its file in the storage forever: one orphaned file per
replacement, with no row left to find it by.

What the fix is
---------------
Every UPDATE that writes a file column (instance ``save()``, ``update()``,
``bulk_update()``) returns each row's path before and after the statement
(PostgreSQL 18 ``RETURNING WITH (OLD AS ..., NEW AS ...)`` — the row's
paths, not a possibly stale instance's), and each path that changed is handed
to ``defer_effect`` under the rule a delete follows: removed when the
transaction commits, kept when it rolls back, removed at once with none open,
and kept while any row of the table still names it.

What this proves, against a real database: a ``save()`` that replaces a file
removes the old one and keeps the new; inside a transaction the old file is
there until COMMIT and a rollback keeps it; a file another row still names
survives its replacement on one row; ``update()`` (with and without
``returning``) and ``bulk_update()`` remove the files they replace and
``returning`` hands back only the columns asked for; re-saving the same path
removes nothing.

Run: uv run hyper-test file_field_replaced
"""

# hyper-test: db_isolated

import asyncio
import contextlib

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    FileField,
    Model,
    create_table_for_model,
    save_uploaded_file,
)
from hyperdjango.storage import MemoryStorage
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
STORAGE = MemoryStorage()


class FrDoc(TimestampMixin, Model):
    class Meta:
        table = "fr_docs"
        file_storage = STORAGE

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    document: str = FileField(upload_to="docs/")


class Abort(Exception):
    """Raised to roll a block back."""


async def make(name: str) -> FrDoc:
    doc = FrDoc(title=name)
    await save_uploaded_file(doc, "document", b"d", f"{name}.txt")
    return await doc.save()


async def stored(name: str) -> str:
    return await STORAGE.save(f"docs/{name}.txt", b"n")


async def test_save_replaces(db: Database) -> None:
    doc = await make("one")
    old = doc.document
    await save_uploaded_file(doc, "document", b"n", "one-new.txt")
    await doc.save()
    check(
        "save() with a new path removes the replaced file and keeps the new",
        not await STORAGE.exists(old) and await STORAGE.exists(doc.document),
        (old, doc.document),
    )

    same = doc.document
    doc.title = "renamed"
    doc.document = same
    await doc.save(update_fields=["title", "document"])
    check("re-saving the same path removes nothing", await STORAGE.exists(same))


async def test_transaction(db: Database) -> None:
    doc = await make("two")
    old = doc.document
    with contextlib.suppress(Abort):
        async with db.transaction():
            doc.document = await stored("two-new")
            await doc.save(db=db)
            check(
                "inside the transaction the old file stays", await STORAGE.exists(old)
            )
            raise Abort
    check("a rollback keeps the replaced file", await STORAGE.exists(old))
    row = await db.query_val("SELECT document FROM fr_docs WHERE id = $1", doc.id)
    check("and the row still names it", row == old, row)

    fresh = await FrDoc.objects.filter(id=doc.id).first()
    async with db.transaction():
        fresh.document = await stored("two-newer")
        await fresh.save(db=db)
        check("still there before COMMIT", await STORAGE.exists(old))
    check("gone after COMMIT", not await STORAGE.exists(old))


async def test_shared_file(db: Database) -> None:
    first = await make("three")
    shared = first.document
    copy = FrDoc(title="copy", document=shared)
    await copy.save()
    first.document = await stored("three-new")
    await first.save()
    check(
        "a file another row still names survives its replacement",
        await STORAGE.exists(shared),
    )
    copy.document = await stored("three-copy-new")
    await copy.save()
    check("and goes when the last row lets it go", not await STORAGE.exists(shared))


async def test_set_based(db: Database) -> None:
    doc = await make("four")
    old = doc.document
    new = await stored("four-new")
    count = await FrDoc.objects.filter(id=doc.id).update(document=new)
    check(
        "update() removes the file it replaced",
        count == 1 and not await STORAGE.exists(old) and await STORAGE.exists(new),
        count,
    )

    newer = await stored("four-newer")
    returned = await FrDoc.objects.filter(id=doc.id).update(
        document=newer, returning=["id", "document"]
    )
    check(
        "update(returning=...) returns only the columns asked for",
        returned == [{"id": doc.id, "document": newer}],
        returned,
    )
    check("and removes the file it replaced", not await STORAGE.exists(new))

    a = await make("five")
    b = await make("six")
    old_a, old_b = a.document, b.document
    a.document = await stored("five-new")
    b.document = await stored("six-new")
    written = await FrDoc.objects.bulk_update([a, b], ["document"])
    check(
        "bulk_update() removes each file it replaced",
        written == 2
        and not await STORAGE.exists(old_a)
        and not await STORAGE.exists(old_b)
        and await STORAGE.exists(a.document)
        and await STORAGE.exists(b.document),
        written,
    )


async def run_all(db: Database) -> None:
    await create_table_for_model(FrDoc, db=db, drop=True)
    await test_save_replaces(db)
    await test_transaction(db)
    await test_shared_file(db)
    await test_set_based(db)


def main() -> bool:
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
