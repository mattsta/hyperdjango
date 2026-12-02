"""Validation gate: no assertion may depend on how fast the machine is.

Fails if a test sleeps a fixed duration and then asserts a consequence of
asynchronous work. That shape passes on a fast dev box, where the work has
finished by the time the assertion runs, and fails on a loaded CI runner where
it has not — the failure mode that produced a long run of red CI with a
different test named each time, while the platform was correct throughout.

The fix is always to wait for the CONDITION the assertion depends on (a queue's
``pending``, a watcher's ``connected``, an acquire/release balance, a row
appearing) so the same test is exact on any machine. Where the assertion is a
genuinely bounded NEGATIVE — "this must NOT happen within N seconds" — a window
is the correct construct and there is nothing to wait for; those carry a
``# timing-window: <why>`` annotation.

See scripts/check_timing_assertions.py for the rule.
"""

# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import check_timing_assertions as gate  # noqa: E402
from _treescan import shipped  # noqa: E402

from hyperdjango.test_runner import TEST_TREES  # noqa: E402

# Spelled in pieces so this file does not itself contain the pattern its
# detectors plant: the gate scans every test file, this one included, and would
# otherwise report its own fixtures.
_COUNT = "get_user_" + "pending"


def _format(path: pathlib.Path, violations) -> list[str]:
    return [f"{path.relative_to(_ROOT)}:{v.lineno}: {v}" for v in violations]


def _all_violations() -> list[str]:
    """Every test tree the runner runs (``TEST_TREES``), not a list of its
    own: scanning ``scripts/`` and ``tests/`` only, the gate never saw the
    job engine's suite, and its 44 machine-speed assertions reached CI."""
    out: list[str] = []
    for tree in TEST_TREES:
        for path in sorted(shipped(_ROOT / tree, "test_*.py")):
            out += _format(path, gate.check_file(path))
    return out


def test_the_gate_can_report_a_violation() -> None:
    """The reporting path, exercised on a planted violation.

    It used to unpack each violation as a two-tuple, which the checker stopped
    returning: with the tree clean the loop never ran, so the gate passed, and
    the first real violation would have raised a TypeError inside the gate
    rather than naming the file it found. A gate that cannot report is not a
    gate.
    """
    # Spelled in pieces so this file does not itself contain the pattern it
    # plants: the gate scans every test file, this one included, and would
    # otherwise report its own detector.
    planted = gate.check_source(
        "import time\n"
        "\n"
        "\n"
        "def test_x():\n"
        "    time." + "sleep(1.0)\n"
        "    " + "assert" + " ready()\n"
    )
    assert planted, "the planted sleep-gated assertion was not detected"
    reported = _format(_ROOT / "scripts" / "planted.py", planted)
    assert reported[0].startswith("scripts/planted.py:5:"), reported


def test_a_started_queues_count_must_be_converged_on() -> None:
    """The third shape: a worker-maintained count sampled once.

    A task queue publishes a handle's result BEFORE the worker decrements the
    per-user pending count — two critical sections, in that order, so the result
    lock is released as early as possible. A test that waits on the handle and
    then reads the count has therefore waited for the wrong thing, and the read
    inverts whenever the worker has not reached its second section yet. That is
    what happened: "Alice pending is 0 — got 1", under four concurrent suites,
    passing every time the file ran alone.
    """
    racy = gate.check_source(
        "def test_x():\n"
        "    q = TaskQueue()\n"
        "    q.start()\n"
        "    h = q.enqueue(work, user_id='alice')\n"
        "    h.result(timeout=5)\n"
        "    " + "check" + "('drained', q." + _COUNT + "('alice') == 0)\n"
    )
    assert racy, "the sampled worker count was not detected"
    assert "converged" in racy[0].reason, racy[0].reason

    converged = gate.check_source(
        "def test_x():\n"
        "    q = TaskQueue()\n"
        "    q.start()\n"
        "    h = q.enqueue(work, user_id='alice')\n"
        "    h.result(timeout=5)\n"
        "    wait_until(\n"
        "        lambda: q." + _COUNT + "('alice') == 0, timeout_s=5.0\n"
        "    )\n"
    )
    assert not converged, converged

    # The same read against a queue whose workers were never started is exact:
    # the decrement happens on the thread that called in, which is this one.
    unstarted = gate.check_source(
        "def test_x():\n"
        "    q = TaskQueue()\n"
        "    q._re_enqueue(msg)\n"
        "    " + "check" + "('released', q." + _COUNT + "('u9') == 0)\n"
    )
    assert not unstarted, unstarted


