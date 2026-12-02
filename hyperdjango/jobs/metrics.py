"""The job engine's Prometheus series, as the platform's scrape-time collectors.

Every ``hyperdjango_jobs_*`` series is a QUERY over the job tables (but the
in-process counters declared first below), so each one is a
:class:`hyperdjango.telemetry.Collector`: a typed async function over a
``Database`` that returns :class:`~hyperdjango.telemetry.MetricFamily`
values, evaluated when ``/metrics`` is scraped, cached for its ttl, shared
by concurrent scrapes (single flight), bounded by its timeout and isolated
from the others -- a collector whose query fails contributes no series to
that scrape, and every other series is still served. The platform renders
the exposition; nothing here formats Prometheus text.

The collectors are grouped by what their statements cost, and each group's
:class:`CollectorBudget` is the database's protection from the scrape:

Every name is ``hyperdjango_jobs_<noun>_<unit>`` (the platform's
``hyperdjango_<subsystem>_*`` rule); the table names the series without that
prefix, and a collector carries the prefix too.

==================================  ===================================  =====  =======
collector                           series                               ttl    timeout
==================================  ===================================  =====  =======
``hyperdjango_jobs_live_work``      by_state, backlog_depth,             5 s    5 s
                                    backlog_oldest_age_seconds,
                                    inflight, stuck,
                                    inflight_oldest_age_seconds
``hyperdjango_jobs_window``         terminal_recent, started_recent,     10 s   10 s
                                    duration_seconds, throughput /
                                    arrival / retry attempts /
                                    dead-lettered rates
``hyperdjango_jobs_fleet``          enqueued_total, queue_paused,        5 s    5 s
                                    workers_live, workers_not_claiming,
                                    worker_job_threads_abandoned_max,
                                    notify_queue_usage_ratio,
                                    circuits_open, circuit_probes_total
``hyperdjango_jobs_unclaimable``    unclaimable                          15 s   10 s
``hyperdjango_jobs_footprint``      table_* (bytes, tuples, dead ratio)  60 s   10 s
==================================  ===================================  =====  =======

Live work is bounded by what is in flight, the window by what happened in
:data:`PROM_RATE_WINDOW_SECONDS`, the fleet by the number of worker
processes; the unclaimable sweep is three index-bounded LATERAL arms per
queue-with-workers, and the footprint reads the catalog's size functions,
which stat every relation file -- it changes slowly and is cached longest.
Each collector runs its statements in ONE transaction whose
``statement_timeout`` is the collector's timeout, so a statement the scrape
gave up on is cancelled by the server too, not left running.

The readers below are also what ``/api/stats`` and ``hyper jobs stats``
read through (:meth:`hyperdjango.jobs.admin_api.AdminAPI.get_stats` and the level
methods beside it), so the scrape and the dashboard cannot disagree about a
number they share.

Registration binds the collectors to the ``Database`` the serving process
owns: :func:`register_jobs_collectors` once where that process starts
(the front's startup hook, :func:`hyperdjango.jobs.front.install_front`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from hyperdjango.database import Database
from hyperdjango.telemetry import (
    Collector,
    MetricFamily,
    Sample,
    register_collector,
    unregister_collector,
)
from hyperdjango.telemetry import metrics as _tel_metrics
lazy from hyperdjango.jobs.admin_api import AdminAPI

from . import db
from .lifecycle import IN_FLIGHT_STATES_SQL, TERMINAL_STATES_SQL

#: Enqueues refused by a queue's per-owner pending limit, by queue -- the one
#: jobs series counted IN PROCESS rather than queried: a refusal writes
#: nothing (that is the guarantee), so there is no row a scrape could count.
#: Bumped by the client that was refused; each process exposes its own.
OWNER_LIMIT_REFUSALS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_owner_limit_refusals_total",
    "Enqueues refused because they would take an owner past its queue's "
    "max_pending_per_owner, by queue. Nothing was written for any of them; "
    "the caller got OwnerLimitExceeded.",
    label_names=("queue",),
)

#: Owned enqueues refused because the owner's admission lock was held past the
#: client's owner_admission_timeout_seconds, by queue -- in process for the same reason
#: as the refusals above. Rising: a caller holds a transaction open across an
#: owned enqueue for longer than its peers will wait.
OWNER_ADMISSION_TIMEOUTS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_owner_admission_timeouts_total",
    "Owned enqueues refused because another enqueue for the same owner held "
    "the owner's admission lock (its transaction still open) past the "
    "client's owner_admission_timeout_seconds, by queue. Nothing was written; the "
    "caller got OwnerAdmissionTimeout.",
    label_names=("queue",),
)

#: A lifecycle hook (Job.on_success / on_retry / on_failure) that raised or
#: ran past its Job.hook_timeout_seconds, by hook -- in process: the worker that ran
#: it counts it, and the job's recorded outcome is untouched.
JOB_HOOK_ERRORS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_hook_errors_total",
    "Job lifecycle hooks (on_success, on_retry, on_failure) that raised or ran "
    "past Job.hook_timeout_seconds, by hook. The job's outcome was already recorded "
    "and is unchanged; the error is in the worker's log.",
    label_names=("hook",),
)

#: Jobs taken for an attempt, by how -- in process, counted where the taking
#: happens. ``fresh``: a worker's claim returned the job (bumped by the worker,
#: once per job claimed). ``reclaimed``: the monitor took an in-flight job back
#: from a worker that was lost -- its heartbeat lapsed, or its claim was
#: stranded in 'claimed' -- and requeued it for a fresh claim, or dead-lettered
#: it when it was running and is not idempotent (bumped by the monitor's
#: sweeps, ``monitor.sweep_dead_workers`` / ``sweep_stuck_claims``). A
#: reclaim means a worker was lost mid-job: alert on any increase.
#: ``released``: a LIVE worker put back a claim of its own that it never ran,
#: because the claim's answer was lost with its database connection (a
#: restart, a failover), at its next poll (``Worker._release_lost_claims``).
#: No worker was lost and nothing ran twice: it moves with every database
#: restart and is not an alert.
JOBS_CLAIMED: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_claimed_total",
    "Jobs taken for an attempt, by how: fresh is a worker's claim, reclaimed "
    "is an in-flight job the monitor took back from a lost worker (heartbeat "
    "lapsed, or the claim stranded) -- requeued, or dead-lettered when it was "
    "running and is not idempotent; released is a claim a live worker put "
    "back because its answer was lost with the database connection.",
    label_names=("how",),
)

#: Attempts by the outcome recorded for them -- in process, counted by whoever
#: recorded it: the worker (finished, retried, dead_lettered, cancelled) and the monitor
#: (a timed-out attempt retried or dead-lettered, a lost worker's non-idempotent
#: run dead-lettered). Only outcomes that LANDED: an epoch-fenced write that
#: the row refused is counted in ATTEMPTS_SUPERSEDED instead.
JOB_ATTEMPTS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_attempts_total",
    "Job attempts by recorded outcome, the state the attempt left the job "
    "in: finished, retried (requeued with backoff), dead_lettered, "
    "cancelled or skipped (a sensor that timed out with on_timeout=skip).",
    label_names=("outcome",),
)

#: Attempts whose outcome the worker could not record because the job had been
#: taken from it while it ran -- the monitor reclaimed it (the worker was
#: declared lost: a partition, a stall past the liveness grace), it timed out
#: and the monitor retried or dead-lettered it, or an operator requeued it.
#: The epoch fence refused the write; the attempt's work may have been done
#: and is done again by whoever holds the job now. In process, by the worker.
ATTEMPTS_SUPERSEDED: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_attempts_superseded_total",
    "Attempts whose outcome the worker could not record because the job was "
    "taken from it mid-run (reclaimed by the monitor, timed out, or requeued "
    "by an operator); the epoch fence discarded it.",
)

#: Monitor sweeps that raised, by sweep -- in process, by the monitor running
#: it (``hyper jobs monitor`` or an embedded fleet's housekeeping thread). A
#: sweep's failure is contained to it (the others in the cycle still run) and
#: logged with its traceback; this is the series an alert reads, because a
#: sweep failing every cycle -- timeouts not enforced, a dead worker's jobs
#: never recovered -- is otherwise only a log line repeating. ``sweep`` is
#: one of the monitor's fixed sweep names (``timed_out_jobs``,
#: ``dead_workers``, ``stuck_claims``, ``expired_jobs``, ...).
MONITOR_SWEEP_FAILURES: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_monitor_sweep_failures_total",
    "Monitor sweeps that raised, by sweep. Each failure is contained to its "
    "sweep and logged with its traceback; a sweep failing every cycle means "
    "what it enforces (timeouts, dead-worker recovery, retention) is not "
    "happening.",
    label_names=("sweep",),
)

#: Housekeeping passes that did not succeed, by pass -- in process, by the
#: embedded housekeeping thread (``hyperdjango.jobs.housekeeping``):
#: ``connect`` (its database did not answer; it retries), ``scheduler`` (a
#: scheduler pass raised) or ``monitor`` (a monitor cycle in which at least
#: one sweep failed). The thread's readiness goes false once no pass of a
#: kind it runs has succeeded for a while; this says how often they fail.
HOUSEKEEPING_PASS_FAILURES: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_housekeeping_pass_failures_total",
    "Embedded housekeeping passes that did not succeed, by pass: connect (the "
    "database did not answer), scheduler (a scheduler pass raised), monitor (a "
    "cycle with a failed sweep).",
    label_names=("pass",),
)

#: Schedule firings that failed, by reason -- in process, by the scheduler
#: that fired: ``firing`` (the enqueue raised; counts toward the schedule's
#: disable_after_failures), ``refused`` (the row builder refused the row --
#: the schedule is disabled), ``unevaluatable`` (its timing cannot be
#: evaluated -- disabled), ``pass`` (the firing's transaction itself raised
#: and rolled back; the schedule is retried next pass).
SCHEDULE_FIRING_FAILURES: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_schedule_firing_failures_total",
    "Schedule firings that failed, by reason: firing (the enqueue raised), "
    "refused (the row was refused; schedule disabled), unevaluatable (its "
    "timing cannot be evaluated; disabled), pass (the firing transaction "
    "raised and rolled back).",
    label_names=("reason",),
)

#: Schedule firings skipped, by reason -- in process, by the scheduler:
#: ``max_active_runs``, ``backpressure``, ``duplicate`` (another scheduler
#: fired the tick), ``priority_ceiling`` (above THIS scheduler's ceiling: a
#: scheduler serving a fleet that claims it fires it), ``backfill_limit``
#: (older missed ticks dropped). Each is a row in jorb_schedule_log too.
SCHEDULE_SKIPS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_schedule_skips_total",
    "Schedule firings skipped, by reason: max_active_runs, backpressure, "
    "duplicate, priority_ceiling (above this scheduler's ceiling), "
    "backfill_limit.",
    label_names=("reason",),
)

#: Schedules the engine disabled -- disable_after_failures reached, a firing
#: refused, a timing that cannot be evaluated -- in process, by the
#: scheduler that disabled it. The row's ``disabled_reason`` says why, and
#: ``hyper jobs doctor``'s schedules check names every such schedule.
SCHEDULES_DISABLED: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_schedules_disabled_total",
    "Schedules the engine disabled (disable_after_failures reached, a refused "
    "firing, an unevaluatable timing); jorb_schedule.disabled_reason says why.",
)

#: Fleet workers that died while serving, by isolation -- in process, by the
#: fleet holding them: ``threads`` (a worker thread whose loop raised; it is
#: not restarted, and the fleet's readiness goes false) or ``processes`` (a
#: worker process that exited or could not start; restarted with backoff).
#: The job a dead worker was running is the monitor's to recover.
FLEET_WORKER_DEATHS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_fleet_worker_deaths_total",
    "Fleet workers that died while serving, by isolation: threads (not "
    "restarted; readiness goes false) or processes (restarted with backoff).",
    label_names=("isolation",),
)

#: Worker processes a process fleet restarted after a death -- in process,
#: by the supervising fleet. Rising with deaths: a crash loop, paced by the
#: restart backoff.
FLEET_WORKER_RESTARTS: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_fleet_worker_restarts_total",
    "Worker processes a process fleet started again after one died.",
)

#: Declared DAG runs created, by what created them -- in process, by the
#: process that created the run: ``manual`` (a trigger), ``schedule`` (a tick
#: of a DAG schedule), ``backfill`` (a backfill's top-up). A trigger answered
#: by the run that already existed for its logical instant counts nothing.
#: Per-DAG numbers are the admin API's (``dags list``), never a label.
DAG_RUNS_CREATED: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_dag_runs_created_total",
    "DAG runs created -- a declared DAG's, and an asset selection's "
    "materialization runs -- by trigger: manual, schedule, backfill, automation, "
    "parent.",
    label_names=("trigger",),
)

#: Gates the monitor's level sweep opened that no edge had: ``admitted`` (a
#: queued run its DAG had room for) and ``released`` (a run whose waiting job
#: had every upstream finished). The edge -- the trigger on the transition
#: that made room -- opens nearly all of them; a count that keeps rising
#: means edges are being lost, and the sweep's interval is the latency they
#: cost.
DAG_SWEEP_REPAIRS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_dag_sweep_repairs_total",
    "DAG run gates the monitor's level sweep opened: admitted (a queued run "
    "with room), released (a waiting job with every upstream finished).",
    label_names=("kind",),
)

#: SLA misses recorded (``jorb_sla_miss``), by DAG: a run -- or a node of it
#: -- not finished by its SLA instant, counted once, by the jobs.sla deadline
#: that judged it (``hyperdjango.jobs.run_policies``), in the process that
#: fired it. The label is the DAG's declared name, so its values are bounded by
#: the DAGs declared in code; the misses themselves are the admin API's
#: (``hyper jobs dags sla-misses``).
SLA_MISSED: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_sla_missed_total",
    "DAG runs and nodes that missed their SLA (not finished by the SLA instant), "
    "by DAG.",
    label_names=("dag",),
)

#: DAG runs failed by their run timeout (``jorb_time_out_dag_run``), counted
#: by the jobs.run_timeout deadline that did it.
DAG_RUNS_TIMED_OUT: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_dag_runs_timed_out_total",
    "DAG runs failed by their run timeout, their live jobs cancelled.",
)

#: Asset events recorded (``jorb_asset_event``), by kind: ``materialization``
#: (a materializer's or an outlet job's success, in the process whose worker
#: finished it) and ``observation`` (reported through the admin API). Per-asset
#: numbers are the admin API's (``hyper jobs assets list``), never a label.
ASSET_EVENTS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_asset_events_total",
    "Asset events recorded, by kind: materialization, observation.",
    label_names=("kind",),
)

#: Asset check answers recorded (``jorb_asset_check_result``), by outcome:
#: ``passed``, ``failed`` (a non-blocking check's failure: recorded, nothing
#: held) and ``blocked`` (a BLOCKING check's failure: the materialization is
#: held from its downstream and from automation until a re-run passes).
ASSET_CHECKS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_asset_checks_total",
    "Asset check answers, by outcome: passed, failed (non-blocking), blocked "
    "(a blocking check failed: its asset's downstream is held).",
    label_names=("outcome",),
)

#: Freshness misses recorded (``jorb_asset_freshness_miss``): an asset not
#: materialized within its ``Freshness(max_lag_seconds=)``, counted once per
#: lateness by the jobs.asset_freshness deadline that judged it.
FRESHNESS_MISSED: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_asset_freshness_missed_total",
    "Assets not materialized within their freshness policy's max lag, once per "
    "lateness.",
)

#: Automation decisions recorded (``jorb_automation_decision``), by condition
#: (``eager``, ``on_cron``, ``missing``, ``on_update``) and whether a run was
#: started (``fired``: ``yes`` / ``no``): each decided once, by the scheduler
#: pass that recorded it.
AUTOMATION_DECISIONS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_automation_decisions_total",
    "Automation decisions, by condition (eager, on_cron, missing, on_update) and "
    "whether a run was started (fired: yes, no).",
    label_names=("condition", "fired"),
)

#: An operator's acts on DAG runs and jobs (``hyperdjango.jobs.operating``),
#: by verb: ``clear`` (nodes put back through their run's gate), ``rerun``
#: (a whole run cleared), ``mark`` (an outcome set by hand), ``cancel_run``.
#: Who acted and why is the jobs' history (``jorb_history.actor_id`` / ``actor_via``); this says
#: how often runs are being operated by hand.
OPERATOR_ACTIONS: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_operator_actions_total",
    "Operator acts on DAG runs and jobs, by action: clear, rerun, mark, cancel_run.",
    label_names=("action",),
)

#: Lines a job logged past its attempt's JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT,
#: dropped (the oldest first) by the worker that buffered them
#: (``hyperdjango.jobs.attempt_logs``).
ATTEMPT_LOG_LINES_DROPPED: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_attempt_log_lines_dropped_total",
    "Lines a job logged past its attempt's line cap, the oldest dropped.",
)

#: Writes of an attempt's buffered lines to jorb_log that raised (the
#: database refused or was unreachable): those lines are lost, the job is
#: not. Each is logged once by the worker.
ATTEMPT_LOG_WRITE_FAILURES: Final = _tel_metrics.Counter(
    "hyperdjango_jobs_attempt_log_write_failures_total",
    "Writes of an attempt's buffered log lines that failed; those lines are lost.",
)

#: Parked waits the monitor's sweep woke: ``timeout`` (the wait's timeout
#: passed -- routine) and ``missed`` (what it waited on was there and no
#: writer had woken it -- a row parked outside the park and wake statements,
#: since the park/wake lock makes every writer's wake complete).
PARKED_WAKES: Final = _tel_metrics.CounterVec(
    "hyperdjango_jobs_parked_sweep_wakes_total",
    "Parked waits the monitor's sweep woke: timeout (its timeout passed), "
    "missed (answered with no writer's wake).",
    label_names=("kind",),
)

#: The label tuples the counters above are bumped with, built once.
PARKED_WAKE_TIMEOUT: Final = ("timeout",)
PARKED_WAKE_MISSED: Final = ("missed",)
DAG_SWEEP_ADMITTED: Final = ("admitted",)
DAG_SWEEP_RELEASED: Final = ("released",)
SCHEDULE_FAILED_FIRING: Final = ("firing",)
SCHEDULE_FAILED_REFUSED: Final = ("refused",)
SCHEDULE_FAILED_UNEVALUATABLE: Final = ("unevaluatable",)
SCHEDULE_FAILED_PASS: Final = ("pass",)
SCHEDULE_SKIP_MAX_ACTIVE_RUNS: Final = ("max_active_runs",)
SCHEDULE_SKIP_BACKPRESSURE: Final = ("backpressure",)
SCHEDULE_SKIP_DUPLICATE: Final = ("duplicate",)
SCHEDULE_SKIP_PRIORITY_CEILING: Final = ("priority_ceiling",)
SCHEDULE_SKIP_BACKFILL_LIMIT: Final = ("backfill_limit",)
HOUSEKEEPING_FAILED_CONNECT: Final = ("connect",)
HOUSEKEEPING_FAILED_SCHEDULER: Final = ("scheduler",)
HOUSEKEEPING_FAILED_MONITOR: Final = ("monitor",)
FLEET_DIED_THREAD: Final = ("threads",)
FLEET_DIED_PROCESS: Final = ("processes",)
CLAIM_FRESH: Final = ("fresh",)
CLAIM_RECLAIMED: Final = ("reclaimed",)
CLAIM_RELEASED: Final = ("released",)
ATTEMPT_FINISHED: Final = ("finished",)
ATTEMPT_RETRIED: Final = ("retried",)
ATTEMPT_DEAD_LETTERED: Final = ("dead_lettered",)
ATTEMPT_CANCELLED: Final = ("cancelled",)
ATTEMPT_SKIPPED: Final = ("skipped",)

#: The Content-Type) of the exposition every ``/metrics`` route serves.
PROMETHEUS_CONTENT_TYPE: Final = "text/plain; version=0.0.4; charset=utf-8"

# Window the Prometheus scrape computes its rates over. Short on purpose:
# rates exist to show a fleet falling behind, and a wide window averages the
# incident away -- five minutes surfaces it within a scrape or two while
# still smoothing the per-second jitter of an individual worker.
PROM_RATE_WINDOW_SECONDS: Final = 300

# Jobs in flight this long without a state change are reported separately from
# "busy": at 278 jobs/sec a worker that has held one job for five minutes is
# not slow, it is wedged.
DEFAULT_STUCK_AFTER_SECONDS: Final = 300.0

# Tables whose footprint an operator has to watch: jorb is the hot table,
# jorb_history is the biggest (one row per transition), jorb_step is written
# once per DXE checkpoint, jorb_stream once per streamed VALUE and jorb_log once
# per line a job logs (capped per attempt) -- the two
# child tables whose size an application can drive without adding jobs.
FOOTPRINT_TABLES: Final = (
    "jorb",
    "jorb_history",
    "jorb_log",
    "jorb_step",
    "jorb_stream",
)

#: The quantiles ``hyperdjango_jobs_duration_seconds`` reports, in the order
#: :data:`PROM_SQL_DURATION_QUANTILES` returns them.
DURATION_QUANTILES: Final = ("0.5", "0.9", "0.99")

# =============================================================================
# The statements the scrape issues against the job tables.
#
# They are constants rather than string literals inside the readers for one
# reason: pyjobby_tests/test_metrics_scrape_cost.py EXPLAINs these exact
# strings, so the plan it certifies is the plan a real scrape gets. A copy of
# the SQL living in a test drifts the first time someone edits a reader, and
# the way this endpoint fails is precisely by staying correct while getting
# slower.
#
# The rule every statement here obeys: its cost must depend on how much work
# is in flight or how much happened in the window -- never on how many jobs
# the installation has run since it was built. At a million jobs an hour with
# 30-day retention, "count everything" is hundreds of millions of rows, and
# Prometheus asks every 15 seconds.
# =============================================================================

# Live states only, and deliberately so: `queued`, `claimed`, `running` and
# `waiting` are all bounded by work in progress however big the table gets,
# while the terminal states are bounded by nothing at all.
#
# Written as a union rather than `state IN (...)` because a single predicate
# spanning four states matches none of the partial indexes and collapses
# straight back into a sequential scan. Each arm is its own index:
# jorb_claim_idx (index-only: queue is its leading column), jorb_inflight_idx,
# and jorb_waitfor_*_idx.
#
# WHY THE QUEUED ARM IS SPLIT IN TWO. A bare `state = 'queued'` predicate
# gives the planner a FILTER but no index CONDITION, so whether it is
# answered index-only or by reading the heap depends on the visibility map,
# which depends on when autovacuum last ran. That is not a plan, it is a coin
# flip, and it flipped: the same statement measured as an index-only scan on
# one run and as a full sequential scan of jorb on the next. Splitting on
# `run_at <= now()` gives BOTH halves a real index condition against
# jorb_claim_idx (queue, priority, run_at), so neither half can degrade.
#
# The split is also the more useful question, and it is exactly the one
# live_feed.SNAPSHOT_SQL's first two arms already ask -- same
# predicates, same emitted state names, so the dashboard and the scrape
# cannot disagree about what "queued" means:
#
#   state="queued"     claimable RIGHT NOW. The number an operator pages on.
#   state="scheduled"  deliberately parked in the future (retry backoff,
#                      enqueue-at). Not a backlog, and not counted as one.
#
# db.QUEUE_STATS_SQL is the semantic contract for those names and for the
# windowed terminal counts below; these strings stay separate only because
# their plans are pinned per scrape arm.
PROM_SQL_LIVE_STATES: Final = f"""
    SELECT queue, 'queued' AS state, COUNT(*) AS n
      FROM jorb WHERE state = 'queued' AND run_at <= now() GROUP BY queue
    UNION ALL
    SELECT queue, 'scheduled', COUNT(*)
      FROM jorb WHERE state = 'queued' AND run_at > now() GROUP BY queue
    UNION ALL
    SELECT queue, state::text, COUNT(*)
      FROM jorb WHERE state IN ({IN_FLIGHT_STATES_SQL})
     GROUP BY queue, state
    UNION ALL
    SELECT queue, 'waiting', COUNT(*)
      FROM jorb WHERE state = 'waiting' GROUP BY queue
     ORDER BY 1, 2
