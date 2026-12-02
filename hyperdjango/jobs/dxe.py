"""DXE — the Durable Execution Engine's shared vocabulary.

Jobs gain durable primitives on the Job base class (``await self.step``,
``await self.sleep``, ``await self.set_event``, ``await self.send`` /
``recv``, ``await self.stream_write`` / ``stream_close``); this module holds
the exceptions and SQL those primitives share.

Execution model:

* Each durable operation consumes the next **step sequence number**. On a
  retry/resume, completed steps **fast-forward** (their recorded output is
  returned without re-executing) while failed steps **re-execute** — so a
  job's retry budget applies to the work that actually failed, never to
  work that already succeeded. (This deliberately differs from re-raising
  recorded step errors: a recorded error is observability, not destiny.)
* Checkpoint writes are fenced on ``jorb.run_epoch``: a stale execution
  (superseded by the monitor or an operator requeue) cannot record steps.
* ``await self.transaction(...)`` hands its function the worker's own
  ``Database`` inside one ``db.transaction()`` and records the checkpoint in
  that transaction too, so the application write and the checkpoint commit
  or roll back together (**exactly-once** for work through that Database in
  the job's flow). The fence is what makes the rollback happen: a superseded
  execution's checkpoint matches zero rows, raises inside the transaction,
  and takes the write with it.
* Every value a primitive stores -- a step output, an event, a message, a
  stream row, the job's result -- is a JSON document, bound as exactly that
  value (``nullable_jsonb`` / ``hyperdjango.database.jsonb_param``). A value
  with no JSON form is refused by name, never stored as a stand-in: replay
  must hand back what the first run produced.
* Both step primitives accept a **per-step timeout** (``timeout=`` on the
  call, or the job class's ``step_timeout_seconds``). Exceeding it raises
  ``StepTimeoutError``, which is recorded as that step's error and then
  takes the job's ordinary retry path — so the next attempt fast-forwards
  the completed prefix and re-runs only the step that hung. The job's own
  deadline is a ceiling: a per-step budget is installed only while it is
  strictly tighter than the job's remaining time.
* A **name mismatch** at a sequence number means the job code took a
  different path than the attempt that recorded the checkpoint —
  nondeterminism the author must fix (usually branching on non-checkpointed
  data such as wall-clock time or randomness).
"""

from __future__ import annotations

from hyperdjango.database import Jsonb, jsonb_param
from hyperdjango.locks import advisory_key_sql
from hyperdjango.types import JSONValue

from .lifecycle import TERMINAL_STATES_SQL

# The refusal every stored output shares (stored_results imports this
# module for StaleExecutionError, so it is read when a value is refused).
lazy from .stored_results import ResultRefused


def stored_json(value: JSONValue, what: str = "the value") -> Jsonb:
    """``value`` bound as the JSON document a primitive stores in a NOT NULL
    column (an event's value, a mailbox message), where ``None`` is JSON null.

    A value with no JSON form (NaN, a datetime, bytes, a set, a non-str key)
    is :class:`~hyperdjango.jobs.stored_results.ResultRefused`, naming
    ``what`` -- the one refusal for every output the engine stores, a job's
    result as much as a step's: the worker dead-letters the job once, never
    retries it, because a re-run would produce the same value and be refused
    again (a plain ValueError took the retry path and re-ran every step's side
    effects up to it, ``max_attempts`` times)."""
    try:
        return jsonb_param(value)
    except ValueError as refused:
        raise ResultRefused(f"{what} cannot be stored as JSON: {refused}") from refused


def nullable_jsonb(value: JSONValue, what: str = "the value") -> Jsonb | None:
    """``value`` bound for a NULLABLE jsonb column: a step output, a stream
    row's value, a job's result.

    ``None`` is SQL NULL -- "no value recorded" -- which is what those columns
    have always held for it, and it reads back as None. Anything else binds
    as exactly its JSON document (a str stays a str, ``5`` stays the number,
    ``True`` stays a boolean), refused as :func:`stored_json` refuses."""
    return None if value is None else stored_json(value, what)


class DXEError(RuntimeError):
    """Base class for durable-execution errors."""


class NondeterminismError(DXEError):
    """Replay found a different step name at a recorded sequence number.

    The job code is branching on something that is not checkpointed. Wrap
    the varying computation in ``await self.step(...)`` so replays see the
    recorded value."""


class StaleExecutionError(DXEError):
    """This execution's run_epoch was superseded (the job was requeued by
    the monitor or an operator while we ran); abandon quietly — the newer
    attempt owns the row now."""


