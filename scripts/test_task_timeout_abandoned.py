#!/usr/bin/env python3
"""A timed-out synchronous task still running is never retried beside itself.

What was wrong: a sync task with a ``timeout`` runs on a pool thread, and
``future.result(timeout=)`` raising does not stop that thread — Python cannot.
The worker treated the timeout like any failure and, with retries left,
scheduled the next attempt while the first was still executing: two copies of
the task ran at once and its side effects happened twice.

What the fix is: past the timeout the task is asked to stop
(``task_stop_requested()`` turns true) and given ``TASK_TIMEOUT_STOP_GRACE_SECONDS``.
A task that ends inside the grace is an ordinary timeout and its retry policy
applies — the retry runs after it, not beside it. One still running after the
grace is abandoned: counted, reported as ``TaskTimeoutError(abandoned=True)``
("abandoned still running"), and retried only when declared
``idempotent=True``. A timed task still waiting for a pool thread is cancelled
outright — it never started.

This proves: an abandoned non-idempotent task fails with "abandoned" after
exactly one execution and no retry, even with retries left; an abandoned
idempotent task is retried; a task that polls ``task_stop_requested`` stops
and is retried by its policy; ``task_stop_requested`` is False outside a
timed task.

Measured peak RSS: ~75 MB.

# hyper-test: unit
"""

import threading
import time
from dataclasses import dataclass, field

from hyperdjango.tasks import TaskQueue, task_stop_requested
from hyperdjango.testkit import check, finish, override_setting, run_main

RESULT_TIMEOUT = 20.0
STUCK_SECONDS = 1.5


@dataclass(slots=True)
class Calls:
    count: int = 0
    finished: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def stuck(self) -> str:
        """Ignores the stop request."""
        with self.lock:
            self.count += 1
        time.sleep(STUCK_SECONDS)
        with self.lock:
            self.finished += 1
        return "late"

    def cooperative(self) -> str:
        with self.lock:
            self.count += 1
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if task_stop_requested():
                return "stopped"
            time.sleep(0.01)
        return "finished"


def run_to_end(q: TaskQueue, func, **kwargs) -> str:
    handle = q.enqueue(
        func, timeout_seconds=0.2, retry_delay_seconds=0.0, max_attempts=3, **kwargs
    )
    try:
        handle.result(timeout=RESULT_TIMEOUT)
        return "succeeded"
    except RuntimeError as exc:
        return str(exc)


def main() -> bool:
    check(
        "task_stop_requested is False outside a timed task", not task_stop_requested()
    )
    # The grace is read when a timeout happens, so it stays overridden for the run.
    with override_setting("TASK_TIMEOUT_STOP_GRACE_SECONDS", 0.1):
        return run()


def run() -> bool:
    q = TaskQueue(workers=4)
    q.start()
    try:
        print("\n── abandoned, not idempotent ──")
        calls = Calls()
        # Declared non-idempotent: idempotent is the default (both queues').
        outcome = run_to_end(q, calls.stuck, idempotent=False)
        check("it failed as abandoned", "abandoned" in outcome, outcome)
        deadline = time.monotonic() + RESULT_TIMEOUT
        while calls.finished < calls.count and time.monotonic() < deadline:
            time.sleep(0.05)
        check("it ran exactly once — no retry beside it", calls.count == 1, calls.count)
        check("no retry was scheduled", q.stats.retried == 0, q.stats.retried)

        print("\n── abandoned, idempotent ──")
        idem = Calls()
        retried_before = q.stats.retried
        outcome = run_to_end(q, idem.stuck, idempotent=True)
        check("it failed after its retries", "abandoned" in outcome, outcome)
        # Retried: both retries were scheduled. How many of the three attempts
        # RAN depends on whether a timed-task thread started each inside its
        # 0.2 s timeout -- one that did not is cancelled without running (the
        # queue's documented behaviour when the pool is slow to start work, as
        # under a loaded host) -- so the executions are bounded, not counted.
        retried = q.stats.retried - retried_before
        check("it was retried", retried == 2, retried)
        check(
            "and no attempt ran more than once (at most three ran)",
            1 <= idem.count <= 3,
            idem.count,
        )

        print("\n── stops when asked ──")
        coop = Calls()
        outcome = run_to_end(q, coop.cooperative)
        check("it is a timeout, not abandoned", "abandoned" not in outcome, outcome)
        check("its retry policy applied", coop.count == 3, coop.count)
    finally:
        q.stop(drain=False)
    return finish()


if __name__ == "__main__":
    run_main(main)
