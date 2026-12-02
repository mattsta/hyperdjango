#!/usr/bin/env python3
"""Nothing drops a database while a suite run is in progress.

What was wrong: every ``DROP DATABASE`` makes PostgreSQL take an immediate
checkpoint that flushes every dirty buffer of the whole server, and drops were
issued from inside running suites — the teardown of nested runners (detectors
that drive the runner inside the suite drop their ``hd_run_<pid>`` and
``hd_t<n>_<pid>`` on the way out), the runner's orphan reap alongside
provisioning, and tests dropping throwaway databases of their own. A full
run's stall snapshot showed four such drops in ``IPC:CheckpointStart`` /
``IPC:CheckpointDone`` for up to a minute, a fifth queued behind them on the
database lock, the checkpointer in ``IO:DataFileWrite`` — and meanwhile a
DDL-heavy file ran past its 180 s budget and a statement cancellation in an
unrelated file landed 3.5 s late.

The fix: the outermost run publishes a deferred-drop ledger
(``HYPER_TEST_DEFERRED_DROPS``); ``testkit.release_database`` appends names to
it instead of dropping, and the outermost run drops the ledger's names after
the last file. The runner's own databases are no longer dropped at all — they
are leased slots, reset and reused (``testkit.dbslots``) — and the ledger's
drops happen only while the outermost run is ALONE on the host: several runs
ending together used to stack their drops' checkpoints onto each other's
files. This file proves each half on outcomes, with ``subprocess.run``
replaced by a fake that records every drop that reaches the server:

- inside a run, a release records the name and runs nothing;
- outside a run, a release drops now (``dropdb --if-exists --force``) and
  reports a failed or timed-out drop as FAILED;
- a name outside the prunable shape is refused, so a name a crashed run leaves
  in its ledger is always one ``--prune-dbs`` reclaims;
- a NESTED runner's teardown resets its slot, drops nothing and records
  nothing;
- the OUTERMOST runner's teardown, holding a real (private) host lock nobody
  else holds, drops every name handed to it, once each, then withdraws the
  ledger; with a second holder on that lock — another run in progress — it
  drops nothing and counts the names as left for a quiet host;
- ``--prune-dbs`` inside a run hands orphans to the ledger instead of dropping.

Run: uv run hyper-test deferred_database_drops
"""

# hyper-test: unit

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango import test_runner
from hyperdjango.testkit import (
    DEFERRED_DROPS_ENV,
    DropLedger,
    ReleaseOutcome,
    check,
    finish,
    release_database,
    run_main,
    scratch_dir,
    unique_db_name,
)
from hyperdjango.testkit.dbslots import SlotLease, SlotReport, SlotState
from hyperdjango.testkit.hostlock import HELD_ENV, HostLock

_REAL_RUN = subprocess.run
_DEAD = 2**21  # above pid_max on every supported platform: never a process


@dataclass(slots=True)
class FakeServer:
    """Stands in for ``subprocess.run``: records every command it is given."""

    commands: list[list[str]] = field(default_factory=list)
    returncode: int = 0
    raise_timeout: bool = False
    catalog: str = ""

    def __call__(
        self, cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(cmd))
        if cmd[0] == "psql":
            sql = cmd[-2]
            out = "" if "pg_stat_activity" in sql else self.catalog
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(cmd, 1.0)
        return subprocess.CompletedProcess(cmd, self.returncode, b"", b"")

    def drops(self) -> list[str]:
        return [c[-1] for c in self.commands if c[0] == "dropdb"]


@dataclass(slots=True)
class Position:
    """Put this process inside a run (a ledger) or outside one, then restore."""

    saved_env: str | None = None
    saved_ledger: DropLedger | None = None

    def enter(self, ledger: DropLedger | None) -> None:
        # env-boundary: saving the enclosing run's ledger so it is restored.
        self.saved_env = os.environ.get(DEFERRED_DROPS_ENV)
        self.saved_ledger = test_runner._run_ledger
        if ledger is None:
            os.environ.pop(DEFERRED_DROPS_ENV, None)
        else:
            os.environ[DEFERRED_DROPS_ENV] = str(ledger.path)

    def leave(self) -> None:
        subprocess.run = _REAL_RUN
        test_runner._run_ledger = self.saved_ledger
        if self.saved_env is None:
            os.environ.pop(DEFERRED_DROPS_ENV, None)
        else:
            os.environ[DEFERRED_DROPS_ENV] = self.saved_env


def _probe_ledger(stem: str) -> DropLedger:
    directory = scratch_dir(stem)
    directory.mkdir(parents=True, exist_ok=True)
    ledger = DropLedger(directory / "names")
    ledger.path.write_text("", encoding="utf-8")
    return ledger


