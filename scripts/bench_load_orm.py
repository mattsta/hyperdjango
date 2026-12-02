"""
Production load test: full HTTP → ORM QuerySet → pg.zig → response.

NOT part of the test suite — the runner discovers `scripts/test_*.py`, and this
is a wire-speed measurement that wants the machine to itself. Run it directly,
on a quiet host:

    uv run python scripts/bench_load_orm.py                  # measure + compare
    uv run python scripts/bench_load_orm.py --save-baseline  # accept if it passes
    uv run python scripts/bench_load_orm.py --force-baseline # accept a regression
    uv run python scripts/bench_load_orm.py --runs 5         # more samples

What it does:
  1. Seeds the database (hyper setup --drop --seed)
  2. Starts the server via AppRunner (rate limiting disabled)
  3. Runs wrk against each endpoint — warms up until it stops getting faster,
     then scores N runs, and scores them again if THOSE were still climbing
  4. Takes the median rps per endpoint and reports its spread and its trend
  5. Compares every endpoint against benchmarks/baselines/load_orm.json
  6. Writes that baseline only when asked, only when the run passed, and only
     when no endpoint was still getting faster while it was scored

Endpoints tested (full ORM stack through Zig HTTP → pg.zig):
  - /health                    → no DB (raw Zig HTTP baseline)
  - /api/v1/books/             → ORM filter + order + paginate
  - /api/v1/books/1            → select_related + aggregate
  - /api/v1/books/stats        → COUNT + FILTER aggregate
  - /api/v1/reviews/           → CursorPagination (HMAC cursors)
  - /api/v1/books/?search=...  → FullTextSearchFilter

The pass/fail is THROUGHPUT against the stored baseline, never latency. wrk
reports the time from the client writing a request to the client reading its
response, which at a fixed connection count includes every millisecond the
request spent queued inside wrk: at saturation the mean is `connections / rps`
by Little's law, so a latency threshold at a fixed connection count is a
statement about the load generator. `in_flight` (rps x avg latency) is recorded
beside each row so a reader can see when that happened.

The load itself is sized from the machine and from the worker count the server
will actually start, and is recorded in the baseline: a run at one load is not
comparable to a baseline taken at another, and this refuses to compare them
rather than reporting the difference as a regression.
"""

import argparse
import http.client
import json
import os
import re
import shutil
import statistics
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from e2e_helper import TEST_PORTS, AppRunner, Session, http_get

from hyperdjango.conf import resolve_thread_count
from hyperdjango.testkit import hyper_setup

PARALLEL = os.environ.get("HYPER_TEST_PARALLEL") == "1"
HAS_WRK = shutil.which("wrk") is not None
PASS = 0
FAIL = 0


@dataclass(frozen=True, slots=True)
class LoadShape:
    """How hard the generator pushes, and for how long.

    Every number this benchmark reports is a number AT THIS SHAPE. Two shapes
    do not produce comparable throughput, so the shape is recorded in the
    baseline and a comparison across different ones is refused rather than
    reported as a regression.
    """

    threads: int
    connections: int
    duration: str
    runs: int

    @property
    def label(self) -> str:
        return f"{self.threads}t/{self.connections}c/{self.duration}×{self.runs}"

    def as_json(self) -> dict[str, int | str]:
        return {
            "threads": self.threads,
            "connections": self.connections,
            "duration": self.duration,
            "runs": self.runs,
        }


