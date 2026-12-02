"""
Shared wrk benchmark machinery — used by `bench_hypernews_wrk.py`,
`bench_bookstore_wrk.py`, and any future per-app wrk harness.

Each per-app script provides:
- a list of `WrkTarget` rows (slug, path, label, and optionally a method,
  a request body and extra headers, so write endpoints are benchable and
  not only reads)
- the app import spec + port for `AppRunner`
- the `hyper setup --drop --seed ...` arguments
- optional `pre_hook` (async) that can mutate targets after DB setup
  but before `AppRunner` starts — used by e.g. HyperNews to resolve
  an HMAC-signed post external ID and patch it into the URL set.
- optional `post_start_hook` (sync) that can mutate targets once the
  server is actually listening — the only place a benchmark can obtain
  something the server issues, such as a session cookie for an
  authenticated write endpoint.

It then calls `run_wrk_benchmark(...)` which handles:
- DB drop+seed via `hyper setup`
- DB connect + pre_hook
- `HYPER_POOL_SIZE` env forwarding to the server subprocess
- `AppRunner` lifecycle
- Per-target warmup + N-run median
- Stability rule: ≥ 5 s per run, jitter budget 5 %, per-run rps visible
- Structured JSON + human-readable TXT output in `logs/`

Stability rule matches `feedback_profile_before_optimize.md`:
- Every wrk run is ≥ 5 seconds (default WrkConfig.duration is "8s")
- N=3 runs per endpoint, median rps reported, jitter tracked
- Per-run rps printed so variance is never hidden
- Warmup run primes prepared statements + caches before measurement
- Any run with jitter > 5 % gets a ⚠ warning in stdout
"""

import asyncio
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from e2e_helper import AppRunner, HyperSetupError, hyper_setup  # noqa: E402

from hyperdjango import tachyon  # noqa: E402

LOGS = Path(__file__).resolve().parent.parent / "logs"


@dataclass(slots=True)
class WrkConfig:
    """wrk invocation parameters + run budget.

    Defaults are tuned for the ≥ 5 s stability rule: duration "8s" with
    multi_run 3 gives a 24 s budget per endpoint (plus one warmup run).
    """

    duration: str = "8s"
    threads: int = 4
    connections: int = 20
    multi_run: int = 3


@dataclass(slots=True)
class WrkTarget:
    """One endpoint the benchmark will hit.

    `method`, `body` and `headers` default to a plain GET, so every existing
    target is unchanged. Anything else is driven through a generated wrk Lua
    script, which is the only way wrk accepts a method or a body.
    """

    slug: str
    path: str
    label: str
    method: str = "GET"
    body: str = ""
    # Tuples rather than a dict so a target stays hashable and cannot be
    # mutated by one run and read by the next.
    headers: tuple[tuple[str, str], ...] = ()

    @property
    def needs_script(self) -> bool:
        return self.method != "GET" or bool(self.body) or bool(self.headers)

    def with_headers(self, *extra: tuple[str, str]) -> WrkTarget:
        """A copy carrying additional headers — for post-start hooks."""
        return WrkTarget(
            slug=self.slug,
            path=self.path,
            label=self.label,
            method=self.method,
            body=self.body,
            headers=self.headers + extra,
        )


@dataclass(slots=True)
class WrkRunSample:
    """Parsed output of a single wrk invocation."""

    rps: float = 0.0
    avg_ms: float = 0.0
    p50_ms: float = 0.0
    p99_ms: float = 0.0
    errors: int = 0
    total_requests: int = 0


