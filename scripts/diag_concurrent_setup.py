"""
Where does a ``hyper setup`` spend its time when several run at once?

A bundled service's setup (tables + seed, about a thousand statements) takes a
few seconds alone and was seen taking 90 to 220 s inside a full suite, spread
evenly over its statements with no lock wait long enough to be the step. That
leaves three places the time can be, and they need different fixes: the setup
CHILD computing (its own CPU), the SERVER working or waiting (a backend that is
active, or waiting on a lock), or neither — the child and the backend both
idle between them, which is the child waiting for a core, or for something it
talks to other than its own backend.

This runs ``--n`` setups of one service at once, each into its own schema of
one database (``?search_path=``), each connection tagged with an
``application_name`` so the server can say which backend is whose, and
records:

* per child: wall time, its CPU (user + system, from ``wait4``), step count
  and the longest step (the progress file ``hyper setup`` writes when the
  harness asks), and how many distinct server backends it used (a setup that
  reconnects per statement shows many);
* per sample of ``pg_stat_activity`` (every ``--interval`` seconds while any
  child runs): each tagged backend's state and wait event, tallied, so the
  share of samples in ``idle`` / ``Client:ClientRead`` (waiting on the child),
  ``active`` with no wait (on a server core), and ``Lock:*`` / ``LWLock:*``
  (waiting on another session) is the time budget, measured.

    uv run python scripts/diag_concurrent_setup.py --service marketplace --n 4

Diagnostic, not a test: it asserts nothing. Its product is a JSON file and a
text summary under ``logs/``; both paths are printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote

from hyperdjango.database import Database, ensure_database_exists
from hyperdjango.setup_progress import SETUP_PROGRESS_ENV
from hyperdjango.testkit.dbsetup import setup_command
from hyperdjango.testkit.pgactivity import activity_rows

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_helper import TEST_PORTS, AppRunner, service_app, service_seed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"
TAG = "diag_setup"
SERVER_TAG = "diag_server"
#: Every backend this tool tags starts with it (setups and servers).
PREFIX = "diag_"


@dataclass(slots=True)
class ChildResult:
    """One setup's own account of itself."""

    index: int
    returncode: int
    wall_s: float
    cpu_user_s: float
    cpu_sys_s: float
    steps: int
    longest_step_s: float
    longest_step: str
    backends_seen: int


@dataclass(slots=True)
class Tally:
    """Samples of the tagged backends, by what each was doing."""

    samples: int = 0
    by_state: Counter[str] = field(default_factory=Counter)


@dataclass(slots=True)
class WindowLoad:
    """What the running servers did over one window: their CPU, the database's
    commits, and the server backends seen (distinct pids — a server that
    dials PostgreSQL per statement shows far more than its pool)."""

    seconds: float
    server_cpu_s: float
    #: CPU the PostgreSQL backends serving the servers spent in the window.
    backend_cpu_s: float
    xact_commits: int
    server_backends_seen: int
    server_samples: int
    server_by_state: dict[str, int]


@dataclass(slots=True)
class Report:
    service: str
    n: int
    servers: int
    native_build: str
    wall_s: float
    children: list[ChildResult]
    backend_samples: int
    by_state: dict[str, int]
    idle_window: WindowLoad | None
    setup_window: WindowLoad | None


@dataclass(slots=True)
class Child:
    index: int
    proc: subprocess.Popen[bytes]
    progress: Path
    log: Path
    started: float


def _url(base: str, name: str) -> str:
    """The base URL with ``name`` as both the schema and the application name."""
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}search_path={quote(name)}&application_name={quote(name)}"


@dataclass(slots=True)
class StepWatch:
    """Line arrival times of one child's progress file, read each sample (the
    file holds no clock, so a step's length is known to the sample interval)."""

    path: Path
    seen: int = 0
    last_at: float = 0.0
    last_text: str = ""
    longest_s: float = 0.0
    longest: str = ""

    def read(self, now: float) -> None:
        if not self.path.exists():
            return
        lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) <= self.seen:
            return
        if self.seen and now - self.last_at > self.longest_s:
            self.longest_s = now - self.last_at
            self.longest = self.last_text
        self.seen = len(lines)
        self.last_at = now
        self.last_text = lines[-1][:120]


_ACTIVITY_SQL = (
    "SELECT application_name, pid, state, "
    "coalesce(wait_event_type, '') AS wtype, coalesce(wait_event, '') AS wevent "
    "FROM pg_stat_activity WHERE application_name LIKE $1"
)


async def _prepare(base: str, schemas: list[str]) -> None:
    await ensure_database_exists(base)
    db = Database(base)
    await db.connect()
    try:
        for schema in schemas:
            await db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await db.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await db.disconnect()


