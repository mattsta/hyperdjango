"""
Unified test runner for HyperDjango.

Usage:
    uv run hyper-test                    # Run all tests (milestones: ~90 min)
    uv run hyper-test --affected         # Run what the branch's change reaches, gently
    uv run hyper-test --affected=HEAD~3  # ...measured from a named revision
    uv run hyper-test --affected --no-cache  # ...without skipping unchanged passes
    uv run hyper-test --affected --list  # Print the selection and why; run nothing
    uv run hyper-test rest               # Run tests matching "rest"
    uv run hyper-test rest --gentle      # A targeted run at the gentle load limits
    uv run hyper-test rest serializers   # Multiple patterns
    uv run hyper-test --list             # List tests with classification
    uv run hyper-test --prune-dbs        # Drop orphaned test databases (dead pid, no connections); waits for a quiet host
    uv run hyper-test --scripts-only     # Only scripts/test_*.py
    uv run hyper-test --pytest-only      # Only tests/ pytest suites
    uv run hyper-test --serial           # Force sequential execution
    uv run hyper-test --fail-fast        # Stop at the first failed file: start nothing more, stop the rest
    uv run hyper-test --skip-exclusive   # Everything but the exclusive-lane files (machine measurements)
    uv run hyper-test --only-exclusive   # Only those, one at a time: CI runs them as their own stage
    uv run hyper-test --shard=2/3        # Part 2 of 3 of whatever else is selected: deterministic, balanced by file budget
    uv run hyper-test --no-log           # Skip the logs/test_runs/ session transcript
    uv run hyper-test --build=debug      # Run every child against the Debug native build
    uv run hyper-test --help             # Print this usage and exit

``--build=release|releasesafe|debug`` selects which installed native extension
every test child loads (see docs/architecture.md, "Native Build Modes"); build
it first with ``uv run hyper-build --debug`` / ``--safe``. It defaults to
whatever HYPER_NATIVE_BUILD already says, and to the production build when
nothing does. ReleaseFast compiles Zig's bounds, overflow and
illegal-behaviour checks OUT, so a run under it says nothing about them; Debug
keeps all of them and a violation becomes a panic with a stack trace instead of
silent corruption. The mode is on the summary line and in the run's ``.json``
(``run.native_build``), because "the suite passed" means different things under
the two. The RUNNER process itself keeps whatever build it imported at startup
— it is the harness, not the subject; the children are what run under the mode.

``--affected [BASE]`` is the iteration run. It selects the test files the
change since BASE reaches — through their transitive imports (module-top and
PEP 810 ``lazy`` imports alike), the services an e2e file starts by name, the
files a tree-scanning gate declares it scans (``# hyper-test-scans:``), and a
changed template or SQL file's owning package; a change under ``zig/`` reaches
every file that imports the native extension, which is nearly all of them.
BASE is ``--affected=<rev>`` or ``--affected <rev>`` (when the word names a
commit); by default the merge-base of ``next`` and HEAD off the trunk, and
``HEAD~1`` on it — plus every uncommitted and untracked change. A selected file
whose inputs (its closure's contents, the native extension, the interpreter,
the HYPER_*/PG* environment) equal those of its last pass is skipped as
unchanged; ``--no-cache`` runs it anyway. Every run records its passes in
``.hyper/test-pass-cache.json``; only ``--affected`` reads them to skip, and a
failure never enters the cache. The selection, each file's reason and the
skipped files are in the transcript and in the run's ``.json``
(``run.affected``); see hyperdjango/testkit/affected.py.

``--affected`` and ``--gentle`` run GENTLY: a file starts only while the load
average is under HYPER_TEST_GENTLE_MAX_LOAD_PER_CORE (1.0) per core rather
than the full run's 3.0, and this run's database and end-to-end files hold at
most HYPER_TEST_GENTLE_LANE_FRACTION (0.5) of those lanes — the classes that
open PostgreSQL backends. A full run's throughput defaults are unchanged.

Flags are validated before anything runs: an unknown ``--flag`` prints the
usage and exits 2 rather than being silently dropped and launching the full
suite (a typo'd or unsupported flag must never cost a multi-minute run).

Every test child runs under a hard resident ceiling — HYPER_TEST_MAX_RSS_MB,
4096 by default — enforced by the same half-second subtree sampler that records
each file's peak. A file past it has its process group killed and counts as
failed, with the peak and the ceiling in the summary and the run's .json. A
file that genuinely needs more declares `# hyper-test-max-rss-mb: N`, capped at
half the host's memory.

Script tests are discovered in the repository's ``scripts/`` unless
HYPER_TEST_SCRIPTS_DIR names another directory. The runner's own tests use that
to drive a nested run over stub files they write into a private scratch
directory: a stub written into ``scripts/`` would be read, half-written or
rule-breaking, by every tree-scanning gate running beside it. Git decides which
files in the root are tests when the root lives in a work tree that does not
ignore it; a root outside any work tree, or one git ignores, was named
explicitly, so every ``test_*.py`` in it is a test. Children always run from
the project root, wherever their file lives.

Classifies each scripts/test_*.py by its declared `# hyper-test: <kind>`
marker (unit/db_isolated/db_django/db_shared/e2e). A file with no marker is a
loud error — the runner never guesses a kind from file content.
Each DB test — and each e2e test — gets its own tables, isolated from every
other file's. That isolation is a SCHEMA inside the run's single database,
reached through a `search_path` on the locator, because a schema costs a few
catalogue rows while a database costs a physical copy of the template
catalogue. A file that needs a whole database — one depending on
LISTEN/NOTIFY, on a catalogue query about a name other files also create, or on
CREATE DATABASE itself — declares `# hyper-test-isolation: database`. An e2e
file opts out of isolation entirely with `# hyper-test-db: shared`, or joins a
multi-file group with `# hyper-test-db: group:<name>`. A file that needs a
SECOND store declares `# hyper-test-databases: <alias>[,<alias>]` and reads each
back with `testkit.isolated_database_url(alias=...)`; those are databases, and
like everything else are provisioned in the runner's own batch, so a test never
issues CREATE DATABASE from inside its own budget.

Every database the runner hands out — the run database and each whole-database
target — is a SLOT leased from a host-wide pool (`hd_slot_<tag>_<n>`, lease
files under ~/.hyper-test-slots, see hyperdjango/testkit/dbslots.py): found
empty (or created) before any file runs — a slot a previous tenant left objects
in is set aside and replaced, and a slot that cannot be made ready refuses the
run by name — reset by dropping its schemas in bounded batches when the run
releases it, and never dropped, because every DROP DATABASE forces a
server-wide checkpoint that stalls every other run's files. The only drops left are databases tests made
for themselves and orphans of dead runs, done by the outermost run after its
last file and only while no other run holds the host lock.
All independent tests run concurrently via asyncio subprocess scheduling.
Ctrl-C kills all child processes and resets and releases the run's slots.

Every run writes three artifacts beside each other in ``logs/test_runs/``:

    <stamp>_<slug>.log             the session transcript (terminal mirror)
    <stamp>_<slug>.subprocess.log  every test file's raw stdout + stderr
    <stamp>_<slug>.json            the machine-readable summary and index

The session log's path is printed on the first and last lines of every run, and
all three are named at the end. A file that FAILED, crashed or timed out also
gets its own ``logs/test_runs/subprocess/<file>.log`` — the per-file path
anybody diagnosing a failure opens — while a file that passed has any such log
from an earlier run removed. Passing files are in the run transcript only: the
``.json`` records each file's byte offset and length within it, so a reader or
a CI job seeks straight to one file's output. Filing seven hundred per-file
logs every run, dozens of runs a day, is a filesystem-event source with no
upside, and on macOS fseventsd accumulates every one of them without bound.
"""

import asyncio
import atexit
import contextlib
import datetime as _dt
import difflib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, TextIO
from urllib.parse import quote

from hyperdjango._native_variant import (
    BUILD_ENV_VAR,
    VARIANT_OPTIMIZE_MODES,
    requested_variant,
)
from hyperdjango.conf import env_flag, search_path_url
from hyperdjango.digits import ascii_digits
from hyperdjango.immortal_compat import immortal
from hyperdjango.logging import logger
from hyperdjango.poolprobe import POOL_PROBE_ENV
from hyperdjango.procsignal import (
    kill_descendants,
    kill_owned_tree,
    process_alive,
    read_process_snapshot,
    take_stop_signals,
)
from hyperdjango.testkit.affected import AffectedError
from hyperdjango.testkit.budgetcredit import BUDGET_CREDIT_ENV, read_budget_credit
from hyperdjango.testkit.dbrelease import DropLedger, drop_now
from hyperdjango.testkit.dbslots import (
    SlotLease,
    SlotPool,
    SlotReport,
    SlotState,
    existing_slot_databases,
    orphan_slot_databases,
    prepare_slot,
    reset_slot,
)
from hyperdjango.testkit.e2e import PortBand, choose_port_band, reserved_port_bases
from hyperdjango.testkit.hangreport import (
    HANG_MARKER,
    DatabaseSnapshot,
    client_pool_snapshot,
    database_snapshot,
    hang_excerpt,
    make_pool_probe_dir,
    native_stacks,
)
from hyperdjango.testkit.hostlanes import (
    CLASSES as LANE_CLASSES,
)
from hyperdjango.testkit.hostlanes import (
    GENTLE_CLASSES,
    GENTLE_LANE_FRACTION_ENV,
    LaneHold,
    LanePool,
    LaneStats,
    RunnerIdentity,
    acquire_whole_host,
    gentle_cap,
    gentle_lane_fraction,
    host_lane_widths,
    lanes_root,
    read_holders,
    release_whole_host,
)
from hyperdjango.testkit.hostlanes import (
    HELD_ENV as LANE_HELD_ENV,
)
from hyperdjango.testkit.hostlock import HostLock
from hyperdjango.testkit.loadadmission import (
    GENTLE_MAX_LOAD_PER_CORE_ENV,
    LoadAdmission,
    gentle_max_load_per_core,
    usable_cores,
)
from hyperdjango.testkit.memory import (
    ADMISSION_POLL_S,
    MAX_RSS_ENV,
    MIN_MAX_RSS_MB,
    RUN_BUDGET_ENV,
    MemoryAdmission,
    ProcessTree,
    RssSampler,
    RunBudget,
    load_peak_history,
    read_host_memory,
    resolve_max_rss_mb,
)
from hyperdjango.testkit.memory import (
    RUN_BUDGET_FLOOR_MB as RUN_BUDGET_FLOOR_MB_DEFAULT,
)
from hyperdjango.testkit.naming import (
    SCRATCH_ROOT,
    SCRIPTS_DIR_ENV,
    TEST_DB_NAME_RE,
    e2e_schema_name,
    runner_schema_name,
    scratch_owner_pid,
)
from hyperdjango.testkit.passcache import PassCache
from hyperdjango.testkit.selection import (
    AffectedArgs,
    Candidate,
    RunSelection,
    candidate_path,
    parse_affected_args,
    pass_cache_path,
    recording_enabled,
)
from hyperdjango.testkit.stallwatch import scratch_path
from hyperdjango.threadstart import ContextIsolatingExecutor
lazy from hyperdjango.clock import local_now

# ── Per-run session logging ───────────────────────────────────────────────
#
# Every `hyper-test` invocation AUTOMATICALLY writes a full mirror of its
# stdout + stderr to `logs/test_runs/<timestamp>_<slug>.log`. This lets
# operators and AI assistants (a) see live output, (b) inspect the full
# transcript after the run without manually `tee`-ing every invocation,
# and (c) have a durable artifact per run for CI debugging.
#
# The log filename is printed to stdout at the START of every run so
# follow-up inspection always knows where to look:
#
#     uv run hyper-test rest admin
#     → Session log: logs/test_runs/20260411_153045_rest_admin.log
#     ...
#
# Rules:
#  - NEVER pipe or tee `hyper-test` output manually. Just run it and
#    read the printed log path after.
#  - The log captures the complete session: classification output,
#    per-file results, failures, diagnostics, summary — everything.
#  - Log files are never rotated or deleted by the runner; clean up
#    `logs/test_runs/` periodically if you care about disk.


@dataclass(slots=True)
class _LogTee:
    """Minimal tee writer: every `.write()` fans out to N streams.

    Used to mirror stdout / stderr to a per-session log file while
    still flowing to the terminal. Flushed eagerly so the log file
    reflects the live state of the run (useful when a test hangs).

    `isatty()` returns False so the logging layer does not try to
    emit ANSI color codes into the log file.
    """

    _streams: tuple

    def write(self, data: str) -> int:
        n = 0
        for stream in self._streams:
            try:
                n = stream.write(data)
                stream.flush()
            # blind-except: one broken stream (closed pipe, full disk) must not kill tee'd output to the other streams.
            except Exception:
                # One broken stream must not kill output to the others.
                pass
        return n

    def flush(self) -> None:
        for stream in self._streams:
            with contextlib.suppress(Exception):
                stream.flush()

    def isatty(self) -> bool:
        return False


# ── The run transcript ────────────────────────────────────────────────────
#
# Every test file's full stdout and stderr is kept — a native fatal fault
# produces no Python output at all, so a summary line without the raw streams
# says nothing about why a file died. What changed is WHERE it is kept.
#
# It used to be one file per test, written for every file whether it passed or
# not: roughly seven hundred opens, truncates and writes per run, repeated
# dozens of times a day across as many checkouts. The bytes are trivial; the
# filesystem EVENTS are not. On macOS every one of them is recorded by
# fseventsd, which has no bound on what it accumulates, and the runner is one
# of the loudest event sources on a developer's machine (see the
# `performance/fseventsd` doctor check, which watches the consequence).
#
# So the output goes into ONE append-only transcript per run, and the per-file
# path is materialised for exactly the files a reader opens: the ones that
# failed, crashed or timed out. That keeps the contract anybody relies on —
# "the per-file transcript with the traceback is
# logs/test_runs/subprocess/<file>.log" — true where it is used, and stops
# paying for it where it is not. A file that passes has any stale log from an
# earlier run removed, so the directory always describes the latest run rather
# than the union of every run since the last cleanup.
#
# The transcript is indexed by byte offset in the run's `.json` summary, so a
# reader (or CI) can seek straight to one file's output without scanning.


#: The transcript's encoding, fixed rather than inherited from the locale: the
#: index it publishes is in BYTES, so what a byte means cannot depend on the
#: environment the run happened to start in.
_TRANSCRIPT_ENCODING = "utf-8"

#: Write buffer for the transcript. Large enough that a whole file's output is
#: usually one syscall; the append flushes afterwards, so the buffering never
#: costs a reader anything.
_TRANSCRIPT_BUFFER_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class TranscriptSlice:
    """Where one file's output lives inside the run transcript, in bytes."""

    offset: int
    length: int


