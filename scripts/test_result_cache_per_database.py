"""A cached query result belongs to the database it was read from.

What was wrong
--------------
``QuerySet.all()`` keyed a cached result by its result plan (model, shape,
SQL), the generation, the version of each table it reads and the bind values
(``QueryCacheManager.make_result_key``). Nothing in that key named the
DATABASE, and the table versions were one counter per table NAME for the whole
process. So the same query through ``.using(other)``, through a router that
sends a model's reads elsewhere, or through a ``Meta.database`` binding built
the key the default database's read had built: whichever database was read
first filled the entry and every other database was handed its rows for the
TTL. And a write to ``orders`` in one database bumped the counter every
database's ``orders`` results were keyed by — invalidating results nothing had
changed, where the shared counter store (``hyper_query_cache_versions``) held
one row per table name for every database it versioned.

Why it mattered
---------------
Two databases with different data served each other's rows: an analytics
database's answer returned for the primary, one tenant database's rows for
another's. Nothing raised; the rows were well-formed and wrong.

The fix
-------
Each ``Database`` asks the server once what it is (``cache_source_now``): the
cluster's system identifier, the database and the schemas its search path
resolves to name its version DOMAIN; that plus the role and whether the server
is a standby name its RESULT identity, a small per-process tag pinned on the
Database. A result key carries the tag and its versions are read in the domain;
a write bumps its tables in the domain of the connection it went through. The
shared counter rows carry the domain in their key and in a ``database`` column.
Two handles to one database — two pools, two ``Database`` objects — resolve to
the same pinned source, so they share entries and each other's invalidations.

What this proves
----------------
Every check is on what a caller GETS or what a counter row HOLDS, against two
databases the runner provisions holding different rows under the same table:

  * the same query read through the default database and through
    ``.using(other)`` returns each database's own rows, first read and cached
    read alike — the check the defect fails;
  * a write on one database is seen there at once, and the other database's
    cached entry is still a hit with its own rows;
  * a router that sends a model's reads to the other database, and a model
    bound by ``Meta.database``, each return the other database's rows while
    ``.using()`` the default returns the default's;
  * a second, separately-pooled ``Database`` on the same database is handed the
    first one's cached entry, and a write through it invalidates the first
    one's reads;
  * with the shared counter store, a write on one database moves only that
    database's counter: its row names the database's domain, the other
    database's entry is still served;
  * a counter table in the shape before this change (a VARCHAR(255) slot and no
    ``database`` column) is brought to the model by the schema repair and then
    takes a counter write.

Run:  uv run hyper-test result_cache_per_database

Measured peak RSS: 32 MB (the runner's "Heaviest" table).
"""

# hyper-test: db_isolated
# hyper-test-databases: other

import asyncio

from hyperdjango.cache import (
    DATABASE_CACHE_TABLE,
    QUERY_CACHE_VERSIONS_TABLE,
    LocMemCache,
)
from hyperdjango.database import Database, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.multi_db import (
    ConnectionManager,
    DatabaseRouter,
    set_connections,
)
from hyperdjango.query_cache import (
    configure_query_cache,
    get_query_cache,
)
from hyperdjango.query_cache_versions import DatabaseCacheEntry, QueryCacheVersion
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
OTHER_URL = isolated_database_url(alias="other")

CACHE_TTL_SECONDS = 300
TABLE = "pdb_rows"


class PdbRow(TimestampMixin, Model):
    class Meta:
        table = TABLE
        cache_ttl_seconds = CACHE_TTL_SECONDS

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=100)


class PdbBoundRow(TimestampMixin, Model):
    """The same table, bound to the other database by ``Meta.database``."""

    class Meta:
        table = TABLE
        cache_ttl_seconds = CACHE_TTL_SECONDS
        database = "other"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=100)


class _ReadOther(DatabaseRouter):
    """Every read of ``PdbRow`` goes to the other database."""

    def db_for_read(self, model) -> str | None:
        return "other" if model is PdbRow else None


async def _read(qs) -> tuple[list[str], bool]:
    """The labels a cached read returns, and whether it was a cache hit."""
    cache = get_query_cache()
    before = cache.stats.hits
    rows = await qs.order_by("id").all()
    return [row.label for row in rows], cache.stats.hits == before + 1


async def _fresh_tables(main: Database, other: Database) -> None:
    for db, label in ((main, "main-a"), (other, "other-a")):
        await create_table_for_model(PdbRow, db=db, drop=True)
        await PdbRow(label=label).save(db=db)


