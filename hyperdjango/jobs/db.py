"""Shared database verbs for the job engine, on the platform's database.

Every job engine component reaches PostgreSQL through
:class:`hyperdjango.database.Database` (pg.zig): one pool per process, a
transaction scoped to the flow that opened it (a verb called inside the
caller's transaction joins it, as a savepoint where it opens one of its own —
the outbox property), JSON bound and read by the platform's own codec. The
verbs here take that ``Database``; there is no connection-or-pool duality.

Job states are the ``JobState`` enum instead of scattered string literals.
"""

from __future__ import annotations

import datetime
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from hyperdjango import deadletters
from hyperdjango.conf import (
    get_setting,
    resolve_database_url,
)
from hyperdjango.connparams import (
    ADDRESS_PARAMETERS,
    ConnectParamValue,
    connect_parameters,
    connection_url,
    merge_connection_parameters,
    own_session_url,
)
from hyperdjango.database import Database
from hyperdjango.db import IntegrityError
from hyperdjango.enums import StrEnum
from hyperdjango.locks import advisory_key_sql, advisory_key_text
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_loads

from . import lifecycle
from .enqueue_rules import validate_app_version


class JobState(StrEnum):
    """All states a job row can be in: ``jorb.state``'s values, which the
    column's CHECK (derived from this enum by the platform) holds it to."""

    QUEUED = deadletters.QUEUED
    CLAIMED = "claimed"
    RUNNING = "running"
    WAITING = "waiting"
    FINISHED = "finished"
    DEAD_LETTERED = (
        deadletters.DEAD_LETTERED
    )  # terminal: retries exhausted, a dead letter
    CANCELLED = "cancelled"
    #: terminal: a DAG node its run decided not to run -- its trigger rule
    #: can never be met because of a skip upstream, a branch that did not
    #: choose it, or a short-circuit (``jorb_release_dag``).
    SKIPPED = "skipped"


class TriggerRule(StrEnum):
    """When a DAG node may run, judged over its upstream nodes' outcomes
    (``jorb.trigger_rule``; NULL is ``ALL_FINISHED``). An upstream counts as
    FINISHED, FAILED (dead-lettered, or itself parked ``upstream_failed``),
    CANCELLED, SKIPPED (skipped, or not chosen by a branch) or still pending.
    A node with no upstream runs at once, whatever its rule.

    When a rule can no longer be met the node is SKIPPED if reviving every
    failed or cancelled upstream could not change that, and otherwise stays
    PARKED in 'waiting' with ``upstream_failed`` set -- retrying the upstream
    revives it (``jorb_dag_node_verdict``)."""

    #: every upstream finished (the default).
    ALL_FINISHED = "all_finished"
    #: every upstream reached an outcome, whichever.
    ALL_DONE = "all_done"
    #: every upstream failed.
    ALL_FAILED = "all_failed"
    #: as soon as one upstream finished.
    ONE_FINISHED = "one_finished"
    #: as soon as one upstream failed.
    ONE_FAILED = "one_failed"
    #: every upstream finished or was skipped.
    NONE_FAILED = "none_failed"
    #: every upstream finished or was skipped, and at least one finished.
    NONE_FAILED_MIN_ONE_FINISHED = "none_failed_min_one_finished"
    #: at once, whatever its upstreams do: it waits for none of them (its
    #: edges order nothing; a short-circuited upstream still skips it).
    ALWAYS = "always"
    #: as soon as one upstream reached an outcome other than skipped:
    #: finished, failed or cancelled.
    ONE_DONE = "one_done"
    #: every upstream reached an outcome, and none was skipped.
    NONE_SKIPPED = "none_skipped"
    #: every upstream was skipped.
    ALL_SKIPPED = "all_skipped"
    #: every upstream reached an outcome, whichever, and at least one finished.
    ALL_DONE_MIN_ONE_FINISHED = "all_done_min_one_finished"


