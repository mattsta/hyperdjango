#!/usr/bin/env python3
"""Every shipped benchmark harness enforces the rule it cites, and every headline
number in the documentation is one a harness produces.

`docs/profiling.md` states the Stability Rule this repository holds itself to:
at least a million operations or five seconds of wall time, a warmup, the median
of at least three runs with every run printed, the jitter computed, and no win
reported above five percent jitter. What the harnesses actually did:

  * **Iteration counts were literals, and literals go stale.** A count is a
    statement about how fast the code was on the day someone wrote it down. The
    platform got faster (hypernews index +148%, login +153%) and the counts
    stayed put, so `profile_hypernews_cprofile.py` printed `SHORT RUN <5s` for
    three of five endpoints and reported their rps anyway — a warning that fires
    on a normal run is not a guard —
    `profile_queue_channel_cprofile.py` ran its four sections in 2.607 s,
    0.937 s, 0.352 s and 0.139 s with no warning at all, and
    `bench_json_parser.py` and `bench_string_ops.py` ran a fixed 10,000 and
    50,000 iterations ONCE, with no median and no jitter. CLAUDE.md's headline
    JSON numbers came from the first of those.
  * **`bench_router.py` printed ops/sec multiplied by the iteration count.**
    `N / (ns / 1e9)` is `N x 1e9 / ns`, so a 960 ns resolve was published as
    52,063,177,291 ops/sec — 52 billion route resolutions per second on a
    ten-core laptop — and every row was wrong the same way.
  * **`bench_json_dumps_large.py` published `scale_eff` with no jitter beside
    it.** Free-threading scaling is a headline property of this platform and the
    artifact measuring it could not tell a regression from noise: against its own
    baseline, single-thread rows moved +8 to +13% while multi-thread rows swung
    -46% to flat, in both directions.
  * **Four `# hyper-test:` markers sat on files the runner never looks at.** It
    discovers `scripts/test_*.py`; two of the markers named kinds the taxonomy
    does not have. They suggested a coverage that does not exist.
  * **The published numbers had drifted from what the harnesses measure**, three
    of them in the pessimistic direction — the template engine is three times
    better than its own documentation claimed — and two quantities had two
    different numbers in two different documents.

This gate reads the harnesses and the documentation rather than running a
benchmark: a test suite that ran a five-second-per-row measurement would be a
test suite nobody runs. What it checks is structural and exact — that the rule
is implemented where it is cited, that the arithmetic is the arithmetic, and
that no document still carries a number another document contradicts.

Peak RSS: 55 MB, measured by the runner — one process, no server, no database.

Usage:
    uv run hyper-test benchmark_harnesses_are_honest
    uv run python scripts/test_benchmark_harnesses_are_honest.py
"""

# hyper-test: unit

import ast
import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
DOCS = REPO_ROOT / "docs"

sys.path.insert(0, str(SCRIPTS))

from _stability import (  # noqa: E402
    CALIBRATION_BURSTS,
    Measurement,
    Stability,
    derive_ops,
    measure,
    report,
)

#: Harnesses that must derive their iteration count rather than declare it.
DERIVING_HARNESSES: tuple[str, ...] = (
    "bench_router.py",
    "bench_json_parser.py",
    "bench_string_ops.py",
    "profile_hypernews_cprofile.py",
    "profile_queue_channel_cprofile.py",
)

#: Every bench_*/profile_* harness. None of them is discovered by the runner.
HARNESS_GLOBS: tuple[str, ...] = ("bench_*.py", "profile_*.py")


@dataclass(frozen=True, slots=True)
class DocClaim:
    """A number the documentation publishes, and where it is allowed to appear."""

    label: str
    pattern: re.Pattern[str]
    forbidden: tuple[str, ...]


#: Numbers the harnesses no longer produce. Each was measured on this host
#: through the harness that owns it and rewritten; a copy that comes back is a
#: document drifting away from the measurement again.
STALE_NUMBERS: tuple[DocClaim, ...] = (
    DocClaim("route resolve 808ns", re.compile(r"\b808\s*ns"), ()),
    DocClaim("template compile 7.1us", re.compile(r"\b7\.1\s*(?:us|µs|μs)"), ()),
    DocClaim("template compile 234x", re.compile(r"\b234x"), ()),
    DocClaim(
        "cached render 36us",
        re.compile(
            r"(?<![\d.])36\s*(?:us|µs|μs)\b.*?[Rr]ender|[Rr]ender[^|\n]*?(?<![\d.])36\s*(?:us|µs|μs)\b"
        ),
        (),
    ),
    DocClaim(
        "cached render 41us",
        re.compile(
            r"(?<![\d.])41\s*(?:us|µs|μs)\b.*?[Rr]ender|[Cc]ached render[^|\n]*?(?<![\d.])41\s*(?:us|µs|μs)\b"
        ),
        (),
    ),
    DocClaim("render 1.7x faster", re.compile(r"\b1\.7x\s*(?:faster)?"), ()),
    DocClaim("JSON 6-10x", re.compile(r"\b6-10x"), ()),
    DocClaim("json_loads tiny 94ns", re.compile(r"\b94\s*ns"), ()),
    DocClaim("email validation 77ns", re.compile(r"\b77\s*ns"), ()),
)


