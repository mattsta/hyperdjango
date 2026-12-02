"""An extension one schema's setup installs is every schema's, and outlives it.

# hyper-test: db_isolated
# hyper-test-isolation: database  # installs and drops extensions, which are database-wide

Run: uv run hyper-test extensions_shared_schema

What was wrong
--------------
Every extension the platform installed — ``hyper setup``'s vector and pg_trgm,
``create_extension`` for a constraint's btree_gist, the ``CREATE EXTENSION``
a model's DDL carries for a trigram search or an exclusion constraint — was a
bare ``CREATE EXTENSION IF NOT EXISTS``, which PostgreSQL installs into the
FIRST schema of the session's ``search_path``. On a database whose sessions
use different paths ending in a shared schema — the test runner's run
database, a schema per file ending in ``public``, or a schema per tenant — the
first session to ask owned the extension in its private schema. Every later
session's ``IF NOT EXISTS`` found it installed and did nothing, so its
``gin_trgm_ops`` / ``gist_int4_ops`` / ``vector`` did not resolve ("operator
class ... does not exist"); and dropping the first schema ``CASCADE`` dropped
the extension and with it the other schemas' trigram indexes, exclusion
constraints and vector columns.

What this proves
----------------
Two sessions on one database, each with its own schema and ``public`` behind
it, set up the same tables in turn: a trigram search index and an exclusion
constraint through a model's own DDL, a vector column after
``create_extension`` (``hyper setup``'s path). In either order, the second
never sees the extension missing; the first schema is then dropped and the
second's index, constraint and column still exist and still work — the
trigram operator matches, an overlapping booking is refused, a vector
distance is computed. The extension is in ``public``. A path of one schema
still gets the extension in that schema, as before, and a system schema named
at the end of a path is never chosen.

Peak RSS: under 150 MB — small pools, a handful of rows.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.constraints import Exclude
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_extension, create_table_for_model
from hyperdjango.postgres import SearchSpec
from hyperdjango.ranges import TsTzRange
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SCHEMAS = ("hx_a", "hx_b")
ONLY = "hx_only"
EXTENSIONS = ("pg_trgm", "btree_gist", "vector")
EXCLUSION_VIOLATION = "23P01"


class HxDoc(TimestampMixin, Model):
    """A trigram search: its DDL installs pg_trgm and indexes gin_trgm_ops."""

    class Meta:
        table = "hx_docs"
        search = SearchSpec(fields=("title",), trigram=("title",))

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


class HxBooking(TimestampMixin, Model):
    """An exclusion over a plain column: its DDL installs btree_gist."""

    class Meta:
        table = "hx_bookings"
        constraints = [
            Exclude(
                "hx_bookings_room_free",
                expressions=[("room", "="), (TsTzRange("starts_at", "ends_at"), "&&")],
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    room: int = Field()
    starts_at: datetime = Field()
    ends_at: datetime | None = Field(default=None)


async def _reset(db: Database) -> None:
    """No extension installed and both schemas empty — a fresh database."""
    for schema in (*SCHEMAS, ONLY):
        await db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    for extension in EXTENSIONS:
        await db.execute(f"DROP EXTENSION IF EXISTS {extension} CASCADE")
    for schema in SCHEMAS:
        await db.execute(f"CREATE SCHEMA {schema}")


async def _lane(search_path: str) -> Database:
    db = Database(DB_URL, max_size=2, search_path=search_path)
    await db.connect()
    return db


async def _set_up(db: Database) -> str:
    """One session's setup of all three tables; the refusal, if any."""
    try:
        await create_table_for_model(HxDoc, db=db)
        await create_table_for_model(HxBooking, db=db)
        await create_extension(db, "vector")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS hx_vecs (id serial PRIMARY KEY, embedding vector(3))"
        )
    except DatabaseError as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


async def _extension_schema(db: Database, extension: str) -> str | None:
    return await db.query_val(
        "SELECT n.nspname FROM pg_extension e"
        " JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = $1",
        extension,
    )


