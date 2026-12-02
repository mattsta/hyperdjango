#!/usr/bin/env python
"""Audit gate: no assertion whose truth depends on how fast the machine is.

Every CI failure in this suite's recent history has been the same shape: a test
starts asynchronous work, waits a FIXED duration, then asserts a consequence.
That passes on a fast dev box, where the work has finished by the time the
assertion runs, and fails on a loaded 2-core runner, where it has not. The
platform was correct every time; the tests were measuring the machine.

The spellings of the same defect that are reported:

  * ``time.sleep(...)`` / ``await asyncio.sleep(...)`` followed within a few
    lines by an assertion — the sleep is standing in for a condition nobody
    stated. Wait for the condition instead (poll a queue's ``pending``, a
    watcher's ``connected``, an acquire/release balance) so the test is exact
    on any machine.
  * A snapshot taken immediately after an operation that only affects FUTURE
    work (``remove``/``cancel``/``stop``/``unsubscribe``/``disconnect``) —
    already-queued work still lands, so the snapshot measures the backlog.
  * A FIXED-duration ``Event.wait(N)`` / ``Thread.join(N)`` whose expiry is
    turned into a failure (``if not ev.wait(15): raise``, ``assert
    ev.wait(5)``), and its asyncio spelling, ``await asyncio.wait_for(t, 5)``
    whose TimeoutError no enclosing ``try``/``with`` takes (a cleanup that
    cancels on expiry is left alone). Identical to the first shape with the sleep written inside
    the wait: N is a claim about how fast the machine is, and inside a parallel
    suite it is regularly wrong. Converge on an answer instead —
    ``hyperdjango.testkit.await_event`` returns the moment the event fires,
    fails the moment the thread that would have fired it exits, and derives its
    last-resort ceiling from the per-file budget the runner published rather
    than from a literal.

  * An UPPER bound on a measured duration: ``elapsed = time.monotonic() - t0``
    followed by ``elapsed < 0.4`` — whatever the bound is spelled as (a
    literal, a constant, an expression such as ``BUDGET_MS / 1000 / 2``, a
    call), and whatever the measurement is: a name bound to a clock
    difference, an attribute one was stored in (``outcome.elapsed_s``,
    anywhere in the file), a name that says it is one (``elapsed``,
    ``duration``, ``took``, ``latency`` and their ``_s``/``_ms`` forms; EXPLAIN's
    ``execution_time`` / ``planning_time``; a timer reading named with its
    unit, ``query_time_ms`` — never an instant such as ``start_time`` or
    ``created_time_ms``), or a clock
    difference compared where it is taken; also written as a verdict branch
    (``if elapsed > budget: raise``). A loop's control (``while elapsed <
    deadline``), a lower bound, prose and string labels are not reported.
    The number is a claim that this machine, at
    this moment, is at least that fast; under a parallel suite it is not, and
    the test fails with the platform correct. The bound is almost always
    standing in for a behaviour that can be proved directly — an event that
    fired before another, a state that holds, a count that moved, a thread that
    exited. Prove that. Where the only honest statement is "it did not hang",
    the bound is a generous window far from the machine's speed, annotated.

  * A LOWER bound on a measured rate — the same claim upside down: ``qps =
    5000 / elapsed`` followed by ``qps > 100``. A rate is a name that says it
    is one (``qps``, ``rps``, ``throughput`` and their compound forms,
    ``<what>_per_s`` / ``_per_sec`` / ``_per_second``) or any name bound to a
    count over a measured duration; also written as a verdict branch (``if
    qps < floor: raise``). A floor of zero, one rate compared with another
    (two readings of the same machine), a ratio of two durations, a ceiling,
    a constant and prose are not reported. Prove what the rate stood in for
    (every query answered, one connection served them, the statement was
    reused); a throughput regression belongs to a scaling workload
    (``benchmarks/scaling``), judged against the machine's own control.

  * ANY bound on a speed RATIO — two measured durations of this machine
    divided (``speedup = py_elapsed / native_elapsed``, or a name that says
    it is one: ``speedup``, ``json_speedup``) and compared with anything:
    ``speedup > 1.5``, ``speedup > _min``, ``if speedup < floor: raise``. Two
    readings taken one after the other on a shared, loaded host race each
    other (the full suite measured 0.3x where the file alone read 1.5x); a
    relaxed floor under parallel load only moves the flake. Prove the
    equivalence the speedup rode on (both paths answer the same) and put the
    claim in a benchmark (``benchmarks/``, ``scripts/bench_*``). A speedup the
    scaling harness returns (``result.speedup_at(n)``) is not reported: it is
    judged against the machine's own control measured in the same window, in
    the runner's exclusive lane — the one sanctioned in-suite scaling claim.

A genuinely-bounded NEGATIVE ("this must NOT happen within N seconds") is a
legitimate use of a sleep or a bounded join, and there is no condition to wait
on; annotate it

    # timing-window: <what is being bounded and why a window is correct>

Run: uv run python scripts/check_timing_assertions.py [paths...]
Default paths: every tree the test runner runs (hyperdjango.test_runner.TEST_TREES)
"""

# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

from __future__ import annotations

import pathlib
import pathlib as _pathlib
import re
import sys
import sys as _sys
from dataclasses import dataclass

from _slop_markers import has_marker

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

from hyperdjango.test_runner import TEST_TREES  # noqa: E402

MARKER_NAME = "timing-window"

# A sleep whose duration is a literal — a computed/parameterised sleep is
# usually a helper's bounded poll, not a hand-tuned guess.
_SLEEP = re.compile(r"(?:time\.sleep|asyncio\.sleep)\(\s*[0-9.]+\s*\)")
# The assertion vocabularies used across this repo's test styles.
_ASSERT = re.compile(
    r"\b(?:assert|check|test_true|test_false|test_eq|self\.assert\w+)\b|"
    r"^\s*test\("
)
# Operations that only stop FUTURE work; anything already in flight still lands.
_FUTURE_ONLY_OPS = re.compile(
    r"\.(?:remove|cancel|stop|unsubscribe|disconnect|close|drop_all|revoke)\("
)

# A blocking wait given a LITERAL duration: `ev.wait(5)`, `ev.wait(timeout=15)`,
# `thread.join(timeout=15)`. A computed or parameterised duration is left alone
# for the same reason a computed sleep is — it is usually a helper's own
# bounded poll, derived from something rather than guessed.
_FIXED_WAIT = re.compile(r"\.(?:wait|join|acquire)\(\s*(?:timeout\s*=\s*)?[0-9.]+\s*\)")
# The expiry is being treated as a FAILURE: the result is negated into a raise,
# or handed straight to an assertion. That is what makes the literal an
# assertion about machine speed rather than a cleanup convenience.
_WAIT_IS_A_VERDICT = re.compile(
    r"\bif\s+not\b.*\.(?:wait|join|acquire)\(|"
    r"\b(?:assert|check|self\.assert\w+)\b.*\.(?:wait|join|acquire)\(|"
    r"^\s*(?:return|raise)\b.*\.(?:wait|join|acquire)\("
)

# `asyncio.wait_for(` -- its call text is read whole (it may span lines) for
# a LITERAL timeout, its second argument or `timeout=`: `wait_for(t, 5)`,
# `wait_for(t, timeout=2.0)`. A computed one (`event_wait_ceiling()`, a
# budget) is derived, not guessed, and is left alone.
_ASYNC_WAIT_FOR = re.compile(r"\basyncio\.wait_for\(")
_LITERAL_TIMEOUT = re.compile(
    r",\s*(?:timeout\s*=\s*)?[0-9]+(?:\.[0-9]+)?\s*,?\s*\)\s*$"
)
# What takes a TimeoutError: an `except` naming it, or a `with` that does
# (`contextlib.suppress(TimeoutError)`, `pytest.raises(TimeoutError)`).
_TAKES_TIMEOUT = re.compile(r"\bTimeoutError\b")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _call_text(lines: list[str], idx: int) -> str:
    """The ``asyncio.wait_for(...)`` call starting on line ``idx``, joined to
    its closing parenthesis (at most a few lines), from the call on."""
    start = lines[idx][lines[idx].index("asyncio.wait_for(") :]
    text, depth = "", 0
    for piece in [start, *lines[idx + 1 : idx + 8]]:
        for ch in piece.split("  #", 1)[0]:
            text += ch
            depth += (ch == "(") - (ch == ")")
            if depth == 0 and text.endswith(")"):
                return text
        text += " "
    return text


def _timeout_is_caught(lines: list[str], idx: int) -> bool:
    """True if a block enclosing line ``idx`` takes a TimeoutError: a ``try``
    with an ``except`` naming it, or a ``with`` naming it. The walk stops at
    the enclosing function."""
    level = _indent(lines[idx])
    for j in range(idx - 1, -1, -1):
        head = lines[j]
        if not head.strip() or _indent(head) >= level:
            continue
        level = _indent(head)
        stripped = head.strip()
        if stripped.startswith(("def ", "async def ")):
            return False
        if stripped.startswith(("with ", "async with ")) and _TAKES_TIMEOUT.search(
            head
        ):
            return True
        if stripped == "try:":
            for k in range(idx + 1, len(lines)):
                after = lines[k]
                if not after.strip() or _indent(after) > level:
                    continue
                if _indent(after) < level or not after.strip().startswith(
                    ("except", "else", "finally")
                ):
                    break
                if after.strip().startswith("except") and _TAKES_TIMEOUT.search(after):
                    return True
    return False


