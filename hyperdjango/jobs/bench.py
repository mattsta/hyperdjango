"""``hyper jobs bench`` — the job engine's permanent benchmark and diagnosis harness.

Every performance number in ``docs/SCALE.md`` was measured once, written
down, and the script that produced it thrown away. This module is the
replacement: each subcommand *reproduces* one of those measurements, so a
change can be shown to have made things better or worse instead of argued
about, and the next bottleneck hunt starts from a running tool rather than
from zero.

    hyper jobs bench enqueue --concurrency 16 enqueue throughput + NOTIFY commit lock
    hyper jobs bench claim   --workers 8      claim throughput, lock contention, and
                                      what a capped queue SUSTAINS with short
                                      jobs at a high and at a low cap
    hyper jobs bench e2e     --jobs 200       real worker processes, real latency
    hyper jobs bench notify                   notifications per job lifecycle
    hyper jobs bench plans   --seed 20000     EXPLAIN every hot query (CI gate)
    hyper jobs bench resolve                  what resolving a job class costs per
                                      job: the cache, and what --reload adds
    hyper jobs bench all                      everything, with a summary table

``--json`` on every subcommand emits stable key names for CI and for
diffing two runs. ``hyper jobs bench plans`` exits non-zero if any hot query does a
``Seq Scan on jorb``, which makes it runnable as a regression gate.

WHAT THIS TOUCHES (the cleanup guarantee)
-----------------------------------------
Every subcommand creates its rows in a queue named ``pjbench_<cmd>_<hex>``
that cannot collide with anything else, and deletes exactly that queue's
rows in a ``finally`` — including on Ctrl-C. Child rows (``jorb_history``,
``jorb_step``, ``jorb_event``, ``jorb_stream``, ``jorb_mailbox``) follow by
ON DELETE CASCADE. Nothing here ever runs TRUNCATE, ever issues an unqualified
DELETE, and never touches a row outside its own queue. The only global
state it writes is a ``jorb_queue`` control row for its own queue name,
deleted in the same ``finally``.

Two subcommands also write outside the database, both into a temporary
directory removed in a ``finally``: ``hyper jobs bench e2e`` writes the config file
its real worker processes read, and ``hyper jobs bench resolve`` writes the
throwaway jobs module it re-imports (and takes it back off ``sys.path`` and
out of ``sys.modules``, which its ``cleanup`` block reports).

Two things are deliberately global while a run is in flight, both restored:

* ``ANALYZE jorb`` (``hyper jobs bench plans``) updates planner statistics for the
  whole table, which is the point — a plan measured against stale stats is
  a plan for a table that no longer exists.
* ``ALTER TABLE jorb DISABLE TRIGGER`` (``hyper jobs bench enqueue``, and ONLY
  behind ``--allow-trigger-toggle``). Leaving a production trigger disabled
  would silently stop history recording or worker wakeups, so restoration
  runs from a ``finally``, from a SIGTERM handler, and from an ``atexit``
  hook that opens a brand-new connection if the original one is gone.

SAFETY
------
A benchmark that competes with real work produces garbage numbers *and*
adds load to production, so every subcommand refuses to run against a
database that already holds a lot of jobs unless ``--force`` is given, and
says how many it found.

MEASUREMENT DISCIPLINE
----------------------
First touch of a page is not the steady state, and one sample is not a
measurement. Every timed subcommand runs a discarded-but-reported warm-up
(``--no-warmup`` to skip) and then ``--repeat N`` measured runs, reporting
the MEDIAN and the spread rather than a single number.

Shape matters as much as repetition. ``hyper jobs bench enqueue`` measures
CONCURRENT, one-transaction-per-job inserts because that is the only shape
in which the job engine's real write ceiling appears: committing a transaction
that issued a NOTIFY takes a global exclusive lock held to the end of the
commit, since notifications must be delivered in commit order and that
order is not settled until commits finish. Concurrent enqueues therefore
serialize instead of grouping. A single-client benchmark has nothing to
serialize against and a bulk insert amortizes one lock over the whole
batch, so both report a number several times too high — which is exactly
how docs/SCALE.md's 67k rows/s came to describe an enqueue path that
actually tops out an order of magnitude lower. Those two shapes are still
measured, and labelled ``*_contrast`` so they cannot be quoted as the
answer.

HOW IT REACHES THE DATABASE
---------------------------
Through the platform's own driver: each subcommand opens one
:class:`hyperdjango.database.Database` at ``--database`` (default: the
jobs database, ``db.jobs_database_url``: the ``JOB_ENGINE_DATABASE_URL``
setting, else the platform's, with the config file's ``[db_params]`` merged
in), sized for the flows it runs, and disconnects it in the same ``finally``
that cleans up.

A benchmark that needs N connections working AT ONCE (enqueue's production
mode, every claim arm) runs N concurrent FLOWS, each on its own thread with
its own event loop (:func:`run_concurrent_flows`). Coroutines gathered on one
loop would not do: the driver's calls block the thread that makes them, so N
coroutines on one loop are N statements in turn, and the commit lock and the
claim lock would have nothing to contend with. Each flow holds one pool
connection for its run (``Database.hold_connection``) and every statement on
it is its own implicit transaction, as a real enqueuer's and a real worker's
are; the pool holds one connection per flow, so N flows are N statements in
flight. Holding it is what keeps the measurement to one round trip per
statement: a flow thread is a per-op database thread, and outside a held
block each of its statements would take a connection and give it back, and
the give-back resets the session -- a second round trip, which profiled at
16% of a claim statement's wall time. (A fleet worker's statements DO take
that path -- its database threads are per-op -- so a claim in a running
fleet costs one reset round trip more than the claim arm measures.)

The timed window opens when every flow is ready -- its thread's event loop
started, its connection held -- and closes when the last flow's work ends,
before the connections go back and the loops close (:func:`timed_flows`).
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import datetime
import importlib
import os
import re
import resource
import shutil
import signal
import statistics
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote, urlsplit

from hyperdjango.clock import utc_now
from hyperdjango.commands import Option, command, command_group, echo, echo_json
from hyperdjango.database import Database
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.listen import Subscription, listener_stats, on_loop, subscribe
from hyperdjango.logging import logger
from hyperdjango.procsignal import stop_owned_group
from hyperdjango.sketch import sample_quantile
from hyperdjango.termout import (
    ConfigProblem,
    DatabaseProblem,
    fail,
    print_table,
    print_warning,
)
from hyperdjango.threadstart import ContextIsolatingExecutor
from hyperdjango.units import format_byte_size
lazy from hyperdjango.testkit.memory import read_process_tree

from . import db, dxe, lifecycle, monitor, schema, stored_results
from .commandline import GROUP, JobsOptions
from .config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    WorkerIsolation,
    load_jobs_config,
)
from .lifecycle import TERMINAL_STATES_SQL
from .pj import STMTS, Job, JobClassResolver
from .procs import STOP_GRACE_S, spawn, wait_until, write_config_toml
from .registry import registry as job_registry
from .scheduler import CONCURRENCY_COUNT_SQL

#: Reference workload from docs/SCALE.md: 1,000,000 jobs/hour.
SCALE_TARGET_RATE = 278.0

#: Jobs left in flight (claimed/running) by ``hyper jobs bench plans``. Deliberately a
#: constant and not a fraction of the seed: in-flight work is bounded by the
#: workers and by ``max_active_jobs``, so it does not grow with the table.
PLAN_IN_FLIGHT = 200

#: Group-flavor waiting rows the plan seed adds for the stranded-waiter
#: sweeps (the job-flavor slice reuses the in-flight count, for the same
#: bounded-by-workload reason).
PLAN_GROUP_WAITERS = 30

#: One job in this many gets DXE checkpoints, and one DAG in this many keeps a
#: job. Both sweeps have to walk past the rest to fill a batch, which is the
#: shape that catches an index scan doing a table's worth of work — seeding
#: them all-eligible would make every sweep stop at its first row and prove
#: nothing. 3 rather than 4 because the job seed assigns state by ``i % 4``,
#: so every 4th job is the same state.
PLAN_STEP_EVERY = 3
PLAN_STEPS_PER_JOB = 3
PLAN_DAG_EVERY = 3

#: The seed spreads its jobs and DAGs over this many days of age, row ``i``
#: in day ``i % PLAN_AGE_DAYS``. The fractions above are
#: therefore taken over ``n // PLAN_AGE_DAYS``, never over ``n``: rows of one
#: age are ``PLAN_AGE_DAYS`` apart, and ``n % 3`` is fixed within an age when 3
#: divides it -- so whole ages had no checkpoints (or all of them), a backlog
#: sweep walking oldest-first passed two entire ages before its first hit, and
#: its discards grew with the seed: 2,666 at 20,000 rows, 6,666 at 200,000,
#: over the 4,000 budget. Over ``n // PLAN_AGE_DAYS`` every third row of every
#: age is selected, and the walk is a multiple of the batch at any size.
PLAN_AGE_DAYS = 60

#: The asset partitions the plan seed spreads its asset events over: each
#: one's newest event is kept by the asset-history sweep, so a backlog walk may
#: discard at most this many.
PLAN_ASSET_PARTITIONS = 100

#: ...and one job in this many wrote a DXE stream, with this many rows. The
#: stream retention sweep walks past jobs that never streamed exactly as the
#: checkpoint sweep walks past jobs that never checkpointed, so seeding a
#: FRACTION is what makes its discard budget mean anything.
PLAN_STREAM_EVERY = 3
PLAN_STREAM_ROWS_PER_JOB = 3

#: One DEEP stream, on the anchor, beside the shallow ones above. The append
#: gate needs a job whose own stream is long, because the cost it exists to
#: catch is O(rows this key already holds) per append -- against three rows
#: every plan looks fine, and the plan that walks the range is the one that
#: makes a streaming job quadratic in its own output.
PLAN_STREAM_DEEP_ROWS = 20_000
PLAN_STREAM_DEEP_KEY = "bench-deep"

#: Schedules the plan seed creates, sharing the seeded log between them. The
#: schedule-log sweep refuses to delete each schedule's newest execution, so
#: this is also the bound on what that sweep may read and discard.
PLAN_SCHEDULES = 50

#: Distinct fair-share lanes (``jorb.lane``) the plan seed spreads
#: its jobs over, one of them left NULL. A gate measured against a single
#: lane -- or against none -- would certify the lane-limited claim on a queue
#: that has no lanes in any interesting way, which is the seeding
#: mistake every budget in this file is written to avoid. The NULL lane is
#: seeded because it is a lane like the others and the claim's per-row test
#: spells it out separately; if that branch stopped working, only a seed that
#: contains unlabelled rows would notice.
PLAN_LANES = 8

#: Queued rows the plan seed parks in ONE saturated lane, at a priority that
#: sorts them ahead of every other row in the seed, with a single row of a
#: free lane immediately behind them.
#:
#: This is the lane-limited claim's WORST CASE built on purpose: a tenant at
#: its cap whose whole backlog sorts in front of everybody else's work, so the
#: claim has to walk past all of it to reach the row it may take. The budget
#: on the `lane_claim_blocked` case is exactly this number, and that is
#: the honest statement of the cost -- it is the held-back TENANT's queued
#: depth, not the table's, and it is what turns "does this scan the table?"
#: into a question with a checkable answer. The caught-up case beside it
#: (nothing saturated) stops on the first index entry and is budgeted at zero.
PLAN_LANE_BLOCKED = 500

#: Worker registry rows the plan seed leaves RETIRED, for the sweep that
#: reaps them. A fleet accumulates these per deploy, so unlike in-flight work
#: the count genuinely does grow — seeding it at the table scale is what
#: gives the planner a real choice.
PLAN_LIVE_WORKERS = 10

#: docs/SCALE.md's claims, carried here so a run can say "agrees" or
#: "DISAGREES" instead of leaving the reader to diff two documents.
#: DISAGREES is not automatically a bug in the platform — a schema that
#: gates notifications on demand legitimately emits fewer for a job nobody
#: is waiting for, and then it is docs/SCALE.md that is stale. The harness's
#: job is to say which number is true today, not which one ought to be.
#:
#: "Notifications per lifecycle" HAS TWO ANSWERS NOW, and the gap between
#: them is the feature rather than an inconsistency. Every remaining channel
#: is gated on demand, so:
#:
#:   unobserved  0 — nothing parked on the queue, nothing awaiting a result.
#:                   The insert's wakeup is gated on an idle worker
#:                   (jorb_enqueued/idle_worker), the terminal transition's
#:                   signal on jorb.awaited (jorb_done/row_local), and the
#:                   claimed/running transitions have no channel at all since
#:                   job_state_change was deleted. Nobody is asking, so
#:                   nothing is sent — and nothing pays the commit lock.
#:   observed    2 — one jorb_enqueued when a worker is parked on the queue,
#:                   one jorb_done when a wait_for_result()-style caller has
#:                   set jorb.awaited. That is the ceiling for a plain job:
#:                   the two load-bearing wakeups, and nothing else.
#:
#: The old claim of 5 was wrong twice over: it counted three job_state_change
#: transitions on a channel that no longer exists, and it counted the other
#: two unconditionally on channels that now only fire on demand.
SCALE_CLAIM_NOTIFICATIONS_UNOBSERVED = 0
SCALE_CLAIM_NOTIFICATIONS_OBSERVED = 2
SCALE_CLAIM_HISTORY_ROWS_PER_LIFECYCLE = 4
SCALE_CLAIM_ROW_WRITES_PER_LIFECYCLE = 4

#: How many jobs may already exist before a run is refused without --force.
DEFAULT_MAX_EXISTING_JOBS = 1000

#: What a plan may read and discard when the rows it walks past are bounded by
#: WORK IN FLIGHT rather than by table size — the seeded in-flight set plus
#: whatever the busy-database guard tolerates already being here, since those
#: jobs are in the same index. Two orders of magnitude under the seed, so a
#: regression to table-scale still fails the gate.
#:
#: The stranded-waiter sweeps reuse this magnitude for a DIFFERENT bound: a
#: parked waiter is not work in flight, it is a node in the dependency graph,
#: bounded by how much work is waiting on other work rather than by the
#: concurrency cap. The number coincides only because the plan seed sizes the
#: parked-waiter slice at the same scale as the in-flight slice; the guarantee
#: it enforces there is "bounded by the graph, never by the table".
PLAN_IN_FLIGHT_BUDGET = PLAN_IN_FLIGHT + DEFAULT_MAX_EXISTING_JOBS

#: The job class ``hyper jobs bench e2e`` enqueues. It lives here, in the installed
#: package, so real worker processes can import it by dotted path with no
#: --sys-path argument and no dependency on the test tree.
BENCH_JOB_NAME = "hyperdjango.jobs.bench.BenchJob"

#: Triggers on ``jorb``, by the role docs/SCALE.md discusses them in.
#: ``job_state_change_notify`` used to be here. It is not "disabled" or
#: "deprecated": the trigger and its channel were DELETED from the schema,
#: so naming it would make every variant below fail on a missing trigger.
#:
#: Each name is checked against ``schema.TRIGGERS`` -- the triggers the models
#: declare, which the doctor reads too -- at import, so a trigger renamed in
#: the models breaks `hyper jobs bench` on the spot instead of producing a variant
#: that silently disables nothing.
#:
#: A ``RuntimeError`` and not an ``assert``: `python -O` strips assertions, so
#: the one check standing between a renamed trigger and a benchmark that
#: reports a "notifications off" number with the notifications still on would
#: vanish exactly where a released build runs it.
TRIGGER_HISTORY = "jorb_history_record"
TRIGGER_ENQUEUED = "jorb_enqueued_notify"
TRIGGER_DONE = "jorb_done_notify"
TRIGGER_CANCEL = "jorb_cancel_notify"

_DRIFTED = {TRIGGER_HISTORY, TRIGGER_ENQUEUED, TRIGGER_DONE, TRIGGER_CANCEL} - set(
    schema.TRIGGERS
)
if _DRIFTED:
    raise RuntimeError(
        f"bench trigger names have drifted from the triggers the models "
        f"declare (schema.TRIGGERS): {sorted(_DRIFTED)}"
    )

#: Every trigger on ``jorb`` that issues a NOTIFY. Disabling all of them is
#: the upper bound for enqueue: the cost of the commit lock is paid once per
#: transaction that notifies at all, so the interesting comparison is
#: "notifies" versus "does not", not "notifies three times" versus "once".
NOTIFY_TRIGGERS = (TRIGGER_ENQUEUED, TRIGGER_DONE, TRIGGER_CANCEL)

#: Every channel the schema can emit on, so ``hyper jobs bench notify`` counts what
#: is actually sent rather than what it expected to be sent. The names come
#: from :mod:`hyperdjango.jobs.db`, because LISTENing on a channel that does not
#: exist is not harmless — PostgreSQL accepts any name, so the tool would
#: sit there reporting a confident 0. Two names that used to be here are gone
#: from the schema entirely:
#:
#:   job_state_change  deleted; the dashboard polls aggregates instead.
#:   jorb_mailbox      deleted; Job.recv() polls jorb_mailbox directly.
NOTIFY_CHANNELS = (
    db.CHANNEL_ENQUEUED,
    db.CHANNEL_DONE,
    db.CHANNEL_DAG_DONE,
    db.CHANNEL_CANCEL,
    db.CHANNEL_EVENT,
    db.CHANNEL_STREAM,
    db.CHANNEL_SCHEDULE_EXECUTED,
)

#: Channels a worker or client depends on; the rest are observability.
LOAD_BEARING_CHANNELS = (db.CHANNEL_ENQUEUED, db.CHANNEL_DONE, db.CHANNEL_CANCEL)


class BenchJob(Job):
    """The trivial job ``hyper jobs bench e2e`` runs on real workers.

    It does nothing on purpose: the measurement is the platform's
    claim/execute/complete overhead, and any work in here would be measured
    instead.
    """

    async def task(self, n: int = 0) -> dict[str, int]:
        return {"n": n}


# =========================================================================
# Target resolution (same inputs as the rest of the platform)
# =========================================================================


@dataclass(frozen=True)
class Target:
    """The database a run measures: the URL every connection opens at.

    One form for everything. The benchmark's own Database opens it, and the
    real worker processes ``hyper jobs bench e2e`` launches are handed the same URL
    as ``--database``, so the fleet and the harness measuring it can never
    be pointed at two different databases.
    """

    url: str

    @property
    def label(self) -> str:
        """Printable identity with no password in it."""
        parts = urlsplit(self.url)
        database = unquote(parts.path.lstrip("/"))
        return f"{parts.hostname or 'localhost'}:{parts.port or 5432}/{database}"


def resolve_target(config: str | None, database_url: str | None) -> Target:
    """The database a run measures: the jobs database every other jobs
    process opens (``db.jobs_database_url``): ``--database``, else the
    ``JOB_ENGINE_DATABASE_URL`` setting, else the platform's (DATABASE_URL and the
    settings tiers), with the config file's ``[db_params]`` merged in. A
    config file -- ``--config``, else ``./jobs.toml`` when one is there -- is
    loaded for that, and to REFUSE what every other process refuses (a
    ``[db_params]`` key that is not a libpq parameter, an unknown key), the
    way ``hyper jobs worker`` and ``hyper jobs monitor`` refuse it. Config problems and
    database problems stay distinct, because telling an operator "database
    failure" when their config file is wrong sends them debugging the wrong
    system.
    """
    path = config or DEFAULT_CONFIG_PATH
    db_params: frozendict[str, db.ConnectParamValue] = db.NO_DB_PARAMS
    if config is not None or Path(path).is_file():
        try:
            db_params = load_jobs_config(path).db_params
        except ConfigError as e:
            fail(
                f"Could not load config file: {path}",
                str(e),
                "Use --config to point at a jobs config file, or leave it out: "
                "the database is then --database, JOB_ENGINE_DATABASE_URL or the "
                "platform's DATABASE_URL.",
                problem=ConfigProblem,
            )
    url = db.jobs_database_url(database_url, db_params)
    if not url:
        fail(
            "No database configured.",
            db.NO_JOBS_DATABASE_HINT,
            problem=ConfigProblem,
        )
    return Target(url)


async def open_bench_database(
    target: Target, *, min_size: int | None = None, max_size: int | None = None
) -> Database:
    """A connected Database at ``target``, failing as a database problem.

    ``min_size`` is the connections open before anything is timed: a run
    that needs N at once opens them here, so no measured window pays for a
    backend fork. The caller disconnects it.
    """
    try:
        return await db.open_database(target.url, min_size=min_size, max_size=max_size)
    # blind-except: whatever stops the pool opening -- a refused URL parameter,
    # an unreachable host, a refused login -- is reported, with its own
    # message, as the one thing an operator can act on: this database could
    # not be reached. `fail` exits, so nothing runs against a half-open pool.
    except Exception as e:
        fail(
            f"Failed to connect to database {target.label}: {e}",
            problem=DatabaseProblem,
        )


async def run_concurrent_flows[T](
    executor: ContextIsolatingExecutor,
    count: int,
    flow: Callable[[int], Coroutine[Any, Any, T]],
) -> list[T]:
    """Run ``flow(0) .. flow(count - 1)`` at the same time, one per thread.

    What a benchmark that needs N connections working AT ONCE runs on. The
    driver's calls block the thread that makes them, so N coroutines gathered
    on one event loop would be N statements in turn: no NOTIFY-bearing commit
    would ever wait on another and no claimer would ever lose the claim lock,
    which is the contention these benchmarks exist to measure. Each flow
    instead runs on its own thread of ``executor`` with its own event loop.

    The executor's threads are per-op database threads: each statement a flow
    makes takes a pool connection and gives it back (and the pool resets the
    session on the give-back), so it is its own implicit transaction. A flow
    that needs ONE connection for a block opens ``db.hold_connection()`` (or
    ``db.transaction()``, which also opens a transaction on it); a timed
    benchmark runs :func:`timed_flows`, which does that for every flow.

    ``executor`` must hold at least ``count`` threads, or the flows past its
    size wait for a thread and the run measures fewer of them than it says.
    It is built once per benchmark run, so every round after the first
    reuses warm threads. Call it outside any transaction: each flow runs in a
    copy of the caller's context, and a transaction open there is not one a
    flow on another thread can join.
    """
    loop = asyncio.get_running_loop()

    def runner(index: int) -> Callable[[], T]:
        def run() -> T:
            return asyncio.run(flow(index))

        return run

    return list(
        await asyncio.gather(
            *(loop.run_in_executor(executor, runner(i)) for i in range(count))
        )
    )


#: How long a timed run's flows may take to reach the start line (a thread,
#: an event loop and a held connection each). Bounded so a flow that cannot
#: get its connection fails the run instead of leaving the others waiting.
FLOW_START_TIMEOUT_SECONDS = 60.0


@dataclass
class _FlowClock:
    """The start line and finishing times of one :func:`timed_flows` run.

    ``start`` is the barrier's action: the last flow to arrive runs it, just
    before every flow is released, so the window opens when all of them are
    ready and holding their connections. Each flow writes only its own slot of
    ``ends``.
    """

    ends: list[float]
    started: float = 0.0

    def start(self) -> None:
        self.started = time.perf_counter()

    def seconds(self) -> float:
        return max(self.ends) - self.started


@dataclass(frozen=True, slots=True)
class FlowRun[T]:
    """What :func:`timed_flows` measured: each flow's result, and the window
    from the moment every flow was ready to the moment the last one finished."""

    results: list[T]
    seconds: float


pin_class(FlowRun)


async def timed_flows[T](
    database: Database,
    executor: ContextIsolatingExecutor,
    count: int,
    flow: Callable[[int], Coroutine[Any, Any, T]],
) -> FlowRun[T]:
    """:func:`run_concurrent_flows`, each flow on a connection of its own,
    timed from a start line.

    What every timed arm runs on, for two reasons the profile of the claim
    arm showed. A flow thread is a per-op database thread, so each statement
    it makes outside a block takes a pool connection and gives it back, and
    the pool resets the session on every give-back -- a second round trip per
    statement, 16% of a claim statement's wall time. Each flow here holds ONE
    connection for its run (``Database.hold_connection``), so each statement
    is still its own implicit transaction, as a real enqueuer's and worker's
    are, and costs one round trip. And each flow starts its thread's event
    loop and takes its connection BEFORE the window opens: the flows wait at a
    barrier, the last to arrive opens the window as it releases them, and
    each records when its own work ended, before its connection goes back and
    its loop closes.
    """
    clock = _FlowClock(ends=[0.0] * count)
    barrier = threading.Barrier(
        count, action=clock.start, timeout=FLOW_START_TIMEOUT_SECONDS
    )

    async def held(index: int) -> T:
        try:
            async with database.hold_connection():
                barrier.wait()
                result = await flow(index)
                clock.ends[index] = time.perf_counter()
                return result
        except BaseException:
            # A flow that fails before the start line would leave the others
            # waiting for it until the timeout: break the barrier so they
            # fail now, and the run reports this flow's error.
            barrier.abort()
            raise

    results = await run_concurrent_flows(executor, count, held)
    return FlowRun(results=results, seconds=clock.seconds())


def flow_executor(flows: int) -> ContextIsolatingExecutor:
    """Threads for :func:`run_concurrent_flows`: one per flow, never fewer."""
    return ContextIsolatingExecutor(
        max_workers=flows, thread_name_prefix="hyper jobs bench"
    )


# =========================================================================
# Guards, statistics, and cleanup
# =========================================================================


def bench_queue(kind: str) -> str:
    """A queue name that cannot collide with real work or another run."""
    return f"pjbench_{kind}_{uuid.uuid4().hex[:8]}"


#: Above this planner estimate, the guard reports the estimate instead of
#: counting. An exact count(*) on a table with the volume this platform
#: targets is itself a full scan, and a run that is about to be refused
#: does not need the number to the row.
EXACT_COUNT_CEILING = 1_000_000


async def existing_job_count(database: Database) -> tuple[int, bool]:
    """How many jobs are already here, and whether that is exact.

    The planner's estimate decides which question to ask. Small table: an
    exact ``count(*)``, because "already holds 5 jobs" is an actionable
    message and "about 500" (a stale ``reltuples``) is a confusing one.
    Large table: the estimate, flagged approximate, because counting it
    would cost more than the benchmark.
    """
    estimate = int(
        await database.query_val(
            "SELECT reltuples::bigint FROM pg_class WHERE oid = 'jorb'::regclass"
        )
        or 0
    )
    if estimate > EXACT_COUNT_CEILING:
        return estimate, True
    return int(await database.query_val("SELECT count(*) FROM jorb")), False


async def guard_busy_database(
    database: Database, *, limit: int, force: bool
) -> dict[str, Any]:
    """Refuse to benchmark a database that is already doing real work.

    Rows this run did not create compete for the same buffers, locks and
    autovacuum budget, so the numbers stop meaning anything — and the run
    adds load to whatever is using the database. ``--force`` overrides,
    deliberately loudly.
    """
    count, approximate = await existing_job_count(database)
    report = {"existing_jobs": count, "approximate": approximate, "limit": limit}
    if count <= limit:
        return report
    about = "about " if approximate else ""
    if not force:
        fail(
            f"Database already holds {about}{count} jobs (limit {limit}).",
            "Benchmarking alongside real work measures the contention, not "
            "the platform, and adds load to a database in use.",
            "Pass --force to run anyway, or --max-existing-jobs to raise the limit.",
        )
    print_warning(
        f"--force: running against a database that already holds "
        f"{about}{count} jobs; numbers include their contention."
    )
    return report


async def cleanup_queue(database: Database, queue: str) -> dict[str, int]:
    """Delete everything this run created, and nothing else.

    Scoped to one queue name by design: ``jorb_history``, ``jorb_step``,
    ``jorb_event``, ``jorb_stream`` and ``jorb_mailbox`` rows follow via ON
    DELETE CASCADE, so deleting the job rows is the whole cleanup.

    The global tables this can reach — ``jorb_queue``, the worker registry
    rows the real processes ``hyper jobs bench e2e`` starts register, and the
    schedules and DAGs ``hyper jobs bench plans`` seeds so the sweeps that read them
    have something to plan against — all carry this run's queue name, in
    ``jorb_dag``'s case as the DAG name because it has no queue column. So
    they are removed by the same predicate and no row belonging to anything
    else is ever in range. ``jorb_schedule_log`` follows its schedule by
    ON DELETE CASCADE.

    Cleanup is page-accurate, not just row-accurate: see the VACUUM below.
    """
    jobs = int(
        await database.query_val("SELECT count(*) FROM jorb WHERE queue = $1", queue)
    )
    workers = int(
        await database.query_val(
            "SELECT count(*) FROM jorb_worker WHERE queue = $1", queue
        )
    )
    await database.execute("DELETE FROM jorb WHERE queue = $1", queue)
    await database.execute("DELETE FROM jorb_queue WHERE name = $1", queue)
    await database.execute("DELETE FROM jorb_worker WHERE queue = $1", queue)
    await database.execute("DELETE FROM jorb_schedule WHERE queue = $1", queue)
    await database.execute("DELETE FROM jorb_dag WHERE name = $1", queue)
    # The plan seed's stored results, by the store only it uses.
    await database.execute(
        "DELETE FROM jorb_stored_result WHERE store = $1", BENCH_STORE
    )
    # The plan seed's asset history, keyed by the queue name (asset key,
    # consumer name); an event's inputs and check answers cascade from it.
    await database.execute("DELETE FROM jorb_asset_event WHERE asset_key = $1", queue)
    await database.execute("DELETE FROM jorb_asset_latest WHERE asset_key = $1", queue)
    await database.execute(
        "DELETE FROM jorb_automation_decision WHERE consumer_name = $1", queue
    )
    await database.execute(
        "DELETE FROM jorb_asset_freshness_miss WHERE asset_key = $1", queue
    )

    # Deleting the rows is not the whole cleanup, because a deleted row is not
    # a gone row: it leaves a dead tuple and an unset visibility-map bit. A
    # benchmark churns hundreds of thousands of them, which measurably changes
    # how the planner costs OTHER queries on the same database -- enough to
    # turn index-only scans into heap access and fail plan assertions in tests
    # that never ran a benchmark. A tool that silently degrades everything
    # sharing its database is not usable infrastructure.
    #
    # Plain VACUUM, never FULL: this resets the visibility map and statistics
    # without taking an exclusive lock, so it is safe even on a live table.
    # It does not return pages to the operating system; it makes them reusable,
    # which is what the planner cares about.
    await database.execute("VACUUM (ANALYZE) jorb")
    await database.execute("VACUUM (ANALYZE) jorb_history")
    return {"jobs_deleted": jobs, "workers_deleted": workers}


def summarize(samples: Sequence[float]) -> dict[str, Any]:
    """Median plus spread for a set of timings.

    The median is the headline because one sample is noise; the spread is
    reported alongside it because a median with a 3x spread is also noise,
    and a reader who cannot see that will believe the median.
    """
    if not samples:
        return {
            "median": 0.0,
            "min": 0.0,
            "max": 0.0,
            "spread": 0.0,
            "spread_pct": 0.0,
            "runs": 0,
            "samples": [],
        }
    median = statistics.median(samples)
    low, high = min(samples), max(samples)
    return {
        "median": median,
        "min": low,
        "max": high,
        "spread": high - low,
        "spread_pct": ((high - low) / median * 100.0) if median else 0.0,
        "runs": len(samples),
        "samples": list(samples),
    }


async def repeat_timed(
    run: Callable[[], Any],
    *,
    repeat: int,
    warmup: bool,
    setup: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run a coroutine factory ``repeat`` times, timing each.

    ``setup`` runs before every measured run and is NOT timed — it is where
    a benchmark puts the work of getting back to a comparable starting
    state, which is usually deleting what the last run inserted and has
    nothing to do with the thing being measured.

    The warm-up run is REPORTED but never folded into the statistics:
    first-touch page cache and first-plan effects otherwise dominate a small
    run and make an improvement look like a regression.

    A run that returns a float has timed itself, and that is its sample: a
    concurrent run (:func:`timed_flows`) opens its window only once every
    flow is started and holding its connection, which a clock around the
    call cannot see. A run that returns None is timed around the call.
    """

    async def timed() -> float:
        started = time.perf_counter()
        measured = await run()
        if isinstance(measured, float):
            return measured
        return time.perf_counter() - started

    warmup_seconds: float | None = None
    if warmup:
        if setup is not None:
            await setup()
        warmup_seconds = await timed()

    samples: list[float] = []
    for _ in range(repeat):
        if setup is not None:
            await setup()
        samples.append(await timed())

    result = summarize(samples)
    result["warmup_seconds"] = warmup_seconds
    return result


