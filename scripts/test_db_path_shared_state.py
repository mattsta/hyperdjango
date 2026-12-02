"""The query path touches no ordinary shared object, and still answers the same.

# hyper-test: db_isolated

Run: uv run hyper-test db_path_shared_state

What was wrong
--------------
Every query reached the ONE ``Database`` the process shares through a chain of
method calls and attribute reads — ``execute``, ``_check_pool``,
``_effective_handle``, ``_task_tx``, ``_run_tracked``, ``_run_op``,
``_tx_depth`` — and on the free-threaded interpreter each of those takes a
reference on an object every serving thread shares. The instance itself was
ordinary (it was believed to own the pool; the pool is the native registry's,
released by an explicit ``disconnect``), the driver's entry points were
ordinary extension functions, and the per-thread transaction depth was found
through a ``get_ident()``-keyed dict per Database reached through a bound
``get`` stored on the instance: three shared objects for a question whose
answer is the calling thread's own. ``Database.in_transaction()`` read at
15-23 % of the machine's control at eight threads; installed and pinned with
the state in a native thread slot it reads at 94-108 %
(``scripts/bench_db_path_scaling.py``, ``tx_depth_*``). On top of the chain,
every query built two closures (the native call and its error-classifying
wrapper) and three extra coroutine frames even when nothing was observing it,
and the parameter scan's ``isinstance(a, enum.Enum)`` — a MISS for every
ordinary parameter — looked ``__class__`` up through a descriptor every thread
shares (34 % of control on one int; the metaclass identity test reads 106 %).

What this proves
----------------
* INSTALLING pins: ``set_db`` and the default ``get_db`` build make the
  Database and its transaction key immortal; CONSTRUCTING does not — a
  Database built and never installed is ordinary and is freed when dropped.
  The class, the state class, every driver entry point, the statement-handle
  table and the handles it stores are immortal; a re-registered handle is the
  same pinned object, so overflow churn pins nothing new.
* Every coroutine function compiled in ``hyperdjango.database`` has an
  immortal qualified name (a coroutine takes a reference on it per call).
* Transaction state is the calling THREAD's: it lives in the thread's own slot
  dict, is keyed per Database, is the same object on every question, and two
  threads never see each other's. A ``Database.__new__`` instance first-touched
  by 24 threads at once gets ONE key, so no thread loses the depth it wrote.
  A thread's dict is swept of idle states at its bound and keeps a live one.
* 24 threads each run nested ``atomic()`` blocks at once — a savepoint rolled
  back, a sibling released, an ``on_commit`` registered — on the installed,
  pinned Database, and each sees exactly its own depths, its own connection's
  transaction-local state (the rolled-back savepoint's value gone, the
  released one's kept, all of it gone after COMMIT) and its own callback, once.
* The bare path answers what the layered path answered: ``execute`` returns
  the affected-row count, ``query``/``query_one``/``query_val``/
  ``query_tuples``/``query_json`` return the rows, and a PostgreSQL failure
  surfaces as the typed class (``ProgrammingError``), not a bare ``RuntimeError``.
* The layers still engage when asked for: an ``execute_wrapper`` sees the
  statement, a query-timing observer is handed it, and a multiplexing loop or a
  task-scoped transaction takes the layered path.
* The Enum scan converts Enum, IntEnum and StrEnum members and returns
  ordinary parameters as the very tuple it was given.

Measured peak RSS: 52 MB (``peak_rss_mb`` in the run JSON) — 24 threads, one pool
of 40, no table.
"""

import asyncio
import enum
import inspect
import sys
import threading
import types
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango._hyperdjango_native import _db_release_thread_conn  # noqa: E402

import hyperdjango.database as dbmod  # noqa: E402
from hyperdjango import performance as perf_module  # noqa: E402
from hyperdjango.database import (  # noqa: E402
    Database,
    get_db,
    mark_loop_multiplexing,
    set_db,
)
from hyperdjango.db.pgzig_connection import ProgrammingError  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.native import _tls_get  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
THREADS = 24


