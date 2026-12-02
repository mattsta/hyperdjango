"""The job engine's schema: every table, index, constraint, function, trigger
and view, declared once, as models. ``hyper setup`` builds it from these
(``hyper setup --app services.pyjobby.app:app``, or ``hyper jobs db setup``:
both are :func:`hyperdjango.schema_setup.setup_schema` over
:data:`MODELS`), and there is no other DDL for it. :mod:`hyperdjango.jobs.schema`
installs it and reports how a live schema differs from it.

Each table is one model; its ``Meta`` carries what the table carries besides
its columns -- indexes, storage parameters, its comment, and the functions,
triggers and views that belong to it. A long PL/pgSQL body lives in
``hyperdjango/jobs/sql/functions/<name>.plpgsql`` and is read once, here
(:func:`function_body`). The platform pins every declared function's
``search_path`` to ``pg_catalog``, the schema it is created in, then
``pg_temp``, so a schema earlier on a caller's path cannot shadow ``jorb``
and a temporary table cannot either.

The why of each index, trigger and function is written beside its
declaration below; what the catalog itself carries is ``Meta.comment`` and
``Field(description=...)``.

Every object the engine owns in the database is named ``jorb`` or
``jorb_...``: the job table ``jorb`` and every other table ``jorb_<noun>``,
singular (``jorb_queue``, ``jorb_dependency``, ``jorb_api_key``); functions
``jorb_<verb>[_<object>]`` (``jorb_claim``, ``jorb_record_history``);
triggers, indexes, constraints and views ``jorb_...``; NOTIFY channels
``jorb_<event>`` (``jorb_done``, ``jorb_schedule_executed``); and the
advisory-lock namespaces ``jorb_claim`` and ``jorb_owner``. Everything that
is not a database object -- the package, the CLI, metrics, permissions, routes
-- says ``jobs``.

Conventions every table here keeps:

* every timestamp is TIMESTAMPTZ (UTC instants; the platform refuses a naive
  datetime bound to a timestamptz parameter);
* every json payload is JSONB, NOT NULL, defaulting to ``'{}'``;
* priorities: LOWER numbers are MORE urgent; workers claim priority <= ceiling;
* job identity is stable across retries: a retry requeues the SAME row and
  advances run_epoch (checkpoints and history reference one job id forever;
  attempts, not run_epoch, counts attempts);
* 'dead_lettered' is TERMINAL: the job exhausted its retries (the dead letters is
  ``WHERE state = 'dead_lettered'``, not a heuristic);
* a job's state is TEXT held to its values by a CHECK (the platform's enum
  column, named by ``hyperdjango.constraints.enum_check``): the values are
  :class:`hyperdjango.jobs.db.JobState` and ``hyperdjango.jobs.lifecycle.JOB_STATES`` --
  queued (claimable, including retry-waiting and durable sleep), claimed
  (taken by a worker, not yet executing), running, waiting (blocked on
  waitfor_job / waitfor_group), finished (terminal success), dead-lettered
  (terminal failure after retries exhausted: the dead letters), cancelled (terminal,
  by operator or client), skipped (terminal: a DAG node its run decided not to
  run -- its trigger rule could never be met, a branch did not choose it, or a
  short-circuit skipped it).
"""

from __future__ import annotations

from datetime import datetime
from importlib.resources import files

from hyperdjango.audit import ActorVia
from hyperdjango.constraints import Check
from hyperdjango.deadlines import Deadline
from hyperdjango.expressions import F, Q
from hyperdjango.locks import advisory_key_sql
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Index
from hyperdjango.schema_objects import FunctionArg, SqlFunction, SqlTrigger, SqlView
from hyperdjango.table_storage import TableStorage
from hyperdjango.tasks import CircuitState
from hyperdjango.tenantref import TenantKind
from hyperdjango.types import JSONValue

from .asset_partitions import MappingKind
from .db import (
    AssetCheckStatus,
    AssetEventKind,
    AutomationCondition,
    AutomationConsumer,
    BackfillState,
    BackfillTarget,
    CheckSeverity,
    DagRunState,
    DagRunTrigger,
    JobState,
    SlaAnchor,
    TriggerRule,
    UpdateMode,
    WaitKind,
)
from .dxe import WAKE_LOCK_KEY_SQL
from .enqueue_rules import OnTimeout
from .lifecycle import IN_FLIGHT_STATES_SQL, LIVE_STATES_SQL, TERMINAL_STATES_SQL
from .retry_strategies import RetryStrategy
from .tags import VALUE_COLUMNS as TAG_VALUE_COLUMNS
from .tags import TagKind

#: Where each declared function's PL/pgSQL body lives, read out of the
#: INSTALLED package (a wheel, a zip on sys.path, a source checkout alike).
_FUNCTIONS = files("hyperdjango.jobs") / "sql" / "functions"


def function_body(name: str) -> str:
    """The PL/pgSQL body of the schema function ``name``, from
    ``hyperdjango/jobs/sql/functions/<name>.plpgsql``: the one copy of it."""
    return (_FUNCTIONS / f"{name}.plpgsql").read_text()


#: The states a job has left for good, as an index predicate spells them.
_TERMINAL = f"state IN ({TERMINAL_STATES_SQL})"

#: The states of work still in the system, as an index predicate spells them.
_LIVE = f"state IN ({LIVE_STATES_SQL})"

#: The states of work a worker holds.
_IN_FLIGHT = f"state IN ({IN_FLIGHT_STATES_SQL})"

# ============================================================================
# The claim path
# ============================================================================
# Claiming lives in the database, not in the worker, so that the queue's
# controls are enforced for EVERY claimer rather than only for clients that
# remember to enforce them.
#
# Why the advisory lock: under READ COMMITTED a statement sees the snapshot
# taken when it began, so two simultaneous claims cannot see each other's
# uncommitted rows and a cap of 1 would admit both. Serializing claims for a
# controlled queue fixes that -- and because PL/pgSQL takes a new snapshot per
# statement, the counts below run AFTER the lock and therefore see every claim
# that has already committed. Uncontrolled queues (the common case) never take
# the lock and keep the lock-free fast path.
#
# Take the per-queue claim lock, or give up after a BOUNDED wait.
#
# The serialising lock has to be bounded: a claim held open by a slow or
# stuck transaction must never freeze the whole queue. An immediate try-lock
# bounds it at zero, and that is what used to be here -- but losing a
# try-lock is not free for the thing that actually loses it. A CLIENT that
# retries in a loop pays one wasted round trip; a WORKER (see pj.py's run
# loop) treats an empty claim as "this queue has no work", publishes idle
# demand -- switching this queue's enqueue notifications back on for every
# producer -- and then parks for poll_interval_seconds, five seconds by default,
# waiting for a wakeup that is not coming because the work it wanted was
# enqueued before it went to sleep.
#
# Measured with four real workers on a queue holding 40 jobs under a cap that
# could never bind: the try-lock let ONE of the four ever claim anything --
# whoever won kept winning and the other three slept on a full queue. Waiting
# for the lock puts claimers in the lock manager's FIFO queue instead, and
# all four work. lock_timeout keeps the give-up guarantee: the wait is capped,
# the timeout arrives as 55P03 (lock_not_available), and it is caught here and
# reported as "nothing claimable" exactly as a lost try-lock was.
#
# What this is NOT is a throughput fix, and it must not be sold as one. A
# claimer that lost the try-lock held no lock, so its retries were wasted
# BESIDE the critical section, not inside it: capped throughput is
# 1/(critical section) either way. Measured against the try-lock in the same
# run it lands at 0.96x on an idle box and 2.1x on a saturated one, with 98%+
# of the round trips gone in both -- which is the shape you get when the
# removed work was never on the critical path but was still competing for CPU
# with the thing that was. Neither number is the ceiling moving. Raising the
# capped ceiling means a cheaper critical section, or more than one claim per
# acquisition (batching) -- a worker-model change, not a lock change.
#
# Batching was then measured and REJECTED, and the numbers are in
# docs/SCALE.md ("Claiming a batch per lock acquisition"): the shape where
# this lock is the only constraint left -- a cap too high to refuse, short
# jobs, claimers to spare -- sustains 3,211 claims/s, 11.6x the 278/s
# reference workload, and a LOW cap is bounded by cap/job-duration where no
# claim strategy reaches. Do not reopen this without a capped queue that
# needs 11M jobs/hour on its own, or a `hyper jobs bench plans` run showing the
# concurrency-cap count below has stopped using an index.
#
# Why its own function rather than SET LOCAL inside jorb_claim: a function's
# SET clause is applied on entry and restored by PostgreSQL on exit, error or
# not, so the timeout covers the lock acquisition and NOTHING else. Putting
# it on jorb_claim would also arm it on the claiming UPDATE, whose
# SKIP LOCKED probe can briefly re-contend for the row it picked, turning a
# momentary wait into an error the worker never asked to handle. SET LOCAL
# would instead leak the timeout into the caller's remaining transaction.
#
# Why 50 ms: it is the maximum a claimer stalls, so it trades claim latency
# against wasted round trips, and the sweep in pyjobby_tests/test_claim_contention.py
# puts the knee well below it -- eight claimers waste 2,710 round trips per
# 2,000 claims at 1 ms (the try-lock's regime), 86 at 5 ms, 7 at 20 ms, 2 at
# 50 ms, 0 at 200 ms, with claim rate flat from 5 ms up. 50 ms buys the last
# of the waste at a stall a busy worker can absorb -- a claim wedged open by a
# stuck transaction degrades it to 20 attempts a second instead of hanging it
# -- and is 1% of the 5 s idle poll, so an idle worker cannot notice it. 200 ms
# would quadruple the worst-case stall to save two round trips in two thousand.
#: Where jorb_claim_queue_lock.plpgsql takes its key; filled in below.
CLAIM_LOCK_KEY_MARKER = "__CLAIM_LOCK_KEY__"

#: The queue's claim lock key as SQL over ``p_queue``: the platform's
#: schema-scoped advisory key (``hyperdjango.locks``). An advisory lock is
#: the DATABASE's; keyed on the queue name alone, two installs in one
#: database -- two tenants' schemas, the test runner's schema per file --
#: serialised each other's claims on any queue name they shared.
CLAIM_LOCK_KEY_SQL = advisory_key_sql("'jorb_claim:' || p_queue")


def _claim_queue_lock_body() -> str:
    body = function_body("jorb_claim_queue_lock")
    if body.count(CLAIM_LOCK_KEY_MARKER) != 1:
        raise RuntimeError(
            f"jorb_claim_queue_lock.plpgsql must name {CLAIM_LOCK_KEY_MARKER} exactly once"
        )
    return body.replace(CLAIM_LOCK_KEY_MARKER, CLAIM_LOCK_KEY_SQL)


JORB_CLAIM_QUEUE_LOCK = SqlFunction(
    name="jorb_claim_queue_lock",
    args=(FunctionArg("p_queue", "text"),),
    returns="boolean",
    body=_claim_queue_lock_body(),
    settings=frozendict({"lock_timeout": "50ms"}),
    comment=(
        "Serialise claims for one controlled queue, waiting at most lock_timeout "
        "(50ms). TRUE = held for the rest of the transaction; FALSE = timed out, "
        "treat the queue as busy."
    ),
)

# The three things a worker publishes about what it will claim, and the one
# that is OPT-IN FROM THE JOB'S SIDE. p_capabilities and p_priority_ceiling describe
# the worker: a job is refused when the worker lacks what it asks for.
# p_app_version is the other direction -- a job carrying no app_version is
# claimable by every worker, versioned or not, and only a job that pins
# itself asks the fleet to match it. One rule, no matrix: there is
# deliberately no worker-side "require a match" flag, because the cell it
# would add (a versioned worker refusing unversioned work) is a fleet that
# stops draining its own backlog halfway through a deploy.
JORB_CLAIM = SqlFunction(
    name="jorb_claim",
    args=(
        FunctionArg("p_queue", "text"),
        FunctionArg("p_capabilities", "text[]"),
        FunctionArg("p_priority_ceiling", "integer"),
        FunctionArg("p_app_version", "text"),
        FunctionArg("p_worker_pid", "integer"),
        FunctionArg("p_worker_host", "text"),
        FunctionArg("p_worker_id", "bigint"),
    ),
    returns="jorb",
    setof=True,
    body=function_body("jorb_claim"),
    comment=(
        "Atomically admit at most one queued job for a worker, enforcing the "
        "queue pause/concurrency/rate controls. With jorb_queue.lane_limits "
        "those two limits are counted PER jorb.lane instead of per "
        "queue, and the claim skips the lanes that are at theirs -- so a "
        "saturated lane never blocks another, and the NULL lane is a lane like "
        "any other. p_app_version is what THIS worker advertises: a job with "
        "jorb.app_version set is admitted only to a worker advertising the same "
        "one, and a job without it (the default) is admitted to any worker, so "
        "the pin is opt-in per job and never per worker. Returns zero rows when "
        "nothing is claimable."
    ),
)

# ============================================================================
# The per-owner pending limit: an admission at enqueue
# ============================================================================
# Why a function, and why it counts AFTER the lock: under READ COMMITTED a
# statement's snapshot is taken when it starts, so a count in the enqueue's
# own INSERT could not see a concurrent enqueue that committed while this one
# waited for the lock, and a limit of 1 would admit both. PL/pgSQL takes a new
# snapshot per statement (the property jorb_claim's counts rely on), so the
# count below runs after pg_advisory_xact_lock returned and sees every
# enqueue for the owner that committed before it. The lock is the
# transaction's: inside a caller's transaction it is held until that commit,
# which is exactly as long as the caller's uncommitted row is invisible to
# everybody else's count. And because a caller may hold that transaction open
# for as long as it likes, the WAIT for the lock is bounded
# (p_lock_timeout_ms, the client's JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS): past it
# the enqueue is refused by name, writing nothing, rather than stalling every
# enqueue for the owner behind the open transaction.
#
# The keys arrive from the client, built by the platform's
# hyperdjango.locks.advisory_key_text("jorb_owner", queue, owner), and are
# hashed here by advisory_key_sql: the SAME lock locked_key() takes, scoped
# to the install's schema. A batch's keys are taken in (queue, owner) order,
# so two batches naming the same owners cannot deadlock on each other.

#: Where jorb_admit_owners.plpgsql takes its lock key and its live states.
OWNER_LOCK_KEY_MARKER = "__OWNER_LOCK_KEY__"
LIVE_STATES_MARKER = "__LIVE_STATES__"

#: The namespace an owner's admission lock is keyed under
#: (``advisory_key_text(OWNER_LOCK_NAMESPACE, queue, owner)``).
OWNER_LOCK_NAMESPACE = "jorb_owner"


def _admit_owners_body() -> str:
    body = function_body("jorb_admit_owners")
    for marker in (OWNER_LOCK_KEY_MARKER, LIVE_STATES_MARKER):
        if body.count(marker) != 1:
            raise RuntimeError(
                f"jorb_admit_owners.plpgsql must name {marker} exactly once"
            )
    return body.replace(OWNER_LOCK_KEY_MARKER, advisory_key_sql("r.key")).replace(
        LIVE_STATES_MARKER, LIVE_STATES_SQL
    )


JORB_ADMIT_OWNERS = SqlFunction(
    name="jorb_admit_owners",
    args=(
        FunctionArg("p_queues", "text[]"),
        FunctionArg("p_owners", "text[]"),
        FunctionArg("p_keys", "text[]"),
        FunctionArg("p_lock_timeout_ms", "integer"),
    ),
    returns="text[]",
    body=_admit_owners_body(),
    comment=(
        "Admit an enqueue's owned rows against jorb_queue.max_pending_per_owner: "
        "one (queue, owner, lock key) per row, NULL owners ignored. Locks each "
        "limited (queue, owner) for the transaction -- waiting at most "
        "p_lock_timeout_ms for each, the caller's own lock_timeout untouched -- "
        "then counts its live jobs. NULL = admitted; otherwise {'limit', queue, "
        "owner, limit, live, requested} of the first owner the rows would take "
        "past its limit, or {'timeout', queue, owner, bound_ms} of the first whose "
        "lock was not granted in time, or {'isolation', queue, owner, level} when "
        "the transaction is above READ COMMITTED (the count's per-statement "
        "snapshot needs it); nothing is locked beyond what was already taken."
    ),
)

# ============================================================================
# The circuit breaker: outcomes counted by trigger
# ============================================================================
# Every writer that ends an attempt -- the worker's finish/retry/crash, the
# monitor's timeout and lost-worker sweeps, a cancel -- moves jorb.state, so
# counting the outcome here means none of them can forget to. The trigger's
# WHEN reads jorb.circuit_guarded, which only the circuit-aware claim sets: a
# job on a queue without a breaker never calls this function, and the cost of
# the feature to everyone not using it is a WHEN evaluated in C.
JORB_CIRCUIT_OUTCOME = SqlFunction(
    name="jorb_circuit_outcome",
    args=(),
    returns="trigger",
    body=function_body("jorb_circuit_outcome"),
    comment=(
        "Settles a guarded attempt's outcome on its (queue, job_name) circuit: a "
        "success closes it, a failure counts and opens it at the queue's "
        "threshold -- in a row, or inside circuit_failure_window_seconds by its "
        "jorb_circuit_failure ring -- (or re-opens a half-open one), a retry or "
        "cancel of the probe hands the probe back."
    ),
)

# ============================================================================
# A schedule's jobs: their terminal outcomes counted by trigger
# ============================================================================
# disable_after_failures promises that a schedule whose JOBS always crash
# stops, not only one whose enqueue fails: a dead letter of a job the schedule
# made counts toward it, a finished one resets the count. Counted here for
# the circuit breaker's reason -- every writer that ends an attempt moves
# jorb.state -- and the WHEN reads jorb.schedule_id, so a job no schedule made
# (every job enqueued directly) never calls the function.
JORB_SCHEDULE_JOB_OUTCOME = SqlFunction(
    name="jorb_schedule_job_outcome",
    args=(),
    returns="trigger",
    body=function_body("jorb_schedule_job_outcome"),
    comment=(
        "Counts a scheduled job's terminal outcome on its schedule: a dead "
        "letter raises jorb_schedule.consecutive_job_failures (which the "
        "scheduler holds to disable_after_failures), a finished job resets it."
    ),
)

# ============================================================================
# Notifications: one mechanism, one gate, one place to change it
# ============================================================================
# WHY NOTIFY IS EXPENSIVE. Committing a transaction that issued a NOTIFY
# takes a GLOBAL exclusive lock, held until that commit completes (and
# fsyncs). Notifications must be delivered in commit order, and commit order
# is not established until commits finish -- so PostgreSQL serialises every
# NOTIFY-bearing commit against every other one, defeating group commit.
# Measured on this schema at 16 concurrent connections, one transaction per
# job (the production enqueue shape): 12,873 jobs/s as shipped versus
# 37,803 jobs/s with the NOTIFY triggers off. Two thirds of concurrent write
# throughput, spent on notifications. It is invisible to a serial benchmark
# (nothing to serialise against) and invisible to a bulk insert (one lock
# amortised over the batch).
#
# The lock is per COMMIT, not per notification: a transaction that notifies
# three times pays exactly what a transaction that notifies once pays. So
# trimming channels buys nothing. The only thing that helps is NOT NOTIFYING
# -- and almost every notification this schema used to send was unnecessary,
# because a notification exists to wake a consumer and under load the
# consumers are never asleep.
#
# THE POLICY (uniform, every channel): a notification is emitted only when a
# consumer has REGISTERED DEMAND for its topic, and demand is registered
# BEFORE that consumer's last look at the underlying state. The cost then
# scales inversely with load, which is exactly right: when the system is
# busy nobody is parked and the notification is pure overhead, paid at the
# global commit lock precisely in the regime where it hurts most; when the
# system is idle, latency matters but volume is low and the lock is free.
#
# THE MECHANISM (uniform): every channel goes through jorb_notify() below.
# The channel's topic, its demand kind and its payload are declared once, in
# that one function, so a change to the gate or the payload convention is
# made once instead of six times.
#
# THE DEMAND STORAGE (deliberately NOT uniform): each channel uses the
# cheapest correct signal for its own shape. Uniform policy, not uniform
# cost -- an expensive lookup forced onto the write path in the name of
# symmetry would give back what the gate just won.
#
#   channel            demand kind    what "somebody is waiting" means
#   ------------------ -------------- --------------------------------------
#   jorb_enqueued      idle_worker    a worker on that queue is parked
#   jorb_done          row_local      jorb.awaited on the very row changing
#   jorb_event         job_awaited    jorb.awaited on the publishing job
#   jorb_stream        job_awaited    jorb.awaited on the streaming job
#   jorb_cancel        row_local      the job is actually running
#   jorb_schedule_executed  ungated        (see below)
#
# WHEN A CHANNEL MUST NOT BE GATED. A gate trades a notification for the
# consumer's polling fallback. A consumer with NO fallback cannot pay that:
# a skipped notification is an event it never learns about, not an event it
# learns about late. jorb_schedule_executed feeds the push-only websocket
# dashboard, so it stays ungated on purpose -- and it costs nothing, because
# it fires once per schedule EXECUTION (cron rate, not job rate) on
# jorb_schedule_log rather than on any hot path.
#
# THE CHANNEL THAT WAS DELETED RATHER THAN GATED. job_state_change fired on
# EVERY state transition (queued->claimed->running->finished, four per job),
# ungated, and pushed each one to the websocket dashboard. Once every other
# channel was gated it was the entire remaining bill: the commit lock is
# taken per COMMIT, so one ungated channel costs exactly what six cost,
# and deleting it is worth 2.6-2.9x on the completion path (measured across
# runs in pyjobby_tests/test_notify_gating.py, which rebuilds the deleted trigger so
# the "before" number stays measurable).
#
# It could not be gated, because its consumer was push-only: a gate would
# have DROPPED dashboard events, not delayed them. So the consumer got a
# different mechanism instead. At the reference workload the channel was
# ~830 individual transitions per second, which no dashboard renders and no
# human reads, so hyperdjango/jobs/live_feed.py now POLLS aggregates on an
# interval -- one index-backed query per second, shared by every connected
# dashboard, and none at all while nobody is subscribed. A bounded,
# predictable cost replaced one that scaled with job throughput. A client
# that needs a specific job watches THAT job, which rides jorb_done and is
# gated on jorb.awaited like any other waiter.
#
# A CHANNEL WITH NO CONSUMER AT ALL. jorb_mailbox is gone. Nothing ever
# LISTENed on it: Job.recv() polls jorb_mailbox directly every 250 ms (see
# hyperdjango/jobs/pj.py). It was a NOTIFY, and therefore a global commit lock, on
# every durable message send, delivered to nobody. A job PARKED on its mailbox
# (wait_message) needs no notification of its own either: the send's
# jorb_mailbox_wake_parked trigger moves it to 'queued', and that transition's
# jorb_enqueued (gated on an idle worker) is the one wakeup it costs.
JORB_NOTIFY = SqlFunction(
    name="jorb_notify",
    args=(),
    returns="trigger",
    body=function_body("jorb_notify"),
    comment=(
        "The one notification trigger. TG_ARGV = (channel, demand kind); topic, "
        "gate and payload for every channel are declared in its body."
    ),
)

# ============================================================================
# DAG runs: the run settled as its jobs move
# ============================================================================
# Every terminal transition of a run's job -- into an outcome, or out of one
# on a retry -- settles its run (jorb_release_dag) from this trigger, so every
# writer -- worker, monitor, admin API -- keeps the run's gate open and its
# outcome truthful without having to know about DAGs. The transitions the
# settling makes itself (a skip, a mapped node's collection, a child run's
# outcome mirrored) do not settle it again from here: jorb_release_dag marks
# the run it is settling (the transaction-local jorb.settling_dag) and counts
# them in the same call, so a skip reaching a hundred nodes is one settling,
# not a hundred nested ones.
#
# Still UPDATE-only: a job INSERTED into a run cannot reach this, and that is
# deliberate. Run construction inserts every job before any of them can
# finish, and `jorb` INSERT is the hottest write in the system.
JORB_COMPLETE_DAG = SqlFunction(
    name="jorb_complete_dag",
    args=(),
    returns="trigger",
    body=function_body("jorb_complete_dag"),
    comment=(
        "A job of a DAG run reached or left a terminal state: settle its run "
        "(jorb_release_dag) -- unless that settling is the one in progress, which "
        "made the transition itself."
    ),
)

