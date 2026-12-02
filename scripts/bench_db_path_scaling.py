"""Where the per-query floor of ``Database.execute`` goes at width.

``db_bind_int_param`` — one ``Database.execute`` binding an int, one
PostgreSQL round trip — is the floor every bind and decode row is read
against, and it reads at about a third of the machine's control. Two things
could hold it there and a single row cannot tell them apart: the PostgreSQL
backends run on the same cores as the client threads, so the round trip
competes with its own server; and every query walks a chain of Python on the
way to the driver. This script separates them by measuring the same round trip
with progressively more of the platform in front of it, in one process:

``native_execute``
    ``_db_execute(handle, sql, params)`` called directly, no event loop, no
    ``Database``. What the host and the driver allow — the platform cannot do
    better than this row.
``native_in_loop``
    The same call made from a coroutine driven by this thread's own event
    loop, the way the workload drives ``Database.execute``. The difference to
    the row above is asyncio's, not the platform's.
``db_execute_constructed``
    ``await db.execute(...)`` on a ``Database`` built and connected but never
    installed — what a test or a script holds.
``db_execute_installed``
    The same on the ``Database`` installed with ``set_db`` — what a served
    process's every query reaches.
``db_query_plain_row`` / ``db_query_json_plain_row`` / ``db_bind_dict_param``
    The installed database's decode, JSON and dict-bind paths, which share the
    Python half of the chain with ``execute``.
``tx_depth_new`` / ``tx_depth_installed``
    ``in_transaction()`` with this thread's transaction open, on a
    ``Database.__new__`` instance (the registered workload's shape) and on the
    installed one.

Each round-trip row runs sixteen queries per call and hands the thread's pinned
connection back after them, exactly as the registered workloads do, so the
rows are comparable with the ledger's.

``should_track`` / ``prep_args_int`` / ``prep_shape_*``
    The pure-Python pieces in front of the driver, one at a time; the
    ``prep_shape_*`` rows are the bisect that chose the Enum scan's shape.

``--probe`` prints whether each object the query path reads is immortal.

What it measured (2026-09-24, a host loaded by other work, so direction only;
fraction of the same run's control at eight threads, before → after):
``native_execute`` 54 % → 63 % (39.5 k → 47.7 k queries/s — the host and the
driver, untouched by the change: the drift is the host's),
``db_execute_installed`` 51 % → 68 % (31.1 k → 44.1 k/s, now within ~7 % of
the native floor's rate where it was ~21 % under it), ``db_query_plain_row``
37 % → 71 %, ``db_bind_dict_param`` 53 % → 78 %, ``db_query_json_plain_row``
115 % → 74 % (the first run's one-thread point read 2.8 k/s, so its fraction
is not comparable; eight threads 13.0 k → 44.5 k/s), ``prep_args_int``
16-36 % → 124 %, ``tx_depth_installed`` 15 % → 94-108 %. The Enum-scan bisect:
``isinstance(a, enum.Enum)`` 34-40 %, ``isinstance(type(a), EnumType)``
14-18 %, the metaclass identity test 106-118 %, the harness's own no-op 97-109 %.
What remains of the floor is the host's: the PostgreSQL backends share the
client threads' cores, and the driver's own call reads at 54-63 % with nothing
of the platform in front of it.

Usage:
    uv run python scripts/bench_db_path_scaling.py
    uv run python scripts/bench_db_path_scaling.py --threads 1,8 --only native_execute
    uv run python scripts/bench_db_path_scaling.py --probe
"""

from __future__ import annotations

import argparse
import asyncio
import enum
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_execute,
    _db_release_thread_conn,
)

from hyperdjango import database as _database_module  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402

#: Queries per ``work()`` call — the registered bind rows' batch.
BATCH = 16

_INT_SQL = "SELECT $1::int"
_DICT_SQL = "SELECT $1::jsonb"
_PLAIN_ROW_SQL = (
    "SELECT g AS n, 'row ' || g::text AS label, (g % 2 = 0) AS flag "
    "FROM generate_series(1, 50) AS g"
)


@dataclass(slots=True)
class _Pools:
    """The two Databases every round-trip row shares, built before any thread."""

    installed: Database
    constructed: Database


_LOOPS: list[asyncio.AbstractEventLoop] = []
_LOOPS_LOCK = threading.Lock()


def _own_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    with _LOOPS_LOCK:
        _LOOPS.append(loop)
    return loop


def _open_pools(url: str) -> _Pools:
    async def run() -> _Pools:
        installed = Database(url, max_size=48)
        await installed.connect()
        constructed = Database(url, max_size=48)
        await constructed.connect()
        return _Pools(installed=installed, constructed=constructed)

    pools = asyncio.run(run())
    set_db(pools.installed)
    return pools


