"""The context a platform thread starts in, the context its work runs in, and
the database connections it may keep.

On the free-threaded build ``sys.flags.thread_inherit_context`` is 1: a
``threading.Thread`` started without ``context=`` begins in a COPY of the
context of whoever called ``start()``. The platform starts most of its threads
lazily, on first use, and first use is usually a request. That request's
ContextVars — its tenant, its span, its log context, its locale — would become
the thread's baseline for the life of the process, so everything the thread
later runs outside a ``Context.run`` of its own runs "as" that first request.
The copy also shares every ordinary object in the request's map with the new
thread, so each ContextVar set/reset on it touches reference counts another
thread owns (``docs/performance-ramp.md`` rule 15).

Two contracts follow, and every thread the platform creates holds one of them
(``tests/test_threads_start_in_empty_context.py`` enforces it):

A thread the platform constructs is built by :func:`platform_thread`, which
starts it in ``contextvars.Context()`` — an empty context, which is what a
native serving thread has. Nothing else in ``hyperdjango/`` or ``services/``
constructs a ``threading.Thread``.

An executor cannot be given a context: ``ThreadPoolExecutor`` builds its worker
threads inside ``submit`` with no ``context=``, so each one inherits the
context of the submit that happened to spawn it, and every work item then runs
directly in that thread's context — a ContextVar one item sets is still set
for the next. :class:`ContextIsolatingExecutor` fixes both halves: ``submit``
runs inside an empty context, so a thread it spawns starts empty, and each
work item runs in a copy of its SUBMITTER's context, discarded afterwards. That
per-item contract is the one ``asyncio.to_thread`` already keeps; it is what
"run this call somewhere else" means — the work runs as the code that asked
for it and leaves nothing behind for the next caller. It applies to
``loop.run_in_executor(executor, ...)`` unchanged, since that calls ``submit``.

Both kinds of thread are also PER-OP database threads: before either runs
anything it tells the driver so (``_db_mark_per_op_thread``), and from then on
it takes a pool connection for each operation and gives it back, session reset,
when the operation ends. A native request worker instead pins one connection
for its life (the zero-mutex thread-owned fast path), and the pool equation
(``capacity.resolve_pool_size``) counts exactly one connection per resolved
request worker, plus headroom and the DB offload executor's slots. A platform
thread is not counted there and must not pin: its number is not something the
equation can know (a service adds background jobs, an executor grows threads on
demand), it is idle most of its life, and it runs unrelated work items one
after another — task after task, tick after tick — so a pinned connection
would carry one item's session state into the next without the reset the pool
applies on release. A marketplace process running two durable queues, a
scheduler, a book job and their loops' executors beside 24 request workers
pinned 40 connections of a 40-connection pool and the next thread to ask was
refused as undersized; per-op, those threads share the headroom by turns and
the request workers' pins are the only ones the pool ever holds for life.

The event loops the platform keeps for the life of a thread, and on which
application code runs — a native worker's request loop, a shared WebSocket
loop, a task worker's loop — get one as their DEFAULT executor
(:func:`isolate_default_executor`), so an application's
``run_in_executor(None, fn)`` runs ``fn`` as its caller rather than as whichever
earlier caller spawned the stdlib pool's thread.

``asyncio.run_coroutine_threadsafe`` and ``loop.call_soon_threadsafe`` schedule
work in a copy of the CALLER's context, not the loop thread's; that is the
per-item contract too, and it is why the loop thread's own baseline matters
only for what the loop runs outside a handle — its exception handler, for one.
"""

from __future__ import annotations

import contextvars
import threading
from asyncio import AbstractEventLoop, Event, get_running_loop
from asyncio import Future as AsyncFuture
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from queue import SimpleQueue

# The bootstrap boundary. This module is on the import spine of the tools that
# must run before the extension exists — the logger's writer thread is a
# platform thread and ``hyper-build`` logs, the test runner maps work over a
# ContextIsolatingExecutor — so its one native symbol is imported guarded.
# Without the extension there is no database driver and so no connection a
# thread could pin: marking nothing is the same contract, not a substitute for
# it. A process that uses the database imports ``hyperdjango.database``, which
# names this symbol in a hard import, so an extension that lacks it fails there.
try:
    from hyperdjango._hyperdjango_native import _db_mark_per_op_thread