async def check_using_reads_its_own_database(main: Database, other: Database) -> None:
    await get_query_cache().clear()
    first_main, _ = await _read(PdbRow.objects)
    first_other, _ = await _read(PdbRow.objects.using(other))
    check(
        "the default database's read returns the default's rows",
        first_main == ["main-a"],
        f"got {first_main!r}",
    )
    check(
        "the same query through using(other) returns the other database's rows",
        first_other == ["other-a"],
        f"got {first_other!r}",
    )
    again_main, hit_main = await _read(PdbRow.objects)
    again_other, hit_other = await _read(PdbRow.objects.using(other))
    check(
        "each database's repeat read is a hit on its own entry",
        hit_main
        and hit_other
        and again_main == ["main-a"]
        and again_other == ["other-a"],
        f"main {again_main!r} hit={hit_main}, other {again_other!r} hit={hit_other}",
    )
    check(
        "the two databases have different sources and version domains",
        main.cache_source is not None
        and other.cache_source is not None
        and main.cache_source.tag != other.cache_source.tag
        and main.cache_source.domain != other.cache_source.domain,
        f"{main.cache_source!r} / {other.cache_source!r}",
    )


async def check_write_invalidates_its_database_only(
    main: Database, other: Database
) -> None:
    await get_query_cache().clear()
    await _read(PdbRow.objects)
    await _read(PdbRow.objects.using(other))

    await PdbRow(label="main-b").save(db=main)
    other_rows, other_hit = await _read(PdbRow.objects.using(other))
    check(
        "a write on the default database leaves the other database's entry a hit",
        other_hit and other_rows == ["other-a"],
        f"got {other_rows!r} hit={other_hit}",
    )
    main_rows, main_hit = await _read(PdbRow.objects)
    check(
        "the written database's next read misses and returns the new row",
        not main_hit and main_rows == ["main-a", "main-b"],
        f"got {main_rows!r} hit={main_hit}",
    )

    await PdbRow(label="other-b").save(db=other)
    main_rows, main_hit = await _read(PdbRow.objects)
    check(
        "a write on the other database leaves the default's entry a hit",
        main_hit and main_rows == ["main-a", "main-b"],
        f"got {main_rows!r} hit={main_hit}",
    )
    other_rows, other_hit = await _read(PdbRow.objects.using(other))
    check(
        "the other database's next read returns its new row",
        not other_hit and other_rows == ["other-a", "other-b"],
        f"got {other_rows!r} hit={other_hit}",
    )


async def check_router_and_meta_database(main: Database, other: Database) -> None:
    manager = ConnectionManager()
    await manager.configure({"default": DB_URL, "other": OTHER_URL})
    set_connections(manager)
    try:
        await get_query_cache().clear()
        manager.router = _ReadOther()
        routed, _ = await _read(PdbRow.objects)
        check(
            "a router sending the model's reads to the other database returns its rows",
            routed == ["other-a", "other-b"],
            f"got {routed!r}",
        )
        explicit, _ = await _read(PdbRow.objects.using("default"))
        check(
            "using('default') beside that router returns the default's rows",
            explicit == ["main-a", "main-b"],
            f"got {explicit!r}",
        )
        manager.router = None
        bound, _ = await _read(PdbBoundRow.objects)
        check(
            "a model bound by Meta.database returns the other database's rows",
            bound == ["other-a", "other-b"],
            f"got {bound!r}",
        )
        overridden, _ = await _read(PdbBoundRow.objects.using(main))
        check(
            "the bound model read through using(main) returns the default's rows",
            overridden == ["main-a", "main-b"],
            f"got {overridden!r}",
        )
        check(
            "the manager's own pools name the same sources as the test's handles",
            manager["default"].cache_source is main.cache_source
            and manager["other"].cache_source is other.cache_source,
            f"{manager['default'].cache_source!r} / {manager['other'].cache_source!r}",
        )
    finally:
        await manager.close_all()
        set_connections(None)
        set_db(main)


