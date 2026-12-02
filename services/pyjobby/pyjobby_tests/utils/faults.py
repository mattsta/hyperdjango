"""Fault injectors and side-effect accounting for the durability suites.

Durability claims can only be tested by breaking things for real, so the
helpers here inject the failures a production deployment actually suffers:

* ``kill_backends`` terminates a worker's PostgreSQL backends server-side
  (``pg_terminate_backend``), which is indistinguishable from a database
  failover as far as the worker is concerned.
* ``sigkill_group`` hard-kills a real worker process group — no signal
  handler, no graceful shutdown, no registry deregistration, exactly like a
  machine losing power mid-step.
* ``age_worker_heartbeats`` fast-forwards the registry so the monitor's
  liveness grace period elapses without the test sleeping through it.

The ``jorb_test_effect`` helpers are the other half of the story: proving a
step "did not re-execute" needs an observable side effect OUTSIDE the
checkpoint table, so jobs append a row per real execution and tests compare
that count against the recorded checkpoints. The table is test-only (it is
not part of the base schema), created on demand, and scoped by a ``tag``
(tests pass their unique queue name) so parallel tests never see each
other's rows.

Every helper takes the platform ``Database`` (pg.zig); the one that must
write on a SEPARATE session takes the database URL and opens its own. Two
Databases opened on the same URL with the same ``min_size``/``max_size``
SHARE one native pool (the platform dedupes pools by that key), so a
"separate session" is a separate connection only while the pool has one to
spare: every session opened here asks for ``max_size=2``, so it still gets a
connection when another handle on the same pool has this thread's pinned in a
transaction. A statement on the other handle never joins that transaction.

Reads of ``pg_stat_activity`` go through ``hyperdjango.testkit.pgactivity``
(``activity_rows``), which drops the transaction's statistics copy first, so a
poll run from inside a transaction still sees a backend born after its first
read. They are scoped to the backends that share the reading connection's
database AND ``application_name``: under the test runner many files share one
database (each in its own schema), so ``current_database()`` alone would count
other files' backends; a URL carrying a per-file ``application_name`` (one
every Database, worker and daemon of the file connects with) narrows the scope
to this file's own traffic.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from hyperdjango.database import Database
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.procs import write_config_toml
from hyperdjango.procsignal import signal_owned_group
from hyperdjango.testkit.pgactivity import activity_rows

from pyjobby_tests.utils.side_tables import EffectRow, create_side_tables

# ---------------------------------------------------------------------------
# observable side effects (the "did this really execute?" ledger)
# ---------------------------------------------------------------------------


async def ensure_effects_table(database: Database) -> None:
    """Create the side-effect ledger (:class:`EffectRow`) if it does not
    exist yet.

    Also drops rows older than an hour so a long-lived test schema does not
    accumulate them (tests scope their assertions by ``tag`` regardless)."""
    await create_side_tables(database, EffectRow)
    await database.execute(
        "DELETE FROM jorb_test_effect WHERE at < now() - interval '1 h'"
    )


async def record_effect(database: Database, tag: str, job_id: int, label: str) -> int:
    """Append one real execution to the ledger; returns its unique id.

    Called from inside job code (``self.s._db()``, the worker's own
    Database), so the row exists exactly as often as the code actually ran —
    no matter what the checkpoint table says. Inside a ``transaction()`` it is
    written in the job's transaction (the flow's), and commits or rolls back
    with it."""
    effect_id: int = await database.query_val(
        """INSERT INTO jorb_test_effect (tag, job_id, label)
           VALUES ($1, $2, $3) RETURNING id""",
        tag,
        job_id,
        label,
    )
    return effect_id


async def record_effect_out_of_band(
    database_url: str, tag: str, job_id: int, label: str
) -> int:
    """Append an execution on a SEPARATE session, committed immediately.

    Its own Database (a second pool, so a second connection, outside any
    transaction this flow has open on another Database). Two jobs at once,
    both needed by the ``transaction()`` suites:

    * it is **visible to the test** while the job's own transaction is still
      open, which is the only way to know that a transactional write has
      been staged but not yet committed — the exact instant to inject a
      crash into;
    * it is deliberately **outside** that transaction, so it demonstrates
      the documented limit of ``transaction()``: work done on another
      session is not rolled back with it.

    Job code passes ``self.s.database_url``.
    """
    database = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        return await record_effect(database, tag, job_id, label)
    finally:
        await database.disconnect()


async def count_effects(database: Database, tag: str, label: str | None = None) -> int:
    """How many real executions were recorded for this tag (and label)."""
    total: int = await database.query_val(
        """SELECT count(*) FROM jorb_test_effect
           WHERE tag = $1 AND ($2::text IS NULL OR label = $2)""",
        tag,
        label,
    )
    return total


async def effect_counts(database: Database, tag: str) -> dict[str, int]:
    """``{label: executions}`` for this tag — for exact-value assertions."""
    rows = await database.query(
        """SELECT label, count(*) AS n FROM jorb_test_effect
           WHERE tag = $1 GROUP BY label""",
        tag,
    )
    return {r["label"]: r["n"] for r in rows}


async def effect_counts_per_job(
    database: Database, tag: str
) -> dict[tuple[int, str], int]:
    """``{(job_id, label): executions}`` for this tag."""
    rows = await database.query(
        """SELECT job_id, label, count(*) AS n FROM jorb_test_effect
           WHERE tag = $1 GROUP BY job_id, label""",
        tag,
    )
    return {(r["job_id"], r["label"]): r["n"] for r in rows}


# ---------------------------------------------------------------------------
# database-level fault injection
# ---------------------------------------------------------------------------

#: The backends this file's traffic can be told apart by (module docstring).
_THIS_FILE = (
    "datname = current_database() "
    "AND application_name = current_setting('application_name') "
    "AND pid <> pg_backend_pid()"
)

_BACKEND_PIDS_SQL = f"SELECT pid FROM pg_stat_activity WHERE {_THIS_FILE}"

_BLOCKED_ON_A_TRANSACTION_SQL = (
    f"SELECT count(*) AS n FROM pg_stat_activity WHERE {_THIS_FILE} "
    "AND wait_event_type = 'Lock' AND wait_event IN ('transactionid', 'tuple')"
)


_BLOCKED_ON_A_TRANSACTION_PIDS_SQL = (
    f"SELECT pid FROM pg_stat_activity WHERE {_THIS_FILE} "
    "AND wait_event_type = 'Lock' AND wait_event IN ('transactionid', 'tuple')"
)


async def blocked_backend_pids(database: Database) -> set[int]:
    """Server-side pids of this file's backends waiting on a row lock (the
    ones :func:`wait_until_blocked_on_a_transaction` counts)."""
    rows = await activity_rows(database, _BLOCKED_ON_A_TRANSACTION_PIDS_SQL)
    return {int(r["pid"]) for r in rows}


async def backend_pids(database: Database) -> set[int]:
    """Server-side pids of every other backend of this file's traffic."""
    rows = await activity_rows(database, _BACKEND_PIDS_SQL)
    return {int(r["pid"]) for r in rows}