class Color(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 3


class Mode(enum.StrEnum):
    FAST = "fast"


# ── lifetime decisions ──────────────────────────────────────────────────────


def test_installed_is_pinned_constructed_is_not() -> None:
    constructed = Database(DB_URL)
    check(
        "a constructed Database is ordinary",
        not is_immortal(constructed),
    )
    installed = Database(DB_URL)
    # A key past the interpreter's small-int cache is an ordinary int unless
    # pinned; force one so the check below is about the pin, not the cache.
    installed._tx_key = dbmod._next_tx_key() + 1000
    previous = dbmod._db
    set_db(installed)
    try:
        check("set_db pins the Database it installs", is_immortal(installed))
        check(
            "and the transaction key every question reads",
            is_immortal(installed._tx_key),
        )
    finally:
        set_db(previous)
    check("the constructed one is still ordinary", not is_immortal(constructed))


def test_get_db_default_build_is_pinned() -> None:
    previous = dbmod._db
    set_db(None)
    try:
        with override_setting("DATABASE_URL", DB_URL):
            built = get_db()
        check("get_db's default build is pinned", is_immortal(built))
        check("and is what get_db answers next", get_db() is built)
        asyncio.run(built.disconnect())
    finally:
        set_db(previous)


def test_process_lifetime_objects_are_pinned() -> None:
    natives = [
        dbmod._db_execute,
        dbmod._db_query,
        dbmod._db_query_dicts,
        dbmod._db_query_json,
        dbmod._db_register_query,
    ]
    check(
        "every driver entry point a query loads is immortal",
        all(is_immortal(fn) for fn in natives),
        f"{[fn.__name__ for fn in natives if not is_immortal(fn)]}",
    )
    check("the Database class is pinned", is_immortal(Database))
    check("the thread state class is pinned", is_immortal(dbmod._ThreadTxState))
    check(
        "the statement-handle table, its first-sighting map and their writer lock are pinned",
        is_immortal(dbmod._query_handle_cache)
        and is_immortal(dbmod._query_seen_once)
        and is_immortal(dbmod._query_cache_lock),
    )
    check(
        "every canonical handle integer is pinned",
        all(is_immortal(h) for h in dbmod._QUERY_HANDLE_INTS)
        and len(dbmod._QUERY_HANDLE_INTS) == dbmod._QUERY_REGISTRY_SLOTS,
    )
    check(
        "the running-loop lookup is pinned",
        is_immortal(dbmod._get_running_loop),
    )
    sql = "SELECT 'db path handle probe'::text"
    dbmod._query_handle(sql)  # first sighting: remembered, not registered
    first = dbmod._query_handle(sql)
    stored = dbmod._query_handle_cache.get(sql)
    check(
        "a registered statement's stored handle is the canonical pinned integer",
        first >= 0
        and stored is dbmod._QUERY_HANDLE_INTS[first]
        and is_immortal(stored),
        f"first={first} stored={stored!r}",
    )
    dbmod._query_handle_cache.clear()  # every entry dropped, in place
    dbmod._query_handle(sql)
    again = dbmod._query_handle(sql)
    check(
        "re-registering after a drop stores the same object again",
        dbmod._query_handle_cache.get(sql) is stored and again == first,
        f"again={again}",
    )
    check(
        "the drop emptied the pinned table in place",
        is_immortal(dbmod._query_handle_cache),
    )


_ASYNC_FLAGS = inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR


def _async_codes(code: types.CodeType) -> list[types.CodeType]:
    """``code`` if it compiles a coroutine or async generator, and every such
    code object nested in it (an ``async def`` defined inside a method)."""
    found: list[types.CodeType] = [code] if code.co_flags & _ASYNC_FLAGS else []
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            found.extend(_async_codes(const))
    return found


def _module_functions() -> list[types.FunctionType]:
    """The live functions of the module and the Database class, unwrapped."""
    out: list[types.FunctionType] = []
    for value in list(vars(dbmod).values()) + list(vars(Database).values()):
        if isinstance(value, (staticmethod, classmethod)):
            value = value.__func__
        elif isinstance(value, property):
            value = value.fget
        # dynamic-attr: an asynccontextmanager keeps the generator function it
        # wraps under __wrapped__; a plain function has no such attribute.
        value = getattr(value, "__wrapped__", value)
        if isinstance(value, types.FunctionType) and value.__module__ == dbmod.__name__:
            out.append(value)
    return out


def test_coroutine_qualnames_are_immortal() -> None:
    """A coroutine takes a reference on its function's qualified name per
    call; a def's name comes from its code object, so every async code object
    the module holds — top-level and nested — is checked, plus every live
    function's ``__qualname__`` (which a run-time assignment could replace)."""
    functions = _module_functions()
    codes = [c for fn in functions for c in _async_codes(fn.__code__)]
    ordinary_codes = [c.co_qualname for c in codes if not is_immortal(c.co_qualname)]
    ordinary_live = [
        fn.__qualname__
        for fn in functions
        if fn.__code__.co_flags & _ASYNC_FLAGS and not is_immortal(fn.__qualname__)
    ]
    check(
        "the walk found the module's coroutine functions",
        len(codes) >= 10,
        f"found {len(codes)}",
    )
    check(
        "every compiled coroutine's qualified name is immortal",
        not ordinary_codes,
        f"ordinary: {ordinary_codes}",
    )
    check(
        "and no live coroutine function carries a run-time-built one",
        not ordinary_live,
        f"ordinary: {ordinary_live}",
    )


# ── transaction state is the thread's ───────────────────────────────────────


def test_state_lives_in_the_threads_slot() -> None:
    db = Database(DB_URL)
    state = db._tx_depth
    states = _tls_get(dbmod._TX_SLOT)
    check(
        "the state is in this thread's slot dict under the Database's key",
        states is not None and states.get(db._tx_key) is state,
    )
    check("and the same object on every question", db._tx_depth is state)
    seen: list[object] = []

    def other() -> None:
        seen.append(db._tx_depth)
        seen.append(_tls_get(dbmod._TX_SLOT))

    t = threading.Thread(target=other)
    t.start()
    t.join()
    check(
        "another thread gets its own state and its own dict",
        seen[0] is not state and seen[1] is not states,
    )
    second = Database(DB_URL)
    second._tx_depth.depth = 5
    check(
        "a second Database on this thread has its own depth",
        db._tx_depth.depth == 0 and second._tx_depth.depth == 5,
    )
    second._tx_depth.depth = 0


def test_new_instance_first_touch_agrees_on_one_key() -> None:
    db = Database.__new__(Database)
    start = threading.Barrier(THREADS)
    wrote = threading.Barrier(THREADS)
    errors: list[str] = []
    keys: set[int] = set()
    lock = threading.Lock()

    def run(index: int) -> None:
        start.wait()
        db._tx_depth.depth = index + 1
        wrote.wait()
        mine = db._tx_depth.depth
        with lock:
            keys.add(db._tx_key)
            if mine != index + 1:
                errors.append(f"thread {index} wrote {index + 1} read {mine}")

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"{THREADS} threads first-touching one instance keep their own depths",
        not errors,
        f"{errors}",
    )
    check("and all of them agreed on one key", len(keys) == 1, f"{keys}")


