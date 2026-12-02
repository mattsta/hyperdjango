"""Measure every registered workload, in rounds, and write one typed result.

The output is the unit everything downstream reads: ``compare`` diffs two of
them, ``ledger`` turns one into the committed record. So it carries what a
number means nothing without — the commit it was measured at, the host, the
date, the native build mode, and the machine's own control curve — and it
carries EVERY round rather than just the median.

Why rounds. A single sweep cannot answer "did this get worse" for a curve whose
run-to-run band is wider than the delta being judged, and several of these
curves have a band of twenty per cent or more: measured on this platform, the
same tree against itself moved a point by −13 % and +25 %. One table is a
sample; a verdict is read across rounds, and a point is only called moved when
every round agrees on the direction. Medians are reported because they are
readable, but the rounds are what ``compare`` actually judges.

Inside a round, ``measure_scaling`` runs ``--passes`` alternating sweeps and
takes the median of those, which cancels anything that grows with elapsed time
(clock ramp, allocator fragmentation, load arriving) instead of charging it to
whichever end of the thread list came last.

The control is measured once per round, never once per run: a host that gets
busy halfway through must show that in the control, or every workload measured
after it reads as a regression.

Usage:
    uv run python -m benchmarks.scaling run --label next
    uv run python -m benchmarks.scaling run --area http --seconds 1.5 --repeats 3
    uv run python -m benchmarks.scaling run --only router_resolve_static
"""

import contextlib
import gc
import json
import os
import platform
import subprocess
import sys
import threading
import traceback
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from benchmarks.scaling.core import measure_control, measure_scaling
from benchmarks.scaling.registry import ScalingWorkload, workloads
from hyperdjango.native import build_mode

#: Repository root — the runner writes under ``logs/scaling/`` beneath it.
ROOT = Path(__file__).resolve().parent.parent.parent
LOGS = ROOT / "logs" / "scaling"

#: One thread, a third of the server's threads, and all of them. The middle
#: point is what separates "does not scale at all" from "stops scaling past a
#: point", which are different architecture problems.
DEFAULT_THREADS: tuple[int, ...] = (1, 8, 24)


@dataclass(frozen=True, slots=True)
class WorkloadCurve:
    """One workload's measured curve, medians plus every round behind them."""

    name: str
    area: str
    description: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]
    fraction_of_control: dict[int, float]
    rounds: tuple[dict[int, float], ...]
    collections: dict[int, int]
    error: str = ""


@dataclass(frozen=True, slots=True)
class ScalingRun:
    """Everything one invocation measured, and everything needed to read it."""

    label: str
    commit: str
    branch: str
    host: str
    measured_at: str
    python_version: str
    native_build: str
    # One-minute load average at the moment the sweep started. Recorded because
    # "the machine was quiet" is the assumption every number here rests on, and
    # a reader months later has no other way to check it. Not a gate: this host
    # never reaches zero, and the control curve is the thing that actually says
    # whether parallelism could be demonstrated.
    load_average: float
    threads: tuple[int, ...]
    seconds: float
    repeats: int
    passes: int
    control_speedup: dict[int, float]
    control_rounds: tuple[dict[int, float], ...]
    curves: tuple[WorkloadCurve, ...]
    # Exceptions the interpreter swallowed during the run ("Exception ignored
    # in ..."): a finalizer that raised, a loop torn down out from under its
    # selector. Each is a resource a workload left for the collector, which
    # means the numbers include a collector doing work the measured code never
    # asked for -- so a run with any is refused (``refusal``), with the count
    # and the first one, named by the workload it was emitted during.
    ignored_exceptions: int = 0
    first_ignored_exception: str = ""

    def curve(self, name: str) -> WorkloadCurve | None:
        for found in self.curves:
            if found.name == name:
                return found
        return None


