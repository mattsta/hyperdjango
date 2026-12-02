"""A writer's own uncommitted rows never enter the shared query cache.

What was wrong
--------------
``QuerySet.all()`` stored every result it fetched, including one fetched inside
an open transaction. A read issued BY THE WRITER inside its own transaction sees
that transaction's uncommitted rows and nobody else does — so storing it
published them: the writer's un-committed edit became the value every other
caller read for the rest of the TTL.

Version-based invalidation could not take it back. The write that bumps the
table version is deliberately DEFERRED to COMMIT (otherwise a concurrent reader
could re-fill the NEW key with the OLD committed rows), so the key the
uncommitted result landed on is still the key the next lookup builds. And if the
transaction rolled back, the cache was left holding rows that never existed.

Why it mattered
---------------
It needs no concurrency to reach: one request that opens a transaction, writes,
reads back what it wrote, and then fails — a validation error, a constraint, an
exception — poisons the cache for every later reader of that table until the TTL
expires. ``services/blog_platform`` runs with ``Meta.cache_ttl_seconds = 120``.

The fix
-------
The STORE is skipped when the connection is inside a transaction; the LOOKUP is
not. A hit inside a transaction returns committed rows, which is a stale read at
worst and is what a cache is for. The check is one ``in_transaction()`` read on
a path that has just come back from the database, and it never runs on the hit
path, which returns before it.

What this proves
----------------
Every check is on what a caller GETS:

  * a read inside the writer's own transaction still returns the writer's own
    uncommitted row, so the transaction's own view is unchanged;
  * a read made by ANOTHER caller while that transaction is still open returns
    the committed rows only — this is the check the defect fails, because the
    cache is process-wide and a stored uncommitted result is served to it;
  * a transaction that ROLLS BACK leaves no trace: the next read returns the
    committed rows only;
  * after COMMIT the deferred invalidation has moved the version, the next read
    returns the committed rows, and the one after that is served from the cache
    again — so skipping the store has not disabled caching;
  * the control: outside any transaction the result IS stored, and the second
    identical read is a cache hit.

Reverting only the fix — storing unconditionally — fails the checks about what
another caller gets while the transaction is open and after it rolls back.

Run:  uv run hyper-test writer_transaction_does_not_cache

Measured peak RSS: 60 MB (the runner's "Heaviest" table).
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.cache import LocMemCache
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query_cache import configure_query_cache, get_query_cache
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

CACHE_TTL_SECONDS = 120


class TxCacheRow(TimestampMixin, Model):
    class Meta:
        table = "tx_cache_rows"
        cache_ttl_seconds = CACHE_TTL_SECONDS

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=100)


class _Rollback(Exception):
    """Raised to end a transaction without committing."""


async def _labels() -> list[str]:
    """The cached query, on the process default connection."""
    return [r.label for r in await TxCacheRow.objects.order_by("id").all()]


async def _raw_labels(conn: Database) -> list[str]:
    """What a connection's own session sees, with no cache in the way."""
    rows = await conn.query("SELECT label FROM tx_cache_rows ORDER BY id")
    return [r["label"] for r in rows]


async def _labels_from(other: Database) -> list[str]:
    """The IDENTICAL cached query, issued on a second connection.

    Same table, same SQL, same parameters, so it builds the same cache key —
    which is the point: a result stored by the writer is what this call gets.
    """
    return [r.label for r in await TxCacheRow.objects.using(other).order_by("id").all()]


async def check_committed_read_is_cached() -> None:
    """The control: outside a transaction a result IS stored and served."""
    cache = get_query_cache()
    before = cache.stats.hits
    first = await _labels()
    second = await _labels()
    check(
        "outside a transaction the second identical read is a cache hit",
        cache.stats.hits == before + 1,
        f"hits {before} -> {cache.stats.hits}",
    )
    check(
        "the cached read returns the committed rows",
        first == second == ["committed"],
        f"{first!r} / {second!r}",
    )


async def check_uncommitted_read_is_not_published(
    db: Database, reader: Database
) -> None:
    async with db.transaction():
        await TxCacheRow(label="uncommitted").save()
        check(
            "the transaction really holds an uncommitted row",
            await _raw_labels(db) == ["committed", "uncommitted"],
            f"got {await _raw_labels(db)!r}",
        )
        # Clear the cache so the writer's cached read is a MISS and therefore
        # reaches the store. Invalidation is deferred to COMMIT, so without
        # this the writer would be served the pre-transaction entry off the
        # unchanged version key and the store would never be attempted — the
        # defect would have nothing to write.
        await get_query_cache().clear()

        inside = await _labels()
        check(
            "the writer's own cached read inside its transaction sees its row",
            inside == ["committed", "uncommitted"],
            f"got {inside!r}",
        )
        other = await _labels_from(reader)
        check(
            "another caller does not get the writer's uncommitted row",
            other == ["committed"],
            f"got {other!r}",
        )

    after = await _labels()
    check(
        "after COMMIT the next read returns the committed rows",
        after == ["committed", "uncommitted"],
        f"got {after!r}",
    )
    cache = get_query_cache()
    hits_before = cache.stats.hits
    again = await _labels()
    check(
        "after COMMIT the result is cached again",
        cache.stats.hits == hits_before + 1 and again == after,
        f"hits {hits_before} -> {cache.stats.hits}, rows {again!r}",
    )


async def check_rolled_back_read_leaves_nothing(db: Database, reader: Database) -> None:
    baseline = await _labels()

    try:
        async with db.transaction():
            await TxCacheRow(label="doomed").save()
            await get_query_cache().clear()
            seen = await _labels()
            check(
                "the doomed transaction's own cached read sees its row",
                seen == [*baseline, "doomed"],
                f"got {seen!r}",
            )
            raise _Rollback
    except _Rollback:
        pass

    after = await _labels()
    check(
        "after ROLLBACK no reader sees the row that never existed",
        after == baseline,
        f"got {after!r}, expected {baseline!r}",
    )
    check(
        "after ROLLBACK a second connection sees the committed rows only",
        await _labels_from(reader) == baseline,
        f"got {await _labels_from(reader)!r}, expected {baseline!r}",
    )


async def main() -> bool:
    configure_query_cache(
        backend=LocMemCache(max_size=500), default_ttl=CACHE_TTL_SECONDS, enabled=True
    )
    db = Database(DB_URL, max_size=4)
    reader = Database(DB_URL, max_size=2)
    await db.connect()
    await reader.connect()
    set_db(db)
    try:
        await create_table_for_model(TxCacheRow, db=db, drop=True)
        await TxCacheRow(label="committed").save()

        await check_committed_read_is_cached()
        await check_uncommitted_read_is_not_published(db, reader)
        await check_rolled_back_read_leaves_nothing(db, reader)

        await db.execute("DROP TABLE IF EXISTS tx_cache_rows CASCADE")
    finally:
        await reader.disconnect()
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