def make_native_execute(pools: _Pools) -> Callable[[int], Callable[[int], None]]:
    handle = pools.installed.pool_handle

    def make(_index: int) -> Callable[[int], None]:
        params = (7,)
        sql = _INT_SQL

        def work(_i: int) -> None:
            for _ in range(BATCH):
                _db_execute(handle, sql, params)
            _db_release_thread_conn(handle)

        return work

    return make


def make_native_in_loop(pools: _Pools) -> Callable[[int], Callable[[int], None]]:
    handle = pools.installed.pool_handle

    def make(_index: int) -> Callable[[int], None]:
        loop = _own_loop()
        params = (7,)
        sql = _INT_SQL

        async def one() -> int:
            return _db_execute(handle, sql, params)

        async def batch() -> None:
            for _ in range(BATCH):
                await one()

        def work(_i: int) -> None:
            loop.run_until_complete(batch())
            _db_release_thread_conn(handle)

        return work

    return make


def _make_db_rows(
    db: Database, run: Callable[[Database], object]
) -> Callable[[int], Callable[[int], None]]:
    handle = db.pool_handle

    def make(_index: int) -> Callable[[int], None]:
        loop = _own_loop()

        def work(_i: int) -> None:
            loop.run_until_complete(run(db))
            _db_release_thread_conn(handle)

        return work

    return make


async def _execute_batch(db: Database) -> None:
    for _ in range(BATCH):
        await db.execute(_INT_SQL, 7)


async def _query_batch(db: Database) -> None:
    for _ in range(BATCH):
        await db.query(_PLAIN_ROW_SQL)


async def _json_batch(db: Database) -> None:
    for _ in range(BATCH):
        await db.query_json(_PLAIN_ROW_SQL)


def make_dict_bind(db: Database) -> Callable[[int], Callable[[int], None]]:
    handle = db.pool_handle

    def make(_index: int) -> Callable[[int], None]:
        loop = _own_loop()
        payload = {"name": "row", "count": 7, "ratio": 0.5, "flag": True}

        async def batch() -> None:
            for _ in range(BATCH):
                await db.execute(_DICT_SQL, payload)

        def work(_i: int) -> None:
            loop.run_until_complete(batch())
            _db_release_thread_conn(handle)

        return work

    return make


def make_tx_depth(db: Database) -> Callable[[int], Callable[[int], None]]:
    def make(_index: int) -> Callable[[int], None]:
        db._tx_depth.depth = 1
        in_transaction = db.in_transaction

        def work(_i: int) -> None:
            in_transaction()

        return work

    return make


def make_should_track(_pools: _Pools) -> Callable[[int], Callable[[int], None]]:
    """The observer check every query makes before it decides to time itself."""

    def make(_index: int) -> Callable[[int], None]:
        should_track = _database_module._should_track_query

        def work(_i: int) -> None:
            should_track()

        return work

    return make


def make_prep_args(_pools: _Pools) -> Callable[[int], Callable[[int], None]]:
    """The Enum scan every query runs over its parameters, on one int."""

    def make(_index: int) -> Callable[[int], None]:
        prep = _database_module._prep_args
        args = tuple([7])  # this thread's own, as a call's *args is

        def work(_i: int) -> None:
            prep(args)

        return work

    return make


def _prep_noop(args: tuple[object, ...]) -> bool:
    """The harness's own cost: a module function that touches its argument."""
    return not args


def _prep_enum_isinstance(args: tuple[object, ...]) -> bool:
    """The Enum question as ``isinstance(a, enum.Enum)`` — the original shape."""
    return any(isinstance(a, enum.Enum) for a in args)


def _prep_enum_metaclass_isinstance(args: tuple[object, ...]) -> bool:
    """Asked of the argument's class against the Enum metaclass."""
    for a in args:
        if isinstance(type(a), enum.EnumType):
            return True
    return False


def _prep_enum_metaclass_identity(args: tuple[object, ...]) -> bool:
    """A class whose metaclass is ``type`` is answered by one identity test."""
    for a in args:
        meta = type(type(a))
        if meta is not type and issubclass(meta, enum.EnumType):
            return True
    return False


def make_prep_shape(
    shape: Callable[[tuple[object, ...]], bool],
) -> Callable[[_Pools], Callable[[int], Callable[[int], None]]]:
    """One candidate shape of the Enum scan, on one int, for the bisect."""

    def outer(_pools: _Pools) -> Callable[[int], Callable[[int], None]]:
        def make(_index: int) -> Callable[[int], None]:
            args = tuple([7])  # this thread's own, as a call's *args is
            # Rebound per thread: ``work`` reading ``shape`` from ``outer``'s
            # cell would read one cell every thread shares.
            fn = shape

            def work(_i: int) -> None:
                fn(args)

            return work

        return make

    return outer