# A count that a RUNNING worker pool maintains: a queue's per-user pending
# tally, its in-flight count, its queue depth. The producing side is the test's
# own thread, so an increment is synchronous and exact; the DECREMENT happens on
# a worker thread, AFTER the result the test was waiting on has been published.
# Reading such a counter once and asserting it has reached zero is therefore a
# race with that worker, and it inverts under load.
#
# The same read is exact when the test drives the decrement itself — an awaited
# coroutine, or a queue whose workers were never started. That difference is not
# in the expression, so the rule additionally requires the receiver to have been
# `.start()`ed inside the same function: that is the textual evidence that a
# worker thread, rather than this thread, will do the decrementing.
_WORKER_COUNT = re.compile(
    r"\b(?P<recv>[A-Za-z_]\w*)\.(?:_\w+\.)?"
    r"(?:get_owner_pending|get_\w*pending\w*|pending_count|tasks_running|"
    r"queue_depth|active_count|qsize)\s*\("
)
# "…and it has drained" — the half that makes the read a race.
_REACHED_ZERO = re.compile(r"(?:==|!=)\s*0\b|\blen\(\w[\w.]*\)\s*==\s*0\b")
# Converging on the count instead of sampling it once.
_CONVERGE = re.compile(r"\b(?:wait_until|await_until|await_event|wait_for)\s*\(")

# A name bound to a MEASURED duration: the difference of two clock reads
# (`elapsed = time.monotonic() - t0`, `ms = (time.perf_counter() - s) * 1000`,
# `took = loop.time() - start`). Only the assignment is matched — a duration
# handed back by a helper is left alone, as a computed sleep is.
_CLOCK = r"(?:\bperf_counter(?:_ns)?|\bmonotonic(?:_ns)?|\.time)\(\)"
_DURATION_ASSIGN = re.compile(
    rf"^(?P<indent>\s*)(?P<name>[A-Za-z_]\w*)\s*=\s*\(?\s*[\w.]*{_CLOCK}\s*-\s*[\w.]+"
)
_PLAIN_ASSIGN = re.compile(r"^\s*(?P<name>[A-Za-z_]\w*)\s*=[^=]")
# An attribute bound to a measured duration (`outcome.elapsed_s =
# time.monotonic() - started`): the object outlives the function that
# measured, so the attribute is a measurement wherever the file reads it.
_ATTR_DURATION_ASSIGN = re.compile(
    rf"^\s*[A-Za-z_][\w.]*\.(?P<attr>[A-Za-z_]\w*)\s*=\s*\(?\s*[\w.]*{_CLOCK}\s*-\s*[\w.]+"
)
# A name that says it holds a measured duration — `elapsed`, `elapsed_s`, `p99_latency_ms`,
# `took_ms`, `wall_duration`, `result.duration_ns` — wherever it came from (a
# helper, a dataclass field, a stats object). Lower-case words joined by
# underscores; a constant (`DURATION_MAX`) is a bound, not a measurement.
#
# A `_time` name is a measurement when it says so, and a point in time
# otherwise: EXPLAIN's own `execution_time` / `planning_time` (and a
# `result.execution_time_ms` a benchmark stores them in), and any `<what>_time`
# carrying a duration unit (`query_time_ms`, `render_time_us`, `wall_time_s`)
# — unless `<what>` names an instant (`start_time_ms`, `created_time`,
# `deadline_time_s` are timestamps, compared as such).
_DURATION_UNIT = r"(?:ms|us|ns|s|sec|secs|seconds)"
_INSTANT_WORDS = (
    r"(?:start|started|begin|began|end|ended|stop|stopped|finish|finished|"
    r"create|created|update|updated|modified|deleted|expire|expires|expired|"
    r"expiry|deadline|due|now|last|first|next|prev|previous|epoch|since|until|"
    r"at|wake|fire|fired|scheduled|seen|sent|received|login|logout)"
)
_VOCAB = (
    r"(?:(?:[a-z][a-z0-9]*_)*(?:elapsed|duration|took|latency)(?:_[a-z0-9]+)*"
    rf"|(?:[a-z][a-z0-9]*_)*(?:execution|planning)_time(?:_{_DURATION_UNIT})?"
    rf"|(?:[a-z][a-z0-9]*_)*?(?!{_INSTANT_WORDS}_time_)[a-z][a-z0-9]*"
    rf"_time_{_DURATION_UNIT})"
)
_MEASURED = rf"(?:\b[A-Za-z_]\w*\.)*\b{_VOCAB}\b"
# A clock difference compared where it is taken, never named:
# `(time.perf_counter() - start) * 1000 < 200`, `time.monotonic() - t0 < 5`.
_INLINE_CLOCK = rf"\(?\s*[\w.]*{_CLOCK}\s*-\s*[\w.]+\s*\)?(?:\s*[*/]\s*[\w.]+)?"
# An UPPER bound on a measurement, whatever the bound is spelled as — a
# literal, a constant, an expression (`elapsed < BUDGET_MS / 1000 / 2`), a
# call: `m < B`, `m <= B`, `B > m`, `B >= m`. That is a claim that the
# machine is at least this fast. A LOWER bound (`elapsed >= 0.2`, "the wait
# really waited") is a claim about the code and is left alone. ``{m}`` is the
# measurement's pattern; a ``.total_seconds()`` read of it is the same
# measurement.
_UPPER_BOUND = (
    r"(?:(?:{m})(?:\.total_seconds\(\))?\s*<(?!<)=?\s*[\w(.\-]"
    r"|[\w)\]]\s*>(?!>)=?\s*(?:{m})\b)"
)
# The same claim spelled as a verdict branch: `if elapsed > budget:` whose
# body fails the test.
_OVER_BOUND = (
    r"^\s*(?:if|elif)\b.*(?:(?:{m})(?:\.total_seconds\(\))?\s*>(?!>)=?\s*[\w(.\-]"
    r"|[\w)\]]\s*<(?!<)=?\s*(?:{m})\b)"
)
_FAILS = re.compile(r"\b(?:raise|fail|return\s+False|sys\.exit)\b")
# A loop's control is a condition the loop converges on, not a verdict.
_LOOP_CONTROL = re.compile(r"^\s*while\b")
# String literals are prose (a label, a message), not comparisons.
_STRING = re.compile(r"(?:[rbfu]{0,2})(?:\"[^\"\n]*\"|'[^'\n]*')", re.IGNORECASE)

