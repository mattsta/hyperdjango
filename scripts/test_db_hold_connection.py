"""``Database.hold_connection()``: one pool connection for a flow, no transaction.

A per-op thread (every thread ``hyperdjango.threadstart`` starts) takes a pool
connection for each statement and gives it back, and the pool resets the
session on every give-back. ``hold_connection()`` holds one connection for the
block instead. Covers, each by its condition:

  * the block's statements run on ONE backend (one ``pg_backend_pid()``) and
    take ONE pool checkout between them; outside it, each statement is one
  * session state set inside the block is still there for the next statement
    -- the connection was not given back (and reset) between them
  * each statement commits on its own: a row written inside the block is
    visible to another connection before the block ends
  * no transaction is open (``in_transaction()`` is False, ``on_commit`` runs
    at once); a ``transaction()`` inside the block runs on the held connection,
    rolls back and commits there, and leaves it held
  * a multiplexing loop's block holds one connection too (its statements are
    offloaded to its own per-op threads)
  * nothing to hold: a nested block, and a thread that owns its connection for
    life on its own loop -- the block changes nothing
  * the connection goes back when the block ends, also when it raises

# hyper-test: db_isolated

Usage:
    uv run hyper-test db_hold_connection
"""

import asyncio
import inspect
import sys
import threading
import traceback
from collections.abc import Awaitable, Callable

from hyperdjango._hyperdjango_native import _db_pool_stats

from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.testkit import isolated_database_url
from hyperdjango.threadstart import BlockingOffloader, platform_thread

RESULTS = {"passed": 0, "failed": 0, "errors": []}
DB_URL = isolated_database_url()
TABLE = "hold_connection_probe"


def test(name):
    def decorator(func):
        async def wrapper():
            try:
                if inspect.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                RESULTS["passed"] += 1
                print(f"  ✓ {name}")
            except Exception as e:
                RESULTS["failed"] += 1
                RESULTS["errors"].append((name, traceback.format_exc()))
                print(f"  ✗ {name}: {e}")

        wrapper.__name__ = name
        wrapper._is_test = True
        return wrapper

    return decorator


def _on_thread(
    body: Callable[[Database], Awaitable[None]],
    *,
    per_op: bool = True,
    offloader: BlockingOffloader | None = None,
) -> None:
    """Run ``body(db)`` on a fresh loop on its own thread, against a Database
    opened on that loop. ``per_op`` starts the thread through the platform (a
    per-op database thread); otherwise a bare thread, which pins a connection
    for its life like a native request worker. ``offloader`` flags the loop
    multiplexing with threads of its own."""
    box: dict[str, BaseException] = {}

    def runner() -> None:
        loop = asyncio.new_event_loop()
        if offloader is not None:
            mark_loop_multiplexing(loop, offloader=offloader)

        async def main() -> None:
            db = Database(DB_URL, min_size=1, max_size=4)
            await db.connect()
            try:
                await body(db)
            finally:
                await db.disconnect()

        try:
            loop.run_until_complete(main())
        except BaseException as e:  # noqa: BLE001 — re-raised on the caller thread
            box["error"] = e
        finally:
            loop.close()

    if per_op:
        thread = platform_thread(runner, name="hold-connection-test")
    else:
        thread = threading.Thread(target=runner, name="hold-connection-test")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]


def _checkouts(db: Database) -> int:
    return int(_db_pool_stats(db.pool_handle)["acquire_count"])


async def _setup_table(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id INT PRIMARY KEY)")


@test("a held block runs on one backend with one checkout; outside, one per statement")
def test_one_backend_one_checkout():
    async def body(db: Database) -> None:
        before = _checkouts(db)
        for _ in range(5):
            await db.query_val("SELECT pg_backend_pid()")
        unheld = _checkouts(db) - before
        assert unheld == 5, f"5 unheld statements took {unheld} checkouts"

        before = _checkouts(db)
        async with db.hold_connection():
            pids = {await db.query_val("SELECT pg_backend_pid()") for _ in range(5)}
            row = await db.query_one("SELECT pg_backend_pid() AS pid")
            pids.add(row["pid"])
            await db.execute("SELECT 1")
        held = _checkouts(db) - before
        assert len(pids) == 1, f"the held block ran on backends {pids}"
        assert held == 1, f"the held block took {held} checkouts"

    _on_thread(body)


@test("session state set in the block is there for the next statement")
def test_session_state_survives_between_statements():
    async def body(db: Database) -> None:
        async with db.hold_connection():
            await db.execute("SET application_name = 'held-probe'")
            name = await db.query_val("SHOW application_name")
        assert name == "held-probe", f"the next statement saw {name!r}"

    _on_thread(body)


