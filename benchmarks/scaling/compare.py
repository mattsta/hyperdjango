"""Before and after, judged across rounds against a measured noise floor.

The question this answers is narrow on purpose: did any measured point get
WORSE, beyond what this machine does to the same code. Everything about the
shape follows from the fact that the answer is otherwise wrong more often than
it is right.

A point is reported as a regression only when both hold:

**Every round agrees.** Deltas are computed per round and a point is called
only when all of them are negative past the threshold. A point whose deltas
straddle zero is the machine talking; on this platform the same tree against
itself has moved a point by −13 % and +25 % in consecutive rounds.

**It is past the floor.** ``--floor A B`` takes two runs of the SAME code and
reads, per point, how far apart they landed. That spread is what this machine
does to identical code right now — thermal state, other load, allocator luck —
and a delta inside it says nothing. Without a floor pair, the floor is zero and
the tool says so: the verdict is then only as good as the assumption that this
machine is quiet, which is exactly the assumption that has been wrong before.

The threshold on top of the floor is −2 %, the platform's stated acceptance
bar for a hot path. Exit status is 1 when any point is a regression, so this is
usable as the performance rung of a release check.

Scaling is judged as well as throughput: a point can hold its one-thread rate
and lose its curve, which is the failure mode this whole package exists for, so
the table prints the speedup on both sides and flags a point whose fraction of
the control fell by more than a tenth.

Usage:
    uv run python -m benchmarks.scaling compare base next
    uv run python -m benchmarks.scaling compare base next --floor base_a base_b
"""

from dataclasses import dataclass, field

from benchmarks.scaling.runner import ScalingRun, load

#: The platform's acceptance bar for a per-request path, in per cent.
REGRESSION_THRESHOLD = -2.0

#: How much of the control curve a point may lose before the SHAPE is called
#: changed, even when throughput held. A tenth is wider than the round-to-round
#: movement seen on any curve that scales, and narrower than every real
#: scaling regression this platform has had.
SCALING_TOLERANCE = 0.10


@dataclass(frozen=True, slots=True)
class PointComparison:
    """One workload at one thread count, before against after."""

    workload: str
    threads: int
    before_ops: float
    after_ops: float
    median_delta: float
    round_deltas: tuple[float, ...]
    floor: float
    before_fraction: float
    after_fraction: float

    @property
    def regressed(self) -> bool:
        """Worse than the bar in EVERY round, past this point's noise floor."""
        if not self.round_deltas:
            return False
        bar = REGRESSION_THRESHOLD - self.floor
        return all(delta < bar for delta in self.round_deltas)

    @property
    def lost_scaling(self) -> bool:
        """Kept its throughput but gave up a tenth of the control's curve."""
        if self.threads == 1 or self.before_fraction <= 0:
            return False
        return (self.before_fraction - self.after_fraction) > SCALING_TOLERANCE


@dataclass(frozen=True, slots=True)
class Comparison:
    """Every comparable point, and whether the pair as a whole passes."""

    before: str
    after: str
    floor_pair: tuple[str, str] | None
    points: tuple[PointComparison, ...] = field(default_factory=tuple)
    missing: tuple[str, ...] = field(default_factory=tuple)

    @property
    def regressions(self) -> tuple[PointComparison, ...]:
        return tuple(p for p in self.points if p.regressed)

    @property
    def scaling_losses(self) -> tuple[PointComparison, ...]:
        return tuple(p for p in self.points if p.lost_scaling and not p.regressed)

    @property
    def passed(self) -> bool:
        return not self.regressions


def require_same_runtime(left: ScalingRun, right: ScalingRun) -> None:
    """Refuse to set two runs side by side unless one interpreter and one native
    build measured both. A point that moved across an interpreter change is not
    a regression or a win of the code under test, and a noise floor taken across
    one is not the machine's noise. The ledger's interpreter report
    (``ledger --from``) is the comparison for that."""
    if left.python_version != right.python_version:
        raise ValueError(
            f"{left.label!r} ran on Python {left.python_version} and "
            f"{right.label!r} on {right.python_version}: measure both on one "
            "interpreter, or fold the new run into the ledger to see what the "
            "interpreter changed"
        )
    if left.native_build != right.native_build:
        raise ValueError(
            f"{left.label!r} loaded the {left.native_build} extension and "
            f"{right.label!r} the {right.native_build} one: measure both on one build"
        )