def _published_docs() -> list[Path]:
    """Every published page — docs/internal is gitignored planning material."""
    return sorted(p for p in DOCS.rglob("*.md") if "internal" not in p.parts) + [
        REPO_ROOT / "README.md"
    ]


# ── 1. The rule is implemented, and it is the rule ───────────────────────────


def check_the_rule_is_the_documented_rule() -> None:
    rule = Stability()
    check(
        "the helper's floor is the documented five seconds",
        rule.min_seconds == 5.0,
        f"min_seconds={rule.min_seconds}",
    )
    check(
        "the helper's operation floor is the documented million",
        rule.min_ops == 1_000_000,
        f"min_ops={rule.min_ops}",
    )
    check(
        "the helper takes the median of at least three runs",
        rule.runs >= 3 and rule.runs % 2 == 1,
        f"runs={rule.runs}",
    )
    check(
        "the helper's jitter ceiling is the documented five percent",
        rule.max_jitter_pct == 5.0,
        f"max_jitter_pct={rule.max_jitter_pct}",
    )

    text = (DOCS / "profiling.md").read_text()
    check(
        "docs/profiling.md names the shared helper",
        "scripts/_stability.py" in text,
        "the rule is stated in prose and implemented in code; the prose has to "
        "say where",
    )


def check_the_helper_refuses_an_inadmissible_number() -> None:
    steady = Measurement(
        name="steady", ops_per_run=2_000_000, per_run_ns=[100.0, 101.0, 100.5]
    )
    noisy = Measurement(
        name="noisy", ops_per_run=2_000_000, per_run_ns=[100.0, 140.0, 120.0]
    )
    brief = Measurement(
        name="brief", ops_per_run=1_000, per_run_ns=[100.0, 100.0, 100.0]
    )

    check(
        "a steady, long-enough run is admissible",
        steady.is_admissible and steady.meets_duration,
        f"jitter {steady.jitter_pct:.2f}%, {steady.seconds_per_run:.2f}s",
    )
    check(
        "a jittery run is not admissible however long it ran",
        not noisy.is_admissible and noisy.meets_duration,
        f"jitter {noisy.jitter_pct:.2f}%",
    )
    check(
        "a short run is not admissible however steady it was",
        not brief.is_admissible and brief.jitter_pct == 0.0,
        f"{brief.seconds_per_run:.4f}s, {brief.ops_per_run} ops",
    )
    check(
        "the verdict is printed beside the number, not hidden",
        "SHORT RUN" in brief.line() and "JITTER" in noisy.line(),
        brief.line(),
    )
    check(
        "report() names every row that may not be quoted",
        "NOT ADMISSIBLE" in report([steady, noisy])
        and "noisy" in report([steady, noisy])
        and "NOT ADMISSIBLE" not in report([steady]),
        report([steady, noisy]),
    )


def check_the_count_is_derived_from_the_measured_rate() -> None:
    """A slower operation gets more time, not fewer operations."""
    slow_calls = 0

    def slow() -> None:
        nonlocal slow_calls
        slow_calls += 1
        sum(range(200))

    def fast() -> None:
        pass

    rule = Stability(min_seconds=0.05, runs=3, warmup_ops=200, max_ops=5_000_000)
    slow_ops = derive_ops(slow, rule)
    fast_ops = derive_ops(fast, rule)
    check(
        "a cheaper operation is given more iterations than a dearer one",
        fast_ops > slow_ops,
        f"fast={fast_ops:,} slow={slow_ops:,}",
    )
    check(
        "the derived count is the rate times the requested duration, not a literal",
        slow_ops > rule.warmup_ops,
        f"{slow_ops:,} derived from a {rule.warmup_ops}-op burst",
    )

    result = measure("derived", slow, rule)
    check(
        "a measured run reaches the duration it was asked for",
        result.meets_duration,
        f"{result.seconds_per_run:.4f}s vs floor {rule.min_seconds}s",
    )
    check(
        "the measurement records every run, not just the median",
        len(result.per_run_ns) == rule.runs and result.median_ns > 0,
        result.per_run_ns,
    )


