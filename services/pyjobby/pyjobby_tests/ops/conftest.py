"""Fixtures for process-level operational validation.

Everything in pyjobby_tests/ops runs the platform the way an operator does:
real ``hyper jobs worker`` / ``hyper jobs monitor`` / ``hyper jobs scheduler`` / ``hyper jobs`` processes,
against this test file's database (``database_url``: the runner's leased
database, resolving in the file's own schema), each given that URL on its
command line and a real jobs.toml for everything else. The suite exists to
hold OPERATIONS.md and TROUBLESHOOTING.md to their word — every scenario here
induces a documented failure (or documented recovery) and asserts the
documented outcome, so a test failing means either a real bug or a doc that
lies.

The processes live in their own process groups so a test can deliver the
exact signal an operator's init system would (SIGTERM to the launcher, or
SIGKILL to one worker child found via the ``jorb_worker`` registry) without
pytest or the harness being collateral.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from hyperdjango.database import Database
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.procs import command_argv, write_config_toml
from hyperdjango.procsignal import signal_owned_group
from hyperdjango.testkit import event_wait_ceiling

from pyjobby_tests.schema_fixtures import ScratchSchemas

#: services/pyjobby: the cwd every spawned process runs in, so ``pyjobby`` and
#: the ``pyjobby_tests`` job modules a worker resolves import from the checkout.
REPO_ROOT = Path(__file__).parent.parent.parent

#: How often :meth:`OpsProc.exited` looks for the exit: fine enough that a
#: prompt exit costs nothing, coarse enough that the loop is free.
EXIT_POLL_INTERVAL_SECONDS = 0.05


#: The heartbeat the ops fleet's workers beat at, and the one its monitor's
#: deployment states beside the liveness threshold.
OPS_HEARTBEAT_INTERVAL_SECONDS = 0.5


@pytest.fixture
def ops_config(tmp_path: Path) -> Path:
    """A real jobs.toml for the spawned processes.

    It names no database (no ``database_url``, no ``[db_params]``): every
    process is handed the file's database URL on its command line. ``hyper jobs worker``
    requires a config file to exist, so one is always written.
    """
    return write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))


class OpsProc:
    """One spawned platform process (launcher) and its log file."""

    def __init__(
        self,
        name: str,
        argv: list[str],
        log_path: Path,
        env: dict[str, str] | None = None,
    ):
        self.name = name
        self.log_path = log_path
        self._log_handle = log_path.open("ab")
        try:
            self.popen = subprocess.Popen(
                argv,
                cwd=REPO_ROOT,
                # env-boundary: a spawned process inherits this one's
                # environment with the fleet's own variables over it.
                env={**os.environ, **env} if env else None,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            # A spawn that never happened still opened the log; leaking it
            # fails whichever LATER test the collector runs under
            # (PYJOBBY_GC_EACH_TEST), which is how CI reported a missing
            # runner as seventeen unrelated errors.
            self._log_handle.close()
            raise

    @property
    def pid(self) -> int:
        return self.popen.pid

    def alive(self) -> bool:
        return self.popen.poll() is None

    def log_text(self) -> str:
        return self.log_path.read_text(errors="replace")

    def signal_launcher(self, signum: int) -> None:
        """Deliver to the launcher only — exercises its broadcast-to-children."""
        self.popen.send_signal(signum)

    def signal_group(self, signum: int) -> None:
        """Deliver to the whole process group, as an init system's kill does."""
        signal_owned_group(self.popen, signum)

    def wait(self, timeout: float = 30) -> int:
        code = self.popen.wait(timeout=timeout)
        self._log_handle.close()
        return code

    async def exited(self) -> int:
        """The exit code, once the process has exited.

        Converges on the exit itself, not on a guess at how long a drain
        takes on this machine: a graceful stop ends when the job in flight
        does, and on a loaded runner that is whenever it is. The one ceiling
        is the last-resort one derived from the file's runner budget
        (``event_wait_ceiling``) -- past it the process is wedged, not slow,
        and the failure carries its log."""
        ceiling = event_wait_ceiling()
        started = time.monotonic()
        while (code := self.popen.poll()) is None:
            if time.monotonic() - started >= ceiling:
                raise AssertionError(
                    f"{self.name} (pid {self.pid}) had not exited after "
                    f"{ceiling:.0f}s, the ceiling this file's budget sets; "
                    f"its log:\n{self.log_text()}"
                )
            await asyncio.sleep(EXIT_POLL_INTERVAL_SECONDS)
        self._log_handle.close()
        return code

    def destroy(self) -> None:
        """Teardown backstop: SIGKILL the whole group, reap, close the log."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            signal_owned_group(self.popen, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=10)
        self._log_handle.close()


class Fleet:
    """Spawns platform processes on one database and guarantees none outlive
    the test."""

    def __init__(self, config: Path, tmp_path: Path, database_url: str):
        self.config = config
        self.tmp_path = tmp_path
        self.database_url = database_url
        self.procs: list[OpsProc] = []
        self._counter = 0

    def spawn(
        self,
        entry_point: str,
        *args: str,
        name: str | None = None,
        env: dict[str, str] | None = None,
    ) -> OpsProc:
        """Start ``entry_point`` with exactly ``args`` (no database flag is
        added: the role-specific methods below add each binary's own) and
        ``env`` over this process's environment."""
        self._counter += 1
        name = name or f"{entry_point}-{self._counter}"
        proc = OpsProc(
            name,
            command_argv(entry_point, *args),
            self.tmp_path / f"{name}.log",
            env,
        )
        self.procs.append(proc)
        return proc

    def worker(
        self,
        queue: str,
        *args: str,
        workers: int = 1,
        poll_interval_seconds: float = 0.2,
        heartbeat_interval_seconds: float = OPS_HEARTBEAT_INTERVAL_SECONDS,
        name: str | None = None,
    ) -> OpsProc:
        # heartbeat_interval_seconds 0.5 with the monitor fixture's liveness_grace_seconds
        # 3.0 keeps the production ratio (10s beat, 60s grace) while letting
        # dead-worker scenarios resolve in seconds. A grace the heartbeat
        # cannot beat requeues jobs from LIVE workers -- the exact failure
        # the monitor now warns about.
        return self.spawn(
            "worker",
            "-c",
            str(self.config),
            "--database",
            self.database_url,
            "--queue",
            queue,
            "--workers",
            str(workers),
            "--poll-interval-seconds",
            str(poll_interval_seconds),
            "--heartbeat-interval-seconds",
            str(heartbeat_interval_seconds),
            *args,
            name=name,
        )

    def monitor(
        self,
        *args: str,
        monitor_interval_seconds: float = 0.5,
        liveness_grace_seconds: float = 3.0,
        claimed_grace_seconds: float = 5.0,
        name: str | None = None,
    ) -> OpsProc:
        # The liveness threshold is the deployment's (a monitor has no flag
        # for it): this fleet's, in the environment the monitor reads it
        # from, beside the heartbeat its workers run so the deployment's
        # grace-covers-heartbeat check reads the fleet as it is.
        return self.spawn(
            "monitor",
            "--config",
            str(self.config),
            "--database",
            self.database_url,
            "--monitor-interval-seconds",
            str(monitor_interval_seconds),
            "--claimed-grace-seconds",
            str(claimed_grace_seconds),
            *args,
            name=name,
            env={
                "JOBS_LIVENESS_GRACE_SECONDS": str(liveness_grace_seconds),
                "JOBS_WORKER_HEARTBEAT_INTERVAL_SECONDS": str(
                    OPS_HEARTBEAT_INTERVAL_SECONDS
                ),
            },
        )

    def scheduler(
        self, *args: str, scheduler_interval_seconds: int = 1, name: str | None = None
    ) -> OpsProc:
        return self.spawn(
            "scheduler",
            "-c",
            str(self.config),
            "--database",
            self.database_url,
            "--scheduler-interval-seconds",
            str(scheduler_interval_seconds),
            *args,
            name=name,
        )

    def destroy_all(self) -> None:
        for proc in self.procs:
            proc.destroy()


@pytest.fixture
def fleet(ops_config: Path, tmp_path: Path, database_url: str) -> Iterator[Fleet]:
    the_fleet = Fleet(ops_config, tmp_path, database_url)
    yield the_fleet
    the_fleet.destroy_all()


@pytest.fixture
def admin(database_url: str) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Run one ``hyper jobs`` command, capturing output.

    Defaults to this file's database; pass ``database_url=`` for another (a
    scratch schema's ``.url``), or ``database_url=None`` to pass no
    ``--database`` at all, so the command resolves the platform's database
    from its environment (DATABASE_URL) as an operator's shell would.
    """

    def run(
        *args: str, database_url: str | None = database_url
    ) -> subprocess.CompletedProcess[str]:
        flags = [] if database_url is None else ["--database", database_url]
        return subprocess.run(
            command_argv(*flags, *args),
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


@pytest_asyncio.fixture
async def scratch(database_url: str) -> AsyncIterator[ScratchSchemas]:
    """Throwaway schemas for schema-drift scenarios (see schema_fixtures).

    The file's schema is migrated and shared with every other test in the
    file, so scenarios that drop schema objects or start with no schema at
    all get their own schemas, dropped together at teardown.
    """
    async with ScratchSchemas(database_url) as factory:
        yield factory


async def run_sql(database_url: str, sql: str) -> int:
    """Execute one statement on its own session at ``database_url`` (a
    scratch schema's ``.url``, say), returning its row count."""
    database = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        return await database.execute(sql)
    finally:
        await database.disconnect()


async def wait_until(
    predicate: Callable[[], Awaitable[object]],
    *,
    timeout: float = 20,
    interval: float = 0.1,
    describe: str = "condition",
) -> object:
    """Poll an async predicate until it returns something truthy."""
    deadline = time.monotonic() + timeout
    last: object = None
    while time.monotonic() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise TimeoutError(f"{describe} not reached within {timeout}s (last: {last!r})")


async def registered_workers(
    database: Database, queue: str, live: bool | None = True
) -> list[dict[str, Any]]:
    """Worker registry rows for a queue (live means not shut down)."""
    rows = await database.query(
        "SELECT * FROM jorb_worker WHERE queue = $1 ORDER BY id", queue
    )
    if live is None:
        return rows
    return [row for row in rows if (row["shutdown_at"] is None) == live]


#: This schema's schedule firers, and how many of them began a pass after
#: ``$2``: each firer's presence session runs one statement at the start of
#: every pass (``pjdb.FIRER_PIDS_SQL``), so its ``query_start`` is when that
#: pass began.
_FIRERS_PASSED_SINCE_SQL = (
    "SELECT count(*) AS firers, "
    "count(*) FILTER (WHERE query_start > $2) AS passed "
    f"FROM pg_stat_activity WHERE pid IN ({pjdb.FIRER_PIDS_SQL})"
)


async def every_firer_passed(database: Database, firers: int) -> None:
    """Return once each of the ``firers`` schedulers on this schema has begun
    a pass after this call.

    Passes are sequential within a scheduler, so a pass begun after this
    moment means every pass before it -- including any still deciding a
    schedule when the caller looked -- has finished and committed whatever
    it fired. This is the condition "the other scheduler had every chance to
    fire again" stands for, read off the schedulers themselves rather than
    waited out on a clock."""
    since = await database.query_val("SELECT clock_timestamp()")

    async def passed() -> bool:
        row = await database.query_one(
            _FIRERS_PASSED_SINCE_SQL, pjdb.FIRER_LOCK_KEY, since
        )
        return row["firers"] == row["passed"] == firers

    await wait_until(
        passed,
        timeout=event_wait_ceiling(),
        describe=f"{firers} scheduler(s) each began a pass",
    )


@pytest.fixture
def job_row(database: Database) -> Callable[[int], Awaitable[dict[str, Any] | None]]:
    """A fetcher for one job's full row on the test's Database."""

    async def fetch(job_id: int) -> dict[str, Any] | None:
        return await database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)

    return fetch