"""

# Terminal outcomes, over the window instead of over all of history. The
# predicate is written as COALESCE(finished, updated_at) because that is the
# expression `jorb_retention_idx` is built on -- for a job that reached a
# terminal state the two are the same instant, and matching the index
# expression is what keeps this off the heap of every job ever run.
PROM_SQL_TERMINAL_RECENT: Final = f"""
    SELECT queue, state::text AS state, COUNT(*) AS n
      FROM jorb
     WHERE state IN ({TERMINAL_STATES_SQL})
       AND COALESCE(finished_at, updated_at) >= now() - $1::interval
     GROUP BY queue, state
     ORDER BY queue, state
"""

# Attempt starts, from `jorb.started` (written by the claimed -> running
# transition) rather than from the matching jorb_history rows: history has no
# index on time, so a window over it is a scan of the largest table in the
# system. Rides jorb_started_idx.
PROM_SQL_STARTED_RECENT: Final = """
    SELECT queue, COUNT(*) AS n
      FROM jorb
     WHERE started_at IS NOT NULL AND started_at >= now() - $1::interval
     GROUP BY queue
     ORDER BY queue
"""

# Duration quantiles. Same COALESCE(finished, updated_at) predicate for the same
# reason -- filtering on bare `finished` matches no index, because the one
# that exists is on the expression.
# No `started IS NOT NULL`: percentile_cont ignores NULL inputs, and a job
# that never started has a NULL duration, so the predicate changed no answer
# -- but it implies jorb_started_idx's partial predicate, and that index hands
# rows over in `queue` order, so the planner walked every started job in the
# table (the whole history, ~20K buffers at the plan tests' seed) to save the
# GROUP BY a sort of the window's few rows. Without it, the window over
# jorb_finished_retention_idx is the plan.
PROM_SQL_DURATION_QUANTILES: Final = """
    SELECT queue,
           percentile_cont(ARRAY[0.5, 0.9, 0.99]) WITHIN GROUP (
               ORDER BY EXTRACT(EPOCH FROM (finished_at - started_at))
           ) AS quantiles
      FROM jorb
     WHERE state = 'finished'
       AND COALESCE(finished_at, updated_at) >= now() - $1::interval
     GROUP BY queue
     ORDER BY queue