@dataclass(slots=True)
class EndpointResult:
    """Aggregated multi-run result for one endpoint."""

    slug: str
    url: str
    label: str
    median_rps: float
    per_run_rps: list[float]
    jitter_pct: float
    # Latency as the CLIENT measured it — see `latency_is_server_side`.
    client_avg_ms: float
    client_p50_ms: float
    client_p99_ms: float
    errors: int
    total_requests: int
    connections: int

    @property
    def in_flight(self) -> float:
        """Requests in flight by Little's law: rps x avg latency.

        wrk keeps `connections` requests outstanding, so this can never exceed
        the connection count for a measurement that is about the server. When it
        does, the surplus is time the request spent queued inside wrk.
        """
        return self.median_rps * self.client_avg_ms / 1000.0

    @property
    def latency_is_server_side(self) -> bool:
        """Whether these latency numbers say anything about the server.

        The 5% slack is measurement error in wrk's own reported mean, not a
        tolerance for queueing.
        """
        return self.in_flight <= self.connections * 1.05

    def to_dict(self) -> dict[str, object]:
        return {
            "slug": self.slug,
            "url": self.url,
            "label": self.label,
            "median_rps": round(self.median_rps, 1),
            "per_run_rps": [round(v, 1) for v in self.per_run_rps],
            "jitter_pct": round(self.jitter_pct, 2),
            # Deliberately NOT named avg_ms/p50_ms/p99_ms: these are the load
            # generator's numbers and were being compared across runs as though
            # they were the server's.
            "client_avg_ms": round(self.client_avg_ms, 3),
            "client_p50_ms": round(self.client_p50_ms, 3),
            "client_p99_ms": round(self.client_p99_ms, 3),
            "connections": self.connections,
            "in_flight": round(self.in_flight, 1),
            "latency_is_server_side": self.latency_is_server_side,
            "errors": self.errors,
            "total_requests": self.total_requests,
        }


# ── wrk invocation + output parsing ──────────────────────────────────────

_RE_RPS = re.compile(r"Requests/sec:\s+([\d.]+)")
_RE_LATENCY = re.compile(r"Latency\s+([\d.]+)(us|ms|s)")
_RE_TOTAL = re.compile(r"(\d+) requests in")
_RE_NON_2XX = re.compile(r"Non-2xx or 3xx responses:\s+(\d+)")


def _unit_to_ms(value: float, unit: str) -> float:
    if unit == "us":
        return value / 1000.0
    if unit == "s":
        return value * 1000.0
    return value  # "ms"


def parse_wrk(output: str) -> WrkRunSample:
    """Parse one wrk stdout block into a typed sample."""
    sample = WrkRunSample()

    m = _RE_RPS.search(output)
    if m:
        sample.rps = float(m.group(1))

    m = _RE_LATENCY.search(output)
    if m:
        sample.avg_ms = _unit_to_ms(float(m.group(1)), m.group(2))

    for label, setter in (("50%", "p50_ms"), ("99%", "p99_ms")):
        m = re.search(rf"\s+{re.escape(label)}\s+([\d.]+)(us|ms|s)", output)
        if m:
            setattr(sample, setter, _unit_to_ms(float(m.group(1)), m.group(2)))

    m = _RE_NON_2XX.search(output)
    if m:
        sample.errors = int(m.group(1))

    m = _RE_TOTAL.search(output)
    if m:
        sample.total_requests = int(m.group(1))

    return sample


def _lua_literal(value: str) -> str:
    """A Lua long-bracket literal holding `value` verbatim.

    Long brackets need no escaping at all, provided the closing sequence does
    not occur inside — so the level is raised until it cannot. JSON bodies are
    full of quotes and backslashes, and escaping those by hand is how a
    benchmark ends up measuring a 400 response.
    """
    level = 0
    while f"]{'=' * level}]" in value:
        level += 1
    pad = "=" * level
    # A leading newline immediately after the opening bracket is swallowed by
    # Lua, so one is added and the original first character is preserved.
    return f"[{pad}[\n{value}]{pad}]"


def _write_wrk_script(target: WrkTarget) -> Path:
    """Generate the Lua script that gives wrk a method, body and headers."""
    lines = [
        "-- Generated by scripts/_wrk_bench.py. Regenerated on every run.",
        f"wrk.method = {_lua_literal(target.method)}",
    ]
    if target.body:
        lines.append(f"wrk.body = {_lua_literal(target.body)}")
    for name, value in target.headers:
        # Spaces inside the index brackets: `t[[[x]]]` lexes as the long
        # string `[[[x]]` followed by a stray `]` — a syntax error wrk
        # reports and then IGNORES, benchmarking a plain GET instead.
        lines.append(f"wrk.headers[ {_lua_literal(name)} ] = {_lua_literal(value)}")
    path = LOGS / f"wrk_{target.slug}.lua"
    path.write_text("\n".join(lines) + "\n")
    return path


