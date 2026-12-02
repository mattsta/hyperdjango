#!/usr/bin/env python3
"""The performance gates can report a problem — every one of the four ways they
could not.

`hyper benchmark` and `scripts/bench_load_orm.py` are the two artifacts a
reviewer reads to accept or reject a release for performance. Neither could fail
for a reason it was built to catch:

  * **A missing database was a traceback, not a message.** `hyper benchmark`
    connected before anything checked that `hyper_benchmark` exists, so an
    operator's first contact with the regression gate — it is the first line of
    the CI recipe the documentation publishes — was a 25-line stack trace
    through `asyncio.runners`, and nothing anywhere said the database had to be
    created first.
  * **The seq-scan detector was disarmed for two thirds of its corpus.** Every
    `bench_posts` index was created PARTIAL on `WHERE NOT is_deleted` and no
    benchmark query carried that predicate, so PostgreSQL could never use one:
    nine of fourteen queries sequential-scanned by construction, including four
    of the five front-page sorts the documentation calls "all must use
    indexes". And a query that is already `has_seq_scan` in the baseline can
    never become a NEW seq scan, which is the only structural check the gate
    owned.
  * **There was no baseline.** `BASELINE_FILE` pointed at a baseline file
    and no such file existed in the checkout, so every run ended "No baseline
    found" and exited 0. The command could not fail for a timing regression on
    any machine, including CI: a reporting tool wearing a gate's clothes.
  * **The load benchmark overwrote its own baseline every run**, unconditionally
    and with no comparison, so a slow build silently became the reference and
    every later run passed against it — and its one assertion, `avg < 50ms` on
    wrk's mean at `-c200`, is `connections / rps` by Little's law: a statement
    about the load generator that a faster server cannot satisfy and a slower
    one can.

Each check below asserts on what a caller receives: the exit code, the text of
the refusal, the bytes of the baseline file after a regressed run, and the plan
each declared query actually got from PostgreSQL.

Peak RSS: 78 MB, measured by the runner — this process plus one seeded
benchmark schema in its own isolated database.

Usage:
    uv run hyper-test benchmark_gate_can_fail
    uv run python scripts/test_benchmark_gate_can_fail.py
"""

# hyper-test: db_isolated

import argparse
import asyncio
import importlib.util
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from hyperdjango.benchmark import (
    BASELINE_FILE,
    BENCHMARK_QUERIES,
    EXIT_NO_DATABASE,
    BenchmarkQuery,
    BenchmarkResult,
    QueryBenchmark,
    _run_benchmarks,
    _seed_benchmark_db,
    missing_database_advice,
    resolve_baseline,
    structural_failures,
)
from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
LOAD_ORM = REPO_ROOT / "scripts" / "bench_load_orm.py"

DB_URL = isolated_database_url()

#: A database name nothing will have created. The point of the check is the
#: message, so the name must be one that cannot accidentally exist.
ABSENT_DB = "hyper_benchmark_absent_gate_probe"


def _query(name: str, **overrides) -> QueryBenchmark:
    """A benchmark row with the timing fields filled in."""
    base = {
        "name": name,
        "sql": "SELECT 1",
        "execution_time_ms": 1.0,
        "planning_time_ms": 0.1,
        "has_seq_scan": False,
        "seq_scan_tables": [],
        "index_scans": ["idx"],
        "node_type": "Index Scan",
        "total_cost": 1.0,
        "actual_rows": 1,
        "expects_index": True,
        "why": "declared",
    }
    base.update(overrides)
    return QueryBenchmark(**base)


def _result(queries: list[QueryBenchmark]) -> BenchmarkResult:
    return BenchmarkResult(
        timestamp="2026-01-01T00:00:00+00:00",
        database="probe",
        seed_rows=200,
        queries=queries,
        total_time_ms=10.0,
    )


# ── 1. A missing database is a named refusal, not a traceback ────────────────