def test_an_upper_bound_on_a_measured_duration_is_reported() -> None:
    """The fourth shape: a stopwatch compared against a ceiling.

    ``elapsed = time.monotonic() - t0`` then ``elapsed < 0.4`` is a claim that
    the machine is at least that fast. It is what made a connection-timeout
    test fail twice under a loaded suite with the platform correct: the bound
    stood in for a behaviour (the statement was cancelled, the stream was
    incremental, the stop reached the thread) that can be asserted directly.
    """
    clock = "time." + "monotonic()"
    racy = gate.check_source(
        "def test_x():\n"
        "    t0 = " + clock + "\n"
        "    work()\n"
        "    elapsed = " + clock + " - t0\n"
        "    check('fast', elapsed " + "< 0.4)\n"
    )
    assert racy and "measured duration" in racy[0].reason, racy
    assert racy[0].lineno == 5, racy

    scaled = gate.check_source(
        "def test_x():\n"
        "    start = time." + "perf_counter()\n"
        "    ms = (time." + "perf_counter() - start) * 1000\n"
        "    " + "assert" + " 200 " + "> ms\n"
    )
    assert scaled, "a reversed comparison on a scaled duration was not detected"

    lower = gate.check_source(
        "def test_x():\n"
        "    t0 = " + clock + "\n"
        "    elapsed = " + clock + " - t0\n"
        "    check('really waited', elapsed " + ">= 0.2)\n"
    )
    assert not lower, f"a lower bound is a claim about the code: {lower}"

    annotated = gate.check_source(
        "def test_x():\n"
        "    elapsed = " + clock + " - t0\n"
        "    # timing" + "-window: thirty times the timer, far from the host's speed\n"
        "    check('did not hang', elapsed " + "< 30.0)\n"
    )
    assert not annotated, annotated

    other_scope = gate.check_source(
        "def test_a():\n"
        "    wall = " + clock + " - t0\n"
        "\n"
        "def test_b():\n"
        "    wall = helper()\n"
        "    check('x', wall " + "< 1.0)\n"
    )
    assert not other_scope, f"a name from another function leaked: {other_scope}"


