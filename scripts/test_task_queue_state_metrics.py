"""
The task queue reports its state, not just its throughput.

# hyper-test: unit

What was wrong
--------------
The queue exported four counters — enqueued, processed, failed, retried — and
nothing else. Those are rates, so an operator could see that enqueue was
outrunning processing and could not see why. "The emails stopped going out"
had four candidate explanations with four different fixes: the queue is full
and rejecting, a circuit breaker opened for that one function, the messages
became dead letters, or the worker threads died. The evidence for
every one of them sat in a Python object with no reader outside one demo
service: ``self._queue.qsize()``, ``dead_letters.size``, the breaker dict, and
a list of Thread objects that nothing ever asked ``is_alive()``.

Rejections were worse than invisible: an enqueue refused for a full queue, a
per-owner quota or an open breaker was not counted at all, so the three could
not even be told apart in aggregate.

What this proves
----------------
* Queue depth is exported, split by priority, so a backlog made of
  low-priority work is distinguishable from one holding up critical work.
* The dead letters' count is exported, and a dead-lettered task is also
  counted per function — the counter survives the eviction of the letter,
  which the bounded queue will eventually do.
* Worker threads are counted alive against started.
* An open circuit breaker is counted.
* Each of the three rejection causes moves its own labelled counter.
* A stopped queue stops contributing, rather than freezing its last values in
  the gauges where they read as a live queue that went quiet.

Reverting any single bump or sampler line leaves that number at zero and fails
its own check.
"""

from hyperdjango.conf import DEFAULTS
from hyperdjango.tasks import (
    CircuitState,
    TaskCircuitOpenError,
    TaskMessage,
    TaskOwnerLimitExceeded,
    TaskPriority,
    TaskQueue,
    _sample_task_queue_gauges,
)
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

#: The task queue's label in the dead-letter family.
TASKS: dict[str, str] = {"subsystem": "tasks"}


def _value(name: str, labels: dict[str, str] | None = None) -> float:
    text = collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if not line or line.startswith("#") or not line.startswith(name):
            continue
        head, _, value_str = line.rpartition(" ")
        try:
            parsed = float(value_str)
        except ValueError:
            continue
        if labels is None:
            if head == name:
                return parsed
            continue
        if not head.startswith(name + "{") or not head.endswith("}"):
            continue
        parts: dict[str, str] = {}
        for kv in head[len(name) + 1 : -1].split(","):
            if "=" not in kv:
                continue
            key, raw = kv.split("=", 1)
            parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            return parsed
    return 0.0


def _depth_at(priority: str) -> float:
    """Waiting tasks at one priority, from the labelled depth family."""
    return _value("hyperdjango_tasks_queue_depth_by_priority", {"priority": priority})


def _noop() -> None:
    return None


def _other() -> None:
    return None


def _idle_queue(max_queue_size: int = 100) -> TaskQueue:
    """A registered queue with no workers, so what is enqueued stays enqueued.

    Zero workers is the only way to observe depth deterministically: with a
    worker running, the task is gone before the sampler sees it.
    """
    q = TaskQueue(workers=0, max_queue_size=max_queue_size)
    q.start()
    return q


def _check_depth_and_priority() -> None:
    q = _idle_queue()
    try:
        q.enqueue(_noop, priority=TaskPriority.CRITICAL)
        q.enqueue(_noop, priority=TaskPriority.LOW)
        q.enqueue(_noop, priority=TaskPriority.LOW)
        _drive_sampler()
        check(
            "queue depth is exported",
            _value("hyperdjango_tasks_queue_depth") == 3,
            f"got {_value('hyperdjango_tasks_queue_depth')}",
        )
        check(
            "depth is split by priority (low)",
            _depth_at("low") == 2,
            f"got {_depth_at('low')}",
        )
        check(
            "depth is split by priority (critical)",
            _depth_at("critical") == 1,
            f"got {_depth_at('critical')}",
        )
        check(
            "a priority with nothing waiting reports zero",
            _depth_at("high") == 0,
            f"got {_depth_at('high')}",
        )
    finally:
        q.stop(drain=False)

    # A stopped queue must stop contributing; otherwise its last depth sits in
    # the gauge looking like a live queue that went quiet.
    _drive_sampler()
    check(
        "a stopped queue no longer contributes depth",
        _value("hyperdjango_tasks_queue_depth") == 0,
        f"got {_value('hyperdjango_tasks_queue_depth')}",
    )


