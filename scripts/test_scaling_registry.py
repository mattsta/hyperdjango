#!/usr/bin/env python3
"""Validation gate: every hot path has a scaling workload, and the ledger is real.

The platform serves on twenty-four threads with the GIL off, and the failure
mode that matters there is invisible to every other test it has: a change that
is correct, is no slower on one thread, and quietly caps aggregate throughput
because it put one shared touch on a per-request path. Two such changes shipped
and were caught only by measuring at width — one at −83 %, one at −89 %.

``benchmarks/scaling`` exists so that measurement is standing rather than
remembered. This gate is the half that cannot be left to a benchmark run:

* **A new hot path gets a workload.** ``REQUIRED_MODULES`` (scripts/_scaling_required.py) is the list of
  per-request modules the platform must be able to answer "does it scale" for.
  Every workload declares which modules it covers; a module on this list with
  no workload fails here. Adding a module to the platform's request path and
  not to this list is the only way past it, and that is a deliberate act in a
  diff rather than an omission nobody notices.
* **The ledger is a real record.** It parses, every entry names a workload that
  still exists, and the verdict thresholds are ordered. A ledger entry for a
  deleted workload is a verdict about nothing.
* **Reference rows are measured but not queued.** A row kept to document a
  decision — a stdlib floor, a rejected alternative, a fixture sharing what
  production never shares — carries a ``reference`` reason on its
  registration; the ledger lists it apart from the deep-dive queue and never
  stores a second copy of the declaration. A pending line's note seeds the
  entry the first sweep folds, so nothing written before a sweep is lost.
* **The registry refuses duplicates and demands descriptions**, because a
  workload with no description is a number in a table that nobody can act on,
  and two workloads under one name silently lose one of them.
* **The harness still runs.** Two workloads, two thread counts, a fraction of a
  second. Nothing about the RESULT is asserted — a gate that asserts a rate
  fails on a loaded runner and teaches everyone to ignore it. It asserts only
  that a curve came back with points at the counts requested.

Reverting the enforcement fails this: delete a workload registration and the
``REQUIRED_MODULES`` check names the uncovered module; drop the description
requirement from ``ScalingWorkload`` and the empty-description check fires.

Usage:
    uv run hyper-test scaling_registry
    uv run python scripts/test_scaling_registry.py

Measured peak RSS: 218 MB (one interpreter, two threads, every unswept row's
fixtures built once).
"""

# hyper-test: unit
# hyper-test-concurrency: exclusive

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ is repository-only — it is not installed, so the root has to
    # be on the path before the package under test can be imported at all.
    sys.path.insert(0, str(_ROOT))

from _scaling_required import REQUIRED_MODULES  # noqa: E402

from benchmarks.scaling import ledger as ledger_mod  # noqa: E402
from benchmarks.scaling.compare import (  # noqa: E402
    REGRESSION_THRESHOLD,
    Comparison,
    PointComparison,
    compare,
    noise_floor,
)
from benchmarks.scaling.registry import (  # noqa: E402
    ScalingWorkload,
    areas,
    covered_modules,
    references,
    register,
    unregister,
    workloads,
)
from benchmarks.scaling.runner import (  # noqa: E402
    ScalingRun,
    WorkloadCurve,
    covered_changes,
    from_json,
    run,
    to_json,
)

#: The two cheapest workloads, for the smoke run. Cheap so the gate stays fast;
#: two so the runner's per-workload loop is actually exercised.
SMOKE: tuple[str, ...] = ("get_setting_bool", "json_dumps")


def _noop_make_work(_index: int):
    def work(_i: int) -> None:
        return

    return work


def test_every_workload_is_complete() -> None:
    every = workloads(with_database=True)
    check("workloads are registered", len(every) >= 15, f"{len(every)} registered")
    names = [w.name for w in every]
    check("names are unique", len(names) == len(set(names)), f"{names}")
    check("areas are populated", len(areas()) >= 5, f"{areas()}")
    for workload in every:
        check(f"{workload.name}: has an area", bool(workload.area))
        check(f"{workload.name}: has a description", bool(workload.description.strip()))
        check(f"{workload.name}: declares coverage", bool(workload.covers))
        check(
            f"{workload.name}: ops_per_call is at least 1", workload.ops_per_call >= 1
        )


