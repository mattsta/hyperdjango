#!/usr/bin/env python3
"""``hyper jobs scheduler``: the daemon that turns schedules into jobs.

It polls ``jorb_schedule`` for rows whose ``next_run_at`` has arrived, enqueues
one job per due tick, and advances ``next_run_at``. Nothing else in the platform
mints work on a timer. A schedule's timing is a cron expression (five fields,
or six with seconds) or an interval of any positive seconds counted from an
anchor (:mod:`hyperdjango.jobs.timing`); between polls the loop wakes for the
earliest next tick when it is sooner than the poll interval
(:data:`NEXT_TICK_SQL`), so a sub-minute schedule fires on its ticks.

SEVERAL INSTANCES ARE SAFE, and that is the design constraint everything here
answers to: a schedule row is LOCKED while it is being fired, so exactly one
scheduler owns a tick, and the enqueue itself carries a pending key so even
a lost lock cannot produce two jobs for one tick. Running one is enough;
running two is how the schedule survives a host.

A SCHEDULE IS A GENERATOR, WHICH IS WHY IT NEEDS BRAKES. Every other producer
in the system is a caller who will notice; a schedule fires whether or not
anything is consuming, forever, so a misconfigured one is an unbounded stream
rather than a bad request. Hence four refusals. Every one of them records
what it did in ``jorb_schedule_log``, and they split by whether the next poll
could plausibly answer differently.

SKIP THIS TICK, try again next tick -- the answer is this scheduler's, or
transient:

* **max_active_runs** -- this schedule's own jobs still in flight
  (``CONCURRENCY_COUNT_SQL``); a job that takes longer than its period would
  otherwise pile up its own successors.
* **backpressure_threshold** -- the target queue's depth
  (``BACKPRESSURE_COUNT_SQL``); firing into a queue nobody is draining just
  makes the backlog it is measuring worse.
* **the priority ceiling** -- a priority above THIS scheduler's ceiling would
  mint a job no worker it knows of claims. Skipped, never disabled: one
  database may serve fleets with different ceilings (``hyper jobs worker
  --priority-ceiling 5000`` beside an application's embedded queue at the
  default 1000), every scheduler fires every due schedule, and only the
  fleet that owns a schedule knows whether it can claim it. The skip is a
  ``priority_ceiling`` row in ``jorb_schedule_log`` and the
  ``hyperdjango_jobs_schedule_skips_total{reason="priority_ceiling"}``
  counter; a scheduler whose ceiling does cover it fires it.

DISABLE THE SCHEDULE -- polling again cannot change the answer, and a
schedule left enabled in these states produces one failure per poll forever.
The row's ``disabled_reason`` says why (the doctor's ``schedules`` check
names every schedule the engine disabled; an operator's own disable leaves it
NULL, and ``schedules enable`` clears it):

* **disable_after_failures** -- that many failures in a row, of either kind:
  firings that failed (``consecutive_failures``: the enqueue raised), or the
  schedule's JOBS dead-lettering (``consecutive_job_failures``, counted by the
  ``jorb_schedule_job_outcome`` trigger as each one ends, reset by one that
  finishes) -- so a schedule whose jobs always crash stops rather than
  filling the dead letters on a timer.
* **a firing the row builder refuses** -- an invalid option or tenant on the
  row. (An unevaluatable cron expression or timezone is disabled by the same
  path and for the same reason -- see ``disable_unevaluatable``.)

``jitter_seconds`` spreads the fire time of schedules that share a minute;
``backfill_limit`` (0 by default, and it stays 0) decides how many ticks
missed while nothing was running are caught up rather than skipped.

Both counting statements are module constants because ``hyper jobs bench plans``
EXPLAINs them: they run once per firing of every schedule, and each has a
partial index whose predicate they must match literally -- see each constant.

Every component works through one platform ``Database``. A schedule's firing
is ``async with db.transaction():`` and everything inside it -- the safety
counts, the enqueue (a savepoint of its own), the log rows, the counters and
the advance -- runs in that transaction because it runs in the same flow. A
lost connection is the driver's to replace on the next statement; the loop
only waits and polls again.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Final

from hyperdjango.backoff import jitter
from hyperdjango.command_config import Configured
from hyperdjango.commands import command, echo
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError, OperationalError, is_unique_violation
from hyperdjango.logging import logger
from hyperdjango.tenantref import TenantColumns, TenantRef

from . import schema
from .automation import evaluate_automations
from .backfills import top_up_backfills
from .client import JobClient, enqueue_statement
from .commandline import GROUP, JobsOptions
from .config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    SchedulerSettings,
    load_deployment_config,
)
from .cron import next_cron_run
from .dags import create_dag_run
from .db import (
    DEFAULT_SCHEDULER_INTERVAL_SECONDS,
    SCHEDULER_APPLICATION_NAME,
    DagRunTrigger,
    FirerPresence,
    open_database,
)
from .enqueue_rules import DEFAULT_PRIORITY_CEILING
from .lifecycle import IN_FLIGHT_STATES_SQL, LIVE_STATES_SQL
from .metrics import (
    SCHEDULE_FAILED_FIRING,
    SCHEDULE_FAILED_PASS,
    SCHEDULE_FAILED_REFUSED,
    SCHEDULE_FAILED_UNEVALUATABLE,
    SCHEDULE_FIRING_FAILURES,
    SCHEDULE_SKIP_BACKFILL_LIMIT,
    SCHEDULE_SKIP_BACKPRESSURE,
    SCHEDULE_SKIP_DUPLICATE,
    SCHEDULE_SKIP_MAX_ACTIVE_RUNS,
    SCHEDULE_SKIP_PRIORITY_CEILING,
    SCHEDULE_SKIPS,
    SCHEDULES_DISABLED,
)
from .timing import ScheduleResult, ScheduleTiming

#: The partial unique index a scheduled job's per-tick ``pending_key`` lands
#: in. A unique violation ON IT is the duplicate the key exists to collapse
#: (another scheduler, or a lost lock, already enqueued this tick) and is a
#: skip; a unique violation on any other constraint is a real enqueue failure
#: and counts toward disable_after_failures.
PENDING_KEY_INDEX: Final = "jorb_pending_idx"

#: "How many of this schedule's jobs are still in flight?", asked once per
#: firing of every schedule by ``ScheduleSafetyManager.check_concurrency``.
#:
#: A module constant, and not an inline string, for the same reason the
#: monitor's sweeps are: ``pyjobby_tests/test_scale_plans.py`` EXPLAINs THIS statement.
#: A plan gate that reads a copy of the query certifies one nobody runs the
#: moment the two drift.
#:
#: The state list is spelled out rather than passed as a parameter because it
#: has to be *syntactically identical* to the predicate of
#: ``jorb_schedule_id_idx``. PostgreSQL proves a partial index usable only by
#: proving the query's own clauses imply its predicate, and it does that by
#: matching expressions -- it cannot derive the list from a bound array
#: parameter. Written as ``state = ANY($2)`` this query is correct, index-less
#: and a sequential scan of the whole job table, which is precisely the defect
#: the column and the index were added to fix.
CONCURRENCY_COUNT_SQL = f"""
    SELECT count(*) FROM jorb
     WHERE schedule_id = $1
       AND state IN ({LIVE_STATES_SQL})
