"""Run databases are leased from a host-wide pool and reset, never dropped.

Every ``DROP DATABASE`` makes PostgreSQL take an immediate checkpoint: the
checkpointer flushes every dirty buffer of the WHOLE server before the drop may
forget the database's pending sync requests, and a second drop issued while one
is in flight waits for its own. The runner used to create a database for every
run (``hd_run_<pid>``) and every whole-database target, and drop them all at
the end of the run. One run alone is fine; but several targeted runs (the
orchestrator and agents in worktrees) end at nearly the same moment, and their
teardowns stacked those checkpoints — a lock snapshot caught eight drops from
other runs sitting 65-71 s in ``IPC:CheckpointStart``/``CheckpointDone``, eleven
more queued behind them on the database lock, and every file still running on
the server stalled on the I/O. ``scripts/bench_drop_database_checkpoint.py``
measures the difference: concurrent drops each request a checkpoint and a
bystander's one-row commit waited seconds, while resetting the same databases
by dropping their SCHEMAS requested no checkpoint at all.

So a run no longer creates or drops its databases. It LEASES them:

* A slot is a database named :func:`slot_db_name` (``hd_slot_<tag>_<n>``) and
  a lease file ``<n>.lock`` under :func:`slots_root`. Holding an exclusive
  ``flock`` on the file IS the lease. The kernel drops the lock when the holder
  exits, however it exits, so a lease belongs to a live process by
  construction and a dead run's slots are free the moment it is gone — there is
  nothing to reclaim and no pid to check.
* A run leases the lowest free indices, so the pool grows only to the host's
  peak concurrent demand and every later run reuses it. A slot whose database
  does not exist yet is created (``CREATE DATABASE ... STRATEGY wal_log``, which
  forces no checkpoint).
* A leased database is PROBED before use (:func:`probe_slot`): every
  connection still open to it is terminated (a lease means no live run uses
  it, so a connection there is a leftover server) and :data:`RESIDUE_SQL`
  counts what a previous tenant left. An empty slot is handed out; a dirty one
  is never handed out — the run sets it aside, leases another in its place,
  and resets it as it lets go — and one the server cannot be asked about
  refuses the run.
* A slot is RESET when the run releases it (:func:`reset_slot`): every user
  schema — ``public`` included — every extension, event trigger, publication
  and large object and every database-level setting is dropped, then
  ``public`` is made again as a fresh database has it. Schemas go in bounded
  batches, each its own short transaction, with a progress line after each,
  and the reset is stopped only when it stops making progress — a run
  database holding hundreds of schemas takes as long as it takes.
  Extensions are part of that emptiness: the run that leases a slot as its
  shared database installs the platform's extensions into ``public`` afterwards
  (``hyper db extensions ensure``), once per lease, where every file's search
  path ends — never into the schema of the first file that asks.
  Dropping relations unlinks their files at the next ordinary checkpoint; it
  forces none.

The ``<tag>`` is derived from the host name and the lease directory, so two
hosts (or two lease directories) sharing one PostgreSQL server never lease the
same database. ``--prune-dbs`` leaves slots alone — they are the pool, not
orphans — and :data:`SLOT_DB_NAME_RE` is disjoint from the prunable pattern.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import subprocess
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from hyperdjango.digits import ascii_digits
from hyperdjango.enums import StrEnum
from hyperdjango.immortal_compat import immortal
from hyperdjango.testkit.stallwatch import ProgressStream, scratch_file, watch

#: Where lease files live. The runner's own tests point it at a scratch
#: directory so a lease they take never collides with a real run's.
SLOTS_DIR_ENV: Final[str] = "HYPER_TEST_SLOTS_DIR"
DEFAULT_SLOTS_ROOT: Final[Path] = Path.home() / ".hyper-test-slots"

#: More slots than any host runs at once; a lease past it is a runaway, not
#: demand, and is refused rather than creating databases without bound.
MAX_SLOTS: Final[int] = 1024

#: The bound on every step of preparing or resetting a slot — one createdb, one
#: probe, one batch of dropped schemas — as a NO-PROGRESS bound: a call is
#: stopped when it has written nothing for this long, however long it has run
#: in total. A reset writes a line per step (see :data:`RESET_SQL`), so one
#: that drops thousands of schemas keeps going as long as each batch finishes;
#: one statement stuck past its ``lock_timeout`` (60 s, well inside this) is
#: refused by the server and the script moves on.
SLOT_STEP_STALL_S: Final[float] = 120.0

#: Every slot database. The tag is six hex digits, the index a small integer.
SLOT_DB_NAME_RE: Final[re.Pattern[str]] = immortal(
    re.compile(r"^hd_slot_([0-9a-f]{6})_(\d+)\Z")
)

#: Schemas a reset drops: everything a user or a test can create. ``pg_*``
#: (catalogue, toast and every session's temp schemas) and
#: ``information_schema`` belong to the server.
_USER_SCHEMA = "nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'"

#: Most relations (tables, indexes, sequences, views) one reset statement
#: drops, and most schemas. The cost of a ``DROP SCHEMA ... CASCADE`` grows
#: faster than the relations it drops: on this server, loaded, 32 schemas of
#: forty ORM-shaped tables each (8,095 relations) took 24 s as ONE statement
#: and 10 s as eight statements of ~1,000 relations. The run database a full
#: suite leaves holds ~566 such schemas, so the old 32-schemas-per-statement
#: reset spent minutes in a handful of statements and was killed by its total
#: 180 s bound while it was still dropping — twice in a row, the second time
#: at the lease of the next run, which then ran with ``public`` missing.
RESET_BATCH_RELATIONS: Final[int] = 1000
RESET_BATCH_SCHEMAS: Final[int] = 32

#: Lines :data:`RESET_SQL` writes as it passes each step. ``hd-reset-batch k/n
#: r`` follows the k-th of n schema batches (r relations); ``hd-reset-step x``
#: precedes phase x.
RESET_BATCH_MARK: Final[str] = "hd-reset-batch "
RESET_STEP_MARK: Final[str] = "hd-reset-step "
RESET_DONE: Final[str] = f"{RESET_STEP_MARK}done"

#: The reset, as one psql script in one session. Each ``\\gexec`` line runs
#: every statement its query produces, one at a time in autocommit, so a
#: failure in one does not abandon the rest (``ON_ERROR_STOP=0``) and no
#: transaction holds more than one batch of schemas. The schema batches are
#: planned in SQL — schemas in name order, a new batch whenever the running
#: relation count crosses :data:`RESET_BATCH_RELATIONS` or the schema count
#: :data:`RESET_BATCH_SCHEMAS` — so no schema name ever passes through this
#: process, and each batch is followed by a ``SELECT`` of its progress line.
#: Commits skip the WAL flush — a crash mid-reset leaves residue, which the
#: next lease finds and sets aside. ``client_connection_check_interval`` makes
#: the backend abandon a statement once psql has been stopped for a stall.
RESET_SQL: Final[str] = f"""\
SET synchronous_commit = off;
SET lock_timeout = '60s';
SET client_min_messages = warning;
SET client_connection_check_interval = '1s';
\\echo {RESET_STEP_MARK}connections
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
 WHERE datname = current_database() AND pid <> pg_backend_pid();
