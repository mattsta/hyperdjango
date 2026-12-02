"""A rolled-back SAVEPOINT discards the on_commit callbacks registered inside it.

What was wrong
--------------
``Database.on_commit`` documents "if the transaction rolls back, callbacks are
discarded", and the outermost arm of ``Database.transaction()`` honoured it —
the ``except`` path cleared the callback list before issuing ROLLBACK. The
nested (SAVEPOINT) arm issued ``ROLLBACK TO SAVEPOINT`` and never touched the
callback list at all, on either transaction path: the thread-local one and the
task-scoped ``_transaction_multiplexed`` one.

So a callback registered inside a nested block that then failed stayed queued,
and the outer COMMIT ran it.

Why it mattered
---------------
``on_commit`` is the framework's own mechanism for "announce a fact the
database has accepted". The query cache's deferred invalidation rides on it,
and so does every application use — send the email, enqueue the job, invalidate
the session. A callback that survives its own block's rollback announces a
write that does not exist: the row it names was never committed, and the
enclosing transaction went on to commit something else entirely.

The shape is ordinary, not exotic: ``async with db.transaction():`` around a
nested ``async with db.transaction():`` whose body raises and is caught, which
is exactly how a per-item failure is isolated inside a batch.

What this proves
----------------
Every check asserts on which callbacks RAN, and on the rows the database
actually holds, so a callback that fires for an undone write is visible as an
entry in a list rather than as an absent exception.

  * a callback registered inside a savepoint that rolls back never runs, while
    the enclosing transaction's own callback still does and its row is still
    committed;
  * a savepoint that RELEASES keeps its callback;
  * two sibling savepoints: the rolled-back one's callback is dropped and the
    committed one's is kept, in registration order;
  * a nested savepoint that released inside an outer savepoint that then rolled
    back loses both, because both announce writes the outer block undid;
  * the same four properties on the multiplexed (task-scoped) transaction path,
    which keeps its callbacks on a different object;
  * the outermost rollback still discards everything (unchanged behaviour);
  * a plain committed transaction still runs its callbacks in order.

Reverting only the fix — the two ``_discard_callbacks_from(callback_mark)``
calls in the savepoint rollback arms — makes the "never runs" checks fail with
the discarded callback present in the fired list.

Run:  uv run hyper-test on_commit_savepoint

Measured peak RSS: 24 MB (run JSON ``peak_rss_mb``).
"""

# hyper-test: db_isolated

import asyncio
import contextlib

from hyperdjango import database as dbmod
from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()

TABLE = "test_on_commit_sp"


async def _reset(db: Database) -> None:
    await reset_named_tables(db, [TABLE])


async def _rows(db: Database) -> list[int]:
    return [r["v"] for r in await db.query(f"SELECT v FROM {TABLE} ORDER BY v")]


def _append(fired: list[str], name: str):
    def _cb() -> None:
        fired.append(name)

    return _cb


async def _rolled_back_savepoint_drops_its_callbacks(db: Database, label: str) -> None:
    await _reset(db)
    fired: list[str] = []

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
        db.on_commit(_append(fired, "outer"))
        with contextlib.suppress(RuntimeError):
            async with db.transaction():
                await db.execute(f"INSERT INTO {TABLE} (v) VALUES (2)")
                db.on_commit(_append(fired, "rolled-back-savepoint"))
                raise RuntimeError("abort the savepoint")

    check(
        f"{label}: the rolled-back savepoint's write is not in the table",
        await _rows(db) == [1],
        f"rows={await _rows(db)!r}",
    )
    check(
        f"{label}: a callback registered inside a rolled-back savepoint never runs",
        "rolled-back-savepoint" not in fired,
        f"fired={fired!r}",
    )
    check(
        f"{label}: the enclosing transaction's own callback still runs",
        fired == ["outer"],
        f"fired={fired!r}",
    )


async def _released_savepoint_keeps_its_callbacks(db: Database, label: str) -> None:
    await _reset(db)
    fired: list[str] = []

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
        db.on_commit(_append(fired, "outer"))
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (v) VALUES (2)")
            db.on_commit(_append(fired, "released-savepoint"))

    check(
        f"{label}: both writes committed",
        await _rows(db) == [1, 2],
        f"rows={await _rows(db)!r}",
    )
    check(
        f"{label}: a released savepoint's callback runs, in registration order",
        fired == ["outer", "released-savepoint"],
        f"fired={fired!r}",
    )