def run_wrk(url: str, config: WrkConfig, script: Path | None = None) -> WrkRunSample:
    """Invoke wrk once against `url` and parse its output."""
    command = [
        "wrk",
        f"-t{config.threads}",
        f"-c{config.connections}",
        f"-d{config.duration}",
        "--latency",
    ]
    if script is not None:
        command += ["-s", str(script)]
    command.append(url)
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if script is not None and f"{script}:" in proc.stdout + proc.stderr:
        # wrk prints a script error and carries on WITHOUT the script — the
        # numbers would be some other request's. Refuse them.
        raise RuntimeError(
            f"wrk refused {script}: {(proc.stdout + proc.stderr).strip()[:400]}"
        )
    return parse_wrk(proc.stdout)


def bench_endpoint(
    target: WrkTarget, base_url: str, config: WrkConfig
) -> EndpointResult:
    """Warmup + N-run median for one endpoint."""
    url = f"{base_url}{target.path}"
    script = _write_wrk_script(target) if target.needs_script else None

    # Warmup run — not scored. Primes prepared statements, LRU caches, pool.
    _ = run_wrk(url, config, script)

    samples: list[WrkRunSample] = [
        run_wrk(url, config, script) for _ in range(config.multi_run)
    ]

    rps_values = [s.rps for s in samples]
    rps_sorted = sorted(rps_values)
    median_rps = statistics.median(rps_sorted)
    min_rps = min(rps_values) if rps_values else 0.0
    max_rps = max(rps_values) if rps_values else 0.0
    jitter_pct = ((max_rps - min_rps) / median_rps * 100 / 2) if median_rps else 0.0

    result = EndpointResult(
        slug=target.slug,
        url=url,
        label=target.label,
        median_rps=median_rps,
        per_run_rps=rps_values,
        jitter_pct=jitter_pct,
        client_avg_ms=statistics.median([s.avg_ms for s in samples]),
        client_p50_ms=statistics.median([s.p50_ms for s in samples]),
        client_p99_ms=statistics.median([s.p99_ms for s in samples]),
        errors=sum(s.errors for s in samples),
        total_requests=sum(s.total_requests for s in samples),
        connections=config.connections,
    )

    warn = " ⚠ JITTER" if jitter_pct > 5.0 else ""
    err_str = f" ({result.errors} errors)" if result.errors else ""
    print(
        f"  {target.label}: median {median_rps:,.0f} rps | "
        f"per-run {[f'{v:.0f}' for v in rps_values]} | "
        f"jitter ±{jitter_pct:.1f}%{warn}{err_str}"
    )
    if result.latency_is_server_side:
        print(
            f"    client avg {result.client_avg_ms:.2f}ms | "
            f"p50 {result.client_p50_ms:.2f}ms | "
            f"p99 {result.client_p99_ms:.2f}ms "
            f"({result.in_flight:.1f} in flight of {result.connections})"
        )
    else:
        print(
            f"    client avg {result.client_avg_ms:.2f}ms | "
            f"p50 {result.client_p50_ms:.2f}ms | "
            f"p99 {result.client_p99_ms:.2f}ms "
            f"— NOT A SERVER LATENCY: {result.in_flight:.1f} requests in flight "
            f"against {result.connections} connections, so the surplus is "
            f"queueing inside wrk. Compare rps, not these."
        )
    return result


# ── Orchestrator ─────────────────────────────────────────────────────────


@dataclass(slots=True)
class WrkBenchmark:
    """Declarative config for a per-app wrk benchmark run.

    Pass one of these to `run_wrk_benchmark(benchmark)` to execute the
    full drop+seed → warmup → benchmark → output pipeline.
    """

    name: str  # header text + output filename base
    app_spec: str  # "services.hypernews.app:app"
    port: int
    targets: list[WrkTarget]
    setup_args: list[str]  # args to `hyper setup` beyond --app
    output_slug: str  # "hypernews" → logs/bench_hypernews_wrk.{json,txt}
    config: WrkConfig = field(default_factory=WrkConfig)
    # Optional async hook that runs AFTER `hyper setup` and the DB
    # pool is connected, but BEFORE AppRunner starts. Can return a new
    # targets list (e.g. HyperNews resolves a dynamic HMAC-signed post
    # external ID and rewrites the path). Return the original list
    # unchanged when no rewrite is needed.
    pre_hook: Callable[[list[WrkTarget]], Awaitable[list[WrkTarget]]] | None = None
    # Optional hook that runs once AppRunner is listening, receiving the base
    # URL and the current targets and returning the targets to bench. This is
    # where a benchmark obtains something only the running server can issue —
    # a session cookie for an authenticated write endpoint, say — which a
    # pre-hook cannot, because nothing is listening yet.
    post_start_hook: Callable[[str, list[WrkTarget]], list[WrkTarget]] | None = None