def make_loop_marker(_pools: _Pools) -> Callable[[int], Callable[[int], None]]:
    """The multiplexing-loop question, asked from inside a running loop."""

    def make(_index: int) -> Callable[[int], None]:
        loop = _own_loop()
        is_multiplexing = _database_module._loop_is_multiplexing

        async def batch() -> None:
            for _ in range(BATCH):
                is_multiplexing()

        def work(_i: int) -> None:
            loop.run_until_complete(batch())

        return work

    return make


def probe(pools: _Pools) -> None:
    """Print whether each object a query reaches is immortal."""
    db = pools.installed
    rows: list[tuple[str, bool]] = [
        ("installed Database", is_immortal(db)),
        ("constructed Database", is_immortal(pools.constructed)),
        ("_db_execute", is_immortal(_db_execute)),
        ("asyncio.get_running_loop", is_immortal(asyncio.get_running_loop)),
        ("Database.execute.__qualname__", is_immortal(Database.execute.__qualname__)),
        ("database module __dict__", is_immortal(vars(_database_module))),
        ("performance module", is_immortal(_database_module._perf_module)),
        ("Database class", is_immortal(Database)),
    ]
    for name, pinned in rows:
        print(f"  {name:40s} {'immortal' if pinned else 'ordinary'}")


def _format(
    result: ScalingResult, control: ScalingResult, threads: tuple[int, ...]
) -> str:
    parts = []
    for n in threads:
        point = next(p for p in result.points if p.threads == n)
        speedup = result.speedup_at(n)
        ctl = control.speedup_at(n)
        frac = speedup / ctl if ctl > 0 else 0.0
        parts.append(
            f"{n}t {point.ops_per_sec * BATCH_FOR[result.label]:>12,.0f}/s {frac:6.0%}"
        )
    return f"{result.label:26s} " + "  ".join(parts)


#: Operations one ``work()`` call performs, per row, so rates read as queries.
BATCH_FOR: dict[str, int] = {}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--threads", default="1,8")
    parser.add_argument("--seconds", type=float, default=0.5)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--only", default="")
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    threads = tuple(int(t) for t in args.threads.split(","))
    # env-boundary: a benchmark points at whatever database the operator gives it.
    url = os.environ.get("DATABASE_URL", "postgres://localhost/hyper_benchmark")
    pools = _open_pools(url)
    if args.probe:
        probe(pools)
        return 0

    new_db = Database.__new__(Database)
    rows: dict[str, tuple[Callable[[int], Callable[[int], None]], int]] = {
        "native_execute": (make_native_execute(pools), BATCH),
        "native_in_loop": (make_native_in_loop(pools), BATCH),
        "db_execute_constructed": (
            _make_db_rows(pools.constructed, _execute_batch),
            BATCH,
        ),
        "db_execute_installed": (_make_db_rows(pools.installed, _execute_batch), BATCH),
        "db_query_plain_row": (_make_db_rows(pools.installed, _query_batch), BATCH),
        "db_query_json_plain_row": (_make_db_rows(pools.installed, _json_batch), BATCH),
        "db_bind_dict_param": (make_dict_bind(pools.installed), BATCH),
        "should_track": (make_should_track(pools), 1),
        "prep_args_int": (make_prep_args(pools), 1),
        "prep_shape_noop": (make_prep_shape(_prep_noop)(pools), 1),
        "prep_shape_isinstance": (make_prep_shape(_prep_enum_isinstance)(pools), 1),
        "prep_shape_meta_isinstance": (
            make_prep_shape(_prep_enum_metaclass_isinstance)(pools),
            1,
        ),
        "prep_shape_meta_identity": (
            make_prep_shape(_prep_enum_metaclass_identity)(pools),
            1,
        ),
        "loop_marker": (make_loop_marker(pools), BATCH),
        "tx_depth_new": (make_tx_depth(new_db), 1),
        "tx_depth_installed": (make_tx_depth(pools.installed), 1),
    }
    wanted = [n for n in args.only.split(",") if n] or list(rows)
    control = measure_control(threads, args.seconds)
    print(
        "control                    "
        + "  ".join(f"{n}t {control.speedup_at(n):5.2f}x" for n in threads)
    )
    for name in wanted:
        make, per_call = rows[name]
        BATCH_FOR[name] = per_call
        result = measure_scaling(
            make, threads, args.seconds, label=name, repeats=args.repeats
        )
        print(_format(result, control, threads), flush=True)
        with _LOOPS_LOCK:
            loops, _LOOPS[:] = list(_LOOPS), []
        for loop in loops:
            loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
