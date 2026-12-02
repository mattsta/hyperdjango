"""The Stability Rule, as code the benchmark harnesses call instead of restating.

`docs/profiling.md` states the rule every measurement in this repository has to
satisfy before its number may be quoted: at least a million operations or five
seconds of wall time, a warmup, the median of at least three runs with every run
printed, the jitter computed, and no "win" reported when the jitter exceeds five
percent.

Every harness restated some subset of that in its own words, with its own
hardcoded iteration count — and an iteration count is a statement about how fast
the code was on the day it was written. As the platform got faster the counts
stayed put, so `profile_hypernews_cprofile.py` printed "SHORT RUN <5s" for three
of five endpoints and reported their numbers anyway,
`profile_queue_channel_cprofile.py` measured four sections in 2.6 s, 0.9 s,
0.35 s and 0.14 s with no warning at all, and `bench_json_parser.py` and
`bench_string_ops.py` ran a fixed 10,000 and 50,000 iterations once each, with no
median and no jitter — and CLAUDE.md's headline JSON numbers were quoted from the
first of those.

`measure()` fixes that by deriving the iteration count instead of declaring it:
it times a short calibration burst, computes how many operations the requested
floor needs at that rate, and only then starts scoring. A harness asks for a
duration; the machine decides the count. That makes the rule hold on a faster
machine and on a faster build, which a literal never can.

Usage:

    from _stability import Stability, measure

    result = measure("json_loads tiny", lambda: fast_json_loads(payload))
    print(result.line())
    if not result.is_admissible:
        ...  # jitter too high to quote — say so rather than publishing it

Nothing here imports the framework: a measurement helper that pulled in the
thing being measured would warm the caches it is trying to observe.
"""

import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass, field

#: Seconds of scored wall time one run must reach. The rule's floor.
MIN_RUN_SECONDS = 5.0

#: Operations that satisfy the rule on their own, for work too fast for the
#: clock to resolve at any smaller count.
MIN_RUN_OPS = 1_000_000

#: Scored runs. An odd count means the median IS one of the runs.
DEFAULT_RUNS = 3

#: Above this spread the median is not a number worth quoting.
MAX_ADMISSIBLE_JITTER_PCT = 5.0

#: Operations used to estimate the rate before scoring starts. Large enough to
#: get past the interpreter's per-call-site caches, small enough to be free.
CALIBRATION_OPS = 2_000


@dataclass(frozen=True, slots=True)
class Stability:
    """What one measurement was asked to satisfy.

    Every field is the rule from `docs/profiling.md`, so a harness states its
    intent by overriding one of them rather than by hardcoding a loop count.
    """

    min_seconds: float = MIN_RUN_SECONDS
    min_ops: int = MIN_RUN_OPS
    runs: int = DEFAULT_RUNS
    warmup_ops: int = CALIBRATION_OPS
    max_jitter_pct: float = MAX_ADMISSIBLE_JITTER_PCT
    #: Upper bound on the derived iteration count, so a pathologically fast
    #: operation cannot turn a 5-second floor into an hour of looping.
    max_ops: int = 50_000_000
    #: Multiplier on the derived count. The count is computed from a
    #: calibration burst, and a scored run a few percent faster than that burst
    #: would otherwise land just under the floor and be rejected for a reason
    #: that says nothing about the measurement.
    duration_cushion: float = 1.15


@dataclass(frozen=True, slots=True)
class Measurement:
    """The result of applying the rule, including whether it was satisfied."""

    name: str
    ops_per_run: int
    per_run_ns: list[float]
    rule: Stability = field(default=Stability())

    @property
    def median_ns(self) -> float:
        """Median nanoseconds per operation."""
        return statistics.median(self.per_run_ns)

    @property
    def ops_per_sec(self) -> float:
        return 1e9 / self.median_ns if self.median_ns else 0.0

    @property
    def jitter_pct(self) -> float:
        """Half the spread of the runs, as a percentage of the median."""
        median = self.median_ns
        if not median:
            return 0.0
        return (max(self.per_run_ns) - min(self.per_run_ns)) / median * 100 / 2

    @property
    def seconds_per_run(self) -> float:
        return self.ops_per_run * self.median_ns / 1e9

    @property
    def meets_duration(self) -> bool:
        return (
            self.seconds_per_run >= self.rule.min_seconds
            or self.ops_per_run >= self.rule.min_ops
        )

    @property
    def is_admissible(self) -> bool:
        """Whether this number may be quoted as a result.

        Both halves of the rule: a long enough run, and a spread small enough
        that the median means something.
        """
        return self.meets_duration and self.jitter_pct <= self.rule.max_jitter_pct

    def line(self) -> str:
        """One line carrying the number and everything needed to judge it."""
        runs = ", ".join(f"{ns:,.1f}" for ns in self.per_run_ns)
        verdict = ""
        if not self.meets_duration:
            verdict += f"  SHORT RUN {self.seconds_per_run:.1f}s"
        if self.jitter_pct > self.rule.max_jitter_pct:
            verdict += f"  JITTER >{self.rule.max_jitter_pct:.0f}%"
        return (
            f"{self.name:<40} {self.median_ns:>10,.1f} ns/op  "
            f"{self.ops_per_sec:>14,.0f} ops/sec  "
            f"±{self.jitter_pct:>5.2f}%  "
            f"[{self.ops_per_run:,} × {len(self.per_run_ns)} runs: {runs}]{verdict}"
        )

    def to_dict(self) -> dict[str, float | int | str | bool | list[float]]:
        return {
            "name": self.name,
            "ops_per_run": self.ops_per_run,
            "runs": len(self.per_run_ns),
            "per_run_ns": [round(ns, 2) for ns in self.per_run_ns],
            "median_ns": round(self.median_ns, 2),
            "ops_per_sec": round(self.ops_per_sec, 1),
            "jitter_pct": round(self.jitter_pct, 3),
            "seconds_per_run": round(self.seconds_per_run, 3),
            "meets_duration": self.meets_duration,
            "is_admissible": self.is_admissible,
        }