def check_missing_database_is_named() -> None:
    # db-url-fixture: a database nothing created. The advice string is the
    # subject of the check; no connection is ever attempted to it.
    advice = missing_database_advice(f"postgres://localhost/{ABSENT_DB}")
    check(
        "the missing-database advice names the database",
        ABSENT_DB in advice,
        advice,
    )
    check(
        "the missing-database advice names the command that creates it",
        f"createdb {ABSENT_DB}" in advice,
        advice,
    )
    check(
        "the exit code for a missing prerequisite is distinct from a regression",
        EXIT_NO_DATABASE == 2 and EXIT_NO_DATABASE != 1,
        f"EXIT_NO_DATABASE={EXIT_NO_DATABASE}",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "benchmark",
            "--database",
            # db-url-fixture: the benchmark is asked for a database that does not
            # exist so that its refusal can be read off stdout.
            f"postgres://localhost/{ABSENT_DB}",
            "--posts",
            "100",
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=180,
    )
    output = proc.stdout + proc.stderr
    check(
        "hyper benchmark exits 2 when its database is absent",
        proc.returncode == EXIT_NO_DATABASE,
        f"exit {proc.returncode}: {output[-400:]}",
    )
    check(
        "it names the database and the createdb command",
        ABSENT_DB in output and f"createdb {ABSENT_DB}" in output,
        output[-400:],
    )
    check(
        "it does not print a traceback",
        "Traceback (most recent call last)" not in output,
        output[-400:],
    )


# ── 2. Every query that declares an index scan gets one ──────────────────────


def check_every_declared_index_query_uses_one() -> None:
    check(
        "every benchmark query declares what plan it expects",
        all(isinstance(q, BenchmarkQuery) and q.why for q in BENCHMARK_QUERIES),
        f"{len(BENCHMARK_QUERIES)} queries",
    )
    expecting = [q for q in BENCHMARK_QUERIES if q.expects_index]
    check(
        "the five front-page sorts all declare an index scan",
        all(
            q.expects_index
            for q in BENCHMARK_QUERIES
            if q.name.startswith("front_page_")
        )
        and len(expecting) >= 10,
        f"{len(expecting)} of {len(BENCHMARK_QUERIES)} expect an index",
    )
    # A partial index is only usable by a query that implies its predicate.
    partial_index_queries = [
        q
        for q in BENCHMARK_QUERIES
        if q.name.startswith("front_page_") or q.name == "keyset_pagination"
    ]
    check(
        "every query the partial indexes serve carries their predicate",
        all("NOT is_deleted" in q.sql for q in partial_index_queries),
        [q.name for q in partial_index_queries if "NOT is_deleted" not in q.sql],
    )

    async def _live() -> list[QueryBenchmark]:
        db = Database(DB_URL, min_size=2, max_size=4)
        await db.connect()
        try:
            await _seed_benchmark_db(db, num_posts=3000)
            return await _run_benchmarks(db)
        finally:
            for table in (
                "bench_votes",
                "bench_comments",
                "bench_posts",
                "bench_users",
            ):
                await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            await db.disconnect()

    results = asyncio.run(_live())
    check(
        "every declared query ran",
        len(results) == len(BENCHMARK_QUERIES),
        f"{len(results)} of {len(BENCHMARK_QUERIES)}",
    )
    broken = structural_failures(results)
    check(
        "no query that declares an index scan sequential-scans",
        not broken,
        "; ".join(f"{f.name} scanned {f.tables} ({f.why})" for f in broken),
    )
    scanned = [q.name for q in results if q.has_seq_scan]
    check(
        "the only sequential scans are the ones that declare themselves",
        set(scanned) <= {q.name for q in BENCHMARK_QUERIES if not q.expects_index},
        f"scanned: {scanned}",
    )
    check(
        "structural_failures reports a query whose plan contradicts it",
        len(
            structural_failures(
                [
                    _query(
                        "lost_index", has_seq_scan=True, seq_scan_tables=["bench_posts"]
                    )
                ]
            )
        )
        == 1,
        "",
    )


# ── 3. A committed baseline exists and the gate compares against it ──────────


