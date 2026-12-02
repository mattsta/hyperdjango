"""A dead letter replays on the queue that owns it, as it was asked to run.

# hyper-test: unit

Run: uv run hyper-test tasks_dlq_replay_owner

What was wrong
--------------
``TaskDeadLetters.replay`` enqueued every replay into the module's global
``_task_queue``, whatever queue the letter came from, and passed only the
function, its arguments and its tenant. A custom ``TaskQueue``'s letter
therefore landed in a different queue — one an application using its own queue
never starts — so the replay never ran and the handle's ``result()`` blocked
until its timeout. And the replay was a different task: default priority, no
retries (so one transient failure dead-lettered it again), no ``retry_on``
filter, no timeout, none of the caller's ``on_success`` / ``on_failure`` /
``on_retry`` hooks, and no user to count against the per-owner pending limit.

What this proves
----------------
With the global queue never started, a letter from a custom queue replays on
that queue and its result arrives. The letter records the policy the task was
enqueued with, and the replay applies it: it retries on the recorded exception
type (one failure then success, where the default policy would dead-letter it
again) with the recorded hooks firing; it runs ahead of an already-queued
NORMAL task on a single worker because it was enqueued HIGH; it is cut off by
the recorded timeout; and it counts against the recorded user, so a user at the
pending limit gets ``TaskOwnerLimitExceeded`` — and the letter stays in the queue
rather than being lost with the refused replay.

Peak RSS: 83 MB measured — a handful of tasks on small queues.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from hyperdjango.tasks import (
    TaskOwnerLimitExceeded,
    TaskPolicy,
    TaskPriority,
    TaskQueue,
    _task_queue,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

RESULT_TIMEOUT = 10.0


@dataclass(slots=True)
class Flaky:
    """A task whose outcome the test scripts: each call pops the next outcome."""

    outcomes: list[str]
    calls: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def run(self, tag: str) -> str:
        with self.lock:
            outcome = self.outcomes.pop(0)
            self.calls.append(tag)
        if outcome == "fail":
            raise ValueError(f"transient failure of {tag}")
        if outcome == "stall":
            time.sleep(1.0)
        return f"done {tag}"


@dataclass(slots=True)
class Hooks:
    """Records every hook call."""

    successes: list[object] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    retries: list[int] = field(default_factory=list)
    failed: threading.Event = field(default_factory=threading.Event)
    succeeded: threading.Event = field(default_factory=threading.Event)

    def on_success(self, result: object) -> None:
        self.successes.append(result)
        self.succeeded.set()

    def on_failure(self, exc: BaseException) -> None:
        self.failures.append(str(exc))
        self.failed.set()

    def on_retry(self, exc: BaseException, attempt: int) -> None:
        self.retries.append(attempt)


def _letter_for(q: TaskQueue, task_id: str):
    return next((dl for dl in q.dead_letters.peek(100) if dl.task_id == task_id), None)


def _dead_letter(q: TaskQueue, handle) -> None:
    try:
        handle.result(timeout=RESULT_TIMEOUT)
    except RuntimeError:
        return
    check("the first run failed permanently", False, "it succeeded")


def test_replay_runs_on_owner_with_policy() -> None:
    q = TaskQueue(workers=2)
    q.start()
    try:
        # Fails twice (first attempt + its one retry) → dead letter; the replay
        # fails once, retries, then succeeds.
        flaky = Flaky(outcomes=["fail", "fail", "fail", "ok"])
        hooks = Hooks()
        handle = q.enqueue(
            flaky.run,
            "first",
            priority=TaskPriority.HIGH,
            max_attempts=2,
            retry_delay_seconds=0.01,
            retry_backoff=1.0,
            retry_on=(ValueError,),
            on_success=hooks.on_success,
            on_failure=hooks.on_failure,
            on_retry=hooks.on_retry,
            timeout_seconds=5.0,
            owner="u1",
            tenant=None,
        )
        _dead_letter(q, handle)
        check("on_failure fired for the first run", hooks.failed.wait(RESULT_TIMEOUT))
        letter = _letter_for(q, handle.task_id)
        check("the failed task is in its own queue's dead letters", letter is not None)
        if letter is None:
            return
        check(
            "the global queue's dead letters does not hold it",
            _letter_for(_task_queue, handle.task_id) is None,
        )
        check(
            "the letter records the enqueued policy",
            letter.policy
            == TaskPolicy(
                priority=TaskPriority.HIGH,
                max_attempts=2,
                retry_delay_seconds=0.01,
                retry_backoff=1.0,
                retry_on=(ValueError,),
                on_success=hooks.on_success,
                on_failure=hooks.on_failure,
                on_retry=hooks.on_retry,
                timeout_seconds=5.0,
                owner="u1",
            ),
            repr(letter.policy),
        )
        check("the letter records the function", letter.func == flaky.run)

        check(
            "the global queue is not running",
            not _task_queue.stats.queue_running,
        )
        retries_before = len(hooks.retries)
        replay = q.dead_letters.replay(handle.task_id)
        check("the replay was enqueued", replay is not None)
        if replay is None:
            return
        check(
            "the letter left the dead letters", _letter_for(q, handle.task_id) is None
        )
        try:
            result = replay.result(timeout=RESULT_TIMEOUT)
        except (RuntimeError, TimeoutError) as exc:
            result = exc
        check(
            "the replay ran on the owning queue and retried past one failure",
            result == "done first",
            repr(result),
        )
        check(
            "the replay's retry fired the recorded on_retry hook",
            hooks.retries[retries_before:] == [1],
            repr(hooks.retries),
        )
        check(
            "the replay's success fired the recorded on_success hook",
            hooks.succeeded.wait(RESULT_TIMEOUT) and hooks.successes == ["done first"],
            repr(hooks.successes),
        )
    finally:
        q.stop()


def test_replay_keeps_priority() -> None:
    q = TaskQueue(workers=1)
    q.start()
    try:
        flaky = Flaky(outcomes=["fail", "ok", "ok"])
        handle = q.enqueue(
            flaky.run, "urgent", priority=TaskPriority.HIGH, max_attempts=1
        )
        _dead_letter(q, handle)

        gate = threading.Event()
        started = threading.Event()

        def blocker() -> None:
            started.set()
            gate.wait(RESULT_TIMEOUT)

        q.enqueue(blocker)
        check("the single worker is busy", started.wait(RESULT_TIMEOUT))
        normal = q.enqueue(flaky.run, "normal")
        replay = q.dead_letters.replay(handle.task_id)
        gate.set()
        if replay is None:
            check("the replay was enqueued", False)
            return
        replay.result(timeout=RESULT_TIMEOUT)
        normal.result(timeout=RESULT_TIMEOUT)
        check(
            "the HIGH replay ran ahead of a NORMAL task queued before it",
            flaky.calls == ["urgent", "urgent", "normal"],
            repr(flaky.calls),
        )
    finally:
        q.stop()


def test_replay_keeps_timeout() -> None:
    q = TaskQueue(workers=1)
    q.start()
    try:
        flaky = Flaky(outcomes=["fail", "stall"])
        handle = q.enqueue(flaky.run, "slow", timeout_seconds=0.2, max_attempts=1)
        _dead_letter(q, handle)
        replay = q.dead_letters.replay(handle.task_id)
        if replay is None:
            check("the replay was enqueued", False)
            return
        try:
            outcome: object = replay.result(timeout=RESULT_TIMEOUT)
        except RuntimeError as exc:
            outcome = exc
        check(
            "the replay is cut off by the recorded timeout",
            isinstance(outcome, RuntimeError) and "timed out" in str(outcome),
            repr(outcome),
        )
    finally:
        q.stop()


def test_replay_counts_against_user_and_keeps_refused_letter() -> None:
    with override_setting("TASK_MAX_PENDING_PER_OWNER", 1):
        q = TaskQueue(workers=1)
    q.start()
    try:
        flaky = Flaky(outcomes=["fail"])
        handle = q.enqueue(flaky.run, "mine", owner="u2", max_attempts=1)
        _dead_letter(q, handle)

        gate = threading.Event()
        started = threading.Event()

        def blocker() -> None:
            started.set()
            gate.wait(RESULT_TIMEOUT)

        held = q.enqueue(blocker, owner="u2")
        check("u2's pending slot is taken", started.wait(RESULT_TIMEOUT))
        try:
            refused: BaseException | None = None
            q.dead_letters.replay(handle.task_id)
        except TaskOwnerLimitExceeded as exc:
            refused = exc
        finally:
            gate.set()
        check(
            "the replay counts against the recorded user and is refused at the limit",
            isinstance(refused, TaskOwnerLimitExceeded),
            repr(refused),
        )
        check(
            "a refused replay leaves the letter in the dead letters",
            _letter_for(q, handle.task_id) is not None,
        )
        held.result(timeout=RESULT_TIMEOUT)
        flaky.outcomes.append("ok")
        replay = q.dead_letters.replay(handle.task_id)
        check(
            "once the user is under the limit the kept letter replays",
            replay is not None and replay.result(timeout=RESULT_TIMEOUT) == "done mine",
        )
    finally:
        q.stop()


def main() -> bool:
    test_replay_runs_on_owner_with_policy()
    test_replay_keeps_priority()
    test_replay_keeps_timeout()
    test_replay_counts_against_user_and_keeps_refused_letter()
    return finish()


if __name__ == "__main__":
    run_main(main)
