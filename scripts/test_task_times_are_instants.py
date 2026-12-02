"""A task's ``*_at`` times are instants on the platform clock.

What was wrong: ``TaskInfo``/``TaskResult`` carried ``time.monotonic()``
readings in ``enqueued_at``, ``started_at`` and ``finished_at`` (and
``DeadLetter.failed_at``, ``CircuitBreakerState.opened_at``), documented as
"not wall-clock instants". ``services/task_queue`` served them as
``started_at``/``finished_at`` beside its own ``TaskLog.started_at`` (an ISO
instant), so a client rendered ``started_at: 81234.56`` as 1970-01-01.

What the fix is: every ``*_at`` is an aware UTC ``datetime`` read off
``hyperdjango.clock.utc_now``; the durations the queue measures (a task's
elapsed time, the circuit's failure window and recovery) stay on the monotonic
clock under ``*_monotonic`` names, off the wire.

This proves, with the platform clock moved forward a year: a finished task's
enqueue, start and finish are aware instants on the moved clock, in order; a
dead letter's ``failed_at`` and an opened circuit's ``opened_at`` are too.

Measured peak RSS: ~150 MB.

# hyper-test: unit
"""

from datetime import timedelta

from hyperdjango.clock import utc_now
from hyperdjango.tasks import TaskQueue, TaskState
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import shifted_wall_clock

YEAR = timedelta(days=366)


def add(a: int, b: int) -> int:
    return a + b


def explode() -> None:
    raise ValueError("boom")


def main() -> bool:
    real = utc_now()
    queue = TaskQueue(workers=1, max_queue_size=10, circuit_failure_threshold=1)
    queue.start()
    try:
        with shifted_wall_clock() as clock:
            clock.advance(YEAR)
            handle = queue.enqueue(add, 2, 3, tenant=None)
            info = queue.wait(handle.task_id, timeout=30)
            check("the task finished", info.state is TaskState.FINISHED, repr(info))
            stamps = (info.enqueued_at, info.started_at, info.finished_at)
            check(
                "enqueued/started/finished are aware instants",
                all(s is not None and s.tzinfo is not None for s in stamps),
                repr(stamps),
            )
            check(
                "on the moved platform clock, a year past real time",
                all(s is not None and s - real >= YEAR for s in stamps),
                repr(stamps),
            )
            check(
                "in order",
                info.started_at is not None
                and info.finished_at is not None
                and info.enqueued_at <= info.started_at <= info.finished_at,
            )
            failed = queue.enqueue(explode, tenant=None, max_attempts=1)
            queue.wait(failed.task_id, timeout=30)
            letters = queue.dead_letters.peek(10)
            check(
                "a dead letter's failed_at is an instant on the moved clock",
                bool(letters)
                and letters[-1].failed_at.tzinfo is not None
                and letters[-1].failed_at - real >= YEAR,
                repr(letters[-1].failed_at if letters else None),
            )
            breaker = queue.get_all_circuit_breakers().get("explode")
            check(
                "an opened circuit's opened_at is an instant on the moved clock",
                breaker is not None
                and breaker.opened_at is not None
                and breaker.opened_at - real >= YEAR,
                repr(breaker),
            )
    finally:
        queue.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
