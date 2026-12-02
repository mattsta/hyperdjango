"""
Thread-scaling benchmark for the shared in-process cache candidates.

The question this answers: HyperDjango serves from one process with
THREAD_POOL_SIZE (default 24) Zig worker threads under free-threaded CPython
3.14t. `LocMemCache` — the thing every worker thread already shares — guards
its whole map with ONE `threading.Lock`, taken on every `get`. With no GIL to
hide it, does that lock become the serialization point, and what recovers it?

Three access patterns are measured separately because they want different
structures (see `_shared_cache_candidates.py`):

  KV        read-dominated session/cookie/config payloads
  COUNTER   aggregate totals, summed at flush time, no per-op answer needed
  GATE      per-user decisions ("is THIS user allowed right now") that must be
            correct on whichever thread the request lands on — the shape a web
            worker pool actually has, and the one that rules out any structure
            sharded by thread rather than by key

A third line isolates `make_cache_key`, the per-op key-namespacing cost
`LocMemCache` pays BEFORE it reaches its lock — without it the benchmark
cannot tell a lock problem from a key-building problem.

Stability rule (matches `_wrk_bench.py`): every measurement runs >= 5 s, N=3
runs, median reported, per-run jitter printed so variance is never hidden.

Run:
    uv run python scripts/bench_shared_cache.py
    uv run python scripts/bench_shared_cache.py --threads 1,4,10 --duration 3

Outputs `logs/bench_shared_cache.json` and `logs/bench_shared_cache.txt`.
Never pipe this — it writes its own artifacts and prints their paths.
"""

import argparse
import json
import os
import statistics
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import monotonic

sys.path.insert(0, str(Path(__file__).parent))

from _shared_cache_candidates import (  # noqa: E402
    LastSeenGate,
    LockedCounterTable,
    LockFreeTTLCache,
    NativeCounterTable,
    ShardedCounterTable,
    ShardedLRUCache,
    ThreadStripedCounterTable,
)

from hyperdjango.cache import (  # noqa: E402
    LocMemCache,
    _cache_namespace,
    make_cache_key,
)
from hyperdjango.conf import DEFAULTS, get_setting  # noqa: E402
from hyperdjango.ratelimit import InMemoryRateLimitBackend  # noqa: E402
from hyperdjango.telemetry import metrics as _tel_metrics  # noqa: E402

LOGS = Path(__file__).resolve().parent.parent / "logs"

# Ops between deadline checks. Large enough that `monotonic()` is noise,
# small enough that a run overshoots its duration by well under a percent.
BATCH = 256

# A realistic cached session/cookie payload: small, nested, immutable in use.
SESSION_VALUE: dict[str, object] = {
    "user_id": 4242,
    "username": "alice",
    "groups": ["staff", "editor"],
    "expires": 1893456000,
}


@dataclass(slots=True, frozen=True)
class WorkloadSpec:
    """One measured shape: which candidate, which mix, how many keys."""

    name: str
    kind: str  # "kv" | "counter" | "keyfn"
    factory: Callable[[], object]
    read_ratio: float = 0.95
    key_space: int = 2_000
    note: str = ""


@dataclass(slots=True)
class RunSample:
    ops: int
    seconds: float

    @property
    def ops_per_sec(self) -> float:
        return self.ops / self.seconds


@dataclass(slots=True)
class Measurement:
    """Median-of-N result for one (candidate, thread_count) pair."""

    candidate: str
    threads: int
    ops_per_sec: float
    jitter_pct: float
    per_run: list[float] = field(default_factory=list)


@dataclass(slots=True)
class BenchReport:
    cpu_count: int
    gil_enabled: bool
    python: str
    duration_s: float
    runs: int
    thread_counts: list[int]
    measurements: list[Measurement] = field(default_factory=list)


# ── Workers ──────────────────────────────────────────────────────────────────
#
# Each worker cycles a PRE-BUILT plan of (key, is_write) pairs so the measured
# loop contains only the cache call plus a list index — no f-strings, no RNG,
# no allocation that would dilute the signal being measured.
#
# The deadline is read from a shared cell AFTER the barrier releases, so every
# thread uses the same wall-clock stop point and no thread can latch a stale
# value published before it was spawned.