def test_sweep_drops_idle_keeps_live() -> None:
    result: dict[str, bool] = {}

    def run() -> None:
        live = Database(DB_URL)
        live._tx_depth.depth = 2
        pending = Database(DB_URL)
        pending._tx_depth.callbacks = ["announce"]
        throwaways = [Database(DB_URL) for _ in range(dbmod._TX_STATES_SWEEP_AT)]
        for db in throwaways:
            db._tx_depth  # noqa: B018 — the first question installs a state
        states = _tls_get(dbmod._TX_SLOT)
        result["bounded"] = len(states) <= dbmod._TX_STATES_SWEEP_AT
        result["live kept"] = live._tx_depth.depth == 2
        result["pending callback kept"] = pending._tx_depth.callbacks == ["announce"]

    t = threading.Thread(target=run)
    t.start()
    t.join()
    check("a thread's state dict stays bounded", result.get("bounded", False))
    check(
        "an open transaction's state survives the sweep", result.get("live kept", False)
    )
    check(
        "a state holding a callback survives the sweep",
        result.get("pending callback kept", False),
    )


# ── nested atomic() on the installed Database, 24 threads at once ───────────


class _Rollback(Exception):
    """Raised inside a savepoint to roll it back."""


async def _nested_flow(db: Database, index: int, gate: threading.Barrier) -> list[str]:
    problems: list[str] = []
    committed: list[int] = []
    setting = "hd.path_probe"
    async with db.atomic():
        await db.query_val("SELECT set_config($1, $2, true)", setting, f"outer-{index}")
        if db._tx_depth.depth != 1:
            problems.append(f"outer depth {db._tx_depth.depth}")
        try:
            async with db.atomic():
                await db.query_val(
                    "SELECT set_config($1, $2, true)", setting, f"lost-{index}"
                )
                raise _Rollback
        except _Rollback:
            pass
        after_rollback = await db.query_val("SELECT current_setting($1)", setting)
        if after_rollback != f"outer-{index}":
            problems.append(f"after savepoint rollback read {after_rollback!r}")
        async with db.atomic():
            await db.query_val(
                "SELECT set_config($1, $2, true)", setting, f"kept-{index}"
            )
            if db._tx_depth.depth != 2:
                problems.append(f"inner depth {db._tx_depth.depth}")
            # Every thread is inside its own savepoint at this moment.
            gate.wait()
            if not db.in_transaction():
                problems.append("in_transaction False inside a savepoint")
        after_release = await db.query_val("SELECT current_setting($1)", setting)
        if after_release != f"kept-{index}":
            problems.append(f"after release read {after_release!r}")
        db.on_commit(lambda: committed.append(index))
    if db._tx_depth.depth != 0 or db.in_transaction():
        problems.append(f"after commit depth {db._tx_depth.depth}")
    after_commit = await db.query_val("SELECT current_setting($1, true)", setting)
    if after_commit not in ("", None):
        problems.append(f"after commit the local setting read {after_commit!r}")
    if committed != [index]:
        problems.append(f"on_commit fired {committed}")
    return problems


