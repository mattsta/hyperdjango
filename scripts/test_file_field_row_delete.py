"""Deleting a row removes the files it named, after COMMIT.

What was wrong. ``Model.delete()`` and ``QuerySet.delete()`` removed the row
and nothing else: the model layer had no way to reach the storage a
FileField's file was saved to (the storage was an argument of
``save_uploaded_file`` and nowhere else), so every deleted row left its files
behind with nothing pointing at them. Removing them by hand before the row —
what the forms demo did — deleted the file even when the row's delete then
rolled back.

What the fix is. A model with a FileField/ImageField column declares its
storage (``Meta.file_storage``; refused at class creation without one), and
both delete paths read the paths the deleted rows held with ``RETURNING`` —
the rows', not a possibly stale or deferred instance's — and hand each file to
``defer_effect``: removed when the transaction commits, kept when it rolls
back, removed at once with none open. A file another row of the table still
names (an admin "save as new" copies the row, path and all) is kept.

What this proves, against a real database: an instance delete and a queryset
delete remove exactly the deleted rows' files; inside a transaction the files
are there until COMMIT and a rollback keeps them and the rows; an instance
read with only its key still removes the row's file; a file two rows share
survives the first delete and goes with the second; an empty path is nothing.

Measured peak RSS: 65 MB.

# hyper-test: db_isolated
"""

import asyncio
import contextlib

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    FileField,
    ImageField,
    Model,
    create_table_for_model,
    save_uploaded_file,
)
from hyperdjango.storage import MemoryStorage
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
STORAGE = MemoryStorage()
# A preview is an image column: its upload has to begin like a PNG.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


class FdDoc(TimestampMixin, Model):
    class Meta:
        table = "fd_docs"
        file_storage = STORAGE

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    document: str = FileField(upload_to="docs/")
    preview: str = ImageField(upload_to="previews/")


class Abort(Exception):
    """Raised to roll a block back."""


async def make(title: str, *, preview: bool = True) -> FdDoc:
    doc = FdDoc(title=title)
    await save_uploaded_file(doc, "document", b"d", f"{title}.txt")
    if preview:
        await save_uploaded_file(doc, "preview", PNG, f"{title}.png")
    return await doc.save()


async def present(*paths: str) -> list[bool]:
    return [await STORAGE.exists(p) for p in paths]


async def rows(db) -> int:
    return await db.query_val("SELECT COUNT(*) FROM fd_docs")


async def test_instance_delete(db) -> None:
    print("[instance] delete() removes the row's files")
    doc = await make("one")
    paths = (doc.document, doc.preview)
    check("both files were saved", await present(*paths) == [True, True], paths)
    deleted = await doc.delete()
    check(
        "outside a transaction: row and files go at once",
        deleted == 1 and await present(*paths) == [False, False],
        (deleted, await present(*paths)),
    )

    doc = await make("two")
    paths = (doc.document, doc.preview)
    with contextlib.suppress(Abort):
        async with db.transaction():
            await doc.delete(db=db)
            check(
                "inside a transaction the files are there until COMMIT",
                await present(*paths) == [True, True],
            )
            raise Abort
    check(
        "a rollback keeps the row and its files",
        await present(*paths) == [True, True]
        and await db.query_val("SELECT COUNT(*) FROM fd_docs WHERE id = $1", doc.id)
        == 1,
    )
    async with db.transaction():
        await doc.delete(db=db)
        check("still there before COMMIT", await present(*paths) == [True, True])
    check("gone after COMMIT", await present(*paths) == [False, False])

    doc = await make("three")
    paths = (doc.document, doc.preview)
    narrow = await FdDoc.objects.only("id").filter(id=doc.id).first()
    await narrow.delete()
    check(
        "an instance read with only its key removes the row's files",
        await present(*paths) == [False, False],
    )

    empty = await make("empty-preview", preview=False)
    check("an empty path column saves as empty", empty.preview == "")
    await empty.delete()
    check(
        "its delete removes the one file it named",
        not await STORAGE.exists(empty.document),
    )


async def test_queryset_delete(db) -> None:
    print("[queryset] QuerySet.delete() removes every deleted row's files")
    docs = [await make(f"bulk{i}") for i in range(3)]
    keep = await make("keep")
    doomed = [p for d in docs for p in (d.document, d.preview)]
    with contextlib.suppress(Abort):
        async with db.transaction():
            await FdDoc.objects.filter(title__startswith="bulk").delete()
            raise Abort
    check(
        "a rolled-back queryset delete keeps rows and files",
        all(await present(*doomed)) and await rows(db) >= 4,
    )
    count = await FdDoc.objects.filter(title__startswith="bulk").delete()
    check("it reports the rows it deleted", count == 3, count)
    check(
        "their files are gone",
        not any(await present(*doomed)),
        await present(*doomed),
    )
    check(
        "a row it did not delete keeps its files",
        await present(keep.document, keep.preview) == [True, True],
    )
    await keep.delete()


async def test_shared_file(db) -> None:
    print("[shared] a file two rows name survives the first delete")
    first = await make("original")
    copy = await FdDoc(
        title="copy", document=first.document, preview=first.preview
    ).save()
    paths = (first.document, first.preview)
    await first.delete()
    check(
        "the copy still names them, so they stay",
        await present(*paths) == [True, True],
    )
    await FdDoc.objects.filter(id=copy.id).delete()
    check("the last row's delete removes them", await present(*paths) == [False, False])


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(FdDoc, db=db, drop=True)
        await test_instance_delete(db)
        await test_queryset_delete(db)
        await test_shared_file(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