def refusal(run_result: ScalingRun) -> str:
    """Why this run must not be folded or trusted, or "" when it may be."""
    if run_result.ignored_exceptions == 0:
        return ""
    return (
        f"run {run_result.label!r} emitted {run_result.ignored_exceptions} "
        "ignored exception(s) -- a workload left a resource for the collector "
        "to finalize. Close it on the thread that owns it "
        "(benchmarks.scaling.core.at_thread_end). The first:\n"
        f"{run_result.first_ignored_exception}"
    )


@dataclass(slots=True)
class _IgnoredExceptions:
    """``sys.unraisablehook`` for the length of a run: counts, keeps the first.

    The hook is called on whichever thread finalized the object, so the count
    is taken under a lock. Only text is kept -- never the object, which the
    hook would otherwise resurrect.
    """

    during: str = "control"
    count: int = 0
    first: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def hook(self, unraisable: sys.UnraisableHookArgs) -> None:
        what = unraisable.err_msg or "Exception ignored in"
        if unraisable.object is not None:
            what = f"{what}: {type(unraisable.object).__qualname__}"
        text = "".join(
            traceback.format_exception(
                unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback
            )
        )
        with self._lock:
            self.count += 1
            if not self.first:
                self.first = f"during {self.during}: {what}\n{text}"


@contextlib.contextmanager
def _recording_ignored_exceptions() -> Iterator[_IgnoredExceptions]:
    recorder = _IgnoredExceptions()
    previous = sys.unraisablehook
    sys.unraisablehook = recorder.hook
    try:
        yield recorder
    finally:
        sys.unraisablehook = previous


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else 0.0


