#!/usr/bin/env python3
"""The job engine's worker: claims jobs from PostgreSQL and executes them.

Design notes:

* Claiming is a durable write (UPDATE ... WHERE id = (SELECT ... FOR UPDATE
  SKIP LOCKED)) so no locks are held while a job runs; queue controls
  (pause / max concurrency / rate limit) are enforced inside the claim
  statement itself from the jorb_queue table.
* A job keeps ONE row for life. Retries requeue the same row; run_epoch is
  bumped on every claim and every state-changing statement is fenced on it,
  so a stale execution (superseded by the reaper or an operator requeue)
  cannot write results or checkpoints.
* Workers register in jorb_worker and heartbeat last_seen_at through the
  worker's one platform Database; the monitor requeues jobs owned by workers
  that stop beating.
* Idle workers sleep on LISTEN jorb_enqueued and wake the moment work
  arrives; polling remains the fallback for run_at-delayed jobs. The
  wakeup is DEMAND-GATED: enqueueing only notifies when some worker on
  that queue has published jorb_worker.idle, so a busy fleet -- which is
  never asleep -- costs the enqueue path nothing. A worker publishes idle
  BEFORE its last claim attempt, which is what makes it impossible for a
  job to be both unseen and unannounced (see _set_idle and hyperdjango/jobs/models.py JORB_NOTIFY).
* Cancellation of running jobs: operators set cancel_requested, the
  jorb_cancel NOTIFY reaches the executing worker, and the job's task is
  cancelled at the next await point.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import importlib
import inspect
import math
import os
import platform
import pydoc  # for instantiating classes from string names
import sys
import threading
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import Future as ThreadFuture
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Final, NoReturn

from hyperdjango.backoff import exponential, jitter
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, mark_loop_multiplexing
from hyperdjango.db import DatabaseError, OperationalError, QueryCanceled
from hyperdjango.deadletters import (
    DEAD_LETTERED,
    DeadLetterSubsystem,
    count_dead_lettered,
)
from hyperdjango.enums import Enum
from hyperdjango.immortal import immortal
from hyperdjango.listen import Subscription, on_loop, subscribe, until_delivering
from hyperdjango.logging import Logger, logger
from hyperdjango.telemetry.carry import continue_in
from hyperdjango.telemetry.tracing import Tracer
from hyperdjango.tenancy import TenantColumns, context_in_tenant
from hyperdjango.threadstart import (
    BlockingOffloader,
    ContextIsolatingExecutor,
    set_on_loop,
)
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.types import JSONValue

# Named only by Job.web's signature: a worker never serves HTTP, so it does
# not import the request types or the job-web module to start.
lazy from hyperdjango.request import Request
lazy from hyperdjango.response import Response

from . import __version__, db, dxe, enqueue_rules, lifecycle
from .access import OPERATE
from .asset_runs import (
    AssetAttempt,
    AssetAttemptRefused,
    AssetValueRefused,
    bind_asset_values,
    prepare_asset_attempt,
    record_node_asset_values,
)
from .assets import (
    AssetContext,
    CheckContext,
    bind_asset_context,
    check_context,
    materializer_context,
)
from .attempt_logs import (
    AttemptLog,
    bind_attempt_log,
    install_capture,
    new_attempt_log,
)
from .client import JobClient
from .config import ANY_IMPORTABLE_JOB, check_job_packages
from .dags import (
    CHILD_RUN_JOB,
    BindingRefused,
    Branch,
    DagParamsInvalid,
    NoRunContext,
    RunContext,
    bind_results,
    bind_run_context,
    create_dag_run,
    load_run_context,
    typed_binding,
)
from .enqueue_rules import (
    DEFAULT_IDEMPOTENT,
    DEFAULT_PRIORITY_CEILING,
    WORKER_TIMEOUT,
    OnTimeout,
    WorkerTimeout,
)
from .idle import IdleJobs
from .metrics import (
    ATTEMPT_CANCELLED,
    ATTEMPT_DEAD_LETTERED,
    ATTEMPT_FINISHED,
    ATTEMPT_RETRIED,
    ATTEMPT_SKIPPED,
    ATTEMPTS_SUPERSEDED,
    CLAIM_FRESH,
    CLAIM_RELEASED,
    JOB_ATTEMPTS,
    JOB_HOOK_ERRORS,
    JOBS_CLAIMED,
)
from .registry import registry as job_registry
from .resources import JobResources, ResourceUnavailable, inject_resources
from .retry_strategies import (
    DEFAULT_MAX_ATTEMPTS,
    NO_RETRY_POLICY,
    RetryPolicy,
    calculate_retry_from_job,
    check_retry_on,
    check_retry_policy,
    resolve_retry_columns,
)
from .stored_results import (
    ResultRefused,
    StoredResultMissing,
    StoredResultRefused,
    StoredResults,
    check_inline_result,
    register_result_store,
    resolve_stored,
    result_stores,
    store_result,
    stored_param,
)
lazy from .job_web import JobWebContext

# The operator verbs are reached by one job only (a cleared child-run node
# rerunning its child run in place), and they name this module's statements.
lazy from .operating import rerun_dag_run

#: The worker's statements, run as plain ``Database`` queries (pg.zig caches
#: each one's prepared form itself). The state literals stay INTERPOLATED,
#: never bound: a cached statement's generic plan only uses a partial index
#: whose predicate it can prove from the statement text.
STMTS: dict[str, str] = {}

# Claim the single most-urgent runnable job in our queue that this worker is
# eligible for: at or below its priority ceiling, matching its capabilities
# and its advertised app_version, and admitted by the queue's own controls.
#
# Claiming lives in jorb_claim() (see hyperdjango/jobs/sql/functions/jorb_claim.plpgsql), so the queue control
# plane -- paused / max_active_jobs / rate_limit -- is enforced for every
# claimer rather than re-implemented by each one. Enforcing it there is also
# the only way it can be CORRECT: the caps need claims for a controlled queue
# serialized against each other, which a single statement cannot do.
# run_epoch increments on every claim: it is the fencing token that keeps a
# superseded execution from writing results/checkpoints later.
# Argument order is the worker's, not the function's.
STMTS["claim"] = """SELECT * FROM jorb_claim($3, $4::text[], $5, $7, $1, $2, $6)"""

# This worker's claims whose answer never reached it, put back. A claim that
# commits as the connection drops (a restart, a failover: the server ends the
# session between the COMMIT and the rows reaching us) leaves the job `claimed`
# by a live, heartbeating worker that never heard of it: the dead-worker sweep
# never reaches it, and the stuck-claims sweep only after its grace (minutes --
# a page message held that long after every database restart). A worker holds
# at most one job and claims only while it holds none, so when it next claims,
# any row still `claimed` under its own registration is one it lost; it takes
# it back at once. Requeued exactly as the stuck-claims sweep requeues (the
# epoch advanced, so a late writer of the lost claim is fenced out). Served by
# jorb_inflight_idx (its predicate covers state = 'claimed').
STMTS["release-lost-claims"] = f"""UPDATE jorb
              SET state = 'queued',
                  run_epoch = run_epoch + 1,
                  run_at = now(),
                  timeout_at = NULL,
                  {db.REQUEUE_CLEARS_KEYS}
                  updated_at = now()
              WHERE worker_id = $1 AND state = 'claimed'
          RETURNING id, job_name"""

# Runnable work in this queue that this worker's ceiling hides from it.
# Only ever run by an IDLE worker, at most once a minute (see
# _report_hidden_work): a job above every live worker's ceiling
# is otherwise completely silent -- queued forever, never failing, absent
# from the dead letters -- so this is the one place the platform can notice it.
# Served by jorb_claim_idx (queue, priority, run_at) WHERE state = 'queued'.
STMTS["above-ceiling"] = """SELECT count(*) AS above, min(priority) AS lowest
                              FROM jorb
                             WHERE queue = $1
                               AND state = 'queued'
                               AND priority > $2
                               AND run_at <= now()"""

# The same question about the OTHER claim gate a job can pin itself behind:
# runnable work on this queue stamped with an app_version this worker does not
# advertise. Asked from the same place and at the same cadence as the ceiling
# count above -- a second statement rather than FILTERs on that one, because
# the two want different index ranges: the ceiling arm is a range over
# jorb_claim_idx's `priority`, and folding this into it with an OR would turn the
# healthy answer (an empty range, zero rows read) into a walk of the whole
# runnable slice on every idle poll -- which is the shape of a capped queue
# sitting on a large backlog, a perfectly ordinary configuration.
#
# Served instead by jorb_app_version_idx (queue, app_version) WHERE
# state = 'queued' AND app_version IS NOT NULL, so this reads the queue's
# VERSIONED queued rows and nothing else -- none at all in a deployment that
# never stamps a job, which is why the gate costs the platform nothing until
# somebody uses it.
#
# `IS DISTINCT FROM` and not `<>`: this worker's own version is NULL when it
# advertises none, and `app_version <> NULL` is NULL for every row, which
# would report a fleet running no versions at all as having nothing hidden --
# the exact case the log exists for.
STMTS["hidden-versions"] = """SELECT count(*) AS mismatched,
                                     min(app_version) AS wanted
                                FROM jorb
                               WHERE queue = $1
                                 AND state = 'queued'
                                 AND app_version IS NOT NULL
                                 AND app_version IS DISTINCT FROM $2
                                 AND priority <= $3
                                 AND run_at <= now()"""

# Fetch an upstream job's stored result for run-time result passing
# (jorb.use_result_from).
STMTS["get-result"] = """SELECT state, result FROM jorb WHERE id = $1"""

# The DATABASE's clock. Durable sleep computes its wake time against this
# rather than the worker's wall clock, because the reschedule that enforces
# the wake compares run_at to the database's now(): a worker clock ahead
# of the server would otherwise wake "early" by the skew, compute a positive
# remainder, and re-sleep an extra round — forever, for a skewed-enough
# worker. One clock domain per decision.
STMTS["now"] = """SELECT now() AS now"""

# claimed -> running (records `started`; timeout enforcement, duration
# metrics, and rate limiting all key off this transition). The deadline is
# stamped HERE rather than by a separate statement: the two writes were
# microseconds apart on the hottest table in the system, and a job's
# deadline measured from `started` is the deadline the operator configured.
# $3 is NULL for a job with no timeout.
#
# RETURNING id, and the caller MUST check it: zero rows means the row was
# requeued or cancelled between claim and here, and executing the job
# anyway runs its side effects concurrently with the attempt that replaced
# it — a non-DXE job would never find out.
#
# IDEMPOTENT AT ITS OWN EPOCH: the guard accepts `running` as well as
# `claimed`, so a re-run of a run whose COMMIT ack was lost (the statement
# sent again once the connection is back) finds the row already `running` at
# THIS epoch and returns its id (a no-op self-transition) rather than zero
# rows. The worker no longer replays statements itself; the property is kept
# because any re-send must stay harmless. Without it, that replay
# would return zero, the worker would read it as "superseded" and abandon,
# and a job with no timeout (every StateMachineJob) would be stranded `running`
# on a live worker where no sweep can reach it (no timeout_at, fresh
# heartbeat, not `claimed`). A DIFFERENT attempt is still fenced out: claim
# bumps run_epoch, so a superseding attempt never shares this $2.
# RETURNING cancel_requested too: a cancel that landed while the row was
# still `claimed` set the flag but did not fire jorb_cancel_notify (which
# gates on state='running'), and this state transition does not re-fire it
# either (the trigger is ON UPDATE OF cancel_requested). Reading it here is
# how the worker delivers a cancel that arrived in the claim->run window,
# instead of running the job to completion and then misreporting the
# undelivered cancel as "the task never yielded".
_RUN_SQL = f"""UPDATE jorb
              SET state = 'running',
                  started_at = now(),
                  timeout_at = CASE WHEN $3::interval IS NULL THEN NULL
                                    ELSE now() + $3::interval END,{{stamp}}
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $2
          RETURNING id, cancel_requested"""
STMTS["run"] = _RUN_SQL.format(stamp="")

# The same transition for a job whose class is not idempotent: it stamps that
# on the row as the job starts running, because what reclaims a lost or
# timed-out attempt is the monitor -- SQL that never sees the class -- and it
# must dead-letter such a row instead of requeueing it
# (monitor.SWEEP_LOST_NON_IDEMPOTENT_SQL, handle_timed_out_job). Only a
# RUNNING row needs it: a claimed one never ran job code, so requeueing it is
# always safe. One template, so the variants cannot drift.
_NOT_IDEMPOTENT_STAMP: Final = """
                  idempotent = FALSE,"""
STMTS["run-not-idempotent"] = _RUN_SQL.format(stamp=_NOT_IDEMPOTENT_STAMP)

# ...and the retry policy, for a row whose enqueue left any of it unnamed:
# $4..$8 are the policy this worker resolved for it
# (retry_strategies.resolve_retry_columns: the row's own > the job class's >
# the worker's default), stamped for the same reason the class's idempotence
# is -- what retries a timed-out or lost attempt is the monitor, which never
# sees the class or this worker's --max-attempts, and it must spend the same
# budget and wait the same backoff the worker would. A row that named all of
# it (or has run before, and carries what it ran under) takes the plain
# statement.
_RETRY_STAMP: Final = """
                  retry_strategy = $4,
                  max_attempts = $5,
                  retry_delay_seconds = $6,
                  max_retry_delay_seconds = $7,
                  retry_backoff = $8,"""
STMTS["run-stamp-retry"] = _RUN_SQL.format(stamp=_RETRY_STAMP)
STMTS["run-not-idempotent-stamp-retry"] = _RUN_SQL.format(
    stamp=_NOT_IDEMPOTENT_STAMP + _RETRY_STAMP
)

#: The claimed -> running statement, by (the class is idempotent, the retry
#: policy was resolved here and must be stamped).
_RUN_STATEMENTS: Final = frozendict(
    {
        (True, False): STMTS["run"],
        (False, False): STMTS["run-not-idempotent"],
        (True, True): STMTS["run-stamp-retry"],
        (False, True): STMTS["run-not-idempotent-stamp-retry"],
    }
)

# Terminal success. Epoch-fenced: if the reaper or an operator requeued this
# job while we ran, our (stale) completion is a no-op.
#
# Every transition OUT of an attempt (finished/dead-lettered/cancelled/retry/
# reschedule) advances run_epoch, for the reason db.build_requeue_sql
# documents: statements guarded ONLY by the epoch — checkpoints, events,
# mailbox sends, set-timeout — must stop applying the moment the row leaves
# the attempt, and a state guard alone does not stop them. The concrete
# leak this closes: a synchronous job thread the worker had to abandon is
# unstoppable and still holds a then-valid epoch.
# RETURNING cancel_requested as well as id: a completion that lands with a
# cancel still pending means the task never yielded at an await point for
# the cancellation to be delivered — the operator's cancel silently did
# nothing, and the caller logs that instead of recording plain success.
STMTS["finished"] = f"""UPDATE jorb
              SET state = 'finished',
                  result = $2,
                  run_epoch = run_epoch + 1,
                  finished_at = now(),
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $3
          RETURNING id, cancel_requested"""

# Same-row retry: back into the queue with backoff; jorb_history holds the
# per-attempt audit trail (recorded by trigger on the state change).
# Bumps run_epoch so the attempt being abandoned is fenced out immediately --
# a timed-out task may still be executing, and checkpoint writes are guarded
# by the epoch alone.
# Clears the dedupe keys (db.REQUEUE_CLEARS_KEYS states the rule once): the
# row is going back into 'queued', and a key whose collapse duty ended at the
# first claim must not re-enter jorb_pending_idx / jorb_debounce_idx on the
# way. pending_key is the one that can actually collide here -- a duplicate
# enqueued while this attempt ran is sitting in the index -- and the debounce
# columns are cleared beside it because this is ONE rule, not two.
STMTS["retry"] = f"""UPDATE jorb
              SET state = 'queued',
                  run_epoch = run_epoch + 1,
                  run_at = now() + $2::interval,
                  error_message = $3,
                  error_backtrace = $4,
                  error_count = error_count + 1,
                  timeout_at = NULL,
                  {db.REQUEUE_CLEARS_KEYS}
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $5
          RETURNING id"""

# Terminal failure: retries exhausted (or on_timeout='fail'). state='dead_lettered'
# IS where the dead letters are. Bumps run_epoch (see STMTS["finished"]): the
# execution being dead-lettered may still be alive in a thread.
STMTS["dead_lettered"] = f"""UPDATE jorb
              SET state = 'dead_lettered',
                  error_message = $2,
                  error_backtrace = $3,
                  error_count = error_count + 1,
                  run_epoch = run_epoch + 1,
                  finished_at = now(),
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $4
          RETURNING id"""

# Terminal success of a DAG node that DECIDED something about its downstream:
# STMTS["finished"] plus the decision, in the same write -- the branch it chose
# (Branch(...)), or that a short-circuit node returned False and everything
# after it is skipped. The jorb_dag_complete trigger then settles the run in
# this commit, so the decision and the skips it causes are one transaction.
STMTS["finished-decided"] = f"""UPDATE jorb
              SET state = 'finished',
                  result = $2,
                  branch = $3,
                  skips_downstream = $4,
                  run_epoch = run_epoch + 1,
                  finished_at = now(),
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $5
          RETURNING id, cancel_requested"""

# Whether a mapped node of the run expands over this DAG job ($1, node $2):
# such a node's list is expanded by the run's gate in the database, so its
# result stays inline even where the run keeps results in a store.
STMTS["mapped-over"] = """SELECT EXISTS (
                               SELECT 1
                                 FROM jorb_dependency d
                                 JOIN jorb w ON w.id = d.job_id
                                WHERE d.depends_on = $1
                                  AND w.map_source = $2)"""

# The DIRECT downstream nodes of a DAG job, by name: what a Branch may choose.
STMTS["downstream-nodes"] = """SELECT w.dag_node
                                 FROM jorb_dependency d
                                 JOIN jorb w ON w.id = d.job_id
                                WHERE d.depends_on = $1
                                  AND w.dag_node IS NOT NULL"""

# A DAG node that started its child run parks on it (pj.ChildDagRun): out of
# the attempt and into 'waiting', in the transaction that started the child,
# so the node holds no worker while the child runs and its outcome is the
# child's (jorb_dag_child_moved, jorb_release_dag). Fenced and epoch-bumped
# like every write that ends an attempt.
STMTS["park-on-child-run"] = f"""UPDATE jorb
              SET state = 'waiting',
                  run_epoch = run_epoch + 1,
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $2
          RETURNING id"""

# The child run a node already started (a node whose attempt is retried after
# the commit that started it finds it here rather than starting a second).
STMTS["child-run-of"] = """SELECT id, state FROM jorb_dag WHERE parent_job_id = $1"""

# A running job whose cancellation was requested and honored. Bumps
# run_epoch (see STMTS["finished"]): "honored" is the worker's view — a
# synchronous task that ignored the cancellation is still running in its
# thread, and this is what fences its writes out. Only a row that asked to
# be cancelled is: `cancel_requested` is the request, so a cancel the worker
# did not get from THIS row's request records nothing.
STMTS["cancelled"] = f"""UPDATE jorb
              SET state = 'cancelled',
                  run_epoch = run_epoch + 1,
                  finished_at = now(),
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $2
                AND cancel_requested
          RETURNING id"""

# Where a job's row stands after an outcome write whose acknowledgement may
# have been lost (see Worker._record_outcome): the state and epoch say
# whether the write that went unacknowledged is the one that landed.
STMTS["outcome-of"] = """SELECT id, state, run_epoch, cancel_requested
                           FROM jorb WHERE id = $1"""

#: Backoff for re-writing an outcome through a lost connection: the first
#: retry soon (a dropped socket is replaced on the next statement), then
#: doubling to a ceiling that keeps a long outage from becoming a busy loop.
OUTCOME_RETRY_FIRST_SECONDS: Final[float] = 0.1
OUTCOME_RETRY_MAX_SECONDS: Final[float] = 5.0

#: The state an outcome write moves a row to -> the attempt outcome
#: ``hyperdjango_jobs_attempts_total`` counts it as, once the write landed.
ATTEMPT_OUTCOME_OF_STATE: Final[frozendict[str, tuple[str, ...]]] = frozendict(
    {
        "finished": ATTEMPT_FINISHED,
        "queued": ATTEMPT_RETRIED,
        "dead_lettered": ATTEMPT_DEAD_LETTERED,
        "cancelled": ATTEMPT_CANCELLED,
        "skipped": ATTEMPT_SKIPPED,
    }
)


def _count_outcome(outcome: str) -> None:
    """Count an attempt outcome that landed, and a dead letter in the
    platform's family when it is one."""
    JOB_ATTEMPTS.inc_tuple(ATTEMPT_OUTCOME_OF_STATE[outcome])
    if outcome == DEAD_LETTERED:
        count_dead_lettered(DeadLetterSubsystem.JOBS)


class _OutcomeNotRecorded(BaseException):
    """A job's known outcome could not be written before the worker stopped.

    A BaseException, like the CancelledError it travels beside: it must pass
    the job's own ``except Exception`` failure handling untouched -- a lost
    outcome is not the job's failure."""


class _HookTimedOut(Exception):
    """A lifecycle hook ran past its class's ``Job.hook_timeout_seconds``: the worker
    stopped waiting for it (``Worker._call_hook``). Its own class so the
    log can name the bound rather than an anonymous TimeoutError -- which a
    hook's own code may raise, and which is then reported as raised."""


# Job.reschedule() and durable sleep: the task asked to run again later, so
# the requeue wins over normal completion. Fenced like every other
# state-changing write: a superseded attempt must not be able to requeue a
# job the live attempt is still running (the winner's fenced completion
# would then no-op and its result would be lost).
# Bumps run_epoch (see STMTS["finished"]): the row is back in the queue the
# moment this commits, so the execution that asked to be rescheduled is no
# longer entitled to write — "run me again later, from the top" abandons
# the current attempt by definition.
# Clears the dedupe keys for the reason STMTS["retry"] does, and it is the
# same reason word for word: this statement puts the row back into 'queued',
# so a pending_key whose duty ended at the first claim would re-enter
# jorb_pending_idx on the way -- and a duplicate enqueued while the job ran
# is sitting in that index already. Unfenced, a durable sleep() inside a
# job whose key was re-armed mid-run raised a unique violation from the
# SLEEP, which is the one place a job has no failure handler for it.
STMTS["reschedule"] = f"""UPDATE jorb
              SET state = 'queued',
                  run_epoch = run_epoch + 1,
                  run_at = now() + $2::interval,
                  {db.REQUEUE_CLEARS_KEYS}
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $3
          RETURNING id"""

