"""
Performance benchmark suite with EXPLAIN ANALYZE regression detection.

Runs key queries against a seeded database, captures execution plans,
and compares against a baseline to detect performance regressions.

Usage:
    hyper benchmark                    # Run all benchmarks
    hyper benchmark --save-baseline    # Save results as baseline IF they pass
    hyper benchmark --force-baseline   # Save even a regressed result (deliberate)
    hyper benchmark --json             # JSON output for CI
    hyper benchmark --database URL     # Custom database URL
    hyper benchmark --threshold 2.0    # Regression threshold multiplier (default 2x)

A run that regresses exits 1 and leaves the baseline file untouched, even under
--save-baseline: a gate that can disarm itself on a bad build is not a gate.
"""

import asyncio
import json as _stdlib_json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from hyperdjango.clock import utc_now
from hyperdjango.conf import resolve_database_url
from hyperdjango.database import Database
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    drop_table_for_model,
)
from hyperdjango.native import fast_json_loads
from hyperdjango.termout import format_table

# ── The benchmark schema ─────────────────────────────────────────────────────
#
# A front page's tables, declared as models so their DDL is the platform's like
# every table's. The rows are generated set-based (INSERT ... SELECT
# generate_series) — half a million synthetic rows are a data-generation job,
# not a seed — into the tables these models create. Registered only in the
# `hyper benchmark` process (the CLI imports this module for that command).


class BenchUser(TimestampMixin, Model):
    class Meta:
        table = "bench_users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field()
    karma: int = Field(default=0)


# The post indexes are PARTIAL on `NOT is_deleted`, which is what a real front
# page needs and what every front-page query carries in its WHERE clause —
# PostgreSQL cannot use a partial index for a query that does not imply its
# predicate, which is how nine of fourteen queries came to sequential-scan by
# construction.
_LIVE = "NOT is_deleted"


class BenchPost(TimestampMixin, Model):
    class Meta:
        table = "bench_posts"
        indexes = [
            Index(fields=("-hot_score",), where=_LIVE, name="idx_bench_posts_hot"),
            Index(fields=("-created_at",), where=_LIVE, name="idx_bench_posts_new"),
            Index(fields=("-score",), where=_LIVE, name="idx_bench_posts_top"),
            Index(
                fields=("-controversy",),
                where=_LIVE,
                name="idx_bench_posts_controversy",
            ),
            Index(fields=("-velocity",), where=_LIVE, name="idx_bench_posts_velocity"),
            Index(fields=("author_id", "-created_at"), name="idx_bench_posts_author"),
        ]

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    url: str = Field(default="")
    text: str = Field(default="")
    author_id: int = Field(foreign_key=BenchUser, on_delete="CASCADE")
    score: int = Field(default=0)
    weighted_score: float = Field(default=0.0)
    upvotes: int = Field(default=0)
    downvotes: int = Field(default=0)
    hot_score: float = Field(default=0.0)
    controversy: float = Field(default=0.0)
    velocity: float = Field(default=0.0)
    comment_count: int = Field(default=0)
    is_ask: bool = Field(default=False)
    is_show: bool = Field(default=False)
    is_deleted: bool = Field(default=False)


class BenchComment(TimestampMixin, Model):
    class Meta:
        table = "bench_comments"
        indexes = [Index(fields=("post_id", "-score"), name="idx_bench_comments_post")]

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(foreign_key=BenchPost, on_delete="CASCADE")
    author_id: int = Field(foreign_key=BenchUser, on_delete="CASCADE")
    text: str = Field()
    score: int = Field(default=0)


