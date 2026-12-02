"""Gate: a pass run every N seconds is a ``hyperdjango.periodic.PeriodicPass``.

The deadline sweeper, the order-book job, the meter flusher, the slow-query
writer and the pool heartbeat each hand-rolled a thread, an event loop, a
stop event, a pass, a caught failure and a wait -- and their readiness rules
disagreed: the book job read ready while its every pass failed, because it
asked only whether its thread was alive. They are now instances of the one
primitive, whose readiness is a recent successful pass.

The gate: an event loop built in ``hyperdjango/`` or ``services/`` outside
``hyperdjango/periodic.py`` is a long-lived loop of a stated kind (a server,
a delivery or worker loop, a synchronous facade), named below with why --
never another periodic pass. And the primitive's own contract: readiness
follows its passes' outcomes, failures are counted, a pass may ask for the
next one sooner, ``wake`` runs it now, ``final`` runs after a stop.
"""

import ast
import sys
import threading
import time
from pathlib import Path

from hyperdjango.periodic import (
    STALE_AFTER_FLOOR_SECONDS,
    STALE_AFTER_INTERVALS,
    PeriodicPass,
    stale_after,
)
from hyperdjango.telemetry import metrics as telemetry_metrics
from hyperdjango.telemetry.metrics import Counter
from hyperdjango.testkit.clock import HeldClock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: The one module that may build an event loop for a periodic pass.
PRIMITIVE = "hyperdjango/periodic.py"

#: Event loops built elsewhere, by file, each a long-lived loop that is not a
#: pass on an interval -- with why.
LOOP_OWNERS: dict[str, str] = {
    "hyperdjango/app.py": "the startup loop, and a thread-mode WebSocket "
    "connection's own loop on its accepting worker",
    "hyperdjango/channels.py": "PgChannelLayer's delivery loop (run_forever)",
    "hyperdjango/jobs/client.py": "the synchronous JobClient facade's loop",
    "hyperdjango/jobs/fleet.py": "the worker fleet's resource providers' loop",
    "hyperdjango/jobs/live_feed.py": "the live feed's LISTEN subscriber and "
    "broadcast coroutine, one for the thread's life",
    "hyperdjango/mtls.py": "the mTLS terminator's server loop",
    "hyperdjango/native/_coro.py": "a native worker thread's request loop",
    "hyperdjango/tasks.py": "an in-process task worker's loop, and a direct "
    "synchronous call of an async task",
    "hyperdjango/testkit/webhook_receiver.py": "a test webhook receiver's server loop",
    "hyperdjango/websocket.py": "the multiplexed WebSocket loops (run_forever)",
}

#: Counted by the primitive under test: one failure per raising pass.
_FAILURES = Counter(
    "hyperdjango_test_periodic_pass_failures_total",
    "Test passes that raised (tests/test_periodic_passes_through_the_primitive.py)",
)

#: The longest a condition below is waited for (it holds well before).
WAIT_S = 10.0


def _builds_a_loop(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "new_event_loop"
            )
            or (isinstance(node.func, ast.Name) and node.func.id == "new_event_loop")
        )
    ]