"""

# The one true cumulative counter on this endpoint, and the only O(1) source
# for one that exists without a schema change.
#
# A Prometheus counter promises it never decreases, and every rate() in every
# dashboard is built on that promise. Counting rows cannot keep it: retention
# deletes the rows, the recount drops, and rate() reads the drop as a counter
# reset and loses the window's traffic. A sequence is immune -- deleting rows
# does not un-issue their ids.
PROM_SQL_ENQUEUED_TOTAL: Final = """
    SELECT COALESCE(
        pg_sequence_last_value(pg_get_serial_sequence('jorb', 'id')), 0
    ) AS n
"""

PROM_SQL_QUEUE_PAUSED: Final = "SELECT name, paused FROM jorb_queue ORDER BY name"

# Every circuit breaker row: bounded by the (queue, job_name) pairs that have
# failed on a breaker queue, never by jobs. Scraped whole (one row per pair) for
# two series: which circuits are not closed, and how many probes each took.
PROM_SQL_CIRCUITS: Final = (
    "SELECT queue, job_name, state, probes_taken FROM jorb_circuit "
    "ORDER BY queue, job_name"
)

# Liveness judged by THE threshold, BOUND ($1 seconds) rather than
# interpolated: it is the deployment's `liveness_grace_seconds`, not a
# constant, and a literal baked in at import cannot be the value the
# collectors were registered with. A literal here drifted from the monitor's
# flag once already and called live workers dead.
#
# Binding is safe for the plan, unlike the partial-index predicates elsewhere
# in this file: `jorb_worker_live_idx` is PARTIAL on `shutdown_at IS NULL` --
# spelled out below, as it must be -- and ordered on `last_seen_at`, so the
# threshold is a range CONDITION on the index key, which a parameter serves
# exactly as well as a constant.
PROM_SQL_WORKERS_LIVE: Final = """
    SELECT COUNT(*) FROM jorb_worker
     WHERE shutdown_at IS NULL
       AND last_seen_at > now() - make_interval(secs => $1)
