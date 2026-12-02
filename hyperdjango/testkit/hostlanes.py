"""Host-wide lanes: the files every runner on this host may run at once.

Each runner used to size its lanes for itself — so many unit files, so many
database files, so many end-to-end files — and to hold a file back while the
one-minute load average was over a limit, for at most sixty seconds, after
which it started the file anyway. None of that knew about any OTHER runner.
With a targeted run in the main checkout and two agents' targeted runs and
builds in their worktrees, three runners each filled their own lanes, the load
average reached 55–68 on ten cores, and four DDL-heavy files were killed at
their ``hyper setup`` ceilings — all four passed alone in fifteen seconds. The
load average lags by tens of seconds and is the same number for everybody, so
it cannot divide the host among runners; each runner waited out its sixty
seconds and started its file into the overload the others had made.

The lanes are therefore the host's, not the run's. A lane is a file in
:data:`LANES_DIR` (beside the host lock), one per slot and class
(``unit-0.lane`` … ``e2e-5.lane``), and a file runs only while its runner holds
an exclusive ``flock`` on one of them. The lock belongs to an open file
description, so it dies with whatever holds it: a runner that is killed, or a
test process it handed the descriptor to, releases its lanes the moment the
kernel closes its descriptors — nothing is written that could go stale and
nothing has to be reaped. A file waits for a lane for as long as it takes; the
lanes are held by running files, and running files end.

Every runner computes the same widths from the same host (usable cores and the
memory budget; :func:`host_lane_widths`), so the pool is one pool whoever
opened it. A runner that sets a class's width itself uses lanes ``0..N-1`` of
it; two runners with different widths share the lower ones.

A lane file's content names its holder — runner pid, checkout, test file,
the test process pid — so a runner that waits can say for how long, and on
whom, and so the memory admission can add up what every runner's files hold
right now (:func:`read_holders`). The content is only ever read together with
a probe of the lock; a name in a lane nobody holds is ignored.

A runner started by a file that holds a lane (a detector driving a nested run)
finds :data:`HELD_ENV` in its environment and runs inside that lane: its pools
are local only, because its parent's lane already counts the whole tree.
``HYPER_TEST_NO_HOST_LOCK=1`` makes every pool local, as it does the host lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import pathlib
import random
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from hyperdjango.conf import env_flag
from hyperdjango.testkit.hostlock import DISABLE_ENV, LOCK_PATH
from hyperdjango.testkit.memory import RunBudget, lanes_for

#: Where the lane files live: beside the host lock, in the same home.
LANES_DIR = LOCK_PATH.parent / ".hyper-test.lanes"

#: Override for the lane directory — a detector's private pool.
LANES_DIR_ENV = "HYPER_TEST_LANES_DIR"

#: Set by a runner in each file's environment: the lane the file runs in. A
#: runner that finds it runs its own files inside that lane.
HELD_ENV = "HYPER_TEST_HOST_LANE"

#: Environment override: the share of the host's database and end-to-end
#: lanes a GENTLE run (``hyper-test --affected`` or ``--gentle``) lets its own
#: files hold at once. Those are the classes that open PostgreSQL backends and
#: start native servers — what drove an iteration run's load to 40-50.
GENTLE_LANE_FRACTION_ENV = "HYPER_TEST_GENTLE_LANE_FRACTION"

#: Half: a gentle run's database and end-to-end files run at most half as
#: wide as a full run's. The host's widths are untouched (every runner on the
#: host must compute the same ones); this caps only this run's share.
DEFAULT_GENTLE_LANE_FRACTION = 0.5

#: The classes a gentle run narrows.
GENTLE_CLASSES = ("db", "e2e")

#: Gap between two attempts at a lane while every one of them is held.
LANE_POLL_S = 0.2

#: How often a waiting runner reads who holds the lanes it is waiting for.
ATTRIBUTE_EVERY_S = 1.0

#: The lane classes, in the order an exclusive file takes them.
CLASSES = ("exclusive", "shared", "low", "e2e", "db", "unit")


@dataclass(frozen=True, slots=True)
class LaneWidths:
    """How many files of each class the host runs at once."""

    unit: int
    db: int
    e2e: int
    shared: int = 1
    low: int = 2
    exclusive: int = 1


#: The CI lane widths at CI_PRESET_CORES cores, where they were measured
#: (GitHub's 4-core Linux runners: the PostgreSQL accept queue and the
#: per-connection fork rate keep up at these, not at a workstation's).
CI_PRESET_WIDTHS = (6, 3, 2)
CI_PRESET_CORES = 4


def ci_lane_widths(cores: int, *, low: int) -> LaneWidths:
    """The CI widths for a runner of ``cores``: the preset at
    CI_PRESET_CORES, proportionally fewer (at least one) below it, never more.

    A fixed preset oversubscribed the 3-core macOS runner once the run no
    longer throttled on the load average: an e2e file booting four
    marketplace servers spent 27 s loading the app and its fourth server
    missed the 60 s startup budget."""
    share = min(1.0, max(cores, 1) / CI_PRESET_CORES)
    unit, db, e2e = (max(1, int(width * share)) for width in CI_PRESET_WIDTHS)
    return LaneWidths(unit=unit, db=db, e2e=e2e, low=low)


def host_lane_widths(
    budget: RunBudget, cores: int, *, ci: bool, low: int
) -> LaneWidths:
    """The host's widths: the memory answer per class, capped by the CPU one.

    Each class may hold a share of the budget when every one of its lanes is
    full, at what a file of that class is expected to cost. The CPU caps are
    the measured ones: on a ten-core host 10 database and 6 end-to-end files
    lost nothing where 20 and 13 overran the postmaster. Every input is the
    host's (its cores, its memory, the per-kind defaults), so every runner on
    the host arrives at the same widths.
    """
    if ci:
        return ci_lane_widths(cores, low=low)
    return LaneWidths(
        unit=lanes_for(50, budget.limit_mb, budget.median_for_kind("unit"), 0.25),
        db=lanes_for(
            max(4, min(cores, 32)),
            budget.limit_mb,
            budget.median_for_kind("db_isolated"),
            0.35,
        ),
        e2e=lanes_for(
            max(2, min(int(cores * 0.6), 20)),
            budget.limit_mb,
            budget.median_for_kind("e2e"),
            0.40,
        ),
        low=low,
    )


def gentle_lane_fraction() -> float:
    """The configured gentle share, in (0, 1]; its default when unset,
    unparseable or out of range."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(GENTLE_LANE_FRACTION_ENV, "").strip()
    if not raw:
        return DEFAULT_GENTLE_LANE_FRACTION
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_GENTLE_LANE_FRACTION
    if not 0.0 < value <= 1.0:
        return DEFAULT_GENTLE_LANE_FRACTION
    return value


