"""The committed record: what scales, what does not, and what to dig into.

A comparison answers "did this change make it worse". The ledger answers the
other half, which nothing else in the platform was answering: **which paths
never scaled in the first place**. Those are not regressions, so no gate fires
on them and no before/after table shows them — a path that reached 1.6x on
twenty-four threads last release and 1.6x this release passes everything. Left
alone, that is how a platform ends up with a hot path that has been capped at a
quarter of the machine for a year and nobody holding the list.

So the list is a file, it is committed, and every run updates it. Each entry
carries the numbers, the commit and host they were measured on, a verdict, and
a free-text ``deep_dive`` note that survives every update — the note is where
the architecture question goes ("the loop with filters, not the loop", "moves
to Zig in the native span ring"), and the notes are the queue.

Verdicts, and why the thresholds are where they are. The denominator is never
the thread count; it is the machine's OWN control curve measured in the same
run, because a laptop with performance and efficiency cores and a 64-core
server disagree about what perfect looks like, and a loaded host disagrees with
itself.

``scales``      at least 0.75 of the control at 24 threads. Measured on this
                platform, paths built to own their state — a thread-owned
                template renderer, native response serialization — land between
                0.8 and 1.0 of the control, and the remaining quarter is the
                room left for per-call overhead that genuinely cannot scale
                (batch bookkeeping, allocator behaviour, core asymmetry).
``partial``     between 0.4 and 0.75. Something shared is in the path, and it
                costs, but the extra threads still add work. Worth a look, not
                worth stopping for.
``not scaling`` below 0.4. The extra twenty-three threads return less than half
                of what the machine demonstrably had to give. Every instance
                found so far was a real shared touch — a contended reference
                count, a process-wide lock, a stop-the-world collection — and
                none of them was visible in a single-thread benchmark.
``unmeasured``  the run could not measure it. Carried rather than dropped, so a
                workload that silently stops running is visible.

A verdict is not the whole classification. A workload registered with a
``reference`` reason — a stdlib floor, a rejected alternative, the old source a
path moved off, a fixture that shares what production never shares — keeps its
numbers and its verdict and is re-measured on every sweep, because the decision
it documents is only as good as its latest reading. It is listed under
**Reference measurements** instead of the queue: the queue is work somebody can
pick up, and a curve the platform does not run is not that. The registry holds
the declaration (:func:`benchmarks.scaling.registry.references`); the ledger
asks it on every load and every fold rather than keeping a second copy.

Usage:
    uv run python -m benchmarks.scaling ledger --from logs/scaling/next.json
    uv run python -m benchmarks.scaling ledger --note template_render_string="…"
    uv run python -m benchmarks.scaling ledger --show
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from benchmarks.scaling.registry import references as registered_references
from benchmarks.scaling.runner import ScalingRun

HERE = Path(__file__).resolve().parent
LEDGER_JSON = HERE / "ledger.json"
LEDGER_MD = HERE / "LEDGER.md"

#: Fraction of the machine's own control curve, at the widest thread count.
SCALES_AT = 0.75
NOT_SCALING_BELOW = 0.40

VERDICT_SCALES = "scales"
VERDICT_PARTIAL = "partial"
VERDICT_NOT_SCALING = "not scaling"
VERDICT_UNMEASURED = "unmeasured"

#: Verdicts whose entries are the deep-dive queue.
QUEUE_VERDICTS = (VERDICT_NOT_SCALING, VERDICT_PARTIAL)


@dataclass(frozen=True, slots=True)
class PendingWorkload:
    """A path measured somewhere else that the registry's sweep has not measured yet.

    The queue has to be complete to be worth holding, and a finding does not
    stop being one because the harness that found it has not been folded into
    the registry. These are carried here, by hand, until a sweep has measured
    them: the entry says where the first measurement lives so the number can be
    reproduced, and its note is the deep dive so far.

    A pending path may already be registered — registering the workload and
    measuring it are two steps, and the second is a quiet-host sweep nobody
    runs from an agent. The first fold that measures it SEEDS the new ledger
    entry's deep-dive note from ``note`` (:func:`update_from_run`), so what was
    written here survives into the entry, and the registry gate then refuses a
    pending name that has a ledger entry — which forces the line out of this
    list rather than leaving the queue with two entries for one path.
    """

    workload: str
    harness: str
    measured: str
    note: str


#: Measured by a harness, awaiting the registry's first sweep. Each line is a
#: real curve from a program in ``scripts/``; see ``harness`` for it.
AWAITING_REGISTRATION: tuple[PendingWorkload, ...] = ()


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """One workload's standing verdict and the measurement behind it."""

    workload: str
    area: str
    description: str
    verdict: str
    ops_per_sec: dict[int, float]
    speedup: dict[int, float]
    control_speedup: dict[int, float]
    fraction_of_control: dict[int, float]
    commit: str
    measured_at: str
    host: str
    native_build: str
    #: ``sys.version`` of the interpreter the run measured on. Rows measured on
    #: different interpreters are different machines as far as a verdict goes.
    python_version: str
    deep_dive: str = ""
    #: Why the row is kept although the platform does not run it, from the
    #: workload's registration; empty for a platform path. Never written to
    #: ``ledger.json`` — the registry is the one place it is declared.
    reference: str = ""

    @property
    def widest(self) -> int:
        return max(self.speedup) if self.speedup else 0