# Wake jobs waiting on a group: when ZERO jobs in run_group $1 are
# unfinished, everything waiting on that group becomes claimable.
#
# NOT EXISTS, never `0 = count(*)`: a count must visit EVERY member of the
# group before it can say zero, and this statement runs on the completion
# path of every grouped job — count made a fan-out of N cost O(N²) index
# reads across its lifetime. NOT EXISTS stops at the first unfinished
# member, which is O(1) for all N-1 completions that don't wake anyone.
#
# Clears pending_key on the way in (db.WAKE_CLEARS_KEYS): 'waiting' is
# outside jorb_pending_idx, so several waiters of one group may legally hold
# the same key, and this is ONE update over all of them -- carrying the key
# into 'queued' would violate the index and roll back the wake of every OTHER
# waiter in the group along with it.
# A waiter parked on a DXE wait of its own (wake_on set: it ran, its dependency
# long met) is that wait's to wake, never a dependency's: both wakes skip it.
STMTS["enqueue-next-if-peer-group-is-finished"] = f""" UPDATE jorb
            SET state = 'queued',
                {db.WAKE_CLEARS_KEYS}
                updated_at = now()
            WHERE id IN (
                SELECT id FROM jorb
                WHERE waitfor_group = $1
                   AND state = 'waiting'
                   AND wake_on IS NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM jorb g
                       WHERE g.run_group = $1
                          AND g.state != 'finished'
                   )
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id"""

# Wake jobs waiting on a single upstream job we just finished. Clears
# pending_key for the reason the group wake above does.
#
# THE GATE READS THE UPSTREAM ROW BY PRIMARY KEY AND COMPARES ITS STATE
# OUTSIDE THE LOOKUP. Written as `EXISTS (... WHERE u.id = $1 AND u.state =
# 'finished')`, the state test implies jorb_finished_retention_idx's predicate,
# so that partial index is a legal access path for the probe -- and whenever
# the statistics say the finished slice is empty (a table ANALYZEd while
# empty, a queue whose history retention just swept), the planner takes it,
# filtering on id: a walk of every finished entry, dead ones included, on the
# completion of EVERY job. Measured at 10,500 buffers per completion against
# 3 for the primary key, and it is the slow mode of `hyper jobs bench e2e`.
# With the state compared to the looked-up value, no partial index on state
# is implied, so the primary key is the only index the probe can use. Same
# answer: no such row is NULL, and NULL = 'finished' wakes nobody.
STMTS["enqueue-next-self-finished"] = f""" UPDATE jorb
            SET state = 'queued',
                {db.WAKE_CLEARS_KEYS}
                updated_at = now()
            WHERE id IN (
                SELECT id FROM jorb
                WHERE waitfor_job = $1
                   AND state = 'waiting'
                   AND wake_on IS NULL
                   AND (SELECT u.state FROM jorb u WHERE u.id = $1) = 'finished'
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id"""

# DXE primitives (see hyperdjango/jobs/dxe.py for semantics)
STMTS["load-steps"] = dxe.LOAD_STEPS_SQL
STMTS["record-step"] = dxe.RECORD_STEP_SQL
STMTS["compact-fence"] = dxe.COMPACT_FENCE_SQL
STMTS["compact-steps"] = dxe.COMPACT_STEPS_SQL
STMTS["set-event"] = dxe.SET_EVENT_SQL
STMTS["get-event"] = dxe.GET_EVENT_SQL
STMTS["send"] = dxe.SEND_SQL
STMTS["recv"] = dxe.RECV_SQL
STMTS["stream-append"] = dxe.STREAM_APPEND_SQL
STMTS["wait-recv"] = dxe.WAIT_RECV_SQL
STMTS["wait-job-states"] = dxe.WAIT_JOB_STATES_SQL
STMTS["wait-dag-run-state"] = dxe.WAIT_DAG_RUN_STATE_SQL
STMTS["latch-job-awaited"] = dxe.LATCH_JOB_AWAITED_SQL
STMTS["latch-dag-awaited"] = dxe.LATCH_DAG_AWAITED_SQL
STMTS["wake-if-answered"] = dxe.WAKE_IF_ANSWERED_SQL
STMTS["park-lock"] = dxe.PARK_LOCK_SQL

# A DXE wait that found nothing PARKS the job: out of the attempt into
# 'waiting', with what it waits on and its deadline in the row's wake columns
# (dxe's parked-waits section), holding no worker until the writer of that
# thing wakes it (jorb_wake_parked), the park's re-check does
# (STMTS["wake-if-answered"], the next statement of the same transaction), or
# the monitor's sweep does. Fenced and epoch-bumped like every write that ends
# an attempt. ($1 id, $2 epoch, $3 wake_on, $4 wake_target, $5 wake_key,
# $6 wake_at)
STMTS["park"] = f"""UPDATE jorb
              SET state = 'waiting',
                  run_epoch = run_epoch + 1,
                  timeout_at = NULL,
                  wake_on = $3,
                  wake_target = $4,
                  wake_key = $5,
                  wake_at = $6,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $2
          RETURNING id"""

# A job that ended itself 'skipped': a Sensor whose condition did not hold
# within its timeout and whose class says skip (Sensor.on_timeout). Terminal,
# fenced and epoch-bumped like STMTS["finished"]; a DAG node's skip settles its
# run (jorb_dag_complete), whose downstream follows its trigger rules.
STMTS["skipped"] = f"""UPDATE jorb
              SET state = 'skipped',
                  error_message = $2,
                  run_epoch = run_epoch + 1,
                  finished_at = now(),
                  timeout_at = NULL,
                  updated_at = now()
              WHERE id = $1
                AND {lifecycle.IN_FLIGHT_ROW_GUARD_SQL}
                AND run_epoch = $3
          RETURNING id"""

# Publish (or withdraw) this worker's demand for jorb_enqueued wakeups.
# `idle IS DISTINCT FROM $2` makes a redundant call a no-op at the server:
# the flag must be written on the busy<->parked TRANSITION only, or the fix
# would have traded one NOTIFY per enqueue for one UPDATE per poll.
STMTS["worker-idle"] = """UPDATE jorb_worker
              SET idle = $2, updated_at = now()
              WHERE id = $1
                AND idle IS DISTINCT FROM $2"""

# Worker registry (run by the registration and the heartbeat, on the same
# Database as every other statement).
#
# `capabilities`, `priority_ceiling` and `app_version` are published together because
# together they are the whole of what this worker will claim -- jorb_claim()
# filters on `capability = ANY($2)`, `priority <= $3` and a job's app_version
# matching this one, and all three values live in this process and nowhere
# else. Publishing only the first left "this job's priority is above every live
# worker's ceiling" unanswerable at runtime, which is the platform's quietest
# failure: the job stays queued forever without ever failing, and a job pinned
# to a version nobody runs is the same silence by a different door. All three
# are STARTUP constants, so they are written here and never again -- the
# heartbeat below rewrites only what changes.
#
# `version` is a different column and a different fact: the platform release
# this process imported (the engine is part of it), not the application code
# it runs (`app_version`).
WORKER_REGISTER_SQL = """INSERT INTO jorb_worker
        (host, pid, queue, capabilities, priority_ceiling, app_version, version,
         job_threads)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id"""
# The heartbeat carries the job-thread saturation with it. A worker whose pool
# is full of abandoned threads refuses to claim (see _too_many_abandoned_
# threads) but goes on beating, so every liveness signal the platform has says
# it is fine while it does nothing -- and the only place that condition was
# visible was that worker's own log. Publishing it HERE is what makes it
# visible everywhere else, and it costs nothing: this UPDATE already runs
# every heartbeat_interval_seconds, the columns are on the row being written, and
# jorb_worker has one row per worker with no index over either column.
WORKER_HEARTBEAT_SQL = """UPDATE jorb_worker
           SET last_seen_at = now(),
               job_threads = $2,
               job_threads_abandoned = $3,
               updated_at = now()
         WHERE id = $1"""
# Retiring clears idle in the same statement: a worker that exits while
# marked idle would otherwise keep this queue's notifications switched on
# for every enqueue until the monitor swept it.
WORKER_SHUTDOWN_SQL = (
    "UPDATE jorb_worker SET shutdown_at = now(), idle = FALSE, updated_at = now() "
    "WHERE id = $1"
)


def _runs_on_the_loop(job_class: type[Job]) -> bool:
    """Whether calling ``job_class(...).perform()`` only creates a coroutine
    or an async generator -- runs no job code -- so the worker may call it on
    its loop instead of handing it to a thread.

    True for an ``async def perform`` override, and for the default
    ``perform`` over an ``async def task`` (coroutine or async generator). A
    synchronous ``perform`` override or a synchronous ``task`` may block, so
    it is False --
    including a sync ``task`` that happens to return a coroutine, which the
    thread path awaits as it always has.
    """
    perform = job_class.perform
    if perform is not Job.perform:
        return inspect.iscoroutinefunction(perform)
    task = job_class.task
    return inspect.iscoroutinefunction(task) or inspect.isasyncgenfunction(task)


def _retry_refusal(
    klass: Job | None, exc: BaseException | None, timed_out: bool
) -> str:
    """Why the job's class refuses a retry of this failure ("" when it does
    not): see Job.retry_on and Job.idempotent."""
    if klass is None:
        return ""
    cls = type(klass)
    if timed_out:
        if not cls.idempotent and not _runs_on_the_loop(cls):
            return (
                "not retried: the job is not idempotent and its timed-out "
                "attempt's thread may still be running"
            )
        return ""
    if cls.retry_on is not None and not isinstance(exc, cls.retry_on):
        names = ", ".join(t.__name__ for t in cls.retry_on)
        return f"not retried: {type(exc).__name__} is not in retry_on ({names})"
    return ""


#: The worker's spans: one per job run, ``job <Class>`` (_execute_in_span).
_TRACER: Final = Tracer("hyperdjango.jobs")


def _job_context(job: dict[str, Any]) -> contextvars.Context:
    """The context a job runs in: inside the tenant its row was enqueued
    under (the ``tenant_*`` columns; none: unscoped), and under the enqueuing
    span when the row carries one (``trace``). Tenant columns that do not
    read back as a reference fail the job by name (``TenantColumns.stored``
    / ``TenantColumns.ref``) rather than running it in the wrong one."""
    tenant = TenantColumns.stored(
        job["tenant_kind"],
        job["tenant_id"],
        job["tenant_hierarchy"],
        job["tenant_slug"],
    ).ref()
    ctx = context_in_tenant(tenant)
    trace: str | None = job["trace"]
    if trace is not None:
        continue_in(ctx, trace)
    return ctx


@dataclass(frozen=True, slots=True)
class _Decision:
    """What a DAG node's answer decided about its downstream: the result
    stored, the direct downstream nodes it chose (None: no branch), and
    whether everything downstream is skipped (a short-circuit's False)."""

    result: JSONValue
    branch: list[str] | None
    skips_downstream: bool


class JobClassRefused(LookupError):
    """A row named a job class outside what its worker may resolve."""


class JobPackageImportFailed(ImportError):
    """A declared job package (``[worker] jobs``) did not import at start."""


@dataclass(slots=True)
class JobClassResolver:
    """Dotted job-class paths, resolved to Job subclasses once and cached.

    Its own object, not a worker's: resolving a class needs no database and
    no queue, so hyper jobs bench drives it directly instead of building a worker
    it never runs. ``cache`` and ``mtimes`` are the mechanism (hyper jobs bench's
    resolve arms drive each of their branches).

    One resolver serves every worker thread of a fleet (``hyperdjango.jobs.fleet``):
    the cache is the process's, so a class is located once however many
    workers run it, and under ``--reload`` a changed module is re-imported
    ONCE. Per-worker resolvers each saw the new mtime and each re-imported the
    module, re-executing it under the jobs the other workers were running
    from it. The reload is taken under ``_reload_lock`` and re-checked inside
    it, so the workers that saw the change while one of them reloaded find it
    done. A cache hit takes no lock.
    """

    reload_jobs: bool = False
    #: The packages a row's ``job_name`` may be IMPORTED from (``[worker]
    #: jobs`` / ``--jobs``). A class the process has already defined -- it
    #: registered itself, see :class:`~hyperdjango.jobs.registry.JobRegistry` --
    #: resolves wherever it lives; any other path must lie in one of these,
    #: or it is refused by name. The row's text never chooses what module a
    #: worker imports: an operator who can write a schedule or a job row
    #: could otherwise make every worker import any module on its path.
    #: ``("*",)`` (:data:`~hyperdjango.jobs.config.ANY_IMPORTABLE_JOB` alone)
    #: is the explicit opt-in back to the original engine's resolution:
    #: any importable dotted path is imported -- the deployment has decided
    #: that whoever writes its rows may name any module -- and a path that is
    #: not a Job subclass is still refused by name.
    packages: tuple[str, ...] = ()
    cache: dict[str, type[Job]] = field(default_factory=dict)
    mtimes: dict[str, float] = field(default_factory=dict)
    _reload_lock: threading.Lock = field(default_factory=threading.Lock)
    #: Set once :meth:`import_declared` has imported every declared package.
    _imported: bool = False

    def __post_init__(self) -> None:
        check_job_packages(self.packages)

    def import_declared(self) -> None:
        """Import every declared job package, once per resolver.

        A job with a declared name (``@job(name=...)``) is resolved from the
        registry ONLY -- a bare name is never imported -- so its class must
        have registered before a row naming it is claimed. Importing each
        declared package (or module) at the worker's start is what registers
        them: a package's ``__init__`` imports the modules whose named jobs it
        offers, or the module is declared itself. The any-import wildcard
        names nothing to import. A declared entry that does not import is
        refused here, by name, rather than as every job of it failing later.
        """
        if self._imported:
            return
        with self._reload_lock:
            if self._imported:
                return
            for package in self.packages:
                if package == ANY_IMPORTABLE_JOB:
                    continue
                try:
                    importlib.import_module(package)
                except ImportError as exc:
                    raise JobPackageImportFailed(
                        f"declared job package {package!r} ([worker] jobs / "
                        f"--jobs) does not import: {exc}"
                    ) from exc
            self._imported = True

    @property
    def resolves_any_import(self) -> bool:
        """Whether any importable path resolves (``jobs = ["*"]``)."""
        return ANY_IMPORTABLE_JOB in self.packages

    def resolve(self, klassName: str) -> type[Job]:
        """Resolve a dotted job-class path to a class object.

        Classes are resolved once and cached: importing is a filesystem
        stat + compile + module execution, and doing that per job costs
        throughput and re-runs arbitrary module-level code every time.

        With ``reload_jobs`` (the ``--reload`` dev flag) the module is
        re-imported only when its source file changes on disk, so an edit
        takes effect on the next job without paying import cost — or
        re-executing module side effects — on every job.
        """
        cached = self.cache.get(klassName)
        # The class's own module once located: a declared name says nothing
        # about where its class lives (and a moved module is the point of one).
        module_name = (
            cached.__module__
            if cached is not None
            else ".".join(klassName.split(".")[:-1])
        )

        def source_mtime() -> float:
            module = sys.modules.get(module_name)
            source = module.__dict__.get("__file__") if module else None
            if source:
                # ONE stat syscall, where exists()+getmtime() was two. That is
                # NOT a speedup, and the number is here so nobody re-derives it
                # from first principles: measured by `hyper jobs bench resolve` (the
                # reload_check arm, 3 interleaved pairs, spread 1-6%), the
                # os.path pair ran 5.29 us/job and this runs 5.71 us/job. The
                # Path() allocation costs more than the stat() it saves.
                #
                # Kept anyway, deliberately: 0.43 us lands only on the --reload
                # dev flag (the cached arm production actually runs measured
                # 0.485 us/job before and after), it is 0.012% of the per-job
                # budget, and docs/SCALE.md's "the check costs ~5.5 us" holds
                # for both. Consistency with the rest of the tree beats it.
                try:
                    return Path(source).stat().st_mtime
                except OSError:
                    return 0.0
            return 0.0

        if (
            self.reload_jobs
            and cached is not None
            and source_mtime() > self.mtimes.get(klassName, 0.0)
        ):
            with self._reload_lock:
                # Another worker may have reloaded it while this one waited:
                # then the baseline is already the new mtime and the cache
                # holds the new class. The reload, the fresh lookup and the
                # new baseline all happen under the lock, so no waiter ever
                # sees the module reloaded but its baseline not yet moved.
                if source_mtime() > self.mtimes.get(klassName, 0.0):
                    logger.info(f"Reloading changed job module {module_name}")
                    importlib.reload(sys.modules[module_name])
                    self.cache[klassName] = self._locate(klassName)
                    self.mtimes[klassName] = source_mtime()
                return self.cache[klassName]
        if self.reload_jobs and cached is not None:
            # Read again AFTER the staleness check: a reload another worker
            # finished between this call's first read and its check moved the
            # baseline (so the check said "unchanged") and replaced the class
            # (written before the baseline), and the first read is the old one.
            cached = self.cache[klassName]

        if cached is None:
            cached = self._locate(klassName)
            self.cache[klassName] = cached
            # baseline AFTER importing: before the import the module is not
            # in sys.modules, so its mtime would read as 0 and the very next
            # lookup would look "changed"
            if self.reload_jobs:
                self.mtimes[klassName] = source_mtime()

        return cached

    def _locate(self, klassName: str) -> type[Job]:
        """The registered class, else an import from an allowed package;
        refuse anything else, and anything but a Job subclass."""
        registered = job_registry.get(klassName)
        if registered is not None:
            return registered
        if "." not in klassName:
            # A bare name is a declared job name (@job(name=...)), resolved
            # from the registry only -- never imported, under any packages
            # setting, the wildcard included: a row's text never chooses a
            # module to import.
            raise JobClassRefused(
                f"{klassName} is not a job name this worker has registered: a "
                f"job declaring @job(name={klassName!r}) registers when its "
                f"module is imported, and this worker imports its job packages "
                f"({', '.join(self.packages) or 'none declared'}) at start -- "
                f"name the package (or module) that declares it in [worker] "
                f"jobs (or --jobs)"
            )
        if not self.resolves_any_import and not any(
            klassName == package or klassName.startswith(package + ".")
            for package in self.packages
        ):
            raise JobClassRefused(
                f"{klassName} is not a job class this worker has loaded, and "
                f"its module is outside the worker's job packages "
                f"({', '.join(self.packages) or 'none declared'}): name its "
                f"package in [worker] jobs (or --jobs), import it where the "
                f"worker starts, or opt in to any importable path with "
                f"jobs = ['{ANY_IMPORTABLE_JOB}']"
            )
        located = pydoc.locate(klassName)
        if not located:
            raise FileNotFoundError(
                f"Job class not found: {klassName}; search path: {sys.path}"
            )
        if not (isinstance(located, type) and issubclass(located, Job)):
            raise TypeError(
                f"{klassName} is not a Job subclass (hyperdjango.jobs.Job; got {located!r})"
            )
        return located


def result_store_of(
    job: dict[str, Any], job_class: type[Job], run: RunContext | None
) -> StoredResults | None:
    """Where the claimed ``job``'s result goes: its class's store, else
    its DAG run's (by the name the run recorded), else None (inline). A
    run's store this process does not declare is
    :class:`~hyperdjango.jobs.stored_results.StoredResultMissing`, by
    name: the result must not go to JSONB instead."""
    if job_class.result_store is not None:
        return job_class.result_store
    name = None if run is None else run.result_store
    if name is None:
        return None
    store = result_stores.get(name)
    if store is None:
        raise StoredResultMissing(
            f"its DAG run keeps node results in store {name!r}, which this "
            f"process does not declare: import the module declaring "
            f"@dag(result_store=StoredResults(..., name={name!r})) in the worker"
        )
    return store