def _build_plan(
    thread_id: int, key_space: int, read_ratio: float, length: int = 4096
) -> list[tuple[str, bool]]:
    # Keys deliberately OVERLAP across threads: a per-thread key space would
    # hide exactly the contention this benchmark exists to find.
    write_cut = int(read_ratio * 100)
    plan: list[tuple[str, bool]] = []
    for i in range(length):
        key = f"session:{(i * 2654435761 + thread_id * 7) % key_space}"
        plan.append((key, ((i * 97) % 100) >= write_cut))
    return plan


def _kv_worker(cache, plan, deadline_cell, barrier, out) -> None:
    plan_len = len(plan)
    idx = 0
    ops = 0
    barrier.wait()
    deadline = deadline_cell[0]
    while True:
        for _ in range(BATCH):
            key, is_write = plan[idx]
            idx += 1
            if idx == plan_len:
                idx = 0
            if is_write:
                cache.set(key, SESSION_VALUE, 300)
            else:
                cache.get(key)
        ops += BATCH
        if monotonic() >= deadline:
            break
    out.append(ops)


def _counter_worker(table, plan, deadline_cell, barrier, out) -> None:
    plan_len = len(plan)
    idx = 0
    ops = 0
    barrier.wait()
    deadline = deadline_cell[0]
    while True:
        for _ in range(BATCH):
            key, _unused = plan[idx]
            idx += 1
            if idx == plan_len:
                idx = 0
            table.incr(key, 1)
        ops += BATCH
        if monotonic() >= deadline:
            break
    out.append(ops)


def _gate_worker(gate, plan, deadline_cell, barrier, out) -> None:
    """The real web-worker shape: any thread, any user, decision returned.

    `gate(key)` must answer for the key GLOBALLY — the thread that serves a
    user's second request is not the one that served the first, so a structure
    that shards by thread cannot be substituted here.
    """
    plan_len = len(plan)
    idx = 0
    ops = 0
    barrier.wait()
    deadline = deadline_cell[0]
    while True:
        for _ in range(BATCH):
            key, _w = plan[idx]
            idx += 1
            if idx == plan_len:
                idx = 0
            gate(key)
        ops += BATCH
        if monotonic() >= deadline:
            break
    out.append(ops)


def _keyfn_worker(fn, plan, deadline_cell, barrier, out) -> None:
    """Probes one link in the key-building chain. `fn` is supplied by the
    spec factory, so the same worker measures the whole chain and each of
    its parts under identical loop overhead."""
    plan_len = len(plan)
    idx = 0
    ops = 0
    barrier.wait()
    deadline = deadline_cell[0]
    while True:
        for _ in range(BATCH):
            key, _w = plan[idx]
            idx += 1
            if idx == plan_len:
                idx = 0
            fn(key)
        ops += BATCH
        if monotonic() >= deadline:
            break
    out.append(ops)


# ── Key-chain probes ─────────────────────────────────────────────────────────
#
# `make_cache_key(key)` is `_cache_namespace() + key`, and `_cache_namespace()`
# is two `get_setting` calls plus a memo compare. These probes split that chain
# so a scaling cliff can be attributed to a specific link instead of to "the
# key function". Each has the same call shape (one call, one str argument) so
# the differences between them are the differences between the links.

# A compile-time string literal: interned, and therefore immortal under 3.14t —
# INCREF on it is a no-op, so N threads reading this global never touch a shared
# refcount field.
_STATIC_PREFIX = "hyper:v1:"

# The SAME string value, but built at runtime so it is a plain heap object with
# a live refcount. Comparing this against `_STATIC_PREFIX` isolates the cost of
# per-op reference counting on a shared object from every other difference —
# same type, same length, same operation, same call shape.
_DYNAMIC_PREFIX = "".join(["hyper", ":v", "1", ":"])


def _probe_two_settings(_key: str) -> object:
    return (get_setting("CACHE_KEY_PREFIX"), get_setting("CACHE_VERSION"))


def _probe_namespace(_key: str) -> str:
    return _cache_namespace()


def _probe_concat_only(key: str) -> str:
    return _STATIC_PREFIX + key