class BenchVote(TimestampMixin, Model):
    class Meta:
        table = "bench_votes"
        indexes = [
            Index(fields=("user_id", "post_id"), name="idx_bench_votes_user_post")
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field()
    post_id: int | None = Field(default=None)
    comment_id: int | None = Field(default=None)
    value: int = Field(default=1)


#: Dependencies first: the order the tables are created in, and (reversed) dropped.
BENCH_MODELS: tuple[type[Model], ...] = (BenchUser, BenchPost, BenchComment, BenchVote)

#: The committed baseline the gate compares against, relative to the project
#: root it runs from: tracked (a gate with no committed baseline cannot fail --
#: every machine starts from nothing), beside the other benchmark records.
BASELINE_FILE = Path("benchmarks/baselines/explain.json")
BENCHMARK_DB = "hyper_benchmark"

#: Exit code for "the benchmark database is not reachable". Distinct from 1,
#: which means the benchmark ran and regressed: CI treats a missing prerequisite
#: and a real regression differently, and cannot if both are 1.
EXIT_NO_DATABASE = 2


def missing_database_advice(db_url: str) -> str:
    """The one line that tells an operator how to make this command work."""
    name = db_url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] or BENCHMARK_DB
    return (
        f"The benchmark suite needs its own scratch database. Create it with: "
        f"createdb {name}    (or: psql -c 'CREATE DATABASE {name}'), then re-run "
        f"`hyper benchmark`. Pass --database URL to use a different one."
    )


# ── Data structures ──────────────────────────────────────────────────────────


@dataclass
class QueryBenchmark:
    """Result of benchmarking a single query."""

    name: str
    sql: str
    execution_time_ms: float
    planning_time_ms: float
    has_seq_scan: bool
    seq_scan_tables: list[str]
    index_scans: list[str]
    node_type: str
    total_cost: float
    actual_rows: int
    # Carried from the declaration so a stored baseline records what each query
    # was asserted to do, not only what it did.
    expects_index: bool = True
    why: str = ""


@dataclass
class BenchmarkResult:
    """Full benchmark suite result."""

    timestamp: str
    database: str
    seed_rows: int
    queries: list[QueryBenchmark]
    total_time_ms: float

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "database": self.database,
            "seed_rows": self.seed_rows,
            "total_time_ms": self.total_time_ms,
            "queries": [asdict(q) for q in self.queries],
        }


@dataclass
class RegressionReport:
    """Comparison between current and baseline results."""

    regressions: list[dict[str, object]] = field(default_factory=list)
    improvements: list[dict[str, object]] = field(default_factory=list)
    new_seq_scans: list[dict[str, object]] = field(default_factory=list)
    passed: bool = True


# ── Benchmark queries ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BenchmarkQuery:
    """One query the suite measures, and the plan it is asserted to get.

    ``expects_index`` is the structural half of this gate and the reason the
    declaration is a record rather than a tuple. A timing comparison needs a
    baseline and a threshold; "this query must not sequential-scan" needs
    neither, so it is the one thing the suite can fail on from a cold checkout.
    It also has to be stated per query, because some of these SHOULD scan: a
    `COUNT(*)` over every row, an unanchored `ILIKE`, and a `GROUP BY` over the
    whole table are sequential scans in any correctly planned database, and a
    gate that demanded an index there would be turned off within a week.

    ``why`` records the reason for whichever answer, so the next person to add
    a query has to decide rather than copy.
    """

    name: str
    sql: str
    params: list[object]
    expects_index: bool
    why: str