def noise_floor(left: ScalingRun, right: ScalingRun) -> dict[tuple[str, int], float]:
    """Per-point spread between two runs of the same code, in per cent.

    Read as "this machine moves this point by up to this much on its own", so a
    delta smaller than it is not evidence of anything.
    """
    require_same_runtime(left, right)
    floor: dict[tuple[str, int], float] = {}
    for curve in left.curves:
        other = right.curve(curve.name)
        if other is None or curve.error or other.error:
            continue
        for n in left.threads:
            before, after = curve.ops_per_sec.get(n, 0.0), other.ops_per_sec.get(n, 0.0)
            if before > 0 and after > 0:
                floor[(curve.name, n)] = abs((after - before) / before * 100.0)
    return floor


def compare(
    before: ScalingRun,
    after: ScalingRun,
    floor: dict[tuple[str, int], float] | None = None,
    floor_pair: tuple[str, str] | None = None,
) -> Comparison:
    """Point-by-point comparison of two runs."""
    require_same_runtime(before, after)
    floors = floor or {}
    points: list[PointComparison] = []
    missing: list[str] = []
    for curve in before.curves:
        other = after.curve(curve.name)
        if other is None:
            missing.append(f"{curve.name} (absent from {after.label})")
            continue
        if curve.error or other.error:
            missing.append(f"{curve.name} (not measured: {curve.error or other.error})")
            continue
        rounds = min(len(curve.rounds), len(other.rounds))
        for n in before.threads:
            base = curve.ops_per_sec.get(n, 0.0)
            if base <= 0 or n not in other.ops_per_sec:
                missing.append(f"{curve.name} @{n} (no baseline rate)")
                continue
            deltas = tuple(
                (other.rounds[i][n] - curve.rounds[i][n]) / curve.rounds[i][n] * 100.0
                for i in range(rounds)
                if curve.rounds[i].get(n, 0.0) > 0
            )
            points.append(
                PointComparison(
                    workload=curve.name,
                    threads=n,
                    before_ops=base,
                    after_ops=other.ops_per_sec[n],
                    median_delta=(other.ops_per_sec[n] - base) / base * 100.0,
                    round_deltas=deltas,
                    floor=floors.get((curve.name, n), 0.0),
                    before_fraction=curve.fraction_of_control.get(n, 0.0),
                    after_fraction=other.fraction_of_control.get(n, 0.0),
                )
            )
    return Comparison(
        before=before.label,
        after=after.label,
        floor_pair=floor_pair,
        points=tuple(points),
        missing=tuple(missing),
    )


def print_comparison(result: Comparison) -> None:
    print(f"scaling comparison — {result.before} → {result.after}")
    if result.floor_pair is None:
        print(
            "  noise floor: NONE measured (pass --floor A B, two runs of the "
            "same code, or read every delta as provisional)"
        )
    else:
        print(f"  noise floor from {result.floor_pair[0]} vs {result.floor_pair[1]}")
    current = ""
    for point in result.points:
        if point.workload != current:
            current = point.workload
            print(f"  {current}:")
        spread = " ".join(f"{d:+.1f}%" for d in point.round_deltas)
        verdict = "ok"
        if point.regressed:
            verdict = "REGRESSED"
        elif point.lost_scaling:
            verdict = "LOST SCALING"
        elif point.round_deltas and all(d > 0 for d in point.round_deltas):
            verdict = "faster"
        print(
            f"    {point.threads:>2} threads  {point.before_ops:>14,.0f} → "
            f"{point.after_ops:>14,.0f} ops/s  median {point.median_delta:+6.1f}%"
            f"  floor ±{point.floor:.1f}%  [{spread}]  "
            f"control {point.before_fraction * 100:.0f}%→"
            f"{point.after_fraction * 100:.0f}%  {verdict}"
        )
    for note in result.missing:
        print(f"  not compared: {note}")
    if result.regressions:
        print(
            f"  {len(result.regressions)} point(s) worse than "
            f"{REGRESSION_THRESHOLD:.0f}% past the floor in EVERY round:"
        )
        for point in result.regressions:
            print(f"    {point.workload} @{point.threads} ({point.median_delta:+.1f}%)")
    else:
        print("  no point was worse than the bar in every round")
    for point in result.scaling_losses:
        print(
            f"  scaling shape changed: {point.workload} @{point.threads} kept "
            f"its rate but fell from {point.before_fraction * 100:.0f}% to "
            f"{point.after_fraction * 100:.0f}% of the control"
        )


def run_compare(
    before_label: str, after_label: str, floor_labels: tuple[str, str] | None
) -> int:
    """Load, compare, print, and return the process exit status."""
    before, after = load(before_label), load(after_label)
    floor: dict[tuple[str, int], float] = {}
    if floor_labels is not None:
        floor = noise_floor(load(floor_labels[0]), load(floor_labels[1]))
    result = compare(before, after, floor=floor, floor_pair=floor_labels)
    print_comparison(result)
    return 0 if result.passed else 1