class StepFailure(Exception):  # noqa: N818 - a family, not one fault
    """Base class for the durable failures that are RECORDED, not signalled.

    Deliberately **not** a ``DXEError``. That hierarchy is the platform's
    control-flow signals -- a superseded epoch, a nondeterministic replay --
    and they bypass checkpoint recording because there is nothing about them
    worth recording against the step. Everything under THIS class is the
    opposite: an ordinary step FAILURE, written to the step's ``error``
    column, named in ``hyper jobs jobs steps``, and subject to the job's retry
    budget exactly like a step that raised on its own account. Naming which
    step failed and why is half the point of having per-step budgets and
    per-key streams at all.

    The class exists so that a caller can say "this is a durable failure the
    platform diagnosed" in one ``except``, instead of enumerating three
    unrelated-looking types and being wrong the day a fourth is added. The
    three are unrelated-looking on purpose -- a blown step budget, a write
    past a closed stream and an expired job deadline are different mistakes --
    and identical in the only respect a handler cares about.
    """


class StreamClosedError(StepFailure):
    """A job appended to a stream it had already closed.

    Recorded as a step failure (see ``StepFailure``): naming the key and the
    job is the whole point, and the job's retry budget applies to it exactly
    as to a step that raised.

    Raised by BOTH ``stream_write`` after ``stream_close`` and a second
    ``stream_close`` of the same key. A silently-idempotent close would be the
    friendlier-looking choice and the wrong one: the closing marker is already
    exactly-once per call site (its checkpoint fast-forwards on every replay),
    so a *second* close is not a retry, it is two call sites both believing they
    own the end of the stream. And an append after the marker is worse than a
    caller bug the platform can hide: readers stop at ``closed``, so the row
    lands where nothing will ever read it and the stream silently loses data.
    """

    def __init__(self, job_id: int, key: str, *, closing: bool) -> None:
        did = "close" if closing else "append to"
        super().__init__(
            f"job {job_id} tried to {did} stream {key!r}, which it has already "
            f"closed. A closing marker ends the stream: readers stop there, so "
            f"anything written after it is unreachable. "
            + (
                "stream_close() is exactly-once per call site already (the "
                "checkpoint fast-forwards on replay), so a second close means "
                "two call sites both think they own the end of this stream -- "
                "close it in one place."
                if closing
                else "Write every row before closing, or use a second key for "
                "the output that comes later."
            )
        )
        self.job_id = job_id
        self.key = key
        self.closing = closing


class StepTimeoutError(StepFailure):
    """A durable step ran longer than its per-step budget.

    Recorded as a step failure (see ``StepFailure``) rather than signalled:
    naming the step that hung is half the point of having per-step budgets.

    Deliberately **not** a ``TimeoutError``, and distinct from
    ``JobTimeout``: a step that blew its own budget is an ordinary step
    failure taking the ordinary retry path, not the job running out of the
    time its operator configured.
    """

    def __init__(self, name: str, timeout: float) -> None:
        super().__init__(f"step '{name}' exceeded its {timeout:g}s timeout")
        self.name = name
        self.timeout = timeout


class JobTimeout(StepFailure):  # noqa: N818 - names the deadline, not a fault kind
    """The job's own in-process deadline expired.

    Raised only by the worker, from the single ``asyncio.timeout`` scope that
    wraps a whole execution — never by job code. That makes "this job ran out
    of its configured time" something the worker *observed*, so the
    ``on_timeout`` policy is applied to exactly the deadline the operator set.

    Job code raises ``TimeoutError`` on its own account all the time (an inner
    ``asyncio.timeout``, an HTTP client's deadline). Telling those two apart
    by comparing clocks against the job's deadline works only while the
    deadline has visible slack around it — which is precisely what a single,
    exact ceiling removes. A distinct type needs no slack.
    """

    def __init__(self, timeout: float) -> None:
        super().__init__(f"Job timed out after {timeout:g}s")
        self.timeout = timeout


class DurableSleep(Exception):  # noqa: N818 - control-flow signal, not an error
    """Internal control-flow signal: the job checkpointed a sleep and
    rescheduled itself; unwind the execution without marking any terminal
    state. Never catch this in job code."""

    def __init__(self, wake_at: object) -> None:
        super().__init__(f"durable sleep until {wake_at}")
        self.wake_at = wake_at


class ParkedOnWait(Exception):  # noqa: N818 - control-flow signal, not an error
    """Internal control-flow signal: a DXE wait found nothing, and the job
    left its attempt for 'waiting', parked on what it waits on (``jorb.wake_on``)
    until that thing's writer wakes it or the wait times out; unwind the
    execution without marking any terminal state. Never catch this in job
    code."""

    def __init__(self, what: str, wake_at: object) -> None:
        super().__init__(f"parked on {what} until {wake_at}")
        self.what = what
        self.wake_at = wake_at


class WaitTimedOut(Exception):  # noqa: N818 - names the deadline, not a fault kind
    """A DXE wait's ``timeout_seconds`` passed before what it waits on arrived.

    Recorded as the wait's answer, so a replay raises it again at the same
    call site (a message that arrives later is left for the next wait, never
    consumed by this one). Raised to the job's code, which decides: catch it
    and carry on, or let it fail the attempt like any exception."""

    def __init__(self, what: str, timeout_seconds: float) -> None:
        super().__init__(f"waited {timeout_seconds:g}s for {what}; nothing arrived")
        self.what = what
        self.timeout_seconds = timeout_seconds


