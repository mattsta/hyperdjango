"""Profile one HTTP shape under wrk: Tachyon, native stacks, or server CPU per request.

The HTTP battery (`make bench-http`) says WHAT a shape does; this says WHERE
the server spends it. The server is the battery's own fixture (the same app,
the same environment) or, with `--app module:attr`, a service booted through
AppRunner after `hyper setup --drop --seed`; wrk drives `--path` at c
connections while one of three samplers runs:

* `--sampler tachyon` (default) — CPython 3.15's sampling profiler attached to
  the server process mid-load (`hyperdjango.tachyon`, every thread, CPU mode by
  default) → logs/profiles/<label>.{bin,html,pstats}; `--baseline OTHER` makes
  the flame graph a diff against OTHER.bin.
* `--sampler macos` — the native stacks (macOS `sample`, every thread,
  call-tree text) → logs/profiles/<label>.sample.txt, for shapes where Python is
  a sliver of the samples and the time is in the Zig server
  (`sample_callers.py`, `sample_breakdown.py` read it).
* `--sampler coldstart` — boots the server fresh and times its first
  `--cold-requests` requests in order on one connection, then (a second fresh
  boot) on `--connections`: the first request, the first 10 and 100 against
  the steady state (the last fifth) → logs/profiles/<label>.coldstart.json.
* `--sampler none --repeat N` — measures only: N wrk runs of `--seconds`
  against one server, each run's req/s and the server's CPU time per request
  (process user+system over the run / responses), and the medians →
  logs/profiles/<label>.wrk.json, wrk's own reports beside it in .wrk.txt.
  CPU per request is the number a fix is accepted with once the server
  outruns wrk: req/s then measures the client, and a shared host moves it
  ±10 %.

    uv run python scripts/profile_http_shape.py --model reactor --connections 256 \\
        --sampler none --label reactor-c256
    uv run python scripts/profile_http_shape.py --model reactor --app \\
        services.hypernews.app:app --seed services.hypernews.seed:run --path / \\
        --connections 24 --label hn-index

A service needs its database (`DATABASE_URL`, default
postgres://localhost/hyperdjango_bench, which `--seed` re-seeds) and, with DEBUG
off, `HYPER_SECRET_KEY` plus whatever secrets the service names
(`hyper service info <name>`).
"""

import argparse
import http.client
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import AppRunner, hyper_setup  # noqa: E402

from benchmarks.http.fixtures import ServerFixture  # noqa: E402
from hyperdjango import tachyon  # noqa: E402

_LOGS = Path(__file__).resolve().parent.parent / "logs" / "profiles"

_RPS = re.compile(r"Requests/sec:\s+([0-9.]+)")
_REQUESTS = re.compile(r"(\d+) requests in")
_CPU_TIME = re.compile(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)")