# How far after a sleep an assertion still counts as "gated by that sleep".
_WINDOW = 4
# How far back a converge call still counts as covering a count read.
_CONVERGE_WINDOW = 8

# A name that says it holds a measured RATE — queries, requests or operations
# per unit of wall time: `qps`, `rps`, `throughput` and their compound forms
# (`read_qps`, `qps_parallel`, `insert_throughput`), and any `<what>_per_s` /
# `_per_sec` / `_per_second` (`ops_per_sec`, `rows_per_s`). A rate is a
# duration turned upside down, so the machine-speed claim is its LOWER bound:
# `qps > 1000` says this host, at this moment, is at least that fast. A
# constant (`MIN_QPS`) is a bound, not a measurement. (`tps` is left out: in
# this repository it is a model's tokens per second, a price-card datum.)
_RATE_VOCAB = (
    r"(?:(?:[a-z][a-z0-9]*_)*(?:qps|rps|throughput)(?:_[a-z0-9]+)*"
    r"|(?:[a-z][a-z0-9]*_)*[a-z][a-z0-9]*_per_(?:s|sec|secs|second))"
)
_RATE = rf"(?:\b[A-Za-z_]\w*\.)*\b{_RATE_VOCAB}\b"
_RATE_ONLY = re.compile(rf"^{_RATE}$")
# A rate-named value that is a bound, by its name: `min_qps`, `qps_floor`.
_FLOOR_WORD = re.compile(
    r"(?:^|[_.])(?:min|minimum|floor|threshold|limit|target|expected|required|baseline)(?:_|$)"
)
# A name bound to a count divided by a measured duration (`rate = n /
# elapsed`, `speed = 5000 / (time.perf_counter() - t0)`): a rate whatever it is
# called. The numerator and denominator are checked against the
# measured-duration patterns: a duration over a duration (`speedup = py_elapsed
# / native_elapsed`) is a ratio measured on one machine, not a rate.
_RATE_ASSIGN = re.compile(
    r"^(?P<indent>\s*)(?P<name>[A-Za-z_]\w*)\s*=(?!=)\s*(?P<num>[^/#]*?)\s*/\s*"
    r"(?P<den>\(?\s*[\w.]+(?:\(\))?(?:\s*-\s*[\w.]+)?)"
)
# A LOWER bound on a rate: `m > B`, `m >= B`, `B < m`, `B <= m`. The bound is
# captured so a comparison of one rate with another (two readings of the same
# machine) and a bare `0` (only "something finished") are left alone.
_LOWER_BOUND = (
    r"(?:(?:{m})\s*>(?!>)=?\s*(?P<b1>[\w(.\-][\w.]*)"
    r"|(?<![\w.])(?P<b2>[\w.)\]]+)\s*<(?!<)=?\s*(?:{m})\b)"
)
# The same claim as a verdict branch: `if qps < floor:` whose body fails.
_UNDER_BOUND = (
    r"^\s*(?:if|elif)\b.*(?:(?:{m})\s*<(?!<)=?\s*(?P<b1>[\w(.\-][\w.]*)"
    r"|(?P<b2>[\w.)\]]+)\s*>(?!>)=?\s*(?:{m})\b)"
)


