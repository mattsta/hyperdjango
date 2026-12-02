"""A finished task is visible only after the queue has finished accounting for it.

# hyper-test: unit

Run: uv run hyper-test tasks_terminal_after_accounting

What was wrong
--------------
The worker published a task's terminal result (``handle.mark_done()`` under
``_results_lock``) and only afterwards did the queue's own bookkeeping: on a
permanent failure the dead letter was pushed after the result, on success the
per-owner pending count was released after it, and a retry that met a full
queue marked itself FAILED before writing its dead letter. ``handle.result()``
reads the results dict without waiting once the status is terminal, so a caller
woken by it could look in the dead letters and find nothing, or enqueue
its next task and be refused by its own per-owner limit for the task that had
just finished.

Separately, ``enqueue``'s per-owner limit rejection took ``_results_lock`` while
holding ``_owner_pending_lock``, while ``TaskHandle.cancel()`` takes
``_owner_pending_lock`` while holding ``_results_lock`` (the same lock object):
opposite orders, so a cancel racing a limit rejection could deadlock both
threads.

What this proves
----------------
Every failed task's dead letter is present the moment ``result()`` returns (200
tasks); every successful task's per-owner slot is released the moment
``result()`` returns, so enqueue → result → enqueue at a limit of 1 never
refuses (200 rounds); and 2000 cancels racing 2000 limit rejections on the same
user both finish.

Peak RSS: 60 MB measured — a few hundred tiny tasks.
"""

from __future__ import annotations

import contextlib
import threading

from hyperdjango.tasks import TaskOwnerLimitExceeded, TaskQueue
from hyperdjango.testkit import check, finish, override_setting, run_main

ROUNDS = 200
RACE_ITERATIONS = 2000
RESULT_TIMEOUT = 30.0
# The race threads each do RACE_ITERATIONS lock-only operations (no task ever
# runs: the single worker is parked). A deadlock never finishes; a healthy run
# finishes in well under a second.
RACE_JOIN_TIMEOUT = 120.0


def _fail() -> None:
    raise RuntimeError("permanent")


def _ok() -> int:
    return 1


def test_dead_letter_present_when_result_returns() -> None:
    missing = 0
    # The breaker would open after a handful of failures and refuse the rest;
    # this check needs every round to reach a worker and fail there: a
    # threshold past the rounds never opens it (0 is no spelling of "off").
    q = TaskQueue(workers=2, circuit_failure_threshold=ROUNDS * 2 + 1)
    q.start()
    try:
        for _ in range(ROUNDS):
            handle = q.enqueue(_fail, max_attempts=1)
            with contextlib.suppress(RuntimeError):
                handle.result(timeout=RESULT_TIMEOUT)
            ids = {dl.task_id for dl in q.dead_letters.peek(ROUNDS * 2)}
            if handle.task_id not in ids:
                missing += 1
    finally:
        q.stop()
    check(
        "every failed task's dead letter exists when result() returns",
        missing == 0,
        f"{missing}/{ROUNDS} results returned before their dead letter",
    )


def test_user_slot_released_when_result_returns() -> None:
    refused = 0
    with override_setting("TASK_MAX_PENDING_PER_OWNER", 1):
        q = TaskQueue(workers=2)
        q.start()
        try:
            for _ in range(ROUNDS):
                try:
                    handle = q.enqueue(_ok, owner="u1")
                except TaskOwnerLimitExceeded:
                    refused += 1
                    continue
                handle.result(timeout=RESULT_TIMEOUT)
            pending_after = q.get_owner_pending("u1")
        finally:
            q.stop()
    check(
        "enqueue after result() is never refused by the finished task",
        refused == 0,
        f"{refused}/{ROUNDS} enqueues refused",
    )
    check("no pending count left behind", pending_after == 0, str(pending_after))


def test_cancel_racing_limit_rejection_finishes() -> None:
    with override_setting("TASK_MAX_PENDING_PER_OWNER", 1):
        q = TaskQueue(workers=1)
        q.start()
        gate = threading.Event()
        # Park the only worker so enqueued tasks stay PENDING (cancellable).
        blocker = q.enqueue(gate.wait)
        errors: list[str] = []

        def canceller() -> None:
            for _ in range(RACE_ITERATIONS):
                try:
                    handle = q.enqueue(_ok, owner="u2")
                except TaskOwnerLimitExceeded:
                    continue
                handle.cancel()

        def rejecter() -> None:
            for _ in range(RACE_ITERATIONS):
                try:
                    q.enqueue(_ok, owner="u2").cancel()
                except TaskOwnerLimitExceeded:
                    pass
                # blind-except: a detector thread records any other error so the
                # check below reports it instead of the thread dying silently.
                except Exception as exc:
                    errors.append(repr(exc))

        threads = [
            threading.Thread(target=canceller),
            threading.Thread(target=rejecter),
        ]
        try:
            for t in threads:
                t.start()
            for t in threads:
                # timing-window: a deadlock never finishes; the bound only turns
                # a hang into a failure, and is far above a healthy run's time.
                t.join(timeout=RACE_JOIN_TIMEOUT)
            alive = [t for t in threads if t.is_alive()]
        finally:
            gate.set()
            blocker.result(timeout=RESULT_TIMEOUT)
            if not any(t.is_alive() for t in threads):
                q.stop()
    check(
        "cancel racing a per-owner limit rejection never deadlocks",
        not alive,
        f"{len(alive)} thread(s) still blocked",
    )
    check("no unexpected error in the race", not errors, "; ".join(errors[:3]))


def main() -> bool:
    test_dead_letter_present_when_result_returns()
    test_user_slot_released_when_result_returns()
    test_cancel_racing_limit_rejection_finishes()
    return finish()


if __name__ == "__main__":
    run_main(main)
