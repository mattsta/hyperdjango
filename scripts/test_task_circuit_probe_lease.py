#!/usr/bin/env python3
"""A half-open circuit's probe is a lease, handed back by every path that never runs it.

What was wrong: when a task function's circuit was half-open,
``TaskQueue._check_circuit`` gave the single recovery probe to the first
enqueue (``half_open_attempts = 1``) and only ``_record_circuit_success`` /
``_record_circuit_failure`` — i.e. the probe actually running — gave it back.
A probe refused AFTER the circuit check never runs: the per-owner pending limit
rejected it, the queue was full, the caller cancelled it or its transaction
rolled back. The probe stayed taken, and every later enqueue of that function
was refused "probe in progress" until the process restarted.

What the fix is: the probe is a lease held by the enqueued task's id, with an
expiry (``TASK_CIRCUIT_PROBE_LEASE_SECONDS``). The user-limit rejection, the full
queue, the full queue on a retry and ``cancel()`` (which the rollback path
calls) release it; a probe lost any other way is outlived by its lease.

This proves: after a probe refused by the per-owner limit, by a full queue, or
cancelled, the next enqueue of the function is admitted as the probe instead
of being refused; while a probe is held a second enqueue is refused; a lapsed
lease is taken by the next enqueue; a probe that runs and succeeds closes the
circuit.

Measured peak RSS: ~75 MB.

# hyper-test: unit
"""

import threading
import time

from hyperdjango.tasks import (
    CircuitBreakerState,
    CircuitState,
    TaskCircuitOpenError,
    TaskOwnerLimitExceeded,
    TaskQueue,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

RESULT_TIMEOUT = 10.0


def target() -> str:
    return "ok"


def open_circuit(q: TaskQueue) -> None:
    """Open ``target``'s circuit with its recovery time already passed."""
    with q._circuit_lock:
        q._circuit_breakers["target"] = CircuitBreakerState(
            state=CircuitState.OPEN,
            failure_count=5,
            opened_monotonic=time.monotonic() - 3600.0,
        )


def breaker(q: TaskQueue) -> CircuitBreakerState:
    return q.get_circuit_breaker("target")


def admitted(q: TaskQueue, **kwargs: object) -> bool:
    try:
        q.enqueue(target, **kwargs)
        return True
    except TaskCircuitOpenError:
        return False


def test_owner_limit_releases() -> None:
    print("\n── refused by the per-owner limit ──")
    with override_setting("TASK_MAX_PENDING_PER_OWNER", 1):
        q = TaskQueue(workers=1)
    gate = threading.Event()
    q.enqueue(gate.wait, owner="u")  # holds u's only slot (queue not started)
    open_circuit(q)
    try:
        q.enqueue(target, owner="u")
        check("the probe was refused by the user limit", False)
    except TaskOwnerLimitExceeded:
        check("the probe was refused by the user limit", True)
    cb = breaker(q)
    check(
        "the refused probe handed the lease back",
        cb.state == CircuitState.HALF_OPEN and cb.half_open_attempts == 0,
        repr(cb),
    )
    check("the next enqueue of the function is admitted", admitted(q, owner="v"))
    check("a second probe is refused while one is held", not admitted(q, owner="w"))
    gate.set()


def test_queue_full_releases() -> None:
    print("\n── refused by a full queue ──")
    q = TaskQueue(workers=1, max_queue_size=1)
    q.enqueue(time.sleep, 0)  # fills the queue (not started)
    open_circuit(q)
    handle = q.enqueue(target)
    check("the probe was refused by the full queue", handle.is_done(), handle.state())
    cb = breaker(q)
    check(
        "the refused probe handed the lease back",
        cb.half_open_attempts == 0 and cb.probe_task_id == "",
        repr(cb),
    )


def test_cancel_releases_and_lease_lapses() -> None:
    print("\n── cancelled, and lapsed ──")
    q = TaskQueue(workers=1)
    open_circuit(q)
    probe = q.enqueue(target)
    check("while it is held, the next enqueue is refused", not admitted(q))
    check("the probe is cancelled", probe.cancel())
    check("after the cancel, the next enqueue is the probe", admitted(q))
    check("and holds it", not admitted(q))
    with q._circuit_lock:
        q._circuit_breakers["target"].probe_until = time.monotonic() - 1.0
    check("a lapsed lease is taken by the next enqueue", admitted(q))


def test_probe_success_closes() -> None:
    print("\n── a probe that runs ──")
    q = TaskQueue(workers=1)
    open_circuit(q)
    q.start()
    try:
        handle = q.enqueue(target)
        check("the probe ran", handle.result(timeout=RESULT_TIMEOUT) == "ok")
        cb = breaker(q)
        check(
            "its success closed the circuit and cleared the lease",
            cb.state == CircuitState.CLOSED and cb.probe_task_id == "",
            repr(cb),
        )
        check("nothing is left holding a probe", q._probe_owners == {})
    finally:
        q.stop()


def main() -> bool:
    test_owner_limit_releases()
    test_queue_full_releases()
    test_cancel_releases_and_lease_lapses()
    test_probe_success_closes()
    return finish()


if __name__ == "__main__":
    run_main(main)