# ============================================================================
# A run's gate, and its outcome
# ============================================================================
# A DAG run's jobs are inserted 'waiting' and leave it only through here,
# acting on each waiting node's verdict (jorb_dag_node_verdict): queued when
# its trigger rule is met over its upstream edges (jorb_dependency) in a run
# that is admitted (not 'queued' behind its DAG's max_active_runs), and --
# when the run carries max_active_jobs -- only as many as the run has room for
# (its jobs queued, claimed or running count against it). The nodes no worker
# runs are moved here too: skipped (a rule that can never be met, a branch not
# taken, a short-circuit), parked upstream_failed, a mapped node expanded into
# its children and finished with their results, a node mirroring the child run
# it started. A fan-in job waits for exactly its own dependencies: the edge
# table is the dependency, so there is no group to share and no graph is
# refused for sharing one.
#
# Then the run's outcome, ONE column on its row: FINISHED when every job
# finished or was skipped, FAILED the moment one dead-letters (its downstream
# stays parked until it is retried), CANCELLED when one was cancelled, and
# RUNNING again when a failed or cancelled job is retried. No reader derives
# it from job counts.
#
# THE RUN ROW IS LOCKED BEFORE ANY COUNT, and that lock is the whole
# correctness argument. Without it this is a textbook write skew: two of a
# run's jobs finish in concurrent READ COMMITTED transactions, each settling
# counts the unfinished jobs against its own snapshot, each sees the OTHER job
# still running, and NEITHER records the outcome. Both commit, every job is
# terminal, and the run stays 'running' forever. Reproduced by interleaving
# two finishers. The lock serialises the two: the second blocks on `FOR NO KEY
# UPDATE`, and when the first commits it takes a FRESH snapshot for the count
# (each statement inside a volatile function does, under READ COMMITTED) and
# sees the job the first one finished. FOR NO KEY UPDATE rather than FOR
# UPDATE: neither state nor finished_at is a key column, and the weaker mode
# does not conflict with the `FOR KEY SHARE` that inserting a job with this
# dag_id takes through the foreign key.
#
# Called by run creation (after the jobs and edges are written, in the same
# transaction), by jorb_complete_dag on every terminal transition, by run
# admission, by a child run's outcome (jorb_dag_child_moved) and by the
# monitor's sweep. Node rows another transaction holds are skipped (SKIP
# LOCKED): whoever holds one is moving it, and its commit settles the run
# again; the sweep covers a settling that skipped one.
JORB_RELEASE_DAG = SqlFunction(
    name="jorb_release_dag",
    args=(FunctionArg("p_dag_id", "bigint"),),
    returns="integer",
    body=function_body("jorb_release_dag"),
    comment=(
        "Settle run p_dag_id: act on each waiting node's verdict "
        "(jorb_dag_node_verdict) -- skip, park, expand, collect, mirror a child run "
        "-- queue the ready ones up to the run's max_active_jobs room, and store "
        "the run's outcome; how many it queued."
    ),
)

# ============================================================================
# Run admission: max_active_runs
# ============================================================================
# A declared DAG's runs are inserted 'queued' and admitted here, oldest
# logical instant first, while fewer than the definition's max_active_runs
# are 'running' (all of them when it is NULL); each admitted run's gate is
# opened at once. Called by run creation and by the jorb_dag_run_ended
# trigger when a run stops running -- edge-triggered, in the transaction that
# ended it -- and by the monitor's sweep as the level trigger. The definition
# row is locked first, so two admissions of one DAG count each other's
# committed runs; queued runs another transaction holds are skipped.
JORB_ADMIT_DAG_RUNS = SqlFunction(
    name="jorb_admit_dag_runs",
    args=(FunctionArg("p_definition_id", "bigint"),),
    returns="integer",
    body=function_body("jorb_admit_dag_runs"),
    comment=(
        "Admit the oldest queued runs of DAG definition p_definition_id while "
        "fewer than its max_active_runs are running, opening each one's gate; "
        "how many it admitted."
    ),
)

JORB_DAG_RUN_ENDED = SqlFunction(
    name="jorb_dag_run_ended",
    args=(),
    returns="trigger",
    body="BEGIN\n    PERFORM jorb_admit_dag_runs(NEW.definition_id);\n    RETURN NULL;\nEND;",
    comment=(
        "A declared DAG's run stopped running: admit the next queued run of its "
        "DAG (jorb_admit_dag_runs)."
    ),
)

# ============================================================================
# History recording: one trigger, every writer covered
# ============================================================================
# The worker, monitor, scheduler, admin API, and websocket server all mutate
# jorb; recording transitions here means none of them can forget to.
JORB_RECORD_HISTORY = SqlFunction(
    name="jorb_record_history",
    args=(),
    returns="trigger",
    body=function_body("jorb_record_history"),
)

#: The states a run has reached its outcome in, as a predicate spells them.
_RUN_OUTCOMES = "state IN ('finished', 'failed', 'cancelled')"

# ============================================================================
# A waiter whose wait is already answered is born queued
# ============================================================================
# The wake of a waitfor_job/waitfor_group waiter is edge-triggered by the
# upstream's finish (pj STMTS["enqueue-next-self-finished"], the group form).
# A waiter written after that edge fired -- `job2 = enqueue(waitfor_job=job1)`
# racing a fast worker -- missed it and sat until the monitor's sweep. This
# BEFORE INSERT trigger decides at the write: an answered wait is 'queued', a
# live upstream is held FOR SHARE so its finish waits for the waiter's commit
# and its wake then sees it. The monitor's sweep stays the level trigger for a
# worker that died between its finish and its wake.
JORB_WAITER_BORN_READY = SqlFunction(
    name="jorb_waiter_born_ready",
    args=(),
    returns="trigger",
    body=function_body("jorb_waiter_born_ready"),
    comment=(
        "A waitfor_job/waitfor_group job being written 'waiting' whose wait is "
        "already answered is written 'queued'; a live upstream is held FOR SHARE "
        "until this row commits, so its finish's wake sees the row."
    ),
)

# ============================================================================
# Child runs: a node that started another DAG's run follows it
# ============================================================================
# A node built from a declared DAG (other_dag.node(...)) runs once: its job
# starts the child run and parks in 'waiting' on it in one commit
# (STMTS["park-on-child-run"]), holding no worker. The child run's outcome is
# then the node's, written where the child run's state changes -- edge-
# triggered by this trigger, mirrored by the parent run's gate
# (jorb_dag_node_verdict's child_* verdicts) -- and a child run revived by a
# retry puts the node back to waiting on it.
JORB_DAG_CHILD_MOVED = SqlFunction(
    name="jorb_dag_child_moved",
    args=(),
    returns="trigger",
    body=function_body("jorb_dag_child_moved"),
    comment=(
        "A child DAG run reached or left its outcome: settle the parent run (its "
        "gate mirrors the outcome onto the node that started the child), or put "
        "that node back to waiting on a revived child."
    ),
)

# ============================================================================
# Parked waits: the writer of what a job waits on wakes it
# ============================================================================
# A job that called a DXE wait primitive (wait_message, wait_event, wait_jobs,
# wait_dag_run) and found nothing left its attempt for 'waiting', holding no
# worker, with what it waits on in its own columns (jorb.wake_on, wake_target,
# wake_key) and when the wait times out (wake_at). The writer of the thing it
# waits on moves it to 'queued' IN THE WRITER'S OWN TRANSACTION: the mailbox
# insert, the event publish, a job's terminal transition, a run's outcome --
# each a trigger calling this function with its kind. The move to 'queued'
# fires jorb_enqueued_notify, so an idle worker claims it within one poll.
#
# THE EDGE CANNOT MISS: the park and the wake meet on one advisory lock on the
# thing waited on (dxe, "THE PARK AND THE WAKE SERIALISE ON ONE LOCK"). The
# parker holds it exclusively across its park and its re-check
# (pj STMTS["park-lock"], STMTS["wake-if-answered"]); this function takes it
# shared before it looks for parked rows. A writer that commits while a park
# is uncommitted therefore waits for that park and then wakes it, and a park
# that comes after the writer re-checks under a snapshot that sees what was
# written. The monitor's sweep_parked_waits stays the level trigger for a
# wait's timeout and for a wake lost outside these statements (a row parked
# by hand, a restore). The woken job replays to its wait and reads or
# consumes the thing atomically with its checkpoint, so a spurious or doubled
# wake is a wait that parks again, never a message consumed twice.
#
# A wake clears the wait's columns and pending_key (db.WAKE_CLEARS_KEYS: the
# row re-enters 'queued').
#: Where jorb_wake_parked.plpgsql takes the writer's half of the park/wake
#: lock (dxe.WAKE_LOCK_KEY_SQL over its ``wake_thing``); filled in below.
WAKE_LOCK_KEY_MARKER = "__WAKE_LOCK_KEY__"


def _wake_parked_body() -> str:
    body = function_body("jorb_wake_parked")
    if body.count(WAKE_LOCK_KEY_MARKER) != 1:
        raise RuntimeError(
            f"jorb_wake_parked.plpgsql must name {WAKE_LOCK_KEY_MARKER} exactly once"
        )
    return body.replace(WAKE_LOCK_KEY_MARKER, WAKE_LOCK_KEY_SQL)


JORB_WAKE_PARKED = SqlFunction(
    name="jorb_wake_parked",
    args=(),
    returns="trigger",
    body=_wake_parked_body(),
    comment=(
        "TG_ARGV[0] = what was written (message, event, job, dag_run): take the "
        "park/wake lock on it shared, then move the jobs parked on it from "
        "'waiting' to 'queued', in the writer's transaction."
    ),
)

# ============================================================================
# A run's timeout: failed, its live jobs cancelled, once
# ============================================================================
# Called by the jobs.run_timeout deadline's handler (run_policies) when a run
# is still running past its run_timeout_seconds. In one call, under the run's
# row lock (taken first, as every settling of the run takes it): the run marked
# timed out (jorb_dag.timed_out_at -- its gate then holds every waiting job and
# its outcome is FAILED), its child runs timed out the same way, its queued and
# waiting jobs cancelled, its claimed and running jobs asked to cancel (the
# cooperative cancel their workers honour), and the run settled once. The jobs
# it cancels do not each settle the run again: it marks the run being settled
# (jorb.settling_dag), as jorb_release_dag does.
JORB_TIME_OUT_DAG_RUN = SqlFunction(
    name="jorb_time_out_dag_run",
    args=(FunctionArg("p_dag_id", "bigint"),),
    returns="integer",
    body=function_body("jorb_time_out_dag_run"),
    comment=(
        "Time out run p_dag_id (and its live child runs): mark it timed out, cancel "
        "its queued and waiting jobs, ask its in-flight jobs to cancel, settle it "
        "(FAILED); how many jobs it cancelled or asked to."
    ),
)

#: Where each schema view's query lives: hyperdjango/jobs/sql/views/<name>.sql.
_VIEWS = files("hyperdjango.jobs") / "sql" / "views"


def view_query(name: str) -> str:
    """The query of the schema view ``name``, from
    ``hyperdjango/jobs/sql/views/<name>.sql``: the one copy of it."""
    return (_VIEWS / f"{name}.sql").read_text().strip()


# ============================================================================
# A run's gate, judged: what each waiting node of a run should do now
# ============================================================================
# One row per WAITING DAG node with its upstream edges counted by outcome and
# a verdict -- the trigger rules (TriggerRule) evaluated in ONE place, which
# the run's gate (jorb_release_dag) acts on, the monitor's level sweep and the
# doctor's dag_runs check look for, and an operator can SELECT from:
#
#   ready            the rule is met: queue it (up to max_active_jobs);
#   expand           a mapped node whose rule is met: insert its children;
#   collect          an expanded mapped node whose children all finished;
#   skip             the rule can never be met, whatever a failed or cancelled
#                    upstream's retry does: skipped;
#   skip_downstream  an upstream short-circuited (skips_downstream): skipped,
#                    whatever the rule, and the skip carries on down;
#   blocked          the rule cannot be met now, but reviving a failed or
#                    cancelled upstream could still meet it: parked, flagged
#                    upstream_failed (its own downstream counts it failed);
#   parked           a node waiting on the child run it started, or parked
#                    on a DXE wait of its own (jorb.wake_on: its wait's
#                    writer wakes it, never the gate);
#   child_*          that child run's outcome, to mirror;
#
# A child-run node follows its child run only once it has RUN (started_at
# set: its job started the child and parked on it). A node an operator
# cleared (hyperdjango.jobs.operating) has started_at NULL again, so it waits
# on its own upstreams like any node, and its next attempt reruns the child
# run in place (pj.ChildDagRun) instead of mirroring the outcome it had.
#
#   pending          nothing to do yet.
#
# An edge's upstream counts as FORCED (it skips everything after it),
# SKIPPED (skipped, or a branch that finished without choosing this node),
# FINISHED, FAILED (dead-lettered, or parked upstream_failed), CANCELLED or
# PENDING. A node with no upstream edge is ready whatever its rule. Every
# reader filters it by dag_id or by id, so it walks one run's parked nodes
# (jorb_dag_waiting_idx) and their edges by primary key.
JORB_DAG_NODE_VERDICT = SqlView(
    name="jorb_dag_node_verdict",
    query=view_query("jorb_dag_node_verdict"),
    comment=(
        "Each waiting DAG node, its upstream edges counted by outcome, and what "
        "its run's gate does with it now (ready, expand, collect, skip, "
        "skip_downstream, blocked, parked, child_finished, child_failed, "
        "child_cancelled, pending): the trigger rules, evaluated once."
    ),
)


class DagDefinition(TimestampMixin):
    """One declared DAG (``jorb_dag_definition``): what ``@dag`` declares,
    written by the queue that declares it when it starts."""

    id: int = Field(primary_key=True, auto=True, big=True)
    name: str = Field(unique=True)
    queue: str = Field(
        description=(
            "The queue the DAG is declared on: every job of its runs that does not "
            "name a queue of its own is enqueued there."
        )
    )
    description: str | None = None
    spec: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description=(
            "The graph a run is built from, as the declaration wrote it: its jobs "
            "(node name, job name, arguments, options) and its edges. Read whole, by "
            "the run that copies it (jorb_dag.spec); nothing filters on it."
        ),
    )
    spec_hash: str = Field(
        description=(
            "The SHA-256 of the canonical JSON of spec and params_schema: the "
            "DAG's version, so a changed params type is a new version like a "
            "changed graph. Every run records the one it was built from "
            "(jorb_dag.spec_hash)."
        )
    )
    max_active_runs: int | None = Field(
        default=None,
        description=(
            "How many of this DAG's runs may be running at once; a run over it is "
            "created 'queued' and admitted, oldest logical instant first, as one "
            "ends (jorb_admit_dag_runs). NULL: unlimited."
        ),
    )
    max_active_jobs: int | None = Field(
        default=None,
        description=(
            "How many jobs of ONE run may be queued, claimed or running at once; "
            "copied onto each run as it is created (jorb_dag.max_active_jobs). "
            "NULL: unlimited."
        ),
    )
    params_schema: dict[str, JSONValue] | None = Field(
        default=None,
        db_type="JSONB",
        description=(
            "The JSON Schema of the DAG's declared params type (@dag(params=...), "
            "model_json_schema()): every run's params are validated against it "
            "through the platform's validation engine before the run is written, "
            "by whichever process creates the run. NULL: params are any JSON object."
        ),
    )
    # The DAG's run policies (@dag(...)): each copied onto every run as it is
    # created (jorb_dag), so a run keeps the policy it started under.
    sla_seconds: int | None = Field(
        default=None,
        description=(
            "When a run is expected to have FINISHED, in seconds after its "
            "sla_anchor; a run not finished by then is an SLA miss "
            "(jorb_sla_miss), recorded once by the jobs.sla deadline. NULL: none."
        ),
    )
    sla_anchor: SlaAnchor = Field(
        default=SlaAnchor.LOGICAL_AT,
        description=(
            "What the DAG's and its nodes' SLAs are measured from (SlaAnchor): the "
            "run's logical instant, or its start (jorb_dag.started_at)."
        ),
    )
    on_sla_miss: str | None = Field(
        default=None,
        description=(
            "The job (its registered name) enqueued once per SLA miss -- the run's "
            "or a node's -- by the transaction that records it. NULL: none."
        ),
    )
    run_timeout_seconds: int | None = Field(
        default=None,
        description=(
            "How long a run may run, in seconds after its start: past it the "
            "jobs.run_timeout deadline fails the run and cancels its live jobs "
            "(jorb_time_out_dag_run), once. NULL: no limit."
        ),
    )
    on_finished: str | None = Field(
        default=None,
        description=(
            "The job (its registered name) enqueued once when a run finishes, in "
            "the transaction that stores the outcome (jorb_release_dag). NULL: none."
        ),
    )
    on_failed: str | None = Field(
        default=None,
        description=(
            "The job (its registered name) enqueued once when a run fails -- a dead "
            "letter, or its run timeout -- in the transaction that stores the "
            "outcome. NULL: none."
        ),
    )
    # Data-aware scheduling (@dag(on_update=...)): the assets whose updates
    # start a run, read by automation (hyperdjango.jobs.automation).
    on_update_assets: list[str] | None = Field(
        default=None,
        db_type="TEXT[]",
        description=(
            "The asset keys whose materializations start a run of this DAG "
            "(trigger 'automation'), evaluated each scheduler pass. NULL: none."
        ),
    )
    on_update_mode: UpdateMode | None = Field(
        default=None,
        description=(
            "any: a run once any of on_update_assets updated; all: once every one "
            "updated since the last such run. Set exactly with on_update_assets."
        ),
    )
    result_store: str | None = Field(
        default=None,
        description=(
            "The StoredResults (by name) its runs' node results are kept in "
            "(@dag(result_store=...)) instead of jorb.result; copied onto each run. "
            "A job class's own result_store wins. NULL: results inline."
        ),
    )

    class Meta:
        table = "jorb_dag_definition"
        comment = (
            "One row per declared DAG (@dag, synced by the queue that declares it): "
            "the graph its runs are built from, its version, and its run limits. A "
            "scheduler or an operator's trigger builds a run from this row alone, "
            "without the application's code."
        )
        constraints = [
            Check("jorb_dag_definition_max_runs_positive", Q(max_active_runs__gt=0)),
            Check("jorb_dag_definition_max_jobs_positive", Q(max_active_jobs__gt=0)),
            Check("jorb_dag_definition_sla_positive", Q(sla_seconds__gt=0)),
            Check(
                "jorb_dag_definition_run_timeout_positive",
                Q(run_timeout_seconds__gt=0),
            ),
            Check(
                "jorb_dag_definition_on_update",
                Q(on_update_assets__isnull=True, on_update_mode__isnull=True)
                | Q(on_update_assets__isnull=False, on_update_mode__isnull=False),
            ),
        ]
        indexes = [
            # Automation reads only the DAGs that start on asset updates.
            Index(
                name="jorb_dag_definition_on_update_idx",
                fields=("name",),
                where="on_update_assets IS NOT NULL",
            ),
        ]


class Backfill(TimestampMixin):
    """One backfill (``jorb_backfill``): a declared DAG's runs over a range of
    its schedule's ticks, or an asset selection's materialization runs over a
    list of its asset partitions."""

    id: int = Field(primary_key=True, auto=True, big=True)
    target: BackfillTarget = Field(
        default=BackfillTarget.DAG,
        description="What it creates runs of (BackfillTarget): a DAG, or assets.",
    )
    definition_id: int | None = Field(
        default=None,
        foreign_key="jorb_dag_definition",
        related_name="backfills",
        description="A DAG backfill's DAG; NULL for an asset backfill.",
    )
    range_start: datetime | None = Field(
        default=None,
        description=(
            "The first logical instant the backfill may create a run for (an asset "
            "backfill over a time range: the range it was asked for)."
        ),
    )
    range_end: datetime | None = Field(
        default=None,
        description="The last logical instant the backfill may create a run for.",
    )
    # The timetable it walks, copied from the schedule it was asked to follow,
    # so a schedule edited mid-backfill does not move the ticks under it.
    cron: str | None = None
    timezone: str = "UTC"
    every_seconds: float | None = None
    anchor: datetime | None = None
    max_active_runs: int = Field(
        description=(
            "How many of the backfill's runs may be live (queued or running) at "
            "once: the scheduler pass creates the next run only while fewer are."
        )
    )
    params: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description="The params every run of a DAG backfill is created with.",
    )
    state: BackfillState = BackfillState.RUNNING
    next_tick_at: datetime | None = Field(
        default=None,
        description=(
            "A DAG backfill's cursor: the next logical instant to create a run for. "
            "NULL once every tick in the range has one."
        ),
    )
    total_ticks: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "A DAG backfill: the ticks the range holds, counted when it was made."
        ),
    )
    ticks_walked: int = Field(
        default=0,
        db_type="BIGINT",
        description="Ticks the cursor has passed: created, or found already run.",
    )
    # An asset backfill: the selection, the partitions it walks in order, its
    # cursor over them, and which of them it materializes.
    asset_keys: list[str] | None = Field(
        default=None,
        db_type="TEXT[]",
        description="An asset backfill's selection (its assets' keys); NULL otherwise.",
    )
    asset_partitions: list[str] | None = Field(
        default=None,
        db_type="TEXT[]",
        description=(
            "An asset backfill's asset partitions, in the order it walks them; NULL "
            "for an unpartitioned selection's single run, and for a DAG backfill."
        ),
    )
    partitions_walked: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "An asset backfill's cursor: partitions passed -- a run created, or "
            "passed over (one already has a run of this backfill, or it is not "
            "missing / not stale under missing_only / stale_only)."
        ),
    )
    missing_only: bool = Field(
        default=False,
        description="Materialize only partitions that have never been materialized.",
    )
    stale_only: bool = Field(
        default=False,
        description="Materialize only partitions that are stale (or missing).",
    )
    runs_created: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "Runs this backfill created. ticks_walked - runs_created is the ticks "
            "that already had a run for their logical instant, which a backfill "
            "never repeats."
        ),
    )
    finished_at: datetime | None = None
    created_by_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The account that started this backfill (an hyperdjango.audit.Actor's "
            "id); NULL when no account is named (created_by_via cli or system)."
        ),
    )
    created_by_via: ActorVia | None = Field(
        default=None,
        description=(
            "How whoever started this backfill was established (an "
            "hyperdjango.audit.ActorVia: session, api_key, cli, system)."
        ),
    )

    class Meta:
        table = "jorb_backfill"
        comment = (
            "One row per backfill: a declared DAG's runs over a range of its "
            "schedule's ticks, or an asset selection's runs over its asset "
            "partitions. Runs are created incrementally from the cursor, never more "
            "than max_active_runs live, by the scheduler pass; the row is the whole "
            "state, so a restart resumes where it stopped."
        )
        indexes = [
            Index(
                name="jorb_backfill_running_idx",
                fields=("id",),
                where="state = 'running'",
            )
        ]
        constraints = [
            # A DAG backfill has its DAG, its range, one timing and its tick
            # count; an asset backfill its selection and none of those.
            Check(
                "jorb_backfill_target_shape",
                Q(
                    target=BackfillTarget.DAG.value,
                    definition_id__isnull=False,
                    range_start__isnull=False,
                    range_end__isnull=False,
                    total_ticks__isnull=False,
                    asset_keys__isnull=True,
                    asset_partitions__isnull=True,
                )
                | Q(
                    target=BackfillTarget.ASSET.value,
                    definition_id__isnull=True,
                    total_ticks__isnull=True,
                    asset_keys__isnull=False,
                    cron__isnull=True,
                    every_seconds__isnull=True,
                ),
            ),
            Check(
                "jorb_backfill_one_timing",
                Q(target=BackfillTarget.ASSET.value)
                | Q(cron__isnull=False, every_seconds__isnull=True, anchor__isnull=True)
                | Q(
                    cron__isnull=True, every_seconds__isnull=False, anchor__isnull=False
                ),
            ),
            Check("jorb_backfill_max_runs_positive", Q(max_active_runs__gt=0)),
            Check("jorb_backfill_range_ordered", Q(range_end__gte=F("range_start"))),
            Check(
                "jorb_backfill_one_filter",
                Q(missing_only=False) | Q(stale_only=False),
            ),
            # An account is named only beside how it acted.
            Check(
                "jorb_backfill_created_by_shape",
                Q(created_by_id__isnull=True) | Q(created_by_via__isnull=False),
            ),
        ]