# A name that says it holds a speed RATIO of two durations: `speedup` and its
# compound forms (`json_speedup`, `speedup_parallel`).
_SPEEDUP = r"(?:\b[A-Za-z_]\w*\.)*\b(?:[a-z][a-z0-9]*_)*speedup(?:_[a-z0-9]+)*\b"
# A speedup the scaling harness returned (`x = result.speedup_at(n)`): judged
# against the machine's own control in the exclusive lane, never reported.
_HARNESS_SPEEDUP = re.compile(r"^\s*(?P<name>[A-Za-z_]\w*)\s*=\s*[\w.]+\.speedup_at\(")
# Any comparison of a ratio with a bound, either way round.
_RATIO_COMPARE = (
    r"(?:(?:{m})\s*[<>](?![<>])=?\s*(?P<b1>[\w(.\-][\w.]*)"
    r"|(?<![\w.])(?P<b2>[\w.)\]]+)\s*[<>](?![<>])=?\s*(?:{m})\b)"
)


@dataclass(frozen=True, slots=True)
class Violation:
    """One line whose truth depends on how fast the machine is."""

    lineno: int
    reason: str
    source: str

    def __str__(self) -> str:
        return f"{self.reason} — {self.source}"


def check_file(path: pathlib.Path) -> list[Violation]:
    """Report every machine-speed-dependent line in ``path``."""
    source = read_source(path)
    if source is None:
        return []
    return check_source(source)