def _drive_sampler() -> None:
    """Drive the sampler the way the drain worker does."""
    _sample_task_queue_gauges()


def _check_dead_letters() -> None:
    q = _idle_queue()
    try:
        before = _value("hyperdjango_dead_letters_total", TASKS)
        msg = TaskMessage(
            func=_noop,
            args=(),
            kwargs={},
            task_id="dl-1",
            priority=TaskPriority.NORMAL,
            max_attempts=1,
        )
        q._dead_letter(msg, "boom")
        check(
            "a dead-lettered task is counted in the platform's dead-letter family",
            _value("hyperdjango_dead_letters_total", TASKS) == before + 1,
            f"{before} -> {_value('hyperdjango_dead_letters_total', TASKS)}",
        )
        _drive_sampler()
        check(
            "the dead letters held are exported as the tasks backlog",
            _value("hyperdjango_dead_letters", TASKS) == 1,
            f"got {_value('hyperdjango_dead_letters', TASKS)}",
        )
    finally:
        q.stop(drain=False)


def _check_workers() -> None:
    q = TaskQueue(workers=2, max_queue_size=10)
    q.start()
    try:
        _drive_sampler()
        check(
            "started workers are exported",
            _value("hyperdjango_tasks_workers_total") == 2,
            f"got {_value('hyperdjango_tasks_workers_total')}",
        )
        check(
            "live workers are exported",
            _value("hyperdjango_tasks_workers_live") == 2,
            f"got {_value('hyperdjango_tasks_workers_live')}",
        )
    finally:
        q.stop(drain=False)


def _check_circuits() -> None:
    q = _idle_queue()
    try:
        threshold = q._circuit_failure_threshold
        for _ in range(threshold):
            q._record_circuit_failure("_noop")
        breaker = q.get_circuit_breaker("_noop")
        check(
            "the breaker actually opened",
            breaker is not None and breaker.state != CircuitState.CLOSED,
            repr(breaker),
        )
        _drive_sampler()
        check(
            "an open circuit breaker is exported",
            _value("hyperdjango_tasks_circuits_open") == 1,
            f"got {_value('hyperdjango_tasks_circuits_open')}",
        )

        # And the enqueue it refuses is counted under its own cause.
        before = _value("hyperdjango_tasks_rejected_total", {"reason": "circuit_open"})
        refused = False
        try:
            q.enqueue(_noop)
        except TaskCircuitOpenError:
            refused = True
        check("an open breaker still refuses the enqueue", refused)
        check(
            "a breaker refusal is counted as circuit_open",
            _value("hyperdjango_tasks_rejected_total", {"reason": "circuit_open"})
            == before + 1,
        )
    finally:
        q.stop(drain=False)


def _check_queue_full() -> None:
    q = _idle_queue(max_queue_size=1)
    try:
        before = _value("hyperdjango_tasks_rejected_total", {"reason": "queue_full"})
        q.enqueue(_other)
        handle = q.enqueue(_other)
        check("a rejected enqueue still returns a handle", handle is not None)
        check(
            "a full queue is counted as queue_full",
            _value("hyperdjango_tasks_rejected_total", {"reason": "queue_full"})
            == before + 1,
            f"{before} -> "
            f"{_value('hyperdjango_tasks_rejected_total', {'reason': 'queue_full'})}",
        )
    finally:
        q.stop(drain=False)


def _check_owner_limit() -> None:
    DEFAULTS["TASK_MAX_PENDING_PER_OWNER"] = 1
    q = _idle_queue()
    try:
        before = _value("hyperdjango_tasks_rejected_total", {"reason": "owner_limit"})
        q.enqueue(_other, owner="u-1")
        refused = False
        try:
            q.enqueue(_other, owner="u-1")
        except TaskOwnerLimitExceeded:
            refused = True
        check("the per-owner quota still refuses", refused)
        check(
            "a quota refusal is counted as owner_limit",
            _value("hyperdjango_tasks_rejected_total", {"reason": "owner_limit"})
            == before + 1,
            f"{before} -> "
            f"{_value('hyperdjango_tasks_rejected_total', {'reason': 'owner_limit'})}",
        )
    finally:
        q.stop(drain=False)
        DEFAULTS["TASK_MAX_PENDING_PER_OWNER"] = None


def main() -> bool:
    enable()
    try:
        _check_depth_and_priority()
        _check_dead_letters()
        _check_workers()
        _check_circuits()
        _check_queue_full()
        _check_owner_limit()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
