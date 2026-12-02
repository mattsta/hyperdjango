#!/usr/bin/env python3
# hyper-test: unit
"""A worker that raises ends the measurement with its exception, never a hang.

Run: uv run hyper-test scaling_runner_worker_failure

What was wrong
--------------
``measure_scaling`` starts one thread per point, warms each, and meets them
at a barrier before the clock starts. A worker whose ``make_work`` raised —
a workload fixture with a missing import — died before it reached the
barrier, and every other party, the main thread included, waited at that
barrier forever: one before-measurement sat for thirteen minutes at under
two minutes of CPU with the traceback already in its log. A worker that
raised INSIDE the measured loop would instead have left a count of zero
that read as a result.

What this proves
----------------
* A ``make_work`` that raises produces that exception from
  ``measure_scaling`` on the main thread within a deadline.
* A ``work`` that raises during the measured window does the same.
* A workload that does not raise still measures (the abort path changed
  nothing for it).

Each run is driven from a thread with a join deadline, so the OLD behaviour
— a hang — fails the check rather than hanging the test.

Measured peak RSS: 68 MB.
"""

import threading
from collections.abc import Callable

from benchmarks.scaling.core import measure_scaling
from hyperdjango.testkit import check, finish, run_main

_DEADLINE_SECONDS = 20.0


def _run_with_deadline(
    make_work: Callable[[int], Callable[[int], None]],
) -> tuple[bool, BaseException | None]:
    """(finished_in_time, exception_raised_or_None)."""
    outcome: list[BaseException | None] = [None]

    def target() -> None:
        try:
            measure_scaling(
                make_work, threads=(1, 4), seconds=0.05, label="probe", repeats=1
            )
        except BaseException as exc:  # noqa: BLE001 — the exception IS the outcome under test
            outcome[0] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(_DEADLINE_SECONDS)
    return (not thread.is_alive(), outcome[0])


def _fixture_raises(index: int) -> Callable[[int], None]:
    if index == 1:
        raise NameError("own_str")

    def work(_i: int) -> None:
        return None

    return work


def _work_raises(index: int) -> Callable[[int], None]:
    calls = [0]

    def work(_i: int) -> None:
        calls[0] += 1
        if index == 0 and calls[0] > 50:
            raise RuntimeError("tripped in the window")

    return work


def _healthy(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        return None

    return work


def main() -> bool:
    finished, exc = _run_with_deadline(_fixture_raises)
    check("a fixture that raises ends the run within the deadline", finished)
    check(
        "the fixture's exception reaches the main thread",
        isinstance(exc, NameError),
        repr(exc),
    )
    finished, exc = _run_with_deadline(_work_raises)
    check(
        "a work() that raises in the window ends the run within the deadline", finished
    )
    check(
        "the work's exception reaches the main thread",
        isinstance(exc, RuntimeError),
        repr(exc),
    )
    finished, exc = _run_with_deadline(_healthy)
    check("a healthy workload still measures", finished and exc is None, repr(exc))
    return finish()


if __name__ == "__main__":
    run_main(main)
