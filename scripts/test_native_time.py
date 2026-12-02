"""
Does the native UTC clock agree with Python's, exactly, everywhere?

The native time entry points exist because libc's calendar conversion
serialises threads (see `scripts/bench_time_ops.py`). Replacing a correct slow
thing with a fast wrong thing is not a trade anyone wants, so the contract this
file enforces is *identity*, not approximation: for any instant, the native
result must be the same object value Python would have produced.

Coverage is deliberately weighted towards the inputs where a hand-written
calendar goes wrong: the epoch boundary, instants before it (where floored
division is the only thing that keeps the day and the time-of-day consistent),
century leap years, the end of February, and the extremes of the i64 nanosecond
range. Ten thousand uniformly random instants then sweep the space in between.

# hyper-test: unit
"""

import random
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import formatdate

from hyperdjango._hyperdjango_native import (
    _log_timestamp_iso,
    _time_format_http,
    _time_format_iso,
    _time_monotonic_ns,
    _time_realtime_ns,
    _time_unix_seconds,
    _time_utc_datetime,
    _time_utc_datetime_from_ns,
    _time_utc_parts,
)

# `datetime.fromtimestamp(ns / 1e9, UTC)` cannot be the reference: a float
# cannot hold nanosecond epoch values without rounding, so it disagrees with an
# exact implementation on inputs where the exact one is right. Adding an
# integral number of microseconds to the epoch is exact for every input.
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# i64 nanoseconds span roughly 1677-09-21 to 2262-04-11. Both ends are inside
# the type and so must work.
NS_MIN = -(2**63) + 1
NS_MAX = 2**63 - 1

RANDOM_SAMPLES = 10_000


