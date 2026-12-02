#!/usr/bin/env python3
"""The shared epoch authority answers a request without taking a lock.

Under a process-shared session store (``DatabaseSessionStore``) every
authenticated request asks ``SharedAuthEpochs.read`` for its user's epoch, and
the read took the authority's ``threading.Lock`` every time to check the
user's and the generation's read timestamps. One process-wide lock on the
request path: the scaling row for the stamp compare under a shared authority
read 13 % of the machine's control at 8 threads and 7 % at 24, where the same
compare under the process-local authority reads above 100 %.

The read now serves a WINDOW. The first request after the last window closed
reads the generations and opens the next one; each serving thread keeps its
own copy of the window's deadline in a native thread slot; the window's table
and every value in it are pinned. A request inside the window compares its
thread's own float, looks its user up in the pinned table, and returns.

These checks drive the authority with a hand-set clock and a store that counts
its reads, and prove:

- a read inside the window takes the lock zero times and reaches the store
  zero times;
- the window closes at ``local_ttl_seconds``: the next read reads the generations once
  and the user once, and adopts what moved;
- an epoch read that began before a window opened is returned to its caller but
  never served in the new window (the next read of that user reads again);
- changing ``local_ttl_seconds`` closes the window at once;
- a generations read that fails leaves the window closed, so the next request
  reads again rather than serving the closed window's generation on;
- a local bump is served by the window at once, forward only;
- the thread's deadline is its own object, and the table and its values are
  pinned — the three properties the lock-free read depends on.

# hyper-test: unit
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.permissions import GenerationChanges, SharedAuthEpochs
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _tls_get
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class HandClock:
    """A clock the test moves."""

    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass(slots=True)
class CountingLock:
    """The authority's lock, counting how many times it was taken."""

    inner: threading.Lock = field(default_factory=threading.Lock)
    taken: int = 0

    def __enter__(self) -> bool:
        self.inner.acquire()
        self.taken += 1
        return True

    def __exit__(self, *exc: object) -> None:
        self.inner.release()


@dataclass(slots=True)
class CountingStore:
    """A process-shared epoch store in memory, counting every read."""

    epochs: dict[int, int] = field(default_factory=dict)
    policy: int = 0
    user_reads: int = 0
    generation_reads: int = 0
    fail_generations: bool = False
    #: When set, a user read waits for it — so a read can be held in flight
    #: while the window moves under it — after setting ``entered``.
    hold: asyncio.Event | None = None
    entered: asyncio.Event | None = None
    is_process_shared: bool = True

    async def bump_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        for user_id in user_ids:
            self.epochs[user_id] = self.epochs.get(user_id, 0) + 1
        return {user_id: self.epochs[user_id] for user_id in user_ids}

    async def read_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        self.user_reads += 1
        snapshot = {user_id: self.epochs.get(user_id, 0) for user_id in user_ids}
        hold = self.hold
        if hold is not None:
            if self.entered is not None:
                self.entered.set()
            await hold.wait()
        return snapshot

    async def read_generation_changes(
        self, since: int, names: tuple[str, ...]
    ) -> GenerationChanges:
        self.generation_reads += 1
        if self.fail_generations:
            raise ConnectionError("the session store is unreachable")
        return GenerationChanges(policy=self.policy, org_seq=0, orgs={})


def _authority(ttl: float = 5.0) -> tuple[SharedAuthEpochs, CountingStore, HandClock]:
    store = CountingStore()
    clock = HandClock()
    return (
        SharedAuthEpochs(store=store, local_ttl_seconds=ttl, clock=clock),
        store,
        clock,
    )


async def check_in_window_reads_take_no_lock() -> None:
    print("\n── A read inside the window takes no lock and reads no store ──")
    authority, store, clock = _authority()
    store.epochs[7] = 3
    first = await authority.read(7)
    lock = CountingLock()
    authority._lock = lock
    reads_before = (store.user_reads, store.generation_reads)
    values = []
    for _ in range(50):
        clock.now += 0.01
        values.append(await authority.read(7))
    check("the first read returns the store's epoch", first == 3, str(first))
    check("every in-window read returns it", values == [3] * 50, str(set(values)))
    check(
        "the in-window reads took the lock zero times",
        lock.taken == 0,
        f"taken {lock.taken} times in 50 reads",
    )
    check(
        "and reached the store zero times",
        (store.user_reads, store.generation_reads) == reads_before,
        f"{reads_before} -> {(store.user_reads, store.generation_reads)}",
    )


