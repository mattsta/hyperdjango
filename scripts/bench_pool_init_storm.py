#!/usr/bin/env python3
"""Measure pool creation cost solo and under an N-process connect storm.

Pool creation asks PostgreSQL to fork one backend per connection it opens
before returning. When many processes create a pool at the same instant —
which is exactly what the parallel test suite does — the postmaster accepts
every TCP connection immediately and then forks serially, so the connections
at the back of the accept queue wait behind every fork ahead of them. Past a
point they wait longer than the driver's connect timeout and the pool fails to
come up at all.

This benchmark measures that directly:

  solo   — one process creates a pool; the floor cost.
  storm  — N processes are released simultaneously (a shared barrier file) and
           each creates a pool; reports per-process wall time and how many
           failed outright.

Run::

    uv run python scripts/bench_pool_init_storm.py               # solo + storm(20)
    uv run python scripts/bench_pool_init_storm.py --procs 32
    uv run python scripts/bench_pool_init_storm.py --size 32 --procs 20

Writes a JSON report to ``logs/pool_init_storm.json`` and prints a table.
Not part of the test suite (``bench_*`` files are not auto-discovered).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_pool_stats,
    _db_query,
)


def conn_str() -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER") or os.environ.get("USER", "postgres")
    password = os.environ.get("PGPASSWORD", "")
    dbname = os.environ.get("PGDATABASE", "hyperdjango_test")
    return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"


@dataclass(slots=True)
class ChildResult:
    """One child process's view of creating a pool."""

    index: int
    ok: bool
    elapsed_ms: float
    backends_after: int
    error: str = ""


@dataclass(slots=True)
class Phase:
    """Aggregate for one measured phase (solo or storm)."""

    name: str
    procs: int
    pool_size: int
    eager: int
    results: list[ChildResult] = field(default_factory=list)

    @property
    def failures(self) -> int:
        return sum(1 for r in self.results if not r.ok)

    @property
    def times(self) -> list[float]:
        return sorted(r.elapsed_ms for r in self.results if r.ok)

    def summary(self) -> str:
        ts = self.times
        if not ts:
            return f"{self.name:<14} procs={self.procs:<3} ALL {self.failures} FAILED"
        median = ts[len(ts) // 2]
        p90 = ts[min(len(ts) - 1, int(len(ts) * 0.9))]
        backends = sum(r.backends_after for r in self.results if r.ok)
        eager = "auto" if self.eager == 0 else str(self.eager)
        return (
            f"{self.name:<14} procs={self.procs:<3} size={self.pool_size:<3} "
            f"eager={eager:<4} min={ts[0]:8.1f}ms median={median:8.1f}ms "
            f"p90={p90:8.1f}ms max={ts[-1]:8.1f}ms "
            f"backends={backends:<5} failed={self.failures}"
        )


def run_child(index: int, size: int, eager: int, timeout_ms: int, barrier: Path) -> int:
    """Child entry point: wait on the barrier, then create one pool."""
    cs = conn_str()
    # Spin on the barrier file so every child starts its connect at the same
    # instant — the storm is about simultaneity, not about total volume.
    while not barrier.exists():
        time.sleep(0.002)

    start = time.monotonic()
    try:
        handle = _db_configure(cs, size, timeout_ms, 0, None, None, eager)
    except Exception as exc:  # noqa: BLE001 - the failure text IS the measurement
        elapsed = (time.monotonic() - start) * 1000.0
        print(
            json.dumps(
                asdict(ChildResult(index, False, elapsed, 0, str(exc)[:400])),
            ),
            flush=True,
        )
        return 0
    elapsed = (time.monotonic() - start) * 1000.0
    # One query, the way a real process would use the pool — so the reported
    # backend count is "connections this process actually caused", not just
    # "connections it opened at init".
    _db_query(handle, "select 1", [])
    stats = _db_pool_stats(handle)
    backends = (
        int(stats.get("available", 0))
        + int(stats.get("in_use", 0))
        + int(stats.get("thread_owned", 0))
    )
    print(
        json.dumps(asdict(ChildResult(index, True, elapsed, backends))),
        flush=True,
    )
    _db_close_pool(handle)
    return 0


def run_phase(name: str, procs: int, size: int, eager: int, timeout_ms: int) -> Phase:
    scratch = REPO_ROOT / "logs"
    scratch.mkdir(exist_ok=True)
    barrier = scratch / f".pool_storm_barrier_{os.getpid()}_{name}"
    barrier.unlink(missing_ok=True)

    children: list[subprocess.Popen[str]] = []
    for i in range(procs):
        children.append(
            subprocess.Popen(
                [
                    sys.executable,
                    __file__,
                    "--child",
                    str(i),
                    "--size",
                    str(size),
                    "--eager",
                    str(eager),
                    "--connect-timeout",
                    str(timeout_ms),
                    "--barrier",
                    str(barrier),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                cwd=str(REPO_ROOT),
            )
        )
    # Give every child time to import the extension and reach the barrier.
    time.sleep(2.5)
    barrier.write_text("go")

    phase = Phase(name=name, procs=procs, pool_size=size, eager=eager)
    for child in children:
        out, _ = child.communicate(timeout=300)
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            phase.results.append(ChildResult(**json.loads(line)))
    barrier.unlink(missing_ok=True)
    return phase


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--child", type=int, default=None)
    ap.add_argument("--barrier", type=str, default="")
    ap.add_argument("--size", type=int, default=32)
    ap.add_argument("--procs", type=int, default=20)
    ap.add_argument(
        "--eager",
        type=int,
        default=0,
        help=(
            "connections opened before pool init returns "
            "(0 = the pool's own minimum; --eager <size> reproduces "
            "eager-whole-pool init for comparison)"
        ),
    )
    ap.add_argument(
        "--connect-timeout",
        type=int,
        default=10000,
        dest="connect_timeout",
        help=(
            "per-pool connect budget in ms. Lowering it is how a storm that "
            "merely gets SLOW on this machine is turned into one that FAILS, "
            "the way it does on a machine already running the suite"
        ),
    )
    args = ap.parse_args()

    if args.child is not None:
        return run_child(
            args.child, args.size, args.eager, args.connect_timeout, Path(args.barrier)
        )

    print(
        f"pool size = {args.size}, storm width = {args.procs} processes, "
        f"connect budget = {args.connect_timeout}ms\n"
    )
    # The solo floor is a handful of milliseconds, so a single sample is mostly
    # scheduler noise on a loaded machine — take five and report the spread.
    solo = Phase(name="solo", procs=1, pool_size=args.size, eager=args.eager)
    for _ in range(5):
        solo.results.extend(
            run_phase("solo", 1, args.size, args.eager, args.connect_timeout).results
        )
    phases = [
        solo,
        run_phase("storm", args.procs, args.size, args.eager, args.connect_timeout),
    ]
    print()
    for phase in phases:
        print(phase.summary())
    for phase in phases:
        for result in phase.results:
            if not result.ok:
                print(f"  [{phase.name} #{result.index}] {result.error}")
                break

    report = REPO_ROOT / "logs" / "pool_init_storm.json"
    report.write_text(json.dumps([asdict(p) for p in phases], indent=2))
    print(f"\n→ {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