"""

#: The same question for a schedule that fires a DAG: how many of the runs
#: it started are still live (queued behind max_active_runs, or running).
#: Served by jorb_dag_schedule_live_idx, whose predicate this restates.
RUN_CONCURRENCY_COUNT_SQL = """
    SELECT count(*) FROM jorb_dag
     WHERE schedule_id = $1
       AND state IN ('queued', 'running')
"""

#: The backpressure depth count, split into one arm per partial index.
#: A single predicate spanning queued AND claimed/running matches neither
#: ``jorb_claim_idx`` (partial on queued) nor ``jorb_inflight_idx`` (partial
#: on claimed/running) and collapses into a sequential scan — the identical
#: defect diagnosed and fixed at CONCURRENCY_COUNT_SQL above, in the
#: monitor's terminal-states predicate, and in the websocket snapshot. The
#: queued arm walks the queue's own backlog (the number being measured);
#: the in-flight arm walks fleet-wide in-flight work and discards other
#: queues', bounded by workers, never by the table.
BACKPRESSURE_COUNT_SQL = f"""
    SELECT (SELECT count(*) FROM jorb
             WHERE queue = $1 AND state = 'queued')
         + (SELECT count(*) FROM jorb
             WHERE state IN ({IN_FLIGHT_STATES_SQL}) AND queue = $1)
"""

#: Seconds, on the DATABASE clock, until the earliest enabled schedule's next
#: tick after ``$1`` -- the instant the pass judged what was due (NULL $1:
#: now) -- negative for one that has come due since (NULL: none; the caller
#: clamps at 0, since GREATEST would turn that NULL into 0). A pass asks it
#: once, after firing what was due, to decide when to look again -- a
#: schedule whose ticks come faster than the poll interval is woken for, not
#: missed. Rows that were already due when the pass judged (another scheduler
#: holds them mid-firing, or their firing failed) are left out on purpose:
#: they are retried at the poll interval, never spun on. A tick that came due
#: BETWEEN the judgment and this read is not one of them: measured from now()
#: it was neither due to the pass nor ahead, and the loop slept a whole poll
#: interval past it.
#: Served by jorb_schedule_due_idx (next_run_at WHERE enabled).
NEXT_TICK_SQL: Final = """
    SELECT EXTRACT(EPOCH FROM (min(next_run_at) - now()))::float8
      FROM jorb_schedule
     WHERE enabled AND next_run_at > COALESCE($1::timestamptz, now())