class WaitTargetMissing(LookupError):
    """A DXE wait names a job or DAG run that does not exist (never did, or
    retention reaped it): nothing can ever answer the wait."""


class SensorTimedOut(Exception):  # noqa: N818 - names the deadline, not a fault kind
    """A Sensor's condition did not hold within its ``timeout_seconds``.

    Raised by ``Sensor.task`` to the worker, which ends the job as the class
    declared (``Sensor.on_timeout``): 'skipped' (``skip``), or dead-lettered
    once, naming the timeout -- never retried, because another attempt would
    only wait again."""

    def __init__(self, sensor: str, timeout_seconds: float, *, skip: bool) -> None:
        super().__init__(
            f"sensor {sensor}: its condition did not hold within its "
            f"timeout_seconds of {timeout_seconds:g}"
        )
        self.sensor = sensor
        self.timeout_seconds = timeout_seconds
        self.skip = skip


class ParkedOnChildRun(Exception):  # noqa: N818 - control-flow signal, not an error
    """Internal control-flow signal: the job started (or found) its child
    DAG run and parked in 'waiting' on it, in the commit that started it;
    unwind the execution without marking any terminal state -- the child
    run's outcome becomes the job's. Never catch this in job code."""

    def __init__(self, child_run_id: int) -> None:
        super().__init__(f"parked on child DAG run {child_run_id}")
        self.child_run_id = child_run_id


# ---------------------------------------------------------------------------
# SQL used by the primitives (run on the worker's Database, in the job's flow)
# ---------------------------------------------------------------------------

# THE EPOCH FENCE IS A LOCK, NOT A SNAPSHOT READ, in every fenced statement
# below. Each one opens with a CTE that reads the job row `FOR SHARE` and
# selects its write FROM that CTE, so "the fence matched nothing" and "this
# execution is superseded" are the same fact at commit time rather than as of
# the statement's snapshot. (The two unfenced statements here, LOAD_STEPS_SQL
# and GET_EVENT_SQL, are pure reads and deliberately have no epoch filter at
# all: a resume replays checkpoints written by every previous attempt, which is
# what makes it a resume.)
#
# An unlocked `EXISTS (SELECT 1 FROM jorb WHERE id = $1 AND run_epoch = $n)` is
# evaluated against the writing statement's OWN snapshot. A zombie whose
# statement began before the requeue committed reads the OLD epoch, passes the
# test, and commits AFTER the supersession -- a checkpoint, an event, a mailbox
# delivery or a stream row that a live attempt cannot distinguish from its own.
# The window is real: it was reproduced for the step checkpoint and for the
# event before these fences were locks.
#
# `FOR SHARE` closes it because the epoch bump is an UPDATE and therefore takes
# the row's exclusive lock. The zombie's write BLOCKS instead of proceeding, and
# when the requeue commits, READ COMMITTED re-evaluates the locking clause
# against the NEW row version (EvalPlanQual), finds the bumped epoch, matches
# nothing and writes nothing. In the other order the requeue is the one that
# waits -- for as long as one durable TRANSACTION takes, which is not the same
# as one statement: the lock is held to COMMIT, so under `transaction()` it is
# held for the length of the user's function -- and the write it waited for was
# legitimate.
#
# SHARE and not UPDATE: concurrent durable writes by ONE live execution must not
# serialize against each other, and they don't -- a share lock conflicts only
# with the exclusive lock a requeue takes. `COMPACT_FENCE_SQL` is the exception
# and says why on itself.
#
# LOCK ORDER IS PARENT ROW FIRST, everywhere: the jorb row, then the child table
# (jorb_step / jorb_event / jorb_mailbox / jorb_stream). No statement here takes
# them the other way round, so there is no cycle to deadlock on. A child insert
# does take `FOR KEY SHARE` on its parent through the foreign key, which is
# compatible with the `FOR SHARE` above it (and with another sender's), so two
# jobs messaging each other cannot deadlock either.
#
# The lock cannot live in an EXISTS subquery -- a locking clause needs rows it
# can identify with individual table rows -- so it is a CTE the write selects
# FROM. MATERIALIZED so the lock is taken once, before the write, and not folded
# into it.

LOAD_STEPS_SQL = """SELECT step_seq, name, output, error
        FROM jorb_step WHERE job_id = $1 ORDER BY step_seq"""