async def _sibling_savepoints(db: Database, label: str) -> None:
    await _reset(db)
    fired: list[str] = []

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
        with contextlib.suppress(RuntimeError):
            async with db.transaction():
                await db.execute(f"INSERT INTO {TABLE} (v) VALUES (2)")
                db.on_commit(_append(fired, "first-sibling"))
                raise RuntimeError("abort the first sibling")
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (v) VALUES (3)")
            db.on_commit(_append(fired, "second-sibling"))

    check(
        f"{label}: only the surviving sibling's row committed",
        await _rows(db) == [1, 3],
        f"rows={await _rows(db)!r}",
    )
    check(
        f"{label}: the rolled-back sibling's callback is dropped and the "
        f"next sibling's is kept",
        fired == ["second-sibling"],
        f"fired={fired!r}",
    )


async def _released_inside_a_rolled_back_savepoint(db: Database, label: str) -> None:
    await _reset(db)
    fired: list[str] = []

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
        db.on_commit(_append(fired, "outer"))
        with contextlib.suppress(RuntimeError):
            async with db.transaction():
                db.on_commit(_append(fired, "middle"))
                async with db.transaction():
                    await db.execute(f"INSERT INTO {TABLE} (v) VALUES (2)")
                    db.on_commit(_append(fired, "inner-released"))
                raise RuntimeError("abort the middle savepoint")

    check(
        f"{label}: the inner release did not save the middle block's write",
        await _rows(db) == [1],
        f"rows={await _rows(db)!r}",
    )
    check(
        f"{label}: an inner savepoint that released loses its callback when the "
        f"savepoint enclosing it rolls back",
        fired == ["outer"],
        f"fired={fired!r}",
    )


async def _outermost_rollback_discards_everything(db: Database, label: str) -> None:
    await _reset(db)
    fired: list[str] = []

    with contextlib.suppress(RuntimeError):
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
            db.on_commit(_append(fired, "outer"))
            async with db.transaction():
                db.on_commit(_append(fired, "savepoint"))
            raise RuntimeError("abort the whole transaction")

    check(
        f"{label}: nothing committed",
        await _rows(db) == [],
        f"rows={await _rows(db)!r}",
    )
    check(
        f"{label}: an outermost rollback discards every callback",
        fired == [],
        f"fired={fired!r}",
    )


async def _no_callbacks_leak_into_the_next_transaction(db: Database) -> None:
    """A dropped callback is gone, not merely deferred to the next COMMIT."""
    await _reset(db)
    fired: list[str] = []

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (1)")
        with contextlib.suppress(RuntimeError):
            async with db.transaction():
                db.on_commit(_append(fired, "dropped"))
                raise RuntimeError("abort")

    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (v) VALUES (2)")
        db.on_commit(_append(fired, "next-transaction"))

    check(
        "a discarded callback does not resurface in the NEXT transaction's commit",
        fired == ["next-transaction"],
        f"fired={fired!r}",
    )


async def _run_suite(db: Database, label: str) -> None:
    await _rolled_back_savepoint_drops_its_callbacks(db, label)
    await _released_savepoint_keeps_its_callbacks(db, label)
    await _sibling_savepoints(db, label)
    await _released_inside_a_rolled_back_savepoint(db, label)
    await _outermost_rollback_discards_everything(db, label)


async def main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(f"CREATE TABLE {TABLE} (v integer primary key)")

        await _run_suite(db, "thread-local")
        await _no_callbacks_leak_into_the_next_transaction(db)

        # The task-scoped path keeps its callbacks on the _TaskTxState rather
        # than on the thread-local, so it needs its own pass over the same
        # properties. The marker is restored afterwards so nothing else on this
        # loop changes path.
        loop = asyncio.get_running_loop()
        # dynamic-attr: reading the framework's multiplexing marker, whose name lives in a module constant, off the running loop object
        already = getattr(loop, dbmod._MULTIPLEXING_LOOP_ATTR, False)
        mark_loop_multiplexing(loop)
        try:
            await _run_suite(db, "multiplexed")
        finally:
            if not already:
                # dynamic-attr: clearing the same marker by its constant name
                setattr(loop, dbmod._MULTIPLEXING_LOOP_ATTR, False)

        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