class Dag(TimestampMixin):
    """One DAG run (``jorb_dag``): a declared DAG's, or an anonymous one a
    ``DAGBuilder`` executed."""

    id: int = Field(primary_key=True, auto=True, big=True)
    name: str | None = None
    definition_id: int | None = Field(
        default=None,
        foreign_key="jorb_dag_definition",
        related_name="runs",
        description=(
            "The declared DAG this run is of; NULL for an anonymous run a "
            "DAGBuilder executed."
        ),
    )
    state: DagRunState = Field(
        default=DagRunState.RUNNING,
        description=(
            "The run's outcome, kept by its gate (jorb_release_dag) as its jobs "
            "move (DagRunState): queued until admitted under max_active_runs, "
            "running, finished (every job finished or skipped), failed (a job "
            "dead-lettered), cancelled."
        ),
    )
    finished_at: datetime | None = Field(
        default=None,
        description="When the run reached its outcome; NULL while it has none.",
    )
    logical_at: datetime | None = Field(
        default=None,
        description=(
            "The instant this run is FOR: its schedule's tick, a backfill's tick, or "
            "what the trigger named (default: when it was triggered). One run per "
            "(definition_id, logical_at). NULL for an anonymous run."
        ),
    )
    interval_start: datetime | None = Field(
        default=None,
        description=(
            "The data interval's start: the tick before logical_at on the schedule's "
            "timetable (equal to logical_at for a manual trigger)."
        ),
    )
    interval_end: datetime | None = Field(
        default=None, description="The data interval's end: logical_at's tick."
    )
    params: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description=(
            "The run's typed input, as the trigger passed it: a JSON object every "
            "job of the run reads (Job.run.params)."
        ),
    )
    params_schema: dict[str, JSONValue] | None = Field(
        default=None,
        db_type="JSONB",
        description=(
            "The params type the run was created under (its definition's "
            "params_schema then): its jobs read params typed by it, and a worker "
            "declaring the DAG with another type refuses them by name rather than "
            "re-reading them as its own. Read whole; nothing filters on it. NULL: "
            "no declared type."
        ),
    )
    trigger: DagRunTrigger | None = Field(
        default=None,
        description=(
            "What created a declared DAG's run (DagRunTrigger); NULL for an "
            "anonymous one."
        ),
    )
    schedule_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The jorb_schedule row that fired this run; NULL otherwise. No foreign "
            "key, like jorb.schedule_id: a deleted schedule leaves its runs."
        ),
    )
    backfill_id: int | None = Field(
        default=None,
        foreign_key="jorb_backfill",
        on_delete="SET NULL",
        related_name="runs",
    )
    spec: dict[str, JSONValue] | None = Field(
        default=None,
        db_type="JSONB",
        description=(
            "The graph this run was built from (jorb_dag_definition.spec as it was "
            "then), so the run shows the shape that ran after the code changes."
        ),
    )
    spec_hash: str | None = Field(
        default=None,
        description="The DAG version this run was built from; NULL for an anonymous run.",
    )
    max_active_jobs: int | None = Field(
        default=None,
        description=(
            "How many of this run's jobs may be queued, claimed or running at once "
            "(its definition's, when the run was created); NULL: unlimited."
        ),
    )
    max_map_length: int | None = Field(
        default=None,
        description=(
            "The most children one mapped node of this run may be expanded into "
            "(JOB_ENGINE_MAX_MAP_LENGTH when the run was created): a longer list "
            "dead-letters the mapped node, naming both numbers. NULL for an "
            "anonymous run, which has no mapped node."
        ),
    )
    parent_dag_id: int | None = Field(
        default=None,
        foreign_key="jorb_dag",
        on_delete="SET NULL",
        related_name="child_runs",
        description=(
            "A CHILD run (trigger 'parent'): the run whose node started it. NULL "
            "for every other run, and once the parent run is reaped."
        ),
    )
    parent_job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "A child run: the node (jorb.id) of the parent run that started it and "
            "parks on it -- finished when this run finishes, dead-lettered when it "
            "fails, cancelled when it is cancelled, waiting again when it is revived "
            "(jorb_dag_child_moved). One child run per node "
            "(jorb_dag_parent_job_idx). No foreign key: jorb already references "
            "jorb_dag, and a key back would make the two tables a cycle; a reaped "
            "node leaves the id behind, naming nothing."
        ),
    )
    awaited: bool = Field(
        default=False,
        description=(
            "A client is (or was) waiting on this run: the demand the jorb_dag_done "
            "notification is gated on, latched by wait_for_dag before its first look."
        ),
    )
    started_at: datetime | None = Field(
        default=None,
        description=(
            "When the run started running: admitted under its DAG's "
            "max_active_runs (jorb_admit_dag_runs), or created running (an "
            "anonymous run). What a run_start SLA and the run timeout count from. "
            "NULL while queued."
        ),
    )
    # The run's policies, copied from its definition when it is created.
    sla_seconds: int | None = Field(
        default=None,
        description="The run's SLA (jorb_dag_definition.sla_seconds when created).",
    )
    sla_anchor: SlaAnchor | None = Field(
        default=None,
        description=(
            "What the run's and its nodes' SLAs count from (its definition's, when "
            "created); NULL for an anonymous run."
        ),
    )
    on_sla_miss: str | None = Field(
        default=None,
        description="The job enqueued once per SLA miss of this run or its nodes.",
    )
    run_timeout_seconds: int | None = Field(
        default=None,
        description="The run's run timeout, in seconds after started_at.",
    )
    timed_out_at: datetime | None = Field(
        default=None,
        description=(
            "When the run passed its run timeout (jorb_time_out_dag_run): its "
            "outcome is FAILED from then on, its gate releases nothing, and its "
            "live jobs are cancelled. NULL: it did not."
        ),
    )
    on_finished: str | None = Field(
        default=None,
        description="The job enqueued once when this run finishes.",
    )
    on_failed: str | None = Field(
        default=None,
        description="The job enqueued once when this run fails.",
    )
    on_finished_job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The on_finished job this run's outcome enqueued (jorb_release_dag), "
            "set in the same transaction: the latch that makes it once. No foreign "
            "key: retention reaps jobs on its own clock."
        ),
    )
    on_failed_job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description="The on_failed job this run's outcome enqueued, as on_finished_job_id.",
    )
    result_store: str | None = Field(
        default=None,
        description=(
            "The StoredResults (by name) this run's node results are kept in "
            "(its definition's, when created); NULL: inline in jorb.result."
        ),
    )
    asset_partition: str | None = Field(
        default=None,
        description=(
            "A MATERIALIZATION run (an asset selection's, built from the asset graph "
            "-- hyperdjango.jobs.asset_runs; definition_id NULL): the asset partition "
            "it materializes. NULL for an unpartitioned selection and every other run."
        ),
    )
    run_key: str | None = Field(
        default=None,
        description=(
            "A materialization run's identity when it has one: automation's decision "
            "key, or backfill:<id>:<partition>. One run per key "
            "(jorb_dag_run_key_idx), so N schedulers, or a resumed backfill, start "
            "it once. NULL: a manual materialization, and every DAG run."
        ),
    )
    metadata: dict[str, JSONValue] = Field(default_factory=dict, db_default={})

    class Meta:
        table = "jorb_dag"
        comment = (
            "One row per DAG run: its outcome (state, kept by trigger), and for a "
            "declared DAG's run its identity (definition_id, logical_at), data "
            "interval, params, trigger and the graph version it was built from. Its "
            "jobs point AT it (jorb.dag_id, ON DELETE SET NULL), so its lifetime is "
            "bounded by the monitor's DAG sweep and not by any cascade: see "
            "jorb_dag_retention_idx."
        )
        # Retention, and it is a CORRECTNESS index, not just a storage one. A DAG is
        # the PARENT here (jorb.dag_id is the child side, ON DELETE SET NULL), so
        # deleting jobs never touches this table: without a sweep a DAG row outlives
        # every job it describes, and jorb_dag_status -- a LEFT JOIN -- then reports
        # it as total_jobs = 0 forever. That is a wrong answer, not a stale one, and
        # it is what `hyper jobs dags runs` shows an operator. The sweep reaps DAGs that
        # have outlived the retention window AND have no jobs left; it filters and
        # orders on created_at, so that is what is indexed.
        #
        # created_at, not completed: a DAG whose jobs all dead-lettered never completes at
        # all, and created_at is the only clock every DAG has. It is also always
        # EARLIER than any of its jobs' terminal times (the jobs are created inside
        # the same transaction, after this row), so a DAG becomes eligible in the
        # same cycle that retention removes its last job -- the empty-DAG window is
        # one monitor cycle wide instead of unbounded.
        indexes = [
            Index(name="jorb_dag_retention_idx", fields=("created_at",)),
            # One run per logical instant of a declared DAG: a schedule's tick fired
            # by N schedulers, a repeated trigger and a re-run backfill all land on
            # the run that exists (ON CONFLICT on this index).
            Index(
                name="jorb_dag_logical_idx",
                fields=("definition_id", "logical_at"),
                unique=True,
                where="definition_id IS NOT NULL",
            ),
            # Admission: the running runs of a DAG are counted, its oldest queued
            # run is admitted. Each its own partial index, so neither walks the other.
            Index(
                name="jorb_dag_running_idx",
                fields=("definition_id",),
                where="state = 'running' AND definition_id IS NOT NULL",
            ),
            Index(
                name="jorb_dag_queued_idx",
                fields=("definition_id", "logical_at", "id"),
                where="state = 'queued'",
            ),
            # A DAG schedule's max_active_runs counts its live runs; a backfill
            # counts its live runs.
            Index(
                name="jorb_dag_schedule_live_idx",
                fields=("schedule_id",),
                where=("schedule_id IS NOT NULL AND state IN ('queued', 'running')"),
            ),
            Index(
                name="jorb_dag_backfill_idx",
                fields=("backfill_id", "state"),
                where="backfill_id IS NOT NULL",
            ),
            # A run's child runs (the CLI's links, the parent_dag_id SET NULL
            # when a parent run is reaped) and the node a child run belongs to
            # (the run's gate asks it of every waiting node): both partial, so
            # a run that is no one's child writes neither.
            Index(
                name="jorb_dag_parent_idx",
                fields=("parent_dag_id",),
                where="parent_dag_id IS NOT NULL",
            ),
            Index(
                name="jorb_dag_parent_job_idx",
                fields=("parent_job_id",),
                unique=True,
                where="parent_job_id IS NOT NULL",
            ),
            # The monitor's sweep of timed-out runs with a live job a timeout
            # skipped (a row another transaction held): bounded by the runs
            # that timed out, never by the table.
            Index(
                name="jorb_dag_timed_out_idx",
                fields=("id",),
                where="timed_out_at IS NOT NULL",
            ),
            # One materialization run per key (automation's decision, a
            # backfill's partition).
            Index(
                name="jorb_dag_run_key_idx",
                fields=("run_key",),
                unique=True,
                where="run_key IS NOT NULL",
            ),
        ]
        constraints = [
            # A declared run and a materialization run carry their identity and
            # interval (a materialization run has no definition: it is built from
            # the asset graph); an anonymous one carries none of them.
            Check(
                "jorb_dag_declared_run",
                Q(
                    definition_id__isnull=True,
                    logical_at__isnull=True,
                    interval_start__isnull=True,
                    interval_end__isnull=True,
                    trigger__isnull=True,
                    spec_hash__isnull=True,
                )
                | Q(
                    logical_at__isnull=False,
                    interval_start__isnull=False,
                    interval_end__isnull=False,
                    trigger__isnull=False,
                    spec_hash__isnull=False,
                ),
            ),
            # Only a materialization run has a partition or a run key.
            Check(
                "jorb_dag_asset_run",
                Q(definition_id__isnull=True)
                | Q(asset_partition__isnull=True, run_key__isnull=True),
            ),
            Check(
                "jorb_dag_interval_ordered",
                Q(interval_end__gte=F("interval_start")),
            ),
            Check("jorb_dag_max_jobs_positive", Q(max_active_jobs__gt=0)),
            Check("jorb_dag_max_map_positive", Q(max_map_length__gt=0)),
            Check("jorb_dag_sla_positive", Q(sla_seconds__gt=0)),
            Check("jorb_dag_run_timeout_positive", Q(run_timeout_seconds__gt=0)),
            # A run a node started says so: its trigger is 'parent'.
            Check(
                "jorb_dag_child_run",
                Q(parent_job_id__isnull=True) | Q(trigger=DagRunTrigger.PARENT.value),
            ),
        ]
        triggers = (
            # A child run moved into or out of an outcome: the node that started
            # it follows (jorb_dag_child_moved) in the same transaction.
            SqlTrigger(
                name="jorb_dag_child_moved",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.parent_job_id IS NOT NULL"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                    f" AND (NEW.{_RUN_OUTCOMES} OR OLD.{_RUN_OUTCOMES})"
                ),
                function="jorb_dag_child_moved",
            ),
            # A run stopped running (finished, failed, cancelled): the next queued
            # run of its DAG is admitted in the same transaction.
            SqlTrigger(
                name="jorb_dag_run_ended",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.definition_id IS NOT NULL"
                    " AND OLD.state = 'running' AND NEW.state <> 'running'"
                ),
                function="jorb_dag_run_ended",
            ),
            # jorb_dag_done -- tell a wait_for_dag() caller its run reached an
            # outcome. Row-local demand, like jorb_done: the waiter latches
            # jorb_dag.awaited on the same row before its first look, so the two
            # writers take the same row lock and no wakeup is lost.
            SqlTrigger(
                name="jorb_dag_done_notify",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=f"NEW.{_RUN_OUTCOMES} AND NEW.awaited",
                function="jorb_notify",
                arguments=("jorb_dag_done", "row_local"),
            ),
            # A job parked on this run (wait_dag_run) is woken by the run's
            # outcome, in the transaction that stores it (jorb_wake_parked).
            # Gated on the same latch as jorb_dag_done: the parker sets it
            # before it parks.
            SqlTrigger(
                name="jorb_dag_wake_parked",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    f"NEW.{_RUN_OUTCOMES} AND NEW.awaited"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                ),
                function="jorb_wake_parked",
                arguments=(WaitKind.DAG_RUN.value,),
            ),
            # A scheduled run's outcome counts toward its schedule's
            # disable_after_failures exactly as a scheduled job's does.
            SqlTrigger(
                name="jorb_dag_schedule_outcome",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.schedule_id IS NOT NULL"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                    " AND NEW.state IN ('failed', 'finished')"
                ),
                function="jorb_schedule_job_outcome",
            ),
        )
        views = (
            # LEFT JOIN, and it stays a LEFT JOIN: a DAG with no jobs is a real state
            # during construction, and an inner join would hide a DAG from `dags runs`
            # exactly while its jobs are being created. The failure mode this shape has
            # -- a DAG whose jobs retention removed reporting total_jobs = 0 forever --
            # is fixed by REMOVING the row (sweep_orphaned_dags), not by hiding it: a
            # view cannot tell "never had jobs" from "had jobs, they aged out", so any
            # answer it invents for one is wrong for the other. The run's outcome is
            # its own column, read here, never derived from these counts.
            SqlView(
                name="jorb_dag_status",
                query=(
                    "SELECT d.id AS dag_id, d.name, d.state, d.definition_id, "
                    "d.logical_at, d.interval_start, d.interval_end, d.trigger, "
                    "d.spec_hash, d.params, d.created_at, d.finished_at, "
                    "d.parent_dag_id, d.parent_job_id, d.asset_partition, "
                    "count(j.id) AS total_jobs, "
                    "count(j.id) FILTER (WHERE j.state = 'finished') AS finished_jobs, "
                    "count(j.id) FILTER (WHERE j.state = 'dead_lettered') AS dead_lettered_jobs, "
                    "count(j.id) FILTER (WHERE j.state = 'cancelled') AS cancelled_jobs, "
                    "count(j.id) FILTER (WHERE j.state = 'skipped') AS skipped_jobs, "
                    "count(j.id) FILTER (WHERE j.state IN "
                    "('queued','claimed','running','waiting')) AS pending_jobs "
                    "FROM jorb_dag d LEFT JOIN jorb j ON j.dag_id = d.id GROUP BY d.id"
                ),
            ),
            JORB_DAG_NODE_VERDICT,
            SqlView(
                name="jorb_dag_timeline",
                query=(
                    "SELECT j.dag_id, j.id AS job_id, j.dag_node, j.map_index, "
                    "j.job_name, j.state, "
                    "j.started_at, j.finished_at, "
                    "EXTRACT(EPOCH FROM (j.finished_at - j.started_at)) AS duration_seconds "
                    "FROM jorb j WHERE j.dag_id IS NOT NULL"
                ),
            ),
        )


class SlaMiss(TimestampMixin):
    """One SLA miss (``jorb_sla_miss``): a DAG run, or one node of it, that
    had not finished by its SLA instant -- recorded once, by the jobs.sla
    deadline that judged it (``hyperdjango.jobs.run_policies``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    dag_id: int = Field(
        foreign_key="jorb_dag",
        on_delete="CASCADE",
        related_name="sla_misses",
        description="The run that missed (or whose node missed) its SLA.",
    )
    dag_name: str = Field(
        description="The run's DAG, so a miss is listed by name without a join."
    )
    node: str | None = Field(
        default=None,
        description="The node that missed its SLA; NULL for the run's own SLA.",
    )
    job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The node's job; NULL for the run's own SLA. No foreign key: retention "
            "reaps jobs on its own clock, and the miss outlives that."
        ),
    )
    due_at: datetime = Field(
        description="The instant the run (or node) was expected to have finished by."
    )
    state: str = Field(
        description=(
            "The run's state (DagRunState) -- or the node's job's (JobState) -- "
            "when the miss was judged: what it was doing instead of being finished."
        )
    )
    callback_job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The on_sla_miss job this miss enqueued, in the transaction that "
            "recorded it; NULL when the DAG declares none."
        ),
    )

    class Meta:
        table = "jorb_sla_miss"
        comment = (
            "One row per SLA miss of a DAG run (node NULL) or of one of its nodes: "
            "recorded once, by the jobs.sla deadline that judged it, in the "
            "transaction that enqueues its on_sla_miss callback. Deleted with its run."
        )
        indexes = [
            # Once: one miss per run, and one per node of a run. Two partial
            # indexes, because a node of NULL is the run's own and a plain
            # unique index treats NULLs as distinct.
            Index(
                name="jorb_sla_miss_run_idx",
                fields=("dag_id",),
                unique=True,
                where="node IS NULL",
            ),
            Index(
                name="jorb_sla_miss_node_idx",
                fields=("dag_id", "node"),
                unique=True,
                where="node IS NOT NULL",
            ),
            # Listing: newest first, one DAG's or all.
            Index(name="jorb_sla_miss_name_idx", fields=("dag_name", "created_at")),
            Index(name="jorb_sla_miss_created_idx", fields=("created_at",)),
        ]


# ============================================================================
# Assets: declared data products, their lineage, events, checks, automation
# ============================================================================
# An asset is declared in code (@asset, hyperdjango.jobs.assets) and synced by
# the queue that declares it into jorb_asset / jorb_asset_dependency /
# jorb_asset_check, so any process -- a scheduler, the CLI, the catalog --
# reads the asset graph without the application's code, as a DAG definition
# is read. Every fact the database filters, joins or edits about an asset is a
# column: its key, partition, data and code versions, check status, the
# automation condition and the freshness bound; a materialization's metadata
# and the partitions definition are payloads, stored and read whole.

#: A materialization or observation recorded: its (asset, partition)'s latest
#: row in jorb_asset_latest is brought to it, in the recording transaction.
JORB_ASSET_EVENT_RECORDED = SqlFunction(
    name="jorb_asset_event_recorded",
    args=(),
    returns="trigger",
    body=function_body("jorb_asset_event_recorded"),
    comment=(
        "An asset event was recorded: point its (asset, partition)'s "
        "jorb_asset_latest row at it, in the recording transaction."
    ),
)

#: One asset check's answer for one materialization: recorded, and the
#: materialization's (and its latest row's) check status brought to its
#: blocking checks' latest answers -- under the event's row lock, so two
#: checks answering at once both count.
JORB_RECORD_CHECK_RESULT = SqlFunction(
    name="jorb_record_check_result",
    args=(
        FunctionArg("p_event_id", "bigint"),
        FunctionArg("p_check", "text"),
        FunctionArg("p_job_id", "bigint"),
        FunctionArg("p_passed", "boolean"),
        FunctionArg("p_severity", "text"),
        FunctionArg("p_blocking", "boolean"),
        FunctionArg("p_description", "text"),
        FunctionArg("p_metadata", "jsonb"),
    ),
    returns="text",
    body=function_body("jorb_record_check_result"),
    comment=(
        "Record check p_check's answer for materialization p_event_id and bring "
        "the event's check_status to its blocking checks' latest answers "
        "(failed, passed, or pending); the new status."
    ),
)


class Asset(TimestampMixin):
    """One declared asset (``jorb_asset``): a named data product, written by
    the queue that declares it (``@asset`` / ``external_asset``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    key: str = Field(
        unique=True,
        description="The asset's key: its identity on every surface.",
    )
    group_name: str | None = Field(
        default=None, description="The group the catalog lists it under."
    )
    description: str | None = None
    queue: str = Field(
        description=(
            "The queue its materializer and check jobs are enqueued on: the queue "
            "that declares it."
        )
    )
    job_name: str | None = Field(
        default=None,
        description=(
            "The job that materializes it (asset:<key>); NULL for an EXTERNAL "
            "asset, produced elsewhere and only observed (or produced by a job "
            "declaring it as an outlet)."
        ),
    )
    code_version: str | None = Field(
        default=None,
        description=(
            "The declared version of its materializing code: a materialization "
            "made under another is STALE (computed, never stored)."
        ),
    )
    partitions: dict[str, JSONValue] | None = Field(
        default=None,
        db_type="JSONB",
        description=(
            "How it is partitioned (asset_partitions.partitions_from_json): a "
            "document read whole, never by a path. NULL: unpartitioned."
        ),
    )
    freshness_max_lag_seconds: int | None = Field(
        default=None,
        description=(
            "Its freshness policy: it is expected to have been materialized within "
            "this many seconds; past it the jobs.asset_freshness deadline records a "
            "freshness miss once. NULL: no policy."
        ),
    )
    automation: AutomationCondition | None = Field(
        default=None,
        description=(
            "When automation materializes it (AutomationCondition), evaluated by "
            "every scheduler pass. NULL: only by hand, a backfill or a DAG."
        ),
    )
    automation_cron: str | None = Field(
        default=None, description="An on_cron condition's cron expression."
    )
    automation_timezone: str = Field(
        default="UTC", description="An on_cron condition's time zone."
    )
    automation_all_upstreams: bool = Field(
        default=False,
        description=(
            "An on_cron condition fires only once every upstream has a "
            "materialization newer than the asset's own."
        ),
    )
    origin: str = Field(
        description="module.qualname of the declaring function: who holds the key."
    )

    class Meta:
        table = "jorb_asset"
        comment = (
            "One row per declared asset (@asset, external_asset), synced by the "
            "queue that declares it: its materializer job, code version, partitions, "
            "freshness policy and automation condition. The asset graph is this "
            "table and jorb_asset_dependency, read by any process."
        )
        indexes = [
            # The scheduler pass's automation evaluation reads only the assets
            # that declare a condition.
            Index(
                name="jorb_asset_automation_idx",
                fields=("key",),
                where="automation IS NOT NULL",
            ),
        ]
        constraints = [
            Check("jorb_asset_freshness_positive", Q(freshness_max_lag_seconds__gt=0)),
            # An on_cron condition has its cron expression, and only it has one.
            Check(
                "jorb_asset_cron_condition",
                ~Q(automation=AutomationCondition.ON_CRON.value)
                | Q(automation_cron__isnull=False),
            ),
            Check(
                "jorb_asset_cron_only_on_cron",
                Q(automation=AutomationCondition.ON_CRON.value)
                | Q(automation_cron__isnull=True),
            ),
        ]


class AssetDependency(TimestampMixin):
    """One edge of the asset graph (``jorb_asset_dependency``): ``asset_key``
    reads ``upstream_key``, through a partition mapping."""

    asset_key: str = Field(primary_key=True, description="The downstream asset.")
    upstream_key: str = Field(primary_key=True, description="The asset it reads.")
    mapping: MappingKind = Field(
        default=MappingKind.ALL,
        description=(
            "Which upstream partitions a downstream partition reads (MappingKind): "
            "identity, time_window (offset), all."
        ),
    )
    mapping_offset: int = Field(
        default=0,
        description="A time_window mapping's shift, in downstream windows (-1: the previous).",
    )

    class Meta:
        table = "jorb_asset_dependency"
        comment = (
            "The asset graph's edges, synced with their assets: asset_key reads "
            "upstream_key through mapping. Lineage up and down is this table."
        )
        indexes = [
            # Downstream lineage, and automation's "who reads this asset".
            Index(name="jorb_asset_dependency_upstream_idx", fields=("upstream_key",)),
        ]


class AssetEvent(TimestampMixin):
    """One materialization or observation of an asset partition
    (``jorb_asset_event``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    asset_key: str
    asset_partition: str | None = Field(
        default=None,
        description="The asset partition's key; NULL for an unpartitioned asset.",
    )
    kind: AssetEventKind = Field(
        description="materialization (produced) or observation (looked at)."
    )
    job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The job whose success recorded it, in the transaction that finished "
            "it; NULL for an observation reported through the API. No foreign key: "
            "retention reaps jobs on its own clock, and the event outlives that."
        ),
    )
    dag_run_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description="The run that job was a node of, when it was one.",
    )
    data_version: str | None = Field(
        default=None,
        description=(
            "The version of the data it produced or saw (MaterializeResult."
            "data_version): what staleness compares, so an unchanged version "
            "does not make its downstream stale."
        ),
    )
    code_version: str | None = Field(
        default=None,
        description="The asset's declared code_version when it was materialized.",
    )
    check_status: AssetCheckStatus = Field(
        default=AssetCheckStatus.NONE,
        description=(
            "Where it stands with its asset's BLOCKING checks (AssetCheckStatus): "
            "only none or passed is fresh input for automation."
        ),
    )
    metadata: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description=(
            "What the materializer reported about it (MaterializeResult.metadata): a "
            "payload shown as it is, never queried into."
        ),
    )
    value: JSONValue = Field(
        default=None,
        db_type="JSONB",
        description=(
            "The asset's VALUE as this materialization produced it "
            "(MaterializeResult.value), what a downstream asset declaring it in "
            "ins= receives: the value itself, or the stored-result pointer "
            '{"$stored": id} when the asset declares a result_store -- the same '
            "document as its job's result, kept here because the event outlives "
            "the job. NULL: the materialization carries no value. A payload read "
            "whole, never queried into."
        ),
    )

    class Meta:
        table = "jorb_asset_event"
        comment = (
            "Every materialization and observation of an asset partition: written in "
            "the transaction that finishes the job producing it (exactly once per "
            "successful attempt), or by an observation reported through the API. "
            "jorb_asset_latest points at each (asset, partition)'s newest."
        )
        storage = TableStorage(
            autovacuum_vacuum_threshold=5000, autovacuum_vacuum_scale_factor=0.05
        )
        indexes = [
            # An asset's history, newest first (and its events after a cursor).
            Index(name="jorb_asset_event_asset_idx", fields=("asset_key", "id")),
            # A partition's history.
            Index(
                name="jorb_asset_event_partition_idx",
                fields=("asset_key", "asset_partition", "id"),
            ),
            # A run's materializations (a check node finds the one it checks).
            Index(
                name="jorb_asset_event_run_idx",
                fields=("dag_run_id", "asset_key"),
                where="dag_run_id IS NOT NULL",
            ),
            # Retention ages history out by its age.
            Index(name="jorb_asset_event_created_idx", fields=("created_at",)),
        ]
        triggers = (
            SqlTrigger(
                name="jorb_asset_event_recorded",
                timing="after",
                events=("insert",),
                function="jorb_asset_event_recorded",
            ),
        )
        functions = (JORB_ASSET_EVENT_RECORDED, JORB_RECORD_CHECK_RESULT)


class AssetEventInput(TimestampMixin):
    """One upstream version a materialization read (``jorb_asset_event_input``):
    what staleness compares against the upstream's latest."""

    event_id: int = Field(
        primary_key=True,
        foreign_key="jorb_asset_event",
        on_delete="CASCADE",
        related_name="inputs",
    )
    seq: int = Field(primary_key=True, description="The input's place in its event.")
    upstream_key: str
    upstream_partition: str | None = Field(
        default=None,
        description=(
            "The upstream partition read; NULL for an unpartitioned upstream, or "
            "when every partition was read (all_partitions)."
        ),
    )
    all_partitions: bool = Field(
        default=False,
        description="Every upstream partition was read (an ALL mapping).",
    )
    upstream_event_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The upstream event that was the latest when it was read (the newest of "
            "all partitions for all_partitions); NULL when the upstream partition "
            "had none. No foreign key: retention keeps each partition's latest."
        ),
    )
    upstream_data_version: str | None = Field(
        default=None, description="That event's data_version."
    )
    value_event_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The upstream MATERIALIZATION whose value the materializer received "
            "through ins= (that partition's latest materialization when it was "
            "claimed): the value's lineage. NULL when it received none. No foreign "
            "key, like upstream_event_id."
        ),
    )

    class Meta:
        table = "jorb_asset_event_input"
        comment = (
            "The upstream versions each materialization read, recorded with it: an "
            "upstream whose latest event moved past (with another data_version) "
            "makes the materialization stale."
        )


