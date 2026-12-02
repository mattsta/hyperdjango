"""``python -m benchmarks.scaling`` — run, compare, ledger.

Three verbs, in the order a release uses them: measure the tree, diff it
against the baseline, fold the result into the committed ledger.

    uv run python -m benchmarks.scaling run --label base
    #   … change something …
    uv run python -m benchmarks.scaling run --label next
    uv run python -m benchmarks.scaling compare base next --floor base base_again
    uv run python -m benchmarks.scaling ledger --from logs/scaling/next.json

``compare`` exits 1 when a point regressed in every round, so it is usable
directly as a release gate. ``uv run hyper bench-scale …`` is the same thing
through the platform CLI.
"""

import argparse
import inspect
import sys
from collections.abc import Sequence
from pathlib import Path

from benchmarks.scaling import ledger as ledger_mod
from benchmarks.scaling.compare import run_compare
from benchmarks.scaling.registry import workloads
from benchmarks.scaling.runner import (
    DEFAULT_THREADS,
    ROOT,
    covered_changes,
    load,
    print_run,
    refusal,
    run,
    write,
)


def _code_moved(after_commit: str) -> ledger_mod.CodeMoved:
    """What each workload measures, as files: the platform modules it
    declares it covers and the module that defines the workload itself —
    either changing moves the row without the interpreter's help."""
    measured: dict[str, tuple[str, ...]] = {}
    for workload in workloads(with_database=True):
        source = Path(inspect.getfile(workload.make_work)).resolve()
        measured[workload.name] = (
            *workload.covers,
            str(source.relative_to(ROOT)),
        )

    def moved(workload: str, before_commit: str) -> tuple[str, ...]:
        if workload not in measured:
            return (f"{workload} is no longer a registered workload",)
        return covered_changes(before_commit, after_commit, measured[workload])

    return moved


def _threads(raw: str) -> tuple[int, ...]:
    counts = tuple(int(part) for part in raw.split(",") if part.strip())
    if not counts or any(n < 1 for n in counts):
        raise argparse.ArgumentTypeError(
            f"--threads must be a comma-separated list of positive counts, got {raw!r}"
        )
    return counts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="benchmarks.scaling", description=__doc__.splitlines()[0]
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    run_p = sub.add_parser("run", help="measure workloads and write a result")
    run_p.add_argument(
        "--label", default="next", help="names logs/scaling/<label>.json"
    )
    run_p.add_argument(
        "--threads",
        type=_threads,
        default=DEFAULT_THREADS,
        help="comma-separated thread counts (default 1,8,24)",
    )
    run_p.add_argument("--seconds", type=float, default=1.0, help="per point")
    run_p.add_argument(
        "--repeats",
        type=int,
        default=2,
        help=(
            "independent rounds of the whole sweep. compare reads direction "
            "agreement across these, so two is the minimum that can decide "
            "anything and three or more is what a close call needs."
        ),
    )
    run_p.add_argument(
        "--passes",
        type=int,
        default=3,
        help="alternating sweeps inside each round, median taken",
    )
    run_p.add_argument(
        "--area", default="", help="restrict to one area (see the `list` verb)"
    )
    run_p.add_argument("--only", nargs="*", default=[], help="workload names")
    run_p.add_argument(
        "--with-database",
        action="store_true",
        help="include the workloads that need PostgreSQL (DATABASE_URL)",
    )
    run_p.add_argument(
        "--ledger",
        action="store_true",
        help="fold the result into the committed ledger straight away",
    )

    list_p = sub.add_parser("list", help="every registered workload")
    list_p.add_argument("--area", default="")

    cmp_p = sub.add_parser("compare", help="before against after, across rounds")
    cmp_p.add_argument("before")
    cmp_p.add_argument("after")
    cmp_p.add_argument(
        "--floor",
        nargs=2,
        metavar=("A", "B"),
        help="two runs of the SAME code, for this machine's noise floor",
    )

    led_p = sub.add_parser("ledger", help="update or show the committed ledger")
    led_p.add_argument("--from", dest="source", default="", help="a run label or path")
    led_p.add_argument(
        "--note",
        action="append",
        default=[],
        metavar="WORKLOAD=TEXT",
        help="set a deep-dive note (repeatable)",
    )
    led_p.add_argument("--show", action="store_true", help="print, change nothing")
    led_p.add_argument(
        "--render",
        action="store_true",
        help="rewrite LEDGER.md and ledger.json from the record (after the renderer changes)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.verb == "list":
        for workload in workloads(area=args.area, with_database=True):
            flag = " [needs database]" if workload.needs_database else ""
            print(
                f"  {workload.area:<14} {workload.name:<28} {workload.description}{flag}"
            )
        return 0

    if args.verb == "run":
        result = run(
            label=args.label,
            threads=args.threads,
            seconds=args.seconds,
            repeats=args.repeats,
            passes=args.passes,
            area=args.area,
            only=tuple(args.only),
            with_database=args.with_database,
        )
        print_run(result)
        print(f"→ {write(result)}")
        refused = refusal(result)
        if refused:
            # written, so it can be read; never folded, and the exit says so
            print(f"refused: {refused}", file=sys.stderr)
            return 1
        if args.ledger:
            existing = ledger_mod.load()
            ledger_mod.print_interpreter_shifts(
                ledger_mod.interpreter_shifts(
                    result, existing, _code_moved(result.commit)
                )
            )
            updated = ledger_mod.update_from_run(result, existing)
            paths = ledger_mod.write(updated)
            print(f"→ {paths[0]}\n→ {paths[1]}")
        return 0

    if args.verb == "compare":
        floor = tuple(args.floor) if args.floor else None
        return run_compare(args.before, args.after, floor)

    ledger = ledger_mod.load()
    if args.show:
        ledger_mod.print_ledger(ledger)
        return 0
    if args.source:
        folded = load(args.source)
        refused = refusal(folded)
        if refused:
            raise SystemExit(f"not folding: {refused}")
        ledger_mod.print_interpreter_shifts(
            ledger_mod.interpreter_shifts(folded, ledger, _code_moved(folded.commit))
        )
        ledger = ledger_mod.update_from_run(folded, ledger)
    for note in args.note:
        workload, _, text = note.partition("=")
        if not text:
            raise SystemExit(f"--note expects WORKLOAD=TEXT, got {note!r}")
        ledger = ledger_mod.with_note(ledger, workload, text)
    if not args.source and not args.note and not args.render:
        ledger_mod.print_ledger(ledger)
        return 0
    paths = ledger_mod.write(ledger)
    ledger_mod.print_ledger(ledger)
    print(f"→ {paths[0]}\n→ {paths[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