except ImportError:

    def _db_mark_per_op_thread() -> None:
        """No extension, no pool: there is no connection to pin."""


__all__ = [
    "BlockingOffloader",
    "ContextIsolatingExecutor",
    "isolate_default_executor",
    "platform_thread",
    "set_on_loop",
]


def platform_thread(
    target: Callable[[], None], *, name: str, daemon: bool = True
) -> threading.Thread:
    """A thread the platform starts: empty context, per-op database use.

    The one construction of ``threading.Thread`` in ``hyperdjango/`` and
    ``services/``. The thread starts in an empty context (see the module
    docstring) and marks itself per-op before ``target`` runs, so any database
    call it makes takes a pool connection for that call and gives it back —
    it never pins one for its life. A target that needs arguments is a
    closure that binds them when the thread is built (platform code never
    constructs a ``functools.partial`` — docs/performance-ramp.md rule 18).
    The thread is returned unstarted.
    """

    def run() -> None:
        _db_mark_per_op_thread()
        target()

    return threading.Thread(
        target=run, name=name, daemon=daemon, context=contextvars.Context()
    )


def _per_op_initializer(
    initializer: Callable[[], None] | None,
) -> Callable[[], None]:
    """An executor thread's initializer: mark the thread per-op, then run the
    caller's own initializer, if any."""

    def init() -> None:
        _db_mark_per_op_thread()
        if initializer is not None:
            initializer()

    return init