# =========================================================================
# Trigger toggling — the one genuinely dangerous thing in here
# =========================================================================

#: Triggers disabled right now that have not been re-enabled yet. A
#: benchmark that leaves jorb_history_record or jorb_enqueued_notify
#: disabled silently breaks the audit trail or every worker wakeup in the
#: install, so this list is drained from three places (see run_command and
#: TriggerToggle) rather than one.
_PENDING_RESTORE: list[tuple[str, tuple[str, ...]]] = []
_ATEXIT_REGISTERED = False


async def _set_triggers(
    database: Database, triggers: Sequence[str], enable: bool
) -> None:
    verb = "ENABLE" if enable else "DISABLE"
    for name in triggers:
        # Names are module constants, never operator input.
        await database.execute(f"ALTER TABLE jorb {verb} TRIGGER {name}")


async def _restore_via_new_database(url: str, triggers: tuple[str, ...]) -> None:
    database = await db.open_database(url)
    try:
        await _set_triggers(database, triggers, enable=True)
    finally:
        await database.disconnect()


def _restore_pending_triggers() -> None:
    """Re-enable anything ``TriggerToggle``'s own ``finally`` could not.

    Reached when the in-band restore failed — a database that went away
    mid-run, or an event loop torn down under the unwinding — so it opens a
    fresh Database on a fresh loop. If even that fails it prints the exact
    ALTER TABLE statements to run by hand, because an operator who is told
    only that something went wrong cannot fix a disabled trigger.
    """
    while _PENDING_RESTORE:
        url, triggers = _PENDING_RESTORE.pop()
        try:
            asyncio.run(_restore_via_new_database(url, triggers))
            print(
                f"hyper jobs bench: re-enabled triggers {', '.join(triggers)} on jorb",
                file=sys.stderr,
            )
        except BaseException as e:  # blind-except: the rescue's last resort -- it prints the exact statements to run by hand, and an interrupt here must still print them
            print(
                f"hyper jobs bench: CRITICAL - could not re-enable triggers "
                f"{', '.join(triggers)} on jorb ({e}). Run: "
                + "; ".join(f"ALTER TABLE jorb ENABLE TRIGGER {t}" for t in triggers),
                file=sys.stderr,
            )


def run_command(coro: Any) -> Any:
    """``asyncio.run`` for a benchmark, with the trigger rescue attached.

    Every subcommand goes through here so the rescue runs while the
    interpreter is still fully alive. An ``atexit`` hook is NOT sufficient
    on its own and this was measured, not assumed: atexit callbacks run
    after ``threading._shutdown()``, so ``concurrent.futures``' executor is
    already closed and the fresh ``asyncio.run`` the rescue needs dies with
    "cannot schedule new futures after interpreter shutdown" — leaving the
    trigger disabled and only a printed remedy behind. Running the rescue
    from this ``finally`` covers a normal exit, an exception, Ctrl-C and
    SIGTERM alike; the atexit hook stays registered for the case where this
    frame itself never runs.
    """
    try:
        return asyncio.run(coro)
    finally:
        _restore_pending_triggers()


@dataclass
class TriggerToggle:
    """Disable triggers on ``jorb`` for a block, and always put them back.

    Restoration is attempted three ways because leaving one of these off is
    a silent, install-wide correctness failure rather than a slow query:
    the ``finally`` below, a SIGTERM handler that converts the signal into a
    normal unwind, and an ``atexit`` hook that opens a fresh Database at the
    same URL.
    """

    database: Database
    triggers: tuple[str, ...]
    _previous_sigterm: Any = None

    async def __aenter__(self) -> TriggerToggle:
        global _ATEXIT_REGISTERED
        if not self.triggers:
            return self
        await _set_triggers(self.database, self.triggers, enable=False)
        _PENDING_RESTORE.append((self.database.url, self.triggers))
        if not _ATEXIT_REGISTERED:
            atexit.register(_restore_pending_triggers)
            _ATEXIT_REGISTERED = True
        # SIGTERM otherwise kills the process without running atexit.
        with contextlib.suppress(ValueError, OSError):
            self._previous_sigterm = signal.signal(signal.SIGTERM, _sigterm_exits)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if not self.triggers:
            return
        try:
            await _set_triggers(self.database, self.triggers, enable=True)
        except BaseException:
            # Leave the entry queued so the atexit hook retries it on a new
            # Database; re-raising here would lose the restore entirely.
            raise
        else:
            with contextlib.suppress(ValueError):
                _PENDING_RESTORE.remove((self.database.url, self.triggers))
        finally:
            if self._previous_sigterm is not None:
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(signal.SIGTERM, self._previous_sigterm)


def _sigterm_exits(signum: int, frame: Any) -> None:
    """Turn SIGTERM into SystemExit so ``atexit`` (and the restore) runs."""
    raise SystemExit(128 + signum)


# =========================================================================
# 1. enqueue — insert throughput and what the triggers cost
# =========================================================================

ENQUEUE_SQL = """
    INSERT INTO jorb (job_name, kwargs, queue, priority)
    SELECT $1, jsonb_build_object('n', i), $2, 100
    FROM generate_series(1, $3::int) i
"""

#: What an e2e round's jorb looked like when its fleet started, reported with
#: the round: the rows the planner believes are there (``reltuples``, from the
#: ANALYZE the round just ran) and the dead tuples VACUUM could not remove --
#: non-zero means something in the database holds the vacuum horizon back,
#: and every claim then walks those rows' index entries.
TABLE_STATE_SQL = """
    SELECT c.reltuples::bigint                    AS planner_rows,
           pg_stat_get_dead_tuples(c.oid)::bigint AS dead_tuples
      FROM pg_class c
     WHERE c.oid = 'jorb'::regclass
"""

ENQUEUE_ONE_SQL = """
    INSERT INTO jorb (job_name, kwargs, queue, priority)
    VALUES ($1, '{}'::jsonb, $2, 100)
"""

#: (key, triggers to disable). ``all_triggers_on`` needs no toggling and is
#: the number an operator actually gets; the rest attribute its cost.
#: ``all_notify_off`` is the upper bound: what enqueue costs with NOTIFY
#: out of the commit path entirely.
ENQUEUE_VARIANTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("all_triggers_on", ()),
    ("wakeup_notify_off", (TRIGGER_ENQUEUED,)),
    ("history_off", (TRIGGER_HISTORY,)),
    ("all_notify_off", NOTIFY_TRIGGERS),
    ("all_notify_and_history_off", (*NOTIFY_TRIGGERS, TRIGGER_HISTORY)),
)

#: The three ways to insert the same rows, and what each one is FOR.
#: Only the first is production enqueue; the other two exist because
#: quoting them without this label is how a several-times-optimistic number
#: gets into a document (docs/SCALE.md, "Measuring enqueue honestly").
ENQUEUE_MODE_MEANING = frozendict(
    {
        "production": (
            "concurrent connections, ONE TRANSACTION PER JOB — what a real "
            "enqueue path does, and the only number that exposes the NOTIFY "
            "commit lock"
        ),
        "serial_contrast": (
            "CONTRAST ONLY: one connection, one transaction per job. No commit "
            "concurrency, so the NOTIFY commit lock has nothing to serialize "
            "against and looks nearly free"
        ),
        "bulk_contrast": (
            "CONTRAST ONLY: one transaction inserting every row. One lock "
            "acquisition amortized over the whole batch — this is what "
            "docs/SCALE.md quotes, and it is NOT production enqueue"
        ),
    }
)


async def _insert_serial(database: Database, queue: str, jobs: int) -> None:
    for _ in range(jobs):
        await database.execute(ENQUEUE_ONE_SQL, BENCH_JOB_NAME, queue)


async def _insert_concurrent(
    database: Database,
    executor: ContextIsolatingExecutor,
    queue: str,
    concurrency: int,
    per_connection: int,
) -> float:
    """One transaction per job, on ``concurrency`` connections at once.
    Returns the seconds the inserts took, timed from the start line.

    The concurrency is the entire point. Committing a transaction that
    issued a NOTIFY takes a GLOBAL exclusive lock held until that commit
    finishes, because notifications have to be delivered in commit order
    and commit order is not established until commits complete. That
    serializes every NOTIFY-bearing commit against every other one and
    defeats group commit — which is invisible to a single client (nothing
    to serialize against) and invisible to a bulk insert (one lock for the
    whole batch).

    So the inserters are concurrent FLOWS, one thread and one held
    connection each (:func:`timed_flows`): every INSERT is its own implicit
    transaction, and ``concurrency`` of them are in flight at once -- the
    shape of request handlers enqueueing, each on its worker's own
    connection.
    """

    async def inserter(_index: int) -> None:
        await _insert_serial(database, queue, per_connection)

    return (await timed_flows(database, executor, concurrency, inserter)).seconds


async def run_enqueue(
    target: Target,
    *,
    rows: int,
    concurrency: int,
    jobs_per_connection: int,
    repeat: int,
    warmup: bool,
    allow_trigger_toggle: bool,
    max_existing_jobs: int,
    force: bool,
) -> dict[str, Any]:
    """Measure enqueue throughput the way production actually enqueues.

    The headline is the CONCURRENT, one-transaction-per-job mode, because
    that is the only one that pays what the engine's NOTIFY triggers really
    cost: a transaction that issues a NOTIFY takes a global exclusive lock
    at commit, so concurrent enqueues serialize against each other instead
    of grouping -- for as long as a commit takes, which is the server's WAL
    flush when its commits wait for one (docs/SCALE.md records what it
    measured, and on which server settings).

    Two consequences that the output is arranged to make unmissable:

    * The bulk number (one transaction inserting 20k rows) amortizes a
      single lock acquisition and a single commit over the whole batch, and
      overstates production enqueue several times over (6x when docs/SCALE.md
      first measured it, 7.5x on 2026-11-07). It is reported here as
      ``bulk_contrast`` and nothing else.
    * The cost is per COMMIT, not per notification — and that is a much
      sharper statement than "trimming channels never helps", which is what
      this docstring used to say and what the numbers used to look like.

      What was actually measured, in order. While several channels still
      notified unconditionally, silencing any ONE of them recovered nothing:
      switching off the three-per-lifecycle ``job_state_change`` firehose
      left the ceiling where it was, because the surviving ungated channels
      took the same global lock in the same commit. Gating ``jorb_done`` on
      ``jorb.awaited`` then bought 1.01x, for the same reason. Deleting
      ``job_state_change`` — the LAST ungated channel — measured 2.63-2.95x
      on the completion path, on a server whose commits waited for the WAL
      flush (the lock is held for the length of a commit; with
      ``synchronous_commit = off`` the same deletion measured 1.03-1.51x).

      Same mechanism throughout: what the lock responds to is the number of
      COMMITS that notify at all, not the number of notifications inside
      them. Removing one of several ungated channels buys nothing; removing
      the last one buys everything, because that is the commit which stops
      taking the lock. The lesson is not "do not trim" — it is that partial
      trimming is worth exactly zero until a commit path reaches zero, so
      the unit of optimization is the transaction, never the channel.
    """
    queue = bench_queue("enqueue")
    # One connection per inserter flow, plus the one this (the main) thread
    # keeps for the serial and bulk contrasts, the resets and the cleanup --
    # all open before the first timed run.
    connections = concurrency + 1
    database = await open_bench_database(
        target, min_size=connections, max_size=connections
    )
    executor = flow_executor(concurrency)
    result: dict[str, Any] = {}
    production_jobs = concurrency * jobs_per_connection
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )

        async def reset() -> None:
            await database.execute("DELETE FROM jorb WHERE queue = $1", queue)

        workloads: dict[str, tuple[int, Callable[[], Any]]] = {
            "production": (
                production_jobs,
                lambda: _insert_concurrent(
                    database, executor, queue, concurrency, jobs_per_connection
                ),
            ),
            "serial_contrast": (
                production_jobs,
                lambda: _insert_serial(database, queue, production_jobs),
            ),
            "bulk_contrast": (
                rows,
                lambda: database.execute(ENQUEUE_SQL, BENCH_JOB_NAME, queue, rows),
            ),
        }

        modes: dict[str, Any] = {}
        for mode, (job_count, work) in workloads.items():
            variants: dict[str, Any] = {}
            for key, triggers in ENQUEUE_VARIANTS:
                if triggers and not allow_trigger_toggle:
                    variants[key] = {"skipped": "requires --allow-trigger-toggle"}
                    continue
                async with TriggerToggle(database, triggers):
                    timing = await repeat_timed(
                        work, repeat=repeat, warmup=warmup, setup=reset
                    )
                timing["disabled_triggers"] = list(triggers)
                timing["jobs"] = job_count
                timing["jobs_per_second"] = (
                    job_count / timing["median"] if timing["median"] else 0.0
                )
                timing["milliseconds"] = timing["median"] * 1000.0
                variants[key] = timing
            modes[mode] = {
                "meaning": ENQUEUE_MODE_MEANING[mode],
                "jobs": job_count,
                "variants": variants,
                "jobs_per_second": float(
                    variants["all_triggers_on"].get("jobs_per_second") or 0.0
                ),
            }

        result.update(
            {
                "benchmark": "enqueue",
                "database": target.label,
                "queue": queue,
                "concurrency": concurrency,
                "jobs_per_connection": jobs_per_connection,
                "jobs": production_jobs,
                "rows": rows,
                "repeat": repeat,
                "guard": guard,
                "trigger_toggle_allowed": allow_trigger_toggle,
                "modes": modes,
                "jobs_per_second": modes["production"]["jobs_per_second"],
                "notify_commit_lock": _notify_commit_lock_cost(modes),
                "headroom_vs_target_rate": (
                    modes["production"]["jobs_per_second"] / SCALE_TARGET_RATE
                ),
                "target_rate": SCALE_TARGET_RATE,
            }
        )
        return result
    finally:
        executor.shutdown(wait=True)
        try:
            result["cleanup"] = await cleanup_queue(database, queue)
        finally:
            await database.disconnect()


def _notify_commit_lock_cost(modes: dict[str, Any]) -> dict[str, Any]:
    """What NOTIFY-in-the-commit-path costs, and what it does NOT cost.

    ``wakeup_only_recovery_pct`` is reported next to the full cost on
    purpose. ``jorb_enqueued`` is the only channel on the INSERT path, so
    turning it off and turning ALL notification off are the same experiment
    for enqueue — and they must therefore report the same recovery. When
    they do, that is the per-COMMIT mechanism visible in one line: the last
    channel to leave a commit path is the one that pays for everything.
    When they DISAGREE, the run is noisy rather than informative: they are
    the same experiment, so the spread between them is a lower bound on
    this machine's measurement error, and neither figure means more than
    that gap. Read ``spread_pct`` on the variants before quoting either.

    WHAT THIS GAP IS MADE OF, now that the channel is gated. Nothing is
    parked on the bench's queue, so the ``idle_worker`` gate says no and no
    notification is emitted at all — ``hyper jobs bench notify``'s unobserved phase
    measures exactly zero on this channel. The throughput this variant
    recovers is therefore NOT the commit lock: it is the price of the gate
    itself, a deferred constraint trigger dispatched per row at commit plus
    one indexed EXISTS against jorb_worker. The commit lock is on top of
    that, and is paid only when a worker really is parked. Reading this gap
    as "what NOTIFY costs" would overstate the lock and understate how much
    the gate already won.
    """

    def rate(mode: str, variant: str) -> float:
        data = modes.get(mode, {}).get("variants", {}).get(variant, {})
        return float(data.get("jobs_per_second") or 0.0)

    def recovery(mode: str, variant: str) -> float | None:
        shipped = rate(mode, "all_triggers_on")
        other = rate(mode, variant)
        if not shipped or not other:
            return None
        return (other - shipped) / shipped * 100.0

    shipped = rate("production", "all_triggers_on")
    no_notify = rate("production", "all_notify_off")
    return {
        "as_shipped_jobs_per_second": shipped,
        "no_notify_jobs_per_second": no_notify,
        "ratio": (no_notify / shipped) if shipped and no_notify else None,
        "cost_pct": (
            (no_notify - shipped) / no_notify * 100.0 if shipped and no_notify else None
        ),
        "wakeup_only_recovery_pct": recovery("production", "wakeup_notify_off"),
        "serial_contrast_recovery_pct": recovery("serial_contrast", "all_notify_off"),
        "bulk_contrast_recovery_pct": recovery("bulk_contrast", "all_notify_off"),
        "explanation": (
            "The lock is taken once per COMMIT, not once per notification. "
            "That is why removing ONE of several ungated channels recovered "
            "nothing (the 3-of-5 job_state_change firehose: ceiling "
            "unmoved; gating jorb_done while the firehose survived: 1.01x) "
            "and why removing the LAST one recovered everything (deleting "
            "job_state_change: 2.63-2.95x on the completion path where "
            "commits wait for the WAL flush -- the lock is held for the "
            "length of a commit, so the size of the effect is the server's "
            "commit time). Partial "
            "trimming is worth zero until a commit path notifies zero "
            "times, so the unit of optimization is the transaction, not "
            "the channel: reduce commits that notify at all, gate the rest "
            "on demand, or move the notification outside the commit. "
            "CAVEAT on the numbers above: nothing is parked on the bench's "
            "queue, so jorb_enqueued's idle_worker gate emits nothing and "
            "as_shipped_jobs_per_second already excludes the commit lock. "
            "The gap to no_notify_jobs_per_second is the GATE's cost -- a "
            "deferred constraint trigger plus one indexed EXISTS -- with "
            "the lock on top of it only when a worker really is parked."
        ),
    }