# Success and failure both record the attempt; only rows with error IS NULL
# fast-forward on replay. Fenced with the locked CTE above: the insert-select
# no-ops unless our epoch still owns the job AT COMMIT TIME, not merely as of
# this statement's snapshot.
#
# The fence is also what makes ``transaction()`` atomic: run inside the
# caller's transaction, "wrote nothing" means "superseded", the raise rolls
# that transaction back, and the application write goes with it. Exactly-once
# and fencing are therefore one mechanism, not two.
#
# A COMMITTED SUCCESS IS NEVER OVERWRITTEN BY AN ERROR. This closes the
# in-doubt-commit hole: transaction() commits the application write AND this
# success checkpoint together, but if the COMMIT ack is lost the client
# cannot tell it committed, falls into its error path, and reconnects to
# write an error checkpoint at the same seq. Without protection that error
# would clobber the durable success and the retry would re-run fn --
# re-delivering an exactly-once send().
#
# Done with a per-column CASE rather than a WHERE on the DO UPDATE, so the
# statement ALWAYS writes a row when the fence passes and the RETURNING is
# empty ONLY when the epoch fence itself fails -- keeping "returned nothing"
# a clean signal of supersession (a WHERE-guarded update returns empty on
# the keep case too, which _dxe_record would misread as a stale epoch). When
# the existing row is a success (error IS NULL) and the incoming write is an
# error, every column keeps its existing value: the success stands and the
# retry fast-forwards it. Every other case (error->error re-record,
# error->success, first write) takes the incoming value.
#
# STEP_STAMPS: a step's started_at and finished_at are both the DATABASE's
# clock. The worker measures how long the step ran on its monotonic clock and
# hands over only that span ($7 here, $6 in the receive statements); the
# statement reads clock_timestamp() once and writes it as finished_at and the
# span before it as started_at. The worker's wall clock (shifted by a test,
# skewed on a real host) never enters, so finished_at - started_at is the span
# the step ran. clock_timestamp(), not now(): a step recorded inside a durable
# transaction() would otherwise finish at the transaction's BEGIN, before the
# work it records.
RECORD_STEP_SQL = """WITH locked AS MATERIALIZED (
            SELECT id FROM jorb WHERE id = $1 AND run_epoch = $6 FOR SHARE
        )
        INSERT INTO jorb_step
            (job_id, step_seq, name, output, error, run_epoch, started_at, finished_at)
        SELECT $1, $2, $3, $4, $5, $6,
               stamp.at - make_interval(secs => $7::float8), stamp.at
          FROM locked, (SELECT clock_timestamp() AS at) stamp
        ON CONFLICT (job_id, step_seq) DO UPDATE
            SET updated_at = now(),
                name = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.name ELSE EXCLUDED.name END,
                output = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.output ELSE EXCLUDED.output END,
                error = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.error ELSE EXCLUDED.error END,
                run_epoch = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.run_epoch ELSE EXCLUDED.run_epoch END,
                started_at = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.started_at ELSE EXCLUDED.started_at END,
                finished_at = CASE WHEN jorb_step.error IS NULL AND EXCLUDED.error IS NOT NULL
                            THEN jorb_step.finished_at ELSE EXCLUDED.finished_at END
        RETURNING step_seq"""

# Fenced like every other state-changing write, and with the same LOCK the
# others take. Without it a superseded execution could overwrite the events a
# live attempt has published -- and an event is read by other jobs and by
# clients, so the stale value does not stay inside the zombie. The unlocked
# version was reproduced committing exactly that.
SET_EVENT_SQL = """WITH locked AS MATERIALIZED (
            SELECT id FROM jorb WHERE id = $1 AND run_epoch = $4 FOR SHARE
        )
        INSERT INTO jorb_event (job_id, key, value)
        SELECT $1, $2, $3 FROM locked
        ON CONFLICT (job_id, key) DO UPDATE
            SET value = EXCLUDED.value, updated_at = now()
        RETURNING key"""

GET_EVENT_SQL = """SELECT value FROM jorb_event WHERE job_id = $1 AND key = $2"""

# Append one row to a job's stream, at the next free position, and return it.
#
# THE POSITION IS ASSIGNED IN THIS STATEMENT, never read back and reused: a
# writer that SELECTed max(seq) and then INSERTed would have to loop until it
# found a free slot, and a loop is the thing a dense sequence must not need.
# COALESCE(max(seq), -1) + 1 makes the first row seq 0 and every later row the
# one after the last, decided by the same snapshot that writes it.
#
# Run through Job.transaction(), so this row and its checkpoint commit
# together: exactly-once per call site, and a replay fast-forwards on the
# recorded seq rather than appending a second copy of the same value.
#
# Fenced on the WRITER's epoch, like every other durable write -- a superseded
# execution's appends must not land in a stream a live attempt is still
# writing, because a reader cannot tell the two writers apart.
#
# THE FENCE TAKES THE JOB ROW'S LOCK, which is what makes it a fence rather
# than a hint -- the shared argument is at the top of this section. A row a
# zombie appended after its supersession sits in the stream forever,
# indistinguishable to a reader from the live attempt's output, which is the
# entire reason the fence exists.
#
# A CLOSED STREAM REFUSES FURTHER ROWS, loudly. The closing marker is where
# every reader stops, so a row appended after it is a row nothing will ever
# read: silently accepting it turns a caller bug into missing output. `shut`
# reports the marker separately from the fence because "superseded" and "you
# already closed this" need opposite responses from the caller (abandon
# quietly vs. record a step failure), and neither can be inferred from an
# empty result.
#
# Params: $1 job_id, $2 key, $3 value, $4 closed, $5 writer run_epoch.
STREAM_APPEND_SQL = """WITH locked AS MATERIALIZED (
            SELECT id FROM jorb WHERE id = $1 AND run_epoch = $5 FOR SHARE
        ), shut AS (
            SELECT 1 FROM jorb_stream
             WHERE job_id = $1 AND key = $2 AND closed
        ), appended AS (
            INSERT INTO jorb_stream
                (job_id, key, seq, value, closed, run_epoch)
            SELECT $1, $2,
                   COALESCE((SELECT max(s.seq) FROM jorb_stream s
                              WHERE s.job_id = $1 AND s.key = $2), -1) + 1,
                   $3, $4, $5
              FROM locked
             WHERE NOT EXISTS (SELECT 1 FROM shut)
            RETURNING seq
        )
        SELECT (SELECT count(*) FROM locked)::int AS fenced,
               (SELECT count(*) FROM shut)::int   AS already_closed,
               (SELECT seq FROM appended)         AS seq"""