def _probe_concat_heap_global(key: str) -> str:
    """Same concat, but the prefix is a heap string rather than an interned
    literal. This is the shape a memo-first `_cache_namespace` rewrite would
    have, so it decides whether that rewrite actually removes the cliff."""
    return _DYNAMIC_PREFIX + key


def _probe_defaults_direct(_key: str) -> object:
    """Two DEFAULTS reads with no `get_setting` call around them.

    Separates "calling get_setting is expensive" from "touching a shared
    module-level container from N threads is expensive". If this scales and
    `get_setting x2` does not, the fix is to stop calling get_setting on the
    hot path. If BOTH collapse, no amount of restructuring inside the key
    function helps and the namespace must be resolved once, not per op.
    """
    return (DEFAULTS.get("CACHE_KEY_PREFIX"), DEFAULTS.get("CACHE_VERSION"))


_probe_memo: tuple[tuple[object, object], str] | None = (("", 1), "v1:")


def _probe_memo_validated(key: str) -> str:
    """The candidate rewrite: validate the memo against DEFAULTS directly and
    lean on `register_settings_changed_hook` for the Django/env layers."""
    current = (DEFAULTS.get("CACHE_KEY_PREFIX"), DEFAULTS.get("CACHE_VERSION"))
    memo = _probe_memo
    if memo is not None and memo[0] == current:
        return memo[1] + key
    return _STATIC_PREFIX + key


_WORKERS: dict[str, Callable[..., None]] = {
    "kv": _kv_worker,
    "counter": _counter_worker,
    "keyfn": _keyfn_worker,
    "gate": _gate_worker,
}


# ── Gate probes ──────────────────────────────────────────────────────────────
#
# The limit is set far above what the benchmark can reach, so every call takes
# the ADMIT path. A limiter spends production life admitting, not rejecting,
# and the admit path is the expensive one (it writes state); measuring a
# saturated-and-rejecting limiter would flatter it.

_RATE_LIMIT_MAX = 1_000_000_000
_RATE_LIMIT_WINDOW = 60


def _make_backend_gate(shards: int) -> Callable[[str], bool]:
    # `shards=` is a real constructor argument, so the backend builds a
    # consistent (array, mask, per-shard cap) triple. An earlier version of
    # this harness reassigned the shard array after construction and left the
    # mask stale, which indexed out of range — exactly the bug the constructor
    # argument exists to prevent.
    backend = InMemoryRateLimitBackend(shards=shards)

    def gate(key: str) -> bool:
        allowed, _remaining, _reset = backend.check_and_increment(
            key, _RATE_LIMIT_MAX, _RATE_LIMIT_WINDOW
        )
        return allowed

    return gate


def _make_backend_gate_auto() -> Callable[[str], bool]:
    """The shipped configuration — no shard override, so this measures what a
    real deployment actually gets from the auto-tune."""
    backend = InMemoryRateLimitBackend()

    def gate(key: str) -> bool:
        allowed, _remaining, _reset = backend.check_and_increment(
            key, _RATE_LIMIT_MAX, _RATE_LIMIT_WINDOW
        )
        return allowed

    return gate


def _make_last_seen_gate(shards: int) -> Callable[[str], bool]:
    # interval=0 so every call takes the write path, matching the admit-path
    # rationale above.
    return LastSeenGate(interval=0.0, shard_count=shards).allow


# ── Driver ───────────────────────────────────────────────────────────────────


def _one_run(spec: WorkloadSpec, threads: int, duration: float) -> RunSample:
    target = spec.factory()
    worker = _WORKERS[spec.kind]
    plans = [_build_plan(t, spec.key_space, spec.read_ratio) for t in range(threads)]

    # Prime the whole key space so reads HIT — otherwise this measures the
    # miss path, which never touches the value or the LRU reorder.
    if spec.kind == "kv":
        for i in range(spec.key_space):
            target.set(f"session:{i}", SESSION_VALUE, 300)

    counts: list[int] = []
    barrier = threading.Barrier(threads + 1)
    deadline_cell: list[float] = [0.0]
    workers = [
        threading.Thread(
            target=worker,
            args=(target, plans[t], deadline_cell, barrier, counts),
            name=f"bench-{t}",
        )
        for t in range(threads)
    ]
    for w in workers:
        w.start()
    deadline_cell[0] = monotonic() + duration
    barrier.wait()
    started = monotonic()
    for w in workers:
        w.join()
    elapsed = monotonic() - started
    return RunSample(ops=sum(counts), seconds=elapsed)