def test_every_required_module_is_measured() -> None:
    covered = covered_modules()
    for module in REQUIRED_MODULES:
        check(
            f"{module} has a scaling workload",
            module in covered,
            "on the platform's per-request path with nothing measuring how it "
            "scales — register a workload in benchmarks/scaling/workloads/",
        )
    for module in sorted(covered):
        check(f"{module} exists", (_ROOT / module).is_file())


def test_registry_refuses_a_duplicate() -> None:
    def make(description: str) -> ScalingWorkload:
        return ScalingWorkload(
            name="gate_probe_workload",
            area="gate",
            make_work=_noop_make_work,
            description=description,
            covers=("hyperdjango/conf.py",),
        )

    register(lambda: make("first"))
    register(lambda: make("first"))  # identical: a no-op, not an error
    conflicted = False
    try:
        register(lambda: make("second"))
    except ValueError:
        conflicted = True
    check("a different workload under a bound name raises", conflicted)

    empty_rejected = False
    try:
        ScalingWorkload(
            name="gate_probe_empty",
            area="gate",
            make_work=_noop_make_work,
            description="   ",
            covers=("hyperdjango/conf.py",),
        )
    except ValueError:
        empty_rejected = True
    check("an empty description is refused", empty_rejected)

    uncovered_rejected = False
    try:
        ScalingWorkload(
            name="gate_probe_uncovered",
            area="gate",
            make_work=_noop_make_work,
            description="covers nothing real",
            covers=("hyperdjango/does_not_exist.py",),
        )
    except ValueError:
        uncovered_rejected = True
    check("a covers path that is not a file is refused", uncovered_rejected)

    check("the probe is removed again", unregister("gate_probe_workload"))
    check(
        "the registry is as it was found",
        "gate_probe_workload" not in {w.name for w in workloads(with_database=True)},
    )


def test_ledger_is_a_real_record() -> None:
    check("ledger.json is committed", ledger_mod.LEDGER_JSON.is_file())
    check("LEDGER.md is committed", ledger_mod.LEDGER_MD.is_file())
    raw = json.loads(ledger_mod.LEDGER_JSON.read_text())
    check("ledger json has entries", bool(raw["entries"]))

    ledger = ledger_mod.load()
    known = {w.name for w in workloads(with_database=True)}
    for entry in ledger.entries:
        check(
            f"ledger entry {entry.workload} names a registered workload",
            entry.workload in known,
            "a verdict about a workload that no longer exists",
        )
        check(
            f"ledger entry {entry.workload} has a verdict",
            entry.verdict
            in {
                ledger_mod.VERDICT_SCALES,
                ledger_mod.VERDICT_PARTIAL,
                ledger_mod.VERDICT_NOT_SCALING,
                ledger_mod.VERDICT_UNMEASURED,
            },
            entry.verdict,
        )
        check(
            f"ledger entry {entry.workload} records where it was measured",
            bool(entry.commit) and bool(entry.host) and bool(entry.measured_at),
        )

    measured = {e.workload for e in ledger.entries}
    for pending in ledger_mod.AWAITING_REGISTRATION:
        check(
            f"pending {pending.workload} has not been measured by a sweep yet",
            pending.workload not in measured,
            "the ledger has an entry for it now, which the fold seeded from "
            "this line's note — so the hand-written line has to go, otherwise "
            "the queue holds two entries for one path and only one of them is "
            "ever re-measured",
        )
        check(f"pending {pending.workload} has a note", bool(pending.note.strip()))
        # The named harness is checked for SHAPE, not existence: the program
        # that first measured a path can be retired once the registry measures
        # it. What keeps the list honest is the check above — once a sweep has
        # measured the workload, the hand-written entry has to go.
        check(
            f"pending {pending.workload} names a harness",
            pending.harness.startswith("scripts/") and pending.harness.endswith(".py"),
            pending.harness,
        )
        check(
            f"pending {pending.workload} states what was measured",
            bool(pending.measured),
        )

    check(
        "thresholds are ordered",
        0.0 < ledger_mod.NOT_SCALING_BELOW < ledger_mod.SCALES_AT <= 1.0,
    )
    check(
        "a full-control workload scales",
        ledger_mod.verdict_for(1.0, "") == ledger_mod.VERDICT_SCALES,
    )
    check(
        "a tenth-of-control workload does not",
        ledger_mod.verdict_for(0.1, "") == ledger_mod.VERDICT_NOT_SCALING,
    )
    check(
        "a half-control workload is partial",
        ledger_mod.verdict_for(0.5, "") == ledger_mod.VERDICT_PARTIAL,
    )
    check(
        "an unmeasurable workload gets no verdict",
        ledger_mod.verdict_for(1.0, "boom") == ledger_mod.VERDICT_UNMEASURED,
    )
    check(
        "the deep-dive queue is exactly the non-scaling platform paths",
        {e.workload for e in ledger.queue}
        == {
            e.workload
            for e in ledger.entries
            if e.verdict in ledger_mod.QUEUE_VERDICTS and not e.reference
        },
    )