def gentle_cap(width: int, fraction: float) -> int:
    """How many of a class's ``width`` lanes a gentle run's files may hold."""
    return max(1, int(width * fraction))


def lanes_root() -> pathlib.Path | None:
    """The shared lane directory, or None when this runner's pools are local.

    Local when the runner is inside a lane already (nested) or opted out.
    """
    # env-boundary: suite-local runner knobs, not framework settings.
    if os.environ.get(HELD_ENV) or env_flag(DISABLE_ENV):
        return None
    # env-boundary: a detector points its runners at a private lane pool.
    raw = os.environ.get(LANES_DIR_ENV, "").strip()
    root = pathlib.Path(raw) if raw else LANES_DIR
    root.mkdir(parents=True, exist_ok=True)
    return root


def lane_path(root: pathlib.Path, name: str, index: int) -> pathlib.Path:
    return root / f"{name}-{index}.lane"


@dataclass(frozen=True, slots=True)
class RunnerIdentity:
    """Who holds a lane: the runner, and the checkout it runs."""

    pid: int
    checkout: str

    def label(self) -> str:
        return f"{self.checkout} (pid {self.pid})"


@dataclass(frozen=True, slots=True)
class LaneHolder:
    """What a held lane's file says about its holder."""

    lane: str
    runner_pid: int
    checkout: str
    file: str
    child_pid: int

    def label(self) -> str:
        if self.runner_pid <= 0:
            return "an unnamed holder"
        return f"{self.checkout} (pid {self.runner_pid})"


def _holder_record(
    identity: RunnerIdentity, lane: str, file: str, child_pid: int
) -> bytes:
    return json.dumps(
        {
            "lane": lane,
            "runner": identity.pid,
            "checkout": identity.checkout,
            "file": file,
            "child": child_pid,
            "since": time.time(),
        }
    ).encode()


def _write_record(fd: int, record: bytes) -> None:
    """Overwrite the lane file's name in place, then trim what is left over.

    Write first, trim second: a reader never finds the file empty while it is
    held — at worst it finds the new record followed by the tail of the old,
    and reads the first JSON value only.
    """
    os.pwrite(fd, record, 0)
    os.ftruncate(fd, len(record))


_DECODER = json.JSONDecoder()


def _parse_holder(lane: str, raw: bytes) -> LaneHolder:
    """A holder from a lane file's bytes; an unnamed one when unreadable.

    The holder writes its name just after taking the lock, so a reader can
    land between the two and see nothing — that lane is held all the same.
    """
    try:
        doc, _ = _DECODER.raw_decode(raw.decode("utf-8"))
        return LaneHolder(
            lane=lane,
            runner_pid=int(doc["runner"]),
            checkout=str(doc["checkout"]),
            file=str(doc["file"]),
            child_pid=int(doc["child"]),
        )
    except ValueError, KeyError, TypeError:
        return LaneHolder(lane=lane, runner_pid=0, checkout="", file="", child_pid=0)


