"""A value a BuildOnceCache holds belongs to the database it was built from.

What was wrong
--------------
``BuildOnceCache`` keyed a built value by the immutable id of the row it was
built from, and nothing else. A process that reads more than one database — a
``using()`` call, a router, a ``Meta.database`` binding, a tenant database, a
test with two isolated databases — builds from row id 7 in database A and is
then asked for row id 7 in database B: the cache answered with A's value, for
the life of the process, and nothing raised.

The fix
-------
A cache keeps one shelf per database, named by the identity the platform
already asks each database's server for (``Database.cache_source_now``: the
cluster, the database, the schemas its search path reaches, the role, standby
or not — never the URL). ``cache.on(db)`` is that database's shelf; ``None``
is the database a query without ``using()`` reads.

What this proves, against two databases the runner provisions holding
different rows under the same table and the same ids:

  * a value built from row N read through database A and one built from row
    N read through database B are both kept, and each reader gets its own
    database's value;
  * a lookup naming no database reads the default database's shelf, whether
    the default is the process default (``set_db``) or a connection manager's
    ``"default"``;
  * a second, separately pooled handle to database A is handed A's shelf and
    A's value, because the identity is the server's, not the handle's.

Run:  uv run hyper-test buildonce_per_database

Measured peak RSS: below the runner's sampling (the file finishes in about
0.4 s; peak_rss_mb 0.0 in the run JSON) — three small pools and one row per
database.
"""

# hyper-test: db_isolated
# hyper-test-databases: other

import asyncio
from dataclasses import dataclass

from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.multi_db import ConnectionManager, set_connections
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
OTHER_URL = isolated_database_url(alias="other")

TABLE = "bopd_rows"
ROW_ID = 7


class BopdRow(TimestampMixin, Model):
    class Meta:
        table = TABLE

    id: int = Field(primary_key=True)
    label: str = Field(max_length=100)


@dataclass(frozen=True, slots=True)
class Built:
    """What a request builds from one row: here, just the row's label."""

    row_id: int
    label: str


_CACHE: BuildOnceCache[int, Built] = BuildOnceCache("test.per_database", 8)


async def _built(row_id: int, db: Database | None) -> Built:
    """The value for ``row_id`` in ``db``, built once per database."""
    shelf = _CACHE.on(db)
    found = shelf.get(row_id)
    if found is not None:
        return found
    qs = BopdRow.objects.filter(id=row_id)
    row = await (qs if db is None else qs.using(db)).get()
    return shelf.put(row_id, Built(row.id, row.label))


async def _fresh_tables(main: Database, other: Database) -> None:
    for db, label in ((main, "row 7 of main"), (other, "row 7 of other")):
        await create_table_for_model(BopdRow, db=db, drop=True)
        await BopdRow(id=ROW_ID, label=label).save(db=db)


async def check_each_database_its_own(main: Database, other: Database) -> None:
    print("\n== the same row id in two databases: two values ==")
    from_main = await _built(ROW_ID, main)
    from_other = await _built(ROW_ID, other)
    check(
        "the reader of main gets main's row",
        from_main.label == "row 7 of main",
        from_main.label,
    )
    check(
        "the reader of the other database gets its own row, not main's",
        from_other.label == "row 7 of other",
        from_other.label,
    )
    check(
        "read back, each database's value is the one stored for it",
        _CACHE.get(ROW_ID, main) is from_main
        and _CACHE.get(ROW_ID, other) is from_other,
    )
    check(
        "the two databases are two shelves",
        _CACHE.on(main) is not _CACHE.on(other) and _CACHE.stats().databases == 2,
        str(_CACHE.stats()),
    )


async def check_default_database(main: Database, other: Database) -> None:
    print("\n== naming no database reads the default ==")
    set_db(other)
    check(
        "with the other database as the process default, None reads its value",
        _CACHE.get(ROW_ID) is _CACHE.get(ROW_ID, other)
        and (await _built(ROW_ID, None)).label == "row 7 of other",
    )
    manager = ConnectionManager()
    await manager.configure({"default": {"url": DB_URL, "max_size": 2}})
    set_connections(manager)
    # configure() installs its default as the process default too; put the
    # other database back there, so the check shows which one a lookup reads.
    set_db(other)
    try:
        check(
            "a connection manager's default is the default a lookup reads",
            _CACHE.on() is _CACHE.on(main)
            and (await _built(ROW_ID, None)).label == "row 7 of main",
        )
    finally:
        set_connections(None)
        await manager.close_all()
        set_db(main)


async def check_second_handle_shares(main: Database) -> None:
    print("\n== a second handle to one database shares its shelf ==")
    again = Database(DB_URL, max_size=2)
    await again.connect()
    try:
        check(
            "a separately pooled handle to main is named as main",
            _CACHE.on(again) is _CACHE.on(main),
        )
        check(
            "and is handed main's value without building",
            _CACHE.get(ROW_ID, again) is _CACHE.get(ROW_ID, main),
        )
    finally:
        await again.disconnect()


async def check_recreated_schema_is_a_new_shelf(main: Database) -> None:
    """A schema dropped and created again under the same name is new tables
    whose row ids restart: a handle reaching it is not handed the old
    tables' shelf (the domain carries each schema's OID, the database's OID
    and the cluster's timeline, not only names)."""
    print("\n== a recreated schema of the same name: a new shelf ==")
    schema = "bopd_recreated"
    await main.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    await main.execute(f"CREATE SCHEMA {schema}")
    before = Database(DB_URL, max_size=2, search_path=schema)
    await before.connect()
    try:
        first = before.cache_source_now()
    finally:
        await before.disconnect()
    await main.execute(f"DROP SCHEMA {schema} CASCADE")
    await main.execute(f"CREATE SCHEMA {schema}")
    after = Database(DB_URL, max_size=2, search_path=schema)
    await after.connect()
    try:
        second = after.cache_source_now()
    finally:
        await after.disconnect()
        await main.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    check(
        "the same name recreated is another domain and another shelf identity",
        first is not None
        and second is not None
        and first.domain != second.domain
        and first.tag != second.tag,
        f"{first} {second}",
    )


async def main() -> bool:
    db = Database(DB_URL, max_size=4)
    other = Database(OTHER_URL, max_size=4)
    await db.connect()
    await other.connect()
    set_db(db)
    set_connections(None)
    try:
        await _fresh_tables(db, other)
        await check_each_database_its_own(db, other)
        await check_default_database(db, other)
        await check_second_handle_shares(db)
        await check_recreated_schema_is_a_new_shelf(db)
    finally:
        for conn in (db, other):
            await conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await other.disconnect()
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