def check_source(source: str) -> list[Violation]:
    """The rule itself, over text — so it can be exercised without a file."""
    lines = source.splitlines()
    hits: list[Violation] = []
    # Attributes a clock difference is stored in anywhere in the file, read as
    # measurements everywhere in it (with the duration vocabulary).
    attrs = sorted(
        {m.group("attr") for m in map(_ATTR_DURATION_ASSIGN.match, lines) if m}
    )
    file_wide = (
        _MEASURED
        + f"|{_INLINE_CLOCK}"
        + "".join(rf"|(?:\b[A-Za-z_]\w*\.)+{re.escape(a)}\b" for a in attrs)
    )
    file_bound = _bound_patterns(file_wide)
    prose = _docstring_lines(lines)
    # Measured-duration names in scope: name -> (indent of its assignment,
    # compiled upper-bound patterns). A def at a shallower indent than the
    # assignment is the end of the function that bound it.
    durations: dict[str, tuple[int, _Bound]] = {}
    # Names bound to a count over a measured duration, scoped the same way.
    rates: dict[str, tuple[int, _Bound]] = {}
    rate_bound = _rate_patterns(_RATE)
    # Names bound to one measured duration over another, scoped the same way.
    ratios: dict[str, tuple[int, re.Pattern[str]]] = {}
    speedup_compare = re.compile(_RATIO_COMPARE.format(m=_SPEEDUP))
    # Speedups the control-gated scaling harness returned, file-wide.
    harnessed = {m.group("name") for m in map(_HARNESS_SPEEDUP.match, lines) if m}
    duration_name = re.compile(rf"^\(?\s*(?:{_MEASURED}|{_INLINE_CLOCK})")
    for idx, line in enumerate(lines):
        if idx in prose:
            continue
        if _DEF.match(line):
            indent = len(line) - len(line.lstrip())
            # A def at the assignment's own indent (a nested helper) leaves the
            # enclosing body in scope; a shallower one ends it.
            durations = {n: d for n, d in durations.items() if d[0] <= indent}
            rates = {n: d for n, d in rates.items() if d[0] <= indent}
            ratios = {n: d for n, d in ratios.items() if d[0] <= indent}
        rate_assigned = _RATE_ASSIGN.match(line)
        if rate_assigned and not _is_comment(line):
            num = rate_assigned.group("num").strip("( ")
            den = rate_assigned.group("den").strip("( ")
            num_measured = bool(num in durations or duration_name.match(num))
            den_measured = bool(den in durations or duration_name.match(den))
            if num_measured and den_measured:
                name = rate_assigned.group("name")
                ratios[name] = (
                    len(rate_assigned.group("indent")),
                    re.compile(_RATIO_COMPARE.format(m=rf"\b{re.escape(name)}\b")),
                )
                continue
            if den_measured and not num_measured:
                rates[rate_assigned.group("name")] = (
                    len(rate_assigned.group("indent")),
                    _rate_patterns(rf"\b{re.escape(rate_assigned.group('name'))}\b"),
                )
                continue
        raced = _raced_ratio(lines, idx, ratios, speedup_compare, harnessed)
        if raced is not None:
            if not has_marker(lines, max(1, idx - 2), idx + 1, MARKER_NAME):
                hits.append(
                    Violation(
                        idx + 1,
                        f"a bound on a speed ratio of two measured durations ({raced})",
                        line.strip(),
                    )
                )
            continue
        floored = _floored_rate(lines, idx, rates, rate_bound)
        if floored is not None:
            if not has_marker(lines, max(1, idx - 2), idx + 1, MARKER_NAME):
                hits.append(
                    Violation(
                        idx + 1,
                        f"lower bound on a measured rate ({floored})",
                        line.strip(),
                    )
                )
            continue
        assigned = _DURATION_ASSIGN.match(line)
        if assigned:
            name = assigned.group("name")
            durations[name] = (
                len(assigned.group("indent")),
                _bound_patterns(rf"\b{re.escape(name)}\b"),
            )
            continue
        rebound = _PLAIN_ASSIGN.match(line)
        if rebound and rebound.group("name") in durations:
            # Rebound to something that is not a clock difference.
            del durations[rebound.group("name")]
            continue
        bounded = _bounded_measurement(lines, idx, durations, file_bound)
        if bounded is not None:
            if not has_marker(lines, max(1, idx - 2), idx + 1, MARKER_NAME):
                hits.append(
                    Violation(
                        idx + 1,
                        f"upper bound on a measured duration ({bounded})",
                        line.strip(),
                    )
                )
            continue

        if _SLEEP.search(line):
            # A sleep inside a polling loop IS the correct construct — it is how
            # a bounded wait-for-condition is spelled. Detect the enclosing loop
            # by looking for a `for`/`while` above at a shallower indent.
            if _in_polling_loop(lines, idx):
                continue
            window = lines[idx + 1 : idx + 1 + _WINDOW]
            if not any(_ASSERT.search(w) for w in window):
                continue
            if has_marker(lines, idx + 1, idx + 1 + _WINDOW, MARKER_NAME):
                continue
            hits.append(
                Violation(idx + 1, "assertion gated by a fixed sleep", line.strip())
            )
            continue

        # A worker-maintained count read once and compared to zero. The
        # increment is the test's own call and is exact; the decrement belongs
        # to the worker and lands after the result the test waited on, so the
        # read is a race. Converge on the count instead.
        count_read = _WORKER_COUNT.search(line)
        if count_read and _REACHED_ZERO.search(line):
            if not _workers_started(lines, idx, count_read.group("recv")):
                continue
            if _converged_above(lines, idx):
                continue
            if _in_polling_loop(lines, idx):
                continue
            if has_marker(lines, max(0, idx - 2), idx + 1 + _WINDOW, MARKER_NAME):
                continue
            hits.append(
                Violation(
                    idx + 1,
                    "a worker-maintained count sampled once, not converged on",
                    line.strip(),
                )
            )
            continue

        # The same verdict spelled `await asyncio.wait_for(x, 5)`: the literal
        # expires into a TimeoutError, and unless an enclosing `try` or `with`
        # takes that error (a cleanup that cancels, an expected timeout) the
        # test fails because the host was slow.
        if _ASYNC_WAIT_FOR.search(line):
            call = _call_text(lines, idx)
            if (
                _LITERAL_TIMEOUT.search(call)
                and not _timeout_is_caught(lines, idx)
                and not has_marker(lines, max(0, idx - 2), idx + 1, MARKER_NAME)
            ):
                hits.append(
                    Violation(
                        idx + 1,
                        "failure decided by a fixed-duration wait (asyncio.wait_for)",
                        line.strip(),
                    )
                )
            continue

        # A fixed-duration wait whose expiry is itself the verdict. The failure
        # decision is on the same line as the literal, so no lookahead window is
        # needed — and a polling loop is still the correct spelling, so a wait
        # that paces one is left alone.
        if not (_FIXED_WAIT.search(line) and _WAIT_IS_A_VERDICT.search(line)):
            continue
        if _in_polling_loop(lines, idx):
            continue
        if has_marker(lines, max(0, idx - 2), idx + 1 + _WINDOW, MARKER_NAME):
            continue
        hits.append(
            Violation(
                idx + 1,
                "failure decided by a fixed-duration wait",
                line.strip(),
            )
        )
    return hits


