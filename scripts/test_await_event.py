"""Tests for ``hyperdjango.testkit.await_event`` and the gate that requires it.

A test that waits a FIXED number of seconds for another thread to reach a
checkpoint, then fails when the window expires, is making a claim about how
fast the machine is. Inside a parallel suite that claim is regularly wrong, and
the resulting failure names the platform rather than the contention that caused
it. The suite already bans the sleep-then-assert spelling of this; the
wait-then-raise spelling was going uncaught.

What these tests pin down:

1. ``await_event`` returns as soon as the event fires, however long that took.
2. It fails IMMEDIATELY — not at a ceiling — when the thread that would have
   fired the event has exited without doing so. That is the converging part:
   the answer is definitively NO, so there is nothing left to wait for.
3. A thread that sets the event as it exits still counts as a success; the
   liveness check cannot lose that race.
4. Its last-resort ceiling is DERIVED from the per-file budget the runner
   publishes, not written as a literal, so a machine given more room waits
   longer and a starved one still reports before the runner's own timeout.
5. The failure message names the checkpoint, the elapsed time, the ceiling and
   the load average — enough to tell a wedge from a starvation.
6. The audit gate flags a negated wait feeding a raise, and an asserted wait,
   whenever the duration is a literal; it leaves a polling loop and a
   ``# timing-window``-annotated bounded negative alone, and reports the new
   shape under its own reason.

The example sources below interpolate their durations rather than writing them
inline, so this file does not trip its own rule while demonstrating it.

Usage:
    uv run hyper-test await_event
"""

# hyper-test: unit
# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

import os
import pathlib
import sys
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import check_timing_assertions as gate  # noqa: E402

from hyperdjango.testkit import (  # noqa: E402
    EventNeverSignalled,
    await_event,
    check,
    event_wait_ceiling,
    finish,
    run_main,
)
from hyperdjango.testkit.dbsetup import (  # noqa: E402
    FILE_BUDGET_ENV,
    SOLO_FILE_BUDGET_S,
)
from hyperdjango.testkit.determinism import (  # noqa: E402
    EVENT_BUDGET_SHARE,
    MAX_EVENT_WAIT_S,
)


def test_returns_when_the_event_fires() -> None:
    print("\n=== it returns as soon as the event fires ===")
    event = threading.Event()
    thread = threading.Thread(target=event.set)
    thread.start()
    await_event(event, "the event never fired", producer=thread)
    check("the wait returned without raising", event.is_set())
    thread.join()

    # No producer: the same convergence, just without the early NO.
    other = threading.Event()
    other.set()
    await_event(other, "an already-set event")
    check("an already-set event returns immediately", True)


def test_a_dead_producer_fails_at_once() -> None:
    print("\n=== a producer that exited without signalling fails at once ===")
    event = threading.Event()
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()  # it is provably gone, and it never set the event

    failure = None
    try:
        await_event(event, "the checkpoint was never reached", producer=thread)
    except EventNeverSignalled as exc:
        failure = exc

    check("it raises EventNeverSignalled", failure is not None, str(failure))
    # The whole point: this is decided by the producer's state, not by a clock
    # — and which of the two decided it is in the answer. Only the liveness
    # arm says the thread exited; waiting out the ceiling says otherwise.
    check(
        "it says the thread exited without signalling (the producer's state "
        "decided, not the ceiling)",
        failure is not None and "exited" in str(failure),
        str(failure),
    )
    check("it names the checkpoint", "checkpoint" in str(failure), str(failure))


def test_a_producer_that_signals_as_it_exits_still_wins() -> None:
    print("\n=== signalling on the way out is still a success ===")
    # The liveness check must not beat the event to the punch: a thread that
    # sets the event as its last act is a SUCCESS, and a race here would turn
    # every correctly-finishing producer into a random failure.
    for attempt in range(200):
        event = threading.Event()
        thread = threading.Thread(target=event.set)
        thread.start()
        try:
            await_event(event, "set-on-exit", producer=thread)
        except EventNeverSignalled as exc:
            check(
                f"set-on-exit never loses the race (attempt {attempt})", False, str(exc)
            )
            thread.join()
            return
        thread.join()
    check("set-on-exit never loses the race over 200 attempts", True)


def test_ceiling_is_derived_from_the_file_budget() -> None:
    print("\n=== the ceiling comes from the runner's budget, not a literal ===")

    saved = os.environ.get(FILE_BUDGET_ENV)
    try:
        os.environ[FILE_BUDGET_ENV] = "100"
        check(
            "a 100s budget yields its configured share",
            abs(event_wait_ceiling() - 100 * EVENT_BUDGET_SHARE) < 1e-6,
            f"got {event_wait_ceiling()}",
        )
        os.environ[FILE_BUDGET_ENV] = "100000"
        check(
            "an enormous budget is still capped",
            event_wait_ceiling() == MAX_EVENT_WAIT_S,
            f"got {event_wait_ceiling()}",
        )
        os.environ[FILE_BUDGET_ENV] = "not-a-number"
        check(
            "a malformed budget falls back to the solo default",
            abs(event_wait_ceiling() - SOLO_FILE_BUDGET_S * EVENT_BUDGET_SHARE) < 1e-6,
            f"got {event_wait_ceiling()}",
        )
        del os.environ[FILE_BUDGET_ENV]
        check(
            "no budget at all falls back to the solo default",
            abs(event_wait_ceiling() - SOLO_FILE_BUDGET_S * EVENT_BUDGET_SHARE) < 1e-6,
            f"got {event_wait_ceiling()}",
        )
    finally:
        if saved is None:
            os.environ.pop(FILE_BUDGET_ENV, None)
        else:
            os.environ[FILE_BUDGET_ENV] = saved