\\echo {RESET_STEP_MARK}event-triggers
SELECT format('DROP EVENT TRIGGER IF EXISTS %I CASCADE', evtname)
  FROM pg_event_trigger \\gexec
\\echo {RESET_STEP_MARK}publications
SELECT format('DROP PUBLICATION IF EXISTS %I', pubname) FROM pg_publication \\gexec
\\echo {RESET_STEP_MARK}schemas
SELECT format('DROP SCHEMA IF EXISTS %s CASCADE',
              string_agg(quote_ident(nspname), ', ' ORDER BY nspname)),
       format('SELECT %L', format('{RESET_BATCH_MARK}%s/%s %s',
                                  batch, max(batches), sum(rels)))
  FROM (SELECT nspname, rels, batch, max(batch) OVER () AS batches
          FROM (SELECT nspname, rels,
                       dense_rank() OVER (
                         ORDER BY (running - 1)::bigint / {RESET_BATCH_RELATIONS},
                                  (place - 1) / {RESET_BATCH_SCHEMAS}) AS batch
                  FROM (SELECT nspname, rels,
                               sum(rels) OVER (ORDER BY nspname) AS running,
                               row_number() OVER (ORDER BY nspname) AS place
                          FROM (SELECT n.nspname,
                                       greatest((SELECT count(*) FROM pg_class c
                                                  WHERE c.relnamespace = n.oid), 1)
                                         AS rels
                                  FROM pg_namespace n WHERE {_USER_SCHEMA}) counted
                       ) totals
               ) ranked
       ) numbered
 GROUP BY batch ORDER BY batch \\gexec