# Each case is (what it is, source); the source is spelled in pieces for the
# reason given at the top of this file.
_CMP = "<"
_MUST_FLAG: tuple[tuple[str, str], ...] = (
    (
        "a duration field bounded by an expression, inside a multi-line check",
        "def test_x():\n"
        "    outcome = connect()\n"
        "    check(\n"
        "        'never waits',\n"
        "        outcome.elapsed_s " + _CMP + " BUDGET_MS / 1000 / 2,\n"
        "    )\n",
    ),
    (
        "a duration-named value from a helper, bounded by a literal",
        "def test_x():\n    elapsed = helper()\n    check('x', elapsed "
        + _CMP
        + " 1.0)\n",
    ),
    (
        "a duration-named value bounded by a call",
        "def test_x():\n    assert took_ms " + _CMP + "= limit_ms()\n",
    ),
    (
        "the bound written first",
        "def test_x():\n    assert BUDGET " + ">" + " elapsed\n",
    ),
    (
        "a timedelta measurement read as seconds",
        "def test_x():\n    assert elapsed.total_seconds() " + _CMP + " 5\n",
    ),
    (
        "an attribute a clock difference was stored in, read in another function",
        "def run(r):\n"
        "    r.wall = time." + "monotonic() - t0\n"
        "\n"
        "def test_x():\n"
        "    r = run(R())\n"
        "    check('fast', r.wall " + _CMP + " CEILING)\n",
    ),
    (
        "a verdict branch: over the bound fails the test",
        "def test_x():\n"
        "    if elapsed " + ">" + " budget:\n"
        "        raise AssertionError('slow')\n",
    ),
    (
        "a clock difference compared where it is taken",
        "def test_x():\n"
        "    check('fast', (time."
        + "perf_counter() - start) * 1000 "
        + _CMP
        + " 200)\n",
    ),
    (
        "EXPLAIN ANALYZE's execution time bounded by a constant",
        "def test_x():\n"
        "    result = explain(sql)\n"
        "    check('fast', result.execution_time " + _CMP + " MAX_QUERY_MS)\n",
    ),
    (
        "EXPLAIN ANALYZE's planning time bounded by a literal",
        "def test_x():\n    assert plan.planning_time " + _CMP + "= 5\n",
    ),
    (
        "a benchmark's stored execution time in ms, bounded by an expression",
        "def test_x():\n    assert q.execution_time_ms " + _CMP + " baseline * 2\n",
    ),
    (
        "a timer reading named with its unit",
        "def test_x():\n    check('x', query_time_ms " + _CMP + " 50)\n",
    ),
    (
        "a unit-suffixed timer reading, the bound written first",
        "def test_x():\n    assert LIMIT_US " + ">" + " stats.render_time_us\n",
    ),
    (
        "a measured name bounded by another name",
        "def test_x():\n"
        "    t0 = time." + "perf_counter()\n"
        "    work()\n"
        "    fast = time." + "perf_counter() - t0\n"
        "    check('faster', fast " + _CMP + " slow)\n",
    ),
)
_MUST_NOT_FLAG: tuple[tuple[str, str], ...] = (
    (
        "a lower bound (the wait really waited) is a claim about the code",
        "def test_x():\n    check('used it', elapsed " + ">=" + " BUDGET * 0.9)\n",
    ),
    (
        "a loop's control converges on its condition",
        "def test_x():\n"
        "    while elapsed " + _CMP + " deadline:\n"
        "        elapsed = step()\n",
    ),
    (
        "a label that says it compares nothing",
        "def test_x():\n    check('elapsed " + _CMP + " 5 in the log', ok)\n",
    ),
    (
        "prose in a docstring",
        "def test_x():\n"
        '    """Once ``elapsed ' + _CMP + " 0.4`` failed here.\n"
        "\n"
        '    It no longer does."""\n'
        "    check('ok', ok)\n",
    ),
    (
        "a deadline loop over a clock difference is a loop's control",
        "def test_x():\n"
        "    while time." + "monotonic() - t0 " + _CMP + " budget:\n"
        "        step()\n",
    ),
    (
        "a configured timeout is a bound, not a measurement",
        "def test_x():\n    assert timeout_s " + _CMP + " 5\n",
    ),
    (
        "a start time is an instant, not a measurement",
        "def test_x():\n    assert row.start_time " + _CMP + " deadline\n",
    ),
    (
        "a created time is an instant",
        "def test_x():\n    check('ordered', a.created_time "
        + _CMP
        + " b.created_time)\n",
    ),
    (
        "timestamps in ms are instants even with a unit",
        "def test_x():\n    assert start_time_ms " + _CMP + "= end_time_ms\n",
    ),
    (
        "a deadline in seconds is an instant",
        "def test_x():\n    assert job.deadline_time_s " + ">" + " sent_time_s\n",
    ),
    (
        "EXPLAIN's execution time held to a lower bound",
        "def test_x():\n    check('measured', result.execution_time " + ">=" + " 0)\n",
    ),
    (
        "a constant is a bound, not a measurement",
        "def test_x():\n    assert DURATION_MAX " + _CMP + " 10\n",
    ),
    (
        "a branch over the bound that does not fail the test",
        "def test_x():\n    if elapsed " + ">" + " budget:\n        log('slow run')\n",
    ),
    (
        "a genuine bounded negative, annotated",
        "def test_x():\n"
        "    # timing" + "-window: must NOT fire within the quiet period\n"
        "    check('quiet', elapsed " + _CMP + " QUIET_S)\n",
    ),
)