def measure(
    spec: WorkloadSpec, threads: int, duration: float, runs: int
) -> Measurement:
    _one_run(spec, threads, min(duration, 1.0))  # warmup, discarded
    samples = [_one_run(spec, threads, duration) for _ in range(runs)]
    rates = sorted(s.ops_per_sec for s in samples)
    median = statistics.median(rates)
    jitter = (rates[-1] - rates[0]) / median * 100.0 if median else 0.0
    return Measurement(
        candidate=spec.name,
        threads=threads,
        ops_per_sec=median,
        jitter_pct=jitter,
        per_run=[round(r, 1) for r in rates],
    )


def build_specs() -> list[WorkloadSpec]:
    return [
        WorkloadSpec(
            name="kv/LocMemCache (incumbent)",
            kind="kv",
            factory=lambda: LocMemCache(max_size=10_000),
            note="one global threading.Lock + OrderedDict + SortedList expiry index",
        ),
        WorkloadSpec(
            name="kv/ShardedLRUCache x16",
            kind="kv",
            factory=lambda: ShardedLRUCache(max_size=10_000, shard_count=16),
            note="same LRU+TTL semantics, 16 striped locks, lazy expiry",
        ),
        WorkloadSpec(
            name="kv/LockFreeTTLCache",
            kind="kv",
            factory=lambda: LockFreeTTLCache(max_size=10_000),
            note="no lock on get/set; expiry-ordered eviction, not LRU",
        ),
        WorkloadSpec(
            name="keyfn/make_cache_key (full chain)",
            kind="keyfn",
            factory=lambda: make_cache_key,
            note="per-op key namespacing cost LocMemCache pays before the lock",
        ),
        WorkloadSpec(
            name="keyfn/_cache_namespace (memo only)",
            kind="keyfn",
            factory=lambda: _probe_namespace,
            note="the memoised namespace lookup, without the concat",
        ),
        WorkloadSpec(
            name="keyfn/get_setting x2",
            kind="keyfn",
            factory=lambda: _probe_two_settings,
            note="just the two settings reads inside _cache_namespace",
        ),
        WorkloadSpec(
            name="keyfn/DEFAULTS.get x2 (direct)",
            kind="keyfn",
            factory=lambda: _probe_defaults_direct,
            note="same two values read straight from DEFAULTS, no get_setting call",
        ),
        WorkloadSpec(
            name="keyfn/memo validated vs DEFAULTS",
            kind="keyfn",
            factory=lambda: _probe_memo_validated,
            note="candidate rewrite: memo + direct DEFAULTS compare + concat",
        ),
        WorkloadSpec(
            name="keyfn/concat, interned global (control)",
            kind="keyfn",
            factory=lambda: _probe_concat_only,
            note="immortal literal + key: the floor for any key-building scheme",
        ),
        WorkloadSpec(
            name="keyfn/concat, heap-str global",
            kind="keyfn",
            factory=lambda: _probe_concat_heap_global,
            note="same concat, refcounted prefix: isolates per-op refcount cost",
        ),
        # 5000 distinct users: the realistic shape for per-user limiting, where
        # the key space itself spreads contention. A 64-key space would measure the
        # same-user collision case, which is the rare one.
        WorkloadSpec(
            name="gate/InMemoryRateLimitBackend x16 (old default)",
            kind="gate",
            factory=lambda: _make_backend_gate(16),
            key_space=5_000,
            note="the hardcoded shard count this policy replaced",
        ),
        WorkloadSpec(
            name="gate/InMemoryRateLimitBackend AUTO (shipped)",
            kind="gate",
            factory=lambda: _make_backend_gate_auto(),
            key_space=5_000,
            note="whatever conf.resolve_shard_count picks for this machine",
        ),
        # Shard sweep. Run this at two different --threads values: if the knee
        # moves with thread count, shards should be derived from
        # THREAD_POOL_SIZE; if it moves with core count, from os.cpu_count().
        # Guessing the coefficient without this sweep is how you ship a
        # constant that happens to fit one machine.
        *[
            WorkloadSpec(
                name=f"gate/InMemoryRateLimitBackend x{n}",
                kind="gate",
                factory=(lambda n=n: _make_backend_gate(n)),
                key_space=5_000,
                note=f"{n} shards",
            )
            for n in (32, 64, 128, 256, 512)
        ],
        WorkloadSpec(
            name="gate/LastSeenGate x16 (floor)",
            kind="gate",
            factory=lambda: _make_last_seen_gate(16),
            key_space=5_000,
            note="one float per key, one compare: the floor for a per-user gate",
        ),
        WorkloadSpec(
            name="counter/LockedCounterTable",
            kind="counter",
            factory=LockedCounterTable,
            key_space=64,
            note="one global lock; returns running total",
        ),
        WorkloadSpec(
            name="counter/ShardedCounterTable x16",
            kind="counter",
            factory=lambda: ShardedCounterTable(shard_count=16),
            key_space=64,
            note="striped by key hash; returns running total",
        ),
        WorkloadSpec(
            name="counter/ThreadStripedCounterTable",
            kind="counter",
            factory=ThreadStripedCounterTable,
            key_space=64,
            note="striped by thread; NO running total available on incr",
        ),
        WorkloadSpec(
            name="counter/NativeCounterTable (Zig CounterVec)",
            kind="counter",
            factory=NativeCounterTable,
            key_space=64,
            note="existing Zig atomic registry; one Prometheus series per key",
        ),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threads", default="1,4,10,24")
    parser.add_argument("--duration", type=float, default=5.0)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--filter", default="", help="substring match on candidate")
    args = parser.parse_args()

    # A full matrix takes ~13 minutes. Without this, a redirected run buffers
    # every line until exit and looks indistinguishable from a hang.
    sys.stdout.reconfigure(line_buffering=True)

    thread_counts = [int(t) for t in args.threads.split(",")]
    # NativeCounterTable is a no-op unless telemetry is enabled — measuring it
    # disabled would report the `_enabled` early-return, not the Zig path.
    _tel_metrics.enable()

    report = BenchReport(
        cpu_count=os.cpu_count() or 0,
        gil_enabled=sys._is_gil_enabled(),
        python=sys.version.split()[0],
        duration_s=args.duration,
        runs=args.runs,
        thread_counts=thread_counts,
    )

    print(
        f"→ cpus={report.cpu_count}  python={report.python}  "
        f"gil_enabled={report.gil_enabled}"
    )
    print(f"→ {args.runs} runs x {args.duration}s per point, median reported\n")

    for spec in build_specs():
        if args.filter and args.filter not in spec.name:
            continue
        print(spec.name)
        print(f"   {spec.note}")
        baseline = 0.0
        for threads in thread_counts:
            m = measure(spec, threads, args.duration, args.runs)
            report.measurements.append(m)
            if threads == thread_counts[0]:
                baseline = m.ops_per_sec
            scale = m.ops_per_sec / baseline if baseline else 0.0
            warn = "  jitter!" if m.jitter_pct > 5.0 else ""
            print(
                f"   {threads:>3}t  {m.ops_per_sec / 1e6:>7.3f} M ops/s   "
                f"scale {scale:>5.2f}x   jitter {m.jitter_pct:>4.1f}%{warn}"
            )
        print()

    _tel_metrics.disable()

    LOGS.mkdir(exist_ok=True)
    json_path = LOGS / "bench_shared_cache.json"
    txt_path = LOGS / "bench_shared_cache.txt"
    json_path.write_text(json.dumps(asdict(report), indent=2))

    lines = [
        "Shared in-process cache - thread scaling",
        f"cpus={report.cpu_count} python={report.python} "
        f"gil_enabled={report.gil_enabled}",
        f"{report.runs} runs x {report.duration_s}s, median",
        "",
        f"{'candidate':<46}{'threads':>8}{'M ops/s':>12}{'jitter%':>10}",
    ]
    for m in report.measurements:
        lines.append(
            f"{m.candidate:<46}{m.threads:>8}{m.ops_per_sec / 1e6:>12.3f}"
            f"{m.jitter_pct:>10.1f}"
        )
    txt_path.write_text("\n".join(lines) + "\n")

    print(f"→ {json_path}")
    print(f"→ {txt_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
