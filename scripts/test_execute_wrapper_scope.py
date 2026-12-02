"""A query instrumentation wrapper belongs to the flow that installed it.

``db.execute_wrapper`` kept its stack in a plain list on the Database, appended
on enter and ``pop()``ed on exit — the LAST element, not the caller's own. One
line above it the transaction state carries a comment explaining why the state
beside it must not be process-shared: under free-threading a shared list races,
and one thread's exit does the other thread's bookkeeping.

That is exactly what happened here, in both directions. A wrapper installed by
one thread intercepted every query every other thread issued, so a counter
counted somebody else's work and a timer timed it. And two overlapping blocks
removed each other's wrapper on exit: whichever left first popped the other's,
so the first block kept instrumenting after it had ended and the second was
uninstrumented while it was still running.

The documented uses are the concurrent ones. Counting queries, timing them, and
the guard that asserts a handler issues NO queries — a guard that can be lifted
out from under itself by another thread's exit, and can also fire on a query
that thread issued. Both readings of the same test are wrong.

The stack now lives in a ContextVar holding an immutable tuple that is replaced
rather than appended to, and leaving a block removes the wrapper it installed by
identity rather than whichever one is last. Between them those two rules make a
block's scope exact: a concurrent flow's wrapper is not in this flow's stack to
begin with, and within one flow two blocks left in the order they were entered
still each remove their own. A ContextVar rather than a threading.local because
a WRITE to a threading.local serializes process-wide on this platform's
free-threaded build, and this one is written twice per instrumented block.

These checks assert what each wrapper SAW — the SQL that reached it — rather
than the length of a list, because a wrapper that sees the wrong queries is the
defect and a list of the right length proves nothing about it. With the
ContextVar reverted to a shared list the isolation checks fail with each
thread's wrapper holding the other's SQL, and the overlap check fails with the
outer block's wrapper still installed after the inner block left.

That ContextVar was then built PER DATABASE INSTANCE, under a name carrying the
instance's id. Every query read it off the instance's ``__dict__`` — a
reference count every serving thread contends for — and the set of them was
bounded only by how many Databases the process builds, so none of them could be
pinned. One module-level variable now holds the whole registry, keyed by
instance the way the transaction state beside it is, and it is pinned. The
instance's entry exists only while a block on it is open, so an id the
allocator reuses cannot find a predecessor's stack waiting for it. The checks
for that shape assert on the MODULE — one pinned variable, no ContextVar minted
on an instance — and on cross-instance isolation, which a single shared
registry has to keep and a careless key would lose.

Run: uv run hyper-test execute_wrapper_scope

# hyper-test: db_isolated
"""

import asyncio
import threading
from contextvars import ContextVar

import hyperdjango.database as database_module
from hyperdjango.database import Database
from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


def _recorder(seen: list[str]):
    """A wrapper that records the SQL of every query it is given."""

    def wrapper(execute, sql, params):
        seen.append(sql)
        return execute(sql, params)

    return wrapper


# ── 1. two threads, each with its own wrapper ───────────────────────────────