@dataclass(frozen=True, slots=True)
class _Bound:
    """How one measurement pattern is recognised under an upper bound."""

    measurement: re.Pattern[str]
    upper: re.Pattern[str]
    over: re.Pattern[str]


#: How many lines of a branch's body are read for a verdict.
_BODY_WINDOW = 3


def _branch_body(lines: list[str], idx: int) -> list[str]:
    """The first lines of the block the branch on line ``idx`` opens: those
    indented under it. Reading the next lines whatever their indent took a
    sibling statement's ``raise`` for this branch's verdict (``if
    self.latency_ms > 0: await asyncio.sleep(...)`` followed by a separate
    ``if ...: raise``)."""
    line = lines[idx]
    indent = len(line) - len(line.lstrip())
    body: list[str] = []
    for following in lines[idx + 1 :]:
        if not following.strip():
            continue
        if len(following) - len(following.lstrip()) <= indent:
            break
        body.append(following)
        if len(body) == _BODY_WINDOW:
            break
    return body


def _bound_patterns(measurement: str) -> _Bound:
    """The upper-bound comparison and the over-the-bound verdict branch for
    the measurement pattern ``measurement``."""
    return _Bound(
        re.compile(measurement),
        re.compile(_UPPER_BOUND.format(m=measurement)),
        re.compile(_OVER_BOUND.format(m=measurement)),
    )


def _rate_patterns(measurement: str) -> _Bound:
    """The lower-bound comparison and the under-the-floor verdict branch for
    the rate pattern ``measurement``."""
    return _Bound(
        re.compile(measurement),
        re.compile(_LOWER_BOUND.format(m=measurement)),
        re.compile(_UNDER_BOUND.format(m=measurement)),
    )


def _floored_rate(
    lines: list[str],
    idx: int,
    rates: dict[str, tuple[int, _Bound]],
    file_bound: _Bound,
) -> str | None:
    """The rate line ``idx`` holds to a floor, or ``None`` — the mirror of
    :func:`_bounded_measurement`: ``qps > B`` (``B < qps``) outside a loop's
    control, or a branch ``if qps < B:`` whose body fails the test."""
    line = lines[idx]
    if _is_comment(line) or _LOOP_CONTROL.match(line):
        return None
    code = _STRING.sub('""', line.split("  #", 1)[0])
    for bound in [b for _indent, b in rates.values()] + [file_bound]:
        found = bound.upper.search(code)
        if found is None:
            branch = bound.over.search(code)
            body = _branch_body(lines, idx)
            if branch is None or not any(_FAILS.search(b) for b in body):
                continue
            found = branch
        floor = (found.group("b1") or found.group("b2") or "").strip("()")
        # A bare zero claims only that something finished; another rate is a
        # second reading of the same machine, not a claim about its speed —
        # unless its name says it is the floor (`min_qps`, `qps_threshold`).
        if floor in ("0", "0.0"):
            continue
        if (_RATE_ONLY.match(floor) or floor in rates) and not _FLOOR_WORD.search(
            floor
        ):
            continue
        named = bound.measurement.search(found.group(0))
        return found.group(0).strip() if named is None else named.group(0)
    return None


def _raced_ratio(
    lines: list[str],
    idx: int,
    ratios: dict[str, tuple[int, re.Pattern[str]]],
    speedup_compare: re.Pattern[str],
    harnessed: set[str],
) -> str | None:
    """The speed ratio line ``idx`` compares with a bound, or ``None`` —
    wherever the comparison stands (an assertion, a branch, a ``return``, a
    continuation line of a ``check(...)`` call): a ratio of two measured
    durations is only ever compared to decide something. A loop's control,
    a comment and prose are not reported; a bare zero is only "it finished"."""
    line = lines[idx]
    if _is_comment(line) or _LOOP_CONTROL.match(line):
        return None
    code = _STRING.sub('""', line.split("  #", 1)[0])
    for pattern in [p for _indent, p in ratios.values()] + [speedup_compare]:
        found = pattern.search(code)
        if found is None:
            continue
        bound = (found.group("b1") or found.group("b2") or "").strip("()")
        if bound in ("0", "0.0"):
            continue
        names = set(re.findall(r"[A-Za-z_]\w*", found.group(0)))
        if names & harnessed:
            continue
        return found.group(0).strip()
    return None