def _cpu_seconds(pid: int) -> float:
    """User+system CPU the process has used, from ps (`[[dd-]hh:]mm:ss.ss`)."""
    out = subprocess.run(
        ["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    match = _CPU_TIME.fullmatch(out)
    if match is None:
        raise ValueError(f"ps time for pid {pid}: {out!r}")
    days, hours, minutes, seconds = match.groups()
    return (
        int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes) * 60
        + float(seconds)
    )


@dataclass(frozen=True, slots=True)
class WrkMeasure:
    label: str
    model: str
    app: str
    workers: int
    connections: int
    path: str
    seconds: float
    runs: list[float]
    median: float
    spread_pct: float
    cpu_us_per_request: list[float]
    cpu_us_median: float


@contextmanager
def _serve(args: argparse.Namespace) -> Iterator[int]:
    """Run the server for this shape; yield its pid."""
    if not args.app:
        fixture = ServerFixture(
            f"hyperdjango-{args.model}", "127.0.0.1", args.port, args.workers
        )
        with fixture:
            assert fixture.proc is not None
            yield fixture.proc.pid
        return
    # env-boundary: a profiling run's own process defaults, read by hyper setup
    # and passed to the server subprocess; nothing here reads a setting.
    os.environ.setdefault("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
    os.environ.setdefault("HYPER_LOAD_TEST", "1")
    if args.seed:
        hyper_setup(
            args.app, drop=False, extra_args=["--drop", "--yes", "--seed", args.seed]
        )
    runner = AppRunner(
        module_app=args.app,
        port=args.port,
        env={
            "HYPER_HTTP_SERVER_MODEL": args.model,
            "HYPER_THREAD_POOL_SIZE": str(args.workers),
            # What production serves: AppRunner's e2e default is DEBUG on,
            # which re-stats every template per render, among other things.
            "HYPER_DEBUG": "0",
        },
    )
    runner.start()
    try:
        yield runner.pid
    finally:
        runner.stop()


def _wrk(args: argparse.Namespace, seconds: float) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            "wrk",
            "--latency",
            f"-t{args.wrk_threads}",
            f"-c{args.connections}",
            f"-d{seconds:g}s",
            f"http://127.0.0.1:{args.port}{args.path}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _print_wrk(wrk_out: str) -> None:
    for line in wrk_out.splitlines():
        if "Requests/sec" in line or "Socket errors" in line or "Non-2xx" in line:
            print(line.strip())


@dataclass(frozen=True, slots=True)
class ColdCurve:
    """Latencies (µs) of the requests a freshly booted server answered, in
    order, and where they sit against its steady state (the last fifth)."""

    connections: int
    requests: int
    first_us: float
    first10_median_us: float
    first100_median_us: float
    steady_median_us: float
    first_excess: float
    first10_excess: float
    first100_excess: float


# --cold-profile: Tachyon's window, and the time it is given to attach before
# the first request is sent (the cold requests must fall inside the window).
COLD_PROFILE_S = 6.0
COLD_ATTACH_S = 1.5


def _timed_gets(port: int, path: str, count: int) -> list[float]:
    """``count`` keep-alive GETs of ``path`` on one connection, each one's
    latency in µs, in order."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    out: list[float] = []
    try:
        for _ in range(count):
            began = time.perf_counter_ns()
            conn.request("GET", path)
            response = conn.getresponse()
            response.read()
            out.append((time.perf_counter_ns() - began) / 1000)
            if response.status >= 500:
                raise RuntimeError(f"GET {path} answered {response.status}")
    finally:
        conn.close()
    return out


def _curve(connections: int, per_conn: list[list[float]]) -> ColdCurve:
    """The cold curve over every connection's sequence, request i of each
    connection taken together as the i-th request."""
    rounds = min(len(seq) for seq in per_conn)
    by_round = [statistics.median(seq[i] for seq in per_conn) for i in range(rounds)]
    steady = statistics.median(by_round[-max(1, rounds // 5) :])
    first10 = statistics.median(by_round[:10])
    first100 = statistics.median(by_round[:100])
    return ColdCurve(
        connections=connections,
        requests=rounds,
        first_us=round(by_round[0], 1),
        first10_median_us=round(first10, 1),
        first100_median_us=round(first100, 1),
        steady_median_us=round(steady, 1),
        first_excess=round(by_round[0] / steady, 2),
        first10_excess=round(first10 / steady, 2),
        first100_excess=round(first100 / steady, 2),
    )


def _cold_round(args: argparse.Namespace, profile: bool) -> list[ColdCurve]:
    """One round: a fresh boot timed on one connection, then another fresh
    boot timed on ``--connections``."""
    curves: list[ColdCurve] = []
    with _serve(args) as pid:
        if profile:
            # Tachyon on the fresh server while its first requests run: the
            # steady ones are cheap, so the samples are the cold path's.
            binary = _LOGS / f"{args.label}.cold.bin"
            _LOGS.mkdir(parents=True, exist_ok=True)
            with ThreadPoolExecutor(1) as profiler:
                running = profiler.submit(
                    tachyon.sample,
                    tachyon.SampleRequest(
                        pid=pid,
                        seconds=COLD_PROFILE_S,
                        output=binary,
                        output_format="binary",
                        rate="20khz",
                        mode=args.mode,
                    ),
                )
                time.sleep(COLD_ATTACH_S)
                first = _timed_gets(args.port, args.path, args.cold_requests)
                running.result()
            tachyon.replay(binary, _LOGS / f"{args.label}.cold.pstats", "pstats")
            tachyon.replay(binary, _LOGS / f"{args.label}.cold.html", "flamegraph")
            print(f"→ {_LOGS / (args.label + '.cold.pstats')}")
        else:
            first = _timed_gets(args.port, args.path, args.cold_requests)
        curves.append(_curve(1, [first]))
    with _serve(args) as _pid, ThreadPoolExecutor(args.connections) as pool:
        per_conn = list(
            pool.map(
                lambda _i: _timed_gets(args.port, args.path, args.cold_requests),
                range(args.connections),
            )
        )
        curves.append(_curve(args.connections, per_conn))
    return curves


def _median_curve(rounds: list[ColdCurve]) -> ColdCurve:
    """Each field the median over the rounds — one boot's cold path varies."""

    def med(values: list[float]) -> float:
        return round(statistics.median(values), 2)

    return ColdCurve(
        connections=rounds[0].connections,
        requests=rounds[0].requests,
        first_us=med([r.first_us for r in rounds]),
        first10_median_us=med([r.first10_median_us for r in rounds]),
        first100_median_us=med([r.first100_median_us for r in rounds]),
        steady_median_us=med([r.steady_median_us for r in rounds]),
        first_excess=med([r.first_excess for r in rounds]),
        first10_excess=med([r.first10_excess for r in rounds]),
        first100_excess=med([r.first100_excess for r in rounds]),
    )


def _coldstart(args: argparse.Namespace) -> int:
    """Boot the server fresh and time its first requests in order — on one
    connection and (a second fresh boot) on ``--connections`` — ``--repeat``
    times; each figure is the median over the rounds."""
    rounds = [
        _cold_round(args, args.cold_profile and i == 0) for i in range(args.repeat)
    ]
    curves = [_median_curve([r[k] for r in rounds]) for k in range(2)]
    _LOGS.mkdir(parents=True, exist_ok=True)
    out = _LOGS / f"{args.label}.coldstart.json"
    out.write_text(
        json.dumps(
            {
                "median": [asdict(c) for c in curves],
                "rounds": [[asdict(c) for c in r] for r in rounds],
            },
            indent=2,
        )
        + "\n"
    )
    for c in curves:
        print(
            f"c={c.connections:<4d} first {c.first_us:>9.1f} µs ({c.first_excess}x)  "
            f"first10 {c.first10_median_us:>8.1f} ({c.first10_excess}x)  "
            f"first100 {c.first100_median_us:>8.1f} ({c.first100_excess}x)  "
            f"steady {c.steady_median_us:>8.1f} µs  (median of {len(rounds)} boots)"
        )
    print(f"→ {out}")
    return 0


_GC_BUCKET = re.compile(
    r'^hyperdjango_gc_pause_seconds_bucket\{(?:generation="(\d+)",)?le="([^"]+)"\} (\d+)'
)
_GC_SUM = re.compile(
    r'^hyperdjango_gc_pause_seconds_sum(?:\{generation="(\d+)"\})? ([0-9.e+-]+)'
)
_WRK_P99 = re.compile(r"\n\s+99%\s+([\d.]+)(us|ms|s)\b")
_UNIT_MS = {"us": 0.001, "ms": 1.0, "s": 1000.0}


def _gc_pause_report(exposition: str) -> list[str]:
    """Per generation: collections, total pause, the p50/p99 bucket bound and
    the largest bucket any pause fell in — read from the server's histogram."""
    buckets: dict[str, list[tuple[float, int]]] = {}
    totals: dict[str, float] = {}
    for line in exposition.splitlines():
        if m := _GC_BUCKET.match(line):
            bound = float("inf") if m[2] == "+Inf" else float(m[2])
            buckets.setdefault(m[1] or "all", []).append((bound, int(m[3])))
        elif m := _GC_SUM.match(line):
            totals[m[1] or "all"] = float(m[2])
    report: list[str] = []
    for gen, series in sorted(buckets.items()):
        series.sort()
        count = series[-1][1]
        if not count:
            continue

        def bound_at(q: float, series: list[tuple[float, int]] = series) -> str:
            need = q * count
            for bound, cumulative in series:
                if cumulative >= need:
                    return f"{bound * 1000:g} ms"
            return "inf"

        largest = next(b for b, c in series if c == count)
        report.append(
            f"gen {gen}: {count} collections, {totals.get(gen, 0.0) * 1000:.1f} ms "
            f"total, p50 <= {bound_at(0.5)}, p99 <= {bound_at(0.99)}, "
            f"largest <= {largest * 1000:g} ms"
        )
    return report or ["no collection recorded"]


def _scrape(args: argparse.Namespace, transcripts: list[str]) -> None:
    """The server's metrics after the runs: the GC pause histogram beside the
    request p99 wrk saw, and the exposition saved."""
    conn = http.client.HTTPConnection("127.0.0.1", args.port, timeout=30)
    try:
        conn.request("GET", args.scrape)
        body = conn.getresponse().read().decode("utf-8", "replace")
    finally:
        conn.close()
    (_LOGS / f"{args.label}.metrics.txt").write_text(body)
    p99s = [
        float(m[1]) * _UNIT_MS[m[2]] for t in transcripts if (m := _WRK_P99.search(t))
    ]
    print(f"request p99 (wrk, per run): {', '.join(f'{p:.2f} ms' for p in p99s)}")
    for line in _gc_pause_report(body):
        print(f"GC {line}")


def _measure(args: argparse.Namespace) -> int:
    runs: list[float] = []
    cpu: list[float] = []
    transcripts: list[str] = []
    with _serve(args) as pid:
        _wrk(args, 2).communicate(timeout=60)  # warm the server and the routes
        for _ in range(args.repeat):
            before = _cpu_seconds(pid)
            out, _ = _wrk(args, args.seconds).communicate(timeout=args.seconds + 60)
            used = _cpu_seconds(pid) - before
            rps = _RPS.search(out)
            served = _REQUESTS.search(out)
            if rps is None or served is None:
                print(out)
                return 1
            transcripts.append(out)
            runs.append(float(rps[1]))
            cpu.append(round(used / int(served[1]) * 1e6, 3))
            _print_wrk(out)
            print(f"server CPU {cpu[-1]} µs/request")
        if args.scrape:
            _scrape(args, transcripts)
    median = statistics.median(runs)
    record = WrkMeasure(
        label=args.label,
        model=args.model,
        app=args.app,
        workers=args.workers,
        connections=args.connections,
        path=args.path,
        seconds=args.seconds,
        runs=runs,
        median=median,
        spread_pct=round((max(runs) - min(runs)) / median * 100, 2),
        cpu_us_per_request=cpu,
        cpu_us_median=statistics.median(cpu),
    )
    target = _LOGS / f"{args.label}.wrk.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(asdict(record), indent=2))
    # wrk's own report per run (latency distribution, socket errors), beside it.
    (_LOGS / f"{args.label}.wrk.txt").write_text("\n".join(transcripts))
    print(
        f"median {median:,.0f} req/s, spread {record.spread_pct}%, "
        f"server CPU {record.cpu_us_median} µs/request → {target}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", choices=("threaded", "reactor"), required=True)
    parser.add_argument("--app", default="", help="module:attr of a service")
    parser.add_argument("--seed", default="", help="module:function to seed it")
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--connections", type=int, default=256)
    parser.add_argument("--wrk-threads", type=int, default=4)
    parser.add_argument("--path", default="/plaintext")
    parser.add_argument("--port", type=int, default=18810)
    parser.add_argument("--seconds", type=float, default=8.0)
    parser.add_argument("--mode", default="cpu", choices=sorted(tachyon.MODES))
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--opcodes", action="store_true")
    parser.add_argument("--label", required=True)
    parser.add_argument("--baseline", default="")
    parser.add_argument(
        "--sampler",
        choices=("tachyon", "macos", "none", "coldstart"),
        default="tachyon",
    )
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument(
        "--cold-requests",
        type=int,
        default=1000,
        help="coldstart: requests per connection after a fresh boot",
    )
    parser.add_argument(
        "--scrape",
        default="",
        help="none: after the runs, GET this metrics path and report the GC pauses",
    )
    parser.add_argument(
        "--cold-profile",
        action="store_true",
        help="coldstart: Tachyon on the fresh server during its first requests",
    )
    args = parser.parse_args()
    if args.sampler == "none":
        return _measure(args)
    if args.sampler == "coldstart":
        return _coldstart(args)

    binary = _LOGS / f"{args.label}.bin"
    native_tree = _LOGS / f"{args.label}.sample.txt"
    with _serve(args) as pid:
        load = _wrk(args, args.seconds + 3)
        time.sleep(1.5)
        if args.sampler == "macos":
            subprocess.run(
                [
                    "sample",
                    str(pid),
                    f"{args.seconds:g}",
                    "-mayDie",
                    "-file",
                    str(native_tree),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        else:
            tachyon.sample(
                tachyon.SampleRequest(
                    pid=pid,
                    seconds=args.seconds,
                    output=binary,
                    output_format="binary",
                    mode=args.mode,
                    native=args.native,
                    opcodes=args.opcodes,
                )
            )
        wrk_out, _ = load.communicate(timeout=args.seconds + 60)

    _print_wrk(wrk_out)
    if args.sampler == "macos":
        print(f"→ {native_tree}")
        return 0
    graph = _LOGS / f"{args.label}.html"
    baseline = _LOGS / f"{args.baseline}.bin" if args.baseline else None
    tachyon.replay(binary, graph, "flamegraph", diff_baseline=baseline)
    tachyon.replay(binary, _LOGS / f"{args.label}.pstats", "pstats")
    print(f"→ {binary}\n→ {graph}\n→ {_LOGS / (args.label + '.pstats')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