class AssetLatest(TimestampMixin):
    """The newest event of one (asset, partition) (``jorb_asset_latest``):
    the catalog's partition health and staleness read it, kept by the
    ``jorb_asset_event_recorded`` trigger."""

    id: int = Field(primary_key=True, auto=True, big=True)
    asset_key: str
    asset_partition: str | None = None
    last_event_id: int = Field(
        db_type="BIGINT", description="Its newest event, of either kind."
    )
    last_materialization_id: int | None = Field(
        default=None, db_type="BIGINT", description="Its newest materialization."
    )
    last_materialized_at: datetime | None = None
    materializations: int = Field(
        default=0, db_type="BIGINT", description="Materializations recorded for it."
    )
    data_version: str | None = Field(
        default=None, description="The newest event's data_version."
    )
    code_version: str | None = Field(
        default=None, description="The newest materialization's code_version."
    )
    check_status: AssetCheckStatus = Field(
        default=AssetCheckStatus.NONE,
        description="The newest materialization's check_status.",
    )

    class Meta:
        table = "jorb_asset_latest"
        comment = (
            "One row per (asset, partition) that has an event: its newest event and "
            "materialization, versions and check status. A partition with no row has "
            "never been materialized or observed (missing)."
        )
        indexes = [
            # One row per (asset, partition): NULL (unpartitioned) is its own
            # index, as a plain unique index treats NULLs as distinct.
            Index(
                name="jorb_asset_latest_partition_idx",
                fields=("asset_key", "asset_partition"),
                unique=True,
                where="asset_partition IS NOT NULL",
            ),
            Index(
                name="jorb_asset_latest_unpartitioned_idx",
                fields=("asset_key",),
                unique=True,
                where="asset_partition IS NULL",
            ),
            # An asset's newest event of any partition (what an ALL-mapped
            # input read), and its newest materialization (freshness).
            Index(
                name="jorb_asset_latest_event_idx",
                fields=("asset_key", "last_event_id"),
            ),
            Index(
                name="jorb_asset_latest_materialized_idx",
                fields=("asset_key", "last_materialized_at"),
                where="last_materialized_at IS NOT NULL",
            ),
            # The history sweep's "does a partition point at this
            # materialization" probe (with jorb_asset_latest_event_idx for
            # "at this event"): an exact lookup, never a walk.
            Index(
                name="jorb_asset_latest_materialization_idx",
                fields=("asset_key", "last_materialization_id"),
                where="last_materialization_id IS NOT NULL",
            ),
        ]


class AssetPartition(TimestampMixin):
    """One key of a dynamic partitions set (``jorb_asset_partition``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    partitions_name: str = Field(
        description="The dynamic set (DynamicPartitions(name)) the key belongs to."
    )
    key: str

    class Meta:
        table = "jorb_asset_partition"
        comment = (
            "The keys of each dynamic partitions set, added at run time (the admin "
            "API, hyper jobs assets add-partitions); ordered by id."
        )
        indexes = [
            Index(
                name="jorb_asset_partition_key_idx",
                fields=("partitions_name", "key"),
                unique=True,
            )
        ]


class AssetCheck(TimestampMixin):
    """One declared check on an asset (``jorb_asset_check``)."""

    asset_key: str = Field(primary_key=True)
    name: str = Field(primary_key=True)
    blocking: bool = Field(
        default=False,
        description=(
            "A failure holds the materialization: its check node dead-letters (the "
            "run's downstream of it parks) and automation never reads it."
        ),
    )
    job_name: str = Field(
        description="The job that runs it (asset_check:<asset>:<name>)."
    )
    description: str | None = None

    class Meta:
        table = "jorb_asset_check"
        comment = (
            "The checks declared on each asset (@asset_check), synced with it: each "
            "a node after its asset in every run that materializes it."
        )


class AssetCheckResult(TimestampMixin):
    """One check's answer for one materialization (``jorb_asset_check_result``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    event_id: int = Field(
        foreign_key="jorb_asset_event",
        on_delete="CASCADE",
        related_name="check_results",
        description="The materialization it judged.",
    )
    asset_key: str
    asset_partition: str | None = None
    check_name: str
    job_id: int | None = Field(default=None, db_type="BIGINT")
    passed: bool
    blocking: bool = False
    severity: CheckSeverity = Field(default=CheckSeverity.ERROR)
    description: str | None = None
    metadata: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description="What the check reported: a payload shown as it is.",
    )

    class Meta:
        table = "jorb_asset_check_result"
        comment = (
            "Each asset check's answer for each materialization, recorded in the "
            "transaction that finished its job; a re-run check adds another, and the "
            "newest per check is the one that counts."
        )
        indexes = [
            Index(
                name="jorb_asset_check_result_event_idx",
                fields=("event_id", "check_name", "id"),
            ),
            Index(
                name="jorb_asset_check_result_asset_idx",
                fields=("asset_key", "check_name", "id"),
            ),
            # The doctor's failed blocking checks of the last day.
            Index(
                name="jorb_asset_check_result_failed_idx",
                fields=("created_at",),
                where="NOT passed",
            ),
        ]


class AutomationCursor(TimestampMixin):
    """How far automation has read asset events for one consumer
    (``jorb_automation_cursor``)."""

    consumer_kind: AutomationConsumer = Field(primary_key=True)
    consumer_name: str = Field(primary_key=True)
    last_event_id: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "Every asset event up to this id is decided for the consumer; one whose "
            "blocking checks are still pending holds it back."
        ),
    )
    last_tick_at: datetime | None = Field(
        default=None, description="An on_cron condition's last tick decided."
    )

    class Meta:
        table = "jorb_automation_cursor"
        comment = (
            "Each automation consumer's (asset or DAG) cursor over jorb_asset_event, "
            "advanced by the scheduler pass that decides under its row lock, so N "
            "schedulers decide each event once."
        )


