"""The platform's wall clock moves when a test moves it, and only then.

# hyper-test: unit

What this is for
----------------
A test that needs a period's far side used to open a period a second long and
wait it out, racing its own round trips while it was meant to hold. The native
clock every platform module reads (``_time_utc_datetime`` /
``_time_realtime_ns``) now adds a process-wide offset, and
``hyperdjango.testkit.clock.shifted_wall_clock`` is the one way a test moves it.

What this proves, by outcome
----------------------------
With no block open the offset is zero. Inside a block, ``advance`` moves both
native readings forward by exactly what was asked and never the monotonic
clock; ``advance_past`` leaves the clock strictly after the moment (and does not
move a clock already past it); a backwards advance is refused, and ``step_back``
moves it back by exactly what was asked (an OS clock step). Leaving the
block restores the offset it found, including after an exception. The native
setter takes an offset at its ceiling either way and refuses one nanosecond
past it, and refuses a non-int, by name — under whichever native build is
loaded.

Measured peak RSS: ~80 MB (run JSON ``peak_rss_mb``).
"""

from datetime import timedelta

from hyperdjango._hyperdjango_native import (
    _time_monotonic_ns,
    _time_realtime_ns,
    _time_realtime_offset,
    _time_set_realtime_offset,
    _time_unix_seconds,
)
from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import MAX_OFFSET, shifted_wall_clock

DAY_NS = 86_400 * 1_000_000_000
MAX_NS = (MAX_OFFSET // timedelta(microseconds=1)) * 1_000


class Boom(Exception):
    """Raised inside a block to prove the offset is restored on the way out."""


def _refusal(value: int | str) -> str:
    try:
        _time_set_realtime_offset(value)
    except (ValueError, TypeError, OverflowError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def test_advance() -> None:
    check("with no block open the offset is zero", _time_realtime_offset() == 0)
    with shifted_wall_clock() as clock:
        before_dt = utc_now()
        before_ns = _time_realtime_ns()
        before_s = _time_unix_seconds()
        before_mono = _time_monotonic_ns()
        clock.advance(timedelta(days=14))
        after_dt = utc_now()
        after_ns = _time_realtime_ns()
        after_s = _time_unix_seconds()
        after_mono = _time_monotonic_ns()
        check(
            "advance moves the native offset by exactly the delta",
            _time_realtime_offset() == 14 * DAY_NS,
            repr(_time_realtime_offset()),
        )
        # The offset itself is checked exactly above; these say the readings
        # carry it. The only upper bound is the shift itself (fourteen days),
        # never a claim about how fast the machine is.
        check(
            "utc_now reads at least fourteen days later",
            after_dt - before_dt >= timedelta(days=14),
            repr(after_dt - before_dt),
        )
        check(
            "and the epoch-nanosecond clock with it",
            after_ns - before_ns >= 14 * DAY_NS,
        )
        check(
            "and the epoch-seconds clock (unix_time) with it",
            after_s - before_s >= 14 * 86_400,
            repr(after_s - before_s),
        )
        check(
            "the monotonic clock is not shifted",
            after_mono - before_mono < 14 * DAY_NS,
        )
        refused = ""
        try:
            clock.advance(timedelta(seconds=-1))
        except ValueError as exc:
            refused = str(exc)
        check("a backwards advance is refused", "forward" in refused, refused)

        target = utc_now() + timedelta(days=3)
        clock.advance_past(target)
        now = utc_now()
        check(
            "advance_past leaves the clock strictly after the moment",
            now > target and now - target < timedelta(days=1),
            repr(now - target),
        )
        offset = _time_realtime_offset()
        clock.advance_past(target - timedelta(days=1))
        check(
            "and does not move a clock already past it",
            _time_realtime_offset() == offset,
        )
    check("leaving the block restores the offset", _time_realtime_offset() == 0)

    try:
        with shifted_wall_clock() as clock:
            clock.advance(timedelta(hours=1))
            raise Boom
    except Boom:
        pass
    check("and so does leaving it by an exception", _time_realtime_offset() == 0)


def test_step_back() -> None:
    with shifted_wall_clock() as clock:
        clock.advance(timedelta(days=2))
        ahead = utc_now()
        clock.step_back(timedelta(days=3))
        check(
            "step_back moves the native offset back by exactly the delta",
            _time_realtime_offset() == -DAY_NS,
            repr(_time_realtime_offset()),
        )
        check(
            "utc_now then reads an earlier instant than it read before",
            utc_now() < ahead - timedelta(days=2),
            repr(ahead - utc_now()),
        )
        refused = ""
        try:
            clock.step_back(timedelta(seconds=-1))
        except ValueError as exc:
            refused = str(exc)
        check("a negative step back is refused", "positive" in refused, refused)
    check(
        "leaving the block restores a stepped-back offset", _time_realtime_offset() == 0
    )


def test_ceiling() -> None:
    try:
        check(
            "the ceiling itself is accepted, forward",
            _refusal(MAX_NS) == "" and _time_realtime_offset() == MAX_NS,
        )
        check(
            "and backward",
            _refusal(-MAX_NS) == "" and _time_realtime_offset() == -MAX_NS,
        )
        check(
            "a shifted reading at the ceiling still converts to a datetime",
            utc_now().year > 1900,
        )
        over = _refusal(MAX_NS + 1)
        check("one nanosecond past it is refused by name", "ceiling" in over, over)
        under = _refusal(-MAX_NS - 1)
        check("either way", "ceiling" in under, under)
        check("past an i64 is refused", _refusal(2**63) != "")
        check("a non-int is refused", _refusal("1").startswith("TypeError"))
        check(
            "a refused offset leaves the last accepted one",
            _time_realtime_offset() == -MAX_NS,
        )
    finally:
        _time_set_realtime_offset(0)
    check("zero is restored", _time_realtime_offset() == 0)


def main() -> bool:
    test_advance()
    test_step_back()
    test_ceiling()
    return finish()


if __name__ == "__main__":
    run_main(main)