def test_a_wrapper_sees_only_its_own_thread(db: Database) -> None:
    """The real shape: two request threads instrumenting themselves at once.

    Both threads are held at a barrier with their wrapper installed, so the two
    blocks genuinely overlap rather than running one after the other.
    """
    seen_a: list[str] = []
    seen_b: list[str] = []
    installed = threading.Barrier(2, timeout=10)
    queried = threading.Barrier(2, timeout=10)
    failures: list[str] = []

    def flow(name: str, seen: list[str]) -> None:
        sql = f"SELECT {name!r}::text AS who"
        try:
            with db.execute_wrapper(_recorder(seen)):
                installed.wait()
                asyncio.run(db.query_val(sql))
                queried.wait()
        # blind-except: a thread's failure has to reach the main thread as a
        # recorded finding rather than vanishing into a dead worker.
        except Exception as exc:
            failures.append(f"{name}: {exc!r}")

    threads = [
        threading.Thread(target=flow, args=("alpha", seen_a)),
        threading.Thread(target=flow, args=("beta", seen_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    check("threads.both flows completed", not failures, "; ".join(failures))
    check(
        "threads.alpha's wrapper saw exactly one query",
        len(seen_a) == 1,
        f"saw {seen_a}",
    )
    check(
        "threads.and it was alpha's own",
        seen_a == ["SELECT 'alpha'::text AS who"],
        f"saw {seen_a} — a wrapper installed by one thread intercepted another's",
    )
    check(
        "threads.beta's wrapper saw exactly one query",
        len(seen_b) == 1,
        f"saw {seen_b}",
    )
    check(
        "threads.and it was beta's own",
        seen_b == ["SELECT 'beta'::text AS who"],
        f"saw {seen_b}",
    )


def test_an_uninstrumented_thread_stays_uninstrumented(db: Database) -> None:
    """A thread that installed nothing must not be wrapped by a thread that did.

    This is the reading that makes an assertion like "this handler issues no
    queries" answer about the wrong work: the guard is installed on one thread
    and fires on a query another thread had every right to run.
    """
    seen: list[str] = []
    guard_in = threading.Event()
    other_done = threading.Event()
    failures: list[str] = []

    def blocked_flow() -> None:
        try:
            with db.execute_wrapper(_recorder(seen)):
                guard_in.set()
                other_done.wait(timeout=10)
        # blind-except: report from the worker rather than lose it.
        except Exception as exc:
            failures.append(repr(exc))

    def plain_flow() -> None:
        try:
            guard_in.wait(timeout=10)
            asyncio.run(db.query_val("SELECT 'unwrapped'::text AS who"))
        # blind-except: report from the worker rather than lose it.
        except Exception as exc:
            failures.append(repr(exc))
        finally:
            other_done.set()

    threads = [
        threading.Thread(target=blocked_flow),
        threading.Thread(target=plain_flow),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    check("unwrapped.both flows completed", not failures, "; ".join(failures))
    check(
        "unwrapped.the other thread's query did not reach the wrapper",
        seen == [],
        f"saw {seen} — a wrapper counted, timed, or blocked work it did not own",
    )


# ── 2. overlapping blocks on one flow ───────────────────────────────────────


async def test_leaving_a_block_removes_that_block(db: Database) -> None:
    """Nesting removes the inner wrapper, and leaves the outer one in place."""
    outer: list[str] = []
    inner: list[str] = []

    with db.execute_wrapper(_recorder(outer)):
        await db.query_val("SELECT 1 AS one")
        with db.execute_wrapper(_recorder(inner)):
            await db.query_val("SELECT 2 AS two")
        await db.query_val("SELECT 3 AS three")

    await db.query_val("SELECT 4 AS four")

    check(
        "nesting.the outer wrapper saw its whole block and nothing after it",
        outer == ["SELECT 1 AS one", "SELECT 2 AS two", "SELECT 3 AS three"],
        f"saw {outer}",
    )
    check(
        "nesting.the inner wrapper saw only its own block",
        inner == ["SELECT 2 AS two"],
        f"saw {inner} — leaving the inner block removed the wrong wrapper",
    )


async def test_overlapping_blocks_each_end_where_they_end(db: Database) -> None:
    """Two blocks entered and left out of order, on one flow.

    Entering A, entering B, leaving A, leaving B is the interleaving a
    ``pop()``-based stack cannot represent: leaving A takes B's wrapper, so A
    keeps instrumenting and B stops. Held open with explicit enter/exit because
    that is the shape the defect needs.
    """
    first: list[str] = []
    second: list[str] = []

    cm_first = db.execute_wrapper(_recorder(first))
    cm_second = db.execute_wrapper(_recorder(second))
    cm_first.__enter__()
    try:
        cm_second.__enter__()
        try:
            await db.query_val("SELECT 5 AS both")
        finally:
            # Leaving the OUTER one first: a pop() takes the inner block's.
            cm_first.__exit__(None, None, None)
        await db.query_val("SELECT 6 AS second_only")
    finally:
        cm_second.__exit__(None, None, None)

    await db.query_val("SELECT 8 AS neither")

    check(
        "overlap.the block that left first stopped seeing queries",
        first == ["SELECT 5 AS both"],
        f"saw {first} — it kept instrumenting after it had ended",
    )
    check(
        "overlap.the block still open kept seeing them",
        second == ["SELECT 5 AS both", "SELECT 6 AS second_only"],
        f"saw {second} — it was uninstrumented while it was still running",
    )
    check(
        "overlap.and neither saw the query after both had ended",
        "SELECT 8 AS neither" not in first + second,
        f"first={first} second={second}",
    )


async def test_a_wrapper_still_blocks_its_own_queries(db: Database) -> None:
    """The guard use, on the flow that installed it."""
    reached: list[str] = []

    def block(execute, sql, params):
        raise RuntimeError(f"unexpected query: {sql}")

    try:
        with db.execute_wrapper(block):
            await db.query_val("SELECT 1")
        check("guard.a blocking wrapper refuses the query", False, "query went through")
    except RuntimeError as exc:
        check(
            "guard.a blocking wrapper refuses the query",
            "unexpected query" in str(exc),
            str(exc),
        )

    # And the guard is gone once its block is.
    value = await db.query_val("SELECT 7")
    reached.append("ok")
    check("guard.and is lifted when the block ends", value == 7 and reached == ["ok"])


async def test_a_task_started_inside_the_block_is_covered(db: Database) -> None:
    """A task started from inside the block inherits the flow's wrappers.

    This is the property that makes instrumentation usable from a handler that
    fans work out: the wrapper follows the work the block started, and still
    does not follow work started anywhere else.
    """
    seen: list[str] = []

    async def child() -> None:
        await db.query_val("SELECT 9 AS child")

    with db.execute_wrapper(_recorder(seen)):
        await asyncio.gather(child(), db.query_val("SELECT 10 AS parent"))

    check(
        "tasks.the wrapper saw both the parent's query and the child's",
        set(seen) == {"SELECT 9 AS child", "SELECT 10 AS parent"},
        f"saw {seen}",
    )


# ── 3. one pinned variable for the process, keyed by instance ───────────────


def _module_wrapper_vars() -> dict[str, ContextVar[dict[int, tuple] | None]]:
    """The module-level ContextVars that hold wrapper state, by name.

    Read out of the module's namespace rather than by attribute so a shape
    that does not have one records a failed check instead of raising and
    taking the rest of the file with it.
    """
    return {
        name: value
        for name, value in vars(database_module).items()
        if isinstance(value, ContextVar) and "wrapper" in name
    }


def test_no_contextvar_is_minted_on_an_instance(db: Database) -> None:
    """The wrapper stack is not a per-instance ContextVar any more.

    A ContextVar per Database is an object the interpreter keeps for the life
    of the context it was set in, in a set bounded only by how many Databases
    the process builds — so it cannot be pinned, and every query paid a
    contended reference count reading it off the instance.
    """
    minted = [name for name, value in vars(db).items() if isinstance(value, ContextVar)]
    check(
        "shape.no ContextVar is built on a Database instance",
        minted == [],
        f"instance attributes hold ContextVars: {minted}",
    )

    module_vars = _module_wrapper_vars()
    check(
        "shape.exactly one module-level wrapper ContextVar",
        list(module_vars) == ["_execute_wrapper_context"],
        f"module-level wrapper ContextVars: {list(module_vars)}",
    )
    check(
        "shape.and it is pinned for the process",
        [name for name, var in module_vars.items() if is_immortal(var)]
        == ["_execute_wrapper_context"],
        "the variable every query loads by name is an ordinary object",
    )


def test_the_registry_is_empty_when_no_block_is_open(db: Database) -> None:
    """An instance's entry lives exactly as long as a block on it.

    A key left behind is a stack a later Database at the same address would
    inherit, and a registry that only ever grows.
    """

    def noop(execute, sql, params):
        return execute(sql, params)

    registry_var = _module_wrapper_vars().get("_execute_wrapper_context")
    if registry_var is None:
        check(
            "registry.the process has one wrapper registry to read",
            False,
            "hyperdjango.database has no module-level wrapper registry",
        )
        return

    with db.execute_wrapper(noop):
        inside = registry_var.get()
        check(
            "registry.the instance has an entry while its block is open",
            inside is not None and inside.get(id(db)) == (noop,),
            f"registry held {inside}",
        )
    after = registry_var.get()
    check(
        "registry.and nothing once the block has left",
        after is None or id(db) not in after,
        f"registry still holds {after}",
    )
    check(
        "registry.the instance reads no wrappers",
        db._execute_wrappers == (),
        f"read {db._execute_wrappers}",
    )


async def test_two_databases_do_not_share_a_stack(db: Database) -> None:
    """A wrapper installed on one Database does not reach another's queries.

    One registry for the process is only correct if the key separates the
    instances: the previous shape got this from having a variable each.
    """
    seen_first: list[str] = []
    seen_second: list[str] = []

    other = Database(DB_URL, max_size=2)
    await other.connect()
    try:
        with db.execute_wrapper(_recorder(seen_first)):
            check(
                "instances.the other Database reads no wrappers",
                other._execute_wrappers == (),
                f"read {other._execute_wrappers}",
            )
            await other.query_val("SELECT 11 AS other_db")
            with other.execute_wrapper(_recorder(seen_second)):
                await other.query_val("SELECT 12 AS other_instrumented")
                await db.query_val("SELECT 13 AS first_instrumented")
    finally:
        await other.disconnect()

    check(
        "instances.the first wrapper saw only its own Database's query",
        seen_first == ["SELECT 13 AS first_instrumented"],
        f"saw {seen_first} — one Database's wrapper reached another's queries",
    )
    check(
        "instances.the second wrapper saw only its own Database's query",
        seen_second == ["SELECT 12 AS other_instrumented"],
        f"saw {seen_second}",
    )


async def run_async_tests(db: Database) -> None:
    print("\n── overlapping blocks on one flow ──")
    await test_leaving_a_block_removes_that_block(db)
    await test_overlapping_blocks_each_end_where_they_end(db)
    await test_a_wrapper_still_blocks_its_own_queries(db)
    await test_a_task_started_inside_the_block_is_covered(db)
    print("\n── one pinned variable, keyed by instance ──")
    await test_two_databases_do_not_share_a_stack(db)


def main() -> bool:
    db = Database(DB_URL)
    asyncio.run(db.connect())
    try:
        print("\n── one wrapper, one flow ──")
        test_a_wrapper_sees_only_its_own_thread(db)
        test_an_uninstrumented_thread_stays_uninstrumented(db)
        test_no_contextvar_is_minted_on_an_instance(db)
        test_the_registry_is_empty_when_no_block_is_open(db)
        asyncio.run(run_async_tests(db))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