def reference_datetime(nanos: int) -> datetime:
    """What Python produces for the same instant, computed exactly."""
    return EPOCH + timedelta(microseconds=nanos // 1000)


@dataclass(slots=True)
class Results:
    """Pass/fail tally for one run of this file."""

    passed: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  PASS: {name}")
            return
        self.failed += 1
        message = f"{name}{': ' + detail if detail else ''}"
        self.failures.append(message)
        print(f"  FAIL: {message}")


def edge_nanos() -> list[int]:
    """Instants chosen because they are where a calendar implementation breaks."""
    cases: list[int] = [
        0,  # the epoch itself
        -1,  # one nanosecond before it
        1,
        -1_000,  # exactly one microsecond before the epoch
        -999,  # sub-microsecond before it: floors to the same microsecond as -1000
        -86_400_000_000_000,  # exactly one day before
        NS_MIN,
        NS_MAX,
    ]
    # Every February 28th/29th and March 1st across the century boundaries a
    # naive leap rule gets wrong, plus one that it gets right.
    for year in (1700, 1800, 1900, 2000, 2100, 2200, 2096, 2104):
        for month, day in ((2, 28), (3, 1), (12, 31), (1, 1)):
            moment = datetime(year, month, day, 23, 59, 59, 999_999, tzinfo=UTC)
            nanos = ((moment - EPOCH) // timedelta(microseconds=1)) * 1000
            if NS_MIN < nanos < NS_MAX:
                cases.append(nanos)
    # Second and day boundaries, where a two-clock-read implementation used to
    # produce a stamp a whole second in the past.
    for base in (1_700_000_000, 1_800_000_000):
        for offset_us in (0, 1, 999_999, 1_000_000 - 1):
            cases.append(base * 1_000_000_000 + offset_us * 1000)
    return cases


def random_nanos(count: int) -> list[int]:
    # Seeded, so a failure names an instant that can be reproduced rather than
    # a one-off that vanishes on re-run.
    rng = random.Random(20260913)
    return [rng.randint(NS_MIN, NS_MAX) for _ in range(count)]


# ── Tests ────────────────────────────────────────────────────────────────────


def test_datetime_parity(results: Results) -> None:
    """`_time_utc_datetime_from_ns` equals Python's datetime for every instant."""
    mismatches = 0
    first = ""
    for nanos in edge_nanos() + random_nanos(RANDOM_SAMPLES):
        native = _time_utc_datetime_from_ns(nanos)
        expected = reference_datetime(nanos)
        if native != expected or native.tzinfo is not UTC:
            mismatches += 1
            if not first:
                first = f"ns={nanos}: native={native!r} expected={expected!r}"
    results.check(
        "datetime parity over edges + 10k random instants",
        mismatches == 0,
        f"{mismatches} mismatches, first {first}",
    )


def test_iso_parity(results: Results) -> None:
    """`_time_format_iso` equals `isoformat(timespec="microseconds")`."""
    mismatches = 0
    first = ""
    for nanos in edge_nanos() + random_nanos(RANDOM_SAMPLES):
        native = _time_format_iso(nanos)
        expected = reference_datetime(nanos).isoformat(timespec="microseconds")
        if native != expected:
            mismatches += 1
            if not first:
                first = f"ns={nanos}: native={native!r} expected={expected!r}"
    results.check(
        "ISO parity over edges + 10k random instants",
        mismatches == 0,
        f"{mismatches} mismatches, first {first}",
    )


def test_http_parity(results: Results) -> None:
    """`_time_format_http` equals the RFC 7231 form Python's strftime gives.

    The reference uses explicit English tables rather than `%a`/`%b`, because
    those are locale-dependent and the header format is not.
    """
    weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    months = (
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    )
    mismatches = 0
    first = ""
    for nanos in edge_nanos() + random_nanos(RANDOM_SAMPLES):
        moment = reference_datetime(nanos)
        expected = (
            f"{weekdays[moment.weekday()]}, {moment.day:02d} "
            f"{months[moment.month - 1]} {moment.year % 10000:04d} "
            f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d} GMT"
        )
        native = _time_format_http(nanos)
        if native != expected:
            mismatches += 1
            if not first:
                first = f"ns={nanos}: native={native!r} expected={expected!r}"
    results.check(
        "HTTP date parity over edges + 10k random instants",
        mismatches == 0,
        f"{mismatches} mismatches, first {first}",
    )
    results.check(
        "HTTP date is the fixed 29-character IMF-fixdate form",
        len(_time_format_http(0)) == 29,
        repr(_time_format_http(0)),
    )
    results.check(
        "HTTP date of the epoch is the known Thursday",
        _time_format_http(0) == "Thu, 01 Jan 1970 00:00:00 GMT",
        _time_format_http(0),
    )


def test_http_matches_formatdate(results: Results) -> None:
    """The Last-Modified header keeps the exact bytes it had before.

    Static file responses stamped Last-Modified with
    `email.utils.formatdate(mtime, usegmt=True)`, which reaches libc's gmtime.
    The replacement must be byte-identical, including the fractional-second
    truncation that a file mtime always carries — so the sweep here is over
    fractional mtimes, not whole seconds.
    """
    mismatches = 0
    first = ""
    rng = random.Random(4242)
    mtimes = [0.0, 1.5, 1_700_000_000.999_999, 2_000_000_000.0] + [
        rng.uniform(0.0, 4_000_000_000.0) for _ in range(2_000)
    ]
    for mtime in mtimes:
        expected = formatdate(mtime, usegmt=True)
        native = _time_format_http(int(mtime // 1) * 1_000_000_000)
        if native != expected:
            mismatches += 1
            if not first:
                first = f"mtime={mtime!r}: native={native!r} expected={expected!r}"
    results.check(
        "Last-Modified is byte-identical to formatdate(usegmt=True)",
        mismatches == 0,
        f"{mismatches} mismatches, first {first}",
    )


def test_now_agrees_with_python(results: Results) -> None:
    """`_time_utc_datetime()` reads the same clock Python does.

    Bracketed rather than compared for equality: two clock reads are never the
    same instant, so the assertion is that the native read lands between two
    Python reads taken around it. The Python reads are ``time.time_ns()``
    floored to the microsecond -- the native reading's own convention -- not
    ``datetime.now()``, which ROUNDS the clock half-even: on a clock with
    nanosecond resolution (Linux; macOS's is microseconds, so the two agree
    there) a ``before`` read rounds up past the floor of a later instant, and
    64 of 200 brackets failed on CI for a difference of rounding, not clock.
    """
    drifted = 0
    for _ in range(200):
        before = time.time_ns() // 1_000
        native = _time_utc_datetime()
        after = time.time_ns() // 1_000
        native_us = (native - EPOCH) // timedelta(microseconds=1)
        if not (before <= native_us <= after) or native.tzinfo is not UTC:
            drifted += 1
    results.check(
        "_time_utc_datetime() brackets between two time.time_ns() reads",
        drifted == 0,
        f"{drifted}/200 outside the bracket",
    )

    # And the ns reader must agree with the datetime builder to the microsecond
    # the builder can represent.
    spread = 0
    for _ in range(200):
        before = _time_realtime_ns()
        moment = _time_utc_datetime()
        after = _time_realtime_ns()
        got = (moment - EPOCH) // timedelta(microseconds=1) * 1000
        if not (before // 1000 * 1000 <= got <= after):
            spread += 1
    results.check(
        "_time_realtime_ns() and _time_utc_datetime() read the same clock",
        spread == 0,
        f"{spread}/200 outside the bracket",
    )

    # The float reader is the same clock in seconds: a reading lands between
    # two nanosecond reads around it (within a float's rounding at today's
    # epoch, under a microsecond), and it is a float, time.time()'s shape.
    outside = 0
    for _ in range(200):
        before = _time_realtime_ns()
        seconds = _time_unix_seconds()
        after = _time_realtime_ns()
        if type(seconds) is not float or not (
            before - 1000 <= seconds * 1_000_000_000 <= after + 1000
        ):
            outside += 1
    results.check(
        "_time_unix_seconds() reads the same clock as _time_realtime_ns(), as a float",
        outside == 0,
        f"{outside}/200 outside the bracket",
    )


def test_parts_match_the_datetime(results: Results) -> None:
    """`_time_utc_parts()` is the same tuple the datetime would decompose into."""
    bad = 0
    for _ in range(200):
        before = _time_utc_datetime()
        parts = _time_utc_parts()
        after = _time_utc_datetime()
        rebuilt = datetime(*parts, tzinfo=UTC)
        if not (before <= rebuilt <= after) or len(parts) != 7:
            bad += 1
    results.check(
        "_time_utc_parts() rebuilds into an instant between two native reads",
        bad == 0,
        f"{bad}/200 outside the bracket",
    )


def test_monotonic_is_monotonic(results: Results) -> None:
    """The monotonic reader never goes backwards and does advance."""
    samples = [_time_monotonic_ns() for _ in range(10_000)]
    results.check(
        "_time_monotonic_ns() never decreases",
        all(b >= a for a, b in zip(samples[:-1], samples[1:], strict=True)),
    )
    results.check(
        "_time_monotonic_ns() advances over 10k reads",
        samples[-1] > samples[0],
        f"first={samples[0]} last={samples[-1]}",
    )


def test_log_timestamp_uses_one_clock_read(results: Results) -> None:
    """The logging stamp is the same instant `_time_format_iso` would give.

    This is the regression guard for the defect the shared implementation
    removed: the old version sampled seconds and sub-second digits from two
    separate clock reads, so a second boundary between them produced a stamp a
    whole second in the past. Sampling around a boundary directly is a race, so
    the check is structural — the stamp must always sit inside a bracket, which
    a one-second backwards jump cannot do.
    """
    outside = 0
    for _ in range(2_000):
        before = _time_format_iso(_time_realtime_ns())
        stamp = _log_timestamp_iso().decode()
        after = _time_format_iso(_time_realtime_ns())
        if not (before <= stamp <= after):
            outside += 1
    results.check(
        "_log_timestamp_iso() brackets between two native ISO stamps",
        outside == 0,
        f"{outside}/2000 outside the bracket",
    )
    results.check(
        "_log_timestamp_iso() keeps its 32-byte fixed width",
        len(_log_timestamp_iso()) == 32,
    )


def test_rejects_non_integer_input(results: Results) -> None:
    """The ns-taking entry points refuse anything that is not an integer."""
    for name, call in (
        ("_time_format_iso", _time_format_iso),
        ("_time_format_http", _time_format_http),
        ("_time_utc_datetime_from_ns", _time_utc_datetime_from_ns),
    ):
        for bad in ("nope", None, 1.5, [1]):
            raised = False
            try:
                call(bad)
            except TypeError:
                raised = True
            results.check(f"{name}({bad!r}) raises TypeError", raised)


def test_concurrent_readers_agree(results: Results) -> None:
    """Twenty-four threads hammering the clock produce only valid results.

    The entry points hold no state, which is the whole reason they scale; this
    asserts that claim rather than assuming it. Each thread converts its own
    disjoint block of instants and checks every one against Python.
    """
    threads = 24
    per_thread = 500
    errors: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        local: list[str] = []
        base = index * per_thread * 1_000_000_007
        for step in range(per_thread):
            nanos = base + step * 1_000_000_007
            if _time_utc_datetime_from_ns(nanos) != reference_datetime(nanos):
                local.append(f"thread {index} ns={nanos}")
            _time_utc_datetime()
            _time_realtime_ns()
            _log_timestamp_iso()
        if local:
            with lock:
                errors.extend(local)

    workers = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for worker_thread in workers:
        worker_thread.start()
    for worker_thread in workers:
        worker_thread.join()
    results.check(
        f"{threads} concurrent threads x {per_thread} conversions all match Python",
        not errors,
        f"{len(errors)} mismatches, first {errors[0] if errors else ''}",
    )


def main() -> int:
    print("\n── Native UTC time parity ──\n")
    results = Results()
    for test in (
        test_datetime_parity,
        test_iso_parity,
        test_http_parity,
        test_http_matches_formatdate,
        test_now_agrees_with_python,
        test_parts_match_the_datetime,
        test_monotonic_is_monotonic,
        test_log_timestamp_uses_one_clock_read,
        test_rejects_non_integer_input,
        test_concurrent_readers_agree,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Native time parity: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
