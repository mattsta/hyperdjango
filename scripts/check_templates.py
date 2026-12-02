"""
Every template gate in one command.

The template work has five separate gates — the test suites, the corpus
byte-comparison against HuggingFace, the feature matrix, the allocation
budgets and the concurrency checks — and they were being run as five commands
whose output had to be read separately. Running them by hand means eventually
running four of them, and the one skipped is the one that would have caught the
regression.

    uv run --no-sync python scripts/check_templates.py
    uv run --no-sync python scripts/check_templates.py --quick

Exit code is non-zero if any gate fails, so it works as a pre-commit check.
"""

import argparse
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BENCH = ROOT / "benchmarks" / "chat_templates"


@dataclass(frozen=True, slots=True)
class Gate:
    name: str
    command: list[str]
    # A line that proves the gate passed. Absence is failure even when the
    # process exits zero, which several of these do on partial success.
    expect: re.Pattern[str]
    quick: bool = True


GATES: tuple[Gate, ...] = (
    Gate(
        "test suites",
        ["uv", "run", "hyper-test", "template", "jinja", "bytecode", "cache_stats"],
        # BOTH lines. A file that crashes contributes no tests, so the totals
        # line alone said "908/908 passed, 0 failed" while a whole file had
        # died and taken nineteen tests with it — the gate went green on a
        # genuine breakage. The file count is what catches that.
        re.compile(
            r"Total: (\d+)/\1 tests passed, 0 failed.*?"
            r"Files: (\d+)/\2 passed, 0 failed",
            re.DOTALL,
        ),
    ),
    Gate(
        "allocation budgets",
        [sys.executable, str(HERE / "test_template_render_allocations.py")],
        re.compile(r"ALL PASSED"),
    ),
    Gate(
        "concurrency",
        [sys.executable, str(HERE / "test_template_concurrency.py")],
        re.compile(r"ALL PASSED"),
    ),
    Gate(
        # The full corpus, not the four-template directory this used to point
        # at. That gate reported 24/24 for months while 84 templates went
        # unchecked, and the first run against the real thing found 20
        # mismatches in a construct every Qwen-family template opens with.
        "corpus vs HuggingFace",
        [
            sys.executable,
            str(BENCH / "probe_compat.py"),
            "--dir",
            str(BENCH / "templates_top"),
        ],
        re.compile(r"MISMATCH 0\s+HD_ERROR 0"),
        quick=False,
    ),
    Gate(
        # Every operation, with an undefined in every position it has, against
        # the reference. A corpus is a sample and cannot reach the tail of
        # this; a cross-product can.
        "undefined semantics",
        [sys.executable, str(HERE / "test_undefined_matrix.py")],
        re.compile(r"ALL PASSED"),
        quick=False,
    ),
    Gate(
        # A RATCHET, not a target. The number is the count of unreached arms
        # that carry no entry in `unreachable.py`, and it only ever goes down:
        # every one closed is either a fixture written or a piece of dead
        # template control flow recorded with its reason. Lowering the bound
        # here as it falls is part of closing each one — the gate exists so a
        # new template, or a fixture that stops reaching what it used to,
        # cannot quietly give the ground back.
        #
        # Requires the coverage build (`uv run hyper-build --template-coverage`),
        # so it is skipped rather than failed when the recorder is compiled
        # out — otherwise the ordinary build would report a false failure.
        "branch coverage gap",
        [sys.executable, str(HERE / "template_coverage.py"), "--max-gap", "0"],
        re.compile(
            r"unreached \d+: \d+ explained as unreachable, "
            r"0 gap"
            r"|coverage recorder not compiled in"
        ),
        quick=False,
    ),
    Gate(
        "feature matrix",
        [sys.executable, str(BENCH / "feature_matrix.py")],
        re.compile(r"TOTAL: (\d+)/\1 constructs supported"),
        quick=False,
    ),
)


def run(gate: Gate) -> tuple[bool, str]:
    proc = subprocess.run(gate.command, capture_output=True, text=True, cwd=ROOT)
    output = proc.stdout + proc.stderr
    match = gate.expect.search(output)
    if match is None:
        tail = "\n".join(output.strip().splitlines()[-4:])
        return False, tail or f"exit {proc.returncode}, no output"
    return True, match.group(0).strip()


@dataclass(frozen=True, slots=True)
class GateResult:
    gate: Gate
    ok: bool
    detail: str


def run_all(gates: list[Gate], workers: int) -> list[GateResult]:
    """Every gate at once, in the order they were declared.

    The gates are separate processes that share nothing, so running them one
    after another only made the wait longer — and a slow check is a check that
    gets skipped. Results are re-sorted into declaration order so the report
    reads the same however the scheduling fell out.
    """
    if workers <= 1:
        return [GateResult(g, *run(g)) for g in gates]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run, gate): gate for gate in gates}
        done: dict[str, GateResult] = {}
        for future in as_completed(futures):
            gate = futures[future]
            ok, detail = future.result()
            done[gate.name] = GateResult(gate, ok, detail)
    return [done[g.name] for g in gates]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick",
        action="store_true",
        help="skip the corpus and matrix gates, which are the slow ones",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=len(GATES),
        help="gates to run at once; 1 runs them one at a time, "
        "which is only useful when a gate is being debugged "
        "and its output should not interleave",
    )
    args = parser.parse_args()

    gates = [g for g in GATES if not args.quick or g.quick]
    failures = 0
    for result in run_all(gates, args.workers):
        status = "PASS" if result.ok else "FAIL"
        print(f"  [{status}] {result.gate.name:<24} {result.detail}")
        if not result.ok:
            failures += 1

    print(f"\n{len(gates) - failures}/{len(gates)} gates passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