"""

# Saturation of the worker fleet's job-thread pools. `jorb_worker` has one row
# per worker process, so this is bounded by the size of the fleet at any table
# size, and the live predicate is the one `jorb_worker_live_idx` is built for.
# No job rows are read.
JOB_THREADS_SQL: Final = """
    SELECT COUNT(*)                                    AS workers,
           COUNT(*) FILTER (
               WHERE job_threads_abandoned >= job_threads
           )                                           AS not_claiming,
           COALESCE(SUM(job_threads_abandoned), 0)     AS abandoned,
           COALESCE(MAX(job_threads_abandoned), 0)     AS max_abandoned
    FROM jorb_worker
    WHERE shutdown_at IS NULL
      AND last_seen_at > now() - make_interval(secs => $1)
      AND job_threads > 0
"""

# Catalog and statistics views only (`pg_stat_user_tables`,
# `pg_total_relation_size`): no job rows are read at any table size. Scoped
# to the schema the job tables resolve in (`current_schema()`): a database
# holding several job engine schemas -- a test run, a schema per tenant -- has
# one `jorb` per schema, and an unscoped read reported whichever came last.
FOOTPRINT_SQL: Final = """
    SELECT relname::text                     AS table_name,
           pg_total_relation_size(relid)     AS total_bytes,
           pg_table_size(relid)              AS table_bytes,
           pg_indexes_size(relid)            AS index_bytes,
           n_live_tup                        AS live_tuples,
           n_dead_tup                        AS dead_tuples,
           last_autovacuum,
           last_autoanalyze
    FROM pg_stat_user_tables
    WHERE relname = ANY($1::text[])
      AND schemaname = current_schema()
    ORDER BY relname
