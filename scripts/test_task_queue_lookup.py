"""The task queue answers "which task, whose, how did it end" publicly, and cancels only for its owner or staff.

# hyper-test: unit

Run: uv run hyper-test task_queue_lookup

What was wrong
--------------
``TaskQueue`` published no lookup of a task by id: a caller holding only the id
(an HTTP route) had to read ``_results``/``_handles`` under ``_results_lock``,
per-owner pending counts from ``_owner_pending``, the circuit settings from
three private attributes, and the scheduler's entries from ``_entries``. The
task queue showcase did exactly that, and with nothing on a task saying whose
it was, its state, result and cancel routes checked that somebody was signed
in and nothing more: any account could read another's task results and cancel
its work by id.

What this proves
----------------
``get(task_id)`` returns a ``TaskInfo`` — the function's name, the owner it was
enqueued for, its state, attempts and enqueue time, and its result or error
only once finished — and None for an id the queue does not know.
``TaskInfo.visible_to`` admits the owner and staff and nobody else: not another
account, not an anonymous caller, and nobody but staff for a task enqueued
without an owner. ``cancel(task_id, by=)`` refuses another account by name
(``TaskAccessRefused``) and leaves the task pending, cancels for the owner and
for staff, and raises ``TaskNotFound`` for an unknown id. ``wait`` returns the
finished task with its result, or a failed one with its error, rather than
raising. ``pending_by_owner``, ``max_pending_per_owner`` and ``circuit_policy``
report what the queue runs with, and ``TaskScheduler.entries()`` lists each
schedule with its task's name.

Measured peak RSS: the file finishes in about a second, before the runner's
sampler takes a sample. One interpreter and one short-lived worker thread.
"""

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.tasks import (  # noqa: E402
    TaskAccessRefused,
    TaskDecorator,
    TaskNotFound,
    TaskQueue,
    TaskScheduler,
    TaskState,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
)


@dataclass(frozen=True, slots=True)
class Caller:
    id: int | None
    is_staff: bool = False


OWNER = Caller(7)
OTHER = Caller(8)
STAFF = Caller(1, is_staff=True)
ANONYMOUS = Caller(None)


def add(a: int, b: int) -> int:
    return a + b


def explode() -> None:
    raise ValueError("boom")


def _refusal_names(fn, exc_type) -> str:
    try:
        fn()
    except exc_type as exc:
        return str(exc)
    return ""


def test_lookup_and_ownership() -> None:
    print("\n── lookup and ownership (workers not started: tasks stay pending) ──")
    # Per-owner pending counts are kept only while a limit is set.
    with override_setting("TASK_MAX_PENDING_PER_OWNER", 5):
        queue = TaskQueue(workers=1, max_queue_size=100)
    handle = queue.enqueue(add, 2, 3, owner="7", tenant=None)
    info = queue.get(handle.task_id)
    check(
        "get() names the task, its owner and its state",
        info is not None
        and info.name == "add"
        and info.owner == "7"
        and info.state is TaskState.QUEUED
        and info.enqueued_at.tzinfo is not None
        and info.result is None
        and not info.is_done,
        repr(info),
    )
    check("get() of an unknown id is None", queue.get("no-such-task") is None)
    check(
        "the owner and staff see it; another account and anonymous do not",
        info is not None
        and info.visible_to(OWNER)
        and info.visible_to(STAFF)
        and not info.visible_to(OTHER)
        and not info.visible_to(ANONYMOUS)
        and not info.visible_to(None),
    )
    orphan = queue.enqueue(add, 1, 1, tenant=None)
    orphan_info = queue.get(orphan.task_id)
    check(
        "a task with no owner is staff's alone",
        orphan_info is not None
        and not orphan_info.visible_to(OWNER)
        and orphan_info.visible_to(STAFF),
    )
    check(
        "the owner's pending task is counted per user",
        queue.pending_by_owner() == {"7": 1} and queue.max_pending_per_owner == 5,
        repr(queue.pending_by_owner()),
    )

    message = _refusal_names(
        lambda: queue.cancel(handle.task_id, by=OTHER), TaskAccessRefused
    )
    check(
        "another account's cancel is refused by name",
        handle.task_id in message and "owner" in message,
        message,
    )
    still = queue.get(handle.task_id)
    check(
        "and the task is still pending",
        still is not None and still.state is TaskState.QUEUED,
    )
    message = _refusal_names(
        lambda: queue.cancel("no-such-task", by=STAFF), TaskNotFound
    )
    check("cancel of an unknown id raises TaskNotFound", "no-such-task" in message)
    check("the owner cancels it", queue.cancel(handle.task_id, by=OWNER) is True)
    cancelled = queue.get(handle.task_id)
    check(
        "it reads back cancelled, and the owner's pending count is released",
        cancelled is not None
        and cancelled.state is TaskState.CANCELLED
        and cancelled.is_done
        and queue.pending_by_owner() == {},
        repr((cancelled, queue.pending_by_owner())),
    )
    check("staff cancels an unowned task", queue.cancel(orphan.task_id, by=STAFF))
    policy = queue.circuit_policy
    check(
        "circuit_policy reports the queue's settings",
        policy.failure_threshold >= 0
        and policy.recovery_seconds > 0
        and policy.failure_window_seconds > 0,
        repr(policy),
    )


def test_wait_returns_the_finished_task() -> None:
    print("\n── wait() ──")
    queue = TaskQueue(workers=1, max_queue_size=100)
    queue.start()
    try:
        ok = queue.enqueue(add, 20, 22, owner="7", tenant=None)
        done = queue.wait(ok.task_id, timeout=10.0)
        check(
            "a finished task carries its result",
            done.state is TaskState.FINISHED and done.result == 42 and done.is_done,
            repr(done),
        )
        bad = queue.enqueue(explode, owner="7", tenant=None, max_attempts=1)
        failed = queue.wait(bad.task_id, timeout=10.0)
        check(
            "a failed task is returned with its error, not raised",
            failed.state is TaskState.DEAD_LETTERED
            and failed.error is not None
            and "boom" in failed.error
            and failed.result is None,
            repr(failed),
        )
        message = _refusal_names(lambda: queue.wait("no-such-task"), TaskNotFound)
        check("wait() of an unknown id raises TaskNotFound", "no-such-task" in message)
    finally:
        queue.stop(drain=False)


def test_scheduler_entries() -> None:
    print("\n── TaskScheduler.entries() ──")
    queue = TaskQueue(workers=1, max_queue_size=100)
    scheduler = TaskScheduler(queue)
    job = TaskDecorator(add, task_queue=queue)
    sid = scheduler.add(job, every_seconds=300, args=(1, 2), tenant=None)
    entries = scheduler.entries()
    check(
        "each schedule is listed with its task's name and timing",
        len(entries) == 1
        and entries[0].schedule_id == sid
        and entries[0].task_name == "add"
        and entries[0].every_seconds == 300
        and entries[0].cron is None
        and entries[0].enabled,
        repr(entries),
    )
    check("count agrees", scheduler.count == 1)


def main() -> bool:
    test_lookup_and_ownership()
    test_wait_returns_the_finished_task()
    test_scheduler_entries()
    return finish()


if __name__ == "__main__":
    run_main(main)
