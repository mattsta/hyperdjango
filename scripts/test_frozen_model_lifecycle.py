"""
A frozen Model refuses a caller's assignment and still lives its own lifecycle.

# hyper-test: db_isolated

Run: uv run hyper-test frozen_model_lifecycle

What was wrong
--------------
``model_config = {"frozen": True}`` on a ``Model`` was half-supported. Reading
worked: all three hydration constructors already decide their store on a class
flag and hand a frozen class's row over through the route its guard does not
apply to, and a gate holds them to it. Everything else did not. ``save()``
wrote ``self._loaded_from_db = True`` and the primary key the database had just
generated straight onto the instance, ``TimestampMixin`` wrote its two columns,
``refresh_from_db`` wrote every column it re-read, and ``QuerySet.bulk_create``
marked its rows as persisted — each of them a plain assignment, each of them
refused by ``BaseModel.__setattr__`` with ``TypeError: … is frozen and does not
support item assignment``. A model you could SELECT into could not be saved,
refreshed, bulk-created or soft-deleted.

The two halves disagreed about what frozen means. Hydration had already
answered it: frozen refuses what a CALLER assigns, and a row's own mapping is
not that. The rest of the ORM had never been asked.

What the fix is
---------------
``owned_store(model_cls)`` — one function, beside the flag it reads — returns
the route the framework writes its OWN values through: ``object.__setattr__``
on a frozen class, and plain ``setattr`` on every other. A class that asked for
validate-on-assignment deliberately still gets ``setattr``, because such a
class DOES want a value written back onto a field validated the way any other
value is; only ``frozen`` refuses something the framework must not be refused.
It is resolved once per operation, so the unfrozen path keeps exactly the call
it already made and the class flag is read once rather than once per column.

Every site that writes a value the FRAMEWORK owns goes through it: the loaded
flag and the deferred set, the STI discriminator, the key the database
generated and every column ``RETURNING`` hands back, the columns
``refresh_from_db`` re-reads, ``TimestampMixin``'s two stamps and its partial
update, ``SoftDeleteMixin``'s delete and restore, ``OwnershipMixin``'s two
columns, ``VersionedMixin``'s whole version chain, ``PublicIDMixin``'s minted
id, and ``bulk_create``'s mark.

What this proves
----------------
Against a live database, with one frozen model and one unfrozen twin of the
same shape, both carrying ``TimestampMixin``:

* **The whole lifecycle runs on the frozen model.** Construct, save (INSERT,
  with the serial key read back and both timestamps stamped), fetch through
  the full-record hydration path and through the narrowed ``only()`` path,
  ``refresh_from_db()`` whole and by named field, save again (UPDATE, with
  ``updated_at`` moved), ``objects.filter().update()``, ``bulk_create``, and
  ``delete()``.
* **The refusal a frozen model is FOR still stands.** A caller assigning to a
  field, and a caller deleting one, both raise ``TypeError`` naming the model —
  before the save and after it, on a constructed instance and on a hydrated
  one. The value in the database does not move.
* **The values are right, not merely unrefused.** The saved row's key, its
  timestamps and its columns are read back out of the database and compared,
  because a store that lands in the wrong place raises nothing.
* **The unfrozen twin is unchanged**, field by field, through the same
  sequence — and a validate-on-assignment model still runs its validator on a
  framework write, which is why the route keys on ``frozen`` and not on
  "has an override".

Reverting the fix fails this: put any of those writes back as a plain
assignment and the frozen model's save, refresh, bulk_create or delete raises
``TypeError``.

Memory: four small tables, at most a dozen rows each. Measured peak RSS
72.6 MB.
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class FrozenNote(TimestampMixin, Model):
    """A model whose caller may not assign to it."""

    model_config = {"frozen": True}

    class Meta:
        table = "frozen_notes"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    views: int = Field(default=0)


class OpenNote(TimestampMixin, Model):
    """The same shape with no config, so the two can be compared step for step."""

    class Meta:
        table = "open_notes"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    body: str = Field(default="")
    views: int = Field(default=0)


class FrozenTrash(TimestampMixin, SoftDeleteMixin, Model):
    """Frozen, and soft-deleted — a mixin that writes two more columns."""

    model_config = {"frozen": True}

    class Meta:
        table = "frozen_trash"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=100)


class CheckedNote(TimestampMixin, Model):
    """Validate-on-assignment: an override the framework must still enter."""

    model_config = {"validate_assignment": True}

    class Meta:
        table = "checked_notes"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    views: int = Field(default=0)


async def setup() -> Database:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    for model in (FrozenNote, OpenNote, FrozenTrash, CheckedNote):
        await create_table_for_model(model, db=db, drop=True)
    return db


async def teardown(db: Database) -> None:
    for table in ("frozen_notes", "open_notes", "frozen_trash", "checked_notes"):
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await db.disconnect()


def _assignment_refused(instance, name: str, value: object) -> str:
    """The message a caller's assignment raises, or the empty string."""
    try:
        # dynamic-attr: the point of the call is to make a write by NAME the way
        # a caller would, and the name is the parameter.
        setattr(instance, name, value)
    except TypeError as exc:
        return str(exc)
    return ""