@dataclass(frozen=True, slots=True)
class Ledger:
    """Every workload's standing verdict, keyed by name, ordered by area."""

    generated_at: str
    entries: tuple[LedgerEntry, ...]

    def entry(self, workload: str) -> LedgerEntry | None:
        for found in self.entries:
            if found.workload == workload:
                return found
        return None

    @property
    def queue(self) -> tuple[LedgerEntry, ...]:
        """The deep-dive queue: every platform path not scaling, worst first."""
        flagged = [
            e for e in self.entries if e.verdict in QUEUE_VERDICTS and not e.reference
        ]
        return tuple(
            sorted(flagged, key=lambda e: e.fraction_of_control.get(e.widest, 0.0))
        )

    @property
    def references(self) -> tuple[LedgerEntry, ...]:
        """Every reference row, whatever its verdict, worst first."""
        kept = [e for e in self.entries if e.reference]
        return tuple(
            sorted(kept, key=lambda e: e.fraction_of_control.get(e.widest, 0.0))
        )


def verdict_for(fraction: float, error: str) -> str:
    """The standing judgement for one workload's widest measured point."""
    if error:
        return VERDICT_UNMEASURED
    if fraction >= SCALES_AT:
        return VERDICT_SCALES
    if fraction < NOT_SCALING_BELOW:
        return VERDICT_NOT_SCALING
    return VERDICT_PARTIAL


def _thread_map(raw: dict[str, float]) -> dict[int, float]:
    return {int(k): float(v) for k, v in raw.items()}


def load() -> Ledger:
    """The committed ledger, or an empty one before the first run."""
    if not LEDGER_JSON.is_file():
        return Ledger(generated_at="", entries=())
    raw = json.loads(LEDGER_JSON.read_text())
    declared = registered_references()
    return Ledger(
        generated_at=raw["generated_at"],
        entries=tuple(
            LedgerEntry(
                workload=e["workload"],
                area=e["area"],
                description=e["description"],
                verdict=e["verdict"],
                ops_per_sec=_thread_map(e["ops_per_sec"]),
                speedup=_thread_map(e["speedup"]),
                control_speedup=_thread_map(e["control_speedup"]),
                fraction_of_control=_thread_map(e["fraction_of_control"]),
                commit=e["commit"],
                measured_at=e["measured_at"],
                host=e["host"],
                native_build=e["native_build"],
                python_version=e["python_version"],
                deep_dive=e["deep_dive"],
                reference=declared.get(e["workload"], ""),
            )
            for e in raw["entries"]
        ),
    )


def update_from_run(run_result: ScalingRun, existing: Ledger) -> Ledger:
    """Fold a run into the ledger, KEEPING every deep-dive note.

    The numbers are replaced; the note is not. A note is the only part of an
    entry a person wrote, and re-measuring is exactly when it would be lost.
    Workloads the run did not measure keep their previous entry, so a targeted
    ``--area`` run updates its area and leaves the rest of the record standing.

    A workload measured for the FIRST time starts with the note its
    :data:`AWAITING_REGISTRATION` line carried, if it had one — the deep dive
    written before the sweep measured it is the entry's note from its first day.
    """
    widest = max(run_result.threads)
    declared = registered_references()
    pending_notes = {p.workload: p.note for p in AWAITING_REGISTRATION}
    updated: dict[str, LedgerEntry] = {e.workload: e for e in existing.entries}
    for curve in run_result.curves:
        previous = updated.get(curve.name)
        updated[curve.name] = LedgerEntry(
            workload=curve.name,
            area=curve.area,
            description=curve.description,
            verdict=verdict_for(
                curve.fraction_of_control.get(widest, 0.0), curve.error
            ),
            ops_per_sec=dict(curve.ops_per_sec),
            speedup=dict(curve.speedup),
            control_speedup=dict(run_result.control_speedup),
            fraction_of_control=dict(curve.fraction_of_control),
            commit=run_result.commit,
            measured_at=run_result.measured_at,
            host=run_result.host,
            native_build=run_result.native_build,
            python_version=run_result.python_version,
            deep_dive=(
                previous.deep_dive
                if previous is not None
                else pending_notes.get(curve.name, "")
            ),
            reference=declared.get(curve.name, ""),
        )
    ordered = sorted(updated.values(), key=lambda e: (e.area, e.workload))
    return Ledger(
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        entries=tuple(ordered),
    )


