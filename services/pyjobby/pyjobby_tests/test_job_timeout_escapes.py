"""The two ways a job used to get out from under its own deadline.

``tests/test_job_timeout_ceiling.py`` pins that a job configured for N
seconds *is stopped* at N seconds. Two escapes survived that: a job could
catch the cancellation and report success anyway, and a timed-out
synchronous job could leave a thread behind that eventually wedged the whole
worker. Both are closed here, and — more importantly — the control that
keeps closing them from inventing spurious timeouts is pinned too.

1. **A swallowed deadline is not a success.** ``asyncio.timeout`` raises
   nothing when the body catches its ``CancelledError`` and returns, so the
   worker stored a result for an attempt it had already given up on. The row
   reached a terminal state on its own, so the monitor's out-of-process
   sweep could not see it either: nothing anywhere said the job had overrun.
   ``_execute`` now refuses that success. The refusal is keyed on
   ``Timeout.expired()`` — *this scope's timer fired while the job was still
   inside it* — and never on a clock read taken after the job returned, which
   is what makes "finished microseconds before the deadline, recorded just
   after it" a success, deterministically. That control is
   ``test_a_job_finishing_just_inside_its_deadline_is_still_a_success``, and
   it is the test that matters most in this file: a correctness fix that
   fails jobs which did nothing wrong is worse than the escape it closed.

2. **Abandoned synchronous threads cannot wedge the worker silently.** A
   timed-out ``time.sleep(600)`` keeps its thread until it finishes; nothing
   can interrupt it. Those threads used to accumulate in the event loop's
   *default* executor — shared with the worker's own ``getaddrinfo`` — until
   the next ``to_thread`` blocked forever and the worker stopped claiming
   while looking perfectly healthy. Job threads now come from the worker's
   own bounded pool, and a worker whose pool is full of abandoned threads
   stops claiming *loudly* instead of accepting jobs it cannot start.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
from hyperdjango.jobs import dxe
from hyperdjango.jobs.pj import Job, Worker
from hyperdjango.logging import logger

from pyjobby_tests.utils.factories import enqueue

from .conftest import wait_for_job_state

pytestmark = pytest.mark.asyncio

THIS = "pyjobby_tests.test_job_timeout_escapes"

#: ``job_id -> [seconds past the job's deadline it caught the cancellation]``,
#: one entry per attempt, reported by the job at the point it is cancelled.
#: Measured against the deadline the worker ARMED (``Job._dxe_deadline``), not
#: from the task's entry: the deadline is fixed before the job starts, so
#: "seconds since entry" also counts however long the job took to be
#: scheduled, and a loaded host made a cancellation at the deadline read as an
#: early one. At or after zero is the claim; how far after is scheduling.
CAUGHT: dict[int, list[float]] = {}

#: A loop timer may fire up to one clock resolution before its instant
#: (asyncio's ready check adds it); far below anything a test could mistake
#: for an early cancellation.
TIMER_RESOLUTION = 0.001

#: ``job_id -> [cleanup markers]`` for the job that cleans up and re-raises.
CLEANED: dict[int, list[str]] = {}

#: ``job_id -> thread name`` for the synchronous jobs.
THREADS: dict[int, str] = {}

#: ``job_id -> monotonic`` at entry / at the point the abandoned thread
#: actually finished its work.
ENTERED: dict[int, float] = {}
LEFT: dict[int, float] = {}


def _record(store: dict[int, list[Any]], job_id: int, value: Any) -> None:
    store.setdefault(job_id, []).append(value)


# ============================================================================
# job classes (resolved by live workers via their dotted path)
# ============================================================================


class DeadlineReportingJob(Job):
    """A job that reports, when cancelled, how far past its deadline it was."""

    def _lateness(self) -> float:
        deadline = self._dxe_deadline
        assert deadline is not None, "the worker must have armed a deadline"
        return time.monotonic() - deadline


class SwallowsItsCancellationJob(DeadlineReportingJob):
    """Catches the deadline's cancellation and returns a value anyway.

    The exact shape of the escape: legal Python, no exception left, and a
    perfectly plausible-looking result for work that never finished.
    """

    async def task(self) -> dict[str, Any]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            _record(CAUGHT, self.job["id"], self._lateness())
            return {"swallowed": True, "pretend": "result"}
        return {"swallowed": False}


class CleansUpThenReraisesJob(DeadlineReportingJob):
    """Catches the cancellation to clean up, then re-raises it.

    The legitimate pattern the refusal must not disturb: this job's
    cancellation still propagates, so it takes exactly the path it always
    did — and its cleanup still runs.
    """

    async def task(self) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            _record(CLEANED, self.job["id"], "closed")
            _record(CAUGHT, self.job["id"], self._lateness())
            raise
        return "never"


class FinishesJustInsideItsDeadlineJob(Job):
    """Returns a real result with only ``margin`` seconds of its deadline left.

    It reads the very deadline the worker armed, so "just inside" is not an
    estimate: whatever else the worker then does — record the result, wake
    dependents — happens *after* the deadline has passed.
    """

    async def task(self, margin: float) -> dict[str, str]:
        assert self._dxe_deadline is not None, "the worker must have armed one"
        await asyncio.sleep(self._dxe_deadline - time.monotonic() - margin)
        return {"beat": "the deadline"}


class BlocksLongPastItsDeadlineJob(Job):
    """Synchronous, blocks far past its deadline, cannot be interrupted."""

    def task(self, block: float) -> str:
        jid = self.job["id"]
        THREADS[jid] = threading.current_thread().name
        ENTERED[jid] = time.monotonic()
        time.sleep(block)
        LEFT[jid] = time.monotonic()
        return "blocked"


class PromptJob(Job):
    """Async and immediate: the job used to ask "is this worker claiming?"."""

    async def task(self, x: int) -> dict[str, int]:
        return {"doubled": x * 2}


# ============================================================================
# helpers
# ============================================================================


def bare_worker(**overrides: Any) -> Worker:
    """A Worker that never connects: ``_execute`` needs no database.

    The deadline is enforced entirely in-process, so the boundary tests can
    drive it directly and observe the classification with no polling, no
    claim latency, and no storage round-trip in the way."""
    params: dict[str, Any] = {
        "database_url": "",
        "qname": "escapes",
        "capabilities": ("test",),
        "fleet_index": 0,
        "job_packages": ("pyjobby_tests",),
    }
    params.update(overrides)
    return Worker(**params)


# ============================================================================
# escape 1: a swallowed deadline is not a success
# ============================================================================


async def test_a_job_finishing_just_inside_its_deadline_is_still_a_success():
    """The anti-spurious-timeout control, at the tightest boundary there is.

    Each round finishes with 50ms of its 1s deadline left and is then held
    until the deadline has demonstrably passed before its result is looked
    at — the worst case for any implementation that decided "was this a
    timeout?" by comparing a clock against the deadline at recording time.
    ``expired()`` asks a different question: did this scope's timer *fire*
    while the job was inside it. ``__aexit__`` cancels the timer the instant
    the body returns, so the answer is no, and the ordering is causal rather
    than a race — which is why ten rounds pass, not nine.
    """
    system = bare_worker()
    try:
        for _ in range(10):
            klass = FinishesJustInsideItsDeadlineJob(
                s=system, job={"id": 0, "kwargs": {"margin": 0.05}}
            )
            klass._dxe_deadline = time.monotonic() + 1.0

            result = await system._execute(klass, 1.0)

            # only now — safely past the deadline — is the success "recorded"
            await asyncio.sleep(0.1)
            assert time.monotonic() > klass._dxe_deadline
            assert result == {"beat": "the deadline"}
    finally:
        # an async job runs on the loop: it never takes a job thread
        assert system._threads is None


async def test_swallowing_the_deadline_raises_the_job_timeout_instead():
    """The refusal itself, with no storage in the way.

    The job returns a value; ``_execute`` reports the timeout the operator
    configured, naming it exactly as a propagated cancellation would.
    """
    system = bare_worker()
    try:
        klass = SwallowsItsCancellationJob(s=system, job={"id": 0, "kwargs": {}})
        klass._dxe_deadline = time.monotonic() + 0.5

        with pytest.raises(dxe.JobTimeout) as raised:
            await system._execute(klass, 0.5)

        assert str(raised.value) == "Job timed out after 0.5s"
        assert raised.value.timeout == 0.5
        assert CAUGHT[0] and CAUGHT[0][-1] >= -TIMER_RESOLUTION
    finally:
        CAUGHT.pop(0, None)
        # an async job runs on the loop: it never takes a job thread
        assert system._threads is None


async def test_a_swallowed_deadline_dead_letters_under_on_timeout_fail(
    live_worker, unique_queue, db_pool
):
    """End to end: no stored result, and ``on_timeout='fail'`` applied.

    Before, this row read ``finished`` with ``{"swallowed": true, ...}`` in
    ``result`` — a success the platform had no business claiming, and one
    the monitor could never correct, because the job reached a terminal
    state under its own power.
    """
    CAUGHT.clear()
    await live_worker()

    job_id = await enqueue(
        db_pool,
        unique_queue,
        f"{THIS}.SwallowsItsCancellationJob",
        {},
        {"timeout_seconds": 1, "on_timeout": "fail", "max_attempts": 5},
    )

    row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=20)
    assert row["state"] == "dead_lettered"
    assert row["result"] is None
    assert row["error_message"] == "Job timed out after 1s"
    assert row["error_backtrace"] == (
        "Timeout error - job exceeded maximum execution time"
    )
    assert row["error_count"] == 1
    # dead-lettering fences out the abandoned execution (epoch 1 -> 2)
    assert row["run_epoch"] == 2
    assert row["timeout_at"] is None

    # the job really did catch its cancellation, once, at the deadline
    assert list(CAUGHT) == [job_id]
    assert len(CAUGHT[job_id]) == 1
    assert CAUGHT[job_id][0] >= -TIMER_RESOLUTION


async def test_a_swallowed_deadline_retries_then_dead_letters(
    live_worker, unique_queue, db_pool
):
    """``on_timeout='retry'`` spends the retry budget, exactly as if the
    cancellation had propagated: attempt 1 requeues, attempt 2 exhausts it."""
    CAUGHT.clear()
    await live_worker()

    job_id = await enqueue(
        db_pool,
        unique_queue,
        f"{THIS}.SwallowsItsCancellationJob",
        {},
        {
            "timeout_seconds": 1,
            "on_timeout": "retry",
            "max_attempts": 2,
            "retry_delay_seconds": 0,
        },
    )

    row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=25)
    assert row["result"] is None
    assert row["error_message"] == "Job timed out after 1s"
    assert row["error_count"] == 2
    assert row["attempts"] == 2

    requeued = await db_pool.query_val(
        "SELECT count(*) FROM jorb_history WHERE job_id = $1 AND event = 'queued'",
        job_id,
    )
    assert requeued == 1

    # both attempts ran to their own deadline and swallowed it
    assert len(CAUGHT[job_id]) == 2
    assert all(caught >= -TIMER_RESOLUTION for caught in CAUGHT[job_id])


async def test_cleaning_up_and_re_raising_behaves_exactly_as_before(
    live_worker, unique_queue, db_pool
):
    """The legitimate pattern is untouched.

    Catching ``CancelledError`` to release something and re-raising is how
    correct async code cleans up. The cancellation propagates,
    ``asyncio.timeout`` converts it, and the row is the same timeout it has
    always been — the refusal never sees this job, because there is no
    normal return for it to refuse.
    """
    CAUGHT.clear()
    CLEANED.clear()
    await live_worker()

    job_id = await enqueue(
        db_pool,
        unique_queue,
        f"{THIS}.CleansUpThenReraisesJob",
        {},
        {"timeout_seconds": 1, "on_timeout": "fail", "max_attempts": 5},
    )

    row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",), timeout=20)
    assert row["result"] is None
    assert row["error_message"] == "Job timed out after 1s"
    assert row["error_count"] == 1
    # dead-lettering fences out the abandoned execution (epoch 1 -> 2)
    assert row["run_epoch"] == 2

    assert CLEANED[job_id] == ["closed"]  # cleanup ran, once
    assert len(CAUGHT[job_id]) == 1
    assert CAUGHT[job_id][0] >= -TIMER_RESOLUTION


async def test_a_job_that_finishes_inside_its_deadline_is_stored_as_a_success(
    live_worker, unique_queue, db_pool
):
    """The same boundary, through the whole worker: claim, run, store.

    Each job returns with 100ms of its 1s deadline left, so the ``finished``
    write lands at or past the deadline. All three are successes with their
    real results.
    """
    await live_worker()

    job_ids = [
        await enqueue(
            db_pool,
            unique_queue,
            f"{THIS}.FinishesJustInsideItsDeadlineJob",
            {"margin": 0.1},
            {"timeout_seconds": 1, "on_timeout": "fail"},
        )
        for _ in range(3)
    ]

    for job_id in job_ids:
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=25)
        assert row["result"] == {"beat": "the deadline"}
        assert row["error_count"] == 0
        assert row["error_message"] is None
        # It ran to the boundary: the success is the one the deadline races.
        # No upper bound -- how long past it the write landed is the host's
        # load, and the claim is the stored outcome above, not a duration.
        ran = (row["finished_at"] - row["started_at"]).total_seconds()
        assert ran >= 0.85, f"ran {ran:.3f}s of a 1s deadline"


# ============================================================================
# escape 2: abandoned synchronous threads
# ============================================================================


async def test_abandoned_job_threads_stop_the_worker_claiming_and_it_says_so(
    live_worker, unique_queue, db_pool
):
    """Two timed-out synchronous jobs fill a two-thread worker; it refuses.

    Each job blocks for 5s under a 1s deadline, so each leaves a thread
    running for ~4s after its row is already terminal. With the pool full,
    the old code went on claiming: ``to_thread`` queued behind the abandoned
    threads, the claimed job sat in ``running`` without ever starting, and
    the worker looked healthy while doing nothing. Now it claims nothing,
    logs at ERROR that it is refusing and why, and resumes the moment a
    thread frees a slot — so the third job waits in ``queued``, where any
    other worker could take it, and then runs normally.

    The threads are also this worker's own: a runaway job class can no
    longer starve the event loop's default executor, which the worker needs
    for its own reconnects.
    """
    THREADS.clear()
    ENTERED.clear()
    LEFT.clear()
    said: list[str] = []
    sink = logger.add(
        lambda _record, message: said.append(message),
        level="WARNING",
        format="{message}",
    )
    try:
        worker = await live_worker(job_threads=2)

        blockers = [
            await enqueue(
                db_pool,
                unique_queue,
                f"{THIS}.BlocksLongPastItsDeadlineJob",
                {"block": 5.0},
                {"timeout_seconds": 1, "on_timeout": "fail", "max_attempts": 5},
            )
            for _ in range(2)
        ]
        for job_id in blockers:
            row = await wait_for_job_state(
                db_pool, job_id, ("dead_lettered",), timeout=25
            )
            assert row["error_message"] == "Job timed out after 1s"
            assert row["result"] is None  # the thread's "blocked" never lands

        # both threads are still running, and they are OURS, not asyncio's
        assert sorted(THREADS) == sorted(blockers)
        assert all(
            name.startswith(f"jobs-job-{unique_queue}") for name in THREADS.values()
        ), THREADS
        assert worker.live_job_threads() == 2
        assert set(LEFT) == set()  # neither has finished its 5s of blocking

        # a job the worker is perfectly capable of running, but must not take
        held = await enqueue(db_pool, unique_queue, f"{THIS}.PromptJob", {"x": 21})
        refused_at = time.monotonic()
        for _ in range(10):
            await asyncio.sleep(0.15)
            state = await db_pool.query_val(
                "SELECT state FROM jorb WHERE id = $1", held
            )
            assert state == "queued", f"claimed at {time.monotonic() - refused_at:.2f}s"

        # ...and it says so, loudly, rather than going quiet
        refusals = [line for line in said if "NOT CLAIMING" in line]
        assert len(refusals) == 1, said
        assert f"{unique_queue}" in refusals[0]
        assert "2 abandoned job thread(s) fill this worker's pool of 2" in refusals[0]

        # the first abandoned thread finishes, the worker claims again
        row = await wait_for_job_state(db_pool, held, ("finished",), timeout=25)
        assert row["result"] == {"doubled": 42}
        assert row["error_count"] == 0

        freed = min(LEFT.values())
        waited = row["started_at"].timestamp() - row["created_at"].timestamp()
        assert waited >= 1.5, f"claimed after only {waited:.2f}s"
        assert time.monotonic() >= freed, "a thread must have finished first"
        assert worker.live_job_threads() <= 1

        resumed = [line for line in said if "Claiming again" in line]
        assert len(resumed) == 1, said
    finally:
        logger.remove(sink)