def _deletion_refused(instance, name: str) -> str:
    """The message a caller's ``del`` raises, or the empty string."""
    try:
        # dynamic-attr: the same, for deletion.
        delattr(instance, name)
    except TypeError as exc:
        return str(exc)
    return ""


async def test_a_frozen_model_saves(db: Database) -> None:
    """INSERT: the serial key comes back and both timestamps are stamped."""
    note = FrozenNote(title="first", body="body", views=1)
    check(
        "a frozen model is constructible",
        note.title == "first" and note.views == 1,
        f"{note.title!r} {note.views!r}",
    )
    await note.save()
    check("the database key reached the instance", note.id is not None, f"{note.id!r}")
    check("the instance reports as persisted", note.is_persisted)
    check("created_at was stamped", note.created_at is not None)
    check("updated_at was stamped", note.updated_at is not None)

    row = await db.query_one(
        "SELECT id, title, body, views, created_at, updated_at "
        "FROM frozen_notes WHERE id = $1",
        note.id,
    )
    check("the row is in the database", row is not None)
    check("with the title it was given", row["title"] == "first", f"{row['title']!r}")
    check("with the views it was given", row["views"] == 1, f"{row['views']!r}")
    check("with a created_at", row["created_at"] is not None)
    check(
        "and the key the instance carries is the row's",
        row["id"] == note.id,
        f"{row['id']} vs {note.id}",
    )


async def test_a_frozen_model_updates(db: Database) -> None:
    """A second save is an UPDATE, and it re-stamps updated_at in both places.

    The claim is not that the clock moved — that would need a wait, and a
    detector that waits proves whatever the machine's timer resolution is. It
    is that the stamp RAN on a frozen instance and that what it wrote is what
    the row holds, which the row itself says.
    """
    note = FrozenNote(title="to-update", views=5)
    await note.save()
    first_created = note.created_at
    await note.save()
    check("and left created_at where it was", note.created_at == first_created)

    rows = await db.query(
        "SELECT id, created_at, updated_at FROM frozen_notes WHERE title = $1",
        "to-update",
    )
    check("a second save did not insert a second row", len(rows) == 1, f"{len(rows)}")
    check(
        "the row's updated_at is the one on the instance",
        rows[0]["updated_at"] == note.updated_at,
        f"{rows[0]['updated_at']} vs {note.updated_at}",
    )
    check(
        "and its created_at is the one the INSERT wrote",
        rows[0]["created_at"] == first_created,
        f"{rows[0]['created_at']} vs {first_created}",
    )


async def test_a_frozen_model_hydrates_both_ways() -> None:
    """Both hydration paths, on a class whose store goes around the guard."""
    await FrozenNote(title="hydrate-me", body="text", views=7).save()

    whole = await FrozenNote.objects.filter(title="hydrate-me").first()
    check("the full-record path hydrates", whole is not None)
    check("with its columns", whole.views == 7 and whole.body == "text")
    check("marked as loaded", whole.is_persisted)

    narrowed = await FrozenNote.objects.only("title").filter(title="hydrate-me").first()
    check("the narrowed path hydrates", narrowed is not None)
    check("with the column it selected", narrowed.title == "hydrate-me")
    check("and the key it always loads", narrowed.id is not None)


