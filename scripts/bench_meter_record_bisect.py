"""Bisect what one buffered meter record touches, at 1/8/24 threads.

Each row is one construct of ``MeterEngine.record_buffered`` on the warm engine
the ``meter_record_buffered`` scaling row drives, measured with
``benchmarks.scaling.core.measure_scaling`` against the same run's control, so
the rows compare with each other and with the ledger's row. Every row that
appends runs beside ONE background drainer (the flusher's ledger half, as
production and the scaling row do); rows that do not append run without it.

The engine is the scaling row's, installed (``set_meter_engine``) and so
pinned, as a production engine is.

``drive_noop``            drive a coroutine that returns at once: the floor
``front``                 ``engine._front()``: this thread's front, current
``monotonic_attr``        ``time.monotonic()`` through the module, as ``_front`` reads it
``monotonic_pinned``      the same function, pinned and bound as a global
``utc_now``               the native UTC clock ``_prepare_event`` stamps with
``bucket_starts``         the three bucket starts of one instant
``refuse_number``         the value check, bound read as a module global
``pending_tuple``         the pending-usage keys, built as the record builds them
``pending_event``         ``_PendingEvent(...)`` from prebuilt parts
``prepare_event``         ``engine._prepare_event(...)`` with this thread's front
``shard_append``          ``shard.append(prebuilt event)`` with the drainer
``record_buffered``       the whole record, with the drainer (the scaling row)

``shard_append`` appends faster than one drainer takes, so it runs into the
ledger's bound and measures the drop path; read it as that.

Usage::

    uv run python scripts/bench_meter_record_bisect.py [--label L] [--bound N] [row ...]
    uv run python scripts/bench_meter_record_bisect.py --drain-capacity
    uv run python scripts/bench_meter_record_bisect.py [--bound N] --hold SECONDS ROW [THREADS]

``--bound N`` raises the ledger's hard bound, so a drainer that falls behind
does not put the drop path (a trim under the ledger lock and an ERROR line per
spill) on the recording threads; the record path is then what is measured.
``--drain-capacity`` times one drainer alone over a prefilled ledger.
``--hold`` runs one row at one width for a native sampler (``sample <pid>``).
Output: ``logs/bench_meter_record_bisect[_L].txt``.
"""

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads import metering as meter_rows  # noqa: E402
from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_str,
)
from hyperdjango import metering  # noqa: E402
from hyperdjango.conf import METERING_BUCKETS  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.tenancy import TenantKind, TenantRef, set_tenant  # noqa: E402
from hyperdjango.validation.core.validator import refuse_number  # noqa: E402

THREADS = (1, 8, 24)
SECONDS = 0.6
REPEATS = 3

_ENGINE = meter_rows._ENGINE
_LIMIT = metering.METER_VALUE_LIMIT
_PLACES = metering.METER_VALUE_MAX_PLACES


async def _noop() -> None:
    return None


def _thread_front(index: int) -> metering._EngineFront:
    set_tenant(index + 1, kind=TenantKind.ORGANIZATION, slug=f"org-{index}")
    return drive_ready_coroutine(_ENGINE._front())


def make_drive_noop(_index: int) -> Callable[[int], None]:
    drive = drive_ready_coroutine
    noop = _noop

    def work(_i: int) -> None:
        drive(noop())

    return work


def make_front(index: int) -> Callable[[int], None]:
    _thread_front(index)
    drive = drive_ready_coroutine
    front = _ENGINE._front

    def work(_i: int) -> None:
        drive(front())

    return work


_MONOTONIC = immortal(time.monotonic)


