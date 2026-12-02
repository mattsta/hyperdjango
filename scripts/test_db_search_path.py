"""A pool's schema reaches every connection it will ever open.

PostgreSQL resolves an unqualified table name through ``search_path``, so a
process that wants its tables somewhere other than ``public`` has to say so on
the connection. The only way to say it before this change was ``SET
search_path`` after connect, and against this driver that statement reaches
exactly ONE connection: pg.zig grows the pool on demand, pins a permanently
owned slot to each worker thread for the life of the process, pins a separate
connection for the length of a transaction, and reopens whatever drops. Every
connection the statement did not happen to land on keeps resolving names in the
server default — so the same query answers from two different tables depending
on which thread asked, which is the failure mode that produces "the row is
there, but not for me".

``Database(url, search_path=...)`` (or a ``?search_path=`` on the locator, which
is how a schema survives being passed to a subprocess through the environment)
now puts the value in the PostgreSQL STARTUP message, beside the timezone and
for the same reason: a startup parameter is part of every connection the pool
opens, including the ones it opens long after ``connect()`` returned.

What these checks prove:

- Two pools on ONE database, differing only in ``search_path``, each create a
  table of the same name and see only their own rows — across many sequential
  queries, so a pool that had grown past its first connection is exercised, and
  across concurrent tasks, so the thread-owned slots are too.
- A PINNED transaction connection is in the same schema: a transaction that
  inserts and reads back within one BEGIN/COMMIT sees its own schema's table,
  and the row lands there and nowhere else.
- The NATIVE pool reports the schema it holds (``pool_stats()["search_path"]``),
  so a pool that was given one is distinguishable from a pool that silently was
  not.
- A value that is not a list of bare schema names is refused by name, before a
  connection is attempted, rather than becoming a failed handshake.

Revert the startup-parameter block in ``db_configure`` and both pools connect
with the server default: the two tables collapse onto one, each pool reads the
other's rows, and the pinned-transaction and reporting checks fail with them.

Peak RSS from the run JSON: 0.0 MB — the file finishes in 330 ms, inside a
single sampler tick, so it is never measured; it builds no large input and
holds at most a few hundred rows.

Run: uv run hyper-test db_search_path
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.conf import (
    MAX_SCHEMA_IDENT_LEN,
    MAX_SEARCH_PATH_LEN,
    DatabaseLocator,
    search_path_url,
    split_search_path,
    validate_search_path,
)
from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

#: The two schemas these checks isolate against each other. Created and dropped
#: by this file inside the database the runner handed it.
SCHEMA_A = "spf_probe_a"
SCHEMA_B = "spf_probe_b"

#: One table name, deliberately shared: the whole point is that the same
#: unqualified name resolves to two different tables.
TABLE = "spf_rows"

#: How many sequential queries each pool issues. Enough that the pool has grown
#: past the connections it opened eagerly, so a connection opened AFTER
#: configure time is exercised.
SEQUENTIAL_QUERIES = 40

#: Concurrent tasks per pool, to put the work on several thread-owned slots.
CONCURRENT_TASKS = 8


def _url_for(base: str, schema: str) -> str:
    """The locator with a schema on it, in the spelling the platform emits."""
    return search_path_url(base, schema)


async def _prepare_schemas(db: Database) -> None:
    """Create both probe schemas, empty, in the file's own database."""
    for schema in (SCHEMA_A, SCHEMA_B):
        await db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await db.execute(f"CREATE SCHEMA {schema}")