def resolve_load_shape(runs: int) -> LoadShape:
    """The load this machine can apply to this server and still be measuring it.

    The shape used to be 16 wrk threads and 200 connections, fixed. On a
    ten-core machine that is 16 generator threads competing with the server's
    own 24 workers for ten cores, holding 200 requests outstanding against a
    server that can work on 24 — so most of every request's life was spent
    queued, the accept queue overflowed into socket errors, and how many
    requests got through in ten seconds depended on how the scheduler happened
    to split the cores that run. Measured spread across three runs on an idle
    machine: ±14%, ±21%, ±14% on three of six endpoints, which is not a
    measurement of anything.

    So both halves are sized from what is actually there. The connection count
    comes from the worker count the server will start — the ONE authority for
    it, the same equation the server uses — at two requests per worker: enough
    that no worker ever idles waiting for the generator, shallow enough that
    the queue is not where the time goes. The generator gets a quarter of the
    cores, because it is the part that must not become the bottleneck.
    """
    workers = resolve_thread_count().resolved
    cores = os.cpu_count() or 4
    if PARALLEL:
        # Sharing the machine with a full test suite: one request per worker,
        # and the shortest run the stability rule allows.
        return LoadShape(
            threads=max(2, min(4, cores // 4)),
            connections=max(8, workers),
            duration="5s",
            runs=runs,
        )
    return LoadShape(
        threads=max(2, min(8, cores // 4)),
        connections=max(16, workers * 2),
        duration="10s",
        runs=runs,
    )


# Python fallback config (when wrk not available)
PY_THREADS = 4 if PARALLEL else 8
PY_RPT = 50 if PARALLEL else 500

#: Beside `hyper benchmark`'s baseline, and for the same reason: a baseline under
#: `logs/` is ignored by git, so it can never be the reference a second machine
#: or a CI job compares against — it only ever described the last run on the
#: box that produced it.
BASELINE_PATH = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "baselines"
    / "load_orm.json"
)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class BenchResult:
    name: str
    url: str
    requests: int = 0
    errors: int = 0
    rps: float = 0.0
    avg_ms: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    max_ms: float = 0.0
    duration_s: float = 0.0
    tool: str = "wrk"
    # Spread of the scored runs this row is the median of, as a +/- percentage.
    jitter_pct: float = 0.0
    per_run_rps: list[float] = field(default_factory=list)
    # The scored runs read IN ORDER: how far the last is from the first, and
    # whether every step went the same way. A spread is the shape a settled
    # endpoint produces; a climb means the median came out of a curve.
    trend_pct: float = 0.0
    trend_direction: str = "none"
    # Connections the load generator held open while measuring, so a reader can
    # tell whether the latency below is the server's or the generator's.
    connections: int = 0

    @property
    def trend_direction_climbing(self) -> bool:
        """Whether this row's scored runs were still rising past the tolerance.

        The property rather than the raw fields, because a baseline is refused
        on exactly this question and the rule belongs in one place.
        """
        return self.trend_direction == "rising" and self.trend_pct > TREND_TOLERANCE_PCT

    @property
    def in_flight(self) -> float:
        """Requests outstanding by Little's law: rps x avg latency."""
        return self.rps * self.avg_ms / 1000.0

    @property
    def latency_is_server_side(self) -> bool:
        """Whether this row's latency says anything about the server.

        wrk holds `connections` requests outstanding; anything above that is
        time the request spent queued inside wrk. The 5% slack is measurement
        error in wrk's reported mean, not a tolerance for queueing.
        """
        return self.connections > 0 and self.in_flight <= self.connections * 1.05


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def ok(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
    return condition


def _parse_wrk_output(output: str, name: str, url: str) -> BenchResult:
    """Parse wrk text output into a BenchResult."""
    r = BenchResult(name=name, url=url, tool="wrk")

    # Requests/sec: 52474.09
    m = re.search(r"Requests/sec:\s+([\d.]+)", output)
    if m:
        r.rps = float(m.group(1))

    # Latency   458.19us  773.15us  37.31ms   90.34%
    m = re.search(r"Latency\s+([\d.]+)(us|ms|s)", output)
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        r.avg_ms = val * 0.001 if unit == "us" else val * 1000 if unit == "s" else val

    # Max latency
    m = re.search(
        r"Latency\s+[\d.]+(?:us|ms|s)\s+[\d.]+(?:us|ms|s)\s+([\d.]+)(us|ms|s)", output
    )
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        r.max_ms = val * 0.001 if unit == "us" else val * 1000 if unit == "s" else val

    # NNN requests in Xs
    m = re.search(r"(\d+) requests in ([\d.]+)s", output)
    if m:
        r.requests = int(m.group(1))
        r.duration_s = float(m.group(2))

    # Socket errors
    m = re.search(r"Socket errors:.*read (\d+)", output)
    if m:
        r.errors = int(m.group(1))

    # Non-2xx (if present)
    m = re.search(r"Non-2xx or 3xx responses:\s+(\d+)", output)
    if m:
        r.errors += int(m.group(1))

    return r


def run_wrk(name: str, url: str, shape: LoadShape) -> BenchResult:
    """Run wrk benchmark and return parsed result."""
    result = subprocess.run(
        [
            "wrk",
            f"-t{shape.threads}",
            f"-c{shape.connections}",
            f"-d{shape.duration}",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = result.stdout + result.stderr
    r = _parse_wrk_output(output, name, url)

    # Print raw wrk output indented
    for line in output.strip().split("\n"):
        if line.strip():
            print(f"    {line.strip()}")

    return r


# ---------------------------------------------------------------------------
# Python fallback (when wrk not installed)
# ---------------------------------------------------------------------------


def _py_worker(url, count, results, errors):
    parsed = urllib.parse.urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
    try:
        for _ in range(count):
            start = time.perf_counter()
            try:
                conn.request("GET", path, headers={"Connection": "keep-alive"})
                resp = conn.getresponse()
                resp.read()
                elapsed = (time.perf_counter() - start) * 1000
                if resp.status == 200:
                    results.append(elapsed)
                else:
                    errors.append(resp.status)
            except Exception:
                errors.append(0)
                conn = http.client.HTTPConnection(
                    parsed.hostname, parsed.port, timeout=10
                )
    finally:
        conn.close()


def run_python(name: str, url: str) -> BenchResult:
    """Python-threaded fallback benchmark."""
    results: list[float] = []
    errors: list[int] = []
    total = PY_THREADS * PY_RPT

    workers = []
    start = time.perf_counter()
    for _ in range(PY_THREADS):
        t = threading.Thread(target=_py_worker, args=(url, PY_RPT, results, errors))
        workers.append(t)
        t.start()
    for t in workers:
        t.join()
    wall = time.perf_counter() - start

    r = BenchResult(name=name, url=url, tool="python")
    r.requests = len(results)
    r.errors = len(errors)
    r.duration_s = wall
    r.rps = len(results) / wall if wall > 0 else 0

    if results:
        results.sort()
        r.avg_ms = statistics.mean(results)
        r.p50_ms = results[len(results) // 2]
        r.p95_ms = results[int(len(results) * 0.95)]
        r.p99_ms = results[int(len(results) * 0.99)]
        r.max_ms = results[-1]

    print(
        f"    {r.requests}/{total} ok, {r.errors} errors | "
        f"{r.rps:.0f} req/s | avg {r.avg_ms:.1f}ms | "
        f"p50 {r.p50_ms:.1f}ms | p99 {r.p99_ms:.1f}ms | wall {wall:.2f}s"
    )

    return r


#: Scored runs per endpoint. The median of an odd number of runs is one of the
#: runs, so a single freak sample cannot become the reported number.
DEFAULT_RUNS = 3


def run_bench_once(name: str, url: str, shape: LoadShape) -> BenchResult:
    """One scored run using wrk (preferred) or the Python fallback."""
    if HAS_WRK:
        return run_wrk(name, url, shape)
    return run_python(name, url)


#: How many warmup runs may be spent waiting for an endpoint to stop getting
#: faster. Four is two more than any endpoint here has needed.
MAX_WARMUP_RUNS = 4

#: Two consecutive warmups this close together mean the system has stopped
#: warming. Deliberately tighter than the 5% the scored runs are judged by, so
#: scoring never starts inside the part of the curve that is still climbing.
WARM_TOLERANCE_PCT = 3.0


def warm_up(name: str, url: str, shape: LoadShape) -> str:
    """Run the endpoint until it stops getting faster, and say what happened.

    One warmup run was not enough, and the evidence was in the scored numbers:
    in four of six endpoints every scored run beat the one before it, which is a
    trend and not a spread — the first scored run was still paying for
    something. Several things warm on first contact and are per CONNECTION
    rather than per process: pg.zig parses each prepared statement once per
    pooled connection, the pool opens its slots on demand rather than up front,
    and each of the server's worker threads pins its own connection the first
    time it serves a request. With dozens of connections and one warmup run,
    scoring began before most of those pairs had met.

    Waiting for two consecutive runs to agree measures that directly, instead of
    guessing at a number of warmup runs that would be just as arbitrary as one.
    """
    previous = 0.0
    for attempt in range(1, MAX_WARMUP_RUNS + 1):
        sample = run_bench_once(f"{name} (warmup {attempt})", url, shape)
        settled = previous > 0 and abs(sample.rps - previous) <= previous * (
            WARM_TOLERANCE_PCT / 100.0
        )
        if settled:
            return f"warm after {attempt} warmup runs"
        previous = sample.rps
    return f"still climbing after {MAX_WARMUP_RUNS} warmup runs"


#: A scored set whose runs climb in order by more than this, first to last, is
#: a TREND and not a spread: the endpoint was still warming while it was being
#: scored, and its median came from the middle of a curve. The same figure as
#: the warmup's convergence tolerance, because it is the same question asked of
#: the runs that actually count.
TREND_TOLERANCE_PCT = 3.0

#: How many times a scored set may be discarded for still climbing. Each
#: discarded set is more warmup, which is what the endpoint was asking for.
MAX_SCORING_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class Trend:
    """Whether a set of scored runs moved in one direction, and by how much.

    ``direction`` is ``"rising"`` or ``"falling"`` only when EVERY step went
    that way — one run out of order makes the set a spread, which is what a
    settled endpoint produces — and ``change_pct`` is first to last.
    """

    direction: str
    change_pct: float

    @property
    def still_warming(self) -> bool:
        return self.direction == "rising" and self.change_pct > TREND_TOLERANCE_PCT

    @property
    def degrading(self) -> bool:
        return self.direction == "falling" and -self.change_pct > TREND_TOLERANCE_PCT


def trend_of(rps_values: list[float]) -> Trend:
    """Read a scored set IN ORDER: monotone or not, and by how much end to end."""
    if len(rps_values) < 2 or rps_values[0] <= 0:
        return Trend(direction="none", change_pct=0.0)
    steps = [rps_values[i + 1] - rps_values[i] for i in range(len(rps_values) - 1)]
    change = (rps_values[-1] - rps_values[0]) / rps_values[0] * 100.0
    if all(step > 0 for step in steps):
        return Trend(direction="rising", change_pct=change)
    if all(step < 0 for step in steps):
        return Trend(direction="falling", change_pct=change)
    return Trend(direction="none", change_pct=change)


def score_once(name: str, url: str, shape: LoadShape) -> tuple[BenchResult, Trend]:
    """One scored set: the median row, its spread, and the set's trend."""
    samples = [run_bench_once(name, url, shape) for _ in range(max(shape.runs, 1))]
    rps_values = [s.rps for s in samples]
    ordered = sorted(samples, key=lambda s: s.rps)
    median = ordered[len(ordered) // 2]

    spread = max(rps_values) - min(rps_values)
    median.jitter_pct = (spread / median.rps * 100 / 2) if median.rps else 0.0
    median.per_run_rps = rps_values
    median.connections = shape.connections if HAS_WRK else PY_THREADS
    median.requests = sum(s.requests for s in samples)
    median.errors = sum(s.errors for s in samples)
    return median, trend_of(rps_values)


def run_bench(name: str, url: str, shape: LoadShape) -> BenchResult:
    """Warm up, then score until the scored runs are a spread and not a trend.

    Convergence between two WARMUP runs was not enough. An endpoint can pass
    that check and then produce three scored runs each beating the one before
    it — 3830, 3980 and 4378 requests per second on an idle machine, a 14%
    climb reported as ±7% of jitter around a median taken from the middle of
    it. Two consecutive runs agreeing says the curve is locally flat, which a
    slow climb is too, at every point along it.

    So the rule is applied where it matters, to the runs that are scored. A set
    whose runs rise in order by more than the tolerance is discarded and taken
    again — the discarded set is exactly the extra warmup the endpoint was
    asking for — and the trend of the set that is kept travels with the row. A
    set that FALLS the same way is not warming, and re-scoring cannot fix a
    machine that is getting slower under the measurement, so that is reported
    rather than retried.

    The returned row is the sample whose rps is the median, so every field in it
    came from one real run rather than from averaging unrelated numbers.
    """
    print(f"    {warm_up(name, url, shape)}")

    for attempt in range(1, MAX_SCORING_ATTEMPTS + 1):
        median, trend = score_once(name, url, shape)
        if not trend.still_warming or attempt == MAX_SCORING_ATTEMPTS:
            break
        runs = [f"{v:.0f}" for v in median.per_run_rps]
        print(
            f"    scored runs still climbing ({trend.change_pct:+.1f}% across "
            f"{runs}) — discarding them as warmup and scoring again"
        )

    median.trend_pct = trend.change_pct
    median.trend_direction = trend.direction

    notes: list[str] = []
    if median.jitter_pct > 5.0:
        notes.append("JITTER > 5%")
    if trend.still_warming:
        notes.append(
            f"STILL CLIMBING {trend.change_pct:+.1f}% after "
            f"{MAX_SCORING_ATTEMPTS} scored sets"
        )
    if trend.degrading:
        notes.append(f"FALLING {trend.change_pct:+.1f}% across the scored runs")
    warn = ("  " + " | ".join(notes)) if notes else ""
    print(
        f"    median {median.rps:,.0f} rps | "
        f"runs {[f'{v:.0f}' for v in median.per_run_rps]} | "
        f"jitter ±{median.jitter_pct:.1f}%{warn}"
    )
    return median


# ---------------------------------------------------------------------------
# Baseline: compare first, write second
# ---------------------------------------------------------------------------

#: How far below its recorded rps an endpoint may land before the run fails.
#: Wide enough to absorb this harness's own run-to-run spread on a quiet host —
#: measured, once the load was sized to the machine and the warmup ran to
#: convergence, at 0.3% to 1.1% on five of six endpoints and 5.3% on the sixth,
#: which took its first sample as another process arrived. Narrow enough that a
#: real regression cannot hide inside it.
REGRESSION_TOLERANCE_PCT = 15.0


@dataclass(frozen=True, slots=True)
class Baseline:
    """The recorded run this one is measured against, and the load it was under."""

    rps: dict[str, float]
    shape: dict[str, int | str]
    timestamp: str

    def comparable_to(self, shape: LoadShape) -> bool:
        """Whether this run's numbers mean the same thing as the stored ones.

        Throughput is a number AT a load. A baseline recorded at 200
        connections and one measured at 48 are different quantities, and
        subtracting them produces a regression report about arithmetic. An
        older baseline that recorded no shape at all cannot be shown to match,
        so it does not.
        """
        return bool(self.shape) and self.shape == shape.as_json()


def load_baseline() -> Baseline | None:
    """The recorded run, or None when no baseline exists yet."""
    if not BASELINE_PATH.exists():
        return None
    stored = json.loads(BASELINE_PATH.read_text())
    return Baseline(
        rps={row["name"]: float(row["rps"]) for row in stored["results"]},
        shape=stored.get("shape", {}),
        timestamp=stored.get("timestamp", ""),
    )


def compare_to_baseline(
    results: list[BenchResult], baseline: dict[str, float] | None
) -> list[tuple[str, float, float]]:
    """Endpoints that lost more throughput than the tolerance allows."""
    if baseline is None:
        return []
    floor = 1.0 - REGRESSION_TOLERANCE_PCT / 100.0
    return [
        (r.name, baseline[r.name], r.rps)
        for r in results
        if r.name in baseline
        and baseline[r.name] > 0
        and r.rps < baseline[r.name] * floor
    ]


def resolve_baseline(
    results: list[BenchResult],
    tool: str,
    shape: LoadShape,
    args: argparse.Namespace,
    regressed: bool,
) -> str:
    """Decide whether this run may become the baseline, and say why.

    The file used to be written unconditionally at the end of every run, so a
    slow build silently became the reference and every later run passed against
    it. A gate that can disarm itself on a bad build is not a gate — the same
    rule `hyper benchmark --save-baseline` already applies.
    """
    if not (args.save_baseline or args.force_baseline):
        return (
            f"Baseline left unchanged: {BASELINE_PATH} (pass --save-baseline to update)"
        )
    if regressed and not args.force_baseline:
        return (
            "Baseline NOT updated because the run regressed. Re-run with "
            "--force-baseline to accept these numbers deliberately."
        )
    climbing = [
        f"{r.name} ({r.trend_pct:+.1f}%)" for r in results if r.trend_direction_climbing
    ]
    if climbing and not args.force_baseline:
        return (
            "Baseline NOT updated: these endpoints were still getting faster "
            "while they were scored, so their medians came out of a curve — "
            + ", ".join(climbing)
            + ". Re-run on a quiet machine, or --force-baseline to accept them."
        )
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tool": tool,
        "config": shape.label,
        # The load these numbers were taken under. A later run at a different
        # shape is not comparable to them and is told so instead of being
        # reported as a regression.
        "shape": shape.as_json(),
        "runs": shape.runs,
        "results": [
            {
                "name": r.name,
                "rps": round(r.rps, 1),
                "jitter_pct": round(r.jitter_pct, 2),
                "trend_pct": round(r.trend_pct, 2),
                "trend_direction": r.trend_direction,
                "client_avg_ms": round(r.avg_ms, 2),
                "client_max_ms": round(r.max_ms, 2),
                "in_flight": round(r.in_flight, 1),
                "latency_is_server_side": r.latency_is_server_side,
                "requests": r.requests,
                "errors": r.errors,
            }
            for r in results
        ],
    }
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BASELINE_PATH.write_text(json.dumps(payload, indent=2))
    if regressed:
        return f"--force-baseline: regressed numbers accepted as {BASELINE_PATH}"
    return f"Baseline saved: {BASELINE_PATH}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--save-baseline",
        action="store_true",
        help="record this run as the baseline, but only if it passed",
    )
    parser.add_argument(
        "--force-baseline",
        action="store_true",
        help="record this run as the baseline even though it regressed",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_RUNS,
        help=f"scored runs per endpoint, median taken (default {DEFAULT_RUNS})",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    args = parse_args()
    tool = "wrk" if HAS_WRK else "python (fallback)"
    shape = resolve_load_shape(args.runs)
    conn_count = shape.connections if HAS_WRK else PY_THREADS
    mode = "PARALLEL (reduced)" if PARALLEL else "STANDALONE"
    conns = shape.label if HAS_WRK else f"{PY_THREADS}t×{PY_RPT}req×{args.runs}"

    print("=" * 70)
    print("  E2E Production Load Test: Full ORM Stack")
    print("  Zig HTTP → Python → ORM QuerySet (compiled cache) → pg.zig")
    print(f"  Tool: {tool} | Mode: {mode} | Config: {conns}")
    print(
        f"  Load sized from {os.cpu_count() or 0} cores and "
        f"{resolve_thread_count().resolved} server workers"
    )
    print("=" * 70)

    port = TEST_PORTS["load_orm"]

    # 1. Setup + seed
    hyper_setup(
        "services.bookstore_api.app:app",
        seed="services.bookstore_api.seed:run",
    )

    # 2. Start server (rate limiting disabled)
    with AppRunner(
        "services.bookstore_api.app:app",
        host="127.0.0.1",
        port=port,
        env={"HYPER_LOAD_TEST": "1"},
    ) as runner:
        base = runner.url()

        # 3. Auth check
        print("\n── Auth ──")
        s = Session(base)
        r = s.post(
            "/auth/register",
            body={
                "username": f"loadtest_{int(time.time())}",
                "password": "loadtest_pass_123",
            },
        )
        ok("register returns 201", r.status == 201, f"got {r.status}: {r.body[:200]}")
        ok("register sets session cookie", "sessionid" in s.cookie_jar)

        # 4. Warmup
        print("\n── Warmup ──")
        for _ in range(20):
            http_get(f"{base}/api/v1/books/")
        print("    20 requests sent (cache + pool primed)")

        # 5. Benchmarks
        results: list[BenchResult] = []

        endpoints = [
            ("Health (no DB)", f"{base}/health"),
            ("List (filter+page)", f"{base}/api/v1/books/"),
            ("Detail (join+agg)", f"{base}/api/v1/books/1"),
            ("Stats (aggregate)", f"{base}/api/v1/books/stats"),
            ("Reviews (cursor)", f"{base}/api/v1/reviews/"),
            ("Search (FTS)", f"{base}/api/v1/books/?search=python"),
        ]

        for name, url in endpoints:
            print(f"\n── {name} ──")
            bench_result = run_bench(name, url, shape)
            results.append(bench_result)
            error_pct = (bench_result.errors / max(bench_result.requests, 1)) * 100
            ok(f"{name} < 1% errors", error_pct < 1, f"{error_pct:.1f}% errors")

        # 6. Throughput comparison against the stored baseline
        stored = load_baseline()
        comparable = stored is not None and stored.comparable_to(shape)
        regressions = compare_to_baseline(results, stored.rps if comparable else None)
        for name, previous, now in regressions:
            ok(
                f"{name} holds its baseline throughput",
                False,
                f"{previous:,.0f} → {now:,.0f} rps "
                f"({(now / previous - 1) * 100:+.1f}%, tolerance "
                f"-{REGRESSION_TOLERANCE_PCT:.0f}%)",
            )
        if stored is None:
            print("\n  No baseline yet — run with --save-baseline to create one.")
        elif not comparable:
            print(
                f"\n  Baseline from {stored.timestamp or 'an earlier run'} was "
                f"recorded at {stored.shape or 'an unrecorded load'} and this run "
                f"is at {shape.as_json()} — throughput at one load says nothing "
                "about throughput at another, so nothing is compared. Re-record "
                "with --save-baseline."
            )
        elif not regressions:
            ok(
                f"all {len(results)} endpoints hold their baseline throughput",
                True,
            )

        # 7. Report table
        print("\n" + "=" * 86)
        print(
            f"  {'Endpoint':<25} {'req/s':>9} {'jitter':>8} {'trend':>8} "
            f"{'client avg':>11} {'in flight':>10} {'errs':>6}"
        )
        print("  " + "-" * 87)
        for r in results:
            flag = "" if r.latency_is_server_side else " *"
            climbing = "!" if r.trend_direction_climbing else " "
            print(
                f"  {r.name:<25} {r.rps:>8,.0f} ±{r.jitter_pct:>6.1f}% "
                f"{r.trend_pct:>+6.1f}%{climbing} "
                f"{r.avg_ms:>9.1f}ms {r.in_flight:>10.1f}{flag} {r.errors:>5}"
            )
        print("=" * 86)
        print(
            f"  in flight = rps x avg latency. A row marked * exceeded the "
            f"{conn_count} connections wrk held open, so its latency is queueing "
            "inside wrk and says nothing about the server. Compare req/s."
        )

        # 8. Baseline persistence — compare first, write second
        decision = resolve_baseline(results, tool, shape, args, bool(regressions))
        print(f"\n  {decision}")

    # Final
    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