# =========================================================================
# 2. claim — throughput through the real jorb_claim(), and contention
# =========================================================================

#: $4 is the claiming worker's app_version, NULL here: the benchmark measures
#: the unpinned path, which is what every job takes unless a deployment opts
#: in, and a pinned probe would measure the same statement with one more
#: equality test.
CLAIM_SQL = "SELECT id, run_epoch FROM jorb_claim($1, $2::text[], $3, $4, $5, $6, $7)"

#: What a real worker writes the instant its job returns -- the worker's own
#: epoch-fenced terminal statement, not an approximation of it, so a churn arm
#: pays the same triggers, history row and page writes production pays.
FINISH_SQL = STMTS["finished"]


@dataclass(frozen=True)
class ClaimArm:
    """One shape the claim path gets measured in.

    ``max_active_jobs`` of None means the queue has no control row at all, so
    ``jorb_claim`` never takes the advisory lock: the lock-free fast path.

    ``finish`` separates a DRAIN arm from a CHURN arm, and it is the whole
    reason this dataclass exists. A drain arm never completes anything, so
    its in-flight count only grows -- under a cap that can bind it would
    admit exactly ``cap`` jobs and then spin until the deadline, and under a
    cap that cannot bind it makes the cap's own ``count(*)`` more expensive
    with every claim it makes. A churn arm hands the slot back immediately,
    which is the only shape in which a capped queue is a *queue* rather than
    a one-shot admission of ``cap`` jobs.

    ``hold_seconds`` stands in for the job itself, and a cap is meaningless
    without it: ``max_active_jobs`` bounds in-flight work, so the throughput
    a cap permits is ``cap / duration``. With an instantaneous job even a cap
    of 1 permits thousands per second, so a cap benchmarked against zero-cost
    jobs measures the lock and reports it as the cap.

    ``claimers`` is per-arm because a cap is a SIZING decision: nobody runs
    32 workers against a cap of 2. A low-cap arm runs one claimer per slot,
    so what it reports is the ceiling the cap imposes rather than the cost of
    thirty workers being told no.
    """

    key: str
    what: str
    max_active_jobs: int | None
    claimers: int
    hold_seconds: float
    finish: bool

    @property
    def cap_can_bind(self) -> bool:
        """Can this arm's cap ever refuse a claim?

        In-flight work can never exceed the claimer count, so a cap at or
        above it is decorative: it costs the advisory lock and the count, and
        refuses nothing. That distinction decides what an empty-handed return
        MEANS here, and conflating a cap doing its job with a lost lock would
        credit the lock for work the cap correctly refused.
        """
        return self.max_active_jobs is not None and self.max_active_jobs < self.claimers

    @property
    def cap_ceiling_per_second(self) -> float | None:
        """The rate the cap alone permits, ``cap / duration``.

        None when there is no cap, or when the arm holds nothing and the
        "duration" is a round trip rather than a job.
        """
        if self.max_active_jobs is None or not self.hold_seconds:
            return None
        return self.max_active_jobs / self.hold_seconds


def claim_arms(
    *, workers: int, jobs: int, low_cap: int, high_cap: int, hold_ms: float
) -> tuple[ClaimArm, ...]:
    """The five shapes, and why each one is here.

    The first two are the drain arms this benchmark has always run. The three
    churn arms exist to answer one question the drain arms cannot: a capped
    queue's *sustained* admission rate, which is what a 278/s requirement is
    stated in. They are sized so that each one has exactly one candidate
    bottleneck -- the low-cap arm is provisioned to its cap so the cap binds,
    the high-cap arm is provisioned far past the measured lock ceiling so the
    LOCK binds, and the uncapped churn arm is the same claimers with no lock
    at all, which is what the other two are read against.
    """
    hold = hold_ms / 1000.0
    # 4x, because a churn claimer spends most of its cycle holding a job
    # rather than claiming one: it takes that many to keep the serialised
    # section busy, and if it does not the arm reports the claimer count.
    churn_claimers = workers * 4
    return (
        ClaimArm(
            "uncapped",
            "no control row: the lock-free fast path",
            None,
            workers,
            0.0,
            False,
        ),
        ClaimArm(
            "capped",
            "cap far above the job count and nothing completes, so every "
            "empty-handed return is a lost lock and never a refusal",
            jobs + 1000,
            workers,
            0.0,
            False,
        ),
        ClaimArm(
            "churn_uncapped",
            "short jobs, completed and the slot returned, no lock: the "
            "control the two capped churn arms are read against",
            None,
            churn_claimers,
            hold,
            True,
        ),
        ClaimArm(
            "churn_cap_high",
            "short jobs under a cap too high to ever refuse: the serialised "
            "section is the only constraint left, which is the shape a batch "
            "claim would exist to speed up",
            high_cap,
            churn_claimers,
            hold,
            True,
        ),
        ClaimArm(
            "churn_cap_low",
            "short jobs under a cap sized to bind, one claimer per slot: the "
            "cap is the constraint and no claim strategy can lift it",
            low_cap,
            low_cap,
            hold,
            True,
        ),
    )


@dataclass
class _Remaining:
    """The jobs a claim round has left to hand out, shared by its claimers.

    The claimers are flows on separate threads (see ``_claim_round``), so the
    count is taken and zeroed under a lock: a decrement two claimers raced
    would leave the round believing work remains after the last claim, and
    every claimer would then pay one more empty claim and count to find out.
    Reading it without the lock is a plain int read, which is all the loop's
    stop test needs.
    """

    left: int
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def take(self) -> None:
        with self._lock:
            self.left -= 1

    def drained(self) -> None:
        with self._lock:
            self.left = 0


async def _claim_loop(
    database: Database,
    queue: str,
    worker_index: int,
    deadline: float,
    remaining: _Remaining,
    arm: ClaimArm,
) -> dict[str, int]:
    """One claimer, hammering ``jorb_claim`` until the queue is empty.

    Counts the empty-handed returns separately from the claims: for a queue
    whose cap cannot bind (see ``ClaimArm.cap_can_bind``), an empty return
    means the claimer lost the per-queue advisory lock, and that ratio is the
    number that says a capped queue is thrashing rather than working. For an
    arm whose cap CAN bind the same return also happens when the cap refuses,
    and the two are not separable from out here -- which is why only the
    non-binding arms report it as a lock miss.

    Runs as its own flow on its own thread, and NOT inside a transaction:
    each claim, count and finish is its own implicit transaction, exactly as
    a real worker issues them. One transaction around the loop would hold
    every claimed row's lock and jorb_claim's per-queue advisory lock (it is
    transaction-scoped) until the loop ended, which would serialise the
    claimers on the lock this benchmark measures them contending for.
    """
    claims = 0
    empty_with_work = 0
    while time.monotonic() < deadline and remaining.left > 0:
        row = await database.query_one(
            CLAIM_SQL,
            queue,
            ["bench"],
            1000,
            None,
            worker_index,
            "hyper jobs bench",
            None,
        )
        if row is None:
            queued = await database.query_val(
                "SELECT count(*) FROM jorb "
                "WHERE queue = $1 AND state = 'queued' AND run_at <= now()",
                queue,
            )
            if queued:
                empty_with_work += 1
            else:
                remaining.drained()
                break
        else:
            claims += 1
            remaining.take()
            if arm.finish:
                if arm.hold_seconds:
                    await asyncio.sleep(arm.hold_seconds)
                # The job's result: BenchJob returns a small object, and an
                # empty one is the same row write.
                await database.execute(FINISH_SQL, row["id"], {}, row["run_epoch"])
    return {"claims": claims, "empty_with_work": empty_with_work}


async def _seed_claimable(database: Database, queue: str, jobs: int) -> None:
    await database.execute("DELETE FROM jorb WHERE queue = $1", queue)
    await database.execute(ENQUEUE_SQL, BENCH_JOB_NAME, queue, jobs)


async def _claim_round(
    database: Database,
    executor: ContextIsolatingExecutor,
    queue: str,
    jobs: int,
    arm: ClaimArm,
) -> dict[str, Any]:
    """One arm, one round: seed ``jobs``, then ``arm.claimers`` concurrent
    claimer flows, each on a connection of its own (:func:`timed_flows`),
    until they are gone. Timed from the start line: the flows' threads,
    loops and connections are up before the window opens."""
    await _seed_claimable(database, queue, jobs)
    remaining = _Remaining(jobs)
    deadline = time.monotonic() + FLOW_START_TIMEOUT_SECONDS + 120.0

    async def claimer(index: int) -> dict[str, int]:
        return await _claim_loop(database, queue, index, deadline, remaining, arm)

    run = await timed_flows(database, executor, arm.claimers, claimer)
    results = run.results
    elapsed = run.seconds
    claims = sum(r["claims"] for r in results)
    empty = sum(r["empty_with_work"] for r in results)
    attempts = claims + empty
    return {
        "seconds": elapsed,
        "claims": claims,
        "empty_claims_with_work_available": empty,
        "attempts": attempts,
        "claims_per_second": claims / elapsed if elapsed else 0.0,
        "lock_miss_rate": (empty / attempts) if attempts else 0.0,
    }


async def run_claim(
    target: Target,
    *,
    workers: int,
    jobs: int,
    repeat: int,
    warmup: bool,
    max_existing_jobs: int,
    force: bool,
    low_cap: int = 2,
    high_cap: int = 1000,
    hold_ms: float = 5.0,
    circuit_failure_threshold: int | None = None,
) -> dict[str, Any]:
    """Claim throughput on an uncapped queue and on capped ones.

    ``circuit_failure_threshold`` turns the circuit breaker on for every arm's queue
    (jorb_queue.circuit_failure_threshold, no circuit rows): the claim then
    takes the circuit-aware statement, which LEFT JOINs jorb_circuit, and
    the arms measure what that costs against a run without it.

    Five arms (see ``claim_arms``), all interleaved. The two drain arms
    answer "what does one claim cost", the three churn arms answer "what rate
    can a capped queue SUSTAIN", which is the only form in which the 278/s
    reference workload can be compared against a cap at all.
    """
    arms = claim_arms(
        workers=workers, jobs=jobs, low_cap=low_cap, high_cap=high_cap, hold_ms=hold_ms
    )
    claimers = max(a.claimers for a in arms)
    # One connection per claimer flow, plus the one this (the main) thread
    # keeps for seeding, the queue control row and the cleanup.
    connections = max(claimers, 2) + 1
    queue = bench_queue("claim")
    database = await open_bench_database(
        target, min_size=min(workers, claimers) + 1, max_size=connections
    )
    executor = flow_executor(claimers)
    modes: dict[str, Any] = {}
    result: dict[str, Any] = {}
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )

        async def install(arm: ClaimArm) -> None:
            await database.execute("DELETE FROM jorb_queue WHERE name = $1", queue)
            if arm.max_active_jobs is not None or circuit_failure_threshold is not None:
                await database.execute(
                    "INSERT INTO jorb_queue (name, max_active_jobs, "
                    "circuit_failure_threshold) VALUES ($1, $2, $3)",
                    queue,
                    arm.max_active_jobs,
                    circuit_failure_threshold,
                )

        # INTERLEAVED, not one mode then the other. Running every uncapped
        # repeat before every capped one lands all of the machine's drift on
        # whichever mode went last -- and the reported number is their RATIO,
        # so the drift is indistinguishable from the effect being measured.
        # This is not hypothetical: a run of this benchmark once moved the
        # uncapped rate 15x on an unchanged schema, purely because the box
        # picked up load between the two halves. Alternating rounds makes
        # drift show up as spread in both modes instead of as a result in one.
        by_mode: dict[str, list[dict[str, Any]]] = {arm.key: [] for arm in arms}
        if warmup:
            for arm in arms:
                await install(arm)
                await _claim_round(database, executor, queue, min(jobs, 100), arm)
        for _ in range(repeat):
            for arm in arms:
                await install(arm)
                by_mode[arm.key].append(
                    await _claim_round(database, executor, queue, jobs, arm)
                )

        for arm in arms:
            rounds = by_mode[arm.key]
            rates = [r["claims_per_second"] for r in rounds]
            summary = summarize(rates)
            modes[arm.key] = {
                "what": arm.what,
                "claims_per_second": summary,
                "seconds": summarize([r["seconds"] for r in rounds]),
                "claims": rounds[-1]["claims"] if rounds else 0,
                "empty_claims_with_work_available": sum(
                    r["empty_claims_with_work_available"] for r in rounds
                ),
                "lock_miss_rate": statistics.median(
                    [r["lock_miss_rate"] for r in rounds]
                )
                if rounds
                else 0.0,
                "empty_returns_mean": (
                    "cap refusals AND lock misses, not separable"
                    if arm.cap_can_bind
                    else "lost advisory locks only: this cap cannot refuse"
                ),
                "max_active_jobs": arm.max_active_jobs,
                "claimers": arm.claimers,
                "hold_ms": arm.hold_seconds * 1000.0,
                "completes_jobs": arm.finish,
                "cap_ceiling_per_second": arm.cap_ceiling_per_second,
                "headroom_vs_target_rate": (
                    summary["median"] / SCALE_TARGET_RATE if summary["median"] else 0.0
                ),
            }

        uncapped = modes["uncapped"]["claims_per_second"]["median"]
        capped = modes["capped"]["claims_per_second"]["median"]
        churn_uncapped = modes["churn_uncapped"]["claims_per_second"]["median"]
        churn_high = modes["churn_cap_high"]["claims_per_second"]["median"]
        result.update(
            {
                "benchmark": "claim",
                "database": target.label,
                "queue": queue,
                "workers": workers,
                "jobs": jobs,
                "repeat": repeat,
                "hold_ms": hold_ms,
                "circuit_failure_threshold": circuit_failure_threshold,
                "low_cap": low_cap,
                "high_cap": high_cap,
                "guard": guard,
                "modes": modes,
                "capped_throughput_ratio": (capped / uncapped) if uncapped else 0.0,
                # What serialising costs a queue whose cap never refuses: the
                # price of exactness, isolated from the cap itself.
                "churn_capped_throughput_ratio": (
                    (churn_high / churn_uncapped) if churn_uncapped else 0.0
                ),
                "claims_per_second": uncapped,
                "target_rate": SCALE_TARGET_RATE,
                "headroom_vs_target_rate": (
                    uncapped / SCALE_TARGET_RATE if uncapped else 0.0
                ),
                # The one number the batch-claim question turns on: what a
                # capped queue sustains when the LOCK, not the cap, is what
                # is left binding.
                "capped_headroom_vs_target_rate": (
                    churn_high / SCALE_TARGET_RATE if churn_high else 0.0
                ),
            }
        )
        return result
    finally:
        executor.shutdown(wait=True)
        try:
            result["cleanup"] = await cleanup_queue(database, queue)
        finally:
            await database.disconnect()


# =========================================================================
# 3. e2e — real worker processes, real end-to-end latency
# =========================================================================


#: Seconds between samples of the e2e fleet's resident size: often enough to
#: see a drain's peak, rarely enough that ``ps`` costs nothing it measures.
FLEET_RSS_SAMPLE_SECONDS = 0.5


def _children_cpu_seconds() -> float:
    """User + system CPU of every child this process has reaped (and of
    what each of them reaped): a fleet's whole CPU once it has exited."""
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


@contextlib.contextmanager
def worker_config() -> Iterator[str]:
    """A throwaway jobs config file for the worker processes to read.

    ``hyper jobs worker`` requires a config file, so a run writes an empty one for its
    fleet. It names no database: the workers are handed the run's URL as
    ``--database`` (see ``_e2e_round``). Removed in the finally.
    """
    handle, path = tempfile.mkstemp(prefix="pjbench_conf_", suffix=".toml")
    try:
        os.close(handle)
        write_config_toml(Path(path), job_packages=("hyperdjango.jobs.bench",))
        yield path
    finally:
        with contextlib.suppress(OSError):
            Path(path).unlink()


async def _e2e_round(
    database: Database,
    config_path: str,
    queue: str,
    jobs: int,
    workers: int,
    timeout: float,
    reload_jobs: bool = False,
    isolation: str = "threads",
) -> dict[str, Any]:
    """Enqueue, run real ``hyper jobs worker`` workers, and measure what came out.

    Deliberately runs `hyper jobs worker` with a process group kill (the
    helpers in hyperdjango/jobs/procs.py), not an in-process Worker: a
    worker that only ever runs inside the benchmark's own event loop is not
    the thing an operator deploys. The fleet opens the run's own database:
    ``--database`` is the URL this harness is measuring through.

    What the fleet itself cost is measured beside what it did: its CPU (the
    fleet process and every worker process it reaped, from this process's
    RUSAGE_CHILDREN across the round -- start, drain and stop -- less the
    ``ps`` calls that sample its memory) and the peak resident size of its
    whole process tree, sampled every :data:`FLEET_RSS_SAMPLE_SECONDS`.
    """
    await database.execute("DELETE FROM jorb WHERE queue = $1", queue)
    await database.execute(ENQUEUE_SQL, BENCH_JOB_NAME, queue, jobs)
    # The round is measured on statistics that describe the rows it runs on.
    # Left alone, they describe what the last VACUUM (ANALYZE) saw -- this
    # harness's own cleanup of the previous run, i.e. an EMPTY jorb -- and on
    # those every partial index looks empty, so each claimed job's by-id
    # transitions (`run`, `finished`) are planned on jorb_lane_inflight_idx
    # filtering on id instead of on the primary key: a walk of every in-flight
    # entry, dead ones included, per transition, until autovacuum happens to
    # re-analyze mid-run. That is half of the bench's bimodality (~65 vs
    # ~1500 jobs/s on one host); the other half was the wake gate's own shape
    # (pj STMTS["enqueue-next-self-finished"]). The VACUUM also returns the
    # previous round's deleted rows, so they are not under the claim index.
    await database.execute("VACUUM (ANALYZE) jorb")
    table = await database.query_one(TABLE_STATE_SQL)

    args = [
        "worker",
        "--config",
        config_path,
        "--database",
        database.url,
        "--workers",
        str(workers),
        "--isolation",
        isolation,
    ]
    if reload_jobs:
        args.append("--reload")
    for _ in range(workers):
        args.extend(["--queue", queue])

    cpu_before = _children_cpu_seconds()
    sampler_cpu = 0.0
    peak_rss_mb = 0.0
    sampled_at = 0.0
    wall_started = time.perf_counter()
    proc = spawn(*args)
    terminal = 0
    timed_out = False
    try:

        async def all_done() -> Any:
            nonlocal terminal, sampler_cpu, peak_rss_mb, sampled_at
            now = time.perf_counter()
            if now - sampled_at >= FLEET_RSS_SAMPLE_SECONDS:
                sampled_at = now
                # ps is a child too: its CPU is taken back out of the fleet's
                before = _children_cpu_seconds()
                rss = read_process_tree().subtree_mb(proc.pid)
                sampler_cpu += _children_cpu_seconds() - before
                peak_rss_mb = max(peak_rss_mb, rss)
            terminal = int(
                await database.query_val(
                    "SELECT count(*) FROM jorb WHERE queue = $1 "
                    f"AND state IN ({TERMINAL_STATES_SQL})",
                    queue,
                )
            )
            return terminal >= jobs

        try:
            await wait_until(all_done, timeout=timeout, interval=0.1, what="drain")
        except AssertionError:
            timed_out = True
    finally:
        stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)
    wall_seconds = time.perf_counter() - wall_started
    fleet_cpu_seconds = max(_children_cpu_seconds() - cpu_before - sampler_cpu, 0.0)

    # COALESCE down the admission timestamps rather than requiring
    # claimed_at: a job whose admission stamp is missing is still a job the
    # fleet completed, and dropping it would report a throughput of zero for
    # a run that plainly did work — the one output a benchmark must never
    # produce, because it reads as a catastrophic regression.
    rows = await database.query(
        """
        SELECT EXTRACT(EPOCH FROM (finished_at - created_at)) AS enqueue_to_finished,
               EXTRACT(EPOCH FROM (
                   finished_at - COALESCE(claimed_at, started_at, created_at)
               ))                                       AS claim_to_finished
        FROM jorb
        WHERE queue = $1 AND finished_at IS NOT NULL
        """,
        queue,
    )
    window = await database.query_one(
        """
        SELECT EXTRACT(EPOCH FROM (
                   max(finished_at) - min(COALESCE(claimed_at, started_at, created_at))
               ))       AS drain_seconds,
               count(*) AS finished
        FROM jorb
        WHERE queue = $1 AND finished_at IS NOT NULL
        """,
        queue,
    )
    drain_seconds = max(float(window["drain_seconds"] or 0.0), 0.0)
    finished = int(window["finished"] or 0)
    # A drain window of zero means the whole batch landed inside one clock
    # tick, not that it was infinitely fast. Fall back to wall time and SAY
    # which basis was used, so two runs are only ever compared like for like.
    basis = "first_claim_to_last_finish" if drain_seconds > 0 else "wall_clock"
    measured_seconds = drain_seconds if drain_seconds > 0 else wall_seconds

    return {
        "enqueued": jobs,
        "finished": finished,
        "timed_out": timed_out,
        "isolation": isolation,
        "table_at_start": {
            "planner_rows": int(table["planner_rows"]),
            "dead_tuples": int(table["dead_tuples"]),
        },
        "fleet_cpu_seconds": fleet_cpu_seconds,
        "fleet_cpu_ms_per_job": (
            fleet_cpu_seconds * 1000.0 / finished if finished else 0.0
        ),
        "fleet_peak_rss_mb": peak_rss_mb,
        "wall_seconds": wall_seconds,
        "drain_seconds": drain_seconds,
        "drain_basis": basis,
        "jobs_per_second": (finished / measured_seconds) if measured_seconds else 0.0,
        "jobs_per_second_including_startup": (
            finished / wall_seconds if wall_seconds else 0.0
        ),
        "enqueue_to_finished": _latency_block(
            [float(r["enqueue_to_finished"] or 0.0) for r in rows]
        ),
        "claim_to_finished": _latency_block(
            [float(r["claim_to_finished"] or 0.0) for r in rows]
        ),
    }


def _latency_block(values: Sequence[float]) -> dict[str, float]:
    return {
        "p50": sample_quantile(values, Fraction(1, 2)) or 0.0,
        "p95": sample_quantile(values, Fraction(95, 100)) or 0.0,
        "p99": sample_quantile(values, Fraction(99, 100)) or 0.0,
        "max": max(values) if values else 0.0,
        "min": min(values) if values else 0.0,
        "count": float(len(values)),
    }