def _spawn_setup(
    app: str, seed: str, url: str, progress: Path, log: Path
) -> subprocess.Popen[bytes]:
    progress.unlink(missing_ok=True)
    env = {**os.environ, "HYPER_DATABASE_URL": url, SETUP_PROGRESS_ENV: str(progress)}
    with log.open("wb") as out:
        return subprocess.Popen(
            setup_command(app, seed=seed, drop=True),
            cwd=ROOT,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
        )


def _cpu_seconds(pid: int) -> float:
    """A live process's CPU so far, from ``ps`` (``[[dd-]hh:]mm:ss.ss``)."""
    out = subprocess.run(
        ["ps", "-o", "cputime=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if not out:
        return 0.0
    days, _, clock = out.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


_COMMITS_SQL = (
    "SELECT xact_commit FROM pg_stat_database WHERE datname = current_database()"
)


async def _commits(db: Database) -> int:
    """This database's committed transactions so far, read live."""
    return int((await activity_rows(db, _COMMITS_SQL))[0]["xact_commit"])


@dataclass(slots=True)
class Sampler:
    """One sample loop over the tagged backends: setup children and servers."""

    db: Database
    servers: list[AppRunner]
    tally: Tally = field(default_factory=Tally)
    server_tally: Tally = field(default_factory=Tally)
    setup_pids: dict[int, set[int]] = field(default_factory=dict)
    server_pids: set[int] = field(default_factory=set)

    async def sample(self) -> None:
        for row in await activity_rows(self.db, _ACTIVITY_SQL, f"{PREFIX}%"):
            name = str(row["application_name"])
            key = f"{row['state'] or ''} {row['wtype']}:{row['wevent']}".strip()
            if name.startswith(f"{SERVER_TAG}_"):
                self.server_pids.add(int(row["pid"]))
                self.server_tally.by_state[key] += 1
                self.server_tally.samples += 1
                continue
            index = int(name.rsplit("_", 1)[1])
            self.setup_pids.setdefault(index, set()).add(int(row["pid"]))
            self.tally.by_state[key] += 1
            self.tally.samples += 1

    backend_cpu0: dict[int, float] = field(default_factory=dict)

    async def _server_backend_cpu(self) -> dict[int, float]:
        rows = await activity_rows(self.db, _ACTIVITY_SQL, f"{SERVER_TAG}%")
        return {pid: _cpu_seconds(pid) for pid in {int(r["pid"]) for r in rows}}

    async def begin_window(self) -> tuple[float, float, Tally]:
        self.server_tally = Tally()
        self.server_pids = set()
        self.backend_cpu0 = await self._server_backend_cpu()
        cpu = sum(_cpu_seconds(s.pid) for s in self.servers)
        return time.monotonic(), cpu, self.server_tally

    async def end_window(self, began: float, cpu0: float, commits0: int) -> WindowLoad:
        cpu = sum(_cpu_seconds(s.pid) for s in self.servers)
        commits = await _commits(self.db)
        # A backend born in the window spent all of its CPU in it; one that
        # ended in it is not counted (its last reading is lost with it).
        backend_cpu = sum(
            now - self.backend_cpu0.get(pid, 0.0)
            for pid, now in (await self._server_backend_cpu()).items()
        )
        return WindowLoad(
            seconds=round(time.monotonic() - began, 2),
            server_cpu_s=round(cpu - cpu0, 2),
            backend_cpu_s=round(backend_cpu, 2),
            xact_commits=commits - commits0,
            server_backends_seen=len(self.server_pids),
            server_samples=self.server_tally.samples,
            server_by_state=dict(self.server_tally.by_state.most_common()),
        )


async def _start_servers(
    args: argparse.Namespace, app: str, seed: str
) -> list[AppRunner]:
    ports = sorted(p for k, p in TEST_PORTS.items() if k.startswith(args.service))
    runners: list[AppRunner] = []
    for k in range(args.servers):
        name = f"{SERVER_TAG}_{k}"
        url = _url(args.database, name)
        proc = _spawn_setup(
            app, seed, url, LOGS / f"{name}.progress", LOGS / f"{name}.setup.log"
        )
        if proc.wait() != 0:
            raise RuntimeError(
                f"setup for server {k} failed; see logs/{name}.setup.log"
            )
        runner = AppRunner(
            app,
            port=ports[k],
            readiness_path="/health",
            env={"HYPER_DATABASE_URL": url},
        )
        runner.start()
        runners.append(runner)
    return runners


async def _run(args: argparse.Namespace) -> Report:
    setup_names = [f"{TAG}_{i}" for i in range(args.n)]
    server_names = [f"{SERVER_TAG}_{k}" for k in range(args.servers)]
    await _prepare(args.database, setup_names + server_names)
    app, seed = service_app(args.service), service_seed(args.service)
    LOGS.mkdir(exist_ok=True)
    servers = await _start_servers(args, app, seed)
    db = Database(args.database)
    await db.connect()
    sampler = Sampler(db, servers)
    idle: WindowLoad | None = None
    try:
        if servers and args.idle_window > 0:
            began, cpu0, _ = await sampler.begin_window()
            commits0 = await _commits(db)
            deadline = began + args.idle_window
            while time.monotonic() < deadline:
                await sampler.sample()
                await asyncio.sleep(args.interval)
            idle = await sampler.end_window(began, cpu0, commits0)

        began, cpu0, _ = await sampler.begin_window()
        commits0 = await _commits(db)
        children = [
            Child(
                i,
                _spawn_setup(
                    app,
                    seed,
                    _url(args.database, name),
                    LOGS / f"{name}.progress",
                    LOGS / f"{name}.log",
                ),
                LOGS / f"{name}.progress",
                LOGS / f"{name}.log",
                time.monotonic(),
            )
            for i, name in enumerate(setup_names)
        ]
        watches = [StepWatch(c.progress) for c in children]
        results: dict[int, ChildResult] = {}
        while len(results) < len(children):
            now = time.monotonic()
            for w in watches:
                w.read(now)
            await sampler.sample()
            for c in children:
                if c.index in results:
                    continue
                reaped, status, usage = os.wait4(c.proc.pid, os.WNOHANG)
                if reaped == 0:
                    continue
                c.proc.returncode = os.waitstatus_to_exitcode(status)
                w = watches[c.index]
                w.read(time.monotonic())
                results[c.index] = ChildResult(
                    index=c.index,
                    returncode=c.proc.returncode,
                    wall_s=round(time.monotonic() - c.started, 2),
                    cpu_user_s=round(usage.ru_utime, 2),
                    cpu_sys_s=round(usage.ru_stime, 2),
                    steps=w.seen,
                    longest_step_s=round(w.longest_s, 2),
                    longest_step=w.longest,
                    backends_seen=len(sampler.setup_pids.get(c.index, ())),
                )
            await asyncio.sleep(args.interval)
        setup_window = await sampler.end_window(began, cpu0, commits0)
        wall = time.monotonic() - began
    finally:
        await db.disconnect()
        for runner in servers:
            runner.stop()
    return Report(
        service=args.service,
        n=args.n,
        servers=args.servers,
        native_build=os.environ.get("HYPER_NATIVE_BUILD", "release"),
        wall_s=round(wall, 2),
        children=[results[i] for i in sorted(results)],
        backend_samples=sampler.tally.samples,
        by_state=dict(sampler.tally.by_state.most_common()),
        idle_window=idle,
        setup_window=setup_window,
    )


def _summary(report: Report) -> str:
    out = [
        f"{report.n} concurrent setup(s) of {report.service} "
        f"(build {report.native_build}): {report.wall_s}s wall",
        "child  rc   wall_s  cpu_user  cpu_sys  steps  backends  longest",
    ]
    for c in report.children:
        out.append(
            f"{c.index:5d} {c.returncode:3d} {c.wall_s:8.2f} {c.cpu_user_s:9.2f} "
            f"{c.cpu_sys_s:8.2f} {c.steps:6d} {c.backends_seen:9d}  "
            f"{c.longest_step_s:.2f}s {c.longest_step}"
        )
    out.append(f"setup backend samples: {report.backend_samples}")
    for key, count in report.by_state.items():
        share = 100.0 * count / max(1, report.backend_samples)
        out.append(f"  {share:5.1f}%  {count:6d}  {key}")
    for label, window in (("idle", report.idle_window), ("setup", report.setup_window)):
        if window is None:
            continue
        out.append(
            f"{report.servers} server(s), {label} window {window.seconds}s: "
            f"server cpu {window.server_cpu_s}s, their backends {window.backend_cpu_s}s, database commits "
            f"{window.xact_commits} ({window.xact_commits / max(window.seconds, 0.001):.0f}/s), "
            f"server backends seen {window.server_backends_seen}"
        )
        for key, count in window.server_by_state.items():
            share = 100.0 * count / max(1, window.server_samples)
            out.append(f"  {share:5.1f}%  {count:6d}  {key}")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--service", default="marketplace")
    parser.add_argument("--n", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument(
        "--servers",
        type=int,
        default=0,
        help="running servers of the service beside the setups, each seeded "
        "into its own schema first",
    )
    parser.add_argument(
        "--idle-window",
        type=float,
        default=0.0,
        help="seconds to sample the servers alone before the setups start",
    )
    parser.add_argument(
        "--database",
        default=os.environ.get(
            "HYPER_DIAG_DATABASE_URL", "postgresql://localhost/hd_diag_setup"
        ),
    )
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    report = asyncio.run(_run(args))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    label = f"_{args.label}" if args.label else ""
    base = LOGS / f"diag_concurrent_setup_{stamp}{label}"
    base.with_suffix(".json").write_text(json.dumps(asdict(report), indent=2))
    text = _summary(report)
    base.with_suffix(".txt").write_text(text + "\n")
    print(text)
    print(f"→ {base.with_suffix('.json')}")
    print(f"→ {base.with_suffix('.txt')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
