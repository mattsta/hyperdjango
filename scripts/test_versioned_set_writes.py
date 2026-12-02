# hyper-test: db_isolated
"""Every writer of a versioned table keeps the version it replaces.

What was wrong. ``VersionedMixin``'s invariants — every change keeps the
version it replaced, one current version per entity, history never rewritten
— lived only in ``VersionedMixin.save()``, and that save appended each new
version under a NEW primary key, so every foreign key, URL and timeline event
that named the entity kept naming its first version, which no default query
returns. Every other writer ignored the invariants. ``QuerySet.update()`` —
which hyperticket's 21 ticket state changes (state, assignee, team,
priority, merge, SLA, maintenance, workflow) all use, precisely because a
versioned save would have moved the ticket to a new id — rewrote the current
row in place with no version change and no history. The soft-delete verbs
(``objects.delete()``, ``instance.delete()``, ``restore()``) did the same on a
model that is both. ``bulk_update`` wrote over the current row in place;
``bulk_create`` left ``entity_id`` NULL (a first version no later save or
history read can find) or, given an ``entity_id``, minted a second current
version of an existing entity; ``loaddata`` upserted over a row in place.
Nothing in the table held "one current version per entity".

What the fix is. One statement shape, ``superseding_statement``: an UPDATE of
current versions whose SET raises ``version`` and whose ``RETURNING OLD``
feeds an INSERT of the replaced values as a history row, under the UPDATE's
row lock. The current row keeps its key. ``VersionedMixin.save()``,
``VersionedQuerySet.update()`` (the set-based verb, honouring the queryset's
soft-delete and tenant clauses), and the soft-delete verbs on a versioned
model all write through it. ``bulk_update`` is refused by name;
``bulk_create`` writes first versions only and sets their ``entity_id``;
``loaddata`` refuses to rewrite an existing versioned row and gives a loaded
first version its ``entity_id``. A partial unique index on ``entity_id WHERE
is_current`` holds one current version per entity for every writer.

What this proves, against a real database, by reading the rows back: a save
keeps the key and leaves v1 as history; a set-based update writes one new
version per matched row and keeps each replaced one (and ``returning=`` gives
the new values); a soft-deleted row is not matched unless the queryset asks
for it; ``with_versions().update()`` and a SET of the bookkeeping columns are
refused with the table unchanged; set-based and instance soft delete and
restore each write a version; a copy made stale by a set-based update is
refused on save; ``bulk_update`` is refused and ``bulk_create`` makes current
first versions naming themselves; the database refuses a second current row
written past the ORM; ``loaddata`` refuses to rewrite a versioned row and
loads a new one as a first version. And hyperticket's 21 ticket state
changes, all ``Ticket.objects.filter(...).update(...)``, reach the versioned
verb, with the ticket number unique among current versions only (a history
row repeats it).

Run: uv run hyper-test versioned_set_writes
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.fixtures import loaddata
from hyperdjango.mixins import (
    SoftDeleteMixin,
    TimestampMixin,
    VersionedMixin,
    VersionedQuerySet,
)
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import StaleObjectError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from services.hyperticket.models import Ticket

DB_URL = isolated_database_url()


class VswDoc(SoftDeleteMixin, VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "vsw_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    rank: int = Field(default=0)


Row = dict[str, object]


async def rows(db: Database) -> list[Row]:
    return [
        dict(r)
        for r in await db.query(
            "SELECT id, entity_id, version, is_current, is_deleted, title, rank "
            "FROM vsw_docs ORDER BY entity_id, version"
        )
    ]


def of(table: list[Row], entity_id: int) -> list[Row]:
    return [r for r in table if r["entity_id"] == entity_id]


async def refused(coro, kind: type[BaseException]) -> BaseException | None:
    try:
        await coro
    except kind as exc:
        return exc
    return None


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(VswDoc, db=db, drop=True)

        print("\n── save(): the current row keeps its key, v1 becomes history ──")
        doc = VswDoc(title="v1")
        await doc.save()
        key = doc.id
        doc.title = "v2"
        await doc.save()
        table = await rows(db)
        mine = of(table, key)
        check(
            "the entity is still its first key, now at version 2",
            doc.id == key and doc.entity_id == key and doc.version == 2,
            f"id={doc.id} entity={doc.entity_id} v{doc.version}",
        )
        check(
            "the current row holds v2 under the original key; v1 is kept as history",
            [(r["id"] == key, r["version"], r["is_current"], r["title"]) for r in mine]
            == [(False, 1, False, "v1"), (True, 2, True, "v2")],
            f"{mine}",
        )

        print("\n── objects.update(): one new version per matched row ──")
        other = VswDoc(title="o1")
        await other.save()
        gone = VswDoc(title="g1")
        await gone.save()
        await gone.delete()
        before = await rows(db)
        n = await VswDoc.objects.filter(id__in=[key, other.id, gone.id]).update(rank=7)
        table = await rows(db)
        check("update() reports the live rows it versioned", n == 2, f"{n}")
        check(
            "each updated entity has a new current version carrying the change",
            [(r["version"], r["rank"]) for r in of(table, key) if r["is_current"]]
            == [(3, 7)]
            and [
                (r["version"], r["rank"])
                for r in of(table, other.id)
                if r["is_current"]
            ]
            == [(2, 7)],
            f"{table}",
        )
        check(
            "the replaced versions are kept, unchanged, as history",
            [(r["version"], r["title"], r["rank"]) for r in of(table, key)]
            == [(1, "v1", 0), (2, "v2", 0), (3, "v2", 7)]
            and [(r["version"], r["rank"]) for r in of(table, other.id)]
            == [(1, 0), (2, 7)],
            f"{table}",
        )
        check(
            "a soft-deleted row is not matched, so it gains no version",
            of(table, gone.id) == of(before, gone.id),
            f"{of(table, gone.id)}",
        )
        returned = await VswDoc.objects.filter(id=other.id).update(
            title="o2", returning=["id", "title", "version"]
        )
        check(
            "returning= gives the new version's columns",
            returned == [{"id": other.id, "title": "o2", "version": 3}],
            f"{returned}",
        )
        n = await VswDoc.objects.with_deleted().filter(id=gone.id).update(rank=1)
        check(
            "with_deleted() widens the update to a soft-deleted row, versioned",
            n == 1 and [r["version"] for r in of(await rows(db), gone.id)] == [1, 2, 3],
            f"{of(await rows(db), gone.id)}",
        )

        print("\n── refusals leave the table unchanged ──")
        snapshot = await rows(db)
        for label, coro in (
            (
                "with_versions().update()",
                VswDoc.objects.with_versions().filter(id=key).update(rank=0),
            ),
            ("setting version", VswDoc.objects.filter(id=key).update(version=9)),
            (
                "setting is_current",
                VswDoc.objects.filter(id=key).update(is_current=False),
            ),
            ("setting entity_id", VswDoc.objects.filter(id=key).update(entity_id=1)),
            ("bulk_update", VswDoc.objects.bulk_update([doc], ["title"])),
            (
                "bulk_create of a later version",
                VswDoc.objects.bulk_create([VswDoc(title="x", entity_id=key)]),
            ),
        ):
            exc = await refused(coro, ValueError)
            check(f"{label} is refused by name", exc is not None, repr(exc))
        check("and nothing was written", await rows(db) == snapshot)

        print("\n── soft delete and restore on a versioned model version too ──")
        n = await VswDoc.objects.filter(id=other.id).delete()
        mine = of(await rows(db), other.id)
        check(
            "objects.delete() marks the current row deleted as a new version",
            n == 1
            and [(r["version"], r["is_current"], r["is_deleted"]) for r in mine]
            == [
                (1, False, False),
                (2, False, False),
                (3, False, False),
                (4, True, True),
            ],
            f"{mine}",
        )
        fresh = await VswDoc.objects.get(id=key)
        await fresh.delete()
        await fresh.restore()
        mine = of(await rows(db), key)
        check(
            "instance delete() and restore() each write a version",
            [(r["version"], r["is_deleted"]) for r in mine if r["version"] >= 3]
            == [(3, False), (4, True), (5, False)]
            and fresh.version == 5,
            f"v{fresh.version} {mine}",
        )

        print("\n── a copy made stale by a set-based write is refused ──")
        stale = await VswDoc.objects.get(id=key)
        await VswDoc.objects.filter(id=key).update(rank=42)
        stale.title = "from a stale copy"
        exc = await refused(stale.save(), StaleObjectError)
        current = await VswDoc.objects.get(id=key)
        check(
            "the stale save is refused and the set-based version stands",
            exc is not None and current.rank == 42 and current.title == "v2",
            f"{exc!r} {current.title!r} {current.rank}",
        )

        print("\n── bulk_create writes first versions ──")
        made = await VswDoc.objects.bulk_create(
            [VswDoc(title="b1"), VswDoc(title="b2")]
        )
        table = await rows(db)
        check(
            "each bulk-created row is a current first version naming itself",
            all(
                [(r["id"], r["version"], r["is_current"]) for r in of(table, m.id)]
                == [(m.id, 1, True)]
                and m.entity_id == m.id
                for m in made
            ),
            f"{[of(table, m.id) for m in made]}",
        )

        print("\n── the database holds one current version per entity ──")
        exc = await refused(
            db.execute(
                "INSERT INTO vsw_docs (entity_id, version, is_current, is_deleted, "
                "title, rank) VALUES ($1, 99, TRUE, FALSE, 'dup', 0)",
                key,
            ),
            IntegrityError,
        )
        check(
            "a second current row written past the ORM is a unique violation",
            exc is not None and exc.sqlstate == "23505",
            repr(exc),
        )

        print("\n── loaddata ──")
        snapshot = await rows(db)
        result = await loaddata(
            [{"model": "vsw_docs", "pk": key, "fields": {"title": "rewritten"}}],
            db=db,
        )
        check(
            "a record over an existing versioned row is refused by name",
            result.errors and "versioned" in result.errors[0],
            f"{result}",
        )
        check("and nothing was written", await rows(db) == snapshot)
        result = await loaddata(
            [{"model": "vsw_docs", "fields": {"title": "loaded"}}], db=db
        )
        loaded = [r for r in await rows(db) if r["title"] == "loaded"]
        check(
            "a new record loads as a current first version naming itself",
            not result.errors
            and len(loaded) == 1
            and loaded[0]["entity_id"] == loaded[0]["id"]
            and loaded[0]["version"] == 1
            and loaded[0]["is_current"] is True,
            f"{result} {loaded}",
        )

        print("\n── hyperticket's ticket writes reach the versioned verb ──")
        check(
            "Ticket.objects.update is the versioned update (every state change "
            "keeps the version it replaces and the ticket keeps its id)",
            type(Ticket.objects).update is VersionedQuerySet.update,
            f"{type(Ticket.objects).update.__qualname__}",
        )
        numbers = [
            idx
            for idx in Ticket._meta.indexes
            if idx.unique and "ticket_number" in idx.fields
        ]
        check(
            "a ticket number is unique among current versions only",
            len(numbers) == 1 and numbers[0].where == "is_current = TRUE",
            f"{numbers}",
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