\\echo {RESET_STEP_MARK}extensions
SELECT format('DROP EXTENSION IF EXISTS %I CASCADE', extname)
  FROM pg_extension WHERE extname <> 'plpgsql' \\gexec
\\echo {RESET_STEP_MARK}large-objects
SELECT count(lo_unlink(oid)) FROM pg_largeobject_metadata;
\\echo {RESET_STEP_MARK}settings
SELECT format('ALTER DATABASE %I RESET ALL', current_database()) \\gexec
CREATE SCHEMA IF NOT EXISTS public AUTHORIZATION pg_database_owner;
GRANT USAGE ON SCHEMA public TO PUBLIC;
SELECT count(*) FROM (SELECT pg_stat_reset()) s;
\\echo {RESET_DONE}
"""

#: What a reset must leave at zero: every object a tenant could have made that
#: outlives its connections. ``public`` missing counts as residue too.
RESIDUE_SQL: Final[str] = f"""\
SELECT
  (SELECT count(*) FROM pg_namespace
    WHERE {_USER_SCHEMA} AND nspname <> 'public')
+ (SELECT CASE WHEN to_regnamespace('public') IS NULL THEN 1 ELSE 0 END)
+ (SELECT count(*) FROM pg_class WHERE relnamespace = to_regnamespace('public'))
+ (SELECT count(*) FROM pg_proc WHERE pronamespace = to_regnamespace('public'))
+ (SELECT count(*) FROM pg_type WHERE typnamespace = to_regnamespace('public'))
+ (SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql')
+ (SELECT count(*) FROM pg_event_trigger)
+ (SELECT count(*) FROM pg_publication)
+ (SELECT count(*) FROM pg_largeobject_metadata)
+ (SELECT count(*) FROM pg_db_role_setting
    WHERE setdatabase = (SELECT oid FROM pg_database
                          WHERE datname = current_database()));
"""


def slots_root() -> Path:
    """The lease directory: :data:`SLOTS_DIR_ENV` if set, else the host's."""
    # env-boundary: a test's private lease directory, set before it leases.
    raw = os.environ.get(SLOTS_DIR_ENV, "")
    return Path(raw) if raw else DEFAULT_SLOTS_ROOT


def host_tag(root: Path) -> str:
    """Six hex digits naming this host's pool on a shared PostgreSQL server."""
    ident = f"{socket.gethostname()}\0{root.resolve()}".encode()
    return f"{zlib.crc32(ident):08x}"[:6]


def slot_db_name(tag: str, index: int) -> str:
    """The database behind lease ``index`` of the pool tagged ``tag``."""
    return f"hd_slot_{tag}_{index}"


@dataclass(slots=True)
class SlotLease:
    """One held slot. The open, exclusively locked file IS the lease."""

    index: int
    name: str
    path: Path
    fd: int = -1

    @property
    def held(self) -> bool:
        return self.fd >= 0

    def release(self) -> None:
        """Give the slot back. Closing the descriptor drops the lock."""
        if self.fd < 0:
            return
        os.close(self.fd)
        self.fd = -1


@dataclass(frozen=True, slots=True)
class SlotHolder:
    """What a lease file says about a slot, for reports."""

    index: int
    name: str
    leased: bool
    note: str


@dataclass(slots=True)
class SlotPool:
    """The host's slots: lease files under ``root``, databases tagged ``tag``."""

    root: Path
    tag: str = field(default="")

    def __post_init__(self) -> None:
        if not self.tag:
            self.tag = host_tag(self.root)

    @classmethod
    def for_host(cls) -> SlotPool:
        return cls(slots_root())

    def lease_path(self, index: int) -> Path:
        return self.root / f"{index}.lock"

    def try_lease(self, index: int, *, stamp: bool = True) -> SlotLease | None:
        """Take slot ``index`` if nobody holds it; None when somebody does.

        ``stamp`` writes this process into the lease file; a probe that only
        asks whether the slot is free passes False and leaves the last
        holder's note as it was.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.lease_path(index)
        # Non-inheritable (PEP 446), so a server a test starts never holds the
        # lease past the run that took it.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        if stamp:
            os.ftruncate(fd, 0)
            since = time.strftime("%Y-%m-%dT%H:%M:%S")
            os.write(fd, f"pid={os.getpid()} since={since}\n".encode())
        return SlotLease(index, slot_db_name(self.tag, index), path, fd)

    def lease(self, count: int, *, start: int = 0) -> list[SlotLease]:
        """Lease ``count`` slots, the lowest free indices from ``start`` first.

        Lowest-first keeps the pool at the host's peak concurrent demand: a
        slot past it is only ever created when every lower one is held. A
        caller leasing one at a time passes the index after its last lease as
        ``start`` rather than re-probing slots it already holds.
        """
        leases: list[SlotLease] = []
        index = start
        while len(leases) < count:
            if index >= MAX_SLOTS:
                for lease in leases:
                    lease.release()
                raise RuntimeError(
                    f"no free test database slot below {MAX_SLOTS} in {self.root}: "
                    "that many runs are not in progress at once — a leak"
                )
            lease = self.try_lease(index)
            if lease is not None:
                leases.append(lease)
            index += 1
        return leases

    def holders(self) -> list[SlotHolder]:
        """Every lease file, and whether a live process holds it now."""
        if not self.root.is_dir():
            return []
        indices = sorted(
            int(path.stem)
            for path in self.root.glob("*.lock")
            if ascii_digits(path.stem)
        )
        found: list[SlotHolder] = []
        for index in indices:
            try:
                note = self.lease_path(index).read_text(encoding="utf-8").strip()
            except OSError:
                note = ""
            probe = self.try_lease(index, stamp=False)
            leased = probe is None
            if probe is not None:
                probe.release()
            found.append(SlotHolder(index, slot_db_name(self.tag, index), leased, note))
        return found


#: What a lease asks of a slot that already exists: end every connection left
#: in it (a lease means no live run uses it, so one there is a leftover server)
#: and count what a previous tenant left. The count is the last line.
PROBE_SQL: Final[str] = f"""\
SET client_min_messages = warning;
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
 WHERE datname = current_database() AND pid <> pg_backend_pid();
{RESIDUE_SQL}"""


class SlotState(StrEnum):
    """What preparing a leased slot found and did."""

    CREATED = "created"  # the database did not exist; created empty
    REUSED = "reused"  # existed and is empty (found so, or reset and verified)
    #: Existed and still holds a previous tenant's objects: its run died before
    #: releasing it, or the reset at release did not finish. Never handed out —
    #: the run leases another slot in its place and resets this one as it lets
    #: go, so the reset costs the teardown, never the run.
    DIRTY = "dirty"
    FAILED = "failed"  # the server could not be asked, refused, or stalled


@dataclass(frozen=True, slots=True)
class SlotReport:
    name: str
    state: SlotState
    residue: int = 0
    detail: str = ""
    #: Schema batches a reset completed (see :data:`RESET_SQL`).
    batches: int = 0
    #: True when a step wrote nothing for :data:`SLOT_STEP_STALL_S`.
    stalled: bool = False


@dataclass(frozen=True, slots=True)
class PsqlRun:
    """One psql session run under the no-progress bound."""

    returncode: int | None
    stalled: bool
    stdout: str
    stderr: str
    #: The last line psql wrote: the step it had reached.
    last: str
    quiet_s: float


def _application_name(database: str) -> str:
    """How a step's backend is found again to end it after a stall."""
    return f"hd-slot-step-{database}-{os.getpid()}"


def _end_stalled(proc: subprocess.Popen[bytes], application: str) -> None:
    """Stop a stalled psql, and the statement it left running on the server.

    The backend would notice the closed connection within its
    ``client_connection_check_interval`` when the script set one; it is ended
    by name as well, because a probe or createdb sets none.
    """
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    literal = application.replace("'", "''")
    # A failure to end the backend leaves it to its own lock_timeout; the
    # stall is reported either way.
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        subprocess.run(
            [
                "psql",
                "-X",
                "-Atc",
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                f"WHERE application_name = '{literal}'",
                "postgres",
            ],
            capture_output=True,
            text=True,
            timeout=SLOT_STEP_STALL_S,
            check=False,
        )


def _psql_watched(
    database: str,
    script: str,
    *,
    on_line: Callable[[str], None] | None = None,
    stall_s: float = SLOT_STEP_STALL_S,
) -> PsqlRun:
    """Run ``script`` in one psql session, stopping it only when it stalls.

    psql's output goes to an anonymous file whose growth is the progress: a
    script that keeps printing — a line per step, as :data:`RESET_SQL` does —
    runs as long as it keeps moving.
    """
    application = _application_name(database)
    out = scratch_file("slot_psql_out_")
    err = scratch_file("slot_psql_err_")
    try:
        # test-database-call: bounded by silence rather than a clock — watch()
        # stops the session once it has written nothing for ``stall_s``.
        proc = subprocess.Popen(
            ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=0", "-d", database],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=err,
            # env-boundary: the child's own environment plus the name its
            # backend carries, so a stalled step can be ended on the server.
            env={**os.environ, "PGAPPNAME": application},
        )
        assert proc.stdin is not None
        with proc.stdin:
            proc.stdin.write(script.encode())
        stream = ProgressStream(out.fileno())
        watched = watch(proc, stream, stall_s=stall_s, on_line=on_line)
        if watched.stalled:
            _end_stalled(proc, application)
        err.seek(0)
        return PsqlRun(
            returncode=watched.returncode,
            stalled=watched.stalled,
            stdout=stream.text(),
            stderr=err.read().decode("utf-8", "replace"),
            last=stream.last or stream.rest(),
            quiet_s=watched.quiet_s,
        )
    finally:
        out.close()
        err.close()


def _last_count(stdout: str) -> int | None:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    return int(lines[-1]) if lines and ascii_digits(lines[-1]) else None


def existing_slot_databases(tag: str) -> set[str]:
    """The slot databases of pool ``tag`` the server already has."""
    done = subprocess.run(
        [
            "psql",
            "-X",
            "-Atc",
            "SELECT datname FROM pg_database WHERE datname LIKE 'hd\\_slot\\_%'",
            "postgres",
        ],
        capture_output=True,
        text=True,
        timeout=SLOT_STEP_STALL_S,
        check=False,
    )
    names: set[str] = set()
    for line in done.stdout.splitlines():
        m = SLOT_DB_NAME_RE.match(line.strip())
        if m is not None and m.group(1) == tag:
            names.add(line.strip())
    return names


def residue(name: str) -> int:
    """How many tenant objects ``name`` still holds; -1 when it cannot say."""
    try:
        run = _psql_watched(name, RESIDUE_SQL)
    except subprocess.SubprocessError, OSError:
        return -1
    left = _last_count(run.stdout)
    return left if run.returncode == 0 and left is not None else -1


def probe_slot(name: str) -> SlotReport:
    """Whether an existing slot can be handed out as it is.

    Ends every connection left in it and counts what a previous tenant left:
    REUSED when nothing, DIRTY when something, FAILED when the server could not
    say. A lease never resets a slot on the run's critical path — a dirty one
    is set aside and reset at release, where its cost is the teardown's.
    """
    try:
        run = _psql_watched(name, PROBE_SQL)
    except (subprocess.SubprocessError, OSError) as exc:
        return SlotReport(name, SlotState.FAILED, -1, str(exc))
    if run.stalled:
        return SlotReport(
            name,
            SlotState.FAILED,
            -1,
            f"the probe wrote nothing for {run.quiet_s:.0f}s",
            stalled=True,
        )
    left = _last_count(run.stdout)
    if run.returncode != 0 or left is None:
        return SlotReport(
            name, SlotState.FAILED, -1, run.stderr.strip()[-500:] or "(no output)"
        )
    if left:
        return SlotReport(
            name, SlotState.DIRTY, left, f"{left} object(s) of a previous tenant"
        )
    return SlotReport(name, SlotState.REUSED)


def reset_slot(
    name: str, on_progress: Callable[[str, str], None] | None = None
) -> SlotReport:
    """Return ``name`` to the state of a freshly created database.

    ``on_progress(name, "k/n r")`` is called as each batch of schemas is
    dropped. The reset is bounded by silence, never by its total: a slot with
    thousands of schemas takes as long as its batches take, and one whose
    session stops writing for :data:`SLOT_STEP_STALL_S` is stopped and reported
    as stalled, with the step it was inside.
    """
    if SLOT_DB_NAME_RE.match(name) is None:
        raise ValueError(f"{name!r} is not a slot database; only a slot is reset")
    done_batches: list[str] = []

    def _line(line: str) -> None:
        if line.startswith(RESET_BATCH_MARK):
            batch = line[len(RESET_BATCH_MARK) :].strip()
            done_batches.append(batch)
            if on_progress is not None:
                on_progress(name, batch)

    try:
        run = _psql_watched(name, RESET_SQL, on_line=_line)
    except (subprocess.SubprocessError, OSError) as exc:
        return SlotReport(name, SlotState.FAILED, -1, str(exc))
    if run.stalled:
        return SlotReport(
            name,
            SlotState.FAILED,
            -1,
            f"no progress for {run.quiet_s:.0f}s after "
            f"{run.last or '(nothing written)'}; {len(done_batches)} schema "
            "batch(es) dropped before it",
            batches=len(done_batches),
            stalled=True,
        )
    left = residue(name)
    if left != 0 or RESET_DONE not in run.stdout:
        return SlotReport(
            name,
            SlotState.FAILED,
            left,
            run.stderr.strip()[-500:] or f"the reset stopped after {run.last!r}",
            batches=len(done_batches),
        )
    return SlotReport(name, SlotState.REUSED, batches=len(done_batches))


def pool_description(root: Path) -> str:
    """The comment a slot database carries: whose pool it belongs to.

    Read back by :func:`orphan_slot_databases`, so a pool whose lease directory
    is gone (a test's private pool, removed with its scratch directory) is
    recognised and reclaimed rather than kept forever.
    """
    return json.dumps({"host": socket.gethostname(), "root": str(root.resolve())})


def prepare_slot(pool: SlotPool, name: str, exists: bool) -> SlotReport:
    """Make a leased slot ready for a run: probe it, or create it empty."""
    if exists:
        return probe_slot(name)
    try:
        # WAL_LOG copies the template through WAL and forces no checkpoint;
        # FILE_COPY would force two. template0, never template1: a host may
        # have installed extensions into template1 (CI does), and a slot made
        # from it would start with objects the residue probe counts -- every
        # new slot "dirty" -- and a test's CREATE EXTENSION ... SCHEMA would
        # find the extension already installed elsewhere. template0 is exactly
        # what a reset leaves. The description names the pool.
        done = subprocess.run(
            [
                "createdb",
                "--strategy=wal_log",
                "--template=template0",
                name,
                pool_description(pool.root),
            ],
            capture_output=True,
            text=True,
            timeout=SLOT_STEP_STALL_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return SlotReport(name, SlotState.FAILED, -1, str(exc))
    if done.returncode != 0:
        if "already exists" in done.stderr:
            # It appeared since the catalogue was read; the lease makes it ours.
            return probe_slot(name)
        return SlotReport(name, SlotState.FAILED, -1, done.stderr.strip())
    return SlotReport(name, SlotState.CREATED)


@dataclass(frozen=True, slots=True)
class OrphanSlot:
    """A slot database whose pool no longer exists on this host."""

    name: str
    root: str


@dataclass(frozen=True, slots=True)
class PoolOwner:
    """The owner a slot database's description names."""

    host: str
    root: str

    @classmethod
    def parse(cls, raw: str) -> PoolOwner | None:
        """The owner in ``raw``, or None when it is not one this module wrote."""
        try:
            decoded = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(decoded, dict):
            return None
        host = decoded.get("host")
        root = decoded.get("root")
        if not isinstance(host, str) or not isinstance(root, str) or not root:
            return None
        return cls(host, root)


def orphan_slot_databases() -> list[OrphanSlot]:
    """Slot databases of THIS host whose lease directory is gone.

    A slot is only ever an orphan when its pool is: a live pool's slots are
    reused, never dropped. A slot another host made, or one with no readable
    description, is not this host's to judge and is left alone.
    """
    done = subprocess.run(
        [
            "psql",
            "-X",
            "-At",
            "-F",
            "\t",
            "-c",
            "SELECT datname, coalesce(shobj_description(oid, 'pg_database'), '') "
            "FROM pg_database WHERE datname LIKE 'hd\\_slot\\_%'",
            "postgres",
        ],
        capture_output=True,
        text=True,
        timeout=SLOT_STEP_STALL_S,
        check=False,
    )
    host = socket.gethostname()
    found: list[OrphanSlot] = []
    for line in done.stdout.splitlines():
        name, _, raw = line.partition("\t")
        if SLOT_DB_NAME_RE.match(name) is None:
            continue
        owner = PoolOwner.parse(raw)
        if owner is None or owner.host != host:
            continue
        if not Path(owner.root).is_dir():
            found.append(OrphanSlot(name, owner.root))
    return found