# Discard a job's whole checkpoint log so its step sequence can restart at 1.
#
# Replay is O(steps ever recorded): hyper jobs bench replay measures 0.9 us and 260
# bytes per checkpoint, dead linear, so 100k checkpoints cost 75ms and 26MB
# resident PER JOB, on every wake. A job whose step count tracks work done
# never gets near that; one whose step count tracks elapsed time -- a state
# machine that wakes, finds no mail and sleeps, forever -- gets there on a
# schedule. This is what bounds it.
#
# TWO STATEMENTS IN ONE TRANSACTION, and the split is the same argument
# ``db.WIPE_DURABLE_STATE_SQL`` makes for the "fresh" rerun's wipe. It used to
# be one statement -- a `FOR UPDATE` fence CTE with the DELETE hanging off it --
# and the flaw is that every CTE of a statement reads ONE snapshot, taken when
# the statement began. This statement can WAIT a long time before it does
# anything: any durable write in flight holds the job row `FOR SHARE` and the
# fence needs it exclusively. Rows that writer committed during the wait were
# therefore invisible to the DELETE and SURVIVED the compaction -- and a
# surviving checkpoint at a sequence the restarted log is about to reuse is the
# one thing compaction must not leave behind, because the next `step()` at that
# seq replays the OLD attempt's output instead of running.
#
# Nothing is given up. Statement 1 holds the row lock until COMMIT, so no
# supersession can land between the two -- that guarantee came from the lock,
# never from the statement count -- and statement 2 takes a FRESH READ
# COMMITTED snapshot, so it sees exactly the writes statement 1 waited out.
# Statement 2 carries no epoch filter of its own for the same reason the
# requeue's DELETEs carry none: it is unreachable except behind statement 1's
# match, on a connection that holds the lock.
#
# THE FENCE IS A PURE LOCK, and writes nothing. What this statement owes the
# transaction is the row's exclusive lock plus the epoch answer, and a locking
# SELECT delivers both: the lock is held to COMMIT exactly as an UPDATE's would
# be, and the row it returns (or does not) IS the fence answer.
#
# THE EXCLUSIVE LOCK is deliberate where every other fence here takes `FOR
# SHARE`: two concurrent compactions holding a share lock each and then both
# reaching for the exclusive one is a textbook lock-upgrade deadlock. It costs
# nothing a share lock was buying, and it serializes only against the writers
# that would take the row exclusively anyway.
#
# `awaited` IS DELIBERATELY PRESERVED, and this statement used to clear it. The
# argument for clearing was real: the latch's design ("set once, dies with the
# row", hyperdjango/jobs/models.py JobRecord) assumes rows die, and a compacting job is
# exactly the one that never does -- so one wait ever made every future publish
# of an immortal machine a NOTIFY-bearing commit, forever. The argument against
# is the stronger one. `awaited` is the demand gate for THREE channels
# (jorb_done, jorb_event, jorb_stream, hyperdjango/jobs/models.py JORB_NOTIFY), and lowering
# it silently converts every one of them from "delivered" to "delivered only if
# the consumer polls". Consumers that poll degrade; a consumer that does not
# learns nothing at all. Making the one statement in the platform that lowers a
# latch nobody else ever lowers into the exception every reader of the column
# has to remember is not worth a notification bill that is paid at MACHINE
# TRANSITION rate on a job somebody explicitly asked to watch -- and the schema's
# own cost argument is per COMMIT, while a machine's turn boundary is one commit
# it was making anyway (see StateMachineJob.task).
#
# The websocket server's snapshot-beat re-arm (`_rearm_job_watches`) stays where
# it is. It was added for this clearing, but it earns its keep against every
# other way a gated notification can go missing -- a LISTEN connection that
# dropped and came back, a demand write that raced a terminal commit -- and it
# is the only level trigger a push-only consumer has.
#
# Params: $1 job_id, $2 run_epoch. Returns one row when this execution still
# owns the job, none when it has been superseded.
COMPACT_FENCE_SQL = """SELECT id AS fenced FROM jorb
        WHERE id = $1 AND run_epoch = $2
        FOR UPDATE"""