#: The critical query patterns of a production HyperDjango app.
#:
#: The five front-page sorts carry `WHERE NOT is_deleted` because that is what
#: their indexes are partial on and what a real front page asks for — a
#: soft-deleted post is not on it. Without the predicate PostgreSQL cannot use
#: a partial index at all, which is how the suite came to report `SEQ!` for four
#: of the five sorts its own documentation calls "all must use indexes".
BENCHMARK_QUERIES: tuple[BenchmarkQuery, ...] = (
    BenchmarkQuery(
        name="front_page_hot",
        sql="SELECT id, title, score, hot_score, created_at FROM bench_posts "
        "WHERE NOT is_deleted ORDER BY hot_score DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="the partial hot_score index is the whole point of the front page",
    ),
    BenchmarkQuery(
        name="front_page_new",
        sql="SELECT id, title, score, created_at FROM bench_posts "
        "WHERE NOT is_deleted ORDER BY created_at DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="partial created_at index",
    ),
    BenchmarkQuery(
        name="front_page_top",
        sql="SELECT id, title, score, created_at FROM bench_posts "
        "WHERE NOT is_deleted ORDER BY score DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="partial score index",
    ),
    BenchmarkQuery(
        name="front_page_controversial",
        sql="SELECT id, title, score, controversy, upvotes, downvotes FROM bench_posts "
        "WHERE NOT is_deleted AND (upvotes + downvotes) >= 5 "
        "ORDER BY controversy DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="partial controversy index; the vote-count filter is a recheck",
    ),
    BenchmarkQuery(
        name="front_page_rising",
        sql="SELECT id, title, score, velocity, created_at FROM bench_posts "
        "WHERE NOT is_deleted AND created_at > NOW() - INTERVAL '24 hours' "
        "ORDER BY velocity DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="partial velocity index; the recency filter is a recheck",
    ),
    BenchmarkQuery(
        name="front_page_ask",
        sql="SELECT id, title, score, created_at FROM bench_posts "
        "WHERE NOT is_deleted AND is_ask ORDER BY created_at DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="partial created_at index read newest first; is_ask is a recheck",
    ),
    BenchmarkQuery(
        name="post_by_pk",
        sql="SELECT * FROM bench_posts WHERE id = $1",
        params=[1],
        expects_index=True,
        why="primary key lookup",
    ),
    BenchmarkQuery(
        name="post_comments",
        sql="SELECT c.id, c.text, c.score, c.created_at FROM bench_comments c "
        "WHERE c.post_id = $1 ORDER BY c.score DESC LIMIT 50",
        params=[1],
        expects_index=True,
        why="(post_id, score DESC) covers both the filter and the order",
    ),
    BenchmarkQuery(
        name="user_posts",
        sql="SELECT id, title, score FROM bench_posts WHERE author_id = $1 "
        "ORDER BY created_at DESC LIMIT 20",
        params=[1],
        expects_index=True,
        why="(author_id, created_at DESC) covers both",
    ),
    BenchmarkQuery(
        name="vote_check",
        sql="SELECT id, value FROM bench_votes WHERE user_id = $1 AND post_id = $2",
        params=[1, 1],
        expects_index=True,
        why="(user_id, post_id) is exactly this lookup",
    ),
    BenchmarkQuery(
        name="keyset_pagination",
        sql="SELECT id, title, score, hot_score FROM bench_posts "
        "WHERE NOT is_deleted AND (hot_score < $1 OR (hot_score = $1 AND id < $2)) "
        "ORDER BY hot_score DESC, id DESC LIMIT 30",
        params=[5.0, 10000],
        expects_index=True,
        why="page two of the hot front page, on the same partial index",
    ),
    BenchmarkQuery(
        name="count_posts",
        sql="SELECT COUNT(*) FROM bench_posts",
        params=[],
        expects_index=False,
        why="counting every row reads every row; a scan here is the right plan",
    ),
    BenchmarkQuery(
        name="search_title",
        sql="SELECT id, title, score FROM bench_posts "
        "WHERE title ILIKE $1 ORDER BY score DESC LIMIT 20",
        params=["%benchmark%"],
        expects_index=False,
        why="an unanchored ILIKE has no b-tree to use — measured as the floor "
        "a real deployment replaces with a trigram or FTS index",
    ),
    BenchmarkQuery(
        name="aggregate_scores",
        sql="SELECT author_id, COUNT(*) as post_count, SUM(score) as total_score, "
        "AVG(score) as avg_score FROM bench_posts GROUP BY author_id "
        "ORDER BY total_score DESC LIMIT 10",
        params=[],
        expects_index=False,
        why="grouping every row by author reads every row",
    ),
    BenchmarkQuery(
        name="join_post_author",
        sql="SELECT p.id, p.title, p.score, u.username FROM bench_posts p "
        "JOIN bench_users u ON u.id = p.author_id "
        "WHERE NOT p.is_deleted ORDER BY p.hot_score DESC LIMIT 30",
        params=[],
        expects_index=True,
        why="the front page with its authors — the partial index orders it and "
        "the 30 rows join by primary key",
    ),
)