class DagRunState(StrEnum):
    """A DAG run's outcome, stored once on its row (``jorb_dag.state``) and
    kept by its gate (``jorb_release_dag``) as its jobs move: QUEUED (a
    declared DAG at its ``max_active_runs``: created, not yet admitted),
    RUNNING, FINISHED (every job finished or was skipped), FAILED (a job
    dead-lettered), CANCELLED (a job was cancelled). A failed or cancelled
    run whose job is retried is running again."""

    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: The run states no further job transition is expected from (a retry can
#: still revive a failed or cancelled run).
DAG_RUN_OUTCOMES: Final = frozenset(
    {DagRunState.FINISHED, DagRunState.FAILED, DagRunState.CANCELLED}
)


class DagRunTrigger(StrEnum):
    """What created a declared DAG's run (``jorb_dag.trigger``)."""

    MANUAL = "manual"
    SCHEDULE = "schedule"
    BACKFILL = "backfill"
    #: started by a node of another run (``some_dag.node()``): the run's
    #: ``parent_dag_id`` / ``parent_job_id``.
    PARENT = "parent"
    #: started by data-aware automation: an asset's ``automation=`` condition,
    #: or a DAG's ``on_update=`` assets updating (``hyperdjango.jobs.automation``).
    AUTOMATION = "automation"


class BackfillTarget(StrEnum):
    """What a backfill creates runs of (``jorb_backfill.target``)."""

    #: a declared DAG, one run per tick of its schedule over a range.
    DAG = "dag"
    #: an asset selection, one materialization run per asset partition.
    ASSET = "asset"


class AssetEventKind(StrEnum):
    """What an asset event records (``jorb_asset_event.kind``)."""

    #: the asset (partition) was produced: by its materializer job's success,
    #: or by a job declaring it as an outlet.
    MATERIALIZATION = "materialization"
    #: the asset (partition) was looked at and its data version reported,
    #: produced elsewhere (an external system, through the admin API).
    OBSERVATION = "observation"


class AssetCheckStatus(StrEnum):
    """Where a materialization stands with its asset's BLOCKING checks
    (``jorb_asset_event.check_status``): what automation and the catalog
    read. Non-blocking checks are recorded and never change it."""

    #: the asset declares no blocking check.
    NONE = "none"
    #: a blocking check has not answered yet: not yet fresh input.
    PENDING = "pending"
    #: every blocking check's latest answer passed.
    PASSED = "passed"
    #: a blocking check's latest answer failed: never fresh input, and the
    #: run's downstream of it is held (the check node dead-letters).
    FAILED = "failed"


#: The check statuses under which a materialization is USABLE input: what
#: automation reads as an update (its SQL spells ``IN ('none', 'passed')``)
#: and the only ones whose value a downstream -- an asset's ``ins=``, a DAG
#: node's asset binding -- is handed. A pending one has not been judged; a
#: failed one is held.
USABLE_CHECK_STATUSES: Final = frozenset(
    {AssetCheckStatus.NONE, AssetCheckStatus.PASSED}
)


class CheckSeverity(StrEnum):
    """How bad a failed asset check is (``jorb_asset_check_result.severity``)."""

    WARN = "warn"
    ERROR = "error"


class AutomationCondition(StrEnum):
    """When automation materializes an asset (``jorb_asset.automation``)."""

    #: an upstream partition it reads was materialized after it was.
    EAGER = "eager"
    #: on a cron tick (optionally only once every upstream has updated).
    ON_CRON = "on_cron"
    #: a partition that has never been materialized.
    MISSING = "missing"
    #: a partition whose latest materialization is stale (its code version
    #: changed, or an upstream it read has another data version now).
    STALE = "stale"


class AutomationConsumer(StrEnum):
    """What an automation decision is about (``jorb_automation_decision``)."""

    ASSET = "asset"
    DAG = "dag"


class UpdateMode(StrEnum):
    """When a DAG's ``on_update`` assets start a run: ANY of them updated, or
    ALL of them updated since its last automation run."""

    ANY = "any"
    ALL = "all"


class BackfillState(StrEnum):
    """A backfill's progress (``jorb_backfill.state``): RUNNING while it has
    ticks to create or runs live, FINISHED once every tick has a run and
    none is live, CANCELLED by an operator."""

    RUNNING = "running"
    FINISHED = "finished"
    CANCELLED = "cancelled"


class WaitKind(StrEnum):
    """What a PARKED job waits on (``jorb.wake_on``): a job that called one of
    the DXE wait primitives left its attempt and sits in 'waiting', holding no
    worker, until the writer of the thing it waits on wakes it in its own
    transaction -- or its wait's timeout (``jorb.wake_at``) passes."""

    #: a message in its own mailbox (``wait_message``; ``wake_key`` the topic,
    #: NULL for any topic).
    MESSAGE = "message"
    #: an event key another job publishes (``wait_event``; ``wake_target``
    #: the publishing job, ``wake_key`` the key).
    EVENT = "event"
    #: another job reaching a terminal state (``wait_jobs``; ``wake_target``
    #: the job).
    JOB = "job"
    #: a DAG run reaching its outcome (``wait_dag_run``; ``wake_target`` the
    #: run).
    DAG_RUN = "dag_run"


class SlaAnchor(StrEnum):
    """What a DAG's (and its nodes') SLA is measured from
    (``jorb_dag_definition.sla_anchor``)."""

    #: the run's logical instant: "the 02:00 run is done by 05:00".
    LOGICAL_AT = "logical_at"
    #: the run's start (``jorb_dag.started_at``: when it was admitted to
    #: run, after any wait behind ``max_active_runs``).
    RUN_START = "run_start"


class SensorTimeout(StrEnum):
    """What a :class:`~hyperdjango.jobs.sensors.Sensor` whose condition did not
    hold within its ``timeout_seconds`` does (``Sensor.on_timeout``)."""

    #: dead-letter, once, naming the timeout (no retry: another attempt
    #: would only wait again).
    FAIL = "fail"
    #: end 'skipped': a DAG node's downstream follows its trigger rule, as
    #: for any skip.
    SKIP = "skip"


# =========================================================================
# Worker liveness
# =========================================================================
# The heartbeat cadence and the staleness threshold judged against it. The
# PAIR lives here, in the module every process imports, because they are one
# agreement between separate programs: the worker writes on one, the monitor
# and every operator surface read on the other, and they are only meaningful
# relative to each other.

#: Seconds between worker registry heartbeats (``hyper jobs worker --heartbeat-interval-seconds``).
#: It lives HERE because two different processes have to agree about it: the
#: worker writes ``jorb_worker.last_seen_at`` on this cadence, and the deployment's
#: ``liveness_grace_seconds`` judges staleness against it. A grace below the
#: heartbeat interval makes every LIVE worker look dead between beats -- the
#: monitor then requeues in-flight jobs from workers that are fine, over and
#: over, and no job longer than the grace can ever finish. The monitor warns
#: at startup when the two are configured into that state.
DEFAULT_HEARTBEAT_INTERVAL_SECONDS: Final[float] = 10.0

#: Seconds without a heartbeat before a worker counts as dead -- THE liveness
#: threshold's DEFAULT, defined once.
#:
#: A default, and not the answer: the answer is the deployment's, and it is
#: ``liveness_grace_seconds`` (``JOBS_LIVENESS_GRACE_SECONDS``, else
#: jobs.toml; see ``config``). This is
#: what every surface falls back to when nothing configured one.
#:
#: The monitor SWEEPS by that number -- it is the monitor that requeues a dead
#: worker's jobs -- and doctor, /metrics, the dashboard and the workers page
#: only REPORT by it. They must agree, because a fleet where the monitor
#: considers a worker alive and every UI calls it dead (or the reverse) gives
#: the operator no true reading anywhere. When this was written out six
#: separate times, raising ``--liveness-grace-seconds`` on the monitor left every UI
#: still calling those workers dead; the config key is the fix for the same
#: defect one level up, since a flag on one daemon was never going to reach
#: the other four processes.
DEFAULT_LIVENESS_GRACE_SECONDS: Final[float] = 60.0

#: Seconds between the live dashboard feed's aggregate snapshots: the feed's
#: whole database cost (one query per interval, shared by every connected
#: dashboard, none while nobody subscribes). A deployment sets it once
#: (``snapshot_interval_seconds`` in jobs.toml, ``JOBS_SNAPSHOT_INTERVAL_SECONDS``) and
#: ``hyper jobs ws --snapshot-interval-seconds`` overrides it for one server.
DEFAULT_SNAPSHOT_INTERVAL_SECONDS: Final[float] = 1.0

#: The engine's loops, one name and one default each, the same whether the
#: loop runs embedded in an application (``JobQueue`` / ``EmbeddedWorkers``,
#: on the housekeeping thread) or as its own process (``hyper jobs worker`` /
#: ``scheduler`` / ``monitor``, whose flags are the same names).
#:
#: ``poll_interval_seconds``: a worker's idle poll -- LISTEN/NOTIFY wakes an
#: idle worker at once; the poll is the fallback for a missed notification.
DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = 5.0

#: ``scheduler_interval_seconds``: the scheduler pass that fires due
#: schedules, and so how late a schedule may fire. Five seconds, embedded and
#: standalone alike: a schedule's lateness must not depend on which process
#: fires it, and ``every_seconds`` periods shorter than a minute are declared
#: (a 15 s heartbeat) -- a 60 s pass would fire them a minute apart. The pass
#: sleeps no longer than to the next due tick it knows of, so the interval is
#: the bound for a schedule added since the last pass. One indexed query per
#: pass.
DEFAULT_SCHEDULER_INTERVAL_SECONDS: Final[float] = 5.0

#: ``monitor_interval_seconds``: the monitor's sweeps (timeouts, dead
#: workers, stuck claims, stranded waiters, retention).
DEFAULT_MONITOR_INTERVAL_SECONDS: Final[float] = 10.0


# =========================================================================
# NOTIFY channels
# =========================================================================
# Every channel the schema can emit on, spelled once. The names are declared
# by ``hyperdjango/jobs/models.py JORB_NOTIFY`` -- as the trigger's TG_ARGV[0] and
# as the branch of ``jorb_notify()`` that builds that channel's payload --
# and a LISTENer that types one of them slightly differently gets no error
# from PostgreSQL at all: LISTEN accepts any identifier, so a typo is a
# subscription to a channel nothing will ever send on, reporting a confident
# zero forever. Named constants make that a NameError at import instead.
#
# ``hyper jobs bench notify`` asserts these against the running database's triggers.

#: A claimable job appeared on a queue some worker has published demand for
#: (payload: {"install", "queue"}). The wakeup an idle worker sleeps on.
CHANNEL_ENQUEUED: Final[str] = "jorb_enqueued"

#: A job somebody is waiting on reached a terminal state (payload:
#: {"install", "id", "state"}). Gated on ``jorb.awaited``, which is what makes
#: wait_for_result() cost nothing when nobody is waiting.
CHANNEL_DONE: Final[str] = "jorb_done"

#: A DAG run somebody is waiting on reached its outcome (payload: {"install",
#: "id", "state"}). Gated on ``jorb_dag.awaited``, the run's own demand latch,
#: which wait_for_dag() sets before its first look.
CHANNEL_DAG_DONE: Final[str] = "jorb_dag_done"

#: A job published an event key (payload: {"install", "job_id", "key"}),
#: gated on the job being awaited.
CHANNEL_EVENT: Final[str] = "jorb_event"

#: A job appended to one of its durable streams (payload: {"install",
#: "job_id", "key"}), gated on the job being awaited exactly like
#: ``jorb_event``. The wakeup a
#: ``read_stream()`` reader parks on between rows.
CHANNEL_STREAM: Final[str] = "jorb_stream"

#: A RUNNING job was asked to stop (payload: {"install", "id"}). The executing
#: worker cancels the task at its next await point.
CHANNEL_CANCEL: Final[str] = "jorb_cancel"

#: A recurring schedule fired (payload: {"install", "schedule_id",
#: "schedule_name", "result", "job_id"}). Ungated: its consumer has no
#: polling fallback.
CHANNEL_SCHEDULE_EXECUTED: Final[str] = "jorb_schedule_executed"

#: How long a receiver that is about to publish "tell me" (a worker about to
#: register and park, a client about to register demand on a job) waits for
#: its LISTENs to be live on the server first. Normally one round trip; past
#: it the receiver goes ahead and relies on its poll.
LISTEN_READY_TIMEOUT_SECONDS: Final[float] = 10.0

#: A NOTIFY payload's fields once its install has been checked.
type Notice = dict[str, Any]


def parse_notice(payload: str) -> Notice | None:
    """A NOTIFY payload's fields, or None when it is not a jobs payload
    (not a JSON object naming its install) -- a malformed payload, which a
    receiver that counts errors counts."""
    try:
        notice = fast_json_loads(payload)
    except ValueError:
        return None
    if not isinstance(notice, dict) or not isinstance(notice.get("install"), str):
        return None
    return notice


def notice_for(install: str, payload: str) -> Notice | None:
    """The fields of a NOTIFY payload about ``install`` (the schema the
    receiver's jobs tables live in, see :func:`install_of`); None for one
    about another install, or one that is not a jobs payload.

    Every channel is database-wide, so every install in the database hears
    every other's notifications. A receiver acts only on what this answers:
    the cancel of another install's job N is not the cancel of this one's.
    """
    notice = parse_notice(payload)
    if notice is None or notice["install"] != install:
        return None
    return notice


async def install_of(database: Database) -> str:
    """The install ``database`` reaches: the schema its jobs tables resolve
    in (``current_schema()``, what the notification trigger names as
    ``TG_TABLE_SCHEMA``)."""
    install: str = await database.query_val("SELECT current_schema()")
    return install


#: The SET-clause fragment every statement that puts a job BACK into 'queued'
#: has to carry, spelled once so the rule is one rule and not six.
#:
#: A pending_key and a debounce_key are held by a row that is QUEUED --
#: jorb_pending_idx is partial on ``state = 'queued'`` and jorb_debounce_idx
#: on ``state = 'queued' AND attempts = 0`` -- so a key's collapse duty ends
#: the first time its row leaves 'queued', and duplicates enqueued afterwards
#: open a NEW window on a NEW row. Every statement that returns the row to
#: 'queued' therefore has to drop the keys, or the row re-enters indexes it has
#: no business being in and takes the new window's row's slot: with a later
#: burst holding the key, the requeue raises a unique violation instead of
#: requeueing. That is not a corner case, it is a batch-poisoner -- one such
#: row aborted the whole statement, so the monitor's dead-worker sweep and a
#: bulk `jobs retry` failed for every OTHER job in the batch too, every cycle,
#: forever.
#:
#: Carried by: the operator requeue (retry, rerun, dead-letter retry), the worker's
#: same-row retry, the worker's RESCHEDULE (Job.reschedule() and durable
#: sleep -- a sleeping job is a queued job), and the monitor's timeout-retry,
#: dead-worker and stuck-claim sweeps. A waiter's wake carries the smaller
#: WAKE_CLEARS_KEYS below.
#:
#: Kept out of it: idempotency_key (jorb_idempotency_idx has no state predicate; the
#: row holds that key for life, which is the promise) and lane (a lane
#: label, not a dedupe key). Statements that requeue from an ATTEMPT rather
#: than from a terminal state cannot violate jorb_debounce_idx -- they ran, so
#: attempts >= 1 -- but they clear the same three columns anyway, because the
#: rule an operator has to hold is "leaving 'queued' ends the key", not "leaving
#: 'queued' ends the key except along these two edges".
REQUEUE_CLEARS_KEYS: Final = """pending_key = NULL,
                debounce_key = NULL,
                debounce_deadline_at = NULL,"""

#: What a WAITER's wake has to carry, and it is a strictly smaller set.
#:
#: 'waiting' is outside jorb_pending_idx, so two waiting rows may legally hold
#: the same pending_key -- and the wake is ONE UPDATE over every waiter of the
#: upstream, so waking both would violate the index and roll the whole statement
#: back, leaving every other waiter of that upstream parked as well. Level-
#: triggered, so it fails again on the monitor's next pass, forever.
#:
#: No debounce columns: a debounced enqueue with waitfor_job/waitfor_group is
#: refused at the door (client._NO_DEBOUNCE_WAITFOR), precisely because the
#: collapse window is held by a QUEUED row, so a waiting row never carries one.
WAKE_CLEARS_KEYS: Final = "pending_key = NULL,"


#: Discard the durable state of the jobs whose ids statement 1 returned.
#:
#: A SEPARATE STATEMENT from the requeue, and the pair runs inside one explicit
#: transaction (``requeue_job``). It used to be a CTE hanging off the requeue --
#: one statement, so "the wipes and the requeue commit together and no re-claim
#: can land between them" -- and that reasoning was right about the re-claim and
#: wrong about the writer already in flight. Every CTE of a statement reads ONE
#: snapshot, taken when the statement began. A rerun that has to WAIT on the row
#: lock (an append is mid-transaction, holding the job row ``FOR SHARE``) still
#: deletes against the snapshot it took before the wait, so the rows that writer
#: commits while the UPDATE blocks survive the wipe -- and the "fresh" run then
#: appends after them, which is exactly the concatenated-stream failure the wipe
#: exists to prevent. Reproduced.
#:
#: Two statements in one transaction fixes it without giving anything up. The
#: requeue's row lock is held until COMMIT, so no re-claim can land between them
#: -- that guarantee came from the lock, never from the statement count. And
#: statement 2 takes a FRESH READ COMMITTED snapshot, so it sees every write that
#: committed while statement 1 was waiting for the lock those writers held.
WIPE_DURABLE_STATE_SQL: Final = (
    "DELETE FROM jorb_step WHERE job_id = ANY($1::bigint[])",
    "DELETE FROM jorb_stream WHERE job_id = ANY($1::bigint[])",
)


def build_requeue_sql(
    allowed_states: tuple[str, ...] = ("dead_lettered",),
    *,
    many: bool = False,
    selection: str | None = None,
) -> str:
    """SQL that puts a terminal/in-flight job back in the queue.

    Jobs keep ONE row for life: a retry (automatic or operator-driven)
    requeues the same row, the per-attempt audit trail lives in
    jorb_history, and run_epoch fences any stale execution out of writing
    results or checkpoints.

    The requeue bumps run_epoch itself rather than leaving that to the next
    claim. Otherwise the abandoned execution keeps the current epoch for the
    whole window between requeue and re-claim, and statements guarded ONLY by
    the epoch -- recording a DXE checkpoint, setting a timeout -- would still
    apply, letting a job the platform has given up on write checkpoints for
    the attempt that replaces it. Terminal writes were never exposed: they
    also guard on ``lifecycle.IN_FLIGHT_STATES``. Checkpoints are loaded
    without an epoch filter, so bumping costs no resume capability.

    THIS IS STATEMENT 1 OF THE "FRESH" RERUN, whose second statement is
    ``WIPE_DURABLE_STATE_SQL`` and whose transaction is opened by
    ``requeue_job``. A resume replays checkpoints regardless of epoch, so a
    re-RUN ("do it again anyway", repeating side effects) must discard them or
    the durable job would fast-forward over the very work it was asked to redo.
    The streams go with them because a stream position is assigned as "one past
    the highest this key holds": keeping the old rows would have the fresh run's
    first ``stream_write`` land at seq N instead of 0, so every reader of the
    re-run would be handed the previous run's output with the new run appended
    to it -- one stream claiming to be two runs. Retry and ``rerun --resume``
    leave both (that IS resume: the fast-forwarded ``stream_write`` checkpoints
    append nothing, so the rows the first attempt wrote are the only copy there
    will ever be).

    A JOB WITH AN UNMET DEPENDENCY GOES BACK TO 'waiting', NOT TO 'queued'.
    ``cancelled`` and ``dead_lettered`` are both retryable, and a row parked in
    'waiting' can reach either -- an operator cancels it, or the monitor's
    unsatisfiable-waiter sweep does (monitor.CANCEL_UNSATISFIABLE_WAITERS_SQL).
    Requeueing such a row straight into 'queued' hands it to ``jorb_claim``,
    which never reads the waitfor columns: the job then RUNS while its upstream
    is still running, or while its upstream does not exist at all. Reproduced.
    So the target state is a CASE: a row that still carries a ``waitfor_job``
    or a ``waitfor_group`` re-enters 'waiting' and is released by the SAME
    machinery that released it the first time -- the worker's edge-triggered
    wake (``STMTS['enqueue-next-self-finished']`` /
    ``['enqueue-next-if-peer-group-is-finished']``) when the upstream
    finishes, or the monitor's level-triggered
    ``sweep_stranded_waiters`` when the edge has already fired -- and
    re-cancelled by the unsatisfiable sweep when the upstream is gone for
    good.

    A DAG run's job (``dag_id`` set) requeued out of a terminal state goes
    back to 'waiting' too, for the same reason: it is released only through
    its run's gate -- every upstream edge in ``jorb_dependency`` finished, the
    run admitted, a ``max_active_jobs`` slot free -- and the
    ``jorb_dag_complete`` trigger, which fires on exactly this terminal ->
    waiting transition, opens that gate in the same statement when it holds
    (``jorb_release_dag``).

    The waitfor columns are NOT consulted for whether the dependency is
    already SATISFIED, deliberately. A retried waiter whose upstream finished
    long ago parks for at most one monitor cycle (10s by default) before the
    level sweep queues it, and paying that costs one correlated subquery per
    requeued row instead of a column read. The alternative -- deciding
    satisfaction here -- would put a second copy of the wake predicate in a
    statement that is not the wake, and the two would drift.

    THE DEDUPE KEYS ARE CLEARED, always. A pending_key and a debounce_key are
    held by a QUEUED row and their collapse duty is over the first time the row
    leaves 'queued' (jorb_pending_idx and jorb_debounce_idx say so with their
    predicates). A requeue puts the row BACK into 'queued', so a row that
    carried its key across would re-enter those unique indexes -- and if a
    later burst has since opened a new window on the same key, the requeue
    itself raises a unique violation, inside a failure handler or in the middle
    of a batch. Cleared here, a retry can never be refused for a key whose job
    it already is, and the new window's row is left alone. (idempotency_key is NOT
    cleared: its index has no state predicate, the row holds it for life, and
    the promise is that no second row exists while this one does.)

    A PARKED WAIT'S COLUMNS ARE CLEARED (jorb.wake_on and its three
    companions): the requeued attempt replays to its wait and parks again if
    it must, while a DAG node sent back to 'waiting' still carrying them would
    read as parked on a wait to its run's gate and never be released.

    Parameters: $1 job_id, $2 delay (interval), $3 reset_errors (bool).
    With ``selection`` (a predicate over ``jorb`` whose own parameters are
    $1..$3, :data:`DEAD_LETTER_WHERE`) the rows are the ones it names and
    the delay and reset_errors are $4 and $5.
    """
    states = ", ".join(f"'{s}'" for s in allowed_states)
    # A DAG run's job requeued out of a TERMINAL state re-enters its run's
    # gate (see above). One requeued out of an in-flight state (the monitor's
    # sweeps) had already been released, and goes back to 'queued'.
    dag_arm = (
        " OR dag_id IS NOT NULL"
        if set(allowed_states) <= set(lifecycle.TERMINAL_STATES)
        else ""
    )
    delay_param, reset_param = ("$4", "$5") if selection is not None else ("$2", "$3")
    if selection is not None:
        target = f"id IN (SELECT id FROM jorb WHERE {selection})"
    else:
        target = "id = ANY($1::bigint[])" if many else "id = $1::bigint"
    requeue = f"""UPDATE jorb
            SET state = CASE
                    WHEN waitfor_job IS NOT NULL OR waitfor_group IS NOT NULL{dag_arm}
                    THEN 'waiting'::text
                    ELSE 'queued'::text
                END,
                run_epoch = run_epoch + 1,
                run_at = now() + {delay_param}::interval,
                error_count = CASE WHEN {reset_param} THEN 0 ELSE error_count END,
                error_message = CASE WHEN {reset_param} THEN NULL ELSE error_message END,
                error_backtrace = CASE WHEN {reset_param} THEN NULL ELSE error_backtrace END,
                result = NULL,
                finished_at = NULL,
                timeout_at = NULL,
                cancel_requested = FALSE,
                wake_on = NULL,
                wake_target = NULL,
                wake_key = NULL,
                wake_at = NULL,
                {REQUEUE_CLEARS_KEYS}
                updated_at = now()
            WHERE {target}
              AND state IN ({states})
            RETURNING id"""
    return requeue


@dataclass(frozen=True, slots=True)
class DeadLetterSelection:
    """Which dead-lettered jobs an operator verb acts on: the jobs among
    ``job_ids`` (None: any), on ``queue`` (None: any), of ``job_name`` (None:
    any) -- every condition given, all of them. :data:`ALL_DEAD_LETTERS` is
    every one; :data:`DEAD_LETTER_WHERE` is the predicate, its parameters
    :meth:`params` ($1 ids, $2 queue, $3 job name)."""

    job_ids: tuple[int, ...] | None = None
    queue: str | None = None
    job_name: str | None = None

    def params(self) -> tuple[list[int] | None, str | None, str | None]:
        return (
            None if self.job_ids is None else list(self.job_ids),
            self.queue,
            self.job_name,
        )

    @property
    def everything(self) -> bool:
        """It names no condition: every dead-lettered job."""
        return self.job_ids is None and self.queue is None and self.job_name is None


#: Every dead-lettered job.
ALL_DEAD_LETTERS: Final = DeadLetterSelection()

#: The rows a :class:`DeadLetterSelection` names ($1..$3 its params()).
DEAD_LETTER_WHERE: Final = (
    "state = 'dead_lettered' "
    "AND ($1::bigint[] IS NULL OR id = ANY($1::bigint[])) "
    "AND ($2::text IS NULL OR queue = $2::text) "
    "AND ($3::text IS NULL OR job_name = $3::text)"
)


async def requeue_dead_letters(
    db: Database,
    selection: DeadLetterSelection,
    *,
    delay: datetime.timedelta | None = None,
) -> list[int]:
    """Requeue the dead-lettered jobs ``selection`` names with a fresh error
    budget, as ONE statement (the requeue :func:`build_requeue_sql` writes,
    over the selection); the ids requeued, in id order. The state guard is
    the predicate's: only a dead-lettered row moves."""
    sql = build_requeue_sql(("dead_lettered",), selection=DEAD_LETTER_WHERE)
    rows = await db.query(
        sql, *selection.params(), delay or datetime.timedelta(0), True
    )
    return sorted(r["id"] for r in rows)


#: States a RETRY may start from. Retry means "this job did not succeed;
#: run it again", so a job that already finished is deliberately excluded —
#: re-running successful work risks duplicate side effects and must be an
#: explicit decision (see ``rerun_job``).
RETRYABLE_STATES: tuple[str, ...] = ("dead_lettered", "cancelled")

#: States a RE-RUN may start from: any terminal state, including success.
#: This is the operator's "do it again anyway" verb.
RERUNNABLE_STATES: tuple[str, ...] = ("dead_lettered", "cancelled", "finished")


#: Re-prioritise a job that has not been matched to a worker yet.
#:
#: NOT wrapped in a verb the way the app_version twin below it is, and the
#: asymmetry is the point: a priority is checked against the CALLER's
#: deployment ceiling (a client's declared ``priority_ceiling``, an AdminAPI's,
#: the CLI's), and this module is handed a connection and no deployment. So
#: the SQL is shared -- the state guard is the part that must not drift -- and
#: the validation stays with whoever knows the ceiling.
UPDATE_PRIORITY_SQL: Final = f"""UPDATE jorb SET priority = $2, updated_at = now()
             WHERE id = $1 AND state IN ({lifecycle.PRE_CLAIM_STATES_SQL})"""

#: Re-prioritise a LIST of jobs, one statement -- derived from the single-row
#: form by the same ``.replace`` idiom :data:`CANCEL_MANY_SQL` uses, so the
#: state guard cannot be right in one and wrong in the other. A bulk edit
#: getting a different guard from the single edit is not a hypothetical: it is
#: how ``JobClient.bulk_update_priority`` came to carry its own copy. It
#: answers each edited job's claim gates (``operating.set_priorities``).
UPDATE_PRIORITY_MANY_SQL: Final = (
    UPDATE_PRIORITY_SQL.replace("WHERE id = $1", "WHERE id = ANY($1::bigint[])")
    + " RETURNING id, priority, app_version"
)

#: Re-pin (or unpin) a job that has not been matched to a worker yet. The
#: state guard is ``lifecycle.PRE_CLAIM_STATES``, which is where the argument
#: for it lives -- ``app_version`` is a CLAIM GATE, so editing it after the
#: claim decides nothing and editing a terminal job's rewrites history.
UPDATE_APP_VERSION_SQL: Final = f"""UPDATE jorb SET app_version = $2, updated_at = now()
             WHERE id = $1 AND state IN ({lifecycle.PRE_CLAIM_STATES_SQL})"""


async def update_job_app_version(
    db: Database,
    job_id: int,
    app_version: str | None,
) -> bool:
    """Re-pin (or unpin) a job that has not been claimed yet.

    THE re-pin verb for every surface -- ``JobClient``, ``AdminAPI``, the CLI
    -- so no surface can validate differently or guard on different states,
    which is the model ``retry_job`` sets for the requeue verbs. ``None``
    CLEARS the pin, making the job claimable by every live worker again: the
    remedy for a job stranded by a deploy that has moved on.

    THE VALIDATOR'S RETURN VALUE IS WHAT GETS WRITTEN, not the argument. The
    validator is the one place that decides what a version pin may be, and a
    caller that passed the argument through instead would drift from every
    other surface the day it normalises anything.

    Unlike the priority twin there is no ceiling to check against: nothing the
    platform can read says which builds a fleet is ABOUT to run, so a version
    no worker advertises yet is a legitimate pin -- that is what a deploy in
    progress looks like. What makes it safe is that the stranding is loud:
    doctor's unclaimable sweep, ``jobs why`` and every idle worker's log all
    name it.

    Returns True if the row was updated, False if the job does not exist or
    has already left the queue. Raises ValueError for a version an enqueue
    would also refuse (see ``enqueue_rules.validate_app_version``).
    """
    moved = await db.execute(
        UPDATE_APP_VERSION_SQL, job_id, validate_app_version(app_version)
    )
    return moved > 0


async def retry_job(
    db: Database,
    job_id: int,
    *,
    delay: datetime.timedelta | None = None,
    reset_errors: bool = True,
) -> int | None:
    """Retry a job that did not succeed (dead_lettered or cancelled).

    THE retry verb for every surface — client, admin API, CLI, websocket —
    so no surface can be more permissive than another. Returns the job id,
    or None if the job was not in a retryable state.
    """
    return await requeue_job(
        db,
        job_id,
        delay=delay,
        reset_errors=reset_errors,
        allowed_states=RETRYABLE_STATES,
    )


async def retry_jobs(
    db: Database,
    job_ids: list[int],
    *,
    delay: datetime.timedelta | None = None,
    reset_errors: bool = True,
) -> list[int]:
    """retry_job() over a list, as ONE statement.

    Same guard, same semantics, same bumped fence — the only difference is
    `id = ANY($1)` instead of a round trip per id, which is what makes a
    thousand-job dead-letter retry one statement instead of a thousand. Returns the
    ids actually requeued (jobs keep their id across retries), omitting any
    that were not in a retryable state.
    """
    if not job_ids:
        return []
    if delay is None:
        delay = datetime.timedelta(0)
    rows = await db.query(
        build_requeue_sql(RETRYABLE_STATES, many=True), job_ids, delay, reset_errors
    )
    return [r["id"] for r in rows]


async def rerun_job(
    db: Database,
    job_id: int,
    *,
    delay: datetime.timedelta | None = None,
    reset_errors: bool = True,
    fresh: bool = True,
) -> int | None:
    """Run a terminal job again, INCLUDING one that already finished.

    Separate from :func:`retry_job` on purpose: re-running successful work
    repeats its side effects, so callers must ask for it by name.

    ``fresh`` (the default) discards the job's DXE checkpoint log AND its
    durable streams so the run actually re-executes -- a durable job's
    checkpoints are replayed with no epoch filter, so without the wipe a rerun
    would fast-forward over the very steps it was asked to redo and repeat
    nothing. The streams go with the checkpoints because a stream position is
    "one past the highest this key holds": left in place, the fresh run's first
    ``stream_write`` would land after the previous run's rows and every reader
    would be handed both runs concatenated as one. Pass ``fresh=False`` to keep
    both, i.e. RESUME an interrupted durable job from where it stopped rather
    than restart it -- the completed ``stream_write`` checkpoints fast-forward
    and append nothing, so the first attempt's rows are the run's only copy.

    The requeue and the wipe run as two statements in ONE transaction, so a
    writer that was mid-append when the rerun started is waited out and then
    wiped along with everything else (``WIPE_DURABLE_STATE_SQL``).
    """
    return await requeue_job(
        db,
        job_id,
        delay=delay,
        reset_errors=reset_errors,
        allowed_states=RERUNNABLE_STATES,
        wipe_checkpoints=fresh,
    )


async def requeue_job(
    db: Database,
    job_id: int,
    *,
    delay: datetime.timedelta | None = None,
    reset_errors: bool = True,
    allowed_states: tuple[str, ...] = RETRYABLE_STATES,
    wipe_checkpoints: bool = False,
) -> int | None:
    """Low-level requeue used by :func:`retry_job` and :func:`rerun_job`,
    and by the monitor (which requeues in-flight states). Prefer the named
    verbs; pass ``allowed_states`` only for a genuinely different guard.

    ``wipe_checkpoints`` discards the job's DXE checkpoint log and its durable
    streams so the next attempt re-executes from the start and streams from
    seq 0; retry leaves both to resume. The requeue and the wipe are TWO
    statements in ONE transaction -- ``WIPE_DURABLE_STATE_SQL`` says why that
    is stronger than the single CTE it replaced.

    ``allowed_states`` IS A BOUNDARY, not a preference. Every state in it must
    be one a requeue may legally leave (``lifecycle.LEGAL_TRANSITIONS``), and a
    caller that widens it to an in-flight state is asserting that the execution
    it is stepping on is genuinely gone -- the epoch bump fences that execution
    out of writing, but nothing here waits for it to notice. The monitor's
    sweeps pass in-flight states on exactly that basis (a dead heartbeat, an
    expired grace period); an operator surface should not.

    Returns the job id, or None if it wasn't in an allowed state."""
    if delay is None:
        delay = datetime.timedelta(0)
    sql = build_requeue_sql(allowed_states)
    if not wipe_checkpoints:
        plain: int | None = await db.query_val(sql, job_id, delay, reset_errors)
        return plain
    async with db.transaction():
        requeued: int | None = await db.query_val(sql, job_id, delay, reset_errors)
        if requeued is None:
            return None
        for wipe in WIPE_DURABLE_STATE_SQL:
            await db.execute(wipe, [requeued])
        return requeued


# =========================================================================
# Fork: a NEW job from an existing job's checkpoint prefix
# =========================================================================
# Retry and re-run keep ONE row (see build_requeue_sql). A FORK does not: it
# inserts a second row that re-executes the source's work from step N, with
# steps 1..N-1 copied in as its own checkpoints so they fast-forward. The
# source is never touched -- not its state, not its epoch, not its steps --
# which is what makes forking a RUNNING job safe and forking a FINISHED one
# non-destructive.
#
# ONE STATEMENT, so the row and its checkpoint prefix commit together and no
# claim can land in between: a fork whose row existed before its checkpoints
# would be claimable by a worker that then re-executed the very steps the
# fork was asked to skip. It also means every read here -- the source row,
# the step count, the prefix itself -- comes from ONE snapshot, which is the
# whole of what "as of the fork" means when the source is still running.
#
# THE GUARD IS IN THE SQL, not in a preceding SELECT: `from_step` is checked
# against the same snapshot that copies, so a source that gains a step
# between two round trips cannot make the refusal (or the acceptance) a lie.
# When the guard refuses, `forked` inserts nothing, `copied` copies nothing,
# and the outer SELECT still reports the recorded step count -- so the
# caller can name it in the error.
#
# COPIED CHECKPOINTS GET run_epoch 0, not the epoch that produced them. A
# jorb_step row's run_epoch says which attempt of ITS job wrote it, and no
# attempt of the fork wrote these -- 0 is below every epoch the fork will
# ever run at (the first claim bumps it to 1), so the prefix reads as
# "predates this job's first attempt", which is exactly what it is. Carrying
# the source's epochs over would have the fork's step table claim attempts
# that never happened. Nothing depends on the value: LOAD_STEPS_SQL replays
# checkpoints with no epoch filter, the same property `rerun --resume`
# relies on. Provenance lives in jorb.forked_from and in the fork's own
# history row.
#
# THE TAG ROWS ARE COPIED (jorb_tag, in `tagged`), as the labelling columns
# are. NOTHING ELSE IS COPIED. Streams, events and mailbox messages are the
# SOURCE's output and stay with it (docs/DXE.md spells out what that means
# for a fast-forwarded stream write).
#
# Params: $1 source job id, $2 from_step (1-based), $3 queue override or
# NULL, $4 priority override or NULL, $5 kwargs override or NULL, $6 the
# fork's own app_version or NULL.
FORK_JOB_SQL = """
    WITH src AS (
        SELECT * FROM jorb WHERE id = $1
    ), recorded AS (
        SELECT COALESCE(max(step_seq), 0)::int AS steps,
               (count(*) FILTER (WHERE step_seq < $2::int))::int AS prefix
          FROM jorb_step WHERE job_id = $1
    ), forked AS (
        INSERT INTO jorb (
            job_name, kwargs, queue, priority, capability, uid, admin_data,
            state, forked_from, lane, owner, app_version,
            fork_from_step, fork_steps_copied,
            tenant_kind, tenant_id, tenant_hierarchy, tenant_slug, trace,
            save_result, use_result_from, retry_strategy, max_attempts,
            retry_delay_seconds, max_retry_delay_seconds, retry_backoff, timeout_seconds,
            on_timeout
        )
        SELECT src.job_name,
               COALESCE($5::jsonb, src.kwargs),
               COALESCE($3::text, src.queue),
               COALESCE($4::int, src.priority),
               src.capability,
               src.uid,
               src.admin_data,
               'queued'::text,
               src.id,
               -- INHERITED, unlike the three dedupe keys below it in the
               -- docstring: a lane says WHOSE work this is, not
               -- WHICH piece of work it is, so a tenant's fork is still that
               -- tenant's job and still counts against that tenant's lane.
               -- Same reasoning that carries uid and tags across.
               src.lane,
               -- The owner too, for the same reason: whose pending work it is.
               -- A fork is an operator verb, not an enqueue, so the owner's
               -- limit does not refuse it; the fork counts from then on.
               src.owner,
               -- NOT INHERITED, and the contrast with the line above is the
               -- point: a lane says whose work this is, an
               -- app_version says which BUILD may run it -- and the main
               -- reason to fork is to re-run the work under new code. A fork
               -- that inherited the source's pin would be stranded by the
               -- deploy the operator just made, which is the failure this
               -- whole feature exists to make impossible to miss. So the fork
               -- is unpinned unless the caller pins it, and the caller who
               -- wants the source's pin passes the source's version.
               $6::text,
               -- Where this fork starts and what came with it: written once,
               -- here, and read by the worker to load the copied checkpoints
               -- on the fork's first attempt.
               $2::int,
               recorded.prefix,
               -- The tenant and the trace the work runs inside, and the
               -- result, retry and timeout policy, describe the WORK, so the
               -- fork runs under the same ones. `idempotent` is not copied:
               -- it is stamped by each attempt as it starts running.
               src.tenant_kind,
               src.tenant_id,
               src.tenant_hierarchy,
               src.tenant_slug,
               src.trace,
               src.save_result,
               src.use_result_from,
               src.retry_strategy,
               src.max_attempts,
               src.retry_delay_seconds,
               src.max_retry_delay_seconds,
               src.retry_backoff,
               src.timeout_seconds,
               src.on_timeout
          FROM src, recorded
         WHERE $2::int <= recorded.steps + 1
        RETURNING id, queue, priority
    ), copied AS (
        INSERT INTO jorb_step (job_id, step_seq, name, output, error,
                               run_epoch, started_at, finished_at)
        SELECT forked.id, s.step_seq, s.name, s.output, s.error,
               0, s.started_at, s.finished_at
          FROM jorb_step s, forked
         WHERE s.job_id = $1 AND s.step_seq < $2::int
        RETURNING 1
    ), tagged AS (
        -- The source's tags, as of the same snapshot: the labels say WHOSE
        -- work this is, like uid and lane, so the fork carries them.
        INSERT INTO jorb_tag (job_id, key, kind, text_value, int_value,
                              float_value, bool_value)
        SELECT forked.id, t.key, t.kind, t.text_value, t.int_value,
               t.float_value, t.bool_value
          FROM jorb_tag t, forked
         WHERE t.job_id = $1
    )
    SELECT (SELECT count(*) FROM src)::int      AS source_exists,
           (SELECT steps FROM recorded)         AS recorded_steps,
           (SELECT id FROM forked)              AS job_id,
           (SELECT queue FROM forked)           AS queue,
           (SELECT priority FROM forked)            AS priority,
           (SELECT count(*) FROM copied)::int   AS steps_copied
"""

#: The first step whose checkpoint recorded a FAILURE — where "fork from the
#: failure" starts. A step that failed and then succeeded on a later attempt
#: has no error recorded (RECORD_STEP_SQL never lets an error overwrite a
#: committed success), so this finds the step whose recorded OUTCOME is a
#: failure and not merely one that ever raised.
#:
#: Asked together with "does this job exist at all?", because a job with no
#: steps and a job with no such id both answer NULL here and they need
#: different messages.
FIRST_FAILED_STEP_SQL = """
    SELECT (SELECT count(*) FROM jorb WHERE id = $1)::int AS source_exists,
           (SELECT min(step_seq)::int FROM jorb_step
             WHERE job_id = $1 AND error IS NOT NULL) AS failed_step
"""


#: SQLSTATE foreign_key_violation (class 23, integrity).
_FOREIGN_KEY_VIOLATION: Final = "23503"


class ForkRefused(ValueError):
    """A fork was asked for that the platform will not create.

    A ValueError because every case is the caller's argument being wrong
    about a fact the database holds — no such job, a step the source never
    recorded, a failure to fork from that never happened — and each carries
    the number that makes it actionable.
    """


def _no_such_job(job_id: int) -> ForkRefused:
    """The refusal both fork verbs make about an id that is not there."""
    return ForkRefused(f"job {job_id} not found, so there is nothing to fork")


async def fork_job(
    db: Database,
    job_id: int,
    *,
    from_step: int = 1,
    queue: str | None = None,
    priority: int | None = None,
    kwargs_override: dict[str, Any] | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Fork ``job_id`` into a NEW job that starts at ``from_step``.

    THE fork verb for every surface (client, admin API, `hyper jobs jobs fork`).
    WHAT THAT DOES AND DOES NOT COVER, exactly, because "no surface can fork on
    terms another would refuse" was an overstatement:

    * ENFORCED HERE, for every surface: ``from_step >= 1``, the source existing,
      ``from_step`` within the source's recorded steps + 1, the source not being
      deleted underneath the fork, and ``app_version`` (empty and over-long,
      via :func:`enqueue_rules.validate_app_version` -- one call, here, rather
      than one per wrapper).
    * LEFT TO THE WRAPPERS: ``priority``. The ceiling a priority is checked
      against is a property of the CALLER's deployment (a client's declared
      ``priority_ceiling``, an AdminAPI's, the CLI's ``--priority-ceiling`` or config), and
      this function is handed a connection and no deployment. Moving the check
      here would mean either inventing a default ceiling that silently differs
      from the caller's or plumbing one through every call -- so it stays where
      the number lives. Every wrapper does check it, with the same
      ``enqueue_rules.validate_priority``.

    ``from_step`` is 1-based and names the step the fork EXECUTES first:
    ``1`` (the default) copies no checkpoints and re-runs the whole job under
    a new id, ``4`` copies steps 1-3 and fast-forwards them.

    The source may be in any state; a fork never touches it. Forking a job
    that is still running is allowed and takes the prefix as of this
    statement's snapshot — the source's step log may keep growing afterwards,
    and the fork will not see the later rows.

    What the new row inherits: job_name, kwargs (or ``kwargs_override``),
    queue and priority (or the overrides), capability, the tenant columns,
    ``uid``, tags, ``lane`` (all of them say WHOSE work it is, so a
    tenant's fork is still that tenant's job and stays in their fair-share
    lane), the trace, the caller's admin_data, and the result, retry and
    timeout columns -- that policy describes the WORK, so the fork runs under
    the same rules. It records its own origin in ``fork_from_step`` and
    ``fork_steps_copied``. What it does not inherit: pending_key,
    idempotency_key and debounce_key
    (identity and dedupe; two live rows sharing an idempotency key would make
    it mean nothing, and an idempotency_key promises exactly that there is only
    one), schedule_id (no schedule fired this), dag_id / waitfor_* / run_group (a
    fork belongs to no DAG, group or dependency edge of the original's), and
    every execution counter — it starts queued at run_epoch 0 with no errors
    and no result.

    ``app_version`` is the fork's OWN pin and defaults to None, unpinned —
    the source's is deliberately not inherited, because a fork usually exists
    to re-run the work under NEW code and inheriting the pin would strand it
    on the build that just went away. A caller who really wants the source's
    pin reads it and passes it.

    Returns ``{"job_id", "source_job_id", "from_step", "steps_copied",
    "queue", "priority"}``.

    Raises ForkRefused when there is no such job, when ``from_step`` is below
    1, when it exceeds the source's recorded step count + 1 (there is no
    prefix to copy that far, so the request is a typo rather than a fork), or
    when the source is DELETED while the fork is being written. Raises
    ValueError for an empty or over-long ``app_version``.
    """
    if from_step < 1:
        raise ForkRefused(
            f"from_step must be at least 1 (steps are numbered from 1); got {from_step}"
        )
    try:
        row = await db.query_one(
            FORK_JOB_SQL,
            job_id,
            from_step,
            queue,
            priority,
            kwargs_override,
            validate_app_version(app_version),
        )
    except IntegrityError as e:
        if e.sqlstate != _FOREIGN_KEY_VIOLATION:
            raise
        # `forked_from REFERENCES jorb (id)`, and the only way the reference can
        # fail is a concurrent DELETE of the very source this statement read: a
        # retention sweep or `jobs delete` committing between this snapshot
        # (which found the source, so `src` had a row) and the FK check at the
        # end of the insert. Reported as the refusal it is -- the caller's
        # argument turned out not to name a job any more, which is exactly what
        # `_no_such_job` says, only later -- rather than as a raw
        # foreign-key violation naming a column no caller passed.
        raise ForkRefused(
            f"source job {job_id} was deleted while forking, so the fork has "
            f"nothing to descend from and nothing was written; the source was "
            f"there when this statement began (retention or an operator delete "
            f"committed underneath it)"
        ) from e
    if not row["source_exists"]:
        raise _no_such_job(job_id)
    if row["job_id"] is None:
        recorded = row["recorded_steps"]
        raise ForkRefused(
            f"job {job_id} recorded {recorded} step(s), so a fork may start at "
            f"step {recorded + 1} at the latest; got {from_step}"
        )
    return {
        "job_id": row["job_id"],
        "source_job_id": job_id,
        "from_step": from_step,
        "steps_copied": row["steps_copied"],
        "queue": row["queue"],
        "priority": row["priority"],
    }


async def fork_job_from_failure(
    db: Database,
    job_id: int,
    *,
    queue: str | None = None,
    priority: int | None = None,
    kwargs_override: dict[str, Any] | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """:func:`fork_job` from the first step that FAILED.

    The incident verb: fix the code, fork the job from the step that broke,
    and every step before it fast-forwards from its recorded output instead
    of running again.

    Raises ForkRefused when no step of ``job_id`` has a recorded error —
    including when the job dead-lettered OUTSIDE any step, which is a real
    condition with a different answer (`jobs steps` shows what ran; name the
    step with ``from_step``).
    """
    row = await db.query_one(FIRST_FAILED_STEP_SQL, job_id)
    if not row["source_exists"]:
        raise _no_such_job(job_id)
    failed: int | None = row["failed_step"]
    if failed is None:
        raise ForkRefused(
            f"job {job_id} has no failed step recorded, so there is no failure "
            f"to fork from — `hyper jobs jobs steps {job_id}` shows what ran"
        )
    return await fork_job(
        db,
        job_id,
        from_step=failed,
        queue=queue,
        priority=priority,
        kwargs_override=kwargs_override,
        app_version=app_version,
    )


#: THE queue-statistics query. Every surface that reports per-queue,
#: per-state counts reads it from here (client ``queue_stats``/``list_queues``,
#: ``AdminAPI.queue_stats``) so no two surfaces can disagree about what a
#: number means. Parameters: $1 = the recency window as an interval,
#: $2 = a queue name, or NULL for every queue. Every arm returns
#: ``(queue, state text, n bigint)``.
#:
#: TWO THINGS THE SHAPE ENCODES.
#:
#: 1. LIVE STATES EXACTLY, TERMINAL STATES WITHIN A WINDOW. Live work
#:    (queued/scheduled/claimed/running/waiting) is bounded by work in
#:    progress however big the table gets; the terminal states are bounded by
#:    nothing at all. "How many jobs finished, EVER" is an audit question for
#:    SQL, not a number a dashboard asks for on a timer, so the terminal arm
#:    counts only what landed inside $1. One arm per partial index, rather
#:    than a single GROUP BY, is also what keeps this off a scan of the whole
#:    table: a predicate spanning several states matches none of the partial
#:    indexes and collapses into a sequential scan.
#:
#: 2. 'queued' IS SPLIT FROM 'scheduled'. A job whose ``run_at`` is still
#:    in the future -- a retry backoff, an enqueue-at -- is not backlog. It is
#:    exactly where it was asked to be, and counting it as queued makes a
#:    healthy install look like a stuck one, which is the number an operator
#:    pages on. So:
#:
#:      state="queued"     claimable RIGHT NOW.
#:      state="scheduled"  deliberately parked in the future. Not a backlog.
#:
#:    The split is also what gives BOTH halves a real index condition against
#:    ``jorb_claim_idx`` (queue, priority, run_at) instead of a bare
#:    ``state = 'queued'`` filter whose index-only-ness depends on when
#:    autovacuum last ran. ``metrics.PROM_SQL_LIVE_STATES`` and
#:    ``live_feed.SNAPSHOT_SQL`` ask the same two questions with the
#:    same predicates and emit the same two state names (their strings stay
#:    separate because their plans are pinned and they carry extra columns);
#:    web_admin's comment has the full planner history.
#:
#: $2 is written as an OR-NULL predicate, which trades the index *condition*
#: for a filter over each partial index's bounded live set -- the price of one
#: query shape serving both "this queue" and "all queues".
QUEUE_STATS_SQL = f"""
    SELECT queue, 'queued' AS state, COUNT(*)::bigint AS n
      FROM jorb
     WHERE state = 'queued' AND run_at <= now()
       AND ($2::text IS NULL OR queue = $2)
     GROUP BY queue
    UNION ALL
    SELECT queue, 'scheduled', COUNT(*)::bigint
      FROM jorb
     WHERE state = 'queued' AND run_at > now()
       AND ($2::text IS NULL OR queue = $2)
     GROUP BY queue
    UNION ALL
    SELECT queue, state::text, COUNT(*)::bigint
      FROM jorb
     WHERE state IN ({lifecycle.IN_FLIGHT_STATES_SQL})
       AND ($2::text IS NULL OR queue = $2)
     GROUP BY queue, state
    UNION ALL
    SELECT queue, 'waiting', COUNT(*)::bigint
      FROM jorb
     WHERE state = 'waiting' AND ($2::text IS NULL OR queue = $2)
     GROUP BY queue
    UNION ALL
    SELECT queue, state::text, COUNT(*)::bigint
      FROM jorb
     WHERE state IN ('finished', 'dead_lettered', 'cancelled')
       AND COALESCE(finished_at, updated_at) >= now() - $1::interval
       AND ($2::text IS NULL OR queue = $2)
     GROUP BY queue, state
"""

#: Every queue's control row, in name order: the pause flag and the limits the
#: claim path enforces.
#:
#: Here rather than in ``AdminAPI`` because it has TWO readers that cannot
#: share an object: ``AdminAPI.list_queue_controls`` (which holds a
#: Connection) and ``LiveFeed.get_queue_controls`` (which holds a
#: Pool). The dashboard server deliberately does not import the admin API --
#: its dependencies are this module, ``client`` and ``lifecycle``, and nothing
#: it does is an admin operation -- so making it construct an AdminAPI to read
#: four columns would invert that arrow for a single SELECT. A constant both
#: import inverts nothing and still leaves one statement.
#:
#: ``SELECT *`` on purpose: this is a small control table read by name, both
#: callers project the columns they want in Python, and a column list here
#: would be a third place to update when the control plane grows a knob.
QUEUE_CONTROLS_SQL: Final = "SELECT * FROM jorb_queue ORDER BY name"

#: The live jobs one owner has on one queue: what jorb_queue.max_pending_per_owner
#: is compared with (jorb_admit_owners counts the same rows under the owner's
#: lock). Served by jorb_owner_live_idx: the literal state list is its predicate,
#: interpolated for the reason lifecycle.LIVE_STATES_SQL gives. ($1 queue, $2 owner)
PENDING_FOR_OWNER_SQL: Final = (
    "SELECT count(*) FROM jorb WHERE queue = $1 AND owner = $2 "
    f"AND state IN ({lifecycle.LIVE_STATES_SQL})"
)

#: Every circuit breaker, with whether it holds its class now (the claim's own
#: test: open inside the recovery window, or half-open under a live lease, on a
#: queue whose breaker is on), when an open one may next be probed, and -- for
#: a circuit that is not closed -- how many of its class's jobs are queued
#: behind it, beside the queue's threshold and failure window (NULL:
#: consecutive counting). ($1 queue or NULL, $2 include closed circuits)
_CIRCUIT_COLUMNS: Final = """
    SELECT c.queue, c.job_name, c.state, c.failure_count, c.last_failure_at,
           c.opened_at, c.probe_job_id, c.probe_expires_at, c.probes_taken,
           c.updated_at,
           q.circuit_failure_threshold AS failure_threshold,
           q.circuit_failure_window_seconds AS failure_window_seconds,
           COALESCE(q.circuit_failure_threshold IS NOT NULL
                    AND ((c.state = 'open'
                          AND c.opened_at > now() - make_interval(
                              secs => q.circuit_recovery_seconds))
                         OR (c.state = 'half_open' AND c.probe_expires_at >= now())),
                    FALSE) AS holding,
           CASE WHEN c.state = 'open' THEN c.opened_at + make_interval(
                    secs => COALESCE(q.circuit_recovery_seconds, 0)) END
               AS recovers_at,
           CASE WHEN c.state <> 'closed' THEN (
               SELECT count(*) FROM jorb j
                WHERE j.queue = c.queue AND j.job_name = c.job_name
                  AND j.state = 'queued') END AS queued_jobs
      FROM jorb_circuit c
      LEFT JOIN jorb_queue q ON q.name = c.queue
"""
LIST_CIRCUITS_SQL: Final = f"""{_CIRCUIT_COLUMNS}
     WHERE ($1::text IS NULL OR c.queue = $1)
       AND ($2::boolean OR c.state <> 'closed')
     ORDER BY c.queue, c.job_name
"""

#: One (queue, job_name)'s circuit, the same columns ($1 queue, $2 job_name).
CIRCUIT_OF_CLASS_SQL: Final = f"""{_CIRCUIT_COLUMNS}
     WHERE c.queue = $1 AND c.job_name = $2
"""

#: Close one circuit by hand ($1 queue, $2 job_name). Its window floor rises
#: to its last failure, so failures before the reset never count toward
#: opening it again (models.JobCircuit.window_floor_seq).
RESET_CIRCUIT_SQL: Final = """
    UPDATE jorb_circuit
       SET state = 'closed', failure_count = 0, opened_at = NULL,
           window_floor_seq = failure_seq,
           probe_job_id = NULL, probe_expires_at = NULL, updated_at = now()
     WHERE queue = $1 AND job_name = $2
"""

#: Release every half-open probe whose lease lapsed: its job was never heard
#: from (a lost worker, a stuck claim the monitor requeued). The claim already
#: treats a lapsed lease as free; this makes the row SAY so, for the operator
#: and the next scrape. Returns the circuits released.
RELEASE_LAPSED_PROBES_SQL: Final = """
    UPDATE jorb_circuit
       SET probe_job_id = NULL, probe_expires_at = NULL, updated_at = now()
     WHERE probe_expires_at < now()
    RETURNING queue, job_name
"""

#: The reported state names :data:`QUEUE_STATS_SQL` can emit: every
#: job state plus the ``scheduled`` split of ``queued``. Callers
#: zero-fill their result dicts from this so a quiet queue reports 0 rather
#: than a missing key.
QUEUE_STATS_STATES: tuple[str, ...] = (*lifecycle.JOB_STATES, "scheduled")


CANCEL_SQL = f"""UPDATE jorb
        SET state = CASE WHEN state IN ({lifecycle.PRE_CLAIM_STATES_SQL})
                         THEN 'cancelled'::text ELSE state END,
            cancel_requested = CASE WHEN state IN ({lifecycle.IN_FLIGHT_STATES_SQL})
                                    THEN TRUE ELSE cancel_requested END,
            finished_at = CASE WHEN state IN ({lifecycle.PRE_CLAIM_STATES_SQL})
                            THEN now() ELSE finished_at END,
            updated_at = now()
        WHERE id = $1
          AND state IN ({lifecycle.LIVE_STATES_SQL})
        RETURNING id, state, cancel_requested"""

#: cancel over a list, one statement — identical CASE logic to CANCEL_SQL.
CANCEL_MANY_SQL = CANCEL_SQL.replace("WHERE id = $1", "WHERE id = ANY($1::bigint[])")


async def cancel_job(db: Database, job_id: int) -> str | None:
    """Cancel a job wherever it is in its lifecycle (the one cancel path
    shared by the client, admin API, and websocket server).

    Queued/waiting jobs are cancelled immediately. Claimed/running jobs get
    cancel_requested set — the jorb_cancel NOTIFY reaches the executing
    worker, which cancels the task at its next await point.

    Returns 'cancelled', 'cancel_requested', or None (job not cancellable).
    """
    row = await db.query_one(CANCEL_SQL, job_id)
    if row is None:
        return None
    if row["state"] == "cancelled":
        return "cancelled"
    return "cancel_requested"


#: The ``application_name`` the standalone scheduler's connections carry
#: (unless the URL names its own) -- what an operator reading
#: ``pg_stat_activity`` sees it as. Not how anything counts schedulers:
#: ``pg_stat_activity`` has no schema (see :data:`FIRER_LOCK_KEY`).
SCHEDULER_APPLICATION_NAME: Final = "hyperdjango-jobs-scheduler"
#: The same for an embedded fleet's housekeeping thread (the scheduler and
#: the monitor run in an application process).
HOUSEKEEPING_APPLICATION_NAME: Final = "hyperdjango-jobs-housekeeping"

#: The advisory key (:mod:`hyperdjango.locks`) every schedule firer -- the
#: standalone scheduler, and an application's embedded housekeeping while it
#: runs the scheduler pass -- holds in SHARE mode, on a session of its own,
#: for as long as it runs (:class:`FirerPresence`). The key is scoped to the
#: schema (:func:`~hyperdjango.locks.advisory_key_sql`), so ``pg_locks``
#: answers "is anything firing THIS schema's schedules" -- the question
#: ``hyper doctor``'s jobs/housekeeping check asks -- where
#: ``pg_stat_activity``, which has no schema, answered for every schema of
#: the database: two schemas read each other's schedulers, and a schema with
#: none passed.
FIRER_LOCK_KEY: Final = advisory_key_text("jobs", "schedule-firer")

#: A granted session-level advisory lock row of ``pg_locks`` on the key
#: ``k.v``, in this database.
_FIRER_LOCK_ROW: Final = (
    "l.locktype = 'advisory' AND l.granted AND l.objsubid = 1 "
    "AND l.database = (SELECT oid FROM pg_database "
    "WHERE datname = current_database()) "
    "AND l.classid = ((k.v >> 32) & 4294967295)::oid "
    "AND l.objid = (k.v & 4294967295)::oid"
)

#: Take :data:`FIRER_LOCK_KEY` (``$1``) shared on this session unless it
#: holds it already: run every pass, so a session the driver replaced takes
#: it again, and never stacked (a lock taken twice is held twice).
HOLD_FIRER_SQL: Final = (
    f"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) "
    "SELECT pg_try_advisory_lock_shared(k.v) FROM k WHERE NOT EXISTS "
    "(SELECT 1 FROM pg_locks l WHERE l.pid = pg_backend_pid() AND "
    f"{_FIRER_LOCK_ROW})"
)

#: Release :data:`FIRER_LOCK_KEY` (``$1``) on this session. :meth:`FirerPresence.close`
#: runs it before disconnecting, so the mark is gone when ``close()`` returns:
#: a disconnect alone releases it only once the server's backend has finished
#: exiting, after the client has moved on -- a doctor read straight after a
#: scheduler stopped counted it still firing (seen on a loaded CI runner).
RELEASE_FIRER_SQL: Final = (
    f"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) "
    "SELECT pg_advisory_unlock_shared(k.v) FROM k"
)

#: How many sessions hold :data:`FIRER_LOCK_KEY` (``$1``) on the current
#: schema: the schedule firers running on it.
FIRERS_SQL: Final = (
    f"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) "
    f"SELECT count(DISTINCT l.pid) FROM pg_locks l, k WHERE {_FIRER_LOCK_ROW}"
)

#: The backend pid of each session holding :data:`FIRER_LOCK_KEY` (``$1``) on
#: the current schema -- the firers :data:`FIRERS_SQL` counts. A firer's
#: session runs :data:`HOLD_FIRER_SQL` at the start of every pass and nothing
#: else, so that backend's ``pg_stat_activity.query_start`` is the moment the
#: firer last began a pass.
FIRER_PIDS_SQL: Final = (
    f"WITH k AS (SELECT {advisory_key_sql('$1')} AS v) "
    f"SELECT DISTINCT l.pid FROM pg_locks l, k WHERE {_FIRER_LOCK_ROW}"
)


@dataclass(slots=True, eq=False)
class FirerPresence:
    """A schedule firer's mark on its schema: :data:`FIRER_LOCK_KEY` held
    shared on a session of its own -- ``url``'s server, database and schema
    (``search_path``), under ``application_name`` and a random suffix so no
    other pool shares the session (:func:`~hyperdjango.connparams.own_session_url`).

    :meth:`hold`, called at the start of every scheduler pass, opens the
    session on first use and takes the key when the session does not hold it
    (the first pass, or a session the driver replaced after the database
    went away). :meth:`close` ends the session, which releases the key; a
    process that dies releases it with its connection. The one extra
    connection is the cost of a schema-scoped answer: nothing a pass already
    writes says a firer is running when no schedule is due.
    """

    url: str
    search_path: str
    application_name: str
    _db: Database | None = None

    async def hold(self) -> None:
        """Take the key if this firer's session does not hold it. Never
        raises: the mark is what the doctor reads, and firing the schedules
        must not wait on it -- a failure is logged and retried next pass."""
        try:
            if self._db is None:
                db = Database(
                    own_session_url(self.url, self.application_name),
                    search_path=self.search_path,
                    min_size=1,
                    max_size=1,
                )
                await db.connect()
                self._db = db
            await self._db.query_val(HOLD_FIRER_SQL, FIRER_LOCK_KEY)
        except Exception as exc:  # blind-except: the presence mark is observability for the doctor; a database that does not answer is the pass's own error to report, and the mark is taken again next pass
            logger.warning(
                "schedule firer could not mark its schema ({}); retrying next pass",
                exc,
            )

    async def close(self) -> None:
        """Release the key, then end the session. Idempotent. The key is gone
        when this returns (:data:`RELEASE_FIRER_SQL`); a disconnect alone
        releases it only when the server's backend finishes exiting."""
        db, self._db = self._db, None
        if db is None:
            return
        try:
            await db.query_val(RELEASE_FIRER_SQL, FIRER_LOCK_KEY)
        except Exception as exc:  # blind-except: a session that cannot be asked (the database went away) has lost the key with its backend; the disconnect below is all that is left to do
            logger.warning("schedule firer could not release its mark ({})", exc)
        await db.disconnect()


#: The deadline runner (``hyperdjango.deadlines.DeadlineKind.runner``) that owns
#: the engine's deadline kinds -- DAG SLAs, run timeouts, asset freshness: the
#: monitor's ``sweep_run_deadlines`` (``hyper jobs monitor`` or an installed
#: queue's housekeeping) fires them, and nothing else does. An application's
#: own kinds stay its ``DeadlineSweeper``'s.
DEADLINE_RUNNER: Final = "jobs.monitor"


async def open_database(
    url: str | None = None,
    *,
    min_size: int | None = None,
    max_size: int | None = None,
    application_name: str | None = None,
) -> Database:
    """A connected platform ``Database``: at ``url``, or the jobs database
    (:func:`jobs_database_url`: ``JOB_ENGINE_DATABASE_URL``, else the platform's
    own) when none is given. ``application_name`` is what its sessions say
    they are (``fallback_application_name``: a name the URL gives wins). The
    caller disconnects it."""
    target = url if url is not None else jobs_database_url()
    if application_name is not None:
        target = merge_connection_parameters(
            target, {"fallback_application_name": application_name}
        )
    database = Database(target, min_size=min_size, max_size=max_size)
    await database.connect()
    return database


#: No ``[db_params]``.
NO_DB_PARAMS: Final[frozendict[str, ConnectParamValue]] = frozendict()


def jobs_database_url(
    explicit: str | None = None,
    db_params: Mapping[str, ConnectParamValue] = NO_DB_PARAMS,
) -> str:
    """The database the job engine's tables live on -- the ONE answer every
    jobs surface resolves through.

    ``explicit`` (a command's ``--database``, a ``url=`` argument) is used
    exactly as given. Otherwise the platform setting ``JOB_ENGINE_DATABASE_URL``
    (env ``HYPER_JOB_ENGINE_DATABASE_URL``, the Django setting, ``.env``), and last
    the platform's own database (``resolve_database_url()``) -- read through
    ``get_setting`` here and nowhere else, so an application's ``JobQueue``,
    every ``hyper jobs`` command, the front, the doctor and
    ``JobClient.from_config`` resolve the same database from the same
    environment. An empty result means none is configured; callers refuse it
    by name.

    ``db_params`` -- a config file's ``[db_params]`` table, libpq connection
    parameters (``hyperdjango.connparams``) -- is merged into the resolved URL
    (never into an explicit one) through the one platform helper: a parameter
    the native driver does not support, or one that says something different
    from the URL (another host, another database), is refused by name. It
    refines the connection; it never names another database."""
    if explicit:
        return explicit
    setting = get_setting("JOB_ENGINE_DATABASE_URL")
    base = str(setting) if setting else resolve_database_url()
    params = connect_parameters(db_params)
    if not base or not params:
        return base
    return merge_connection_parameters(base, params)


def client_database_url(
    url: str | None,
    *,
    host: str | None = None,
    port: int | str | None = None,
    dbname: str | None = None,
    user: str | None = None,
    password: str | None = None,
    connect_params: Mapping[str, ConnectParamValue] = NO_DB_PARAMS,
) -> str | None:
    """The URL a client built from parts opens (``JobClient.create`` /
    ``SyncJobClient`` keywords), through the same helper ``[db_params]`` goes
    through: ``host``/``port``/``dbname``/``user``/``password`` and any
    further connection parameter (libpq's keywords, ``hyperdjango.connparams``).
    Beside a ``url`` they are merged into it -- one that says something
    different from the URL is refused by name; without one, an address names
    the database and plain parameters are merged into the jobs database
    (:func:`jobs_database_url`). No keyword at all: ``url`` unchanged (None
    is the jobs database)."""
    given: dict[str, ConnectParamValue] = {
        key: value
        for key, value in (
            ("host", host),
            ("port", port),
            ("dbname", dbname),
            ("user", user),
            ("password", password),
        )
        if value is not None
    }
    for key in connect_params:
        if key in given:
            raise ValueError(f"connection parameter {key!r} is given twice")
    given.update(connect_params)
    if not given:
        return url
    params = connect_parameters(given)
    if url:
        return merge_connection_parameters(url, params)
    address = {key: value for key, value in params.items() if key in ADDRESS_PARAMETERS}
    if not address:
        return jobs_database_url(None, frozendict(params)) or None
    return connection_url(
        host=address.get("host"),
        port=address.get("port"),
        dbname=address.get("dbname"),
        user=address.get("user"),
        password=address.get("password"),
        params={key: value for key, value in params.items() if key not in address},
    )


#: The prefix of the job engine's platform settings (``JOB_ENGINE_DATABASE_URL``,
#: ``JOB_ENGINE_LOG_LEVEL``, …): their environment variables are
#: ``HYPER_JOB_ENGINE_…``, as every setting's is ``HYPER_<NAME>``. ``JOBS_*`` is
#: the other namespace, ``jobs.toml``'s overrides
#: (:data:`hyperdjango.jobs.config.ENV_PREFIX`); no name is in both.
JOB_ENGINE_SETTING_PREFIX: Final = "JOB_ENGINE_"

#: What an operator is told when :func:`jobs_database_url` resolves nothing.
NO_JOBS_DATABASE_HINT: Final = (
    "Set DATABASE_URL (or HYPER_DATABASE_URL), or HYPER_JOB_ENGINE_DATABASE_URL for a "
    "jobs database of its own, or pass --database."
)


def jobs_database_for(
    app_db: Database,
    db_params: Mapping[str, ConnectParamValue] = NO_DB_PARAMS,
    *,
    explicit: str = "",
) -> Database:
    """The Database a queue embedded in an application -- or the front --
    keeps its rows on.

    ``app_db`` (the application's handle) unless the jobs database is
    another one AND ``app_db`` is the platform's own -- then one ``Database``
    at that URL, shared by every queue of the process. The jobs database is
    what :func:`jobs_database_url` resolves past its explicit argument: the
    ``JOB_ENGINE_DATABASE_URL`` setting, with ``db_params`` (the front's
    ``[db_params]``) merged in -- or ``explicit`` (a server's ``--database``),
    used as given. A handle on any other database is the caller's explicit
    choice and is kept."""
    if not (explicit or db_params or get_setting("JOB_ENGINE_DATABASE_URL")):
        return app_db
    url = jobs_database_url(explicit or None, db_params)
    if app_db.url == url:
        return app_db
    if app_db.url != resolve_database_url():
        return app_db
    with _JOBS_DATABASES_LOCK:
        shared = _JOBS_DATABASES.get(url)
        if shared is None:
            shared = Database(url)
            _JOBS_DATABASES[url] = shared
    return shared


#: The jobs Databases :func:`jobs_database_for` handed out, by URL: one per
#: process per URL, so every embedded queue on it shares one pool.
_JOBS_DATABASES: dict[str, Database] = {}
_JOBS_DATABASES_LOCK: Final = threading.Lock()


# eq=False: a binding is itself, never equal to another bound to the same
# database. The constructor is written: one is built per surface.
@dataclass(slots=True, eq=False, init=False)
class BoundDatabase:
    """The jobs Database a web surface reads, bound when the surface starts.

    A route is registered when the application is assembled, and the
    database it reads is known only once the application has started (the
    front resolves its jobs database at startup: the application's own, or
    the one ``JOB_ENGINE_DATABASE_URL`` names -- :func:`jobs_database_for`).
    Every route of a surface reads :attr:`database` at request time, so they
    all read the one the surface was bound to; one read before
    :meth:`bind` is refused by name rather than falling back to anything.

    ``database`` binds it at construction (a queue's own handle, known when
    it is built).
    """

    _database: Database | None

    def __init__(self, database: Database | None = None) -> None:
        self._database = database

    def bind(self, database: Database) -> None:
        """Read ``database`` from now on."""
        self._database = database

    @property
    def is_bound(self) -> bool:
        return self._database is not None

    @property
    def database(self) -> Database:
        """The bound Database; RuntimeError before :meth:`bind`."""
        database = self._database
        if database is None:
            raise RuntimeError(
                "this surface's jobs database is bound when its application "
                "starts; it was read before the startup hook ran"
            )
        return database
