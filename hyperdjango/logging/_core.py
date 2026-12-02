"""
Core shared state for the logging system.

Single Core instance shared across all Logger instances.
Manages: handlers, levels, activation list, global extra, global patcher,
background writer thread, min_level cache.
"""

from __future__ import annotations

import atexit
import bisect
import contextvars
import os
import queue
import sys
import threading
import time
import weakref
from collections import deque, namedtuple
from collections.abc import Callable
from dataclasses import dataclass
from operator import itemgetter
from typing import TYPE_CHECKING

from hyperdjango.immortal_compat import immortal, immortalize_values
from hyperdjango.logging._native_compat import (
    allocate_thread_slot,
    pin_class,
    utc_now,
)
from hyperdjango.logging._native_compat import (
    thread_slot_get as _thread_slot_get,
)
from hyperdjango.logging._native_compat import (
    thread_slot_set as _thread_slot_set,
)
from hyperdjango.logging._record import RecordLevel
from hyperdjango.logging._threadlog import QueuedRecord, ThreadLog
from hyperdjango.threadstart import platform_thread
from hyperdjango.types import LogExtra

if TYPE_CHECKING:
    from hyperdjango.logging._handler import Handler
    from hyperdjango.logging._record import LogRecord

# ---------------------------------------------------------------------------
# Level definition
# ---------------------------------------------------------------------------

Level = namedtuple("Level", ["name", "no", "color", "icon"])

BUILTIN_LEVELS: frozendict[str, Level] = immortal(
    frozendict(
        {
            "TRACE": Level("TRACE", 5, "\033[37m", "🔍"),
            "DEBUG": Level("DEBUG", 10, "\033[36m", "🐛"),
            "INFO": Level("INFO", 20, "\033[32m", "ℹ️"),
            "SUCCESS": Level("SUCCESS", 25, "\033[1;32m", "✅"),
            "WARNING": Level("WARNING", 30, "\033[33m", "⚠️"),
            "ERROR": Level("ERROR", 40, "\033[31m", "❌"),
            "CRITICAL": Level("CRITICAL", 50, "\033[1;31m", "💀"),
        }
    )
)

RESET = "\033[0m"