# Statement 2: the delete, under a snapshot taken AFTER the fence's lock was
# granted. Returns the count rather than the rows -- a compacting job can hold
# a hundred thousand checkpoints, and `removed` is a log line, not a result.
#
# Params: $1 job_id.
COMPACT_STEPS_SQL = """WITH gone AS (
            DELETE FROM jorb_step WHERE job_id = $1 RETURNING 1
        )
        SELECT count(*)::int AS removed FROM gone"""

# Fenced on the SENDER, not the destination: the question is whether this
# execution is still entitled to act. Unfenced, a zombie delivered the message
# and only then raised on its own checkpoint -- the effect escaping while the
# record of it was refused, which is the one ordering a durable mailbox must
# not have. The lock is on the SENDER's row for the same reason, and the
# destination row is only touched through the FK's FOR KEY SHARE, which is
# compatible with it -- so two jobs sending to each other take two share-class
# locks in each direction and cannot deadlock.
SEND_SQL = """WITH locked AS MATERIALIZED (
            SELECT id FROM jorb WHERE id = $4 AND run_epoch = $5 FOR SHARE
        )
        INSERT INTO jorb_mailbox (dest_job_id, topic, message)
        SELECT $1, $2, $3 FROM locked
        RETURNING id"""

# Consume one pending message (oldest first) AND checkpoint it, atomically.
#
# One statement, because a consumed-but-unrecorded message is a lost message:
# the consume stamps the only copy, and only the checkpoint lets a retry see
# it again. Two commits would leave a crash window between them; a single
# statement has none.
#
# Fenced on the consumer's own epoch, exactly like SEND_SQL is fenced on the
# sender's, and with the same lock: a superseded execution must not eat a
# message the live attempt is entitled to -- and "eaten by a zombie" is
# unrecoverable, because the consume stamps the only copy. `fenced` is returned
# separately so the caller can tell "superseded" from "mailbox empty" — those
# need opposite responses.
#
# The `prior` guard makes the statement idempotent: if this (job, seq)
# already has a successful checkpoint — a replay after a commit raced a lost
# connection — nothing is consumed and the recorded answer comes back. The
# recorded answer may itself be NULL (a timed-out recv), which is why
# `replayed` is a separate flag rather than inferred from the output.
#
# Params: $1 dest/consumer job id, $2 step seq, $3 topic, $4 step name,
#         $5 run_epoch, $6 seconds the step has run (STEP_STAMPS).
RECV_SQL = """WITH prior AS (
            SELECT output FROM jorb_step
            WHERE job_id = $1 AND step_seq = $2 AND error IS NULL
        ), fence AS MATERIALIZED (
            SELECT 1 FROM jorb WHERE id = $1 AND run_epoch = $5 FOR SHARE
        ), msg AS (
            UPDATE jorb_mailbox
            SET consumed_at = now(),
                updated_at = now()
            WHERE id = (
                SELECT id FROM jorb_mailbox
                WHERE dest_job_id = $1
                  AND ($3::text IS NULL OR topic = $3)
                  AND consumed_at IS NULL
                  AND EXISTS (SELECT 1 FROM fence)
                  AND NOT EXISTS (SELECT 1 FROM prior)
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING message
        ), step AS (
            INSERT INTO jorb_step
                (job_id, step_seq, name, output, error, run_epoch,
                 started_at, finished_at)
            SELECT $1, $2, $4, msg.message, NULL, $5,
                   stamp.at - make_interval(secs => $6::float8), stamp.at
              FROM msg, (SELECT clock_timestamp() AS at) stamp
            ON CONFLICT (job_id, step_seq) DO UPDATE
                SET updated_at = now(),
                    output = EXCLUDED.output,
                    error = NULL,
                    run_epoch = EXCLUDED.run_epoch,
                    started_at = EXCLUDED.started_at,
                    finished_at = EXCLUDED.finished_at
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM fence) AS fenced,
               (SELECT count(*) FROM prior) AS replayed,
               (SELECT output FROM prior) AS prior_output,
               (SELECT count(*) FROM msg) AS consumed,
               (SELECT message FROM msg) AS message"""


# ---------------------------------------------------------------------------
# Parked waits (wait_message / wait_event / wait_jobs / wait_dag_run)
# ---------------------------------------------------------------------------
# A wait is TWO checkpoints. The first records the wait's deadline (the
# database clock plus its timeout) the first time the call site is reached,
# so every re-entry -- after a wake, a spurious wake, a crash -- measures the
# same timeout from the same instant. The second is the wait's ANSWER, written
# once what it waits on is there (or its deadline passed): a document the
# primitive reads back whole -- {"message": m}, {"value": v}, {"states": [[id,
# state], ...]}, {"state": s}, or {"timed_out": true} -- so a replay returns the
# same answer, and a timeout is told apart from a JSON null that arrived.
#
# In between, the job PARKS (pj STMTS["park"]): out of its attempt into
# 'waiting' with what it waits on in jorb.wake_on / wake_target / wake_key and
# its deadline in wake_at, holding no worker. Woken by the writer of that thing
# (the jorb_wake_parked trigger) or by the park's own re-check below -- the two
# meet on one advisory lock, so one of them always sees the other (see "THE
# PARK AND THE WAKE SERIALISE ON ONE LOCK" at the end of this module) -- or, at
# its timeout, by the monitor's sweep (sweep_parked_waits); on wake it replays
# to the wait and answers it, or parks again.