"""

#: The shortest wait between passes, whatever a schedule's interval: a tick
#: finer than this is a tick the scheduler skips (next_run_at advances past it,
#: backfill_limit bounds any catch-up), never a busy loop.
MIN_WAKE_SECONDS: Final = 0.05

#: Woken this much AFTER a tick, so the pass that wakes finds it due on the
#: database clock rather than a hair early.
WAKE_SLACK_SECONDS: Final = 0.005


def schedule_timing(schedule: dict[str, Any]) -> ScheduleTiming:
    """The timing ``schedule``'s row names (``ScheduleTiming.of``), or
    ValueError when it names none it can evaluate."""
    return ScheduleTiming.of(
        schedule["cron"],
        schedule["timezone"],
        schedule["every_seconds"],
        schedule["anchor"],
    )


def schedule_timing_label(schedule: dict[str, Any]) -> str:
    """What an operator reads for ``schedule``'s timing (``every 90s``, or the
    cron expression) -- from its columns as they are, unvalidated, so a list
    of schedules prints even a row the scheduler would disable."""
    return ScheduleTiming(
        schedule["cron"],
        schedule["timezone"],
        schedule["every_seconds"],
        schedule["anchor"],
    ).label()


def schedule_tenant(schedule: dict[str, Any]) -> TenantRef | None:
    """The tenant ``schedule``'s jobs run inside (its tenant columns), or
    ValueError naming what is wrong with them (``TenantColumns.ref``)."""
    return TenantColumns.stored(
        schedule["tenant_kind"],
        schedule["tenant_id"],
        schedule["tenant_hierarchy"],
        schedule["tenant_slug"],
    ).ref()


def wake_after(scheduler_interval_seconds: float, next_tick: float | None) -> float:
    """Seconds to wait before the next pass: the poll interval, or sooner
    for a tick due before it -- never under :data:`MIN_WAKE_SECONDS`."""
    if next_tick is None:
        return max(MIN_WAKE_SECONDS, scheduler_interval_seconds)
    return max(
        MIN_WAKE_SECONDS,
        min(scheduler_interval_seconds, next_tick + WAKE_SLACK_SECONDS),
    )


#: Each ``skip_reason`` a firing records, as the label tuple
#: ``hyperdjango_jobs_schedule_skips_total`` is bumped with.
_SKIP_LABELS: frozendict[str, tuple[str, ...]] = frozendict(
    {
        "max_active_runs": SCHEDULE_SKIP_MAX_ACTIVE_RUNS,
        "backpressure": SCHEDULE_SKIP_BACKPRESSURE,
        "duplicate": SCHEDULE_SKIP_DUPLICATE,
        "priority_ceiling": SCHEDULE_SKIP_PRIORITY_CEILING,
        "backfill_limit": SCHEDULE_SKIP_BACKFILL_LIMIT,
    }
)


@dataclass
class ScheduleExecutionResult:
    """Result of schedule execution attempt"""

    result: ScheduleResult
    job_id: int | None = None
    #: The DAG run a DAG schedule's firing started (job_id is then None).
    dag_id: int | None = None
    skip_reason: str | None = None
    error_message: str | None = None
    jitter_applied: int = 0
    queue_depth: int | None = None
    concurrent_jobs: int | None = None
    duration_ms: int | None = None


class ScheduleSafetyManager:
    """
    Encapsulates all safety checks for recurring schedules.

    Prevents runaway job creation through multiple safety mechanisms:
    - Concurrency limiting
    - Backpressure detection
    - Disabling a schedule after failures in a row
    - Jitter calculation
    """

    def __init__(self, db: Database):
        """
        Initialize safety manager.

        Args:
            db: The platform database; a check called inside a firing
                transaction runs in it.
        """
        self.db = db

    async def check_concurrency(
        self, schedule_id: int, max_active_runs: int, *, fires_dag: bool = False
    ) -> tuple[bool, int]:
        """
        Check if schedule has reached max concurrent jobs limit.

        Args:
            schedule_id: Schedule ID
            max_active_runs: Maximum concurrent jobs allowed -- or, for a
                schedule that fires a DAG (``fires_dag``), live runs

        Returns:
            Tuple of (is_safe: bool, current_count: int)
        """
        count = await self.db.query_val(
            RUN_CONCURRENCY_COUNT_SQL if fires_dag else CONCURRENCY_COUNT_SQL,
            schedule_id,
        )

        is_safe = count < max_active_runs

        logger.debug(
            f"Concurrency check: {count}/{max_active_runs} jobs running (safe: {is_safe})"
        )

        return is_safe, count

    async def check_backpressure(
        self, queue: str, threshold: int | None
    ) -> tuple[bool, int]:
        """
        Check if queue is overloaded (backpressure).

        Args:
            queue: Queue name
            threshold: Max queue depth (None = no limit)

        Returns:
            Tuple of (is_safe: bool, queue_depth: int)
        """
        if threshold is None:
            return True, 0

        # Count jobs in queue that are not finished (see the constant for
        # why this is two index-backed arms rather than one predicate)
        depth = await self.db.query_val(BACKPRESSURE_COUNT_SQL, queue)

        is_safe = depth < threshold

        logger.debug(
            f"Backpressure check for queue '{queue}': {depth} jobs "
            f"(threshold: {threshold}, safe: {is_safe})"
        )

        return is_safe, depth

    def calculate_jitter(self, jitter_seconds: int) -> int:
        """
        Calculate random jitter delay.

        Args:
            jitter_seconds: Maximum jitter (0 to N seconds)

        Returns:
            Random delay in seconds (0 to jitter_seconds)
        """
        if jitter_seconds <= 0:
            return 0

        # an integer in [0, jitter_seconds], from the thread's own generator
        offset = int(jitter(jitter_seconds + 1))
        logger.debug(f"Jitter calculated: {offset}s (max: {jitter_seconds}s)")

        return offset

    async def check_disable_after_failures(
        self, schedule: dict[str, Any]
    ) -> tuple[bool, str]:
        """
        Check whether the schedule has failed disable_after_failures times in a row.

        If schedule has reached failure threshold, disable it and return False.

        Args:
            schedule: Schedule record dict

        Returns:
            Tuple of (is_safe: bool, reason: str)
        """
        consecutive_failures = schedule["consecutive_failures"]
        job_failures = schedule["consecutive_job_failures"]
        threshold = schedule["disable_after_failures"]

        if consecutive_failures >= threshold or job_failures >= threshold:
            # disable_after_failures reached -- by firings that failed, or by
            # the schedule's own jobs dead-lettering one after another
            # (jorb_schedule_job_outcome counts those as they end)
            if job_failures >= threshold:
                reason = (
                    f"Disabled after {job_failures} of its jobs dead-lettered "
                    f"in a row (threshold: {threshold})"
                )
            else:
                reason = (
                    f"Disabled after {consecutive_failures} "
                    f"consecutive failures (threshold: {threshold})"
                )
            await self.db.execute(
                """
                UPDATE jorb_schedule
                SET enabled = false,
                    disabled_reason = $2,
                    updated_at = NOW()
                WHERE id = $1
            """,
                schedule["id"],
                reason,
            )
            SCHEDULES_DISABLED.inc()

            logger.error(
                f"Schedule '{schedule['name']}' disabled: {reason}",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "consecutive_failures": consecutive_failures,
                    "consecutive_job_failures": job_failures,
                    "threshold": threshold,
                },
            )

            return False, reason

        return True, ""


class ScheduleManager:
    """
    The firing side's schedule bookkeeping.

    Handles:
    - Calculating next run times
    - Validating cron expressions
    - Managing schedule state (next_run_at, counters, disable_after_failures)

    Creating, updating and deleting a schedule are operator verbs and live
    on ``AdminAPI`` (``create_schedule`` and its siblings), once: they check
    the priority against the fleet's ceiling and the job_name shape, which
    need the deployment facts that object carries.
    """

    def __init__(self, db: Database):
        """
        Initialize schedule manager.

        Args:
            db: The platform database; a call made inside a firing
                transaction runs in it.
        """
        self.db = db

    @staticmethod
    def calculate_next_run_at(
        cron: str, timezone: str = "UTC", after: datetime | None = None
    ) -> datetime:
        """
        Calculate next run time from cron expression.

        Args:
            cron: Standard cron expression (minute hour day month weekday)
            timezone: Timezone name (default: UTC)
            after: The instant to advance FROM, exclusive. Defaults to this
                process's clock, which is correct only where nothing has
                already judged the schedule against another one.

        **PASS ``after`` FROM THE DATABASE CLOCK ON THE FIRING PATH.**
        Due-ness is decided by ``next_run_at <= NOW()`` -- the DATABASE's now --
        and every advance has to be measured against that same clock or the
        two disagree by the host's skew. A scheduler whose clock lags the
        database by more than the fired job's time-to-claim advances
        ``next_run_at`` to an instant the database ALREADY considers due, fires
        the same tick again on the next poll, and keeps doing it: the per-tick
        ``pending_key`` only collapses duplicates while the earlier job is
        still queued (``jorb_pending_idx`` is partial on ``state='queued'``),
        so an ordinary fast worker re-arms the key by claiming. Reproduced at a
        120s skew: four jobs for one cron tick. One clock domain per decision,
        the rule ``pj.STMTS['now']`` states for durable sleep.

        Returns:
            Next execution time as datetime

        Raises:
            ValueError: If cron expression is invalid
        """
        next_run_at = next_cron_run(cron, timezone, after=after)
        logger.debug(
            f"Calculated next run: {next_run_at} (cron: {cron}, tz: {timezone})"
        )
        return next_run_at

    @staticmethod
    def calculate_next_tick(schedule: dict[str, Any], after: datetime) -> datetime:
        """The next tick of ``schedule``'s own timing strictly after ``after``
        -- its cron expression's (:meth:`calculate_next_run_at`) or its
        interval's, counted from its anchor. The same rule about ``after``:
        the DATABASE clock on the firing path. ValueError when the row names
        no timing that can be evaluated."""
        return schedule_timing(schedule).next_after(after)

    async def set_next_run_at(self, schedule_id: int, next_run_at: datetime) -> None:
        """
        Store a schedule's next_run_at timestamp.

        Takes an already-computed time rather than a cron expression: the
        caller must be able to evaluate the expression BEFORE it starts
        firing the schedule, because a cron/timezone that only fails at this
        point would roll back the whole firing transaction and leave next_run_at
        in the past forever.

        Args:
            schedule_id: Schedule ID
            next_run_at: When the schedule should fire next
        """
        await self.db.execute(
            """
            UPDATE jorb_schedule
            SET next_run_at = $1,
                updated_at = NOW()
            WHERE id = $2
        """,
            next_run_at,
            schedule_id,
        )

        logger.debug(f"Updated schedule {schedule_id} next_run_at to {next_run_at}")

    async def record_execution_success(self, schedule_id: int) -> None:
        """
        Record successful execution (reset consecutive failures).

        Args:
            schedule_id: Schedule ID
        """
        await self.db.execute(
            """
            UPDATE jorb_schedule
            SET run_count = run_count + 1,
                fired_count = fired_count + 1,
                consecutive_failures = 0,
                last_run_at = NOW(),
                last_fired_at = NOW(),
                updated_at = NOW()
            WHERE id = $1
        """,
            schedule_id,
        )

    async def record_execution_failure(self, schedule_id: int) -> None:
        """
        Record failed execution (increment consecutive failures).

        Args:
            schedule_id: Schedule ID
        """
        await self.db.execute(
            """
            UPDATE jorb_schedule
            SET run_count = run_count + 1,
                failed_count = failed_count + 1,
                consecutive_failures = consecutive_failures + 1,
                last_run_at = NOW(),
                last_failed_at = NOW(),
                updated_at = NOW()
            WHERE id = $1
        """,
            schedule_id,
        )

    async def record_execution_skip(self, schedule_id: int, reason: str) -> None:
        """
        Record skipped execution.

        Args:
            schedule_id: Schedule ID
            reason: Why execution was skipped
        """
        await self.db.execute(
            """
            UPDATE jorb_schedule
            SET skipped_count = skipped_count + 1,
                updated_at = NOW()
            WHERE id = $1
        """,
            schedule_id,
        )

    async def disable_unevaluatable(self, schedule_id: int, error: str) -> None:
        """
        Disable a schedule whose cron expression or timezone cannot be
        evaluated (or whose firing the row builder refuses), and count it as
        ONE failure -- the one statement that records the refused firing, so
        a caller must not also record_execution_failure for it. ``error``
        becomes the row's ``disabled_reason``.

        Such a schedule can never get a new next_run_at, so leaving it enabled
        makes it due forever: the scheduler would re-select it on every poll,
        fail on every poll, and record nothing (the failing transaction rolls
        its own bookkeeping back). Disabling it is the only outcome that both
        stops the spin and is visible to an operator.

        Args:
            schedule_id: Schedule ID
            error: Why the schedule cannot be evaluated
        """
        await self.db.execute(
            """
            UPDATE jorb_schedule
            SET enabled = false,
                disabled_reason = $2,
                run_count = run_count + 1,
                failed_count = failed_count + 1,
                consecutive_failures = consecutive_failures + 1,
                last_run_at = NOW(),
                last_failed_at = NOW(),
                updated_at = NOW()
            WHERE id = $1
        """,
            schedule_id,
            error,
        )
        SCHEDULES_DISABLED.inc()

        logger.error(f"Schedule {schedule_id} disabled: {error}")


class Scheduler:
    """
    Main scheduler worker that executes recurring schedules.

    Polls the database every ``scheduler_interval_seconds`` (sooner for a
    tick it knows is due) for due schedules and creates jobs with
    comprehensive safety checks and logging.
    """

    def __init__(
        self,
        db: Database,
        scheduler_interval_seconds: float = DEFAULT_SCHEDULER_INTERVAL_SECONDS,
        priority_ceiling: int | None = None,
        presence: FirerPresence | None = None,
    ):
        """
        Initialize scheduler worker.

        Args:
            db: The platform database every component fires through. The
                caller owns its lifetime; a dropped connection is the
                driver's to replace on the next statement.
            scheduler_interval_seconds: Seconds between passes (default:
                ``DEFAULT_SCHEDULER_INTERVAL_SECONDS``, the embedded
                scheduler's too)
            presence: The firer's mark on its schema, taken at the start of
                every pass (:class:`~hyperdjango.jobs.db.FirerPresence`;
                what ``hyper doctor``'s jobs/housekeeping check reads). The
                long-running firers -- :func:`run_scheduler`, the embedded
                housekeeping -- give one and close it when they stop; a
                one-off firing (``fire_schedule``) gives none.
        """
        self.db = db
        self.presence = presence
        self.scheduler_interval_seconds = scheduler_interval_seconds
        #: The worker fleet's priority ceiling (`hyper jobs worker --priority-ceiling`). Checked at
        #: FIRE time, not only at schedule creation: a schedule mints a job
        #: on every firing, and a job above every worker's ceiling is never
        #: claimed — one bad number becomes an unbounded stream of jobs
        #: nobody runs. A firing above it is SKIPPED (recorded and counted),
        #: never disabled: this ceiling is the fleets THIS scheduler knows
        #: of, and another deployment on the same database may claim higher
        #: (see the module docstring).
        self.priority_ceiling = (
            DEFAULT_PRIORITY_CEILING if priority_ceiling is None else priority_ceiling
        )
        self.safety = ScheduleSafetyManager(db)
        self.manager = ScheduleManager(db)
        self.stop_requested = False
        #: The database clock at which the last pass judged which schedules
        #: were due (read just before it looked); what the next tick is
        #: measured after (:data:`NEXT_TICK_SQL`). None before the first pass.
        self.due_judged_at: datetime | None = None
        # Set by stop(); cuts the poll sleep short so SIGTERM does not have
        # to wait out a whole poll interval before the loop exits.
        self._stop_event = asyncio.Event()

        # Metrics
        self.executions_total = 0
        self.fired_total = 0
        self.failed_total = 0
        self.skipped_total = 0

    async def find_due_schedules(self) -> list[dict[str, Any]]:
        """
        Find all schedules that are due to run.

        Returns:
            List of schedule records
        """
        # Plain read: actual cross-instance mutual exclusion happens in run(),
        # which re-locks each row with FOR UPDATE SKIP LOCKED inside a real
        # transaction. (A lock taken here would be released as soon as this
        # statement's implicit transaction ends, protecting nothing.)
        schedules: list[dict[str, Any]] = await self.db.query("""
            SELECT * FROM jorb_schedule
            WHERE enabled = true
              AND next_run_at <= NOW()
            ORDER BY next_run_at
        """)

        logger.debug(f"Found {len(schedules)} schedules due to run")

        return schedules

    async def create_scheduled_job(
        self,
        schedule: dict[str, Any],
        scheduled_at: datetime,
        jitter_seconds: float = 0,
    ) -> int | None:
        """
        Create job for schedule with pending key.

        Args:
            schedule: Schedule record
            scheduled_at: When job should have run
            jitter_seconds: Load-spreading offset added to the job's run_at
                (jitter is applied to when the job may START, not by sleeping
                the scheduler, so one jittery schedule never stalls the others)

        Returns:
            Job ID if created, None if duplicate

        Raises:
            Exception: If job creation fails
        """
        # Generate pending key to prevent duplicates
        pending_key = f"schedule:{schedule['id']}:{scheduled_at.isoformat()}"

        # Which schedule made this job, and for which of its ticks, are
        # columns (jorb.schedule_id, jorb.scheduled_at); the schedule's name
        # is its own row's.

        # run_at is timestamptz: aware datetimes pass through unchanged
        run_at_time = scheduled_at
        # The data interval this tick closes starts at the previous tick of
        # the same timing: what the job reads as self.run.interval_start.
        interval_start = schedule_timing(schedule).previous_before(scheduled_at)

        if jitter_seconds > 0:
            run_at_time = run_at_time + timedelta(seconds=jitter_seconds)

        try:
            # Nested transaction = savepoint when run() already holds a
            # transaction, so a unique violation here cannot poison the
            # outer transaction's later statements (log_execution etc).
            #
            # THE shared enqueue path — the same row construction and the
            # same INSERT as every client enqueue. The scheduler used to
            # hand-roll its own INSERT, which silently skipped priority
            # validation and every option the row builder handles; a second
            # enqueue path is a second place for the two to disagree.
            args = JobClient.build_enqueue_row(
                schedule["job_name"],
                queue=schedule["queue"],
                priority=schedule["priority"],
                run_at=run_at_time,
                capability=schedule["capability"],
                pending_key=pending_key,
                schedule_id=schedule["id"],
                scheduled_at=scheduled_at,
                interval_start=interval_start,
                job_kwargs=dict(schedule["kwargs"] or {}),
                # The schedule's own tenant, stated on every firing: never
                # whatever tenant the scheduler's thread happens to be in. A
                # row whose tenant columns name no tenant is a ValueError,
                # which disables the schedule (execute_schedule).
                tenant=schedule_tenant(schedule),
                priority_ceiling=self.priority_ceiling,
            )
            sql, params = enqueue_statement(args)
            async with self.db.transaction():
                job_id: int = await self.db.query_val(sql, *params)

            logger.info(
                f"Created job {job_id} for schedule '{schedule['name']}'",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "job_id": job_id,
                    "job_name": schedule["job_name"],
                    "queue": schedule["queue"],
                },
            )

            return job_id

        except IntegrityError as e:
            # Job already created (duplicate prevented by pending key). Only
            # the deadline index's violation is that duplicate: any other
            # constraint refusing the row is an enqueue failure, and the
            # caller counts it as one.
            if not (is_unique_violation(e) and e.constraint_name == PENDING_KEY_INDEX):
                raise
            logger.warning(
                f"Schedule '{schedule['name']}': job already exists (duplicate prevented)",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "pending_key": pending_key,
                },
            )
            return None

    async def create_scheduled_run(
        self,
        schedule: dict[str, Any],
        scheduled_at: datetime,
        jitter_seconds: float = 0,
    ) -> int | None:
        """Start the DAG run a DAG schedule's tick is for: logical instant
        the tick, data interval from the previous tick to it, params the
        schedule's kwargs, every job in the schedule's tenant (and, with
        jitter, not runnable before tick + jitter). The run's id, or None
        when the tick already has one -- another scheduler fired it (one run
        per logical instant: the run's own unique key is the per-tick key).
        """
        run_at = (
            scheduled_at + timedelta(seconds=jitter_seconds)
            if jitter_seconds > 0
            else None
        )
        created = await create_dag_run(
            JobClient(self.db, priority_ceiling=self.priority_ceiling),
            schedule["dag_name"],
            logical_at=scheduled_at,
            interval_start=schedule_timing(schedule).previous_before(scheduled_at),
            interval_end=scheduled_at,
            params=dict(schedule["kwargs"] or {}),
            trigger=DagRunTrigger.SCHEDULE,
            schedule_id=schedule["id"],
            tenant=schedule_tenant(schedule),
            run_at=run_at,
        )
        if not created.created:
            logger.warning(
                f"Schedule '{schedule['name']}': the tick already has run "
                f"{created.dag_id} (duplicate prevented)",
                extra={"schedule_id": schedule["id"], "dag_id": created.dag_id},
            )
            return None
        return created.dag_id

    async def log_execution(
        self,
        schedule: dict[str, Any],
        scheduled_at: datetime,
        result: ScheduleExecutionResult,
    ) -> None:
        """
        Log execution to jorb_schedule_log.

        Args:
            schedule: Schedule record
            scheduled_at: When job should have run
            result: Execution result
        """
        # fired_at on the DATABASE's clock: the clock scheduled_at's ticks
        # and the schedule's last_fired_at are on, and the one the retention
        # sweep judges `fired_at < now() - retention` on.
        await self.db.execute(
            """
            INSERT INTO jorb_schedule_log (
                schedule_id, schedule_name,
                scheduled_at, fired_at,
                result, skip_reason,
                job_id, error_message,
                duration_ms, queue_depth_at_run,
                concurrent_jobs_at_run, jitter_applied_seconds,
                dag_id
            ) VALUES ($1, $2, $3, now(), $4, $5, $6, $7, $8, $9, $10, $11, $12)
        """,
            schedule["id"],
            schedule["name"],
            scheduled_at,
            result.result,
            result.skip_reason,
            result.job_id,
            result.error_message,
            result.duration_ms,
            result.queue_depth,
            result.concurrent_jobs,
            result.jitter_applied,
            result.dag_id,
        )

    async def execute_schedule(
        self,
        schedule: dict[str, Any],
        scheduled_at: datetime | None = None,
        *,
        allow_jitter: bool = True,
    ) -> ScheduleExecutionResult:
        """
        Execute single schedule with all safety checks.

        Args:
            schedule: Schedule record
            scheduled_at: The tick being fired. Defaults to the schedule's
                own ``next_run_at``, the tick it is currently due for; a
                :meth:`backfill_missed_ticks` catch-up passes one of the
                instants the schedule missed instead. Everything else about
                the firing -- every safety check, the shared enqueue path, the
                per-tick pending key -- is identical, deliberately: a
                recovery burst that could route around the safety limits would
                be a way to defeat them by taking the scheduler down.
            allow_jitter: False suppresses jitter. Jitter spreads a thundering
                herd of ON-TIME fires across a window; a backfilled tick is
                already late, so delaying it further buys nothing.

        Returns:
            Execution result
        """
        start_time = time.monotonic()
        if scheduled_at is None:
            scheduled_at = schedule["next_run_at"]

        logger.debug(
            f"Executing schedule '{schedule['name']}'",
            extra={
                "schedule_id": schedule["id"],
                "schedule_name": schedule["name"],
                "scheduled_at": scheduled_at.isoformat(),
            },
        )

        # Safety check 1: disabled after failures in a row
        circuit_ok, circuit_reason = await self.safety.check_disable_after_failures(
            schedule
        )
        if not circuit_ok:
            result = ScheduleExecutionResult(
                result="skipped", skip_reason="disabled_after_failures"
            )
            await self.manager.record_execution_skip(
                schedule["id"], "disabled_after_failures"
            )
            return result

        # Safety check 2: this scheduler's priority ceiling. A skip, never a
        # disable: another fleet on this database may claim above it, and the
        # scheduler that serves it fires the schedule (module docstring).
        if schedule["priority"] > self.priority_ceiling:
            logger.warning(
                f"Schedule '{schedule['name']}' skipped: priority "
                f"{schedule['priority']} is above this scheduler's ceiling "
                f"({self.priority_ceiling}); a scheduler serving a fleet that "
                f"claims it fires it",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "priority": schedule["priority"],
                    "priority_ceiling": self.priority_ceiling,
                },
            )
            await self.manager.record_execution_skip(schedule["id"], "priority_ceiling")
            return ScheduleExecutionResult(
                result="skipped",
                skip_reason="priority_ceiling",
                error_message=(
                    f"priority {schedule['priority']} above this scheduler's "
                    f"ceiling {self.priority_ceiling}"
                ),
            )

        # Safety check 3: Concurrency limit
        fires_dag = schedule["dag_name"] is not None
        concurrency_ok, concurrent_count = await self.safety.check_concurrency(
            schedule["id"], schedule["max_active_runs"], fires_dag=fires_dag
        )
        if not concurrency_ok:
            logger.warning(
                f"Schedule '{schedule['name']}' skipped: max_active_runs limit "
                f"({concurrent_count}/{schedule['max_active_runs']})",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "concurrent_jobs": concurrent_count,
                    "max_active_runs": schedule["max_active_runs"],
                },
            )
            result = ScheduleExecutionResult(
                result="skipped",
                skip_reason="max_active_runs",
                concurrent_jobs=concurrent_count,
            )
            await self.manager.record_execution_skip(schedule["id"], "max_active_runs")
            return result

        # Safety check 4: Backpressure
        backpressure_ok, queue_depth = await self.safety.check_backpressure(
            schedule["queue"], schedule["backpressure_threshold"]
        )
        if not backpressure_ok:
            logger.warning(
                f"Schedule '{schedule['name']}' skipped: backpressure "
                f"(queue depth: {queue_depth}, threshold: {schedule['backpressure_threshold']})",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "queue_depth": queue_depth,
                    "backpressure_threshold": schedule["backpressure_threshold"],
                },
            )
            result = ScheduleExecutionResult(
                result="skipped", skip_reason="backpressure", queue_depth=queue_depth
            )
            await self.manager.record_execution_skip(schedule["id"], "backpressure")
            return result

        # Safety feature 5: Apply jitter as a run_at offset on the created
        # job (never by sleeping here — with N schedules a serial sleep would
        # stall every schedule behind this one).
        jitter = (
            self.safety.calculate_jitter(schedule["jitter_seconds"])
            if allow_jitter
            else 0
        )
        if jitter > 0:
            logger.debug(
                f"Schedule '{schedule['name']}' applying jitter: {jitter}s",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "jitter_seconds": jitter,
                },
            )

        # Create job (or, for a DAG schedule, the run)
        try:
            if fires_dag:
                dag_id = await self.create_scheduled_run(
                    schedule, scheduled_at, jitter_seconds=jitter
                )
                job_id = None
                fired = dag_id
            else:
                dag_id = None
                job_id = await self.create_scheduled_job(
                    schedule, scheduled_at, jitter_seconds=jitter
                )
                fired = job_id

            if fired is not None:
                # Success!
                await self.manager.record_execution_success(schedule["id"])

                duration_ms = int((time.monotonic() - start_time) * 1000)

                logger.info(
                    f"Schedule '{schedule['name']}' executed successfully "
                    f"({'dag_id' if fires_dag else 'job_id'}: {fired})",
                    extra={
                        "schedule_id": schedule["id"],
                        "schedule_name": schedule["name"],
                        "job_id": job_id,
                        "dag_id": dag_id,
                        "duration_ms": duration_ms,
                        "jitter_applied": jitter,
                    },
                )

                return ScheduleExecutionResult(
                    result="fired",
                    job_id=job_id,
                    dag_id=dag_id,
                    jitter_applied=jitter,
                    queue_depth=queue_depth,
                    concurrent_jobs=concurrent_count,
                    duration_ms=duration_ms,
                )
            else:
                # Duplicate (pending key collision). The enqueue ran in its
                # own savepoint, which took the violation back with it, so the
                # firing transaction is intact and the skip is recorded in it.
                await self.manager.record_execution_skip(schedule["id"], "duplicate")

                return ScheduleExecutionResult(
                    result="skipped", skip_reason="duplicate"
                )

        except ValueError as e:
            # The shared row builder refused the firing — an invalid option
            # or tenant on the row (the priority ceiling is checked, and
            # skipped, above). Retrying next poll cannot change the answer,
            # so DISABLE the schedule with the reason (the same treatment an
            # unevaluatable cron gets) instead of minting one failure per
            # poll forever. disable_unevaluatable records this ONE failed
            # firing; recording it here as well counted it twice.
            await self.manager.disable_unevaluatable(schedule["id"], str(e))
            SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_REFUSED)
            duration_ms = int((time.monotonic() - start_time) * 1000)
            logger.error(
                f"Schedule '{schedule['name']}' DISABLED: {e}",
                extra={"schedule_id": schedule["id"], "duration_ms": duration_ms},
            )
            return ScheduleExecutionResult(
                result="failed", error_message=str(e), duration_ms=duration_ms
            )

        except Exception as e:  # blind-except: a firing that raised is recorded as that schedule's failure and logged
            await self.manager.record_execution_failure(schedule["id"])
            SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_FIRING)

            duration_ms = int((time.monotonic() - start_time) * 1000)

            logger.error(
                f"Schedule '{schedule['name']}' failed: {e}",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "error": str(e),
                    "duration_ms": duration_ms,
                },
            )

            return ScheduleExecutionResult(
                result="failed", error_message=str(e), duration_ms=duration_ms
            )

    def record_metrics(self, result: ScheduleExecutionResult) -> None:
        """Count one firing in this worker's own totals.

        A backfilled tick counts exactly like an on-time one: a recovery that
        fired three ticks and dropped seven has to be visible in the numbers
        the process reports, not only in a table somebody has to go and read.
        """
        self.executions_total += 1
        if result.result == "fired":
            self.fired_total += 1
        elif result.result == "failed":
            self.failed_total += 1
        elif result.result == "skipped":
            self.skipped_total += 1
            labels = _SKIP_LABELS.get(result.skip_reason or "")
            if labels is not None:
                SCHEDULE_SKIPS.inc_tuple(labels)

    async def backfill_missed_ticks(
        self, schedule: dict[str, Any], *, until: datetime | None = None
    ) -> None:
        """Fire the recent ticks this schedule missed, up to its own bound.

        ``backfill_limit`` is BOTH the opt-in and the bound, and 0 is the
        default: a scheduler that was down skips the ticks it missed and
        ``next_run_at`` advances from now, which is what this platform has always
        done and what most schedules want (nobody needs last Tuesday's
        report). ``N > 0`` fires the N most RECENT missed ticks -- the freshest
        ones, because the value of a late fire decays -- and records the older
        excess rather than firing it.

        Never more than N + 1 enqueues per recovery, however long the outage:
        the current due tick, which the caller fires, plus at most N. That
        hard ceiling is the whole design. Backfilling without one turns a
        day-long outage of a minutely schedule into 1,440 jobs landing at once
        on a queue that is already behind, which is the failure mode this
        feature exists to make impossible to ask for.

        The dropped ticks are recorded as ONE summary row, not one row apiece:
        a per-second schedule down for a day misses 86,400 ticks, and writing
        that many rows into ``jorb_schedule_log`` to describe an outage is its
        own denial of service. The row carries the count and the window it
        covers, because silence is how unbounded backfill hides -- an operator
        must be able to see exactly what was dropped and decide whether the
        bound was set too low.

        Every backfilled tick goes through :meth:`execute_schedule`, so
        ``max_active_runs`` and ``backpressure_threshold`` refuse it exactly as
        they refuse an on-time fire (each refusal recorded as the skip it is),
        disable_after_failures counts an enqueue failure, and the per-tick
        pending key makes two schedulers recovering at once converge on one
        job per tick. Jitter is not applied -- see :meth:`execute_schedule`.

        THE KEPT TICKS FIRE NEWEST FIRST, and that is not cosmetic. Those
        safety refusals BIND: ``max_active_runs`` defaults to 1, and the
        current due tick the caller just fired already occupies that one slot,
        so at the default a backfill burst is refused from its second fire
        onward. Firing oldest-first spent the budget on the STALEST ticks and
        skipped the freshest -- the exact inversion of the principle this
        feature is built on ("the value of a late fire decays", which is why
        only the newest ``keep`` are collected at all). Newest-first means a
        refusal sacrifices the oldest tick, so whatever DOES get fired is the
        most useful thing available. Sizing rule for an operator who wants the
        whole burst to land: ``max_active_runs >= backfill_limit + 1``
        (the +1 is the due tick), which `schedules add` warns about at creation
        time and docs/RECURRING_SCHEDULER.md spells out.
        """
        limit = schedule["backfill_limit"]
        if limit <= 0:
            return

        # The window is (next_run_at, until]. next_run_at itself is EXCLUDED because
        # it is the tick the schedule is currently due for, which the caller has
        # already fired: a backfill therefore only ever ADDS fires, and raising
        # backfill_limit never moves or removes the fire a schedule was due
        # for. `until` is the DATABASE's clock, handed down by ``run()`` from
        # the same read that anchors the next_run_at advance -- so the backfilled
        # window ends exactly where the next tick begins, and a scheduler host
        # whose clock is skewed cannot open a gap between them (backfilling
        # ticks the advance then skips) or an overlap (backfilling a tick the
        # advance is about to fire). A caller that hands no `until` gets the
        # database's clock read here: the ticks are on it, never on this
        # process's.
        #
        # The schedule's own timing walks the window -- a cron series or an
        # interval's arithmetic (hyperdjango.jobs.timing), the same object the
        # advance asks, so the two cannot disagree about which ticks exist.
        missed = schedule_timing(schedule).missed(
            after=schedule["next_run_at"],
            until=until
            if until is not None
            else await self.db.query_val("SELECT now()"),
            keep=limit,
        )

        # NEWEST FIRST -- see the docstring. missed.kept is ascending because
        # the window is walked forward; the fires are the reverse of it, so a
        # safety refusal costs the OLDEST tick rather than the freshest.
        for tick in reversed(missed.kept):
            result = await self.execute_schedule(schedule, tick, allow_jitter=False)
            # Logged against the tick's SCHEDULED time, never against now:
            # `fired_at` far ahead of `scheduled_at` is the honest and
            # only marker that a fire was a backfill, and rewriting
            # scheduled_at to hide the gap would erase the outage.
            await self.log_execution(schedule, tick, result)
            self.record_metrics(result)

        # THE SUMMARY IS WRITTEN LAST, after the fires it describes. It used to
        # come first, which made a crash mid-burst re-record it on the next
        # recovery pass and inflate skipped_count by the same dropped count again,
        # every time -- a counter that grew with the number of crashes rather
        # than with the number of dropped ticks, which is the one thing it is
        # read for.
        #
        # What makes the move sufficient is the CALL PATH: `run()` drives this
        # whole backfill inside one `self.db.transaction()`, together with
        # the enqueues, their log rows and the `next_run_at` advance. So a crash
        # mid-burst does not leave a partial burst behind to be reconciled --
        # every fire, every log row and this summary roll back as one, and the
        # next pass finds `next_run_at` unmoved and redoes the burst from the same
        # starting point. Written first, this row was the one statement whose
        # effect the recovery pass would then have written TWICE within one
        # consistent history; written last, there is nothing about the
        # abandoned attempt left anywhere for the retry to duplicate.
        if missed.dropped_window is not None:
            oldest, newest = missed.dropped_window
            detail = (
                f"{missed.dropped} older missed tick(s) not backfilled "
                f"(backfill_limit={limit}): "
                f"{oldest.isoformat()} .. {newest.isoformat()}"
            )
            logger.warning(
                f"Schedule '{schedule['name']}': {detail}",
                extra={
                    "schedule_id": schedule["id"],
                    "schedule_name": schedule["name"],
                    "backfill_limit": limit,
                    "dropped_ticks": missed.dropped,
                },
            )
            # One skip, one log row: every skip in the system is 1:1 with a row
            # in jorb_schedule_log, and reconciling skipped_count against that
            # table is how an operator checks the log is not lying. How many
            # ticks this one row stood for is in the row's own detail. Its
            # scheduled_at is the OLDEST dropped tick, so the row sorts into
            # the history where the dropped window begins.
            summary = ScheduleExecutionResult(
                result="skipped",
                skip_reason="backfill_limit",
                error_message=detail,
            )
            await self.manager.record_execution_skip(schedule["id"], "backfill_limit")
            await self.log_execution(schedule, oldest, summary)
            self.record_metrics(summary)

    async def fire_due(self) -> int:
        """One pass: fire every schedule due now, each under its row lock
        (FOR UPDATE SKIP LOCKED, re-checked on the database clock), so any
        number of schedulers -- processes, or an embedded fleet's idle
        workers -- fire each tick once. How many fired. A schedule's failure
        is logged (and counted:
        ``hyperdjango_jobs_schedule_firing_failures_total``) and stops none of
        the others."""
        if self.presence is not None:
            await self.presence.hold()
        # Read BEFORE the due query, so every row due at this instant was
        # also due to it: the next tick is measured after this.
        self.due_judged_at = await self.db.query_val("SELECT now()")
        schedules = await self.find_due_schedules()
        fired = 0
        for schedule in schedules:
            if await self._fire_guarded(schedule["id"], schedule["name"]):
                fired += 1
        await self.top_up_backfills()
        await self.evaluate_automations()
        return fired

    async def evaluate_automations(self) -> int:
        """Evaluate data-aware automation once (``hyperdjango.jobs.automation``:
        assets' ``automation=`` conditions, DAGs' ``on_update``); how many runs
        it started. A failure is logged and counted like a schedule's (``pass``)
        and stops nothing else."""
        try:
            outcome = await evaluate_automations(
                JobClient(self.db, priority_ceiling=self.priority_ceiling)
            )
        # blind-except: an automation evaluation's failure (its consumer's transaction already rolled back) must not stop the scheduler pass; it is logged with its traceback and counted.
        except Exception as e:
            SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_PASS)
            logger.exception(f"Failed to evaluate automation: {e}")
            return 0
        return outcome.runs_started

    async def top_up_backfills(self) -> int:
        """Create the next runs of every running backfill, each up to its
        max_active_runs (``hyperdjango.jobs.backfills``); how many runs. A
        failure is logged and counted like a schedule's (``pass``) and stops
        nothing else."""
        try:
            return await top_up_backfills(
                JobClient(self.db, priority_ceiling=self.priority_ceiling)
            )
        # blind-except: a backfill's failure (its transaction already rolled back) must not stop the scheduler pass; it is logged with its traceback and counted.
        except Exception as e:
            SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_PASS)
            logger.exception(f"Failed to top up backfills: {e}")
            return 0

    async def fire_schedule(self, schedule_id: int) -> bool:
        """Fire ONE schedule if it is due now, exactly as a pass fires it
        (:meth:`fire_due`, the same locked transaction); True when this call
        fired it. Every other due schedule is left to the passes: a caller
        firing one schedule (``JobQueue.fire_schedule``, an operator's "run it
        now") must not fire the rest of the database's against this
        scheduler's ceiling."""
        return await self._fire_guarded(schedule_id, f"#{schedule_id}")

    async def _fire_guarded(self, schedule_id: int, name: str) -> bool:
        """:meth:`_fire_locked` with its failure contained to this schedule
        (its transaction already rolled back), logged and counted."""
        try:
            return await self._fire_locked(schedule_id)
        # blind-except: one schedule's failure (its transaction already rolled back) must not stop the others in this poll from firing; it is logged with its traceback and counted.
        except Exception as e:
            SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_PASS)
            logger.exception(f"Failed to execute schedule '{name}': {e}")
            return False

    async def _fire_locked(self, schedule_id: int) -> bool:
        """Fire schedule ``schedule_id`` in one transaction holding its row
        lock, when it is still enabled and due on the database clock; True
        when it fired (False: another scheduler holds it, it is no longer
        due, or its timing could not be evaluated and it was disabled)."""
        async with self.db.transaction():
            # Re-lock the row inside a real transaction so a
            # concurrent scheduler instance skips it — and
            # re-check due-ness, since another instance may
            # have already advanced next_run_at.
            schedule = await self.db.query_one(
                """
                SELECT * FROM jorb_schedule
                WHERE id = $1
                  AND enabled = true
                  AND next_run_at <= NOW()
                FOR UPDATE SKIP LOCKED
                """,
                schedule_id,
            )
            if schedule is None:
                return False

            # THE DATABASE'S CLOCK, read inside the same
            # transaction that holds the row lock, and the one
            # clock every decision in this block is made
            # against. `next_run_at <= NOW()` above judged
            # due-ness on it; the advance below has to be
            # measured on it too, or a skewed scheduler host
            # advances next_run_at to an instant the database
            # already considers due and re-fires the same tick
            # (see calculate_next_run_at).
            db_now = await self.db.query_val("SELECT now()")

            # Resolve the following fire time BEFORE firing:
            # if the expression is unevaluatable, firing
            # would only be rolled back by the failure to
            # advance next_run_at, and the schedule would spin
            # on every poll forever.
            #
            # GREATEST(db_now, next_run_at): the locked re-check
            # already guarantees next_run_at <= db_now, so this is
            # a no-op that states the invariant -- the advance
            # never goes BACKWARDS past the tick just fired,
            # whatever a future caller does to the guard.
            #
            # Either timing: a cron expression's next fire, or an
            # interval's next tick from its anchor -- the first one
            # AFTER the database clock, so a schedule that missed
            # ticks moves past them rather than firing each in turn
            # (backfill_limit, below, is the only catch-up).
            try:
                next_run_at = self.manager.calculate_next_tick(
                    schedule, after=max(db_now, schedule["next_run_at"])
                )
            except ValueError as e:
                unevaluatable = ScheduleExecutionResult(
                    result="failed", error_message=str(e)
                )
                await self.manager.disable_unevaluatable(schedule["id"], str(e))
                SCHEDULE_FIRING_FAILURES.inc_tuple(SCHEDULE_FAILED_UNEVALUATABLE)
                await self.log_execution(
                    schedule, schedule["next_run_at"], unevaluatable
                )
                self.record_metrics(unevaluatable)
                return False

            # Execute schedule (the tick it is due for)
            result = await self.execute_schedule(schedule)

            # Log execution
            await self.log_execution(schedule, schedule["next_run_at"], result)

            # Update metrics
            self.record_metrics(result)

            # Catch up on the ticks missed while nothing was
            # firing this schedule. A no-op at backfill_limit 0,
            # which is the default and stays the default. Given
            # the same database clock the advance uses, so the
            # backfill window and the next tick cannot overlap
            # or leave a gap between them.
            await self.backfill_missed_ticks(schedule, until=db_now)

            # Update next_run_at
            await self.manager.set_next_run_at(schedule["id"], next_run_at)
        return True

    async def seconds_to_next_tick(self) -> float | None:
        """Seconds until the earliest enabled schedule's next tick after the
        last pass judged what was due, on the database clock
        (:data:`NEXT_TICK_SQL`; 0 for one due since); None when there is
        none. What a loop sleeps on, capped by its poll interval
        (:func:`wake_after`), so a sub-minute schedule fires on its tick."""
        value = await self.db.query_val(NEXT_TICK_SQL, self.due_judged_at)
        return None if value is None else max(0.0, float(value))

    async def run(self) -> None:
        """Main scheduler loop"""
        logger.info(f"Scheduler started (interval: {self.scheduler_interval_seconds}s)")

        while not self.stop_requested:
            try:
                await self.fire_due()

                # Log metrics every 10 iterations
                if self.executions_total % 10 == 0 and self.executions_total > 0:
                    logger.info(
                        f"Scheduler metrics: {self.executions_total} executions "
                        f"({self.fired_total} fired, "
                        f"{self.failed_total} failed, "
                        f"{self.skipped_total} skipped)"
                    )

                # Sleep until the next poll -- or the next tick, when one is
                # due sooner (an interval or six-field schedule under the
                # poll interval).
                await self._sleep(
                    wake_after(
                        self.scheduler_interval_seconds,
                        await self.seconds_to_next_tick(),
                    )
                )

            except OperationalError as e:
                # The database went away (SQLSTATE class 08, a restart, a
                # network partition). A scheduler that stops firing after a
                # database restart has failed at its one job, but there is
                # nothing to rebuild here: the driver replaces a failed
                # connection on the next statement. So wait briefly and poll
                # again, until the database is back or we are told to stop.
                logger.error(
                    f"Scheduler lost its database connection ({e}); retrying in 5s"
                )
                await self._sleep(5)
            # blind-except: the poll loop is the daemon; any other failure is logged with its traceback (and the schema remedy when it is a missing-schema error) and the loop retries rather than dying.
            except Exception as e:
                # The hint is the whole point of logging this every cycle: a
                # transient error and a database with no schema produce the
                # same line otherwise, and only the second one has an answer.
                hint = schema.schema_error_hint(e)
                logger.exception(
                    f"Scheduler main loop error: {e}" + (f". {hint}" if hint else "")
                )
                await self._sleep(10)  # Shorter sleep on error

        logger.info("Scheduler stopped")

    async def _sleep(self, seconds: float) -> None:
        """Wait ``seconds``, or until stop() is called — whichever is first."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)

    def stop(self) -> None:
        """Request graceful shutdown"""
        logger.info("Scheduler stop requested")
        self.stop_requested = True
        self._stop_event.set()


async def run_scheduler(
    url: str | None = None,
    *,
    scheduler_interval_seconds: float = DEFAULT_SCHEDULER_INTERVAL_SECONDS,
    priority_ceiling: int | None = None,
) -> None:
    """Open the database at ``url`` (the jobs database when None) and run a
    Scheduler on it until SIGTERM/SIGINT. The Database is this
    function's: it is disconnected when the worker stops."""
    database = await open_database(url, application_name=SCHEDULER_APPLICATION_NAME)
    presence = FirerPresence(
        database.url, database.search_path, SCHEDULER_APPLICATION_NAME
    )
    worker = Scheduler(
        database,
        scheduler_interval_seconds=scheduler_interval_seconds,
        priority_ceiling=priority_ceiling,
        presence=presence,
    )

    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop)

    try:
        await worker.run()
    finally:
        await presence.close()
        await database.disconnect()


@command(name=f"{GROUP} scheduler")
async def scheduler_command(
    options: JobsOptions,
    settings: Annotated[
        SchedulerSettings,
        Configured(
            env_prefix="JOBS_SCHEDULER",
            table="scheduler",
            default_file=DEFAULT_CONFIG_PATH,
        ),
    ],
) -> int:
    """Run the recurring (cron) schedule executor.

    Polls jorb_schedule for due schedules and enqueues their jobs.
    Safe to run multiple instances: schedules are row-locked while
    being fired and duplicate jobs are prevented by pending keys.

    Every setting is a field of :class:`~hyperdjango.jobs.config.
    SchedulerSettings`: the ``[scheduler]`` table of the deployment's
    jobs.toml (``-c``), a ``JOBS_SCHEDULER_<FIELD>`` variable, or the flag of
    the same name, flags over variables over the file; ``--print-config``
    prints what this run would use. An unset ``priority_ceiling`` is the
    deployment's."""
    # A file named with -c must exist; without one, the default path when it
    # exists, else the JOBS_* environment and the defaults. The loader
    # refuses a retired [web_listen] table, a [db_params] key the driver
    # cannot honour, an unknown key and a misplaced one by name.
    try:
        cfg = load_deployment_config(options.config_path, named=options.config_named)
    except ConfigError as e:
        echo(f"Error: {e}", err=True)
        return 1

    # Ask the question every poll is about to ask, once, before the loop --
    # the same startup precondition the worker and the monitor answer with
    # exit code 2, and the same failure without it: against a schema-less
    # database this daemon polls forever, logging one failure per cycle, while
    # every health check reports a healthy scheduler and no schedule ever
    # fires.
    url = options.jobs_database_url(cfg)
    problem = await schema.preflight_problem(url)
    if problem is not None:
        echo(problem, err=True)
        return 2

    await run_scheduler(
        url,
        scheduler_interval_seconds=settings.scheduler_interval_seconds,
        priority_ceiling=settings.ceiling(cfg),
    )
    return 0