class ContextIsolatingExecutor(ThreadPoolExecutor):
    """A ``ThreadPoolExecutor`` whose threads start empty and whose work items
    each run in a copy of the submitter's context.

    A subclass rather than a wrapper so that every route into the pool —
    ``submit``, ``map``, ``loop.run_in_executor`` and ``asyncio.to_thread`` on a
    loop that uses it as its default — goes through the one override.

    Every worker thread is a per-op database thread (see the module
    docstring): the initializer marks it before it runs its first item.
    """

    def __init__(
        self,
        max_workers: int | None = None,
        thread_name_prefix: str = "",
        initializer: Callable[[], None] | None = None,
    ) -> None:
        ThreadPoolExecutor.__init__(
            self,
            max_workers=max_workers,
            thread_name_prefix=thread_name_prefix,
            initializer=_per_op_initializer(initializer),
        )

    def submit[**P, T](
        self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> Future[T]:
        # The submitter's context, copied now: the item runs in it on the
        # worker, and its writes die with the copy.
        caller = contextvars.copy_context()
        # The submit itself runs in an EMPTY context, because it is where the
        # pool spawns a worker when none is idle, and a worker copies the
        # context that is current at its start.
        return contextvars.Context().run(
            ThreadPoolExecutor.submit, self, caller.run, fn, *args, **kwargs
        )


def isolate_default_executor(loop: AbstractEventLoop, thread_name_prefix: str) -> None:
    """Give ``loop`` a :class:`ContextIsolatingExecutor` as its default executor.

    For a loop the platform keeps for the life of a thread and runs
    application code on. The stdlib builds the default executor lazily with
    the same default size, so this changes only the contexts its threads and
    items run in; constructing the pool spawns no thread.
    """
    loop.set_default_executor(
        ContextIsolatingExecutor(thread_name_prefix=thread_name_prefix)
    )


def set_on_loop(loop: AbstractEventLoop, event: Event) -> bool:
    """Set ``event`` -- an ``asyncio.Event`` of ``loop`` -- from ANY thread.

    An ``asyncio.Event`` is only safe to touch from its own loop: setting it
    from another thread wakes no waiter reliably. This schedules the set on
    the loop (``call_soon_threadsafe``), the one crossing for a wakeup, so a
    service never hand-builds one (``tests/test_no_hand_built_channel_bridges``).
    For a stream of messages use ``channels.ChannelBridge``; this is for a
    flag-and-wake, such as a stop asked for from a signal handler.

    Returns False when the loop has closed: its waiters are gone, and there
    is nobody to wake.
    """
    if loop.is_closed():
        return False
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        # closed between the check and the call
        return False
    return True


@dataclass(frozen=True, slots=True)
class _OffloadedCall:
    """One blocking call handed to a :class:`BlockingOffloader`.

    Not generic: a class with ``typing.Generic`` in its MRO must be pinned
    (docs/performance-ramp.md), and pinning would put the native extension on
    this module's import spine. The queue carries calls of every result
    type; :meth:`BlockingOffloader.run` holds the typed future its caller
    awaits.
    """

    context: contextvars.Context
    call: Callable[[], object]
    future: AsyncFuture[object]
    loop: AbstractEventLoop


def _settle[T](future: AsyncFuture[T], result: T) -> None:
    if not future.done():  # the awaiting task may have been cancelled
        future.set_result(result)


def _settle_error(future: AsyncFuture[object], error: BaseException) -> None:
    if not future.done():
        future.set_exception(error)


@dataclass(slots=True, eq=False)
class BlockingOffloader:
    """Blocking calls run for an event loop on a few threads of its own.

    What ``loop.run_in_executor(executor, call)`` does, without the
    ``concurrent.futures`` machinery in between. That path takes, per call,
    the executor's lock and the MODULE-GLOBAL ``_global_shutdown_lock`` every
    executor in the process shares (``ThreadPoolExecutor.submit``), and a
    ``concurrent.futures.Future`` whose condition the worker thread
    (``set_running_or_notify_cancel``) and the loop (``add_done_callback``,
    from ``wrap_future``) take at the same instant. On a fleet of 24 loops
    those two were the largest busy frames of the process. Here a call is
    one ``SimpleQueue.put`` and the result one ``call_soon_threadsafe`` onto
    the loop's own asyncio future.

    The platform's thread contract holds: threads are :func:`platform_thread`
    (an empty context, per-op database use), started on demand up to
    ``threads`` and kept for the life of the offloader, and each call runs in
    a copy of its SUBMITTER's context, discarded afterwards -- the contract
    :class:`ContextIsolatingExecutor` keeps. One offloader may serve calls
    from any number of loops; each result goes back to the loop that asked.
    """

    threads: int
    name: str
    _queue: SimpleQueue[_OffloadedCall | None] = field(default_factory=SimpleQueue)
    _started: int = 0
    _grow_lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if self.threads < 1:
            raise ValueError(
                f"an offloader needs at least one thread, got {self.threads}"
            )

    async def run[T](self, call: Callable[[], T]) -> T:
        """``call()`` on one of this offloader's threads; its result here."""
        loop = get_running_loop()
        future: AsyncFuture[T] = loop.create_future()
        self._queue.put(_OffloadedCall(contextvars.copy_context(), call, future, loop))
        # Start a thread when none exists yet, or when the call is still
        # queued right after the put (every thread started so far is busy).
        # Racy by design and harmless: the worst case starts one thread
        # sooner than needed, never more than ``threads``.
        if self._started == 0 or (
            self._started < self.threads and self._queue.qsize() > 0
        ):
            self._grow()
        return await future

    def _grow(self) -> None:
        with self._grow_lock:
            if self._started >= self.threads:
                return
            self._started += 1
            index = self._started
        platform_thread(self._serve, name=f"{self.name}-{index}").start()

    def _serve(self) -> None:
        get = self._queue.get
        while (item := get()) is not None:
            # A RuntimeError from call_soon_threadsafe is a loop that closed
            # while the call ran: nobody is awaiting the answer.
            try:
                result = item.context.run(item.call)
            except BaseException as error:  # blind-except: not swallowed -- set on the awaiting task's future, which raises it there
                with suppress(RuntimeError):
                    item.loop.call_soon_threadsafe(_settle_error, item.future, error)
                continue
            with suppress(RuntimeError):
                item.loop.call_soon_threadsafe(_settle, item.future, result)

    def close(self) -> None:
        """End every thread once the calls queued before this have run."""
        with self._grow_lock:
            started = self._started
        for _ in range(started):
            self._queue.put(None)
