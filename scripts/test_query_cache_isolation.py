"""Every write path defers its query-cache invalidation inside a transaction.

What was wrong
--------------
``_invalidate_or_defer`` existed precisely because bumping a table version
INSIDE an open transaction opens a window: a concurrent reader between the bump
and the COMMIT re-populates the NEW version key with the OLD committed rows, and
that entry then stands for the whole TTL. It was wired to the post_save /
post_delete signals only.

``QuerySet.update()``, ``delete()``, ``bulk_create()`` and ``bulk_update()`` do
not raise a per-row signal, so each called ``invalidate_table`` inline with no
transaction check. A set-based write inside ``async with db.transaction():`` —
the ordinary shape — therefore left the cache serving pre-write rows for the
full TTL, which is 120 s in ``services/blog_platform``.

The deferral could also not see a transaction open on a non-default
``Database``: it asked the process default, so a write through a
router-chosen, ``using()`` or per-tenant connection was judged against the wrong
session and invalidated inline, exactly where the deferral was needed.

Why it mattered
---------------
It is silent. Nothing raises, nothing logs, and the rows a caller receives are
well-formed — just the ones from before the write.

What this proves
----------------
One case per write path (``update``, ``update(returning=…)``, ``bulk_update``,
``delete``, ``bulk_create``, and ``Model.save()`` as the control that was
already correct), each run with a SECOND connection reading concurrently so the
pre-write rows are genuinely re-cached mid-transaction. Every check compares
what the CACHE serves after the COMMIT against what the table HOLDS.

The last check writes through a Database that is not the process default, which
asking the default could not have judged.

Reverting only the routing of a write path through ``invalidate_or_defer``
fails that path's check; reverting only the ``using`` the save signal carries
fails the non-default-database check.

Run:  uv run hyper-test query_cache_isolation

Measured peak RSS: 62 MB (run JSON ``peak_rss_mb``).
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.cache import LocMemCache
from hyperdjango.database import Database, set_db
from hyperdjango.models import Field, Model
from hyperdjango.query_cache import configure_query_cache, get_query_cache
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()

TABLE = "test_qc_iso"

CREATE = f"""CREATE TABLE {TABLE} (
    id integer PRIMARY KEY,
    title varchar(40) NOT NULL,
    v integer NOT NULL DEFAULT 0,
    tags jsonb
)"""


class CacheRow(Model):
    class Meta:
        table = TABLE
        cache_ttl_seconds = 60

    id: int = Field(primary_key=True)
    title: str = Field(max_length=40)
    v: int = Field(default=0)
    tags: dict[str, int] | None = Field(default=None)


async def _seed_one(db: Database) -> None:
    await reset_named_tables(db, [TABLE])
    await db.execute(
        f"INSERT INTO {TABLE} (id, title, v, tags) VALUES (1, 'original', 1, $1)",
        {"hits": 1},
    )
    await get_query_cache().invalidate_all()


async def _cached_rows(reader: Database) -> list[CacheRow]:
    return await CacheRow.objects.using(reader).all()


async def _write_path_is_fresh_after_commit(
    writer: Database, reader: Database, label: str, mutate, expected
) -> None:
    """Warm the cache, write inside a transaction while the OTHER connection
    keeps reading, and check what the cache serves once the COMMIT lands."""
    await _seed_one(writer)

    warm = await _cached_rows(reader)
    check(
        f"{label}: seed read is the pre-write state",
        [(r.id, r.v) for r in warm] == [(1, 1)],
        f"warm={[(r.id, r.v) for r in warm]!r}",
    )

    async with writer.transaction():
        await mutate(writer)
        # The other connection cannot see uncommitted rows, so this read caches
        # the PRE-write rows. Whether it does so under a key the COMMIT will
        # move is the whole question.
        await _cached_rows(reader)

    served = [(r.id, r.v) for r in await _cached_rows(reader)]
    truth = [
        (r["id"], r["v"])
        for r in await reader.query(f"SELECT id, v FROM {TABLE} ORDER BY id")
    ]
    check(
        f"{label}: the cached read after COMMIT is what the table holds",
        served == truth == expected,
        f"cache={served!r} table={truth!r} expected={expected!r}",
    )


async def _via_update(db: Database) -> None:
    await CacheRow.objects.using(db).filter(id=1).update(v=2)


async def _via_update_returning(db: Database) -> None:
    await CacheRow.objects.using(db).filter(id=1).update(v=3, returning=["id", "v"])


async def _via_bulk_update(db: Database) -> None:
    obj = (await CacheRow.objects.using(db).filter(id=1).all())[0]
    obj.v = 4
    await CacheRow.objects.using(db).bulk_update([obj], ["v"])


async def _via_delete(db: Database) -> None:
    await CacheRow.objects.using(db).filter(id=1).delete()


async def _via_bulk_create(db: Database) -> None:
    await CacheRow.objects.using(db).bulk_create(
        [CacheRow(id=2, title="added", v=5, tags=None)]
    )


async def _via_model_save(db: Database) -> None:
    obj = (await CacheRow.objects.using(db).filter(id=1).all())[0]
    obj.v = 6
    await obj.save(db)


async def _save_through_a_non_default_database(
    writer: Database, reader: Database
) -> None:
    """The deferral must follow the connection the write went through.

    The process default is set to the READER here, so a deferral that asks the
    default sees no open transaction and invalidates inline — exactly the
    window it exists to close.
    """
    await _seed_one(writer)
    set_db(reader)
    try:
        await _cached_rows(reader)
        obj = (await CacheRow.objects.using(writer).filter(id=1).all())[0]
        async with writer.transaction():
            obj.v = 7
            await obj.save(writer)
            await _cached_rows(reader)

        served = [(r.id, r.v) for r in await _cached_rows(reader)]
        check(
            "a save through a NON-DEFAULT Database inside a transaction defers "
            "its invalidation too",
            served == [(1, 7)],
            f"cache={served!r}",
        )
    finally:
        set_db(writer)


async def main() -> bool:
    # Two Database objects = two PostgreSQL sessions in one process. Pools are
    # deduplicated on (url, max_size, min_size, search_path) and pg.zig pins one
    # connection per thread, so the same key would share ONE session and the
    # reader would see the writer's uncommitted rows. A different max_size
    # forces a second pool.
    writer = Database(DB_URL, max_size=2)
    reader = Database(DB_URL, max_size=3)
    await writer.connect()
    await reader.connect()
    set_db(writer)
    configure_query_cache(backend=LocMemCache(max_size=1000), default_ttl=60)
    get_query_cache().enabled = True
    try:
        await writer.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await writer.execute(CREATE)

        for label, mutate, expected in (
            ("QuerySet.update()", _via_update, [(1, 2)]),
            ("QuerySet.update(returning=)", _via_update_returning, [(1, 3)]),
            ("QuerySet.bulk_update()", _via_bulk_update, [(1, 4)]),
            ("QuerySet.delete()", _via_delete, []),
            ("QuerySet.bulk_create()", _via_bulk_create, [(1, 1), (2, 5)]),
            ("Model.save()", _via_model_save, [(1, 6)]),
        ):
            await _write_path_is_fresh_after_commit(
                writer, reader, label, mutate, expected
            )

        await _save_through_a_non_default_database(writer, reader)

        await writer.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await writer.disconnect()
        await reader.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