def _hyper_setup(app_spec: str, setup_args: list[str]) -> None:
    """Provision the app's schema. Aborts the benchmark on failure.

    A benchmark declares its setup flags verbatim in ``WrkBenchmark.setup_args``
    (``--drop``, ``--seed <path>``, anything else the app needs), so they pass
    straight through instead of being re-derived here; the shared helper owns
    the timeout policy, the retry and the process-group kill.
    """
    print("\nSetting up database (drop + seed)...")
    try:
        hyper_setup(app_spec, drop=False, extra_args=setup_args)
    except HyperSetupError as exc:
        print(f"  {exc}")
        sys.exit(1)


def _dump_outputs(benchmark: WrkBenchmark, results: list[EndpointResult]) -> None:
    """Write logs/bench_<slug>_wrk.{json,txt}."""
    LOGS.mkdir(parents=True, exist_ok=True)

    json_path = LOGS / f"bench_{benchmark.output_slug}_wrk.json"
    json_path.write_text(
        json.dumps(
            {
                "name": benchmark.name,
                "wrk_threads": benchmark.config.threads,
                "wrk_connections": benchmark.config.connections,
                "wrk_duration": benchmark.config.duration,
                "multi_run": benchmark.config.multi_run,
                "results": [r.to_dict() for r in results],
            },
            indent=2,
        )
    )
    print(f"\n  JSON: {json_path}")

    txt_path = LOGS / f"bench_{benchmark.output_slug}_wrk.txt"
    lines = [
        "=" * 70,
        f"  {benchmark.name} wrk Benchmark Summary",
        f"  wrk: -t{benchmark.config.threads} -c{benchmark.config.connections} "
        f"-d{benchmark.config.duration} × {benchmark.config.multi_run} runs",
        "=" * 70,
        "",
        f"{'Endpoint':<55} {'rps':>10}  {'jitter':>8}  {'client p50':>11}"
        f"  {'client p99':>11}  {'in flight':>10}",
        "-" * 110,
    ]
    for r in results:
        flag = "" if r.latency_is_server_side else "  (client-bound)"
        lines.append(
            f"{r.label:<55} "
            f"{r.median_rps:>10,.0f}  "
            f"±{r.jitter_pct:>6.1f}%  "
            f"{r.client_p50_ms:>9.2f}ms  "
            f"{r.client_p99_ms:>9.2f}ms  "
            f"{r.in_flight:>10.1f}{flag}"
        )
    lines.append("")
    lines.append(
        "Latency columns are what wrk measured end to end, including time a "
        "request spent queued inside wrk itself. They are a property of the "
        f"server only while 'in flight' (rps x avg latency) stays at or under "
        f"the {benchmark.config.connections} connections wrk holds open; a row "
        "marked (client-bound) exceeded that, so compare its rps and ignore its "
        "latency."
    )
    lines.append("")
    lines.append(f"Generated: {json_path}")
    txt_path.write_text("\n".join(lines))
    print(f"  TXT:  {txt_path}")