@asynccontextmanager
async def new_backends(database: Database) -> AsyncIterator[list[int]]:
    """Collect the backends that appear while the block runs.

    Diffing pg_stat_activity around a worker's startup identifies exactly
    that worker's connections, and it fails loudly (the caller asserts the
    count) if anything else of this file's connects at the same time. The
    yielded list is filled in when the block exits.
    """
    before = await backend_pids(database)
    found: list[int] = []
    try:
        yield found
    finally:
        found.extend(sorted(await backend_pids(database) - before))


async def wait_until_blocked_on_a_transaction(
    database: Database, timeout: float = 20.0, expected: int = 1
) -> None:
    """Poll until ``expected`` of this file's backends are waiting on a row lock.

    This is what makes a two-transaction interleave DETERMINISTIC instead of a
    sleep and a hope: the holder is released only once the other side is
    PROVABLY stuck on it, so the test pins the ordering it means rather than
    the ordering the box happened to produce. Used by the debounce races (a
    bounce waiting out a concurrent updater, a speculative insert waiting out
    a conflicting key), by the durable-write fences (a zombie's checkpoint,
    event or stream append waiting out the requeue that is bumping its epoch)
    and by the wipe-vs-inflight-writer proof (a rerun waiting out an append
    that is holding the job row).
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        rows = await activity_rows(database, _BLOCKED_ON_A_TRANSACTION_SQL)
        if int(rows[0]["n"]) >= expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"fewer than {expected} backend(s) blocked on the holder's transaction "
        f"within {timeout}s: the race resolved without waiting, which it must not"
    )


_BLOCKED_ON_AN_ADVISORY_LOCK_SQL = (
    f"SELECT count(*) AS n FROM pg_stat_activity WHERE {_THIS_FILE} "
    "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
)


async def wait_until_blocked_on_an_advisory_lock(
    database: Database, timeout: float = 20.0, expected: int = 1
) -> None:
    """Poll until ``expected`` of this file's backends are waiting on an
    advisory lock -- :func:`wait_until_blocked_on_a_transaction` for the locks
    taken on a NAME (``hyperdjango.locks``, the owner admission's lock): the
    holder is released only once the other side provably waits on it."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        rows = await activity_rows(database, _BLOCKED_ON_AN_ADVISORY_LOCK_SQL)
        if int(rows[0]["n"]) >= expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"fewer than {expected} backend(s) waited on an advisory lock within "
        f"{timeout}s: the second enqueue did not wait for the first"
    )