#: A parked row (``w``) whose wait is ANSWERED now -- what it waits on is
#: there -- whatever its deadline: a message in its mailbox (of its topic, or
#: of any), the event key published, the job terminal (or gone), the run at
#: its outcome (or gone). One predicate, read by the park's re-check and by
#: the monitor's level sweep, so the two cannot disagree. Each arm is a
#: primary-key or index probe; the job and run arms compare the looked-up
#: state outside the lookup, so no partial index on state is implied for it.
#: The message arm is a scalar subquery rather than an EXISTS on purpose: an
#: EXISTS may be planned as a hashed subplan that reads the whole mailbox once,
#: where the scalar one probes jorb_mailbox_pending_idx for each parked row.
WAIT_ANSWERED_SQL = f"""(
        (w.wake_on = 'message' AND (
            SELECT m.id FROM jorb_mailbox m
             WHERE m.dest_job_id = w.id
               AND m.consumed_at IS NULL
               AND (w.wake_key IS NULL OR m.topic = w.wake_key)
             ORDER BY m.id
             LIMIT 1) IS NOT NULL)
     OR (w.wake_on = 'event' AND EXISTS (
            SELECT 1 FROM jorb_event e
             WHERE e.job_id = w.wake_target AND e.key = w.wake_key))
     OR (w.wake_on = 'job' AND COALESCE(
            (SELECT u.state FROM jorb u WHERE u.id = w.wake_target)
                IN ({TERMINAL_STATES_SQL}), TRUE))
     OR (w.wake_on = 'dag_run' AND COALESCE(
            (SELECT r.state FROM jorb_dag r WHERE r.id = w.wake_target)
                IN ('finished', 'failed', 'cancelled'), TRUE))
    )"""

#: What a wake writes on a parked row besides ``state = 'queued'`` and
#: ``updated_at``: claimable now, the wait's columns cleared -- and pending_key,
#: because the row re-enters 'queued' (db.WAKE_CLEARS_KEYS: 'waiting' is
#: outside jorb_pending_idx). A SET-list fragment ending in a comma, as
#: db.REQUEUE_CLEARS_KEYS is.
WAKE_CLEARS_PARKED = """run_at = now(),
               wake_on = NULL,
               wake_target = NULL,
               wake_key = NULL,
               wake_at = NULL,
               pending_key = NULL,"""

#: The park's re-check, in the parking transaction after the park: a wait
#: answered between the job's look and its park -- a message sent, a key
#: published, a job ended, by a writer that read this row as still running
#: and so woke nothing -- wakes it at once. ($1 job id)
WAKE_IF_ANSWERED_SQL = f"""UPDATE jorb w
           SET state = 'queued',
               {WAKE_CLEARS_PARKED}
               updated_at = now()
         WHERE w.id = $1
           AND state = 'waiting'
           AND w.wake_on IS NOT NULL
           AND {WAIT_ANSWERED_SQL}
     RETURNING w.id"""

#: Consume one pending message for a parked message wait AND write the wait's
#: answer, atomically: RECV_SQL's statement (see it), with the answer recorded
#: as the document {"message": m} rather than the message itself, so a replay
#: tells a message (even JSON null) from a timeout. The `prior` guard is the
#: answer's own checkpoint at this seq: a replay after a lost acknowledgement
#: consumes nothing.
#:
#: Params: $1 job id, $2 the answer's step seq, $3 topic (NULL: any), $4 step
#: name, $5 run_epoch, $6 seconds the step has run (STEP_STAMPS).
WAIT_RECV_SQL = """WITH prior AS (
            SELECT output FROM jorb_step
            WHERE job_id = $1 AND step_seq = $2 AND error IS NULL
        ), fence AS MATERIALIZED (
            SELECT 1 FROM jorb WHERE id = $1 AND run_epoch = $5 FOR SHARE
        ), msg AS (
            UPDATE jorb_mailbox
            SET consumed_at = now(),
                updated_at = now()
            WHERE id = (
                SELECT id FROM jorb_mailbox
                WHERE dest_job_id = $1
                  AND ($3::text IS NULL OR topic = $3)
                  AND consumed_at IS NULL
                  AND EXISTS (SELECT 1 FROM fence)
                  AND NOT EXISTS (SELECT 1 FROM prior)
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING message
        ), step AS (
            INSERT INTO jorb_step
                (job_id, step_seq, name, output, error, run_epoch,
                 started_at, finished_at)
            SELECT $1, $2, $4, jsonb_build_object('message', msg.message), NULL,
                   $5, stamp.at - make_interval(secs => $6::float8), stamp.at
              FROM msg, (SELECT clock_timestamp() AS at) stamp
            ON CONFLICT (job_id, step_seq) DO UPDATE
                SET updated_at = now(),
                    output = EXCLUDED.output,
                    error = NULL,
                    run_epoch = EXCLUDED.run_epoch,
                    started_at = EXCLUDED.started_at,
                    finished_at = EXCLUDED.finished_at
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM fence) AS fenced,
               (SELECT count(*) FROM prior) AS replayed,
               (SELECT output FROM prior) AS prior_output,
               (SELECT count(*) FROM msg) AS consumed,
               (SELECT message FROM msg) AS message"""

