# hyper-test: db_isolated
"""Two flows' transactions on one thread never share a session (plan P1).

What was wrong: on a single-flow loop (a script's, a test's, a seed's — not a
multiplexing loop and not a per-op thread) a transaction runs on the
thread's own connection, its depth counted per thread and handle. Two asyncio
tasks each opening a transaction there — or one task opening a second
handle's transaction inside the first's, the two handles sharing one pool —
put both on ONE backend session: the second task's "transaction" was a
savepoint inside the first, the second handle's BEGIN ran inside the first's
transaction and its COMMIT committed the first's writes mid-block, and an
advisory lock one flow took was held by the other (proven by
``pg_backend_pid()``, 2026-11-02).

What the fix is: the thread-local outermost BEGIN records which handle and
task hold the thread's connection of that pool; a transaction any other
handle or task opens on the thread while it is held takes the task-scoped
path — its own pinned connection, the one multiplexing loops already use —
and a block nested inside that one stays on it; a plain statement of any
other flow meanwhile runs on a per-op executor thread (a connection of its
own, given back), never inside the open transaction.

What this proves:

* two tasks, one handle, open together: two backends; a plain query of the
  sibling while the first's is open runs on its own connection (it sees
  nothing uncommitted) and ``in_transaction()`` is False for it; the one that
  rolls back leaves nothing, the one that commits keeps its row;
* one task, a second handle on the same database inside the first's block:
  two backends; the inner commits on its own — the outer's rollback does not
  take the inner's row, and the inner's COMMIT did not commit the outer's;
* one task, one handle, nested: one backend (a savepoint), and an inner
  rollback keeps the outer's row;
* a block nested inside a task-scoped transaction stays on its connection;
* a task started INSIDE a transaction (a deadline's handler) is the same
  flow: its transaction is a savepoint on the same backend (row C31 — task
  identity had mistaken it for another flow).
"""

import asyncio

from hyperdjango.database import Database
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class P1Row(TimestampMixin, Model):
    class Meta:
        table = "test_p1_rows"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=64)


class Rollback(Exception):
    """Raised inside a block to roll it back."""


async def _pid(db: Database) -> int:
    return int(await db.query_val("SELECT pg_backend_pid()"))


async def _insert(db: Database, label: str) -> None:
    await db.execute(
        "INSERT INTO test_p1_rows (label, created_at, updated_at) "
        "VALUES ($1, now(), now())",
        label,
    )


async def _labels(db: Database) -> set[str]:
    return {r["label"] for r in await db.query("SELECT label FROM test_p1_rows")}


async def two_tasks(db: Database) -> None:
    opened = asyncio.Event()
    second_done = asyncio.Event()
    pids: dict[str, int] = {}
    seen: dict[str, int | bool] = {}

    async def first() -> None:
        try:
            async with db.transaction():
                pids["first"] = await _pid(db)
                await _insert(db, "first")
                opened.set()
                await second_done.wait()
                raise Rollback
        except Rollback:
            pass

    async def second() -> None:
        await opened.wait()
        seen["plain"] = int(
            await db.query_val(
                "SELECT count(*) FROM test_p1_rows WHERE label = 'first'"
            )
        )
        seen["in_tx"] = db.in_transaction()
        async with db.transaction():
            pids["second"] = await _pid(db)
            await _insert(db, "second")
        second_done.set()

    await asyncio.gather(first(), second())
    check(
        "two tasks, one handle: two backends; the sibling's plain query sees "
        "nothing uncommitted and is in no transaction; the rollback leaves "
        "nothing, the commit keeps its row",
        pids["first"] != pids["second"]
        and seen == {"plain": 0, "in_tx": False}
        and await _labels(db) == {"second"},
        repr((pids, seen, await _labels(db))),
    )


async def two_handles(db: Database, other: Database) -> None:
    try:
        async with db.transaction():
            outer = await _pid(db)
            await _insert(db, "outer")
            async with other.transaction():
                inner = await _pid(other)
                await _insert(other, "inner")
            seen_by_other = await other.query_val(
                "SELECT count(*) FROM test_p1_rows WHERE label = 'outer'"
            )
            raise Rollback
    except Rollback:
        pass
    labels = await _labels(db)
    check(
        "one task, a second handle inside the first's block: two backends; the "
        "inner commits on its own, the outer's rollback takes only its own row",
        outer != inner
        and "inner" in labels
        and "outer" not in labels
        and seen_by_other == 0,
        repr((outer, inner, labels, seen_by_other)),
    )


async def nested_and_inside_task_scoped(db: Database) -> None:
    async with db.transaction():
        outer = await _pid(db)
        await _insert(db, "kept")
        try:
            async with db.transaction():
                inner = await _pid(db)
                await _insert(db, "dropped")
                raise Rollback
        except Rollback:
            pass
    labels = await _labels(db)

    opened = asyncio.Event()
    finished = asyncio.Event()
    pids: dict[str, int] = {}

    async def holder() -> None:
        async with db.transaction():
            opened.set()
            await finished.wait()

    async def guest() -> None:
        await opened.wait()
        async with db.transaction():
            pids["outer"] = await _pid(db)
            async with db.transaction():
                pids["inner"] = await _pid(db)
        finished.set()

    await asyncio.gather(holder(), guest())
    check(
        "one task, one handle, nested: one backend, an inner rollback keeps the "
        "outer's row; a block nested in a task-scoped transaction stays on it",
        outer == inner
        and "kept" in labels
        and "dropped" not in labels
        and pids["outer"] == pids["inner"],
        repr((outer, inner, labels, pids)),
    )


async def child_task_joins(db: Database) -> None:
    pids: dict[str, int] = {}

    async def child() -> None:
        try:
            async with db.transaction():
                pids["child"] = await _pid(db)
                await _insert(db, "child")
                raise Rollback
        except Rollback:
            pass

    async with db.transaction():
        pids["parent"] = await _pid(db)
        await _insert(db, "parent")
        # A task started inside the block (a deadline's handler is one) is
        # this flow: its transaction is a savepoint of this one.
        await asyncio.create_task(child())
    labels = await _labels(db)
    check(
        "a task started inside a transaction joins it: the same backend (a "
        "savepoint), its rollback its own, the parent's row kept",
        pids["parent"] == pids["child"] and labels == {"parent"},
        repr((pids, labels)),
    )


async def run() -> None:
    db = Database(DB_URL)
    other = Database(DB_URL)
    await db.connect()
    await other.connect()
    try:
        await create_table_for_model(P1Row, db=db)
        await db.execute("DELETE FROM test_p1_rows")
        await two_tasks(db)
        await db.execute("DELETE FROM test_p1_rows")
        await two_handles(db, other)
        await db.execute("DELETE FROM test_p1_rows")
        await nested_and_inside_task_scoped(db)
        await db.execute("DELETE FROM test_p1_rows")
        await child_task_joins(db)
    finally:
        await other.disconnect()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
