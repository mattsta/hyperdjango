"""A failing on_commit callback cannot unwind a transaction that committed.

``on_commit`` is the platform's post-commit extension point. Its whole premise
is that the write is already done: the callbacks announce a fact the database
has accepted — a cache to drop, a session to invalidate, a signal to send.

They used to run INSIDE the try that owns the COMMIT. A raising callback
therefore landed in the except arm below it, which issued a ROLLBACK after the
COMMIT, cleared the callbacks still queued, and re-raised — so the caller's
except fired for a transaction that had in fact committed, and any compensating
logic there ran against a write that happened. The callbacks registered behind
the failing one were dropped without a word, which matters because the platform
registers cache invalidation and session invalidation through exactly this
mechanism, in that order.

Callbacks now run after the commit and outside its try, each isolated: one that
raises is logged and the rest still run. That is the discipline shutdown hooks
and signal receivers already get, for the same reason — past the commit there is
nothing left to abort.

Run: uv run hyper-test on_commit_isolation
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "on_commit_isolation_probe"


async def _rows(db: Database) -> int:
    return await db.query_val(f"SELECT count(*) FROM {TABLE}")


async def test_a_raising_callback_does_not_fail_the_caller(db: Database) -> None:
    """The headline: a committed transaction must not report failure."""
    ran: list[str] = []

    def first() -> None:
        ran.append("first")

    def boom() -> None:
        ran.append("boom")
        raise RuntimeError("the user's on_commit callback failed")

    def third() -> None:
        ran.append("third")

    raised = ""
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "kept")
            db.on_commit(first)
            db.on_commit(boom)
            db.on_commit(third)
    except Exception as exc:  # noqa: BLE001 — recorded, asserted below
        raised = repr(exc)

    check(
        "the caller is not told a committed transaction failed",
        raised == "",
        f"raised {raised} — any compensating logic in the caller's except arm "
        "now runs against a write that happened",
    )
    check(
        "every callback ran, including the ones queued behind the failure",
        ran == ["first", "boom", "third"],
        f"ran={ran} — a failing cache invalidation silently cancels the "
        "session invalidation registered after it",
    )
    check(
        "and the row is still there",
        await _rows(db) == 1,
        "the write was rolled back after it had been committed",
    )


async def test_an_async_callback_is_isolated_too(db: Database) -> None:
    """Both callback kinds go through the same dispatch."""
    ran: list[str] = []

    async def boom() -> None:
        ran.append("async-boom")
        raise RuntimeError("async on_commit callback failed")

    async def after() -> None:
        ran.append("async-after")

    raised = ""
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "async")
            db.on_commit(boom)
            db.on_commit(after)
    except Exception as exc:  # noqa: BLE001 — recorded, asserted below
        raised = repr(exc)

    check("an async callback's failure does not reach the caller", raised == "")
    check(
        "and the callback after it still ran",
        ran == ["async-boom", "async-after"],
        f"ran={ran}",
    )


async def test_a_real_failure_still_rolls_back(db: Database) -> None:
    """The isolation must not weaken the thing rollback exists for."""
    before = await _rows(db)
    ran: list[str] = []

    raised = ""
    try:
        async with db.transaction():
            await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "doomed")
            db.on_commit(lambda: ran.append("should not run"))
            raise RuntimeError("the body failed, before any commit")
    except RuntimeError as exc:
        raised = str(exc)

    check("a failure in the body still reaches the caller", "body failed" in raised)
    check("the write was rolled back", await _rows(db) == before)
    check(
        "and no on_commit callback ran",
        ran == [],
        f"ran={ran} — callbacks announce a commit that never happened",
    )


async def test_callbacks_run_in_registration_order(db: Database) -> None:
    """The documented ordering, which the isolation must preserve."""
    ran: list[str] = []
    async with db.transaction():
        await db.execute(f"INSERT INTO {TABLE} (label) VALUES ($1)", "ordered")
        for name in ("a", "b", "c"):
            db.on_commit(lambda n=name: ran.append(n))
    check("callbacks run in registration order", ran == ["a", "b", "c"], f"ran={ran}")


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(
            f"CREATE TABLE {TABLE} (id SERIAL PRIMARY KEY, label TEXT NOT NULL)"
        )

        print("\n── a callback cannot unwind the commit ──")
        await test_a_raising_callback_does_not_fail_the_caller(db)
        await test_an_async_callback_is_isolated_too(db)

        print("\n── and rollback still means rollback ──")
        await test_a_real_failure_still_rolls_back(db)
        await test_callbacks_run_in_registration_order(db)

        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