def test_nested_atomic_across_threads() -> None:
    async def open_db() -> Database:
        db = Database(DB_URL, max_size=THREADS + 16)
        await db.connect()
        return db

    db = asyncio.run(open_db())
    previous = dbmod._db
    set_db(db)
    gate = threading.Barrier(THREADS)
    results: dict[int, list[str]] = {}
    lock = threading.Lock()

    def run(index: int) -> None:
        loop = asyncio.new_event_loop()
        try:
            problems = loop.run_until_complete(_nested_flow(db, index, gate))
        except BaseException as exc:  # noqa: BLE001 — recorded as the outcome
            gate.abort()
            problems = [f"{type(exc).__name__}: {exc}"]
        finally:
            loop.close()
            _db_release_thread_conn(db.pool_handle)
        with lock:
            results[index] = problems

    try:
        threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        failures = {i: p for i, p in results.items() if p}
        check(
            f"{THREADS} threads' nested atomic() blocks each saw only their own state",
            len(results) == THREADS and not failures,
            f"{failures}",
        )
        check(
            "the calling thread was never in a transaction",
            not db.in_transaction(),
        )
    finally:
        set_db(previous)
        asyncio.run(db.disconnect())


# ── the bare path answers what the layered path answered ────────────────────


async def _bare_path(db: Database) -> None:
    check("the production shape takes the bare path", dbmod._query_runs_bare(db))
    check(
        "execute returns the affected-row count",
        await db.execute("SELECT * FROM generate_series(1, 3)") == 3,
    )
    rows = await db.query("SELECT $1::int AS n, $2::text AS s", 7, "x")
    check("query returns dict rows", rows == [{"n": 7, "s": "x"}], f"{rows}")
    one = await db.query_one("SELECT $1::int AS n", 8)
    check("query_one returns the row", one == {"n": 8}, f"{one}")
    val = await db.query_val("SELECT $1::int + 1", 9)
    check("query_val returns the scalar", val == 10, f"{val}")
    tuples = await db.query_tuples("SELECT 1, 'a'")
    check("query_tuples returns tuples", tuples == [(1, "a")], f"{tuples}")
    blob = await db.query_json("SELECT 1 AS n")
    check("query_json returns the JSON document", blob == b'[{"n":1}]', f"{blob!r}")
    enum_val = await db.query_val("SELECT $1::text || $2::int", Color.RED, Level.HIGH)
    check("Enum parameters bind by value", enum_val == "red3", f"{enum_val!r}")
    try:
        await db.query_val("SELECT n FROM hd_db_path_no_such_table")
    except ProgrammingError:
        check("a PostgreSQL failure on the bare path is the typed class", True)
    except RuntimeError as exc:
        check(
            "a PostgreSQL failure on the bare path is the typed class",
            False,
            f"{exc!r}",
        )
    else:
        check(
            "a PostgreSQL failure on the bare path is the typed class",
            False,
            "no error raised",
        )