"""

NOTIFY_QUEUE_USAGE_SQL: Final = "SELECT pg_notification_queue_usage()"


def per_second(count: int, window_seconds: float) -> float:
    """Per-second rate, comparable across window sizes.

    A zero-length window (`since` == now) has no rate to report -- returning
    0.0 beats dividing by ~0 and publishing a meaningless spike.
    """
    if window_seconds <= 0:
        return 0.0
    return count / window_seconds


# =============================================================================
# The readings: one frozen record per statement's row shape
# =============================================================================


@dataclass(frozen=True, slots=True)
class QueueStateCount:
    """Jobs on one queue in one (live or terminal) state."""

    queue: str
    state: str
    count: int


@dataclass(frozen=True, slots=True)
class QueueCount:
    """A count of jobs on one queue."""

    queue: str
    count: int


@dataclass(frozen=True, slots=True)
class QueueDurations:
    """Duration quantiles of one queue's finished jobs, in the order of
    :data:`DURATION_QUANTILES`; ``None`` where the window holds no duration."""

    queue: str
    quantiles: tuple[float | None, ...]


@dataclass(frozen=True, slots=True)
class QueuePaused:
    """A queue control row: whether the queue is paused."""

    queue: str
    paused: bool


@dataclass(frozen=True, slots=True)
class CircuitLevel:
    """One circuit breaker row: its state and the probes it has taken."""

    queue: str
    job_name: str
    state: str
    probes_taken: int


@dataclass(frozen=True, slots=True)
class QueueBacklog:
    """Claimable work on one queue: how much, and how long its head has been
    ready and unclaimed."""

    queue: str
    backlog_depth: int
    backlog_oldest_age_seconds: float


@dataclass(frozen=True, slots=True)
class InflightLevel:
    """Work a worker is holding right now, and how much of it looks wedged."""

    inflight: int
    stuck: int
    stuck_after_seconds: float
    inflight_oldest_age_seconds: float


@dataclass(frozen=True, slots=True)
class JobThreadLevel:
    """Live workers reporting a job-thread pool, how many of them refuse to
    claim because abandoned threads fill it, and the abandoned totals."""

    workers: int
    not_claiming: int
    abandoned: int
    max_abandoned: int


@dataclass(frozen=True, slots=True)
class TableFootprint:
    """One job table's on-disk size and autovacuum state."""

    table: str
    total_bytes: int
    table_bytes: int
    index_bytes: int
    live_tuples: int
    dead_tuples: int
    last_autovacuum: datetime | None
    last_autoanalyze: datetime | None

    @property
    def dead_tuple_ratio(self) -> float:
        """Dead tuples as a fraction of all tuples (0.0 for an empty table)."""
        total = self.live_tuples + self.dead_tuples
        return self.dead_tuples / total if total else 0.0


@dataclass(frozen=True, slots=True)
class CompletionWindow:
    """Every job that REACHED a terminal state in a window."""

    terminal: int
    finished: int
    dead_lettered: int
    cancelled: int
    #: DAG nodes their runs skipped (no attempt at all).
    skipped: int
    #: Attempts beyond the first, burned by the window's completions.
    retries: int
    avg_duration_seconds: float
    avg_wait_seconds: float
    max_wait_seconds: float


@dataclass(frozen=True, slots=True)
class StateCount:
    """Jobs in one state (``scheduled`` split out of ``queued``)."""

    state: str
    count: int


# =============================================================================
# The readers: typed functions over a Database, shared by /metrics and
# /api/stats
# =============================================================================


async def read_live_states(database: Database) -> tuple[QueueStateCount, ...]:
    """Jobs per queue in each LIVE state (:data:`PROM_SQL_LIVE_STATES`)."""
    rows = await database.query(PROM_SQL_LIVE_STATES)
    return tuple(QueueStateCount(r["queue"], r["state"], r["n"]) for r in rows)


async def read_terminal_recent(
    database: Database, window: timedelta
) -> tuple[QueueStateCount, ...]:
    """Jobs per queue that reached each terminal state inside ``window``."""
    rows = await database.query(PROM_SQL_TERMINAL_RECENT, window)
    return tuple(QueueStateCount(r["queue"], r["state"], r["n"]) for r in rows)


async def read_started_recent(
    database: Database, window: timedelta
) -> tuple[QueueCount, ...]:
    """Jobs per queue whose current attempt started inside ``window``."""
    rows = await database.query(PROM_SQL_STARTED_RECENT, window)
    return tuple(QueueCount(r["queue"], r["n"]) for r in rows)


async def read_duration_quantiles(
    database: Database, window: timedelta
) -> tuple[QueueDurations, ...]:
    """Duration quantiles per queue of the jobs finished inside ``window``."""
    rows = await database.query(PROM_SQL_DURATION_QUANTILES, window)
    return tuple(
        QueueDurations(
            r["queue"],
            tuple(None if q is None else float(q) for q in r["quantiles"]),
        )
        for r in rows
    )


async def read_enqueued_total(database: Database) -> int:
    """Jobs ever enqueued, from the job id sequence (never a recount)."""
    return int(await database.query_val(PROM_SQL_ENQUEUED_TOTAL))


async def read_queue_paused(database: Database) -> tuple[QueuePaused, ...]:
    """Every queue control row's paused flag."""
    rows = await database.query(PROM_SQL_QUEUE_PAUSED)
    return tuple(QueuePaused(r["name"], bool(r["paused"])) for r in rows)


async def read_circuits(database: Database) -> tuple[CircuitLevel, ...]:
    """Every circuit breaker row (jorb_circuit)."""
    rows = await database.query(PROM_SQL_CIRCUITS)
    return tuple(
        CircuitLevel(r["queue"], r["job_name"], r["state"], int(r["probes_taken"]))
        for r in rows
    )


async def read_workers_live(database: Database, grace_seconds: float) -> int:
    """Workers registered, not shut down, and heartbeating within the grace."""
    return int(await database.query_val(PROM_SQL_WORKERS_LIVE, grace_seconds))


async def read_backlog(
    database: Database, queue: str | None = None
) -> tuple[QueueBacklog, ...]:
    """Claimable backlog per queue (state queued, run_at already due).

    Cost: `queue` and `run_at` both live in the partial index
    `jorb_claim_idx (queue, priority, run_at) WHERE state = 'queued'`, so this
    is an INDEX-ONLY scan, proportional to the backlog and never to table
    size. Age is measured from `run_at`, not `created_at`: it answers "how
    long has the head of this queue been READY and unclaimed" (see
    :meth:`hyperdjango.jobs.admin_api.AdminAPI.backlog_stats`).
    """
    params: list[str] = []
    queue_sql = ""
    if queue:
        params.append(queue)
        queue_sql = "AND queue = $1"
    rows = await database.query(
        f"""
        SELECT queue,
               COUNT(*)                                        AS depth,
               EXTRACT(EPOCH FROM (now() - MIN(run_at)))::float8
                                                               AS oldest_age
        FROM jorb
        WHERE state = 'queued' AND run_at <= now() {queue_sql}
        GROUP BY queue
        ORDER BY queue
        """,
        *params,
    )
    return tuple(
        QueueBacklog(r["queue"], r["depth"], max(float(r["oldest_age"] or 0.0), 0.0))
        for r in rows
    )


async def read_inflight(
    database: Database,
    queue: str | None = None,
    stuck_after_seconds: float = DEFAULT_STUCK_AFTER_SECONDS,
) -> InflightLevel:
    """Jobs claimed or running, the ones with no state change for
    ``stuck_after_seconds``, and the oldest one's age.

    Cost: every column referenced (state, updated_at) lives in the partial
    index `jorb_inflight_idx (state, updated_at) WHERE state IN ('claimed',
    'running')`, so this is an index-only scan bounded by the fleet.
    """
    params: list[float | str] = [stuck_after_seconds]
    queue_sql = ""
    if queue:
        params.append(queue)
        queue_sql = "AND queue = $2"
    row = await database.query_one(
        f"""
        SELECT COUNT(*)                                          AS inflight,
               COUNT(*) FILTER (
                   WHERE updated_at <= now() - make_interval(secs => $1)
               )                                                 AS stuck,
               EXTRACT(EPOCH FROM (now() - MIN(updated_at)))::float8
                                                                 AS oldest_age
        FROM jorb
        WHERE state IN ({IN_FLIGHT_STATES_SQL}) {queue_sql}
        """,
        *params,
    )
    return InflightLevel(
        inflight=row["inflight"] or 0,
        stuck=row["stuck"] or 0,
        stuck_after_seconds=float(stuck_after_seconds),
        inflight_oldest_age_seconds=max(float(row["oldest_age"] or 0.0), 0.0),
    )