async def check_two_handles_share(main: Database) -> None:
    second = Database(DB_URL, max_size=2)
    await second.connect()
    try:
        await get_query_cache().clear()
        await _read(PdbRow.objects)
        rows, hit = await _read(PdbRow.objects.using(second))
        check(
            "a second pool on the same database is handed the first one's entry",
            hit and rows == ["main-a", "main-b"],
            f"got {rows!r} hit={hit}",
        )
        check(
            "both handles hold the same pinned source",
            second.cache_source is main.cache_source,
            f"{second.cache_source!r} / {main.cache_source!r}",
        )
        await PdbRow(label="main-c").save(db=second)
        rows, hit = await _read(PdbRow.objects)
        check(
            "a write through the second handle invalidates the first one's reads",
            not hit and rows == ["main-a", "main-b", "main-c"],
            f"got {rows!r} hit={hit}",
        )
    finally:
        await second.disconnect()


async def check_shared_store_counters(main: Database, other: Database) -> None:
    await create_table_for_model(DatabaseCacheEntry, db=main)
    await create_table_for_model(QueryCacheVersion, db=main, drop=True)
    backend = DatabaseCache(main, default_ttl=CACHE_TTL_SECONDS)
    await backend.clear()
    configure_query_cache(backend=backend, default_ttl=CACHE_TTL_SECONDS, enabled=True)
    try:
        await _read(PdbRow.objects)
        await _read(PdbRow.objects.using(other))
        await PdbRow(label="main-d").save(db=main)

        other_rows, other_hit = await _read(PdbRow.objects.using(other))
        check(
            "shared store: a write on the default leaves the other's entry a hit",
            other_hit and other_rows == ["other-a", "other-b"],
            f"got {other_rows!r} hit={other_hit}",
        )
        main_rows, main_hit = await _read(PdbRow.objects)
        check(
            "shared store: the written database's read returns the new row",
            not main_hit and main_rows[-1] == "main-d",
            f"got {main_rows!r} hit={main_hit}",
        )
        rows = await main.query(
            f"SELECT database, version FROM {QUERY_CACHE_VERSIONS_TABLE} "  # noqa: S608 - constant table name
            "WHERE database <> ''"
        )
        domains = {row["database"] for row in rows}
        check(
            "shared store: the bumped counter row names the written database only",
            domains == {main.cache_source.domain},
            f"got {domains!r}, main {main.cache_source.domain!r}",
        )
    finally:
        configure_query_cache(
            backend=LocMemCache(max_size=500),
            default_ttl=CACHE_TTL_SECONDS,
            enabled=True,
        )


async def check_old_counter_table_is_repaired(main: Database) -> None:
    await main.execute(f"DROP TABLE IF EXISTS {QUERY_CACHE_VERSIONS_TABLE}")
    await main.execute(
        f"CREATE TABLE {QUERY_CACHE_VERSIONS_TABLE} ("
        "slot VARCHAR(255) PRIMARY KEY, version BIGINT NOT NULL DEFAULT 0, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
        "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
    )
    await main.execute(
        f"INSERT INTO {QUERY_CACHE_VERSIONS_TABLE} (slot, version) VALUES ('qcv:g', 7)"
    )
    await SchemaRepairer.repair_all(main, [QueryCacheVersion])
    backend = DatabaseCache(main, default_ttl=CACHE_TTL_SECONDS)
    long_domain = "x" * 400
    value = await backend.counter_incr(f"qcv:t:{len(long_domain)}:{long_domain}t", "d")
    rows = await main.query(
        f"SELECT slot, database, version FROM {QUERY_CACHE_VERSIONS_TABLE} "  # noqa: S608 - constant table name
        "ORDER BY version"
    )
    check(
        "the repaired counter table keeps its rows and takes a long, named counter",
        value == 1
        and [(r["database"], r["version"]) for r in rows] == [("d", 1), ("", 7)],
        f"value={value} rows={rows!r}",
    )


async def main() -> bool:
    configure_query_cache(
        backend=LocMemCache(max_size=500), default_ttl=CACHE_TTL_SECONDS, enabled=True
    )
    db = Database(DB_URL, max_size=4)
    other = Database(OTHER_URL, max_size=4)
    await db.connect()
    await other.connect()
    set_db(db)
    set_connections(None)
    try:
        await _fresh_tables(db, other)
        await check_using_reads_its_own_database(db, other)
        await check_write_invalidates_its_database_only(db, other)
        await check_router_and_meta_database(db, other)
        await check_two_handles_share(db)
        await check_shared_store_counters(db, other)
        await check_old_counter_table_is_repaired(db)
    finally:
        for conn in (db, other):
            await conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"DROP TABLE IF EXISTS {QUERY_CACHE_VERSIONS_TABLE}")
        await db.execute(f"DROP TABLE IF EXISTS {DATABASE_CACHE_TABLE}")
        await other.disconnect()
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
