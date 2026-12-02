"""Moving the platform's wall clock in a test, instead of waiting on it.

The platform reads wall time through one authority, the native clock
(``_time_utc_datetime`` / ``_time_realtime_ns``, imported as ``utc_now`` across
the framework). That clock adds a process-wide offset to every reading, and
this module is the one way a test moves it.

The race it replaces: a test that opens a one-second trial and asserts "while
it holds" is racing its own round trips — under a loaded host the second has
run out before the assertion reads, and the test reports a defect that is only
a slow machine. With the clock moved, a period is opened for as long as it
really lasts (days) and its end is reached by advancing past it: the checks on
the near side run while it holds by construction, and the checks on the far
side run after it ends by construction, with no sleep and no wall-clock window.

What moves: every native wall-clock read in this process — the plan layer's
period checks, ``IntervalLedgerMixin.current``, metering's quota boundaries,
signing TTLs, log timestamps. What does not: PostgreSQL's ``now()`` (a write
that stamps the row with the server's clock stamps the real time), the stdlib's
``datetime.now()``, and every monotonic clock (a TTL cache expires on real
elapsed time). A test that advances the clock reads the far side through the
platform; it does not expect the database's clock to have moved. That is why
an instant the DATABASE judges against its own ``now()`` -- a job's
``run_at`` -- is computed by the database, and a moved clock leaves it alone: a
job enqueued in the block is claimable at once by a real-clock worker
(``docs/testing-guide.md``, "Moving the Wall Clock").

Usage::

    with shifted_wall_clock() as clock:
        trial = await start_trial(org_id, "pro", PLANS, length=timedelta(days=14), ...)
        ...  # the trial holds
        clock.advance_past(trial.valid_until)
        ...  # the trial has ended

Leaving the block restores the offset it found, so a file's other tests read
real time again.

A served app is another process with a clock of its own. A test that writes in
this process on the moved clock and then asks the server to write on the same
row (an issue opened past a deadline here, accepted over HTTP there) has two
clocks in force where one deployment has one; a ledger that refuses time going
backwards refuses the server's write. Such a test starts its server with
``AppRunner(..., follows_clock=True)`` and names it in the block::

    with shifted_wall_clock(runner) as clock:
        clock.advance_past(opened_at)
        admin.post(f"/api/issues/{uid}/accept", ...)  # the server's clock moved too

Every move of the block's clock is applied in each follower before the move
returns, and leaving the block puts the followers back with this process
(:func:`follow_clock_pipe` is the served side).

Imported as ``hyperdjango.testkit.clock``, not re-exported from the package:
``hyper-build`` imports the testkit (its host lock) before the native extension
it builds exists, so the package must not need the extension to import.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from hyperdjango._hyperdjango_native import (
    _time_realtime_offset,
    _time_set_realtime_offset,
)
from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.threadstart import platform_thread

#: The native ceiling on the offset, either way (``MAX_REALTIME_OFFSET_NS`` in
#: ``zig/src/time_ops.zig``): about a century.
MAX_OFFSET = timedelta(days=100 * 366)

_NS_PER_MICROSECOND = 1_000
_ONE_MICROSECOND = timedelta(microseconds=1)


def _nanoseconds(delta: timedelta) -> int:
    """``delta`` in nanoseconds, exactly (no float on the way)."""
    return (delta // _ONE_MICROSECOND) * _NS_PER_MICROSECOND


#: One offset on the follower pipe: a signed 64-bit big-endian count of
#: nanoseconds, the native offset's own width.
OFFSET_FRAME_BYTES = 8


def offset_frame(offset_ns: int) -> bytes:
    """``offset_ns`` as one frame of the follower pipe."""
    return offset_ns.to_bytes(OFFSET_FRAME_BYTES, "big", signed=True)


class ClockFollower(Protocol):
    """A process whose wall clock a :func:`shifted_wall_clock` block moves
    with this one's (``AppRunner(..., follows_clock=True)``)."""

    def follow_clock(self, offset_ns: int) -> None:
        """Set the follower's native offset to ``offset_ns``; return once
        every clock read it makes after this reads the moved clock."""
        ...