async def _overlap_refused(db: Database) -> str:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    await db.execute(
        "INSERT INTO hx_bookings (room, starts_at, ends_at, created_at, updated_at)"
        " VALUES ($1, $2, $3, now(), now())",
        7,
        start,
        start + timedelta(hours=2),
    )
    try:
        await db.execute(
            "INSERT INTO hx_bookings (room, starts_at, ends_at, created_at, updated_at)"
            " VALUES ($1, $2, $3, now(), now())",
            7,
            start + timedelta(hours=1),
            start + timedelta(hours=3),
        )
    except DatabaseError as exc:
        return exc.sqlstate
    return "accepted"


async def test_order(first: str, second: str, admin: Database) -> None:
    await _reset(admin)
    one = await _lane(f"{first},public")
    two = await _lane(f"{second},public")
    try:
        refused_first = await _set_up(one)
        check(f"[{first} first] its setup succeeds", refused_first == "", refused_first)
        refused_second = await _set_up(two)
        check(
            f"[{first} first] the second schema's setup finds every extension",
            refused_second == "",
            refused_second,
        )
        for extension in EXTENSIONS:
            where = await _extension_schema(admin, extension)
            check(
                f"[{first} first] {extension} is installed in public",
                where == "public",
                f"{where!r}",
            )
    finally:
        await one.disconnect()
    await admin.execute(f"DROP SCHEMA {first} CASCADE")
    try:
        check(
            f"[{first} dropped] every extension survives it",
            all([await _extension_schema(admin, e) == "public" for e in EXTENSIONS]),
        )
        index = await two.query_val(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = $1"
            " AND tablename = 'hx_docs' AND indexdef LIKE '%gin_trgm_ops%'",
            second,
        )
        check(f"[{first} dropped] {second}'s trigram index is still there", index == 1)
        await two.execute(
            "INSERT INTO hx_docs (title, created_at, updated_at) VALUES ($1, now(), now())",
            "hyperdjango",
        )
        matched = await two.query_val(
            "SELECT count(*) FROM hx_docs WHERE title % $1", "hyperdjangoo"
        )
        check(
            f"[{first} dropped] {second}'s trigram operator still matches",
            matched == 1,
            f"{matched!r}",
        )
        refusal = await _overlap_refused(two)
        check(
            f"[{first} dropped] {second}'s exclusion still refuses an overlap",
            refusal == EXCLUSION_VIOLATION,
            refusal,
        )
        await two.execute(
            "INSERT INTO hx_vecs (embedding) VALUES ($1::vector)", "[3,4,0]"
        )
        distance = await two.query_val(
            "SELECT embedding <-> '[0,0,0]'::vector FROM hx_vecs"
        )
        check(
            f"[{first} dropped] {second}'s vector column still computes a distance",
            distance == 5.0,
            f"{distance!r}",
        )
    finally:
        await two.disconnect()


async def test_a_path_of_one_schema_keeps_it(admin: Database) -> None:
    await _reset(admin)
    await admin.execute(f"CREATE SCHEMA {ONLY}")
    lane = await _lane(ONLY)
    try:
        await create_extension(lane, "pg_trgm")
    finally:
        await lane.disconnect()
    where = await _extension_schema(admin, "pg_trgm")
    check("a path of one schema installs into that schema", where == ONLY, f"{where!r}")


async def test_a_system_schema_is_never_chosen(admin: Database) -> None:
    await _reset(admin)
    lane = await _lane(f"{SCHEMAS[0]},public,pg_catalog")
    try:
        await create_extension(lane, "pg_trgm")
    finally:
        await lane.disconnect()
    where = await _extension_schema(admin, "pg_trgm")
    check(
        "pg_catalog named last on a path is passed over for public",
        where == "public",
        f"{where!r}",
    )


async def _main() -> None:
    admin = await _lane("public")
    try:
        await test_order(SCHEMAS[0], SCHEMAS[1], admin)
        await test_order(SCHEMAS[1], SCHEMAS[0], admin)
        await test_a_path_of_one_schema_keeps_it(admin)
        await test_a_system_schema_is_never_chosen(admin)
    finally:
        await _reset(admin)
        await admin.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