async def run_e2e(
    target: Target,
    *,
    jobs: int,
    workers: int,
    repeat: int,
    warmup: bool,
    timeout_seconds: float,
    max_existing_jobs: int,
    force: bool,
    reload_jobs: bool = False,
    isolations: tuple[str, ...] = ("threads",),
) -> dict[str, Any]:
    """The headline number: finished jobs/sec through real processes.

    Latency is reported twice on purpose. ``enqueue_to_finished`` is what a
    caller experiences and includes waiting behind the backlog this
    benchmark deliberately creates; ``claim_to_finished`` is what the worker
    itself costs. Reporting only the first makes a fast platform look slow
    at any queue depth; reporting only the second hides the queue.

    ``reload_jobs`` starts the fleet with ``hyper jobs worker --reload``. It is a smell
    test, not the measurement: what that flag costs is measured per call by
    ``hyper jobs bench resolve``, and comparing two separate ``e2e`` invocations is
    precisely the un-interleaved before/after shape docs/TESTING.md rule 3
    exists to forbid. The flag is recorded in the JSON so a run cannot be
    mistaken for the other one.

    ``isolations`` names the fleets to run (``hyper jobs worker
    --isolation``). Given two, each repeat runs one round of each back to
    back -- interleaved, the comparison rule 3 asks for -- and
    ``by_isolation`` reports each one's jobs/s, fleet CPU per job and peak
    resident size; the headline numbers are the first isolation's.
    """
    queue = bench_queue("e2e")
    # One flow (this thread) drives the run; the fleet opens its own.
    database = await open_bench_database(target, min_size=1, max_size=2)
    rounds: list[dict[str, Any]] = []
    warmup_round: dict[str, Any] | None = None
    result: dict[str, Any] = {}
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )
        with worker_config() as config_path:
            if warmup:
                for isolation in isolations:
                    warmup_round = await _e2e_round(
                        database,
                        config_path,
                        queue,
                        min(jobs, 20),
                        workers,
                        timeout_seconds,
                        reload_jobs,
                        isolation,
                    )
            for _ in range(repeat):
                for isolation in isolations:
                    rounds.append(
                        await _e2e_round(
                            database,
                            config_path,
                            queue,
                            jobs,
                            workers,
                            timeout_seconds,
                            reload_jobs,
                            isolation,
                        )
                    )

        by_isolation = {
            isolation: _isolation_summary(
                [r for r in rounds if r["isolation"] == isolation]
            )
            for isolation in isolations
        }
        headline = [r for r in rounds if r["isolation"] == isolations[0]]
        rates = [r["jobs_per_second"] for r in headline]
        median_index = rates.index(statistics.median_low(rates)) if rates else 0
        representative = headline[median_index] if headline else {}
        result.update(
            {
                "benchmark": "e2e",
                "database": target.label,
                "queue": queue,
                "jobs": jobs,
                "workers": workers,
                "repeat": repeat,
                "reload_jobs": reload_jobs,
                "isolations": list(isolations),
                "by_isolation": by_isolation,
                "guard": guard,
                "warmup": warmup_round,
                "rounds": rounds,
                "jobs_per_second": summarize(rates),
                "finished": representative.get("finished", 0),
                "timed_out": any(r["timed_out"] for r in rounds),
                "enqueue_to_finished": representative.get("enqueue_to_finished", {}),
                "claim_to_finished": representative.get("claim_to_finished", {}),
                "target_rate": SCALE_TARGET_RATE,
                "headroom_vs_target_rate": (
                    statistics.median(rates) / SCALE_TARGET_RATE if rates else 0.0
                ),
            }
        )
        return result
    finally:
        try:
            result["cleanup"] = await cleanup_queue(database, queue)
        finally:
            await database.disconnect()


def _isolation_summary(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    """One isolation's rounds of an e2e run: the medians a comparison reads."""

    def median_of(key: str) -> float:
        values = [float(r[key]) for r in rounds]
        return statistics.median(values) if values else 0.0

    return {
        "rounds": len(rounds),
        "jobs_per_second": summarize([r["jobs_per_second"] for r in rounds]),
        "fleet_cpu_ms_per_job": median_of("fleet_cpu_ms_per_job"),
        "fleet_cpu_seconds": median_of("fleet_cpu_seconds"),
        "fleet_peak_rss_mb": median_of("fleet_peak_rss_mb"),
    }


# =========================================================================
# 4. notify — the fan-out that docs/SCALE.md calls the cliff
# =========================================================================


async def run_notify(
    target: Target,
    *,
    lifecycles: int,
    target_rate: float,
    max_existing_jobs: int,
    force: bool,
) -> dict[str, Any]:
    """Count the notifications one job lifecycle actually emits — TWICE.

    "How many notifications does a job cost?" has two correct answers on
    this schema, and the distance between them IS the demand gate. So the
    run drives the same four row writes (insert, claim, run, terminal)
    under two conditions and reports both:

      unobserved  nothing parked on the queue, nobody awaiting a result.
                  Every remaining channel is gated on demand, so the expected
                  answer is ZERO — no wakeup, no completion signal, and no
                  commit anywhere in the lifecycle that takes the NOTIFY
                  commit lock. This is what the overwhelming majority of jobs
                  cost in an installation that fires and forgets.
      observed    one worker row parked idle on the queue (the jorb_enqueued
                  gate), and jorb.awaited set on each job the way
                  wait_for_result() sets it (the jorb_done gate). Expected
                  answer: TWO, the two load-bearing wakeups and nothing else.

    Reporting only the first would understate what a watched job costs;
    reporting only the second would restate the pre-gate world. Reporting one
    number labelled "notifications per lifecycle" would be worst of all,
    because its meaning would depend on what happened to be running.

    docs/SCALE.md's old claim of five per job (~1,390/s at the reference
    rate) is refuted on both counts: three of those five were
    ``job_state_change``, a channel that no longer exists, and the remaining
    two only fire when somebody is actually waiting.

    Each of the four writes runs in its OWN transaction, because that is
    what a real install does and because PostgreSQL collapses identical
    (channel, payload) notifications within one transaction. Driving the
    lifecycles set-based instead measures the deduplication rather than the
    fan-out: ``jorb_enqueued`` carries only the queue name, so a thousand
    inserts batched into one transaction emit exactly ONE wakeup — a real
    and useful property of batch enqueue, and a completely wrong answer to
    "what does one job cost".

    Notifications from other work in the database are counted separately and
    excluded from the per-lifecycle figures.

    ``pg_notification_queue_usage()`` is sampled before and after because
    that queue is server-wide, bounded, and drains only as fast as the
    slowest listener: at 1.0 every NOTIFY-issuing transaction fails, which
    in this platform means nothing can be enqueued or completed anywhere.

    The notifications are received through the platform's LISTEN hub
    (:func:`hyperdjango.listen.subscribe`): the process's one listener
    connection LISTENs on every channel, and each NOTIFY is handed to this
    run's event loop (``on_loop``), where the counters live. The four writes
    go out only once the listener reports every channel LISTENed and read by
    the server, so a NOTIFY the run causes cannot precede the LISTEN that
    would count it.
    """
    queue = bench_queue("notify")
    # One flow (this thread) drives every write; the listener is the
    # platform's own connection, not one of these.
    database = await open_bench_database(target, min_size=1, max_size=2)
    install = await db.install_of(database)
    loop = asyncio.get_running_loop()
    job_ids: set[int] = set()
    counts: dict[str, int] = dict.fromkeys(NOTIFY_CHANNELS, 0)
    foreign: dict[str, int] = dict.fromkeys(NOTIFY_CHANNELS, 0)
    subscriptions: list[Subscription] = []
    result: dict[str, Any] = {}

    def make_handler(channel: str) -> Callable[[str], None]:
        def handler(payload: str) -> None:
            if _payload_is_ours(channel, payload, install, queue, job_ids):
                counts[channel] += 1
            else:
                foreign[channel] += 1

        return handler

    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )
        for channel in NOTIFY_CHANNELS:
            subscriptions.append(
                subscribe(database.url, channel, on_loop(loop, make_handler(channel)))
            )
        await _until_listening(database.url)

        usage_before = float(
            await database.query_val("SELECT pg_notification_queue_usage()")
        )
        usage_peak = usage_before
        phases: dict[str, Any] = {}

        phase_names = ("unobserved", "observed")
        for phase in phase_names:
            # Fresh counters per phase: the two phases are two separate
            # measurements, and carrying counts across them would report the
            # observed run's notifications as if the unobserved run had made
            # some of them.
            counts.update(dict.fromkeys(NOTIFY_CHANNELS, 0))
            foreign.update(dict.fromkeys(NOTIFY_CHANNELS, 0))
            job_ids.clear()
            observed = phase == "observed"
            if observed:
                await _park_idle_worker(database, queue)
            await _drive_lifecycles(
                database, queue, lifecycles, job_ids, observed=observed
            )
            usage_peak = max(
                usage_peak,
                float(await database.query_val("SELECT pg_notification_queue_usage()")),
            )
            total = await _drain_notifications(counts)
            phases[phase] = _notify_phase(
                dict(counts),
                {k: v for k, v in foreign.items() if v},
                total=total,
                lifecycles=lifecycles,
                target_rate=target_rate,
            )
            if phase != phase_names[-1]:
                # Each phase drives its own lifecycles. The last phase's rows
                # stay: they are what the history count below is taken from,
                # and cleanup_queue removes them at the end.
                await database.execute("DELETE FROM jorb WHERE queue = $1", queue)

        usage_after = float(
            await database.query_val("SELECT pg_notification_queue_usage()")
        )

        # History is a property of the row writes, not of who was watching:
        # jorb_record_history() fires on INSERT and on UPDATE OF state, and
        # the observed phase's extra `awaited` write touches neither.
        history_rows = int(
            await database.query_val(
                "SELECT count(*) FROM jorb_history h JOIN jorb j ON j.id = h.job_id "
                "WHERE j.queue = $1",
                queue,
            )
        )

        unobserved = phases["unobserved"]["per_lifecycle"]
        observed_rate = phases["observed"]["per_lifecycle"]
        result.update(
            {
                "benchmark": "notify",
                "database": target.label,
                "queue": queue,
                "lifecycles": lifecycles,
                "guard": guard,
                # No unqualified "per_lifecycle" key, deliberately: a single
                # name here would silently mean whichever phase the reader
                # assumed, which is exactly the ambiguity this command exists
                # to remove.
                "phases": phases,
                "per_lifecycle_unobserved": unobserved,
                "per_lifecycle_observed": observed_rate,
                "demand_gate_saves_per_lifecycle": observed_rate - unobserved,
                "history_rows_per_lifecycle": (
                    history_rows / lifecycles if lifecycles else 0.0
                ),
                "row_writes_per_lifecycle": float(SCALE_CLAIM_ROW_WRITES_PER_LIFECYCLE),
                "target_rate": target_rate,
                "notify_queue_usage": {
                    "before": usage_before,
                    "peak": max(usage_before, usage_peak),
                    "after": usage_after,
                },
                "scale_md": {
                    "claimed_unobserved": SCALE_CLAIM_NOTIFICATIONS_UNOBSERVED,
                    "claimed_observed": SCALE_CLAIM_NOTIFICATIONS_OBSERVED,
                    "unobserved_agrees": (
                        unobserved == SCALE_CLAIM_NOTIFICATIONS_UNOBSERVED
                    ),
                    "observed_agrees": (
                        observed_rate == SCALE_CLAIM_NOTIFICATIONS_OBSERVED
                    ),
                    "agrees": (
                        unobserved == SCALE_CLAIM_NOTIFICATIONS_UNOBSERVED
                        and observed_rate == SCALE_CLAIM_NOTIFICATIONS_OBSERVED
                    ),
                    "claimed_history_rows_per_lifecycle": (
                        SCALE_CLAIM_HISTORY_ROWS_PER_LIFECYCLE
                    ),
                    "history_agrees": (
                        history_rows
                        == lifecycles * SCALE_CLAIM_HISTORY_ROWS_PER_LIFECYCLE
                    ),
                },
            }
        )
        return result
    finally:
        for subscription in subscriptions:
            subscription.close()
        try:
            result["cleanup"] = await cleanup_queue(database, queue)
        finally:
            await database.disconnect()


def _notify_phase(
    counts: dict[str, int],
    foreign: dict[str, int],
    *,
    total: int,
    lifecycles: int,
    target_rate: float,
) -> dict[str, Any]:
    """One phase's counts, in the shape both phases report."""
    per_lifecycle = total / lifecycles if lifecycles else 0.0
    load_bearing = sum(counts[c] for c in LOAD_BEARING_CHANNELS)
    return {
        "per_channel": counts,
        "per_channel_per_lifecycle": {
            channel: (count / lifecycles if lifecycles else 0.0)
            for channel, count in counts.items()
        },
        "foreign_notifications": foreign,
        "total": total,
        "per_lifecycle": per_lifecycle,
        "load_bearing_per_lifecycle": (
            load_bearing / lifecycles if lifecycles else 0.0
        ),
        "projected_notifications_per_second": per_lifecycle * target_rate,
    }


async def _park_idle_worker(database: Database, queue: str) -> None:
    """Register one worker parked on ``queue``, the jorb_enqueued gate.

    The gate is ``EXISTS (SELECT 1 FROM jorb_worker WHERE queue = ... AND
    idle AND shutdown_at IS NULL)``, so this row IS the demand signal a real
    idle worker publishes before its last claim attempt. It carries this
    run's queue name, which is what lets ``cleanup_queue`` reach it.
    """
    await database.execute(
        "INSERT INTO jorb_worker (host, pid, queue, idle) "
        "VALUES ('hyper jobs bench', $1, $2, TRUE)",
        os.getpid(),
        queue,
    )


async def _drive_lifecycles(
    database: Database,
    queue: str,
    lifecycles: int,
    job_ids: set[int],
    *,
    observed: bool,
) -> None:
    """Drive the four row writes of a real lifecycle, one txn per write.

    ``observed`` sets ``jorb.awaited`` immediately after the insert, which is
    what ``wait_for_result()`` does and what the jorb_done trigger's WHEN
    clause reads. It is its own statement rather than a column on the INSERT
    because that is the real ordering: the client learns the id, then
    registers. It touches no state column, so it fires nothing itself.
    """
    for _ in range(lifecycles):
        job_id = int(
            await database.query_val(
                "INSERT INTO jorb (job_name, kwargs, queue) "
                "VALUES ($1, '{}'::jsonb, $2) RETURNING id",
                BENCH_JOB_NAME,
                queue,
            )
        )
        job_ids.add(job_id)
        if observed:
            await database.execute(
                "UPDATE jorb SET awaited = TRUE WHERE id = $1", job_id
            )
        await database.execute(
            "UPDATE jorb SET state = 'claimed', claimed_at = now(), "
            "attempts = attempts + 1, run_epoch = run_epoch + 1, "
            "updated_at = now() WHERE id = $1",
            job_id,
        )
        await database.execute(
            "UPDATE jorb SET state = 'running', started_at = now(), "
            "updated_at = now() WHERE id = $1",
            job_id,
        )
        await database.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now(), "
            "result = '{}'::jsonb, updated_at = now() WHERE id = $1",
            job_id,
        )


def _payload_is_ours(
    channel: str, payload: str, install: str, queue: str, job_ids: set[int]
) -> bool:
    """Attribute a notification to this run, or to other work.

    A payload names its install (another install in the same database is
    other work), and inside the install every channel carries enough to
    tell: the wakeup channel carries the queue name, and the rest carry a
    job id this run knows it created.
    """
    notice = db.notice_for(install, payload)
    if notice is None or channel == "jorb_schedule_executed":
        return False
    if channel == "jorb_enqueued":
        return notice["queue"] == queue
    if channel in ("jorb_done", "jorb_cancel"):
        return notice["id"] in job_ids
    if channel in ("jorb_event", "jorb_stream"):
        return notice["job_id"] in job_ids
    return False


#: How long the listener has to report every channel LISTENed before a
#: ``hyper jobs bench notify`` run is refused rather than counted against a LISTEN
#: that may not be on the wire yet.
LISTEN_SETTLE_TIMEOUT_SECONDS = 10.0


async def _until_listening(url: str) -> None:
    """Return once the process's listener on ``url`` has every channel
    LISTENed and read by the server; fail the run if it never does.

    ``subscribe`` registers the channels and returns; the listener thread
    sends the LISTENs on its own connection after that. A NOTIFY committed
    before the server has read them reaches nobody, so counting from the
    moment ``subscribe`` returns would undercount -- and in the unobserved
    phase an undercount reads as the correct answer, zero.
    """
    deadline = time.monotonic() + LISTEN_SETTLE_TIMEOUT_SECONDS
    while True:
        stats = listener_stats(url)
        if stats is not None and stats.listening and stats.settled:
            return
        if time.monotonic() >= deadline:
            fail(
                f"The LISTEN connection did not settle within "
                f"{LISTEN_SETTLE_TIMEOUT_SECONDS:g}s ({stats!r}); notifications "
                f"sent now would not all be counted.",
                problem=DatabaseProblem,
            )
        await asyncio.sleep(0.01)


async def _drain_notifications(
    counts: dict[str, int],
    timeout: float = 5.0,
    quiet: float = 0.3,
    minimum: float = 1.0,
) -> int:
    """Wait until the notification count stops moving.

    NOTIFY is delivered after commit and asynchronously, so counting
    immediately after the last UPDATE undercounts. Settling on "no new
    message for ``quiet`` seconds" is what makes the per-lifecycle figure a
    fact rather than a race. The platform's listener thread reads the
    notifications as they arrive and hands each to this loop, so waiting is
    all it takes: there is no connection here to pump.

    ZERO IS AN ANSWER, and that is why "settled" cannot mean "stopped
    growing after it grew". A demand-gated schema emits nothing at all for
    an unobserved lifecycle, so a loop that refuses to settle until it has
    seen at least one message would burn the whole timeout on every correct
    run and then report the same zero. Instead the loop settles on "nothing
    new for ``quiet``, having watched for at least ``minimum``" — a claim
    about silence that is as checkable as a claim about traffic.
    """
    started = time.monotonic()
    deadline = started + timeout
    last_total = sum(counts.values())
    stable_since = started
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        total = sum(counts.values())
        now = time.monotonic()
        if total != last_total:
            last_total = total
            stable_since = now
        elif now - stable_since > quiet and now - started > minimum:
            break
    return sum(counts.values())


# =========================================================================
# 5. plans — EXPLAIN every hot query; the CI regression gate
# =========================================================================

#: $4 is the claiming worker's app_version, and NULL is the case that has to
#: stay free: with no job in the seed pinned, the predicate is TRUE for every
#: row and the probe must still stop on the first index entry (max_rows_removed
#: 0 below). A pinned fleet pays one equality test per row examined, which is
#: what capability already costs beside it.
CLAIM_PROBE_SQL = """
    SELECT j.id FROM jorb j
     WHERE j.queue = $1
       AND (j.capability = ANY($2::text[]) OR j.capability IS NULL)
       AND (j.app_version IS NULL OR j.app_version = $4::text)
       AND j.priority <= $3
       AND j.run_at <= now()
       AND j.state = 'queued'
     ORDER BY j.priority, j.run_at
       FOR UPDATE OF j SKIP LOCKED
     LIMIT 1
"""

#: jorb_claim's max_active_jobs check, copied from hyperdjango/jobs/sql/functions/jorb_claim.plpgsql. This one
#: runs INSIDE the per-queue advisory lock, which makes it the most expensive
#: place in the system for a query to be slow: every millisecond it takes is a
#: millisecond no other claimer on that queue can be admitted, so the capped
#: queue's whole ceiling is 1/(this + the claiming UPDATE). It is gated here
#: because count(*) is O(rows matched) however good the index is -- the plan
#: decides only whether that is "rows in flight on this queue" or "every row
#: this queue ever claimed".
CAP_COUNT_SQL = f"""
    SELECT count(*) FROM jorb
     WHERE queue = $1 AND state IN ({lifecycle.IN_FLIGHT_STATES_SQL})
"""

#: The lane-limited form of the count above, copied from hyperdjango/jobs/sql/functions/jorb_claim.plpgsql
#: -- what a queue with ``lane_limits`` runs inside the advisory lock
#: instead of CAP_COUNT_SQL. It answers a different question ("which lanes are
#: at their cap?") and its cost has to stay the same shape: one queue's
#: in-flight rows, grouped, and nothing else. Gated because a GROUP BY is the
#: easiest place in the claim path to lose an index and not notice: it still
#: returns the right lanes, from a scan.
LANE_COUNT_SQL = f"""
    SELECT lane
      FROM jorb
     WHERE queue = $1 AND state IN ({lifecycle.IN_FLIGHT_STATES_SQL})
     GROUP BY lane
    HAVING count(*) >= $2
"""

#: jorb_claim's candidate probe on a LANE-LIMITED queue: the same claim order,
#: the same index, plus the per-row test that skips lanes which are at their
#: limit. Copied from hyperdjango/jobs/sql/functions/jorb_claim.plpgsql with the blocked set passed in,
#: because the whole question this case exists to answer is what that test
#: costs -- the plan is identical to the lane-unlimited probe's until a lane is
#: saturated, and then it walks.
LANE_CLAIM_SQL = """
    SELECT j.id FROM jorb j
     WHERE j.queue = $1
       AND (j.capability = ANY($2::text[]) OR j.capability IS NULL)
       AND (j.app_version IS NULL OR j.app_version = $6::text)
       AND j.priority <= $3
       AND j.run_at <= now()
       AND j.state = 'queued'
       AND CASE WHEN j.lane IS NULL
                THEN NOT $5::boolean
                ELSE NOT (j.lane = ANY($4::text[]))
           END
     ORDER BY j.priority, j.run_at
       FOR UPDATE OF j SKIP LOCKED
     LIMIT 1
"""

#: The lane the plan seed saturates, and the free lane parked behind it.
PLAN_BLOCKED_LANE = "lane-saturated"
PLAN_OPEN_LANE = "lane-open"

METRICS_COMPLETIONS_SQL = f"""
    SELECT count(*) AS terminal_count,
           count(*) FILTER (WHERE state = 'finished') AS finished_count
    FROM jorb
    WHERE state IN ({TERMINAL_STATES_SQL})
      AND COALESCE(finished_at, updated_at) >= $1
"""

METRICS_ARRIVALS_SQL = """
    SELECT state, count(*) AS count
    FROM jorb
    WHERE created_at >= $1
    GROUP BY state
"""


@dataclass(frozen=True)
class HotQuery:
    """One query that runs on a timer against the accumulated table."""

    key: str
    what: str
    sql: str
    #: Built from (queue, seed_result): most cases need only the queue, but the
    #: recv gate reads the seed's ``anchor`` (the job its mail is addressed to).
    args: Callable[[str, dict[str, Any]], list[Any]]
    #: Relations a sequential scan of is a FAILURE. Per-query rather than a
    #: global "jorb", because the sweeps added since this gate was written
    #: read jorb_dag, jorb_worker, jorb_mailbox and jorb_schedule_log -- a
    #: gate hardcoded to one table certifies those as healthy while they scan.
    tables: tuple[str, ...] = ("jorb",)
    #: Rows this plan may read and throw away. NOT optional, and rarely large:
    #: an index scan that discards everything it reads is not a sequential
    #: scan, costs the same, and passes a seq-scan check. Where a sweep
    #: legitimately walks past rows it cannot take, the budget says how many
    #: and the comment says why -- always a multiple of the BATCH, never of
    #: the table.
    max_rows_removed: int = 0
    #: Statements that write are explained inside a transaction that is
    #: rolled back, so EXPLAIN ANALYZE measures the real plan without
    #: changing any rows.
    mutating: bool = False
    #: The ``monitor.SWEEP_*_SQL`` constant this case covers, if any. What
    #: makes the gate's coverage checkable rather than a matter of trust.
    sweep: str | None = None


#: The batch every gated sweep is explained with: the monitor's own default,
#: so a discard budget can be stated as "a batch's worth" and stay true.
PLAN_BATCH = 1000

#: "Nothing has expired" — the steady state, run every cycle forever, and the
#: most expensive way for a sweep to say nothing.
CAUGHT_UP = datetime.timedelta(days=3650)

#: "Everything has expired" — first run against an install that has never
#: swept, and the state the mailbox sweep's sequential scan hid in: its
#: caught-up plan was a clean two-buffer probe, and the scan only appeared
#: once the sweep had rows to delete. Gating one state and not the other is
#: how that survived review.
BACKLOG = datetime.timedelta(0)


@dataclass(frozen=True)
class SweepGate:
    """How the plan gate exercises one of ``monitor.py``'s sweeps.

    Keyed by CONSTANT NAME in `SWEEP_GATES`, and checked against the
    constants ``monitor.py`` actually defines — see `sweep_queries`.
    """

    what: str
    #: Sequentially scanning any of these fails the gate. The sweep's own
    #: target table, plus whatever it joins or probes.
    tables: tuple[str, ...]
    #: Discard budgets for the caught-up and backlog states.
    caught_up_discards: int = 0
    backlog_discards: int = 0
    #: False for the timeout sweep, whose only parameter is the batch size.
    takes_window: bool = True
    #: Only the two requeue sweeps write; the rest probe and let the monitor
    #: delete by key in a second statement.
    mutating: bool = False
    #: The parameters of a sweep that takes neither the window and batch nor
    #: the batch alone (the stored-results sweeps take the stores): one case,
    #: in the caught-up budget.
    args: Callable[[str, dict[str, Any]], list[Any]] | None = None