@dataclass(frozen=True, slots=True)
class StructuralFailure:
    """A query whose plan contradicts what it declared."""

    name: str
    tables: list[str]
    why: str


def structural_failures(results: list[QueryBenchmark]) -> list[StructuralFailure]:
    """Queries that sequential-scan against their own declaration.

    This is the half of the gate that needs no baseline: a plan that stopped
    using its index is a regression on any machine, at any speed, on the first
    run of a fresh checkout.
    """
    return [
        StructuralFailure(name=q.name, tables=q.seq_scan_tables, why=q.why)
        for q in results
        if q.expects_index and q.has_seq_scan
    ]


# ── Seed data ────────────────────────────────────────────────────────────────


async def _seed_benchmark_db(db: Database, num_posts: int = 50000) -> int:
    """Seed benchmark tables with realistic data. Returns row count."""

    # The tables (and their indexes) from the models, dropped and recreated.
    for model in reversed(BENCH_MODELS):
        await drop_table_for_model(model, db=db)
    for model in BENCH_MODELS:
        await create_table_for_model(model, db=db)

    # Seed users
    await db.execute("""
        INSERT INTO bench_users (username, karma)
        SELECT 'user_' || i, (random() * 500)::int
        FROM generate_series(1, 1000) AS i
    """)

    # Seed posts with realistic distributions
    await db.execute(f"""
        INSERT INTO bench_posts (title, author_id, score, upvotes, downvotes,
            hot_score, controversy, velocity, comment_count, is_ask, created_at)
        SELECT
            'Benchmark Post ' || i || ' — ' || md5(i::text),
            1 + (random() * 999)::int,
            (random() * 200 - 20)::int,
            (random() * 150)::int,
            (random() * 50)::int,
            (random() * 100)::float,
            random() * 5,
            random() * 20,
            (random() * 50)::int,
            random() < 0.1,
            NOW() - ((random() * 30)::int || ' days')::interval
        FROM generate_series(1, {num_posts}) AS i
    """)

    # Update weighted_score
    await db.execute("""
        UPDATE bench_posts SET weighted_score = score * (1 + random() * 0.5)
    """)

    # Seed comments (5 per post average)
    num_comments = num_posts * 5
    await db.execute(f"""
        INSERT INTO bench_comments (post_id, author_id, text, score, created_at)
        SELECT
            1 + (random() * {num_posts - 1})::int,
            1 + (random() * 999)::int,
            'Comment ' || i || ' on benchmark post',
            (random() * 50 - 5)::int,
            NOW() - ((random() * 30)::int || ' days')::interval
        FROM generate_series(1, {num_comments}) AS i
    """)

    # Seed votes (4 per post average)
    num_votes = num_posts * 4
    await db.execute(f"""
        INSERT INTO bench_votes (user_id, post_id, value)
        SELECT
            1 + (random() * 999)::int,
            1 + (random() * {num_posts - 1})::int,
            CASE WHEN random() > 0.3 THEN 1 ELSE -1 END
        FROM generate_series(1, {num_votes}) AS i
    """)

    # Fresh statistics, so the plans measured are made from these rows.
    for model in BENCH_MODELS:
        await model.objects.using(db).analyze()

    return num_posts


# ── Benchmark runner ─────────────────────────────────────────────────────────


