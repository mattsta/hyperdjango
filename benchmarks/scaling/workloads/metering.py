"""Metering — the write-behind record a metered request makes.

``MeterEngine.record_buffered`` is the per-request call of usage metering: a
metered route records its event and returns, and a background flusher writes
batches. Before anything is buffered the call resolves the meter and its
dimensions and refuses a deactivated meter or account, from the states the
engine caches (kept current across processes by the metering generation);
then it validates every value, stamps the event and appends it to the
engine's one ledger, which folds it into the pending-usage view a quota read
adds to the database's number.

``meter_record_buffered``  one event, one counter dimension, on a warm engine
                           — every state cached, the generation fresh — into
                           the one engine a process has.

Production's shape is kept: recording threads only record, and ONE
background drainer — the flusher's thread — takes and settles. The database
write is the flusher's and not what a request pays, so the drainer here does
the ledger half of a flush (``take`` in the flusher's batch size, ``settle``
committed) and skips the INSERT. It drains as fast as it keeps up rather than
once per ``METERING_FLUSH_INTERVAL_SECONDS``: at the rates a benchmark drives, one
second of events is millions of rows, far past ``METERING_BUFFER_MAX_EVENTS``
where production would stop waiting for the tick, so a continuous drain is
the production shape at this load. The drainer runs for the whole measurement
of the row, started in ``setup`` and stopped in ``teardown``.

An earlier shape drained from every recording thread (every 1024 of its own
calls), which put a ``take`` — the shared lock and every shard's drain — on
each recording thread and capped the row at 25 % of control at 24 threads for
a cost no request pays.

Backpressure is production's too. The drainer holds the engine's flush lock
for the whole measurement, as a flush that is always running does, and takes
with ``complete=False``, as the flusher's tick does. A recording thread whose
append finds the buffer past ``METERING_BUFFER_MAX_EVENTS`` therefore waits
for the running flush in ``_relieve_backpressure``'s short sleeps, on a loop
of its own — the record path's own answer to a drainer that is behind. An
earlier shape put backpressure out of reach, and a drainer that fell behind
sent every recording thread through the drop path instead (a trim under the
ledger lock and an ERROR line per spill), which is what the row measured.
The common record never suspends and is driven without a loop, as before.
"""

import asyncio
import contextvars
import threading
from asyncio import Future
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.ledger import BufferedLedger
from hyperdjango.metering import (
    _FLUSH_BATCH_EVENTS,
    MeterEngine,
    _MeterFlusher,
    _MeterRef,
    _PendingEvent,
    set_meter_engine,
)
from hyperdjango.tenancy import TenantKind, set_tenant

#: How long the drainer waits when it found the ledger empty.
_IDLE_TICK_SECONDS = 0.001

_METER_ID = 1
_DIMENSION_ID = 1
_THREADS_MAX = 64


@dataclass(slots=True, frozen=True)
class _NoDatabase:
    """What backpressure asks of the database: whether the caller is inside a
    transaction (an inline flush is never attempted there). Nothing else on a
    warm record, or on a wait for the running flush, reaches it."""

    def in_transaction(self) -> bool:
        return False


def _warm_engine() -> MeterEngine:
    """One engine with every state a record reads already cached.

    No database: nothing on a warm record reaches one. The generation recheck
    is pushed past the run, the meter, its dimension and every thread's
    account are cached as active, the buffer's limits are the defaults, and an
    unstarted flusher stands in for the running one.
    """
    engine = MeterEngine(_NoDatabase())
    engine._generation_recheck_at = float("inf")
    engine._meter_cache["api_calls"] = _MeterRef(_METER_ID, True)
    engine._dim_cache[(_METER_ID, "requests")] = _DIMENSION_ID
    engine._dim_counter[_DIMENSION_ID] = True
    for index in range(_THREADS_MAX):
        engine._account_active[f"acct-{index}"] = True
    engine._flusher = _MeterFlusher(engine, 3600.0)
    return engine