#: The states of the jobs a wait_jobs names. ($1 ids)
WAIT_JOB_STATES_SQL = """SELECT id, state FROM jorb WHERE id = ANY($1::bigint[])"""

#: The state of the run a wait_dag_run names. ($1 run id)
WAIT_DAG_RUN_STATE_SQL = """SELECT state FROM jorb_dag WHERE id = $1"""

#: The demand latch a job parking on another job sets on it first: the
#: jorb_wake_parked_on_job trigger fires only for a target someone awaits. A
#: no-op once set (the latch is never cleared). ($1 target id)
LATCH_JOB_AWAITED_SQL = """UPDATE jorb SET awaited = TRUE, updated_at = now()
        WHERE id = $1 AND NOT awaited"""

#: ... and on a run, for jorb_dag_wake_parked. ($1 run id)
LATCH_DAG_AWAITED_SQL = """UPDATE jorb_dag SET awaited = TRUE, updated_at = now()
        WHERE id = $1 AND NOT awaited"""

# THE PARK AND THE WAKE SERIALISE ON ONE LOCK: what the parker waits on.
#
# Without it the two are a Dekker pair with nothing between them. The parker's
# park is an UPDATE of its own row; the writer's wake is an UPDATE of the
# parked rows, and an UPDATE judges a row by the version its snapshot sees --
# a park not yet committed reads as 'running', so the wake matches nothing and
# takes no lock. When the writer's commit lands after the park's re-check took
# its snapshot but its wake ran before the park committed, NEITHER side sees
# the other: the message (the key, the outcome) is there and the job sleeps on
# it until a sweep or its timeout. Reproduced with a send committed while a
# park was uncommitted; under load it was a state machine that never received
# its event (a live worker runs no monitor, and a machine's wait has no
# timeout).
#
# So the parker takes an advisory lock on the THING it waits on, exclusively,
# before it parks, and holds it to its commit; the writer's trigger takes the
# same lock SHARED before it looks for parked rows, and holds it to its commit.
# Whichever comes second waits for the first to commit, and then reads it:
#
#   * writer first -- the park waits for the writer's commit, so the park's
#     re-check (a later statement, a fresh snapshot) sees what was written and
#     wakes the job itself;
#   * parker first -- the wake waits for the park's commit, so the wake's
#     UPDATE (a later statement in the trigger, a fresh snapshot) sees the
#     parked row and moves it.
#
# A row lock could not be the meeting point. The writer already holds share
# locks (its own row's fence, the destination's through the foreign key), so a
# writer locking the destination row for update deadlocks two jobs sending to
# each other, and two senders share-locking it then updating deadlock on the
# upgrade. Advisory locks taken shared by every writer never conflict with
# each other, and the parker takes its own exclusively before any row lock, so
# no cycle passes through them. The key is schema-scoped
# (hyperdjango.locks.advisory_key_sql), like the claim lock: two installs in
# one database never serialise each other.
#
# What the key names (jorb_wake_parked.plpgsql spells the same texts):
#   message  jorb_wake:message:<receiving job>      (any topic: the writer
#                                                    cannot know which one the
#                                                    parker filters on)
#   event    jorb_wake:event:<publishing job>:<key>
#   job      jorb_wake:job:<job>
#   dag_run  jorb_wake:dag_run:<run>


def wake_lock_text(kind: str, job_id: int, target: int | None, key: str | None) -> str:
    """The text of the advisory lock a parked wait of ``kind`` meets its
    writer on (see the note above): ``job_id`` is the parking job, ``target``
    and ``key`` the wait's (``jorb.wake_target`` / ``wake_key``)."""
    if kind == "message":
        return f"jorb_wake:message:{job_id}"
    if kind == "event":
        return f"jorb_wake:event:{target}:{key}"
    return f"jorb_wake:{kind}:{target}"


#: The parker's half: the lock on what it waits on, exclusive, first in the
#: parking transaction and held to its commit. ($1 wake_lock_text)
PARK_LOCK_SQL = f"SELECT pg_advisory_xact_lock({advisory_key_sql('$1')})"

#: The writer's half, as jorb_wake_parked takes it over its ``wake_thing``
#: variable (models.JORB_WAKE_PARKED substitutes it for the body's marker).
WAKE_LOCK_KEY_SQL = advisory_key_sql("wake_thing")