async def _layers_engage(db: Database) -> None:
    seen: list[str] = []

    def wrapper(execute, sql, params):
        seen.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(wrapper):
        check(
            "a wrapper in this flow leaves the bare path",
            not dbmod._query_runs_bare(db),
        )
        await db.execute("SELECT 1")
    check("an execute_wrapper sees the statement", seen == ["SELECT 1"], f"{seen}")

    timed: list[str] = []

    @dataclass(slots=True)
    class _Recorder:
        def record_query(self, sql: str, duration_ms: float) -> None:
            timed.append(sql)

    previous = perf_module._perf_middleware
    perf_module._perf_middleware = _Recorder()
    try:
        check("an observer leaves the bare path", not dbmod._query_runs_bare(db))
        await db.query_val("SELECT 2")
    finally:
        perf_module._perf_middleware = previous
    check(
        "a timing observer is handed the statement", timed == ["SELECT 2"], f"{timed}"
    )


async def _multiplexing(db: Database) -> tuple[bool, int]:
    mark_loop_multiplexing(asyncio.get_running_loop())
    bare = dbmod._query_runs_bare(db)
    return bare, await db.query_val("SELECT 3")


def test_bare_path_and_layers() -> None:
    async def run() -> None:
        db = Database(DB_URL)
        await db.connect()
        try:
            await _bare_path(db)
            await _layers_engage(db)
        finally:
            await db.disconnect()

    asyncio.run(run())

    async def run_mux() -> tuple[bool, int]:
        db = Database(DB_URL)
        await db.connect()
        try:
            return await _multiplexing(db)
        finally:
            await db.disconnect()

    bare, answer = asyncio.run(run_mux())
    check(
        "a multiplexing loop takes the layered path and still answers",
        not bare and answer == 3,
        f"bare={bare} answer={answer}",
    )


def test_task_transaction_leaves_bare_path() -> None:
    token = dbmod._tx_context.set({})
    try:
        check(
            "a task-scoped transaction registry leaves the bare path",
            not dbmod._query_runs_bare(Database(DB_URL)),
        )
    finally:
        dbmod._tx_context.reset(token)


def test_prep_args() -> None:
    plain = tuple([7, "s", 1.5, None, b"b", {"k": 1}, [1], Path("x")])
    check(
        "ordinary parameters come back as the same tuple",
        dbmod._prep_args(plain) is plain,
    )
    mixed = tuple([Color.RED, Level.HIGH, Mode.FAST, 4])
    check(
        "Enum, IntEnum and StrEnum members convert to their values",
        dbmod._prep_args(mixed) == ["red", 3, "fast", 4],
        f"{dbmod._prep_args(mixed)}",
    )
    check("no parameters come back untouched", dbmod._prep_args(()) == ())


def main() -> bool:
    test_installed_is_pinned_constructed_is_not()
    test_get_db_default_build_is_pinned()
    test_process_lifetime_objects_are_pinned()
    test_coroutine_qualnames_are_immortal()
    test_state_lives_in_the_threads_slot()
    test_new_instance_first_touch_agrees_on_one_key()
    test_sweep_drops_idle_keeps_live()
    test_nested_atomic_across_threads()
    test_bare_path_and_layers()
    test_task_transaction_leaves_bare_path()
    test_prep_args()
    return finish()


if __name__ == "__main__":
    run_main(main)
