#!/usr/bin/env python3
"""Block until no build or benchmark is running, so a measurement can start.

A scaling measurement is only worth taking on a machine that has nothing else
on it: a concurrent `hyper-build`, benchmark or test run does not add noise
evenly, it adds it to whichever thread count happens to be sweeping at the
time, which is the one thing the alternating-direction medians in
`benchmarks.scaling.core` cannot cancel.

Several agents share this host, so "is it quiet" has to be asked rather than
assumed, and asked repeatedly rather than once. This polls for the process
names that matter, prints what it is waiting on, and exits 0 the moment the
machine is clear — or non-zero when the deadline passes, so a script that
wanted a quiet machine fails instead of silently measuring a busy one.

Usage:
    uv run python scripts/wait_for_quiet_machine.py
    uv run python scripts/wait_for_quiet_machine.py --timeout 3600 --interval 60
"""

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass

#: Process command lines that make a measurement worthless. `bench_` catches
#: every harness in scripts/, `zig build` and `hyper-build` catch a native
#: compile, `hyper-test` catches a suite run.
BUSY = re.compile(r"hyper-build|zig build|bench_|benchmarks\.scaling|hyper-test")

#: Below this much CPU a matching process is not doing the thing its name says.
#: The name alone is not enough: several agents share this host and each one's
#: "wait until the benchmark finishes" shell carries the benchmark's name in
#: its own command line while sleeping, so a name-only check waits for waiters
#: — including, once, two shells each waiting for the other. CPU is the
#: property that actually decides whether a measurement can be trusted.
MIN_CPU_PERCENT = 5.0


@dataclass(frozen=True, slots=True)
class Busy:
    """What is running right now that a measurement must not overlap."""

    lines: tuple[str, ...]

    @property
    def quiet(self) -> bool:
        return not self.lines


def sample(own_pid: int, min_cpu: float) -> Busy:
    """Every process on this host that is actually doing work we must not share.

    Two filters, and both are needed. The name says what a process is; the CPU
    says whether it is running. A matching name at zero per cent is a waiter,
    a finished job's shell, or an editor holding a path — none of which move a
    measurement.
    """
    result = subprocess.run(
        ["ps", "-Ao", "pid=,pcpu=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    found: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(maxsplit=2)
        if len(parts) < 3 or not parts[0].isdigit() or int(parts[0]) == own_pid:
            continue
        pid, cpu, command = parts[0], float(parts[1]), parts[2]
        # This waiter's own `ps` and any shell running it match the pattern by
        # name; the point is other people's work, not the question being asked.
        if "wait_for_quiet_machine" in command or command.startswith("ps "):
            continue
        if cpu >= min_cpu and BUSY.search(command):
            found.append(f"{pid} {cpu:5.1f}% {command[:110]}")
    return Busy(lines=tuple(found))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=3600.0, help="seconds")
    parser.add_argument("--interval", type=float, default=60.0, help="seconds")
    parser.add_argument(
        "--settle",
        type=float,
        default=5.0,
        help="seconds of quiet required before declaring the machine clear",
    )
    parser.add_argument(
        "--min-cpu",
        type=float,
        default=MIN_CPU_PERCENT,
        help="per cent of one core below which a matching process is idle",
    )
    args = parser.parse_args()

    own = os.getpid()
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        busy = sample(own, args.min_cpu)
        if busy.quiet:
            time.sleep(args.settle)
            if sample(own, args.min_cpu).quiet:
                print("machine is quiet")
                return 0
            continue
        print(f"waiting — {len(busy.lines)} process(es) busy:", flush=True)
        for line in busy.lines:
            print(f"  {line}", flush=True)
        time.sleep(args.interval)

    print("still busy at the deadline; not measuring", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