def _loop_sites() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for tree_name in ("hyperdjango", "services"):
        for path in shipped(ROOT / tree_name, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/pyjobby_tests/" in rel or rel.startswith("services/pyjobby/tests"):
                continue
            source = read_source(path)
            if source is None or "new_event_loop" not in source:
                continue
            lines = _builds_a_loop(ast.parse(source, filename=rel))
            if lines:
                found[rel] = lines
    return found


def test_an_event_loop_is_built_by_the_primitive_or_a_stated_owner() -> None:
    sites = _loop_sites()
    assert PRIMITIVE in sites, "the scan no longer sees the primitive"
    offenders = [
        f"{rel}:{line}"
        for rel, lines in sorted(sites.items())
        if rel != PRIMITIVE and rel not in LOOP_OWNERS
        for line in lines
    ]
    assert not offenders, (
        "a pass run every N seconds is a hyperdjango.periodic.PeriodicPass "
        "(its readiness is a recent successful pass); a long-lived loop of "
        "another kind is named in LOOP_OWNERS with why: " + ", ".join(offenders)
    )


def test_the_owner_list_is_live() -> None:
    stale = set(LOOP_OWNERS) - set(_loop_sites())
    assert not stale, f"builds no event loop any more; drop it: {sorted(stale)}"


def _until(condition, what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_the_staleness_rule() -> None:
    assert stale_after(1.0) == STALE_AFTER_FLOOR_SECONDS
    assert stale_after(100.0) == STALE_AFTER_INTERVALS * 100.0
    assert stale_after(1.0, floor_seconds=0.0) == STALE_AFTER_INTERVALS


def test_a_runner_whose_passes_fail_reads_not_ready_and_counts_them() -> None:
    calls = 0

    async def failing() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("the database is restarting")

    was_enabled = telemetry_metrics.is_enabled()
    telemetry_metrics.enable()  # a counter counts only with telemetry on
    before = _FAILURES.value()
    clock = HeldClock()
    runner = PeriodicPass(
        name="test-periodic-failing",
        run=failing,
        interval_seconds=0.01,
        failures=_FAILURES,
        stale_floor_seconds=0.2,
        clock=clock,
    )
    runner.start()
    try:
        # Held: readiness is a matter of passes, never of how long this host
        # took between start() and the assertion.
        assert runner.is_running(), "ready from the start"
        _until(lambda: calls >= 1, "a pass ran and failed")
        assert runner.is_running(), "a failure inside the window is still ready"
        # Past the window, not onto it (float: 100.0 + w - 100.0 can read < w).
        clock.advance(2 * runner.stale_after())
        assert not runner.is_running(), "readiness false once stale"
        assert runner.thread_ident is not None, "its thread still runs"
    finally:
        runner.stop()
        if not was_enabled:
            telemetry_metrics.disable()
    assert not runner.is_running()
    assert calls >= 1
    assert _FAILURES.value() - before == calls, "every failed pass is counted"


def test_a_runner_whose_passes_succeed_stays_ready() -> None:
    passed = threading.Event()

    async def succeeding() -> None:
        passed.set()

    clock = HeldClock()
    runner = PeriodicPass(
        name="test-periodic-ok",
        run=succeeding,
        interval_seconds=0.01,
        stale_floor_seconds=0.2,
        clock=clock,
    )
    runner.start()
    try:
        assert passed.wait(WAIT_S)
        # Held: each round makes the runner stale on the clock it reads, and
        # only a pass that succeeds after that can make it ready again -- the
        # property, proven by condition, never by how fast this host runs.
        for _ in range(3):
            clock.advance(2 * runner.stale_after())
            _until(runner.is_running, "a succeeding pass restores readiness")
    finally:
        runner.stop()


def test_wake_sooner_and_final() -> None:
    passes: list[float] = []
    finals = threading.Event()
    asked_again = threading.Event()

    async def counting() -> float | None:
        passes.append(time.monotonic())
        if len(passes) == 1:
            return 0.0  # a backlog: again at once
        if len(passes) == 2:
            asked_again.set()
        return None

    async def final() -> None:
        finals.set()

    runner = PeriodicPass(
        name="test-periodic-wake",
        run=counting,
        interval_seconds=3600.0,
        final=final,
    )
    runner.start()
    try:
        assert asked_again.wait(WAIT_S), "a pass returning 0 runs the next at once"
        runner.wake()
        _until(lambda: len(passes) >= 3, "wake runs the next pass now")
    finally:
        runner.stop()
    assert finals.is_set(), "final runs after a stop"
    runner.start()
    try:
        _until(lambda: len(passes) >= 4, "a stopped runner starts again")
    finally:
        runner.stop()