def test_every_spelling_of_a_measured_upper_bound_is_reported() -> None:
    """Any comparison holding an elapsed/duration measurement under a bound —
    whatever the bound is spelled as — is reported; a lower bound, a loop's
    control, prose, a configured value and an annotated window are not.

    The expression spelling is the one that got through: ``outcome.elapsed_s <
    BUDGET_MS / 1000 / 2`` bounded a whole pool open at half a connect budget
    and failed a release suite on a loaded host, because the rule only knew a
    literal on the right.

    The EXPLAIN spelling got through next: ``result.execution_time <
    MAX_QUERY_MS`` in an e2e — a latency claim where the plan (the index it
    reads, the rows it stops at) was the provable one. A ``_time`` name is a
    measurement when it is EXPLAIN's (``execution_time``, ``planning_time``)
    or carries a duration unit (``query_time_ms``), never when it names an
    instant (``start_time``, ``created_time``, ``deadline_time_s``)."""
    missed = [what for what, src in _MUST_FLAG if not gate.check_source(src)]
    assert not missed, f"not reported: {missed}"
    wrong = [
        (what, gate.check_source(src))
        for what, src in _MUST_NOT_FLAG
        if gate.check_source(src)
    ]
    assert not wrong, f"reported though it bounds nothing: {wrong}"
    named = gate.check_source(_MUST_FLAG[0][1])
    assert named[0].lineno == 5 and "outcome.elapsed_s" in named[0].reason, named


# A measured rate held to a floor; spelled in pieces for the same reason.
_GT = ">"
_RATE_MUST_FLAG: tuple[tuple[str, str], ...] = (
    (
        "a qps computed from a stopwatch, floored by a name",
        "def test_x():\n"
        "    t0 = time." + "perf_counter()\n"
        "    work()\n"
        "    elapsed = time." + "perf_counter() - t0\n"
        "    qps = 5000 / elapsed\n"
        "    check('fast', qps " + _GT + " min_qps)\n",
    ),
    (
        "a rate of any name, computed over a clock difference",
        "def test_x():\n"
        "    speed = n / (time." + "monotonic() - t0)\n"
        "    assert speed " + _GT + "= 1000\n",
    ),
    (
        "an ops_per_sec field floored by a literal",
        "def test_x():\n    assert stats.ops_per_sec " + _GT + " 50_000\n",
    ),
    (
        "a <what>_per_s name, the floor written first",
        "def test_x():\n    check('fast', FLOOR " + _CMP + " rows_per_s)\n",
    ),
    (
        "a throughput under its floor fails the test",
        "def test_x():\n"
        "    if insert_throughput " + _CMP + " baseline * 0.8:\n"
        "        raise AssertionError('slow')\n",
    ),
    (
        "an rps from a benchmark result",
        "def test_x():\n    assert result.rps " + _GT + " 10_000\n",
    ),
)
_RATE_MUST_NOT_FLAG: tuple[tuple[str, str], ...] = (
    (
        "a rate above zero claims only that something finished",
        "def test_x():\n    check('ran', qps " + _GT + " 0)\n",
    ),
    (
        "one rate against another is two readings of one machine",
        "def test_x():\n    check('peak', c.peak_rps " + _GT + " c.held_rps)\n",
    ),
    (
        "a ratio of two durations is not a rate",
        "def test_x():\n"
        "    speedup = py_elapsed / native_elapsed\n"
        "    check('faster', speedup " + _GT + " 1.0)\n",
    ),
    (
        "an upper bound on a rate claims nothing about speed",
        "def test_x():\n    check('capped', qps " + _CMP + "= LIMIT_QPS)\n",
    ),
    (
        "a floor constant is a bound, not a measurement",
        "def test_x():\n    assert MIN_QPS " + _GT + " 0\n",
    ),
    (
        "a label that says it compares nothing",
        "def test_x():\n    check('qps " + _GT + " 100 in the log', ok)\n",
    ),
    (
        "a rate floor, annotated",
        "def test_x():\n"
        "    # timing" + "-window: a benchmark-only file, not in the suite\n"
        "    check('fast', qps " + _GT + " FLOOR)\n",
    ),
)