class AutomationDecision(TimestampMixin):
    """One automation decision, recorded once (``jorb_automation_decision``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    consumer_kind: AutomationConsumer
    consumer_name: str
    asset_partition: str | None = None
    condition: str = Field(
        description="The condition that decided (eager, on_cron, missing, on_update)."
    )
    fired: bool = Field(description="A run was started.")
    reason: str = Field(description="Why it fired, or why it did not.")
    decision_key: str = Field(
        unique=True,
        description=(
            "automation:<consumer>:<partition>:<what it decided on>: the decision's "
            "identity, so schedulers deciding the same thing at once record (and "
            "start) it once."
        ),
    )
    dag_run_id: int | None = Field(
        default=None, db_type="BIGINT", description="The run it started."
    )

    class Meta:
        table = "jorb_automation_decision"
        comment = (
            "Every automation decision, fired or not, with its reason: the 'why "
            "did / didn't it run' of an asset or a DAG."
        )
        indexes = [
            Index(
                name="jorb_automation_decision_consumer_idx",
                fields=("consumer_kind", "consumer_name", "id"),
            ),
            Index(name="jorb_automation_decision_created_idx", fields=("created_at",)),
        ]


class FreshnessMiss(TimestampMixin):
    """One freshness miss (``jorb_asset_freshness_miss``): an asset not
    materialized within its ``freshness_max_lag_seconds``."""

    id: int = Field(primary_key=True, auto=True, big=True)
    asset_key: str
    due_at: datetime = Field(
        description="When it was due: its last materialization plus its max lag."
    )
    last_materialized_at: datetime | None = Field(
        default=None, description="Its last materialization then (NULL: never)."
    )

    class Meta:
        table = "jorb_asset_freshness_miss"
        comment = (
            "Each time an asset passed its freshness bound unmaterialized, recorded "
            "once per lateness (asset_key, due_at) by the jobs.asset_freshness "
            "deadline."
        )
        indexes = [
            Index(
                name="jorb_asset_freshness_miss_due_idx",
                fields=("asset_key", "due_at"),
                unique=True,
            ),
            Index(name="jorb_asset_freshness_miss_created_idx", fields=("created_at",)),
        ]


class JobRecord(TimestampMixin):
    """One job for its whole life (``jorb``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    queue: str = "default"
    capability: str | None = None
    app_version: str | None = Field(
        default=None,
        description=(
            "The APPLICATION code version this job's work is pinned to: jorb_claim() "
            "admits it only to a worker advertising the SAME jorb_worker.app_version."
            " NULL -- the default, and what every enqueue writes unless a version was"
            " declared -- means unversioned, and an unversioned job is claimable by "
            "EVERY worker, versioned ones included. So the gate is OPT-IN PER JOB and"
            " the job's stamp is the whole contract: there is no worker-side \"require"
            ' a match" flag, because that would make claimability a matrix of two '
            "settings instead of one rule, and the matrix's interesting cell (a "
            "versioned worker refusing unversioned work) is a fleet that stops "
            "draining its own backlog mid-deploy. WHAT IT IS FOR: a DXE job whose "
            "checkpoints were written by code version X may resume on version Y "
            "during a rolling deploy. Usually that is fine and NondeterminismError "
            "catches real sequence drift -- but a deployment that cannot accept the "
            "risk stamps the work, and the pin then survives everything that reuses "
            "the row. RETRY, RERUN AND DEAD-LETTER RETRY KEEP IT, because they requeue the "
            "SAME row to re-execute the same code: clearing it is the OPERATOR's move"
            " (`hyper jobs jobs set-app-version ID --clear`), never a side effect of a "
            "requeue. A FORK DOES NOT INHERIT IT unless the fork asks "
            "(fork_job(app_version=...)): the main use of a fork is re-running the "
            "work under NEW code, so inheriting the old pin would strand the fork on "
            "the version that just went away. Jobs minted by a jorb_schedule are "
            "unversioned -- schedules describe recurring work, not a deployment, and "
            "versioning them is out of scope. THE STRANDING IS LOUD, which is the "
            "whole difference between this and a pin nobody can find: a job whose "
            "version no live worker on its queue advertises is counted and named by "
            "`hyper jobs doctor`'s unclaimable sweep, explained by `hyper jobs jobs why` "
            "as app_version_unmet with the versions the fleet DOES advertise, and "
            "reported once a minute by any idle worker on that queue. The CLAIM reads"
            " it as a per-row filter on rows jorb_claim_idx already returned, exactly"
            " as it reads capability; jorb_app_version_idx exists for the three "
            'reporting surfaces above, which have to ask the opposite question ("is '
            'any versioned job stranded here?") and cannot answer it from that index '
            "at all."
        ),
    )
    priority: int = Field(
        default=100,
        description=(
            "Lower numbers are more urgent; workers claim jobs with priority <= their "
            "ceiling."
        ),
    )
    state: JobState = JobState.QUEUED
    job_name: str
    kwargs: dict[str, JSONValue] = Field(default_factory=dict, db_default={})
    admin_data: dict[str, JSONValue] = Field(
        default_factory=dict,
        db_default={},
        description=(
            "The CALLER's free-form annotations about this job, opaque to the "
            "platform: no statement filters on it and no component reads it to "
            "decide anything (the scheduler adds the schedule's name and the "
            "firing it is for, for an operator to read). Inherited by a fork."
        ),
    )
    result: JSONValue = Field(default=None, db_type="JSONB")
    uid: int | None = Field(default=None, db_type="BIGINT")
    # The CALLER's labels (customer, region, batch) are not a column: each is a
    # jorb_tag row (JobTag below), because the database filters on them. Nothing
    # else the engine filters, joins or updates on, or reads to decide what to do
    # with the job -- its tenant, trace, retry and timeout policy, result passing,
    # fork origin, idempotence -- is inside a JSON document either: each is a
    # typed column of its own.
    run_group: int | None = Field(default=None, db_type="BIGINT")
    waitfor_group: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "Becomes queued only when ALL jobs with run_group = this value are "
            "finished."
        ),
    )
    waitfor_job: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=("Becomes queued only when the job with this id is finished."),
    )
    # A PARKED wait (a DXE wait primitive): the job left its attempt for
    # 'waiting' and holds no worker. Each is a column because the writers of
    # what it waits on match parked rows by them, in their own transaction
    # (jorb_wake_parked), and the monitor's level sweep and the doctor read
    # them. NULL on every job that is not parked; the enqueue never writes
    # them, so the hot INSERT is unchanged, and a wake clears them.
    wake_on: WaitKind | None = Field(
        default=None,
        description=(
            "What this PARKED job waits on (WaitKind): message (its own mailbox), "
            "event (wake_target's key wake_key), job (wake_target reaching a "
            "terminal state) or dag_run (run wake_target reaching its outcome). "
            "The writer of that thing moves it to 'queued' in its own transaction "
            "(jorb_wake_parked); the monitor's sweep does when wake_at passes or "
            "a wake was lost outside the park and wake statements. NULL: not parked "
            "on a wait."
        ),
    )
    wake_target: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The job (event, job) or DAG run (dag_run) a parked job waits on; NULL "
            "for a message wait (its own mailbox) and when not parked. No foreign "
            "key: retention may reap the target, and the wait then answers that."
        ),
    )
    wake_key: str | None = Field(
        default=None,
        description=(
            "A parked event wait's key, or a message wait's topic (NULL: any topic)."
        ),
    )
    wake_at: datetime | None = Field(
        default=None,
        description=(
            "When a parked wait times out: the monitor's sweep queues the job then "
            "and the wait answers its timeout (NULL: a wait with no timeout). "
            "Set with wake_on, cleared with it."
        ),
    )
    # SET NULL and not CASCADE, deliberately: dropping a DAG row must never
    # delete jobs. The direction that matters for retention is the other one --
    # deleting a job leaves this parent behind, which is why jorb_dag needs a
    # sweep of its own (see jorb_dag_retention_idx).
    dag_id: int | None = Field(
        default=None, foreign_key="jorb_dag", on_delete="SET NULL", related_name="jobs"
    )
    dag_node: str | None = Field(
        default=None,
        description=(
            "This job's node name in its declared DAG run (the name the run's spec "
            "and its edges know it by); NULL for every other job, an anonymous "
            "DAGBuilder run's included. A DAG run's job is released from 'waiting' "
            "only through its run's gate (jorb_release_dag), never by waitfor_job "
            "or waitfor_group."
        ),
    )
    # The DAG node's control flow. Each one is read by the run's gate
    # (jorb_dag_node_verdict, jorb_release_dag), so each is a column; every
    # one is NULL or FALSE on a job that is not a DAG node, and the enqueue
    # never writes them -- run construction sets them on the nodes that
    # declare them (dags.write_run_jobs), so the hot INSERT is unchanged.
    trigger_rule: TriggerRule | None = Field(
        default=None,
        description=(
            "When this DAG node may run, judged over its upstream nodes' outcomes "
            "(TriggerRule); NULL is all_finished. Evaluated by the run's gate "
            "(jorb_dag_node_verdict): ready, skipped (the rule can never be met, "
            "whatever a failed upstream's retry does), parked with upstream_failed "
            "(a retried upstream could still meet it), or still pending."
        ),
    )
    upstream_failed: bool = Field(
        default=False,
        description=(
            "This waiting DAG node's trigger rule cannot be met because an upstream "
            "dead-lettered, was cancelled or is itself upstream_failed: it stays "
            "parked in 'waiting', and its own downstream counts it as failed (so an "
            "all_done or one_failed node after it still runs). Set and cleared by "
            "the run's gate: retrying the upstream revives it."
        ),
    )
    branch: list[str] | None = Field(
        default=None,
        db_type="TEXT[]",
        description=(
            "The direct downstream nodes this FINISHED node chose (its task "
            "returned Branch(...)): every other direct downstream node counts it "
            "as skipped. NULL: it chose nothing, and every downstream counts its "
            "finish."
        ),
    )
    short_circuit: bool = Field(
        default=False,
        description=(
            "Declared on the node (some_job.node(short_circuit=True)): its task "
            "returns a bool, and False skips everything downstream of it "
            "(skips_downstream)."
        ),
    )
    skips_downstream: bool = Field(
        default=False,
        description=(
            "Every node downstream of this one is skipped, whatever its trigger "
            "rule: set on a short-circuit node that returned False, and on every "
            "node that skip reached, so it carries on down the graph."
        ),
    )
    map_over: str | None = Field(
        default=None,
        description=(
            "A MAPPED node (some_job.expand(arg=upstream)): the argument it expands "
            "over. When its upstream finishes, the run's gate inserts one child job "
            "per element of that upstream's list result (map_index), and the node "
            "finishes with their results in index order once they all have."
        ),
    )
    map_source: str | None = Field(
        default=None,
        description=(
            "A MAPPED node: the upstream node (its dag_node) whose list result it "
            "expands over -- the edge the run's gate reads that list through. Set "
            "exactly when map_over is."
        ),
    )
    map_index: int | None = Field(
        default=None,
        description=(
            "A mapped node's child: its element's index in the list it was "
            "expanded from (its dag_node is the mapped node's). NULL otherwise."
        ),
    )
    map_count: int | None = Field(
        default=None,
        description=(
            "A mapped node once expanded: how many children it was expanded into "
            "(each an upstream edge of it). NULL before its expansion and on every "
            "other job."
        ),
    )
    # A materialization run's nodes (hyperdjango.jobs.asset_runs): set by run
    # construction on the nodes that carry them, never by the enqueue, so the
    # hot INSERT is unchanged.
    asset_key: str | None = Field(
        default=None,
        description=(
            "The asset this job materializes (its asset:<key> materializer) or "
            "checks (an asset_check:<key>:<name> node). NULL for every other job."
        ),
    )
    asset_partition: str | None = Field(
        default=None,
        description=(
            "The asset partition it materializes or checks; NULL for an "
            "unpartitioned asset and every other job."
        ),
    )
    pending_key: str | None = Field(
        default=None,
        description=(
            "The CALLER's name for a piece of PENDING work, unique among QUEUED rows "
            "of one queue: a second enqueue of the same key while the first job is "
            "still queued is REFUSED (the duplicate raises; nothing about the "
            "existing job changes). THE KEY'S DUTY ENDS THE FIRST TIME THE ROW LEAVES"
            " 'queued', which is what jorb_pending_idx's predicate says and what "
            "makes the key RE-ARM: the moment a worker claims the collapsed job the "
            "next enqueue of the key is a legitimate new job -- tomorrow's \"send the "
            "09:00 digest\" is not a duplicate of today's. A claimed/running/finished "
            "row keeps the string as provenance and holds nothing. AND EVERY "
            "STATEMENT THAT PUTS THE ROW BACK INTO 'queued' CLEARS IT: retry, rerun, "
            "dead-letters retry, a job's own reschedule (Job.reschedule() and durable sleep(),"
            " which park the row in 'queued' for the nap), the monitor's timeout "
            "retry and its dead-worker and stuck-claim sweeps, and a waiter's wake "
            "(hyperdjango/jobs/db.py REQUEUE_CLEARS_KEYS and WAKE_CLEARS_KEYS). Otherwise a "
            "requeued row would re-enter the unique index it had already been "
            "released from, and where a later enqueue has opened a new window on that"
            " key the requeue itself raises -- inside a worker's failure handler, or "
            "in the middle of a batch statement whose OTHER rows then requeue nothing"
            " either. So a retried job is dedupe-anonymous: it runs, and a duplicate "
            "submitted meanwhile is its own job. NOT inherited by a fork "
            "(FORK_JOB_SQL lists its columns and this is not one). Contrast "
            "idempotency_key, whose index has no state predicate and which the row "
            "therefore holds for life."
        ),
    )
    idempotency_key: str | None = Field(
        default=None,
        description=(
            "The CALLER's name for a piece of work, unique across this table IN ANY "
            "STATE: enqueueing an identity that already exists returns the existing "
            "job instead of writing a second row. THE CONTRAST WITH pending_key IS "
            "THE WHOLE POINT, and the two indexes say it: jorb_pending_idx is unique"
            " only among QUEUED rows and per QUEUE, so a pending_key collapses "
            "duplicate submissions of work that has not started and then RE-ARMS the "
            'moment the job is claimed -- tomorrow\'s "send the 09:00 digest" is a '
            "legitimate second job. jorb_idempotency_idx has no state predicate and no "
            "queue column, so an idempotency_key is claimed by the row for its entire "
            "life, running and finished and dead-lettered alike, and never re-arms. "
            'RETENTION IS THE HORIZON, and it is the honest bound on "at most once": '
            "when the sweep reaps the terminal row (--retention-days) the key goes "
            "with it and the same identity enqueued afterwards creates a new job. A "
            "caller who needs uniqueness beyond the horizon scopes the key to a time "
            "it can name -- an order id, a date stamp, a ULID -- rather than "
            "expecting the platform to remember further back than it remembers "
            "anything else. NOT inherited by a fork (FORK_JOB_SQL lists its columns "
            "and this is not one: two live rows sharing an identity would make it "
            "mean nothing), and untouched by retry, rerun and dead-letters retry, which "
            "requeue the SAME row and so keep the identity they already had."
        ),
    )
    debounce_key: str | None = Field(
        default=None,
        description=(
            "The CALLER's name for a BURST of equivalent enqueues that should become "
            "ONE job, run once the burst stops. Every duplicate enqueue of the key "
            "updates the one queued row rather than writing another: run_at moves "
            "to now + the caller's quiet period and kwargs are REPLACED, so the "
            "collapsed job runs with the freshest arguments and last writer wins. THE"
            " DISTINCTION FROM THE OTHER TWO KEYS IS WHAT A DUPLICATE DOES, not what "
            "the index covers: a pending_key IGNORES duplicates (the second enqueue "
            "raises and nothing about the first job changes), an idempotency_key RETURNS"
            " the existing job untouched, and a debounce_key MOVES the job -- later, "
            "and with different arguments. So debounce is only for work whose latest "
            "arguments are the right ones; work that must run with the arguments it "
            "was first submitted with wants pending_key. THE KEY IS HELD WHILE THE "
            "ROW IS QUEUED AND HAS NEVER BEEN CLAIMED, which jorb_debounce_idx says "
            "and which means it is released at the CLAIM and never taken back: once a"
            " worker takes the collapsed job, the next enqueue of the key opens a NEW"
            " collapse window, and the two rows coexist (one running, one parked) "
            "with no conflict. A RETRY of the first coexists with the parked second "
            "for the same reason and one more: every statement that puts a row back "
            "into 'queued' NULLs this column and debounce_deadline_at with it "
            "(hyperdjango/jobs/db.py REQUEUE_CLEARS_KEYS), so a requeued row genuinely no "
            "longer holds the key it came in with, rather than merely being outside "
            "the index because attempts has moved. That matters for the row that was"
            " CANCELLED before any worker claimed it -- attempts is still 0, so "
            "without the NULLing its retry would carry the key straight back into the"
            " index and raise a unique violation against whatever window is open now,"
            " in a failure handler or in the middle of a bulk retry that then "
            "requeues nothing at all. A duplicate arriving after run_at has passed"
            " but BEFORE a worker claims the row still collapses onto it and pushes "
            "the wait out again -- the work has not started, so there is nothing to "
            "collapse it out of. NOT inherited by a fork (FORK_JOB_SQL lists its "
            "columns and this is not one). Set only by JobClient.debounce(), which "
            "owns the bounce-or-insert statement pair; combining it with idempotency_key"
            " or pending_key in one enqueue is refused, because their promises about"
            " a duplicate contradict each other."
        ),
    )
    debounce_deadline_at: datetime | None = Field(
        default=None,
        description=(
            "The ceiling a bounce may not push run_at past, written by the FIRST "
            "enqueue of a debounce_key as now + the caller's cap and never rewritten."
            " It exists because collapse without a bound is starvation: a key bounced"
            " faster than its own quiet period is deferred forever, and the job that "
            'was supposed to run "once the burst stops" never runs at all. Persisted '
            "rather than recomputed per call so that bounces from OTHER processes -- "
            "which know only their own cap, or none -- still respect the ceiling the "
            "first caller set. NULL means the caller accepted unbounded deferral, "
            "which is a legitimate choice for work that is worthless until the burst "
            "really does stop. Bounces clamp with LEAST, so once the deadline is "
            "reached run_at stops moving and the job becomes claimable while "
            "duplicates keep collapsing onto it."
        ),
    )
    lane: str | None = Field(
        default=None,
        description=(
            "The FAIR-SHARE LANE this job belongs to -- the caller's name for whose "
            "work it is (a tenant, a customer, an api key). Inert by itself: it is a "
            "label like uid or tags until the job's queue sets "
            "jorb_queue.lane_limits, and on every other queue the claim path "
            "never reads it. On a queue that DOES set it, the queue's max_active_jobs"
            " and rate_limit are counted per DISTINCT VALUE of this column instead of"
            " per queue, so one lane saturating its own share cannot starve the rest."
            " THE NULL LANE IS A LANE, and this is the rule the design exists to "
            "protect: jobs that carry no lane form ONE lane among the "
            "others, capped and admitted exactly like a named one. They are never "
            "hidden from the claim and never refused for being unlabelled -- a scheme"
            " that silently blackholes the work nobody remembered to label is a worse"
            " failure than the starvation it was meant to fix. INHERITED BY A FORK, "
            "unlike the three dedupe keys: this describes whose work it is, not which"
            " piece of work it is, so a fork of a tenant's job is still that tenant's"
            " job (the same reasoning that carries uid and tags across). Kept through"
            " retry, rerun and dead-letters retry, which requeue the same row. Bounded at "
            "enqueue (enqueue_rules.MAX_KEY_LENGTH) because it is a grouping key read"
            " inside the serialised claim section, not a payload."
        ),
    )
    owner: str | None = Field(
        default=None,
        description=(
            "WHOSE pending work this job counts against: the caller's key (a user, "
            "an organization, an api key -- any name the caller chooses), NULL for "
            "none. Inert on a queue without jorb_queue.max_pending_per_owner. On a "
            "queue with it, an enqueue naming an owner counts that owner's LIVE jobs "
            "on the queue (queued, claimed, running, waiting) under a "
            "transaction-scoped advisory lock keyed by (queue, owner) and is refused "
            "past the limit without writing the row (jorb_admit_owners, called by "
            "every client enqueue that carries an owner). Kept by retry, rerun and "
            "dead-letters retry, which requeue the same row, and inherited by a fork: like "
            "lane it says whose work this is. Those operator verbs are not "
            "refused by the limit -- it is an admission at enqueue -- but the work "
            "they revive counts against the owner from then on. Bounded at enqueue "
            "(enqueue_rules.MAX_KEY_LENGTH); jorb_owner_live_idx serves the count."
        ),
    )
    schedule_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The jorb_schedule row that fired this job, NULL for every job enqueued "
            "directly. This is the SOLE source of that fact -- it used to live in "
            "admin_data->>'schedule_id', which no index could serve, so the "
            "scheduler's max_active_runs check scanned the whole job table on "
            "every firing. Deliberately NOT a foreign key: jobs outlive the schedules"
            " that made them (deleting a schedule must not delete or rewrite its "
            "history), and a REFERENCES here would need an index over EVERY "
            "schedule-created job to serve the cascade, undoing the point of the "
            "partial index below."
        ),
    )
    scheduled_at: datetime | None = Field(
        default=None,
        description=(
            "The tick of its schedule this job was fired for: the instant the "
            "schedule was due (before any jitter moved run_at), NULL for every "
            "job enqueued directly. With schedule_id it says which firing made "
            "the job; the schedule's name is its row's (jorb_schedule), never "
            "copied here."
        ),
    )
    interval_start: datetime | None = Field(
        default=None,
        description=(
            "For a job a schedule fired, the start of the data interval its tick "
            "closes: the schedule's previous tick (scheduled_at is the end). What "
            "the job reads as Job.run.interval_start; NULL for every job enqueued "
            "directly. A DAG run's jobs read their run's interval instead."
        ),
    )
    forked_from: int | None = Field(
        default=None,
        foreign_key="jorb",
        on_delete="SET NULL",
        related_name="forks",
        description=(
            "The job this one was forked from: a fork is a NEW row that re-executes "
            "an existing job's work from step N, with steps 1..N-1 copied in as "
            "checkpoints. Retry and re-run keep ONE row; a fork does not, which is "
            "the whole point -- the source is never touched, so a fork of a running "
            "job is safe and a fork of a finished one does not disturb its result. "
            "fork_from_step and fork_steps_copied record which N, and how many rows "
            "were copied. ON"
            " DELETE SET NULL because LINEAGE IS BEST-EFFORT AUDIT, NOT A DEPENDENCY:"
            " retention reaps terminal jobs on its own schedule and the source is "
            "usually older than the fork, so a fork must outlive the row it came from"
            " rather than be deleted with it (ON DELETE CASCADE) or pin it forever "
            '(RESTRICT). A NULL here therefore means "no source, or the source has '
            "aged out\", and the fork's own history row -- written at insert, before "
            "anything could be reaped -- keeps the source id and step regardless."
        ),
    )
    fork_from_step: int | None = Field(
        default=None,
        description=(
            "For a fork, the 1-based step it executes first (steps before it were "
            "copied in as checkpoints); NULL for every row that is not a fork. "
            "Written once by FORK_JOB_SQL and never rewritten, so unlike "
            "forked_from it survives the source being reaped. Set together with "
            "fork_steps_copied (jorb_fork_origin_pair)."
        ),
    )
    fork_steps_copied: int | None = Field(
        default=None,
        description=(
            "For a fork, how many checkpoint rows were copied from the source -- "
            "the fact the worker reads to load checkpoints on a fork's FIRST "
            "attempt, which an enqueued job provably has none of. NULL for every "
            "row that is not a fork."
        ),
    )
    # The tenant the job runs inside, as hyperdjango.tenantref.TenantColumns
    # spells it: the worker runs the job in TenantColumns.stored(...).ref().
    tenant_kind: TenantKind | None = Field(
        default=None,
        description=(
            "WHAT the tenant id names (a hyperdjango.tenantref.TenantKind value), "
            "written at enqueue from the enqueuing context or tenant=; NULL "
            "for a job that runs in no tenant. NULL exactly when tenant_id is "
            "(jorb_tenant_pair). Inherited by a fork; kept by retry and rerun."
        ),
    )
    tenant_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The id of the tenant the job runs inside, in the id space tenant_kind "
            "names; NULL for an unscoped job."
        ),
    )
    tenant_hierarchy: list[int] = Field(
        default_factory=list,
        db_type="BIGINT[]",
        db_default=DatabaseDefault("'{}'"),
        description=(
            "The tenant's ancestor chain (TenantRef.hierarchy); empty when it has "
            "none and for an unscoped job."
        ),
    )
    tenant_slug: str = Field(
        default="",
        description=(
            "The name the enqueuing request used to reach the tenant "
            "(TenantRef.slug), a label only; empty when there was none."
        ),
    )
    trace: str | None = Field(
        default=None,
        description=(
            "The enqueuing span's W3C traceparent: the worker runs the job's span "
            "as its child. NULL when the enqueue ran under no trace."
        ),
    )
    idempotent: bool = Field(
        default=True,
        description=(
            "FALSE once an attempt of a job whose class declares "
            "Job.idempotent = False has started running (pj.STMTS"
            "['run-not-idempotent']). The monitor never sees the class, and reads "
            "this to DEAD-LETTER a lost or timed-out running attempt instead of "
            "requeueing it: the lost attempt may already have done its work."
        ),
    )
    save_result: bool = Field(
        default=True,
        description=(
            "FALSE when the enqueue opted out of storing the job's return value "
            "(save_result=False): the worker writes NULL to result instead."
        ),
    )
    use_result_from: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The job whose stored result the worker injects as the "
            "`upstream_result` kwarg when this one runs (run-time result passing);"
            " NULL for every other job. A dependency like waitfor_job, without a "
            "foreign key for the same reason: the retention sweep refuses to reap "
            "an upstream while a LIVE reader names it (jorb_use_result_from_idx)."
        ),
    )
    # The five retry options (retry_strategies.RETRY_OPTIONS). Each is NULL
    # when the enqueue -- or the DAG node, or its DAG's node_defaults -- named
    # none: then the job class's declared setting decides, else the worker's
    # --max-attempts / the engine default (retry_strategies
    # .resolve_retry_columns). The worker resolves them when it claims the
    # row, whatever wrote it, and stamps the result here as the attempt
    # starts (pj.STMTS["run-stamp-retry"]), so the monitor -- which never sees the class
    # -- retries a timed-out or lost attempt under the same policy. A NULL is
    # therefore "not named, not yet run"; a row that has run carries the
    # policy it ran under.
    retry_strategy: RetryStrategy | None = Field(
        default=None,
        description=(
            "The backoff a failed attempt waits before the retry "
            "(hyperdjango.jobs.retry_strategies). NULL until the job first runs "
            "when its enqueue named none: the job class's, else exponential."
        ),
    )
    max_attempts: int | None = Field(
        default=None,
        description=(
            "Attempts before the job dead-letters. NULL until the job first runs "
            "when its enqueue named none: the job class's, else the worker's "
            "--max-attempts."
        ),
    )
    # Seconds as DOUBLE PRECISION, not whole seconds and not an interval: the
    # strategies are arithmetic on seconds (initial x backoff^n, capped), the
    # enqueue takes them as a float like run_in_seconds, and a sub-second first retry
    # (a 50 ms poll of a local service) is a real policy. An INTEGER column
    # converts in place (a widening: every integer is the same double).
    retry_delay_seconds: float | None = Field(
        default=None,
        description=(
            "Seconds (fractional) the first retry waits; the strategy grows it "
            "from there. NULL until the job first runs when its enqueue named "
            "none: the job class's, else 1."
        ),
    )
    max_retry_delay_seconds: float | None = Field(
        default=None,
        description=(
            "The ceiling, in seconds (fractional), on any one retry's wait. NULL "
            "until the job first runs when its enqueue named none: the job "
            "class's, else 3600."
        ),
    )
    retry_backoff: float | None = Field(
        default=None,
        description=(
            "The exponential strategy's multiplier: retry n waits retry_delay_seconds"
            " x retry_backoff^(n-1). At least 1 (below it the waits would shrink); "
            "the other strategies do not read it. NULL until the job first runs "
            "when its enqueue named none: the job class's, else 2."
        ),
    )
    # Seconds as DOUBLE PRECISION, like the retry delays: a sub-second deadline
    # is a real one (the in-process task queue takes the same option with the
    # same meaning, enqueue_rules.check_timeout_seconds), and the worker stamps
    # it as an interval with microsecond resolution. The INTEGER column it was
    # converts in place (a widening).
    timeout_seconds: float | None = Field(
        default=None,
        description=(
            "This job's deadline in seconds (fractional, above 0), set at enqueue. NULL means "
            "the job class's `timeout_seconds` attribute (None there: no deadline), else "
            "the worker's --default-timeout-seconds."
        ),
    )
    on_timeout: OnTimeout = Field(
        default=OnTimeout.RETRY,
        description=(
            "What a blown deadline means, whichever deadline binds: 'retry' "
            "spends the retry budget, 'fail' dead-letters on the first one."
        ),
    )
    attempts: int = 0
    error_count: int = 0
    error_message: str | None = None
    error_backtrace: str | None = None
    run_epoch: int = Field(
        default=0,
        description=(
            "Fencing token, NOT an attempt counter (that is attempts). Advances "
            "whenever the job enters an attempt (claim) or leaves one (finish, crash,"
            " cancel, retry, requeue, reschedule), so an execution the row has moved "
            "past may not write results, checkpoints, events, or mailbox messages."
        ),
    )
    cancel_requested: bool = False
    awaited: bool = Field(
        default=False,
        description=(
            "Someone has waited on this job (wait_for_result/get_event). Set by the "
            "waiter BEFORE it looks at the state, and never cleared: it is the demand"
            " signal that switches the jorb_done and jorb_event notifications on for "
            "this job, and it costs one HOT update per job that is ever awaited."
        ),
    )
    circuit_guarded: bool = Field(
        default=False,
        description=(
            "This attempt was admitted by the circuit-aware claim: its queue had "
            "jorb_queue.circuit_failure_threshold set when jorb_claim took it, so "
            "its outcome is counted in jorb_circuit (jorb_circuit_outcome). The "
            "outcome trigger's WHEN reads it, so a job on a queue without a "
            "breaker -- every queue, by default -- never calls the function at all, "
            "and the claim that admits it is byte-identical to the one it always "
            "ran. Written only by that claim."
        ),
    )
    worker_id: int | None = Field(default=None, db_type="BIGINT")
    worker_pid: int | None = None
    worker_host: str | None = None
    run_at: datetime = Field(default="now()")
    claimed_at: datetime | None = Field(
        default=None,
        description=(
            "When this attempt was admitted by a worker. Rate limits count "
            "admissions, not execution starts: started_at is written after the claim "
            "commits, so counting it lets a claim miss the claim before it."
        ),
    )
    started_at: datetime | None = None
    finished_at: datetime | None = None
    timeout_at: datetime | None = None

    class Meta:
        table = "jorb"
        comment = (
            "Jobs. One row per job for its whole life; retries re-queue the same row."
        )
        # Autovacuum, tuned for this table's write pattern rather than left at
        # the server defaults. A job costs ~4 row versions (insert, claim, run,
        # terminal), so a busy install produces dead tuples in the millions per
        # hour. The default scale factor of 0.2 means "wait until 20% of the
        # table is garbage", which on a large jorb is both far too late and then
        # far too much work at once; the claim index bloats in the meantime.
        #
        # fillfactor leaves room on each page for an updated row version to
        # live beside its original, which is what allows a HOT update -- an
        # update that does not have to touch every index. That is why
        # `updated_at` is not indexed.
        storage = TableStorage(
            fillfactor=85,
            autovacuum_vacuum_threshold=1000,
            autovacuum_vacuum_scale_factor=0.02,
            autovacuum_analyze_scale_factor=0.02,
            autovacuum_vacuum_cost_limit=2000,
        )
        indexes = [
            # the poll/claim path
            Index(
                name="jorb_claim_idx",
                fields=("queue", "priority", "run_at"),
                where="state = 'queued'",
            ),
            # An asset partition's materialization in flight (automation never
            # starts a second; the catalog shows it): partial on asset_key, so
            # a job that materializes nothing writes no entry.
            Index(
                name="jorb_asset_live_idx",
                fields=("asset_key", "asset_partition"),
                where=f"asset_key IS NOT NULL AND {_LIVE}",
            ),
            # rate limiting counts recent admissions per queue
            Index(
                name="jorb_claimed_at_idx",
                fields=("queue", "claimed_at"),
                where="claimed_at IS NOT NULL",
            ),
            # duration/throughput reporting
            Index(
                name="jorb_started_idx",
                fields=("queue", "started_at"),
                where="started_at IS NOT NULL",
            ),
            # reaper scans
            Index(
                name="jorb_inflight_idx",
                fields=("state", "updated_at"),
                where=_IN_FLIGHT,
            ),
            # the per-lane concurrency count on a lane-limited queue (see jorb_claim).
            # It runs INSIDE the per-queue advisory lock, which is the most expensive
            # place in the system for a query to be slow, and it needs a column
            # jorb_inflight_idx does not carry -- so without this it would read every
            # in-flight row in the FLEET and heap-fetch each one to find out whose queue
            # and whose lane it is. Here the whole group-by is an index-only scan over
            # one queue's in-flight rows.
            #
            # THE CHEAPEST INDEX IN THE SCHEMA TO KEEP, and the predicate is why: it
            # holds only claimed/running rows, so it is bounded by work in flight (the
            # fleet's size) rather than by the table, and enqueue -- the hot write --
            # never touches it at all, because a queued row is not in it. The two
            # transitions that are, claim and finish, already write jorb_inflight_idx
            # and jorb_claim_idx and are already non-HOT for having `state` as a
            # predicate column, so this adds one index entry to each and no new class of
            # work. Not partial on `lane IS NOT NULL`: the NULL lane is a lane
            # (see the COMMENT on jorb.lane) and its count has to come from the
            # same scan as everyone else's.
            Index(
                name="jorb_lane_inflight_idx",
                fields=("queue", "lane"),
                where=_IN_FLIGHT,
            ),
            # the per-owner pending count (jorb_admit_owners, pending_for_owner): one
            # owner's live jobs on one queue, counted inside the (queue, owner) advisory
            # lock every enqueue for that owner waits on -- so it is an index-only count
            # bounded by that owner's live work, never by the queue. PARTIAL ON
            # `owner IS NOT NULL` for the bargain jorb_app_version_idx makes: an
            # enqueue that names no owner -- every enqueue by default -- writes no entry
            # here, and the entry leaves with the row's last live state.
            Index(
                name="jorb_owner_live_idx",
                fields=("queue", "owner"),
                where=f"owner IS NOT NULL AND {_LIVE}",
            ),
            # "is any runnable job on this queue pinned to a version nobody runs?" -- the
            # question doctor's unclaimable sweep, `jobs why` and every idle worker's
            # once-a-minute hidden-work log all ask (see jorb.app_version). It is the
            # INVERSE of what the claim asks: the claim filters app_version on rows
            # jorb_claim_idx has already handed it and needs no index, while these three
            # start from "the versioned rows" and would otherwise walk the queue's whole
            # runnable slice, heap-fetching every row, to find out there are none.
            #
            # PARTIAL ON `app_version IS NOT NULL`, which is what makes it free for
            # everyone not using the feature: an unversioned enqueue -- every enqueue, by
            # default -- adds NO entry here, so the index is physically empty in a
            # deployment that never stamps a job and the hot write never touches it. A
            # deployment that does stamp gets one entry per PINNED queued row, dropped
            # again at the claim (the row leaves 'queued'), so it is bounded by the
            # pinned backlog and never by the table.
            Index(
                name="jorb_app_version_idx",
                fields=("queue", "app_version"),
                where="state = 'queued' AND app_version IS NOT NULL",
            ),
            # "is any runnable job on this queue asking for a capability nobody
            # advertises?" -- the capability twin of the index above, and it exists for
            # the same reason in a louder register: the sweep that asks it
            # (AdminAPI.unclaimable_jobs) is ALSO the /metrics gauge
            # hyperdjango_jobs_unclaimable, so it runs on the scrape timer rather than only
            # when an operator types `doctor`. Without this the capability arm had no
            # index for its predicate and walked the queue's whole claimable slice,
            # heap-fetching every row, to report the healthy answer of zero -- measured
            # at 300k rows read per scrape, growing with the backlog forever. The claim
            # itself still needs no index here: it filters `capability = ANY($2)` on rows
            # jorb_claim_idx has already handed it. This is the INVERSE question.
            #
            # SAME PARTIAL BARGAIN as jorb_app_version_idx: `capability IS NOT NULL`
            # means an ordinary enqueue -- almost every enqueue -- writes no entry, so
            # the index is physically empty on an install that never sets a capability,
            # and `state = 'queued'` drops the entry again at the claim, so it is bounded
            # by the capability-bearing BACKLOG and never by the table. Keyed
            # (queue, priority, run_at) rather than (queue, capability) because that is
            # jorb_claim_idx's key restricted to these rows: it is the arm's own
            # ORDER BY, so the LIMIT stops the scan early instead of sorting the queue's
            # capability rows to take five of them.
            Index(
                name="jorb_capability_idx",
                fields=("queue", "priority", "run_at"),
                where="state = 'queued' AND capability IS NOT NULL",
            ),
            # retention: the sweep asks "which terminal jobs aged out?" every cycle, and
            # once it has caught up the honest answer is usually "none". Without this it
            # reads the whole terminal backlog to say so -- measured at 300k rows that is
            # already a full scan, and a busy install keeps orders of magnitude more.
            # Indexed on the expression the sweep actually filters by.
            Index(
                name="jorb_retention_idx",
                expressions=("COALESCE(finished_at, updated_at)",),
                where=_TERMINAL,
            ),
            # checkpoint retention is a SEPARATE, shorter window and a NARROWER state
            # set: only 'finished' jobs have their checkpoints reaped early, because
            # 'dead_lettered'/'cancelled' are retryable and a retry resumes from checkpoints.
            # A dedicated partial index keeps that sweep from walking past (and
            # discarding) the dead-lettered/cancelled terminal rows the all-terminal index
            # above would hand it -- on a crash-heavy install that discard is otherwise
            # proportional to the terminal backlog.
            Index(
                name="jorb_finished_retention_idx",
                expressions=("COALESCE(finished_at, updated_at)",),
                where="state = 'finished'",
            ),
            # reporting windows. Deliberately on `created_at` and NOT on `updated_at`:
            # `updated_at` is rewritten by every state change, so indexing it would add an
            # index write to each of the ~4 updates per job AND block HOT updates on the
            # hottest table in the system -- paying in permanent bloat for a read that
            # happens on a scrape interval. `created_at` is written once.
            Index(name="jorb_created_at_idx", fields=("created_at",)),
            Index(
                name="jorb_timeout_idx",
                fields=("timeout_at",),
                where="state = 'running' AND timeout_at IS NOT NULL",
            ),
            # dependency wakeups -- AND the retention refusal, which is why the predicate
            # is every LIVE state and not just 'waiting'.
            #
            # The wakes only ever look at waiting rows, so 'waiting' alone would serve
            # them. The retention sweep asks the other question: "is any UNFINISHED job
            # still pointing at this one?", and a dependent that has already been woken
            # (queued, claimed, running) is just as unfinished as one still parked -- a
            # job reading `upstream_result` from a row retention deleted while it sat in
            # the queue fails on claim with a LookupError it can never retry past. One
            # index serves both questions: `state = 'waiting'` implies this predicate, so
            # the wakes still ride it.
            #
            # `IS NOT NULL` IS LOAD-BEARING, not tidiness. A btree indexes NULLs, and
            # almost no job declares a dependency -- so without it, widening the state set
            # from 'waiting' to every live state puts an entry for EVERY queued, claimed
            # and running row in the system into an index about dependencies. That is
            # write amplification on the hottest table (the argument the run_group and uid
            # indexes below make), and it is also read amplification: the arms of
            # db.QUEUE_STATS_SQL are matched to partial indexes, and a dependency index
            # holding every live row is one the planner will happily pick for "count the
            # waiting jobs" and then discard the whole live table through.
            #
            # Bounded by LIVE dependencies twice over, then: a terminal row leaves the
            # index and a job with no dependency never enters it.
            Index(
                name="jorb_waitfor_job_idx",
                fields=("waitfor_job",),
                where=f"waitfor_job IS NOT NULL AND {_LIVE}",
            ),
            Index(
                name="jorb_waitfor_group_idx",
                fields=("waitfor_group",),
                where=f"waitfor_group IS NOT NULL AND {_LIVE}",
            ),
            # "how many jobs are parked on this queue?" -- one arm of db.QUEUE_STATS_SQL,
            # which every dashboard timer and `hyper jobs queues stats` runs.
            #
            # It used to be answered by whichever of the two indexes above the planner
            # picked, because their predicate was `state = 'waiting'` and nothing else --
            # an accident of their shape rather than a decision, and one that broke the
            # moment those indexes started saying what they are actually about. This is
            # the arm's own index: the queue it groups by, over the parked rows it counts,
            # and nothing else. Tiny, because parked work is bounded by the dependencies
            # in flight -- and untouched by an ordinary enqueue, which is never 'waiting'.
            Index(
                name="jorb_waiting_idx", fields=("queue",), where="state = 'waiting'"
            ),
            # The THIRD way one job depends on another: `use_result_from`, and the
            # worker reads the upstream's stored `result` at execution time
            # (pj.STMTS['get-result']). Deleting that upstream is exactly as destructive
            # as deleting a waitfor target -- more so, because the reader is not parked
            # where an operator can see it waiting; it is queued, and it fails on claim.
            # The retention sweep's refusal probes this index, the way it probes the two
            # waitfor indexes above.
            #
            # Doubly partial (the column is set, and the row is live), so an ordinary
            # enqueue -- which reads no upstream result -- writes nothing here.
            Index(
                name="jorb_use_result_from_idx",
                fields=("use_result_from",),
                where=f"use_result_from IS NOT NULL AND {_LIVE}",
            ),
            # Partial like their neighbours, and for the same reason: run_group and uid
            # are NULL on the overwhelming majority of jobs (only grouped work and
            # multi-tenant callers set them), but a plain btree indexes NULLs too. That
            # means an index entry written on every insert and maintained by every
            # vacuum, for rows the index can never usefully answer a question about --
            # pure write amplification on the hottest table in the system.
            Index(
                name="jorb_run_group_idx",
                fields=("run_group",),
                where="run_group IS NOT NULL",
            ),
            # The group-wake gate ("is any member still unfinished?") runs on the
            # completion path of EVERY grouped job. Its NOT EXISTS probe wants one
            # unfinished witness; over jorb_run_group_idx it walks past finished members
            # to find one, an O(members) tail exactly when the group nears completion.
            # This index holds only the unfinished members, so the probe is O(1) at any
            # group size -- and it SHRINKS to empty as groups finish, so its steady-state
            # write cost is bounded by grouped work in flight, not by group history.
            Index(
                name="jorb_group_unfinished_idx",
                fields=("run_group",),
                where="run_group IS NOT NULL AND state != 'finished'",
            ),
            Index(name="jorb_uid_idx", fields=("uid",), where="uid IS NOT NULL"),
            # Fork lineage, partial for the same reason as the two above: almost no job
            # is a fork, so the predicate keeps every ordinary enqueue out of the index.
            #
            # The reader that MAKES this index mandatory is not a query anybody writes.
            # `forked_from REFERENCES jorb ON DELETE SET NULL` means PostgreSQL runs
            # `UPDATE jorb SET forked_from = NULL WHERE forked_from = <id>` for EVERY row
            # deleted from this table -- and retention deletes in batches of thousands,
            # forever. Unindexed that is a sequential scan of the largest table in the
            # system per reaped job, i.e. the retention sweep silently becoming O(rows
            # deleted x table size). The referential-integrity query is `forked_from =
            # $1`, a strict clause, which implies `forked_from IS NOT NULL` and so may
            # use this partial index.
            #
            # THE COST OF PARTIAL, which every reader of a partial index pays attention
            # to: a query may use one only when its own clauses IMPLY the predicate, and
            # PostgreSQL proves that syntactically. Here the implication is true rather
            # than arranged, and it is paid: pyjobby_tests/test_scale_plans.py asserts
            # the delete path is an index scan at scale, not a seq scan.
            #
            # It also answers the lineage question in the other direction -- "what was
            # forked from this job?", which `hyper jobs jobs inspect` asks about the source.
            Index(
                name="jorb_forked_from_idx",
                fields=("forked_from",),
                where="forked_from IS NOT NULL",
            ),
            Index(name="jorb_dag_idx", fields=("dag_id",), where="dag_id IS NOT NULL"),
            # A run's gate walks its WAITING jobs (jorb_release_dag), and the
            # monitor's level sweep looks for waiting DAG jobs across runs: both
            # are bounded by what is parked, never by the run's finished history.
            Index(
                name="jorb_dag_waiting_idx",
                fields=("dag_id", "id"),
                where="state = 'waiting' AND dag_id IS NOT NULL",
            ),
            # A parked wait's writer finds it here, in its own transaction
            # (jorb_wake_parked): an event's publisher by (event, its id), a job
            # reaching a terminal state by (job, its id), a run reaching its
            # outcome by (dag_run, its id). A message wait is found by the
            # mailbox row's destination, the primary key. Partial on parked
            # rows: an ordinary job never enters it, and a wake leaves it.
            Index(
                name="jorb_parked_idx",
                fields=("wake_on", "wake_target"),
                where="state = 'waiting' AND wake_on IS NOT NULL",
            ),
            # The monitor's level sweep: parked waits whose timeout passed (and
            # every parked row, for an edge that was missed) -- bounded by what
            # is parked, never by the table.
            Index(
                name="jorb_parked_due_idx",
                fields=("wake_at",),
                where="state = 'waiting' AND wake_on IS NOT NULL",
            ),
            # The scheduler's max_active_runs check: "how many of MY jobs are still
            # in flight?", asked once per firing of every schedule. Partial on BOTH
            # clauses, and each one is doing separate work.
            #
            #   schedule_id IS NOT NULL keeps the overwhelming majority of jobs -- every
            #   one a client enqueued -- out of the index entirely, so the hot enqueue
            #   path evaluates a null check and writes nothing. Same trade as
            #   jorb_run_group_idx and jorb_uid_idx above, and measured
            #   the same way: 27,941 vs 28,010 jobs/s across nine INTERLEAVED
            #   `hyper jobs bench enqueue --concurrency 16 --repeat 3` pairs, which is no
            #   difference at all against a within-run spread of 10-33%
            #   (docs/RECURRING_SCHEDULER.md#performance carries the numbers, and
            #   pyjobby_tests/test_scale_plans.py asserts the index does not grow by one page
            #   when 20,000 client-enqueued jobs are inserted).
            #
            #   state IN (...) is what stops this becoming the very problem it fixes. A
            #   schedule accumulates jobs forever -- a minutely one writes ~525k a year --
            #   so an index on schedule_id alone would hand the check every job the
            #   schedule has EVER created and make it discard the terminal ones. That
            #   costs a scan and passes a no-seq-scan check, which is exactly the failure
            #   pyjobby_tests/utils/plans.rows_removed_by_filter exists to catch. Restricted to
            #   the live states the index holds only in-flight work, which the limit
            #   itself bounds: the check's cost tracks the schedule's own concurrency and
            #   not the age of the install.
            #
            # state is already a predicate column of jorb_claim_idx, jorb_inflight_idx
            # and jorb_retention_idx, so the transitions that move a row in and out of
            # this index were non-HOT before it existed and remain exactly as non-HOT.
            #
            # THE COST OF PARTIAL is the same one jorb_forked_from_idx documents: a query may
            # use this index only when its own clauses syntactically IMPLY the predicate,
            # so the concurrency check must spell out the same state list. It does
            # (hyperdjango/jobs/scheduler.py, ScheduleSafetyManager.check_concurrency), and
            # pyjobby_tests/test_scale_plans.py fails if that stops being true.
            Index(
                name="jorb_schedule_id_idx",
                fields=("schedule_id",),
                where=f"schedule_id IS NOT NULL AND {_LIVE}",
            ),
            # idempotent enqueue
            Index(
                name="jorb_pending_idx",
                fields=("pending_key", "queue"),
                unique=True,
                where="state = 'queued' AND pending_key IS NOT NULL",
            ),
            # at-most-once identity. Read this one directly against the line above: the
            # two differ in exactly the places that decide what each key PROMISES.
            #
            #   No `state = 'queued'`. The deadline index holds only queued rows, so a
            #   pending_key is released the instant a worker claims the job and the
            #   next enqueue of it is a new job -- collapse-then-re-arm, which is what
            #   "one pending digest at a time" wants. This index holds EVERY row with a
            #   key, so the identity is held by running, finished and dead-lettered jobs too
            #   and no second row can ever exist while the first one does.
            #
            #   No `queue`. A pending_key is scoped per queue because it is about the
            #   pending work in that queue; an identity names the WORK, and the same
            #   work routed to another queue is still the same work.
            #
            # Partial for the reason every partial index here is: idempotency_key is NULL
            # on the overwhelming majority of jobs, and an unconditional unique index
            # would write an entry for each of them -- write amplification on the
            # hottest table in the system, on the enqueue path, for rows it could never
            # answer a question about. Unique partial indexes are also what ON CONFLICT
            # infers against, and inference requires the predicate to be RESTATED in the
            # statement (`ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL`);
            # hyperdjango/jobs/client.py ENQUEUE_IDENTIFIED_SQL is the one place that does.
            #
            # THE LIFETIME OF AN ENTRY IS THE LIFETIME OF THE ROW, so retention bounds
            # the guarantee (see the COMMENT on the column). Nothing else frees a key:
            # retry, rerun and dead-letters retry all requeue the same row.
            Index(
                name="jorb_idempotency_idx",
                fields=("idempotency_key",),
                unique=True,
                where="idempotency_key IS NOT NULL",
            ),
            # quiet-period collapse. Read this one against the two above as well: all
            # three are partial unique indexes over a caller-chosen key, and the shape
            # of each is the promise it makes.
            #
            #   `state = 'queued' AND attempts = 0` -- "queued, and never claimed",
            #   which is exactly "the collapse window is still open". Not
            #   `run_at > now()`, although "parked" is what a debounced row usually
            #   is: an index predicate must be IMMUTABLE, so the clock cannot appear in
            #   one -- and it should not, since the question is "has this work
            #   started?", and between run_at passing and a worker claiming the row
            #   it has not.
            #
            #   RUN_COUNT IS WHAT MAKES THE RELEASE PERMANENT, and it is not
            #   decoration. jorb_claim increments attempts, so it is 0 on exactly
            #   those rows no worker has ever admitted. Without it, a row that was
            #   claimed, failed and was RETRIED would come back to 'queued' still
            #   holding the key -- and if a burst had opened a new window in the
            #   meantime, that retry UPDATE (hyperdjango/jobs/pj.py STMTS["retry"], and every
            #   other requeue path: the monitor's dead-worker sweep, `jobs retry`)
            #   would violate this index inside a worker's failure handler, leaving a
            #   job that can never be retried. With it, the key is released at the
            #   FIRST claim and can never be taken back, which is what "released at the
            #   claim" has to mean for a row that lives on.
            #
            #   IT IS NOT SUFFICIENT ON ITS OWN, and that is why the requeue statements
            #   NULL this column as well (hyperdjango/jobs/db.py REQUEUE_CLEARS_KEYS). attempts
            #   only covers rows some worker admitted; a debounced row CANCELLED while
            #   still parked has attempts 0, so its retry is exactly the UPDATE
            #   described above and did violate this index -- taking a bulk `jobs retry`
            #   down with it for every unrelated job in the batch. The two together make
            #   the rule unconditional: leaving 'queued' ends the key, and nothing puts
            #   the key back. The row keeps the key as provenance until such a statement
            #   clears it -- `jobs inspect` names the window a finished job came out of --
            #   and holds nothing.
            #
            #   No `queue` column, unlike jorb_pending_idx. A debounce_key names a
            #   burst of events in the application ("cart 991 changed"), and the same
            #   burst routed to another queue is still one burst.
            #
            # WHAT MAKES IT DIFFERENT FROM ITS TWO NEIGHBOURS IS NOT THE PREDICATE, it
            # is what a duplicate enqueue DOES: pending_key raises and leaves the job
            # alone, idempotency_key hands back the job untouched, and a debounce_key
            # UPDATES the job -- pushing run_at out and replacing kwargs. The column
            # COMMENT spells that out; the index only guarantees there is one row to
            # update.
            #
            # Partial for the reason every partial index here is: debounce_key is NULL
            # on the overwhelming majority of jobs. And as with jorb_idempotency_idx, ON
            # CONFLICT inference requires the predicate RESTATED in the statement;
            # hyperdjango/jobs/client.py ENQUEUE_DEBOUNCED_SQL is the one place that does, and
            # DEBOUNCE_BOUNCE_SQL restates it again for a different reason (its own
            # EvalPlanQual recheck).
            Index(
                name="jorb_debounce_idx",
                fields=("debounce_key",),
                unique=True,
                where="debounce_key IS NOT NULL AND state = 'queued' AND attempts = 0",
            ),
        ]
        constraints = [
            # A tenant is a kind AND an id or neither: an id with no kind names a
            # row in no known table, and a kind with no id names no row at all.
            # TenantColumns.ref refuses either on the way back; this refuses the
            # write, whichever writer made it.
            Check(
                "jorb_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
            # A fork's origin is the step it starts at AND how many checkpoints
            # came with it, written together by FORK_JOB_SQL; one without the
            # other is a row the worker cannot load checkpoints for correctly.
            Check(
                "jorb_fork_origin_pair",
                Q(fork_from_step__isnull=True, fork_steps_copied__isnull=True)
                | Q(fork_from_step__isnull=False, fork_steps_copied__isnull=False),
            ),
            # The retry policy the enqueue refuses by name (retry_strategies
            # .check_retry_policy), held for every other writer too: a negative
            # wait, or a backoff that shrinks the waits, is no policy at all.
            Check(
                "jorb_retry_delays_nonneg",
                Q(retry_delay_seconds__gte=0) & Q(max_retry_delay_seconds__gte=0),
            ),
            Check("jorb_retry_backoff_at_least_one", Q(retry_backoff__gte=1)),
            # A mapped node's children are indexed from 0, and it has at least
            # none of them; a child is never itself a mapped node.
            Check("jorb_map_index_nonneg", Q(map_index__gte=0)),
            Check("jorb_map_count_nonneg", Q(map_count__gte=0)),
            Check(
                "jorb_map_child_not_mapped",
                Q(map_index__isnull=True) | Q(map_over__isnull=True),
            ),
            # A mapped node names the argument it expands and the upstream it
            # expands over together.
            Check(
                "jorb_map_source_pair",
                Q(map_over__isnull=True, map_source__isnull=True)
                | Q(map_over__isnull=False, map_source__isnull=False),
            ),
            # A parked wait names what it waits on: a message wait its own
            # mailbox (no target), an event wait its publisher and key, a job or
            # run wait its target (wake_at its timeout, NULL for none). A row
            # not parked carries none of them.
            Check(
                "jorb_wake_shape",
                Q(
                    wake_on__isnull=True,
                    wake_target__isnull=True,
                    wake_key__isnull=True,
                    wake_at__isnull=True,
                )
                | Q(
                    wake_on=WaitKind.MESSAGE.value,
                    wake_target__isnull=True,
                )
                | Q(
                    wake_on=WaitKind.EVENT.value,
                    wake_target__isnull=False,
                    wake_key__isnull=False,
                )
                | Q(
                    wake_on=WaitKind.JOB.value,
                    wake_target__isnull=False,
                    wake_key__isnull=True,
                )
                | Q(
                    wake_on=WaitKind.DAG_RUN.value,
                    wake_target__isnull=False,
                    wake_key__isnull=True,
                ),
            ),
        ]
        functions = (
            JORB_CLAIM_QUEUE_LOCK,
            JORB_CLAIM,
            JORB_NOTIFY,
            JORB_COMPLETE_DAG,
            JORB_RELEASE_DAG,
            JORB_ADMIT_DAG_RUNS,
            JORB_DAG_RUN_ENDED,
            JORB_DAG_CHILD_MOVED,
            JORB_TIME_OUT_DAG_RUN,
            JORB_WAKE_PARKED,
            JORB_RECORD_HISTORY,
            JORB_ADMIT_OWNERS,
            JORB_CIRCUIT_OUTCOME,
            JORB_SCHEDULE_JOB_OUTCOME,
            JORB_WAITER_BORN_READY,
        )
        triggers = (
            # jorb_waiter_born_ready -- a waiter whose wait is already answered
            # is written 'queued' (JORB_WAITER_BORN_READY says why and how no
            # wake is lost). The WHEN keeps every other insert off the function.
            SqlTrigger(
                name="jorb_waiter_born_ready",
                timing="before",
                events=("insert",),
                when=(
                    "NEW.state = 'waiting' AND NEW.wake_on IS NULL"
                    " AND NEW.dag_id IS NULL"
                    " AND (NEW.waitfor_job IS NOT NULL OR NEW.waitfor_group IS NOT NULL)"
                ),
                function="jorb_waiter_born_ready",
            ),
            # ----------------------------------------------------------------------------
            # jorb_enqueued -- wake a parked worker when work arrives on its queue
            # ----------------------------------------------------------------------------
            # WHY IT IS DEFERRED. This is a CONSTRAINT TRIGGER so the gate is evaluated
            # at COMMIT rather than at the end of the INSERT. The demand signal lives on
            # another table (jorb_worker), so unlike jorb_done there is no row lock to
            # order the two writers, and an ordinary AFTER trigger would decide whether
            # to notify from a snapshot taken when the statement ran -- possibly long
            # before the insert became visible. An enqueue inside the caller's
            # db.transaction(), enqueue_batch() and DAG creation all insert inside a
            # transaction that stays open, so
            # "decide at INSERT, deliver at COMMIT" would drop the wakeup for every job
            # enqueued transactionally while a worker parked. Deferring makes the
            # decision and the delivery the same instant.
            #
            # WHY NO WAKEUP IS LOST (the ordering argument; the worker's half is in
            # Worker.run/_set_idle):
            #
            #   The worker publishes idle = TRUE and only THEN makes its last claim
            #   attempt, so for any inserted job J and any worker W:
            #
            #     * J's gate runs after W's idle=TRUE commits  ->  the EXISTS sees W,
            #       the notification is emitted, W wakes.
            #     * J commits before W's last claim takes its snapshot  ->  W claims J
            #       and never parks in the first place.
            #
            #   Those two cases overlap and cover everything except one window: J's gate
            #   ran (at J's commit) before W published idle, AND J was still not visible
            #   when W's claim took its snapshot microseconds later. That is the gap
            #   between J's WAL flush completing and J leaving the proc array, and it is
            #   covered by the worker's unconditional poll every poll_interval_seconds (5s
            #   default). Reversing the worker's order -- claim first, then publish idle
            #   -- would open that window to the whole width of a claim round trip, on
            #   every park, which is the mistake this comment exists to prevent.
            SqlTrigger(
                name="jorb_enqueued_notify",
                timing="after",
                events=("insert", "update"),
                update_of=("state",),
                deferrable="deferred",
                when="NEW.state = 'queued'",
                function="jorb_notify",
                arguments=("jorb_enqueued", "idle_worker"),
            ),
            # ----------------------------------------------------------------------------
            # jorb_done -- tell a wait_for_result() caller its job reached a terminal state
            # ----------------------------------------------------------------------------
            # WHY NO WAKEUP IS LOST, and why this one needs no deferral: the demand
            # signal (jorb.awaited) is on the SAME ROW as the state change, so the two
            # writers take the same row lock and PostgreSQL orders them for us.
            #
            #   * waiter's UPDATE awaited=TRUE commits first -> the worker's terminal
            #     UPDATE either saw it already, or blocked on the row lock and then
            #     re-evaluated against the newest version, where awaited is TRUE. The
            #     WHEN clause fires, the waiter is notified.
            #   * terminal UPDATE commits first -> the waiter's UPDATE necessarily
            #     commits after it, so the waiter's very next state read (its first
            #     check, which always runs before it waits) sees the terminal state and
            #     it never waits at all.
            #
            # No third case exists: one of the two commits first. The client's 2s
            # fallback poll (JobClient._LISTEN_POLL_INTERVAL) is a safety net that this
            # argument does not need.
            SqlTrigger(
                name="jorb_done_notify",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=f"NEW.{_TERMINAL} AND NEW.awaited",
                function="jorb_notify",
                arguments=("jorb_done", "row_local"),
            ),
            # ----------------------------------------------------------------------------
            # jorb_cancel -- tell the executing worker a running job should stop
            # ----------------------------------------------------------------------------
            # Already demand-gated, and always was: nobody listens for the cancellation
            # of a job that is not running (a queued job is cancelled by the same
            # statement that requests it), so `NEW.state = 'running'` IS the demand
            # signal, evaluated row-locally by the executor. It is not gated any
            # further, because the worker's cancellation listener has no polling
            # fallback -- a skipped jorb_cancel is a cancellation that never happens,
            # not one that happens late. It costs nothing to leave alone: it fires at
            # operator rate, not at job rate.
            SqlTrigger(
                name="jorb_cancel_notify",
                timing="after",
                events=("update",),
                update_of=("cancel_requested",),
                when="NEW.cancel_requested AND NEW.state = 'running'",
                function="jorb_notify",
                arguments=("jorb_cancel", "row_local"),
            ),
            SqlTrigger(
                name="jorb_dag_complete",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.dag_id IS NOT NULL"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                    f" AND (NEW.{_TERMINAL}"
                    f" OR OLD.{_TERMINAL})"
                ),
                function="jorb_complete_dag",
            ),
            # ----------------------------------------------------------------------------
            # jorb_wake_parked_on_job -- a job reached a terminal state: wake the jobs
            # parked on it (wait_jobs), in the transaction that wrote the state
            # ----------------------------------------------------------------------------
            # Gated on jorb.awaited, the latch every waiter already sets: a job
            # parking on another sets it on the target BEFORE it parks, so the
            # terminal UPDATE either sees it (and wakes the parked row, or finds it
            # not parked yet -- the parking statement's own re-check then sees the
            # terminal state) or ran first (and the parker's re-check sees it). A job
            # nobody waits on never calls the function, so the completion path is
            # unchanged for it.
            SqlTrigger(
                name="jorb_wake_parked_on_job",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.awaited"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                    f" AND NEW.{_TERMINAL}"
                ),
                function="jorb_wake_parked",
                arguments=(WaitKind.JOB.value,),
            ),
            # ----------------------------------------------------------------------------
            # jorb_circuit -- count a guarded attempt's outcome on its circuit breaker
            # ----------------------------------------------------------------------------
            # Leaving claimed/running for finished (success), cancelled (the probe's
            # lease, if it holds one, handed back; nothing counted), or any state
            # with error_count raised (a failure: retry or dead letter, from the
            # worker or the monitor). A reschedule or durable sleep raises no
            # error_count and is not an outcome.
            SqlTrigger(
                name="jorb_circuit_outcome",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.circuit_guarded"
                    f" AND OLD.{_IN_FLIGHT}"
                    " AND (NEW.state IN ('finished', 'cancelled')"
                    " OR NEW.error_count > OLD.error_count)"
                ),
                function="jorb_circuit_outcome",
            ),
            # ----------------------------------------------------------------------------
            # jorb_schedule_job_outcome -- a scheduled job's end, counted on its schedule
            # ----------------------------------------------------------------------------
            # Entering dead_lettered (a failure of the schedule's work) or finished
            # (a success that resets the count), for a job a schedule made. Cancelled is
            # neither: an operator's decision says nothing about whether the work fails.
            SqlTrigger(
                name="jorb_schedule_job_outcome",
                timing="after",
                events=("update",),
                update_of=("state",),
                when=(
                    "NEW.schedule_id IS NOT NULL"
                    " AND OLD.state IS DISTINCT FROM NEW.state"
                    " AND NEW.state IN ('dead_lettered', 'finished')"
                ),
                function="jorb_schedule_job_outcome",
            ),
            # A job's trail: its insert, every state it enters, and every edit
            # of a claim gate (priority, app_version) -- the two edits an
            # operator makes to a job that is not a transition.
            SqlTrigger(
                name="jorb_history_record",
                timing="after",
                events=("insert", "update"),
                update_of=("state", "priority", "app_version"),
                function="jorb_record_history",
            ),
        )