#: Timed calibration bursts per derived count; the fastest is the rate.
CALIBRATION_BURSTS = 5


def _time_ops(fn: Callable[[], object], ops: int) -> float:
    """Nanoseconds per operation over `ops` calls.

    The loop is a bare `for _ in range(ops)` so the only thing between the two
    clock reads is the call under measurement and the loop itself.
    """
    start = time.perf_counter_ns()
    for _ in range(ops):
        fn()
    return (time.perf_counter_ns() - start) / ops


def derive_ops(fn: Callable[[], object], rule: Stability = Stability()) -> int:
    """How many operations this run needs to satisfy the duration floor.

    Timed from a calibration burst rather than declared, which is the whole
    point: a hardcoded count is a statement about how fast the code was on the
    day it was written, and every one of them in this tree had gone stale.
    """
    # A warm-up burst first (imports, caches, branch history), then the timed
    # bursts that give the rate. Calibrating on a cold burst sized the
    # scored runs for a cold rate — under the Debug and ReleaseSafe builds a
    # run then finished in a seventh of the floor it was asked for.
    #
    # The rate is the FASTEST of several timed bursts. One burst is a fraction
    # of a millisecond, and a preemption inside it makes the operation look
    # slower than it is — the run is then sized for too few operations and
    # finishes under the floor (seen in a full suite: 0.03 s against 0.05 s).
    # Interference can only slow a burst, never speed it up, so the fastest one
    # is the rate; a scored run sized from it meets the floor even when the run
    # itself is slowed.
    _time_ops(fn, rule.warmup_ops)
    per_op_ns = min(_time_ops(fn, rule.warmup_ops) for _ in range(CALIBRATION_BURSTS))
    if per_op_ns <= 0:
        return rule.min_ops
    needed = int(rule.min_seconds * rule.duration_cushion * 1e9 / per_op_ns) + 1
    return max(rule.warmup_ops, min(needed, rule.max_ops))


def _scored(
    fn: Callable[[], object], units: int, rule: Stability, per_unit: int
) -> tuple[int, list[float]]:
    """Score ``rule.runs`` runs of ``units`` calls, and size again until the
    runs reach the floor — true by construction, not by calibration.

    The calibration's fastest burst survives a preemption inside one burst,
    but not interference that slows EVERY burst (a loaded host that goes
    quiet before the scored runs): the runs then do the calibrated count at
    the true, faster rate and finish under the floor (seen in a full suite:
    0.026 s against 0.05 s). A run that falls short is sized again from the
    rate the scored runs showed and repeated; the count only grows and stops
    at ``rule.max_ops``, so this ends. ``per_unit`` is the operations one
    call performs (a batch), the per-run figures are per operation."""
    cap = max(1, rule.max_ops // max(per_unit, 1))
    while True:
        per_run = [_time_ops(fn, units) / max(per_unit, 1) for _ in range(rule.runs)]
        done = Measurement(
            name="", ops_per_run=units * max(per_unit, 1), per_run_ns=per_run, rule=rule
        )
        if done.meets_duration or units >= cap:
            return units, per_run
        fastest_ns = min(per_run) * max(per_unit, 1)
        needed = int(rule.min_seconds * rule.duration_cushion * 1e9 / fastest_ns) + 1
        units = max(units + 1, min(needed, cap))


def measure(
    name: str, fn: Callable[[], object], rule: Stability = Stability()
) -> Measurement:
    """Warm up, size the run from the measured rate, then score `rule.runs`
    runs — sized again from the runs themselves if they fell short of the
    floor (:func:`_scored`)."""
    ops, per_run = _scored(fn, derive_ops(fn, rule), rule, 1)
    return Measurement(name=name, ops_per_run=ops, per_run_ns=per_run, rule=rule)


def measure_wall(
    name: str,
    fn: Callable[[], object],
    ops_per_call: int,
    rule: Stability = Stability(),
) -> Measurement:
    """Score a callable that performs `ops_per_call` operations per invocation.

    For a harness whose unit of work is a batch — one request through a test
    client, one render, one queue drain — where calling it once is already the
    operation and the per-op cost is the batch divided by its size.
    """
    batch_rule = Stability(
        min_seconds=rule.min_seconds,
        min_ops=rule.min_ops,
        runs=rule.runs,
        warmup_ops=max(1, rule.warmup_ops // max(ops_per_call, 1)),
        max_jitter_pct=rule.max_jitter_pct,
        max_ops=max(1, rule.max_ops // max(ops_per_call, 1)),
        duration_cushion=rule.duration_cushion,
    )
    batches, per_run = _scored(
        fn, derive_ops(fn, batch_rule), rule, max(ops_per_call, 1)
    )
    return Measurement(
        name=name,
        ops_per_run=batches * max(ops_per_call, 1),
        per_run_ns=per_run,
        rule=rule,
    )


def report(measurements: list[Measurement]) -> str:
    """A block of result lines plus the verdict on whether they may be quoted."""
    lines = [m.line() for m in measurements]
    inadmissible = [m.name for m in measurements if not m.is_admissible]
    if inadmissible:
        lines.append("")
        lines.append(
            "NOT ADMISSIBLE — these rows did not satisfy the Stability Rule and "
            "must not be quoted as results: " + ", ".join(inadmissible)
        )
    return "\n".join(lines)