def check_a_committed_baseline_exists() -> None:
    path = REPO_ROOT / BASELINE_FILE
    check(
        "a baseline is committed in the checkout",
        path.exists(),
        f"{path} missing — `hyper benchmark` cannot fail for a timing regression",
    )
    if not path.exists():
        return
    stored = json.loads(path.read_text())
    names = {q["name"] for q in stored["queries"]}
    check(
        "the committed baseline covers every declared query",
        names == {q.name for q in BENCHMARK_QUERIES},
        f"missing: {sorted({q.name for q in BENCHMARK_QUERIES} - names)}",
    )
    check(
        "the committed baseline records real execution times",
        all(q["execution_time_ms"] > 0 for q in stored["queries"]),
        [q["name"] for q in stored["queries"] if q["execution_time_ms"] <= 0],
    )
    check(
        "the committed baseline records what each query was asserted to do",
        all("expects_index" in q for q in stored["queries"]),
        "",
    )
    check(
        "no baseline query sequential-scans against its own declaration",
        not [
            q
            for q in stored["queries"]
            if q.get("expects_index", True) and q["has_seq_scan"]
        ],
        [q["name"] for q in stored["queries"] if q["has_seq_scan"]],
    )


# ── 4. A regression is non-zero, and cannot overwrite the baseline ───────────


def check_a_regression_is_reported_and_does_not_save() -> None:
    fast = _result([_query("q", execution_time_ms=1.0)])
    slow = _result([_query("q", execution_time_ms=50.0)])

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "explain.json"

        first = resolve_baseline(
            fast, save=True, force=False, threshold=2.0, baseline_file=path
        )
        check(
            "a first run with no baseline creates one",
            first.saved and first.exit_code == 0,
            first.reason,
        )
        before = path.read_bytes()

        regressed = resolve_baseline(
            slow, save=True, force=False, threshold=2.0, baseline_file=path
        )
        check(
            "a regressed run exits non-zero",
            regressed.exit_code == 1,
            regressed.reason,
        )
        check(
            "a regressed run leaves the baseline byte-identical even under --save-baseline",
            path.read_bytes() == before,
            regressed.reason,
        )

        forced = resolve_baseline(
            slow, save=False, force=True, threshold=2.0, baseline_file=path
        )
        check(
            "--force-baseline accepts the regression deliberately",
            forced.saved and forced.exit_code == 0,
            forced.reason,
        )
        check(
            "the forced write actually changed the file",
            path.read_bytes() != before,
            "",
        )

    # A plan that lost its index is a failure with no baseline involved at all.
    lost = [
        _query("front_page_hot", has_seq_scan=True, seq_scan_tables=["bench_posts"])
    ]
    check(
        "losing an index scan fails without needing a baseline or a threshold",
        len(structural_failures(lost)) == 1,
        "",
    )


# ── 5. The load benchmark compares before it writes ──────────────────────────