def _one_tag_value(kind: TagKind, column: str | None) -> Q:
    """A ``jorb_tag`` row of ``kind`` has ``column`` set and every other value
    column NULL (``column`` None: all of them NULL)."""
    return Q(
        kind=kind.value,
        **{f"{name}__isnull": name != column for name in TAG_VALUE_COLUMNS},
    )


class JobTag(TimestampMixin):
    """One label a caller put on a job (``jorb_tag``): its key, and its value
    in the typed column its kind names.

    Written by the enqueue statement that writes the job (plain, identified,
    debounced, batch, scheduler-fired -- all of hyperdjango/jobs/client.py's
    ENQUEUE_* statements) and copied by a fork (db.FORK_JOB_SQL); a job keeps
    its tags across retry and re-run, which reuse its row; deleting the job
    deletes them. Read back as the key -> value mapping the caller passed
    (hyperdjango/jobs/tags.py)."""

    job_id: int = Field(
        primary_key=True,
        foreign_key="jorb",
        on_delete="CASCADE",
        related_name="tag_rows",
    )
    key: str = Field(primary_key=True)
    kind: TagKind = Field()
    text_value: str | None = Field(default=None)
    int_value: int | None = Field(default=None, db_type="BIGINT")
    float_value: float | None = Field(default=None)
    bool_value: bool | None = Field(default=None)

    class Meta:
        table = "jorb_tag"
        comment = (
            "A caller's label on a job, one row per key: the value is in the column "
            "its kind names, the others NULL. Searched through jorb_tag_lookup_idx."
        )
        indexes = [
            # "Jobs with tag k = v", for every kind, as ONE contiguous range: the
            # filter (tags.tags_filter_sql) names the key, the kind as a literal,
            # the value columns before the kind's own as IS NULL (true of every
            # row of that kind, by the CHECK below) and the value -- every one a
            # leading column, so the probe filters nothing out -- and job_id is
            # the last column, so the answer is read from the index alone. The
            # primary key (job_id, key) serves the other direction: one job's
            # tags, its fork copy and the delete cascade.
            Index(
                name="jorb_tag_lookup_idx",
                fields=("key", "kind", *TAG_VALUE_COLUMNS, "job_id"),
            ),
        ]
        constraints = [
            Check(
                "jorb_tag_one_value",
                _one_tag_value(TagKind.TEXT, "text_value")
                | _one_tag_value(TagKind.INTEGER, "int_value")
                | _one_tag_value(TagKind.FLOAT, "float_value")
                | _one_tag_value(TagKind.BOOLEAN, "bool_value")
                | _one_tag_value(TagKind.NULL, None),
            ),
        ]


