"""``delta_seconds`` is ``timedelta.total_seconds()``, bit for bit.

What was wrong: request paths asked ``timedelta.total_seconds()`` — a
relative time in a template (``humanize.naturaltime``, the services'
``time_ago`` filters), the zone offset of ``formats``' ``r`` and ``Z``
characters, a metering quota's retry hint, an organization API key's touch
throttle. ``total_seconds`` divides the microsecond count by a constant it
fetches from the datetime module's state, found per call — shared objects
every thread that asks reaches — and measured alone it ran at 17-30 % of the
machine's control at 8 and 24 threads. The logging package had already
replaced its own call with field arithmetic; the other paths still paid it.

Why it matters: the replacement is only acceptable if the float it returns is
the one ``total_seconds`` returns — every caller truncates it with ``int()``
or compares it against a threshold, and a value one ulp off crosses an
integer or a threshold for some input. ``delta_seconds`` (in the leaf
``hyperdjango.timedeltas``, shared with logging) reads ``days``, ``seconds``
and ``microseconds`` and makes the same single int/int true division.

What this proves: over Hypothesis-drawn timedeltas across the whole range, and
a fixed list of edges (zero, one microsecond either side, negative days with
positive remainders, the extremes, values where a float cannot hold every
microsecond), ``delta_seconds(d)`` has the same bits as
``d.total_seconds()``, and ``int()`` of it is the same integer.

Measured peak RSS: 72 MB (run JSON peak_rss_mb); scalars only.
"""

# hyper-test: unit

import struct
from datetime import timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.timedeltas import delta_seconds

HYPOTHESIS_MAX_EXAMPLES = 2_000


def _bits(value: float) -> bytes:
    return struct.pack("<d", value)


_EDGES: tuple[timedelta, ...] = (
    timedelta(0),
    timedelta(microseconds=1),
    timedelta(microseconds=-1),
    timedelta(seconds=-1),
    timedelta(days=-1),
    timedelta(days=-1, microseconds=5),
    timedelta(days=-1, seconds=86_399, microseconds=999_999),
    timedelta(seconds=59, microseconds=999_999),
    timedelta(seconds=-59, microseconds=-999_999),
    timedelta(hours=5, minutes=30),
    timedelta(hours=-5, minutes=-30),
    timedelta(days=999_999, seconds=86_399, microseconds=999_999),
    timedelta.max,
    timedelta.min,
    timedelta.resolution,
    # Past 2**53 microseconds a float no longer holds every microsecond, so the
    # division rounds — the case where a different order of operations would
    # give a different float.
    timedelta(microseconds=2**53 + 1),
    timedelta(microseconds=-(2**53) - 1),
    timedelta(days=104_249_991, seconds=3_599, microseconds=999_999),
)


def test_edges_match_bit_for_bit() -> None:
    differ = [
        d
        for d in _EDGES
        if _bits(delta_seconds(d)) != _bits(d.total_seconds())
        or int(delta_seconds(d)) != int(d.total_seconds())
    ]
    check(
        f"delta_seconds has total_seconds' bits on {len(_EDGES)} edge timedeltas",
        differ == [],
        f"{differ[:3]}",
    )


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.timedeltas())
def _fuzz_any_timedelta(delta: timedelta) -> None:
    got = delta_seconds(delta)
    want = delta.total_seconds()
    if _bits(got) != _bits(want):
        raise AssertionError(f"{delta!r}: {got!r} != {want!r}")
    if int(got) != int(want):
        raise AssertionError(f"{delta!r}: int {int(got)} != {int(want)}")


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    st.integers(min_value=-999_999_999, max_value=999_999_999),
    st.integers(min_value=0, max_value=86_399),
    st.integers(min_value=0, max_value=999_999),
)
def _fuzz_fields(days: int, seconds: int, micros: int) -> None:
    delta = timedelta(days=days, seconds=seconds, microseconds=micros)
    if _bits(delta_seconds(delta)) != _bits(delta.total_seconds()):
        raise AssertionError(f"{delta!r}")


def test_random_timedeltas_match() -> None:
    _fuzz_any_timedelta()
    _fuzz_fields()
    check(
        f"delta_seconds has total_seconds' bits on random timedeltas "
        f"({2 * HYPOTHESIS_MAX_EXAMPLES} examples)",
        True,
    )


def main() -> bool:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