def check_load_benchmark_refuses_a_regressed_baseline() -> None:
    source = LOAD_ORM.read_text()
    # Assembled, not written: this file declares its own kind above, and the
    # marker gate requires exactly one declaration per file.
    e2e_marker = "# hyper-" + "test: e2e"
    check(
        "bench_load_orm no longer claims to be a suite file",
        e2e_marker not in source,
        "the runner only discovers scripts/test_*.py, so the marker was inert",
    )
    check(
        "bench_load_orm no longer points at a file that does not exist",
        "scripts/test_e2e_load_orm.py" not in source,
        "",
    )
    check(
        "bench_load_orm no longer asserts on client-side latency",
        "avg < 50ms" not in source,
        "wrk's mean at -c200 is connections/rps, a property of the generator",
    )

    module = _load_bench_load_orm()

    baseline = {"List (filter+page)": 1000.0, "Health (no DB)": 10000.0}
    holding = module.BenchResult(name="List (filter+page)", url="/", rps=980.0)
    dropped = module.BenchResult(name="List (filter+page)", url="/", rps=500.0)
    improved = module.BenchResult(name="List (filter+page)", url="/", rps=1400.0)

    check(
        "a small dip inside the tolerance is not a regression",
        module.compare_to_baseline([holding], baseline) == [],
        f"tolerance {module.REGRESSION_TOLERANCE_PCT}%",
    )
    check(
        "a real throughput drop is a regression",
        [r[0] for r in module.compare_to_baseline([dropped], baseline)]
        == ["List (filter+page)"],
        "",
    )
    check(
        "an improvement is never a regression",
        module.compare_to_baseline([improved], baseline) == [],
        "",
    )
    check(
        "an endpoint with no baseline entry is not judged",
        module.compare_to_baseline(
            [module.BenchResult(name="brand new", url="/", rps=1.0)], baseline
        )
        == [],
        "",
    )
    check(
        "with no baseline at all nothing is judged",
        module.compare_to_baseline([dropped], None) == [],
        "",
    )

    check(
        "the harness takes explicit baseline flags",
        "--save-baseline" in source and "--force-baseline" in source,
        "",
    )

    saved = module.BASELINE_PATH
    original = saved.read_bytes() if saved.exists() else None
    try:
        no_flags = module.resolve_baseline(
            [holding],
            "wrk",
            "16t/200c",
            _load_args(module, save=False, force=False),
            False,
        )
        check(
            "a run without --save-baseline leaves the baseline alone",
            "left unchanged" in no_flags
            and (original is None or saved.read_bytes() == original),
            no_flags,
        )
        refused = module.resolve_baseline(
            [dropped],
            "wrk",
            "16t/200c",
            _load_args(module, save=True, force=False),
            True,
        )
        check(
            "a regressed run refuses to overwrite the baseline even with --save-baseline",
            "NOT updated" in refused
            and (original is None or saved.read_bytes() == original),
            refused,
        )
    finally:
        if original is not None:
            saved.write_bytes(original)
    check(
        "the recorded baseline was restored byte-for-byte",
        original is None or saved.read_bytes() == original,
        "",
    )


def _load_args(module, *, save: bool, force: bool):
    """The argparse namespace resolve_baseline reads, without touching sys.argv."""
    return argparse.Namespace(save_baseline=save, force_baseline=force, runs=3)


def _load_bench_load_orm():
    """Import the benchmark script without running it.

    It lives in scripts/ beside `e2e_helper`, which it imports by bare name, so
    the directory has to be on the path first.
    """
    scripts = str(REPO_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    spec = importlib.util.spec_from_file_location("bench_load_orm", LOAD_ORM)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── 6. The wrk harness records latency as a client property ──────────────────


def check_wrk_latency_is_recorded_as_a_client_property() -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import _wrk_bench

    honest = _wrk_bench.EndpointResult(
        slug="s",
        url="u",
        label="l",
        median_rps=8625.0,
        per_run_rps=[8625.0],
        jitter_pct=1.0,
        client_avg_ms=2.32,
        client_p50_ms=2.0,
        client_p99_ms=4.0,
        errors=0,
        total_requests=1000,
        connections=20,
    )
    queued = replace(honest, median_rps=18586.0, client_avg_ms=3.72)

    check(
        "a measurement inside the connection budget is a server latency",
        honest.latency_is_server_side and abs(honest.in_flight - 20.0) < 0.5,
        f"in flight {honest.in_flight:.1f} of {honest.connections}",
    )
    check(
        "a measurement above the connection budget is not",
        not queued.latency_is_server_side,
        f"in flight {queued.in_flight:.1f} of {queued.connections}",
    )
    payload = honest.to_dict()
    check(
        "the recorded JSON names the latency fields as the client's",
        {"client_avg_ms", "client_p50_ms", "client_p99_ms"} <= set(payload)
        and not {"avg_ms", "p50_ms", "p99_ms"} & set(payload),
        sorted(payload),
    )
    check(
        "the recorded JSON carries the evidence for that judgement",
        payload["connections"] == 20
        and payload["latency_is_server_side"] is True
        and payload["in_flight"] > 0,
        payload,
    )
    check(
        "a client-bound row records itself as client-bound",
        queued.to_dict()["latency_is_server_side"] is False,
        "",
    )


def main() -> bool:
    check_missing_database_is_named()
    check_every_declared_index_query_uses_one()
    check_a_committed_baseline_exists()
    check_a_regression_is_reported_and_does_not_save()
    check_load_benchmark_refuses_a_regressed_baseline()
    check_wrk_latency_is_recorded_as_a_client_property()
    return finish()


if __name__ == "__main__":
    run_main(main)