@dataclass
class Worker:
    """A PostgreSQL job executor: one queue, one job at a time, on its own loop.

    ``hyper jobs worker`` runs a fleet of these as threads of one process
    (``hyperdjango.jobs.fleet``); a test or an embedding application runs one on a
    loop of its own.

    Claims by queue/priority/run_at/capability, executes the job class
    named on the row, and drives the full job lifecycle (running, retries
    with backoff, terminal crash into the dead letters, cancellation, dependency
    wakeups)."""

    #: The PostgreSQL URL this worker opens its Database at (``run()``), unless
    #: one was handed in as ``database``.
    database_url: str
    qname: str
    capabilities: tuple[str]
    #: This worker's place in its fleet (0..n-1; ``hyperdjango.jobs.fleet``),
    #: named in its job threads. Not the registry id (``worker_id``).
    fleet_index: int
    poll_interval_seconds: float = db.DEFAULT_POLL_INTERVAL_SECONDS
    # This worker's priority CEILING: it claims jobs with priority <= this and
    # is blind to everything above it (lower priority is more urgent). Set from
    # `hyper jobs worker --priority-ceiling`; the default is shared with the client, which refuses
    # to enqueue above it (see enqueue_rules.DEFAULT_PRIORITY_CEILING).
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    # The APPLICATION code version this worker advertises (`hyper jobs worker
    # --app-version`, else the config file's `app_version`). None -- the
    # default -- means it advertises none, and jorb_claim() then admits it
    # only jobs that are not pinned to a version. A pinned job is admitted
    # only to a worker whose value equals the job's, so the pin is the JOB's
    # to declare and this is how the fleet answers it.
    app_version: str | None = None
    #: Set by :meth:`request_stop`; the loop finishes the job it is running
    #: and claims nothing more.
    stop: bool = False
    #: The PROCESS this worker runs in, recorded on every job it claims
    #: (``jorb.worker_pid``): every worker thread of a fleet shares it, and
    #: the registry id (``worker_id``) is what tells them apart.
    pid: int = field(default_factory=lambda: os.getpid())
    node: str = field(default_factory=lambda: platform.node())
    # Scratch space for JOB CODE, untouched by the platform: a plain dict per
    # WORKER (not per process -- the workers of a fleet are threads of one
    # process, and each has its own), for objects a job wants to build once
    # and reuse across runs (an HTTP session, a warmed client, a compiled
    # model). Reached as `self.s.cache` from inside a task -- see
    # docs/writing-jobs.md. It is never read here, and nothing clears it: a
    # worker owns it for its whole life, so anything with a close() belongs to
    # the job code that put it there.
    cache: dict[str, Any] = field(default_factory=dict)
    #: Attempts before terminal 'dead_lettered' for a job whose enqueue (or
    #: DAG node) and class name none: the last step of the resolution order
    #: (retry_strategies.resolve_retry_columns) before the engine default.
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    #: The deadline of a job whose enqueue and class name none (1 hour);
    #: None: no timeout. 0 is refused (enqueue_rules.check_timeout_seconds).
    default_timeout_seconds: float | None = 3600.0
    heartbeat_interval_seconds: float = db.DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    # Size of this worker's own job-thread pool, and therefore the number of
    # ABANDONED job threads it tolerates before it stops claiming and says so.
    # A worker runs one job at a time, so anything above 1 is headroom for
    # timed-out synchronous jobs whose threads cannot be stopped. See
    # _too_many_abandoned_threads.
    job_threads: int = 8
    # re-import a job's module when its source changes (development loop);
    # off by default so production never re-executes module code per job
    reload_jobs: bool = False
    #: The job-class resolver this worker uses: the fleet's shared one, so a
    #: class is located once per process and a changed module re-imported
    #: once (see :class:`JobClassResolver`); None builds this worker its own,
    #: over ``job_packages``.
    resolver: JobClassResolver | None = None
    #: The packages job classes may be imported from when this worker builds
    #: its own resolver (see ``JobClassResolver.packages``).
    job_packages: tuple[str, ...] = ()
    #: Housekeeping this worker runs when it finds nothing to claim: its
    #: fleet's, shared by every worker of it (``hyperdjango.jobs.idle``); None, none.
    idle_jobs: IdleJobs | None = None
    #: The resources a task's resource parameters are injected from when a
    #: job is claimed (``hyperdjango.jobs.resources``): its queue's
    #: providers, shared by every worker of the fleet. None: none -- a job
    #: needing one is dead-lettered at claim, naming it.
    resources: JobResources | None = None
    #: The threads this worker's loop offloads its statements to (see
    #: ``mark_loop_multiplexing``): a fleet gives each worker its own, so the
    #: workers' statements never queue behind each other or share a lock;
    #: None is the process's shared DB executor (a worker embedded in
    #: someone else's loop). The fleet owns it and closes it.
    db_offloader: BlockingOffloader | None = None
    #: The pool size ``run()`` opens its Database with when none was handed
    #: in; None is the platform's default. Every worker of a fleet asks for
    #: the same size at the same URL, so they share ONE pool (the pool
    #: registry keys on both), sized by the fleet for all of their threads.
    pool_max_size: int | None = None

    # --- runtime state (populated by run(); declared so every attribute
    # exists from construction and is type-checked, never probed for) ---
    #: The ONE platform Database every statement of this worker runs on --
    #: the claim, the job's lifecycle writes, the DXE primitives, the registry
    #: and the heartbeat. ``run()`` opens it at ``database_url`` (and closes
    #: it) unless one was handed in, which then stays the caller's to close.
    #: There is no reconnect loop: pg.zig replaces a failed connection on the
    #: next statement, and a statement that failed is never re-sent here.
    database: Database | None = None
    _owns_database: bool = False
    #: The LISTEN receivers (enqueue wakeups, cancel requests) this worker's
    #: loop holds on the process's listener; closed when ``run()`` ends.
    _subscriptions: list[Subscription] = field(default_factory=list)
    #: The install this worker's Database reaches (``db.install_of``): the
    #: notifications it acts on are the ones naming it.
    install: str = ""
    worker_id: int | None = None  # jorb_worker.id once registered
    processed: int = 0
    errors: int = 0
    # wakeup + cancellation coordination
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    #: The loop run() is running on, so request_stop() from ANOTHER thread can
    #: wake it (an asyncio.Event is only safe to set from its own loop).
    _loop: asyncio.AbstractEventLoop | None = None
    # last value published to jorb_worker.idle, tracked in memory so the
    # flag is written only when it changes (see _set_idle)
    _idle: bool = False
    _current_job_id: int | None = None
    #: A statement of the claim loop failed on the database (a restart, a
    #: failover): a claim may have committed with its answer lost. The next
    #: poll takes back any such claim first (STMTS["release-lost-claims"]).
    _claims_unsettled: bool = False
    _exec_task: asyncio.Task[Any] | None = None
    _cancel_current: bool = False
    #: The running attempt's log (attempt_logs): written before its outcome
    #: is recorded, so a reader that sees the outcome sees every line.
    _attempt_log: AttemptLog | None = None
    #: The worker's attempt-log writer (_attempt_log_loop), beside the
    #: heartbeat and stopped with it.
    _log_task: asyncio.Task[None] | None = None
    # the registry heartbeat: its own task on this worker's loop, writing
    # through the same Database (a job that blocks the loop stops it too --
    # that is the loop, not the connection)
    _hb_task: asyncio.Task[None] | None = None
    # resolved job classes (importing per job is a real cost) and the source
    # mtimes --reload watches: see JobClassResolver
    _resolver: JobClassResolver = field(init=False)
    # this worker's OWN thread pool for running job code, plus the futures of
    # every thread it has started (see live_job_threads)
    _threads: ContextIsolatingExecutor | None = None
    _job_threads: list[ThreadFuture[Any]] = field(default_factory=list)
    # the one of those futures the worker is still WAITING on, if any (see
    # _abandoned_job_threads); None whenever no job is running here
    _running_thread: ThreadFuture[Any] | None = None
    # monotonic instant this worker started refusing to claim, and when it
    # last said so (see _too_many_abandoned_threads)
    _refusing_since: float | None = None
    _refusal_logged: float = 0.0
    # when this worker last reported queued work it cannot see -- above its
    # priority ceiling, or pinned to an app_version it does not advertise.
    # ONE instant for both causes, because they share the once-a-minute gate
    # (see _report_hidden_work).
    _hidden_reported: float = 0.0

    # ------------------------------------------------------------------
    # the database and its LISTEN receivers
    # ------------------------------------------------------------------

    def _db(self) -> Database:
        """This worker's Database. Refused by name before ``run()`` opened one
        (or a caller handed one in): a statement with nowhere to go is a bug,
        never a silent no-op."""
        if self.database is None:
            raise RuntimeError(
                f"worker on queue {self.qname!r} has no Database yet: run() "
                f"opens one at database_url, or pass database= to Worker"
            )
        return self.database

    async def _open_database(self) -> None:
        """Open this worker's Database at ``database_url`` unless one was
        handed in. ONE Database for everything this worker does -- there is
        no second private connection for the heartbeat, and no per-statement
        reconnect: pg.zig replaces a failed connection on the next statement,
        and a statement that failed raises to its caller exactly once."""
        if self.database is not None:
            return
        self.database = await db.open_database(
            self.database_url, max_size=self.pool_max_size
        )
        self._owns_database = True

    async def _listen(self) -> None:
        """LISTEN for enqueue wakeups and cancellation requests.

        Through the process's LISTEN hub: one native listener per database,
        any number of receivers per channel, so every worker loop in the
        process gets the NOTIFY (a second private LISTEN of the same channel
        used to be ignored). Each receiver runs on THIS worker's loop
        (``on_loop``), never on the listener's thread -- an ``asyncio.Event``
        and a task's ``cancel()`` are only safe from their own loop.

        ``jorb_enqueued`` only arrives while this worker has published
        ``jorb_worker.idle`` (see _set_idle); LISTENing costs nothing when
        nothing is sent, and the poll in run() covers a missed wakeup.

        Returns once the LISTENs are live on the server. ``subscribe``
        returns before they are, and this worker registers (and may park,
        publishing its demand) straight after: demand published while the
        LISTEN is still in flight is answered by a NOTIFY that reaches
        nobody, and the job waits out a whole poll interval."""
        loop = asyncio.get_running_loop()
        url = self._db().url
        self.install = await db.install_of(self._db())
        self._subscriptions = [
            subscribe(url, db.CHANNEL_ENQUEUED, on_loop(loop, self._on_enqueue)),
            subscribe(url, db.CHANNEL_CANCEL, on_loop(loop, self._on_cancel)),
        ]
        if not await until_delivering(
            url, timeout_seconds=db.LISTEN_READY_TIMEOUT_SECONDS
        ):
            logger.warning(
                f"[{self.qname}:{self.priority_ceiling}] the LISTEN connection is not live "
                f"after {db.LISTEN_READY_TIMEOUT_SECONDS:g}s; until it is, enqueue "
                f"wakeups and cancellation requests may be missed (claim "
                f"latency is the {self.poll_interval_seconds:g}s poll interval)"
            )

    def _unlisten(self) -> None:
        """Close this worker's LISTEN receivers (idempotent)."""
        for subscription in self._subscriptions:
            subscription.close()
        self._subscriptions = []

    def _on_enqueue(self, payload: str) -> None:
        """A job entered a queue some parked worker wants; wake if it is
        this install's queue and ours."""
        notice = db.notice_for(self.install, payload)
        if notice is not None and notice["queue"] == self.qname:
            self._wake.set()

    def _on_cancel(self, payload: str) -> None:
        """An operator asked a RUNNING job of this install to stop; cancel it
        if it is ours. Another install's job with the same id is not."""
        notice = db.notice_for(self.install, payload)
        if (
            notice is not None
            and self._current_job_id is not None
            and notice["id"] == self._current_job_id
            and self._exec_task is not None
            and not self._exec_task.done()
        ):
            self._cancel_current = True
            self._exec_task.cancel()

    # ------------------------------------------------------------------
    # worker registry + heartbeat
    # ------------------------------------------------------------------

    async def _register_worker(self) -> None:
        try:
            await self._try_register()
        except DatabaseError as e:
            # Unregistered is a DEGRADED mode, not a cosmetic one: claims
            # carry no worker_id (dead-worker recovery cannot see this
            # worker's jobs), and _set_idle never arms the enqueue wakeup,
            # so claim latency is the full poll interval. Say all of that,
            # and keep retrying from the heartbeat loop instead of giving
            # up at startup forever.
            logger.warning(
                f"Worker registry unavailable "
                f"({e.operator_message('registering the worker')}); running UNREGISTERED — "
                f"claims carry no owner (dead-worker recovery cannot requeue "
                f"this worker's jobs) and enqueue wakeups are off (claim "
                f"latency is the poll interval). Registration will be "
                f"retried every {self.heartbeat_interval_seconds:g}s."
            )
            self.worker_id = None
        self._hb_task = asyncio.create_task(self._heartbeat_loop())
        self._log_task = asyncio.create_task(
            self._attempt_log_loop(
                float(get_setting("JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS"))
            )
        )

    async def _attempt_log_loop(self, interval_seconds: float) -> None:
        """Write the running attempt's buffered log lines every
        ``interval_seconds``, for the worker's life: one task per worker, not
        per attempt, so a job that logs nothing costs nothing here. A write
        is shielded (``AttemptLog.write``): cancelling this loop never loses
        the lines a write took."""
        while not self.stop:
            await asyncio.sleep(interval_seconds)
            attempt_log = self._attempt_log
            if attempt_log is not None:
                await attempt_log.write(self._db())

    async def _try_register(self) -> None:
        self.worker_id = await self._db().query_val(
            WORKER_REGISTER_SQL,
            self.node,
            self.pid,
            self.qname,
            list(self.capabilities),
            self.priority_ceiling,
            self.app_version,
            __version__,
            self.job_threads,
        )
        # The fresh jorb_worker row starts idle=FALSE (its schema default).
        # While unregistered, _set_idle only updated the in-memory flag, so
        # it may be True now -- which would make the busy<->parked guard
        # think the DB already reflects "idle" and never write it, leaving
        # this worker invisible to the jorb_enqueued gate for life. Align the
        # in-memory flag with the row so the next park actually publishes.
        self._idle = False

    async def _heartbeat_loop(self) -> None:
        failures = 0
        while not self.stop:
            try:
                if self.worker_id is None:
                    # registration failed earlier; this is the retry
                    await self._try_register()
                    logger.info(
                        f"Worker registered (id {self.worker_id}); leaving "
                        f"unregistered mode"
                    )
                else:
                    # One statement, three columns: liveness and the reason
                    # this worker might be alive without working. See
                    # WORKER_HEARTBEAT_SQL for why the second belongs here.
                    await self._db().execute(
                        WORKER_HEARTBEAT_SQL,
                        self.worker_id,
                        self.job_threads,
                        self._abandoned_job_threads(),
                    )
                if failures:
                    logger.info(
                        f"Worker heartbeat restored after {failures} failure(s)"
                    )
                failures = 0
            except DatabaseError as e:
                # NEVER silent: a worker whose heartbeat flatlines looks dead
                # to the monitor, which requeues its in-flight jobs while it
                # is still running them. Rate-limited so an outage does not
                # write a line per interval forever.
                failures += 1
                if failures == 1 or failures % 6 == 0:
                    logger.warning(
                        f"Worker heartbeat failing ({failures} consecutive: "
                        f"{e.operator_message('the heartbeat')}); the monitor "
                        f"will treat this worker as dead "
                        f"after liveness_grace_seconds"
                    )
            await asyncio.sleep(self.heartbeat_interval_seconds)

    async def _set_idle(self, idle: bool) -> None:
        """Publish (or withdraw) this worker's demand for enqueue wakeups.

        ``jorb_enqueued`` is only notified when some worker on the queue has
        this flag set (see hyperdjango/jobs/models.py JORB_NOTIFY), so this IS the subscription. The
        ordering around it is the correctness argument, and it is the reason
        run() publishes idle BEFORE its last claim rather than after:

            set idle = TRUE  ->  claim  ->  got a job? clear idle and run it
                                        ->  got nothing? sleep on the wakeup

        An enqueue whose gate runs after this commit sees us and notifies us.
        An enqueue that committed before the following claim's snapshot is
        found by that claim. There is no order in which a job is both unseen
        and unannounced, apart from the sub-millisecond gap between an
        enqueue's WAL flush and its visibility -- which the unconditional
        poll every ``poll_interval_seconds`` covers. A missed wakeup costs latency,
        never a lost job.

        The write happens only on the busy<->parked transition (tracked here
        and again in the WHERE clause), so a busy worker never writes it and
        a parked worker writes it once.
        """
        if self._idle == idle:
            return
        if self.worker_id is None:
            # unregistered (registry was unavailable at startup): there is no
            # row to publish demand on, so this worker relies on its poll.
            self._idle = idle
            return
        await self._db().execute(STMTS["worker-idle"], self.worker_id, idle)
        self._idle = idle

    # ------------------------------------------------------------------
    # job threads: the pool, and what happens when abandoned ones pile up
    # ------------------------------------------------------------------

    def _thread_pool(self) -> ContextIsolatingExecutor:
        """This worker's OWN pool for running job code.

        Job code used to go to the event loop's *default* executor, which is
        shared with everything else asyncio runs in a thread — most notably
        ``getaddrinfo`` for every reconnect. Abandoned job threads filling
        that pool therefore took the worker's own I/O down with them. A
        dedicated pool means a runaway job class can only exhaust the budget
        that exists for running jobs, and makes that budget a number the
        platform chose (``job_threads``) rather than an interpreter default.

        Built on first use so constructing a Worker starts no threads."""
        if self._threads is None:
            # Context-isolating, as every platform executor is: a job runs in
            # a copy of the context that submitted it (its log context, its
            # span), and leaves nothing set for the job after it on the same
            # thread; its database calls take a pool connection per call.
            self._threads = ContextIsolatingExecutor(
                max_workers=self.job_threads,
                thread_name_prefix=f"jobs-job-{self.qname}-{self.fleet_index}",
            )
        return self._threads

    def live_job_threads(self) -> int:
        """How many job threads are still running.

        Called from the event loop only. ``Future.done()`` is the exact
        signal — a thread's future completes when the thread returns, whether
        or not anybody is still waiting on it — so this needs no locking and
        no callbacks, and pruning here keeps the list from growing for the
        life of the worker."""
        self._job_threads = [t for t in self._job_threads if not t.done()]
        return len(self._job_threads)

    def _abandoned_job_threads(self) -> int:
        """How many live job threads belong to no job this worker is running.

        ``live_job_threads`` counts pool OCCUPANCY, which is the right budget
        for the claim decision and the wrong number to publish: a synchronous
        job running normally holds a slot for its whole duration, so a worker
        with a small pool would report itself saturated every time it did
        exactly the thing it exists to do. Excluding the thread the worker is
        still waiting on leaves only the threads nothing is waiting for --
        left behind by jobs that already ended, and therefore never going to
        free their slot on any schedule the worker controls.

        The two agree at the moment that matters. ``_too_many_abandoned_
        threads`` runs between jobs, where there is no running thread to
        exclude, so what the heartbeat publishes is what the refusal decided:
        ``abandoned >= job_threads`` is the refusing state, exactly."""
        live = self.live_job_threads()
        running = self._running_thread
        if running is not None and not running.done():
            live -= 1
        return live

    def _too_many_abandoned_threads(self) -> bool:
        """Should this worker refuse to claim, because timed-out synchronous
        jobs have filled its thread pool?

        A timed-out synchronous ``task()`` is recorded and abandoned, but
        **nothing can stop its thread** — it keeps a pool slot until the work
        it is doing finishes on its own. Called between jobs, every live job
        thread is therefore an abandoned one, and once they fill the pool the
        next ``submit()`` would simply queue: the worker would go on claiming
        jobs that never start, hold them in ``running`` until the monitor
        swept them, and look healthy the whole time. A worker that stops
        working without failing is the worst shape of outage.

        So it claims only while the pool still has a free slot — the job it
        would claim needs exactly one, so a claimed job never queues behind an
        abandoned thread — and when they have taken every slot it says so at
        ERROR, immediately and every 30s until it recovers. Nothing is claimed
        and abandoned to do it, so no job's retry budget is spent on this
        worker's condition: the queue simply backs up, visibly, for other
        workers to drain."""
        live = self.live_job_threads()
        if live < self.job_threads:
            if self._refusing_since is not None:
                logger.warning(
                    "[{}:{}] Claiming again after {:.1f}s; {} abandoned job "
                    "thread(s) left",
                    self.qname,
                    self.priority_ceiling,
                    time.monotonic() - self._refusing_since,
                    live,
                )
                self._refusing_since = None
            return False

        now = time.monotonic()
        if self._refusing_since is None:
            self._refusing_since = now
            self._refusal_logged = now - 30  # log immediately below
        if now - self._refusal_logged >= 30:
            self._refusal_logged = now
            logger.error(
                "[{}:{}] NOT CLAIMING: {} abandoned job thread(s) fill this "
                "worker's pool of {}. Timed-out synchronous jobs cannot be "
                "stopped; this worker resumes when they finish. Refusing for "
                "{:.0f}s so far — if this persists, that job class blocks far "
                "past its timeout and needs a shorter one, an interruptible "
                "implementation, or its own worker.",
                self.qname,
                self.priority_ceiling,
                live,
                self.job_threads,
                now - self._refusing_since,
            )
        return True

    # ------------------------------------------------------------------
    # the claim gates: saying so when work is hiding behind one of them
    # ------------------------------------------------------------------

    async def _report_hidden_work(self) -> None:
        """Say when this queue holds runnable work this worker cannot see.

        TWO CAUSES, ONE CADENCE. A job with ``priority`` above every live worker's
        ceiling is the quietest failure this platform has: ``jorb_claim``
        filters it out, so it never runs, never errors, never retries, never
        reaches the dead letters and never ages into any check that looks at *terminal*
        states. It is simply ``queued``, forever, and the ordering being
        inverted (LOWER is MORE urgent) is what walks people into it —
        ``priority=5000`` reads as "whenever you get to it" and means "never".
        A job pinned to an ``app_version`` no live worker advertises is the
        same silence reached by a different door, and it is reached by
        ACCIDENT rather than by misreading a number: the pin was correct when
        the job was enqueued and the deploy it was waiting for moved on
        without it.

        The client refuses to enqueue above its declared ceiling
        (``enqueue_rules.validate_priority``), which is where the caller can still
        be told. This is the other half, for the jobs that got in anyway —
        raw SQL, another tool, a schedule, a client that declared a higher
        ceiling than the workers actually run with. Nothing can refuse a
        version pin at enqueue, because the fleet it has to match is whatever
        is running whenever the job is finally claimed.

        Run only by an IDLE worker (nothing was claimable, so this costs no
        throughput) and at most once a minute, both causes under the same
        gate. It reports what is true of THIS worker; a fleet may legitimately
        run a higher-ceiling or differently-versioned worker elsewhere, which
        both messages say rather than assume."""
        now = time.monotonic()
        # 0.0 means "never reported": a monotonic clock has no fixed epoch,
        # so an elapsed-time test against it would be a guess about uptime
        if self._hidden_reported and now - self._hidden_reported < 60:
            return

        database = self._db()
        ceiling = await database.query_one(
            STMTS["above-ceiling"], self.qname, self.priority_ceiling
        )
        # Asked whatever this worker's own version is. An UNVERSIONED worker
        # is the one most likely to be looking at pinned work it cannot take
        # (it is what a fleet runs before anybody sets --app-version), so
        # skipping the question when self.app_version is None would hide the
        # condition from exactly the fleet that has it.
        versions = await database.query_one(
            STMTS["hidden-versions"],
            self.qname,
            self.app_version,
            self.priority_ceiling,
        )
        # STAMPED HERE, after BOTH statements came back, and never before them.
        # Stamped up front, a connection that dropped between the two suppressed
        # the whole report for a minute -- and the reconnect that follows starts
        # the timer again, so a worker with a flapping connection could report
        # the invisible work it is sitting on approximately never. This is the
        # only surface that names the condition from inside the fleet, and it
        # costs nothing to re-run: the caller only reaches it when the worker
        # found nothing claimable.
        self._hidden_reported = now

        above = ceiling["above"] if ceiling else 0
        if ceiling and above:
            logger.warning(
                "[{}:{}] {} runnable job(s) on this queue are ABOVE this "
                "worker's priority ceiling of {} (least-urgent claimable "
                "priority; the lowest blocked one is {}) and will never be "
                "claimed here. Lower priority is MORE urgent, so a big number is "
                "not 'later', it is 'never': unless another worker on this "
                "queue runs with a higher --priority-ceiling, those jobs stay queued "
                "forever. Fix by lowering their priority "
                "(client.set_priority) or by running a worker with "
                "--priority-ceiling at or above {}.",
                self.qname,
                self.priority_ceiling,
                above,
                self.priority_ceiling,
                ceiling["lowest"],
                ceiling["lowest"],
            )

        mismatched = versions["mismatched"] if versions else 0
        if not versions or not mismatched:
            return
        logger.warning(
            "[{}:{}] {} runnable job(s) on this queue are PINNED to an app "
            "version this worker does not advertise (e.g. {!r}; this worker "
            "advertises {}) and will never be claimed here. A job with an "
            "app_version is claimed only by a worker advertising the SAME "
            "one, so unless another worker on this queue runs with "
            "--app-version {!r}, those jobs stay queued forever — they never "
            "fail and never reach the dead letters. Fix by starting a worker with "
            "--app-version {!r}, or by repinning the jobs "
            "(hyper jobs jobs set-app-version ID [VERSION|--clear]).",
            self.qname,
            self.priority_ceiling,
            mismatched,
            versions["wanted"],
            repr(self.app_version) if self.app_version else "no version",
            versions["wanted"],
            versions["wanted"],
        )

    async def _deregister_worker(self) -> None:
        for task in (self._hb_task, self._log_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self.worker_id is None or self.database is None:
            return
        try:
            await self.database.execute(WORKER_SHUTDOWN_SQL, self.worker_id)
        except DatabaseError as e:
            # The row stays live (and possibly idle, switching this queue's
            # notifications on) until the monitor's liveness sweep retires
            # it; said, because a shutdown is the last chance to.
            logger.warning(
                f"Worker {self.worker_id} could not retire its registry row "
                f"({e.operator_message('retiring the worker')}); the monitor "
                f"retires it after liveness_grace_seconds"
            )

    def request_stop(self) -> None:
        """Stop claiming: the job running now finishes, nothing more is claimed.

        Safe from any thread -- the fleet calls it from the main thread's
        signal handler for every worker. A worker parked between polls is
        woken now rather than at its next poll (its ``asyncio.Event`` is set
        on its own loop, ``threadstart.set_on_loop``); before ``run()`` has a
        loop, setting the flag is all it takes, since the loop checks it
        before every claim, and a worker whose loop has closed has ended.
        """
        self.stop = True
        loop = self._loop
        if loop is not None:
            set_on_loop(loop, self._wake)

    def __post_init__(self) -> None:
        self._resolver = (
            self.resolver
            if self.resolver is not None
            else JobClassResolver(
                reload_jobs=self.reload_jobs, packages=self.job_packages
            )
        )

    def resolve_job_class(self, klassName: str) -> type[Job]:
        """This worker's resolution of a dotted job-class path (see
        :class:`JobClassResolver`)."""
        return self._resolver.resolve(klassName)

    def classForKlassFromName(
        self, klassName: str, job: dict[str, Any] | None = None
    ) -> Job:
        """Instantiate the job class named by a dotted path."""
        return self.resolve_job_class(klassName)(s=self, job=job or {})

    # ------------------------------------------------------------------
    # the main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        prev: float = 0.0
        prev_status: float = time.perf_counter()
        prev_processed: int = 0
        sleepytime: bool = False  # skip initial sleep check
        try:
            # This loop drives at least two flows -- the job and its heartbeat
            # (and the LISTEN receivers): a statement must not hold the loop
            # thread, or one long statement in a job stalls the heartbeat
            # past the liveness grace and the monitor requeues a job that is
            # still running. Multiplexing offloads each statement.
            self._loop = asyncio.get_running_loop()
            mark_loop_multiplexing(self._loop, offloader=self.db_offloader)
            # Named jobs resolve from the registry only: their packages are
            # imported before the first claim (once per resolver -- a fleet's
            # workers share one, and Fleet.start has usually done it).
            self._resolver.import_declared()
            await self._open_database()
            await self._listen()
            await self._register_worker()
            logger.info(
                f"[{self.qname}:{self.priority_ceiling}] Connected and waiting for jobs!"
            )

            while not self.stop:
                now: float = time.perf_counter()

                diff = now - prev
                if sleepytime and diff < self.poll_interval_seconds:
                    # Sleep until the poll interval elapses (with jitter so
                    # workers never poll in lockstep) or a NOTIFY says a job
                    # just entered our queue — whichever comes first.
                    self._wake.clear()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._wake.wait(),
                            timeout=self.poll_interval_seconds - diff + jitter(1.0),
                        )
                    # a shutdown may have been requested mid-sleep: never
                    # claim new work after stop is set
                    if self.stop:
                        continue

                prev = time.perf_counter()

                # Log status every 5 minutes
                if now - prev_status >= 300:
                    rate = (self.processed - prev_processed) / (now - prev_status)
                    logger.info(
                        f"[processed {self.processed} ({rate:0.2f}/s)] "
                        f"[errors {self.errors}]"
                    )
                    prev_status = now
                    prev_processed = self.processed

                try:
                    sleepytime = await self._poll_once()
                except OperationalError as e:
                    # The database went away (a restart, a failover, a dropped
                    # socket), or refused one statement for the moment (a
                    # deadlock victim, a resource limit). Nothing is re-sent:
                    # pg.zig opens a new connection for the next statement,
                    # which is the next poll. A job OUTCOME never ends up
                    # here: _record_outcome writes it through the loss. What
                    # does is a claim or bookkeeping statement, whose epoch
                    # fence makes the retry at the next poll safe.
                    if self.stop:
                        raise
                    logger.warning(
                        f"[{self.qname}:{self.priority_ceiling}] Database statement failed "
                        f"({e}); claiming again at the next poll"
                    )
                    self._claims_unsettled = True
                    sleepytime = True
        finally:
            self._unlisten()
            await self._deregister_worker()
            if self._owns_database and self.database is not None:
                await self.database.disconnect()
                self.database = None
                self._owns_database = False
            if self._threads is not None:
                # drop anything queued but not started; a thread already
                # running is abandoned work that nothing can interrupt, so
                # we do not wait for it -- the fleet's exit does (see
                # hyperdjango.jobs.fleet: it leaves without joining them).
                self._threads.shutdown(wait=False, cancel_futures=True)
                self._threads = None

    async def _poll_once(self) -> bool:
        """One pass of the claim loop: claim a job and run it, or park.

        Returns True when nothing was claimed (the loop sleeps until the next
        poll or a wakeup), False after running a job (the loop claims again at
        once)."""
        if self._too_many_abandoned_threads():
            # Abandoned threads from timed-out synchronous jobs fill the pool;
            # claiming now would admit a job that cannot start. Withdraw the
            # wakeup demand too — a parked worker that will not claim must
            # not be the reason an enqueue pays for a notification.
            await self._set_idle(False)
            return True

        database = self._db()
        if self._claims_unsettled:
            await self._release_lost_claims(database)
        claim_args = (
            self.pid,
            self.node,
            self.qname,
            list(self.capabilities),
            self.priority_ceiling,
            self.worker_id,
            self.app_version,
        )
        jobs = await database.query(STMTS["claim"], *claim_args)

        if not jobs and not self._idle:
            # About to park. Publish the demand that switches this queue's
            # enqueue notifications back on, and only THEN look again -- an
            # enqueue that raced us either sees the flag and wakes us, or is
            # already visible to this second claim. Doing it in the other
            # order loses the wakeup.
            await self._set_idle(True)
            jobs = await database.query(STMTS["claim"], *claim_args)

        if not jobs:
            # nothing claimable: the one moment worth asking whether something
            # is sitting behind one of our claim gates, unseen -- above our
            # ceiling, or pinned to another version
            await self._report_hidden_work()
            if self.idle_jobs is not None:
                await self.idle_jobs.run_due(f"{self.qname}:{self.priority_ceiling}")
            return True

        JOBS_CLAIMED.inc_tuple(CLAIM_FRESH, len(jobs))
        # working again: withdraw the demand so enqueues stop paying the
        # notification (a no-op when we never parked)
        await self._set_idle(False)
        # dict copy so kwargs can be augmented before running
        # _OutcomeNotRecorded: the worker is stopping with the database
        # unreachable; said where it happened (see _record_outcome), and the
        # row is the monitor's to reclaim once this worker's registration
        # lapses
        with contextlib.suppress(_OutcomeNotRecorded):
            await self._process(dict(jobs[0]))
        return False

    async def run_once(self) -> bool:
        """Claim one job of this worker's queue and run it to its recorded
        outcome, on the CALLING loop: the claim loop's own pass
        (:meth:`_poll_once`: ``jorb_claim``, the execution, the outcome's
        write), without :meth:`run`'s loop, registration or LISTEN. True when
        a job ran. The inline runner's step (:mod:`hyperdjango.jobs.testing`);
        the Database is the one handed in (``database=``). Call
        :meth:`close_job_threads` when done."""
        self._db()
        return not await self._poll_once()

    def close_job_threads(self) -> None:
        """Shut this worker's job-thread pool down, as :meth:`run` does when
        its loop ends (an abandoned thread is left to finish)."""
        if self._threads is not None:
            self._threads.shutdown(wait=False, cancel_futures=True)
            self._threads = None

    async def _release_lost_claims(self, database: Database) -> None:
        """Put back every job still ``claimed`` under this worker's
        registration: a claim whose answer the database lost (see
        STMTS["release-lost-claims"]). Settled once it runs: a failure here
        is the loop's OperationalError, and the next poll asks again. An
        unregistered worker's claims carry no owner to find them by; the
        stuck-claims sweep is their recovery."""
        if self.worker_id is not None:
            released = await database.query(
                STMTS["release-lost-claims"], self.worker_id
            )
            if released:
                JOBS_CLAIMED.inc_tuple(CLAIM_RELEASED, len(released))
                for row in released:
                    logger.warning(
                        f"[{self.qname}:{self.priority_ceiling}] took back claim "
                        f"{row['id']} ({row['job_name']}): its answer was lost "
                        "when the database connection dropped"
                    )
        self._claims_unsettled = False

    # ------------------------------------------------------------------
    # per-job orchestration
    # ------------------------------------------------------------------

    async def _process(self, job: dict[str, Any]) -> None:
        """Drive one claimed job through its lifecycle."""
        self.processed += 1
        jid: int = job["id"]
        epoch: int = job["run_epoch"]
        jname = job["job_name"].split(".")[-1]
        klass: Job | None = None

        logger.info(
            "[job {}] Running {} ({}, {}, {})",
            jid,
            jname,
            job["job_name"],
            job["queue"],
            job["priority"],
        )

        database = self._db()
        self._current_job_id = jid
        self._cancel_current = False
        # The attempt's log (attempt_logs): bound to the attempt's context
        # once it runs, written periodically and at its end, below.
        attempt_log: AttemptLog | None = None
        try:
            # The class first: its declared retry policy is part of how ANY
            # failure of this attempt is handled, the ones before the task
            # runs included (an upstream not yet finished, below). Each retry
            # column the row leaves NULL is resolved here, once: the row's own
            # > the class's > this worker's default.
            klass = self.classForKlassFromName(job["job_name"], job=job)
            stamp_retry = resolve_retry_columns(
                job, type(klass).retry_policy, self.max_attempts
            )

            # run-time result passing: inject the upstream job's stored
            # result into kwargs before the task runs
            upstream_id: int | None = job["use_result_from"]
            if upstream_id is not None:
                upstream = await database.query_one(STMTS["get-result"], upstream_id)
                if upstream is None:
                    # The job this one was told to read is gone -- retention
                    # deleted it, or an operator did. Running anyway would
                    # silently produce a result computed WITHOUT the upstream
                    # input, which is a wrong answer rather than a failure.
                    raise LookupError(
                        f"job {jid} reads its input from job {upstream_id}, "
                        f"which no longer exists"
                    )
                if upstream["state"] != "finished":
                    # Running without the input would silently produce a
                    # result computed WITHOUT it — the same wrong answer the
                    # missing-upstream raise above exists to prevent, so the
                    # not-yet case must not be quieter than the never case.
                    # The raise takes the ordinary retry path, so the reader
                    # retries with backoff until the upstream finishes (or
                    # the reader's budget runs out).
                    raise LookupError(
                        f"job {jid} reads its input from job {upstream_id}, "
                        f"which is {upstream['state']!r}, not finished — "
                        f"enqueue the reader with waitfor_job={upstream_id} "
                        f"so it cannot start early"
                    )
                job["kwargs"] = {
                    **(job.get("kwargs") or {}),
                    # a stored result read back from its store
                    "upstream_result": await resolve_stored(
                        database, upstream["result"]
                    ),
                }

            # The run this job is part of: its DAG run's row (one primary-key
            # read, only for a DAG run's job, with its finished upstreams'
            # results, its params typed) or its schedule tick's. An upstream's
            # stored result that cannot be read back as it was stored, and
            # params its DAG's type no longer accepts, are refused once, by
            # name: re-running cannot change what the store or the run holds.
            try:
                run_context = await load_run_context(database, job)
            except StoredResultRefused as refused:
                await self._dead_letter_refused(
                    job,
                    klass,
                    refused,
                    f"an upstream's stored result was refused before the task ran: "
                    f"{refused}",
                    "Refused while reading upstream results; the task did not run",
                )
                return
            except DagParamsInvalid as refused:
                await self._dead_letter_refused(
                    job,
                    klass,
                    refused,
                    f"the run's params were refused before the task ran: {refused}",
                    "Refused while typing the run's params; the task did not run",
                )
                return
            klass.run = run_context
            if job["dag_id"] is not None:
                # A DAG node's result bindings become its upstreams' results,
                # typed by the task's annotations. A value that does not fit
                # is refused once, by name: re-running the job cannot change
                # what its upstream stored.
                job_class = type(klass)
                stored_kwargs = job["kwargs"] or {}
                try:
                    job["kwargs"] = bind_results(
                        job_class.typed_task(),
                        stored_kwargs,
                        run_context,
                    )
                except BindingRefused as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"a bound upstream result was refused before the task ran: "
                        f"{refused}",
                        "Refused while binding upstream results; the task did not run",
                    )
                    return
                # Its asset value bindings (asset_value(...)): each asset's
                # latest value for the run's partition, by the resolution an
                # asset's ins= uses -- refused once, by name, like it -- and
                # the materialization each came from recorded as the node's
                # value lineage (jorb_node_asset_value), fenced by the epoch.
                try:
                    bound = await bind_asset_values(
                        database,
                        job_class.typed_task(),
                        stored_kwargs,
                        run_context,
                    )
                    if bound:
                        job["kwargs"] = {
                            **job["kwargs"],
                            **{b.param: b.value for b in bound},
                        }
                        await record_node_asset_values(database, jid, epoch, bound)
                except (AssetValueRefused, BindingRefused) as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"a bound asset value was refused before the task ran: "
                        f"{refused}",
                        "Refused while binding asset values; the task did not run",
                    )
                    return

            # A materializer's, a check's or an outlet job's asset facts: what
            # it reads, and how its success is recorded (asset_runs). Refused
            # once, by name, when they cannot be read: re-running cannot
            # change a missing asset or partition.
            asset_attempt: AssetAttempt | None = None
            job_class = type(klass)
            if job["asset_key"] is not None or job_class.outlets:
                try:
                    asset_attempt = await prepare_asset_attempt(
                        database,
                        job,
                        check_name=job_class.check_name,
                        outlets=job_class.outlets,
                        run=run_context,
                        ins=job_class.asset_ins,
                    )
                except AssetAttemptRefused as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"its asset could not be read before the task ran: {refused}",
                        "Refused while reading its asset; the task did not run",
                    )
                    return
                klass.asset = asset_attempt.context
                if asset_attempt.values:
                    # A materializer's upstream values (ins=), typed by its
                    # parameters' annotations: a value that does not fit is
                    # refused once, by name -- re-running cannot change what
                    # the upstream materialized.
                    target = job_class.typed_task()
                    try:
                        job["kwargs"] = {
                            **(job["kwargs"] or {}),
                            **{
                                value.param: typed_binding(
                                    target,
                                    value.param,
                                    value.value,
                                    f"asset {value.upstream_key!r}'s value "
                                    f"(materialization {value.event_id})",
                                )
                                for value in asset_attempt.values
                            },
                        }
                    except BindingRefused as refused:
                        await self._dead_letter_refused(
                            job,
                            klass,
                            refused,
                            f"an upstream asset's value was refused before the "
                            f"task ran: {refused}",
                            "Refused while binding upstream asset values; the task "
                            "did not run",
                        )
                        return

            # The task's resource parameters, injected from this worker's
            # providers (hyperdjango.jobs.resources), and the store its result
            # goes to: both decided now, before the task runs, so a job this
            # process cannot serve fails here, once, by name -- never midway
            # through its work, and never with its result sent to JSONB in
            # place of the store its run declared.
            target = job_class.typed_task()
            try:
                job["kwargs"] = inject_resources(
                    job["job_name"], target, job["kwargs"] or {}, self.resources
                )
                result_store = result_store_of(job, job_class, run_context)
                if (
                    result_store is not None
                    and job["dag_node"] is not None
                    and job["map_index"] is None
                    and await database.query_val(
                        STMTS["mapped-over"], jid, job["dag_node"]
                    )
                ):
                    # A node another node maps over keeps its list inline:
                    # the run's gate expands it in the database.
                    result_store = None
            except (ResourceUnavailable, StoredResultRefused) as refused:
                await self._dead_letter_refused(
                    job,
                    klass,
                    refused,
                    f"refused before the task ran: {refused}",
                    "Refused while injecting resources or choosing its result "
                    "store; the task did not run",
                )
                return

            # DXE: bind previously recorded checkpoints so completed steps
            # fast-forward instead of re-executing on this attempt. A first
            # attempt of a job that was ENQUEUED provably has none —
            # jorb_claim increments attempts, so attempts == 1 means no
            # execution ever preceded this one — and skipping the load saves
            # a round trip on the overwhelmingly common path.
            #
            # A FORK is the one row born with checkpoints it never executed:
            # it starts at attempts 0 with its source's prefix already
            # copied in, so "first attempt" and "no checkpoints" come apart
            # for exactly this case. jorb.fork_steps_copied records that at
            # insert and is never rewritten, which is why the test is made against
            # it and not against jorb.forked_from — retention may null the
            # lineage column out from under a fork that has not run yet.
            born_with_checkpoints = bool(job["fork_steps_copied"])
            if job.get("attempts", 0) > 1 or born_with_checkpoints:
                checkpoints = await database.query(STMTS["load-steps"], jid)
            else:
                checkpoints = []
            klass._dxe_bind(checkpoints, epoch)

            # timeout: the row's own > class attribute > worker default. None
            # at the row is "this enqueue named none"; a class's timeout is
            # None for "no timeout" and WORKER_TIMEOUT for "the worker's".
            job_timeout: float | None = job["timeout_seconds"]
            if job_timeout is None:
                job_timeout = (
                    self.default_timeout_seconds
                    if klass.timeout_seconds is WORKER_TIMEOUT
                    else klass.timeout_seconds
                )

            # claimed -> running: records `started` and stamps the deadline
            # in the same write. Zero rows back means the row was requeued or
            # cancelled between claim and here — executing anyway would run
            # the job's side effects concurrently with the attempt that
            # replaced it, and a non-DXE job would never find out.
            deadline = (
                datetime.timedelta(seconds=job_timeout)
                if job_timeout is not None
                else None
            )
            run_sql = _RUN_STATEMENTS[(type(klass).idempotent, stamp_retry)]
            started = await (
                database.query_one(
                    run_sql,
                    jid,
                    epoch,
                    deadline,
                    job["retry_strategy"],
                    job["max_attempts"],
                    job["retry_delay_seconds"],
                    job["max_retry_delay_seconds"],
                    job["retry_backoff"],
                )
                if stamp_retry
                else database.query_one(run_sql, jid, epoch, deadline)
            )
            if started is None:
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Superseded between claim and run; "
                    f"abandoning without executing"
                )
                return

            if started["cancel_requested"]:
                # a cancel landed in the claim->run window; its NOTIFY never
                # fired (the row was 'claimed' then, not 'running'), so honor
                # it here rather than run the job and misreport it after
                await self._record_outcome(
                    jid, "cancelled", STMTS["cancelled"], jid, epoch
                )
                logger.info(
                    f"[job {jid}] Cancelled before execution began "
                    f"(operator request landed while claimed)"
                )
                return

            start_counter = time.perf_counter()
            # DXE: ONE deadline for this job. It is what _execute enforces and
            # the ceiling every per-step budget is measured against (see
            # Job._dxe_budget) — monotonic, in-process, set once.
            klass._dxe_deadline = (
                time.monotonic() + job_timeout if job_timeout is not None else None
            )
            klass._dxe_timeout = job_timeout
            # The job runs in the tenant it was enqueued under and as a child
            # of the span that enqueued it: one context for the task, which a
            # job thread copies when the job's run() goes there. Built before
            # the coroutine, so a tenant row that is refused leaves none
            # behind unawaited.
            job_context = _job_context(job)
            job_context.run(bind_run_context, run_context)
            job_context.run(bind_asset_context, klass.asset)
            # What the job logs inside this attempt is kept as the attempt's
            # log: bound to its context (the task's, and the job thread's
            # copy of it), written by this worker's log writer every
            # JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS (_attempt_log_loop), before its
            # outcome is recorded (_record_outcome) and at its end. The fleet
            # installed the capture handler at its start; this reinstalls it
            # only if an application's logger.remove() took it since.
            install_capture()
            attempt_log = new_attempt_log(jid, int(job["attempts"]))
            self._attempt_log = attempt_log
            job_context.run(bind_attempt_log, attempt_log)
            self._exec_task = asyncio.create_task(
                self._execute_in_span(klass, job_timeout, jid, jname),
                context=job_context,
            )
            try:
                result = await self._exec_task
            except ResultRefused as refused:
                # The task built an answer that cannot be stored (a
                # MaterializeResult whose value has no JSON form): the same
                # refusal as an answer refused at its write, below -- a
                # re-run would build it again, so it is dead-lettered once.
                await self._dead_letter_unstorable(job, klass, refused, built=True)
                return

            elapsed_ms = (time.perf_counter() - start_counter) * 1000
            logger.info(f"[job {jid}] Completed {jname} in {elapsed_ms:.2f} ms")

            # A DAG node's decision about its downstream: a Branch it
            # returned, or a short-circuit node's bool. Refused once, by name
            # (re-running the work would decide the same again).
            decision: _Decision | None = None
            if job["short_circuit"] or isinstance(result, Branch):
                try:
                    decision = await self._decision_of(job, result)
                except ValueError as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"the job succeeded but its decision was refused: {refused}",
                        "Decision refused at the 'finished' write; the task was "
                        "not re-run",
                    )
                    return
                result = decision.result

            # What is stored, and what on_success is handed: the task's own
            # answer either way, stored only when the row asks for it. A
            # materializer's answer is a MaterializeResult whose VALUE is what
            # is kept -- as its job's result and on its materialization; a
            # check's CheckResult is stored by its finish (asset_runs) as the
            # JSON it records; every other answer is stored as it is.
            if asset_attempt is not None and asset_attempt.context is not None:
                try:
                    kept = asset_attempt.value_of(result)
                except ValueError as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"the job succeeded but its answer was refused: {refused}",
                        "Answer refused at the asset's write; the task was not re-run",
                    )
                    return
            else:
                kept = result if job["save_result"] else None
            stored_id: int | None = None
            try:
                if result_store is not None and kept is not None:
                    # Kept in its store; the row holds the pointer. Written
                    # while this attempt still holds the job (a superseded
                    # attempt's write raises StaleExecutionError, below).
                    stored_id = await store_result(
                        database, result_store, jid, epoch, kept
                    )
                    stored = stored_param(stored_id)
                else:
                    check_inline_result(kept)
                    stored = dxe.nullable_jsonb(kept)
            except ValueError as refused:
                # The work SUCCEEDED and its answer has no JSON form (NaN, a
                # datetime, bytes, a set...). Retrying would re-run the work
                # -- side effects and all -- only to be refused again, so the
                # job is dead-lettered here, once, naming why.
                await self._dead_letter_unstorable(job, klass, refused, built=False)
                return
            if asset_attempt is not None:
                # A materializer's, check's or outlet job's success is written
                # with what it recorded, in ONE statement (asset_runs).
                try:
                    finish = asset_attempt.finish(result, stored, stored_id, jid, epoch)
                except ValueError as refused:
                    await self._dead_letter_refused(
                        job,
                        klass,
                        refused,
                        f"the job succeeded but its answer was refused: {refused}",
                        "Answer refused at the asset's write; the task was not re-run",
                    )
                    return
                completed = await self._record_outcome(
                    jid, finish.outcome.value, finish.sql, *finish.args
                )
                if completed is not None:
                    asset_attempt.recorded(finish)
                if completed is not None and finish.failure is not None:
                    # A blocking check that failed: dead-lettered with its
                    # answer, holding its asset's downstream.
                    self.errors += 1
                    logger.error(f"[job {jid}] DEAD-LETTERED: {finish.failure}")
                    if type(klass).on_failure is not Job.on_failure:
                        on_failure = klass.on_failure
                        failure = finish.failure
                        await self._run_hook(
                            job,
                            klass,
                            "on_failure",
                            inspect.iscoroutinefunction(on_failure),
                            lambda: on_failure(failure),
                        )
                    return
            elif decision is None:
                completed = await self._record_outcome(
                    jid, "finished", STMTS["finished"], jid, stored, epoch
                )
            else:
                completed = await self._record_outcome(
                    jid,
                    "finished",
                    STMTS["finished-decided"],
                    jid,
                    stored,
                    decision.branch,
                    decision.skips_downstream,
                    epoch,
                )
            if completed:
                if completed["cancel_requested"]:
                    # the operator asked for a cancel and the task finished
                    # anyway: a synchronous task() has no await points for
                    # the cancellation to be delivered at. The job succeeded
                    # — but saying nothing is how "I cancelled that" and
                    # "it ran to completion" coexist as a mystery.
                    logger.warning(
                        f"[job {jid}] Completed DESPITE a pending cancel "
                        f"request (the task never yielded, so cancellation "
                        f"could not be delivered)"
                    )
                await self._wake_dependents(job)
                if type(klass).on_success is not Job.on_success:
                    on_success = klass.on_success
                    await self._run_hook(
                        job,
                        klass,
                        "on_success",
                        inspect.iscoroutinefunction(on_success),
                        lambda: on_success(result),
                    )
            elif klass._dxe_rescheduled:
                # the task called reschedule(): the requeue won over normal
                # completion, by design — the row is already back in 'queued'
                logger.info(f"[job {jid}] Rescheduled itself; result discarded")
            else:
                # requeued/cancelled while we ran: the result was fenced out.
                # Said out loud because the work WAS done and its answer
                # dropped — silence here is how a lost result stays a mystery.
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Superseded before completion could be "
                    f"recorded; result discarded"
                )

        except dxe.DurableSleep as sleep:
            # the job checkpointed a sleep and rescheduled itself; nothing
            # terminal to record — it resumes past this point when claimed
            # again after wake_at
            logger.info(f"[job {jid}] Durable sleep until {sleep.wake_at}")

        except dxe.ParkedOnChildRun as parked:
            # a child-run node started its child run and parked on it in the
            # same commit; nothing terminal to record -- the child run's
            # outcome becomes this job's
            logger.info(f"[job {jid}] Parked on child DAG run {parked.child_run_id}")

        except dxe.ParkedOnWait as parked:
            # a DXE wait found nothing and parked the job in 'waiting' in its
            # own commit; nothing terminal to record -- the writer of what it
            # waits on (or its timeout) queues it again
            logger.info(f"[job {jid}] {parked}")

        except dxe.SensorTimedOut as expired:
            # a sensor's condition did not hold within its timeout: ended as
            # its class declares, once, never retried (another attempt would
            # only wait again)
            assert klass is not None  # raised by the task of the class it ran
            if expired.skip:
                skipped = await self._record_outcome(
                    jid, "skipped", STMTS["skipped"], jid, str(expired), epoch
                )
                if skipped is None:
                    ATTEMPTS_SUPERSEDED.inc()
                    logger.warning(
                        f"[job {jid}] Superseded (epoch moved on); skip not "
                        f"recorded here: {expired}"
                    )
                else:
                    logger.info(f"[job {jid}] Skipped: {expired}")
            else:
                await self._dead_letter_refused(
                    job,
                    klass,
                    expired,
                    str(expired),
                    "Sensor timed out (on_timeout=fail); not retried",
                )

        except dxe.JobTimeout as expired:
            # the worker's own deadline, observed rather than inferred: only
            # _execute's scope raises this, so the operator's on_timeout
            # policy is applied to exactly the deadline they configured
            if attempt_log is not None:
                attempt_log.note("ERROR", f"attempt timed out: {expired}")
            await self._handle_failure(
                job,
                klass,
                error=str(expired),
                backtrace="Timeout error - job exceeded maximum execution time",
                timed_out=True,
                exc=expired,
            )

        except dxe.StaleExecutionError:
            # A fenced-out durable write. Two causes, and they are not the
            # same event: a monitor/operator requeue took the row (genuine
            # supersession), OR the job called reschedule()/sleep() — which
            # bump the epoch themselves — and then attempted another durable
            # write, which reschedule()'s own contract says not to do. The
            # flag tells them apart so the log does not cry "superseded" at a
            # job that requeued itself.
            if klass is not None and klass._dxe_rescheduled:
                logger.warning(
                    f"[job {jid}] Durable write after reschedule()/sleep() was "
                    f"fenced out — reschedule() must be the LAST durable "
                    f"statement in a task (the row is already re-queued)"
                )
            else:
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Superseded mid-run; abandoning stale attempt"
                )

        except asyncio.CancelledError:
            if not self._cancel_current:
                raise  # the WORKER is being cancelled, not the job
            logger.warning(f"[job {jid}] Cancelled while running (operator request)")
            recorded = await self._record_outcome(
                jid, "cancelled", STMTS["cancelled"], jid, epoch
            )
            if recorded is None:
                # a monitor requeue or dead-letter beat us to the row; the
                # cancel outcome belongs to whoever owns it now
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Cancel not recorded — the row moved on, or "
                    f"it never asked to be cancelled"
                )
            self.errors += 1

        except Exception as e:  # blind-except: job code raised -- that IS the job's failure, logged and recorded below
            # Includes a bare TimeoutError from job code (a step's inner
            # deadline, an HTTP client). That is an ordinary failure: calling
            # it the job timeout would misname it and apply the operator's
            # on_timeout policy to a deadline they never configured.
            _, _, exc_traceback = sys.exc_info()
            logger.exception(
                "[job {}:{}] Error in {}: {}", jid, jname, job["job_name"], e
            )
            backtrace = "Traceback:\n" + "".join(traceback.format_tb(exc_traceback))
            if attempt_log is not None:
                attempt_log.note(
                    "ERROR", f"attempt failed: {type(e).__name__}: {e}\n{backtrace}"
                )
            await self._handle_failure(
                job,
                klass,
                error=str(e),
                backtrace=backtrace,
                timed_out=False,
                exc=e,
            )
        finally:
            self._current_job_id = None
            self._exec_task = None
            self._attempt_log = None
            if attempt_log is not None:
                await attempt_log.write(database)

    async def _execute(self, klass: Job, job_timeout: float | None) -> Any:
        """Run the job's task under its ONE deadline.

        ``Job._dxe_deadline`` is the whole answer to "when does this job run
        out of time" — the same instant every per-step budget is measured
        against (see ``Job._dxe_budget``). ``job_timeout`` is carried here
        only to name the failure; the deadline is what enforces it.

        Resolving a job takes several stages — ``perform()`` may be synchronous,
        what it returns may be a coroutine, and what *that* returns may be an
        async generator still to be drained — and every stage is job code on
        the job's clock. Bounding them separately gave each stage its own
        full timeout, so a job that spent real time staging ran for up to
        twice its configured ceiling and an async generator was drained with
        no ceiling at all. One scope around all of it, instead.

        Reaching the deadline raises ``dxe.JobTimeout``, which is the worker
        saying it observed the overrun; a ``TimeoutError`` from job code
        inside the scope is left alone as the ordinary failure it is.

        **A job cannot swallow its own deadline into a success.** Catching the
        cancellation and returning normally is inherited ``wait_for``
        behaviour, and it produced a *false success*: a stored result for an
        attempt the worker had already given up on, terminal on its own so the
        monitor's sweep could never see it either. So a normal return from an
        expired scope is refused and reported as the timeout it was, with the
        operator's ``on_timeout`` applied exactly as if the cancellation had
        propagated.

        The test is ``bounded.expired()`` — *did this scope's timer fire while
        the job was still inside it* — and never a clock read taken after the
        job finished. That distinction is what makes spurious timeouts
        impossible: ``__aexit__`` cancels the timer handler, so a job that
        returns even a microsecond before its deadline leaves the scope
        ENTERED and is a success no matter how long the worker then takes to
        record it. Only a job that was actually cancelled, and chose to
        continue anyway, can reach the refusal.

        An exception raised out of an expired scope is left alone: the job
        reported a failure and that failure is what gets recorded, with its
        own message and traceback. Relabelling it would also break the
        control-flow signals (``DurableSleep``, ``StaleExecutionError``) that
        legitimately unwind through this scope.
        """
        deadline = klass._dxe_deadline
        if deadline is None or not job_timeout:  # set together, absent together
            return await self._resolve(klass)

        try:
            async with asyncio.timeout(deadline - time.monotonic()) as bounded:
                result = await self._resolve(klass)
        except TimeoutError as expired:
            if not bounded.expired():
                raise  # job code's own deadline, not the job's
            raise dxe.JobTimeout(job_timeout) from expired

        if bounded.expired():
            # cancelled at the deadline, caught it, and returned anyway
            logger.warning(
                "[job {}] caught its own timeout cancellation and returned; "
                "recording the timeout instead of that result",
                klass.job.get("id"),
            )
            raise dxe.JobTimeout(job_timeout)
        return result

    async def _execute_in_span(
        self, klass: Job, job_timeout: float | None, jid: int, jname: str
    ) -> Any:
        """``_execute`` inside the job's span (``job <Class>``), a child of the
        enqueuing span when one was carried. Free when telemetry is off."""
        async with _TRACER.start_span_async(f"job {jname}") as span:
            span.set_attr_int("jobs.job_id", jid)
            return await self._execute(klass, job_timeout)

    async def _resolve(self, klass: Job) -> Any:
        """Reduce whatever ``perform()`` produces to the job's stored result.

        A job whose ``perform()`` only CREATES a coroutine or an async generator
        (an ``async def task``, or an ``async def perform``; see
        :func:`_runs_on_the_loop`) is called on the loop: creating it runs no
        job code, and the thread hop it used to take was, on a 24-worker
        fleet, the largest busy frame of the process (the
        ``concurrent.futures`` hand-off: a future condition both threads take
        at once, and the process-global submit lock). Everything else goes to
        a thread, because it may be synchronous and run the task to
        completion there: the event loop (and the timer enforcing the
        deadline) stays responsive either way. A cancelled sync job's thread
        keeps running to completion in the background — nothing can interrupt
        it — but its result is abandoned.

        The thread comes from this worker's own pool rather than the loop's
        default executor, and its future is kept so those abandoned threads
        can be counted: see ``_thread_pool`` and
        ``_too_many_abandoned_threads`` for what the worker does when they
        pile up, and ``_abandoned_job_threads`` for how it says so in the
        registry. The executor runs it in a copy of this task's context, as
        ``asyncio.to_thread`` would."""
        if _runs_on_the_loop(type(klass)):
            staged = klass.perform()
        else:
            staged = await self._run_on_a_job_thread(klass)
        if asyncio.iscoroutine(staged):
            staged = await staged
        if inspect.isasyncgen(staged):
            return [x async for x in staged]
        return staged

    async def _run_on_a_job_thread(self, klass: Job) -> Any:
        """``klass.perform()`` on one of this worker's job threads, kept count of."""
        thread = self._thread_pool().submit(klass.perform)
        self._job_threads.append(thread)
        self._running_thread = thread
        try:
            return await asyncio.wrap_future(thread)
        finally:
            # Past here the thread is nobody's: it either returned, or this
            # scope was cancelled (the deadline) and the thread was abandoned
            # on the spot. Either way it stops counting as ours, which is what
            # _abandoned_job_threads publishes.
            self._running_thread = None

    async def _wake_dependents(self, job: dict[str, Any]) -> None:
        """Move jobs waiting on us (or on our whole group) into the queue."""
        jid = job["id"]
        database = self._db()
        woken = await database.query(STMTS["enqueue-next-self-finished"], jid)
        if woken:
            logger.info(
                f"[job {jid}] Triggered scheduling of {[x['id'] for x in woken]}"
            )

        gid = job.get("run_group")
        if gid:
            woken = await database.query(
                STMTS["enqueue-next-if-peer-group-is-finished"], gid
            )
            if woken:
                logger.info(
                    f"[job {jid}; group {gid}] Triggered scheduling of "
                    f"{[x['id'] for x in woken]}"
                )

    async def _record_outcome(
        self, jid: int, outcome: str, sql: str, *args: Any
    ) -> dict[str, Any] | None:
        """Write a job outcome this worker already KNOWS -- finished,
        cancelled, retried, dead-lettered -- through a lost connection.

        The outcome is a fact about work that has happened, not a new attempt
        at it. A connection dropped on its write is retried, with backoff
        (pg.zig replaces the connection on the next statement), until the
        write lands or its epoch fence refuses it; it is never handed to the
        failure path, which recorded a lost SUCCESS write as a failure and ran
        the finished job again.

        Every outcome statement moves the row to ``outcome`` at the next
        epoch, and its epoch is its last argument. A retried write the fence
        refuses may be the first attempt's own, committed with its
        acknowledgement lost: a row already at ``outcome`` and the next epoch
        is answered as written. Raises ``_OutcomeNotRecorded`` when the
        worker is stopping before it could write.
        """
        epoch: int = args[-1]
        failures = 0
        if self._attempt_log is not None:
            # The attempt's lines land before its outcome does: whoever reads
            # the finished (or failed) job reads all of what it logged.
            await self._attempt_log.write(self._db())
        while True:
            try:
                written = await self._db().query_one(sql, *args)
            except OperationalError as lost:
                if self.stop:
                    logger.error(
                        f"[job {jid}] {outcome!r} NOT recorded: the database is "
                        f"unreachable ({lost}) and the worker is stopping; the "
                        f"row stays in flight until the monitor reclaims it"
                    )
                    raise _OutcomeNotRecorded(jid) from lost
                failures += 1
                delay = exponential(
                    failures,
                    first=OUTCOME_RETRY_FIRST_SECONDS,
                    cap=OUTCOME_RETRY_MAX_SECONDS,
                )
                logger.warning(
                    f"[job {jid}] recording {outcome!r} failed ({lost}); "
                    f"retrying in {delay:g}s"
                )
                await asyncio.sleep(delay)
                continue
            if written is not None or not failures:
                if written is not None:
                    _count_outcome(outcome)
                return written
            row = await self._db().query_one(STMTS["outcome-of"], jid)
            if (
                row is not None
                and row["state"] == outcome
                and row["run_epoch"] == epoch + 1
            ):
                _count_outcome(outcome)
                return row
            return None

    async def _handle_failure(
        self,
        job: dict[str, Any],
        klass: Job | None,
        *,
        error: str,
        backtrace: str,
        timed_out: bool,
        exc: BaseException,
    ) -> None:
        """One failure path for exceptions and timeouts: retry the SAME row
        with backoff, or mark it terminally 'dead_lettered' (the dead letters). Once the
        outcome is recorded the class's lifecycle hook runs: on_retry for a
        retry, on_failure for a dead letter (see Job.on_retry).

        Two class declarations refuse a retry the budget would allow, and
        the refusal is written into the row's error so the dead letters says why:
        ``retry_on`` (an exception outside it is not one a retry can fix) and
        ``idempotent = False`` on a timed-out job whose task ran on a job
        thread -- that thread cannot be stopped and may still be doing the
        work, so a retry would run beside it."""
        jid: int = job["id"]
        epoch: int = job["run_epoch"]
        # The retry policy, by the one order (the row's own > the class's >
        # this worker's default). _process resolved it as the attempt began;
        # a class that failed to load declares nothing, so its row resolves
        # here to the worker's default.
        resolve_retry_columns(
            job,
            NO_RETRY_POLICY if klass is None else type(klass).retry_policy,
            self.max_attempts,
        )
        max_attempts: int = job["max_attempts"]
        attempt = job.get("error_count", 0) + 1
        self.errors += 1

        refusal = _retry_refusal(klass, exc, timed_out)
        if refusal:
            error = f"{error} ({refusal})"
        retryable = (
            not refusal
            and attempt < max_attempts
            and (not timed_out or job["on_timeout"] == OnTimeout.RETRY)
        )

        if retryable:
            # the class may have failed to load; the base Job knows how to
            # compute backoff from the row alone (resolved above)
            backoff_from = klass if klass is not None else Job(s=self, job=job)
            try:
                delay = await backoff_from.rescheduleBackoff(attempt)
            except Exception as backoff_error:  # blind-except: a class's own rescheduleBackoff override that raises must not kill the worker's loop with the row left running; the platform's saturating delay from the row's columns is used instead, and the error logged
                logger.exception(
                    f"[job {jid}] rescheduleBackoff raised ({backoff_error!r}); "
                    f"retrying with the row's own retry policy"
                )
                delay = calculate_retry_from_job(job, attempt)
            retried = await self._record_outcome(
                jid, "queued", STMTS["retry"], jid, delay, error, backtrace, epoch
            )
            if retried is not None:
                logger.info(
                    "[job {}] Retrying in {:.1f}s (attempt {}/{}{})",
                    jid,
                    delta_seconds(delay),
                    attempt + 1,
                    max_attempts,
                    ", timeout" if timed_out else "",
                )
                if klass is not None and type(klass).on_retry is not Job.on_retry:
                    on_retry = klass.on_retry
                    await self._run_hook(
                        job,
                        klass,
                        "on_retry",
                        inspect.iscoroutinefunction(on_retry),
                        lambda: on_retry(exc, attempt, delay),
                    )
            else:
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Superseded (epoch moved on); not retrying here"
                )
        else:
            dead_lettered = await self._record_outcome(
                jid,
                "dead_lettered",
                STMTS["dead_lettered"],
                jid,
                error,
                backtrace,
                epoch,
            )
            if dead_lettered is not None:
                reason = refusal or (
                    "max retries exceeded"
                    if attempt >= max_attempts
                    else "on_timeout=fail"
                )
                logger.error(
                    "[job {}] DEAD-LETTERED after {} attempts - {}",
                    jid,
                    attempt,
                    reason,
                )
                if klass is not None and type(klass).on_failure is not Job.on_failure:
                    on_failure = klass.on_failure
                    await self._run_hook(
                        job,
                        klass,
                        "on_failure",
                        inspect.iscoroutinefunction(on_failure),
                        lambda: on_failure(exc),
                    )
            else:
                # The epoch moved on (monitor timeout/requeue won the race):
                # the dead-letter write was fenced out, so the error that
                # exhausted the budget reaches no jorb row. A lost outcome
                # must be said out loud, like the retry branch above.
                ATTEMPTS_SUPERSEDED.inc()
                logger.warning(
                    f"[job {jid}] Superseded (epoch moved on); dead-letter "
                    f"not recorded here: {error}"
                )

    async def _decision_of(self, job: dict[str, Any], result: object) -> _Decision:
        """The decision a DAG node's answer makes about its downstream, or
        ValueError naming why it cannot: a Branch from a job that is no DAG
        node, a Branch naming a node that is not a direct downstream one, a
        short-circuit node's answer that is not a bool."""
        if job["dag_id"] is None:
            raise ValueError(
                f"a Branch is a DAG node's answer, and job {job['id']} is no DAG node"
            )
        if job["short_circuit"]:
            if not isinstance(result, bool):
                raise ValueError(
                    f"short-circuit node {job['dag_node']} answers a bool (False "
                    f"skips everything downstream), got {result!r}"
                )
            return _Decision(result=result, branch=None, skips_downstream=not result)
        if not isinstance(result, Branch):
            raise ValueError(f"not a decision: {result!r}")
        rows = await self._db().query(STMTS["downstream-nodes"], job["id"])
        downstream = {row["dag_node"] for row in rows}
        unknown = [name for name in result.nodes if name not in downstream]
        if unknown:
            raise ValueError(
                f"node {job['dag_node']} branched to {unknown}, which are not its "
                f"direct downstream nodes ({sorted(downstream)})"
            )
        chosen = list(result.nodes)
        return _Decision(result=chosen, branch=chosen, skips_downstream=False)

    async def _dead_letter_refused(
        self,
        job: dict[str, Any],
        klass: Job,
        refused: Exception,
        error: str,
        backtrace: str,
    ) -> None:
        """Dead-letter a job, once, for what no retry could change: a
        sensor whose condition did not hold within its timeout, its
        task SUCCEEDED with a result that has no JSON form or a decision
        that names no downstream node, or a bound upstream result does not
        fit its parameter. Not the retry path: the work is done or cannot be
        started, re-running it repeats its side effects, and the same value
        would be refused again. The recorded outcome is a dead letter, so the
        hook is on_failure, handed the refusal."""
        jid: int = job["id"]
        self.errors += 1
        dead_lettered = await self._record_outcome(
            jid,
            "dead_lettered",
            STMTS["dead_lettered"],
            jid,
            error,
            backtrace,
            job["run_epoch"],
        )
        if dead_lettered is not None:
            logger.error(f"[job {jid}] DEAD-LETTERED: {error}")
            if type(klass).on_failure is not Job.on_failure:
                on_failure = klass.on_failure
                await self._run_hook(
                    job,
                    klass,
                    "on_failure",
                    inspect.iscoroutinefunction(on_failure),
                    lambda: on_failure(refused),
                )
        else:
            ATTEMPTS_SUPERSEDED.inc()
            logger.warning(
                f"[job {jid}] Superseded (epoch moved on); dead-letter not "
                f"recorded here: {error}"
            )

    async def _dead_letter_unstorable(
        self, job: dict[str, Any], klass: Job, refused: ValueError, *, built: bool
    ) -> None:
        """Dead-letter a job, once, whose answer cannot be stored as JSON:
        refused where its task BUILT it (``built``: a ``MaterializeResult``
        or ``CheckResult`` part with no JSON form, :class:`ResultRefused`
        raised inside the task) or at its write after the task succeeded.
        One refusal either way -- a re-run would build the same answer --
        so neither takes the retry path."""
        if built:
            error = (
                f"the task built a result that cannot be stored as JSON "
                f"({refused}); build a JSON value (dict, list, str, int, float, "
                f"bool or None)"
            )
            where = "Result refused where the task built it"
        else:
            error = (
                f"the job succeeded but its result cannot be stored as JSON "
                f"({refused}); return a JSON value (dict, list, str, int, float, "
                f"bool or None), or enqueue it with save_result=False"
            )
            where = "Result refused at the 'finished' write"
        await self._dead_letter_refused(
            job, klass, refused, error, f"{where}; the task was not re-run"
        )

    async def _run_hook(
        self,
        job: dict[str, Any],
        klass: Job,
        name: str,
        is_async: bool,
        call: Callable[[], Awaitable[None] | None],
    ) -> None:
        """Run one of the job's lifecycle hooks (``name``, an ``async def``
        when ``is_async``; ``call`` invokes it with its arguments). Called only AFTER the outcome it reports is
        recorded, and only by the worker that recorded it: a hook can never
        change a job's outcome, and an outcome this worker did not write (a
        superseded attempt, the monitor's sweep of a lost worker) fires none.

        In the job's own context -- its tenant, under the span that enqueued
        it (``_job_context``) -- on the loop for an ``async def`` hook and on
        one of this worker's job threads for a synchronous one, which may
        block (the thread is counted as a job thread while it lives, so one
        that hangs is the abandoned-thread accounting's like any job's). At
        most ``hook_timeout_seconds`` seconds. Whatever the hook raises, or a timeout,
        is ISOLATED: logged with the job, counted in
        ``hyperdjango_jobs_hook_errors_total{hook}``, and the worker goes on. A
        cancellation of the worker itself is not the hook's and propagates."""
        jid: int = job["id"]
        hook_class = type(klass)
        try:
            context = _job_context(job)
            run = asyncio.create_task(
                self._call_hook(call, is_async, hook_class.hook_timeout_seconds),
                context=context,
            )
            await run
        except asyncio.CancelledError:
            raise
        except _HookTimedOut:
            JOB_HOOK_ERRORS.inc_tuple((name,))
            logger.error(
                "[job {}] {}.{} ran past its hook_timeout_seconds of {:g}s; the worker "
                "stopped waiting for it (the job's outcome is recorded and "
                "unchanged)",
                jid,
                hook_class.__name__,
                name,
                hook_class.hook_timeout_seconds,
            )
        except Exception:  # blind-except: a lifecycle hook is the job's own code reporting an outcome already recorded; whatever it raises is logged and counted, and must change neither that outcome nor the worker
            JOB_HOOK_ERRORS.inc_tuple((name,))
            logger.exception(
                "[job {}] {}.{} raised (the job's outcome is recorded and unchanged)",
                jid,
                hook_class.__name__,
                name,
            )

    async def _call_hook(
        self,
        call: Callable[[], Awaitable[None] | None],
        is_async: bool,
        timeout: float,
    ) -> None:
        """``call()`` under ``timeout``: awaited here when the hook is
        ``async def``, else on a job thread (copying this task's context, the
        job's) with whatever awaitable it returns awaited here."""
        try:
            async with asyncio.timeout(timeout) as bounded:
                if is_async:
                    returned = call()
                else:
                    thread = self._thread_pool().submit(call)
                    self._job_threads.append(thread)
                    returned = await asyncio.wrap_future(thread)
                if inspect.isawaitable(returned):
                    await returned
        except TimeoutError as expired:
            if bounded.expired():
                raise _HookTimedOut from expired
            raise