def _try_lock(path: pathlib.Path) -> int:
    """An exclusive lock on ``path`` without waiting: its fd, or -1."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return -1
    return fd


def probe_holder(
    root: pathlib.Path, name: str, index: int, *, skip_pid: int = 0
) -> LaneHolder | None:
    """Who holds lane ``name/index`` right now, or None when it is free.

    The lock answers whether it is held; the content, only who. A shared probe
    lock that succeeds is dropped at once — the lane was free. A lane whose
    content names ``skip_pid`` (the caller itself, which knows its own lanes)
    is answered None without probing: the probe's instant of shared lock would
    otherwise make the caller's own next attempt at that lane fail and wait a
    poll interval for nothing.
    """
    path = lane_path(root, name, index)
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        lane = f"{name}/{index}"
        if skip_pid:
            named = _parse_holder(lane, os.pread(fd, 4096, 0))
            if named.runner_pid == skip_pid:
                return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _parse_holder(lane, os.pread(fd, 4096, 0))
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def read_holders(
    root: pathlib.Path, widths: Iterable[tuple[str, int]], *, skip_pid: int = 0
) -> list[LaneHolder]:
    """Every held lane among ``widths`` (``(class, width)`` pairs).

    With ``skip_pid``, the lanes that pid last held are left out unprobed.
    """
    held: list[LaneHolder] = []
    for name, width in widths:
        for index in range(width):
            holder = probe_holder(root, name, index, skip_pid=skip_pid)
            if holder is not None:
                held.append(holder)
    return held


@dataclass(slots=True)
class LaneHold:
    """The lanes one file runs in, and the descriptors that hold them."""

    label: str
    fds: list[int] = field(default_factory=list)
    identity: RunnerIdentity | None = None
    file: str = ""
    waited_s: float = 0.0
    waited_on: dict[str, float] = field(default_factory=dict)

    def note_child(self, pid: int) -> None:
        """Name the test process in every lane this hold covers."""
        if self.identity is None:
            return
        record = _holder_record(self.identity, self.label, self.file, pid)
        for fd in self.fds:
            _write_record(fd, record)

    def release(self) -> None:
        """Close the descriptors.

        Closing, not unlocking: an unlock would free the lane for every
        descriptor sharing the lock, including the copy a still-running test
        process was handed. Closing drops only this one, so the lane is free
        when the last process holding it is gone.
        """
        fds, self.fds = self.fds, []
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)


@dataclass(slots=True)
class LaneStats:
    """What waiting for lanes cost this run, and whom it waited on."""

    files_waited: int = 0
    waited_s: float = 0.0
    waited_on_others: dict[str, float] = field(default_factory=dict)
    files_on_others: dict[str, int] = field(default_factory=dict)

    def record(self, hold: LaneHold) -> None:
        if hold.waited_s <= 0.0:
            return
        self.files_waited += 1
        self.waited_s += hold.waited_s
        for label, seconds in hold.waited_on.items():
            self.waited_on_others[label] = (
                self.waited_on_others.get(label, 0.0) + seconds
            )
            self.files_on_others[label] = self.files_on_others.get(label, 0) + 1


@dataclass(slots=True)
class _WaitClock:
    """Attributes a wait's seconds to the other runners holding the lanes."""

    identity: RunnerIdentity
    read: Callable[[], list[LaneHolder]]
    clock: Callable[[], float]
    started: float = 0.0
    last: float = 0.0
    foreign: frozenset[str] = frozenset()
    waited_on: dict[str, float] = field(default_factory=dict)
    every_s: float = ATTRIBUTE_EVERY_S

    def begin(self) -> None:
        self.started = self.last = self.clock()
        self._look()

    def _look(self) -> None:
        self.foreign = frozenset(
            h.label()
            for h in self.read()
            if h.runner_pid > 0 and h.runner_pid != self.identity.pid
        )

    def _charge(self, now: float) -> None:
        for label in self.foreign:
            self.waited_on[label] = self.waited_on.get(label, 0.0) + (now - self.last)
        self.last = now

    def tick(self) -> None:
        now = self.clock()
        if now - self.last >= self.every_s:
            self._charge(now)
            self._look()

    def end(self) -> float:
        now = self.clock()
        self._charge(now)
        return now - self.started