class QueueControl(TimestampMixin):
    """One queue's live controls (``jorb_queue``); a missing row is defaults."""

    name: str = Field(primary_key=True)
    paused: bool = False
    max_active_jobs: int | None = None
    rate_limit: int | None = None
    rate_period_seconds: float = 60.0
    lane_limits: bool = Field(
        default=False,
        description=(
            "Re-scope max_active_jobs and rate_limit to PER jorb.lane "
            "instead of per queue. It ADDS NO LIMIT OF ITS OWN: a queue with neither "
            "limit set gains nothing from turning it on, because there is nothing to "
            "re-scope. With it on, max_active_jobs N means each key may have N jobs "
            "in flight and rate_limit R means each key admits R per window -- so one "
            "tenant saturating its own lane cannot starve the others, which is the "
            "whole point. THE NULL LANE IS A LANE. Jobs with no lane form "
            "ONE lane of their own, capped and counted exactly like every named one; "
            "they are never invisible to the claim and never refused for being "
            "unlabelled, because a fair-share scheme that silently blackholes the "
            "unlabelled work is worse than no scheme at all. The exactness and the "
            "cost model are unchanged: a queue with a limit set serialises its claims"
            " on jorb_claim_queue_lock whether the limit is per queue or per lane, and a "
            "queue with no limit still never takes the lock. What DOES change is the "
            "claim's search -- it walks past queued rows whose lane is saturated to "
            "reach one whose lane is not (see jorb_claim)."
        ),
    )
    max_pending_per_owner: int | None = Field(
        default=None,
        description=(
            "The most LIVE jobs (queued, claimed, running, waiting) one jorb.owner "
            "may have on this queue; NULL = no limit. Decided at ENQUEUE by "
            "jorb_admit_owners under a transaction-scoped advisory lock on (queue, "
            "owner), so concurrent enqueues from any number of processes never pass "
            "it; a refused enqueue writes nothing. A job with no owner is never "
            "counted or refused."
        ),
    )
    circuit_failure_threshold: int | None = Field(
        default=None,
        description=(
            "Failed attempts (retried or dead-lettered, never a cancel) of one "
            "job_name on this queue that OPEN its circuit (jorb_circuit): this "
            "many in a row, or -- with circuit_failure_window_seconds -- this many "
            "inside that window whatever succeeded between them; NULL = the "
            "breaker is off and the claim never reads jorb_circuit. While a "
            "circuit is open within circuit_recovery_seconds its jobs are HELD -- "
            "skipped by the claim, never refused or dead-lettered -- and after it "
            "exactly one claim across the fleet takes the half-open probe."
        ),
    )
    circuit_failure_window_seconds: int | None = Field(
        default=None,
        description=(
            "The ROLLING window the breaker counts failures in: with it, a closed "
            "circuit opens when circuit_failure_threshold failures of its class "
            "happened within the last this-many seconds, successes between them "
            "notwithstanding (the class fails often, not merely in a row). NULL = "
            "consecutive counting, any success starting the count again. Counted "
            "by jorb_circuit_outcome from jorb_circuit_failure, the class's last "
            "threshold failure times."
        ),
    )
    circuit_recovery_seconds: float = Field(
        default=60.0,
        description=(
            "How long an open circuit holds its job_name before one claim may "
            "probe it (half-open)."
        ),
    )
    circuit_probe_lease_seconds: float = Field(
        default=300.0,
        description=(
            "How long a half-open probe holds the circuit: a probe never heard from "
            "again (its worker lost) releases when this lapses -- the next claim or "
            "the monitor -- and another probe may be taken."
        ),
    )

    class Meta:
        table = "jorb_queue"
        comment = (
            "Per-queue controls enforced by jorb_claim() and, for the owner limit, "
            "by jorb_admit_owners() at enqueue; rows are optional (missing queue = "
            "unpaused, unlimited, no breaker)."
        )
        constraints = [
            Check(
                "jorb_queue_max_active_jobs_positive",
                Q(max_active_jobs__isnull=True) | Q(max_active_jobs__gt=0),
            ),
            Check(
                "jorb_queue_rate_limit_positive",
                Q(rate_limit__isnull=True) | Q(rate_limit__gt=0),
            ),
            Check(
                "jorb_queue_rate_period_positive",
                Q(rate_period_seconds__gt=0),
            ),
            Check(
                "jorb_queue_max_pending_per_owner_positive",
                Q(max_pending_per_owner__isnull=True) | Q(max_pending_per_owner__gt=0),
            ),
            Check(
                "jorb_queue_circuit_failure_threshold_positive",
                Q(circuit_failure_threshold__isnull=True)
                | Q(circuit_failure_threshold__gt=0),
            ),
            Check(
                "jorb_queue_circuit_window_positive",
                Q(circuit_failure_window_seconds__isnull=True)
                | Q(circuit_failure_window_seconds__gt=0),
            ),
            Check(
                "jorb_queue_circuit_recovery_nonneg",
                Q(circuit_recovery_seconds__gte=0),
            ),
            Check(
                "jorb_queue_circuit_probe_lease_positive",
                Q(circuit_probe_lease_seconds__gt=0),
            ),
        ]


class JobCircuit(TimestampMixin):
    """One (queue, job_name)'s circuit breaker, as every process sees it
    (``jorb_circuit``).

    A row exists once the class has failed on a queue whose breaker is on.
    ``probe_job_id``/``probe_expires_at`` are the half-open probe's LEASE: the claim
    that takes it writes both in the same jorb_claim call that claims the job,
    and the outcome that settles it clears both (jorb_circuit_outcome). A lease
    that is never settled lapses -- the next claim may probe, and the monitor
    clears it.
    """

    queue: str = Field(primary_key=True)
    job_name: str = Field(primary_key=True)
    state: CircuitState = Field(
        default=CircuitState.CLOSED,
        description=(
            "closed: the class is claimed normally. open: its jobs are HELD by the "
            "claim until circuit_recovery_seconds after opened_at. half_open: the "
            "recovery window passed; one claim at a time takes the probe."
        ),
    )
    failure_count: int = Field(
        default=0,
        description=(
            "Consecutive failed attempts; reset by any success of the class. What "
            "opens the circuit on a queue counting consecutively; on one with "
            "circuit_failure_window_seconds it is reported, and the window ring "
            "(jorb_circuit_failure) decides."
        ),
    )
    failure_seq: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "Failures counted in a failure WINDOW on this circuit, ever: the "
            "number of the last one, and the cursor of its window ring "
            "(jorb_circuit_failure, slot failure_seq mod the threshold). Advanced "
            "only on a queue with circuit_failure_window_seconds."
        ),
    )
    window_floor_seq: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "failure_seq when the circuit last CLOSED (its probe succeeded, or an "
            "operator reset it): failures numbered at or below it opened the "
            "circuit that closed, or came before a reset, and never count toward "
            "opening it again."
        ),
    )
    last_failure_at: datetime | None = None
    opened_at: datetime | None = Field(
        default=None,
        description="When the circuit last opened: the recovery window runs from it.",
    )
    probe_job_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The job holding the half-open probe, NULL when none does. Not a "
            "foreign key: a lease, released by its outcome or by probe_expires_at "
            "lapsing, never a reference that retention must honour."
        ),
    )
    probe_expires_at: datetime | None = Field(
        default=None,
        description="When the probe's lease lapses (claim time + the lease seconds).",
    )
    probes_taken: int = Field(
        default=0,
        db_type="BIGINT",
        description=(
            "Half-open probes ever taken on this circuit (a cumulative counter, "
            "scraped as hyperdjango_jobs_circuit_probes_total)."
        ),
    )

    class Meta:
        table = "jorb_circuit"
        comment = (
            "Per-(queue, job_name) circuit breakers: read by jorb_claim() only on a "
            "queue with jorb_queue.circuit_failure_threshold, written by the "
            "jorb_circuit_outcome trigger and by the claim's probe lease."
        )
        constraints = [
            # The lease is a job AND an expiry or neither, and only a half-open
            # circuit holds one.
            Check(
                "jorb_circuit_probe_pair",
                Q(probe_job_id__isnull=True, probe_expires_at__isnull=True)
                | Q(
                    probe_job_id__isnull=False,
                    probe_expires_at__isnull=False,
                    state=CircuitState.HALF_OPEN.value,
                ),
            ),
        ]


class JobCircuitFailure(TimestampMixin):
    """One failure time in a circuit's WINDOW RING (``jorb_circuit_failure``).

    A queue with ``circuit_failure_window_seconds`` opens a closed circuit
    when ``threshold`` failures of the class happened inside the window, and
    the only failure that question needs is the threshold-th most recent: it
    is inside the window exactly when all the later ones are. So the ring
    keeps the class's last ``threshold`` failures, one row per slot
    (``seq mod threshold``), each failure overwriting the slot of the one
    ``threshold`` before it, and the outcome trigger reads one slot back.
    O(1) per failure -- one upsert, one primary-key probe -- and bounded by
    the threshold, however many failures the class ever has; a decaying count
    could not say whether the window still holds that many.

    ``seq`` is what makes a slot's row trustworthy: it is read only when it is
    the failure the trigger asked for (``jorb_circuit.failure_seq`` numbering),
    so a ring written under another threshold, or before a reset
    (``jorb_circuit.window_floor_seq``), is never mistaken for a recent
    failure -- it under-counts until refilled, never over-counts.
    """

    queue: str = Field(primary_key=True)
    job_name: str = Field(primary_key=True)
    slot: int = Field(
        primary_key=True,
        description="failure_seq mod the queue's circuit_failure_threshold.",
    )
    seq: int = Field(
        db_type="BIGINT",
        description="Which failure of the circuit this is (jorb_circuit.failure_seq).",
    )
    failed_at: datetime = Field(description="When that attempt's failure was recorded.")

    class Meta:
        table = "jorb_circuit_failure"
        comment = (
            "Per-(queue, job_name) ring of the last circuit_failure_threshold "
            "failure times, for a breaker counting in a rolling window: written and "
            "read by the jorb_circuit_outcome trigger only."
        )


class WorkerRegistration(TimestampMixin):
    """One worker (``jorb_worker``): a row per worker -- a thread of a fleet
    process, or a process of its own under ``--isolation processes``."""

    id: int = Field(primary_key=True, auto=True, big=True)
    host: str
    pid: int
    queue: str
    capabilities: list[str] = Field(
        default_factory=list, db_type="TEXT[]", db_default=DatabaseDefault("'{}'")
    )
    priority_ceiling: int = Field(
        default=1000,
        description=(
            "This worker's priority CEILING (`hyper jobs worker --priority-ceiling`, default 1000): "
            "jorb_claim() admits it only jobs with priority <= this, so everything above "
            "it is invisible to this worker. Recorded for the same reason "
            "capabilities are -- the two columns together are the whole of what this "
            "worker will accept, and a job the fleet cannot claim is otherwise "
            "SILENT: it stays queued forever, never fails, never reaches the dead letters, and"
            ' no query could answer "is this job above every live worker\'s ceiling?" '
            "because the ceiling existed only in each worker's own process. Written "
            "once at registration and never rewritten: the ceiling is a startup "
            "constant, so the heartbeat has nothing to say about it (a worker started"
            " with a new ceiling is a new process and therefore a new row). `hyper jobs"
            " jobs why` reads MAX(priority_ceiling) over the live workers on a queue; without"
            " this column that reason code could not exist."
        ),
    )
    app_version: str | None = Field(
        default=None,
        description=(
            "The APPLICATION code version this worker advertises (`hyper jobs worker --app-version`,"
            " else the config file's app_version, else NULL). Published for exactly "
            "the reason capabilities and priority_ceiling are: it is a third thing that "
            "decides what this worker will claim, it lives in this process and "
            'nowhere else, and without it in the registry "does any live worker on '
            'this queue run version X?" is unanswerable -- which is the same silence '
            "that made a job above every ceiling invisible. NOT the same column as "
            "jorb_worker.version, which is the platform version this process "
            "imported: that one says which platform is running, this one says whose "
            "application code is, and a deployment upgrades them on completely "
            "different schedules. jorb_claim() compares it to jorb.app_version, and "
            "the comparison is one-sided -- a versioned worker claims unversioned "
            "work as happily as an unversioned one does, because the JOB decides "
            "whether it is pinned (see jorb.app_version). Written once at "
            "registration and never rewritten, like priority_ceiling: the version a process "
            "runs is a startup constant, and a worker on new code is a new process "
            "and therefore a new row."
        ),
    )
    version: str | None = None
    started_at: datetime = Field(default="now()")
    last_seen_at: datetime = Field(default="now()")
    shutdown_at: datetime | None = None
    idle: bool = Field(
        default=False,
        description=(
            "This worker found nothing to claim and is now parked on the "
            "jorb_enqueued wakeup. Set BEFORE the claim that finds nothing, cleared "
            "when it claims again; cleared on graceful shutdown and by the monitor "
            "when it retires a dead worker, so a crashed worker cannot leave "
            "notifications switched on forever."
        ),
    )
    job_threads: int = Field(
        default=0,
        description=(
            "Size of this worker's own job-thread pool (--job-threads). Published "
            "because job_threads_abandoned cannot be READ without it: the budget "
            "being filled is a per-worker choice, so the same count of abandoned "
            "threads is headroom on one worker and a dead worker on the next. 0 means"
            " nothing here was written by a jobs worker heartbeat, and both counts"
            " should be ignored."
        ),
    )
    job_threads_abandoned: int = Field(
        default=0,
        description=(
            "Job threads this worker started that are STILL RUNNING while no job of "
            "its own is: threads left behind by synchronous jobs that exceeded their "
            "deadline, which nothing can interrupt. job_threads_abandoned >= "
            "job_threads (with job_threads > 0) is exactly the refusing-to-claim "
            "state -- the worker will not admit a job it cannot start, so it keeps "
            "heartbeating, stays healthy by every other signal here, and does no work"
            " at all. That silence is why this lives in the registry: it is written "
            "by the heartbeat UPDATE that already runs every cycle, so the whole "
            "platform (doctor, /metrics, workers list, the dashboard) can see the "
            "condition for no extra statement. Stored as the two counts rather than "
            "the one boolean they imply because the boolean hides the approach: 7 of "
            "8 abandoned is one timed-out job away from a worker doing nothing, and "
            "reads identically to 0 of 8."
        ),
    )

    class Meta:
        table = "jorb_worker"
        comment = (
            "One row per worker process; heartbeats update last_seen_at. A live worker ="
            " shutdown_at IS NULL and recent last_seen_at."
        )
        indexes = [
            Index(
                name="jorb_worker_live_idx",
                fields=("last_seen_at",),
                where="shutdown_at IS NULL",
            ),
            # Retention. This table holds one row per worker PROCESS START, so a fleet
            # that restarts on every deploy accumulates rows forever -- nothing here is
            # ever updated in place across restarts, and shutdown_at only marks a row
            # dead, it does not remove it. The monitor's sweep asks "which retired
            # workers aged out?" every cycle and, once caught up, the honest answer is
            # "none"; without this index it reads the whole registry to say so.
            # Partial over retired rows only: a live worker is never a candidate, and
            # the live set is what every other query here cares about.
            Index(
                name="jorb_worker_retention_idx",
                fields=("shutdown_at",),
                where="shutdown_at IS NOT NULL",
            ),
            # The enqueue trigger's gate: "is anybody on this queue parked, waiting to
            # be woken?" Partial so the index holds ONLY parked workers -- which is
            # near-empty exactly when the system is busy and the lookup is hottest.
            Index(
                name="jorb_worker_idle_idx",
                fields=("queue",),
                where="idle AND shutdown_at IS NULL",
            ),
        ]


class JobStep(TimestampMixin):
    """One DXE checkpoint (``jorb_step``)."""

    job_id: int = Field(
        primary_key=True, foreign_key="jorb", on_delete="CASCADE", related_name="steps"
    )
    step_seq: int = Field(primary_key=True)
    name: str
    output: JSONValue = Field(default=None, db_type="JSONB")
    error: str | None = None
    run_epoch: int
    started_at: datetime = Field(default="now()")
    finished_at: datetime | None = None

    class Meta:
        table = "jorb_step"
        comment = (
            "DXE checkpoints: a completed step is never re-executed on retry/resume; "
            "a name mismatch at a step_seq means nondeterministic job code."
        )


class NodeAssetValue(TimestampMixin):
    """One asset value a DAG node's job was handed (``asset_value(...)``,
    ``jorb_node_asset_value``): the parameter, the asset and partition, and
    the materialization the value came from -- the node's value lineage, as
    ``jorb_asset_event_input.value_event_id`` is a materialization's. The run
    page and ``GET /api/dag-runs/{id}`` show it with each job."""

    job_id: int = Field(
        primary_key=True,
        foreign_key="jorb",
        on_delete="CASCADE",
        related_name="asset_values",
    )
    param: str = Field(
        primary_key=True, description="The task parameter the value was bound to."
    )
    asset_key: str = Field(description="The asset whose value it was.")
    asset_partition: str | None = Field(
        default=None,
        description=(
            "The partition read (the run's logical window, for a time-partitioned "
            "asset); NULL for an unpartitioned asset."
        ),
    )
    event_id: int = Field(
        db_type="BIGINT",
        description=(
            "The materialization whose value was handed over: that partition's "
            "latest when the job's attempt was claimed (an attempt's binding "
            "replaces the one before it). No foreign key, like "
            "jorb_asset_event_input.value_event_id: retention may age the event "
            "out while the job is kept."
        ),
    )

    class Meta:
        table = "jorb_node_asset_value"
        comment = (
            "The asset value each DAG node's job was handed through asset_value(), "
            "by parameter: which materialization its argument came from, written "
            "at claim while the attempt holds the job."
        )


class JobEvent(TimestampMixin):
    """One key a job published (``jorb_event``)."""

    job_id: int = Field(
        primary_key=True, foreign_key="jorb", on_delete="CASCADE", related_name="events"
    )
    key: str = Field(primary_key=True)
    value: JSONValue = Field(db_type="JSONB")

    class Meta:
        table = "jorb_event"
        triggers = (
            # ----------------------------------------------------------------------------
            # jorb_event -- wake get_event() waiters when a job publishes a key
            # ----------------------------------------------------------------------------
            # The demand signal is jorb.awaited, one primary-key probe away, because the
            # waiter registers before the key exists: get_event() commonly waits for a
            # key the job has not published yet, so there is no jorb_event row to hang a
            # row-local flag on. That means no row lock orders the two writers, so the
            # ordering argument is the weaker one: a client that sets awaited while a
            # set_event() is mid-commit can miss that one notification and learns about
            # the key from JobClient's 2s fallback poll instead. Bounded latency on a
            # race, never a lost value -- the event itself is durable in jorb_event.
            SqlTrigger(
                name="jorb_event_notify",
                timing="after",
                events=("insert", "update"),
                function="jorb_notify",
                arguments=("jorb_event", "job_awaited"),
            ),
            # A job parked on this key (wait_event) is woken by the publish, in
            # the publishing transaction (jorb_wake_parked, through
            # jorb_parked_idx). Ungated: a publish is not a hot path, and a
            # lookup that finds no parked row costs one index probe.
            SqlTrigger(
                name="jorb_event_wake_parked",
                timing="after",
                events=("insert", "update"),
                function="jorb_wake_parked",
                arguments=(WaitKind.EVENT.value,),
            ),
        )