_ENGINE = _warm_engine()
# Installed, as a production engine is: every metered request reads the one
# engine the process installed (`get_meter_engine`, or the middleware's).
set_meter_engine(_ENGINE)


#: One event loop per thread index, kept across points: a recording thread
#: marks it as its running loop, so backpressure's sleep can suspend, and runs
#: it only for the rest of a record that did.
_LOOPS: dict[int, asyncio.AbstractEventLoop] = {}


async def _resume[T](
    coro: Coroutine[Future[None], None, T], waiting: Future[None]
) -> T:
    """The rest of ``coro``, which suspended on ``waiting``, under a loop.

    ``asyncio.wait`` waits on the future by its callbacks: awaiting it here
    directly would be a second iteration of a future ``coro`` is already
    blocked on, which asyncio refuses.
    """
    while True:
        await asyncio.wait((waiting,))
        try:
            waiting = coro.send(None)
        except StopIteration as finished:
            return finished.value


def _drive_or_wait(
    coro: Coroutine[Future[None], None, None], loop: asyncio.AbstractEventLoop
) -> None:
    """Drive a record: synchronously while it does not suspend (every record
    but a backpressured one), then on this thread's loop until it is done."""
    try:
        waiting = coro.send(None)
    except StopIteration:
        return
    asyncio._set_running_loop(None)
    try:
        loop.run_until_complete(_resume(coro, waiting))
    finally:
        asyncio._set_running_loop(loop)


def make_meter_record_buffered(index: int) -> Callable[[int], None]:
    """This thread's account, meter name and dimensions; the shared engine."""
    set_tenant(index + 1, kind=TenantKind.ORGANIZATION, slug=f"org-{index}")
    loop = _LOOPS.get(index)
    if loop is None:
        loop = _LOOPS[index] = asyncio.new_event_loop()
    asyncio._set_running_loop(loop)
    engine = _ENGINE
    record = engine.record_buffered
    meter = own_str("api_calls")
    account = own_str(f"acct-{index}")
    dimensions = {own_str("requests"): 1}
    drive = _drive_or_wait

    def work(_i: int) -> None:
        drive(record(meter, account, dimensions), loop)

    return work


@dataclass(slots=True)
class _Drainer:
    """The flusher's ledger half, on a thread of its own, holding the flush
    lock for as long as it runs — a flush that is always running."""

    engine: MeterEngine
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def run(self) -> None:
        ledger: BufferedLedger[_PendingEvent] = self.engine._ledger
        take = ledger.take
        settle = ledger.settle
        stop = self.stop
        with self.engine._flush_lock:
            while not stop.is_set():
                batch = take(_FLUSH_BATCH_EVENTS, complete=False)
                if batch:
                    settle(batch, committed=True)
                else:
                    stop.wait(_IDLE_TICK_SECONDS)
            # Final pass, as the flusher's: nothing is left buffered.
            while batch := take(_FLUSH_BATCH_EVENTS):
                settle(batch, committed=True)


_DRAINERS: list[_Drainer] = []


def _start_drainer() -> None:
    drainer = _Drainer(_ENGINE)
    drainer.thread = threading.Thread(
        target=drainer.run,
        name="scaling-meter-drain",
        daemon=True,
        context=contextvars.Context(),
    )
    _DRAINERS.append(drainer)
    drainer.thread.start()


def _stop_drainer() -> None:
    while _DRAINERS:
        drainer = _DRAINERS.pop()
        drainer.stop.set()
        drainer.thread.join()


@register
def _meter_record_buffered() -> ScalingWorkload:
    return ScalingWorkload(
        name="meter_record_buffered",
        area="metering",
        make_work=make_meter_record_buffered,
        description=(
            "MeterEngine.record_buffered: one counter event on a warm engine "
            "(active-state checks, value refusal, ledger append + pending fold), "
            "one background drainer taking and settling, backpressure waits"
        ),
        covers=("hyperdjango/metering.py", "hyperdjango/ledger.py"),
        setup=_start_drainer,
        teardown=_stop_drainer,
    )