@dataclass(slots=True)
class ShiftedClock:
    """The wall clock a :func:`shifted_wall_clock` block has moved.

    ``offset`` is how far this block has moved it; the native offset is the
    one it found plus that. Each of ``followers`` is set to the same native
    offset on every move, before the move returns.
    """

    base_ns: int
    offset: timedelta = timedelta(0)
    followers: tuple[ClockFollower, ...] = ()

    def now(self) -> datetime:
        """The platform's current (shifted) wall-clock reading."""
        return utc_now()

    def _apply(self, offset_ns: int) -> None:
        """This process's offset, then every follower's, to ``offset_ns``."""
        _time_set_realtime_offset(offset_ns)
        for follower in self.followers:
            follower.follow_clock(offset_ns)

    def advance(self, delta: timedelta) -> None:
        """Move the clock forward by ``delta``; a negative ``delta`` is refused."""
        if delta < timedelta(0):
            raise ValueError(f"the clock only moves forward, got {delta!r}")
        self.offset += delta
        self._apply(self.base_ns + _nanoseconds(self.offset))

    def step_back(self, delta: timedelta) -> None:
        """Move the clock BACK by ``delta``, as the operating system steps a
        clock that ran fast (an NTP correction): what reads the clock after
        this reads an earlier instant than it read before. :meth:`advance`
        stays forward-only, so a test steps back only by saying so; a
        negative ``delta`` is refused."""
        if delta < timedelta(0):
            raise ValueError(f"step_back takes a positive delta, got {delta!r}")
        self.offset -= delta
        self._apply(self.base_ns + _nanoseconds(self.offset))

    def advance_past(self, moment: datetime) -> None:
        """Move the clock so it reads strictly after ``moment``.

        A clock already past ``moment`` does not move. Otherwise it moves to
        one microsecond past it — the resolution ``utc_now`` reads at — so a
        half-open period ``[valid_from, valid_until)`` ending at ``moment`` has
        ended.

        The shift is computed from one reading of the real clock, and the real
        wall clock is not monotonic: the OS steps it (a Debug suite read the
        clock 2.4 ms BEFORE the moment right after advancing past it). So the
        postcondition is checked by reading again, and a clock that a step put
        back short of the moment is advanced by what is still missing.
        """
        while True:
            gap = moment - utc_now()
            if gap < timedelta(0):
                return
            self.advance(gap + _ONE_MICROSECOND)


@contextmanager
def shifted_wall_clock(*followers: ClockFollower) -> Iterator[ShiftedClock]:
    """A block in which the test moves the platform's wall clock forward —
    and, with ``followers``, the clocks of the served apps it names, so one
    clock is in force for every write the block makes in either process.

    Each follower is put on this process's clock as the block opens and back
    on the offset the block found as it closes."""
    base = _time_realtime_offset()
    clock = ShiftedClock(base_ns=base, followers=followers)
    try:
        for follower in followers:
            follower.follow_clock(base)
        yield clock
    finally:
        clock._apply(base)


def follow_clock_pipe(commands_fd: int, acks_fd: int, initial_ns: int) -> None:
    """The served side of a :class:`ClockFollower`: run in the child before
    the app is imported (``AppRunner(follows_clock=True)`` puts the call at
    the top of the child's program).

    The offset starts at ``initial_ns`` — the clock the runner was last told —
    so a server started inside a moved block starts on it. A thread then reads
    offset frames from ``commands_fd`` and applies each one, answering every
    frame on ``acks_fd`` once applied: the test's next request is sent after
    the answer is read, so it is served on the moved clock. The thread ends
    when the test closes its end of the pipe."""
    _time_set_realtime_offset(initial_ns)

    def follow() -> None:
        with (
            os.fdopen(commands_fd, "rb", buffering=0) as commands,
            os.fdopen(acks_fd, "wb", buffering=0) as acks,
        ):
            while (frame := read_frame(commands.read)) is not None:
                _time_set_realtime_offset(int.from_bytes(frame, "big", signed=True))
                acks.write(frame)

    platform_thread(follow, name="testkit-clock-follower").start()


def read_frame(read: Callable[[int], bytes]) -> bytes | None:
    """One whole offset frame from ``read`` (a pipe's raw read), or ``None``
    at end of file; a pipe may hand a frame over in pieces."""
    frame = b""
    while len(frame) < OFFSET_FRAME_BYTES:
        piece = read(OFFSET_FRAME_BYTES - len(frame))
        if not piece:
            return None
        frame += piece
    return frame


@dataclass(slots=True)
class HeldClock:
    """A monotonic clock the test sets, for a component that is handed its
    clock (``InMemoryRateLimitBackend(clock=)``).

    The native wall-clock offset above does not move a monotonic clock; a
    duration measured on one -- a rate-limit window, a refill -- is held by
    handing the component this instead. It reads ``at`` until the test moves
    it, so a burst is one instant however long its work takes on a loaded
    host, and the next window is reached by :meth:`advance`, not by sleeping.
    """

    at: float = 100.0

    def __call__(self) -> float:
        return self.at

    def advance(self, seconds: float) -> None:
        """Move the clock forward by ``seconds``; a negative step is refused."""
        if seconds < 0:
            raise ValueError(f"the clock only moves forward, got {seconds!r}")
        self.at += seconds