def _check_release_inside_a_run() -> None:
    ledger = _probe_ledger("drops_probe_inside")
    server = FakeServer()
    pos = Position()
    pos.enter(ledger)
    subprocess.run = server
    try:
        outcome = release_database("hd_x_probe_inside_1234")
    finally:
        pos.leave()
        names = ledger.names()
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    check(
        "inside a run a release is deferred",
        outcome is ReleaseOutcome.DEFERRED,
        str(outcome),
    )
    check(
        "the name is in the run's ledger",
        names == ["hd_x_probe_inside_1234"],
        str(names),
    )
    check("and nothing reached the server", server.commands == [], str(server.commands))


def _check_release_outside_a_run() -> None:
    # A name of the shape a run mints; nothing is created — the server is fake.
    name = unique_db_name("probe_outside")
    pos = Position()
    pos.enter(None)
    ok, failing, slow = (
        FakeServer(),
        FakeServer(returncode=1),
        FakeServer(raise_timeout=True),
    )
    try:
        subprocess.run = ok
        dropped = release_database(name)
        subprocess.run = failing
        refused = release_database(name)
        subprocess.run = slow
        timed_out = release_database(name)
    finally:
        pos.leave()
    check(
        "outside a run a release drops at once",
        dropped is ReleaseOutcome.DROPPED
        and ok.commands == [["dropdb", "--if-exists", "--force", name]],
        f"{dropped} {ok.commands}",
    )
    check(
        "a drop the server refuses is FAILED",
        refused is ReleaseOutcome.FAILED,
        str(refused),
    )
    check(
        "a drop that outlives its bound is FAILED, not a hang or a raise",
        timed_out is ReleaseOutcome.FAILED,
        str(timed_out),
    )


def _check_foreign_names_are_refused() -> None:
    ledger = _probe_ledger("drops_probe_foreign")
    pos = Position()
    pos.enter(ledger)
    refused: list[str] = []
    try:
        for name in ("hyperdjango_test", "postgres", "hd_x_nopid"):
            try:
                release_database(name)
            except ValueError:
                refused.append(name)
    finally:
        pos.leave()
        names = ledger.names()
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    check(
        "a name outside the prunable shape is refused",
        refused == ["hyperdjango_test", "postgres", "hd_x_nopid"],
        str(refused),
    )
    check("and never reaches the ledger", names == [], str(names))


def _check_ledger_reads_back_clean() -> None:
    ledger = _probe_ledger("drops_probe_read")
    ledger.path.write_text(
        "hd_t3_77\n\nnot a name\nhd_run_77\nhd_t3_77\n; DROP TABLE x\n",
        encoding="utf-8",
    )
    try:
        names = ledger.names()
    finally:
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    check(
        "the ledger yields each prunable name once, in order, and nothing else",
        names == ["hd_t3_77", "hd_run_77"],
        str(names),
    )


def _check_nested_runner_drops_nothing() -> None:
    """A nested run resets and releases its slots and records no name."""
    ledger = _probe_ledger("drops_probe_nested")
    server = FakeServer()
    pos = Position()
    pos.enter(ledger)
    test_runner._run_ledger = None  # a nested run owns no ledger
    lease = SlotLease(0, "hd_slot_0a1b2c_0", Path("/nonexistent/0.lock"))
    test_runner._leases.append(lease)
    subprocess.run = server
    # The reset is a psql session watched for progress (testkit.dbslots), not
    # a subprocess.run call, so it is observed where the runner calls it.
    reset: list[str] = []

    def _record_reset(
        name: str, on_progress: Callable[[str, str], None] | None = None
    ) -> SlotReport:
        reset.append(name)
        return SlotReport(name, SlotState.REUSED)

    real_reset = test_runner.reset_slot
    test_runner.reset_slot = _record_reset
    try:
        test_runner._release_run_databases()
    finally:
        test_runner.reset_slot = real_reset
        pos.leave()
        if lease in test_runner._leases:
            test_runner._leases.remove(lease)
        names = ledger.names()
        still_published = ledger.path.is_file()
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    check(
        "a nested run drops nothing itself",
        server.drops() == [],
        str(server.commands),
    )
    check(
        "it resets its slot instead",
        reset == ["hd_slot_0a1b2c_0"],
        str(reset),
    )
    check("and hands no name to the outer ledger", names == [], str(names))
    check("the outer run's ledger is left for its owner", still_published)