@dataclass(slots=True)
class LanePool:
    """One class of lanes, as one runner uses it.

    ``width`` is the class's host width (lanes ``0..width-1``); ``local_cap``
    how many of this run's files may hold one at once (1 under ``--serial``).
    ``root`` of None makes the pool local: the cap still applies, no lane file
    is touched.
    """

    name: str
    width: int
    identity: RunnerIdentity
    root: pathlib.Path | None
    stats: LaneStats
    local_cap: int = 0
    poll_s: float = LANE_POLL_S
    clock: Callable[[], float] = time.monotonic
    _local: asyncio.Semaphore = field(init=False)
    _head: asyncio.Lock = field(init=False)

    def __post_init__(self) -> None:
        self._local = asyncio.Semaphore(self.local_cap or self.width)
        self._head = asyncio.Lock()

    def try_index(self, index: int, file: str) -> int:
        """Lock lane ``index`` if it is free: its fd, or -1."""
        if self.root is None:
            return -1
        fd = _try_lock(lane_path(self.root, self.name, index))
        if fd >= 0:
            record = _holder_record(
                self.identity, f"{self.name}/{index}", file, child_pid=0
            )
            _write_record(fd, record)
        return fd

    def try_any(self, file: str) -> LaneHold | None:
        """Any free lane of this class, without waiting."""
        start = random.randrange(self.width)
        for step in range(self.width):
            index = (start + step) % self.width
            fd = self.try_index(index, file)
            if fd >= 0:
                return LaneHold(
                    label=f"{self.name}/{index}",
                    fds=[fd],
                    identity=self.identity,
                    file=file,
                )
        return None

    def holders(self) -> list[LaneHolder]:
        if self.root is None:
            return []
        return read_holders(
            self.root, [(self.name, self.width)], skip_pid=self.identity.pid
        )

    async def acquire(self, file: str) -> LaneHold:
        """A lane for ``file``, waited for as long as it takes."""
        await self._local.acquire()
        try:
            if self.root is None:
                return LaneHold(label=f"{self.name}/local", file=file)
            hold = self.try_any(file)
            if hold is not None:
                return hold
            # One waiter per class polls the host; the rest queue behind it
            # in arrival order, so a crowded class costs one scan per poll.
            async with self._head:
                wait = _WaitClock(self.identity, self.holders, self.clock)
                wait.begin()
                while True:
                    hold = self.try_any(file)
                    if hold is not None:
                        break
                    await asyncio.sleep(self.poll_s * (0.5 + random.random()))
                    wait.tick()
                hold.waited_s = wait.end()
                hold.waited_on = dict(wait.waited_on)
                self.stats.record(hold)
                return hold
        except BaseException:
            self._local.release()
            raise

    def release(self, hold: LaneHold) -> None:
        # The lane first: the local waiter this wakes finds it free at once.
        hold.release()
        self._local.release()

    async def take_local(self) -> None:
        """Every one of this run's slots in the class."""
        got = 0
        try:
            for _ in range(self.local_cap or self.width):
                await self._local.acquire()
                got += 1
        except BaseException:
            for _ in range(got):
                self._local.release()
            raise

    def give_local(self) -> None:
        for _ in range(self.local_cap or self.width):
            self._local.release()


async def acquire_whole_host(
    pools: list[LanePool], file: str, poll_s: float = LANE_POLL_S
) -> LaneHold:
    """Every lane of every class, for a file that measures the machine.

    The first pool is the exclusive class, whose single lane admits one such
    file host-wide at a time; the others are then taken lane by lane as their
    holders finish. Holding them is what makes the machine quiet: no runner on
    the host starts a file until this one ends. Local pools contribute their
    local cap, taken whole.
    """
    fds: list[int] = []
    taken: list[LanePool] = []
    waited_on: dict[str, float] = {}
    started = time.monotonic()
    try:
        for pool in pools:
            await pool.take_local()
            taken.append(pool)
            if pool.root is None:
                continue
            wait = _WaitClock(pool.identity, pool.holders, time.monotonic)
            wait.begin()
            for index in range(pool.width):
                while True:
                    fd = pool.try_index(index, file)
                    if fd >= 0:
                        fds.append(fd)
                        break
                    await asyncio.sleep(poll_s)
                    wait.tick()
            wait.end()
            for label, seconds in wait.waited_on.items():
                waited_on[label] = waited_on.get(label, 0.0) + seconds
    except BaseException:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        for pool in taken:
            pool.give_local()
        raise
    identity = pools[0].identity if pools else None
    hold = LaneHold(
        label="host",
        fds=fds,
        identity=identity,
        file=file,
        waited_s=time.monotonic() - started,
        waited_on=waited_on,
    )
    if pools:
        pools[0].stats.record(hold)
    return hold


def release_whole_host(pools: list[LanePool], hold: LaneHold) -> None:
    hold.release()
    for pool in pools:
        pool.give_local()
