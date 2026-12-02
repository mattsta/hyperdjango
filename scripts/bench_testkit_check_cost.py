"""What the harness's argument-order guard costs per assertion.

``TestRun.check`` refuses a first argument that is not a string, because a
``check(cond, "message")`` written the wrong way round passes unconditionally
for the rest of its life. The guard is one exact-type comparison, and this file
is the measurement that says so rather than the claim: it times the guard on
its own against a whole ``check`` call, so the fraction is on the record and a
later change to the guard can be compared against it.

The comparison that matters is the guard against the call it sits in. The
measurement deliberately gives the call the cheapest possible output — an
in-memory sink — because that is the least favourable comparison for the
guard; a real run writes to a pipe the runner is capturing, where the write is
larger again and the guard's share smaller still.

Measured here: 20.1 ns for the guard against 262.8 ns for a whole assertion,
7.6 % of the cheapest assertion this harness can perform.

Usage:
    uv run python scripts/bench_testkit_check_cost.py
"""

from __future__ import annotations

import contextlib
import io
from time import perf_counter

from hyperdjango.testkit.harness import TestRun

#: Assertions per timed round. Large enough that the clock's resolution is
#: irrelevant, small enough that the discarded output stays bounded.
ROUNDS = 200_000

NAME = "an assertion name"


def _time(fn, rounds: int) -> float:
    start = perf_counter()
    fn(rounds)
    return (perf_counter() - start) / rounds


def _guard_only(rounds: int) -> None:
    name = NAME
    total = 0
    for _ in range(rounds):
        if type(name) is not str and not isinstance(name, str):
            total += 1
    if total:
        raise AssertionError


def _full_check(rounds: int) -> None:
    run = TestRun()
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink):
        for _ in range(rounds):
            run.check(NAME, True)
            # Discard as we go: the point is the per-call cost, not how much
            # text two hundred thousand assertions make.
            sink.seek(0)
            sink.truncate(0)


def main() -> int:
    guard = _time(_guard_only, ROUNDS)
    full = _time(_full_check, ROUNDS)
    print(f"guard alone      {guard * 1e9:8.1f} ns/assertion")
    print(f"whole check()    {full * 1e9:8.1f} ns/assertion")
    print(f"guard is         {guard / full * 100:8.2f}% of one assertion")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