def test_ledger_keeps_a_note_across_an_update() -> None:
    """A note is the only hand-written part of an entry; re-measuring must keep it."""
    ledger = ledger_mod.load()
    if not ledger.entries:
        check("ledger has entries to update", False)
        return
    subject = ledger.entries[0]
    noted = ledger_mod.with_note(ledger, subject.workload, "gate note, not written out")
    check(
        "the note is set",
        noted.entry(subject.workload).deep_dive == "gate note, not written out",
    )
    curve = WorkloadCurve(
        name=subject.workload,
        area=subject.area,
        description=subject.description,
        ops_per_sec={1: 10.0, 24: 20.0},
        ns_per_op={1: 1.0, 24: 1.0},
        speedup={1: 1.0, 24: 2.0},
        fraction_of_control={1: 1.0, 24: 0.5},
        rounds=({1: 10.0, 24: 20.0},),
        collections={1: 0, 24: 0},
    )
    synthetic = ScalingRun(
        label="gate",
        commit="0" * 40,
        branch="gate",
        host="gate",
        measured_at="2026-01-01T00:00:00+00:00",
        python_version="3.14.0",
        native_build="ReleaseFast",
        load_average=1.5,
        threads=(1, 24),
        seconds=0.1,
        repeats=1,
        passes=1,
        control_speedup={1: 1.0, 24: 4.0},
        control_rounds=({1: 1.0, 24: 4.0},),
        curves=(curve,),
    )
    updated = ledger_mod.update_from_run(synthetic, noted)
    entry = updated.entry(subject.workload)
    check(
        "the note survived a re-measurement",
        entry.deep_dive == "gate note, not written out",
    )
    check("the numbers were replaced", entry.speedup[24] == 2.0)
    check(
        "the verdict followed the new numbers",
        entry.verdict == ledger_mod.VERDICT_PARTIAL,
    )
    check(
        "rendering the ledger produces a table and a queue",
        "Deep-dive queue" in ledger_mod.render_markdown(updated),
    )
    check("a run round-trips through json", from_json(to_json(synthetic)) == synthetic)


def _synthetic_run(names_and_areas: tuple[tuple[str, str], ...]) -> ScalingRun:
    """A run that measured ``names_and_areas`` at a quarter of a 4x control."""
    curves = tuple(
        WorkloadCurve(
            name=name,
            area=area,
            description=f"{name} under the gate",
            ops_per_sec={1: 10.0, 24: 10.0},
            ns_per_op={1: 1.0, 24: 1.0},
            speedup={1: 1.0, 24: 1.0},
            fraction_of_control={1: 1.0, 24: 0.25},
            rounds=({1: 10.0, 24: 10.0},),
            collections={1: 0, 24: 0},
        )
        for name, area in names_and_areas
    )
    return ScalingRun(
        label="gate",
        commit="0" * 40,
        branch="gate",
        host="gate",
        measured_at="2026-01-01T00:00:00+00:00",
        python_version="3.14.0",
        native_build="ReleaseFast",
        load_average=1.5,
        threads=(1, 24),
        seconds=0.1,
        repeats=1,
        passes=1,
        control_speedup={1: 1.0, 24: 4.0},
        control_rounds=({1: 1.0, 24: 4.0},),
        curves=curves,
    )