async def check_window_closes_at_ttl() -> None:
    print("\n── The window closes at local_ttl_seconds ──")
    authority, store, clock = _authority(ttl=5.0)
    await authority.read(7)
    store.epochs[7] = 9
    store.policy = 4
    clock.now += 4.99
    inside = await authority.read(7)
    check("just inside the window the old epoch is served", inside == 0, str(inside))
    reads_before = (store.user_reads, store.generation_reads)
    clock.now += 0.01
    after = await authority.read(7)
    check("at the deadline the new epoch is read", after == 9, str(after))
    check(
        "and the moved policy generation adopted",
        authority.generation == 4,
        str(authority.generation),
    )
    check(
        "by one generations read and one user read",
        (store.user_reads - reads_before[0], store.generation_reads - reads_before[1])
        == (1, 1),
        f"{reads_before} -> {(store.user_reads, store.generation_reads)}",
    )


async def check_read_from_old_window_not_served() -> None:
    print("\n── A read begun before the window opened is not served in it ──")
    authority, store, clock = _authority(ttl=5.0)
    await authority.read(1)
    release = asyncio.Event()
    entered = asyncio.Event()
    store.hold = release
    store.entered = entered
    in_flight = asyncio.create_task(authority.read(7))
    await entered.wait()
    check("the read of user 7 is in flight", not in_flight.done())
    store.hold = None
    # The window closes and another request opens the next one while user 7's
    # read (which saw epoch 0) is still out.
    clock.now += 5.0
    await authority.read(1)
    store.epochs[7] = 6
    reads_before = store.user_reads
    release.set()
    returned = await in_flight
    check("the in-flight read returns what it read", returned == 0, str(returned))
    served = await authority.read(7)
    check(
        "the new window reads user 7 again instead of serving the old read",
        served == 6 and store.user_reads == reads_before + 1,
        f"served={served} reads {reads_before} -> {store.user_reads}",
    )


async def check_ttl_change_closes_window() -> None:
    print("\n── Changing local_ttl_seconds closes the window at once ──")
    authority, store, clock = _authority(ttl=3600.0)
    await authority.read(7)
    store.epochs[7] = 2
    check(
        "inside an hour's window the old epoch is served", await authority.read(7) == 0
    )
    authority.local_ttl_seconds = 0.0
    check(
        "after the window is shortened the next read sees the new one",
        await authority.read(7) == 2,
    )
    store.epochs[7] = 3
    check("and with a zero window every read reads", await authority.read(7) == 3)


async def check_failed_generation_read_keeps_window_closed() -> None:
    print("\n── A failed generations read leaves the window closed ──")
    authority, store, clock = _authority(ttl=5.0)
    await authority.read(7)
    clock.now += 5.0
    store.policy = 8
    store.fail_generations = True
    failed = False
    try:
        await authority.read(7)
    except ConnectionError:
        failed = True
    check("the read that could not reach the store fails", failed)
    store.fail_generations = False
    before = store.generation_reads
    await authority.read(7)
    check(
        "the next read reads the generations again and adopts them",
        store.generation_reads == before + 1 and authority.generation == 8,
        f"reads {before} -> {store.generation_reads}, generation {authority.generation}",
    )


async def check_local_bump_served_at_once() -> None:
    print("\n── A local bump is served by the window at once ──")
    authority, store, clock = _authority(ttl=3600.0)
    store.epochs[7] = 4
    await authority.read(7)
    raised = authority.bump_local(7)
    check("the local bump raises past the store's value", raised == 5, str(raised))
    check("the window serves it before the store has it", await authority.read(7) == 5)
    check("the pending bump was published by that read", store.epochs[7] == 5)


async def check_pinned_shape() -> None:
    print("\n── What the lock-free read depends on ──")
    authority, store, clock = _authority()
    store.epochs[7] = 100_000
    await authority.read(7)
    view = _tls_get(_permissions._EPOCH_WINDOW_SLOT)
    check("this thread holds a view of the authority", view.authority is authority)
    check(
        "the view's deadline is this thread's own float",
        view.deadline == authority._deadline
        and view.deadline is not authority._deadline,
    )
    check("the window's table is pinned", is_immortal(authority._current))
    check(
        "and so is the epoch value it holds",
        is_immortal(authority._current[7]),
    )
    await authority.read(7)
    clock.now += 10.0
    await authority.read(7)
    check(
        "a value read again in the next window is the object already pinned",
        authority._current[7] is authority._values[100_000],
    )


async def run_tests() -> None:
    await check_in_window_reads_take_no_lock()
    await check_window_closes_at_ttl()
    await check_read_from_old_window_not_served()
    await check_ttl_change_closes_window()
    await check_failed_generation_read_keeps_window_closed()
    await check_local_bump_served_at_once()
    await check_pinned_shape()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