@test("each statement in the block commits on its own")
def test_statements_autocommit():
    async def body(db: Database) -> None:
        await _setup_table(db)
        observer = Database(DB_URL, min_size=1, max_size=1)
        await observer.connect()
        try:
            async with db.hold_connection():
                assert not db.in_transaction()
                await db.execute(f"INSERT INTO {TABLE} (id) VALUES (1)")
                seen = await observer.query_val(f"SELECT count(*) FROM {TABLE}")
                assert int(seen) == 1, (
                    f"another connection saw {seen} rows before the block ended"
                )
        finally:
            await observer.disconnect()
            await db.execute(f"DROP TABLE IF EXISTS {TABLE}")

    _on_thread(body)


@test("on_commit outside a transaction in the block runs at once")
def test_on_commit_runs_at_once():
    async def body(db: Database) -> None:
        ran: list[str] = []
        async with db.hold_connection():
            db.on_commit(lambda: ran.append("now"))
            assert ran == ["now"], f"on_commit outside a transaction ran {ran}"

    _on_thread(body)


@test("a transaction in the block runs on the held connection and leaves it held")
def test_transaction_on_the_held_connection():
    async def body(db: Database) -> None:
        await _setup_table(db)
        try:
            async with db.hold_connection():
                held_pid = await db.query_val("SELECT pg_backend_pid()")
                try:
                    async with db.transaction():
                        assert db.in_transaction()
                        tx_pid = await db.query_val("SELECT pg_backend_pid()")
                        assert tx_pid == held_pid, (tx_pid, held_pid)
                        await db.execute(f"INSERT INTO {TABLE} (id) VALUES (1)")
                        raise RuntimeError("roll back")
                except RuntimeError:
                    pass
                assert not db.in_transaction()
                count = await db.query_val(f"SELECT count(*) FROM {TABLE}")
                assert int(count) == 0, f"the rollback left {count} rows"

                committed: list[str] = []
                async with db.transaction():
                    await db.execute(f"INSERT INTO {TABLE} (id) VALUES (2)")
                    db.on_commit(lambda: committed.append("after"))
                    assert committed == [], "on_commit ran before the COMMIT"
                    async with db.transaction():  # a savepoint on it
                        await db.execute(f"INSERT INTO {TABLE} (id) VALUES (3)")
                assert committed == ["after"], committed
                count = await db.query_val(f"SELECT count(*) FROM {TABLE}")
                assert int(count) == 2, f"the commit kept {count} rows"
                after_pid = await db.query_val("SELECT pg_backend_pid()")
                assert after_pid == held_pid, (
                    f"the connection was given back by the transaction "
                    f"({after_pid} != {held_pid})"
                )
        finally:
            await db.execute(f"DROP TABLE IF EXISTS {TABLE}")

    _on_thread(body)


@test("a multiplexing loop's block holds one connection")
def test_multiplexing_loop_holds_one():
    own = BlockingOffloader(threads=2, name="hold-offload")
    try:

        async def body(db: Database) -> None:
            before = _checkouts(db)
            async with db.hold_connection():
                pids = {await db.query_val("SELECT pg_backend_pid()") for _ in range(6)}
            held = _checkouts(db) - before
            assert len(pids) == 1, f"the held block ran on backends {pids}"
            assert held == 1, f"the held block took {held} checkouts"

        _on_thread(body, offloader=own)
    finally:
        own.close()


@test("a nested block, and a thread that owns its connection, hold nothing new")
def test_nothing_to_hold():
    async def nested(db: Database) -> None:
        before = _checkouts(db)
        async with db.hold_connection():
            outer = db._effective_handle()
            async with db.hold_connection():
                assert db._effective_handle() == outer
                await db.query_val("SELECT 1")
        assert _checkouts(db) - before == 1

    _on_thread(nested)

    async def owner(db: Database) -> None:
        async with db.hold_connection():
            assert db._task_tx() is None, "a thread-owned connection was re-held"
            assert db._effective_handle() == db.pool_handle

    _on_thread(owner, per_op=False)


@test("the connection goes back when the block ends, also when it raises")
def test_connection_goes_back():
    async def body(db: Database) -> None:
        async with db.hold_connection():
            assert _db_pool_stats(db.pool_handle)["in_use"] == 1
        assert _db_pool_stats(db.pool_handle)["in_use"] == 0
        try:
            async with db.hold_connection():
                raise ValueError("leave")
        except ValueError:
            pass
        assert _db_pool_stats(db.pool_handle)["in_use"] == 0
        assert db._task_tx() is None

    _on_thread(body)


async def main() -> int:
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]
    print(f"\nDatabase.hold_connection ({len(tests)} tests)")
    print("=" * 60)
    for t in tests:
        await t()
    print(f"\n{'=' * 60}")
    print(f"Results: {RESULTS['passed']} passed, {RESULTS['failed']} failed")
    if RESULTS["errors"]:
        print("\nFailures:")
        for name, tb in RESULTS["errors"]:
            print(f"\n--- {name} ---")
            print(tb)
    return 0 if RESULTS["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