async def _run_benchmarks(db: Database) -> list[QueryBenchmark]:
    """Run all benchmark queries with EXPLAIN ANALYZE."""
    results: list[QueryBenchmark] = []

    for query in BENCHMARK_QUERIES:
        result = await db.explain(query.sql, *query.params, analyze=True, buffers=True)

        index_names = [n.index_name for n in result.index_scans if n.index_name]

        results.append(
            QueryBenchmark(
                name=query.name,
                sql=query.sql,
                expects_index=query.expects_index,
                why=query.why,
                execution_time_ms=result.execution_time,
                planning_time_ms=result.planning_time,
                has_seq_scan=result.has_seq_scan,
                seq_scan_tables=result.seq_scan_tables,
                index_scans=index_names,
                node_type=result.plan.node_type if result.plan else "unknown",
                total_cost=result.plan.total_cost if result.plan else 0.0,
                actual_rows=result.plan.actual_rows if result.plan else 0,
            )
        )

    return results


# ── Regression detection ─────────────────────────────────────────────────────


def compare_results(
    current: BenchmarkResult,
    baseline: BenchmarkResult,
    threshold: float = 2.0,
) -> RegressionReport:
    """Compare current results against baseline. Returns regression report."""
    report = RegressionReport()

    baseline_map = {q["name"]: q for q in [asdict(q) for q in baseline.queries]}

    for query in current.queries:
        qd = asdict(query)
        base = baseline_map.get(query.name)
        if not base:
            continue

        # Timing regression: current > baseline * threshold
        if (
            base["execution_time_ms"] > 0
            and query.execution_time_ms > base["execution_time_ms"] * threshold
        ):
            report.regressions.append(
                {
                    "name": query.name,
                    "metric": "execution_time_ms",
                    "baseline": base["execution_time_ms"],
                    "current": query.execution_time_ms,
                    "ratio": query.execution_time_ms / base["execution_time_ms"],
                }
            )
            report.passed = False

        # Timing improvement
        elif (
            base["execution_time_ms"] > 0
            and query.execution_time_ms < base["execution_time_ms"] * 0.5
        ):
            report.improvements.append(
                {
                    "name": query.name,
                    "metric": "execution_time_ms",
                    "baseline": base["execution_time_ms"],
                    "current": query.execution_time_ms,
                    "ratio": query.execution_time_ms / base["execution_time_ms"],
                }
            )

        # New seq scan that wasn't there before
        if query.has_seq_scan and not base["has_seq_scan"]:
            report.new_seq_scans.append(
                {
                    "name": query.name,
                    "tables": query.seq_scan_tables,
                }
            )
            report.passed = False

    return report


# ── Output formatting ────────────────────────────────────────────────────────


def _format_table(results: list[QueryBenchmark]) -> str:
    """Format results as a human-readable table."""
    return "\n".join(
        format_table(
            ["Query", "Exec (ms)", "Plan (ms)", "Rows", "Scan", "Index"],
            [
                [
                    q.name,
                    f"{q.execution_time_ms:.3f}",
                    f"{q.planning_time_ms:.3f}",
                    str(q.actual_rows),
                    "SEQ!" if q.has_seq_scan else "idx",
                    str(len(q.index_scans)),
                ]
                for q in results
            ],
        )
    )


def _format_regression_report(report: RegressionReport) -> str:
    """Format regression report for terminal output."""
    lines: list[str] = []

    if report.regressions:
        lines.append("\nREGRESSIONS DETECTED:")
        for r in report.regressions:
            lines.append(
                f"  {r['name']}: {r['baseline']:.3f}ms → {r['current']:.3f}ms "
                f"({r['ratio']:.1f}x slower)"
            )

    if report.new_seq_scans:
        lines.append("\nNEW SEQUENTIAL SCANS:")
        for s in report.new_seq_scans:
            lines.append(f"  {s['name']}: seq scan on {', '.join(s['tables'])}")

    if report.improvements:
        lines.append("\nIMPROVEMENTS:")
        for i in report.improvements:
            lines.append(
                f"  {i['name']}: {i['baseline']:.3f}ms → {i['current']:.3f}ms "
                f"({i['ratio']:.2f}x)"
            )

    if report.passed:
        lines.append("\nAll benchmarks within threshold.")

    return "\n".join(lines)