def _docstring_lines(lines: list[str]) -> set[int]:
    """The indices of lines inside a triple-quoted string — prose that may
    well say ``elapsed < 0.4`` while comparing nothing."""
    inside: set[int] = set()
    open_quote = ""
    for idx, line in enumerate(lines):
        if open_quote:
            inside.add(idx)
            if line.count(open_quote) % 2 == 1:
                open_quote = ""
            continue
        for quote in ('"""', "'''"):
            if line.count(quote) % 2 == 1:
                inside.add(idx)
                open_quote = quote
                break
    return inside


def _bounded_measurement(
    lines: list[str],
    idx: int,
    durations: dict[str, tuple[int, _Bound]],
    file_bound: _Bound,
) -> str | None:
    """The measurement line ``idx`` holds to an upper bound, or ``None``: a
    comparison ``m < B`` (``B > m``) outside a loop's control, or a branch
    ``if m > B:`` whose body fails the test. String literals are blanked
    first — a label saying ``elapsed < 5`` compares nothing."""
    line = lines[idx]
    if _is_comment(line) or _LOOP_CONTROL.match(line):
        return None
    code = _STRING.sub('""', line.split("  #", 1)[0])
    for bound in [b for _indent, b in durations.values()] + [file_bound]:
        found = bound.upper.search(code)
        if found is None:
            branch = bound.over.search(code)
            body = _branch_body(lines, idx)
            if branch is None or not any(_FAILS.search(b) for b in body):
                continue
            found = branch
        named = bound.measurement.search(found.group(0))
        return found.group(0).strip() if named is None else named.group(0)
    return None


def _converged_above(lines: list[str], idx: int) -> bool:
    """True if this count read is the predicate of a bounded wait just above it."""
    return any(
        _CONVERGE.search(lines[j])
        for j in range(idx, max(-1, idx - _CONVERGE_WINDOW), -1)
    )


_DEF = re.compile(r"^\s*(?:async\s+)?def\s")


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def _workers_started(lines: list[str], idx: int, receiver: str) -> bool:
    """True if ``receiver`` was started inside the function holding line ``idx``.

    A started queue decrements on a worker thread; an unstarted one decrements
    on whichever thread called into it, which in a test is the test's own.
    """
    started = re.compile(rf"\b{re.escape(receiver)}\.start\s*\(")
    for j in range(idx - 1, -1, -1):
        if started.search(lines[j]):
            return True
        if _DEF.match(lines[j]):
            return False
    return False


def _in_polling_loop(lines: list[str], idx: int) -> bool:
    """True if the sleep sits inside a for/while whose body it paces."""
    indent = len(lines[idx]) - len(lines[idx].lstrip())
    for j in range(idx - 1, max(-1, idx - 12), -1):
        stripped = lines[j].strip()
        if not stripped:
            continue
        j_indent = len(lines[j]) - len(lines[j].lstrip())
        if j_indent < indent and (
            stripped.startswith("for ") or stripped.startswith("while ")
        ):
            return True
        if j_indent < indent:
            return False
    return False


def main(argv: list[str]) -> int:
    roots = [pathlib.Path(p) for p in argv[1:] or TEST_TREES]
    files: list[pathlib.Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(tree_files(root, "test_*.py")))
        elif root.suffix == ".py":
            files.append(root)

    total = 0
    for f in files:
        for violation in check_file(f):
            print(f"{f}:{violation.lineno}: {violation}")
            total += 1

    if total:
        print(
            f"\nFAILED: {total} assertion(s) whose truth depends on machine speed.\n"
            "Wait for the CONDITION (poll a queue's pending, a watcher's\n"
            "connected flag, an acquire/release balance) instead of sleeping a\n"
            "guessed duration; for a wait on another thread's Event, use\n"
            "hyperdjango.testkit.await_event, which converges on the event or\n"
            "on the thread's exit. OR — for a genuinely bounded negative —\n"
            "annotate it `# timing-window: <what is bounded and why>`.",
            file=sys.stderr,
        )
        return 1
    print(f"OK: no machine-speed-dependent assertions in {len(files)} test files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