async def kill_backends(
    database: Database, pids: list[int] | set[int], timeout: float = 10.0
) -> int:
    """Terminate the given backends; returns how many actually died.

    Waits until they are gone from pg_stat_activity, so when this returns the
    failure has really landed on the victim process."""
    killed = 0
    for pid in pids:
        if await database.query_val("SELECT pg_terminate_backend($1)", pid):
            killed += 1

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if not await backend_pids(database) & set(pids):
            return killed
        await asyncio.sleep(0.05)
    raise AssertionError(f"backends {sorted(pids)} still present after {timeout}s")


# ---------------------------------------------------------------------------
# process-level fault injection
# ---------------------------------------------------------------------------


def sigkill_group(proc: subprocess.Popen[bytes], grace: float = 10.0) -> int:
    """SIGKILL a spawned daemon's whole process group and reap it.

    No SIGTERM first: the worker's graceful-shutdown handler must never run,
    so nothing deregisters from jorb_worker and no terminal state is written
    — the failure mode the monitor's dead-worker sweep exists for. The
    launcher forks its workers into the same group, so the group kill takes
    the children too.

    Returns the launcher's exit status (-9 for SIGKILL)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        signal_owned_group(proc, signal.SIGKILL)
    proc.wait(timeout=grace)
    return int(proc.returncode)


def write_worker_config(tmp_path: Path) -> Path:
    """Write the jobs.toml the real ``hyper jobs worker`` launcher requires and return it.

    It holds no database: the launcher is given the URL with
    ``--database`` (used as given), and no
    key, so every setting takes its default."""
    return write_config_toml(tmp_path / "jobs.toml", job_packages=("pyjobby_tests",))


# ---------------------------------------------------------------------------
# clock fault injection (skip the monitor's grace periods)
# ---------------------------------------------------------------------------


async def age_worker_heartbeats(
    database: Database, queue: str, seconds: float = 300
) -> int:
    """Backdate ``jorb_worker.last_seen_at`` for a queue's live workers.

    Lets a test reach the monitor's liveness grace period without waiting it
    out in real time. Returns how many registry rows were aged, so callers
    can assert exactly that."""
    return await database.execute(
        """UPDATE jorb_worker SET last_seen_at = now() - make_interval(secs => $2)
           WHERE queue = $1 AND shutdown_at IS NULL""",
        queue,
        seconds,
    )


async def age_claim(database: Database, job_id: int, seconds: float) -> int:
    """Backdate ``jorb.updated_at`` so an unregistered claim looks abandoned.
    Returns how many rows were aged (1, or 0 for an unknown id)."""
    return await database.execute(
        """UPDATE jorb SET updated_at = now() - make_interval(secs => $2)
           WHERE id = $1""",
        job_id,
        seconds,
    )