async def read_job_threads(database: Database, grace_seconds: float) -> JobThreadLevel:
    """Job-thread saturation of the live fleet (:data:`JOB_THREADS_SQL`)."""
    row = await database.query_one(JOB_THREADS_SQL, grace_seconds)
    return JobThreadLevel(
        workers=row["workers"] or 0,
        not_claiming=row["not_claiming"] or 0,
        abandoned=int(row["abandoned"] or 0),
        max_abandoned=int(row["max_abandoned"] or 0),
    )


async def read_footprint(database: Database) -> tuple[TableFootprint, ...]:
    """Size and autovacuum state of every :data:`FOOTPRINT_TABLES` table in
    the current schema, ordered by table name."""
    rows = await database.query(FOOTPRINT_SQL, list(FOOTPRINT_TABLES))
    return tuple(
        TableFootprint(
            table=r["table_name"],
            total_bytes=r["total_bytes"] or 0,
            table_bytes=r["table_bytes"] or 0,
            index_bytes=r["index_bytes"] or 0,
            live_tuples=r["live_tuples"] or 0,
            dead_tuples=r["dead_tuples"] or 0,
            last_autovacuum=r["last_autovacuum"],
            last_autoanalyze=r["last_autoanalyze"],
        )
        for r in rows
    )


async def read_notify_queue_usage(database: Database) -> float:
    """Fraction (0.0-1.0) of PostgreSQL's shared async-NOTIFY queue in use.
    One C function call; no table or catalog access."""
    return float(await database.query_val(NOTIFY_QUEUE_USAGE_SQL) or 0.0)


async def read_completions(
    database: Database, since: datetime, queue: str | None = None
) -> CompletionWindow:
    """Every job that reached a terminal state at or after ``since``.

    Terminal, not finished-only: a crash loop keeps the fleet perfectly busy
    while `finished_at` collapses, and what the arrival rate must be compared
    against is the rate at which work LEAVES the system, however it leaves.
    The two latencies are the ones an operator acts on separately: how long
    jobs WAIT to be picked up (capacity) versus how long they RUN (code).
    `attempts - 1` is the attempts a job burned beyond its first. Found by
    ``COALESCE(finished_at, updated_at)``, which is exactly `jorb_retention_idx`.
    """
    params: list[datetime | str] = [since]
    queue_sql = ""
    if queue:
        params.append(queue)
        queue_sql = "AND queue = $2"
    row = await database.query_one(
        f"""
        SELECT
            COUNT(*) as terminal_count,
            COUNT(*) FILTER (WHERE state = 'finished') as finished_count,
            COUNT(*) FILTER (WHERE state = 'dead_lettered') as dead_lettered_count,
            COUNT(*) FILTER (WHERE state = 'cancelled') as cancelled_count,
            COUNT(*) FILTER (WHERE state = 'skipped') as skipped_count,
            COALESCE(SUM(GREATEST(attempts - 1, 0)), 0) as retry_count,
            AVG(EXTRACT(EPOCH FROM (finished_at - started_at)))
                FILTER (WHERE state = 'finished'
                        AND started_at IS NOT NULL) as avg_duration_seconds,
            AVG(EXTRACT(EPOCH FROM (claimed_at - run_at)))
                FILTER (WHERE claimed_at IS NOT NULL) as avg_wait_seconds,
            MAX(EXTRACT(EPOCH FROM (claimed_at - run_at)))
                FILTER (WHERE claimed_at IS NOT NULL) as max_wait_seconds
        FROM jorb
        WHERE state IN ({TERMINAL_STATES_SQL})
          AND COALESCE(finished_at, updated_at) >= $1 {queue_sql}
        """,
        *params,
    )
    return CompletionWindow(
        terminal=row["terminal_count"] or 0,
        finished=row["finished_count"] or 0,
        dead_lettered=row["dead_lettered_count"] or 0,
        cancelled=row["cancelled_count"] or 0,
        skipped=row["skipped_count"] or 0,
        retries=int(row["retry_count"] or 0),
        avg_duration_seconds=float(row["avg_duration_seconds"] or 0),
        avg_wait_seconds=float(row["avg_wait_seconds"] or 0),
        max_wait_seconds=float(row["max_wait_seconds"] or 0),
    )


async def read_arrivals(
    database: Database, since: datetime, queue: str | None = None
) -> tuple[StateCount, ...]:
    """The jobs created at or after ``since``, grouped by where they are now.

    `scheduled` IS SPLIT OUT OF `queued`, exactly as db.QUEUE_STATS_SQL
    splits it: a `queued` row with `run_at` in the future is PARKED (retry
    backoff, `enqueue_at`, a durable sleep), a due one is BACKLOG. In the
    GROUP BY rather than as a second statement, so the split and the counts
    come from ONE snapshot. Found by `created_at`, which is
    `jorb_created_at_idx`.
    """
    params: list[datetime | str] = [since]
    queue_sql = ""
    if queue:
        params.append(queue)
        queue_sql = "AND queue = $2"
    rows = await database.query(
        f"""
        SELECT CASE WHEN state = 'queued' AND run_at > now()
                    THEN 'scheduled' ELSE state::text END AS state,
               COUNT(*) as count
        FROM jorb
        WHERE created_at >= $1 {queue_sql}
        GROUP BY 1
        """,
        *params,
    )
    return tuple(StateCount(r["state"], r["count"]) for r in rows)


# =============================================================================
# The collectors
# =============================================================================


@dataclass(frozen=True, slots=True)
class CollectorBudget:
    """How often a collector may query (``ttl``) and how long it may take
    (``timeout``, also each statement's ``statement_timeout``)."""

    timeout_seconds: float
    ttl_seconds: float


LIVE_WORK_BUDGET: Final = CollectorBudget(timeout_seconds=5.0, ttl_seconds=5.0)
WINDOW_BUDGET: Final = CollectorBudget(timeout_seconds=10.0, ttl_seconds=10.0)
FLEET_BUDGET: Final = CollectorBudget(timeout_seconds=5.0, ttl_seconds=5.0)
UNCLAIMABLE_BUDGET: Final = CollectorBudget(timeout_seconds=10.0, ttl_seconds=15.0)
FOOTPRINT_BUDGET: Final = CollectorBudget(timeout_seconds=10.0, ttl_seconds=60.0)

type CollectorFn = Callable[[], Awaitable[tuple[MetricFamily, ...]]]


def _gauge(name: str, help_text: str, samples: tuple[Sample, ...]) -> MetricFamily:
    return MetricFamily(name=name, help=help_text, type="gauge", samples=samples)


def _scalar(name: str, help_text: str, value: float) -> MetricFamily:
    return _gauge(name, help_text, (Sample((), float(value)),))


def _by_queue(rows: tuple[QueueCount, ...]) -> tuple[Sample, ...]:
    return tuple(Sample((("queue", r.queue),), float(r.count)) for r in rows)


def _by_queue_state(rows: tuple[QueueStateCount, ...]) -> tuple[Sample, ...]:
    return tuple(
        Sample((("queue", r.queue), ("state", r.state)), float(r.count)) for r in rows
    )