def make_monotonic_attr(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        time.monotonic()

    return work


def make_monotonic_pinned(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _MONOTONIC()

    return work


def make_utc_now(_index: int) -> Callable[[int], None]:
    now = metering._utc_now

    def work(_i: int) -> None:
        now()

    return work


def make_bucket_starts(_index: int) -> Callable[[int], None]:
    at = metering._utc_now()
    start = metering._bucket_start

    def work(_i: int) -> None:
        [(bucket, start(at, bucket)) for bucket in METERING_BUCKETS]

    return work


def make_refuse_number(_index: int) -> Callable[[int], None]:
    refuse = refuse_number

    def work(_i: int) -> None:
        refuse(1, ge=0, abs_lt=_LIMIT, max_places=_PLACES)

    return work


def make_pending_tuple(index: int) -> Callable[[int], None]:
    at = metering._utc_now()
    starts = [(b, metering._bucket_start(at, b)) for b in METERING_BUCKETS]
    resolved = [(1, 1, True)]
    account = own_str(f"acct-{index}")
    meter_id = 1

    def work(_i: int) -> None:
        tuple(
            ((meter_id, dim_id, account, bucket, start), float(value))
            for dim_id, value, _counter in resolved
            for bucket, start in starts
        )

    return work


def make_pending_event(index: int) -> Callable[[int], None]:
    at = metering._utc_now()
    account = own_str(f"acct-{index}")
    meter = own_str("api_calls")
    dims = {own_str("requests"): 1}
    resolved = ((1, 1, True),)
    pending = (((1, 1, account, "hourly", at), 1.0),)
    event = metering._PendingEvent
    tenant = TenantRef(index + 1, kind=TenantKind.ORGANIZATION)

    def work(_i: int) -> None:
        event(1, account, tenant, resolved, meter, dims, at, pending)

    return work


def make_prepare_event(index: int) -> Callable[[int], None]:
    front = _thread_front(index)
    drive = drive_ready_coroutine
    prepare = _ENGINE._prepare_event
    meter = own_str("api_calls")
    account = own_str(f"acct-{index}")
    dims = {own_str("requests"): 1}

    def work(_i: int) -> None:
        drive(prepare(meter, account, dims, None, None, front))

    return work


def make_shard_append(index: int) -> Callable[[int], None]:
    front = _thread_front(index)
    event = drive_ready_coroutine(
        _ENGINE._prepare_event(
            own_str("api_calls"),
            own_str(f"acct-{index}"),
            {own_str("requests"): 1},
            None,
            None,
            front,
        )
    )
    append = front.shard.append

    def work(_i: int) -> None:
        append(event, None)

    return work


#: (row, make_work, runs beside the drainer)
ROWS: tuple[tuple[str, Callable[[int], Callable[[int], None]], bool], ...] = (
    ("drive_noop", make_drive_noop, False),
    ("front", make_front, False),
    ("monotonic_attr", make_monotonic_attr, False),
    ("monotonic_pinned", make_monotonic_pinned, False),
    ("utc_now", make_utc_now, False),
    ("bucket_starts", make_bucket_starts, False),
    ("refuse_number", make_refuse_number, False),
    ("pending_tuple", make_pending_tuple, False),
    ("pending_event", make_pending_event, False),
    ("prepare_event", make_prepare_event, False),
    ("shard_append", make_shard_append, True),
    ("record_buffered", meter_rows.make_meter_record_buffered, True),
)


_DRAIN_EVENTS = 50_000


def drain_capacity() -> float:
    """Events per second ONE drainer takes and settles, alone.

    One thread records ``_DRAIN_EVENTS`` events into the engine's ledger with
    no drainer running, then the flusher's ledger half drains them on this
    thread, timed. What it bounds: with one drainer, no number of recording
    threads can sustain more than this, whatever the record path costs.
    """
    front = _thread_front(0)
    prepare = _ENGINE._prepare_event
    meter = own_str("api_calls")
    account = own_str("acct-0")
    dims = {own_str("requests"): 1}
    append = front.shard.append
    for _ in range(_DRAIN_EVENTS):
        append(
            drive_ready_coroutine(prepare(meter, account, dims, None, None, front)),
            None,
        )
    ledger = _ENGINE._ledger
    take = ledger.take
    settle = ledger.settle
    started = time.perf_counter()
    drained = 0
    while batch := take(metering._FLUSH_BATCH_EVENTS):
        drained += len(batch)
        settle(batch, committed=True)
    elapsed = time.perf_counter() - started
    return drained / elapsed


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--drain-capacity":
        rate = drain_capacity()
        line = f"drain_capacity     one drainer, {_DRAIN_EVENTS} events: {rate:,.0f}/s"
        print(line)
        Path("logs/bench_meter_record_bisect_drain.txt").write_text(line + "\n")
        return 0
    label = ""
    if len(args) >= 2 and args[0] == "--label":
        label = args[1]
        args = args[2:]
    if args and args[0] == "--bound":
        # A deeper hard bound, so a drainer that falls behind for a moment
        # does not put the drop path (a trim under the ledger lock, and an
        # ERROR line) on the recording threads.
        _ENGINE._ledger.max_rows = int(args[1])
        args = args[2:]
    if args and args[0] == "--hold":
        # One row at 24 threads for a long point, for a native sampler
        # (``sample <pid>``) to attach to; the pid is printed first.
        seconds = float(args[1])
        name = args[2]
        width = int(args[3]) if len(args) > 3 else 24
        make = next(m for n, m, _d in ROWS if n == name)
        drained = next(d for n, _m, d in ROWS if n == name)
        print(f"pid {os.getpid()}", flush=True)
        if drained:
            meter_rows._start_drainer()
        try:
            result = measure_scaling(make, (width,), seconds, name, 1)
        finally:
            if drained:
                meter_rows._stop_drainer()
        print(f"{name} {width}: {result.points[0].ops_per_sec:,.0f}/s", flush=True)
        return 0
    only = set(args)
    lines: list[str] = []
    control = measure_control(THREADS, SECONDS)
    lines.append(
        "control: " + "  ".join(f"{n}:{control.speedup_at(n):.2f}x" for n in THREADS)
    )
    print(lines[-1], flush=True)
    for name, make, drained in ROWS:
        if only and name not in only:
            continue
        if drained:
            meter_rows._start_drainer()
        try:
            result = measure_scaling(make, THREADS, SECONDS, name, REPEATS)
        finally:
            if drained:
                meter_rows._stop_drainer()
        cells = []
        for n in THREADS:
            frac = result.speedup_at(n) / control.speedup_at(n)
            ops = next(p.ops_per_sec for p in result.points if p.threads == n)
            cells.append(f"{n}:{ops:>12,.0f} {frac:>5.0%}")
        lines.append(f"{name:<18} " + "  ".join(cells))
        print(lines[-1], flush=True)
    suffix = f"_{label}" if label else ""
    out = Path(f"logs/bench_meter_record_bisect{suffix}.txt")
    out.write_text("\n".join(lines) + "\n")
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