def test_ceiling_failure_is_actionable() -> None:
    print("\n=== a genuine hang reports what a reader needs ===")

    event = threading.Event()
    saved = os.environ.get(FILE_BUDGET_ENV)
    try:
        # A budget small enough that the ceiling lands in a fraction of a
        # second — the message is what is under test, not the duration.
        os.environ[FILE_BUDGET_ENV] = "0.4"
        failure = None
        try:
            await_event(event, "a checkpoint nobody reaches")
        except EventNeverSignalled as exc:
            failure = exc
        text = str(failure)
        check("a never-signalled event eventually raises", failure is not None, text)
        check("it names the checkpoint", "nobody reaches" in text, text)
        check("it reports the ceiling it used", "Ceiling" in text, text)
        check("it reports the file budget it derived from", "budget" in text, text)
        check("it reports the load average", "load average" in text, text)
    finally:
        if saved is None:
            os.environ.pop(FILE_BUDGET_ENV, None)
        else:
            os.environ[FILE_BUDGET_ENV] = saved


# ── the audit gate ───────────────────────────────────────────────────────────


#: Durations are interpolated into the example sources rather than written
#: inline, so this file demonstrates the banned shape without containing it —
#: otherwise the last test here would report its own fixtures.
_N = 15
_FRACTION = 3.0
_POLL = 0.05


def _violations(source: str) -> list[gate.Violation]:
    return gate.check_source(source)


def test_gate_flags_the_wait_then_fail_shape() -> None:
    print("\n=== the gate flags a failure decided by a fixed-duration wait ===")
    hits = _violations(
        "def start(self):\n"
        f"    if not self._ready.wait(timeout={_N}):\n"
        '        raise RuntimeError("did not open in time")\n'
    )
    check("a negated wait feeding a raise is reported", len(hits) == 1, str(hits))
    check(
        "it is reported under its own reason",
        hits and "fixed-duration wait" in hits[0].reason,
        str(hits),
    )

    hits = _violations(f'def f():\n    assert started.wait({_N}), "never started"\n')
    check("an asserted wait is reported", len(hits) == 1, str(hits))

    hits = _violations(f'def f():\n    check("in flight", drained.wait({_FRACTION}))\n')
    check("a checked wait is reported", len(hits) == 1, str(hits))

    hits = _violations(
        f"def result(self):\n    return self._thread.join(timeout={_N})\n"
    )
    check("a returned bounded join is reported", len(hits) == 1, str(hits))


def test_gate_leaves_legitimate_waits_alone() -> None:
    print("\n=== the gate leaves the correct spellings alone ===")
    check(
        "a converging helper call is not a violation",
        not _violations(
            "def f():\n    await_event(ready, 'never opened', producer=thread)\n"
        ),
    )
    check(
        "a derived (non-literal) duration is not a violation",
        not _violations("def f():\n    assert ready.wait(ceiling), 'never opened'\n"),
    )
    check(
        "a wait that paces a polling loop is not a violation",
        not _violations(
            "def f():\n"
            "    while True:\n"
            f"        if not ready.wait({_POLL}):\n"
            "            continue\n"
        ),
    )
    check(
        "an annotated bounded negative is not a violation",
        not _violations(
            "def blocked(self):\n"
            "    # timing-window: asserts the publish has NOT returned yet\n"
            f"    self._thread.join(timeout={_FRACTION})\n"
            "    assert self._thread.is_alive()\n"
        ),
    )
    check(
        "an unbounded join is not a violation",
        not _violations("def f():\n    assert thread.join() is None\n"),
    )


def test_the_repo_is_clean_under_the_new_rule() -> None:
    print("\n=== no file in the repo decides a failure on a fixed wait ===")
    root = pathlib.Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for folder in gate.TEST_TREES:
        for path in sorted((root / folder).rglob("test_*.py")):
            for violation in gate.check_file(path):
                offenders.append(f"{path.relative_to(root)}:{violation.lineno}")
    check("the whole suite is clean", not offenders, "; ".join(offenders[:5]))


def main() -> bool:
    test_returns_when_the_event_fires()
    test_a_dead_producer_fails_at_once()
    test_a_producer_that_signals_as_it_exits_still_wins()
    test_ceiling_is_derived_from_the_file_budget()
    test_ceiling_failure_is_actionable()
    test_gate_flags_the_wait_then_fail_shape()
    test_gate_leaves_legitimate_waits_alone()
    test_the_repo_is_clean_under_the_new_rule()
    return finish()


if __name__ == "__main__":
    run_main(main)