async def live_work_families(database: Database) -> tuple[MetricFamily, ...]:
    """Work in progress: live state counts, claimable backlog, in-flight."""
    live = await read_live_states(database)
    backlog = await read_backlog(database)
    inflight = await read_inflight(database)
    return (
        _gauge(
            "hyperdjango_jobs_by_state",
            "Jobs per queue currently in a LIVE state. The queued state is "
            'reported SPLIT: state="queued" is work claimable right now '
            '(run_at already due) and state="scheduled" is work parked for '
            "the future (retry backoff, enqueue-at) -- so queued means backlog "
            "rather than backlog plus everything deferred. The rest are "
            'state="claimed", "running" and "waiting". Terminal states are NOT '
            "reported here: their count is every job the installation has ever "
            "run and not yet aged out, which no index can bound and no scrape "
            "can afford -- see hyperdjango_jobs_terminal_recent for terminal "
            "outcomes.",
            _by_queue_state(live),
        ),
        _gauge(
            "hyperdjango_jobs_backlog_oldest_age_seconds",
            "How long the oldest CLAIMABLE job in the queue has been ready and "
            "unclaimed (run_at gates claimability, so jobs scheduled for "
            "the future are excluded).",
            tuple(
                Sample((("queue", b.queue),), b.backlog_oldest_age_seconds)
                for b in backlog
            ),
        ),
        _gauge(
            "hyperdjango_jobs_backlog_depth",
            "Claimable jobs waiting per queue (state queued and run_at already due).",
            tuple(
                Sample((("queue", b.queue),), float(b.backlog_depth)) for b in backlog
            ),
        ),
        _scalar(
            "hyperdjango_jobs_inflight",
            "Jobs currently held by a worker (claimed or running).",
            inflight.inflight,
        ),
        _scalar(
            "hyperdjango_jobs_stuck",
            f"In-flight jobs with no state change for "
            f"{inflight.stuck_after_seconds:.0f}s: busy is not the same as "
            f"wedged.",
            inflight.stuck,
        ),
        _scalar(
            "hyperdjango_jobs_inflight_oldest_age_seconds",
            "Age of the longest-held in-flight job.",
            inflight.inflight_oldest_age_seconds,
        ),
    )


async def window_families(database: Database) -> tuple[MetricFamily, ...]:
    """Outcomes over the last :data:`PROM_RATE_WINDOW_SECONDS`, read from the
    job table.

    Windowed counts are gauges: they are computed from the table, not
    accumulated in the process. There is no per-second gauge here: every rate
    a scraper wants is the ``rate()`` of an exported counter --
    ``hyperdjango_jobs_attempts_total{outcome}`` (throughput, retries, dead
    letters; ``hyperdjango_dead_letters_total{subsystem="jobs"}`` too) and
    ``hyperdjango_jobs_enqueued_total`` (arrivals). The operator's stats read
    (``AdminAPI.get_stats``) still answers per-second rates over the window
    it is asked about.
    """
    window = timedelta(seconds=PROM_RATE_WINDOW_SECONDS)
    terminal = await read_terminal_recent(database, window)
    started = await read_started_recent(database, window)
    durations = await read_duration_quantiles(database, window)
    w = PROM_RATE_WINDOW_SECONDS
    return (
        _gauge(
            "hyperdjango_jobs_terminal_recent",
            f"Jobs per queue that reached a terminal state (finished, dead_lettered, "
            f"cancelled, skipped) in the last {w}s. A windowed count, so a gauge: it is "
            f"not cumulative and rate() on it is meaningless.",
            _by_queue_state(terminal),
        ),
        _gauge(
            "hyperdjango_jobs_started_recent",
            f"Jobs per queue whose current attempt started in the last {w}s, "
            f"from jorb.started_at. A retry overwrites started_at, so a job that "
            f"retried inside the window is counted once rather than once per "
            f"attempt.",
            _by_queue(started),
        ),
        _gauge(
            "hyperdjango_jobs_duration_seconds",
            f"Duration quantiles of jobs that finished in the last {w}s.",
            tuple(
                Sample((("queue", d.queue), ("quantile", quantile)), value)
                for d in durations
                for quantile, value in zip(DURATION_QUANTILES, d.quantiles, strict=True)
                if value is not None
            ),
        ),
    )


async def fleet_families(
    database: Database, grace_seconds: float
) -> tuple[MetricFamily, ...]:
    """O(1) and fleet-bounded levels: the enqueue counter, queue controls,
    worker liveness and saturation, the NOTIFY queue."""
    enqueued = await read_enqueued_total(database)
    paused = await read_queue_paused(database)
    workers_live = await read_workers_live(database, grace_seconds)
    threads = await read_job_threads(database, grace_seconds)
    notify = await read_notify_queue_usage(database)
    circuits = await read_circuits(database)
    return (
        MetricFamily(
            name="hyperdjango_jobs_enqueued_total",
            help="Cumulative jobs ever enqueued, read from the job id sequence "
            "rather than counted. Counting cannot back a counter here: "
            "retention deletes jobs, so a recount falls and every rate() reads "
            "the fall as a counter reset. An upper bound -- ids burned by "
            "rolled-back enqueues are included -- and it resets only if the "
            "sequence itself is reset.",
            type="counter",
            samples=(Sample((), float(enqueued)),),
        ),
        _gauge(
            "hyperdjango_jobs_queue_paused",
            "Whether the queue is paused (1) or not (0).",
            tuple(
                Sample((("queue", p.queue),), 1.0 if p.paused else 0.0) for p in paused
            ),
        ),
        _scalar(
            "hyperdjango_jobs_workers_live",
            "Live workers (registered, not shut down, recent heartbeat).",
            workers_live,
        ),
        _scalar(
            "hyperdjango_jobs_workers_not_claiming",
            "Live workers that are claiming nothing because abandoned job "
            "threads fill their pool. They heartbeat normally, so "
            "hyperdjango_jobs_workers_live counts them as capacity and every other "
            "signal here reads healthy -- this is the only one that says the "
            "work is not being picked up. Caused by synchronous jobs exceeding "
            "their deadline, whose threads cannot be interrupted; alert on it "
            "above 0.",
            threads.not_claiming,
        ),
        _scalar(
            "hyperdjango_jobs_worker_job_threads_abandoned_max",
            "Abandoned job threads on the worst-affected live worker: the "
            "approach to hyperdjango_jobs_workers_not_claiming. A worker holding 7 of "
            "its 8 is one timed-out synchronous job away from doing no work "
            "at all.",
            threads.max_abandoned,
        ),
        _scalar(
            "hyperdjango_jobs_notify_queue_usage_ratio",
            "Fraction of PostgreSQL's shared async-NOTIFY queue in use. At 1.0 "
            "every transaction issuing a NOTIFY fails, which stops all "
            "enqueues and completions; the queue drains only as fast as the "
            "slowest listener.",
            notify,
        ),
        _gauge(
            "hyperdjango_jobs_circuits_open",
            "Circuit breakers that are not closed, by queue, job class and state "
            "(open: the class's jobs are held until the recovery window passes; "
            "half_open: one probe may run). Held jobs stay queued -- they never "
            "fail or reach the dead letters -- so this, not the failure rate, is the "
            "signal that a class has stopped running. Absent when every circuit "
            "is closed.",
            tuple(
                Sample(
                    (
                        ("queue", c.queue),
                        ("job_name", c.job_name),
                        ("state", c.state),
                    ),
                    1.0,
                )
                for c in circuits
                if c.state != "closed"
            ),
        ),
        MetricFamily(
            name="hyperdjango_jobs_circuit_probes_total",
            help="Half-open probes taken per circuit breaker, read from the "
            "circuit row (jorb_circuit.probes_taken) every claim that takes a "
            "probe increments in the same statement: one cumulative count across "
            "every process.",
            type="counter",
            samples=tuple(
                Sample(
                    (("queue", c.queue), ("job_name", c.job_name)),
                    float(c.probes_taken),
                )
                for c in circuits
            ),
        ),
    )