async def _drop_schemas(db: Database) -> None:
    for schema in (SCHEMA_A, SCHEMA_B):
        await db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def _check_validation() -> None:
    """A search path is checked for shape before anything is connected."""
    check(
        "empty search path is allowed",
        validate_search_path("") == "",
    )
    check(
        "a bare schema name passes through",
        validate_search_path("tenant_17") == "tenant_17",
    )
    check(
        "a list is normalized without its spaces",
        validate_search_path(" tenant_17 , public ") == "tenant_17,public",
    )
    check(
        "$user is understood",
        validate_search_path("$user,public") == "$user,public",
    )
    for bad, why in (
        ("drop table x", "a statement is not a schema name"),
        ("a;b", "a semicolon is not a separator"),
        ('"Mixed Case"', "a quoted identifier is refused, not re-quoted"),
        ("tenant_17,", "an empty element is refused"),
        ("9lives", "an identifier cannot start with a digit"),
        ("x" * (MAX_SCHEMA_IDENT_LEN + 1), "over PostgreSQL's identifier limit"),
        ("a," * (MAX_SEARCH_PATH_LEN // 2 + 1) + "a", "over the wire limit"),
    ):
        refused = False
        try:
            validate_search_path(bad)
        except ValueError:
            refused = True
        check(f"refused: {why}", refused, f"accepted {bad[:40]!r}")


# db-url-fixture: every URL below is an input to the locator parser or the
# value it is expected to produce. Nothing in this function connects.
def _check_url_split() -> None:
    """The schema is read off a locator in either spelling, and survives it."""
    plain = split_search_path("postgres://u@h/db")
    check(
        "a locator with no parameter is unchanged",
        plain == DatabaseLocator(url="postgres://u@h/db", search_path=""),
        str(plain),
    )

    # The platform's own emitted spelling is libpq's, so the same string is
    # usable by psql and Django — which the framework-only `search_path=`
    # parameter is not, because libpq refuses a query parameter it does not
    # know. The round trip has to preserve that.
    emitted = search_path_url("postgres://u@h/db", "t17,public")
    check(
        "the emitted locator uses libpq's options parameter",
        emitted == "postgres://u@h/db?options=-csearch_path%3Dt17%2Cpublic",
        emitted,
    )
    back = split_search_path(emitted)
    check(
        "and reads back as the same schema, with the parameter left on",
        back == DatabaseLocator(url=emitted, search_path="t17,public"),
        str(back),
    )
    spaced = split_search_path("postgres://u@h/db?options=-c search_path=t17")
    check(
        "libpq's spaced spelling is understood too",
        spaced.search_path == "t17",
        str(spaced),
    )

    split = split_search_path("postgres://u@h/db?search_path=t17")
    check(
        "the framework's own parameter is taken OFF the url",
        split == DatabaseLocator(url="postgres://u@h/db", search_path="t17"),
        str(split),
    )
    mixed = split_search_path("postgres://u@h/db?sslmode=require&search_path=t17")
    check(
        "every other parameter stays on the url",
        mixed.url == "postgres://u@h/db?sslmode=require" and mixed.search_path == "t17",
        str(mixed),
    )
    rejected = False
    try:
        split_search_path("postgres://u@h/db?search_path=a;b")
    except ValueError:
        rejected = True
    check("a bad parameter in a locator is refused", rejected)


async def _write_and_read(db: Database, tag: str, count: int) -> list[str]:
    """Insert ``count`` tagged rows through unqualified SQL and read them back."""
    for i in range(count):
        await db.execute(f"INSERT INTO {TABLE} (tag) VALUES ($1)", f"{tag}-{i}")
    rows = await db.query(f"SELECT tag FROM {TABLE} ORDER BY tag")
    return [row["tag"] for row in rows]


async def _concurrent_writes(db: Database, tag: str, tasks: int) -> None:
    """Spread inserts over concurrent tasks, so several pool slots are used."""
    await asyncio.gather(
        *(
            db.execute(f"INSERT INTO {TABLE} (tag) VALUES ($1)", f"{tag}-c{i}")
            for i in range(tasks)
        )
    )


async def main_async() -> bool:
    base = isolated_database_url()

    _check_validation()
    _check_url_split()

    admin = Database(base)
    await admin.connect()
    try:
        await _prepare_schemas(admin)

        db_a = Database(_url_for(base, SCHEMA_A))
        db_b = Database(base, search_path=SCHEMA_B)
        await db_a.connect()
        await db_b.connect()
        try:
            check(
                "a locator parameter and an argument reach the same place",
                db_a.search_path == SCHEMA_A and db_b.search_path == SCHEMA_B,
                f"{db_a.search_path!r} {db_b.search_path!r}",
            )
            check(
                "two schemas on one database are two pools",
                db_a._pool_handle != db_b._pool_handle,
                f"both {db_a._pool_handle}",
            )

            stats_a = db_a.pool_stats()
            stats_b = db_b.pool_stats()
            check(
                "the native pool reports the schema it holds",
                stats_a["search_path"] == SCHEMA_A
                and stats_b["search_path"] == SCHEMA_B,
                f"{stats_a['search_path']!r} {stats_b['search_path']!r}",
            )
            check(
                "both pools report the same database",
                stats_a["database"] == stats_b["database"],
                f"{stats_a['database']!r} {stats_b['database']!r}",
            )

            # One unqualified CREATE TABLE per pool, same name. If the startup
            # parameter did not reach the connection, the second one collides
            # with the first instead of creating a second table — reported as a
            # failed check rather than raised, so the rest of the file still
            # runs and says what else the missing schema broke.
            collided = ""
            for db in (db_a, db_b):
                try:
                    await db.execute(
                        f"CREATE TABLE {TABLE} "
                        "(id SERIAL PRIMARY KEY, tag TEXT NOT NULL)"
                    )
                except RuntimeError as exc:
                    collided = str(exc)
            if not check(
                "the same table name is creatable once per schema",
                not collided,
                collided[:160],
            ):
                return finish()

            placed = await admin.query(
                "SELECT n.nspname AS schema FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relname = $1 ORDER BY n.nspname",
                TABLE,
            )
            check(
                "one unqualified name became two tables, one per schema",
                [row["schema"] for row in placed] == sorted([SCHEMA_A, SCHEMA_B]),
                str([row["schema"] for row in placed]),
            )

            rows_a = await _write_and_read(db_a, "alpha", SEQUENTIAL_QUERIES)
            rows_b = await _write_and_read(db_b, "beta", SEQUENTIAL_QUERIES)
            check(
                "each pool reads only what it wrote, over many connections",
                rows_a == sorted(f"alpha-{i}" for i in range(SEQUENTIAL_QUERIES))
                and rows_b == sorted(f"beta-{i}" for i in range(SEQUENTIAL_QUERIES)),
                f"a={len(rows_a)} b={len(rows_b)}",
            )

            await _concurrent_writes(db_a, "alpha", CONCURRENT_TASKS)
            count_b = await db_b.query_val(f"SELECT count(*) FROM {TABLE}")
            count_a = await db_a.query_val(f"SELECT count(*) FROM {TABLE}")
            check(
                "concurrent writes stay in their own schema",
                count_a == SEQUENTIAL_QUERIES + CONCURRENT_TASKS
                and count_b == SEQUENTIAL_QUERIES,
                f"a={count_a} b={count_b}",
            )

            # A pinned connection: the transaction's BEGIN, its INSERT and its
            # read-back all run on ONE connection the pool held back, which is
            # exactly the connection a post-connect `SET` would have missed.
            async with db_b.transaction():
                await db_b.execute(f"INSERT INTO {TABLE} (tag) VALUES ($1)", "beta-tx")
                seen = await db_b.query_val(
                    f"SELECT count(*) FROM {TABLE} WHERE tag = $1", "beta-tx"
                )
            check(
                "a pinned transaction connection is in the pool's schema",
                seen == 1,
                f"saw {seen}",
            )
            landed = await admin.query_val(
                f"SELECT count(*) FROM {SCHEMA_B}.{TABLE} WHERE tag = $1", "beta-tx"
            )
            stray = await admin.query_val(
                f"SELECT count(*) FROM {SCHEMA_A}.{TABLE} WHERE tag = $1", "beta-tx"
            )
            check(
                "the transaction's row is in that schema and no other",
                landed == 1 and stray == 0,
                f"b={landed} a={stray}",
            )
        finally:
            await db_a.disconnect()
            await db_b.disconnect()
    finally:
        await _drop_schemas(admin)
        await admin.disconnect()

    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