#: Returned by ``Job._dxe_resume`` when there is no usable checkpoint and
#: the primitive must really execute. A sentinel rather than ``None``
#: because ``None`` is a perfectly good recorded step output.
_DXE_RUN: Final = immortal(object())

#: The least statement timeout a durable transaction arms, in seconds: the
#: server's floor (1 ms). A job whose deadline has already passed -- its timer
#: has not run yet because nothing has awaited -- still gets a bound, and the
#: first statement past it is cancelled rather than unbounded.
_MIN_STATEMENT_BOUND: Final = 0.001


class StepTimeout(Enum):
    """A ``step()`` / ``transaction()`` call that names no ``timeout_seconds=``: the
    class's ``step_timeout_seconds`` applies. Its own type, because None already
    means "no per-step bound" -- the platform's one spelling of no limit."""

    CLASS_DEFAULT = "class_default"


#: The default ``timeout_seconds=`` of :meth:`Job.step` and :meth:`Job.transaction`:
#: the class's :attr:`Job.step_timeout_seconds`.
CLASS_STEP_TIMEOUT: Final = StepTimeout.CLASS_DEFAULT


def check_step_budget(value: float | None, what: str) -> float | None:
    """``value`` (a per-step budget in seconds, named ``what``) if it is a
    finite number of seconds above 0, or None -- no per-step bound. 0 is
    refused, as a job ``timeout`` of 0 is: it was once a second spelling of
    "none". ValueError naming ``what`` otherwise."""
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(
            f"{what} must be a number of seconds above 0, or None for no "
            f"per-step bound (0 is not a spelling of none), got {value!r}"
        )
    return float(value)


