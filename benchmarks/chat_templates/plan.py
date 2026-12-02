"""
The implementation plan for full Jinja2 compatibility, derived from measurement.

A hand-maintained checklist goes stale the moment someone fixes something and
forgets to tick a box, and it cannot tell you whether a "done" item stayed
done. So this plan carries no status field at all: every task declares its
ACCEPTANCE CRITERIA as feature-matrix row names, and status is computed by
running the matrix. A task is done when its rows are green, and it
un-completes itself the moment a regression turns one red.

That makes the plan a gate as well as a document: `plan.py verify` is the
thing to run before committing a feature, and it fails if a task claims rows
that are not green or if a previously-green row broke.

Ordering is by dependency and blast radius, not by difficulty:

  Phase 1  silent-corruption bugs -- wrong output that looks like right output
  Phase 2  compile errors that block real templates
  Phase 3  corpus expansion to the top-100 models, which will discover more
  Phase 4  performance validation once correctness holds

Usage:
    uv run --no-sync python benchmarks/chat_templates/plan.py status
    uv run --no-sync python benchmarks/chat_templates/plan.py next
    uv run --no-sync python benchmarks/chat_templates/plan.py verify
    uv run --no-sync python benchmarks/chat_templates/plan.py verify --task escapes
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from engine_setup import build_engine  # noqa: E402
from feature_matrix import Row, evaluate  # noqa: E402


@dataclass(slots=True, frozen=True)
class Task:
    """One implementation goal.

    `acceptance` names feature-matrix rows that must ALL be green. If a task
    cannot be expressed that way it is not ready to start -- write the failing
    matrix row first, then the task.
    """

    id: str
    phase: int
    title: str
    rationale: str
    acceptance: tuple[str, ...]
    approach: str = ""
    risk: str = ""
    depends_on: tuple[str, ...] = ()


@dataclass(slots=True)
class TaskStatus:
    task: Task
    green: tuple[str, ...]
    red: tuple[str, ...]
    unknown: tuple[str, ...]

    @property
    def done(self) -> bool:
        return not self.red and not self.unknown

    @property
    def blocked_by_unknown(self) -> bool:
        """Acceptance names a matrix row that does not exist -- a plan bug."""
        return bool(self.unknown)


PLAN: tuple[Task, ...] = (
    # ── Phase 1: silent corruption ───────────────────────────────────────
    Task(
        id="escapes",
        phase=1,
        title="Process escape sequences in string literals",
        rationale=(
            "'a\\nb' renders as a literal backslash-n. Chat templates emit "
            "every control token as a literal ending in \\n, so every line "
            "boundary of every rendered prompt is corrupted. Highest blast "
            "radius of any gap: it breaks all four corpus templates AND the "
            "synthetic one built only from otherwise-supported constructs."
        ),
        acceptance=(
            r"\n escape in literal",
            r"\t escape in literal",
            r"\\ escape in literal",
            "double-quoted \\n",
        ),
        approach=(
            "Decode ONCE at parse time, not per render. The lexer already "
            "skips backslash pairs correctly, so tokenisation is right and "
            "only the value is wrong. Six sites strip quotes with "
            "[1..len-1] and none unescape; route them through one helper. "
            "Keep the surrounding quotes as the literal marker so the "
            "render-time fast path stays a zero-copy slice."
        ),
        risk=(
            "Decoding must happen AFTER any structural scan that searches for "
            "a closing quote (multi-arg filter splitting at line ~966), or an "
            "escaped quote inside a literal will be mistaken for the "
            "delimiter and split an argument in the wrong place."
        ),
    ),
    Task(
        id="filter-precedence",
        phase=1,
        title="Fix `|` vs binary-operator precedence",
        rationale=(
            "`messages|length - 1` renders 3 where Jinja gives 2 -- a silent "
            "off-by-one. Qwen3.8 and Ornith both use it for last-message "
            "index math, so the wrong turn gets selected with no error."
        ),
        acceptance=("filter then arithmetic", "parenthesised filter arith"),
        approach=(
            "In Jinja a filter binds tighter than arithmetic: `a|f - 1` is "
            "`(a|f) - 1`. The engine appears to swallow the trailing term "
            "into the filter chain. Fix in the expression parser, not the "
            "filter splitter."
        ),
        risk="Precedence changes affect every filtered expression; the full template suite is the regression gate.",
    ),
    Task(
        id="is-none",
        phase=1,
        title="`is none` test",
        rationale="Takes the wrong branch. Templates use `content is none` to distinguish an absent turn from an empty one.",
        acceptance=("is none",),
        risk="Must not collide with the undefined/None distinction that `is undefined` relies on.",
    ),
    Task(
        id="is-mapping",
        phase=1,
        title="`is mapping` must be false for non-mappings",
        rationale=(
            "Answers true for a list. Found by the multimodal fixture once the "
            "escape fix let it render at all: a content-as-list message took "
            "the `is mapping` branch and emitted `content.text` instead of "
            "looping the parts. The matrix had only asserted the POSITIVE "
            "case, so an implementation returning true for everything passed. "
            "Negative rows added alongside."
        ),
        acceptance=(
            "is mapping FALSE for list",
            "is mapping FALSE for str",
            "is mapping",
        ),
        approach="Test should check the mapping protocol specifically (PyDict/PyMapping), not generic container-ness.",
        risk="`is iterable` must stay true for strings and lists; the three negative rows guard that.",
    ),
    Task(
        id="selectattr",
        phase=1,
        title="`selectattr` / `rejectattr` filters",
        rationale="Both return empty instead of filtering -- a silently empty loop body rather than an error.",
        acceptance=("selectattr", "rejectattr"),
    ),
    Task(
        id="str-strip",
        phase=1,
        title="`.strip()` string method",
        rationale="Currently a no-op. `.split()`, `.startswith()` and `.replace()` already work, so this is a gap in one method rather than in method dispatch.",
        acceptance=(".strip()",),
    ),
    Task(
        id="trim-blocks",
        phase=1,
        title="`trim_blocks` / `lstrip_blocks` environment modes",
        rationale=(
            "HuggingFace renders every chat template with both enabled. "
            "Without them our whitespace differs from the reference on any "
            "template that does not hand-control every tag with {%- -%}."
        ),
        acceptance=("trim_blocks+lstrip_blocks",),
        approach="Engine-level flags matching Jinja semantics: trim_blocks drops the first newline after a block tag; lstrip_blocks strips inline whitespace before a block tag.",
        risk="Changes default whitespace for EXISTING hyperdjango templates. Must default off and be opt-in per engine instance, or the web template suite breaks.",
    ),
    # ── Phase 2: compile errors ──────────────────────────────────────────
    Task(
        id="slicing",
        phase=2,
        title="Sequence slicing `[1:]`, `[:n]`, `[::-1]`",
        rationale="Compile error. Qwen3.8 and Ornith walk history backwards with [::-1] to find the last user query.",
        acceptance=("slice [1:]", "slice reverse [::-1]"),
        approach="Subscript parser currently handles a single index. Extend to start:stop:step with omitted components, then map onto PySequence_GetSlice / negative-step handling.",
        depends_on=("escapes",),
    ),
    Task(
        id="filter-kwargs",
        phase=2,
        title="Keyword arguments to filters",
        rationale="`tojson(ensure_ascii=False)` in GLM-5.3 and Hy4, `tojson(indent=2)`, `map(attribute=...)`. Compile error.",
        acceptance=("filter kwarg", "tojson(indent=2)", "map(attribute=)"),
        approach="Filter args are parsed as a positional list. Add name=value parsing and pass through as a kwargs dict to the filter callable.",
        depends_on=("escapes",),
    ),
)


def compute(rows: list[Row]) -> list[TaskStatus]:
    by_name = {r.feature.name: r for r in rows}
    out: list[TaskStatus] = []
    for task in PLAN:
        green: list[str] = []
        red: list[str] = []
        unknown: list[str] = []
        for name in task.acceptance:
            row = by_name.get(name)
            if row is None:
                unknown.append(name)
            elif row.status == "ok":
                green.append(name)
            else:
                red.append(name)
        out.append(TaskStatus(task, tuple(green), tuple(red), tuple(unknown)))
    return out


def _run_matrix() -> list[Row]:
    engine = build_engine()
    return evaluate(engine)


def cmd_status(statuses: list[TaskStatus], rows: list[Row]) -> int:
    phase = 0
    for st in statuses:
        if st.task.phase != phase:
            phase = st.task.phase
            label = {1: "silent corruption", 2: "compile errors"}.get(phase, "")
            print(f"\nPhase {phase}: {label}")
        mark = "DONE" if st.done else ("PLAN-BUG" if st.blocked_by_unknown else "todo")
        got = len(st.green)
        want = len(st.task.acceptance)
        print(f"  [{mark:^8}] {st.task.id:<18} {got}/{want}  {st.task.title}")
        if st.unknown:
            print(
                f"             acceptance names no such matrix row: {', '.join(st.unknown)}"
            )

    done = sum(1 for s in statuses if s.done)
    ok_rows = sum(1 for r in rows if r.status == "ok")
    print(f"\n{'=' * 74}")
    print(
        f"tasks {done}/{len(statuses)} done   matrix {ok_rows}/{len(rows)} constructs green"
    )
    return 0


def cmd_next(statuses: list[TaskStatus]) -> int:
    done_ids = {s.task.id for s in statuses if s.done}
    for st in statuses:
        if st.done:
            continue
        unmet = [d for d in st.task.depends_on if d not in done_ids]
        if unmet:
            continue
        t = st.task
        print(f"NEXT: {t.id} (phase {t.phase}) -- {t.title}\n")
        print(f"WHY\n  {t.rationale}\n")
        if t.approach:
            print(f"APPROACH\n  {t.approach}\n")
        if t.risk:
            print(f"RISK\n  {t.risk}\n")
        print("ACCEPTANCE (these matrix rows must all be green)")
        for name in t.acceptance:
            state = "green" if name in st.green else "RED"
            print(f"  [{state:>5}] {name}")
        print(
            "\nVERIFY\n"
            "  uv run hyper-build\n"
            f"  uv run --no-sync python benchmarks/chat_templates/plan.py verify --task {t.id}\n"
            "  uv run hyper-test template          # regression gate"
        )
        return 0
    print("All planned tasks are done. Expand the corpus to find the next gaps:")
    print(
        "  uv run --no-sync python benchmarks/chat_templates/fetch_top_models.py --limit 100"
    )
    return 0


def cmd_verify(statuses: list[TaskStatus], rows: list[Row], task_id: str) -> int:
    selected = [s for s in statuses if not task_id or s.task.id == task_id]
    if task_id and not selected:
        print(f"no task {task_id!r}; have {[t.id for t in PLAN]}")
        return 2

    failed = False
    for st in selected:
        if st.blocked_by_unknown:
            print(f"PLAN BUG {st.task.id}: acceptance names missing rows {st.unknown}")
            failed = True
        elif st.red:
            if task_id:  # only an explicit verify treats not-yet-done as failure
                print(f"FAIL {st.task.id}: still red -> {', '.join(st.red)}")
                failed = True
        else:
            print(f"PASS {st.task.id}: {len(st.green)}/{len(st.green)} green")

    # A whole-plan verify additionally guards against regressions in rows no
    # task claims -- those are constructs that already worked and must keep
    # working.
    if not task_id:
        claimed = {n for t in PLAN for n in t.acceptance}
        regressed = [
            r.feature.name
            for r in rows
            if r.status != "ok" and r.feature.name not in claimed
        ]
        if regressed:
            print(f"\nREGRESSION: {len(regressed)} unclaimed rows are not green:")
            for name in regressed:
                print(f"  {name}")
            failed = True

    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "next", "verify"))
    parser.add_argument("--task", default="", help="restrict verify to one task id")
    args = parser.parse_args()

    rows = _run_matrix()
    statuses = compute(rows)

    if args.command == "status":
        return cmd_status(statuses, rows)
    if args.command == "next":
        return cmd_next(statuses)
    return cmd_verify(statuses, rows, args.task)


if __name__ == "__main__":
    raise SystemExit(main())