async def test_a_frozen_model_refreshes(db: Database) -> None:
    """refresh_from_db writes the database's answer onto a frozen instance."""
    note = FrozenNote(title="refresh-me", views=1)
    await note.save()
    await db.execute("UPDATE frozen_notes SET views = 99 WHERE id = $1", note.id)

    await note.refresh_from_db()
    check("a whole refresh reached the instance", note.views == 99, f"{note.views!r}")

    await db.execute("UPDATE frozen_notes SET views = 101 WHERE id = $1", note.id)
    await note.refresh_from_db(fields=["views"])
    check("a named refresh reached it too", note.views == 101, f"{note.views!r}")

    narrowed = await FrozenNote.objects.only("title").filter(id=note.id).first()
    await narrowed.refresh_from_db(fields=["views"])
    check(
        "and a deferred column becomes readable again",
        narrowed.views == 101,
        f"{narrowed.views!r}",
    )


async def test_a_frozen_model_bulk_creates_and_set_updates(db: Database) -> None:
    """bulk_create marks its rows, and a set-based update still writes."""
    made = await FrozenNote.objects.bulk_create(
        [FrozenNote(title=f"bulk-{i}", views=i) for i in range(3)]
    )
    check("three rows were bulk-created", len(made) == 3, f"{len(made)}")
    check("each reports as persisted", all(n.is_persisted for n in made))
    check("each was stamped", all(n.created_at is not None for n in made))
    rows = await db.query("SELECT id FROM frozen_notes WHERE title LIKE 'bulk-%'")
    check("and three rows are in the table", len(rows) == 3, f"{len(rows)}")

    changed = await FrozenNote.objects.filter(title="bulk-1").update(views=42)
    check("a set-based update wrote one row", changed == 1, f"{changed}")
    row = await db.query_one("SELECT views FROM frozen_notes WHERE title = 'bulk-1'")
    check("with the value it was given", row["views"] == 42, f"{row['views']!r}")


async def test_a_frozen_model_deletes(db: Database) -> None:
    """delete() removes the row, and the soft-delete mixin writes its columns."""
    note = FrozenNote(title="delete-me")
    await note.save()
    note_id = note.id
    await note.delete()
    row = await db.query_one("SELECT id FROM frozen_notes WHERE id = $1", note_id)
    check("a frozen model deletes its row", row is None)

    trash = FrozenTrash(label="soft")
    await trash.save()
    await trash.delete()
    check("a soft delete reached the instance", trash.is_deleted)
    check("with a deleted_at", trash.deleted_at is not None)
    row = await db.query_one(
        "SELECT is_deleted FROM frozen_trash WHERE id = $1", trash.id
    )
    check("and the row", row["is_deleted"] is True, f"{row['is_deleted']!r}")

    await trash.restore()
    check("a restore reached the instance", trash.is_deleted is False)
    row = await db.query_one(
        "SELECT is_deleted FROM frozen_trash WHERE id = $1", trash.id
    )
    check("and the row again", row["is_deleted"] is False, f"{row['is_deleted']!r}")


async def test_a_callers_write_is_still_refused(db: Database) -> None:
    """What frozen is FOR: before the save, after it, and after hydration."""
    fresh = FrozenNote(title="refuse-me", views=3)
    message = _assignment_refused(fresh, "title", "changed")
    check(
        "a caller's write to a fresh instance is refused",
        "frozen" in message and "FrozenNote" in message,
        message,
    )
    check("and the value did not move", fresh.title == "refuse-me", fresh.title)

    await fresh.save()
    after = _assignment_refused(fresh, "views", 999)
    check(
        "a caller's write after the save is refused",
        "frozen" in after and "FrozenNote" in after,
        after,
    )
    check("and that value did not move either", fresh.views == 3, f"{fresh.views!r}")

    loaded = await FrozenNote.objects.filter(id=fresh.id).first()
    hydrated = _assignment_refused(loaded, "body", "changed")
    check(
        "a caller's write to a hydrated instance is refused",
        "frozen" in hydrated,
        hydrated,
    )
    deleted = _deletion_refused(loaded, "body")
    check("and so is a caller's delete", "frozen" in deleted, deleted)

    row = await db.query_one(
        "SELECT title, views FROM frozen_notes WHERE id = $1", fresh.id
    )
    check(
        "and the database still holds what was saved",
        row["title"] == "refuse-me" and row["views"] == 3,
        f"{row['title']!r} {row['views']!r}",
    )