def test_reference_rows_are_measured_but_not_queued() -> None:
    """A reference row keeps its curve and leaves the deep-dive queue.

    The queue is work somebody can pick up. A row kept to document a decision
    — a stdlib floor, a rejected alternative, a fixture sharing what the
    platform never shares — reads "not scaling" forever by design, and left in
    the queue it buries the platform paths that are the actual work. The
    declaration lives on the registration and nowhere else, so the ledger has
    to pick it up on every fold and every load.
    """
    blank_rejected = False
    try:
        ScalingWorkload(
            name="gate_probe_blank_reference",
            area="gate",
            make_work=_noop_make_work,
            description="a reference with no reason",
            covers=("hyperdjango/conf.py",),
            reference="   ",
        )
    except ValueError:
        blank_rejected = True
    check("a blank reference reason is refused", blank_rejected)

    register(
        lambda: ScalingWorkload(
            name="gate_probe_reference",
            area="gate",
            make_work=_noop_make_work,
            description="a floor the platform routes around",
            covers=("hyperdjango/conf.py",),
            reference="documents the floor the gate routes around",
        )
    )
    register(
        lambda: ScalingWorkload(
            name="gate_probe_platform",
            area="gate",
            make_work=_noop_make_work,
            description="a platform path that does not scale",
            covers=("hyperdjango/conf.py",),
        )
    )
    try:
        check(
            "the registry reports the declared reason",
            references().get("gate_probe_reference")
            == "documents the floor the gate routes around",
        )
        check(
            "a platform path is not a reference",
            "gate_probe_platform" not in references(),
        )
        folded = ledger_mod.update_from_run(
            _synthetic_run(
                (("gate_probe_reference", "gate"), ("gate_probe_platform", "gate"))
            ),
            ledger_mod.Ledger(generated_at="", entries=()),
        )
        reference_entry = folded.entry("gate_probe_reference")
        platform_entry = folded.entry("gate_probe_platform")
        check(
            "a reference row still gets its verdict from the curve",
            reference_entry.verdict == ledger_mod.VERDICT_NOT_SCALING,
            reference_entry.verdict,
        )
        check(
            "the fold carries the registry's reason onto the entry",
            reference_entry.reference == "documents the floor the gate routes around",
        )
        queued = {e.workload for e in folded.queue}
        check(
            "the reference row is not in the queue",
            "gate_probe_reference" not in queued,
        )
        check(
            "the platform row with the same curve is", "gate_probe_platform" in queued
        )
        check(
            "the reference row is listed as a reference",
            {e.workload for e in folded.references} == {"gate_probe_reference"},
        )
        noted = ledger_mod.with_note(folded, "gate_probe_reference", "why it reads low")
        check(
            "setting a note keeps the reference",
            noted.entry("gate_probe_reference").reference
            == "documents the floor the gate routes around",
        )
        rendered = ledger_mod.render_markdown(noted)
        queue_part, _, rest = rendered.partition("## Reference measurements")
        check("the rendered ledger has a reference section", bool(rest))
        check(
            "the reference row is rendered in it, with its reason and note",
            "`gate_probe_reference`" in rest
            and "**Kept because:** documents the floor the gate routes around" in rest
            and "why it reads low" in rest,
        )
        check(
            "and not in the queue section",
            "`gate_probe_reference`"
            not in queue_part.partition("## Deep-dive queue")[2],
        )
        check(
            "the reason is not written to ledger.json — the registry declares it",
            "documents the floor" not in ledger_mod.to_json(noted),
        )
    finally:
        unregister("gate_probe_reference")
        unregister("gate_probe_platform")

    committed = ledger_mod.load()
    declared = references()
    for entry in committed.entries:
        check(
            f"committed entry {entry.workload} carries the registry's classification",
            entry.reference == declared.get(entry.workload, ""),
        )
    check(
        "no committed reference row is in the deep-dive queue",
        not any(e.reference for e in committed.queue),
    )