#: The store the plan seed's stored results are kept under: no process
#: declares it, and cleanup removes its rows by this name.
BENCH_STORE = "bench_plans"


def _stored_orphaned_args(_queue: str, _seed: dict[str, Any]) -> list[Any]:
    return [[BENCH_STORE], PLAN_BATCH]


def _stored_unsettled_args(_queue: str, _seed: dict[str, Any]) -> list[Any]:
    return [[BENCH_STORE], PLAN_BATCH, BACKLOG]


#: Every sweep, and how to run it. Hand-written — the parameters and the
#: discard budgets cannot be derived — but NOT a hand-maintained list of what
#: to gate: `sweep_queries` compares these keys against the ``SWEEP_*_SQL``
#: constants ``monitor.py`` defines and refuses to run if either side has an
#: entry the other lacks. Adding a sweep without gating it is therefore a
#: hard error at gate time rather than a silent gap, which is the failure
#: this arrangement exists to prevent: three sweeps were added and none was
#: gated, and the gate went on reporting success.
SWEEP_GATES: frozendict[str, SweepGate] = frozendict(
    {
        "SWEEP_TIMED_OUT_SQL": SweepGate(
            "monitor timeout sweep (running jobs past their deadline)",
            ("jorb",),
            takes_window=False,
        ),
        "SWEEP_DEAD_WORKER_JOBS_SQL": SweepGate(
            "monitor dead-worker requeue (in-flight jobs of stale workers)",
            ("jorb", "jorb_worker"),
            mutating=True,
            # It walks the in-flight set and probes each job's worker, discarding
            # the ones still beating -- bounded by work in flight, never by the
            # table. That is true in BOTH states: caught up, every probe is a
            # discard, which is the honest cost of asking.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
            backlog_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_LOST_NON_IDEMPOTENT_SQL": SweepGate(
            "monitor dead-letter of non-idempotent jobs lost with their worker",
            ("jorb", "jorb_worker"),
            mutating=True,
            # The dead-worker requeue's walk, over the running subset: the
            # in-flight index, each job's worker probed, the live ones
            # discarded.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
            backlog_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_STUCK_CLAIMS_SQL": SweepGate(
            "monitor stuck-claim requeue (claimed too long, any worker state)",
            ("jorb",),
            mutating=True,
            # Same index, and here the discards are claimed rows that DO have a
            # registry reference -- the overwhelmingly normal case.
            backlog_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_SATISFIED_JOB_WAITERS_SQL": SweepGate(
            "monitor stranded-waiter wake, single-job flavor (missed wake edges)",
            ("jorb",),
            takes_window=False,
            # Walks the waiting set via jorb_waitfor_job_idx and probes each
            # upstream by key, discarding waiters whose upstream is still live —
            # bounded by parked work, never by the table.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_SATISFIED_GROUP_WAITERS_SQL": SweepGate(
            "monitor stranded-waiter wake, group flavor (missed wake edges)",
            ("jorb",),
            takes_window=False,
            # Walks the waiting set via jorb_waitfor_group_idx and probes the
            # group, discarding waiters with an unfinished member — bounded by
            # parked work (the dependency graph), never by the table.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_UNSATISFIABLE_WAITERS_SQL": SweepGate(
            "monitor unsatisfiable-waiter cancel (waitfor target does not exist)",
            ("jorb",),
            takes_window=False,
            # An OR across both waitfor columns, so the planner combines the two
            # partial waitfor indexes (BitmapOr) rather than scanning the table.
            # Discards are every waiter whose target DOES exist — the
            # overwhelmingly normal case, bounded by parked work, not the table.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_QUEUED_DAG_RUNS_SQL": SweepGate(
            "monitor DAG admission level sweep (queued runs a DAG has room for)",
            ("jorb_dag",),
            takes_window=False,
            # jorb_dag_queued_idx holds only queued runs: bounded by the runs
            # waiting on max_active_runs, never by the run history.
        ),
        "SWEEP_READY_DAG_JOBS_SQL": SweepGate(
            "monitor DAG release level sweep (waiting jobs whose upstreams finished)",
            ("jorb", "jorb_dependency", "jorb_dag"),
            takes_window=False,
            # Walks the waiting DAG jobs (jorb_dag_waiting_idx), probing each
            # one's edges and their upstreams by key, discarding the ones still
            # held -- bounded by parked work, never by the table.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_PARKED_DUE_SQL": SweepGate(
            "monitor parked-wait timeout sweep (DXE waits past their timeout)",
            ("jorb",),
            takes_window=False,
            # jorb_parked_due_idx holds only parked rows, in timeout order: the
            # walk stops at the first wait not yet due.
        ),
        "SWEEP_PARKED_ANSWERED_SQL": SweepGate(
            "monitor parked-wait level sweep (waits answered with no writer's wake)",
            ("jorb", "jorb_mailbox", "jorb_event", "jorb_dag"),
            takes_window=False,
            # Walks every parked row (jorb_parked_due_idx) and probes what each
            # waits on by key, discarding the unanswered ones -- bounded by
            # parked work, never by the table.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_TIMED_OUT_RUNS_SQL": SweepGate(
            "monitor timed-out DAG run sweep (live jobs a run timeout skipped)",
            ("jorb", "jorb_dag"),
            takes_window=False,
            # jorb_dag_timed_out_idx holds only runs that timed out, each probed
            # through its jobs (jorb_dag_idx); the runs whose jobs are all done
            # are the discards -- bounded by the timed-out runs kept.
            caught_up_discards=PLAN_IN_FLIGHT_BUDGET,
        ),
        "SWEEP_EXPIRED_JOBS_SQL": SweepGate(
            "monitor job retention sweep (every cycle, forever)",
            ("jorb",),
        ),
        "SWEEP_CHECKPOINT_JOBS_SQL": SweepGate(
            "monitor checkpoint retention sweep",
            ("jorb", "jorb_step"),
            # Most terminal jobs have no checkpoints, so filling a batch means
            # walking past the ones that do not: a multiple of the batch, set by
            # the seeded checkpointed fraction, and independent of table size.
            # One job in PLAN_STEP_EVERY checkpoints and three in four are
            # terminal, so a batch costs about 4x itself.
            backlog_discards=(PLAN_STEP_EVERY + 1) * PLAN_BATCH,
        ),
        "SWEEP_STREAM_JOBS_SQL": SweepGate(
            "monitor stream retention sweep (same window as the checkpoints)",
            ("jorb", "jorb_stream"),
            # Same shape as the checkpoint sweep: most terminal jobs streamed
            # nothing, so filling a batch means walking past the ones that did
            # not — a multiple of the batch set by the seeded streaming fraction,
            # independent of table size.
            backlog_discards=(PLAN_STREAM_EVERY + 1) * PLAN_BATCH,
        ),
        "SWEEP_MAILBOX_SQL": SweepGate(
            "monitor consumed-mailbox sweep",
            ("jorb_mailbox",),
        ),
        "SWEEP_HISTORY_SQL": SweepGate(
            "monitor history retention sweep (live jobs' audit trail — the "
            "cascade never fires for a job that never ends)",
            ("jorb_history",),
        ),
        "SWEEP_ASSET_EVENTS_SQL": SweepGate(
            "monitor asset-history sweep (events no partition points at as its newest)",
            ("jorb_asset_event", "jorb_asset_latest"),
            # A partition's newest event is never aged out: the backlog walk,
            # oldest first, discards each one it meets -- at most one per
            # seeded partition.
            backlog_discards=PLAN_ASSET_PARTITIONS,
        ),
        "SWEEP_AUTOMATION_DECISIONS_SQL": SweepGate(
            "monitor automation-decision retention sweep",
            ("jorb_automation_decision",),
        ),
        "SWEEP_FRESHNESS_MISSES_SQL": SweepGate(
            "monitor freshness-miss retention sweep",
            ("jorb_asset_freshness_miss",),
        ),
        "SWEEP_JOB_LOGS_SQL": SweepGate(
            "monitor attempt-log retention sweep (live jobs' lines -- the "
            "cascade never fires for a job that never ends)",
            ("jorb_log",),
        ),
        "SWEEP_ORPHANED_DAGS_SQL": SweepGate(
            "monitor orphaned-DAG sweep (a wrong answer, not just storage)",
            ("jorb_dag", "jorb"),
            # DAGs that still hold a job are refused, and the sweep walks past
            # them to fill a batch.
            backlog_discards=PLAN_DAG_EVERY * PLAN_BATCH,
        ),
        "SWEEP_SCHEDULE_LOG_SQL": SweepGate(
            "monitor schedule-log sweep (the one table with no other bound)",
            ("jorb_schedule_log",),
            # Each schedule's newest execution is kept at any age, so the
            # discards are bounded by the number of SCHEDULES, not the log.
            backlog_discards=PLAN_SCHEDULES,
        ),
        "SWEEP_RETIRED_WORKERS_SQL": SweepGate(
            "monitor retired-worker sweep (grows with deploys, forever)",
            ("jorb_worker",),
        ),
        "SWEEP_ORPHANED_STORED_SQL": SweepGate(
            "monitor stored-results sweep: rows whose job is gone",
            ("jorb_stored_result",),
            args=_stored_orphaned_args,
        ),
        "SWEEP_UNSETTLED_STORED_SQL": SweepGate(
            "monitor stored-results sweep: unsettled rows past the grace",
            ("jorb_stored_result", "jorb"),
            args=_stored_unsettled_args,
        ),
    }
)


def monitor_sweeps() -> dict[str, str]:
    """Every ``SWEEP_*_SQL`` statement ``monitor.py`` defines, by name.

    DISCOVERED from the module, never listed here. The gate's whole value is
    that it certifies the statements the monitor actually runs, and a
    hand-copied roster of them is the one part that can go stale without
    anybody noticing — which is exactly what happened: retention grew three
    sweeps, the roster kept four, and the gate reported success.
    """
    return {
        name: sql
        for module in (monitor, stored_results)
        for name, sql in vars(module).items()
        if name.startswith("SWEEP_") and name.endswith("_SQL") and isinstance(sql, str)
    }


def _batch_only_args(_queue: str, _seed: dict[str, Any]) -> list[Any]:
    """Parameters for the one sweep that takes no time window."""
    return [PLAN_BATCH]


def _window_args(
    window: datetime.timedelta,
) -> Callable[[str, dict[str, Any]], list[Any]]:
    """Bind `window` NOW. A closure over the loop variable would hand every
    case the last window built, so the whole gate would measure one state."""

    def args(_queue: str, _seed: dict[str, Any]) -> list[Any]:
        return [window, PLAN_BATCH]

    return args


def sweep_queries() -> tuple[HotQuery, ...]:
    """A gate case per sweep per state, derived from the sweeps themselves.

    Raises rather than skipping when `SWEEP_GATES` and ``monitor.py`` disagree
    in either direction. A sweep with no gate entry is the gap this replaced;
    a gate entry for a sweep that no longer exists is a case certifying
    nothing, which reads exactly like coverage.
    """
    sweeps = monitor_sweeps()
    ungated = sorted(set(sweeps) - set(SWEEP_GATES))
    if ungated:
        raise RuntimeError(
            f"monitor.py defines sweeps the plan gate does not run: "
            f"{', '.join(ungated)}. Add an entry to SWEEP_GATES — a gate that "
            f"silently covers a subset is worse than no gate, because it is "
            f"trusted."
        )
    stale = sorted(set(SWEEP_GATES) - set(sweeps))
    if stale:
        raise RuntimeError(
            f"SWEEP_GATES names sweeps monitor.py no longer defines: "
            f"{', '.join(stale)}. Remove them; a case that gates nothing "
            f"still counts as coverage to whoever reads the output."
        )

    queries: list[HotQuery] = []
    for name, sql in sorted(sweeps.items()):
        gate = SWEEP_GATES[name]
        key = name.removeprefix("SWEEP_").removesuffix("_SQL").lower()
        if gate.args is not None:
            queries.append(
                HotQuery(
                    key,
                    gate.what,
                    sql,
                    gate.args,
                    tables=gate.tables,
                    max_rows_removed=gate.caught_up_discards,
                    mutating=gate.mutating,
                    sweep=name,
                )
            )
            continue
        if not gate.takes_window:
            queries.append(
                HotQuery(
                    key,
                    gate.what,
                    sql,
                    _batch_only_args,
                    tables=gate.tables,
                    max_rows_removed=gate.caught_up_discards,
                    mutating=gate.mutating,
                    sweep=name,
                )
            )
            continue
        for suffix, window, budget in (
            ("", CAUGHT_UP, gate.caught_up_discards),
            ("_backlog", BACKLOG, gate.backlog_discards),
        ):
            queries.append(
                HotQuery(
                    key + suffix,
                    gate.what + (" — full backlog" if suffix else " — caught up"),
                    sql,
                    _window_args(window),
                    tables=gate.tables,
                    max_rows_removed=budget,
                    mutating=gate.mutating,
                    sweep=name,
                )
            )
    return tuple(queries)


def hot_queries() -> tuple[HotQuery, ...]:
    """The queries whose plan is load-bearing, and why each one is here.

    The monitor's sweeps come from `sweep_queries`, which reads them off
    ``monitor.py`` itself: a benchmark that gates CI on a query's plan has to
    run the query the monitor runs, and a copy passes review, drifts on the
    next edit, and then certifies a statement nobody executes.
    """

    def claim_args(queue: str, _seed: dict[str, Any]) -> list[Any]:
        return [queue, ["bench"], 1000, None]

    def window_args(_queue: str, _seed: dict[str, Any]) -> list[Any]:
        return [utc_now() - datetime.timedelta(hours=1)]

    def recv_args(_queue: str, seed: dict[str, Any]) -> list[Any]:
        # $1 dest_job_id (the anchor, the only job with pending mail), $2 a
        # step_seq the anchor has never checkpointed (so NOT EXISTS(prior) holds
        # and the consume actually runs), $3 topic, $4 step name, $5 run_epoch
        # (seeded jobs sit at 0, so the fence passes), $6 the seconds the step ran
        # (dxe STEP_STAMPS: the statement stamps both ends on its own clock).
        return [seed["anchor"], 1, "bench", "recv", 0, 0.0]

    def stream_append_args(_queue: str, seed: dict[str, Any]) -> list[Any]:
        # $1 job_id (the anchor, the one job with a DEEP stream), $2 key,
        # $3 value, $4 closed, $5 run_epoch (seeded jobs sit at 0).
        return [seed["anchor"], PLAN_STREAM_DEEP_KEY, {}, False, 0]

    return (
        HotQuery(
            "claim",
            "jorb_claim's claimable-row probe (every worker poll)",
            CLAIM_PROBE_SQL,
            claim_args,
        ),
        HotQuery(
            "recv",
            "Job.recv() mailbox consume — the highest-frequency DXE statement",
            dxe.RECV_SQL,
            recv_args,
            tables=("jorb_mailbox", "jorb_step", "jorb"),
            mutating=True,
        ),
        HotQuery(
            "stream_append",
            "Job.stream_write() append onto a long stream — the one DXE "
            "statement whose cost could grow with the job's OWN output",
            dxe.STREAM_APPEND_SQL,
            stream_append_args,
            tables=("jorb_stream", "jorb"),
            mutating=True,
            # Zero, and the deep seed is what makes that mean something. The
            # closed-check has no LIMIT and no ORDER BY, so on the primary key
            # alone it reads every row this key holds and discards each one for
            # not being the marker -- O(stream length) per append, O(N^2) over
            # a job's life, paid on the write path where nothing amortises it.
            # jorb_stream_closed_idx is partial on `closed`, so it holds at most
            # one entry per stream and the probe finds it or nothing. A
            # regression shows up here as PLAN_STREAM_DEEP_ROWS discards, not as
            # a seq scan.
            max_rows_removed=0,
        ),
        HotQuery(
            "concurrency_cap",
            "jorb_claim's max_active_jobs count, inside the serialised section",
            CAP_COUNT_SQL,
            lambda queue, _seed: [queue],
            # It reads the in-flight index and discards other queues' rows.
            # That is the cost of the count being per-queue, and it is bounded
            # by work in flight everywhere, never by the size of jorb.
            max_rows_removed=PLAN_IN_FLIGHT_BUDGET,
        ),
        HotQuery(
            "lane_inflight_count",
            "jorb_claim's per-lane concurrency count, inside the serialised "
            "section (lane_limits)",
            LANE_COUNT_SQL,
            lambda queue, _seed: [queue, 1],
            # Zero, and that is what the dedicated partial index buys: the
            # group-by runs over ONE queue's in-flight rows through
            # jorb_lane_inflight_idx (queue, lane) instead of
            # reading every in-flight row in the fleet and heap-fetching each
            # one to find out whose queue it is. A regression here shows up as
            # discards, because the fleet's other queues are what would be
            # read and thrown away.
            max_rows_removed=0,
        ),
        HotQuery(
            "lane_claim",
            "jorb_claim's claimable-row probe on a lane-limited queue, caught "
            "up (no lane at its limit)",
            LANE_CLAIM_SQL,
            lambda queue, _seed: [queue, ["bench"], 1000, [], False, None],
            # The case that has to stay free. With nothing saturated the
            # blocked set is empty, the per-row test is false for every row,
            # and the probe stops on the first index entry exactly as the
            # lane-unlimited `claim` case above does -- so it gets the same
            # budget: zero.
            max_rows_removed=0,
        ),
        HotQuery(
            "lane_claim_blocked",
            "the same probe with a saturated lane's whole backlog sorting "
            "ahead of the claimable row",
            LANE_CLAIM_SQL,
            lambda queue, _seed: [
                queue,
                ["bench"],
                1000,
                [PLAN_BLOCKED_LANE],
                False,
                None,
            ],
            # The cost of fairness, stated as a number: the probe walks past
            # the held-back tenant's queued rows to reach the free lane's.
            # Bounded by THAT TENANT's backlog (PLAN_LANE_BLOCKED, what
            # the seed parks in front) and never by the table -- the seed puts
            # tens of thousands of other queued rows behind these, and a plan
            # that started reading them would blow this budget by orders of
            # magnitude rather than by a little.
            max_rows_removed=PLAN_LANE_BLOCKED,
        ),
        HotQuery(
            "schedule_concurrency",
            "the scheduler's max_active_runs count, once per firing",
            CONCURRENCY_COUNT_SQL,
            # Zero discards is the whole point of this one. Its index is
            # partial on the LIVE states as well as on schedule_id -- without
            # that second clause it still reports no seq scan while counting
            # and discarding every job the schedule has ever created.
            lambda queue, _seed: [1],
            max_rows_removed=0,
        ),
        HotQuery(
            "metrics_completions",
            "/metrics completion window (terminal jobs in the window)",
            METRICS_COMPLETIONS_SQL,
            window_args,
        ),
        HotQuery(
            "metrics_arrivals",
            "/metrics arrival window (jobs created in the window)",
            METRICS_ARRIVALS_SQL,
            window_args,
        ),
        *sweep_queries(),
    )