async def unclaimable_families(
    database: Database, grace_seconds: float
) -> tuple[MetricFamily, ...]:
    """Work no live worker on its queue could ever claim, by cause.

    The other silent failure, and like hyperdjango_jobs_workers_not_claiming the only
    signal that names it: such a job is simply 'queued' forever -- it never
    fails, never retries, never reaches the dead letters. Labelled by cause because
    the causes have different remedies; the reasons are
    ``admin_api.UNCLAIMABLE_REASONS``, the same strings `hyper jobs doctor` and
    `hyper jobs jobs why` report. EVERY ARM IS ANSWERED FROM AN INDEX
    (jorb_claim_idx, jorb_capability_idx, jorb_app_version_idx), which
    pyjobby_tests/test_metrics_scrape_cost.py plans; the scan LIMIT is why the
    value saturates.
    """
    api = AdminAPI(database, liveness_grace_seconds=grace_seconds)
    report = await api.unclaimable_jobs()
    return (
        _gauge(
            "hyperdjango_jobs_unclaimable",
            "Queued, runnable jobs that no live worker on their queue could "
            "ever claim, by cause (above_worker_ceiling, capability_unmet, "
            "app_version_unmet). They never fail, never retry and never reach "
            "the dead letters, so no other series here goes non-zero for them; alert on "
            "it above 0 and read the cause with `hyper jobs doctor` or `hyper jobs "
            "jobs why ID`. A queue with NO live workers is deliberately not "
            "reported: that is hyperdjango_jobs_workers_live, and a different remedy. "
            "Counts saturate per queue per cause.",
            tuple(
                Sample(
                    (("queue", r["queue"]), ("reason", r["reason"])), float(r["count"])
                )
                for r in report
            ),
        ),
    )


async def footprint_families(database: Database) -> tuple[MetricFamily, ...]:
    """On-disk footprint and autovacuum health, labelled by table. At ~4M
    dead tuples an hour, whether autovacuum is keeping up is a survival
    question rather than a curiosity."""
    tables = await read_footprint(database)

    def by_table(value: Callable[[TableFootprint], float]) -> tuple[Sample, ...]:
        return tuple(Sample((("table", t.table),), float(value(t))) for t in tables)

    return (
        _gauge(
            "hyperdjango_jobs_table_total_bytes",
            "Total on-disk size of the table including indexes and TOAST.",
            by_table(lambda t: t.total_bytes),
        ),
        _gauge(
            "hyperdjango_jobs_table_bytes",
            "On-disk size of the table's own data.",
            by_table(lambda t: t.table_bytes),
        ),
        _gauge(
            "hyperdjango_jobs_table_index_bytes",
            "On-disk size of the table's indexes.",
            by_table(lambda t: t.index_bytes),
        ),
        _gauge(
            "hyperdjango_jobs_table_live_tuples",
            "Live tuples estimated by the statistics collector.",
            by_table(lambda t: t.live_tuples),
        ),
        _gauge(
            "hyperdjango_jobs_table_dead_tuples",
            "Dead tuples awaiting vacuum.",
            by_table(lambda t: t.dead_tuples),
        ),
        _gauge(
            "hyperdjango_jobs_table_dead_tuple_ratio",
            "Dead tuples as a fraction of all tuples: a ratio that climbs and "
            "stays there means autovacuum is losing.",
            by_table(lambda t: t.dead_tuple_ratio),
        ),
    )


# =============================================================================
# Registration
# =============================================================================

#: Every collector :func:`register_jobs_collectors` registers, in
#: registration (and so exposition) order.
COLLECTOR_NAMES: Final = (
    "hyperdjango_jobs_live_work",
    "hyperdjango_jobs_window",
    "hyperdjango_jobs_fleet",
    "hyperdjango_jobs_unclaimable",
    "hyperdjango_jobs_footprint",
)


def _bounded(
    database: Database,
    budget: CollectorBudget,
    families: Callable[[], Awaitable[tuple[MetricFamily, ...]]],
) -> CollectorFn:
    """``families`` run inside one transaction whose ``statement_timeout`` is
    the budget's timeout: the platform stops waiting for a slow collector at
    its timeout, and this makes the SERVER stop running its statement too."""

    async def collect() -> tuple[MetricFamily, ...]:
        async with database.transaction(
            statement_timeout_seconds=budget.timeout_seconds
        ):
            return await families()

    return collect


def jobs_collectors(
    database: Database,
    *,
    liveness_grace_seconds: float = db.DEFAULT_LIVENESS_GRACE_SECONDS,
    ttl_seconds: float | None = None,
) -> tuple[Collector, ...]:
    """The collectors bound to ``database``, unregistered.

    Args:
        database: the Database the serving process owns; every scrape query
            runs on it.
        liveness_grace_seconds: the deployment's worker liveness threshold
            (`liveness_grace_seconds` in jobs.toml) -- the number
            `hyper jobs monitor` sweeps with, so `hyperdjango_jobs_workers_live` and the
            unclaimable sweep cannot call a worker dead that the monitor
            does not.
        ttl: one ttl for every collector in place of its budget's (0 asks the
            database on every scrape); ``None`` keeps the budgets.
    """

    def collector(
        name: str,
        budget: CollectorBudget,
        families: Callable[[], Awaitable[tuple[MetricFamily, ...]]],
    ) -> Collector:
        return Collector(
            name=name,
            fn=_bounded(database, budget, families),
            timeout_seconds=budget.timeout_seconds,
            ttl_seconds=budget.ttl_seconds if ttl_seconds is None else ttl_seconds,
        )

    grace = liveness_grace_seconds
    return (
        collector(
            "hyperdjango_jobs_live_work",
            LIVE_WORK_BUDGET,
            lambda: live_work_families(database),
        ),
        collector(
            "hyperdjango_jobs_window", WINDOW_BUDGET, lambda: window_families(database)
        ),
        collector(
            "hyperdjango_jobs_fleet",
            FLEET_BUDGET,
            lambda: fleet_families(database, grace),
        ),
        collector(
            "hyperdjango_jobs_unclaimable",
            UNCLAIMABLE_BUDGET,
            lambda: unclaimable_families(database, grace),
        ),
        collector(
            "hyperdjango_jobs_footprint",
            FOOTPRINT_BUDGET,
            lambda: footprint_families(database),
        ),
    )


def register_jobs_collectors(
    database: Database,
    *,
    liveness_grace_seconds: float = db.DEFAULT_LIVENESS_GRACE_SECONDS,
    ttl_seconds: float | None = None,
    replace: bool = False,
) -> tuple[Collector, ...]:
    """Register every jobs collector, bound to ``database``.

    Called once where the process that serves ``/metrics`` starts. A second
    registration is refused by the platform's registry unless ``replace``
    (a process that rebinds to a new Database says so). Arguments as
    :func:`jobs_collectors`.
    """
    collectors = jobs_collectors(
        database, liveness_grace_seconds=liveness_grace_seconds, ttl_seconds=ttl_seconds
    )
    for c in collectors:
        register_collector(c, replace=replace)
    return collectors


def unregister_jobs_collectors() -> None:
    """Remove every jobs collector (a process unbinding its Database)."""
    for name in COLLECTOR_NAMES:
        unregister_collector(name)


__all__ = [
    "COLLECTOR_NAMES",
    "DEFAULT_STUCK_AFTER_SECONDS",
    "FOOTPRINT_TABLES",
    "PROMETHEUS_CONTENT_TYPE",
    "PROM_RATE_WINDOW_SECONDS",
    "CollectorBudget",
    "CircuitLevel",
    "CompletionWindow",
    "InflightLevel",
    "OWNER_LIMIT_REFUSALS",
    "OWNER_ADMISSION_TIMEOUTS",
    "JOB_HOOK_ERRORS",
    "JobThreadLevel",
    "QueueBacklog",
    "QueueCount",
    "QueueDurations",
    "QueuePaused",
    "QueueStateCount",
    "StateCount",
    "TableFootprint",
    "jobs_collectors",
    "register_jobs_collectors",
    "unregister_jobs_collectors",
]
