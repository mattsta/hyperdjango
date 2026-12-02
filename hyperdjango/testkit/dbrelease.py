"""Releasing a test database: nothing is dropped while a suite run is going.

``DROP DATABASE`` is not a private operation. PostgreSQL makes every drop wait
for an immediate checkpoint — the checkpointer flushes every dirty buffer of
the WHOLE server so it can forget the dropped database's pending sync
requests — and while that flush runs the cluster's I/O is the checkpointer's.
Under a full parallel run the effect was measured directly: a nested runner's
teardown (``DROP DATABASE IF EXISTS hd_run_<pid>``) sat in
``IPC:CheckpointStart``/``IPC:CheckpointDone`` for a minute with the
checkpointer in ``IO:DataFileWrite``, a second drop queued behind it on the
database-object lock, a DDL-heavy file in a database of its own ran past its
180 s budget, and a statement cancellation in an unrelated file landed 3.5 s
late. Every file on the server paid for one file's cleanup.

The runner's own databases are not dropped at all any more: they are leased
slots, reset between runs by dropping their schemas (``dbslots``). What is left
to drop is what a TEST made for itself — a file exercising CREATE DATABASE —
and orphans of dead runs.

So the run that is OUTSIDE everything owns every drop. The outer runner opens a
deferred-drop ledger — a file whose path it publishes to every child in
:data:`DEFERRED_DROPS_ENV` — and drops the names it holds after the last file
has finished, and only when no other run is in progress on the host (it can
take the host lock exclusively); otherwise the names stay on the server, carry
dead pids, and are reclaimed by the next run that ends alone or by
``--prune-dbs``, which waits for the host to be quiet. A run ending never
forces a checkpoint onto another run's files. Everything inside the run releases
a database through :func:`release_database`: with a ledger in the environment
the name is appended to it and nothing touches the server; without one (a
person running a file by hand, where there is no suite to disturb) the database
is dropped at once. A nested runner — a detector driving the runner inside the
suite — inherits the variable, so a test it runs hands its names over the same
way, and the nested runner never drops anything itself.

:func:`drop_now` is the one place a test-side drop is spelled; the gate in
``scripts/check_test_database_calls.py`` refuses a ``dropdb`` or a literal
``DROP DATABASE`` anywhere else in test code, the testkit or the runner.

Crash safety needs no second mechanism: only names in the prunable shape
(:data:`TEST_DB_NAME_RE`, carrying their creator's pid) are accepted, so if the
outer run dies before its teardown, ``hyper-test --prune-dbs`` reclaims every
name the ledger held exactly as it reclaims the run's own. The ledger file lives
in a pid-named scratch directory, which the same command removes.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.enums import StrEnum

from .dbslots import SLOT_DB_NAME_RE
from .naming import TEST_DB_NAME_RE, scratch_dir

#: Path of the run's deferred-drop ledger, published by the outer runner to
#: everything it starts. Present = a suite run is in progress; hand drops to it.
DEFERRED_DROPS_ENV = "HYPER_TEST_DEFERRED_DROPS"

#: Bound on an immediate drop. A drop waits for a checkpoint, and a checkpoint
#: on a busy server is not quick — but a cleanup must never become a hang.
DROP_TIMEOUT_S = 60.0

_LEDGER_FILE = "names"


class ReleaseOutcome(StrEnum):
    """What :func:`release_database` did with a name."""

    DEFERRED = "deferred"  # appended to the run's ledger; the outer run drops it
    DROPPED = "dropped"  # dropped now: no suite run is in progress
    FAILED = "failed"  # the immediate drop errored or outlived its bound


@dataclass(frozen=True, slots=True)
class DropLedger:
    """The run's list of databases to drop once every file has finished."""

    path: Path

    @classmethod
    def active(cls) -> DropLedger | None:
        """The ledger of the run this process is inside, or None outside one."""
        # env-boundary: the outer runner's published ledger path — the one way a
        # process learns a suite run is in progress around it.
        raw = os.environ.get(DEFERRED_DROPS_ENV, "")
        return cls(Path(raw)) if raw else None

    @classmethod
    def open_for_run(cls) -> DropLedger:
        """Create the ledger for THIS run and publish it to its children.

        The directory is named after this process, so a run that dies before
        its teardown leaves a directory ``--prune-dbs`` removes.
        """
        directory = scratch_dir("deferred_drops")
        directory.mkdir(parents=True, exist_ok=True)
        ledger = cls(directory / _LEDGER_FILE)
        ledger.path.write_text("", encoding="utf-8")
        # env-boundary: publishing the ledger to every child the run starts.
        os.environ[DEFERRED_DROPS_ENV] = str(ledger.path)
        return ledger

    def record(self, name: str) -> None:
        """Append one name. One ``O_APPEND`` write per name, so concurrent
        writers (every file of the run) never interleave inside a line."""
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, f"{name}\n".encode())
        finally:
            os.close(fd)

    def names(self) -> list[str]:
        """Every name recorded, once each, in the order first recorded.

        A line that is not in the prunable shape is skipped: the ledger is a
        file on disk, and only a name the pruner would also accept is one the
        run may drop.
        """
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        seen: dict[str, None] = {}
        for line in text.splitlines():
            name = line.strip()
            if name and TEST_DB_NAME_RE.match(name) is not None:
                seen.setdefault(name, None)
        return list(seen)

    def close(self) -> None:
        """Withdraw the ledger: unpublish it and remove its file.

        Called by the owner once every name has been dropped. Unpublishing
        first is what lets the owner's own later drops (the orphan reap at the
        end of a run) happen immediately instead of being deferred to itself.
        """
        # env-boundary: the owner withdraws the mark it published.
        if os.environ.get(DEFERRED_DROPS_ENV) == str(self.path):
            # env-boundary: withdrawing the ledger path this run published.
            del os.environ[DEFERRED_DROPS_ENV]
        self.path.unlink(missing_ok=True)
        # The directory is this process's own; remove it when it is empty.
        with contextlib.suppress(OSError):
            self.path.parent.rmdir()


