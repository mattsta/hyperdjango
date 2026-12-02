"""A second SESSION, for tests that need two transactions to contend.

On the platform ``Database`` a session is a FLOW: a transaction pins a
connection to the flow that opened it, and a statement on another flow (even
on the same ``Database``) runs on a different connection and really contends
with it. These helpers give a test that other flow on a thread of its own,
with its own event loop.

Its own thread, never a task on the test's loop: the driver's calls block the
thread that makes them, so a statement the test makes that waits on the held
transaction's locks would otherwise stop the very loop that has to commit it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.threadstart import ContextIsolatingExecutor


class _RolledBack(Exception):
    """Raised inside a held transaction's block to end it with ROLLBACK."""


@dataclass(slots=True)
class HeldTransaction[T]:
    """A transaction open on another flow. ``value`` is what the work that
    opened it returned. End it early with :meth:`commit` or :meth:`rollback`;
    otherwise leaving the ``held_transaction`` block ends it."""

    value: T
    _release: threading.Event
    _done: asyncio.Future[None]
    _roll_back: threading.Event

    async def commit(self) -> None:
        self._release.set()
        await self._done

    async def rollback(self) -> None:
        self._roll_back.set()
        self._release.set()
        await self._done


pin_class(HeldTransaction)


@contextlib.asynccontextmanager
async def held_transaction[T](
    database: Database, work: Callable[[], Awaitable[T]], *, commit: bool = True
) -> AsyncGenerator[HeldTransaction[T]]:
    """Run ``work`` inside a transaction on a flow of its own and hold that
    transaction open for the block.

    Leaving the block COMMITS it, unless ``commit=False`` or the block
    raised, which roll it back. A ``work`` that raises raises here, before the
    block runs.
    """
    loop = asyncio.get_running_loop()
    # A thread-safe future the flow's thread resolves; the loop awaits it
    # wrapped. The flow's own loop is not this one.
    opened: concurrent.futures.Future[T] = concurrent.futures.Future()
    release = threading.Event()
    roll_back = threading.Event()

    async def flow() -> None:
        try:
            async with database.transaction():
                value = await work()
                opened.set_result(value)
                release.wait()
                if roll_back.is_set():
                    raise _RolledBack
        except _RolledBack:
            pass

    def run() -> None:
        asyncio.run(flow())

    executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="held-txn")
    done = loop.run_in_executor(executor, run)
    try:
        await asyncio.wait(
            {asyncio.wrap_future(opened), done}, return_when=asyncio.FIRST_COMPLETED
        )
        if not opened.done():
            await done  # the work raised: say why
        held = HeldTransaction(opened.result(), release, done, roll_back)
        try:
            yield held
        except BaseException:
            roll_back.set()
            raise
        if not commit:
            roll_back.set()
    finally:
        release.set()
        try:
            await done
        finally:
            executor.shutdown()


def on_own_thread[T](
    executor: ContextIsolatingExecutor, work: Callable[[], Awaitable[T]]
) -> asyncio.Future[T]:
    """``work()`` on a thread of ``executor`` with its own loop: a statement
    that may block on a lock this loop's flows hold, without stopping it."""

    async def flow() -> T:
        return await work()

    def run() -> T:
        return asyncio.run(flow())

    return asyncio.get_running_loop().run_in_executor(executor, run)