def _git(*args: str) -> str:
    """A git fact about this checkout, or empty when there is no git here."""
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def covered_changes(before: str, after: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Which of ``paths`` git says changed between two commits of this checkout.

    A ``before`` this repository does not know (a row measured on a commit
    since rewritten, or in another clone) comes back as one entry saying so:
    the code cannot be shown unchanged, so it counts as moved. Only committed
    history is compared — an edit uncommitted when a run was taken is not
    seen, which is why a run meant for the ledger is taken on a clean tree.
    """
    if before == after:
        return ()
    result = subprocess.run(
        ["git", "diff", "--name-only", before, after, "--", *paths],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return (f"{before[:10]} is not a commit in this checkout",)
    return tuple(line for line in result.stdout.splitlines() if line)


def _speedups(medians: dict[int, float], threads: tuple[int, ...]) -> dict[int, float]:
    base = medians.get(threads[0], 0.0)
    if base <= 0:
        return {n: 0.0 for n in threads}
    return {n: medians[n] / base for n in threads}


def _measure_one(
    workload: ScalingWorkload,
    threads: tuple[int, ...],
    seconds: float,
    repeats: int,
    passes: int,
    control_speedup: dict[int, float],
) -> WorkloadCurve:
    """Run one workload for every round, or record why it could not run."""
    rounds: list[dict[int, float]] = []
    collections: dict[int, int] = {}
    error = ""
    try:
        if workload.setup is not None:
            workload.setup()
        for _ in range(repeats):
            result = measure_scaling(
                workload.make_work,
                threads,
                seconds,
                label=workload.name,
                repeats=passes,
            )
            rounds.append(
                {
                    p.threads: p.ops_per_sec * workload.ops_per_call
                    for p in result.points
                }
            )
            collections = {p.threads: p.collections for p in result.points}
    except Exception as exc:  # blind-except: one unmeasurable workload must not
        # end a twenty-minute sweep; the failure is recorded on the curve, the
        # ledger refuses to give it a verdict, and the run carries on.
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if workload.teardown is not None:
            workload.teardown()

    if error or not rounds:
        empty = dict.fromkeys(threads, 0.0)
        return WorkloadCurve(
            name=workload.name,
            area=workload.area,
            description=workload.description,
            ops_per_sec=empty,
            ns_per_op=dict(empty),
            speedup=dict(empty),
            fraction_of_control=dict(empty),
            rounds=(),
            collections=dict.fromkeys(threads, 0),
            error=error or "no rounds completed",
        )

    medians = {n: _median([r[n] for r in rounds]) for n in threads}
    speedup = _speedups(medians, threads)
    return WorkloadCurve(
        name=workload.name,
        area=workload.area,
        description=workload.description,
        ops_per_sec=medians,
        # Per-operation cost as one thread's share: n threads doing v ops/s
        # aggregate spend n/v seconds each per operation.
        ns_per_op={n: (n / v) * 1e9 if v > 0 else 0.0 for n, v in medians.items()},
        speedup=speedup,
        # How much of the machine's own demonstrated parallelism this workload
        # captured. The absolute speedup is meaningless without it: 4x is
        # excellent on a host whose control reaches 4.2x and a finding on one
        # that reaches 12x.
        fraction_of_control={
            n: speedup[n] / control_speedup[n] if control_speedup[n] > 0 else 0.0
            for n in threads
        },
        rounds=tuple(rounds),
        collections=collections,
    )


def run(
    label: str,
    threads: tuple[int, ...] = DEFAULT_THREADS,
    seconds: float = 1.0,
    repeats: int = 2,
    passes: int = 3,
    area: str = "",
    only: tuple[str, ...] = (),
    with_database: bool = False,
) -> ScalingRun:
    """Measure the selected workloads and return the run (nothing written)."""
    chosen = workloads(area=area, only=only, with_database=with_database)
    if not chosen:
        raise ValueError(
            "no workloads selected — check --area/--only, and pass "
            "--with-database for the ones that need PostgreSQL"
        )
    return measure_run(label, chosen, threads, seconds, repeats, passes)


def measure_run(
    label: str,
    chosen: Sequence[ScalingWorkload],
    threads: tuple[int, ...] = DEFAULT_THREADS,
    seconds: float = 1.0,
    repeats: int = 2,
    passes: int = 3,
) -> ScalingRun:
    """Measure exactly ``chosen`` (the registry's selection, or a test's own
    workloads) with every ignored exception recorded onto the run."""
    control_rounds: list[dict[int, float]] = []
    curves: list[WorkloadCurve] = []
    with _recording_ignored_exceptions() as ignored:
        for _ in range(repeats):
            control = measure_control(threads, seconds)
            control_rounds.append({n: control.speedup_at(n) for n in threads})
        control_speedup = {n: _median([r[n] for r in control_rounds]) for n in threads}

        for workload in chosen:
            print(f"  measuring {workload.name} …", flush=True)
            ignored.during = workload.name
            curves.append(
                _measure_one(
                    workload, threads, seconds, repeats, passes, control_speedup
                )
            )
            # What the workload left unreachable is finalized now, while it is
            # still the workload an ignored exception is charged to.
            gc.collect()

    return ScalingRun(
        label=label,
        commit=_git("rev-parse", "HEAD"),
        branch=_git("rev-parse", "--abbrev-ref", "HEAD"),
        host=platform.node(),
        measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
        python_version=sys.version.split()[0],
        load_average=os.getloadavg()[0],
        native_build=build_mode,
        threads=threads,
        seconds=seconds,
        repeats=repeats,
        passes=passes,
        control_speedup=control_speedup,
        control_rounds=tuple(control_rounds),
        curves=tuple(curves),
        ignored_exceptions=ignored.count,
        first_ignored_exception=ignored.first,
    )


def _thread_map(raw: dict[str, float]) -> dict[int, float]:
    """JSON object keys are strings; thread counts are not."""
    return {int(k): float(v) for k, v in raw.items()}


def to_json(run_result: ScalingRun) -> str:
    return json.dumps(
        {
            "label": run_result.label,
            "commit": run_result.commit,
            "branch": run_result.branch,
            "host": run_result.host,
            "measured_at": run_result.measured_at,
            "python_version": run_result.python_version,
            "load_average": run_result.load_average,
            "native_build": run_result.native_build,
            "threads": list(run_result.threads),
            "seconds": run_result.seconds,
            "repeats": run_result.repeats,
            "passes": run_result.passes,
            "control_speedup": {
                str(k): v for k, v in run_result.control_speedup.items()
            },
            "control_rounds": [
                {str(k): v for k, v in r.items()} for r in run_result.control_rounds
            ],
            "curves": [
                {
                    "name": c.name,
                    "area": c.area,
                    "description": c.description,
                    "ops_per_sec": {str(k): v for k, v in c.ops_per_sec.items()},
                    "ns_per_op": {str(k): v for k, v in c.ns_per_op.items()},
                    "speedup": {str(k): v for k, v in c.speedup.items()},
                    "fraction_of_control": {
                        str(k): v for k, v in c.fraction_of_control.items()
                    },
                    "rounds": [{str(k): v for k, v in r.items()} for r in c.rounds],
                    "collections": {str(k): v for k, v in c.collections.items()},
                    "error": c.error,
                }
                for c in run_result.curves
            ],
            "ignored_exceptions": run_result.ignored_exceptions,
            "first_ignored_exception": run_result.first_ignored_exception,
        },
        indent=2,
    )


def from_json(text: str) -> ScalingRun:
    raw = json.loads(text)
    return ScalingRun(
        label=raw["label"],
        commit=raw["commit"],
        branch=raw["branch"],
        host=raw["host"],
        measured_at=raw["measured_at"],
        python_version=raw["python_version"],
        load_average=float(raw["load_average"]),
        native_build=raw["native_build"],
        threads=tuple(int(n) for n in raw["threads"]),
        seconds=float(raw["seconds"]),
        repeats=int(raw["repeats"]),
        passes=int(raw["passes"]),
        control_speedup=_thread_map(raw["control_speedup"]),
        control_rounds=tuple(_thread_map(r) for r in raw["control_rounds"]),
        curves=tuple(
            WorkloadCurve(
                name=c["name"],
                area=c["area"],
                description=c["description"],
                ops_per_sec=_thread_map(c["ops_per_sec"]),
                ns_per_op=_thread_map(c["ns_per_op"]),
                speedup=_thread_map(c["speedup"]),
                fraction_of_control=_thread_map(c["fraction_of_control"]),
                rounds=tuple(_thread_map(r) for r in c["rounds"]),
                collections={int(k): int(v) for k, v in c["collections"].items()},
                error=c["error"],
            )
            for c in raw["curves"]
        ),
        ignored_exceptions=int(raw["ignored_exceptions"]),
        first_ignored_exception=raw["first_ignored_exception"],
    )


def result_path(label: str) -> Path:
    return LOGS / f"{label}.json"


def write(run_result: ScalingRun) -> Path:
    LOGS.mkdir(parents=True, exist_ok=True)
    out = result_path(run_result.label)
    out.write_text(to_json(run_result))
    return out


def load(label: str) -> ScalingRun:
    """Load by label, or by path when the label looks like one."""
    candidate = Path(label)
    path = candidate if candidate.suffix == ".json" else result_path(label)
    return from_json(path.read_text())


def print_run(run_result: ScalingRun) -> None:
    print(
        f"scaling run — {run_result.label} @ {run_result.commit[:12]} "
        f"({run_result.native_build}, {run_result.host}, "
        f"{run_result.seconds}s × {run_result.passes} passes × "
        f"{run_result.repeats} rounds)"
    )
    control = "  ".join(
        f"{n}:{v:.2f}x" for n, v in sorted(run_result.control_speedup.items())
    )
    print(
        f"  control (no shared state): {control}"
        f"   (host load at start {run_result.load_average:.2f})"
    )
    if run_result.ignored_exceptions:
        print(f"  REFUSED — {refusal(run_result)}")
    for curve in run_result.curves:
        if curve.error:
            print(f"  {curve.area}/{curve.name}: NOT MEASURED — {curve.error}")
            continue
        print(f"  {curve.area}/{curve.name}: {curve.description}")
        for n in run_result.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>14,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>9,.0f} ns/op"
                f"  {curve.speedup[n]:>5.2f}x"
                f"  {curve.fraction_of_control[n] * 100:>5.0f}% of control"
            )