# ── Baseline persistence ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BaselineDecision:
    """What a run decided to do with the baseline file, and why.

    Separating the decision from the benchmarking makes the gate testable
    without a live database: what matters about a regressed run is that it exits
    non-zero and leaves the baseline file byte-identical.
    """

    exit_code: int
    saved: bool
    reason: str


def _load_baseline(path: Path) -> BenchmarkResult | None:
    """Read a stored baseline, or None when no baseline exists yet."""
    if not path.exists():
        return None
    data = fast_json_loads(path.read_text())
    return BenchmarkResult(
        timestamp=data["timestamp"],
        database=data["database"],
        seed_rows=data["seed_rows"],
        total_time_ms=data["total_time_ms"],
        queries=[QueryBenchmark(**q) for q in data["queries"]],
    )


def _write_baseline(path: Path, result: BenchmarkResult) -> None:
    """Record ``result`` as the baseline at ``path`` (its directory made)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_stdlib_json.dumps(result.to_dict(), indent=2))


def resolve_baseline(
    result: BenchmarkResult,
    *,
    save: bool,
    force: bool,
    threshold: float,
    baseline_file: Path = BASELINE_FILE,
) -> BaselineDecision:
    """Compare against the baseline FIRST, then decide whether to overwrite it.

    ``--save-baseline`` used to return before the comparison ran, so one save on
    a regressed build silently became the new baseline and every later run
    passed against it — the gate disarmed itself, permanently and invisibly.
    The comparison now always runs, and a save is honoured only when the run
    passed or when there is no baseline to protect. A regression that is
    genuinely accepted needs ``--force-baseline``, which is deliberate and
    greppable in history.
    """
    baseline = _load_baseline(baseline_file)

    if baseline is None:
        if save or force:
            _write_baseline(baseline_file, result)
            logger.success("Baseline saved to {path}", path=baseline_file)
            return BaselineDecision(0, True, "no baseline existed — created one")
        logger.info("No baseline found. Run with --save-baseline to create one.")
        return BaselineDecision(0, False, "no baseline to compare against")

    report = compare_results(result, baseline, threshold)
    for line in _format_regression_report(report).split("\n"):
        logger.opt(raw=True).info(f"{line}\n")

    if report.passed:
        if save or force:
            _write_baseline(baseline_file, result)
            logger.success("Baseline saved to {path}", path=baseline_file)
            return BaselineDecision(0, True, "benchmark passed — baseline updated")
        logger.success("BENCHMARK PASSED")
        return BaselineDecision(0, False, "benchmark passed")

    logger.error(
        "BENCHMARK FAILED — {regressions} regressions, {seq_scans} new seq scans",
        regressions=len(report.regressions),
        seq_scans=len(report.new_seq_scans),
    )

    if force:
        _write_baseline(baseline_file, result)
        logger.warning(
            "--force-baseline: accepting {regressions} regressions as the new "
            "baseline at {path}",
            regressions=len(report.regressions),
            path=baseline_file,
        )
        return BaselineDecision(0, True, "regression accepted via --force-baseline")

    if save:
        logger.error(
            "Baseline NOT updated because the benchmark regressed. Re-run with "
            "--force-baseline to accept these numbers as the new baseline."
        )
    return BaselineDecision(1, False, "benchmark regressed — baseline left intact")


# ── Main entry point ─────────────────────────────────────────────────────────


async def _async_benchmark(args) -> int:
    """Run benchmark suite. Returns exit code (0 = pass, 1 = regression)."""

    # args.database wins; otherwise the single connection-URL authority
    # (DATABASE_URL / HYPER_DATABASE_URL / PG*), then a local benchmark default
    # whose auth is filled by the connection layer.
    db_url = (
        args.database
        or resolve_database_url()
        or f"postgres://localhost/{BENCHMARK_DB}"
    )
    save_baseline = args.save_baseline
    force_baseline = args.force_baseline
    json_output = args.json
    threshold = args.threshold
    num_posts = args.posts

    logger.info("HyperDjango Benchmark Suite")
    logger.opt(raw=True).info(f"{'=' * 60}\n")
    logger.info("Database: {db_url}", db_url=db_url)
    logger.info("Posts: {num_posts}", num_posts=f"{num_posts:,}")
    logger.info("Threshold: {threshold}x", threshold=threshold)

    # Connect. A missing benchmark database is the single most likely first
    # contact with this command — it is the first line of the CI recipe the
    # documentation publishes — and it used to be a 25-line traceback through
    # asyncio.runners. Name the database and the command that creates it.
    db = Database(db_url, min_size=2, max_size=4)
    try:
        await db.connect()
    # blind-except: any connection failure is reported as the one actionable
    # message; the driver's exception type is not part of this command's
    # contract and a traceback is not an operator interface.
    except Exception as exc:
        logger.error("Cannot reach the benchmark database: {error}", error=exc)
        logger.error("{advice}", advice=missing_database_advice(db_url))
        return EXIT_NO_DATABASE

    try:
        # Seed
        logger.info("Seeding benchmark data...")
        t0 = time.perf_counter()
        rows = await _seed_benchmark_db(db, num_posts)
        seed_time = (time.perf_counter() - t0) * 1000
        logger.info(
            "Seeded {rows} posts + 250K comments + 200K votes in {seed_time}ms",
            rows=f"{rows:,}",
            seed_time=f"{seed_time:.0f}",
        )

        # Run benchmarks
        logger.info("Running EXPLAIN ANALYZE benchmarks...")
        t0 = time.perf_counter()
        queries = await _run_benchmarks(db)
        total_time = (time.perf_counter() - t0) * 1000
        logger.info(
            "Completed {count} queries in {total_time}ms",
            count=len(queries),
            total_time=f"{total_time:.0f}",
        )

        # Build result

        result = BenchmarkResult(
            timestamp=utc_now().isoformat(),
            database=db_url.split("@")[-1] if "@" in db_url else db_url,
            seed_rows=rows,
            queries=queries,
            total_time_ms=total_time,
        )

        # Display results
        for line in _format_table(queries).split("\n"):
            logger.opt(raw=True).info(f"{line}\n")

        # A scan a query declared it would not take is a failure on its own,
        # with no baseline and no threshold involved.
        broken = structural_failures(queries)
        for failure in broken:
            logger.error(
                "{name} sequential-scanned {tables} — it declares an index scan "
                "({why})",
                name=failure.name,
                tables=", ".join(failure.tables) or "the table",
                why=failure.why,
            )

        # Scans a query declared are reported, not graded.
        expected_scans = [q for q in queries if q.has_seq_scan and not q.expects_index]
        if expected_scans:
            logger.info(
                "Declared sequential scans: {names}",
                names=", ".join(q.name for q in expected_scans),
            )

        # JSON output
        if json_output:
            logger.opt(raw=True).info(
                f"{_stdlib_json.dumps(result.to_dict(), indent=2)}\n"
            )

        # Compare first, then decide whether the baseline may be overwritten.
        decision = resolve_baseline(
            result,
            save=save_baseline,
            force=force_baseline,
            threshold=threshold,
        )
        if broken and not force_baseline:
            logger.error(
                "BENCHMARK FAILED — {count} quer(y/ies) lost the index scan they "
                "declare",
                count=len(broken),
            )
            return 1
        return decision.exit_code

    finally:
        # Cleanup benchmark tables
        for model in reversed(BENCH_MODELS):
            await drop_table_for_model(model, db=db)
        await db.disconnect()


def run_benchmark(args) -> None:
    """CLI entry point for hyper benchmark."""
    exit_code = asyncio.run(_async_benchmark(args))
    sys.exit(exit_code)