def _require_prunable(name: str) -> None:
    if TEST_DB_NAME_RE.match(name) is None:
        raise ValueError(
            f"{name!r} is not a test database name (mint one with "
            "hyperdjango.testkit.unique_db_name); only a name --prune-dbs "
            "would also reclaim may be released"
        )


def drop_now(
    name: str, *, force: bool = False, timeout_seconds: float = DROP_TIMEOUT_S
) -> bool:
    """Drop ``name`` immediately. True when ``dropdb`` reported success.

    The one test-side spelling of a drop. Only the ledger's owner (the outer
    runner, after every file has finished, and only while no other run holds
    the host lock) and :func:`release_database` outside a run call it.
    ``force`` terminates connections still open to the database.

    Besides the prunable shape it accepts a slot database — only ever one
    whose pool's lease directory is gone (``dbslots.orphan_slot_databases``);
    a live pool's slots are reset and reused, never dropped.
    """
    if SLOT_DB_NAME_RE.match(name) is None:
        _require_prunable(name)
    argv = ["dropdb", "--if-exists"]
    if force:
        argv.append("--force")
    argv.append(name)
    try:
        result = subprocess.run(argv, capture_output=True, timeout=timeout_seconds)
    except subprocess.SubprocessError, OSError:
        return False
    return result.returncode == 0


def release_database(
    name: str, *, force: bool = True, timeout_seconds: float = DROP_TIMEOUT_S
) -> ReleaseOutcome:
    """Give up a database a test made for itself.

    Inside a suite run the name goes to the run's ledger and the outer runner
    drops it after the last file; outside one it is dropped now. ``name`` must
    be in the prunable shape, so a name a crashed run leaves in its ledger is
    still reclaimed by ``--prune-dbs``.
    """
    _require_prunable(name)
    ledger = DropLedger.active()
    if ledger is not None:
        ledger.record(name)
        return ReleaseOutcome.DEFERRED
    if drop_now(name, force=force, timeout_seconds=timeout_seconds):
        return ReleaseOutcome.DROPPED
    return ReleaseOutcome.FAILED
