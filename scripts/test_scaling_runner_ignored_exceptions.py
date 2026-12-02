#!/usr/bin/env python3
# hyper-test: unit
"""A run that made the interpreter swallow an exception is refused, by count.

Run: uv run hyper-test scaling_runner_ignored_exceptions

What was wrong
--------------
The two DB offload workloads made an event loop per worker thread per point
and never closed one. Each was finalized by the collector after its thread
had gone, self-pipe sockets first, and ``BaseEventLoop.__del__`` then closed
a selector over fd -1: about 190 ``Exception ignored while calling
deallocator`` pages per run, printed and otherwise ignored. A run whose
numbers include a collector finalizing what the workload left behind went
into the ledger like any other.

What this proves
----------------
* ``at_thread_end`` closers run on the worker thread that registered them,
  in reverse order, after the measured loop -- and after a failure too.
* A workload whose per-thread event loops are closed that way leaves every
  loop closed and the run with zero ignored exceptions.
* A workload that makes the interpreter ignore an exception is recorded on
  the run: the count, the first traceback, the workload it happened during;
  ``refusal`` names it, the JSON round trip keeps it, and the interpreter's
  own hook is back in place afterwards.
* ``at_thread_end`` outside a measured worker thread is refused by name.

Measured peak RSS: 52 MB.
"""

import asyncio
import sys
import threading
from collections.abc import Callable

from benchmarks.scaling.core import at_thread_end, measure_scaling
from benchmarks.scaling.registry import ScalingWorkload
from benchmarks.scaling.runner import from_json, measure_run, refusal, to_json
from hyperdjango.testkit import check, finish, run_main

THREADS = (1, 2)
SECONDS = 0.05


def _closers_on_their_own_thread() -> None:
    # Keyed by the make_work call, not the thread ident: idents of threads
    # that have exited are reused by the next point's threads.
    made_on: dict[int, int] = {}
    closed: dict[int, list[tuple[str, int]]] = {}
    lock = threading.Lock()

    def make_work(_index: int) -> Callable[[int], None]:
        with lock:
            call = len(made_on)
            made_on[call] = threading.get_ident()
            closed[call] = []
        mine = closed[call]
        at_thread_end(lambda: mine.append(("first", threading.get_ident())))
        at_thread_end(lambda: mine.append(("second", threading.get_ident())))

        def work(_i: int) -> None:
            return None

        return work

    measure_scaling(make_work, threads=THREADS, seconds=SECONDS, repeats=1)
    check(
        "every closer ran on the thread that registered it",
        bool(made_on)
        and all(
            [ident for _, ident in closed[call]] == [made_on[call]] * 2
            for call in made_on
        ),
        f"made on {made_on}, closed on {closed}",
    )
    check(
        "closers run in reverse order of registration",
        all(
            [name for name, _ in closed[call]] == ["second", "first"] for call in closed
        ),
        repr(closed),
    )


def _closers_run_after_a_failure() -> None:
    closed: list[int] = []

    def make_work(_index: int) -> Callable[[int], None]:
        at_thread_end(lambda: closed.append(threading.get_ident()))

        def work(_i: int) -> None:
            raise RuntimeError("tripped")

        return work

    raised: BaseException | None = None
    try:
        measure_scaling(make_work, threads=(1,), seconds=SECONDS, repeats=1)
    except RuntimeError as exc:
        raised = exc
    check("the work's failure still reaches the caller", raised is not None)
    check("the failed thread's closer still ran", len(closed) >= 1, repr(closed))


def _closed_loops_leave_nothing_ignored() -> None:
    loops: list[asyncio.AbstractEventLoop] = []
    lock = threading.Lock()

    def make_work(_index: int) -> Callable[[int], None]:
        loop = asyncio.new_event_loop()
        at_thread_end(loop.close)
        with lock:
            loops.append(loop)

        async def step() -> None:
            await asyncio.sleep(0)

        def work(_i: int) -> None:
            loop.run_until_complete(step())

        return work

    workload = ScalingWorkload(
        name="probe_closed_loops",
        area="probe",
        make_work=make_work,
        description="one event loop per thread, closed on that thread",
        covers=("benchmarks/scaling/runner.py",),
    )
    result = measure_run("probe", (workload,), THREADS, SECONDS, 1, 1)
    check("every loop the workload made is closed", all(l.is_closed() for l in loops))
    check("loops were made at all", len(loops) >= sum(THREADS), repr(len(loops)))
    check(
        "a workload that closes what it opens leaves nothing ignored",
        result.ignored_exceptions == 0 and refusal(result) == "",
        result.first_ignored_exception,
    )


class _RaisesWhenFinalized:
    """Stands for any resource whose finalizer fails: deterministic, unlike a
    loop whose sockets the collector happens to reach first."""

    def __del__(self) -> None:
        raise ValueError("Invalid file descriptor: -1")


def _ignored_exceptions_refuse_the_run() -> None:
    def make_work(_index: int) -> Callable[[int], None]:
        def work(_i: int) -> None:
            _RaisesWhenFinalized()

        return work

    workload = ScalingWorkload(
        name="probe_leaks_a_finalizer",
        area="probe",
        make_work=make_work,
        description="drops an object whose finalizer raises, every call",
        covers=("benchmarks/scaling/runner.py",),
    )
    before = sys.unraisablehook
    result = measure_run("probe", (workload,), THREADS, SECONDS, 1, 1)
    check("the interpreter's hook is restored", sys.unraisablehook is before)
    check(
        "every ignored exception is counted",
        result.ignored_exceptions > 0,
        repr(result.ignored_exceptions),
    )
    first = result.first_ignored_exception
    check(
        "the first carries the workload, the object and the traceback",
        first.startswith("during probe_leaks_a_finalizer: ")
        and "_RaisesWhenFinalized" in first
        and "ValueError: Invalid file descriptor: -1" in first,
        first,
    )
    refused = refusal(result)
    check(
        "the run is refused with the count and the first",
        f"emitted {result.ignored_exceptions} ignored exception(s)" in refused
        and first in refused,
        refused,
    )
    back = from_json(to_json(result))
    check(
        "the record survives the JSON round trip",
        back == result and refusal(back) == refused,
    )


def _outside_a_worker_is_refused() -> None:
    raised = ""
    try:
        at_thread_end(lambda: None)
    except RuntimeError as exc:
        raised = str(exc)
    check(
        "at_thread_end off a measured worker thread is refused by name",
        "not one" in raised,
        raised,
    )


def main() -> bool:
    _closers_on_their_own_thread()
    _closers_run_after_a_failure()
    _closed_loops_leave_nothing_ignored()
    _ignored_exceptions_refuse_the_run()
    _outside_a_worker_is_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