#: ``(workload, before_commit)`` → the files that workload measures which
#: changed between ``before_commit`` and the run being folded. Empty means the
#: code it measures is the code the row was measured on.
type CodeMoved = Callable[[str, str], tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class InterpreterShift:
    """One workload re-measured on a different interpreter than its entry.

    Fractions are of each run's own control at the widest thread count, so
    the two are comparable although the interpreters are not. A shift is the
    interpreter's only when ``code_moved`` is empty: a row's "before" is from
    whatever commit last measured it, and when the code it covers changed
    since, the move is the code's, the interpreter's, or both, and the report
    says so instead of crediting the interpreter.
    """

    workload: str
    before_python: str
    after_python: str
    before_fraction: float
    after_fraction: float
    before_verdict: str
    after_verdict: str
    before_commit: str
    code_moved: tuple[str, ...]


def interpreter_shifts(
    run_result: ScalingRun, existing: Ledger, code_moved: CodeMoved
) -> tuple[InterpreterShift, ...]:
    """Every workload in ``run_result`` whose entry was measured on another
    interpreter: what folding the run changes, row by row, with the covered
    files that moved since each row's own commit."""
    widest = max(run_result.threads)
    shifts: list[InterpreterShift] = []
    for curve in run_result.curves:
        previous = existing.entry(curve.name)
        if previous is None or previous.python_version == run_result.python_version:
            continue
        after = curve.fraction_of_control.get(widest, 0.0)
        shifts.append(
            InterpreterShift(
                workload=curve.name,
                before_python=previous.python_version,
                after_python=run_result.python_version,
                before_fraction=previous.fraction_of_control.get(widest, 0.0),
                after_fraction=after,
                before_verdict=previous.verdict,
                after_verdict=verdict_for(after, curve.error),
                before_commit=previous.commit,
                code_moved=code_moved(curve.name, previous.commit),
            )
        )
    return tuple(sorted(shifts, key=lambda s: s.after_fraction - s.before_fraction))


def _print_shift_rows(shifts: list[InterpreterShift], with_files: bool) -> None:
    print(f"  {'workload':<44} {'before':>8} {'after':>8}  verdict")
    for s in shifts:
        moved = "" if s.before_verdict == s.after_verdict else f" → {s.after_verdict}"
        print(
            f"  {s.workload:<44} {s.before_fraction:>8.0%} {s.after_fraction:>8.0%}"
            f"  {s.before_verdict}{moved}"
        )
        if with_files:
            print(f"      since {s.before_commit[:10]}: {', '.join(s.code_moved)}")


def print_interpreter_shifts(shifts: tuple[InterpreterShift, ...]) -> None:
    """The fold's interpreter report, worst move first: the rows whose covered
    code is unchanged since they were measured (the interpreter's moves), then
    the rows whose code moved too, each with the files that did."""
    if not shifts:
        return
    pythons = sorted({(s.before_python, s.after_python) for s in shifts})
    print(f"\n  interpreter change: {', '.join(f'{b} → {a}' for b, a in pythons)}")
    alone = [s for s in shifts if not s.code_moved]
    mixed = [s for s in shifts if s.code_moved]
    print(f"  moved by the interpreter alone (covered code unchanged): {len(alone)}")
    _print_shift_rows(alone, with_files=False)
    if mixed:
        print(
            f"\n  code also changed since the row was measured — not the "
            f"interpreter's alone: {len(mixed)}"
        )
        _print_shift_rows(mixed, with_files=True)


def with_note(ledger: Ledger, workload: str, note: str) -> Ledger:
    """Set one entry's deep-dive note, leaving its numbers alone."""
    if ledger.entry(workload) is None:
        raise ValueError(
            f"no ledger entry for {workload!r}. Measure it first: "
            f"`python -m benchmarks.scaling run --only {workload}`"
        )
    entries = tuple(
        LedgerEntry(
            workload=e.workload,
            area=e.area,
            description=e.description,
            verdict=e.verdict,
            ops_per_sec=e.ops_per_sec,
            speedup=e.speedup,
            control_speedup=e.control_speedup,
            fraction_of_control=e.fraction_of_control,
            commit=e.commit,
            measured_at=e.measured_at,
            host=e.host,
            native_build=e.native_build,
            python_version=e.python_version,
            deep_dive=note if e.workload == workload else e.deep_dive,
            reference=e.reference,
        )
        for e in ledger.entries
    )
    return Ledger(generated_at=ledger.generated_at, entries=entries)


def to_json(ledger: Ledger) -> str:
    return json.dumps(
        {
            "generated_at": ledger.generated_at,
            "entries": [
                {
                    "workload": e.workload,
                    "area": e.area,
                    "description": e.description,
                    "verdict": e.verdict,
                    "ops_per_sec": {str(k): v for k, v in e.ops_per_sec.items()},
                    "speedup": {str(k): v for k, v in e.speedup.items()},
                    "control_speedup": {
                        str(k): v for k, v in e.control_speedup.items()
                    },
                    "fraction_of_control": {
                        str(k): v for k, v in e.fraction_of_control.items()
                    },
                    "commit": e.commit,
                    "measured_at": e.measured_at,
                    "host": e.host,
                    "native_build": e.native_build,
                    "python_version": e.python_version,
                    "deep_dive": e.deep_dive,
                }
                for e in ledger.entries
            ],
        },
        indent=2,
    )


def _rate(value: float) -> str:
    return f"{value:,.0f}" if value else "—"


def render_markdown(ledger: Ledger) -> str:
    """The human half of the ledger. Generated — edit notes, not this file."""
    threads = sorted({n for e in ledger.entries for n in e.speedup})
    widest = threads[-1] if threads else 0
    # The middle point separates "never scaled" from "stopped scaling past a
    # point". A two-point run has no middle, and repeating the widest column
    # twice would read as two measurements.
    middle = threads[1] if len(threads) > 2 else 0
    control = ledger.entries[0].control_speedup if ledger.entries else {}
    control_line = "  ".join(f"{n}:{v:.2f}x" for n, v in sorted(control.items()))
    measured = {
        (e.host, e.commit[:12], e.measured_at[:10], e.python_version, e.native_build)
        for e in ledger.entries
    }

    lines = [
        "# Thread scaling ledger",
        "",
        "Generated by `uv run python -m benchmarks.scaling ledger --from "
        "logs/scaling/<label>.json`. The numbers are regenerated by every run; "
        "the **deep dive** notes are written by hand and survive updates.",
        "",
        "A verdict compares a workload's speedup against the machine's OWN "
        f"no-shared-state control measured in the same run (`{control_line}`), "
        "not against the thread count: "
        f"**scales** ≥ {SCALES_AT:.0%} of control at {widest} threads, "
        f"**not scaling** < {NOT_SCALING_BELOW:.0%}, **partial** between. "
        "See `benchmarks/scaling/ledger.py` for why those thresholds.",
        "",
        "Every platform path under **not scaling** and **partial** is the "
        "deep-dive queue: paths where the architecture, not a regression, is "
        "what caps the platform. Nothing else in the repository holds that "
        "list. Rows kept to document a decision — a stdlib floor, a rejected "
        "alternative, a fixture sharing what production never shares — are "
        "measured the same way and listed under **Reference measurements**.",
        "",
    ]
    for host, commit, date, python, build in sorted(measured):
        lines.append(
            f"Measured on `{host}` at `{commit}`, {date}, Python {python} ({build})."
        )
    mid_header = f" {middle}t ops/s |" if middle else ""
    mid_speedup = f" {middle}t |" if middle else ""
    mid_rule = " ---: |" * (2 if middle else 0)
    lines.extend(
        [
            "",
            f"| workload | area |{mid_header} {widest}t ops/s |{mid_speedup} "
            f"{widest}t | % of control | verdict |",
            f"| --- | --- |{mid_rule} ---: | ---: | ---: | --- |",
        ]
    )
    for entry in ledger.entries:
        fraction = entry.fraction_of_control.get(widest, 0.0)
        mid_cells = f" {_rate(entry.ops_per_sec.get(middle, 0.0))} |" if middle else ""
        mid_speed_cell = f" {entry.speedup.get(middle, 0.0):.2f}x |" if middle else ""
        lines.append(
            f"| `{entry.workload}` | {entry.area} |{mid_cells}"
            f" {_rate(entry.ops_per_sec.get(widest, 0.0))} |{mid_speed_cell}"
            f" {entry.speedup.get(widest, 0.0):.2f}x "
            f"| {fraction * 100:.0f}% | {entry.verdict} |"
        )

    lines.extend(["", "## Deep-dive queue", ""])
    if not ledger.queue:
        lines.append("Empty: every measured workload scales. (Re-read that twice.)")
    for entry in ledger.queue:
        fraction = entry.fraction_of_control.get(widest, 0.0)
        lines.extend(
            [
                f"### `{entry.workload}` — {entry.verdict} "
                f"({entry.speedup.get(widest, 0.0):.2f}x of a "
                f"{entry.control_speedup.get(widest, 0.0):.2f}x control, "
                f"{fraction * 100:.0f}%)",
                "",
                entry.description + ".",
                "",
                entry.deep_dive or "_No deep-dive note yet._",
                "",
            ]
        )

    if AWAITING_REGISTRATION:
        lines.extend(
            [
                "",
                "## Awaiting a registered measurement",
                "",
                "Measured by a harness in `scripts/` and not yet by a sweep of "
                "the registry, so the numbers here are not regenerated by a "
                "run. They are part of the same queue; the first sweep that "
                "measures one carries its note into its entry. See "
                "`benchmarks/scaling/ledger.py` for the list.",
                "",
            ]
        )
        for pending in AWAITING_REGISTRATION:
            lines.extend(
                [
                    f"### `{pending.workload}` — {pending.measured}",
                    "",
                    f"Measured by `{pending.harness}`.",
                    "",
                    pending.note,
                    "",
                ]
            )

    if ledger.references:
        lines.extend(
            [
                "",
                "## Reference measurements",
                "",
                "Rows the platform does not run, kept because each documents a "
                "decision: a stdlib floor the platform routes around, a "
                "rejected alternative, the old source a path moved off, or a "
                "fixture that shares an input production never shares. "
                "Measured on every sweep like any other row, so a decision is "
                "re-read whenever the machine is; out of the queue because "
                "none of them is work to pick up.",
                "",
            ]
        )
        for entry in ledger.references:
            fraction = entry.fraction_of_control.get(widest, 0.0)
            lines.extend(
                [
                    f"### `{entry.workload}` — {entry.verdict} "
                    f"({entry.speedup.get(widest, 0.0):.2f}x of a "
                    f"{entry.control_speedup.get(widest, 0.0):.2f}x control, "
                    f"{fraction * 100:.0f}%)",
                    "",
                    entry.description + ".",
                    "",
                    f"**Kept because:** {entry.reference}",
                    "",
                ]
            )
            if entry.deep_dive:
                lines.extend([entry.deep_dive, ""])

    lines.extend(["", "## What scales", ""])
    clean = [
        e for e in ledger.entries if e.verdict == VERDICT_SCALES and not e.reference
    ]
    if clean:
        lines.append(
            ", ".join(f"`{e.workload}`" for e in clean)
            + " — these capture the machine's parallelism, so a change that "
            "moves any of them off this list is a regression in shape even if "
            "its single-thread number improved."
        )
    else:
        lines.append("_Nothing measured here scales. Check the control first._")
    lines.append("")
    return "\n".join(lines)


def write(ledger: Ledger) -> tuple[Path, Path]:
    LEDGER_JSON.write_text(to_json(ledger))
    LEDGER_MD.write_text(render_markdown(ledger))
    return LEDGER_JSON, LEDGER_MD


def print_ledger(ledger: Ledger) -> None:
    if not ledger.entries:
        print("ledger is empty — run `python -m benchmarks.scaling run` first")
        return
    print(f"scaling ledger — {len(ledger.entries)} workloads, {ledger.generated_at}")
    widest = max((e.widest for e in ledger.entries), default=0)
    for entry in ledger.entries:
        fraction = entry.fraction_of_control.get(widest, 0.0)
        kind = "  [reference]" if entry.reference else ""
        print(
            f"  {entry.verdict:>11}  {entry.workload:<28} "
            f"{entry.speedup.get(widest, 0.0):>5.2f}x  "
            f"{fraction * 100:>3.0f}% of control  {entry.area}{kind}"
        )
    if ledger.queue:
        print(f"  deep-dive queue: {len(ledger.queue)} workload(s)")
    if ledger.references:
        print(f"  reference rows: {len(ledger.references)}")
