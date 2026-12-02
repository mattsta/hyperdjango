"""Every pooled connection reports UTC, including the ones opened later.

The TIMESTAMPTZ decoder attaches ``tzinfo=utc`` to whatever microseconds the
server sends, and that is only correct while the session's timezone is UTC:
PostgreSQL renders TIMESTAMPTZ in the session zone, so a connection set to
anything else hands back a server-local wall clock wearing a UTC label — an
instant wrong by the server's offset, and invisible on a server that already
runs UTC.

The pin used to be a ``SET timezone`` statement issued once after the pool was
created, which reached exactly one connection. Pools now open most of their
connections on demand, and reopen them after a drop, so the interesting
connection is never the first one. These tests therefore force the pool to
grow — on other threads, which is how the native driver hands a caller its own
connection — and ask each one what it believes.

Run: uv run hyper-test session_timezone
"""

# hyper-test: db_isolated
# hyper-test-isolation: database
#
# A database of its own, not a schema in the run's shared one. The hazard this
# file has to bring is a DATABASE-scoped default (``ALTER DATABASE … SET
# timezone``), which every connection any other file opened while it was set
# would inherit; a schema cannot contain that. The file already knew it was
# altering something it did not own — it resets the zone afterwards "so a
# shared (non-isolated) database is not left carrying this file's hazard". The
# reset closes the window at the end; this marker means there is no window.

import asyncio
import threading

from hyperdjango.conf import split_search_path
from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

# Enough concurrent work to force the pool past its eager connections, which
# default to a small pre-warm rather than the whole pool.
GROWTH_THREADS = 8

# The database's own default, set by this file before it opens anything. A
# connection carrying the startup parameter overrides it; a connection relying
# on a post-connect `SET` that reached some other connection does not. Without
# this the whole file would pass on any server already running UTC, which is
# most of them — the guard has to bring its own hazard.
HOSTILE_ZONE = "America/New_York"


async def test_first_connection_is_utc(db: Database) -> None:
    """The connection the pool opens eagerly — the one the old pin reached."""
    zone = await db.query_val("SHOW timezone")
    check("the first connection reports UTC", zone == "UTC", f"got {zone!r}")


def _zone_on_this_thread() -> str:
    """Ask a freshly grown connection for its timezone, from a new thread.

    Each thread gets its own event loop and its own Database, so the pool has
    to open a connection for it rather than handing back the warm one.
    """
    db = Database(DB_URL)

    async def run() -> str:
        await db.connect()
        try:
            return await db.query_val("SHOW timezone")
        finally:
            await db.disconnect()

    return asyncio.run(run())


async def test_grown_connections_are_utc() -> None:
    """A connection opened on demand, after configure, carries the same pin."""
    zones: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            zone = _zone_on_this_thread()
        except Exception as exc:  # noqa: BLE001 — reported, not swallowed
            with lock:
                errors.append(repr(exc))
            return
        with lock:
            zones.append(zone)

    threads = [threading.Thread(target=worker) for _ in range(GROWTH_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check("every growth thread answered", not errors, f"errors={errors}")
    check(
        f"all {GROWTH_THREADS} grown connections report UTC",
        len(zones) == GROWTH_THREADS and set(zones) == {"UTC"},
        f"zones={sorted(set(zones))} count={len(zones)}",
    )


async def test_timestamptz_agrees_across_connections(db: Database) -> None:
    """The same stored instant reads identically on the first and a grown one.

    This is the consequence the pin exists for: if a later connection rendered
    in the server's zone, the two reads would differ by that offset while both
    claimed UTC.
    """
    table = "session_timezone_probe"
    await db.execute(f"DROP TABLE IF EXISTS {table}")
    await db.execute(f"CREATE TABLE {table} (id INT PRIMARY KEY, at TIMESTAMPTZ)")
    await db.execute(
        f"INSERT INTO {table} (id, at) VALUES ($1, $2)",
        1,
        "2026-06-15 12:34:56+00",
    )

    first = await db.query_val(f"SELECT at FROM {table} WHERE id = 1")

    def read_on_new_thread() -> object:
        other = Database(DB_URL)

        async def run() -> object:
            await other.connect()
            try:
                return await other.query_val(f"SELECT at FROM {table} WHERE id = 1")
            finally:
                await other.disconnect()

        return asyncio.run(run())

    result: list[object] = []
    t = threading.Thread(target=lambda: result.append(read_on_new_thread()))
    t.start()
    t.join()
    grown = result[0]

    check(
        "the instant reads the same on a grown connection",
        first == grown,
        f"first={first!r} grown={grown!r}",
    )
    check(
        "and it is tz-aware on both",
        getattr(first, "tzinfo", None) is not None
        and getattr(grown, "tzinfo", None) is not None,
        f"first tzinfo={getattr(first, 'tzinfo', None)!r} "
        f"grown tzinfo={getattr(grown, 'tzinfo', None)!r}",
    )

    await db.execute(f"DROP TABLE IF EXISTS {table}")


def _database_name(url: str) -> str:
    """The database a URL addresses, for the ALTER DATABASE below."""
    return url.rsplit("/", 1)[-1].split("?", 1)[0]


async def _set_database_default_zone(db: Database, zone: str) -> None:
    """Make new connections default to `zone` unless they say otherwise.

    ALTER DATABASE takes effect for connections opened afterwards, which is
    exactly the population under test. The identifier is a literal from this
    file, and the database name comes from the runner's own per-file URL.
    """
    name = _database_name(DB_URL)
    await db.execute(f"ALTER DATABASE \"{name}\" SET timezone = '{zone}'")


async def main_async() -> None:
    # The hazard below is database-scoped, so this file must own the database
    # rather than a schema inside a shared one. A run that gave it a schema
    # puts that schema on the locator; a run that gave it a database names no
    # search path at all. Checked before the ALTER rather than trusted: the
    # marker that asks for a database is a comment, and a comment that stopped
    # being honoured would otherwise show up as other files failing.
    check(
        "this file was given a database of its own, not a shared schema",
        split_search_path(DB_URL).search_path == "",
        f"the locator names the schema path "
        f"{split_search_path(DB_URL).search_path!r}, so ALTER DATABASE here "
        f"would change the timezone every other file's connections inherit",
    )

    setup = Database(DB_URL)
    await setup.connect()
    try:
        await _set_database_default_zone(setup, HOSTILE_ZONE)
    finally:
        await setup.disconnect()

    db = Database(DB_URL)
    await db.connect()
    try:
        await test_first_connection_is_utc(db)
        await test_grown_connections_are_utc()
        await test_timestamptz_agrees_across_connections(db)
    finally:
        await db.disconnect()

    # Put the database back, so a shared (non-isolated) database is not left
    # carrying this file's hazard for whatever runs next.
    restore = Database(DB_URL)
    await restore.connect()
    try:
        name = _database_name(DB_URL)
        await restore.execute(f'ALTER DATABASE "{name}" RESET timezone')
    finally:
        await restore.disconnect()


def main() -> bool:
    asyncio.run(main_async())
    return finish()


if __name__ == "__main__":
    run_main(main)