def walk_plan(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", []):
        yield from walk_plan(child)


def summarize_plan(document: dict[str, Any], query: HotQuery) -> dict[str, Any]:
    """Access method, index, and buffers — the three facts that matter.

    Buffers rather than milliseconds: a duration says how fast the machine
    is, a buffer count says how much of the table the query had to read,
    and only the second one stays true on someone else's hardware.

    The buffer count comes from the ROOT node, not from summing the tree:
    EXPLAIN's per-node buffer counts are cumulative, so a sum counts every
    child once per ancestor and reports a query as several times more
    expensive than it is.

    Sequential scans are looked for on the relations THIS query is gated on,
    not on a hardcoded ``jorb``. The sweeps read jorb_dag, jorb_worker,
    jorb_mailbox and jorb_schedule_log, and a scan of any of them grows with
    DAGs, deploys, mail and cron rate exactly as a scan of jorb grows with
    jobs.
    """
    plan = document["Plan"]
    nodes = list(walk_plan(plan))
    scans: list[dict[str, Any]] = []
    seq_scans: list[str] = []
    buffers = int(plan.get("Shared Hit Blocks", 0)) + int(
        plan.get("Shared Read Blocks", 0)
    )
    for node in nodes:
        node_type = str(node.get("Node Type", ""))
        relation = node.get("Relation Name")
        if "Scan" not in node_type:
            continue
        # Multiplied by the loop count, because EXPLAIN reports both of these
        # PER LOOP. The inner side of a nested loop that discards one row on
        # each of two hundred passes reports "1", and a budget compared
        # against that number is comparing against a two-hundredth of the
        # work actually done.
        loops = max(int(node.get("Actual Loops", 1)), 1)
        # ALL THREE DISCARD COUNTERS, not just the filter. EXPLAIN reports
        # "read it and threw it away" under a different key depending on the
        # node: a bitmap heap scan that had to re-check the index condition
        # against the heap reports "Rows Removed by Index Recheck", and a join
        # node reports "Rows Removed by Join Filter". A budget that counted
        # only the first key is satisfied by a plan that discards the whole
        # table under either of the other two -- which is the failure this
        # number exists to catch, arriving under a name it was not looking at.
        discarded = sum(
            int(node.get(key, 0))
            for key in (
                "Rows Removed by Filter",
                "Rows Removed by Index Recheck",
                "Rows Removed by Join Filter",
            )
        )
        scans.append(
            {
                "node": node_type,
                "relation": relation,
                "index": node.get("Index Name"),
                "loops": loops,
                "rows_removed_by_filter": discarded * loops,
                "actual_rows": int(node.get("Actual Rows", 0)) * loops,
            }
        )
        if node_type == "Seq Scan" and relation in query.tables:
            seq_scans.append(f"{node_type} on {relation}")
    indexes = sorted({str(s["index"]) for s in scans if s["index"]})
    # Per-node and therefore genuinely additive, unlike buffers. This is the
    # "read the whole table to return nothing" tell: a plan can use an index,
    # stay off the seq-scan gate, and still discard every row in the table
    # because the index it chose was the wrong one.
    discarded = sum(int(s["rows_removed_by_filter"]) for s in scans)
    return {
        "access_methods": sorted({str(s["node"]) for s in scans}),
        "indexes": indexes,
        "buffers": buffers,
        "scans": scans,
        "gated_tables": list(query.tables),
        "seq_scans": seq_scans,
        "rows_removed_by_filter": discarded,
        "max_rows_removed": query.max_rows_removed,
        "over_discard_budget": discarded > query.max_rows_removed,
        "sweep": query.sweep,
        "planning_ms": float(document.get("Planning Time", 0.0)),
        "execution_ms": float(document.get("Execution Time", 0.0)),
    }


_SETTING_RE = immortal(re.compile(r"[a-z_]+"))
_SETTING_VALUE_RE = immortal(re.compile(r"[A-Za-z0-9._]+"))


def _parse_planner_settings(settings: Sequence[str]) -> dict[str, str]:
    """``name=value`` planner settings, validated before anything is seeded.

    An operator's "what would this cost without the index?" question, and
    the only honest way to prove the seq-scan gate actually fires. Checked
    up front so a typo costs nothing rather than a 20k-row seed. Both halves
    are interpolated into a ``SET LOCAL``, which takes no parameters, so each
    must match its pattern whole.
    """
    applied: dict[str, str] = {}
    for setting in settings:
        name, _, value = setting.partition("=")
        name, value = name.strip(), value.strip()
        if not _SETTING_RE.fullmatch(name) or not _SETTING_VALUE_RE.fullmatch(value):
            fail(
                f"Invalid --planner-setting {setting!r}",
                "Expected name=value, e.g. enable_indexscan=off",
            )
        applied[name] = value
    return applied


async def _apply_planner_settings(database: Database, settings: dict[str, str]) -> None:
    """Apply validated planner settings to the open transaction only.

    ``SET LOCAL``, inside the transaction the EXPLAINs run in (see
    ``run_plans``): it ends with that transaction, so the pooled connection
    the next statement takes never sees it. A session ``SET`` would stay on
    the connection after the run, and the pool hands its connections on.
    """
    for name, value in settings.items():
        await database.execute(f"SET LOCAL {name} = {value}")


class _RolledBack(Exception):
    """Raised inside a transaction block to roll it back on purpose."""


async def _explain_in_transaction(
    database: Database,
    explain: str,
    args: Sequence[Any],
    *,
    settings: dict[str, str],
    roll_back: bool,
) -> list[dict[str, Any]]:
    """One EXPLAIN document, in a transaction of its own, under ``settings``.

    Each statement gets its own transaction because the planner settings are
    ``SET LOCAL`` (see ``_apply_planner_settings``), and because a statement
    that writes is explained by EXECUTING it: ``roll_back`` rolls that
    transaction back, so EXPLAIN ANALYZE measures the real plan without
    changing a row. A read is committed, which is what it was as an
    autocommit statement. The document is the driver's decoded ``json``
    value: a one-element list holding the plan.
    """
    document: list[dict[str, Any]] = []
    try:
        async with database.transaction():
            await _apply_planner_settings(database, settings)
            document = await database.query_val(explain, *args)
            if roll_back:
                raise _RolledBack
    except _RolledBack:
        pass
    return document


#: The seed's DAG membership: the n-th job of the queue (by id) joins the n-th
#: DAG named for it, except every PLAN_DAG_EVERY-th of each age (taken over
#: ``n // PLAN_AGE_DAYS``, see PLAN_AGE_DAYS), which is left out so the sweep
#: has populated and emptied DAGs to walk past in every age.
#:
#: THE PAIRING IS A ZIP, NOT A JOIN, and that is the whole point. It used to
#: number both sides with row_number() and JOIN them on the number, which is
#: a join between two window aggregates the planner can only cost from
#: statistics -- and at this point in the seed those describe whatever was
#: last ANALYZEd: an empty table, or another run's queue. Estimating both sides
#: at one row, it chose a nested loop that re-ran jorb_dag's WindowAgg (a sort
#: of every DAG) once per job: 13,334 x 20,000 rows, 45.7 s alone at the
#: default seed (`plans --seed 20000`), and 121 s on the CPU under a loaded
#: suite -- holding its snapshot, and with it the database's vacuum horizon,
#: for every other file sharing the run database. Two ordered arrays zipped
#: by unnest() have no join for the planner to choose, so the cost is linear
#: whatever the statistics say. The UPDATE then probes jorb by primary key per
#: pair (or hashes it): linear either way.
#:
#: Params: $1 the run's queue (also every seeded DAG's name), $2 PLAN_DAG_EVERY,
#: $3 PLAN_AGE_DAYS.
DAG_PAIRING_SQL = """
    WITH paired AS (
        SELECT pair.job_id, pair.dag_id
          FROM (SELECT array_agg(id ORDER BY id) AS ids
                  FROM jorb WHERE queue = $1) j,
               (SELECT array_agg(id ORDER BY id) AS ids
                  FROM jorb_dag WHERE name = $1) d,
               unnest(j.ids, d.ids) WITH ORDINALITY AS pair(job_id, dag_id, n)
         WHERE (pair.n / $3) % $2 <> 0
           AND pair.job_id IS NOT NULL
           AND pair.dag_id IS NOT NULL
    )
    UPDATE jorb SET dag_id = paired.dag_id
      FROM paired WHERE jorb.id = paired.job_id
    RETURNING (SELECT count(*) FROM paired)
"""


async def seed_plan_data(database: Database, queue: str, rows: int) -> dict[str, int]:
    """Populate enough rows that the planner has a real choice.

    A plan measured against an empty table proves nothing: a sequential
    scan of a tiny table is genuinely the cheapest plan, so the gate would
    pass for the wrong reason. Jobs are spread over 60 days and across
    terminal and live states so a reporting window covers a slice rather
    than the whole table.

    A small FIXED number of them are then put in flight, because one of the
    gated queries is the concurrency-cap count and it reads exactly those
    rows. The number is fixed rather than proportional on purpose: in-flight
    work is bounded by the workers and the cap, not by the table, so a queue
    holds tens or hundreds of ``claimed``/``running`` rows whether the table
    has twenty thousand or twenty million. Seeding a *fraction* instead would
    make the count match a third of the table, the planner would rightly
    choose a sequential scan, and the gate would report a design flaw that
    only its own seeding created. ``claimed_at`` is set with them: a real
    claimed row always has one, and without it the row is missing from an
    index the planner may want.

    Every table a gated sweep reads is seeded at the same scale, not just
    ``jorb``: the DAG, schedule-log and worker-registry sweeps grow with
    deploys, cron rate and DAG count rather than with job throughput, and a
    plan measured against three rows in those tables certifies a sequential
    scan as healthy — which is what a seq-scan gate is for.
    """
    await database.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, created_at, finished_at, updated_at)
        SELECT $1, '{}'::jsonb, $2,
               (ARRAY['finished','dead_lettered','cancelled','queued'])[1 + (i % 4)]::text,
               now() - (i % $4) * interval '1 day',
               now() - (i % $4) * interval '1 day',
               now() - (i % $4) * interval '1 day'
        FROM generate_series(1, $3::int) i
        """,
        BENCH_JOB_NAME,
        queue,
        rows,
        PLAN_AGE_DAYS,
    )
    in_flight = min(PLAN_IN_FLIGHT, max(rows // 10, 1))
    # Split claimed/running by ROW NUMBER, never by `id % 2`: the seed above
    # makes every 4th row queued, so the rows this picks have ids four apart
    # and all share a parity -- `id % 2` silently puts every one of them in
    # the same state, and the sweeps that read the other one then plan
    # against an empty set and certify nothing.
    #
    # `timeout_at` goes on the running half, past its deadline, because that
    # is what the timeout sweep reads: without it that sweep stops at its
    # first index entry and its plan proves nothing either.
    await database.execute(
        """
        UPDATE jorb SET state = CASE WHEN picked.n % 2 = 0 THEN 'claimed'
                                     ELSE 'running' END::text,
                        claimed_at = now(),
                        started_at = CASE WHEN picked.n % 2 = 1 THEN now() END,
                        timeout_at = CASE WHEN picked.n % 2 = 1
                                          THEN now() - interval '1 minute' END
          FROM (SELECT id, row_number() OVER (ORDER BY id) AS n
                  FROM jorb WHERE queue = $1 AND state = 'queued'
                 ORDER BY id LIMIT $2) picked
         WHERE jorb.id = picked.id
        """,
        queue,
        in_flight,
    )
    # Fair-share lanes across everything seeded so far, in-flight rows
    # included: the per-lane concurrency count groups over exactly those, and
    # a seed where every row shares one lane would report a group-by that has
    # nothing to group. One lane in PLAN_LANES is left NULL, because
    # unlabelled work is a lane too and the claim's per-row test handles it on
    # its own branch.
    await database.execute(
        """
        UPDATE jorb
           SET lane = CASE WHEN id % $2 = 0 THEN NULL
                                    ELSE 'lane-' || (id % $2)::text END
         WHERE queue = $1
        """,
        queue,
        PLAN_LANES,
    )
    # ...and the shape the lane-limited claim is gated on: one lane's backlog
    # parked at a priority that sorts it ahead of the whole seed, with a
    # single free-lane row immediately behind it. priority 1 rather than the
    # seed's 100, and run_at ordered within it, so claim order is decided
    # and the walk is exactly PLAN_LANE_BLOCKED rows long.
    await database.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, priority, state, lane,
                          run_at, created_at, updated_at)
        SELECT $1, '{}'::jsonb, $2, 1, 'queued', $4,
               now() - interval '2 days', now() - interval '2 days',
               now() - interval '2 days'
        FROM generate_series(1, $3::int) i
        """,
        BENCH_JOB_NAME,
        queue,
        PLAN_LANE_BLOCKED,
        PLAN_BLOCKED_LANE,
    )
    await database.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, priority, state, lane,
                          run_at, created_at, updated_at)
        VALUES ($1, '{}'::jsonb, $2, 1, 'queued', $3,
                now() - interval '1 day', now() - interval '1 day',
                now() - interval '1 day')
        """,
        BENCH_JOB_NAME,
        queue,
        PLAN_OPEN_LANE,
    )
    # Waiting rows for the stranded-waiter sweeps, at IN-FLIGHT scale for the
    # same reason the claimed/running slice is fixed: parked waiters are
    # bounded by the workload's dependency structure, not by the table.
    # Thirds by upstream state: FINISHED (the satisfied probe's hits),
    # RUNNING (its discards — the honest cost of asking), and an id that
    # cannot exist (the unsatisfiable probe's hits). A separate slice waits
    # on groups: one fully finished (hit), one with an unfinished member
    # (discard), one with no members at all (unsatisfiable).
    await database.execute(
        """
        WITH upstream AS (
            SELECT (SELECT min(id) FROM jorb
                     WHERE queue = $2 AND state = 'finished') AS done,
                   (SELECT min(id) FROM jorb
                     WHERE queue = $2 AND state = 'running') AS live
        )
        INSERT INTO jorb (job_name, kwargs, queue, state, waitfor_job,
                          created_at, updated_at)
        SELECT $1, '{}'::jsonb, $2, 'waiting',
               CASE WHEN i % 3 = 0 THEN upstream.done
                    WHEN i % 3 = 1 THEN upstream.live
                    ELSE -i END,
               now(), now()
        FROM generate_series(1, $3::int) i, upstream
        """,
        BENCH_JOB_NAME,
        queue,
        in_flight,
    )
    job_ids = await database.query(
        "SELECT id FROM jorb WHERE queue = $1 ORDER BY id LIMIT 200", queue
    )
    anchor = int(job_ids[0]["id"])
    # Two run_groups for the group-waiter probes: one whose members are all
    # finished (the satisfied probe's hit), one holding a running member
    # (its discard). Waiters on a group NOBODY belongs to are seeded by the
    # third arm of the insert below. Group ids are anchored to this queue's
    # own id range, matching the run_group convention (a group is named by
    # its leader's job id).
    await database.execute(
        """
        UPDATE jorb SET run_group = $2
        WHERE id IN (SELECT id FROM jorb
                      WHERE queue = $1 AND state = 'finished'
                      ORDER BY id LIMIT 20)
        """,
        queue,
        anchor,
    )
    await database.execute(
        """
        UPDATE jorb SET run_group = $2
        WHERE id IN (SELECT id FROM jorb
                      WHERE queue = $1 AND state = 'running'
                      ORDER BY id LIMIT 5)
        """,
        queue,
        anchor + 1,
    )
    await database.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, waitfor_group,
                          created_at, updated_at)
        SELECT $1, '{}'::jsonb, $2, 'waiting',
               CASE WHEN i % 3 = 0 THEN $4::bigint
                    WHEN i % 3 = 1 THEN $4::bigint + 1
                    ELSE -i END,
               now(), now()
        FROM generate_series(1, $3::int) i
        """,
        BENCH_JOB_NAME,
        queue,
        PLAN_GROUP_WAITERS,
        anchor,
    )
    # One job in PLAN_STEP_EVERY gets checkpoints, and the checkpointed
    # FRACTION is what the sweep's cost turns on: it walks past step-less
    # jobs to fill a batch, so capping the insert at a flat few thousand
    # rows (as this once did) leaves one job in twelve checkpointed and
    # reports the sweep discarding ten thousand rows — a number produced
    # entirely by the seeding, not by the query.
    steps = int(
        await database.query_val(
            """
            WITH inserted AS (
                INSERT INTO jorb_step (job_id, step_seq, name, output, run_epoch)
                SELECT j.id, i, 'bench', '{}'::jsonb, 0
                  FROM (SELECT id, row_number() OVER (ORDER BY id) AS n
                          FROM jorb WHERE queue = $1) j,
                       generate_series(1, $2) i
                 WHERE (j.n / $4) % $3 = 0
                RETURNING 1
            )
            SELECT count(*) FROM inserted
            """,
            queue,
            PLAN_STEPS_PER_JOB,
            PLAN_STEP_EVERY,
            PLAN_AGE_DAYS,
        )
    )
    # ...and the same for streams, on their own fraction of the jobs: the
    # stream sweep's cost turns on how many terminal jobs it walks past to
    # find one that streamed, which is a property of the seed and not of the
    # query only if the seed keeps it a fraction.
    stream_rows = int(
        await database.query_val(
            """
            WITH inserted AS (
                INSERT INTO jorb_stream (job_id, key, seq, value, run_epoch)
                SELECT j.id, 'bench', i - 1, '{}'::jsonb, 0
                  FROM (SELECT id, row_number() OVER (ORDER BY id) AS n
                          FROM jorb WHERE queue = $1) j,
                       generate_series(1, $2) i
                 WHERE (j.n / $4) % $3 = 0
                RETURNING 1
            )
            SELECT count(*) FROM inserted
            """,
            queue,
            PLAN_STREAM_ROWS_PER_JOB,
            PLAN_STREAM_EVERY,
            PLAN_AGE_DAYS,
        )
    )
    # ...and ONE long stream on the anchor, which is what the append gate is
    # explained against. Left OPEN (no closed row), because that is the state
    # every append but the last one runs in and the state whose probe used to
    # read the whole range to conclude nothing.
    stream_rows += int(
        await database.query_val(
            """
            WITH inserted AS (
                INSERT INTO jorb_stream (job_id, key, seq, value, run_epoch)
                SELECT $1, $3, i - 1, '{}'::jsonb, 0
                  FROM generate_series(1, $2::int) i
                RETURNING 1
            )
            SELECT count(*) FROM inserted
            """,
            anchor,
            PLAN_STREAM_DEEP_ROWS,
            PLAN_STREAM_DEEP_KEY,
        )
    )
    mailbox = min(rows, 20000)
    await database.execute(
        """
        INSERT INTO jorb_mailbox (dest_job_id, topic, message, consumed_at)
        SELECT $1, 'bench', '{}'::jsonb,
               CASE WHEN i % 10 = 0 THEN NULL
                    ELSE now() - (i % 30) * interval '1 day' END
        FROM generate_series(1, $2::int) i
        """,
        anchor,
        mailbox,
    )
    # Attempt-log lines on the anchor, spread across the age window: the log
    # retention sweep's caught-up and backlog states both have rows to walk
    # (deleted with the anchor by its cascade at cleanup).
    await database.execute(
        """
        INSERT INTO jorb_log (job_id, attempt, seq, level, message, logged_at,
                              created_at)
        SELECT $1, 1 + i % 10, i, 'INFO', 'bench', now(),
               now() - (i % $3) * interval '1 day'
        FROM generate_series(1, $2::int) i
        """,
        anchor,
        mailbox,
        PLAN_AGE_DAYS,
    )
    # Asset history keyed by this run's queue name (the asset key, the
    # consumer name): events over the age window across PLAN_ASSET_PARTITIONS
    # partitions (their jorb_asset_latest rows written by the trigger),
    # automation decisions and freshness misses -- what the asset-history
    # sweep walks. Removed by cleanup_queue by the same key.
    await database.execute(
        """
        INSERT INTO jorb_asset_event (asset_key, asset_partition, kind, created_at)
        SELECT $1, 'p' || (i % $3), 'materialization',
               now() - (i % $4) * interval '1 day'
        FROM generate_series(1, $2::int) i
        """,
        queue,
        rows,
        PLAN_ASSET_PARTITIONS,
        PLAN_AGE_DAYS,
    )
    await database.execute(
        """
        INSERT INTO jorb_automation_decision (
            consumer_kind, consumer_name, condition, fired, reason, decision_key,
            created_at)
        SELECT 'asset', $1, 'eager', TRUE, 'bench', $1 || ':' || i,
               now() - (i % $3) * interval '1 day'
        FROM generate_series(1, $2::int) i
        """,
        queue,
        rows,
        PLAN_AGE_DAYS,
    )
    await database.execute(
        """
        INSERT INTO jorb_asset_freshness_miss (asset_key, due_at, created_at)
        SELECT $1, now() - i * interval '1 minute', now() - (i % $3) * interval '1 day'
        FROM generate_series(1, $2::int) i
        """,
        queue,
        rows,
        PLAN_AGE_DAYS,
    )
    # DAGs are named for this run's queue, which is the only handle cleanup
    # has on them: jorb_dag carries no queue of its own.
    await database.execute(
        """
        INSERT INTO jorb_dag (name, created_at)
        SELECT $1, now() - (i % $3) * interval '1 day'
        FROM generate_series(1, $2::int) i
        """,
        queue,
        rows,
        PLAN_AGE_DAYS,
    )
    dags_with_jobs = await database.query_val(
        DAG_PAIRING_SQL, queue, PLAN_DAG_EVERY, PLAN_AGE_DAYS
    )
    await database.execute(
        """
        INSERT INTO jorb_schedule (name, job_name, queue, cron, next_run_at)
        SELECT $1 || '_' || i, $2, $1, '* * * * *', now()
        FROM generate_series(1, $3::int) i
        """,
        queue,
        BENCH_JOB_NAME,
        PLAN_SCHEDULES,
    )
    await database.execute(
        """
        INSERT INTO jorb_schedule_log (schedule_id, schedule_name,
                                       scheduled_at, fired_at, result)
        SELECT s.id, s.name,
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               'success'
          FROM generate_series(1, $2::int) i
          JOIN (SELECT id, name, row_number() OVER (ORDER BY id) AS n
                  FROM jorb_schedule WHERE queue = $1) s
            ON s.n = 1 + (i % $3)
        """,
        queue,
        rows,
        PLAN_SCHEDULES,
    )
    # Retired workers for the registry sweep, plus a handful of live ones so
    # the dead-worker requeue has rows to JOIN to rather than an empty table.
    await database.execute(
        """
        INSERT INTO jorb_worker (host, pid, queue, started_at, last_seen_at,
                                 shutdown_at)
        SELECT 'bench-plans', i, $1,
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               CASE WHEN i > $3 THEN now() - (i % 60) * interval '1 day' END
        FROM generate_series(1, $2::int) i
        """,
        queue,
        rows,
        PLAN_LIVE_WORKERS,
    )
    # The in-flight jobs point at the live workers, so the dead-worker sweep
    # plans a real join instead of one whose inner side is always empty.
    await database.execute(
        f"""
        UPDATE jorb SET worker_id = w.id
          FROM (SELECT id, row_number() OVER (ORDER BY id) AS n
                  FROM jorb_worker WHERE queue = $1 AND shutdown_at IS NULL) w
         WHERE jorb.queue = $1
           AND jorb.state IN ({lifecycle.IN_FLIGHT_STATES_SQL})
           AND w.n = 1 + (jorb.id % $2)
        """,
        queue,
        PLAN_LIVE_WORKERS,
    )
    # Stored results for the stored-results sweeps: half whose job is gone
    # (retention SET NULL), half attached to this queue's jobs and unsettled,
    # so both statements plan against a real table rather than an empty one.
    await database.execute(
        """
        INSERT INTO jorb_stored_result (job_id, store, path, size_bytes,
                                        sha256, settled, created_at, updated_at)
        SELECT CASE WHEN i % 2 = 0 THEN j.id END, $2,
               'bench/' || i, 1, repeat('0', 64), FALSE,
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day'
          FROM generate_series(1, $3::int) i
          JOIN (SELECT id, row_number() OVER (ORDER BY id) AS n
                  FROM jorb WHERE queue = $1) j
            ON j.n = i
        """,
        queue,
        BENCH_STORE,
        rows,
    )
    # VACUUM as well as ANALYZE, and not as a nicety: ANALYZE gives the
    # planner its statistics, but only VACUUM sets the VISIBILITY MAP, and
    # an index-only or bitmap plan is costed as though every tuple needed a
    # heap fetch until it is set. On a freshly seeded (or repeatedly
    # re-seeded, and therefore bloated) table that inflates the index plans
    # until a sequential scan wins -- and this gate then reports a sequential
    # scan for a query whose index is perfectly healthy. Autovacuum
    # does both continuously in production; a gate that skips them measures
    # a table no running system ever has.
    for table in (
        "jorb",
        "jorb_step",
        "jorb_stream",
        "jorb_mailbox",
        "jorb_history",
        "jorb_log",
        "jorb_dag",
        "jorb_schedule",
        "jorb_schedule_log",
        "jorb_worker",
        "jorb_asset_event",
        "jorb_asset_latest",
        "jorb_automation_decision",
        "jorb_asset_freshness_miss",
        "jorb_stored_result",
    ):
        await database.execute(f"VACUUM (ANALYZE) {table}")  # noqa: S608 - literal
    return {
        "jobs": rows,
        "steps": steps,
        "stream_rows": stream_rows,
        "mailbox": mailbox,
        "in_flight": in_flight,
        "dags": rows,
        "dags_with_jobs": int(dags_with_jobs or 0),
        "schedules": PLAN_SCHEDULES,
        "schedule_log": rows,
        "workers": rows,
        # The job every mailbox row is addressed to: the recv gate explains a
        # consume against it, and it is the one job carrying pending mail.
        "anchor": anchor,
    }


async def run_plans(
    target: Target,
    *,
    seed: int,
    planner_settings: Sequence[str],
    max_existing_jobs: int,
    force: bool,
) -> dict[str, Any]:
    """EXPLAIN (ANALYZE, BUFFERS) every hot query and gate on its plan.

    This is the CI-runnable half of the harness. Timings flake on a loaded
    box and pass on a fast one with the index dropped; a plan is a fact, and
    "did this query stop using its index" is the regression that stays
    correct while getting slower forever.

    TWO verdicts, because one of them is not enough. A sequential scan is the
    obvious failure; the quiet one is an INDEX scan that reads a table's worth
    of rows and discards them, which is not a Seq Scan node, costs the same,
    and passes any seq-scan check. Both fail the run.
    """
    applied = _parse_planner_settings(planner_settings)
    queue = bench_queue("plans")
    # One flow (this thread); every EXPLAIN runs in its own transaction on it.
    database = await open_bench_database(target, min_size=1, max_size=2)
    queries: dict[str, Any] = {}
    result: dict[str, Any] = {}
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )
        seeded = await seed_plan_data(database, queue, seed)

        for query in hot_queries():
            args = query.args(queue, seeded)
            explain = f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {query.sql}"
            document = await _explain_in_transaction(
                database, explain, args, settings=applied, roll_back=query.mutating
            )
            summary = summarize_plan(document[0], query)
            summary["what"] = query.what
            queries[query.key] = summary

        offenders = sorted(k for k, v in queries.items() if v["seq_scans"])
        discarders = sorted(k for k, v in queries.items() if v["over_discard_budget"])
        result.update(
            {
                "benchmark": "plans",
                "database": target.label,
                "queue": queue,
                "seed_rows": seed,
                "seeded": seeded,
                "guard": guard,
                "planner_settings": applied,
                "queries": queries,
                # Which sweeps this run certified, stated rather than implied:
                # a reader can check the coverage against monitor.py without
                # trusting the harness to have kept up.
                "sweeps_gated": sorted(
                    {v["sweep"] for v in queries.values() if v["sweep"]}
                ),
                "seq_scan_offenders": offenders,
                "discard_offenders": discarders,
                "healthy": not offenders and not discarders,
            }
        )
        return result
    finally:
        try:
            result["cleanup"] = await cleanup_queue(database, queue)
        finally:
            await database.disconnect()


# =========================================================================
# 6. resolve — what turning a dotted path into a class costs, per job
# =========================================================================

#: A worker resolves ``jorb.job_name`` — a dotted path on every job row — to
#: a class object once per job, in ``JobClassResolver.resolve``. That
#: result is cached, and with the ``--reload`` dev flag the resolver also
#: stats the module's source file so an edit takes effect on the next job.
#:
#: Neither number had ever been measured. The cache was added for
#: CORRECTNESS — an unconditional ``importlib.reload`` was re-executing
#: decorators between jobs and breaking Hypothesis tests — and "so turn
#: --reload off in production" has been advice rather than a finding ever
#: since. These arms make both of them numbers.
#:
#: WHY NOT A ``--reload`` VARIANT OF ``hyper jobs bench e2e``, which is where this
#: cost actually lands: resolution happens once per job inside
#: claim→finished, so e2e is the honest WINDOW and a dishonest INSTRUMENT.
#: e2e's own round-to-round spread is percent-scale on a p50 of
#: milliseconds; the effect here is microseconds, three to four orders of
#: magnitude under that noise floor. An e2e comparison could only ever
#: return "no difference", and "no difference" there is indistinguishable
#: from "the flag was never passed to the workers" and from "the harness is
#: broken" — a measurement with no failure mode is not a measurement.
#: Timing the call directly returns a number with a spread, and the e2e p50
#: is then what turns it into a share of a job. ``hyper jobs bench e2e --reload``
#: exists as a smell test (a real fleet, flag on), explicitly not as an arm.