class _VersionedCache(dict):
    """``enabled_cache`` that stamps every entry with a monotonic version.

    ``is_module_enabled`` stores ``name -> (version, result)`` and trusts a
    cached entry only when its stamped version equals the current version.
    ``enable``/``disable`` invalidate by calling ``clear()`` (which bumps the
    version). This closes the free-threading race where a descheduled reader
    wrote its stale decision AFTER an invalidation ``clear()`` and pinned it:
    now such a write lands stamped with an already-superseded version, so the
    next reader sees ``stored_version != current_version``, ignores it, and
    recomputes — the cache always converges to the correct decision.
    """

    # Subclasses the builtin ``dict`` (a C type) to override ``clear()`` and
    # stamp a version on entries.
    # slots-required: a @dataclass cannot model a ``dict`` subclass.
    __slots__ = ("version",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.version = 0

    def clear(self):
        # Bump BEFORE emptying: any decision computed under the old version is
        # now stale by construction. Emptying is just memory hygiene — the
        # version check alone already invalidates every outstanding entry.
        self.version += 1
        super().clear()


# Program start time for elapsed calculation. PINNED: `Logger._log` subtracts
# it from every record's timestamp, so every thread that logs reads it per
# record, and an ordinary datetime here is a reference count they all share.
START_TIME = immortal(utc_now())

#: How many records the writer hands a destination per write. What a drain
#: finds is written in batches of this size — rendered, joined per
#: destination, written and flushed once — so a burst of N records costs about
#: N / WRITER_BATCH write(2) calls per destination instead of N. The bound
#: keeps one batch's joined text small.
WRITER_BATCH = 256

#: How long the writer waits between drains while records are arriving. A
#: producer never wakes a writer that is busy — that would put every logging
#: thread back on one shared object per record — so while traffic flows, the
#: writer comes back on its own this often and takes everything the threads
#: appended meanwhile. It bounds how long a record waits in its thread's
#: buffer under load.
DRAIN_INTERVAL_SECONDS = 0.005

#: How long an idle writer sleeps before looking again with nobody waking it.
#: An idle writer is woken by the first record a producer appends (it reads
#: ``writer_idle`` and sets the wake event); this timeout is only the backstop
#: for a wake-up lost between the writer declaring itself idle and a producer
#: reading that it is.
IDLE_WAIT_SECONDS = 0.1

#: How long ``stop_writer`` waits for the writer to finish its final drain.
STOP_JOIN_SECONDS = 5.0

#: How many records one thread's buffer for one core holds before that thread
#: stops waiting for the writer and drains itself (``Core.drain_behind``).
#:
#: The back-pressure policy, decided by what it must never do. It never drops
#: a record — an ERROR or any other — so dropping is out. It never waits on
#: the writer THREAD, which may not be scheduled (twenty-four logging threads
#: on ten cores) or may be parked in a slow sink; it waits only on the drain
#: lock, which whoever holds it releases when its writes return. And a thread
#: that holds that lock (a sink that logs, on the writer or on a draining
#: thread) is never asked to take it again: its record is appended past the
#: bound and taken by the next drain. So a thread that is a buffer ahead of
#: the writer writes — every thread's records, through the one serialized
#: drain, in the one merged order — instead of letting the backlog grow; and
#: the backlog, and the memory and collector work it costs, stays at most this
#: many records per logging thread. A sink that never returns stalls every
#: thread that reaches the bound: that is the price of never losing a line.
THREAD_BUFFER_BOUND = 1024

#: A drain that finds fewer records than this ends saturation (see
#: ``Core._drain``): at the writer's drain interval that is a load of a few
#: thousand records a second, which the writer renders on its own with room to
#: spare. Saturation begins at WRITER_BATCH found; the band between the two is
#: the hysteresis.
SATURATION_EXIT = 16

#: The monotonic clock every queued record is stamped with, and the writer's
#: drain cut is read from. PINNED: every thread that logs through the writer
#: calls it once per record, and an ordinary builtin-function object here is a
#: reference count all of them share.
_monotonic_ns = immortal(time.monotonic_ns)

#: The slot each thread keeps its :class:`ThreadLog` in — its Thread object
#: and its record buffers.
THREAD_LOG_SLOT = allocate_thread_slot("logging.thread_log")

# PINNED with its MRO and descriptors: every record reads a ThreadLog's fields.
pin_class(ThreadLog)


#: The sort key of a queued record: the monotonic time it was appended. A C
#: getter rather than a Python function: every drain sorts and bisects every
#: record it took by it.
_queued_monotonic: Callable[[QueuedRecord], int] = immortal(itemgetter(0))


def thread_log() -> ThreadLog:
    """The calling thread's :class:`ThreadLog`, built the first time it asks.

    Found in the thread's own native slot, so the lookup touches nothing
    another thread reads. The Thread object is found once per thread here,
    through ``threading.current_thread()`` — a lookup in the one table of
    every live thread — and never again.
    """
    log = _thread_slot_get(THREAD_LOG_SLOT)
    if log is None:
        log = ThreadLog(threading.current_thread())
        _thread_slot_set(THREAD_LOG_SLOT, log)
    return log


# Context variable for request-scoped/task-scoped extra data
# PINNED through the bootstrap-safe facade: `Logger._log` loads this
# module-level name on every record, and a name whose value is an ordinary
# object costs a reference count every serving thread contends for — with
# AccessLogMiddleware installed that is one such load per request. The facade
# rather than `hyperdjango.immortal` directly because this package is on the
# bootstrap import spine and must import before the extension exists, where
# the pin is an identity function and the variable is simply not pinned.
log_context: contextvars.ContextVar[LogExtra | None] = immortal(
    contextvars.ContextVar(
        "hyper_log_context",
        default=None,
    )
)

# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------


def _flush_groups(
    groups: dict[int, tuple[Handler, list[tuple[str, LogRecord]]]],
) -> None:
    """Hand each handler its group of rendered lines, then empty ``groups``.

    One handler failing does not stop the others: its error goes to stderr,
    the way a failing emit always has, and the next destination is written.
    """
    for handler, lines in groups.values():
        try:
            handler.write_prepared(lines)
        # blind-except: a single handler's failure on the background writer thread must not drop the other destinations' records; error is reported to stderr
        except Exception as e:
            sys.stderr.write(f"[hyper-logger] Handler error: {e}\n")
    groups.clear()


def _write_in_order(items: list[QueuedRecord]) -> None:
    """Give each destination its lines from ``items``, in ``items`` order.

    A record appended unrendered is rendered here (:meth:`Handler.prepare`);
    one the logging thread rendered is taken as it is. Then the lines are
    grouped by handler, each group in the order given, and each group goes to
    its handler in one :meth:`Handler.write_prepared` — one write and one
    flush per destination for the whole group.
    """
    groups: dict[int, tuple[Handler, list[tuple[str, LogRecord]]]] = {}
    # The last handler's list, kept aside: consecutive records almost always
    # go to the same handler, and this skips the table lookup for them.
    last_handler: Handler | None = None
    last_lines: list[tuple[str, LogRecord]] = []
    for item in items:
        record = item[1]
        if len(item) == 3:
            # Appended unrendered, while this writer was keeping up: it
            # renders the line for each handler now, in order.
            for handler in item[2]:
                try:
                    line = handler.prepare(record)
                # blind-except: a handler's filter or format callable must not stop the other destinations' records on the writer thread; the error is reported to stderr, as the in-place emit reports it
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Emit error: {e}\n")
                    continue
                if line is None:
                    continue
                group = groups.get(handler.id)
                if group is None:
                    group = (handler, [])
                    groups[handler.id] = group
                group[1].append((line, record))
                last_handler = handler
                last_lines = group[1]
            continue
        if len(item) == 4:
            handler = item[2]
            if handler is last_handler:
                last_lines.append((item[3], record))
                continue
            at_pairs = (2,)
        else:
            at_pairs = range(2, len(item), 2)
        for at in at_pairs:
            handler = item[at]
            group = groups.get(handler.id)
            if group is None:
                group = (handler, [])
                groups[handler.id] = group
            group[1].append((item[at + 1], record))
            last_handler = handler
            last_lines = group[1]
    _flush_groups(groups)


#: Every Core in the process, weakly held, so a forked child can put each one
#: right (:func:`_after_fork_in_child`). Not only the module singleton: a
#: logger built over its own core — the access middleware's, an
#: application's — has a writer, a lock and handler locks of its own, and a
#: child forked while any of them was held would block on it forever. Added
#: to once per core at construction, read once per fork.
_LIVE_CORES: weakref.WeakSet[Core] = weakref.WeakSet()


class Core:
    """Shared state across all Logger instances.

    Thread-safe: lock protects handler/level/activation mutations.

    The background writer. A record bound for the writer is appended to a
    buffer its own thread owns (:class:`ThreadLog`, reached through the
    thread's native slot), stamped with the monotonic time of the append; no
    producer touches an object another producer touches. The writer drains
    every buffer, merges what it took by that stamp (the stable sort keeps
    each thread's own order), and writes it in batches (:meth:`_drain`).
    """

    def __init__(self):
        self.levels: dict[str, Level] = dict(BUILTIN_LEVELS)
        # Fast lookup: level_name_or_no -> (name, no, icon, RecordLevel)
        self.levels_lookup: dict[str | int, tuple[str, int, str, RecordLevel]] = {}
        self.handlers: dict[int, Handler] = {}  # handler_id -> Handler
        #: The handlers a record is dispatched to, as one immutable snapshot
        #: republished by :meth:`publish_handlers` whenever ``handlers``
        #: changes. `_log` reads this per record instead of copying
        #: ``handlers.values()``: copying a shared dict takes that dict's lock,
        #: which made every record a serialized section across the threads
        #: that log. Pinned when published, so reading it costs nothing shared.
        #: The handlers whose records go to the writer (``enqueue=True``).
        self.dispatch: tuple[Handler, ...] = ()
        #: The handlers written on the logging thread (``enqueue=False``).
        self.direct: tuple[Handler, ...] = ()
        self.extra: LogExtra = {}  # Global extra fields
        self.patcher: Callable[[LogRecord], None] | None = None  # Global record patcher
        self.min_level: int = 0
        # Module activation: list of (dotted_module_name + ".", enabled_bool)
        # Sorted longest-first so most specific match wins
        self.activation_list: list[tuple[str, bool]] = []
        self.enabled_cache: _VersionedCache = _VersionedCache()
        # Thread safety. Re-initialised in place in a forked child
        # (:meth:`after_fork_in_child`), never replaced: ``pin()`` pins this
        # object, and a lock another parent thread held at the fork is held in
        # the child forever.
        self.lock = threading.Lock()
        self._reset_writer_state()
        self.writer_thread: threading.Thread | None = None
        #: True while a writer thread is draining the buffers. `_log` reads
        #: this one flag per record to choose between appending to its
        #: thread's buffer and emitting in place. It is cleared by the writer
        #: itself as it exits, whatever made it exit, and in a forked child,
        #: which inherits the flag but not the thread — so it never claims a
        #: writer that is not there.
        self.writer_started = False

        self._rebuild_levels_lookup()
        _LIVE_CORES.add(self)

    def _reset_writer_state(self) -> None:
        """Build the writer's hand-off state fresh: at construction, and in a
        forked child, where every piece of it is the parent's."""
        #: Every thread's buffer for this core, in the order the threads first
        #: logged. A thread registers its buffer once, under ``lock``; the
        #: writer iterates this list and takes from the left of each buffer.
        #: No record path reads it.
        self.buffers: list[deque[QueuedRecord]] = []
        #: Guards appends to ``buffers``. Rebuilt in a forked child with the
        #: rest, where a lock another parent thread held can never be freed.
        self.buffers_lock = threading.Lock()
        #: Records the writer took but held back because they were appended
        #: after its drain cut (see :meth:`_drain`). Touched only under
        #: ``drain_lock``.
        self.held: list[QueuedRecord] = []
        #: Serializes drains: the writer's, and a producer's or ``complete()``
        #: caller's when the writer is gone. Output order is decided inside it.
        self.drain_lock = threading.Lock()
        #: Set to wake the writer: by a producer that found it idle, by
        #: ``complete()``, and by ``stop_writer``.
        self.wake = threading.Event()
        #: True while the writer is asleep with nothing to do. A producer reads
        #: it after each append and wakes the writer only when it is set, so a
        #: busy writer is never signalled per record.
        self.writer_idle = False
        #: True from a drain that found a full batch or more until one that
        #: found almost nothing (``_drain``): records arriving at least as fast
        #: as one thread takes them. Written only under ``drain_lock``; read
        #: per record by the logging threads, which render their own lines
        #: while it is set and leave rendering to the writer while it is not.
        self.writer_saturated = False
        #: Set by ``stop_writer``; the writer's next drain is its last.
        self.stopping = False
        #: ``complete()`` waiters, each signalled after the drain that follows
        #: its arrival has been written.
        self.completions: queue.SimpleQueue[threading.Event] = queue.SimpleQueue()

    def _rebuild_levels_lookup(self):
        """Rebuild the fast level lookup cache.

        The entries are pinned: `_log` fetches one per record, and a fetched
        tuple that is an ordinary object is a reference count every logging
        thread shares. They change only when a level is added, which is a
        configuration act, so what is pinned is bounded by the levels a
        process defines.
        """
        self.levels_lookup.clear()
        for name, lvl in self.levels.items():
            # The fourth member is the RecordLevel every record at this level
            # carries: one frozen object per level instead of one per record.
            entry = (name, lvl.no, lvl.icon, RecordLevel(name, lvl.no, lvl.icon))
            self.levels_lookup[name] = entry
            self.levels_lookup[name.upper()] = entry
            self.levels_lookup[lvl.no] = entry
        immortalize_values(self.levels_lookup)

    def pin(self) -> Core:
        """Pin this core and the tables every record reads off it.

        For a core that lives as long as the process — the module singleton,
        or the core of a logger a long-lived middleware holds. Each table is
        the same object for the core's life (emptied and refilled in place,
        never rebound), which is what makes it pinnable; what the tables HOLD
        later stays ordinary unless the code that stores it pins it.
        """
        immortal(self)
        for table in (
            self.levels,
            self.levels_lookup,
            self.handlers,
            self.extra,
            self.activation_list,
            self.enabled_cache,
            self.lock,
        ):
            immortal(table)
        immortalize_values(self.levels)
        return self

    def publish_handlers(self):
        """Republish what ``handlers`` holds: the dispatch snapshots (queued
        and direct) and the minimum level. Every mutation of ``handlers`` calls this, under
        ``lock``.

        The snapshot is pinned: it is read per record by every thread that
        logs. A replaced snapshot stays pinned, which bounds what is kept to
        one small tuple per ``add``/``remove`` — a configuration act, never a
        per-request one.
        """
        handlers = tuple(self.handlers.values())
        self.dispatch = immortal(tuple(h for h in handlers if h.enqueue))
        self.direct = immortal(tuple(h for h in handlers if not h.enqueue))
        if self.handlers:
            self.min_level = min(h.level_no for h in self.handlers.values())
        else:
            self.min_level = 100  # Effectively disabled

    def is_module_enabled(self, name: str | None) -> bool:
        """Check if logging is enabled for a module name.

        Uses activation_list with dotted-name prefix matching.
        Results are cached as ``name -> (version, result)`` and validated
        against the cache version on read, so a stale decision computed across
        a concurrent enable()/disable() can never be pinned (see
        _VersionedCache).
        """
        cache = self.enabled_cache
        # Read the version BEFORE computing so the entry we store is stamped
        # with the activation state we actually observed.
        version = cache.version
        entry = cache.get(name)
        if entry is not None and entry[0] == version:
            return entry[1]

        if name is None:
            status = True
        else:
            status = True
            dotted = name + "."
            # enable()/disable() replace the list's contents in place, never
            # the list; a decision computed while they do is stamped with the
            # version read above, which their cache clear retires.
            for module_prefix, enabled in self.activation_list:
                if dotted.startswith(module_prefix):
                    status = enabled
                    break

        # Stamp with the version observed above. If an invalidation raced us,
        # cache.version has already advanced and this entry is ignored on the
        # next read instead of masking the new decision.
        #
        # The entry is pinned: every record fetches it, from every thread that
        # logs from this module, and a fetched ordinary tuple is a reference
        # count all of them share. One entry is stored per module name per
        # activation version, and the version moves only on enable()/disable(),
        # so what is pinned is bounded by configuration, not by traffic.
        cache[name] = immortal((version, status))
        return status

    def ensure_writer(self):
        """Start the background writer thread if not already running."""
        if self.writer_started and self.writer_thread and self.writer_thread.is_alive():
            return
        with self.lock:
            if (
                self.writer_started
                and self.writer_thread
                and self.writer_thread.is_alive()
            ):
                return
            self.stopping = False
            self.writer_idle = False
            # An EMPTY context: sinks run on this thread for every thread's
            # records, and a writer started by a sink added during a request
            # would run each of them inside that request's tenant and trace.
            self.writer_thread = platform_thread(self._writer_loop, name="hyper-logger")
            # Raised BEFORE the thread runs: a writer that exits at once clears
            # it on its way out, and that clear must not be overwritten here.
            self.writer_started = True
            self.writer_thread.start()
            atexit.register(self.stop_writer)

    def register_buffer(self, log: ThreadLog) -> deque[QueuedRecord]:
        """Give the calling thread its record buffer for this core.

        Called once per (thread, core), by the thread itself, the first time
        it logs through the writer. The buffer is created on that thread, so
        its reference count is biased to the one thread that appends to it.
        """
        buffer: deque[QueuedRecord] = deque()
        with self.buffers_lock:
            self.buffers.append(buffer)
        log.buffers[self] = buffer
        return buffer

    def wake_writer(self) -> None:
        """Wake an idle writer. Called by a producer only when it read
        ``writer_idle``, so a busy writer is never signalled per record."""
        self.writer_idle = False
        self.wake.set()

    def stop_writer(self, timeout: float = STOP_JOIN_SECONDS):
        """Stop the background writer thread after its final drain.

        Waits up to ``timeout`` for the writer to finish. A writer still
        inside a sink when that runs out stays the writer: its final drain
        and its exit still happen, and until they do records keep going to
        the buffers it will write.
        """
        writer = self.writer_thread
        if self.writer_started and writer is not None and writer.is_alive():
            self.stopping = True
            self.wake.set()
            writer.join(timeout=timeout)
            # ``writer_started`` is NOT cleared here: the writer clears it
            # itself as it exits (``_writer_loop``'s ``finally``). A join that
            # timed out left a writer still inside a sink, and a flag cleared
            # under it would send every producer to write in place — beside a
            # writer still writing older records, so a thread's later record
            # could land ahead of its earlier one — and would let
            # ``ensure_writer`` start a second writer over the same buffers.

    def _writer_loop(self):
        """Background thread: drain every thread's buffer, merged, and write.

        Each pass takes the ``complete()`` waiters that have arrived, drains
        (:meth:`_drain`), signals those waiters, and sleeps. While records are
        arriving it sleeps :data:`DRAIN_INTERVAL_SECONDS` and comes back on its
        own; when a pass finds nothing it declares itself idle, so the next
        record a producer appends wakes it at once. A stop request makes the
        next drain the final one, which writes everything still buffered.

        Whatever ends the loop — a stop or an error nothing below caught — the
        thread clears ``writer_started`` and then drains what is left, in that
        order. A producer that appended after that final drain sees the flag
        already clear and drains itself (:meth:`drain_stranded`), so a record
        appended while the writer was exiting is written rather than stranded.
        """
        wake = self.wake
        try:
            while True:
                try:
                    stop = self.stopping
                    waiters = self._take_completions()
                    wrote = self._drain(final=stop)
                    for done in waiters:
                        done.set()
                    if stop:
                        break
                    if wrote >= WRITER_BATCH:
                        # Behind: a full batch or more arrived during one
                        # interval, so drain again at once rather than let the
                        # backlog — and the memory it holds — grow while this
                        # thread sleeps.
                        pass
                    elif wrote or self.held:
                        wake.wait(DRAIN_INTERVAL_SECONDS)
                    else:
                        # Idle. Declare it, then look once more: a producer
                        # that appended before reading the flag may have read
                        # it still clear, and its record must not wait for the
                        # backstop timeout.
                        self.writer_idle = True
                        if not any(self.buffers):
                            wake.wait(IDLE_WAIT_SECONDS)
                        self.writer_idle = False
                    # Cleared BEFORE the next drain: a wake set after this line
                    # makes the next sleep return at once, and anything
                    # appended before it is taken by the drain that follows.
                    wake.clear()
                # blind-except: top-level guard for the background writer thread — any unexpected error must not kill the thread, or all buffered logging silently stops
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Writer loop error: {e}\n")
        finally:
            self.writer_started = False
            self.drain_stranded()

    def _take_completions(self) -> list[threading.Event]:
        """Every ``complete()`` waiter that has arrived so far.

        Taken BEFORE the drain reads its cut: everything a waiter's thread
        logged before calling ``complete()`` was appended, and stamped, before
        the waiter was queued, so it falls at or before that cut and is written
        by the drain that follows.
        """
        waiters: list[threading.Event] = []
        pending = self.completions
        while True:
            try:
                waiters.append(pending.get_nowait())
            except queue.Empty:
                return waiters

    def _drain(self, final: bool) -> int:
        """Take what every thread has buffered and write it in merged order.

        The cut is read first, then every buffer is emptied from the left. The
        records taken, with any held from the last drain, are sorted by the
        monotonic time they were appended — a stable sort, so records of one
        thread with equal stamps keep that thread's append order, which is the
        per-thread sequence. Those stamped at or before the cut are written;
        those after it are held for the next drain.

        Why the cut. A record is appended to its thread's buffer before its
        ``_log`` returns, so before that thread can signal any other; a record
        that happens-before another was therefore appended, and stamped, before
        the other was stamped. If the later record is at or before the cut,
        the earlier one was appended before the cut was read — before this
        drain looked at any buffer — so it is in this drain (or an earlier
        one) and sorts ahead. Without the cut, a drain could reach a buffer
        just before a record landed in it and a later buffer just after a
        record it caused, and write the effect a drain ahead of its cause.
        Records from threads that never synchronized carry no order to keep.

        ``final`` writes everything taken, held or not: nothing will follow.
        Returns how many records were written.
        """
        tl = thread_log()
        with self.drain_lock:
            tl.draining = True
            try:
                cut = _monotonic_ns()
                taken = self.held
                self.held = []
                # How many already-ordered runs were taken: what was held, and
                # each buffer that had anything. One run — one thread logging,
                # the common case off peak — is already in stamp order.
                runs = 1 if taken else 0
                for buffer in self.buffers:
                    count = len(buffer)
                    if count:
                        runs += 1
                        take = buffer.popleft
                        for _ in range(count):
                            taken.append(take())
                # Saturation, judged by every drain — the writer's or a
                # logging thread's — under this lock, so one thread writes the
                # flag at a time. A drain that finds a full batch or more says
                # records arrive at least as fast as one thread takes them:
                # from then on the logging threads render their own lines
                # (``Logger._log``). Only a drain that finds almost nothing —
                # the load has dropped — hands rendering back to the writer.
                # The gap between the two stops the flag flipping with every
                # drain, which would make the writer render a whole
                # interval's backlog serially each time it flipped off.
                found = len(taken)
                if found >= WRITER_BATCH:
                    self.writer_saturated = True
                elif found < SATURATION_EXIT:
                    self.writer_saturated = False
                if not taken:
                    return 0
                if runs > 1:
                    taken.sort(key=_queued_monotonic)
                if final:
                    ready = taken
                else:
                    split = bisect.bisect_right(taken, cut, key=_queued_monotonic)
                    ready = taken[:split]
                    self.held = taken[split:]
                for start in range(0, len(ready), WRITER_BATCH):
                    _write_in_order(ready[start : start + WRITER_BATCH])
                return len(ready)
            finally:
                tl.draining = False

    def drain_behind(self) -> None:
        """Drain on the calling thread because it got a whole buffer ahead.

        Called by a producer whose buffer reached :data:`THREAD_BUFFER_BOUND`
        (never by a thread already inside a drain). It is the writer's own
        drain — same lock, same cut, same merged order — so it writes the
        calling thread's records and everyone else's stamped before its cut,
        and holds the rest. If the writer is mid-drain the call waits for it,
        which is the back-pressure: the thread is held to the rate the lines
        are written at.
        """
        self._drain(final=False)

    def drain_stranded(self):
        """Write, on the calling thread, everything buffered with no writer.

        Called by the writer as it exits, and by a producer or a ``complete()``
        caller that found the writer gone. Drains are serialized and each takes
        whole records off the buffers, so every record is written once; any
        ``complete()`` waiter queued by then is released after the write.
        """
        waiters = self._take_completions()
        self._drain(final=True)
        for done in waiters:
            done.set()

    def after_fork_in_child(self):
        """Forget the parent's writer and free every lock the parent's threads held.

        The child inherits the flag, not the thread, and it inherits each lock
        in whatever state some other parent thread left it — a thread inside
        ``add()`` held ``lock``, one inside a handler's write held that
        handler's lock — and no thread exists in the child to release it. So
        ``lock`` and every handler's locks are re-initialised in place (the
        objects are pinned; replacing them would put ordinary objects on the
        paths that read them), and every piece of hand-off state is rebuilt.
        What the buffers hold is the parent's to write — a writer started in
        the child would write it a second time. The forking thread's own
        buffer for this core is dropped from its slot, so its next record
        registers a fresh one with the fresh list.
        """
        self.lock._at_fork_reinit()
        for handler in self.handlers.values():
            handler.after_fork_in_child()
        self.writer_started = False
        self.writer_thread = None
        self._reset_writer_state()
        log = _thread_slot_get(THREAD_LOG_SLOT)
        if log is not None:
            log.buffers.pop(self, None)

    # --- Metrics ---

    @property
    def stats(self) -> dict[str, int | bool]:
        """Return logging system metrics."""
        return {
            "handlers": len(self.handlers),
            "levels": len(self.levels),
            "min_level": self.min_level,
            "writer_alive": self.writer_thread.is_alive()
            if self.writer_thread
            else False,
            "queue_depth": sum(len(buffer) for buffer in self.buffers) + len(self.held),
            "activation_rules": len(self.activation_list),
        }


# ---------------------------------------------------------------------------
# Global singleton
# ---------------------------------------------------------------------------

#: The one Core for the process, PINNED along with the tables every record
#: reads off it. ``Logger._log`` reaches this object on every call and then
#: reads ``min_level``, ``handlers``, ``levels_lookup`` and ``extra`` off it,
#: and a handler reads ``levels`` when it colorizes; on the free-threaded build
#: each of those reads is a reference count every serving thread shares. The
#: object is built once at import and never replaced, and each table is the
#: same object for the life of the process — they are emptied and refilled in
#: place, never rebound — which is what makes them pinnable. What they HOLD
#: stays ordinary: a level or a handler added later costs what an ordinary
#: object costs, and a Handler pins itself for that reason.
_core = Core().pin()
immortalize_values(BUILTIN_LEVELS)


def _after_fork_in_child() -> None:
    """Put every core right in a forked child (:meth:`Core.after_fork_in_child`).

    A forked child has the parent's memory and none of its other threads: a
    writer flag says a writer is running and there is none, and a lock one of
    those threads held stays held. Without this, every record the child logged
    would be queued for a thread that does not exist, and the child's first
    ``add()``, or first write through a handler lock held at the fork, would
    never return.
    """
    for core in list(_LIVE_CORES):
        core.after_fork_in_child()
    # The forking thread is the child's only thread, and may carry a new ident
    # there; the record parts it built in the parent are rebuilt on its next
    # record (its process part would be anyway: the pid changed).
    log = _thread_slot_get(THREAD_LOG_SLOT)
    if log is not None:
        log.record_thread = None
        log.record_process = None


os.register_at_fork(after_in_child=_after_fork_in_child)


def get_core() -> Core:
    return _core


# ---------------------------------------------------------------------------
# Request-log presence
# ---------------------------------------------------------------------------
#
# Whether this process installed a request logger is a fact only this package
# holds, and it is one the observability layer has to be able to ask: a
# deployment with no access log keeps no per-request record at all, so after an
# incident there is nothing tying a user, a path and a status together.
#
# This package cannot import telemetry to publish it. `hyperdjango.telemetry`
# imports this package during its own bootstrap — the telemetry setup module
# logs through the platform logger — so the dependency runs one way, and an
# import from here would close the cycle and break both packages at import
# time. Instead this package owns the fact and hands it to whoever asks. An
# observer is called immediately with the current state and again whenever it
# changes, so the order in which the middleware is constructed and telemetry is
# configured cannot decide whether the signal is seen.


@dataclass(slots=True)
class RequestLogPresence:
    """Whether a request logger is installed in this process."""

    installed: bool = False


_request_log_presence = RequestLogPresence()
_request_log_observers: list[Callable[[bool], None]] = []
_request_log_lock = threading.Lock()
# In place in a forked child: a parent thread registering an observer held it.
os.register_at_fork(after_in_child=_request_log_lock._at_fork_reinit)


def request_log_installed() -> bool:
    """True once a request logger has been constructed in this process."""
    return _request_log_presence.installed


def mark_request_log_installed() -> None:
    """Record that a request logger exists, and tell every observer."""
    with _request_log_lock:
        _request_log_presence.installed = True
        observers = list(_request_log_observers)
    for observer in observers:
        observer(True)


def register_request_log_observer(observer: Callable[[bool], None]) -> None:
    """Subscribe to request-logger presence, starting with its current state.

    The observer is invoked once on registration with whatever is true now, so
    a subscriber that arrives after the middleware was built still learns of
    it. Registration is idempotent on identity: the same callable registered
    twice is held once.
    """
    with _request_log_lock:
        if observer not in _request_log_observers:
            _request_log_observers.append(observer)
        current = _request_log_presence.installed
    observer(current)