@dataclass(slots=True)
class RunTranscript:
    """Every subprocess's full output, appended into one file per run.

    Writes happen from the asyncio event loop only, between a child's exit and
    the next await, so one file's write cannot interleave with another's —
    which is what makes the recorded offsets trustworthy.

    The position is counted here, in encoded bytes, rather than read back from
    the stream. ``TextIOWrapper.tell()`` returns an opaque cookie that is only
    incidentally a byte count, and an index published as "seek here and read
    this many bytes" has to mean exactly that to a reader opening the file in
    binary.
    """

    path: Path | None = None
    handle: TextIO | None = None
    position: int = 0
    slices: dict[str, TranscriptSlice] = field(default_factory=dict)

    def open(self, path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # newline="" so nothing is translated on the way out and the byte
            # count computed here is the byte count on disk.
            #
            # BLOCK-buffered, not line-buffered, and flushed once per append.
            # A line-buffered text stream issues a write syscall at every
            # newline, and this stream is written in whole-file blobs running
            # to thousands of lines — from the asyncio event loop, where each
            # of those syscalls blocks every other file's scheduling and the
            # background database provisioning alongside it.
            self.handle = path.open(
                "w",
                buffering=_TRANSCRIPT_BUFFER_BYTES,
                encoding=_TRANSCRIPT_ENCODING,
                newline="",
            )
            self.path = path
            self.position = 0
        # blind-except: the transcript is a diagnostic artifact; if it cannot be
        # opened the run still has to produce results and per-file failure logs.
        except Exception:
            self.handle = None
            self.path = None

    def append(self, name: str, blob: str) -> None:
        """Record one file's output and remember where it went."""
        if self.handle is None:
            return
        try:
            self.handle.write(blob)
            # One flush per FILE, so a run that is still going (or one that is
            # killed) leaves a transcript holding every file that has finished.
            self.handle.flush()
        # blind-except: a full disk or closed handle must not lose the result
        # the run already computed.
        except Exception:
            return
        written = len(blob.encode(_TRANSCRIPT_ENCODING))
        self.slices[name] = TranscriptSlice(offset=self.position, length=written)
        self.position += written

    def slice_for(self, name: str) -> TranscriptSlice | None:
        return self.slices.get(name)

    def close(self) -> None:
        if self.handle is None:
            return
        with contextlib.suppress(Exception):
            self.handle.close()
        self.handle = None


#: The transcript for the run in progress. Installed by ``main`` when a session
#: log is being written, and inert (every append a no-op) otherwise, which is
#: what ``--no-log`` asks for.
_transcript = RunTranscript()


def _derive_session_slug(args: list[str]) -> str:
    """Derive a filesystem-safe slug for the session log filename.

    Examples:
      []                   → "all"
      ["--list"]           → "list"
      ["rest"]             → "rest"
      ["rest", "admin"]    → "rest_admin"
      ["rest", "--serial"] → "rest_serial"
    """
    cleaned: list[str] = []
    for a in args:
        token = a.lstrip("-").strip()
        if not token:
            continue
        # Keep only [a-zA-Z0-9_] to avoid path injection / weirdness.
        safe = re.sub(r"[^a-zA-Z0-9_]+", "_", token).strip("_")
        if safe:
            cleaned.append(safe)
    if not cleaned:
        return "all"
    slug = "_".join(cleaned)
    # Cap length — very long slugs are unhelpful filenames.
    return slug[:80]


def _open_session_log(args: list[str]) -> tuple[Path, object]:
    """Create and open the per-session log file.

    Returns (path, file handle). The caller is responsible for
    installing a `_LogTee` over sys.stdout / sys.stderr.
    """
    # Anchor at the project root (same convention as the rest of the
    # test runner machinery).
    project_dir = Path(__file__).parent.parent
    logs_dir = project_dir / "logs" / "test_runs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    timestamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _derive_session_slug(args)
    # Two runs of one checkout with the same arguments started in the same
    # second — a detector starting several nested runs at once, or two shells
    # — would otherwise open ONE path, and the transcript, the per-file index
    # and the run summary of one would be the other's. The name is claimed
    # exclusively; a run that loses the second takes its pid too.
    log_path = logs_dir / f"{timestamp}_{slug}.log"
    try:
        log_file = log_path.open("x", buffering=1)  # noqa: SIM115 — returned to caller; line-buffered
    except FileExistsError:
        log_path = logs_dir / f"{timestamp}_{slug}_{os.getpid()}.log"
        log_file = log_path.open("x", buffering=1)  # noqa: SIM115 — returned to caller; line-buffered
    return log_path, log_file


# Per-test timeouts. E2E tests need more time: they start servers, seed data,
# and run HTTP/WebSocket checks which compete for CPU/DB under parallel load.
# Per-file ceilings. Under parallel CPU contention with 24+ test
# workers running simultaneously (free-threaded Python 3.14t), heavy
# Hypothesis fuzz suites and large RBAC CRUD tests legitimately take
# 90+ seconds even after example-count halving — the OS scheduler is
# the bottleneck, not the test logic. Lifted from 90 → 180 so the
# ceiling never trips on a test that would otherwise pass; serial
# runs are unaffected because fast tests still finish fast.
TEST_TIMEOUT_SECONDS = 180
E2E_TIMEOUT_SECONDS = 240

#: Multiplies every file's time budget, declared or default: a host slower or
#: busier than the developer machine the budgets were measured on (CI's
#: four-core runners: a 37 s property test ran past the 180 s default there)
#: scales them all at once instead of one file per CI run. A decimal >= 1.
TIMEOUT_SCALE_ENV = "HYPER_TEST_TIMEOUT_SCALE"


def scaled_timeout(budget_s: int) -> int:
    """``budget_s`` times TIMEOUT_SCALE_ENV (1 when unset or not a decimal
    >= 1, so the scale only ever lengthens a budget)."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(TIMEOUT_SCALE_ENV, "").strip()
    try:
        scale = float(raw) if raw else 1.0
    except ValueError:
        scale = 1.0
    return int(budget_s * scale) if scale >= 1.0 else budget_s


# Concurrency cap for files marked `# hyper-test-concurrency: low`. Such files
# acquire this dedicated semaphore INSTEAD of their kind's semaphore, so a
# starvation-sensitive stress file runs against at most this many peers
# regardless of how wide its kind is otherwise scheduled.
LOW_CONCURRENCY_LIMIT = 2
# Accepted values for the `# hyper-test-concurrency:` marker. `low` caps a
# starvation-sensitive file to LOW_CONCURRENCY_LIMIT peers; `exclusive` gives
# the file the MACHINE — it runs before the parallel fleet exists, one at a
# time, because it measures scaling and a measurement taken while other files
# compete for the same cores samples the OS scheduler, not the code.
_CONCURRENCY_LOW = "low"
_CONCURRENCY_EXCLUSIVE = "exclusive"
_VALID_CONCURRENCY = frozenset({_CONCURRENCY_LOW, _CONCURRENCY_EXCLUSIVE})

# ── E2E database model ────────────────────────────────────────────────────
#
# Every `# hyper-test: e2e` file gets its OWN database by default — created
# empty, dropped when the run ends — exactly like `db_isolated`. An e2e file
# boots a real app server that creates its own tables (and usually seeds them),
# so two files sharing one database race on DDL: one drops `hyper_groups` while
# the other's /login is mid-flight, or two `CREATE TABLE`s collide on
# `pg_type_typname_nsp_index`. Isolation is the default precisely because those
# failures are invisible until the scheduler happens to co-run the two files.
#
# The default is overridden ONLY by an explicit declaration:
#
#   # hyper-test-db: isolated        — the default, stated explicitly
#   # hyper-test-db: group:<name>    — share ONE fresh database with every
#                                      other file declaring the same group
#                                      (files in a group are serialized)
#   # hyper-test-db: shared          — the ambient developer database, for a
#                                      file that must observe what another
#                                      process put there; all such files are
#                                      serialized against each other
#
# A companion service launched BY an e2e file is not an exception: it is a
# subprocess of that file and inherits the file's database through the
# environment (see hyperdjango/testkit/e2e.py), so it already shares correctly.
_DB_MODE_ISOLATED = "isolated"
_DB_MODE_SHARED = "shared"
_DB_GROUP_PREFIX = "group:"
# The app_db value that means "no per-file database; use the ambient one".
_SHARED_APP_DB = "shared"

# ── Database or schema: what "its own" means ──────────────────────────────
#
# A file that owns its tables does NOT need to own a database. PostgreSQL gives
# two levels of separation and they cost wildly different amounts: a SCHEMA is a
# few catalogue rows, while a DATABASE is a physical copy of the whole template
# catalogue — around three hundred files on PostgreSQL 18. Minting one per file
# is what makes this runner the largest filesystem-event source on a developer's
# machine, measured at 135,347 file creations across 341 databases in one full
# run, three quarters of it template copying before a single test wrote a row —
# now 47,405 across 49, with 295 schemas doing the work the databases did.
#
# So the default is a schema: the run provisions ONE database and gives each
# file a schema inside it, reached through a `search_path` on the locator, which
# the native driver applies as a connection STARTUP parameter so it holds for
# every connection of the pool (see hyperdjango/conf.py and hyperdjango/database.py). Unqualified DDL
# and queries then resolve inside the file's own schema exactly as they resolved
# inside its own database, and two files' identically-named tables are two
# tables.
#
# A file declares `# hyper-test-isolation: database` when a SCHEMA is not
# enough, and that is a real category rather than an escape hatch. Separation by
# schema is separation of NAMESPACES; everything PostgreSQL scopes to a database
# stays shared. In practice:
#
#   - LISTEN/NOTIFY channels are database-wide, so two files listening on the
#     same channel name would hear each other.
#   - The catalogue is database-wide, so a file asking `information_schema` or
#     `pg_tables` about a table name that other files also create sees every
#     copy, not its own.
#   - Anything reading `pg_stat_activity`, `pg_database` or `pg_prepared_
#     statements` for "this database" is counting the whole run.
#   - A file testing CREATE DATABASE itself, or a Django connection that resolves
#     through PGDATABASE without a search path.
#   - Catalogue churn is database-wide. Every DDL commit's invalidations reach
#     every backend connected to the same database, and the catalogue it writes
#     is shared, so a file that drops and recreates a table family over and over
#     pays for every other file's DDL in the run database and makes them pay for
#     its own. Measured with 24 concurrent copies of such a file: 45-61 s in one
#     database, 25 s in a database each.
#
# Those files keep a database of their own and cost what they always cost.
_ISOLATION_DATABASE = "database"
_ISOLATION_SCHEMA = "schema"
_VALID_ISOLATION = frozenset({_ISOLATION_DATABASE, _ISOLATION_SCHEMA})


@dataclass(frozen=True, slots=True)
class DbTarget:
    """Where one test file's tables live: a database, or a schema inside one.

    ``schema`` empty means the file owns ``database`` outright, which is what
    every file used to get. Otherwise ``database`` is the run's single database
    and the file owns ``schema`` inside it.
    """

    database: str
    schema: str = ""

    @property
    def key(self) -> str:
        """Identity for provisioning bookkeeping — what a file waits on."""
        return f"{self.database}.{self.schema}" if self.schema else self.database

    @property
    def search_path(self) -> str:
        """The schema path this target's connections resolve names in.

        `public` follows the file's own schema so the extensions the run installs
        once in the shared database (pgvector, pg_trgm) resolve for every file,
        while everything the file CREATEs lands in its own schema — PostgreSQL
        creates in the FIRST entry of the path.
        """
        return f"{self.schema},public" if self.schema else ""

    @property
    def url(self) -> str:
        """The locator a test subprocess is handed.

        In libpq's spelling, so the ONE string works for every client a test
        reaches for: the native driver, a Django connection, and a `psql` a test
        shells out to holding `DATABASE_URL`. A locator in this framework's own
        `?search_path=` spelling would be refused by the last two as an unknown
        URI query parameter.
        """
        base = (
            f"postgres://{_DB_AUTH}{_DB_HOST_PORT}/{self.database}"
            f"?options={quote(_TEST_SESSION_OPTIONS, safe='')}"
        )
        return search_path_url(base, self.search_path)

    @property
    def pg_options(self) -> str:
        """The same schema for a libpq client given no locator at all.

        A subprocess reading `PGDATABASE` rather than a URL — Django's usual
        shape, and `psql -d` — gets the schema from `PGOPTIONS`. Setting both
        keeps every client in one subprocess looking at the same tables, instead
        of the answer depending on which library asked.
        """
        schema = f" -csearch_path={self.search_path}" if self.schema else ""
        return f"{_TEST_SESSION_OPTIONS}{schema}"


# Every session a test opens commits without waiting for its WAL flush. A
# test asserts what a commit makes visible, never that it survives a crash of
# the server, and a full suite's own checkpoints are what make the flush
# slow: one ran 443 s (161 s of it syncing the 51,930 relation files the
# slot databases hold), every commit waited behind it, and a peered chat
# that takes 17-480 ms on a quiet host outlasted the harness's guard. A
# session setting, carried by the locator (and PGOPTIONS) the runner hands a
# test, so it leaves nothing on the slot for the reset's residue check to
# count and reaches the native driver, Django and psql alike.
_TEST_SESSION_OPTIONS = "-csynchronous_commit=off"

# How hard to push `createdb`. PostgreSQL copies a template for every CREATE
# DATABASE and largely serializes them, so twenty in flight do not finish
# twenty times sooner — they all sit in the same queue, each burning the SAME
# per-call clock, and on a busy cluster they time out together (observed as 60
# of 212 databases never created, and every test that wanted one failing at
# connect). A small number in flight keeps the queue moving and lets each call
# finish, and the timeout is generous because provisioning is not a test: a
# slow creation should be waited out, never abandoned.
_CREATEDB_WORKERS = 4
_CREATEDB_TIMEOUT_S = 180

# ── Database connection boundary ──────────────────────────────────────────

# Sanctioned env boundary: test tooling. The runner reads PG*/HYPER_TEST_* to
# configure its OWN behavior (which DB to spin per-suite databases in, CI
# presets, log toggles) and injects env into the test subprocesses it spawns —
# it is not the framework's runtime config path. Allowlisted in
# scripts/check_no_os_environ.py.
_DB_USER = os.environ.get("PGUSER") or os.environ.get("USER", "postgres")
_DB_PASSWORD = os.environ.get("PGPASSWORD", "")
_DB_HOST = os.environ.get("PGHOST", "localhost")
_DB_PORT = os.environ.get("PGPORT", "")
# Percent-encoded: every driver that reads these URLs decodes their userinfo.
_DB_AUTH = (
    f"{quote(_DB_USER, safe='')}:{quote(_DB_PASSWORD, safe='')}@"
    if _DB_PASSWORD
    else f"{quote(_DB_USER, safe='')}@"
)
_DB_HOST_PORT = f"{_DB_HOST}:{_DB_PORT}" if _DB_PORT else _DB_HOST

# The directory every test child runs from, whichever root its file came from.
_PROJECT_DIR = Path(__file__).resolve().parent.parent


def scripts_root(project_dir: Path) -> Path:
    """The directory this run discovers its script tests in: the repository's
    ``scripts/``, or the directory ``SCRIPTS_DIR_ENV`` names — where the
    runner's own tests keep the stub files they drive a nested run over."""
    # env-boundary: the runner's own discovery root, set by the test tooling
    # that drives a nested run over stub files; not framework configuration.
    raw = os.environ.get(SCRIPTS_DIR_ENV, "").strip()
    return Path(raw).resolve() if raw else project_dir / "scripts"


def _choose_port_band(project_dir: Path) -> PortBand | None:
    """The run's one port band, exported before any child starts.

    Every file reads its server ports from ``e2e_helper.TEST_PORTS``, which
    shifts them by ``HYPER_TEST_PORT_OFFSET``; deciding the offset here and
    exporting it means every file and nested runner uses the same band, and
    a band a foreign server sits in is stepped over once instead of failing
    file by file. None when the suite has no ``e2e_helper.py`` (the runner's
    own stub suites).
    """
    helper = scripts_root(project_dir) / "e2e_helper.py"
    if not helper.is_file():
        return None
    band = choose_port_band(reserved_port_bases(helper))
    os.environ["HYPER_TEST_PORT_OFFSET"] = str(band.offset)
    return band


# The fixed server ports every e2e test binds (scripts/e2e_helper.TEST_PORTS
# plus bench harness ports all live here).
_TEST_PORT_RANGE = (18000, 19999)


# The runner's names for the shared hang evidence (see testkit.hangreport).
_HANG_MARKER = HANG_MARKER
_hang_excerpt = hang_excerpt


def _lock_snapshot(client_pids: Sequence[int] = ()) -> DatabaseSnapshot:
    """What this run's databases were doing when a file timed out.

    Lock waiters and their blockers, every client backend stuck in one
    non-idle state past the threshold — including connections still starting
    up, which a client blocked in a pool open is waiting on — and every
    connection of ``client_pids`` (the stopped file and what it started),
    whatever its state. A server that could not be asked says so. See
    :mod:`hyperdjango.testkit.hangreport`.
    """
    return database_snapshot(client_pids=client_pids)


def _warn_ephemeral_port_overlap() -> None:
    """Suite preflight: fail LOUDLY (as a warning) when the kernel's ephemeral
    port range covers the fixed test-server ports without reserving them.

    Benchmark tuning widens `ip_local_port_range` to `1024 65535` for
    load-generator port capacity; on such a box the kernel hands out
    18xxx/19xxx as ephemeral SOURCE ports for the suite's own outbound
    connections (HTTP clients, DB connects), and e2e servers then randomly
    fail to bind with EADDRINUSE — a nondeterministic set of files failing
    every parallel run, invisible on dev machines whose stock range
    (32768-60999) never overlaps. `ip_local_reserved_ports` is the designed
    fix: reserved ports are skipped for ephemeral allocation but stay
    explicitly bindable."""
    if platform.system() != "Linux":
        return
    try:
        lo_s, hi_s = Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()
        reserved = (
            Path("/proc/sys/net/ipv4/ip_local_reserved_ports").read_text().strip()
        )
    except OSError, ValueError:
        return
    t_lo, t_hi = _TEST_PORT_RANGE
    if int(hi_s) < t_lo or int(lo_s) > t_hi:
        return  # ephemeral range does not touch the test ports
    # Accept any reservation that names the test range's bounds; the common
    # correct value is exactly "18000-19999".
    if reserved and f"{t_lo}-{t_hi}" in reserved:
        return
    logger.warning(
        "ip_local_port_range ({lo}-{hi}) covers the fixed test-server ports "
        "({tlo}-{thi}) and ip_local_reserved_ports does not reserve them — "
        "e2e servers WILL randomly fail to bind under parallel load. Fix:\n"
        "    sudo sysctl -w net.ipv4.ip_local_reserved_ports={tlo}-{thi}\n"
        "(and persist it next to the range override in /etc/sysctl.d/)",
        lo=lo_s,
        hi=hi_s,
        tlo=t_lo,
        thi=t_hi,
    )


# ── Extra databases ───────────────────────────────────────────────────────
#
# A few tests need a SECOND database alongside their own — a replica, a tenant,
# an analytics store — to observe something that only exists when two databases
# differ. Creating it inside the test is where that goes wrong: a test's
# `CREATE DATABASE` is issued while the runner's own provisioning batch is
# running, so it joins the back of a queue hundreds of creations long and takes
# the file's whole budget to get to the front. One such file was the slowest in
# the suite at 114 seconds, of which its own assertions were a few.
#
# `# hyper-test-databases: <alias>[,<alias>]` asks the runner for them instead.
# They are minted with the same names, created in the same batch, waited on the
# same way, and dropped by the same cleanup as every other database the run
# makes — so they cost what the file's own database costs, which is nothing
# extra on the critical path, and a killed run leaves them prunable.
#
# Each alias reaches the test as a pair of environment variables, and
# `hyperdjango.testkit.isolated_database_url(alias=...)` is how a test reads
# them.
_EXTRA_DB_ENV_NAME = "HYPER_TEST_DB_"
_EXTRA_DB_ENV_URL = "HYPER_TEST_DB_URL_"

#: Kinds that are given a database of their own, and may therefore ask for more.
_DB_OWNING_KINDS = frozenset({"db_isolated", "db_django", "e2e"})

#: An alias is a Python-ish identifier: it becomes part of an environment
#: variable name and part of a PostgreSQL identifier.
_DB_ALIAS_RE = immortal(re.compile(r"^[a-z][a-z0-9_]*\Z"))


@dataclass
class TestMeta:
    path: Path
    kind: str  # unit, db_isolated, db_django, db_shared, e2e
    port: int
    app_db: str = ""  # e2e: which app database (for serialization)
    #: Aliases from `# hyper-test-databases:`, each getting its own database.
    extra_dbs: tuple[str, ...] = ()
    #: `# hyper-test-isolation: database` when a schema is not enough. Empty
    #: means the default for the kind — a schema for the kinds that get one.
    isolation: str = ""
    #: Resident ceiling this file declared with `# hyper-test-max-rss-mb: N`.
    #: Zero means the run's default. Resolved against the host in _run_file.
    max_rss_mb: int = 0
    timeout_seconds: int = (
        0  # per-file override from `# hyper-test-timeout: N`; 0 = category default
    )
    concurrency: str = (
        ""  # "low" from `# hyper-test-concurrency: low`; "" = kind default
    )
    flaky_reason: str = (
        ""  # non-empty from `# hyper-test-flaky: <reason>`; enables one retry
    )
    #: From ``# hyper-test-opt-in: <word>``: a measurement (a soak, a long
    #: drill) that runs only when a pattern names it exactly — never in a full
    #: run, never selected by a substring of its name. See
    #: :func:`script_selected`.
    opt_in: str = ""


def script_selected(stem: str, opt_in: str, patterns: list[str]) -> bool:
    """Whether a script the patterns matched by substring is run.

    A file without an opt-in marker: yes. An opt-in file (``# hyper-test-opt-in:
    <word>``, the scripts' twin of a pytest file's opt-in marker): only when a
    pattern is its name exactly, with or without the ``test_`` prefix — so
    ``hyper-test hyperpager`` runs every HyperPager test but not a ten-minute
    soak whose name contains the word, and ``hyper-test hyperpager_soak`` runs
    the soak."""
    if not opt_in:
        return True
    return stem in patterns or stem.removeprefix("test_") in patterns


@dataclass
class TestResult:
    name: str
    passed: int = 0
    failed: int = 0
    total: int = 0
    elapsed_ms: float = 0.0
    error: str = ""
    exit_code: int = 0
    output_log: str = ""  # path to per-subprocess output file
    retries: int = 0  # 1 if a flaky-marked file was rerun (see `# hyper-test-flaky`)
    # True when the file exited 0 but printed no parseable pass/fail counts —
    # it is tallied as ONE passed unit (the file) instead of vanishing behind
    # a "?" row, and listed at the end as a testkit-migration candidate.
    uncounted: bool = False
    # Peak resident megabytes this file's whole process subtree reached, as
    # sampled while it ran. Zero for a file that finished inside one sampling
    # interval, which is also the only case where the number would not matter.
    peak_rss_mb: float = 0.0
    # Snapshots that covered this file while it ran. Zero means the peak above
    # was never measured — the file began and ended between two ticks — which
    # is a different statement from a peak of zero, and reading one as the
    # other is how a working sampler gets reported as broken.
    rss_samples: int = 0
    # True when the runner killed this file for outgrowing its ceiling.
    killed_rss: bool = False
    # Why it was killed: "ceiling" (its own resident ceiling) or "run budget"
    # (the live total of every file in flight passed the run's budget and it
    # was the heaviest); empty when it was not.
    killed_reason: str = ""
    # The resident ceiling it ran under, in megabytes.
    rss_limit_mb: int = 0
    # The host lane the file ran in ("db/3", "host" for a file that took the
    # whole host, "unit/local" inside a nested run), the wall-clock interval
    # the lane was held (epoch seconds), and how long the file waited for it.
    # The interval is what the host's lane count bounds: across every runner
    # on the host, no more intervals of one class overlap than it has lanes.
    lane: str = ""
    lane_held_from: float = 0.0
    lane_held_to: float = 0.0
    lane_wait_s: float = 0.0


# ── Classification ────────────────────────────────────────────────────────


_VALID_KINDS = frozenset({"unit", "db_isolated", "db_django", "db_shared", "e2e"})
# Markers users have written that we treat as aliases for canonical
# kinds. `pure` is an older synonym for `unit` (no DB, no server) so we
# honor it. Adding new aliases here is preferred over breaking existing
# test files.
_KIND_ALIASES = frozendict(
    {
        "pure": "unit",
    }
)


def classify_test(test_path: Path) -> TestMeta:
    content = test_path.read_text(errors="replace")
    test_name = test_path.stem

    # Optional per-file timeout override, independent of the kind marker:
    # `# hyper-test-timeout: N` (seconds). For a genuinely long-running file
    # (e.g. reconnect/backoff suites that stretch under CI CPU starvation) so it
    # gets more budget than the category default instead of false-timing-out.
    tmo_m = re.search(r"^[ \t]*#\s*hyper-test-timeout:\s*(\d+)", content, re.MULTILINE)
    file_timeout = int(tmo_m.group(1)) if tmo_m else 0

    # Optional concurrency cap: `# hyper-test-concurrency: low|exclusive`. Any
    # other value is a typo that would otherwise be silently ignored and let a
    # starvation-sensitive stress file run at full width, so we fail loudly
    # (same philosophy as an invalid kind marker).
    conc_m = re.search(
        r"^[ \t]*#\s*hyper-test-concurrency:\s*(\w+)", content, re.MULTILINE
    )
    concurrency = ""
    if conc_m:
        conc_value = conc_m.group(1)
        if conc_value not in _VALID_CONCURRENCY:
            raise ValueError(
                f"{test_path.name}: invalid '# hyper-test-concurrency: "
                f"{conc_value}' marker — must be one of "
                f"{sorted(_VALID_CONCURRENCY)}"
            )
        concurrency = conc_value

    # Optional flaky quarantine: `# hyper-test-flaky: <reason>`. A non-empty
    # reason is mandatory so the marker documents WHY the file is quarantined;
    # an empty/whitespace reason fails loudly rather than silently arming a
    # retry for an undocumented reason. The reason is captured on the marker's
    # own line only — `[^\n]*` never crosses the newline, so an empty reason
    # can't silently absorb the following source line.
    flaky_m = re.search(r"^[ \t]*#\s*hyper-test-flaky:([^\n]*)", content, re.MULTILINE)
    flaky_reason = ""
    if flaky_m:
        reason = flaky_m.group(1).strip()
        if not reason:
            raise ValueError(
                f"{test_path.name}: '# hyper-test-flaky:' marker requires a "
                f"non-empty reason"
            )
        flaky_reason = reason

    # Optional resident ceiling: `# hyper-test-max-rss-mb: N`. A file that
    # legitimately needs more than the run's default says so here rather than
    # being killed for it; the number is still capped against the host, because
    # a declaration states what a test needs and is not permission to take the
    # machine. Anchored to the start of a line for the same reason the database
    # marker is: a file describing the marker must not be declaring one.
    rss_m = re.search(
        r"^[ \t]*#\s*hyper-test-max-rss-mb:\s*(\d+)", content, re.MULTILINE
    )
    max_rss_mb = int(rss_m.group(1)) if rss_m else 0
    if rss_m and max_rss_mb < MIN_MAX_RSS_MB:
        raise ValueError(
            f"{test_path.name}: '# hyper-test-max-rss-mb: {max_rss_mb}' is below "
            f"the {MIN_MAX_RSS_MB} MB floor — a ceiling small enough to kill an "
            f"ordinary file makes the guard the thing that breaks the suite"
        )

    # Optional extra databases: `# hyper-test-databases: replica,analytics`.
    # Each alias gets a database of its own from the runner's own batch, so a
    # test that needs two databases never issues CREATE DATABASE itself and
    # never queues behind the provisioning of the whole run.
    # Anchored to the start of a line: a marker is a line, and a file that
    # DESCRIBES the marker in prose ("declare it with `# hyper-test-databases:
    # replica`") must not be read as declaring one — the first such sentence
    # otherwise became an alias made of the rest of the sentence.
    extra_m = re.search(
        r"^[ \t]*#\s*hyper-test-databases:([^\n]*)", content, re.MULTILINE
    )
    extra_dbs: tuple[str, ...] = ()
    if extra_m:
        aliases = [a.strip().lower() for a in extra_m.group(1).split(",") if a.strip()]
        if not aliases:
            raise ValueError(
                f"{test_path.name}: '# hyper-test-databases:' marker requires at "
                f"least one alias (e.g. 'replica')"
            )
        for alias in aliases:
            if _DB_ALIAS_RE.match(alias) is None:
                raise ValueError(
                    f"{test_path.name}: invalid database alias {alias!r} in "
                    f"'# hyper-test-databases:' — an alias must start with a "
                    f"letter and hold only lowercase letters, digits and "
                    f"underscores (it becomes an environment variable name)"
                )
        if len(set(aliases)) != len(aliases):
            raise ValueError(
                f"{test_path.name}: '# hyper-test-databases: "
                f"{extra_m.group(1).strip()}' repeats an alias — each names one "
                f"database and a repeat would silently ask for one fewer"
            )
        extra_dbs = tuple(aliases)

    # Optional isolation level: `# hyper-test-isolation: database|schema`. A
    # file gets a schema inside the run's one database by default; declaring
    # `database` says a schema is not enough, which is true whenever the file
    # depends on something PostgreSQL scopes to a DATABASE rather than to a
    # namespace — LISTEN/NOTIFY, a catalogue query about a table name other
    # files also create, pg_stat_activity, or CREATE DATABASE itself.
    # Anchored to the start of a line for the same reason the database marker
    # is: a file that DESCRIBES the marker in prose must not be declaring one.
    iso_m = re.search(
        r"^[ \t]*#\s*hyper-test-isolation:\s*(\w+)", content, re.MULTILINE
    )
    isolation = ""
    if iso_m:
        iso_value = iso_m.group(1)
        if iso_value not in _VALID_ISOLATION:
            raise ValueError(
                f"{test_path.name}: invalid '# hyper-test-isolation: "
                f"{iso_value}' marker — must be one of {sorted(_VALID_ISOLATION)}"
            )
        isolation = iso_value

    # Optional opt-in: `# hyper-test-opt-in: <word>` — the file is a
    # measurement that runs only when named exactly (see script_selected).
    # Anchored to the start of a line like every other marker; the word must
    # be an identifier, so a typo or prose is refused rather than read.
    opt_m = re.search(
        r"^[ \t]*#\s*hyper-test-opt-in:[ \t]*(\S*)", content, re.MULTILINE
    )
    opt_in = ""
    if opt_m:
        if not opt_m.group(1).isidentifier():
            raise ValueError(
                f"{test_path.name}: invalid '# hyper-test-opt-in: "
                f"{opt_m.group(1)}' marker — must be one word naming what the "
                f"file measures (e.g. 'soak')"
            )
        opt_in = opt_m.group(1)

    def _meta(kind: str, port: int = 0, app_db: str = "") -> TestMeta:
        if isolation and kind not in _DB_OWNING_KINDS:
            # A kind given no database of its own has no isolation to choose,
            # so the marker would silently do nothing. Say so instead.
            raise ValueError(
                f"{test_path.name}: '# hyper-test-isolation:' applies only to "
                f"kinds {sorted(_DB_OWNING_KINDS)} — kind {kind!r} is given no "
                f"database of its own"
            )
        if extra_dbs and kind not in _DB_OWNING_KINDS:
            # A kind with no database of its own has nothing to hang extra
            # databases off, and would silently get none. Say so instead.
            raise ValueError(
                f"{test_path.name}: '# hyper-test-databases:' applies only to "
                f"kinds {sorted(_DB_OWNING_KINDS)} — kind {kind!r} is given no "
                f"database of its own"
            )
        if kind == "db_shared" and concurrency == _CONCURRENCY_LOW:
            # The shared-DB lane is SERIAL (width 1) by design; letting `low`
            # substitute its width-2 semaphore would WIDEN that lane and race
            # shared-DB tests against each other. Reject the combination
            # rather than silently picking one marker over the other.
            raise ValueError(
                f"{test_path.name}: '# hyper-test-concurrency: low' cannot be "
                f"combined with kind 'db_shared' — the shared-DB lane is "
                f"already serial, which is stricter than 'low'"
            )
        return TestMeta(
            path=test_path,
            kind=kind,
            port=port,
            app_db=app_db,
            timeout_seconds=file_timeout,
            concurrency=concurrency,
            flaky_reason=flaky_reason,
            extra_dbs=extra_dbs,
            isolation=isolation,
            max_rss_mb=max_rss_mb,
            opt_in=opt_in,
        )

    # The declared classification marker is the ONLY source of a file's kind:
    # # hyper-test: unit|db_isolated|db_django|db_shared|e2e (aliases resolved).
    # Anchored to the start of a line, like every other marker read here: a
    # marker is a comment line, and a file that quotes the marker in prose is
    # describing the convention, not declaring a kind.
    override_m = re.search(r"^[ \t]*#\s*hyper-test:\s*(\w+)", content, re.MULTILINE)
    if not override_m:
        # No content heuristics: a file's kind is never guessed from what it
        # imports or calls. Every scripts/test_*.py must declare its kind so it
        # is scheduled into the right resource lane — an unmarked file would
        # otherwise silently land in the wrong lane and race in CI. The
        # scripts/check_test_markers.py gate enforces this; fail loudly here so
        # the same rule holds for any caller that reaches classify_test.
        raise ValueError(
            f"{test_path.name}: no '# hyper-test: <kind>' marker — every "
            f"scripts/test_*.py must declare its kind (one of "
            f"{sorted(_VALID_KINDS)} or an alias in {sorted(_KIND_ALIASES)}). "
            f"Add a '# hyper-test: <kind>' line, or run "
            f"`uv run python scripts/check_test_markers.py --fix`."
        )

    kind = override_m.group(1)
    kind = _KIND_ALIASES.get(kind, kind)
    if kind not in _VALID_KINDS:
        # Reject typos and unknown values rather than falling through to the
        # default `sem_unit` semaphore: an unrecognized marker like
        # `# hyper-test: db` would otherwise run with high parallelism on the
        # shared DB and deadlock against other shared-DB tests. Fail the test
        # classification loudly so the developer fixes the marker instead of
        # silently racing in CI.
        raise ValueError(
            f"{test_path.name}: invalid '# hyper-test: {kind}' marker — "
            f"must be one of {sorted(_VALID_KINDS)} or an alias in "
            f"{sorted(_KIND_ALIASES)}"
        )
    # Optional e2e database declaration: `# hyper-test-db: isolated|shared|
    # group:<name>`. Meaningful only for e2e — every other kind's database is
    # already decided by its kind, so a marker there would silently do nothing.
    db_m = re.search(r"^[ \t]*#\s*hyper-test-db:\s*(\S+)", content, re.MULTILINE)
    db_mode = db_m.group(1) if db_m else ""
    if db_mode:
        if kind != "e2e":
            raise ValueError(
                f"{test_path.name}: '# hyper-test-db: {db_mode}' applies only to "
                f"kind 'e2e' — kind '{kind}' already determines its database"
            )
        valid = db_mode in (_DB_MODE_ISOLATED, _DB_MODE_SHARED) or (
            db_mode.startswith(_DB_GROUP_PREFIX)
            and db_mode[len(_DB_GROUP_PREFIX) :].strip()
        )
        if not valid:
            raise ValueError(
                f"{test_path.name}: invalid '# hyper-test-db: {db_mode}' marker — "
                f"must be '{_DB_MODE_ISOLATED}', '{_DB_MODE_SHARED}', or "
                f"'{_DB_GROUP_PREFIX}<name>'"
            )

    if kind == "e2e":
        return _meta("e2e", _extract_port(content), e2e_db_group(db_mode, test_name))
    return _meta(kind)


def _extract_port(content: str) -> int:
    m = re.search(r"port\s*=\s*(\d{4,5})", content)
    return int(m.group(1)) if m else 0


def e2e_db_group(db_mode: str, test_name: str) -> str:
    """The database group an e2e file belongs to.

    ``"isolated:<tag>"`` means the group owns a fresh database of its own,
    created empty before the run and dropped after; files inside one group are
    serialized so they never race on DDL. ``"shared"`` means the ambient
    developer database, with every such file serialized against the others.

    With no declaration the group is the file itself — one database per e2e
    file. Nothing is inferred from the file's contents: a database assignment
    guessed from which service name happens to appear in a string is exactly
    how unrelated suites end up dropping each other's tables.
    """
    if db_mode == _DB_MODE_SHARED:
        return _SHARED_APP_DB
    if db_mode.startswith(_DB_GROUP_PREFIX):
        return f"isolated:{db_mode[len(_DB_GROUP_PREFIX) :].strip()}"
    return f"isolated:{test_name}"


# ── Database lifecycle ────────────────────────────────────────────────────
#
# What a run's databases cost, reported rather than assumed.
#
# Every `CREATE DATABASE` copies a template, and a template is not small: on
# PostgreSQL 18 a freshly created, empty database is about three hundred files
# and seven and a half megabytes. A full run of this suite provisions one
# database per db_isolated file, one per db_django file and one per isolated
# e2e group — measured at 332 of them — so the run creates and then unlinks on
# the order of a hundred thousand files before a single test has written a row.
# That is three quarters of everything the run touches under the data
# directory, and it is why the runner is the largest filesystem-event source on
# a developer's machine (the perf/fseventsd doctor check watches what that
# accumulates into).
#
# The number was previously invisible: the batch logged how long it took, never
# how much it made, so the first anyone knew of the volume was a host running
# out of swap. It is now on the run summary and in the run's .json, where it
# can be watched and trended like any other cost.
#
# Reducing it had one answer and several non-answers. A template database
# holding the framework schema makes it WORSE, measurably: the catalogue copy is
# unchanged and every clone additionally carries the template's own relations,
# which for the framework's RBAC and session tables is 87 files on top of 300 —
# 1.12x MORE file creations across a full run, because the per-file DDL a
# template removes (a median of 15 files per database) is far less than the
# template adds to all of them. Leasing databases and resetting them between
# tenants was first set aside for its contamination surface; it is now how
# every database is provisioned (below), with the surface closed by a reset that
# drops everything a tenant can leave and a residue count that refuses a slot
# that did not come back empty.
#
# The lever that worked is creating fewer databases by not needing one: a SCHEMA
# per file inside a single database, which the native driver can now reach
# because it accepts a `search_path` STARTUP parameter (hyperdjango/conf.py)
# and therefore applies it to every connection of a pool, not to whichever one a
# post-connect `SET` happened to land on. Measured across a full run on the
# reference machine: 135,347 file creations from 341 databases before, 47,405
# from 49 databases and 295 schemas after.
#
# There is an arithmetic floor and it is worth stating, because the next reader
# will otherwise re-derive it. Roughly 300 of the ~397 files a database costs are
# the template catalogue and the remaining ~97 are the file's own tables and
# indexes, which schemas do not remove. Sending EVERY file to a schema would
# therefore still leave ~33,000 creations — a ceiling of about 4x on this metric,
# no matter what else is done to the databases.

# Where the databases come from: a host-wide pool of LEASED slots
# (hyperdjango/testkit/dbslots.py), never a database made and dropped per run.
# Every `DROP DATABASE` forces a server-wide checkpoint, and several runs on one
# host (the orchestrator and agents in worktrees) used to end together and drop
# their `hd_run_<pid>` and per-file databases at once: a lock snapshot caught
# eight such drops 65-71 s in IPC:CheckpointStart with eleven more queued, and
# every file still running on the server stalled behind them. A slot is leased
# by holding a lock on its lease file, reset by dropping its schemas (no
# checkpoint), and released — the kernel releases it for a run that dies — so
# in steady state a run creates nothing and drops nothing.
# scripts/bench_drop_database_checkpoint.py is the measurement.

#: This host's pool; the lease directory can be moved with HYPER_TEST_SLOTS_DIR.
_slot_pool = SlotPool.for_host()

#: The slots this run holds, released (after a reset) at teardown.
_leases: list[SlotLease] = []

#: Every slot this run leased, kept past the release for the run's .json.
_run_slot_names: list[str] = []


def _lease_database() -> str:
    """Lease one slot for this run and return its database name."""
    start = _leases[-1].index + 1 if _leases else 0
    lease = _slot_pool.lease(1, start=start)[0]
    _leases.append(lease)
    _run_slot_names.append(lease.name)
    return lease.name


@dataclass(slots=True)
class ProvisioningReport:
    """How much a run made, how long it took, and what became of it.

    Databases and schemas are counted separately because they cost separately:
    a database is a copy of the template catalogue, a schema is a catalogue row.
    Reading the two numbers together is how a reader sees whether the run is
    paying for isolation it does not need. ``created`` is the number of slot
    databases the pool had to grow by; in steady state it is zero and every
    database is ``reused``.
    """

    requested: int = 0
    created: int = 0
    reused: int = 0
    failed: int = 0
    #: Slots found holding a previous tenant's objects at the lease: kept, not
    #: used, reset at release; another slot served in each one's place.
    set_aside: int = 0
    elapsed_s: float = 0.0
    #: Slots reset (schemas dropped, no checkpoint) as the run released them.
    reset_at_release: int = 0
    #: Slots whose release-time reset left residue; the next lease retries.
    reset_failed: int = 0
    #: Databases DROPPED at teardown: names tests released into the ledger and
    #: orphans of dead runs, dropped only while this run was alone on the host.
    dropped: int = 0
    #: Names released into the ledger but left on the server because another
    #: run was in progress; they are orphans the next quiet teardown reclaims.
    left_for_quiet: int = 0
    schemas_requested: int = 0
    schemas_created: int = 0

    def summary(self) -> str:
        line = (
            f"Databases: {self.created + self.reused}/{self.requested} leased "
            f"({self.reused} reused, {self.created} created) in "
            f"{self.elapsed_s:.1f}s, {self.reset_at_release} reset at release, "
            f"{self.dropped} dropped"
        )
        if self.set_aside:
            line += f", {self.set_aside} found dirty and set aside"
        if self.left_for_quiet:
            line += f", {self.left_for_quiet} left for a quiet host"
        if self.failed:
            line += f", {self.failed} FAILED"
        if self.reset_failed:
            line += f", {self.reset_failed} reset FAILED"
        if self.schemas_requested:
            line += (
                f"; schemas: {self.schemas_created}/{self.schemas_requested} "
                f"in the run database"
            )
        return line


#: The report for the run in progress.
_provisioning = ProvisioningReport()

#: The deferred-drop ledger this run OWNS — set only on the outermost run, the
#: one process that drops databases, and only once every file has finished and
#: no other run is in progress on the host. A nested run finds the outer run's
#: ledger in its environment instead and never opens one. See
#: hyperdjango/testkit/dbrelease.py.
_run_ledger: DropLedger | None = None


def _map_parallel[T, R](
    fn: Callable[[T], R], items: list[T], *, max_workers: int = 20
) -> list[R]:
    """Apply ``fn`` across ``items`` in threads — or in this thread, at exit.

    Database teardown is registered with ``atexit`` as a backstop, and by the
    time those handlers run the interpreter has already told the thread pools
    to stop: submitting to a ``ThreadPoolExecutor`` then raises
    ``RuntimeError: cannot schedule new futures after interpreter shutdown``,
    which printed a traceback over the tail of the session log after the
    results had already been reported. The teardown is fine to do serially — a
    handful of slot resets with nothing left to overlap them with — so in that
    state the same work runs in the calling thread.

    The ``RuntimeError`` is caught as well as predicted, because the executor's
    shutdown flag is set by a thread-shutdown hook whose position relative to
    ``sys.is_finalizing()`` is not something to rely on.
    """
    if not items:
        return []
    if sys.is_finalizing():
        return [fn(item) for item in items]
    try:
        with ContextIsolatingExecutor(max_workers=max_workers) as pool:
            return list(pool.map(fn, items))
    except RuntimeError:
        return [fn(item) for item in items]


@dataclass(slots=True)
class SlotReadiness:
    """What making a run's leased slots ready found, before any file runs."""

    #: Each slot the targets were assigned → the ready slot serving in its
    #: place: itself, or the slot leased because it was dirty.
    serving: dict[str, str] = field(default_factory=dict)
    #: The final report of every slot that serves.
    ready: list[SlotReport] = field(default_factory=list)
    #: Slots found holding a previous tenant's objects. Still leased, never
    #: handed out, and reset when the run releases them.
    set_aside: list[SlotReport] = field(default_factory=list)
    #: Slots that could not be made ready. Any one of them refuses the run.
    failed: list[SlotReport] = field(default_factory=list)


class RunRefused(RuntimeError):
    """A database the run was to use could not be made ready.

    Raised before any file starts: a run database that is not ready must never
    be used — a slot whose reset stopped half way has no ``public`` schema, and
    every file then fails with "no schema has been selected to create in"
    instead of the one line that says what was wrong.
    """

    def __init__(self, failed: list[SlotReport]) -> None:
        self.failed = failed
        lines = [
            f"Refusing the run: {len(failed)} test database slot(s) could not "
            "be made ready, and a database that is not ready is never used. "
            "No file ran."
        ]
        for report in failed:
            left = f" ({report.residue} object(s) left)" if report.residue > 0 else ""
            lines.append(f"  - {report.name}{left}: {report.detail or '(no detail)'}")
        lines.append("  Diagnose the PostgreSQL environment: uv run hyper db doctor")
        super().__init__("\n".join(lines))


def _ready_slots(names: list[str], existing: set[str]) -> SlotReadiness:
    """Make every leased slot ready — create it, or find it empty — in parallel.

    Runs before any file starts, so what it finds decides whether the run goes
    ahead. A slot that exists is PROBED, not reset: its connections are ended
    and what it holds is counted. An empty one serves as it is; a dirty one (a
    run that died before releasing it, a reset at release that did not finish)
    is set aside — kept leased, reset as the run releases it — and another slot
    is leased in its place, so a large leftover never lands on the run's
    critical path. A slot that cannot be created or asked is a failure, and a
    failure refuses the run (:class:`RunRefused`); the caller decides.
    """
    readiness = SlotReadiness()
    pending: dict[str, str] = {name: name for name in names}
    while pending:
        reports = _map_parallel(
            lambda name: prepare_slot(_slot_pool, name, name in existing),
            list(pending),
            max_workers=_CREATEDB_WORKERS,
        )
        replacements: dict[str, str] = {}
        for report in reports:
            original = pending[report.name]
            if report.state is SlotState.DIRTY:
                readiness.set_aside.append(report)
                replacements[_lease_database()] = original
            elif report.state is SlotState.FAILED:
                readiness.failed.append(report)
            else:
                readiness.serving[original] = report.name
                readiness.ready.append(report)
        pending = replacements
    return readiness


def _log_reset_progress(name: str, batch: str) -> None:
    """One line per batch of schemas a reset drops, so a long reset is seen
    moving rather than guessed at."""
    logger.info(
        "resetting {name}: dropped schema batch {batch}", name=name, batch=batch
    )


@dataclass(frozen=True, slots=True)
class SchemaProvision:
    """Which of the run database's schemas exist, and what refused the rest."""

    present: frozenset[str]
    #: What PostgreSQL (or the call) said when not every schema was made.
    detail: str = ""


def _prepare_run_database(db_name: str, schemas: list[str]) -> SchemaProvision:
    """Install the run database's extensions and create every file's schema.

    Both halves happen here, before any file connects, rather than inside the
    files themselves:

    * The EXTENSIONS go into ``public`` once, before any file connects, through
      ``hyper db extensions ensure`` — the command that already exists for this
      and reads the framework's own registry, rather than a second list here
      that would drift from it. (It is a subprocess and not an import because
      this module has to classify tests on a machine with no native extension
      built, and the registry's module reaches the driver.) A file's own
      ``CREATE EXTENSION IF NOT EXISTS vector`` — which ``hyper setup`` issues
      when a model has a vector field — would otherwise install it in whichever
      schema that file's search path names FIRST, its own, and the next file
      would not see the type. Installed once in ``public``, which every file's
      search path ends with, each file's statement is a no-op and the type
      resolves for all of them.

    * The SCHEMAS are created in one round trip because that is the whole point
      of the change: three hundred ``CREATE SCHEMA`` statements cost a few
      catalogue rows and finish in the time ONE ``CREATE DATABASE`` takes to
      copy a template.

    Returns which of the schemas exist afterwards, so the report counts what
    was made rather than what was asked for, and why any did not — a file whose
    schema is missing is not run (see ``_refused_result``).
    """
    ensured: subprocess.CompletedProcess[str] | None = None
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        # An extension whose binary this server does not ship fails here exactly
        # as it would have failed inside the file that needs it, and says so
        # there; the schemas behind it are not abandoned for it.
        ensured = subprocess.run(
            [
                "uv",
                "run",
                "hyper",
                "db",
                "extensions",
                "ensure",
                "--database",
                f"postgres://{_DB_AUTH}{_DB_HOST_PORT}/{db_name}",
            ],
            cwd=str(Path(__file__).parent.parent),
            capture_output=True,
            text=True,
            timeout=_CREATEDB_TIMEOUT_S,
            check=False,
        )
    # A run whose shared extensions are missing leaves the first file that
    # needs one to install it mid-run, racing every other file that does, and
    # a server without the binary fails each of them — so the outcome is said,
    # not swallowed: which extensions were refused, or the command's own last
    # words when it did not get as far as trying.
    if ensured is None or ensured.returncode != 0:
        refused = (
            [
                line.strip()
                for line in ensured.stdout.splitlines()
                if line.strip().startswith("✗")
            ]
            if ensured is not None
            else []
        )
        tail = (
            ensured.stderr.strip().splitlines()[-1:]
            if ensured is not None and ensured.stderr.strip()
            else ["(the command did not complete)"]
        )
        print(
            f"\n⚠ installing the shared extensions of {db_name}: "
            + ("; ".join(refused) if refused else " ".join(tail)),
            flush=True,
        )
    script = "".join(f"CREATE SCHEMA IF NOT EXISTS {s};\n" for s in schemas)
    # ON_ERROR_STOP=0: one schema that cannot be created is not a reason to
    # abandon the three hundred behind it in the same script; the count below
    # says how many are really there.
    try:
        made = subprocess.run(
            ["psql", "--quiet", "--no-psqlrc", "-v", "ON_ERROR_STOP=0", "-d", db_name],
            input=script,
            capture_output=True,
            text=True,
            timeout=_CREATEDB_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return SchemaProvision(frozenset(), f"creating the schemas of {db_name}: {exc}")
    # Count what is actually there. A schema that failed to be created must not
    # be reported as provisioned, and the file waiting on it must not run.
    try:
        probe = subprocess.run(
            [
                "psql",
                "--quiet",
                "--no-psqlrc",
                "-tAc",
                "select nspname from pg_namespace where nspname = any($$"
                + "{"
                + ",".join(schemas)
                + "}$$::text[])",
                "-d",
                db_name,
            ],
            capture_output=True,
            text=True,
            timeout=_CREATEDB_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return SchemaProvision(frozenset(), f"listing the schemas of {db_name}: {exc}")
    if probe.returncode != 0:
        return SchemaProvision(
            frozenset(),
            f"listing the schemas of {db_name}: {probe.stderr.strip()[-300:]}",
        )
    present = frozenset(
        line.strip() for line in probe.stdout.splitlines() if line.strip()
    )
    return SchemaProvision(present, made.stderr.strip()[-300:])


def _drop_dbs(names: list[str]) -> int:
    """Drop the named databases in parallel. Best-effort; returns how many went.

    Reached only by the outermost run, after its last file, while it holds the
    host lock exclusively (see ``_drop_when_host_is_quiet``). See
    ``_map_parallel`` for why this must survive being reached after
    interpreter shutdown has begun.
    """

    def _drop_one(name: str) -> bool:
        return drop_now(name, timeout_seconds=30)

    return sum(1 for ok in _map_parallel(_drop_one, names) if ok)


def _release_run_databases() -> None:
    """Reset every slot this run leased, give the leases back, settle drops.

    A slot is reset (every schema, extension and tenant object dropped — no
    checkpoint) before its lease is released, so the next run to lease it
    starts from an empty database at once; the next lease resets again
    regardless, which is what covers a run that died before this point. A
    lease is never kept past this call, and a process that dies without
    reaching it loses its leases to the kernel.

    The drops that remain are the names tests released into the ledger (files
    exercising CREATE DATABASE) and orphans of dead runs. Only the outermost
    run holds a ledger, and it drops them only when it is alone on the host
    (``_drop_when_host_is_quiet``). A nested run's tests hand their names to
    the OUTER ledger through the environment, so a nested run drops nothing.

    Called once from ``main`` on the normal path and again from the ``atexit``
    backstop; ``_leases`` is emptied and the ledger withdrawn on the way out,
    so the second call is a no-op unless the first never ran.
    """
    global _run_ledger
    leases = list(_leases)
    _leases.clear()
    if leases:
        reports = _map_parallel(
            lambda lease: reset_slot(lease.name, _log_reset_progress), leases
        )
        _provisioning.reset_at_release += sum(
            1 for r in reports if r.state is not SlotState.FAILED
        )
        for report in reports:
            if report.state is SlotState.FAILED:
                _provisioning.reset_failed += 1
                print(
                    f"⚠ resetting {report.name} left {report.residue} object(s): "
                    f"{report.detail or '(no detail)'} — the next lease resets it "
                    "again and refuses it if it still is not empty",
                    flush=True,
                )
        for lease in leases:
            lease.release()
    if _run_ledger is None:
        return
    _drop_when_host_is_quiet(_run_ledger.names())
    _run_ledger.close()
    _run_ledger = None


def _drop_when_host_is_quiet(names: list[str]) -> None:
    """Drop ``names`` and reap orphans — only if no other run is in progress.

    Every ``DROP DATABASE`` forces a server-wide checkpoint, and runs on one
    host share one server: a run dropping while another is mid-flight stalls
    every file of the other. So the drops wait for a moment the host lock can
    be taken exclusively — nobody else holds it, and nobody can start until
    this run exits. When that moment is not now, nothing is dropped: the names
    carry dead pids, so the next run that ends alone, or ``--prune-dbs`` (which
    waits for the host to be quiet), reclaims them with every other orphan.
    """
    if _host_lock is None or not _host_lock.try_exclusive():
        _provisioning.left_for_quiet += len(names)
        return
    _provisioning.dropped += _drop_dbs(names)
    _provisioning.dropped += reap_orphaned_test_dbs()


@dataclass(frozen=True, slots=True)
class PruneReport:
    """Outcome of `hyper-test --prune-dbs`."""

    candidates: int
    dropped: int
    kept_live_pid: int
    kept_connected: int
    failed: int
    scratch_removed: int = 0
    #: Orphans handed to a running suite's ledger instead of dropped: a prune
    #: invoked INSIDE a run must not drop mid-run (see _release_run_databases).
    deferred: int = 0


def reap_orphaned_test_dbs() -> int:
    """Drop test databases left behind by runs that are no longer alive.

    A test database a killed run leaves behind carries a dead pid; so does a
    name a run released but could not drop because another run was in
    progress. They are not free: every database is a copy of the template
    catalogue, and the cluster's catalogue work grows with their number.

    Delegates to :func:`prune_orphan_test_dbs`, which is the single
    implementation: it keeps a database whose owning pid is still alive OR that
    still has a connection. Returns the number of databases dropped.

    Called only by the outermost run at teardown, after every file has
    finished, and only while it holds the host lock exclusively — no other run
    is in progress — so the checkpoint each drop forces lands on nobody's files.
    """
    return prune_orphan_test_dbs(ledger=None).dropped


def prune_orphan_test_dbs(ledger: DropLedger | None) -> PruneReport:
    """Drop test databases whose owner is gone.

    A database a TEST creates carries the creating process id as its last name
    segment (`hd_x_{stem}_{pid}`, minted by `unique_db_name`), and so do the
    per-run names older runners made (`hd_run_{pid}`, `hd_t{idx}_{pid}`,
    `hd_e2e_{app}_{pid}`). Such a database is an orphan when that pid is no
    longer alive AND PostgreSQL reports no open connection to it; both
    conditions are checked so a runner in another worktree keeps its
    databases. The runner's own databases are leased slots and are not
    orphans while their pool exists; a slot whose pool's lease directory is
    gone is (`dbslots.orphan_slot_databases`). Drops run 20-wide, each bounded
    to 30 s, and a timed-out drop is reported rather than retried — the next
    prune gets it.

    The CLI takes the host lock exclusively before calling this (a prune is
    not a pattern run), so a manual prune waits for every run on the host to
    finish and its drops never land on one.

    With a ``ledger`` (the prune was invoked inside a running suite) nothing is
    dropped: the orphans are handed to the ledger and the run that owns it
    drops them after its last file, like every other drop inside a run.
    """
    listed = subprocess.run(
        [
            "psql",
            "-Atc",
            "select datname from pg_database where datname like 'hd_%'",
            "postgres",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    connected_raw = subprocess.run(
        [
            "psql",
            "-Atc",
            "select distinct datname from pg_stat_activity where datname like 'hd_%'",
            "postgres",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    connected = {
        line.strip() for line in connected_raw.stdout.splitlines() if line.strip()
    }

    to_drop: list[str] = []
    kept_live_pid = 0
    kept_connected = 0
    candidates = 0
    for line in listed.stdout.splitlines():
        name = line.strip()
        m = TEST_DB_NAME_RE.match(name)
        if m is None:
            continue
        candidates += 1
        if process_alive(int(m.group(1))):
            kept_live_pid += 1
            continue
        if name in connected:
            kept_connected += 1
            continue
        to_drop.append(name)
    # A slot is reused, never an orphan — unless its whole pool is gone (a
    # test's private lease directory, removed with its scratch directory).
    for orphan in orphan_slot_databases():
        candidates += 1
        if orphan.name in connected:
            kept_connected += 1
            continue
        to_drop.append(orphan.name)

    if ledger is not None:
        # An orphan slot is not recorded: the ledger carries pid-named names
        # only, and the outer run's quiet-host reap finds orphan slots afresh.
        for name in to_drop:
            if TEST_DB_NAME_RE.match(name) is not None:
                ledger.record(name)
        return PruneReport(
            candidates=candidates,
            dropped=0,
            kept_live_pid=kept_live_pid,
            kept_connected=kept_connected,
            failed=0,
            deferred=len(to_drop),
        )

    def _drop_one(name: str) -> bool:
        return drop_now(name, timeout_seconds=30)

    results = _map_parallel(_drop_one, to_drop)
    failed = sum(1 for ok in results if not ok)

    return PruneReport(
        candidates=candidates,
        dropped=len(to_drop) - failed,
        kept_live_pid=kept_live_pid,
        kept_connected=kept_connected,
        failed=failed,
    )


def prune_orphan_scratch_dirs() -> int:
    """Delete per-process scratch directories whose owning process is gone.

    The filesystem half of the same discipline: a test's on-disk fixtures
    live in a directory named after the process that made them, so a run
    killed mid-test leaves one behind. It is reclaimed here rather than by a
    human noticing, and a directory belonging to a live run is never touched.
    """
    if not SCRATCH_ROOT.is_dir():
        return 0
    removed = 0
    for entry in sorted(SCRATCH_ROOT.iterdir()):
        if not entry.is_dir():
            continue
        pid = scratch_owner_pid(entry.name)
        if pid is None or process_alive(pid):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    return removed


# ── Subprocess execution ──────────────────────────────────────────────────

_active_procs: set[asyncio.subprocess.Process] = set()

# What the lane costs and what it is allowed to cost. The sampler follows every
# running file's whole process subtree — an e2e file's memory is mostly in the
# native server it spawned, not in the Python process the runner started — and
# the admission policy holds the next start back while the host is short,
# learning the size of a file of THIS suite from the peaks the sampler reports.
_rss_sampler = RssSampler()
_admission = MemoryAdmission()
# The CPU half of admission: a file waits to start while the host's run
# queue is over its limit (see testkit.loadadmission).
_load_admission = LoadAdmission()
_budget = RunBudget(limit_mb=RUN_BUDGET_FLOOR_MB_DEFAULT)
_defaults_used: tuple[int, int, int] = (0, 0, 0)
_host_lock: HostLock | None = None

# The host's lanes (see testkit.hostlanes). Every file holds one while it
# runs; every runner on the host draws from the same pool, so the widths bound
# the host, not this run. `_lane_root` is None when this run's pools are local
# (a nested run inside its parent's lane, or the host lock opted out).
_lane_stats = LaneStats()
_lane_pools: dict[str, LanePool] = {}
_lane_root: list[Path | None] = [None]
# What every OTHER runner's files hold resident right now, read from the
# lanes they hold at each sampling tick; and the host's peak of the two added.
_foreign_live_mb: list[float] = [0.0]
_host_peak_live_mb: list[float] = [0.0]


def _host_live_total_mb() -> float:
    """What every file on the host holds right now: this run's and the rest."""
    return _rss_sampler.live_total_mb() + _foreign_live_mb[0]


def _whole_host_pools() -> list[LanePool]:
    """Every class, the exclusive one first (see acquire_whole_host)."""
    return [_lane_pools[name] for name in LANE_CLASSES if name in _lane_pools]


def _measure_foreign_live(tree: ProcessTree) -> float:
    """What the files other runners hold lanes for weigh in ``tree``. Threaded.

    Read from the lanes, not from a list anybody keeps: a lane is held exactly
    while its file runs, and names the test process it runs. Pure: it reads
    the lane files and the snapshot and returns a number, so the event-loop
    thread alone writes the totals (the sampler's dicts are resized by that
    thread as files start and end, and are never iterated from this one).
    """
    root = _lane_root[0]
    if root is None:
        return 0.0
    own = os.getpid()
    holders = read_holders(
        root,
        [(name, pool.width) for name, pool in _lane_pools.items()],
        skip_pid=own,
    )
    return sum(
        tree.subtree_mb(h.child_pid)
        for h in holders
        if h.runner_pid != own and h.child_pid > 0
    )


# ── The hard ceiling ──────────────────────────────────────────────────────
#
# Admission decides whether a file STARTS. Nothing decided what a running file
# was allowed to GROW to, and one that grows without bound takes the host with
# it: a single fuzz file was observed holding twenty gigabytes, by which point
# the machine is swapping and the kernel is choosing something to reap — as
# likely PostgreSQL as the test.
#
# The sampler is the enforcement, on every platform. It walks each file's
# process subtree every half second to record its peak, compares that peak
# against the file's RESIDENT ceiling and reports a breach; the runner kills
# the file's process tree by the owned-signal rule and the file counts as
# failed, with the peak and the ceiling in the summary and the run's .json.
#
# There is no kernel limit at spawn. RLIMIT_DATA was one on Linux, and it
# cannot be made to mean "resident": Linux charges it with VIRTUAL private
# writable memory -- every thread's stack (16 MiB per native worker), every
# allocator heap a thread reserves, every TLS block. The platform's servers
# are thread-heavy by design: a 560-worker server resident in under a gigabyte
# reserves well past the host's physical memory, and under any such limit it
# died at thread start ('cannot allocate memory for thread-local data') on the
# first Linux CI runs -- first at the ceiling, then even at the host's size.
# A file that wants the kernel to refuse its own runaway input caps ITSELF
# relative to where it stands (testkit.memory.cap_own_data).

#: Children the sampler may need to kill, by the name it tracks them under.
_tracked_procs: dict[str, asyncio.subprocess.Process] = {}


@dataclass(frozen=True, slots=True)
class RssKill:
    """A file the runner killed: past its own ceiling, or the heaviest in
    flight when the run's live total passed the run budget (``reason``)."""

    peak_mb: float
    limit_mb: int
    scope: str
    reason: str
    why: str


#: Files killed for memory, awaiting collection by the coroutine running them.
_rss_kills: dict[str, RssKill] = {}

#: Physical memory, read once. The cap on a file's declared ceiling is a share
#: of it, and asking the kernel per spawn would be 728 syscalls for a constant.
_HOST_TOTAL_MB: list[int] = []


def _host_total_mb() -> int:
    if not _HOST_TOTAL_MB:
        _HOST_TOTAL_MB.append(read_host_memory().total_mb)
    return _HOST_TOTAL_MB[0]


def _enforce_rss_ceiling() -> None:
    """Kill every file the last sample found over its ceiling.

    Kills the whole TREE — the file's group through the harness's one
    owned-signal rule, and every process under it however it was launched — so
    a file that spawned helpers or servers does not leave them holding the
    memory it was killed for. The sampler measured the subtree by parentage,
    so a server in a session of its own counted toward the breach; the kill
    reaches exactly what was measured. SIGKILL rather than SIGTERM: a process
    that has already taken more of the machine than it was allowed is not one
    to ask politely, and an atexit handler running inside it would allocate.
    """
    for breach in _rss_sampler.take_breaches():
        proc = _tracked_procs.get(breach.name)
        if proc is None:
            continue
        tree = kill_owned_tree(
            proc.pid,
            reaped=proc.returncode is not None,
            send_to_child=proc.send_signal,
        )
        outcome = tree.group
        _rss_kills[breach.name] = RssKill(
            peak_mb=breach.peak_mb,
            limit_mb=breach.limit_mb,
            scope=outcome.scope,
            reason=breach.reason,
            why=breach.describe(),
        )
        logger.error(
            "  {name}: KILLED — {why} ({scope})",
            name=breach.name,
            why=breach.describe(),
            scope=outcome.scope if outcome.signalled else outcome.refused_because,
        )


def _parse_result_line(output: str) -> tuple[int, int]:
    for line in reversed(output.splitlines()):
        line = line.strip()
        if "passed" in line and "failed" in line:
            try:
                parts = line.replace(",", " ").split()
                pi = next(i for i, p in enumerate(parts) if p == "passed")
                fi = next(i for i, p in enumerate(parts) if p == "failed")
                return int(parts[pi - 1].split("/")[0]), int(parts[fi - 1])
            except StopIteration, ValueError, IndexError:
                continue
        if "passed" in line and "failed" not in line:
            # `N/M passed` implies M-N failures — deriving them keeps a
            # hand-rolled summary format from silently reporting a failing
            # file as "0 failures (exit 1)" with the real count lost.
            m = re.search(r"(\d+)/(\d+)\s+passed", line)
            if m:
                passed, total = int(m.group(1)), int(m.group(2))
                return passed, max(total - passed, 0)
            # Allow a noun between the count and "passed" ("12 checks passed",
            # "34 tests passed") — hand-rolled summaries predating the testkit
            # harness use these shapes, and missing them turns a fully-counted
            # file into an uncounted "?" row.
            m = re.search(r"(\d+)\s+(?:\w+\s+)?passed", line)
            if m:
                return int(m.group(1)), 0
    return 0, 0


async def _exec_subprocess(
    name: str,
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
    sem: LanePool | None = None,
    error_extract_fn=None,
    timeout: int = TEST_TIMEOUT_SECONDS,
    max_rss_mb: int = 0,
    whole_host: bool = False,
) -> TestResult:
    """Run a subprocess in a host lane, handle timeout/cleanup, parse results.

    Shared by both script tests and pytest suites. The file first takes a lane
    of ``sem``'s class — or, with ``whole_host``, every lane of every class —
    and waits for one as long as that takes: lanes are held by running files,
    and running files end. The lane is released only after the file's process
    tree has been stopped, so its interval covers everything the file ran.
    """
    hold: LaneHold | None = None
    if whole_host:
        hold = await acquire_whole_host(_whole_host_pools(), name)
    elif sem is not None:
        hold = await sem.acquire(name)
    held_from = time.time()
    if hold is not None and hold.waited_s > 0.0:
        behind = ", ".join(
            f"{label} {seconds:.1f}s"
            for label, seconds in sorted(hold.waited_on.items())
        )
        logger.info(
            "  {name}: waited {waited:.1f}s for lane {lane}{behind}",
            name=name,
            waited=hold.waited_s,
            lane=hold.label,
            behind=f" — held by other runners: {behind}" if behind else "",
        )
    try:
        result = await _exec_in_lane(
            name,
            cmd,
            cwd,
            env,
            hold,
            error_extract_fn=error_extract_fn,
            timeout=timeout,
            max_rss_mb=max_rss_mb,
        )
    finally:
        if hold is not None:
            if whole_host:
                release_whole_host(_whole_host_pools(), hold)
            elif sem is not None:
                sem.release(hold)
    result.lane = hold.label if hold is not None else ""
    result.lane_held_from = held_from
    result.lane_held_to = time.time()
    result.lane_wait_s = hold.waited_s if hold is not None else 0.0
    return result


#: How often a running file's budget is re-read for credit. Only the resolution
#: of the deadline: a file that exits is noticed at once, since this is a wait
#: on it.
BUDGET_CREDIT_POLL_S = 1.0


async def _await_within_budget(
    drain: asyncio.Future[tuple[bytes, bytes, int]],
    *,
    start: float,
    timeout: int,
    credit_path: Path,
) -> tuple[bytes, bytes, int]:
    """Wait for ``drain`` until the file's budget, plus its credit, runs out.

    The deadline is ``timeout`` seconds after ``start`` plus whatever the
    file's watched steps have credited so far (a ``hyper setup`` that made
    progress throughout — see :mod:`hyperdjango.testkit.budgetcredit`). Raises
    ``TimeoutError`` at the deadline, leaving ``drain`` running for the caller
    to collect the abort's output from.
    """
    while True:
        remaining = (
            timeout + read_budget_credit(credit_path) - (time.perf_counter() - start)
        )
        if remaining <= 0:
            raise TimeoutError
        done, _ = await asyncio.wait(
            {drain}, timeout=min(remaining, BUDGET_CREDIT_POLL_S)
        )
        if drain in done:
            return drain.result()


async def _exec_in_lane(
    name: str,
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
    hold: LaneHold | None,
    error_extract_fn=None,
    timeout: int = TEST_TIMEOUT_SECONDS,
    max_rss_mb: int = 0,
) -> TestResult:
    """Admit, spawn, and follow one file inside the lane it holds.

    On timeout, sends SIGABRT first (the faulthandler stack dump), then
    SIGTERM/SIGKILL.
    """
    max_rss_mb = resolve_max_rss_mb(max_rss_mb, host_total_mb=_host_total_mb())
    timeout = scaled_timeout(timeout)

    # The lane's width is a CPU number; this is the memory half of the same
    # question, asked once the file holds its lane so a held-back file throttles
    # the lane instead of piling up in front of it. The live total it is judged
    # against is the HOST's — this run's files and every other runner's.
    admission = await _admission.await_headroom(
        lambda: len(_active_procs), expected_mb=_budget.expected_mb(name)
    )
    if admission.waited_s > 0.0:
        logger.info(
            "  {name}: waited {waited:.1f}s for memory ({free} MB free, "
            "{threshold} MB wanted) — {reason}",
            name=name,
            waited=admission.waited_s,
            free=admission.free_mb,
            threshold=admission.threshold_mb,
            reason=admission.reason,
        )

    # The run-queue half, asked after memory for the same reason and, like
    # it, before the file's clock starts: a held file is never charged for
    # the hold against its own timeout.
    held = await _load_admission.await_capacity(lambda: len(_active_procs))
    if held.waited_s > 0.0:
        logger.info(
            "  {name}: held {waited:.1f}s for load (load {load:.1f}, limit "
            "{limit:.1f}) — {reason}",
            name=name,
            waited=held.waited_s,
            load=held.load,
            limit=held.limit,
            reason=held.reason,
        )

    # A child's stdout is a pipe, so Python block-buffers it, and the abort
    # below kills the child without flushing. Those lines are what tells a file
    # that is still making progress, only slowly, from one that is stuck, so
    # every line reaches the pipe as it is printed. A caller that states its own
    # buffering keeps it.
    env = {"PYTHONUNBUFFERED": "1", **env}
    # The lane the file runs in. A runner the file starts (a detector driving a
    # nested run) finds it and runs inside this lane instead of waiting for
    # another one that its own parent may be holding.
    lane_fds: tuple[int, ...] = ()
    if hold is not None:
        env[LANE_HELD_ENV] = f"{hold.label}@{cwd}"
        # The lane's descriptor goes to the test process too, so the lane stays
        # held for as long as the file itself lives — even if this runner is
        # killed outright and never reaches the release.
        lane_fds = tuple(hold.fds)
    # Where the file's watched, progressing steps credit their time back to
    # its budget (see hyperdjango.testkit.budgetcredit).
    credit_path = scratch_path("budget_credit_")
    env[BUDGET_CREDIT_ENV] = str(credit_path)
    # The timeout scale belongs to THIS run and has been applied to this
    # file's budget above. Whatever the file runs inside that budget -- a
    # nested runner, a child it gives a timeout of its own -- is the file's
    # own timing contract, calibrated against the budgets it declares: a
    # nested runner that inherited the scale stretched its stub's 60 s budget
    # to 240 s while the test waited 180 s for it (CI).
    env.pop(TIMEOUT_SCALE_ENV, None)
    # Where every process of the file that opens a Database pool arms the
    # probe that reports its pools at a timeout (hyperdjango.poolprobe).
    probe_dir = make_pool_probe_dir()
    env[POOL_PROBE_ENV] = str(probe_dir)
    start = time.perf_counter()
    peak_rss_mb = 0.0
    stdout_b: bytes | None = b""
    stderr_b: bytes | None = b""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            # Its own session, so the pid the runner holds IS a process group
            # id and a kill reaches everything the file started rather than the
            # one process the runner can see. Without it the group signal
            # narrows to the child and a file killed for memory leaves whatever
            # it spawned still holding it.
            start_new_session=True,
            pass_fds=lane_fds,
        )
        if hold is not None:
            hold.note_child(proc.pid)
        _active_procs.add(proc)
        _tracked_procs[name] = proc
        _rss_sampler.track(name, proc.pid, limit_mb=max_rss_mb)
        # ONE reader of the child's pipes for its whole life, shielded from the
        # timeout. `wait_for(proc.communicate())` cancelled the reader at the
        # ceiling and threw away everything it had already read, so the second
        # communicate() after the abort collected only the stack dump: a
        # timed-out file was filed with STDOUT (empty) however much it had
        # printed. What a file printed before the ceiling is the evidence of
        # whether it was stuck or still working, so it is kept.
        drain = asyncio.gather(proc.stdout.read(), proc.stderr.read(), proc.wait())
        try:
            stdout_b, stderr_b, _ = await _await_within_budget(
                drain, start=start, timeout=timeout, credit_path=credit_path
            )
        except TimeoutError:
            # SIGABRT first, not SIGTERM. Children run under -X faulthandler,
            # whose default handler dumps EVERY thread's stack to stderr before
            # the process dies. A timed-out file is the one case where the
            # subprocess log is never finalized and is simply absent from a CI
            # artifact, so without this the only evidence a timeout leaves is
            # the word TIMEOUT — which says a file hung, not where. The stacks
            # are captured below and reported with the failure.
            hang_trace = ""
            # Everything the file started, read while the file is still alive
            # and they are still attached to it. The abort goes to the file
            # alone (it is the process whose stacks are wanted), and once it
            # dies its children are init's: a server launched in a session of
            # its own is then out of every group this runner can signal and
            # reachable only through this list.
            started_by_file = (
                await asyncio.to_thread(read_process_snapshot)
            ).descendants(proc.pid)
            # The processes' own side of it, read from inside each one while
            # its threads are still where they stopped: every live pool's
            # size, in use, waiters and thread-owned connections. A thread
            # parked in a pool's acquire is a wait no backend row shows.
            pools = await asyncio.to_thread(
                client_pool_snapshot,
                probe_dir,
                [proc.pid, *(p.pid for p in started_by_file)],
            )
            # The database's side of the hang, read while the wait still
            # exists — the abort below ends it — with the file's own
            # connections and those of everything it started.
            lock_waits = await asyncio.to_thread(
                _lock_snapshot, [proc.pid, *(p.pid for p in started_by_file)]
            )
            # Every thread's native stack, read before the abort ends them: the
            # one witness of a hang faulthandler cannot report — past
            # interpreter finalization, or on a thread other than the current
            # one (a free-threaded build dumps only that).
            native = await asyncio.to_thread(native_stacks, proc.pid)
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(signal.SIGABRT)
            try:
                stdout_b, stderr_b, _ = await asyncio.wait_for(
                    asyncio.shield(drain), timeout=10
                )
                hang_trace = _hang_excerpt(stderr_b.decode("utf-8", "replace"))
            except TimeoutError:
                # Wedged past even the abort handler — nothing to collect.
                drain.cancel()
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            await asyncio.to_thread(kill_descendants, started_by_file)
            elapsed = (time.perf_counter() - start) * 1000
            # A timed-out file is one a reader WILL open, so it is filed like
            # any other failure: into the run transcript, and into its own path.
            # It used to be the single case that produced no per-file record at
            # all, leaving the word TIMEOUT as the only evidence a file hung —
            # which says that one did, never where.
            timeout_log = _record_output(
                cwd,
                name,
                _output_blob(
                    name=name,
                    cmd=cmd,
                    returncode=-1,
                    elapsed_ms=elapsed,
                    passed=0,
                    failed=1,
                    stdout_s=(stdout_b or b"").decode(errors="replace"),
                    stderr_s=(stderr_b or b"").decode(errors="replace"),
                    timed_out_after_s=timeout + read_budget_credit(credit_path),
                ),
                failing=True,
            )
            return TestResult(
                name=name,
                failed=1,
                total=1,
                elapsed_ms=elapsed,
                exit_code=-1,
                error="TIMEOUT"
                + (f"\n{hang_trace}" if hang_trace else "")
                + f"\n{native}"
                + f"\n    {pools.describe('timeout')}"
                + f"\n    {lock_waits.describe('timeout')}",
                output_log=timeout_log,
                peak_rss_mb=_rss_sampler.peak_mb(name),
                rss_samples=_rss_sampler.sample_count(name),
                rss_limit_mb=max_rss_mb,
            )
        finally:
            # On the normal and timeout paths the child has already exited
            # (returncode is set). On CancelledError (Ctrl-C mid-run) the
            # wait_for raises straight through this finally while the child is
            # still alive — kill it BEFORE untracking, otherwise it orphans
            # (holding ports/DBs) and, being discarded from _active_procs,
            # _kill_all_children can never reap it. The whole tree, read before
            # the first signal: killing the file alone handed every server it
            # had started in a session of its own to init, still connected to
            # the run's database.
            if proc.returncode is None:
                kill_owned_tree(proc.pid, reaped=False, send_to_child=proc.send_signal)
            # The shielded reader outlives a cancelled await; a grandchild still
            # holding the pipe must not keep it reading after the file is over.
            if not drain.done():
                drain.cancel()
            _active_procs.discard(proc)
            _tracked_procs.pop(name, None)
            rss_samples = _rss_sampler.sample_count(name)
            peak_rss_mb = _rss_sampler.untrack(name)
            _admission.record_peak(peak_rss_mb)
            _budget.record(name, peak_rss_mb)
            credit_path.unlink(missing_ok=True)
            shutil.rmtree(probe_dir, ignore_errors=True)

        elapsed = (time.perf_counter() - start) * 1000
        stdout_s = (stdout_b or b"").decode(errors="replace")
        stderr_s = (stderr_b or b"").decode(errors="replace")
        output = stdout_s + stderr_s
        passed, failed = _parse_result_line(output)
        rc = proc.returncode or 0

        # ── Killed for memory ──────────────────────────────────────
        # The sampler found this file's subtree past its ceiling and killed the
        # group; the SIGKILL is why communicate() returned. Whatever the child
        # had printed by then is still filed, but the file is a failure with a
        # stated reason, not a mysterious signal death — and it is a failure
        # even if the child managed to print a passing tally before it died.
        kill = _rss_kills.pop(name, None)
        if kill is not None:
            passed, failed = 0, 1
            uncounted = False

        # ── This file's output, filed ──────────────────────────────
        # FULL stdout + stderr, always — a native fatal fault (SIGABRT/SIGSEGV)
        # produces zero Python output, so the session log's summary says
        # nothing without the raw streams. Into the run transcript for every
        # file, and into its own path for the ones that failed.
        output_log_path = _record_output(
            cwd,
            name,
            _output_blob(
                name=name,
                cmd=cmd,
                returncode=rc,
                elapsed_ms=elapsed,
                passed=passed,
                failed=failed,
                stdout_s=stdout_s,
                stderr_s=stderr_s,
            ),
            failing=rc != 0 or failed > 0,
        )

        # ── Error text for session log summary ────────────────────
        # A file that exits non-zero having reported no failing test did not
        # fail a test — it died before it could. That is the one case where an
        # extractor tuned for FAIL lines has nothing to say, so the crash
        # report always wins here: the extractor is consulted only when there
        # are counted failures to pull out. Routing crashes through the
        # FAIL-line extractor is what turned a module-scope exception into a
        # bare "0 failures (exit 1)" with no stated reason.
        error_text = ""
        if kill is not None:
            advice = (
                f"The run's budget is {RUN_BUDGET_ENV} (default a quarter of "
                "the host, for a shared machine); a host dedicated to the run "
                "can raise it."
                if kill.reason == "run budget"
                else f"Raise it for this file with a '# hyper-test-max-rss-mb: N' "
                f"marker, or for the whole run with {MAX_RSS_ENV}."
            )
            error_text = (
                f"KILLED FOR MEMORY: {kill.why} (signalled the {kill.scope}). {advice}"
            )
        elif failed == 0 and rc != 0:
            error_text = _crash_report(output, rc, output_log_path)
        elif error_extract_fn:
            error_text = error_extract_fn(output, stdout_b, stderr_b, rc, failed)

        # A clean exit with no parseable counts is still a real, passing test
        # file (assert-style scripts crash on failure). Tally it as ONE passed
        # unit so the totals include it, and mark it uncounted so the summary
        # can list it as a testkit-migration candidate — a "?" row that
        # silently contributes zero to every total reads as suspicious and
        # hides the file from the aggregate entirely.
        if kill is None:
            uncounted = rc == 0 and passed == 0 and failed == 0
            if uncounted:
                passed = 1

        return TestResult(
            name=name,
            passed=passed,
            failed=failed,
            total=passed + failed,
            elapsed_ms=elapsed,
            exit_code=rc,
            error=error_text,
            output_log=output_log_path,
            uncounted=uncounted,
            peak_rss_mb=max(peak_rss_mb, kill.peak_mb if kill else 0.0),
            rss_samples=rss_samples,
            killed_rss=kill is not None,
            killed_reason="" if kill is None else kill.reason,
            rss_limit_mb=max_rss_mb,
        )
    # blind-except: an unexpected failure running one test subprocess is reported as a failed TestResult so the runner keeps going across the suite.
    except Exception as e:
        elapsed = (time.perf_counter() - start) * 1000
        return TestResult(
            name=name, failed=1, total=1, elapsed_ms=elapsed, exit_code=-1, error=str(e)
        )


#: Characters that are legal in a test name and hostile in a filename. Colons
#: come from pytest suite names ("pytest:db") and are refused by GitHub Actions
#: artifact uploads; the rest are refused by one filesystem or another.
_LOG_NAME_TRANSLATION = str.maketrans(
    dict.fromkeys(list(':/\\|*?"<>'), "__"),
)


def _subprocess_log_path(cwd: str, name: str) -> Path:
    """Where one file's own transcript lives when it is materialised."""
    return (
        Path(cwd)
        / "logs"
        / "test_runs"
        / "subprocess"
        / f"{name.translate(_LOG_NAME_TRANSLATION)}.log"
    )


def _output_blob(
    *,
    name: str,
    cmd: list[str],
    returncode: int,
    elapsed_ms: float,
    passed: int,
    failed: int,
    stdout_s: str,
    stderr_s: str,
    timed_out_after_s: float = 0.0,
) -> str:
    """One file's complete record: what ran, how it ended, and both streams.

    ``timed_out_after_s`` is set for a file the runner stopped at its budget.
    Its ``-1`` is the runner's own marker, not a status the process returned,
    and is said so: read as ``-SIGHUP`` it sent readers looking for a signal
    that nothing ever sent.
    """
    head = [
        "=" * 70,
        f"# Test: {name}",
        f"# Command: {' '.join(cmd)}",
    ]
    exit_line = f"# Exit code: {returncode}"
    if timed_out_after_s > 0:
        exit_line = (
            f"# Exit code: none — TIMEOUT, stopped by the runner at its "
            f"{timed_out_after_s:.0f}s budget (SIGABRT for its stacks)"
        )
    elif returncode < 0:
        try:
            exit_line += f" ({signal.Signals(-returncode).name})"
        except ValueError, AttributeError:
            exit_line += f" (signal {-returncode})"
    head += [
        exit_line,
        f"# Elapsed: {elapsed_ms:.0f}ms",
        f"# Passed: {passed}, Failed: {failed}",
        "",
        "=== STDOUT ===",
    ]
    return (
        "\n".join(head)
        + "\n"
        + (stdout_s or "(empty)\n")
        + "\n=== STDERR ===\n"
        + (stderr_s or "(empty)\n")
    )


def _record_output(cwd: str, name: str, blob: str, *, failing: bool) -> str:
    """File one subprocess's output, and say where a reader can open it.

    Always appended to the run transcript. The per-file path is written ONLY
    for a file that failed, crashed or timed out — the files anyone actually
    opens — and a stale one left by an earlier run is removed when the file
    passes, so ``logs/test_runs/subprocess/`` describes the latest run instead
    of the union of every run since someone last cleaned it out.
    """
    _transcript.append(name, blob)
    path = _subprocess_log_path(cwd, name)
    try:
        if not failing:
            path.unlink(missing_ok=True)
            return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(blob, encoding=_TRANSCRIPT_ENCODING)
    # blind-except: filing the output is best-effort; a log-write failure must
    # not crash the runner or lose the result it has already computed.
    except Exception:
        return ""
    return str(path)


def _crash_report(output: str, returncode: int, output_log_path: str) -> str:
    """Explain a file that exited non-zero without reporting a failing test.

    This is a crash, an import error, or an exception at module scope — the
    reason lives in the subprocess output, not in a FAIL line, so include the
    tail of the COMBINED streams (a Python traceback ends on stderr, a hang
    excerpt or a Zig trace may end on stdout) plus the signal name and the path
    to the full log. A reader must never have to guess why a file ran nothing.
    """
    parts: list[str] = []
    if returncode < 0:
        try:
            sig_name = signal.Signals(-returncode).name
        except ValueError, AttributeError:
            sig_name = f"signal {-returncode}"
        parts.append(f"Killed by {sig_name} (exit {returncode})")
    if output_log_path:
        parts.append(f"Full output: {output_log_path}")
    combined = output.strip()
    if combined:
        parts.append(combined[-2000:])
    return "\n".join(parts)


def _extract_fail_lines(output, _stdout_b, _stderr_b, _returncode, failed):
    """Extract FAIL lines from test script or pytest output.

    Only consulted when there ARE counted failures; a non-zero exit with no
    counted failures is a crash and goes through :func:`_crash_report`.
    """
    if failed > 0:
        # Script tests use "FAIL", pytest uses "FAILED"
        fail_lines = [
            l for l in output.splitlines() if "FAIL" in l and "passed" not in l
        ]
        return "\n".join(fail_lines[-5:])
    return ""


#: The variables that name a subprocess's OWN database. An env override
#: carrying none of them has granted no primary database, whatever else it
#: carries.
_PRIMARY_DB_LOCATORS = frozenset({"DATABASE_URL", "HYPER_DATABASE_URL", "PGDATABASE"})


#: The SECRET_KEY every subprocess of this run is given, minted once when the
#: runner starts. A test file provisions its database with ``hyper setup
#: --seed`` in one process and starts its server in another; anything the seed
#: signs — an API key, a signed opaque id — verifies in the server only when
#: both derive their keys from the same secret. With none exported each DEBUG
#: process signs with its own per-process secret, so a seeded key never
#: verified. Random per run, so no key signed in one run verifies in another,
#: and long enough that ``secret_key_refusal`` accepts it.
RUN_SECRET_KEY: Final[str] = secrets.token_urlsafe(48)


def apply_run_secrets(env: dict[str, str]) -> None:
    """Give a test subprocess's environment the run's stable secrets.

    ``HYPER_SECRET_KEY`` is :data:`RUN_SECRET_KEY` unless the environment
    already names a non-empty one: a key the developer exported is the key
    they mean to test with, and a nested runner inherits its parent's key the
    same way, so one run is one key however deep it goes. ``API_KEY_SECRETS``,
    ``PUBLIC_ID_SECRETS`` and ``ADMIN_SECRET`` are left as the environment has
    them — empty, they derive from ``SECRET_KEY``, which is exactly the one key wanted. The
    remaining values are fixed test constants, the same in every run.
    """
    if not env.get("HYPER_SECRET_KEY"):
        env["HYPER_SECRET_KEY"] = RUN_SECRET_KEY
    env.setdefault("HYPER_CSRF_SECRET", "test-csrf-secret")
    env.setdefault("HYPER_SESSION_SECRET", "test-session-secret")
    env.setdefault(
        "HYPER_SESSION_SIGNING_KEY", "test-session-signing-key-for-tests-only"
    )
    env.setdefault("HYPER_SEED_PASSWORD", "test-seed-password")
    env.setdefault("HYPER_ADMIN_PASSWORD", "test-panel-password")


def _scrub_ambient_database(env: dict[str, str]) -> None:
    """Remove any ambient database locator from a test subprocess's env.

    Tests with no explicitly-assigned database (unit, db_shared) must see the
    SAME clean environment a developer has locally — no ambient locator.
    Otherwise a CI job that exports PGDATABASE/DATABASE_URL for its own setup
    steps leaks a live-but-foreign database into every such subprocess: a
    "unit" test that unexpectedly reaches get_db() then silently connects to
    it (with whatever schema that DB happens to have) instead of taking the
    deterministic "no database configured" path. db_shared tests are
    unaffected — they fall back to their hardcoded ``hyperdjango_test`` when
    PGDATABASE is unset, exactly as they do on a developer machine.
    """
    for locator in _PRIMARY_DB_LOCATORS:
        env.pop(locator, None)


async def _run_test(
    test_path: Path,
    python: str,
    env_override: dict[str, str] | None = None,
    sem: LanePool | None = None,
    timeout: int = TEST_TIMEOUT_SECONDS,
    max_rss_mb: int = 0,
    whole_host: bool = False,
) -> TestResult:
    """Run a single test script as an async subprocess."""
    name = test_path.stem.replace("test_", "")
    env = os.environ.copy()
    env["HYPER_TEST_PARALLEL"] = "1"
    # Publish the wall-clock budget this file is given. A file that provisions
    # a database (hyperdjango.testkit.hyper_setup) sizes its own subprocess
    # ceiling as a share of this, so the ceiling tracks the runner's policy
    # instead of being a literal copied into every e2e suite — and a
    # provisioning step can never be granted more time than the file itself has.
    env["HYPER_TEST_FILE_BUDGET"] = str(scaled_timeout(timeout))
    env.setdefault("HYPER_DEBUG", "1")  # Tests run in debug mode
    # Bounded server capacity for every test subprocess. Servers self-scale
    # workers + DB pool to the machine's usable cores; the parallel suite runs
    # dozens of servers at once (AppRunner subprocesses AND in-process
    # app.listen threads), so on a many-core box each would size itself as if
    # it owned the whole machine — observed on a 256-core box as thousands of
    # threads + hundreds of DB connections per app and a nondeterministic set
    # of ~40 e2e servers failing startup every run; all green when capped.
    # Budget 8 resolves to the historic 24-worker floor. Tests that measure
    # capacity/scaling set their own HYPER_THREAD_POOL_SIZE (an explicit pin
    # always beats the budget) or override HYPER_CPU_BUDGET.
    env.setdefault("HYPER_CPU_BUDGET", "8")
    apply_run_secrets(env)
    if env_override:
        # Tests that get an explicit database (db_isolated / db_django /
        # isolated e2e) receive it here — leave their locator untouched. An
        # override that carries only EXTRA databases (an e2e file declaring
        # `# hyper-test-db: shared` alongside `# hyper-test-databases:`) names
        # no primary, so the ambient one is still scrubbed: asking for a second
        # database must not quietly grant a first.
        if not (env_override.keys() & _PRIMARY_DB_LOCATORS):
            _scrub_ambient_database(env)
        env.update(env_override)
    else:
        _scrub_ambient_database(env)

    return await _exec_subprocess(
        name=name,
        # `-X faulthandler`: on a NATIVE fatal fault (SIGSEGV/SIGABRT/SIGBUS/
        # SIGFPE from the Zig extension) Python dumps the traceback of EVERY
        # thread — including the offload/executor thread that was inside the
        # crashing native call — instead of the subprocess vanishing with empty
        # output. This is the one observability handle that turns an untraceable
        # native crash into "which test, which _db_/native call, which thread".
        cmd=[python, "-X", "faulthandler", str(test_path)],
        cwd=str(_PROJECT_DIR),
        env=env,
        sem=sem,
        error_extract_fn=_extract_fail_lines,
        timeout=timeout,
        max_rss_mb=max_rss_mb,
        whole_host=whole_host,
    )


async def _run_pytest_subprocess(
    suite: PytestSuite,
    project_dir: Path,
    python: str,
    env_override: dict[str, str] | None = None,
    sem: LanePool | None = None,
    whole_host: bool = False,
) -> TestResult:
    """Run a pytest suite as an async subprocess."""
    name = suite.name
    suite_path = project_dir / suite.path
    if not suite_path.exists():
        return TestResult(name=name, error=f"Path not found: {suite.path}")

    env = os.environ.copy()
    env["HYPER_TEST_PARALLEL"] = "1"
    # The budget this file is given (scaled as _exec_subprocess scales it),
    # as a script file is told: ceilings derived from it -- await_event,
    # event_wait_ceiling, an e2e server's boot -- fell back to the solo
    # default here, and on a script path read the UNSCALED budget, so on a
    # slow CI host they were a quarter of the time the file really had.
    env["HYPER_TEST_FILE_BUDGET"] = str(scaled_timeout(suite_budget(suite)))
    env.setdefault("HYPER_DEBUG", "1")  # Tests run in debug mode
    # Bounded server capacity for every test subprocess. Servers self-scale
    # workers + DB pool to the machine's usable cores; the parallel suite runs
    # dozens of servers at once (AppRunner subprocesses AND in-process
    # app.listen threads), so on a many-core box each would size itself as if
    # it owned the whole machine — observed on a 256-core box as thousands of
    # threads + hundreds of DB connections per app and a nondeterministic set
    # of ~40 e2e servers failing startup every run; all green when capped.
    # Budget 8 resolves to the historic 24-worker floor. Tests that measure
    # capacity/scaling set their own HYPER_THREAD_POOL_SIZE (an explicit pin
    # always beats the budget) or override HYPER_CPU_BUDGET.
    env.setdefault("HYPER_CPU_BUDGET", "8")
    apply_run_secrets(env)
    if env_override:
        env.update(env_override)
    else:
        _scrub_ambient_database(env)

    # -X faulthandler: dump every thread's traceback on a native fatal fault
    # (see _run_test) so a Zig-extension crash under pytest is never silent.
    cmd = [
        python,
        "-X",
        "faulthandler",
        "-m",
        "pytest",
        str(suite_path),
        "-q",
        "--tb=short",
        "--no-header",
    ]
    cmd += list(suite.extra_args)
    if suite.opt_in_marker:
        # After the suite's own addopts, so this -m is the one pytest uses.
        # -rP: an opt-in file is a measurement (throughput, soak, a drill)
        # whose printed numbers ARE the result, and -q swallows a passing
        # test's output -- so the transcript keeps it.
        cmd += ["-m", suite.opt_in_marker, "-rP"]
    # A temporary root of its own. Without one, every pytest session keeps
    # the last three `pytest-N` directories under the shared
    # `pytest-of-<user>` and deletes older ones as it starts; with many files
    # running at once, a session deleted the directory another live session
    # was writing into, and that one's teardown failed ("Directory not empty",
    # a PytestWarning, an error under the zero-warnings rule). An explicit
    # --basetemp is never rotated.
    basetemp = (
        _PYTEST_BASETEMP_ROOT / f"{os.getpid()}-{re.sub(r'[^A-Za-z0-9_.-]', '_', name)}"
    )
    # pytest creates the basetemp itself but not its parent.
    _PYTEST_BASETEMP_ROOT.mkdir(parents=True, exist_ok=True)
    cmd += ["--basetemp", str(basetemp)]

    try:
        return await _exec_subprocess(
            name=name,
            cmd=cmd,
            cwd=str(project_dir),
            env=env,
            sem=sem,
            error_extract_fn=_extract_fail_lines,
            timeout=suite_budget(suite),
            whole_host=whole_host,
        )
    finally:
        shutil.rmtree(basetemp, ignore_errors=True)


# ── Signal handling ───────────────────────────────────────────────────────

#: Set when the run was stopped by SIGTERM rather than by Ctrl-C, so the exit
#: status says which signal it was (128 + signal number, as a shell reports it).
_stopped_by_sigterm = False


def _cancel_for_sigterm(
    main_task: asyncio.Task[tuple[list[TestResult], dict[str, dict[str, object]]]],
) -> None:
    """The run's SIGTERM handler: cancel the run, as SIGINT does."""
    global _stopped_by_sigterm
    _stopped_by_sigterm = True
    main_task.cancel()


def _kill_all_children() -> None:
    """Kill every tracked child, and everything it started.

    Each test child is its own session leader, so its pid IS a process group
    id and the group signal reaches the helpers it spawned into that group.
    It does not reach a server the file (or a helper of the file) launched in
    a session of its own — ``AppRunner``, ``hyper setup``, a nested runner's
    files — so the tree under the child is read and killed as well, before
    anything dies and hands those processes to init.
    """
    for proc in list(_active_procs):
        kill_owned_tree(
            proc.pid,
            reaped=proc.returncode is not None,
            send_to_child=proc.send_signal,
        )
    _release_run_databases()


# ── Discovery and matching ────────────────────────────────────────────────


def _git_governs(root: Path) -> bool:
    """Whether git decides which files under ``root`` are tests.

    True when ``root`` is inside a work tree that does not ignore it. A root
    outside every work tree (a release tarball, no git binary) or one git
    ignores (a scratch directory a test drives a nested run over) answers
    False: nothing in git speaks for its files, so the filesystem does.
    """
    try:
        r = subprocess.run(
            ["git", "check-ignore", "-q", "."],
            capture_output=True,
            cwd=root,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return False
    # 1: not ignored. 0: ignored. 128: not a work tree, or git failed.
    return r.returncode == 1


def _git_tracked_test_names(root: Path) -> set[str] | None:
    """Basenames of git-tracked test_*.py in ``root``, or None when git can't
    answer, in which case discovery falls back to trusting the filesystem."""
    try:
        r = subprocess.run(
            ["git", "ls-files", "test_*.py"],
            capture_output=True,
            text=True,
            cwd=root,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if r.returncode != 0:
        return None
    return {Path(line).name for line in r.stdout.splitlines() if line}


def _git_ignored_test_names(root: Path) -> set[str]:
    """Basenames of test_*.py in ``root`` that git ignores — a developer's
    debug files, declared not-tests by .gitignore. Empty when git cannot
    answer."""
    try:
        r = subprocess.run(
            [
                "git",
                "ls-files",
                "--others",
                "--ignored",
                "--exclude-standard",
                "test_*.py",
            ],
            capture_output=True,
            text=True,
            cwd=root,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return set()
    if r.returncode != 0:
        return set()
    return {Path(line).name for line in r.stdout.splitlines() if line}


def discover_tests(root: Path, patterns: list[str] | None = None) -> list[Path]:
    """All runnable script tests in ``root`` (see :func:`scripts_root`):
    git-tracked test_*.py, plus any untracked file a caller names explicitly
    through ``patterns``. A root git does not govern is trusted whole.

    Untracked test files are LOCAL SCRATCH for a full run — a developer's
    work-in-progress debugging file must never abort the whole suite at the
    marker gate (and must never be scheduled into a resource lane it never
    declared). They are skipped with a loud per-name notice so a genuinely new
    test that was simply never `git add`-ed is visible, not silently missing.

    A test the caller asked for by name is not scratch: ``hyper-test my_new``
    runs an untracked ``scripts/test_my_new.py`` directly, so a new test can be
    iterated on without staging it (staging it only to run it pollutes the
    index for whoever commits next).
    """
    found = sorted(root.glob("test_*.py"))
    if not _git_governs(root):
        return found
    tracked = _git_tracked_test_names(root)
    if tracked is None:
        return found
    # A file git IGNORES is not a test at all — the developer said so in
    # .gitignore (`scripts/*_debug.py`) — so it is never discovered, even by a
    # pattern: `hyper-test template` selected a gitignored
    # `test_template_cycle_debug.py` by substring, that file has no marker, and
    # the marker gate aborted the whole run on it. Untracked-but-not-ignored
    # files stay reachable by pattern, which is how the nested-run suites drive
    # the scratch tests they write.
    # Asked ONCE: in the comprehension's condition it ran per file — a fork
    # of this whole process and a `git ls-files` for each of ~1,400 tests,
    # 13 s of every runner start (9 s of it system time), which a nested-run
    # test paid once per nested run.
    ignored = _git_ignored_test_names(root)
    found = [p for p in found if p.name not in ignored]
    requested = {
        p.name for p in found if patterns and any(pat in p.stem for pat in patterns)
    }
    scratch = [
        p.name for p in found if p.name not in tracked and p.name not in requested
    ]
    if scratch:
        logger.warning(
            "Skipping {n} untracked scripts/test_*.py (local scratch): {names} "
            "— name one as a pattern to run it, or `git add` it for full runs",
            n=len(scratch),
            names=", ".join(scratch),
        )
    return [p for p in found if p.name in tracked or p.name in requested]


def match_tests(tests: list[Path], patterns: list[str]) -> list[Path]:
    if not patterns:
        return tests
    return [t for t in tests if any(p in t.stem for p in patterns)]


def _flatten_name(name: str) -> str:
    """A name with its separators and case removed, for near-miss matching."""
    return name.replace("_", "").replace("-", "").lower()


def near_miss_names(pattern: str, names: list[str], limit: int = 3) -> list[str]:
    """Test names a pattern that matched nothing was probably reaching for.

    Separator-insensitive first, because that is the mistake by far the most
    often made: `freethreading` and `free_threading_stress` differ only by
    underscores, and a pattern is a substring test. Then ordinary
    closest-string matching for typos.
    """
    flat = _flatten_name(pattern)
    hits = [n for n in names if flat and flat in _flatten_name(n)]
    # Every script name starts with `test_` and no pattern anyone types does,
    # so that prefix dominates the string distance for short patterns and hides
    # real typos. Compare without it and map the winner back.
    by_stripped = {n.removeprefix("test_"): n for n in names}
    for near in difflib.get_close_matches(
        pattern.removeprefix("test_"), list(by_stripped), n=limit, cutoff=0.6
    ):
        full = by_stripped[near]
        if full not in hits:
            hits.append(full)
    return hits[:limit]


def unmatched_patterns(
    patterns: list[str], script_stems: list[str], suite_names: list[str]
) -> list[str]:
    """The patterns that selected neither a script nor a pytest suite.

    Checked PER PATTERN, not over the union. A run where one pattern matches
    and another matches nothing used to report success: `hyper-test rest
    freethreading` ran the REST suites, said everything passed, and never told
    anyone that the second half of the request selected no file at all. Anyone
    following a brief verbatim would conclude those tests were green.
    """
    return [
        p
        for p in patterns
        if not any(p in stem for stem in script_stems)
        and not any(p in name for name in suite_names)
    ]


@dataclass(frozen=True, slots=True)
class PytestSuite:
    """One pytest job: a single test file, run in its own pytest process.

    ``owns_db`` marks a file that creates and drops tables. It is given its own
    tables the way a ``db_isolated`` script is — a schema inside the run's one
    database, or a whole database when the file declares
    ``# hyper-test-isolation: database`` — provisioned in the runner's batch
    before it starts and handed over in ``DATABASE_URL``. Such a file never
    runs CREATE or DROP DATABASE itself.
    """

    name: str
    path: str
    extra_args: tuple[str, ...] = ()
    owns_db: bool = False
    isolation: str = ""
    in_full_run: bool = True
    """False: run only when a pattern selects it (a suite still being
    converted, which a full run must not count against the platform)."""
    timeout_seconds: int = 0
    """From ``# hyper-test-timeout: N``, as a script declares it; 0 = the
    default file timeout."""
    opt_in_marker: str = ""
    """From ``# hyper-test-opt-in: <marker>``: every test in the file carries
    a marker the suite's own configuration deselects by default (one that
    restarts the host's PostgreSQL, a soak run). The file runs only when a
    pattern names it exactly, and then with ``-m <marker>`` -- never inside a
    full run or a broad pattern, and never as a run of nothing."""
    concurrency: str = ""
    """From ``# hyper-test-concurrency: low|exclusive``, as a script declares
    it: ``low`` runs in the low lane, ``exclusive`` alone on the host (a
    file that measures the machine); "" = its kind's lane."""


@dataclass(frozen=True, slots=True)
class _PytestDir:
    """A directory of pytest files; each file in it becomes its own job."""

    label: str
    path: str
    extra_args: tuple[str, ...] = ()
    owns_db: bool = False
    recursive: bool = False
    in_full_run: bool = True
    """Collect ``test_*.py`` in subdirectories too (a suite with its own
    nested packages)."""


_NO_DJANGO = ("--override-ini=DJANGO_SETTINGS_MODULE=", "-p", "no:django")

_PYTEST_DIRS = (
    _PytestDir("standalone", "tests/test_standalone", _NO_DJANGO),
    _PytestDir("serving", "tests/test_serving", _NO_DJANGO),
    _PytestDir("db", "tests/test_db", owns_db=True),
    _PytestDir("validation", "tests/test_validation"),
    _PytestDir("routing", "tests/test_routing"),
    _PytestDir("integration", "tests/test_integration"),
    # The job engine's tests (services/pyjobby/VENDORED.md): their
    # own pytest configuration, rootdir and import path, every file on the
    # runner's leased database and its own schema.
    _PytestDir(
        "pyjobby",
        "services/pyjobby/pyjobby_tests",
        (
            "-p",
            "no:django",
            "-c",
            "services/pyjobby/pyproject.toml",
            "--rootdir",
            "services/pyjobby",
            "-o",
            "pythonpath=.",
        ),
        owns_db=True,
        recursive=True,
    ),
)

_TESTS_ROOT = Path(__file__).parent.parent / "tests"

#: Where each pytest job's own --basetemp lives (one directory per job).
_PYTEST_BASETEMP_ROOT = Path(tempfile.gettempdir()) / "hyper-test-pytest"


@dataclass(frozen=True, slots=True)
class _PytestDirectives:
    """The per-file `# hyper-test-*:` lines a pytest file declared."""

    isolation: str = ""
    timeout: int = 0
    opt_in_marker: str = ""
    concurrency: str = ""


def _pytest_file_directives(path: Path, *, owns_db: bool) -> _PytestDirectives:
    """The directives a pytest file declared, read the same way as a
    script's, each on a line of its own:

    * ``# hyper-test-isolation: database|schema`` -- a database-owning file
      that needs a whole database rather than a schema;
    * ``# hyper-test-timeout: N`` -- a file that legitimately runs longer
      than the default file timeout (real worker processes, say);
    * ``# hyper-test-opt-in: <marker>`` -- see ``PytestSuite.opt_in_marker``;
    * ``# hyper-test-concurrency: low|exclusive`` -- see
      ``PytestSuite.concurrency``.

    A malformed value is refused by name, never ignored.
    """
    content = path.read_text(errors="replace")
    isolation = ""
    iso_m = re.search(
        r"^[ \t]*#\s*hyper-test-isolation:\s*(\w+)", content, re.MULTILINE
    )
    if iso_m and owns_db:
        if iso_m.group(1) not in _VALID_ISOLATION:
            raise ValueError(
                f"{path.name}: invalid '# hyper-test-isolation: {iso_m.group(1)}' "
                f"marker — must be one of {sorted(_VALID_ISOLATION)}"
            )
        isolation = iso_m.group(1)
    timeout = 0
    tmo_m = re.search(
        r"^[ \t]*#\s*hyper-test-timeout:[ \t]*(\S*)", content, re.MULTILINE
    )
    if tmo_m:
        raw = tmo_m.group(1)
        if not (raw.isascii() and raw.isdigit()) or int(raw) == 0:
            raise ValueError(
                f"{path.name}: invalid '# hyper-test-timeout: {tmo_m.group(1)}' "
                f"marker — must be a whole number of seconds above 0"
            )
        timeout = int(tmo_m.group(1))
    opt_in = ""
    opt_m = re.search(
        r"^[ \t]*#\s*hyper-test-opt-in:[ \t]*(\S*)", content, re.MULTILINE
    )
    if opt_m:
        if not opt_m.group(1).isidentifier():
            raise ValueError(
                f"{path.name}: invalid '# hyper-test-opt-in: {opt_m.group(1)}' "
                f"marker — must name one pytest marker"
            )
        opt_in = opt_m.group(1)
    concurrency = ""
    conc_m = re.search(
        r"^[ \t]*#\s*hyper-test-concurrency:[ \t]*(\S*)", content, re.MULTILINE
    )
    if conc_m:
        if conc_m.group(1) not in _VALID_CONCURRENCY:
            raise ValueError(
                f"{path.name}: invalid '# hyper-test-concurrency: "
                f"{conc_m.group(1)}' marker — must be one of "
                f"{sorted(_VALID_CONCURRENCY)}"
            )
        concurrency = conc_m.group(1)
    return _PytestDirectives(
        isolation=isolation,
        timeout=timeout,
        opt_in_marker=opt_in,
        concurrency=concurrency,
    )


def _pytest_suite(
    name: str, path: Path, directory: _PytestDir | None = None
) -> PytestSuite:
    """One file's job, with the directives the file itself declared."""
    owns_db = directory is not None and directory.owns_db
    directives = _pytest_file_directives(path, owns_db=owns_db)
    return PytestSuite(
        name=name,
        path=path.relative_to(_TESTS_ROOT.parent).as_posix(),
        extra_args=directory.extra_args if directory is not None else (),
        owns_db=owns_db,
        isolation=directives.isolation,
        in_full_run=directory.in_full_run if directory is not None else True,
        timeout_seconds=directives.timeout,
        opt_in_marker=directives.opt_in_marker,
        concurrency=directives.concurrency,
    )


def _selected_suites(
    suites: list[PytestSuite], patterns: list[str]
) -> list[PytestSuite]:
    """The suites a run's patterns select. No pattern: every suite in full
    runs. A pattern selects every suite whose name contains it -- except an
    opt-in file, which only a pattern equal to its name selects."""
    if not patterns:
        return [s for s in suites if s.in_full_run and not s.opt_in_marker]
    return [
        s
        for s in suites
        if (
            s.name in patterns
            if s.opt_in_marker
            else any(p in s.name for p in patterns)
        )
    ]


# One job PER FILE, for the subdirectory suites as for the root gates below.
# A directory run as one pytest process ran its files one after another behind
# ONE file timeout, so the directory's time was the sum of its files' and grew
# with every file added: the database directory went from 20 s to past its
# 180 s budget and was killed mid-teardown with every file in it reported as
# one failure. As separate jobs each file runs in its kind's lane with its own
# timeout and its own row in the summary, and a database-owning file waits only
# for its own provisioned tables. No fixture here is session-scoped, so a file
# pays nothing it did not already pay per module. `pytest:db` (or any prefix)
# as a pattern still selects the whole directory.
def _suite_stem(directory: _PytestDir, path: Path) -> str:
    """A file's job name inside its directory: its stem, prefixed by its
    subdirectories for a recursive directory (``ops/test_scheduler.py`` →
    ``ops_test_scheduler``), so two files of one stem never share a name."""
    relative = path.relative_to(_TESTS_ROOT.parent / directory.path)
    return "_".join((*relative.parent.parts, relative.stem))


#: Every tree whose ``test_*.py`` files this runner runs: the scripts, the
#: gates' ``tests/`` (which holds every ``tests/`` pytest directory) and each
#: pytest directory outside it. A gate that judges every test scans these, so
#: a suite the runner gains is judged with no edit to the gate -- the timing
#: gate once scanned ``scripts/`` and ``tests/`` only, and the job engine's
#: 154 files carried 44 machine-speed assertions it never saw.
TEST_TREES: tuple[str, ...] = (
    "scripts",
    "tests",
    *(d.path for d in _PYTEST_DIRS if not d.path.startswith("tests/")),
)

_SUBDIR_PYTEST_SUITES = [
    _pytest_suite(f"pytest:{d.label}:{_suite_stem(d, path)}", path, d)
    for d in _PYTEST_DIRS
    for path in sorted(
        (_TESTS_ROOT.parent / d.path).rglob("test_*.py")
        if d.recursive
        else (_TESTS_ROOT.parent / d.path).glob("test_*.py")
    )
]

# The repo-hygiene gates live at the ROOT of tests/ — the error contract, the
# banned-construct scans, the dead-settings check — and belong to none of the
# subdirectory suites above, so `hyper-test` never ran them: a green run said
# nothing about any of them, and they were reachable only through a bare
# `uv run pytest tests/`.
#
# One job PER GATE FILE, not one job for the directory. The gates are
# independent whole-tree scans; as a single job they ran one after another
# behind one file timeout, and once there were ~50 of them the job took longer
# than that timeout on a quiet machine — the run reported the gate suite as
# hung while every gate in it was passing. As separate jobs they run in the
# unit lanes like any other file, each named in the summary, each with its own
# timeout. The list is read from the directory, so a new gate is a new job
# without an edit here; `pytest:gates` in a pattern still selects all of them.
_GATE_PYTEST_SUITES = [
    _pytest_suite(f"pytest:gates:{path.stem}", path)
    for path in sorted(_TESTS_ROOT.glob("test_*.py"))
]

PYTEST_SUITES = [*_SUBDIR_PYTEST_SUITES, *_GATE_PYTEST_SUITES]


# ── Output ────────────────────────────────────────────────────────────────


def _select_concurrency(
    metas: dict[str, TestMeta],
    suites: list[PytestSuite],
    *,
    exclusive: bool,
) -> tuple[dict[str, TestMeta], list[PytestSuite]]:
    """The files of the exclusive lane (``exclusive=True``) or every other
    file -- the two stages ``--only-exclusive`` / ``--skip-exclusive`` split
    a run into. Exclusive files measure the machine (thread scaling) and run
    one at a time with the whole host; as a stage of their own they run
    beside the suite instead of serially in front of it."""
    kept = {
        name: meta
        for name, meta in metas.items()
        if (meta.concurrency == _CONCURRENCY_EXCLUSIVE) is exclusive
    }
    kept_suites = [
        s for s in suites if (s.concurrency == _CONCURRENCY_EXCLUSIVE) is exclusive
    ]
    return kept, kept_suites


#: The most parts ``--shard`` splits a run into.
SHARD_MAX = 64


@dataclass(frozen=True, slots=True)
class Shard:
    """Part ``index`` of ``count`` of a run (``--shard=K/N``, 1-based)."""

    index: int
    count: int

    @property
    def label(self) -> str:
        return f"{self.index}/{self.count}"


def parse_shard(raw: str) -> Shard | None:
    """``K/N`` with ``1 <= K <= N <= SHARD_MAX`` as a Shard, else None."""
    index, sep, count = raw.partition("/")
    if not (sep and index.isascii() and index.isdigit()):
        return None
    if not (count.isascii() and count.isdigit()):
        return None
    k, n = int(index), int(count)
    return Shard(k, n) if 1 <= k <= n <= SHARD_MAX else None


def script_budget(meta: TestMeta) -> int:
    """The wall-clock seconds a script file is given, before the run's scale:
    its declared timeout, else its kind's default."""
    return meta.timeout_seconds or (
        E2E_TIMEOUT_SECONDS if meta.kind == "e2e" else TEST_TIMEOUT_SECONDS
    )


def suite_budget(suite: PytestSuite) -> int:
    """The wall-clock seconds a pytest file is given, before the run's scale."""
    return suite.timeout_seconds or TEST_TIMEOUT_SECONDS


def select_shard(
    metas: dict[str, TestMeta],
    suites: list[PytestSuite],
    shard: Shard,
) -> tuple[dict[str, TestMeta], list[PytestSuite]]:
    """The files of ``shard``: every selected file is dealt, heaviest first by
    its budget (ties by name), to the part with the least budget so far (ties
    to the lower part). Deterministic -- every part computes the same deal
    from the same selection, so the parts are disjoint and together are the
    whole, and a failed part re-runs exactly its own files -- and balanced by
    the runner's own statement of what each file costs, which needs no
    history a fresh CI runner lacks."""
    jobs = [(script_budget(m), f"script:{name}") for name, m in metas.items()]
    jobs += [(suite_budget(s), f"suite:{s.name}") for s in suites]
    loads = [0] * shard.count
    mine: set[str] = set()
    for budget, key in sorted(jobs, key=lambda job: (-job[0], job[1])):
        target = min(range(shard.count), key=lambda part: (loads[part], part))
        loads[target] += budget
        if target == shard.index - 1:
            mine.add(key)
    kept = {name: m for name, m in metas.items() if f"script:{name}" in mine}
    kept_suites = [s for s in suites if f"suite:{s.name}" in mine]
    return kept, kept_suites


def _result_failed(r: TestResult) -> bool:
    """A file failed: it exited non-zero (crash, timeout, kill) or counted a
    failed check. The one rule the summary, the flaky rerun and --fail-fast
    all read."""
    return r.exit_code != 0 or r.failed > 0


#: Seconds between the run's progress lines while files are running.
PROGRESS_INTERVAL_S = 60.0
#: Running files a progress line names before it says how many more.
PROGRESS_NAMES_SHOWN = 6


def _clock(seconds: float) -> str:
    """A duration as 1h02m, 12m05s or 9s."""
    whole = int(max(seconds, 0.0))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


@dataclass(slots=True)
class RunProgress:
    """How far the run has got: files finished out of the files selected.

    Every result line ends with it and a progress line repeats it while files
    run, so a reader of a long run -- a CI log above all -- can tell whether
    five files remain or five thousand."""

    total: int = 0
    done: int = 0
    started: float = 0.0

    def begin(self, total: int) -> None:
        self.total, self.done, self.started = total, 0, time.perf_counter()

    def status(self) -> str:
        """'412/2014 (20%), 12m05s elapsed, ~48m left' -- the estimate is the
        pace so far applied to what remains."""
        if self.total <= 0:
            return ""
        elapsed = time.perf_counter() - self.started
        pct = 100 * self.done // self.total
        left = elapsed / self.done * (self.total - self.done) if self.done else 0.0
        remaining = self.done and self.done < self.total
        estimate = f", ~{_clock(left)} left" if remaining else ""
        return f"{self.done}/{self.total} ({pct}%), {_clock(elapsed)} elapsed{estimate}"

    def finished_one(self) -> str:
        """Count one finished file; the suffix its result line carries."""
        self.done += 1
        return f"  [{self.status()}]" if self.total > 0 else ""


#: This run's progress (one runner, one event loop: no other writer).
_run_progress = RunProgress()


def _print_result(r: TestResult) -> None:
    if r.uncounted:
        count_str = "ok*"  # exit-0, no counts printed — see end-of-run note
    elif r.total > 0:
        count_str = f"{r.passed}/{r.total}"
    else:
        count_str = "?"
    elapsed_str = f"{r.elapsed_ms:.0f}ms"
    retry_tag = "  (flaky: retried)" if r.retries > 0 else ""
    progress = _run_progress.finished_one()
    if _result_failed(r):
        logger.opt(raw=True).info(
            f"  FAIL  {r.name:<40} {count_str:>10}  {elapsed_str:>8}{retry_tag}"
            f"{progress}\n"
        )
    else:
        logger.opt(raw=True).info(
            f"  pass  {r.name:<40} {count_str:>10}  {elapsed_str:>8}{retry_tag}"
            f"{progress}\n"
        )


def _report_selection(
    run_sel: RunSelection, change_args: AffectedArgs, project_dir: Path
) -> None:
    """What --affected chose and why, one line per file, into the transcript."""
    changes = run_sel.changes
    selection = run_sel.selection
    assert changes is not None and selection is not None
    logger.info(
        "Affected: {n} changed file(s) since {rev} — {rule}",
        n=len(changes.paths),
        rev=changes.base.rev,
        rule=changes.base.rule,
    )
    for path in changes.paths:
        logger.opt(raw=True).info(f"  changed  {path}\n")
    for path in changes.comment_only:
        logger.opt(raw=True).info(f"  comments {path} (same AST: reaches nothing)\n")
    reached = len(run_sel.chosen) + len(run_sel.outside)
    logger.info(
        "Affected: {reached} of {considered} file(s) reached; {skipped} "
        "unchanged since their last pass{cache}; graph {graph_ms:.0f} ms, "
        "keys {keys_ms:.0f} ms",
        reached=reached,
        considered=run_sel.considered,
        skipped=len(run_sel.skipped),
        cache=" (--no-cache: run anyway)" if change_args.no_cache else "",
        graph_ms=run_sel.graph_ms,
        keys_ms=run_sel.keys_ms,
    )
    skipped = {s.job: s for s in run_sel.skipped}
    for job, chosen in sorted(run_sel.chosen.items()):
        hit = skipped.get(job)
        state = f"skip (unchanged since pass at {hit.passed_at})" if hit else "run "
        more = f" (+{chosen.reasons - 1} more)" if chosen.reasons > 1 else ""
        logger.opt(raw=True).info(
            f"  {state}  {job:<44} ← {chosen.reason} [{chosen.via}]{more}\n"
        )
    for job in run_sel.outside:
        logger.opt(raw=True).info(
            f"  run   {job:<44} ← outside {run_sel.root}: nothing can say it is "
            "unaffected\n"
        )
    for path in selection.unreached:
        logger.opt(raw=True).info(f"  (reaches no test)  {path}\n")
    if selection.global_changed:
        logger.warning(
            "{files} changed: every test depends on it, so every test is selected",
            files=", ".join(selection.global_changed),
        )
    if selection.native_changed:
        logger.warning(
            "A change under zig/ reaches every file that imports the native "
            "extension — nearly all of them; that is what a native change affects"
        )
        if run_sel.native_stale(project_dir):
            logger.warning(
                "zig/ changed after the {build} extension was built: the run "
                "tests the old build (and its passes stand) until "
                "`uv run hyper-build` rebuilds it",
                build=run_sel.context.native_build,
            )


def _write_affected_only_summary(
    path: Path, run_sel: RunSelection, native_build: str
) -> None:
    """The run summary of an --affected run that had nothing left to run."""
    payload = {
        "run": {
            "started": local_now().isoformat(),
            "duration_s": 0.0,
            "native_build": native_build,
            "native_optimize": VARIANT_OPTIMIZE_MODES[native_build],
            "full": False,
            "affected": run_sel.to_json(),
            "totals": {
                "files_passed": 0,
                "files_failed": 0,
                "tests_passed": 0,
                "tests_failed": 0,
                "flaky_retried": 0,
            },
        },
        "files": [],
    }
    with contextlib.suppress(OSError):
        path.write_text(json.dumps(payload, indent=2))


def _refused_result(name: str, reason: str) -> TestResult:
    """The result of a file that was not run because its database was never
    made ready: a failure that says which database and why, instead of the
    file starting and failing at its first CREATE TABLE."""
    logger.error("{name}: not run — {reason}", name=name, reason=reason)
    return TestResult(
        name=name, failed=1, total=1, exit_code=1, error=f"not run: {reason}"
    )


# ── Async main ────────────────────────────────────────────────────────────


async def _async_main(
    scripts: list[Path],
    metas: dict[str, TestMeta],
    pytest_suites: list[PytestSuite],
    project_dir: Path,
    python: str,
    force_serial: bool,
    gentle_fraction: float = 0.0,
    fail_fast: bool = False,
) -> tuple[list[TestResult], dict[str, dict[str, object]]]:
    """Run all tests with maximum parallelism via asyncio.

    Returns the per-file results plus a `run_info` map (keyed by the same
    name each `TestResult` carries) recording the kind, concurrency, and the
    EFFECTIVE timeout each file ran under — used to build the machine-readable
    run summary.
    """
    # SIGTERM stops the run the way Ctrl-C does: the main task is cancelled,
    # every running file's coroutine unwinds through the finally that kills
    # its whole tree, and `main` drops the run's databases. Left at its default
    # disposition the signal ended this process on the spot — no finally, no
    # atexit — and every file it was running, with every server those files
    # had started, carried on under init, still connected to a database that
    # `--prune-dbs` then kept because it was in use.
    main_task = asyncio.current_task()
    if main_task is not None:
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGTERM, _cancel_for_sigterm, main_task
        )

    # Semaphores control concurrency per category. Defaults are tuned for
    # workstations / dev servers with high somaxconn + listen_backlog. CI
    # environments often have small TCP accept queues — the postgres image
    # ships with listen_backlog=128 and a single GHA runner trying to open
    # ~166 simultaneous connections (50+20+13 procs × pool_size=2) overflows
    # it and gets the kernel ECONNREFUSED.
    #
    # Override modes (most → least specific):
    #   HYPER_TEST_{UNIT,DB,E2E}_CONCURRENCY=N   per-category cap
    #   HYPER_TEST_PROFILE=ci                    apply the CI preset below
    _ci = os.environ.get("HYPER_TEST_PROFILE") == "ci"
    # CI preset is conservative (6/3/2 on a 4-core runner, proportionally less
    # on fewer cores: hostlanes.ci_lane_widths) because the postgres image's
    # accept queue + per-connection fork() rate can't keep up with the
    # workstation defaults. Even small bursts trigger ECONNREFUSED.
    #
    # Off CI the database-touching caps scale with the machine. PostgreSQL
    # forks a backend per connection, so the ceiling that matters is the
    # host's, not a number that was right when the suite was smaller: at 563
    # files with a database per e2e file, a fixed 20/13 on a ten-core box
    # overran the postmaster — it accepted the connection and could not answer
    # the startup packet inside the connect budget, failing a different file
    # every run. Measured there: 20/13 lost 4 files in 235.4s, 10/6 lost none
    # in 197.3s, so the lower caps cost nothing. Unit files open no database
    # and keep their cap.
    #
    # These are the HOST's widths, not this run's (testkit.hostlanes): every
    # runner on the host computes the same numbers from the same cores and
    # memory and draws from the same lane files, so three concurrent targeted
    # runs share ten database lanes instead of taking ten each. The database
    # and e2e classes are the DDL-heavy ones — `hyper setup`, table creation,
    # TRUNCATE — and their measured-safe widths (10/6 on ten cores) now bound
    # the host's PostgreSQL, which is what they were measured against.
    # CPU is the ceiling on each class; memory is what sizes it.
    widths = host_lane_widths(
        _budget, usable_cores(), ci=_ci, low=LOW_CONCURRENCY_LIMIT
    )

    def _width(env_var: str, default: int) -> int:
        # env-boundary: suite-local runner knob, not a framework setting.
        raw = os.environ.get(env_var)
        if raw and ascii_digits(raw) and int(raw) > 0:
            return int(raw)
        return default

    global _defaults_used
    identity = RunnerIdentity(pid=os.getpid(), checkout=str(project_dir))
    class_widths = {
        "unit": _width("HYPER_TEST_UNIT_CONCURRENCY", widths.unit),
        "db": _width("HYPER_TEST_DB_CONCURRENCY", widths.db),
        "e2e": _width("HYPER_TEST_E2E_CONCURRENCY", widths.e2e),
        "shared": widths.shared,  # sequential, host-wide: one shared database
        "low": widths.low,
        "exclusive": widths.exclusive,
    }
    _defaults_used = (class_widths["unit"], class_widths["db"], class_widths["e2e"])
    _lane_pools.clear()
    for lane_class, width in class_widths.items():
        # --serial runs one of THIS run's files at a time in each class; a
        # gentle run (--affected, --gentle) holds only its share of the
        # database and end-to-end lanes. The host's width is unchanged either
        # way, so other runners are not narrowed by it.
        if force_serial:
            local_cap = 1
        elif gentle_fraction > 0.0 and lane_class in GENTLE_CLASSES:
            local_cap = gentle_cap(width, gentle_fraction)
        else:
            local_cap = 0
        _lane_pools[lane_class] = LanePool(
            name=lane_class,
            width=width,
            identity=identity,
            root=_lane_root[0],
            stats=_lane_stats,
            local_cap=local_cap,
        )
    sem_unit = _lane_pools["unit"]
    sem_db = _lane_pools["db"]

    # E2E tests sharing the same app database must be serialized
    # to avoid DDL races (CREATE TABLE, ALTER TABLE, CREATE INDEX).
    app_db_sems: dict[str, asyncio.Semaphore] = {}

    sem_map = {
        "unit": sem_unit,
        "db_isolated": sem_db,
        "db_django": sem_db,
        "db_shared": _lane_pools["shared"],
        "e2e": _lane_pools["e2e"],
    }

    # Dedicated class for files marked `# hyper-test-concurrency: low` — they
    # take a lane of it INSTEAD of their kind's.
    sem_low = _lane_pools["low"]

    # Per-file run metadata for the machine-readable summary, keyed by the
    # name each TestResult carries.
    run_info: dict[str, dict[str, object]] = {}

    # Assign a target for every file that owns its tables: a schema in the run's
    # one database by default, a database of its own where the file declared
    # that a schema is not enough.
    targets: dict[str, DbTarget] = {}  # test_stem -> its own tables
    e2e_targets: dict[str, DbTarget] = {}  # "isolated:app" group -> its own
    # test_stem -> {alias: target}, from `# hyper-test-databases:`.
    extra_targets: dict[str, dict[str, DbTarget]] = {}
    # Every database here is a slot leased from the host's pool (see
    # "Database lifecycle"): the run's single database on its first schema
    # target, and one slot per target that needs a whole database. Leasing is
    # a lock on a file, so it is done here, synchronously; making the slots
    # ready (reset, or create) is the provisioning below, overlapped with the
    # run.
    run_db_holder: list[str] = []

    def _run_db() -> str:
        if not run_db_holder:
            run_db_holder.append(_lease_database())
        return run_db_holder[0]

    idx = 0
    for name in sorted(metas):
        meta = metas[name]
        # db_django resolves its connection through Django, which reads
        # PGDATABASE and knows nothing about the locator's search path, so it
        # keeps a database of its own whatever the file declared.
        wants_db = meta.isolation == _ISOLATION_DATABASE or meta.kind == "db_django"
        if meta.kind in ("db_isolated", "db_django"):
            idx += 1
            targets[name] = (
                DbTarget(database=_lease_database())
                if wants_db
                else DbTarget(database=_run_db(), schema=runner_schema_name(idx))
            )
        elif meta.kind == "e2e" and meta.app_db.startswith("isolated:"):
            # One target per isolated group (by default, per file).
            if meta.app_db not in e2e_targets:
                idx += 1
                tag = meta.app_db.split(":", 1)[1]
                e2e_targets[meta.app_db] = (
                    DbTarget(database=_lease_database())
                    if wants_db
                    else DbTarget(database=_run_db(), schema=e2e_schema_name(tag))
                )
        # A file that asked for a SECOND store is asking to observe something
        # that only exists when two of them differ, and the two it is handed are
        # two DATABASES: the marker predates schemas, the one file using it
        # points a connection-manager alias at its extra, and a difference
        # proven between two databases is the stronger statement. Extras are
        # slots like every other database the runner hands out.
        for alias in meta.extra_dbs:
            idx += 1
            extra_targets.setdefault(name, {})[alias] = DbTarget(
                database=_lease_database()
            )

    # A pytest file that owns tables is given them exactly as a db_isolated
    # script is, in the same batch, keyed by its job name.
    for suite in pytest_suites:
        if not suite.owns_db:
            continue
        idx += 1
        targets[suite.name] = (
            DbTarget(database=_lease_database())
            if suite.isolation == _ISOLATION_DATABASE
            else DbTarget(database=_run_db(), schema=runner_schema_name(idx))
        )
    # ── Every leased slot is made ready BEFORE any file runs ──────────────
    # Creating a slot the pool lacks, or finding an existing one empty, is a
    # few round trips; a slot that is not empty is set aside and replaced
    # rather than reset here (see _ready_slots). What this decides is whether
    # the run goes ahead at all: a database that could not be made ready
    # refuses the run by name, here, before a single file has started —
    # never a warning followed by hundreds of files failing against a
    # database with no `public` schema.
    t0 = time.perf_counter()
    leased = [lease.name for lease in _leases]
    readiness = (
        await asyncio.to_thread(
            _ready_slots, leased, existing_slot_databases(_slot_pool.tag)
        )
        if leased
        else SlotReadiness()
    )
    _provisioning.requested = len(leased)
    _provisioning.created = sum(
        1 for r in readiness.ready if r.state is SlotState.CREATED
    )
    _provisioning.reused = sum(
        1 for r in readiness.ready if r.state is SlotState.REUSED
    )
    _provisioning.failed = len(readiness.failed)
    _provisioning.set_aside = len(readiness.set_aside)
    if readiness.failed:
        raise RunRefused(readiness.failed)
    for report in readiness.set_aside:
        logger.info(
            "set aside {name}: {detail}; another slot serves in its place and "
            "{name} is reset as the run releases it",
            name=report.name,
            detail=report.detail,
        )
    # Point every target at the slot that serves in place of the one it was
    # assigned (the same slot, unless that one was set aside).
    serving = readiness.serving
    for by_name in (targets, e2e_targets):
        for key, target in by_name.items():
            by_name[key] = replace(
                target, database=serving.get(target.database, target.database)
            )
    for by_alias in extra_targets.values():
        for alias, target in by_alias.items():
            by_alias[alias] = replace(
                target, database=serving.get(target.database, target.database)
            )
    run_db = serving.get(run_db_holder[0], run_db_holder[0]) if run_db_holder else ""

    # ── The run database's schemas, overlapped with the run ───────────────
    # The shared extensions and one schema per file are made in the
    # background while every file that needs no schema is already running;
    # each such file waits for ITS OWN schema. A schema that could not be
    # made is not waited into existence: its file is not run, and says why.
    all_targets = (
        list(targets.values())
        + list(e2e_targets.values())
        + [t for by_alias in extra_targets.values() for t in by_alias.values()]
    )
    schema_names = sorted({t.schema for t in all_targets if t.schema})

    ready: dict[str, asyncio.Event] = {
        t.key: asyncio.Event() for t in all_targets if t.schema
    }
    #: Target key → why that target was never made ready. A file waiting on a
    #: key here is reported, not run.
    refused: dict[str, str] = {}
    provision_task: asyncio.Task | None = None
    if schema_names:
        loop = asyncio.get_running_loop()

        def _provision_blocking() -> SchemaProvision:
            """Install the extensions and create every schema. Threaded."""
            made = _prepare_run_database(run_db, schema_names)
            for schema in schema_names:
                if schema not in made.present:
                    refused[f"{run_db}.{schema}"] = (
                        f"schema {schema} could not be created in {run_db}: "
                        f"{made.detail or '(PostgreSQL said nothing)'}"
                    )
            # Settle every schema together. They were made in one round trip,
            # so there is nothing to stagger, and a file that waited
            # per-schema would only be waiting on the same statement.
            for schema in schema_names:
                event = ready[f"{run_db}.{schema}"]
                loop.call_soon_threadsafe(event.set)
            return made

        async def _provision() -> None:
            made = await asyncio.to_thread(_provision_blocking)
            _provisioning.schemas_requested = len(schema_names)
            _provisioning.schemas_created = len(made.present)
            _provisioning.elapsed_s = time.perf_counter() - t0
            logger.info(
                "Leased {ready}/{total} database(s) ({reused} reused, {created} "
                "created, {set_aside} set aside) and {schemas}/{schemas_total} "
                "schema(s) in {elapsed_ms:.0f}ms (schemas overlapped with the run)",
                ready=_provisioning.created + _provisioning.reused,
                reused=_provisioning.reused,
                created=_provisioning.created,
                set_aside=_provisioning.set_aside,
                total=len(leased),
                schemas=len(made.present),
                schemas_total=len(schema_names),
                elapsed_ms=_provisioning.elapsed_s * 1000,
            )
            if len(made.present) < len(schema_names):
                print(
                    f"\n⚠ {len(schema_names) - len(made.present)} of "
                    f"{len(schema_names)} schema(s) could not be created in "
                    f"{run_db}; their files are not run: "
                    f"{made.detail or '(PostgreSQL said nothing)'}",
                    flush=True,
                )

        provision_task = asyncio.create_task(_provision())
    elif leased:
        _provisioning.elapsed_s = time.perf_counter() - t0
        logger.info(
            "Leased {ready}/{total} database(s) ({reused} reused, {created} "
            "created, {set_aside} set aside) in {elapsed_ms:.0f}ms",
            ready=_provisioning.created + _provisioning.reused,
            reused=_provisioning.reused,
            created=_provisioning.created,
            set_aside=_provisioning.set_aside,
            total=len(leased),
            elapsed_ms=_provisioning.elapsed_s * 1000,
        )

    # One `ps` per tick covers every file running at that moment, which is what
    # keeps the measurement affordable at 50 concurrent children. A file that
    # finishes inside one tick reports no peak and teaches the admission policy
    # nothing — which is correct, because a file that short is not the reason a
    # machine runs out of memory.
    async def _sample_memory() -> None:
        while True:
            await asyncio.sleep(ADMISSION_POLL_S)
            # The process table is read off the loop; the snapshot is applied
            # on it, the one thread that tracks and untracks files.
            tree = await asyncio.to_thread(_rss_sampler.reader)
            _rss_sampler.apply(tree)
            # And what the files other runners hold lanes for weigh, from the
            # same snapshot: the admission's live total is the host's.
            _foreign_live_mb[0] = await asyncio.to_thread(_measure_foreign_live, tree)
            _host_peak_live_mb[0] = max(_host_peak_live_mb[0], _host_live_total_mb())
            # The same snapshot that records peaks enforces ceilings. A file
            # over its ceiling is killed here rather than left to take the host
            # down: admission decided whether it started, and this is the only
            # thing that decides what it may grow to.
            _enforce_rss_ceiling()
            # The run's own ceiling. A hundred files each under their ceiling
            # add up to the host; when the live total passes the budget the
            # heaviest file in flight is stopped, one per tick, until it does
            # not. Admission should have prevented this; this is what keeps
            # the host alive when a file cost more than its history said.
            if _rss_sampler.note_live_total() > _budget.limit_mb:
                if _rss_sampler.breach_heaviest_live(_budget.limit_mb):
                    _enforce_rss_ceiling()

    sampler_task = asyncio.create_task(_sample_memory())

    # Progress: every result line carries done/total, and while files run a
    # line every PROGRESS_INTERVAL_S says how far the run is and what is
    # running -- a long file (or the exclusive lane) is otherwise silence.
    _run_progress.begin(len(metas) + len(pytest_suites))

    async def _report_progress() -> None:
        while True:
            await asyncio.sleep(PROGRESS_INTERVAL_S)
            running = sorted(_tracked_procs)
            shown = ", ".join(running[:PROGRESS_NAMES_SHOWN])
            if len(running) > PROGRESS_NAMES_SHOWN:
                shown += f", +{len(running) - PROGRESS_NAMES_SHOWN} more"
            logger.opt(raw=True).info(
                f"  progress: {_run_progress.status()} -- {len(running)} running"
                f"{': ' + shown if shown else ''}\n"
            )

    progress_task = asyncio.create_task(_report_progress())

    def _primary_target(meta: TestMeta, name: str) -> DbTarget | None:
        """Where this file's own tables live, or None if it was given none."""
        if meta.kind in ("db_isolated", "db_django"):
            return targets.get(name)
        if meta.kind == "e2e":
            return e2e_targets.get(meta.app_db)
        return None

    def _targets_for(meta: TestMeta, name: str) -> list[DbTarget]:
        """Everything this file waits on — its own, then any extras.

        A file given a second database must wait for THAT one too: starting it
        with only its primary ready would hand it a locator naming a database
        that does not exist yet, which is the same failure, arriving later and
        looking like the test's fault.
        """
        primary = _primary_target(meta, name)
        extras = list(extra_targets.get(name, {}).values())
        return ([primary] if primary else []) + extras

    async def _await_targets(wanted: list[DbTarget]) -> str:
        """Wait for each target; return why any was never made ready."""
        for target in wanted:
            event = ready.get(target.key)
            if event is not None:
                await event.wait()
        return "; ".join(refused[t.key] for t in wanted if t.key in refused)

    # Build async tasks
    tasks: list[asyncio.Task[TestResult]] = []

    async def _run_e2e_serialized(
        path: Path,
        py: str,
        env: dict[str, str] | None,
        app_db: str,
        sem: LanePool,
        timeout: int,
        max_rss_mb: int,
        whole_host: bool = False,
    ) -> TestResult:
        """Run an e2e test, serialized with other tests using the same app DB."""
        if app_db:
            if app_db not in app_db_sems:
                app_db_sems[app_db] = asyncio.Semaphore(1)
            async with app_db_sems[app_db]:
                return await _run_test(
                    path,
                    py,
                    env_override=env,
                    sem=sem,
                    timeout=timeout,
                    max_rss_mb=max_rss_mb,
                    whole_host=whole_host,
                )
        return await _run_test(
            path,
            py,
            env_override=env,
            sem=sem,
            timeout=timeout,
            max_rss_mb=max_rss_mb,
            whole_host=whole_host,
        )

    async def _run_file(
        meta: TestMeta,
        env: dict[str, str] | None,
        sem: LanePool,
        whole_host: bool = False,
    ) -> TestResult:
        """Run one script file, retrying once if it is flaky-quarantined.

        A file marked `# hyper-test-flaky` that fails is rerun exactly once in
        a fresh subprocess with the same env/timeout. If the retry passes the
        file counts as passed; a retry that also fails is a normal failure.
        Either way the returned result records that a retry occurred.
        """
        # Wait for this file's own databases only — before taking a concurrency
        # slot, so a file blocked on provisioning never holds a lane closed.
        refusal = await _await_targets(_targets_for(meta, meta.path.stem))
        if refusal:
            return _refused_result(meta.path.stem.replace("test_", ""), refusal)

        async def _once() -> TestResult:
            if meta.kind == "e2e":
                return await _run_e2e_serialized(
                    meta.path,
                    python,
                    env,
                    meta.app_db,
                    sem,
                    timeout=script_budget(meta),
                    max_rss_mb=meta.max_rss_mb,
                    whole_host=whole_host,
                )
            return await _run_test(
                meta.path,
                python,
                env_override=env,
                sem=sem,
                timeout=script_budget(meta),
                max_rss_mb=meta.max_rss_mb,
                whole_host=whole_host,
            )

        result = await _once()
        if meta.flaky_reason and _result_failed(result):
            retry = await _once()
            retry.retries = 1
            return retry
        return result

    def _extra_db_env(name: str) -> dict[str, str]:
        """The locator pair for each database this file asked for by alias."""
        env: dict[str, str] = {}
        for alias, target in extra_targets.get(name, {}).items():
            env[f"{_EXTRA_DB_ENV_NAME}{alias.upper()}"] = target.database
            env[f"{_EXTRA_DB_ENV_URL}{alias.upper()}"] = target.url
        return env

    def _locator_env(target: DbTarget) -> dict[str, str]:
        """Every locator a subprocess reads, all naming the same tables.

        The native driver takes the schema off the URL and applies it as a
        connection startup parameter; libpq clients in the same subprocess
        (``psql``, a Django connection) read ``PGOPTIONS``. Both are set for a
        schema target so the answer cannot depend on which library asked.
        """
        env = {
            "DATABASE_URL": target.url,
            "HYPER_DATABASE_URL": target.url,
            "PGDATABASE": target.database,
        }
        if target.pg_options:
            env["PGOPTIONS"] = target.pg_options
        return env

    def _env_for(meta: TestMeta, name: str) -> dict[str, str] | None:
        extras = _extra_db_env(name)
        target = _primary_target(meta, name)
        if target is None:
            return extras or None
        if meta.kind == "db_django":
            # Django resolves through PGDATABASE and its own settings, so it is
            # given a database and nothing else to misread.
            return {"PGDATABASE": target.database, **extras}
        if meta.kind == "e2e" and not meta.app_db.startswith("isolated:"):
            return extras or None
        return {**_locator_env(target), **extras}

    def _record_run_info(meta: TestMeta) -> None:
        effective_timeout = script_budget(meta)
        run_info[meta.path.stem.replace("test_", "")] = {
            "kind": meta.kind,
            "concurrency": meta.concurrency,
            "timeout_s": scaled_timeout(effective_timeout),
        }

    # ── Exclusive lane ────────────────────────────────────────────────────
    # Files marked `# hyper-test-concurrency: exclusive` measure the machine
    # itself — thread-scaling gates whose assertions compare throughput at 1
    # and N threads. Run inside the parallel fleet, such a measurement samples
    # the OS scheduler under a 489-file load, not the code under test, and the
    # gate fails or passes on which scheduling window it happens to draw. They
    # run FIRST, one at a time, before any parallel task exists — the only
    # moment the run can hand a file a quiet machine. The machine is the
    # host, so each takes EVERY lane of every class host-wide: no other
    # runner starts a file until it ends, and it starts only once every file
    # other runners had in flight has ended.
    exclusive_results: list[TestResult] = []
    # --fail-fast: the first file to fail, after which nothing more starts.
    stopped_by: str | None = None
    for name in sorted(metas):
        meta = metas[name]
        if meta.concurrency != _CONCURRENCY_EXCLUSIVE:
            continue
        _record_run_info(meta)
        r = await _run_file(
            meta, _env_for(meta, name), _lane_pools["exclusive"], whole_host=True
        )
        exclusive_results.append(r)
        _print_result(r)
        if fail_fast and _result_failed(r):
            stopped_by = r.name
            break

    for name in sorted(metas):
        if stopped_by is not None:
            break
        meta = metas[name]
        if meta.concurrency == _CONCURRENCY_EXCLUSIVE:
            continue  # already ran, alone, above
        # A `low` file is capped by the dedicated low semaphore INSTEAD of its
        # kind's; everything else about its kind is unchanged.
        if meta.concurrency == _CONCURRENCY_LOW:
            sem = sem_low
        else:
            sem = sem_map.get(meta.kind, sem_unit)
        _record_run_info(meta)
        tasks.append(
            asyncio.create_task(_run_file(meta, _env_for(meta, name), sem), name=name)
        )

    async def _run_suite(suite: PytestSuite) -> TestResult:
        """Run one pytest file, after its own tables exist if it owns any,
        in the lane its concurrency declares (exclusive: every lane of every
        class, host-wide, as an exclusive script takes)."""
        target = targets.get(suite.name)
        exclusive = suite.concurrency == _CONCURRENCY_EXCLUSIVE
        if exclusive:
            lane = _lane_pools["exclusive"]
        elif suite.concurrency == _CONCURRENCY_LOW:
            lane = sem_low
        else:
            lane = sem_unit if target is None else sem_db
        if target is None:
            return await _run_pytest_subprocess(
                suite, project_dir, python, sem=lane, whole_host=exclusive
            )
        refusal = await _await_targets([target])
        if refusal:
            return _refused_result(suite.name, refusal)
        return await _run_pytest_subprocess(
            suite,
            project_dir,
            python,
            env_override=_locator_env(target),
            sem=lane,
            whole_host=exclusive,
        )

    # Pytest suites as async subprocess tasks
    for suite in pytest_suites:
        if stopped_by is not None:
            break
        run_info[suite.name] = {
            "kind": "db_isolated" if suite.owns_db else "unit",
            "concurrency": suite.concurrency,
            "timeout_s": scaled_timeout(suite_budget(suite)),
        }
        tasks.append(asyncio.create_task(_run_suite(suite), name=suite.name))

    # Gather all results (exclusive-lane files already ran and printed)
    results: list[TestResult] = list(exclusive_results)
    for coro in asyncio.as_completed(tasks):
        r = await coro
        results.append(r)
        _print_result(r)
        if fail_fast and _result_failed(r):
            stopped_by = r.name
            break
    if stopped_by is not None:
        # Every file still waiting or running is cancelled. Each one's own
        # stop path kills its whole process tree (_exec_subprocess's
        # finally), so cancelling is the same stop a Ctrl-C makes, file by
        # file; awaiting them lets those finally blocks finish before the
        # run's databases are released.
        unfinished = [t for t in tasks if not t.done()]
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)
        not_started = len(metas) + len(pytest_suites) - len(results) - len(unfinished)
        logger.warning(
            "--fail-fast: {name} failed; cancelled {stopped} unfinished file(s) "
            "(running or waiting for a lane) and started {skipped} fewer "
            "-- the summary counts only what finished",
            name=stopped_by,
            stopped=len(unfinished),
            skipped=not_started,
        )

    # Every file has run, so every database it waited on is settled; this only
    # collects the provisioning task (and its summary line) before the caller
    # drops the databases.
    if provision_task is not None:
        await provision_task

    progress_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await progress_task
    sampler_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await sampler_task

    return results, run_info


# ── Main ──────────────────────────────────────────────────────────────────


# Every flag the runner understands. Anything else that starts with "-" is
# rejected up front (see main()). Positional words are test-name patterns.
#
# This is the ONE list, and scripts/test_runner_cli.py checks it against the
# usage text: a flag the docstring advertises and this set omits is rejected by
# the validator before its own handler is ever reached. That is how
# `--prune-dbs` — documented in the usage above, in docs/testing.md, and fully
# implemented in main() — became unreachable while remaining the documented way
# to reclaim a cluster full of databases abandoned by killed runs.
_KNOWN_FLAGS = frozenset(
    {
        "--list",
        "--serial",
        "--scripts-only",
        "--pytest-only",
        "--no-log",
        "--prune-dbs",
        "--build",
        "--affected",
        "--no-cache",
        "--gentle",
        "--only-exclusive",
        "--skip-exclusive",
        "--fail-fast",
        "--shard",
    }
)
_HELP_FLAGS = frozenset({"--help", "-h"})

#: Flags that carry a value as `--flag=value`. Validation strips the value
#: before testing membership, so `--build=debug` is the flag `--build` and a
#: misspelled `--biuld=debug` is still rejected up front like any other typo.
_VALUED_FLAGS = frozenset({"--build", "--affected", "--shard"})

#: The `--build=` value, when omitted, is whatever HYPER_NATIVE_BUILD already
#: says — an operator or a CI job that selected a variant for the whole shell
#: keeps it — and production when nothing says otherwise.
_BUILD_FLAG = "--build"


def _flag_name(arg: str) -> str:
    """The flag part of `--flag=value`, or the argument unchanged."""
    return arg.split("=", 1)[0] if arg.startswith("--") and "=" in arg else arg


def _selected_build(raw_args: list[str]) -> str | None:
    """The native build variant this run asks for, or None when it is invalid.

    An explicit `--build=` wins over an inherited HYPER_NATIVE_BUILD; with
    neither, `requested_variant` yields the production default. Returning None
    rather than raising keeps flag validation in one place: main() prints the
    usage and exits 2, the same as for any other bad flag.
    """
    chosen: str | None = None
    for arg in raw_args:
        if _flag_name(arg) != _BUILD_FLAG:
            continue
        if "=" not in arg:
            return None
        chosen = arg.split("=", 1)[1].strip().lower()
    if chosen is None:
        try:
            return requested_variant()
        except ValueError:
            return None
    if chosen not in VARIANT_OPTIMIZE_MODES:
        return None
    return chosen


def _usage() -> str:
    """The module docstring is the single usage text (kept in sync by being it)."""
    return (__doc__ or "").strip()


def main() -> int:
    # Before anything is started: Ctrl-C and SIGTERM must reach this run and
    # every process it starts, whatever the launcher blocked or ignored. What
    # it left is said in the transcript and the run summary.
    inherited_signals = take_stop_signals()
    atexit.register(_kill_all_children)

    project_dir = Path(__file__).parent.parent
    python = sys.executable
    raw_args = sys.argv[1:]

    # Validate flags before opening a session log or touching any database.
    if any(a in _HELP_FLAGS for a in raw_args):
        print(_usage())
        return 0
    # The run's memory budget is sized from the host and the last run's
    # per-file peaks, before any lane is sized from it.
    global _budget, _host_lock, _run_ledger
    _budget = RunBudget.from_host(
        _host_total_mb(), load_peak_history(project_dir / "logs" / "test_runs")
    )
    _admission.budget = _budget
    # The budget is a share of the host, so a new file is judged against what
    # every runner's files hold, not only this run's.
    _admission.live_total = _host_live_total_mb
    # The host's lanes: shared unless this run is inside a lane already.
    _lane_root[0] = lanes_root()
    # One host, one full suite at a time: a full run holds the host lock
    # exclusively, a targeted run shares it, a native build takes it
    # exclusively — so two full runs, or a run and a build, never overlap.
    # `--affected HEAD~1` consumes the revision, so it is not a pattern; an
    # --affected run is never the full suite, whatever its patterns.
    change_args = parse_affected_args(raw_args, project_dir)
    _patterns = [a for a in change_args.rest if not a.startswith("-")]
    _full = not _patterns and not change_args.affected
    _host_lock = HostLock(
        kind="hyper-test full" if _full else "hyper-test targeted",
        exclusive=_full,
        log=lambda msg: print(f"→ {msg}", flush=True),
    )
    _host_lock.acquire()
    atexit.register(_host_lock.release)
    unknown = sorted(
        {a for a in raw_args if a.startswith("-") and _flag_name(a) not in _KNOWN_FLAGS}
    )
    if unknown:
        print(f"hyper-test: unknown option(s): {', '.join(unknown)}", file=sys.stderr)
        print(_usage(), file=sys.stderr)
        return 2

    # Which native build every test child loads. Decided before the session log
    # opens so a bad value costs nothing, and exported into this process's
    # environment so it reaches each child through the ordinary os.environ copy
    # — including the `hyper setup` subprocesses the db tests run.
    native_build = _selected_build(raw_args)
    if native_build is None:
        accepted = ", ".join(sorted(VARIANT_OPTIMIZE_MODES))
        print(
            f"hyper-test: {_BUILD_FLAG} takes one of: {accepted} "
            f"(as {_BUILD_FLAG}=<mode>)",
            file=sys.stderr,
        )
        print(_usage(), file=sys.stderr)
        return 2
    os.environ[BUILD_ENV_VAR] = native_build

    # ── Install session-log tee BEFORE any output ────────────────────────
    # Every run gets its own timestamped transcript in
    # `logs/test_runs/`. This avoids the need for callers to manually
    # pipe or tee output to a file — the runner is self-documenting.
    # Skip log installation when `--no-log` is passed (e.g. when
    # running under another test harness that captures its own output)
    # or when `HYPER_TEST_NO_LOG=1` is set in the environment.
    _no_log = "--no-log" in raw_args or env_flag("HYPER_TEST_NO_LOG")
    session_log_file = None
    session_log_path: Path | None = None
    session_log_sink_id: int | None = None
    old_logger_sinks: list[int] = []
    if not _no_log:
        session_log_path, session_log_file = _open_session_log(raw_args)
        # Single-writer discipline: the tee is the ONLY writer to the
        # session log file. It fans out every write to both (a) the
        # real terminal stdout/stderr AND (b) the session log file.
        # We then re-point the logger's stderr sink at our tee'd
        # sys.stderr so `logger.info(...)` calls also flow through
        # the tee — preventing the race we'd see if the logger had
        # its OWN file handle to the same path.
        sys.stdout = _LogTee(_streams=(sys.__stdout__, session_log_file))
        sys.stderr = _LogTee(_streams=(sys.__stderr__, session_log_file))

        # Drop the default ConsoleSink (captured at import time, still
        # pointing at the original terminal stderr) and add a fresh
        # one that evaluates `sys.stderr` NOW — which is our tee.
        old_logger_sinks = list(logger._core.handlers.keys())
        for hid in old_logger_sinks:
            with contextlib.suppress(Exception):
                logger.remove(hid)
        session_log_sink_id = logger.add(
            sys.stderr,
            level="DEBUG",
            enqueue=False,
        )

        # Announce the log path on the very first line so operators
        # and AI assistants always know where to look for the full
        # transcript after the run completes.
        print(f"→ Session log: {session_log_path}")

        # Every subprocess's raw output goes into one file beside the session
        # log, indexed by byte offset in the run summary. Opened here so a file
        # that runs before the summary exists is already being recorded.
        _transcript.open(session_log_path.with_suffix(".subprocess.log"))
        atexit.register(_transcript.close)

        def _close_session_log(f=session_log_file) -> None:
            with contextlib.suppress(Exception):
                if not f.closed:
                    f.close()

        atexit.register(_close_session_log)

    if not inherited_signals.clean:
        logger.warning(
            "The runner was launched with stop signals {state}; they were "
            "restored for this run and every process it starts",
            state=inherited_signals.describe(),
        )

    args = list(change_args.rest)

    if "--prune-dbs" in args:
        # Inside a running suite (a test driving this flag) the orphans go to
        # the suite's ledger: nothing drops a database while a run is going.
        report = prune_orphan_test_dbs(ledger=DropLedger.active())
        scratch_removed = prune_orphan_scratch_dirs()
        holders = _slot_pool.holders()
        leased = sum(1 for h in holders if h.leased)
        print(
            f"Test database slot pool {_slot_pool.root}: {len(holders)} slot(s), "
            f"{leased} leased by a live run (slots are reset and reused, never "
            "pruned)",
            flush=True,
        )
        print(
            f"Pruned orphan test databases: {report.dropped} dropped, "
            f"{report.deferred} handed to the running suite, "
            f"{report.kept_live_pid} kept (runner alive), "
            f"{report.kept_connected} kept (connected), "
            f"{report.failed} failed of {report.candidates} candidates; "
            f"{scratch_removed} orphan scratch director"
            f"{'y' if scratch_removed == 1 else 'ies'} removed",
            flush=True,
        )
        sys.exit(1 if report.failed else 0)

    list_mode = "--list" in args
    force_serial = "--serial" in args
    fail_fast = "--fail-fast" in args
    scripts_only = "--scripts-only" in args
    pytest_only = "--pytest-only" in args
    # The exclusive lane as its own stage: CI runs it as a job beside the
    # suite instead of serially in front of it (see _select_concurrency).
    only_exclusive = "--only-exclusive" in args
    skip_exclusive = "--skip-exclusive" in args
    if only_exclusive and skip_exclusive:
        logger.error("--only-exclusive and --skip-exclusive select nothing together")
        return 2
    # One part of whatever else is selected (select_shard): CI fans a stage
    # out across runners with it.
    shard: Shard | None = None
    for arg in args:
        if _flag_name(arg) != "--shard":
            continue
        shard = parse_shard(arg.partition("=")[2])
        if shard is None:
            logger.error(
                "--shard takes K/N with 1 <= K <= N <= {most}, got {arg!r}",
                most=SHARD_MAX,
                arg=arg,
            )
            return 2
    args = [a for a in args if not a.startswith("--")]

    # ── Change-driven selection and the pass cache ───────────────────────
    # The graph is built when this run selects by change (--affected) or
    # records its passes (every run not nested in another's lane). A run that
    # only lists builds it only for --affected.
    gentle = change_args.affected or change_args.gentle
    record = recording_enabled() and not list_mode
    cache_path = pass_cache_path(project_dir)
    scripts_dir = scripts_root(project_dir)
    run_sel: RunSelection | None = None
    named_new: list[str] = []
    if change_args.affected or record:
        try:
            run_sel = RunSelection.build(project_dir)
            if change_args.affected:
                run_sel.take_changes(change_args.base_rev)
                named_new = run_sel.new_test_stems(scripts_dir)
        except (AffectedError, OSError, subprocess.SubprocessError) as exc:
            if change_args.affected:
                logger.error("--affected: {exc}", exc=str(exc))
                return 2
            logger.warning(
                "pass cache: not recording this run — the dependency graph "
                "could not be built: {exc}",
                exc=str(exc),
            )
            run_sel = None

    all_scripts = discover_tests(scripts_dir, args + named_new)
    run_scripts = not pytest_only
    run_pytest = not scripts_only

    scripts = match_tests(all_scripts, args) if run_scripts else []

    # Classify; an opt-in file stays only when a pattern named it exactly.
    metas: dict[str, TestMeta] = {
        s.stem: meta
        for s in scripts
        if script_selected(s.stem, (meta := classify_test(s)).opt_in, args)
    }
    scripts = [s for s in scripts if s.stem in metas]

    pytest_suites = _selected_suites(PYTEST_SUITES, args) if run_pytest else []
    if only_exclusive or skip_exclusive:
        metas, pytest_suites = _select_concurrency(
            metas, pytest_suites, exclusive=only_exclusive
        )
        scripts = [s for s in scripts if s.stem in metas]
    # What the patterns selected, before --affected narrows it: a pattern is
    # judged against this, never against what the change happened to reach.
    patterned_stems = [s.stem for s in scripts]
    patterned_suites = [s.name for s in pytest_suites]

    if run_sel is not None:
        candidates = [
            Candidate(
                job=s.stem.replace("test_", ""),
                path=candidate_path(s, run_sel.root),
            )
            for s in scripts
        ] + [
            Candidate(
                job=suite.name,
                path=candidate_path(project_dir / suite.path, run_sel.root),
            )
            for suite in pytest_suites
        ]
        if change_args.affected:
            chosen = run_sel.choose(candidates)
            run_sel.compute_keys([c for c in candidates if c.job in chosen])
            to_run = (
                chosen
                if change_args.no_cache
                else run_sel.skip_passed(sorted(chosen), PassCache.load(cache_path))
            )
            scripts = [s for s in scripts if s.stem.replace("test_", "") in to_run]
            metas = {
                stem: m
                for stem, m in metas.items()
                if stem in {s.stem for s in scripts}
            }
            pytest_suites = [s for s in pytest_suites if s.name in to_run]
            _report_selection(run_sel, change_args, project_dir)
        else:
            run_sel.compute_keys(candidates)

    # The shard is dealt last, from the final selection, so `--list --shard`
    # shows exactly what that part runs.
    if shard is not None:
        selected = len(metas) + len(pytest_suites)
        metas, pytest_suites = select_shard(metas, pytest_suites, shard)
        scripts = [s for s in scripts if s.stem in metas]
        logger.info(
            "shard {label}: {mine} of {selected} selected file(s)",
            label=shard.label,
            mine=len(metas) + len(pytest_suites),
            selected=selected,
        )

    if list_mode:
        kind_labels = {
            "unit": "UNIT",
            "db_isolated": "DB‖ ",
            "db_django": "DJG‖",
            "db_shared": "DB→ ",
            "e2e": "E2E ",
        }
        counts: dict[str, int] = {}
        for m in metas.values():
            counts[m.kind] = counts.get(m.kind, 0) + 1
        n_par = sum(v for k, v in counts.items() if k != "db_shared")
        n_seq = counts.get("db_shared", 0)
        # The listing is this invocation's payload — a caller greps it for a
        # test name — so it is written to stdout. The framework logger writes
        # diagnostics to stderr, and a listing emitted through it would arrive
        # interleaved with them and be lost from `hyper-test --list | grep`.
        sys.stdout.write(
            f"Script tests ({len(metas)}):  {n_par} parallel + {n_seq} sequential\n"
        )
        for k, v in sorted(counts.items()):
            sys.stdout.write(f"  {k}: {v}\n")
        sys.stdout.write("\n")
        for name in sorted(metas):
            m = metas[name]
            tag = kind_labels.get(m.kind, m.kind)
            port_str = f":{m.port}" if m.port else ""
            sys.stdout.write(f"  {name:<45} [{tag}]{port_str}\n")
        if run_pytest:
            sys.stdout.write(f"Pytest suites ({len(pytest_suites)}):\n")
            for s in pytest_suites:
                sys.stdout.write(f"  {s.name:<45} {s.path}\n")
        return 0

    # A pattern that selects nothing is a failed run, even when a sibling
    # pattern in the same invocation selected plenty.
    unmatched = unmatched_patterns(args, patterned_stems, patterned_suites)
    if unmatched:
        known = [s.stem for s in all_scripts] + [s.name for s in PYTEST_SUITES]
        for pattern in unmatched:
            near = near_miss_names(pattern, known)
            suggestion = f" — did you mean: {', '.join(near)}" if near else ""
            logger.error(
                "No test matches the pattern '{pattern}'{suggestion}",
                pattern=pattern,
                suggestion=suggestion,
            )
        logger.error(
            "{n} of {total} pattern(s) selected no test; nothing was run for them. "
            "`uv run hyper-test --list` prints every test name.",
            n=len(unmatched),
            total=len(args),
        )
        return 1

    total_items = len(scripts) + len(pytest_suites)
    if total_items == 0 and change_args.affected and run_sel is not None:
        # Nothing the change reaches is left to run: a success, not an empty
        # pattern. The selection is already in the transcript; the summary
        # records it for anyone reading the run later.
        logger.info(
            "Nothing to run: the change reached {n} file(s) and {skipped} of "
            "them are unchanged since their last pass",
            n=len(run_sel.chosen) + len(run_sel.outside),
            skipped=len(run_sel.skipped),
        )
        if session_log_path is not None:
            _write_affected_only_summary(
                session_log_path.with_suffix(".json"), run_sel, native_build
            )
        logger.complete()
        if session_log_path is not None:
            sys.stdout.write(f"→ Session log: {session_log_path}\n")
            sys.stdout.flush()
        return 0
    if total_items == 0 and shard is not None:
        # More parts than selected files: this part was dealt none, which is
        # what the deal means, not a pattern that matched nothing.
        logger.info("shard {label}: dealt no file; nothing to run", label=shard.label)
        return 0
    if total_items == 0:
        logger.info("No tests matching: {patterns}", patterns=args)
        return 1

    counts = {}
    for m in metas.values():
        counts[m.kind] = counts.get(m.kind, 0) + 1
    n_par = sum(v for k, v in counts.items() if k != "db_shared")
    n_seq = counts.get("db_shared", 0)

    logger.opt(raw=True).info(f"{'=' * 70}\n")
    logger.info(
        "HyperDjango Test Runner — {scripts} scripts + {suites} pytest suites",
        scripts=len(scripts),
        suites=len(pytest_suites),
    )
    _warn_ephemeral_port_overlap()
    port_band = _choose_port_band(project_dir)
    if port_band is not None:
        if port_band.source == "moved":
            logger.warning(
                "  port band: offset {offset} — the default band is held: {held}",
                offset=port_band.offset,
                held="; ".join(port_band.blocked),
            )
        else:
            logger.info(
                "  port band: offset {offset} ({source})",
                offset=port_band.offset,
                source=port_band.source,
            )
    if not force_serial:
        parts = [f"{v} {k}" for k, v in sorted(counts.items())]
        logger.info(
            "  {n_par} parallel + {n_seq} sequential  |  {breakdown}",
            n_par=n_par,
            n_seq=n_seq,
            breakdown=", ".join(parts),
        )
    gentle_fraction = gentle_lane_fraction() if gentle else 0.0
    if gentle:
        _load_admission.per_core = gentle_max_load_per_core()
        logger.info(
            "  gentle: a file starts under load {per_core:.1f}/core "
            "({load_env}); database and e2e files hold {fraction:.0%} of their "
            "lanes ({lane_env})",
            per_core=_load_admission.per_core,
            load_env=GENTLE_MAX_LOAD_PER_CORE_ENV,
            fraction=gentle_fraction,
            lane_env=GENTLE_LANE_FRACTION_ENV,
        )
    logger.opt(raw=True).info(f"{'=' * 70}\n")

    # The outermost run owns every drop. It publishes a deferred-drop ledger to
    # everything it starts, so a nested run's teardown and a test releasing a
    # database of its own hand the name over instead of forcing a server-wide
    # checkpoint while other files are running; this run drops them all once
    # its last file has finished.
    owns_ledger = DropLedger.active() is None
    if owns_ledger:
        _run_ledger = DropLedger.open_for_run()

    run_started = _dt.datetime.now()
    start_all = time.perf_counter()

    try:
        results, run_info = asyncio.run(
            _async_main(
                scripts,
                metas,
                pytest_suites,
                project_dir,
                python,
                force_serial,
                gentle_fraction,
                fail_fast,
            )
        )
    except KeyboardInterrupt, asyncio.CancelledError:
        # Ctrl-C arrives as KeyboardInterrupt; SIGTERM as the main task's
        # cancellation (see _cancel_for_sigterm). Every file's coroutine has
        # already killed its own tree on the way out; this catches anything
        # still tracked and releases the run's databases.
        logger.info("Interrupted. Cleaning up...")
        _kill_all_children()
        return 128 + (signal.SIGTERM if _stopped_by_sigterm else signal.SIGINT)
    except RunRefused as refusal:
        # Nothing has run; the slots it leased — the failed ones included —
        # are reset and released as on any other exit.
        logger.error("{refusal}", refusal=str(refusal))
        _release_run_databases()
        return 2

    # Every file has finished: reset and release the leased slots, and — only
    # on the outermost run, only while no other run is in progress on the
    # host — drop what tests released and what dead runs abandoned.
    _release_run_databases()

    total_elapsed = (time.perf_counter() - start_all) * 1000

    # Every pass under the inputs it ran with; every other outcome removes
    # the file's earlier pass, so the next --affected run selects it again.
    passes_recorded = 0
    if run_sel is not None and record:
        cache = PassCache.load(cache_path)
        run_name = session_log_path.stem if session_log_path else f"pid{os.getpid()}"
        for r in results:
            key = run_sel.keys.get(r.name)
            if key is None:
                continue
            if r.exit_code == 0 and r.failed == 0:
                cache.record_pass(r.name, key, run_name)
            else:
                cache.forget(r.name)
        try:
            passes_recorded = cache.save()
        except OSError as exc:
            logger.warning("pass cache: not saved: {exc}", exc=str(exc))

    # Sort results by name for final summary
    results.sort(key=lambda r: r.name)

    total_passed = sum(r.passed for r in results)
    total_failed = sum(r.failed for r in results)
    total_tests = sum(r.total for r in results)
    files_passed = sum(1 for r in results if r.exit_code == 0 and r.failed == 0)
    files_failed = sum(1 for r in results if _result_failed(r))

    logger.opt(raw=True).info(f"\n{'=' * 70}\n")
    # A file that CRASHES contributes no tests, so "908/908 passed, 0 failed"
    # is arithmetically true and practically a lie — the nineteen tests in the
    # file that died were never counted, and the line reads like a clean run.
    # Say so on the line people actually read.
    crashed = sum(1 for r in results if r.exit_code != 0)
    suffix = f" ({crashed} FILE(S) DID NOT COMPLETE)" if crashed else ""
    logger.info(
        "Total: {passed}/{total} tests passed, {failed} failed" + suffix,
        passed=total_passed,
        total=total_tests,
        failed=total_failed,
    )
    logger.info(
        "Files: {passed}/{total} passed, {failed} failed",
        passed=files_passed,
        total=len(results),
        failed=files_failed,
    )
    logger.info("Time:  {elapsed:.1f}s", elapsed=total_elapsed / 1000)
    # Which native build the run's children loaded. On the line people read,
    # because "the suite passed" means something different under ReleaseFast
    # (Zig's bounds, overflow and illegal-behaviour checks compiled out) than
    # under Debug, and a run that does not say which one it was cannot be
    # quoted as evidence about either.
    logger.info(
        "Build: {mode} ({variant})",
        mode=VARIANT_OPTIMIZE_MODES[native_build],
        variant=native_build,
    )

    # What the run's databases cost. Every CREATE DATABASE copies a template —
    # some three hundred files on PostgreSQL 18 — so this line is, for a full
    # run, by far the largest thing the suite does to the filesystem. Reported
    # because it was previously invisible: the batch said how long it took and
    # never how much it made.
    if _provisioning.requested:
        logger.info(_provisioning.summary())

    # Files the runner killed for outgrowing their ceiling. Loud, because a
    # file that has to be killed is a file whose memory use is a defect, and
    # the alternative to killing it is the host.
    killed = [r for r in results if r.killed_rss]
    if killed:
        logger.error(
            "Killed for memory: {n} file(s) -- past their own ceiling, or the "
            "heaviest in flight when the run's live total passed its budget",
            n=len(killed),
        )
        for r in killed:
            limit = (
                f"run budget {_budget.limit_mb} MB"
                if r.killed_reason == "run budget"
                else f"ceiling {r.rss_limit_mb} MB"
            )
            logger.opt(raw=True).info(
                f"  {r.name:<40} {r.peak_rss_mb:>8.0f} MB  ({limit})\n"
            )

    # Counting health: files that passed but printed no parseable tally (the
    # `ok*` rows). Each counts as ONE passed unit above; migrating them to
    # the testkit harness (check()/finish()) makes their real check counts
    # land in the totals.
    uncounted = [r.name for r in results if r.uncounted]
    if uncounted:
        logger.info(
            "Uncounted: {n} file(s) passed without a parseable tally (shown "
            "as ok*, each tallied as 1) — migrate to hyperdjango.testkit "
            "check()/finish() for real counts: {names}",
            n=len(uncounted),
            names=", ".join(uncounted[:12]) + (" …" if len(uncounted) > 12 else ""),
        )

    # Flaky quarantine health: files that only went green because of a retry.
    flaky_recovered = [
        r for r in results if r.retries > 0 and r.exit_code == 0 and r.failed == 0
    ]
    if flaky_recovered:
        logger.info(
            "Flaky: {n} file(s) passed on retry (quarantined — see "
            "# hyper-test-flaky markers)",
            n=len(flaky_recovered),
        )

    # Slowest files — the ten highest wall-clock times, with their kinds.
    slowest = sorted(results, key=lambda r: r.elapsed_ms, reverse=True)[:10]
    if slowest:
        logger.info("Slowest:")
        for r in slowest:
            kind = str(run_info.get(r.name, {}).get("kind", "?"))
            logger.opt(raw=True).info(
                f"  {r.name:<40} [{kind:<11}]  {r.elapsed_ms:>8.0f}ms\n"
            )

    # Heaviest files — the memory half of "Slowest". A lane sized by CPU alone
    # is how a run walks a host into swapping, so the run says what it cost and
    # which files cost it.
    heaviest = _rss_sampler.heaviest(10)
    # The CPU half of the same accounting: how many files the run queue held.
    logger.info(
        "Load: {held} file(s) held back for load ({waited:.1f}s waiting, "
        "longest {longest:.1f}s); limit {limit:.1f} (1-minute load average)",
        held=_load_admission.held_back,
        waited=_load_admission.total_waited_s,
        longest=_load_admission.longest_wait_s,
        limit=_load_admission.limit(),
    )
    # The host half: lanes are shared with every runner on the host, so the
    # time a file spent waiting for one is named by who held it.
    lane_root = _lane_root[0]
    logger.info(
        "Lanes: {widths} ({where}); {n} file(s) waited {waited:.1f}s for a lane",
        widths=", ".join(
            f"{name} {pool.width}"
            + (
                f" (this run {pool.local_cap})"
                if pool.local_cap and pool.local_cap < pool.width
                else ""
            )
            for name, pool in _lane_pools.items()
        ),
        where=f"host-wide in {lane_root}"
        if lane_root is not None
        else "local to this run",
        n=_lane_stats.files_waited,
        waited=_lane_stats.waited_s,
    )
    for other, seconds in sorted(
        _lane_stats.waited_on_others.items(), key=lambda kv: kv[1], reverse=True
    ):
        logger.opt(raw=True).info(
            f"  behind {other}: {seconds:.1f}s across "
            f"{_lane_stats.files_on_others.get(other, 0)} file(s)\n"
        )
    if gentle:
        logger.info(
            "Gentle: load limit {per_core:.1f}/core ({load_env}), database and "
            "e2e lanes at {fraction:.0%} ({lane_env})",
            per_core=_load_admission.per_core or 0.0,
            load_env=GENTLE_MAX_LOAD_PER_CORE_ENV,
            fraction=gentle_fraction,
            lane_env=GENTLE_LANE_FRACTION_ENV,
        )
    if change_args.affected and run_sel is not None:
        logger.info(
            "Affected: ran {ran} of {considered} file(s) ({chosen} reached by "
            "the change since {base}, {skipped} skipped as unchanged since "
            "their last pass)",
            ran=len(results),
            considered=run_sel.considered,
            chosen=len(run_sel.chosen) + len(run_sel.outside),
            base=run_sel.changes.base.rev if run_sel.changes else "?",
            skipped=len(run_sel.skipped),
        )
    if run_sel is not None and record:
        logger.info(
            "Pass cache: {n} pass(es) recorded in {path}",
            n=passes_recorded,
            path=cache_path,
        )
    if heaviest:
        logger.info(
            "Peak memory: {total:.0f} MB across the run, "
            "{threshold} MB headroom required, {held} file(s) held back "
            "({waited:.1f}s waiting); run budget {budget} MB, live peak "
            "{live_peak:.0f} MB, {budget_kills} file(s) stopped for it",
            total=_rss_sampler.total_peak_mb(),
            threshold=_admission.threshold_mb(),
            held=_admission.held_back,
            waited=_admission.total_waited_s,
            budget=_budget.limit_mb,
            live_peak=_rss_sampler.peak_live_total_mb,
            budget_kills=sum(
                1 for k in _rss_kills.values() if k.limit_mb == _budget.limit_mb
            ),
        )
        logger.info("Heaviest:")
        for hname, peak_mb in heaviest:
            hkind = str(run_info.get(hname, {}).get("kind", "?"))
            logger.opt(raw=True).info(
                f"  {hname:<40} [{hkind:<11}]  {peak_mb:>8.0f} MB\n"
            )

    # ── Machine-readable run summary (CI-trendable, quarantine-inspectable) ──
    # Written next to the session log with the same stem and a `.json`
    # extension. Skipped when there is no session log (--no-log / env toggle).
    json_summary_path: Path | None = None
    if session_log_path is not None:
        json_summary_path = session_log_path.with_suffix(".json")
        files_payload = []
        for r in sorted(results, key=lambda r: r.elapsed_ms, reverse=True):
            info = run_info.get(r.name, {})
            # Where this file's raw output sits inside the run transcript, so a
            # reader seeks to it instead of scanning a file the size of the
            # whole run.
            span = _transcript.slice_for(r.name)
            files_payload.append(
                {
                    "name": r.name,
                    "kind": str(info.get("kind", "")),
                    "status": "pass"
                    if (r.exit_code == 0 and r.failed == 0)
                    else "fail",
                    "passed": r.passed,
                    "failed": r.failed,
                    "elapsed_ms": round(r.elapsed_ms, 3),
                    "retries": r.retries,
                    "timeout_s": info.get("timeout_s", TEST_TIMEOUT_SECONDS),
                    "concurrency": str(info.get("concurrency", "")),
                    "peak_rss_mb": round(r.peak_rss_mb, 1),
                    # Zero samples means the peak above was never measured —
                    # the file began and ended between two ticks — not that it
                    # used nothing.
                    "rss_samples": r.rss_samples,
                    "rss_limit_mb": r.rss_limit_mb,
                    "killed_rss": r.killed_rss,
                    "lane": r.lane,
                    "lane_held_from": round(r.lane_held_from, 6),
                    "lane_held_to": round(r.lane_held_to, 6),
                    "lane_wait_s": round(r.lane_wait_s, 3),
                    "transcript_offset": span.offset if span else -1,
                    "transcript_bytes": span.length if span else 0,
                    "output_log": r.output_log,
                }
            )
        summary_payload = {
            "run": {
                "started": run_started.isoformat(),
                "duration_s": round(total_elapsed / 1000, 3),
                "profile": "ci"
                if os.environ.get("HYPER_TEST_PROFILE") == "ci"
                else "local",
                # The native build the children ran under, and whether this was
                # the whole suite. Both are what makes a run quotable later:
                # `hyper doctor` reads the newest FULL run to say which mode
                # the platform was last exercised in, and a pattern-filtered
                # run is not that.
                "native_build": native_build,
                "native_optimize": VARIANT_OPTIMIZE_MODES[native_build],
                # The reserved-port offset every file ran under, and why.
                "port_band": None
                if port_band is None
                else {
                    "offset": port_band.offset,
                    "source": port_band.source,
                    "blocked": list(port_band.blocked),
                },
                "patterns": list(args),
                # The part of the selection this run was dealt (--shard), or
                # null for the whole selection.
                "shard": None if shard is None else shard.label,
                "full": not args
                and not scripts_only
                and not pytest_only
                and not only_exclusive
                and not skip_exclusive
                and shard is None
                and not change_args.affected,
                # What --affected chose and why, and what it skipped as
                # unchanged since a pass; null on a run that did not select.
                "affected": run_sel.to_json()
                if change_args.affected and run_sel is not None
                else None,
                "gentle": {
                    "enabled": gentle,
                    "max_load_per_core": _load_admission.per_core if gentle else None,
                    "lane_fraction": gentle_fraction if gentle else None,
                },
                "pass_cache": {
                    "path": str(cache_path),
                    "recording": run_sel is not None and record,
                    "recorded": passes_recorded,
                },
                # What the launcher left blocked or ignored, restored before
                # any child started (see take_stop_signals).
                "inherited_signals": {
                    "blocked": list(inherited_signals.blocked),
                    "ignored": list(inherited_signals.ignored),
                },
                "transcript": str(_transcript.path) if _transcript.path else "",
                "totals": {
                    "files_passed": files_passed,
                    "files_failed": files_failed,
                    "tests_passed": total_passed,
                    "tests_failed": total_failed,
                    "flaky_retried": len(flaky_recovered),
                },
                "memory": {
                    "peak_rss_mb": round(_rss_sampler.total_peak_mb(), 1),
                    "min_free_mb": _admission.threshold_mb(),
                    "files_held_back": _admission.held_back,
                    "waited_s": round(_admission.total_waited_s, 3),
                    "killed_rss": len(killed),
                    "run_budget_mb": _budget.limit_mb,
                    "peak_live_total_mb": round(_rss_sampler.peak_live_total_mb, 1),
                    "lanes": {
                        "unit": _defaults_used[0],
                        "db": _defaults_used[1],
                        "e2e": _defaults_used[2],
                    },
                },
                "load": {
                    "limit": round(_load_admission.limit(), 2),
                    "files_held_back": _load_admission.held_back,
                    "waited_s": round(_load_admission.total_waited_s, 3),
                    "longest_wait_s": round(_load_admission.longest_wait_s, 3),
                },
                # The host's lanes as this run used them, and the time its
                # files waited for one — by whom the lane was held.
                "lanes": {
                    "root": str(lane_root) if lane_root is not None else "",
                    "runner_pid": os.getpid(),
                    "checkout": str(project_dir),
                    "widths": {name: pool.width for name, pool in _lane_pools.items()},
                    # This run's own cap per class (0 = the class's width):
                    # 1 under --serial, a share of db/e2e on a gentle run.
                    "local_caps": {
                        name: pool.local_cap for name, pool in _lane_pools.items()
                    },
                    "files_waited": _lane_stats.files_waited,
                    "waited_s": round(_lane_stats.waited_s, 3),
                    "waited_on_others": {
                        other: round(seconds, 3)
                        for other, seconds in _lane_stats.waited_on_others.items()
                    },
                    "files_on_others": dict(_lane_stats.files_on_others),
                    "host_peak_live_total_mb": round(_host_peak_live_mb[0], 1),
                },
                # The filesystem cost of the run, trendable: each database is a
                # full copy of the template catalogue, each schema a few
                # catalogue rows, so the ratio between the two is the cost.
                "databases": {
                    "requested": _provisioning.requested,
                    "created": _provisioning.created,
                    "reused": _provisioning.reused,
                    "failed": _provisioning.failed,
                    "set_aside": _provisioning.set_aside,
                    "reset_at_release": _provisioning.reset_at_release,
                    "reset_failed": _provisioning.reset_failed,
                    "dropped": _provisioning.dropped,
                    "left_for_quiet": _provisioning.left_for_quiet,
                    "slots": list(_run_slot_names),
                    "elapsed_s": round(_provisioning.elapsed_s, 3),
                    "schemas_requested": _provisioning.schemas_requested,
                    "schemas_created": _provisioning.schemas_created,
                },
            },
            "files": files_payload,
        }
        try:
            with json_summary_path.open("w") as jf:
                json.dump(summary_payload, jf, indent=2)
        # blind-except: the JSON summary is a best-effort CI artifact; a
        # write failure must not mask the run's real exit status.
        except Exception:
            json_summary_path = None

    if files_failed > 0:
        logger.info("Failed files:")
        for r in results:
            if _result_failed(r):
                logger.info(
                    "  {name}: {failures} failures (exit {exit_code})",
                    name=r.name,
                    failures=r.failed,
                    exit_code=r.exit_code,
                )
                if r.output_log:
                    logger.opt(raw=True).info(f"    → subprocess log: {r.output_log}\n")
                if r.error:
                    # A hang dump is already excerpted and ordered by
                    # _hang_excerpt; print it whole. Tailing it would keep the
                    # C stack (which faulthandler prints LAST and which says
                    # nothing) and discard the Python frames at its head —
                    # exactly the half that names the hung test. Everything
                    # else stays tail-truncated, where the last lines are the
                    # error.
                    lines = r.error.strip().splitlines()
                    shown = lines if _HANG_MARKER in r.error else lines[-5:]
                    for line in shown:
                        logger.opt(raw=True).info(f"    {line}\n")

    # Re-print the session log path at the END so it's visible both
    # at the top AND bottom of the scrollback — makes follow-up
    # inspection trivial regardless of how long the run was.
    #
    # The separators go through the logger, whose writer is its own thread;
    # the paths go to stdout. Unordered, the writer's separator landed inside
    # a path line before its newline (`…json=====…`), and a caller parsing
    # `→ Run summary: <path>` read a path that does not exist. So the logger
    # is drained before the paths are written, the paths go out as ONE write,
    # and stdout is flushed before the closing separator is logged.
    if session_log_path is not None:
        logger.opt(raw=True).info(f"{'=' * 70}\n")
    logger.complete()
    closing: list[str] = []
    if session_log_path is not None:
        closing.append(f"→ Session log: {session_log_path}\n")
    if _transcript.path is not None:
        closing.append(f"→ Run transcript: {_transcript.path}\n")
    if json_summary_path is not None:
        closing.append(f"→ Run summary: {json_summary_path}\n")
    if closing:
        sys.stdout.write("".join(closing))
        sys.stdout.flush()
    _transcript.close()

    logger.opt(raw=True).info(f"{'=' * 70}\n")

    exit_code = 0 if files_failed == 0 else 1

    # On Python 3.14t free-threaded, asyncio subprocess pipe reader threads
    # may hold the stdout BufferedWriter lock during interpreter shutdown,
    # causing SIGABRT. Flush logger and I/O, then use os._exit() to skip
    # finalization — all subprocesses are already terminated and databases dropped.
    logger.complete()
    import sys as _sys

    with contextlib.suppress(Exception):
        _sys.stdout.flush()
    with contextlib.suppress(Exception):
        _sys.stderr.flush()
    os._exit(exit_code)


if __name__ == "__main__":
    sys.exit(main())