#: The throwaway jobs module ``hyper jobs bench resolve`` re-imports. It is written
#: to a temporary directory, put on ``sys.path``, and both are removed in a
#: ``finally`` — the same shape as ``worker_config()`` above, and for the
#: same reason: the subject is a DEVELOPER'S jobs file and the installed
#: package does not contain one to borrow. Reloading ``hyperdjango.jobs.bench``
#: instead would re-execute the module this benchmark is running inside,
#: rebinding its own globals mid-run.
#:
#: ``importlib.reload`` re-executes ONLY this module — everything it imports
#: is already in ``sys.modules`` and costs a dict lookup — so the reload arm
#: is set by the top-level statements here and by nothing else. Four small
#: classes is a modest jobs file. A module that defines forty job classes,
#: or builds a client at import time, pays more. **Read the reload arm as a
#: floor, not as a typical cost.**
RESOLVE_JOB_SOURCE = '''\
"""Generated by `hyper jobs bench resolve`; safe to delete."""

from hyperdjango.jobs.pj import Job

DEFAULT_N = 0


class ResolveBenchJob(Job):
    """The class `hyper jobs bench resolve` resolves over and over."""

    async def task(self, n: int = DEFAULT_N) -> dict[str, int]:
        return {"n": n}


class ResolveBenchJobTwo(Job):
    async def task(self, n: int = DEFAULT_N) -> dict[str, int]:
        return {"n": n}


class ResolveBenchJobThree(Job):
    async def task(self, n: int = DEFAULT_N) -> dict[str, int]:
        return {"n": n}


class ResolveBenchJobFour(Job):
    async def task(self, n: int = DEFAULT_N) -> dict[str, int]:
        return {"n": n}
'''

#: A reload costs orders of magnitude more than a cached lookup, so running
#: it as many times as the cheap arms would spend the whole run inside one
#: arm and force everyone's ``--repeat`` down to fit. Per-arm iteration
#: counts are safe here because every arm is reduced to a PER-RESOLUTION
#: cost before anything is compared.
DEFAULT_RESOLVE_RELOADS = 500


@dataclass(frozen=True)
class ResolveModule:
    """The generated jobs module, and proof it was cleaned up afterwards."""

    module_name: str
    klass: str
    directory: str

    def cleanup_report(self) -> dict[str, Any]:
        """What ``resolve`` removed — asserted by tests, not just claimed.

        Three separate places have to be put back, and leaving any one of
        them behind leaks into the calling process rather than into the
        database: the directory, the ``sys.path`` entry, and the imported
        module object. ``jobs_deleted``/``workers_deleted`` are here and
        always zero because this subcommand writes no rows at all, and a
        consumer reading every benchmark's ``cleanup`` block should get the
        same keys back rather than a KeyError.
        """
        return {
            "jobs_deleted": 0,
            "workers_deleted": 0,
            "job_module_dir": self.directory,
            "job_module_removed": not Path(self.directory).exists(),
            "off_sys_path": self.directory not in sys.path,
            "out_of_sys_modules": self.module_name not in sys.modules,
            "out_of_job_registry": not any(
                path.startswith(self.module_name + ".")
                for path in job_registry.all_jobs()
            ),
        }


@contextlib.contextmanager
def resolve_job_module() -> Iterator[ResolveModule]:
    """Write, import-enable, and afterwards fully remove a jobs module.

    The module name carries a random suffix so a second run in the same
    interpreter (the test suite does exactly this) cannot resolve the first
    run's cached module object and measure nothing.
    """
    directory = tempfile.mkdtemp(prefix="pjbench_jobs_")
    module_name = f"pjbench_jobs_{uuid.uuid4().hex[:8]}"
    module = ResolveModule(
        module_name=module_name,
        klass=f"{module_name}.ResolveBenchJob",
        directory=directory,
    )
    try:
        with (Path(directory) / f"{module_name}.py").open("w") as handle:
            handle.write(RESOLVE_JOB_SOURCE)
        sys.path.insert(0, directory)
        # The import system caches a directory's listing by mtime with
        # one-second granularity, so a file written into a directory it has
        # already scanned this second is invisible without this.
        importlib.invalidate_caches()
        try:
            yield module
        finally:
            with contextlib.suppress(ValueError):
                sys.path.remove(directory)
            sys.modules.pop(module_name, None)
            job_registry.forget_module(module_name)
            importlib.invalidate_caches()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@dataclass(frozen=True)
class ResolveArm:
    """One branch of ``JobClassResolver.resolve``, and what it means in production.

    ``drop_cache`` and ``stale_mtime`` are how an arm forces the resolver
    down its branch on every call: dropping the cache entry is a worker with
    no class cache at all, and zeroing the recorded mtime is exactly what
    the resolver reads as "the source file moved" — without a ``utime()``
    syscall inside the timed loop, which would be measured as though it were
    part of the reload.
    """

    key: str
    what: str
    means: str
    reload_jobs: bool
    drop_cache: bool
    stale_mtime: bool
    reloads: bool


RESOLVE_ARMS = (
    ResolveArm(
        key="cached",
        what="--reload off, class already resolved: a dict hit",
        means="what a production worker pays per job today",
        reload_jobs=False,
        drop_cache=False,
        stale_mtime=False,
        reloads=False,
    ),
    ResolveArm(
        key="reload_check",
        what="--reload on, module untouched: the mtime CHECK and no import",
        means="what a production worker with --reload left on pays per job",
        reload_jobs=True,
        drop_cache=False,
        stale_mtime=False,
        reloads=False,
    ),
    ResolveArm(
        key="uncached",
        what="no class cache: the job registry lookup per job, class already defined",
        means="what a refactor that dropped _class_cache would cost per job",
        reload_jobs=False,
        drop_cache=True,
        stale_mtime=False,
        reloads=False,
    ),
    ResolveArm(
        key="reload_fire",
        what="--reload on and the source looks edited: importlib.reload plus "
        "pydoc.locate, every call",
        means="what a developer pays on the first job after each edit — and "
        "what the pre-cache resolver paid on EVERY job",
        reload_jobs=True,
        drop_cache=False,
        stale_mtime=True,
        reloads=True,
    ),
)


def _resolve_round(arm: ResolveArm, klass: str, resolutions: int) -> dict[str, Any]:
    """One arm, one round: ``resolutions`` calls of the real resolver.

    The first resolution happens OUTSIDE the timer, deliberately. It is the
    cold one — source read off disk, compiled, executed — and no arm here is
    measuring that: ``cached`` and ``reload_check`` are steady-state
    questions, and ``uncached`` and ``reload_fire`` re-pay their own cost
    inside every iteration by construction.

    The two ``if``s in the loop are constant per arm and present in all four
    arms, so the loop's own overhead is identical everywhere and cancels out
    of every difference this subcommand reports. They are inside the timer
    because the alternative is timing each call individually, and a
    ``perf_counter`` pair costs more than the entire cached call.

    ``re_imported`` is how an arm PROVES it drove the branch it is named
    after: ``importlib.reload`` rebuilds the class object, so a round that
    really re-imported ends holding a different class than it started with,
    while re-locating a module that is already in ``sys.modules`` hands back
    the same object. An arm that quietly stopped reloading would otherwise
    measure the mtime check and publish it as the cost of an import — wrong
    by two orders of magnitude, with nothing failing.
    """
    # The resolver a worker owns, on its own: resolving needs no worker. The
    # generated module is the one package it may import job classes from.
    resolver = JobClassResolver(
        reload_jobs=arm.reload_jobs, packages=(klass.rpartition(".")[0],)
    )
    primed = resolver.resolve(klass)

    # These two dicts ARE the mechanism under test, and the arms exist to
    # drive the resolver down each of its branches.
    cache = resolver.cache
    mtimes = resolver.mtimes
    drop = arm.drop_cache
    stale = arm.stale_mtime

    started = time.perf_counter()
    for _ in range(resolutions):
        if drop:
            cache.pop(klass, None)
        if stale:
            mtimes[klass] = 0.0
        resolver.resolve(klass)
    elapsed = time.perf_counter() - started
    return {
        "seconds": elapsed,
        "resolutions": resolutions,
        # Outside the timer, and a plain identity check: see the docstring.
        "re_imported": resolver.resolve(klass) is not primed,
    }


def _resolve_arm_report(
    arm: ResolveArm, rounds: Sequence[dict[str, Any]], resolutions: int
) -> dict[str, Any]:
    summary = summarize([r["seconds"] for r in rounds])
    per_resolution = summary["median"] / resolutions if resolutions else 0.0
    return {
        "what": arm.what,
        "means": arm.means,
        "resolutions": resolutions,
        # Measured, not declared: whether the class object actually changed
        # under this arm. It must equal ``arm.reloads``, and tests assert
        # that it does -- an arm whose name and behaviour drifted apart is
        # how a benchmark starts publishing the wrong number silently.
        "re_imported": bool(rounds) and all(r["re_imported"] for r in rounds),
        "declares_reimport": arm.reloads,
        "seconds": summary,
        "per_resolution_us": per_resolution * 1e6,
        # The spread belongs to the per-resolution figure too: it is the same
        # sample divided by a constant, and a median quoted without it is
        # the failure mode docs/TESTING.md rule 3 is about.
        "spread_pct": summary["spread_pct"],
        # If resolution were the only thing a worker did. Not a throughput
        # claim — a ceiling, and the only form in which a per-call cost can
        # be compared against a jobs/second requirement at all.
        "implied_ceiling_jobs_per_second": (
            1.0 / per_resolution if per_resolution else 0.0
        ),
        "pct_of_reference_job_budget": per_resolution * SCALE_TARGET_RATE * 100.0,
    }


async def run_resolve(
    target: Target,
    *,
    resolutions: int,
    reloads: int,
    repeat: int,
    warmup: bool,
    max_existing_jobs: int,
    force: bool,
) -> dict[str, Any]:
    """Per-job class resolution: cached, reload-checking, and reloading.

    This is the one subcommand that writes nothing to the database, and it
    still opens a connection and runs the busy-database guard. That is not
    ceremony: it is a CPU measurement, and a database busy running real work
    is a box whose CPU it would be competing for — which lands on the ratio
    just as row contention would. ``--force`` still overrides, loudly.

    WHAT THE WARM-UP ROUND DOES AND DOES NOT ABSORB, because here that
    matters more than usual: import cost is the subject, not the noise.

    * It absorbs the interpreter's warm-up — the generated module's first
      compile to bytecode, its first read off a cold page cache, and CPython
      specialising the code paths involved.
    * It does NOT absorb the import cost being measured. ``uncached`` and
      ``reload_fire`` re-pay theirs on every iteration by construction, so
      there is nothing for a warm-up to amortise away.
    * Neither does it stand between any arm and a cold first touch: each
      round primes the cache outside its own timer, so no measured window
      ever contains the very first import — including in the first measured
      round, and including with ``--no-warmup``.

    So what the reload arm reports is a WARM reload: the source is in the
    page cache and its bytecode is already compiled. A developer's first
    edit after a cold boot costs more, and that number belongs to their
    filesystem rather than to this platform.
    """
    database = await open_bench_database(target, min_size=1, max_size=1)
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )
    finally:
        await database.disconnect()

    by_arm: dict[str, list[dict[str, Any]]] = {arm.key: [] for arm in RESOLVE_ARMS}
    warmup_rounds: dict[str, Any] = {}
    counts = {arm.key: reloads if arm.reloads else resolutions for arm in RESOLVE_ARMS}

    with resolve_job_module() as module:
        # A real reload writes one log line, and this loop drives hundreds of
        # them. Its cost is the SINK's — a terminal is milliseconds, a log
        # file is microseconds — and a real worker pays it once per edit
        # rather than once per job, so leaving it in would report the
        # operator's terminal as the cost of importlib.
        logger.disable("hyperdjango.jobs")
        try:
            # INTERLEAVED. Running every cached round before every reload
            # round would land whatever else the box picked up in between on
            # the ratio, which is the whole reported result here.
            if warmup:
                for arm in RESOLVE_ARMS:
                    warmup_rounds[arm.key] = _resolve_round(
                        arm, module.klass, max(1, counts[arm.key] // 10)
                    )
            for _ in range(repeat):
                for arm in RESOLVE_ARMS:
                    by_arm[arm.key].append(
                        _resolve_round(arm, module.klass, counts[arm.key])
                    )
        finally:
            logger.enable("hyperdjango.jobs")

    arms = {
        arm.key: _resolve_arm_report(arm, by_arm[arm.key], counts[arm.key])
        for arm in RESOLVE_ARMS
    }
    cached = arms["cached"]["per_resolution_us"]

    def against_cached(key: str) -> dict[str, Any]:
        """One arm read against the cached path, which is the baseline every
        question here is really asking about."""
        value = arms[key]["per_resolution_us"]
        return {
            "extra_us_per_job": value - cached,
            "ratio": (value / cached) if cached else 0.0,
            "pct_of_reference_job_budget": (
                (value - cached) / 1e6 * SCALE_TARGET_RATE * 100.0
            ),
        }

    return {
        "benchmark": "resolve",
        "database": target.label,
        "resolutions": resolutions,
        "reloads": reloads,
        "repeat": repeat,
        "guard": guard,
        "job_name": module.klass,
        "warmup": warmup_rounds or None,
        "arms": arms,
        # The three questions, in the order they get asked.
        "reload_flag_cost": against_cached("reload_check"),
        "cache_saving": against_cached("uncached"),
        "reload_cost": against_cached("reload_fire"),
        "target_rate": SCALE_TARGET_RATE,
        "cleanup": module.cleanup_report(),
    }


# =========================================================================
# Replay depth: what a long checkpoint log costs to resume
# =========================================================================

#: Checkpoint counts to sweep. Spans "an ordinary job" (a handful) to "a
#: state machine that has been idle for a month" (~17k, from one recv() and
#: one sleep() per five-minute idle turn) to an order beyond it, because the
#: interesting question is where the curve stops being flat, and you cannot
#: see that from inside the range you care about.
REPLAY_DEPTHS = (0, 10, 100, 1_000, 10_000, 100_000)

#: A recorded step's output is JSONB, and deserialising N of them is most of
#: what a resume pays. A synthetic row whose output is `{}` would measure an
#: empty table and report it as good news, so the seed writes a payload the
#: size a real step returns.
REPLAY_OUTPUT_BYTES = 200

#: Where a resume stops being free. Not a hard limit -- a job woken every five
#: minutes can afford far more than one woken every second -- but a threshold
#: the report can flag against instead of leaving the reader to judge.
REPLAY_BUDGET_SECONDS = 0.100


async def _seed_checkpoints(
    database: Database, job_id: int, depth: int, epoch: int
) -> None:
    """Give one job `depth` recorded steps, in one statement.

    Names vary per row: replay matches the recorded name against the name the
    code asks for, so a seed of identical names would exercise a dictionary of
    one distinct string and let the interpreter intern its way to a faster
    answer than any real machine gets.
    """
    if depth <= 0:
        return
    await database.execute(
        """
        INSERT INTO jorb_step
            (job_id, step_seq, name, output, error, run_epoch, started_at, finished_at)
        SELECT $1, i, 'machine.transition#' || i,
               jsonb_build_object('n', i, 'pad', repeat('x', $3)),
               NULL, $4, now(), now()
        FROM generate_series(1, $2) i
        """,
        job_id,
        depth,
        REPLAY_OUTPUT_BYTES,
        epoch,
    )


async def run_replay(
    target: Target,
    *,
    depths: Sequence[int],
    repeat: int,
    warmup: bool,
    max_existing_jobs: int,
    force: bool,
) -> dict[str, Any]:
    """How long it takes to resume a job that already has N checkpoints.

    DXE replays by loading every recorded step for a job and fast-forwarding
    through the completed prefix. That is one indexed range scan and a dict
    build, both linear in the number of steps -- so a job whose step count
    grows without bound gets slower to resume without bound, and nothing in
    the system reports it. This measures the constant.

    It measures the two halves separately, because they have different fixes.
    ``load`` is the query: an index range scan over ``jorb_step_pkey``, plus
    transferring and decoding N JSONB values. ``bind`` is what the worker then
    does with the rows -- ``{row["step_seq"]: row for row in checkpoints}`` --
    which is pure CPU in the worker process and invisible to any database
    metric. A resume pays both before running a single line of job code.

    The queue is torn down per depth rather than at the end: a 100k-step seed
    left in place would sit in the buffers the next depth is trying to
    measure.
    """
    database = await open_bench_database(target, min_size=1, max_size=2)
    queue = bench_queue("replay")
    try:
        guard = await guard_busy_database(
            database, limit=max_existing_jobs, force=force
        )

        by_depth: dict[str, Any] = {}
        for depth in depths:
            job_id = await database.query_val(
                """
                INSERT INTO jorb (job_name, kwargs, queue, state, run_epoch)
                VALUES ('bench.Replay', '{}', $1, 'queued', 1) RETURNING id
                """,
                queue,
            )
            await _seed_checkpoints(database, job_id, depth, epoch=1)
            await database.execute("ANALYZE jorb_step")

            load_samples: list[float] = []
            bind_samples: list[float] = []
            rows: list[Any] = []

            async def one_round(job: int = job_id) -> None:
                nonlocal rows
                started = time.perf_counter()
                rows = await database.query(dxe.LOAD_STEPS_SQL, job)
                loaded = time.perf_counter()
                # Exactly what Job._dxe_bind does, and the only work a resume
                # does with the rows before job code starts.
                bound = {row["step_seq"]: row for row in rows}
                done = time.perf_counter()
                load_samples.append(loaded - started)
                bind_samples.append(done - loaded)
                assert len(bound) == depth

            if warmup:
                await one_round()
                load_samples.clear()
                bind_samples.clear()
            for _ in range(repeat):
                await one_round()

            load = summarize(load_samples)
            bind = summarize(bind_samples)
            resume = load["median"] + bind["median"]
            # Time is not the only thing a resume spends. Every one of these
            # rows is live in the worker process for the whole attempt, so a
            # worker running C such jobs concurrently holds C times this.
            loaded_bytes = int(
                await database.query_val(
                    """SELECT coalesce(sum(pg_column_size(name)
                                          + pg_column_size(output)), 0)
                       FROM jorb_step WHERE job_id = $1""",
                    job_id,
                )
            )
            by_depth[str(depth)] = {
                "checkpoints": depth,
                "loaded_bytes": loaded_bytes,
                "load_seconds": load,
                "bind_seconds": bind,
                "resume_seconds": resume,
                "microseconds_per_checkpoint": (resume / depth * 1e6 if depth else 0.0),
                "within_budget": resume <= REPLAY_BUDGET_SECONDS,
                "plan": await database.query_val(
                    f"EXPLAIN (FORMAT JSON) {dxe.LOAD_STEPS_SQL}", job_id
                ),
            }
            await database.execute("DELETE FROM jorb WHERE id = $1", job_id)

        measured = [d for d in by_depth.values() if d["checkpoints"] > 0]
        marginal = [
            d["microseconds_per_checkpoint"]
            for d in measured
            if d["checkpoints"] >= 1_000
        ]
        affordable = [d["checkpoints"] for d in measured if d["within_budget"]]
        return {
            "benchmark": "replay",
            "database": target.label,
            "guard": guard,
            "repeat": repeat,
            "depths": list(depths),
            "output_bytes_per_step": REPLAY_OUTPUT_BYTES,
            "budget_seconds": REPLAY_BUDGET_SECONDS,
            "by_depth": by_depth,
            # The headline: the per-checkpoint constant, taken from the deep
            # end where fixed per-query cost has stopped dominating.
            "microseconds_per_checkpoint": (
                statistics.median(marginal) if marginal else 0.0
            ),
            "max_checkpoints_within_budget": max(affordable) if affordable else 0,
            "cleanup": await cleanup_queue(database, queue),
        }
    finally:
        await database.disconnect()


# =========================================================================
# Output
# =========================================================================


def emit(
    result: dict[str, Any], output_json: bool, rows: Sequence[Sequence[str]]
) -> None:
    """Print JSON for machines or a table for people, never both.

    ``--json`` output has to stay parseable, so nothing else may be written
    to stdout when it is on.
    """
    if output_json:
        echo_json(result)
        return
    # max_width is per-table, and these values are sentences: the default
    # 80 truncates an index name to nothing, which is the whole answer.
    print_table(["metric", "value"], [[str(a), str(b)] for a, b in rows], max_width=220)


def fmt(value: Any, digits: int = 1) -> str:
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


# =========================================================================
# CLI
# =========================================================================


#: The options every benchmark takes. The database it measures and the config
#: file it refuses by are the ``jobs`` group's ``--database`` and
#: ``-c/--config`` (:class:`~hyperdjango.jobs.commandline.JobsOptions`): the config
#: file is read only to refuse what every jobs process refuses (a
#: ``[db_params]`` table, an unknown key).
BenchJson = Annotated[bool, Option("Emit JSON with stable keys", name="json")]
BenchForce = Annotated[
    bool,
    Option(
        "Run even though the database already holds a lot of jobs (the numbers "
        "will include that work's contention)"
    ),
]
MaxExistingJobs = Annotated[
    int, Option("Refuse to run if the database already holds more jobs than this")
]

#: ``--repeat`` / ``--warmup``, for the benchmarks that report a duration.
Repeat = Annotated[
    int,
    Option(
        "Measured runs; the report is their MEDIAN and spread, because a single "
        "sample is noise",
        ge=1,
    ),
]
Warmup = Annotated[
    bool,
    Option(
        "Run and report a discarded warm-up first (first-touch page cache "
        "effects otherwise dominate a small run); --no-warmup skips it"
    ),
]

#: ``--allow-trigger-toggle``: ``enqueue`` and ``all``.
AllowTriggerToggle = Annotated[
    bool,
    Option(
        "Permit the per-trigger breakdown, which must ALTER TABLE jorb DISABLE "
        "TRIGGER to measure what each trigger costs. Off by default because a "
        "disabled jorb_history_record silently stops the audit trail and a "
        "disabled jorb_enqueued_notify silently stops every worker wakeup; the "
        "triggers are restored in a finally, from a SIGTERM handler, and from "
        "an atexit hook on a fresh connection, but a production database "
        "should still opt in on purpose."
    ),
]

command_group(
    f"{GROUP} bench",
    help=(
        "Reproduce and extend every measurement in docs/SCALE.md.\n\n"
        "Each benchmark creates its data in a uniquely named queue and deletes "
        "exactly that queue in a finally; nothing here truncates a table or "
        "touches a row it did not create."
    ),
)


@command(name=f"{GROUP} bench enqueue")
def enqueue_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    concurrency: Annotated[
        int,
        Option(
            "Connections enqueueing at once, each job in its own transaction. "
            "This is the measurement that matters: a NOTIFY-bearing commit "
            "takes a global exclusive lock, so concurrent enqueues serialize "
            "against each other. At concurrency 1 that cost is invisible.",
            ge=1,
        ),
    ] = 16,
    jobs_per_connection: Annotated[
        int,
        Option("Jobs each connection enqueues per run (one transaction each)", ge=1),
    ] = 100,
    rows: Annotated[
        int,
        Option(
            "Rows for the BULK CONTRAST run (one transaction, set-based). This "
            "is the figure docs/SCALE.md quotes; it is not production enqueue."
        ),
    ] = 20000,
    allow_trigger_toggle: AllowTriggerToggle = False,
) -> None:
    """Enqueue throughput, and what NOTIFY costs at the commit lock."""
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_enqueue(
            target,
            rows=rows,
            concurrency=concurrency,
            jobs_per_connection=jobs_per_connection,
            repeat=repeat,
            warmup=warmup,
            allow_trigger_toggle=allow_trigger_toggle,
            max_existing_jobs=max_existing_jobs,
            force=force,
        )
    )
    emit(result, output_json, enqueue_table(result))