def test_a_first_measurement_inherits_its_pending_note() -> None:
    """The note written before a sweep measured a path survives the sweep.

    A pending line's note is the deep dive so far. The fold that first
    measures the workload is exactly when it would be dropped — the line is
    then removed, which the gate demands — so the fold seeds the new entry
    with it, and a later fold keeps whatever the entry holds by then.
    """
    pending = ledger_mod.AWAITING_REGISTRATION
    if not pending:
        check("no pending lines to carry", True)
        return
    run_result = _synthetic_run(tuple((p.workload, "gate") for p in pending))
    folded = ledger_mod.update_from_run(
        run_result, ledger_mod.Ledger(generated_at="", entries=())
    )
    for line in pending:
        check(
            f"{line.workload}: the first fold seeds the note from its pending line",
            folded.entry(line.workload).deep_dive == line.note,
        )
    renoted = ledger_mod.with_note(folded, pending[0].workload, "rewritten by hand")
    refolded = ledger_mod.update_from_run(run_result, renoted)
    check(
        "a later fold keeps the entry's own note, not the pending one",
        refolded.entry(pending[0].workload).deep_dive == "rewritten by hand",
    )


def _git(*args: str, env: dict[str, str], stdin: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=_ROOT,
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return result.stdout.strip()


#: The one path the synthetic commit changes, and one it leaves alone.
_TOUCHED = "README.md"
_UNTOUCHED = "hyperdjango/where.py"


def test_covered_changes_reads_the_commit_gap() -> None:
    """The interpreter report asks git which covered files changed between a
    row's commit and the run's.

    Checked against a commit made for the purpose: HEAD's tree with one file
    changed, written into a temporary object directory that borrows this
    checkout's objects (GIT_ALTERNATE_OBJECT_DIRECTORIES) -- so the answer is
    known, nothing is written to the repository, and the checkout's depth does
    not matter (CI's is one commit, with no HEAD~1 to diff against)."""
    with tempfile.TemporaryDirectory() as tmp:
        # env-boundary: git takes its object directory, index and identity
        # from the environment; covered_changes inherits it below.
        base_env = dict(os.environ)
        objects = _git(
            "rev-parse", "--path-format=absolute", "--git-path", "objects", env=base_env
        )
        env = base_env | {
            "GIT_OBJECT_DIRECTORY": str(Path(tmp) / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_AUTHOR_NAME": "scaling registry test",
            "GIT_AUTHOR_EMAIL": "scaling@test.invalid",
            "GIT_COMMITTER_NAME": "scaling registry test",
            "GIT_COMMITTER_EMAIL": "scaling@test.invalid",
        }
        (Path(tmp) / "objects").mkdir()
        head = _git("rev-parse", "HEAD", env=env)
        _git("read-tree", head, env=env)
        blob = _git("hash-object", "-w", "--stdin", env=env, stdin="changed\n")
        _git("update-index", "--cacheinfo", f"100644,{blob},{_TOUCHED}", env=env)
        tree = _git("write-tree", env=env)
        child = _git("commit-tree", tree, "-p", head, "-m", "synthetic", env=env)
        with patch.dict(os.environ, env):
            check(
                "the same commit moved nothing",
                covered_changes(child, child, (_TOUCHED,)) == (),
            )
            check(
                "the file the commit changed is reported",
                covered_changes(head, child, (_TOUCHED, _UNTOUCHED)) == (_TOUCHED,),
                covered_changes(head, child, (_TOUCHED, _UNTOUCHED)),
            )
            check(
                "a file the commit did not touch is not reported",
                covered_changes(head, child, (_UNTOUCHED,)) == (),
            )
            unknown = covered_changes("0" * 40, child, (_UNTOUCHED,))
            check(
                "a commit this checkout does not know counts as moved, and says why",
                len(unknown) == 1 and "not a commit in this checkout" in unknown[0],
                unknown,
            )


def test_the_ledger_names_its_interpreter() -> None:
    """Every row says which interpreter measured it, and nothing compares
    across an interpreter without saying so.

    A verdict is a fraction of the control measured in the SAME run, so a row
    is only comparable to a row the same interpreter and build produced. The
    ledger used to drop the interpreter on fold, so a 3.15 run folded over 3.14
    rows would have rewritten the record with nothing saying the ground moved.
    """
    ledger = ledger_mod.load()
    unnamed = [e.workload for e in ledger.entries if not e.python_version]
    check("every ledger row names its interpreter", not unnamed, unnamed[:5])

    run = _synthetic_run((("gate_probe_interp", "gate"),))
    other = replace(run, label="gate-other", python_version="9.99.0")
    folded = ledger_mod.update_from_run(other, ledger_mod.Ledger("", ()))
    check(
        "a folded row carries the run's interpreter",
        folded.entry("gate_probe_interp").python_version == "9.99.0",
    )

    def unchanged(_workload: str, _before: str) -> tuple[str, ...]:
        return ()

    def query_moved(_workload: str, _before: str) -> tuple[str, ...]:
        return ("hyperdjango/query.py",)

    shifts = ledger_mod.interpreter_shifts(run, folded, unchanged)
    check(
        "re-measuring on another interpreter is reported, row by row",
        len(shifts) == 1
        and shifts[0].before_python == "9.99.0"
        and shifts[0].after_python == run.python_version
        and shifts[0].before_commit == other.commit
        and shifts[0].code_moved == (),
        shifts,
    )
    moved = ledger_mod.interpreter_shifts(run, folded, query_moved)
    check(
        "a row whose covered code changed since its commit says which files",
        moved[0].code_moved == ("hyperdjango/query.py",),
        moved,
    )
    check(
        "the same interpreter reports no shift",
        ledger_mod.interpreter_shifts(other, folded, unchanged) == (),
    )
    check(
        "the rendered ledger names the interpreter",
        "Python 9.99.0" in ledger_mod.render_markdown(folded),
    )

    for label, mixed in (
        ("interpreter", other),
        ("native build", replace(run, label="gate-debug", native_build="Debug")),
    ):
        refused_compare = refused_floor = False
        try:
            compare(run, mixed)
        except ValueError:
            refused_compare = True
        try:
            noise_floor(run, mixed)
        except ValueError:
            refused_floor = True
        check(f"compare refuses runs on a different {label}", refused_compare)
        check(f"the noise floor refuses runs on a different {label}", refused_floor)


def test_compare_only_calls_a_point_that_lost_every_round() -> None:
    """The judgement logic, on synthetic numbers — no machine involved."""
    straddling = PointComparison(
        workload="probe",
        threads=24,
        before_ops=100.0,
        after_ops=90.0,
        median_delta=-10.0,
        round_deltas=(-10.0, +4.0),
        floor=0.0,
        before_fraction=0.9,
        after_fraction=0.9,
    )
    consistent = PointComparison(
        workload="probe",
        threads=24,
        before_ops=100.0,
        after_ops=90.0,
        median_delta=-10.0,
        round_deltas=(-10.0, -9.0),
        floor=0.0,
        before_fraction=0.9,
        after_fraction=0.9,
    )
    inside_floor = PointComparison(
        workload="probe",
        threads=24,
        before_ops=100.0,
        after_ops=90.0,
        median_delta=-10.0,
        round_deltas=(-10.0, -9.0),
        floor=20.0,
        before_fraction=0.9,
        after_fraction=0.9,
    )
    shape_lost = PointComparison(
        workload="probe",
        threads=24,
        before_ops=100.0,
        after_ops=100.0,
        median_delta=0.0,
        round_deltas=(0.0, 0.0),
        floor=0.0,
        before_fraction=0.9,
        after_fraction=0.5,
    )
    check(
        "a point that gained in one round is not a regression", not straddling.regressed
    )
    check("a point that lost in every round is", consistent.regressed)
    check("a loss inside the machine's own floor is not", not inside_floor.regressed)
    check(
        "a point that kept its rate but lost its curve is flagged",
        shape_lost.lost_scaling,
    )
    check("the bar is the platform's stated 2%", REGRESSION_THRESHOLD == -2.0)

    passing = Comparison(before="a", after="b", floor_pair=None, points=(straddling,))
    failing = Comparison(before="a", after="b", floor_pair=None, points=(consistent,))
    check("a comparison with no consistent loss passes", passing.passed)
    check("a comparison with one passes nothing", not failing.passed)
    check("the failing point is listed", failing.regressions == (consistent,))


def test_the_harness_still_runs() -> None:
    """Two workloads, two thread counts, a fraction of a second.

    Nothing about the rate is asserted. This proves the registry, the runner
    and the workloads are wired to each other, which is the part that breaks
    silently; how fast the machine is on the day is not this gate's business.
    """
    result = run(
        label="gate_smoke",
        threads=(1, 2),
        seconds=0.05,
        repeats=1,
        passes=1,
        only=SMOKE,
    )
    check("both workloads were measured", len(result.curves) == len(SMOKE))
    for curve in result.curves:
        check(f"{curve.name}: no error", not curve.error, curve.error)
        check(f"{curve.name}: has both thread counts", set(curve.ops_per_sec) == {1, 2})
        check(f"{curve.name}: performed operations", curve.ops_per_sec[1] > 0)
        check(f"{curve.name}: recorded its round", len(curve.rounds) == 1)
    check("the control was measured", set(result.control_speedup) == {1, 2})
    check("the run records its commit", len(result.commit) == 40)
    check("the run records the native build", bool(result.native_build))


def test_rows_awaiting_their_first_sweep_run() -> None:
    """Every registered row the ledger has not measured yet runs under the harness.

    A row registered and never swept is exactly the one nobody has watched
    run: the first quiet-host sweep would be the first time its fixture was
    built on a worker thread, and a fixture that raises there costs that
    sweep. So each is driven here the way the smoke rows are — two thread
    counts, a fraction of a second, nothing about the rate asserted.
    """
    measured = {e.workload for e in ledger_mod.load().entries}
    unswept = tuple(
        w.name
        for w in workloads()
        if w.name not in measured and not w.name.startswith("gate_probe")
    )
    check(
        "the pending lines are registered rows awaiting a sweep",
        {p.workload for p in ledger_mod.AWAITING_REGISTRATION} <= set(unswept),
        f"unswept: {unswept}",
    )
    if not unswept:
        return
    result = run(
        label="gate_unswept",
        threads=(1, 2),
        seconds=0.05,
        repeats=1,
        passes=1,
        only=unswept,
    )
    check("every unswept row was measured", len(result.curves) == len(unswept))
    for curve in result.curves:
        check(f"{curve.name}: runs without error", not curve.error, curve.error)
        check(f"{curve.name}: performed operations", curve.ops_per_sec.get(1, 0) > 0)


def main() -> bool:
    print("=" * 70)
    print("Scaling registry, ledger and comparison gate")
    print("=" * 70)
    test_every_workload_is_complete()
    test_every_required_module_is_measured()
    test_registry_refuses_a_duplicate()
    test_ledger_is_a_real_record()
    test_ledger_keeps_a_note_across_an_update()
    test_reference_rows_are_measured_but_not_queued()
    test_a_first_measurement_inherits_its_pending_note()
    test_the_ledger_names_its_interpreter()
    test_covered_changes_reads_the_commit_gap()
    test_compare_only_calls_a_point_that_lost_every_round()
    test_the_harness_still_runs()
    test_rows_awaiting_their_first_sweep_run()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