def check_a_run_faster_than_its_calibration_still_reaches_the_floor() -> None:
    """Interference that slows EVERY calibration burst (a loaded host going
    quiet) sized a run for too few operations: at the true rate it finished
    under the floor. The operation here is slow for exactly its calibration
    calls and fast after, which is that case made deterministic."""
    rule = Stability(min_seconds=0.05, runs=3, warmup_ops=200, max_ops=5_000_000)
    calibration_calls = rule.warmup_ops * (1 + CALIBRATION_BURSTS)
    calls = 0

    def gets_faster() -> None:
        nonlocal calls
        calls += 1
        if calls <= calibration_calls:
            sum(range(20_000))

    result = measure("gets faster", gets_faster, rule)
    check(
        "a run faster than its calibration is sized again and reaches the floor",
        result.meets_duration,
        f"{result.seconds_per_run:.4f}s over {result.ops_per_run:,} ops",
    )


# ── 2. The harnesses call it ─────────────────────────────────────────────────


def check_harnesses_derive_their_counts() -> None:
    for name in DERIVING_HARNESSES:
        source = (SCRIPTS / name).read_text()
        derives = "_stability" in source or "_derive_iterations" in source
        check(
            f"{name} derives its iteration count",
            derives,
            "a hardcoded count is a statement about how fast the code was the "
            "day it was written",
        )

    for name in ("profile_hypernews_cprofile.py", "profile_queue_channel_cprofile.py"):
        source = (SCRIPTS / name).read_text()
        check(
            f"{name} says a short run is inadmissible rather than annotating it",
            "NOT ADMISSIBLE" in source,
            "",
        )
        tree = ast.parse(source)
        functions = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        }
        check(
            f"{name} carries the derivation function, not just the words",
            "_derive_iterations" in functions,
            sorted(functions),
        )
        floors = {
            target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        floor = floors.get("MIN_RUN_SECONDS", floors.get("TARGET_RUN_SECONDS"))
        check(
            f"{name} targets at least the documented five-second floor",
            isinstance(floor, (int, float)) and floor >= 5.0,
            f"floor={floor!r}",
        )


def check_router_reports_a_rate() -> None:
    source = (SCRIPTS / "bench_router.py").read_text()
    check(
        "bench_router no longer multiplies its rate by the iteration count",
        "N / (ns / 1e9)" not in source and "/ (ns / 1e9)" not in source,
        "ops/sec is 1e9 / ns_per_op; the stray factor published 52 billion "
        "resolves per second",
    )
    check(
        "bench_router reports through the shared helper, which computes the rate",
        "_stability" in source and "ops_per_sec" not in source,
        "",
    )
    # The arithmetic itself, on a known number.
    known = Measurement(
        name="k", ops_per_run=5_000_000, per_run_ns=[834.0, 834.0, 834.0]
    )
    check(
        "a 834 ns operation is 1.2 million per second, not 60 billion",
        abs(known.ops_per_sec - 1_199_040) < 1000,
        f"{known.ops_per_sec:,.0f} ops/sec",
    )


def check_thread_scaling_carries_its_jitter() -> None:
    source = (SCRIPTS / "bench_json_dumps_large.py").read_text()
    check(
        "it refuses to print scale_eff from a noisy cell",
        "is_admissible" in source and "NOISY" in source,
        "scale_eff is a ratio of two medians and is only as good as the "
        "noisier of them",
    )
    check(
        "it records the verdict in the JSON it writes, not only on screen",
        '"jitter_pct": round(r.jitter_pct, 3)' in source
        and '"is_admissible": r.is_admissible' in source,
        "",
    )

    # The computation itself, on cells whose answer is arithmetic. A check that
    # greps for the name passes when the name is there and the behaviour is not.
    module = importlib.import_module("bench_json_dumps_large")
    steady = module.ModeResult(
        mode="serialize",
        payload=1024,
        threads=1,
        ops_per_sec=1000.0,
        ns_per_op=1e6,
        samples=[990.0, 1000.0, 1010.0],
    )
    swinging = module.ModeResult(
        mode="serialize",
        payload=1024,
        threads=4,
        ops_per_sec=1000.0,
        ns_per_op=1e6,
        samples=[600.0, 1000.0, 1400.0],
    )
    check(
        "a one-percent spread is reported as one percent",
        abs(steady.jitter_pct - 1.0) < 0.01 and steady.is_admissible,
        f"{steady.jitter_pct:.3f}%",
    )
    check(
        "a cell that swung 40% in both directions is not admissible",
        abs(swinging.jitter_pct - 40.0) < 0.01 and not swinging.is_admissible,
        f"{swinging.jitter_pct:.3f}%",
    )
    check(
        "the jitter ceiling is the documented five percent",
        module.MAX_ADMISSIBLE_JITTER_PCT == 5.0,
        f"{module.MAX_ADMISSIBLE_JITTER_PCT}",
    )


def check_no_harness_claims_to_be_a_suite_file() -> None:
    # Assembled, not written: the marker gate requires exactly one
    # declaration per file and this file has already made its own above.
    marker = "# hyper-" + "test:"
    offenders: list[str] = []
    for pattern in HARNESS_GLOBS:
        for path in sorted(SCRIPTS.glob(pattern)):
            if marker in path.read_text():
                offenders.append(path.name)
    check(
        "no bench_*/profile_* harness carries a hyper-test marker",
        not offenders,
        f"the runner discovers scripts/test_*.py only: {offenders}",
    )

    for name in (
        "bench_load_orm.py",
        "bench_guard_overhead.py",
        "bench_orgs_overhead.py",
    ):
        source = (SCRIPTS / name).read_text()
        check(
            f"{name} says how to run itself",
            f"scripts/{name}" in source,
            "",
        )


def check_run_instructions_name_files_that_exist() -> None:
    """A docstring that tells the reader to run a file that is not there."""
    missing: list[str] = []
    named = re.compile(r"uv run python (scripts/[\w./-]+\.py)")
    for pattern in HARNESS_GLOBS:
        for path in sorted(SCRIPTS.glob(pattern)):
            tree = ast.parse(path.read_text())
            doc = ast.get_docstring(tree) or ""
            for target in named.findall(doc):
                if not (REPO_ROOT / target).exists():
                    missing.append(f"{path.name} → {target}")
    check(
        "every run instruction in a harness names a file that exists",
        not missing,
        missing,
    )


# ── 3. The published numbers are the measured ones ───────────────────────────


def check_no_document_carries_a_stale_number() -> None:
    for claim in STALE_NUMBERS:
        hits: list[str] = []
        for path in _published_docs():
            for line_no, line in enumerate(path.read_text().splitlines(), start=1):
                if claim.pattern.search(line):
                    rel = path.relative_to(REPO_ROOT)
                    hits.append(f"{rel}:{line_no}")
        check(
            f"no published page still claims {claim.label}",
            not hits,
            f"{hits} — re-measure with the harness that owns it, do not transcribe",
        )


def check_one_quantity_has_one_number() -> None:
    """The same figure, spelled two ways in two documents, is two claims."""
    render = re.compile(
        r"(\d+(?:\.\d+)?)\s*(?:us|µs|μs)\b[^|\n]*cached render", re.IGNORECASE
    )
    cached_render_values: set[str] = set()
    for path in _published_docs():
        for line in path.read_text().splitlines():
            found = render.search(line)
            if found:
                cached_render_values.add(found.group(1))
    check(
        "the cached template render figure has one value across the tree",
        len(cached_render_values) <= 1,
        f"values found: {sorted(cached_render_values)}",
    )

    email = re.compile(r"[Ee]mail validation[^|\n]*?(\d+)\s*ns")
    email_values: set[str] = set()
    for path in _published_docs():
        for line in path.read_text().splitlines():
            found = email.search(line)
            if found:
                email_values.add(found.group(1))
    check(
        "the email-validation figure has one value across the tree",
        len(email_values) <= 1,
        f"values found: {sorted(email_values)}",
    )


def check_the_database_floor_is_recorded() -> None:
    text = (DOCS / "profiling.md").read_text()
    check(
        "the endpoint that did not improve is recorded as a database floor",
        "database floor" in text and "/user/alice" in text,
        "an endpoint bound by round trips is not a platform regression, and "
        "saying so is what keeps it from being read as one",
    )
    check(
        "the record carries the profile line that establishes it",
        "_db_query_dicts" in text and "round trip" in text,
        "",
    )


def main() -> bool:
    check_the_rule_is_the_documented_rule()
    check_the_helper_refuses_an_inadmissible_number()
    check_the_count_is_derived_from_the_measured_rate()
    check_a_run_faster_than_its_calibration_still_reaches_the_floor()
    check_harnesses_derive_their_counts()
    check_router_reports_a_rate()
    check_thread_scaling_carries_its_jitter()
    check_no_harness_claims_to_be_a_suite_file()
    check_run_instructions_name_files_that_exist()
    check_no_document_carries_a_stale_number()
    check_one_quantity_has_one_number()
    check_the_database_floor_is_recorded()
    return finish()


if __name__ == "__main__":
    run_main(main)