@dataclass
class Job:
    """Parent class of all jobs run by Worker.

    User jobs subclass Job and override the task() method. Inside task()
    the DXE (Durable Execution Engine) primitives are available:

        await self.step("name", fn, *args)   # checkpointed: never re-runs
                                             # once succeeded, even across
                                             # retries and worker crashes
        await self.transaction("name", fn)   # exactly-once: fn(db) and
                                             # its checkpoint are ONE commit
        await self.step("slow", fn, timeout_seconds=30)   # per-step budget; blowing
                                             # it records a timeout against
                                             # THIS step and retries the job
        await self.sleep(3600)               # durable sleep: survives
                                             # restarts, resumes past here
        await self.set_event("progress", {"pct": 50})   # publish to waiters
        await self.send(other_job_id, {"go": True})     # durable message
        msg = await self.recv(timeout_seconds=60)       # await a message
        msg = await self.wait_message("go", timeout_seconds=86400)  # parked:
                                             # no worker held; the send wakes it
        await self.stream_write("rows", {"n": 1})       # ordered, read live
        await self.stream_close("rows")                 # end of that stream
        if self.cancelled: ...               # cooperative cancel check
    """

    s: Worker
    job: dict[str, Any]
    #: The run this job is part of (:class:`~hyperdjango.jobs.dags.RunContext`):
    #: a DAG run's id, DAG name, node, logical instant, data interval, params
    #: and trigger -- or, for a job a schedule fired, its tick and the
    #: interval from the previous one. None for a job that is neither. Set by
    #: the worker when the job is claimed (a function job reads the same
    #: through ``hyperdjango.jobs.current_run()``).
    run: RunContext | None = None
    #: What a materializer or an asset check reads
    #: (:class:`~hyperdjango.jobs.assets.AssetContext` /
    #: :class:`~hyperdjango.jobs.assets.CheckContext`): the asset, its
    #: partition, its upstream versions or the materialization it judges. Set by
    #: the worker when the job is claimed (a function reads the same through
    #: ``hyperdjango.jobs.current_asset()``); None for every other job.
    asset: AssetContext | CheckContext | None = None

    #: The asset this class materializes (``@asset``) or checks
    #: (``@asset_check``); None for every other job.
    asset_key: ClassVar[str | None] = None
    #: An ``@asset_check`` class's check name.
    check_name: ClassVar[str | None] = None
    #: A materializer's upstream VALUES (``@asset(ins={"param": "upstream"})``):
    #: task parameter -> the upstream asset whose latest materialization's
    #: value the worker hands it at claim. Empty for every other job.
    asset_ins: ClassVar[frozendict[str, str]] = frozendict()
    #: Assets this job produces (Airflow's datasets): each run that finishes
    #: records a materialization of every one (``@job(outlets=[...])``, or the
    #: class attribute). Each must be a declared asset.
    outlets: ClassVar[tuple[str, ...]] = ()

    #: Where this job's result is kept (``@job(result_store=...)``, or the
    #: class attribute; :mod:`hyperdjango.jobs.stored_results`): a storage,
    #: with only a pointer in ``jorb.result``, read back transparently. None:
    #: the run's store when it is a DAG run declaring one, else inline.
    result_store: ClassVar[StoredResults | None] = None

    #: Per-class execution timeout in seconds. Subclasses may override: a
    #: number (above 0) caps this job's runtime, None means no timeout, and
    #: WORKER_TIMEOUT (the default) defers to the worker's
    #: --default-timeout-seconds. 0 is refused when the class is defined.
    timeout_seconds: ClassVar[float | None | WorkerTimeout] = WORKER_TIMEOUT

    #: Default per-step budget in seconds for every ``step()`` and
    #: ``transaction()`` this job runs. ``None`` (the default) means no
    #: per-step bound — only the job's own deadline applies. A single call
    #: overrides it with ``timeout=`` (``timeout=None`` removes the bound for
    #: that call). 0 is refused when the class is defined, as for ``timeout``.
    step_timeout_seconds: ClassVar[float | None] = None

    #: Whether running this job twice is harmless. True is the job engine's
    #: at-least-once contract: a job whose worker was lost mid-run is
    #: requeued, a timed-out attempt retried. False: an attempt that was lost
    #: or timed out may already have done its work -- a synchronous one may
    #: still be doing it -- so it is dead-lettered instead, the reason in its
    #: error. (A job that never started running is requeued either way.)
    idempotent: ClassVar[bool] = DEFAULT_IDEMPOTENT

    #: The exceptions a failure is retried on; None (the default) retries
    #: every one. A failure outside these dead-letters the job at once: it is
    #: not one another attempt can fix. A timeout is the deadline, not the
    #: job's exception, and follows on_timeout.
    retry_on: ClassVar[tuple[type[BaseException], ...] | None] = None

    #: The class's retry policy (``retry_strategies.RETRY_OPTIONS``): what a
    #: job of it spends and waits when its enqueue -- or its DAG node, or the
    #: node's DAG's node_defaults -- names none. None (the default) declares
    #: nothing: the worker's ``--max-attempts`` and the engine defaults
    #: (exponential, 1 s, 3600 s, 2.0) apply. The order, for every option:
    #: the enqueue's / node's own > the DAG's node_defaults > this > the
    #: worker's default -- resolved by the worker that runs the job
    #: (``retry_strategies.resolve_retry_columns``), so it holds for an
    #: enqueue by name from a process that never imported this class, a
    #: schedule's firing, a batch and a DAG run alike. Each is checked when
    #: the class is defined and refused by name, with the enqueue's bounds.
    max_attempts: ClassVar[int | None] = None
    retry_strategy: ClassVar[str | None] = None
    retry_delay_seconds: ClassVar[float | None] = None
    max_retry_delay_seconds: ClassVar[float | None] = None
    retry_backoff: ClassVar[float | None] = None
    #: The five above, checked: set when the class is defined (the worker
    #: reads this, never the attributes).
    retry_policy: ClassVar[RetryPolicy] = NO_RETRY_POLICY

    #: Seconds a lifecycle hook (on_success / on_retry / on_failure) may run
    #: before the worker stops waiting for it; the overrun is logged and
    #: counted like a hook that raised. A synchronous hook's thread cannot be
    #: stopped and is left to finish, counted with the job threads.
    hook_timeout_seconds: ClassVar[float] = 60.0

    #: Set by the @job decorator when a class is registered.
    job_name: ClassVar[str] = ""

    #: The function a FUNCTION job wraps (``@job`` on a function sets it; the
    #: original stays reachable here): its annotations type the task's
    #: parameters, which a bound upstream result is validated against. None
    #: for a Job subclass, whose ``task`` carries them.
    fn: ClassVar[Callable[..., object] | None] = None

    #: The permission a caller needs to reach this class's :meth:`web`
    #: (``hyperdjango.jobs.job_web``): the operator permission
    #: (``jobs.operate``) unless the class names another --
    #: ``jobs.view`` for a read, or any permission codename the
    #: application's RBAC grants. A signed-in session or a platform API key
    #: whose owner holds it is admitted; anything else is refused before
    #: :meth:`web` runs.
    web_permission: ClassVar[str] = OPERATE

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # Every Job class registers itself under the path a row names it by,
        # so a worker resolves classes its process defined without importing
        # anything a row names (JobClassResolver.packages).
        super().__init_subclass__(**kwargs)
        if cls.timeout_seconds is not WORKER_TIMEOUT:
            enqueue_rules.check_timeout_seconds(
                cls.timeout_seconds, f"{cls.__qualname__}.timeout_seconds"
            )
        check_step_budget(
            cls.step_timeout_seconds, f"{cls.__qualname__}.step_timeout_seconds"
        )
        try:
            cls.retry_policy = check_retry_policy(
                cls.retry_delay_seconds,
                cls.max_retry_delay_seconds,
                cls.retry_backoff,
                retry_strategy=cls.retry_strategy,
                max_attempts=cls.max_attempts,
            )
        except (TypeError, ValueError) as refused:
            raise type(refused)(
                f"{cls.__qualname__}: {refused} (a Job class's retry setting)"
            ) from refused
        check_retry_on(cls.retry_on, f"{cls.__qualname__}.retry_on")
        if not isinstance(cls.idempotent, bool):
            raise TypeError(
                f"{cls.__qualname__}.idempotent is a bool, got {cls.idempotent!r}"
            )
        if cls.result_store is not None:
            register_result_store(cls.result_store)
        job_registry.register(f"{cls.__module__}.{cls.__qualname__}", cls)

    # --- DXE state (bound by the worker before execution; declared so the
    # attributes always exist and are type-checked) ---
    _dxe_steps: dict[int, Any] = field(default_factory=dict)
    _dxe_seq: int = 0
    _dxe_epoch: int = 0
    #: monotonic instant this job's own timeout fires, or None when the job
    #: has no deadline. Set by the worker; a Job built outside one has no
    #: ceiling and its declared step budgets apply as declared.
    _dxe_deadline: float | None = None
    #: The job timeout in seconds that ``_dxe_deadline`` was set from (None:
    #: no timeout). Set with it by the worker; it is what a ``JobTimeout``
    #: raised for a statement the deadline cancelled names.
    _dxe_timeout: float | None = None
    #: True once this execution successfully requeued its own row
    #: (reschedule() / durable sleep). The worker reads it to tell "my
    #: completion no-oped because the reschedule won, by design" apart from
    #: "my completion no-oped because I was superseded" — the first is
    #: routine, the second deserves a warning.
    _dxe_rescheduled: bool = False

    def __post_init__(self) -> None:
        # a Job constructed outside the worker (tests, direct use) still has
        # a coherent epoch to fence its checkpoint writes on
        if isinstance(self.job, dict):
            self._dxe_epoch = self.job.get("run_epoch", 0)

    @property
    def log(self) -> Logger:
        """The platform logger, bound to this job's id and attempt: what it
        logs (like anything logged inside the attempt) is kept as the
        attempt's log (:mod:`hyperdjango.jobs.attempt_logs`) besides reaching
        the process's own sinks."""
        return logger.bind(job_id=self.job["id"], attempt=self.job["attempts"])

    def require_run(self) -> RunContext:
        """:attr:`run`, typed: the run context of a job that is always a DAG
        node or a schedule's firing, or :class:`~hyperdjango.jobs.dags.NoRunContext`
        naming this job when it is neither -- no None to check."""
        if self.run is None:
            raise NoRunContext(
                f"{self.job_name or type(self).__qualname__}.require_run(): this "
                "job is neither a DAG run's node nor a schedule's firing, so it "
                "has no run context (self.run is None)"
            )
        return self.run

    def require_asset(self) -> AssetContext:
        """:attr:`asset`, typed: a materializer's context, or
        :class:`~hyperdjango.jobs.assets.NoAssetContext` naming this job when
        it is not one."""
        return materializer_context(
            f"{self.job_name or type(self).__qualname__}.require_asset()", self.asset
        )

    def require_check(self) -> CheckContext:
        """:attr:`asset`, typed: an asset check's context, or
        :class:`~hyperdjango.jobs.assets.NoAssetContext` naming this job when
        it is not one."""
        return check_context(
            f"{self.job_name or type(self).__qualname__}.require_check()", self.asset
        )

    # @abc.abstractmethod # can't use with @dataclass
    def task(self, *args: Any, **kwargs: Any) -> Any:
        """User-implemented task definition.

        To run async tasks, return a coroutine.
        To run an async generator, return an async generator.
        To run a regular method, just return the result directly."""
        raise NotImplementedError("Subclass must define a concrete task runner!")

    @classmethod
    def typed_task(cls) -> Callable[..., object]:
        """The callable whose signature and annotations ARE this job's task
        parameters: what an enqueue's and a DAG node's arguments are checked
        against (``@job``), a bound upstream result or asset value is typed by
        and resources are read off. The task -- for a function job, the
        function it wraps; a Sensor overrides it with its ``poke``, a
        function asset or check with its function's parameters after the
        context."""
        return cls.fn if cls.fn is not None else cls.task

    def perform(self) -> Any:
        """Call subclass .task() with arguments from DB

        Subclasses can override 'perform' if it needs to be async."""
        return self.task(**self.job["kwargs"])

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        """Serve an HTTP request addressed to this job class.

        A class that overrides this is served by the application serving its
        queue -- the PyJobby front, and any application that
        ``JobQueue.install(app)``\\ s -- at ``/jobs/web/<job_name>``
        (and anything below it, ``context.subpath``), for every method,
        behind :attr:`web_permission` (``hyperdjango.jobs.job_web``).
        ``context`` names the class and carries the jobs database and a
        client on it, so a handler can enqueue this job, read its rows or
        answer from its own state. Return a ``Response``; raise
        ``HTTPException`` for a refusal (the unified error body, as every
        platform route answers). A class that does not override it is not
        served: its path is the unified 404.
        """
        raise NotImplementedError(
            f"{cls.__module__}.{cls.__qualname__} does not implement web()"
        )

    # ------------------------------------------------------------------
    # Lifecycle hooks: override to act on an outcome once it is recorded
    # ------------------------------------------------------------------
    #
    # The worker calls a hook only when the class overrides it, only AFTER
    # the outcome it reports is written (so a hook can never change it), and
    # only for an outcome that worker wrote: a superseded attempt, a cancel,
    # a reschedule or durable sleep, and anything the monitor records for a
    # lost worker fire none. A hook may be ``def`` (run on a job thread) or
    # ``async def`` (run on the worker's loop); it runs in the job's tenant,
    # under the span that enqueued it, for at most ``hook_timeout_seconds`` seconds.
    # What it raises is logged and counted (hyperdjango_jobs_hook_errors_total),
    # and the worker carries on. ``self.job`` is the row as it was claimed.

    def on_success(self, result: Any) -> Awaitable[None] | None:
        """The job FINISHED and its result is recorded. ``result`` is what
        the task returned (also when the row does not store it,
        ``save_result=False``)."""
        return None

    def on_retry(
        self, error: BaseException, attempt: int, delay: datetime.timedelta
    ) -> Awaitable[None] | None:
        """The attempt numbered ``attempt`` (1 for the first) FAILED with
        ``error`` and the job is requeued to run again -- as attempt
        ``attempt + 1`` -- after ``delay``. A timeout's ``error`` is the
        worker's ``JobTimeout``."""
        return None

    def on_failure(self, error: BaseException) -> Awaitable[None] | None:
        """The job was DEAD-LETTERED (state 'dead_lettered'): its retries are spent,
        its class refused a retry (``retry_on``, ``idempotent``), its timeout
        policy is ``fail``, or it succeeded with a result that cannot be
        stored. ``error`` is the last attempt's exception."""
        return None

    # ------------------------------------------------------------------
    # DXE: durable execution primitives
    # ------------------------------------------------------------------

    def _dxe_bind(self, checkpoints: list[Any], epoch: int) -> None:
        """Called by the worker before execution: attach recorded
        checkpoints and this attempt's fencing epoch."""
        self._dxe_steps = {row["step_seq"]: row for row in checkpoints}
        self._dxe_seq = 0
        self._dxe_epoch = epoch

    def _dxe_next_seq(self) -> int:
        self._dxe_seq += 1
        return self._dxe_seq

    @property
    def cancelled(self) -> bool:
        """True once cancellation of this job has been requested (poll this
        from long sync loops; async code is cancelled at await points)."""
        return self.s._cancel_current

    def _dxe_resume(self, name: str) -> tuple[int, Any]:
        """Consume the next sequence number and make the replay decision.

        Returns ``(seq, output)``: *output* is the recorded result to hand
        back **without executing**, or the ``_DXE_RUN`` sentinel when this
        call has to really execute (no checkpoint, or a recorded failure —
        a failed step is not a result). A name mismatch raises
        NondeterminismError before anything runs.

        Every checkpointed primitive that can execute user code goes
        through here, so ``step()`` and ``transaction()`` cannot drift
        apart in their replay behavior."""
        seq = self._dxe_next_seq()
        prior = self._dxe_steps.get(seq)
        if prior is not None:
            if prior["name"] != name:
                raise dxe.NondeterminismError(
                    f"step {seq} was '{prior['name']}' on a previous attempt "
                    f"but is '{name}' now — job code must be deterministic "
                    f"outside steps"
                )
            if prior["error"] is None:
                logger.debug(f"[job {self.job['id']}] step {seq} '{name}' replayed")
                return seq, prior["output"]
            # recorded failure: fall through and re-execute this step
        return seq, _DXE_RUN

    def _dxe_budget(self, timeout: float | None | StepTimeout) -> float | None:
        """Resolve this call's per-step budget, or None for "unbounded".

        Precedence is per-call > class default: a call that names no
        ``timeout_seconds=`` takes the class's ``step_timeout_seconds``, and
        ``timeout_seconds=None``
        removes the bound for that call (None is "no limit" everywhere; 0 is
        refused, by :func:`check_step_budget`).

        **The job's deadline is a ceiling, and only the tighter of the two
        bounds is ever armed.** A per-step budget is installed only while it
        is strictly tighter than the time the job has left; once the job's
        own deadline is the binding constraint, that deadline is left to fire
        alone. So a step timeout can never outlive the job's deadline, the
        job timeout still fires however the work is split into steps, and the
        two can never race to report the same overrun as two different
        failures."""
        budget = (
            self.step_timeout_seconds
            if timeout is CLASS_STEP_TIMEOUT
            else check_step_budget(timeout, "timeout_seconds=")
        )
        if budget is None:
            return None
        if self._dxe_deadline is not None:
            remaining = self._dxe_deadline - time.monotonic()
            if remaining <= budget:
                logger.warning(
                    "[job {}] step budget {:g}s exceeds the {:.1f}s this job "
                    "has left; the job timeout is the binding deadline",
                    self.job["id"],
                    budget,
                    remaining,
                )
                return None
        return budget

    async def _dxe_invoke(
        self,
        name: str,
        fn: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        budget: float | None,
    ) -> Any:
        """Call ``fn`` under its per-step budget — the one place both
        primitives execute user code, so their timeout behavior cannot drift.

        ``budget`` is the caller's ``_dxe_budget(timeout)``: resolved once per
        call, because ``transaction()`` arms the same number as the statement
        timeout of the transaction it opens around this.

        Raises ``StepTimeoutError`` when the budget expires; the caller
        records that as the step's error and lets it take the job's ordinary
        retry path.

        The budget scopes **only** ``fn``. The checkpoint write happens after
        this returns, outside the cancel scope, because a cancellation
        delivered into the checkpoint write would abandon the observability
        it exists to provide — and, in ``transaction()``, would fire inside
        an open transaction.

        Interruption is real for a coroutine and impossible for a blocking
        synchronous ``fn``: cancellation is delivered at an await point, and
        a function that never yields to the event loop has none. A sync
        ``fn`` that overruns therefore runs to completion and, if it
        succeeded, is recorded as a success — the overrun is logged, not
        invented into a failure. ``self.cancelled`` remains pollable from such
        a loop, but it reports an *operator* cancel request, not an expiring
        budget — a synchronous loop that wants to bound itself must watch its
        own clock.

        A coroutine that *catches* its budget's cancellation and returns
        anyway does not get that value checkpointed as a completed step: the
        same refusal the job's own deadline makes in ``_execute``, for the
        same reason. It is keyed on this scope's timer having fired, not on a
        clock read, so a step that finishes just inside its budget is
        untouched — and a blocking sync ``fn`` never trips it at all, because
        it starves the timer it would have to have fired."""
        began = time.monotonic()

        if budget is None:
            result = fn(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result

        try:
            async with asyncio.timeout(budget) as bounded:
                result = fn(*args, **kwargs)
                if asyncio.iscoroutine(result):
                    result = await result
        except TimeoutError as expired:
            if not bounded.expired():
                raise  # fn's OWN timeout, not this step's budget: don't relabel
            raise dxe.StepTimeoutError(name, budget) from expired

        if bounded.expired():
            # fn caught this budget's cancellation and returned anyway
            logger.warning(
                "[job {}] step '{}' caught its own budget's cancellation and "
                "returned; recording the step timeout instead of that result",
                self.job["id"],
                name,
            )
            raise dxe.StepTimeoutError(name, budget)

        elapsed = time.monotonic() - began
        if elapsed > budget:
            # only reachable when fn blocked the event loop: the timer never
            # got to run, so nothing could interrupt it
            logger.warning(
                "[job {}] synchronous step '{}' ran {:.3f}s over its {:g}s "
                "budget; a blocking step cannot be interrupted",
                self.job["id"],
                name,
                elapsed - budget,
                budget,
            )
        return result

    async def _dxe_record(
        self,
        seq: int,
        name: str,
        output: str | None,
        error: str | None,
        started_monotonic: float,
    ) -> None:
        """Write this step's checkpoint, fenced on our run_epoch.

        ``output`` is the step's value already bound for its jsonb column
        (``dxe.nullable_jsonb``): encoded by the caller, so a value with no
        JSON form is refused before anything is written.

        ``started_monotonic`` is this worker's ``time.monotonic()`` when the
        step began; only the span since then is sent, and the statement stamps
        started_at/finished_at on the database's clock (``dxe`` STEP_STAMPS).

        Runs on the worker's Database in this flow, so it joins whatever
        transaction this flow holds — which is exactly what makes
        ``transaction()`` atomic. Raises StaleExecutionError when the fence
        rejects the write (a newer attempt owns the job).

        Nothing here re-sends a statement: inside a transaction a lost
        connection must fail the step (a checkpoint committed on a NEW
        connection while the server rolled the application write back would
        record work that no longer exists), and outside one the failure is
        the job's to handle like any other."""
        recorded = await self.s._db().query_one(
            STMTS["record-step"],
            self.job["id"],
            seq,
            name,
            output,
            error,
            self._dxe_epoch,
            time.monotonic() - started_monotonic,
        )
        if recorded is None:
            raise dxe.StaleExecutionError(
                f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
            )

    async def step(
        self,
        name: str,
        fn: Any,
        *args: Any,
        timeout_seconds: float | None | StepTimeout = CLASS_STEP_TIMEOUT,
        **kwargs: Any,
    ) -> Any:
        """Execute ``fn(*args, **kwargs)`` as a durable, checkpointed step.

        On success the return value (must be JSON-serializable) is recorded;
        any later attempt of this job returns the recorded value without
        re-executing. On failure the error is recorded for observability
        and the exception propagates into the job's normal retry path — the
        next attempt fast-forwards every completed step and re-executes
        only from the failure onward.

        ``timeout_seconds`` bounds this one step (unnamed, the class's
        ``step_timeout_seconds``; ``None`` removes the bound for this call; 0 is
        refused). Blowing
        the budget raises ``StepTimeoutError``, which is recorded as this
        step's error — ``hyper jobs jobs steps`` then names the step that hung
        and says it was a timeout — and then takes the same retry path as any
        other step failure. See ``_dxe_invoke`` for what "timeout" can and
        cannot mean for a *synchronous* ``fn``, and ``_dxe_budget`` for how a
        step budget composes with the job's own deadline.

        ``timeout_seconds`` is consumed here rather than forwarded, so a
        function that wants its own ``timeout_seconds=`` keyword must be
        wrapped first (``lambda: fn(timeout_seconds=5)``, or a closure).

        A return value with no JSON form (NaN, a datetime, bytes, a set) is
        REFUSED by name and recorded as this step's failure: storing a
        stand-in would make every replay hand back a different value than
        the first run did.

        **At-least-once**: the effect and the checkpoint commit separately,
        so a crash between them re-executes ``fn`` on the next attempt.
        Make external effects idempotent — or, when the effect is a write to
        *this* database, use ``transaction()`` and get exactly-once.
        """
        seq, replayed = self._dxe_resume(name)
        if replayed is not _DXE_RUN:
            return replayed

        started_monotonic = time.monotonic()
        budget = self._dxe_budget(timeout_seconds)
        try:
            result = await self._dxe_invoke(name, fn, args, kwargs, budget)
            output = dxe.nullable_jsonb(result, f"step {name!r}'s output")
        except dxe.DXEError:
            raise
        except Exception as e:
            try:
                await self._dxe_record(
                    seq, name, None, f"{type(e).__name__}: {e}", started_monotonic
                )
            except dxe.StaleExecutionError as stale:
                raise stale from e
            raise

        await self._dxe_record(seq, name, output, None, started_monotonic)
        return result

    def _dxe_statement_bound(self, budget: float | None) -> float | None:
        """The statement timeout a durable transaction arms, or None.

        A statement runs inline on this worker's loop, so while one is
        blocked (on a lock, on a slow plan) no asyncio timer can fire: not the
        step budget, not the job deadline, not cancel delivery. The server
        has to end it instead, at the tighter of the two bounds -- the step
        budget when ``_dxe_budget`` armed one, else what is left of the job's
        deadline -- so no query outlives the time its job has."""
        if budget is not None:
            return budget
        if self._dxe_deadline is None:
            return None
        return max(self._dxe_deadline - time.monotonic(), _MIN_STATEMENT_BOUND)

    @contextlib.asynccontextmanager
    async def _dxe_transaction(
        self, name: str, budget: float | None
    ) -> AsyncIterator[Database]:
        """One durable transaction on the worker's Database, bounded.

        Outermost: armed with ``_dxe_statement_bound(budget)``, and a
        statement the server cancels at that bound is reported as the bound
        that expired -- ``StepTimeoutError`` for the step budget,
        ``JobTimeout`` for the job deadline -- exactly as the asyncio timer
        would have reported it, had the statement let the loop run.

        Nested (a ``send()`` inside a ``transaction()`` function, or job code
        that opened its own transaction): a savepoint, bounded by the
        enclosing transaction's timeout. A second ``SET LOCAL`` would outlive
        the savepoint and bound the enclosing transaction too."""
        database = self.s._db()
        bound = None if database.in_transaction() else self._dxe_statement_bound(budget)
        try:
            async with database.transaction(statement_timeout_seconds=bound):
                yield database
        except QueryCanceled as cancelled:
            if bound is None:
                raise
            if budget is not None:
                raise dxe.StepTimeoutError(name, budget) from cancelled
            raise dxe.JobTimeout(self._dxe_timeout) from cancelled

    async def transaction(
        self,
        name: str,
        fn: Any,
        *args: Any,
        timeout_seconds: float | None | StepTimeout = CLASS_STEP_TIMEOUT,
        **kwargs: Any,
    ) -> Any:
        """Execute ``fn(db, *args, **kwargs)`` **exactly once**: the work
        and its checkpoint commit or roll back together.

        Identical to ``step()`` in every replay respect — same sequence
        numbering, same fast-forward of a completed checkpoint, same
        re-execution of a recorded failure, same NondeterminismError on a
        name mismatch, same ``timeout_seconds`` budget with the same
        ``StepTimeoutError`` recorded against the step (they share
        ``_dxe_resume`` and ``_dxe_invoke``). The difference is
        atomicity: ``fn`` is handed the worker's own ``Database`` inside an
        explicit ``db.transaction()``, and the checkpoint is written in that
        same transaction before the commit. There is no window between the
        effect and the checkpoint for a crash to fall into.

        The epoch fence and exactly-once are the same mechanism here: the
        checkpoint insert is conditional on this execution still owning the
        job, so a superseded attempt's checkpoint matches zero rows, raises
        StaleExecutionError *inside* the transaction, and takes the
        application write down with it. A zombie worker cannot commit
        application data for a job another worker has taken over — and the
        fence is a LOCK on the job row (``FOR SHARE``), not a read of it, so
        that holds even when the takeover commits while this transaction is
        already open: the checkpoint blocks on the requeue, then re-evaluates
        against the bumped epoch and matches nothing.

        Failure path: when ``fn`` raises, the transaction (including the
        checkpoint) is rolled back, and the error checkpoint is then
        recorded in a **separate** transaction — observability must survive
        the rollback that erased the work. A blown ``timeout_seconds`` is that same
        path: the budget expires *inside* the transaction -- as the asyncio
        timer when ``fn`` awaits, and as the transaction's statement timeout
        when a statement blocks the loop (``_dxe_transaction``) -- and the
        raise rolls the application write back on the way out. The
        connection is left clean and idle, never mid-transaction.

        Caveats, because this guarantee is exactly as wide as the
        transaction it runs in:

        * **Use the Database you are handed.** Its statements in this flow
          (and in tasks this flow starts, which copy its context) run in the
          transaction. Anything ``fn`` does through ANOTHER ``Database``
          (another pool, a router-chosen or per-tenant handle), on another
          thread, over HTTP or to a file is outside it and is *not* rolled
          back with it — that work is at-least-once, exactly like ``step()``.
        * Do not commit, roll back, or disconnect the Database inside ``fn``.
        * If this flow already holds a transaction on that Database, this
          opens a savepoint instead; the write and the checkpoint still stand
          or fall together, they just commit with the enclosing transaction.
        """
        seq, replayed = self._dxe_resume(name)
        if replayed is not _DXE_RUN:
            return replayed

        started_monotonic = time.monotonic()
        budget = self._dxe_budget(timeout_seconds)
        try:
            async with self._dxe_transaction(name, budget) as database:
                result = await self._dxe_invoke(
                    name, fn, (database, *args), kwargs, budget
                )
                # inside the transaction: a refused output or a fenced-out
                # checkpoint raises, and the rollback undoes the application
                # write with it
                output = dxe.nullable_jsonb(result, f"step {name!r}'s output")
                await self._dxe_record(seq, name, output, None, started_monotonic)
        except dxe.DXEError:
            raise
        except Exception as e:
            # the application transaction has rolled back, so the error
            # checkpoint needs a transaction of its own to survive
            try:
                await self._dxe_record(
                    seq, name, None, f"{type(e).__name__}: {e}", started_monotonic
                )
            except dxe.StaleExecutionError as stale:
                raise stale from e
            raise
        return result

    async def sleep(self, seconds: float) -> None:
        """Durable sleep: checkpoint a wake time, reschedule this job for
        it, and unwind. When the job is claimed again after the wake time,
        execution fast-forwards straight past this sleep.

        Survives worker restarts and host failures — the sleep lives in the
        database, not in a process."""
        seq = self._dxe_next_seq()
        prior = self._dxe_steps.get(seq)
        name = "dxe.sleep"

        if prior is not None:
            if prior["name"] != name:
                raise dxe.NondeterminismError(
                    f"step {seq} was '{prior['name']}' on a previous attempt "
                    f"but is a sleep now"
                )
            wake_at = datetime.datetime.fromisoformat(prior["output"]["wake_at"])
            # measured against the DATABASE clock — the same clock the
            # reschedule's run_at gate uses, so a skewed worker cannot
            # wake "early" and re-sleep an extra round forever
            db_now = await self.s._db().query_val(STMTS["now"])
            remaining = delta_seconds(wake_at - db_now)
            if remaining <= 0:
                return  # slept enough on a previous attempt; continue
            # woken early (operator requeue): go back to sleep for the rest
            await self._reschedule(datetime.timedelta(seconds=remaining))
            raise dxe.DurableSleep(wake_at)

        db_now = await self.s._db().query_val(STMTS["now"])
        wake_at = db_now + datetime.timedelta(seconds=seconds)
        await self._dxe_record(
            seq,
            name,
            dxe.nullable_jsonb({"wake_at": wake_at.isoformat()}),
            None,
            time.monotonic(),
        )
        await self._reschedule(datetime.timedelta(seconds=seconds))
        raise dxe.DurableSleep(wake_at)

    async def compact(self) -> bool:
        """Discard this job's checkpoint log and restart its step sequence.

        Replay costs about 0.9 us and 260 bytes per recorded step, linearly
        (``hyper jobs bench replay``). A job whose step count tracks *work done* never
        notices. A job whose step count tracks *elapsed time* — a state
        machine that wakes, finds no mail, sleeps, and repeats — pays a little
        more on every wake, forever. This is what bounds that: after
        compaction the log is empty and the next ``step()`` is sequence 1
        again, so a machine's replay cost is one turn's worth of checkpoints
        rather than its whole life's.

        **The contract you take on by calling this.** The checkpoint log is
        what stops completed work re-running after a crash. Throwing it away
        is only safe where your code can re-derive its position from durable
        state it wrote itself — a machine that reads its own
        ``set_event("machine.state")`` at entry can; a linear ``task()`` that
        relies on replay to skip the first nine of ten steps cannot, and
        calling this there means step one runs twice.

        Returns False and does nothing while a previous attempt's log is
        still being replayed, because compacting mid-replay would delete
        checkpoints this attempt has not yet caught up to and silently
        re-execute them. That makes the safe call site a loop boundary: call
        it each time round, and it takes effect on the first pass that owes
        nothing to a previous attempt.

        Fenced like every other durable write: a superseded execution cannot
        delete a live one's checkpoints. Two statements in one transaction --
        the fence (which takes the row's EXCLUSIVE lock rather than the shared
        one every other fence takes), then the delete under a fresh snapshot.
        ``COMPACT_FENCE_SQL`` says why the pair beats the single statement it
        replaced.

        **When the position you re-derive from is a durable value this job
        publishes, use** :meth:`commit_position` **instead**: it writes that
        value and wipes the log in ONE transaction, which is the only way a
        crash cannot land between the two.
        """
        if self._dxe_steps and self._dxe_seq < max(self._dxe_steps):
            return False
        await self._dxe_compact(None)
        return True

    async def commit_position(self, key: str, value: Any) -> None:
        """Publish ``key = value`` and discard the checkpoint log, ATOMICALLY.

        :meth:`compact` plus :meth:`set_event` in one transaction, and the
        combination is the point. A loop that re-derives its position from a
        published value has exactly two durable facts -- the value, and the log
        of how it got there -- and they must never be committed separately:

        * publish, THEN wipe, and a crash in between leaves the NEW position
          with the OLD log. The next attempt re-derives the new position and
          then replays a log recorded against the old one, which mismatches at
          the first sequence number and raises ``NondeterminismError``. The log
          is unchanged by the failed attempt, so every retry replays it
          identically: the job is poisoned permanently, and only a
          checkpoint-wiping ``rerun --fresh`` recovers it. Reproduced.
        * wipe, THEN publish, and a crash in between leaves the OLD position
          with an EMPTY log -- the last turn's work silently un-done and about
          to be re-done, with its side effects.

        Committed together there is no third state: every crash point leaves
        either (old position, whole log), which replays convergently, or (new
        position, empty log), which starts clean.

        THE WIPE IS UNCONDITIONAL HERE, where :meth:`compact` refuses while a
        previous attempt's log is still being replayed. That guard exists
        because a caller that has not caught up may still consume checkpoints
        it has not reached; a caller that is publishing its position in this
        very transaction has, by definition, finished with everything the log
        holds. It also has to be unconditional: a checkpointed primitive nested
        INSIDE a completed step (the documented ``transaction()``-in-an-action
        pattern) consumed a sequence number that the step's fast-forward never
        re-allocates, so the log's high-water mark is permanently out of the
        replaying execution's reach and the guard would refuse forever.

        Raises ``StaleExecutionError`` if this execution has been superseded,
        and then neither half has been written.
        """
        await self._dxe_compact((key, value))

    async def _dxe_compact(self, publish: tuple[str, Any] | None) -> None:
        """The compaction transaction, shared by both call sites above.

        Bounded by the job's deadline like every durable transaction (the
        fence can wait on an in-flight writer's lock): ``_dxe_transaction``.
        A connection lost inside it fails the attempt and is never retried on
        a new connection -- for the unfenced delete below that would mean
        wiping checkpoints outside the transaction, outside the lock, possibly
        for a NEW attempt the monitor started during the same outage."""
        # Encoded before the transaction opens: a value with no JSON form is
        # refused without taking a lock. An event row is NOT NULL, so None
        # publishes JSON null.
        published_value = (
            None
            if publish is None
            else dxe.stored_json(publish[1], f"the published event {publish[0]!r}")
        )
        async with self._dxe_transaction("dxe.compact", None) as database:
            # THE FENCE GOES FIRST, always, and takes the row EXCLUSIVELY. The
            # publish below fences with `FOR SHARE` on the same row, so
            # publishing first would leave this transaction holding a share
            # lock and reaching for the exclusive one -- the lock-upgrade
            # deadlock dxe.COMPACT_FENCE_SQL takes the exclusive lock to avoid.
            fenced = await database.query_one(
                STMTS["compact-fence"], self.job["id"], self._dxe_epoch
            )
            if fenced is None:
                raise dxe.StaleExecutionError(
                    f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
                )
            if publish is not None:
                published = await database.query_one(
                    STMTS["set-event"],
                    self.job["id"],
                    publish[0],
                    published_value,
                    self._dxe_epoch,
                )
                if published is None:
                    raise dxe.StaleExecutionError(
                        f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
                    )
            # No epoch filter on this one: it is unreachable except behind the
            # fence above, in this transaction, holding the lock that fence
            # took.
            removed = int(
                await database.query_val(STMTS["compact-steps"], self.job["id"])
            )
        self._dxe_steps.clear()
        self._dxe_seq = 0
        if removed:
            logger.debug(f"[job {self.job['id']}] compacted {removed} checkpoints")

    async def _reschedule(self, interval: datetime.timedelta) -> None:
        """Requeue this job for a future run, fenced to THIS attempt.

        Raises StaleExecutionError if this execution has been superseded,
        so a stale attempt can neither requeue a live one nor keep running.
        """
        applied = await self.s._db().query_one(
            STMTS["reschedule"], self.job["id"], interval, self._dxe_epoch
        )
        if applied is None:
            raise dxe.StaleExecutionError(
                f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
            )
        self._dxe_rescheduled = True

    async def set_event(self, key: str, value: Any) -> None:
        """Publish a key/value event on this job (idempotent upsert).
        Clients and other jobs read it with get_event; waiters are woken
        via NOTIFY.

        ``value`` is any JSON value; ``None`` publishes JSON null (the key is
        then SET, to null, which a waiter sees as published). A value with no
        JSON form is refused by name."""
        applied = await self.s._db().query_one(
            STMTS["set-event"],
            self.job["id"],
            key,
            dxe.stored_json(value, f"event {key!r}'s value"),
            self._dxe_epoch,
        )
        if applied is None:
            raise dxe.StaleExecutionError(
                f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
            )

    async def get_event(self, key: str, job_id: int | None = None) -> Any | None:
        """Read a published event — this job's by default, another job's by
        id. Returns None when the key has never been set.

        Deliberately NOT a checkpointed step. An event is durable state, so
        reading it is a query rather than an effect, and recording the answer
        would freeze the first value read into every later replay — which is
        the opposite of what a caller re-deriving its position after a crash
        wants. The value returned is the one committed now.
        """
        row = await self.s._db().query_one(
            STMTS["get-event"], job_id or self.job["id"], key
        )
        return None if row is None else row["value"]

    async def send(
        self, dest_job_id: int, message: Any, topic: str | None = None
    ) -> None:
        """Send a durable message to another job's mailbox — exactly once
        across retries.

        The mailbox insert is a write to this same database, which is
        precisely the case ``transaction()`` exists for: the insert and its
        checkpoint commit together, so there is no crash window in which the
        message was delivered but unrecorded (a retry would re-send) or
        recorded but undelivered. The insert is additionally fenced on the
        SENDER's epoch, so a superseded execution delivers nothing.

        ``message`` is any JSON value (a mailbox row is NOT NULL, so ``None``
        sends JSON null); a value with no JSON form is refused by name and
        recorded as this send's failure."""

        async def _do_send(database: Database) -> int:
            row = await database.query_one(
                STMTS["send"],
                dest_job_id,
                topic,
                dxe.stored_json(
                    message, f"the message to job {dest_job_id} on {topic!r}"
                ),
                self.job["id"],
                self._dxe_epoch,
            )
            if row is None:
                raise dxe.StaleExecutionError(
                    f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
                )
            return int(row["id"])

        await self.transaction(f"dxe.send:{dest_job_id}:{topic or ''}", _do_send)

    async def recv(
        self,
        topic: str | None = None,
        timeout_seconds: float = 60,
        poll_interval_seconds: float = 0.25,
    ) -> Any | None:
        """Await one durable message for this job (oldest first), or None on
        timeout. Consuming a message and checkpointing it are ONE statement,
        so there is no crash window in which a message was consumed but not
        recorded: a retry of this job either replays the recorded message or
        finds it still pending — never neither. The consume is fenced on this
        execution's epoch, so a superseded attempt cannot eat a message the
        live attempt is entitled to.

        A recv that times out records None as this call site's answer; on
        replay that recorded None comes back without waiting again."""
        seq = self._dxe_next_seq()
        prior = self._dxe_steps.get(seq)
        name = f"dxe.recv:{topic or ''}"

        if prior is not None:
            if prior["name"] != name:
                raise dxe.NondeterminismError(
                    f"step {seq} was '{prior['name']}' on a previous attempt "
                    f"but is a recv now"
                )
            if prior["error"] is None:
                return prior["output"]

        started_monotonic = time.monotonic()
        # the wait budget is a local duration, so it runs on the monotonic
        # clock like every other budget in the engine — wall time can jump
        deadline = time.monotonic() + timeout_seconds
        database = self.s._db()
        while True:
            row = await database.query_one(
                STMTS["recv"],
                self.job["id"],
                seq,
                topic,
                name,
                self._dxe_epoch,
                time.monotonic() - started_monotonic,
            )
            if row is None or not row["fenced"]:
                raise dxe.StaleExecutionError(
                    f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
                )
            if row["replayed"]:
                # this seq already holds a committed answer (a lost
                # connection raced an earlier commit of this very call);
                # nothing was consumed just now
                return row["prior_output"]
            if row["consumed"]:
                return row["message"]
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(poll_interval_seconds)

        # Timed out with nothing pending: record None as this call site's
        # durable answer. There is no effect to pair with, so the plain
        # (fenced, idempotent) checkpoint write suffices. SQL NULL, not JSON
        # null: the recorded answer is "no message", read back as None.
        await self._dxe_record(seq, name, None, None, started_monotonic)
        return None

    # ------------------------------------------------------------------
    # DXE: parked waits -- waiting that holds no worker
    # ------------------------------------------------------------------
    #
    # Each wait is two checkpoints (dxe's parked-waits section): its deadline,
    # recorded the first time the call site is reached, and its answer,
    # recorded once what it waits on is there or the deadline passed. Between
    # them the job PARKS -- 'waiting', what it waits on in its own columns --
    # and its attempt ends: the writer of that thing wakes it in the writer's
    # transaction, and the woken job replays to the wait and answers it. A
    # replay returns the recorded answer; a timeout raises dxe.WaitTimedOut at
    # the same call site every time.

    async def _dxe_wait_deadline(
        self, what: str, timeout_seconds: float | None
    ) -> datetime.datetime | None:
        """This wait's deadline (None: no timeout): the database clock plus
        ``timeout_seconds``, checkpointed the first time the call site is
        reached, so every re-entry measures from the same instant."""
        if timeout_seconds is not None and not (
            isinstance(timeout_seconds, int | float)
            and not isinstance(timeout_seconds, bool)
            and math.isfinite(timeout_seconds)
            and timeout_seconds > 0
        ):
            raise ValueError(
                f"a wait on {what} takes timeout_seconds above 0 (None: no limit), "
                f"got {timeout_seconds!r}"
            )
        seq = self._dxe_next_seq()
        name = f"dxe.wait-deadline:{what}"
        prior = self._dxe_steps.get(seq)
        if prior is not None:
            if prior["name"] != name:
                raise dxe.NondeterminismError(
                    f"step {seq} was '{prior['name']}' on a previous attempt "
                    f"but is a wait on {what} now"
                )
            if prior["error"] is None:
                recorded = prior["output"]["deadline"]
                return (
                    None
                    if recorded is None
                    else datetime.datetime.fromisoformat(recorded)
                )
        started_monotonic = time.monotonic()
        deadline: datetime.datetime | None = None
        if timeout_seconds is not None:
            db_now = await self.s._db().query_val(STMTS["now"])
            deadline = db_now + datetime.timedelta(seconds=timeout_seconds)
        await self._dxe_record(
            seq,
            name,
            dxe.nullable_jsonb(
                {"deadline": None if deadline is None else deadline.isoformat()}
            ),
            None,
            started_monotonic,
        )
        return deadline

    def _dxe_wait_answer(
        self, what: str, timeout_seconds: float | None, answer: JSONValue
    ) -> dict[str, JSONValue]:
        """A recorded wait answer, read back: the timeout raised again, else
        the document for its primitive to unpack."""
        if not isinstance(answer, dict):
            raise dxe.NondeterminismError(
                f"the wait on {what} recorded {answer!r}, not a wait's answer"
            )
        if answer.get("timed_out") is True:
            raise dxe.WaitTimedOut(what, float(timeout_seconds or 0))
        return answer

    async def _dxe_wait_settle(
        self,
        seq: int,
        name: str,
        what: str,
        timeout_seconds: float | None,
        deadline: datetime.datetime | None,
        started_monotonic: float,
        kind: db.WaitKind,
        target: int | None,
        key: str | None,
    ) -> NoReturn:
        """Nothing answered the wait: past its deadline, record the timeout as
        its answer and raise it; otherwise park (``STMTS["park"]``) and re-check
        in the same transaction, then unwind with ``dxe.ParkedOnWait``."""
        database = self.s._db()
        if deadline is not None:
            db_now = await database.query_val(STMTS["now"])
            if db_now >= deadline:
                await self._dxe_record(
                    seq,
                    name,
                    dxe.nullable_jsonb({"timed_out": True}),
                    None,
                    started_monotonic,
                )
                raise dxe.WaitTimedOut(what, float(timeout_seconds or 0))
        job_id: int = self.job["id"]
        async with database.transaction():
            # The parker's half of the park/wake handshake (dxe, "THE PARK AND
            # THE WAKE SERIALISE ON ONE LOCK"): exclusive, before the park, held
            # to this commit. A writer mid-transaction makes this wait for its
            # commit, so the re-check below sees what it wrote; a writer after
            # this waits for the commit, then finds the job parked.
            await database.query_val(
                STMTS["park-lock"], dxe.wake_lock_text(kind.value, job_id, target, key)
            )
            parked = await database.query_one(
                STMTS["park"],
                job_id,
                self._dxe_epoch,
                kind.value,
                target,
                key,
                deadline,
            )
            if parked is None:
                raise dxe.StaleExecutionError(
                    f"job {job_id} epoch {self._dxe_epoch} superseded"
                )
            await database.query(STMTS["wake-if-answered"], job_id)
        self._dxe_rescheduled = True
        raise dxe.ParkedOnWait(what, deadline)

    def _dxe_wait_step(self, what: str) -> tuple[int, str, dict[str, Any] | None]:
        """The answer's sequence number, its step name, and its recorded
        checkpoint (None: not answered yet), the name checked on replay."""
        seq = self._dxe_next_seq()
        name = f"dxe.wait:{what}"
        prior = self._dxe_steps.get(seq)
        if prior is not None and prior["name"] != name:
            raise dxe.NondeterminismError(
                f"step {seq} was '{prior['name']}' on a previous attempt "
                f"but is a wait on {what} now"
            )
        if prior is not None and prior["error"] is not None:
            prior = None
        return seq, name, prior

    async def wait_message(
        self, topic: str | None = None, *, timeout_seconds: float | None
    ) -> JSONValue:
        """Consume one durable message for this job (oldest first; of
        ``topic``, or of any topic when None), PARKING until one arrives --
        holding no worker -- for at most ``timeout_seconds`` (None: no limit).

        The send that delivers it wakes this job in its own transaction; the
        woken job replays to here and consumes the message and records it in
        one statement, so a doubled or spurious wake can never consume twice.
        Raises ``dxe.WaitTimedOut`` once the timeout passes (and again on
        every replay of this call site; a message that arrives later is the
        next wait's). Unlike :meth:`recv`, the job's worker is free the whole
        time it waits."""
        what = f"message:{topic or '*'}"
        deadline = await self._dxe_wait_deadline(what, timeout_seconds)
        seq, name, prior = self._dxe_wait_step(what)
        if prior is not None:
            return self._dxe_wait_answer(what, timeout_seconds, prior["output"])[
                "message"
            ]
        started_monotonic = time.monotonic()
        row = await self.s._db().query_one(
            STMTS["wait-recv"],
            self.job["id"],
            seq,
            topic,
            name,
            self._dxe_epoch,
            time.monotonic() - started_monotonic,
        )
        if row is None or not row["fenced"]:
            raise dxe.StaleExecutionError(
                f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
            )
        if row["replayed"]:
            return self._dxe_wait_answer(what, timeout_seconds, row["prior_output"])[
                "message"
            ]
        if row["consumed"]:
            return row["message"]
        await self._dxe_wait_settle(
            seq,
            name,
            what,
            timeout_seconds,
            deadline,
            started_monotonic,
            db.WaitKind.MESSAGE,
            None,
            topic,
        )

    async def wait_event(
        self, job_id: int, key: str, *, timeout_seconds: float | None
    ) -> JSONValue:
        """The value job ``job_id`` publishes under ``key`` (``set_event``),
        PARKING -- holding no worker -- until it is published, for at most
        ``timeout_seconds`` (None: no limit). The publish wakes this job in
        its own transaction. The value read is recorded, so a replay answers
        the same value (unlike :meth:`get_event`, which reads the value
        committed now). Raises ``dxe.WaitTimedOut`` once the timeout passes."""
        what = f"event:{job_id}:{key}"
        deadline = await self._dxe_wait_deadline(what, timeout_seconds)
        seq, name, prior = self._dxe_wait_step(what)
        if prior is not None:
            return self._dxe_wait_answer(what, timeout_seconds, prior["output"])[
                "value"
            ]
        started_monotonic = time.monotonic()
        row = await self.s._db().query_one(STMTS["get-event"], job_id, key)
        if row is not None:
            value: JSONValue = row["value"]
            await self._dxe_record(
                seq, name, dxe.nullable_jsonb({"value": value}), None, started_monotonic
            )
            return value
        await self._dxe_wait_settle(
            seq,
            name,
            what,
            timeout_seconds,
            deadline,
            started_monotonic,
            db.WaitKind.EVENT,
            job_id,
            key,
        )

    async def wait_jobs(
        self, job_ids: list[int], *, timeout_seconds: float | None
    ) -> dict[int, db.JobState]:
        """The terminal state of every job in ``job_ids``, PARKING -- holding
        no worker -- until all of them have one, for at most
        ``timeout_seconds`` (None: no limit). Each job's terminal transition
        wakes this one in its own transaction (it parks on one unfinished job
        at a time). Raises ``dxe.WaitTargetMissing`` naming a job that does
        not exist, ``dxe.WaitTimedOut`` once the timeout passes."""
        if not job_ids or len(set(job_ids)) != len(job_ids):
            raise ValueError(
                f"wait_jobs takes one or more distinct job ids, got {job_ids!r}"
            )
        what = "jobs:" + ",".join(str(job_id) for job_id in job_ids)
        deadline = await self._dxe_wait_deadline(what, timeout_seconds)
        seq, name, prior = self._dxe_wait_step(what)
        if prior is not None:
            answer = self._dxe_wait_answer(what, timeout_seconds, prior["output"])
            return {int(pair[0]): db.JobState(pair[1]) for pair in answer["states"]}
        started_monotonic = time.monotonic()
        database = self.s._db()
        rows = await database.query(STMTS["wait-job-states"], job_ids)
        states: dict[int, str] = {int(row["id"]): row["state"] for row in rows}
        missing = [job_id for job_id in job_ids if job_id not in states]
        if missing:
            raise dxe.WaitTargetMissing(
                f"wait_jobs names jobs {missing}, which do not exist (never did, or "
                "retention reaped them)"
            )
        pending = [
            job_id
            for job_id in job_ids
            if states[job_id] not in lifecycle.TERMINAL_STATES
        ]
        if not pending:
            await self._dxe_record(
                seq,
                name,
                dxe.nullable_jsonb(
                    {"states": [[job_id, states[job_id]] for job_id in job_ids]}
                ),
                None,
                started_monotonic,
            )
            return {job_id: db.JobState(states[job_id]) for job_id in job_ids}
        # The latch first, in its own commit: the target's terminal UPDATE
        # wakes parked jobs only once someone awaits it (jorb_wake_parked_on_job).
        await database.execute(STMTS["latch-job-awaited"], pending[0])
        await self._dxe_wait_settle(
            seq,
            name,
            what,
            timeout_seconds,
            deadline,
            started_monotonic,
            db.WaitKind.JOB,
            pending[0],
            None,
        )

    async def wait_dag_run(
        self, dag_run_id: int, *, timeout_seconds: float | None
    ) -> db.DagRunState:
        """DAG run ``dag_run_id``'s outcome (finished, failed, cancelled),
        PARKING -- holding no worker -- until it has one, for at most
        ``timeout_seconds`` (None: no limit). The transaction that stores the
        outcome wakes this job. Raises ``dxe.WaitTargetMissing`` for a run
        that does not exist, ``dxe.WaitTimedOut`` once the timeout passes."""
        what = f"dag_run:{dag_run_id}"
        deadline = await self._dxe_wait_deadline(what, timeout_seconds)
        seq, name, prior = self._dxe_wait_step(what)
        if prior is not None:
            answer = self._dxe_wait_answer(what, timeout_seconds, prior["output"])
            return db.DagRunState(answer["state"])
        started_monotonic = time.monotonic()
        database = self.s._db()
        state = await database.query_val(STMTS["wait-dag-run-state"], dag_run_id)
        if state is None:
            raise dxe.WaitTargetMissing(
                f"wait_dag_run names DAG run {dag_run_id}, which does not exist "
                "(never did, or retention reaped it)"
            )
        if db.DagRunState(state) in db.DAG_RUN_OUTCOMES:
            await self._dxe_record(
                seq, name, dxe.nullable_jsonb({"state": state}), None, started_monotonic
            )
            return db.DagRunState(state)
        await database.execute(STMTS["latch-dag-awaited"], dag_run_id)
        await self._dxe_wait_settle(
            seq,
            name,
            what,
            timeout_seconds,
            deadline,
            started_monotonic,
            db.WaitKind.DAG_RUN,
            dag_run_id,
            None,
        )

    async def _stream_append(
        self, name: str, key: str, value: Any, closed: bool
    ) -> int:
        """Append one row to stream ``key`` and checkpoint it as one commit.

        The shared body of ``stream_write`` and ``stream_close``: the two
        differ only in the marker column and the checkpoint name they consume
        a sequence number under, so the exactly-once argument is written
        once. Returns the position the row took.

        THREE OUTCOMES, and the statement reports them separately because they
        need opposite responses: the fence failed (this execution has been
        superseded -- abandon quietly, StaleExecutionError), the stream is
        already closed (a caller bug that must be recorded as a step failure,
        StreamClosedError), or the row landed and its position comes back.
        """

        async def _do_append(database: Database) -> int:
            # A nullable column: None is SQL NULL, which is a streamed null on
            # a row that is not the closing marker, and no value on the one
            # that is (hyperdjango/jobs/models.py JobStream).
            row = await database.query_one(
                STMTS["stream-append"],
                self.job["id"],
                key,
                dxe.nullable_jsonb(value),
                closed,
                self._dxe_epoch,
            )
            # Checked before the closed marker: a superseded execution has no
            # standing to complain about anything, and "abandon quietly" is
            # the only correct answer for it.
            if row is None or not row["fenced"]:
                raise dxe.StaleExecutionError(
                    f"job {self.job['id']} epoch {self._dxe_epoch} superseded"
                )
            if row["already_closed"]:
                raise dxe.StreamClosedError(self.job["id"], key, closing=closed)
            return int(row["seq"])

        return int(await self.transaction(name, _do_append))

    async def stream_write(self, key: str, value: Any) -> int:
        """Append ``value`` to this job's durable stream ``key``; returns the
        position it took (dense, 0-based, per key).

        A stream is ordered output a client reads INCREMENTALLY while the job
        is still running — progress rows, log lines, partial results — where
        ``set_event`` keeps one current value and the mailbox delivers to one
        consumer.

        **Exactly once per call site**, by the same mechanism as ``send()``:
        the append is a write to this database, so it runs through
        ``transaction()`` and commits with its own checkpoint. A crash cannot
        land the row without recording it (a retry would append a second copy)
        nor record it without landing it. On a later attempt the checkpoint
        fast-forwards and returns the recorded position, so a job that streams
        five rows and then crashes streams the remaining rows on the retry,
        never the first five again.

        The position is assigned inside that transaction as "one past the
        highest this key has", so a resumed job continues its own stream
        rather than restarting it, and there is no read-then-write loop.

        Checkpointed under ``dxe.stream:<key>``, which is what an operator
        sees in ``hyper jobs jobs steps`` — one checkpoint per write, in call
        order, with the position as its output.

        Fenced on this execution's epoch, and the fence takes the job row's
        lock: a superseded attempt appends nothing even if its statement began
        before the requeue committed, because a reader cannot tell two writers
        apart.

        Raises ``StreamClosedError`` if this key has already been closed.
        Readers stop at the closing marker, so a row written after it is a row
        nothing will ever read -- the platform refuses rather than accepting
        output into a hole. The refusal is recorded as this step's failure and
        takes the job's ordinary retry path.
        """
        return await self._stream_append(f"dxe.stream:{key}", key, value, closed=False)

    async def stream_close(self, key: str) -> None:
        """End stream ``key``: append the closing marker readers stop on.

        End of stream is a COLUMN on the marker row, never a sentinel value,
        so every JSON value the job can produce stays streamable — including
        ``None``, which ``stream_write`` sends as a streamed null.

        Closing is OPTIONAL. A reader also stops when the job reaches a
        terminal state, so a job that simply returns (or crashes) ends its
        readers too. Close explicitly when the stream ends BEFORE the job
        does — the reader then stops at the marker instead of waiting out the
        rest of the run.

        Checkpointed under ``dxe.stream-close:<key>``, exactly-once and
        epoch-fenced like ``stream_write``.

        CLOSING TWICE RAISES ``StreamClosedError`` -- it is deliberately not
        idempotent. Every close is already exactly-once per CALL SITE (the
        checkpoint fast-forwards on every replay), so a second close is never a
        retry: it is two call sites that both believe they own the end of this
        stream, which is the bug that leaves a job writing rows past its own
        marker. Refused where the author can still see it.
        """
        await self._stream_append(f"dxe.stream-close:{key}", key, None, closed=True)

    async def rescheduleBackoff(self, attempt: int | None = None) -> datetime.timedelta:
        """Calculate this job's retry delay from its retry columns (as the
        worker resolved them: the row's own > the class's declared settings >
        the worker's default).

        Args:
            attempt: which attempt to compute the delay for; defaults to the
                job's current error_count.

        Strategies: exponential (default), linear, fibonacci, fixed.
        Subclasses may override to implement custom backoff policy.

        NOTE: This only CALCULATES the delay; it does not touch the
        database."""
        if attempt is None:
            attempt = self.job.get("error_count", 0)

        return calculate_retry_from_job(self.job, attempt)

    async def reschedule(
        self,
        relative: int,
        unit: str = "seconds",
        deltas: dict[str, int] | None = None,  # or provide units as key=interval
    ) -> datetime.timedelta:
        """Schedule this job to run again [relative] [unit] into the future.

        A job that reschedules itself stays 'queued' for the future run —
        the reschedule wins over normal completion.

        This MUST be the last durable statement in your task. Requeuing the
        row advances its run_epoch, which fences THIS execution out: a
        ``step()``/``set_event()``/``send()`` after a ``reschedule()`` matches
        zero rows and raises ``StaleExecutionError``. Do the durable work
        first, reschedule last, then return.

        Units are from timedelta:
            "microseconds milliseconds seconds minutes hours days weeks"

        Provide `deltas` for aggregate multi-level offsets
        (e.g. {"days": 5, "hours": 3}).

        Note: the re-schedule is from NOW, not from the original run time.
        """
        if not deltas:
            deltas = {unit: relative}

        ds = {str(u): r for u, r in deltas.items()}

        interval = datetime.timedelta(**ds)
        await self._reschedule(interval)

        return interval


class ChildDagRunRefused(LookupError):
    """A child-run node could not start its child run: its own run has no
    logical instant (an anonymous run), or the child DAG already has another
    run for that instant -- one run per logical instant, so a second one
    cannot be this node's."""


class ChildDagRun(Job):
    """The job of a node built from a declared DAG (``other_dag.node(...)``):
    start ``dag``'s CHILD RUN with ``params`` for this run's logical instant
    and interval, and park on it.

    In ONE transaction: the child run written (``create_dag_run``, trigger
    ``parent``, linked by ``parent_dag_id`` / ``parent_job_id``), this job
    moved from running to 'waiting' (``STMTS["park-on-child-run"]``), and
    the parent run settled -- so the node holds no worker while the child
    runs, and the child's outcome becomes the node's (finished, dead-lettered,
    cancelled) in the commit that reaches it (``jorb_dag_child_moved``). An
    attempt retried after that commit finds its child run and parks on it
    again rather than starting a second."""

    async def task(self, dag: str, params: dict[str, JSONValue]) -> None:
        run = self.run
        if run is None or run.dag_run_id is None or run.logical_at is None:
            raise ChildDagRunRefused(
                f"a child run of DAG {dag!r} is started by a node of a declared "
                "DAG's run, for its logical instant; this job is in none"
            )
        if run.interval_start is None or run.interval_end is None:
            raise ChildDagRunRefused(
                f"run {run.dag_run_id} has no data interval to give child DAG {dag!r}"
            )
        job_id: int = self.job["id"]
        database = self.s._db()
        async with database.transaction():
            child = await database.query_one(STMTS["child-run-of"], job_id)
            if child is None:
                created = await create_dag_run(
                    JobClient(database),
                    dag,
                    logical_at=run.logical_at,
                    interval_start=run.interval_start,
                    interval_end=run.interval_end,
                    params=params,
                    trigger=db.DagRunTrigger.PARENT,
                    parent_dag_id=run.dag_run_id,
                    parent_job_id=job_id,
                )
                if not created.created:
                    raise ChildDagRunRefused(
                        f"DAG {dag!r} already has run {created.dag_id} for "
                        f"{run.logical_at.isoformat()}, which is not this node's: "
                        "a DAG has one run per logical instant"
                    )
                child_id = created.dag_id
            else:
                child_id = int(child["id"])
                if db.DagRunState(child["state"]) in db.DAG_RUN_OUTCOMES:
                    # This node ran before and an operator cleared it (a node
                    # follows its child run only once it has started, so a
                    # cleared one runs again): its child run runs again too,
                    # in place -- one run per logical instant -- and the node
                    # parks on it as on a new one.
                    await rerun_dag_run(
                        database,
                        child_id,
                        actor=None,
                        reason=f"rerun by its parent node, job {job_id}",
                    )
            parked = await database.query_one(
                STMTS["park-on-child-run"], job_id, self._dxe_epoch
            )
            if parked is None:
                raise dxe.StaleExecutionError(
                    f"job {job_id} moved on before it could park on child run {child_id}"
                )
            # A child run found at its outcome already (a retried attempt) is
            # mirrored onto this node now, in this commit.
            await database.query_val("SELECT jorb_release_dag($1)", run.dag_run_id)
        raise dxe.ParkedOnChildRun(child_id)


job_registry.register_name(CHILD_RUN_JOB, ChildDagRun)


def resolve_app_version(flag: str | None, configured: str | None) -> str | None:
    """The app version this fleet advertises: the flag, else the configuration
    (``JOBS_APP_VERSION``, else the file's ``app_version``).

    Same precedence as the priority ceiling above it -- explicit flag > config
    file > nothing -- and the config key is shared with the client for the
    reason the ceiling's is: a version pin has two halves (what the workers
    advertise, what an enqueue stamps) and they have to agree, so a deployment
    declares it once in the file every process already reads.

    AN EMPTY VERSION MEANS "advertise none", not "advertise ''", and that
    distinction is not pedantry: ``--app-version "$GIT_SHA"`` with the variable
    unset is exactly how one arrives, and a worker advertising ``''`` would
    claim only jobs pinned to ``''`` -- which nothing can enqueue, because the
    client refuses to write one (enqueue_rules.validate_app_version). The fleet would
    come up healthy and claim nothing at all. The enqueue side RAISES on the
    same input because a caller is there to be told; a launcher flag has no
    caller, and refusing to boot would take a whole fleet down over a blank
    template variable, so this warns and carries on unpinned.

    EVERY WAY THE ENQUEUE SIDE REFUSES A VERSION, THIS SIDE WARNS AND
    ADVERTISES NONE -- the same three rules, the same
    ``enqueue_rules.validate_app_version`` bounds, and never a version the enqueue
    side could not have written. A worker advertising something no job can
    carry claims nothing, silently, which is the failure the empty case
    already documented; a version above ``MAX_APP_VERSION_LENGTH`` and a
    version that is not a string are the same failure by two other routes.
    Not coerced with ``str()``: ``app_version = 20260728`` in the config file
    is an unquoted integer, the client REFUSES it, and a fleet that coerced it
    to ``"20260728"`` would advertise a version no enqueue can ever stamp --
    the two halves of one pin disagreeing is precisely what sharing the config
    key exists to prevent.

    A function rather than four lines inside ``worker`` so the rule can be
    tested without spawning a fleet to observe it.
    """
    version = flag if flag is not None else configured
    if version is None:
        return None
    try:
        return enqueue_rules.validate_app_version(version)
    except ValueError as refused:
        # An f-string, not printf: the platform logger formats with str.format, so "%s"
        # renders literally and the refusal reason -- the only part of this
        # line an operator can act on -- never reaches the log at all.
        logger.warning(
            f"The app version this fleet was given is not one any enqueue "
            f"could write ({refused}); it will advertise NO app version and "
            f"claim only unpinned jobs"
        )
        return None
