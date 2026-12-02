"""
What is every running ``hyper setup`` doing right now?

One snapshot, taken when the caller chooses (a setup that is slow inside a
running suite): every live ``hyper setup`` process on this host is sampled with
macOS ``sample`` for ``--seconds`` (native stacks of every thread: a thread in
``poll``/``recvfrom`` waits on a socket, in ``__psynch_cvwait`` on a condition
such as a pool's, in ``__psynch_mutexwait`` on a mutex; one in the evaluator is
computing), and the server's view is dumped beside it: every backend's state
and wait event, and every advisory lock that is waited for with its holders.

    uv run python scripts/diag_setup_snapshot.py --seconds 3

Diagnostic, not a test: it asserts nothing. Its product is a directory under
``logs/`` holding one ``sample`` report per process, ``activity.txt`` and
``summary.txt`` (the leaf frames each process spent its samples in); the
directory is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.database import Database
from hyperdjango.testkit.pgactivity import activity_rows

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"

#: The command line of the process doing the setup's work (``uv run`` execs
#: the project's ``hyper`` entry point in a Python process of its own).
SETUP_MARK = "hyper setup --app"

_ACTIVITY_SQL = (
    "SELECT a.pid, a.datname, coalesce(a.application_name, '') AS app, "
    "coalesce(a.state, '') AS state, "
    "coalesce(a.wait_event_type, '') || ':' || coalesce(a.wait_event, '') AS wait, "
    "extract(epoch FROM now() - a.state_change)::int AS state_s, "
    "coalesce(pg_blocking_pids(a.pid)::text, '') AS blocked_by, "
    "left(regexp_replace(a.query, '\\s+', ' ', 'g'), 140) AS query "
    "FROM pg_stat_activity a WHERE a.backend_type = 'client backend' "
    "ORDER BY a.datname, a.state, a.pid"
)
_ADVISORY_SQL = (
    "SELECT l.pid, l.granted, l.mode, l.objid, a.datname "
    "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
    "WHERE l.locktype = 'advisory' ORDER BY l.objid, l.granted DESC"
)
# The "Sort by top of stack" section `sample` ends its report with:
# "        __psynch_cvwait  (in libsystem_kernel.dylib)        1234"
_TOP = re.compile(r"^\s+(?P<frame>\S.*?)\s{2,}(?P<count>\d+)\s*$")


@dataclass(frozen=True, slots=True)
class SetupProcess:
    pid: int
    command: str


def _setup_processes() -> list[SetupProcess]:
    out = subprocess.run(
        ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, check=True
    ).stdout
    found: list[SetupProcess] = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if SETUP_MARK in command and "uv run" not in command:
            found.append(SetupProcess(int(pid), command.strip()))
    return found


def _leaf_counts(report: str) -> Counter[str]:
    """The top-of-stack tally at the end of a ``sample`` report."""
    counts: Counter[str] = Counter()
    _, marker, tail = report.partition("Sort by top of stack")
    if not marker:
        return counts
    for line in tail.splitlines()[1:]:
        m = _TOP.match(line)
        if m is None:
            if counts:
                break
            continue
        counts[m.group("frame")] += int(m.group("count"))
    return counts


async def _server_view(url: str) -> str:
    db = Database(url, max_size=2)
    await db.connect()
    try:
        rows = await activity_rows(db, _ACTIVITY_SQL)
        locks = await activity_rows(db, _ADVISORY_SQL)
    finally:
        await db.disconnect()
    by_state: Counter[str] = Counter(f"{r['state']} {r['wait']}" for r in rows)
    out = [f"{len(rows)} client backends"]
    out += [f"  {n:5d}  {k}" for k, n in by_state.most_common()]
    out.append("")
    waiting = [r for r in locks if not r["granted"]]
    out.append(
        f"advisory locks: {len(locks)} held or wanted, {len(waiting)} waited for"
    )
    for r in locks:
        out.append(
            f"  objid={r['objid']} pid={r['pid']} granted={r['granted']} "
            f"mode={r['mode']} db={r['datname']}"
        )
    out.append("")
    for r in rows:
        out.append(
            f"{r['pid']} | {r['datname']} | {r['app']} | {r['state']} | {r['wait']} "
            f"| {r['state_s']}s | {r['blocked_by']} | {r['query']}"
        )
    return "\n".join(out)


_TOTALS_SQL = (
    "SELECT sum(xact_commit)::bigint AS commits, sum(xact_rollback)::bigint AS "
    "rollbacks, sum(numbackends)::bigint AS backends, "
    "(SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') "
    "AS clients FROM pg_stat_database"
)


async def _totals(url: str) -> str:
    """One line of server-wide counters, for a before/after pair around a run."""
    db = Database(url, max_size=2)
    await db.connect()
    try:
        row = (await activity_rows(db, _TOTALS_SQL))[0]
    finally:
        await db.disconnect()
    return (
        f"{time.strftime('%Y-%m-%dT%H:%M:%S')} monotonic={time.monotonic():.1f} "
        f"commits={row['commits']} rollbacks={row['rollbacks']} "
        f"clients={row['clients']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--seconds", type=int, default=3)
    parser.add_argument(
        "--totals",
        default="",
        help="only append the server-wide commit counters, labelled, to "
        "logs/diag_pg_totals.log (a before/after pair brackets a run)",
    )
    parser.add_argument(
        "--database",
        default=os.environ.get(
            "HYPER_DIAG_DATABASE_URL", "postgresql://localhost/postgres"
        ),
        help="any database on the server; the activity view covers them all",
    )
    args = parser.parse_args()
    if args.totals:
        line = f"{args.totals} {asyncio.run(_totals(args.database))}"
        with (LOGS / "diag_pg_totals.log").open("a", encoding="utf-8") as out:
            out.write(line + "\n")
        print(line)
        return 0
    out_dir = LOGS / f"diag_setup_snapshot_{time.strftime('%Y%m%d_%H%M%S')}"
    out_dir.mkdir(parents=True)
    procs = _setup_processes()
    samplers = [
        (
            p,
            out_dir / f"{p.pid}.sample.txt",
            subprocess.Popen(
                [
                    "/usr/bin/sample",
                    str(p.pid),
                    str(args.seconds),
                    "-file",
                    str(out_dir / f"{p.pid}.sample.txt"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ),
        )
        for p in procs
    ]
    (out_dir / "activity.txt").write_text(asyncio.run(_server_view(args.database)))
    summary: list[str] = [f"{len(procs)} hyper setup process(es)"]
    for proc, path, sampler in samplers:
        sampler.wait()
        summary.append(f"\n== pid {proc.pid}: {proc.command[:160]}")
        if not path.exists():
            summary.append("  (no sample: the process ended first)")
            continue
        leaves = _leaf_counts(path.read_text(errors="replace"))
        total = sum(leaves.values()) or 1
        for frame, n in leaves.most_common(12):
            summary.append(f"  {100.0 * n / total:5.1f}%  {n:6d}  {frame}")
    (out_dir / "summary.txt").write_text("\n".join(summary) + "\n")
    print("\n".join(summary))
    print(f"→ {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