class JobMailbox(TimestampMixin):
    """One durable job-to-job message (``jorb_mailbox``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    dest_job_id: int = Field(
        foreign_key="jorb", on_delete="CASCADE", related_name="mailbox"
    )
    topic: str | None = None
    message: JSONValue = Field(db_type="JSONB")
    consumed_at: datetime | None = None

    class Meta:
        table = "jorb_mailbox"
        indexes = [
            Index(
                name="jorb_mailbox_pending_idx",
                fields=("dest_job_id", "topic", "id"),
                where="consumed_at IS NULL",
            ),
            # Retention drives off consumed messages, every cycle, forever. A long-lived
            # job reads mail for months, so the job-scoped cascade never reaches them and
            # this is the only thing that does -- unindexed it would scan the whole
            # mailbox each pass and get slower forever.
            Index(
                name="jorb_mailbox_consumed_idx",
                fields=("consumed_at",),
                where="consumed_at IS NOT NULL",
            ),
        ]
        triggers = (
            # A job parked on its mailbox (wait_message) is woken by the delivery,
            # in the sending transaction (jorb_wake_parked): the destination row by
            # primary key, moved only while it is parked on a message of this
            # topic (or of any topic). The send already locks the SENDER's row
            # FOR SHARE and the destination only through the foreign key, and a
            # parked row is held by no execution, so the wake adds no lock cycle.
            SqlTrigger(
                name="jorb_mailbox_wake_parked",
                timing="after",
                events=("insert",),
                function="jorb_wake_parked",
                arguments=(WaitKind.MESSAGE.value,),
            ),
        )


class JobStream(TimestampMixin):
    """One row of a job's durable stream (``jorb_stream``)."""

    # END OF STREAM IS A COLUMN, NEVER A VALUE IN BAND. A sentinel inside
    # `value` -- a magic string, a reserved envelope -- collides with the job's
    # own data domain by construction: the one payload a job may never send is
    # the one nobody remembers is reserved, and the collision surfaces as a
    # reader that stops early on real data. `closed` is out of band, so EVERY
    # JSON value a job can produce is streamable. That includes NULL: a row
    # with value NULL and closed = FALSE is a streamed null and readers yield
    # it, while value NULL with closed = TRUE is the end marker and carries no
    # value at all.
    #
    # `seq` is DENSE and 0-based per (job_id, key), assigned inside the
    # appending transaction as COALESCE(max(seq), -1) + 1 over that key. Dense
    # is what lets a reader resume at an offset with a range scan and no
    # cursor, and the primary key is what enforces it: one live execution owns
    # a job (the run_epoch fence) and it appends on one connection, so nothing
    # contends for the next position -- and if anything ever did, the key
    # refuses the duplicate rather than writing two rows at one position.
    #
    # `run_epoch` records WHICH attempt appended the row. It is observability,
    # never a read filter: a resumed job's later rows continue the same stream,
    # and a reader that filtered by epoch would tear the stream at every retry.
    #
    # THE PRIMARY KEY ANSWERS EVERY QUESTION BUT ONE. The reader ranges over
    # (job_id, key, seq >= offset), the retention sweep probes (job_id) for
    # existence, and the appender takes max(seq) off the tail of the key's
    # range -- all three are the key, and none of them would be improved by a
    # second index. The exception is "is this stream CLOSED?", which every
    # append asks first: see jorb_stream_closed_idx.
    #
    # LIFETIME: rows die with the job through the cascade, and the stream of a
    # FINISHED job is reaped early on --checkpoint-retention-days, beside the
    # checkpoints it was written with (monitor.SWEEP_STREAM_JOBS_SQL). A stream
    # exists to be read while the job runs; once the job is done and its
    # readers have terminated it is audit material, exactly like a checkpoint.
    job_id: int = Field(
        primary_key=True,
        foreign_key="jorb",
        on_delete="CASCADE",
        related_name="streams",
    )
    key: str = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    value: JSONValue = Field(default=None, db_type="JSONB")
    closed: bool = False
    run_epoch: int

    class Meta:
        table = "jorb_stream"
        comment = (
            "DXE streams: ordered, durable, per-(job,key) output a client reads "
            "incrementally; end of stream is the closed column, never a value."
        )
        indexes = [
            # Without this, "is this stream CLOSED?" -- which every append asks
            # first -- is answered by READING THE WHOLE KEY'S RANGE: `closed` is
            # not in the primary key, so the probe scans every row of the stream
            # and discards them one at a time to conclude the marker is not
            # there. That is O(stream length) PER APPEND, so a job writing N rows
            # pays O(N^2) over its life -- and it is paid by the append path, not
            # by a sweep. Measured at 468 buffers for one append onto a 50k-row
            # stream. Partial on `closed`, the index holds at most ONE ENTRY PER
            # STREAM (a closing append is the last one that can succeed).
            #
            # The end-of-stream probe every append runs before it writes. Partial, so it
            # holds one entry per CLOSED stream and nothing for an open one: the probe is
            # an equality lookup instead of a walk of the key's whole range, and an
            # ordinary (closed = FALSE) append never touches the index at all.
            Index(
                name="jorb_stream_closed_idx", fields=("job_id", "key"), where="closed"
            )
        ]
        triggers = (
            # ----------------------------------------------------------------------------
            # jorb_stream -- wake read_stream() readers when a job appends
            # ----------------------------------------------------------------------------
            # INSERT only: a stream row is never updated, and end of stream is a row of
            # its own rather than a flag flipped on an existing one, so there is exactly
            # one edge per thing a reader can learn.
            #
            # Gated on jorb.awaited, like jorb_event and for the same reason: a reader
            # commonly starts before the first row exists, so there is no stream row to
            # hang a row-local flag on and the demand latch has to live on the job. Same
            # consequence, too -- a reader that registers while an append is mid-commit
            # can miss that one notification and learns about the row from the client's
            # 2-second fallback poll. Bounded latency on a race, never a lost value: the
            # rows are durable and the reader re-reads from its own offset.
            #
            # The latch is per JOB, not per key. A job that streams while ANY client
            # awaits it (a wait_for_result caller, an event waiter) pays a notification
            # per append. That is the price of a demand signal cheap enough to evaluate
            # on the write path -- one primary-key probe -- and it is bounded by the
            # appends a job actually makes, which is the job's own choice.
            SqlTrigger(
                name="jorb_stream_notify",
                timing="after",
                events=("insert",),
                function="jorb_notify",
                arguments=("jorb_stream", "job_awaited"),
            ),
        )


class JobHistory(TimestampMixin):
    """One state transition, or one edit of a claim gate, of a job
    (``jorb_history``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    # Cascades like every other child of jorb: history is the biggest of them,
    # so without the key retention would free the small tables and leave the
    # largest one growing forever.
    job_id: int = Field(foreign_key="jorb", on_delete="CASCADE", related_name="history")
    event: str = Field(
        description=(
            "Domain: enqueued, priority_set, app_version_set, queued, claimed, "
            "running, waiting, finished, dead_lettered, cancelled, skipped. That "
            "list is exhaustive and machine-checked "
            "(pyjobby_tests/test_history_event_domain.py) because "
            "jorb_record_history() writes 'enqueued' on INSERT, NEW.state on a row "
            "whose state changed, and priority_set / app_version_set on a row whose "
            "claim gate an edit changed (detail.from and detail.to the value before "
            "and after, detail.state the job's state) -- so the domain is "
            "'enqueued', the two edits (hyperdjango.jobs.lifecycle.HISTORY_EDIT_EVENTS) "
            "and the job states jorb.state's CHECK admits. An edit is not a "
            "transition: a walk of the state machine skips it. There is no other "
            "verb vocabulary here: a retry is a queued row whose detail.from is "
            "running, a timeout is a queued or dead-lettered row with detail.error "
            "set, and dead-worker recovery is a queued row written by the monitor. "
            "Counting ATTEMPTS therefore means counting running rows, which is what "
            "hyper jobs stats does. The column carries no CHECK of its own because "
            "enqueued is not a job state."
        )
    )
    detail: dict[str, JSONValue] = Field(default_factory=dict, db_default={})
    actor_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The account that made the change when it was an OPERATOR's act "
            "(an hyperdjango.audit.Actor's id: the signed-in account, an API "
            "key's owner); NULL when the act names no account (actor_via cli or "
            "system) and when the engine moved it. Not a foreign key: the job "
            "engine's database need not be the accounts'. Written by "
            "jorb_record_history from the transaction's jorb.actor_id setting "
            "(hyperdjango.jobs.operating.acting)."
        ),
    )
    actor_via: ActorVia | None = Field(
        default=None,
        description=(
            "How the operator who made the change was established (an "
            "hyperdjango.audit.ActorVia: session, api_key, cli, system, ...) -- "
            "a job's cancel, retry, rerun, re-prioritise or re-pin, a dead-letter "
            "retry, a fork or an enqueue by hand (on its enqueued row), a run's "
            "clear, rerun, mark or cancel. Written by jorb_record_history from "
            "the transaction's jorb.actor_via setting, which the verb sets for "
            "its own statements only; the operator's reason, when given, is "
            "detail.reason. NULL: the engine moved it (a worker, the monitor, a "
            "run's gate) or an application enqueued or edited it with no actor."
        ),
    )

    class Meta:
        table = "jorb_history"
        constraints = [
            # An account is named only beside how it acted.
            Check(
                "jorb_history_actor_shape",
                Q(actor_id__isnull=True) | Q(actor_via__isnull=False),
            ),
        ]
        comment = (
            "Every state transition with worker/epoch/error detail, and every edit of "
            "a claim gate; the per-attempt "
            "audit trail (jobs keep one row in jorb for life)."
        )
        # Append-only until retention deletes in bulk, so it needs a low scale
        # factor to clean up promptly after a sweep, but no fillfactor headroom.
        storage = TableStorage(
            autovacuum_vacuum_threshold=5000,
            autovacuum_vacuum_scale_factor=0.05,
            autovacuum_vacuum_cost_limit=2000,
        )
        indexes = [
            Index(name="jorb_history_job_idx", fields=("job_id", "id")),
            # retention: live-job history is reachable ONLY by age — the cascade fires
            # at job deletion, which a job that never terminates (a parked durable
            # machine, ~3 rows per wake, forever) never reaches. The sweep walks this
            # in age order and stops at its batch.
            Index(name="jorb_history_created_at_idx", fields=("created_at",)),
        ]


class JobLog(TimestampMixin):
    """One line a job logged during one of its attempts (``jorb_log``):
    through the platform logger, inside the attempt
    (:mod:`hyperdjango.jobs.attempt_logs`)."""

    # Cascades like every other child of jorb: a job's logs are kept by
    # retention exactly as long as the job is.
    job_id: int = Field(
        primary_key=True, foreign_key="jorb", on_delete="CASCADE", related_name="logs"
    )
    attempt: int = Field(
        primary_key=True,
        description=(
            "The attempt the line was logged in: jorb.attempts as the claim that "
            "started it left it (1 for the first). An attempt's lines are its "
            "own, across retries, reruns and clears of the same row."
        ),
    )
    seq: int = Field(
        primary_key=True,
        db_type="BIGINT",
        description=(
            "The line's place in its attempt, dense from 1. An attempt keeps "
            "its newest JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT lines and drops the "
            "oldest, so the lines dropped are exactly min(seq) - 1: the count a "
            "reader shows as the marker, never a row of its own."
        ),
    )
    level: str = Field(description="The record's level name (INFO, WARNING, ...).")
    message: str = Field(
        description=(
            "The line as the job logged it (with its traceback when it logged "
            "one), at most attempt_logs.MAX_LINE_CHARS characters."
        )
    )
    logged_at: datetime = Field(
        description=(
            "When the job logged it: the record's own instant. created_at is "
            "when the worker wrote it (lines are buffered and written in "
            "batches)."
        )
    )

    class Meta:
        table = "jorb_log"
        comment = (
            "The lines each job logged in each attempt (job_id, attempt, seq): "
            "buffered by the worker and written at the attempt's end and "
            "periodically, the newest JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT of an "
            "attempt kept. Deleted with the job; a job that never terminates "
            "has its lines aged out at the job retention window."
        )
        # Append-only, then deleted in bulk by the cascade and the age sweep:
        # history's storage, for history's reason.
        storage = TableStorage(
            autovacuum_vacuum_threshold=5000,
            autovacuum_vacuum_scale_factor=0.05,
            autovacuum_vacuum_cost_limit=2000,
        )
        indexes = [
            # Retention of a job that never terminates (a durable machine
            # parked for months: each wake is an attempt with lines of its
            # own) -- the cascade never fires for it, so the monitor ages its
            # lines out by this, as it does jorb_history's.
            Index(name="jorb_log_created_at_idx", fields=("created_at",)),
        ]


class JobStoredResult(TimestampMixin):
    """One job result kept in a storage rather than in ``jorb.result``
    (``jorb_stored_result``; :mod:`hyperdjango.jobs.stored_results`): the
    job's result is the pointer ``{"$stored": id}``, and this row is where the
    object is and what it must read back as."""

    id: int = Field(primary_key=True, auto=True, big=True)
    # SET NULL, not CASCADE: the row must outlive its job long enough for the
    # sweep to delete the object it names -- a cascade would take the only
    # record of where the object is with it.
    job_id: int | None = Field(
        default=None,
        foreign_key="jorb",
        on_delete="SET NULL",
        related_name="stored_results",
        description=(
            "The job whose result this is. NULL once the job is deleted (retention "
            "or an operator): the sweep then deletes the object, then the row."
        ),
    )
    # SET NULL for the same reason: an asset event aged out by retention
    # leaves the row for the sweep, which deletes it once neither holds it.
    asset_event_id: int | None = Field(
        default=None,
        foreign_key="jorb_asset_event",
        on_delete="SET NULL",
        related_name="stored_values",
        description=(
            "The materialization whose value this is (an asset declaring a "
            "result_store), set in the statement that records it: the row and its "
            "object are kept while the event is, after the job that wrote them is "
            "deleted. NULL for every other stored result, and once the event is "
            "deleted."
        ),
    )
    store: str = Field(
        description=(
            "The StoredResults name the object was written through: the process "
            "that declares a store of that name reads and sweeps it."
        )
    )
    path: str = Field(description="The object's name in the store's storage.")
    size_bytes: int = Field(
        db_type="BIGINT",
        description="The object's size, checked when it is read back.",
    )
    sha256: str = Field(
        description=(
            "The object's SHA-256 (hex), checked when it is read back: a mismatch "
            "is StoredResultCorrupt, never the bytes."
        )
    )
    settled: bool = Field(
        default=False,
        description=(
            "Its job's result was seen pointing at it: kept until the job is "
            "deleted. An unsettled row whose job stopped running without pointing "
            "at it (a superseded attempt) is swept after the grace."
        ),
    )

    class Meta:
        table = "jorb_stored_result"
        comment = (
            "Job results and asset values kept in a storage (StoredResults): one "
            "row per object, written before the object and before the result "
            "points at it, so no object exists that the retention sweep cannot "
            "find and delete; kept while its job or its asset event holds it."
        )
        constraints = [
            Check("jorb_stored_result_size_nonnegative", Q(size_bytes__gte=0)),
        ]
        indexes = [
            # The FK's SET NULL on every job retention deletes probes this.
            Index(name="jorb_stored_result_job_idx", fields=("job_id",)),
            # ...and on every asset event retention deletes.
            Index(
                name="jorb_stored_result_asset_event_idx",
                fields=("asset_event_id",),
                where="asset_event_id IS NOT NULL",
            ),
            # The sweep's two arms: rows neither a job nor an asset event holds,
            # unsettled rows by age.
            Index(
                name="jorb_stored_result_orphan_idx",
                fields=("id",),
                where="job_id IS NULL AND asset_event_id IS NULL",
            ),
            Index(
                name="jorb_stored_result_unsettled_idx",
                fields=("created_at",),
                where="NOT settled",
            ),
        ]


class Schedule(TimestampMixin):
    """One recurring schedule (``jorb_schedule``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    name: str = Field(unique=True)
    description: str | None = None
    job_name: str | None = Field(
        default=None,
        description=(
            "The job each tick enqueues; NULL exactly when the schedule fires a "
            "declared DAG (dag_name) instead."
        ),
    )
    dag_name: str | None = Field(
        default=None,
        description=(
            "The declared DAG each tick starts a run of (jorb_dag_definition.name), "
            "its logical instant the tick and its data interval the previous tick "
            "to the tick; NULL exactly when the schedule fires a job (job_name). "
            "max_active_runs then counts the schedule's live runs."
        ),
    )
    kwargs: dict[str, JSONValue] = Field(default_factory=dict, db_default={})
    queue: str = "default"
    priority: int = 100
    capability: str | None = None
    # A schedule's timing is ONE of two forms (jorb_schedule_one_timing), read
    # through hyperdjango.jobs.timing.ScheduleTiming by every path that asks
    # when it fires.
    cron: str | None = Field(
        default=None,
        description=(
            "Calendar timing: a cron expression evaluated in timezone -- five "
            "fields at minute grain, or six with a SECONDS column at the end "
            "(croniter's layout). NULL exactly when every_seconds is set."
        ),
    )
    every_seconds: float | None = Field(
        default=None,
        description=(
            "Interval timing: real-time ticks anchor + k * every_seconds, any "
            "positive number of seconds (sub-second, 90, 7 hours, two days). NULL "
            "exactly when cron is set."
        ),
    )
    anchor: datetime | None = Field(
        default=None,
        description=(
            "The instant an interval schedule's ticks are counted from, so every "
            "process computes the same ticks (the Unix epoch unless declared). Set "
            "exactly when every_seconds is."
        ),
    )
    timezone: str = "UTC"
    # The tenant every fired job runs inside, as hyperdjango.tenantref
    # .TenantColumns spells it (the job row's own tenant columns are written
    # from these at each firing). A schedule has no request behind it, so
    # there is no enqueuer's tenant to inherit: unscoped unless declared.
    tenant_kind: TenantKind | None = Field(
        default=None,
        description=(
            "WHAT tenant_id names (a TenantKind value); NULL for a schedule whose "
            "jobs run in no tenant. NULL exactly when tenant_id is."
        ),
    )
    tenant_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description="The tenant every fired job runs inside; NULL: unscoped.",
    )
    tenant_hierarchy: list[int] = Field(
        default_factory=list,
        db_type="BIGINT[]",
        db_default=DatabaseDefault("'{}'"),
        description="The tenant's ancestor chain (TenantRef.hierarchy); empty for none.",
    )
    tenant_slug: str = Field(
        default="", description="The tenant's label (TenantRef.slug); empty for none."
    )
    enabled: bool = True
    max_active_runs: int = 1
    jitter_seconds: int = 0
    # How many MISSED ticks a recovering scheduler may catch up on. The single
    # integer is both the opt-in and the bound, deliberately: 0 (the default)
    # never backfills -- a scheduler that was down skips the ticks it missed
    # and next_run_at advances from now -- and N > 0 enqueues at most the N most
    # recent missed ticks, never the older ones. Unbounded backfill is how a
    # recovered scheduler floods an already-behind queue with an outage's worth
    # of work, so there is no way to ask for it.
    backfill_limit: int = 0
    backpressure_threshold: int | None = 1000
    disable_after_failures: int = 5
    consecutive_failures: int = Field(
        default=0,
        description=(
            "Firings in a row that failed (the enqueue raised); reset by a firing "
            "that enqueued. The scheduler disables the schedule when this or "
            "consecutive_job_failures reaches disable_after_failures."
        ),
    )
    consecutive_job_failures: int = Field(
        default=0,
        description=(
            "Jobs this schedule made that dead-lettered in a row, counted as each "
            "ends by the jorb_schedule_job_outcome trigger; reset by one that "
            "finishes. Held to disable_after_failures beside consecutive_failures, "
            "so a schedule whose jobs always crash stops."
        ),
    )
    disabled_reason: str | None = Field(
        default=None,
        description=(
            "Why the ENGINE disabled this schedule (disable_after_failures reached, "
            "a firing it refused, a timing it cannot evaluate); NULL while enabled "
            "and when an operator paused it. `schedules enable` clears it; the "
            "doctor's schedules check names every schedule that carries one."
        ),
    )
    next_run_at: datetime
    last_run_at: datetime | None = None
    last_fired_at: datetime | None = None
    last_failed_at: datetime | None = None
    run_count: int = Field(default=0, db_type="BIGINT")
    fired_count: int = Field(default=0, db_type="BIGINT")
    failed_count: int = Field(default=0, db_type="BIGINT")
    skipped_count: int = Field(default=0, db_type="BIGINT")
    created_by_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The account that created this schedule (an hyperdjango.audit.Actor's "
            "id); NULL when no account is named (created_by_via cli, or system "
            "for a schedule declared in code)."
        ),
    )
    created_by_via: ActorVia | None = Field(
        default=None,
        description=(
            "How whoever created this schedule was established (an "
            "hyperdjango.audit.ActorVia: session, api_key, cli, system)."
        ),
    )

    class Meta:
        table = "jorb_schedule"
        indexes = [
            Index(
                name="jorb_schedule_due_idx", fields=("next_run_at",), where="enabled"
            )
        ]
        constraints = [
            # Exactly one timing: a row with both would fire on two calendars,
            # one with neither on none -- and an interval with no anchor has no
            # ticks every process agrees on.
            Check(
                "jorb_schedule_one_timing",
                Q(
                    cron__isnull=False,
                    every_seconds__isnull=True,
                    anchor__isnull=True,
                )
                | Q(
                    cron__isnull=True,
                    every_seconds__isnull=False,
                    anchor__isnull=False,
                ),
            ),
            # NULL passes (a cron schedule); a set interval is positive.
            Check("jorb_schedule_every_positive", Q(every_seconds__gt=0)),
            # Exactly one target: a job, or a declared DAG.
            Check(
                "jorb_schedule_one_target",
                Q(job_name__isnull=False, dag_name__isnull=True)
                | Q(job_name__isnull=True, dag_name__isnull=False),
            ),
            # An account is named only beside how it acted.
            Check(
                "jorb_schedule_created_by_shape",
                Q(created_by_id__isnull=True) | Q(created_by_via__isnull=False),
            ),
            # A tenant is a kind AND an id or neither (jorb_tenant_pair's rule).
            Check(
                "jorb_schedule_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]


class ScheduleLog(TimestampMixin):
    """One execution of a schedule (``jorb_schedule_log``)."""

    id: int = Field(primary_key=True, auto=True, big=True)
    schedule_id: int = Field(
        foreign_key="jorb_schedule", on_delete="CASCADE", related_name="log"
    )
    schedule_name: str
    scheduled_at: datetime
    fired_at: datetime = Field(default="now()")
    result: str
    skip_reason: str | None = None
    job_id: int | None = Field(default=None, db_type="BIGINT")
    dag_id: int | None = Field(
        default=None,
        db_type="BIGINT",
        description=(
            "The DAG run a firing of a DAG schedule started (jorb_dag.id); NULL "
            "for a job schedule's firing. No foreign key, like job_id: the log "
            "outlives the runs it names."
        ),
    )
    error_message: str | None = None
    duration_ms: int | None = None
    queue_depth_at_run: int | None = None
    concurrent_jobs_at_run: int | None = None
    jitter_applied_seconds: int | None = None

    class Meta:
        table = "jorb_schedule_log"
        indexes = [
            # One row per schedule EXECUTION, per schedule, forever: this index serves
            # `hyper jobs schedules history NAME` and the "keep the newest execution"
            # refusal in the retention sweep, both of which are "the last N rows of one
            # schedule" -- id ascends with fired_at, so a backward scan answers both.
            Index(name="jorb_schedule_log_idx", fields=("schedule_id", "id")),
            # Retention. jorb_schedule_log cascades from jorb_schedule, which operators
            # essentially never delete, so before the sweep this was the one table in the
            # system with no upper bound at all: a minutely schedule writes ~43k rows a
            # month and keeps them until the schedule itself is dropped. The sweep filters
            # on fired_at, so it is indexed on fired_at -- ordering by id instead
            # would make the planner walk the primary key and filter every row to
            # discover that nothing has expired, which is the exact pathology
            # jorb_retention_idx exists to prevent on jorb.
            Index(name="jorb_schedule_log_retention_idx", fields=("fired_at",)),
        ]
        triggers = (
            # Dashboard schedule execution feed. UNGATED because its consumer is
            # push-only (no polling fallback), and affordable because it fires once per
            # schedule EXECUTION -- cron rate, not job rate -- on jorb_schedule_log
            # rather than on any hot path.
            SqlTrigger(
                name="jorb_schedule_executed_notify",
                timing="after",
                events=("insert",),
                function="jorb_notify",
                arguments=("jorb_schedule_executed", "ungated"),
            ),
        )


class JobDependency(TimestampMixin):
    """One DAG edge: ``job_id`` waits on ``depends_on`` (``jorb_dependency``)."""

    job_id: int = Field(
        primary_key=True,
        foreign_key="jorb",
        on_delete="CASCADE",
        related_name="dependencies",
    )
    depends_on: int = Field(
        primary_key=True,
        foreign_key="jorb",
        on_delete="CASCADE",
        related_name="dependents",
    )

    class Meta:
        table = "jorb_dependency"
        indexes = [
            # The primary key leads with job_id, so THAT cascade is indexed; depends_on
            # is a second foreign key to the same table and Postgres indexes neither
            # automatically. Without this, deleting a job sequentially scans this table
            # looking for edges that point at it -- once per deleted job, which is
            # exactly what retention does in bulk.
            Index(name="jorb_dependency_depends_on_idx", fields=("depends_on",))
        ]


#: Every job engine model, in the order ``hyper setup`` creates their tables.
MODELS: tuple[type[TimestampMixin], ...] = (
    DagDefinition,
    Backfill,
    Dag,
    SlaMiss,
    Asset,
    AssetDependency,
    AssetEvent,
    AssetEventInput,
    AssetLatest,
    AssetPartition,
    AssetCheck,
    AssetCheckResult,
    AutomationCursor,
    AutomationDecision,
    FreshnessMiss,
    JobRecord,
    JobTag,
    QueueControl,
    JobCircuit,
    JobCircuitFailure,
    WorkerRegistration,
    JobStep,
    NodeAssetValue,
    JobEvent,
    JobMailbox,
    JobStream,
    JobHistory,
    JobLog,
    JobStoredResult,
    Schedule,
    ScheduleLog,
    JobDependency,
    # The platform's deadline ledger (hyperdjango.deadlines), not the engine's:
    # a DAG's SLAs and run timeout are deadlines on it, written in the
    # transaction that creates the run and fired by the monitor, so the jobs
    # database carries the table the engine schedules on.
    Deadline,
)

__all__ = [
    "MODELS",
    "Asset",
    "AssetCheck",
    "AssetCheckResult",
    "AssetDependency",
    "AssetEvent",
    "AssetEventInput",
    "AssetLatest",
    "AssetPartition",
    "AutomationCursor",
    "AutomationDecision",
    "FreshnessMiss",
    "Backfill",
    "Dag",
    "DagDefinition",
    "JobDependency",
    "JobEvent",
    "JobCircuit",
    "JobCircuitFailure",
    "JobHistory",
    "JobLog",
    "JobMailbox",
    "JobRecord",
    "JobStep",
    "JobStoredResult",
    "JobStream",
    "JobTag",
    "NodeAssetValue",
    "QueueControl",
    "Schedule",
    "ScheduleLog",
    "SlaMiss",
    "WorkerRegistration",
]