def enqueue_table(result: dict[str, Any]) -> list[list[str]]:
    """Lay the enqueue result out so the commit-lock story reads top-down."""
    lock = result["notify_commit_lock"]

    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{value:+.1f}%"

    table: list[list[str]] = [
        [
            "PRODUCTION enqueue",
            f"{result['concurrency']} connections x "
            f"{result['jobs_per_connection']} jobs, one txn per job",
        ],
        ["  as shipped", f"{lock['as_shipped_jobs_per_second']:,.0f} jobs/s"],
        [
            "  all NOTIFY triggers off",
            f"{lock['no_notify_jobs_per_second']:,.0f} jobs/s (upper bound)",
        ],
        [
            # NOT "commit-lock cost": with jorb_enqueued gated and nothing
            # parked, no notification is emitted here at all, so this gap
            # cannot be the lock. See the row two below.
            "  cost of having them",
            (
                "n/a (needs --allow-trigger-toggle)"
                if lock["ratio"] is None
                else f"{lock['cost_pct']:.0f}% of throughput lost "
                f"({lock['ratio']:.2f}x ceiling)"
            ),
        ],
        [
            "  wakeup notify off ONLY",
            f"{pct(lock['wakeup_only_recovery_pct'])} — the only NOTIFY on the "
            "INSERT path, so it SHOULD equal the all-off number above; any "
            "gap between the two is this run's noise, not a finding",
        ],
        [
            "  what that gap really is",
            "nothing is parked on this queue, so the gate emits NOTHING: this "
            "is the gate's own cost, not the commit lock",
        ],
        [
            "  why those two match",
            "the lock is taken per COMMIT, not per NOTIFY",
        ],
        [
            "    one of several ungated",
            "job_state_change off while others still notified: ceiling unmoved",
        ],
        [
            "    the LAST one ungated",
            "job_state_change deleted: 2.63-2.95x (commits waiting on the WAL flush)",
        ],
        ["headroom vs 278/s", f"{result['headroom_vs_target_rate']:,.0f}x"],
    ]
    for mode in ("serial_contrast", "bulk_contrast"):
        data = result["modes"][mode]
        table.append(
            [
                f"CONTRAST {mode.removesuffix('_contrast')}",
                f"{data['jobs_per_second']:,.0f} jobs/s over {data['jobs']:,} "
                f"jobs — NOT production enqueue",
            ]
        )
    for mode, data in result["modes"].items():
        for key, variant in data["variants"].items():
            if "skipped" in variant:
                table.append([f"  {mode}/{key}", variant["skipped"]])
                continue
            table.append(
                [
                    f"  {mode}/{key}",
                    f"{variant['milliseconds']:,.0f} ms  "
                    f"{variant['jobs_per_second']:,.0f} jobs/s  "
                    f"(spread {variant['spread_pct']:.0f}%)",
                ]
            )
    return table


@command(name=f"{GROUP} bench claim")
def claim_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    workers: Annotated[int, Option("Concurrent claimers")] = 8,
    jobs: Annotated[int, Option("Jobs to drain per run")] = 2000,
    hold_ms: Annotated[
        float,
        Option("Simulated job duration for the churn arms; a cap permits cap/duration"),
    ] = 5.0,
    low_cap: Annotated[
        int, Option("max_active_jobs for the arm sized so the cap binds")
    ] = 2,
    high_cap: Annotated[
        int, Option("max_active_jobs for the arm sized so only the claim lock binds")
    ] = 1000,
    circuit_failure_threshold: Annotated[
        int | None,
        Option(
            "Turn the circuit breaker on for every arm (this failure threshold, "
            "no open circuits): measures the circuit-aware claim"
        ),
    ] = None,
) -> None:
    """Claim throughput and contention through the real jorb_claim()."""
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_claim(
            target,
            workers=workers,
            jobs=jobs,
            repeat=repeat,
            warmup=warmup,
            max_existing_jobs=max_existing_jobs,
            force=force,
            low_cap=low_cap,
            high_cap=high_cap,
            hold_ms=hold_ms,
            circuit_failure_threshold=circuit_failure_threshold,
        )
    )
    capped = result["modes"]["capped"]
    rows: list[list[str]] = []
    for key, data in result["modes"].items():
        rate = data["claims_per_second"]
        cap = data["max_active_jobs"]
        rows.append(
            [
                f"{key} claims/s",
                f"{rate['median']:,.0f}  "
                f"({data['headroom_vs_target_rate']:.1f}x the {result['target_rate']:,.0f}/s "
                f"target, spread {rate['spread_pct']:.0f}%, "
                f"{data['claimers']} claimers, cap {cap if cap is not None else 'none'})",
            ]
        )
    emit(
        result,
        output_json,
        [
            ["claimers", fmt(result["workers"])],
            ["short-job hold", f"{result['hold_ms']:.0f} ms (churn arms)"],
            *rows,
            ["capped / uncapped (drain)", f"{result['capped_throughput_ratio']:.2f}x"],
            [
                "capped / uncapped (churn)",
                f"{result['churn_capped_throughput_ratio']:.2f}x — what exact "
                "caps cost when the cap itself refuses nothing",
            ],
            [
                "what the low cap permits",
                f"{result['modes']['churn_cap_low']['cap_ceiling_per_second'] or 0:,.0f}/s "
                f"= cap {result['low_cap']} / {result['hold_ms']:.0f} ms. A cap IS a "
                "throughput limit; no claim strategy raises it",
            ],
            [
                "capped advisory-lock misses",
                f"{capped['empty_claims_with_work_available']:,} "
                f"({capped['lock_miss_rate'] * 100:.1f}% of attempts)",
            ],
            [
                "what the ratio is NOT",
                "lock contention. A claimer that loses the lock holds nothing, "
                "so its retries are wasted BESIDE the critical section; capped "
                "throughput is 1/(critical section) under any lock strategy",
            ],
            [
                "what a miss really costs",
                "more than the round trip counted here: a real worker reads an "
                "empty claim as 'queue empty', re-arms this queue's enqueue "
                "notifications and parks for poll_interval_seconds (5s default). "
                "See pyjobby_tests/test_claim_contention.py",
            ],
            [
                "modes are interleaved",
                "alternating rounds, so machine drift shows up as spread in "
                "both rather than as a ratio",
            ],
        ],
    )


@command(name=f"{GROUP} bench e2e")
def e2e_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    jobs: Annotated[int, Option("Jobs per run")] = 200,
    workers: Annotated[int, Option("Workers in the fleet", short="w")] = 4,
    timeout_seconds: Annotated[
        float, Option("Seconds to wait for the queue to drain before giving up")
    ] = 120.0,
    reload_jobs: Annotated[
        bool,
        Option(
            "Start the fleet with `hyper jobs worker --reload`, so every job "
            "re-checks its module's mtime. A SMELL TEST, not a measurement: the "
            "effect is microseconds against a claim->finished p50 in "
            "milliseconds, so it is far under this benchmark's own spread, and "
            "comparing two separate runs is the un-interleaved shape "
            "docs/TESTING.md rule 3 forbids. What the flag costs is measured "
            "per call by `hyper jobs bench resolve`.",
            name="reload",
        ),
    ] = False,
    isolation: Annotated[
        tuple[WorkerIsolation, ...],
        Option(
            "The fleet's `hyper jobs worker --isolation` (repeatable). "
            "Named twice (`--isolation threads --isolation processes`), each "
            "repeat runs one round of each back to back, interleaved, and the "
            "table compares their jobs/s, fleet CPU per job and peak resident "
            "size"
        ),
    ] = ("threads",),
) -> None:
    """End-to-end throughput and latency through a REAL worker fleet."""
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_e2e(
            target,
            jobs=jobs,
            workers=workers,
            repeat=repeat,
            warmup=warmup,
            timeout_seconds=timeout_seconds,
            max_existing_jobs=max_existing_jobs,
            force=force,
            reload_jobs=reload_jobs,
            isolations=tuple(dict.fromkeys(isolation)),
        )
    )
    latency = result["enqueue_to_finished"]
    service = result["claim_to_finished"]
    per_isolation = [
        [
            f"{name}: jobs/s, fleet CPU ms/job, peak RSS",
            f"{summary['jobs_per_second']['median']:.1f} / "
            f"{summary['fleet_cpu_ms_per_job']:.2f} ms / "
            f"{summary['fleet_peak_rss_mb']:.0f} MB",
        ]
        for name, summary in result["by_isolation"].items()
    ]
    emit(
        result,
        output_json,
        [
            ["workers", fmt(result["workers"])],
            ["jobs per run", fmt(result["jobs"])],
            [
                "hyper jobs worker --reload",
                "ON (smell test; see `hyper jobs bench resolve` for the cost)"
                if result["reload_jobs"]
                else "off",
            ],
            *per_isolation,
            ["finished jobs/s", fmt(result["jobs_per_second"]["median"], 2)],
            ["spread", f"{result['jobs_per_second']['spread_pct']:.0f}%"],
            ["headroom vs 278/s", f"{result['headroom_vs_target_rate']:.2f}x"],
            [
                "enqueue->finished p50/p95/p99/max",
                f"{latency['p50']:.3f} / {latency['p95']:.3f} / "
                f"{latency['p99']:.3f} / {latency['max']:.3f} s",
            ],
            [
                "claim->finished p50/p95/p99/max",
                f"{service['p50']:.3f} / {service['p95']:.3f} / "
                f"{service['p99']:.3f} / {service['max']:.3f} s",
            ],
            ["drained within timeout", "no" if result["timed_out"] else "yes"],
        ],
    )


@command(name=f"{GROUP} bench notify")
def notify_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    lifecycles: Annotated[int, Option("Job lifecycles to drive")] = 200,
    target_rate: Annotated[
        float, Option("Jobs/second to project the per-lifecycle count onto")
    ] = SCALE_TARGET_RATE,
) -> None:
    """Notifications per job lifecycle, unobserved AND observed.

    Two phases, because a demand-gated schema has two honest answers: what a
    job nobody is watching costs (the floor, and what almost every job is),
    and what a job with a parked worker and a waiting client costs.
    """
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_notify(
            target,
            lifecycles=lifecycles,
            target_rate=target_rate,
            max_existing_jobs=max_existing_jobs,
            force=force,
        )
    )
    claims = result["scale_md"]
    unobserved = result["phases"]["unobserved"]
    observed = result["phases"]["observed"]

    def verdict(agrees: bool) -> str:
        return "agrees" if agrees else "DISAGREES"

    table = [
        ["lifecycles driven", f"{fmt(result['lifecycles'])} per phase"],
        [
            "UNOBSERVED notify/lifecycle",
            f"{unobserved['per_lifecycle']:,.2f}  (no worker parked, nothing "
            f"awaited) — claim {claims['claimed_unobserved']}, "
            f"{verdict(claims['unobserved_agrees'])}",
        ],
        [
            "OBSERVED notify/lifecycle",
            f"{observed['per_lifecycle']:,.2f}  (a worker parked idle on the "
            f"queue, jorb.awaited set) — claim {claims['claimed_observed']}, "
            f"{verdict(claims['observed_agrees'])}",
        ],
        [
            "what the demand gate saves",
            f"{result['demand_gate_saves_per_lifecycle']:,.2f}/lifecycle — and "
            "the lock is per COMMIT, so those commits stop taking it at all",
        ],
        ["history rows per lifecycle", fmt(result["history_rows_per_lifecycle"], 2)],
        [
            f"projected at {result['target_rate']:.0f} jobs/s",
            f"{unobserved['projected_notifications_per_second']:,.0f} notify/s "
            f"unobserved, "
            f"{observed['projected_notifications_per_second']:,.0f} notify/s "
            f"if every job is watched",
        ],
        [
            "pg_notification_queue_usage",
            f"{result['notify_queue_usage']['before']:.6f} -> "
            f"{result['notify_queue_usage']['after']:.6f}",
        ],
    ]
    for phase_name, phase in (("unobserved", unobserved), ("observed", observed)):
        table.extend(
            [f"  {phase_name} channel {channel}", fmt(count)]
            for channel, count in phase["per_channel"].items()
            if count
        )
    emit(result, output_json, table)


@command(name=f"{GROUP} bench plans")
def plans_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    seed: Annotated[
        int,
        Option(
            "Rows to insert before measuring. A plan against an empty table "
            "proves nothing: a seq scan of a tiny table is the RIGHT plan, so "
            "the gate would pass for the wrong reason."
        ),
    ] = 20000,
    planner_settings: Annotated[
        tuple[str, ...],
        Option(
            "name=value applied to this connection only (repeatable), e.g. "
            "enable_indexscan=off — answers 'what would this cost without the "
            "index?' and proves the seq-scan gate actually fires",
            name="planner-setting",
        ),
    ] = (),
) -> None:
    """EXPLAIN (ANALYZE, BUFFERS) every hot query; non-zero on a bad plan."""
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_plans(
            target,
            seed=seed,
            planner_settings=planner_settings,
            max_existing_jobs=max_existing_jobs,
            force=force,
        )
    )
    table = [
        [
            key,
            f"{'+'.join(data['access_methods']) or 'none'} "
            f"{'via ' + ','.join(data['indexes']) if data['indexes'] else ''} "
            f"— {data['buffers']:,} buffers, "
            f"{data['rows_removed_by_filter']:,} rows discarded "
            f"(budget {data['max_rows_removed']:,})",
        ]
        for key, data in result["queries"].items()
    ]
    emit(result, output_json, table)
    if not result["healthy"]:
        if result["seq_scan_offenders"]:
            offenders = ", ".join(
                f"{key} ({'; '.join(result['queries'][key]['seq_scans'])})"
                for key in result["seq_scan_offenders"]
            )
            echo(
                f"FAIL: sequential scan in: {offenders}. These run on a timer "
                f"forever; a scan here stays correct and gets slower as the "
                f"table grows.",
                err=True,
            )
        if result["discard_offenders"]:
            offenders = ", ".join(
                f"{key} ({result['queries'][key]['rows_removed_by_filter']:,} rows "
                f"discarded, budget {result['queries'][key]['max_rows_removed']:,})"
                for key in result["discard_offenders"]
            )
            echo(
                f"FAIL: rows read and thrown away over budget in: {offenders}. "
                f"An index scan that discards everything it reads is not a "
                f"sequential scan and costs exactly the same.",
                err=True,
            )
        raise SystemExit(1)


@command(name=f"{GROUP} bench resolve")
def resolve_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    resolutions: Annotated[
        int, Option("Calls per round for the arms that do not re-import", ge=1)
    ] = 20000,
    reloads: Annotated[
        int,
        Option(
            "Calls per round for the arm that DOES re-import. Lower on purpose: "
            "a reload costs orders of magnitude more than a cached lookup, and "
            "every arm is reduced to a per-resolution cost before anything is "
            "compared.",
            ge=1,
        ),
    ] = DEFAULT_RESOLVE_RELOADS,
) -> None:
    """What resolving a job class costs per job, and what --reload adds."""
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_resolve(
            target,
            resolutions=resolutions,
            reloads=reloads,
            repeat=repeat,
            warmup=warmup,
            max_existing_jobs=max_existing_jobs,
            force=force,
        )
    )
    emit(result, output_json, resolve_table(result))


def resolve_table(result: dict[str, Any]) -> list[list[str]]:
    """Four arms, then the three questions they were run to answer."""
    arms = result["arms"]

    def arm_row(key: str) -> list[str]:
        arm = arms[key]
        return [
            f"  {key}",
            f"{arm['per_resolution_us']:.3f} us/job "
            f"(spread {arm['spread_pct']:.0f}%, "
            f"ceiling {arm['implied_ceiling_jobs_per_second']:,.0f} jobs/s) "
            f"— {arm['means']}",
        ]

    def question(label: str, key: str) -> list[str]:
        block = result[key]
        return [
            label,
            f"{block['extra_us_per_job']:+.3f} us/job ({block['ratio']:.2f}x, "
            f"{block['pct_of_reference_job_budget']:.4f}% of the per-job "
            f"budget at {result['target_rate']:.0f} jobs/s)",
        ]

    return [
        [
            "per-job class resolution",
            f"{result['repeat']} interleaved rounds; medians",
        ],
        *(arm_row(arm.key) for arm in RESOLVE_ARMS),
        question("--reload costs a production worker", "reload_flag_cost"),
        question("the class cache saves", "cache_saving"),
        question("one reload, after an edit", "reload_cost"),
        [
            "what the reload number is NOT",
            "a cold import: the module is in the page cache and its bytecode "
            "is compiled. It is also a FLOOR — reload re-executes the job "
            "module's top level, so a bigger jobs file costs more.",
        ],
    ]


@command(name=f"{GROUP} bench replay")
def replay_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    depths: Annotated[
        str, Option("Comma-separated checkpoint counts to sweep")
    ] = ",".join(str(d) for d in REPLAY_DEPTHS),
) -> None:
    """What a long checkpoint log costs to resume.

    A resume loads every step a job has ever recorded. Ordinary jobs record a
    handful and never notice; a durable state machine records one per
    transition AND one per idle wake, so its log grows with elapsed time
    rather than with work done. This is the number that decides how long such
    a machine may live.
    """
    try:
        parsed = tuple(int(part) for part in depths.split(",") if part.strip())
    except ValueError:
        fail(f"--depths must be comma-separated integers, got {depths!r}")
    if not parsed:
        fail("--depths needs at least one value")
    target = resolve_target(options.config, options.database)
    result = run_command(
        run_replay(
            target,
            depths=parsed,
            repeat=repeat,
            warmup=warmup,
            max_existing_jobs=max_existing_jobs,
            force=force,
        )
    )
    emit(result, output_json, replay_table(result))


def replay_table(result: dict[str, Any]) -> list[list[str]]:
    """One row per depth, then what the curve means."""
    rows: list[list[str]] = [
        [
            "resume cost by checkpoint count",
            f"{result['repeat']} rounds each; medians; "
            f"{result['output_bytes_per_step']}-byte JSONB output per step",
        ]
    ]
    for depth in result["depths"]:
        block = result["by_depth"][str(depth)]
        marginal = (
            f", {block['microseconds_per_checkpoint']:.2f} us/step"
            if depth
            else " (fixed cost: the query still runs)"
        )
        rows.append(
            [
                f"  {depth:,} checkpoints",
                f"{block['resume_seconds'] * 1e3:,.2f} ms "
                f"(load {block['load_seconds']['median'] * 1e3:,.2f} + "
                f"bind {block['bind_seconds']['median'] * 1e3:,.2f}){marginal}"
                f", {format_byte_size(block['loaded_bytes'])} resident"
                + ("" if block["within_budget"] else "  OVER BUDGET"),
            ]
        )
    rows.extend(
        [
            [
                "marginal cost per checkpoint",
                f"{result['microseconds_per_checkpoint']:.2f} us "
                "(from the deep end, where fixed query cost no longer dominates)",
            ],
            [
                f"most checkpoints under {result['budget_seconds'] * 1e3:.0f} ms",
                f"{result['max_checkpoints_within_budget']:,}",
            ],
            [
                "what this bounds",
                "a machine that wakes, replays, handles one event and sleeps "
                "pays this on EVERY wake. Divide the wake interval by it to "
                "see what fraction of the machine's life is spent replaying.",
            ],
        ]
    )
    return rows


@command(name=f"{GROUP} bench all")
def all_cmd(
    options: JobsOptions,
    output_json: BenchJson = False,
    force: BenchForce = False,
    max_existing_jobs: MaxExistingJobs = DEFAULT_MAX_EXISTING_JOBS,
    repeat: Repeat = 3,
    warmup: Warmup = True,
    rows: Annotated[int, Option("enqueue: bulk contrast rows")] = 20000,
    concurrency: Annotated[int, Option("enqueue: connections")] = 16,
    jobs_per_connection: Annotated[int, Option("enqueue: jobs per connection")] = 100,
    claim_workers: Annotated[int, Option("claim: concurrent claimers")] = 8,
    claim_jobs: Annotated[int, Option("claim: jobs to drain per run")] = 2000,
    e2e_jobs: Annotated[int, Option("e2e: jobs per run")] = 200,
    e2e_workers: Annotated[int, Option("e2e: workers in the fleet")] = 4,
    lifecycles: Annotated[int, Option("notify: job lifecycles to drive")] = 200,
    target_rate: Annotated[
        float, Option("Jobs/second the headroom figures are against")
    ] = SCALE_TARGET_RATE,
    seed: Annotated[int, Option("plans: rows to seed")] = 20000,
    resolutions: Annotated[int, Option("resolve: calls per round")] = 20000,
    reloads: Annotated[
        int, Option("resolve: re-import calls per round")
    ] = DEFAULT_RESOLVE_RELOADS,
    allow_trigger_toggle: AllowTriggerToggle = False,
) -> None:
    """Run every benchmark and print one summary table."""
    target = resolve_target(options.config, options.database)

    async def everything() -> dict[str, Any]:
        return {
            "enqueue": await run_enqueue(
                target,
                rows=rows,
                concurrency=concurrency,
                jobs_per_connection=jobs_per_connection,
                repeat=repeat,
                warmup=warmup,
                allow_trigger_toggle=allow_trigger_toggle,
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
            "claim": await run_claim(
                target,
                workers=claim_workers,
                jobs=claim_jobs,
                repeat=repeat,
                warmup=warmup,
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
            "e2e": await run_e2e(
                target,
                jobs=e2e_jobs,
                workers=e2e_workers,
                repeat=repeat,
                warmup=warmup,
                timeout_seconds=120.0,
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
            "notify": await run_notify(
                target,
                lifecycles=lifecycles,
                target_rate=target_rate,
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
            "plans": await run_plans(
                target,
                seed=seed,
                planner_settings=(),
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
            "resolve": await run_resolve(
                target,
                resolutions=resolutions,
                reloads=reloads,
                repeat=repeat,
                warmup=warmup,
                max_existing_jobs=max_existing_jobs,
                force=force,
            ),
        }

    results = run_command(everything())
    results["healthy"] = results["plans"]["healthy"]
    lock = results["enqueue"]["notify_commit_lock"]
    summary = [
        [
            f"enqueue jobs/s ({concurrency} conns, 1 txn/job)",
            fmt(results["enqueue"]["jobs_per_second"]),
        ],
        [
            "  NOTIFY commit-lock cost",
            "n/a (needs --allow-trigger-toggle)"
            if lock["ratio"] is None
            else f"{lock['cost_pct']:.0f}% lost ({lock['ratio']:.2f}x ceiling)",
        ],
        [
            "  CONTRAST bulk rows/s (one txn)",
            fmt(results["enqueue"]["modes"]["bulk_contrast"]["jobs_per_second"]),
        ],
        [
            "claim/s (uncapped)",
            fmt(results["claim"]["modes"]["uncapped"]["claims_per_second"]["median"]),
        ],
        [
            "claim/s (capped)",
            fmt(results["claim"]["modes"]["capped"]["claims_per_second"]["median"]),
        ],
        [
            "claim/s (capped, short jobs)",
            fmt(
                results["claim"]["modes"]["churn_cap_high"]["claims_per_second"][
                    "median"
                ]
            ),
        ],
        ["e2e jobs/s", fmt(results["e2e"]["jobs_per_second"]["median"], 2)],
        [
            "e2e latency p50/p99",
            f"{results['e2e']['enqueue_to_finished']['p50']:.3f} / "
            f"{results['e2e']['enqueue_to_finished']['p99']:.3f} s",
        ],
        [
            "notifications/lifecycle",
            f"{results['notify']['per_lifecycle_unobserved']:,.2f} unobserved / "
            f"{results['notify']['per_lifecycle_observed']:,.2f} observed",
        ],
        [
            f"notify/s at {target_rate:.0f} jobs/s",
            f"{results['notify']['phases']['unobserved']['projected_notifications_per_second']:,.0f}"
            f" unobserved / "
            f"{results['notify']['phases']['observed']['projected_notifications_per_second']:,.0f}"
            f" observed",
        ],
        [
            "class resolution/job (cached)",
            f"{results['resolve']['arms']['cached']['per_resolution_us']:.3f} us",
        ],
        [
            "  --reload adds",
            f"{results['resolve']['reload_flag_cost']['extra_us_per_job']:+.3f} us "
            f"({results['resolve']['reload_flag_cost']['ratio']:.2f}x)",
        ],
        [
            "  the cache saves",
            f"{results['resolve']['cache_saving']['extra_us_per_job']:+.3f} us "
            f"({results['resolve']['cache_saving']['ratio']:.2f}x)",
        ],
        [
            "hot query plans",
            f"healthy ({len(results['plans']['sweeps_gated'])} monitor sweeps gated)"
            if results["healthy"]
            else "; ".join(
                part
                for part in (
                    "SEQ SCAN: " + ", ".join(results["plans"]["seq_scan_offenders"])
                    if results["plans"]["seq_scan_offenders"]
                    else "",
                    "OVER DISCARD BUDGET: "
                    + ", ".join(results["plans"]["discard_offenders"])
                    if results["plans"]["discard_offenders"]
                    else "",
                )
                if part
            ),
        ],
    ]
    emit(results, output_json, summary)
    if not results["healthy"]:
        raise SystemExit(1)