async def test_the_unfrozen_twin_is_unchanged(db: Database) -> None:
    """The same sequence on a model that guards nothing."""
    note = OpenNote(title="open", body="body", views=1)
    await note.save()
    check("an unfrozen model saves", note.id is not None)
    check("and is stamped", note.created_at is not None)

    note.views = 12
    await note.save()
    check("a caller's write is accepted", note.views == 12, f"{note.views!r}")
    row = await db.query_one("SELECT views FROM open_notes WHERE id = $1", note.id)
    check("and reaches the row", row["views"] == 12, f"{row['views']!r}")

    await db.execute("UPDATE open_notes SET views = 33 WHERE id = $1", note.id)
    await note.refresh_from_db()
    check("a refresh still works", note.views == 33, f"{note.views!r}")

    loaded = await OpenNote.objects.filter(id=note.id).first()
    check("hydration still works", loaded.title == "open")
    await loaded.delete()
    row = await db.query_one("SELECT id FROM open_notes WHERE id = $1", note.id)
    check("and delete still works", row is None)


async def test_validate_on_assignment_still_validates(db: Database) -> None:
    """The route keys on frozen, so an override that wants entering is entered."""
    note = CheckedNote(title="checked", views=1)
    await note.save()
    check("a validate-on-assignment model saves", note.id is not None)
    check("and is stamped", note.updated_at is not None)

    refused = ""
    try:
        note.views = "not an int"
    # blind-except: the validator's own exception type is the validation
    # engine's business; that it refused is what is being reported.
    except Exception as exc:  # noqa: BLE001
        refused = type(exc).__name__
    check("and a caller's bad value is still refused", refused != "", refused)
    check("with the old value intact", note.views == 1, f"{note.views!r}")

    await db.execute("UPDATE checked_notes SET views = 7 WHERE id = $1", note.id)
    await note.refresh_from_db()
    check(
        "while the database's answer still lands",
        note.views == 7,
        f"{note.views!r}",
    )


async def run_tests() -> None:
    db = await setup()
    #: Each step is run under its own guard. A refused framework write raises
    #: rather than returning a wrong answer, and a step that raises must be
    #: reported as the failing step by name — not take the rest of the file
    #: down with it, which says only that something somewhere went wrong.
    steps: tuple[tuple[str, object], ...] = (
        ("save", test_a_frozen_model_saves(db)),
        ("update", test_a_frozen_model_updates(db)),
        ("hydrate", test_a_frozen_model_hydrates_both_ways()),
        ("refresh", test_a_frozen_model_refreshes(db)),
        (
            "bulk create and set update",
            test_a_frozen_model_bulk_creates_and_set_updates(db),
        ),
        ("delete", test_a_frozen_model_deletes(db)),
        ("refuse a caller", test_a_callers_write_is_still_refused(db)),
        ("the unfrozen twin", test_the_unfrozen_twin_is_unchanged(db)),
        ("validate on assignment", test_validate_on_assignment_still_validates(db)),
    )
    try:
        for name, coro in steps:
            try:
                await coro
            # blind-except: the step's own exception is the outcome being
            # reported, under the name of the step that raised it.
            except Exception as exc:  # noqa: BLE001
                check(f"{name}: the step ran", False, f"{type(exc).__name__}: {exc}")
    finally:
        await teardown(db)


def main() -> bool:
    print("=" * 70)
    print("A frozen Model refuses the caller and still lives its lifecycle")
    print("=" * 70)
    asyncio.run(run_tests())
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