def run_wrk_benchmark(benchmark: WrkBenchmark) -> list[EndpointResult]:
    """Execute a full wrk benchmark run end-to-end.

    Returns the aggregated per-endpoint results so callers can assert
    on them in tests or follow-up analysis.
    """
    LOGS.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print(f"  {benchmark.name} wrk benchmark (wire-speed, multi-run median)")
    print(
        f"  Endpoints: {len(benchmark.targets)} | "
        f"runs: {benchmark.config.multi_run} | "
        f"duration: {benchmark.config.duration}"
    )
    print(f"  wrk: -t{benchmark.config.threads} -c{benchmark.config.connections}")
    print("=" * 70)

    _hyper_setup(benchmark.app_spec, benchmark.setup_args)

    os.environ["HYPER_LOAD_TEST"] = "1"
    os.environ["RATE_LIMIT"] = "0"

    # Run the pre-hook (if any) before AppRunner starts. The pre-hook
    # can connect the DB, seed additional data, and mutate targets.
    targets = benchmark.targets
    if benchmark.pre_hook is not None:
        targets = asyncio.run(benchmark.pre_hook(list(targets)))

    # Forward HYPER_POOL_SIZE override to the AppRunner subprocess.
    runner_env: dict[str, str] = {}
    pool_size = int(os.environ.get("HYPER_POOL_SIZE", "0"))
    if pool_size > 0:
        runner_env["HYPER_POOL_SIZE"] = str(pool_size)
        print(f"  HYPER_POOL_SIZE override: {pool_size}")

    results: list[EndpointResult] = []
    with AppRunner(
        benchmark.app_spec,
        host="127.0.0.1",
        port=benchmark.port,
        env=runner_env,
    ) as runner:
        base = runner.url()
        if benchmark.post_start_hook is not None:
            targets = benchmark.post_start_hook(base, list(targets))
        for target in targets:
            print(f"\n── {target.label} — {base}{target.path} ──")
            results.append(bench_endpoint(target, base, benchmark.config))

    _dump_outputs(benchmark, results)

    print("\n" + "=" * 70)
    print(f"  {benchmark.name} wrk benchmark complete")
    print("=" * 70)

    return results


@dataclass(frozen=True, slots=True)
class ProfileRequest:
    """Profile one target of a benchmark under its own wrk load."""

    slug: str
    label: str
    """logs/profiles/<label>.{bin,html,pstats}"""
    seconds: float = 10.0
    mode: str = "cpu"
    baseline: str = ""
    """A previous label: the flame graph is then the difference."""


def profile_wrk_target(benchmark: WrkBenchmark, request: ProfileRequest) -> Path:
    """Run ``benchmark``'s setup and hooks, drive ONE target (``request.slug``)
    with wrk — its method, body and headers, so POST endpoints behind a
    post-start hook profile like GETs — and sample every server thread with
    Tachyon while the load runs. The flame graph's path."""
    _hyper_setup(benchmark.app_spec, benchmark.setup_args)
    os.environ["HYPER_LOAD_TEST"] = "1"
    os.environ["RATE_LIMIT"] = "0"
    targets = benchmark.targets
    if benchmark.pre_hook is not None:
        targets = asyncio.run(benchmark.pre_hook(list(targets)))
    profiles = LOGS / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    binary = profiles / f"{request.label}.bin"
    with AppRunner(
        benchmark.app_spec,
        host="127.0.0.1",
        port=benchmark.port,
        env={"HYPER_DEBUG": "0"},
    ) as runner:
        base = runner.url()
        if benchmark.post_start_hook is not None:
            targets = benchmark.post_start_hook(base, list(targets))
        chosen = [t for t in targets if t.slug == request.slug]
        if not chosen:
            raise SystemExit(f"no target {request.slug!r}: {[t.slug for t in targets]}")
        target = chosen[0]
        command = [
            "wrk",
            f"-t{benchmark.config.threads}",
            f"-c{benchmark.config.connections}",
            f"-d{request.seconds + 3:g}s",
            "--latency",
        ]
        if target.needs_script:
            command += ["-s", str(_write_wrk_script(target))]
        command.append(f"{base}{target.path}")
        load = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        # Let the load reach steady state before sampling.
        time.sleep(1.5)
        tachyon.sample(
            tachyon.SampleRequest(
                pid=runner.pid,
                seconds=request.seconds,
                output=binary,
                output_format="binary",
                mode=request.mode,
            )
        )
        wrk_out, _ = load.communicate(timeout=request.seconds + 60)
    graph = profiles / f"{request.label}.html"
    baseline = profiles / f"{request.baseline}.bin" if request.baseline else None
    tachyon.replay(binary, graph, "flamegraph", diff_baseline=baseline)
    tachyon.replay(binary, profiles / f"{request.label}.pstats", "pstats")
    (profiles / f"{request.label}.wrk.txt").write_text(wrk_out)
    sample = parse_wrk(wrk_out)
    print(
        f"wrk {target.label}: {sample.rps:,.0f} rps, p50 {sample.p50_ms:.2f} ms, "
        f"p99 {sample.p99_ms:.2f} ms"
    )
    print(f"→ {binary}\n→ {graph}\n→ {profiles / (request.label + '.pstats')}")
    return graph