@dataclass(slots=True)
class PrivateHostLock:
    """A real host lock on a private file, and a second holder to contend it.

    The runner asks its lock whether it is alone on the host before dropping;
    this drives that question with real ``flock`` calls instead of a stub, on a
    file no other run uses.
    """

    lock: HostLock
    saved_held: str | None = None
    other_fd: int = -1

    @classmethod
    def at(cls, stem: str) -> PrivateHostLock:
        directory = scratch_dir(stem)
        directory.mkdir(parents=True, exist_ok=True)
        return cls(HostLock(kind="probe", exclusive=False, path=directory / "lock"))

    def hold(self, *, contended: bool) -> None:
        # env-boundary: this file runs inside a suite, whose held-lock mark
        # would make the probe lock inherit instead of taking the file.
        self.saved_held = os.environ.pop(HELD_ENV, None)
        self.lock.acquire()
        if contended:
            self.other_fd = os.open(self.lock.path, os.O_RDWR)
            fcntl.flock(self.other_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def drop(self) -> None:
        self.lock.release()
        if self.other_fd >= 0:
            os.close(self.other_fd)
            self.other_fd = -1
        if self.saved_held is not None:
            # env-boundary: restoring the enclosing run's held-lock mark.
            os.environ[HELD_ENV] = self.saved_held
        shutil.rmtree(self.lock.path.parent, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class Teardown:
    """What one outermost teardown did."""

    server: FakeServer
    ledger_left_on_disk: bool
    owner_after: DropLedger | None
    published_after: str | None
    dropped: int
    left_for_quiet: int


def _outer_teardown(*, contended: bool) -> Teardown:
    """Run the outermost teardown with a ledger holding released names."""
    server = FakeServer()
    pos = Position()
    pos.enter(None)
    ledger = DropLedger.open_for_run()
    test_runner._run_ledger = ledger
    for name in _HANDED:
        ledger.record(name)
    host = PrivateHostLock.at(f"drops_probe_host_{int(contended)}")
    saved_lock = test_runner._host_lock
    host.hold(contended=contended)
    test_runner._host_lock = host.lock
    dropped_before = test_runner._provisioning.dropped
    left_before = test_runner._provisioning.left_for_quiet
    subprocess.run = server
    try:
        test_runner._release_run_databases()
        owner_after = test_runner._run_ledger
        # env-boundary: reading back whether the owner withdrew its ledger.
        published_after = os.environ.get(DEFERRED_DROPS_ENV)
        left_on_disk = ledger.path.exists()
    finally:
        pos.leave()
        test_runner._host_lock = saved_lock
        host.drop()
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    return Teardown(
        server=server,
        ledger_left_on_disk=left_on_disk,
        owner_after=owner_after,
        published_after=published_after,
        dropped=test_runner._provisioning.dropped - dropped_before,
        left_for_quiet=test_runner._provisioning.left_for_quiet - left_before,
    )


_HANDED = [f"hd_x_autocreate_{_DEAD + 1}", f"hd_x_other_{_DEAD + 2}"]


def _check_outer_runner_drops_only_when_alone() -> None:
    alone = _outer_teardown(contended=False)
    drops = alone.server.drops()
    check(
        "alone on the host, the outermost run drops every name handed to it",
        sorted(drops) == sorted(_HANDED),
        str(drops),
    )
    check("each exactly once", len(drops) == len(set(drops)), str(drops))
    check(
        "and counts them",
        alone.dropped == len(_HANDED) and alone.left_for_quiet == 0,
        str(alone),
    )
    check(
        "then withdraws the ledger",
        alone.owner_after is None
        and alone.published_after is None
        and not alone.ledger_left_on_disk,
        str(alone),
    )

    busy = _outer_teardown(contended=True)
    check(
        "with another run holding the host lock, nothing is dropped",
        busy.server.drops() == [] and busy.dropped == 0,
        str(busy.server.commands),
    )
    check(
        "the names are counted as left for a quiet host",
        busy.left_for_quiet == len(_HANDED),
        str(busy),
    )
    check(
        "and the ledger is still withdrawn",
        busy.owner_after is None and not busy.ledger_left_on_disk,
        str(busy),
    )


def _check_prune_inside_a_run_defers() -> None:
    ledger = _probe_ledger("drops_probe_prune")
    orphan = f"hd_t7_{_DEAD}"
    server = FakeServer(catalog=f"postgres\n{orphan}\nhd_t1_{os.getpid()}\n")
    pos = Position()
    pos.enter(ledger)
    subprocess.run = server
    try:
        report = test_runner.prune_orphan_test_dbs(ledger=DropLedger.active())
    finally:
        pos.leave()
        names = ledger.names()
        shutil.rmtree(ledger.path.parent, ignore_errors=True)
    check(
        "a prune inside a run drops nothing",
        server.drops() == [] and report.dropped == 0,
        f"{server.commands} {report}",
    )
    check(
        "and hands the orphan (only the orphan) to the ledger",
        names == [orphan] and report.deferred == 1 and report.kept_live_pid == 1,
        f"{names} {report}",
    )


def main() -> bool:
    _check_release_inside_a_run()
    _check_release_outside_a_run()
    _check_foreign_names_are_refused()
    _check_ledger_reads_back_clean()
    _check_nested_runner_drops_nothing()
    _check_outer_runner_drops_only_when_alone()
    _check_prune_inside_a_run_defers()
    return finish()


if __name__ == "__main__":
    run_main(main)