def test_a_floor_on_a_measured_rate_is_reported() -> None:
    """The fifth shape: a rate — queries, requests, operations per second —
    held to a floor. ``qps = 5000 / elapsed`` then ``qps > 100`` is the same
    claim as an elapsed ceiling turned upside down, and it failed a release
    suite ("rapid query throughput > 100 qps — got 77 qps") with the platform
    correct, because the timing vocabulary only knew durations. A rate is a
    measurement when its name says so (``qps``, ``rps``, ``throughput``,
    ``<what>_per_s``) or it was computed as a count over a measured duration;
    a floor of zero, a comparison with another rate, a ratio of two durations
    (the sixth shape's to report),
    a ceiling, a constant, prose and an annotated window are not reported."""
    missed = [what for what, src in _RATE_MUST_FLAG if not gate.check_source(src)]
    assert not missed, f"not reported: {missed}"
    # Reported as a floor on a RATE: a ratio of two durations is reported
    # too, under its own shape (the sixth), never as a rate.
    wrong = [
        (what, rates)
        for what, src in _RATE_MUST_NOT_FLAG
        if (rates := [v for v in gate.check_source(src) if "measured rate" in v.reason])
    ]
    assert not wrong, f"reported though it floors nothing: {wrong}"
    named = gate.check_source(_RATE_MUST_FLAG[0][1])
    assert named[0].lineno == 6 and "measured rate (qps)" in named[0].reason, named


# Spelled in pieces, as above: this file is scanned too.
_T0 = "time.perf_" + "counter()"
_RATIO_MUST_FLAG: tuple[tuple[str, str], ...] = (
    (
        "a named speedup over a relaxed floor",
        "def t():\n"
        f"    a = {_T0} - t0\n"
        f"    b = {_T0} - t1\n"
        "    speedup = b / a\n"
        "    check('faster', speedup" + " > " + "_min)\n",
    ),
    (
        "a duration over a duration, any name, both sides bounded",
        "def t():\n"
        f"    wrong = {_T0} - t0\n"
        f"    missing = {_T0} - t1\n"
        "    ratio = missing / wrong\n"
        "    assert 0.1" + " < " + "ratio < 10.0\n",
    ),
    (
        "a speedup returned as a verdict",
        "def t():\n    return json_speedup" + " >= " + "1.0, 'x'\n",
    ),
    (
        "a speedup on a continuation line of a check call",
        "def t():\n    check(\n        'fast',\n        speedup"
        + " >= "
        + "floor,\n    )\n",
    ),
)
_RATIO_MUST_NOT_FLAG: tuple[tuple[str, str], ...] = (
    (
        "the scaling harness's control-gated speedup",
        "def t():\n    speedup = result.speedup_at(4)\n    return speedup"
        + " > "
        + "1.5, 'x'\n",
    ),
    (
        "a speedup compared with zero (it finished)",
        "def t():\n    check('ran', speedup" + " > " + "0)\n",
    ),
    (
        "a speedup only printed",
        "def t():\n    print(f'{speedup:.1f}x')\n",
    ),
)


def test_a_bound_on_a_speed_ratio_is_reported() -> None:
    """The sixth shape: two measured durations of this machine divided and
    compared with a bound. The two readings are taken one after the other on
    a shared, loaded host and race each other — the full suite failed on
    'native dicts faster than tuple+Python dicts' with the platform correct,
    and a relaxed floor under parallel load only moved the flake. A speedup
    the control-gated scaling harness returns (``speedup_at``), a zero floor
    and a printed ratio are not reported."""
    missed = [what for what, src in _RATIO_MUST_FLAG if not gate.check_source(src)]
    assert not missed, f"not reported: {missed}"
    wrong = [
        (what, gate.check_source(src))
        for what, src in _RATIO_MUST_NOT_FLAG
        if gate.check_source(src)
    ]
    assert not wrong, f"reported though it bounds no raced ratio: {wrong}"


def test_no_sleep_gated_assertions() -> None:
    violations = _all_violations()
    assert not violations, (
        f"{len(violations)} assertion(s) gated by a fixed sleep. Wait for the "
        f"condition the assertion depends on, or annotate a genuinely bounded "
        f"negative with `# timing-window: <why>`:\n  " + "\n  ".join(violations)
    )
