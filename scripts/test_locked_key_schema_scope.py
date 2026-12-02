# hyper-test: db_isolated
"""A name lock serialises the writers of ONE schema, never another schema's.

What was wrong. PostgreSQL scopes an advisory lock to the database, and
``locked_key`` hashed the key text alone, so the same key taken in two schemas
of one database was one lock. The platform isolates by schema — a pool's
``search_path``: a schema per deployment, per test file in the runner's shared
run database — and a service seeds the same ids into every schema, so every
schema's writer of "the attribute registry" or "the book of instrument 1"
queued behind every other schema's. Sixteen concurrent marketplace setups in
one database spent a fifth of their working connection's time in
``Lock:advisory``; in a loaded full suite four setups of four different files
queued on one key and all four ran out of their budget.

What the fix is. The lock id is ``hashtextextended(quote_ident(current_schema())
|| '.' || text, 0)`` (``hyperdjango.locks.advisory_key_sql``), used by every
advisory lock the platform takes on a name (``tests/test_advisory_locks_are_
schema_scoped.py`` keeps it that way).

What this proves, by condition only — a lock that must not be waited for is
asked for with ``lock_timeout`` set to one millisecond, so any wait at all is
the lock-not-available error (SQLSTATE 55P03), and none is the grant:

1. While a transaction in this file's schema holds ``("scope", 1)``, a
   transaction in ANOTHER schema of the same database takes the same key
   without waiting.
2. A second session in the SAME schema cannot: it is refused lock-not-available
   while the holder's transaction is open — the lock still serialises what it
   is for.
3. Shared and exclusive modes keep their meaning inside one schema: two shared
   holders coexist; the other schema's exclusive holder coexists with this
   schema's shared one.
4. Once the holder commits, the same-schema session takes the key.
5. A function whose ``search_path`` is pinned the way ``SqlFunction`` pins it
   (``pg_catalog, <schema>, pg_temp``) computes its own schema's key -- the
   session's -- not one key for every schema (inside it ``current_schema()``
   is ``pg_catalog``).

Peak RSS: about 60 MB; nothing here builds a large input.
"""

from __future__ import annotations

import asyncio

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.locks import advisory_key_sql, locked_key
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

#: The second schema, created in this file's run database for this file only.
OTHER_SCHEMA = "lk_scope_other"
#: PostgreSQL's lock_not_available.
LOCK_NOT_AVAILABLE = "55P03"
#: Any wait at all for the lock is refused: the probe asks "is it free now".
NO_WAIT = "SET LOCAL lock_timeout = '1ms'"


async def _take_without_waiting(db: Database, *, shared: bool = False) -> str:
    """Take ``("scope", 1)`` in a fresh transaction on ``db`` without waiting:
    ``"granted"``, or the SQLSTATE of the refusal."""
    try:
        async with db.transaction():
            await db.execute(NO_WAIT)
            await locked_key(db, "scope", 1, shared=shared)
    except DatabaseError as exc:
        return exc.sqlstate or str(exc)
    return "granted"


async def run_checks() -> None:
    admin = Database(DB_URL, max_size=2)
    await admin.connect()
    await admin.execute(f"DROP SCHEMA IF EXISTS {OTHER_SCHEMA} CASCADE")
    await admin.execute(f"CREATE SCHEMA {OTHER_SCHEMA}")
    holder = Database(DB_URL, max_size=2)
    # The same schema on a DIFFERENT server session. Two Databases on one
    # locator share one native pool, and on one thread one connection — where
    # an advisory lock is re-entrant, so the probe would be granted by its own
    # session. A distinct application_name is a distinct pool.
    sep = "&" if "?" in DB_URL else "?"
    same = Database(f"{DB_URL}{sep}application_name=lk_scope_same", max_size=2)
    other = Database(DB_URL, max_size=2, search_path=OTHER_SCHEMA)
    for db in (holder, same, other):
        await db.connect()
    try:
        print("\n── an exclusive holder in this schema ──")
        async with holder.transaction():
            await locked_key(holder, "scope", 1)
            other_try = await _take_without_waiting(other)
            same_try = await _take_without_waiting(same)
        check(
            "another schema takes the same key while it is held here",
            other_try == "granted",
            other_try,
        )
        check(
            "a second session in this schema is refused while it is held",
            same_try == LOCK_NOT_AVAILABLE,
            same_try,
        )
        check(
            "once the holder commits, this schema's second session takes it",
            await _take_without_waiting(same) == "granted",
        )

        print("\n── a shared holder in this schema ──")
        async with holder.transaction():
            await locked_key(holder, "scope", 1, shared=True)
            shared_beside = await _take_without_waiting(same, shared=True)
            exclusive_beside = await _take_without_waiting(same)
            other_exclusive = await _take_without_waiting(other)
        check("two shared holders in one schema coexist", shared_beside == "granted")
        check(
            "an exclusive taker in the same schema waits for the shared holder",
            exclusive_beside == LOCK_NOT_AVAILABLE,
            exclusive_beside,
        )
        check(
            "the other schema's exclusive holder never meets this one's shared",
            other_exclusive == "granted",
            other_exclusive,
        )

        print("\n── inside a function with a pinned search_path ──")
        keys: dict[str, tuple[int, int]] = {}
        for label, db in (("here", holder), ("other", other)):
            schema = await db.query_val("SELECT current_schema()")
            await db.execute(
                "CREATE OR REPLACE FUNCTION lk_scope_key(t text) RETURNS bigint "
                f"LANGUAGE sql SET search_path = pg_catalog, {schema}, pg_temp "
                f"AS $$ SELECT {advisory_key_sql('t')} $$"
            )
            in_function = await db.query_val("SELECT lk_scope_key('scope')")
            in_session = await db.query_val(f"SELECT {advisory_key_sql('$1')}", "scope")
            keys[label] = (in_function, in_session)
        check(
            "a pinned function computes the session's key for its schema",
            keys["here"][0] == keys["here"][1] and keys["other"][0] == keys["other"][1],
            keys,
        )
        check(
            "and a different key in another schema",
            keys["here"][0] != keys["other"][0],
            keys,
        )
    finally:
        await holder.execute("DROP FUNCTION IF EXISTS lk_scope_key(text)")
        for db in (holder, same, other):
            await db.disconnect()
        await admin.execute(f"DROP SCHEMA IF EXISTS {OTHER_SCHEMA} CASCADE")
        await admin.disconnect()


def main() -> bool:
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
