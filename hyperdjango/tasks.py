"""
In-process background task queue for deferred work.

In-process task queue using Python's free-threading (3.14t).
No external dependencies

WARNING: This task system is NOT persistent. All pending tasks, results,
schedules, and dead letters exist only in memory. Process restart = everything
lost. Do NOT use for tasks that must reliably execute (billing, critical
notifications, scheduled reports), or under several server processes (the
doctor refuses it when PROCESS_COUNT > 1): use the job engine's
``hyperdjango.jobs.queue.JobQueue``, whose jobs, retries, dead letters and
schedules (``queue.schedule``) are PostgreSQL rows every process shares.
What every process must run for itself (its own board, gauges, buffer) is
this module's, declared ``per_process=True`` (:class:`TaskScheduler`).

Features:
    - Priority queue (LOW, NORMAL, HIGH, CRITICAL)
    - Task result storage with TaskHandle for state/result/cancel
    - Retry with exponential backoff + jitter
    - Cron task scheduling, evaluated by the platform's cron
      (``hyperdjango.jobs.cron``, the one the job engine's schedules use)
    - Dead letters for permanently failed tasks
    - Task lifecycle hooks (on_success, on_failure, on_retry)
    - Task groups (parallel execution, wait for all)
    - Enhanced stats (avg execution time, tasks/sec, etc.)

Usage:
    from hyperdjango import HyperApp

    app = HyperApp()

    @app.task
    async def send_email(to, subject, body):
        await email_service.send(to, subject, body)

    @app.task(max_attempts=4, retry_delay_seconds=1.0, retry_backoff=2.0,
              retry_on=(ConnectionError, TimeoutError))
    async def fetch_data(url):
        ...

    # Call directly (synchronous):
    send_email("user@example.com", "Hello", "Body")

    # Enqueue for background execution:
    handle = send_email.delay("user@example.com", "Hello", "Body")
    handle.state()   # TaskState.QUEUED / RUNNING / FINISHED / DEAD_LETTERED / ...
    handle.result()   # blocks until done, returns result
    handle.cancel()   # cancel if still pending
"""

import asyncio
import concurrent.futures
import contextlib
import contextvars
import datetime
import inspect
import math
import queue
import threading
import time
import traceback as tb_module
import uuid
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import ClassVar, Protocol

from hyperdjango import deadletters
from hyperdjango.civil import Weekday
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, transaction_db
from hyperdjango.deadletters import MAX_BATCH, ListOrder, RetryOutcome, outcome_of
from hyperdjango.enums import IntEnum, StrEnum

# The enqueue rules and the retry delay of the platform's two queues are one
# set: a task's priority, max_attempts, timeout_seconds, idempotent and retry
# options mean what a job's do, with the same defaults and the same
# refusals. Both are leaves the job engine's package loads without its
# client, registry or models (hyperdjango/jobs/__init__.py).
from hyperdjango.jobs.enqueue_rules import (
    DEFAULT_IDEMPOTENT,
    DEFAULT_PRIORITY,
    check_timeout_seconds,
    validate_priority,
)
from hyperdjango.jobs.retry_strategies import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_RETRY_DELAY_SECONDS,
    DEFAULT_RETRY_BACKOFF,
    DEFAULT_RETRY_DELAY_SECONDS,
    RetryStrategy,
    calculate_retry_delay,
    check_retry_policy,
)
from hyperdjango.logging import logger
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.telemetry import context as _span_context
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.tenantref import (
    InheritTenant,
    TenantRef,
    clear_tenant,
    get_tenant,
    set_tenant,
)
from hyperdjango.threadstart import (
    ContextIsolatingExecutor,
    isolate_default_executor,
    platform_thread,
)
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime

# Named only in TaskDeadLetters.retry's annotation; the audit module reaches
# the models and the request, which a task queue never needs loaded.
lazy from hyperdjango.audit import Actor

# The job engine's schedule timing (the platform's cron and its epoch-anchored
# intervals). Lazy (PEP 810): only a schedule needs it (and its cron library),
# so it is resolved at the first schedule.
lazy from hyperdjango.jobs.timing import ScheduleTiming

# ── Native telemetry metrics (P5.2) ────────────────────────────────────────
# Registered at module load time. Zero cost when telemetry disabled.

_tasks_enqueued = _tel_metrics.Counter(
    "hyperdjango_tasks_enqueued_total",
    "Total tasks enqueued across all functions",
)
_tasks_finished = _tel_metrics.Counter(
    "hyperdjango_tasks_finished_total",
    "Tasks that finished (returned without raising)",
)
_tasks_retried = _tel_metrics.Counter(
    "hyperdjango_tasks_retried_total",
    "Total task retries across all functions",
)

# ── Queue state ─────────────────────────────────────────────────────────────
#
# The four counters above are rates. They tell an operator that enqueue is
# outrunning processing and nothing else, so "the emails stopped going out"
# could equally be a full queue, an open circuit breaker for that one
# function, messages kept as dead letters, or worker threads that
# died — four different fixes, and the evidence for all four lived in Python
# objects with no reader outside one demo service.
#
# The gauges are pushed by `_sample_task_queue_gauges` once per drain tick;
# the counters are bumped where the rejection happens, before the caller's
# exception is raised, so the count survives whatever the caller does with it.

_tasks_queue_depth = _tel_metrics.Gauge(
    "hyperdjango_tasks_queue_depth",
    "Tasks waiting in the queue. Rising against a flat processed rate is a "
    "backlog; pinned at the configured maximum means enqueues are being "
    "refused outright.",
)
_tasks_queue_depth_by_priority = _tel_metrics.GaugeVec(
    "hyperdjango_tasks_queue_depth_by_priority",
    "Waiting tasks at one priority — a backlog made entirely of low-priority "
    "work is a different problem from one holding up critical work.",
    label_names=("priority",),
)
_tasks_workers_live = _tel_metrics.Gauge(
    "hyperdjango_tasks_workers_live",
    "Worker threads still alive. Below workers_total means a worker died and "
    "nothing is serving its share of the queue.",
)
_tasks_workers_total = _tel_metrics.Gauge(
    "hyperdjango_tasks_workers_total",
    "Worker threads started by running queues.",
)
_tasks_circuits_open = _tel_metrics.Gauge(
    "hyperdjango_tasks_circuits_open",
    "Task functions whose circuit breaker is open or half-open — every "
    "enqueue for those functions is currently refused.",
)
_tasks_rejected_total = _tel_metrics.CounterVec(
    "hyperdjango_tasks_rejected_total",
    "Enqueues refused, by cause: queue_full is capacity, owner_limit is one "
    "caller's pending quota, circuit_open is a function the breaker cut off. "
    "Three different fixes.",
    label_names=("reason",),
)

_tasks_abandoned_total = _tel_metrics.Counter(
    "hyperdjango_tasks_abandoned_total",
    "Timed synchronous tasks still running after their timeout and the stop "
    "grace. Python cannot stop the thread, so each one is still executing; "
    "none is retried unless its task is declared idempotent.",
)

_REJECT_QUEUE_FULL = "queue_full"
_REJECT_OWNER_LIMIT = "owner_limit"
_REJECT_CIRCUIT_OPEN = "circuit_open"

__all__ = [
    "TaskPriority",
    "TaskState",
    "CircuitState",
    "TaskMessage",
    "TaskResult",
    "TaskInfo",
    "TaskCaller",
    "TaskNotFound",
    "TaskAccessRefused",
    "CircuitPolicy",
    "ScheduleInfo",
    "default_task_queue",
    "TaskHandle",
    "TaskQueue",
    "TaskQueueStats",
    "TaskDecorator",
    "TaskGroup",
    "DeadLetter",
    "TaskDeadLetters",
    "CircuitBreakerState",
    "ScheduleEntry",
    "TaskScheduler",
    "TaskOwnerLimitExceeded",
    "TaskCircuitOpenError",
    "TaskTimeoutError",
    "TaskShutdownReport",
    "shutdown_tasks",
    "task",
    "task_stop_requested",
    "WeeklyAt",
]


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TaskPriority(IntEnum):
    """Task priority levels, on the job engine's scale: a LOWER number runs
    first (workers claim the smallest ``priority`` first), ``NORMAL`` is the
    engine's default (``enqueue_rules.DEFAULT_PRIORITY``), and every level
    is one a default worker fleet claims (at or under
    ``DEFAULT_PRIORITY_CEILING``). A task's priority ported to a job means
    the same urgency."""

    CRITICAL = 0
    HIGH = 50
    NORMAL = DEFAULT_PRIORITY
    LOW = 500


class TaskState(StrEnum):
    """Where a task is in its lifecycle: the platform's one vocabulary, shared
    with the job engine's states (``hyperdjango.jobs.db.JobState``).

    ``QUEUED`` waits for a worker (or for the COMMIT of the transaction it
    rides), ``RUNNING`` is on one, ``RETRYING`` failed an attempt and waits
    out its backoff, ``FINISHED`` returned, ``DEAD_LETTERED`` ran out of
    attempts and is in the queue's dead letters, ``CANCELLED`` was cancelled.
    ``REFUSED`` was never queued: the enqueue was turned away (an open
    circuit, the owner's pending limit, a full queue), so there is no letter
    to replay. The last four are terminal.
    """

    QUEUED = deadletters.QUEUED
    RUNNING = "running"
    RETRYING = "retrying"
    FINISHED = "finished"
    DEAD_LETTERED = deadletters.DEAD_LETTERED
    REFUSED = "refused"
    CANCELLED = "cancelled"


class CircuitState(StrEnum):
    """Circuit breaker state machine."""

    CLOSED = "closed"  # Normal — tasks execute
    OPEN = "open"  # Tripped — tasks rejected
    HALF_OPEN = "half_open"  # Probing — one task allowed through


class TaskOwnerLimitExceeded(RuntimeError):
    """Raised when an owner exceeds its per-owner pending task limit
    (``TASK_MAX_PENDING_PER_OWNER``); nothing was queued."""


class TaskNotFound(LookupError):
    """No task with that id is known to this queue (never enqueued here, or its
    record was evicted after it finished)."""


class TaskAccessRefused(PermissionError):
    """The caller is neither the task's owner nor staff."""


class TaskCircuitOpenError(RuntimeError):
    """Raised when the circuit breaker for a task type is open."""


class TaskTimeoutError(TimeoutError):
    """A task ran past its timeout.

    ``abandoned`` is True when the task is STILL RUNNING: a synchronous task
    runs on a thread Python cannot stop, and one that did not stop within
    ``TASK_TIMEOUT_STOP_GRACE_SECONDS`` of being asked (:func:`task_stop_requested`)
    keeps executing after this is raised. Running it again beside itself would
    do its side effects twice, so an abandoned task is retried only when it was
    declared ``idempotent``. A task that stopped when asked, and every timed-out
    coroutine (``asyncio.wait_for`` cancels it), is not abandoned and follows
    the ordinary retry policy.
    """

    def __init__(self, message: str, *, abandoned: bool) -> None:
        super().__init__(message)
        self.abandoned = abandoned


# The stop request of the timed task running in this context: set by the
# worker when the task's timeout passes, read by the task through
# task_stop_requested(). A ContextVar, because the task runs inside its own
# context copy on a pool thread, and only timed tasks carry one.
_task_stop: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "hyperdjango_task_stop", default=None
)


def task_stop_requested() -> bool:
    """True once the running task has been asked to stop.

    A long synchronous task with a ``timeout_seconds`` should poll this between units
    of work and return (or raise) when it turns true: its thread cannot be
    killed, so stopping is the task's own cooperation. A task that stops within
    ``TASK_TIMEOUT_STOP_GRACE_SECONDS`` is an ordinary timeout — retried by its policy;
    one that does not is abandoned and reported as still running. Always False
    outside a timed task.
    """
    stop = _task_stop.get()
    return stop is not None and stop.is_set()


def _await_timed_future(
    future: concurrent.futures.Future[object], timeout: float, stop: threading.Event
) -> object:
    """The outcome of a timed synchronous task, deciding whether it is abandoned.

    Past ``timeout`` the attempt is a timeout, whatever the task does next: the
    caller declared the bound, and the retry policy it chose is what answers a
    timeout. What the grace decides is only whether the task is still RUNNING.
    It is asked to stop and given ``TASK_TIMEOUT_STOP_GRACE_SECONDS``; if it ends
    inside it (by returning, or raising because it was asked) nothing is left
    running and a retry would run after it, not beside it. If it is still
    running it is abandoned: counted, and reported with ``abandoned=True`` so
    the caller does not schedule a retry beside it.
    """
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        pass
    # Still queued for a pool thread (every slot busy): it has not started, so
    # cancelling it is a real stop and nothing is left running.
    if future.cancel():
        raise TaskTimeoutError(
            f"Task timed out after {timeout}s before a timed-task thread was "
            f"free to start it; it was cancelled without running",
            abandoned=False,
        )
    stop.set()
    grace = float(get_setting("TASK_TIMEOUT_STOP_GRACE_SECONDS"))
    try:
        future.result(timeout=grace)
    except concurrent.futures.TimeoutError:
        _tasks_abandoned_total.inc(1)
        raise TaskTimeoutError(
            f"Task timed out after {timeout}s and did not stop within "
            f"{grace}s of being asked; it was abandoned still running",
            abandoned=True,
        ) from None
    # blind-except: whatever the task raised after being asked to stop is how it stopped; the attempt is the timeout either way, and the original error is chained.
    except BaseException as exc:
        raise TaskTimeoutError(
            f"Task timed out after {timeout}s and stopped when asked",
            abandoned=False,
        ) from exc
    raise TaskTimeoutError(
        f"Task timed out after {timeout}s and finished within the stop grace",
        abandoned=False,
    )


def _retry_allowed_after(exc: BaseException, idempotent: bool) -> bool:
    """Whether a failed attempt may be retried at all, before the retry policy.

    Only an abandoned task is refused: it is still running, and a retry would
    run beside it unless the task says doing its work twice is harmless.
    """
    if isinstance(exc, TaskTimeoutError) and exc.abandoned:
        return idempotent
    return True


def _check_enqueue_options(
    priority: int,
    max_attempts: int,
    retry_delay_seconds: float,
    max_retry_delay_seconds: float,
    retry_backoff: float,
    timeout_seconds: float | None,
) -> None:
    """Refuse, by name, a task option the job engine would refuse for a job:
    the same checks, so an option means one thing on both queues. A priority
    a default worker fleet would never claim; a retry budget outside
    ``check_max_attempts``; a retry delay that is negative, NaN, infinite or
    above a year, or a backoff below 1 (``check_retry_policy`` -- a negative
    delay used to reach the retry thread's sleep and strand the task in
    RETRYING); a timeout that is not a finite number above 0
    (``check_timeout_seconds``). Run by ``TaskQueue.enqueue`` and by
    :class:`TaskDecorator`, so ``@task`` refuses a bad policy where it is
    declared."""
    validate_priority(priority)
    check_retry_policy(
        retry_delay_seconds,
        max_retry_delay_seconds,
        retry_backoff,
        max_attempts=max_attempts,
    )
    check_timeout_seconds(timeout_seconds, "timeout_seconds")


# States considered terminal for cleanup eviction
_DONE_STATES: frozenset[str] = frozenset(
    {
        TaskState.FINISHED,
        TaskState.DEAD_LETTERED,
        TaskState.REFUSED,
        TaskState.CANCELLED,
    }
)

# Sentinel priority: below CRITICAL so sentinels dequeue before any real task
# (PriorityQueue pops the smallest, and the smallest priority runs first).
_SENTINEL_PRIORITY: int = TaskPriority.CRITICAL - 1


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TaskMessage:
    """A queued task invocation."""

    func: Callable
    args: tuple
    kwargs: dict[str, object]
    task_id: str
    priority: int = TaskPriority.NORMAL  # int to allow the sentinel below CRITICAL
    enqueued_at: datetime.datetime = field(default_factory=utc_now)
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS
    max_retry_delay_seconds: float = DEFAULT_MAX_RETRY_DELAY_SECONDS
    retry_backoff: float = DEFAULT_RETRY_BACKOFF
    retry_on: tuple[type[BaseException], ...] | None = None
    attempt: int = 0
    on_success: Callable | None = None
    on_failure: Callable | None = None
    on_retry: Callable | None = None
    timeout_seconds: float | None = None  # None: no timeout
    owner: str | None = None  # whose pending work this is (per-owner limit)
    # Running it twice is harmless: the one thing that lets a timed-out task
    # still running on its thread be retried beside itself.
    idempotent: bool = DEFAULT_IDEMPOTENT
    # The tenant the task acts inside, fixed at enqueue (None = unscoped). The
    # worker re-enters it in the task's own context copy on every attempt.
    tenant: TenantRef | None = None
    # The span active at enqueue, so the task's spans join the enqueuer's trace
    # and its log records carry that trace id. None when nothing was traced.
    span: SpanContext | None = None

    def __lt__(self, other: TaskMessage) -> bool:
        """PriorityQueue needs comparison. A lower priority dequeues first."""
        return self.priority < other.priority


@dataclass(slots=True)
class TaskResult:
    """Stored result of a task execution."""

    task_id: str
    state: TaskState
    result: object | None = None
    error: str | None = None
    started_at: datetime.datetime | None = None
    finished_at: datetime.datetime | None = None
    attempts: int = 0


class TaskCaller(Protocol):
    """Who is asking about a task: the account a request is signed in as.

    ``SessionUser`` and ``User`` both qualify. A task is its owner's — the
    ``owner`` it was enqueued with — and staff's.
    """

    @property
    def id(self) -> int | str | None: ...

    @property
    def is_staff(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class TaskInfo:
    """One task as the queue knows it: what, whose, where it is, and how it ended.

    Every ``*_at`` is an instant: an aware UTC ``datetime`` read off the
    platform clock (``hyperdjango.clock.utc_now``), as on :class:`TaskResult`
    and :class:`DeadLetter`, so it means the same thing on the wire as every
    other ``*_at`` the platform serves. A duration is measured on the monotonic
    clock and never served as an instant.
    ``result`` and ``error`` are set only once the task has finished.
    """

    task_id: str
    name: str
    state: TaskState
    owner: str | None
    enqueued_at: datetime.datetime
    started_at: datetime.datetime | None
    finished_at: datetime.datetime | None
    attempts: int
    result: object | None
    error: str | None

    @property
    def is_done(self) -> bool:
        return self.state in _TERMINAL_STATES

    def visible_to(self, caller: TaskCaller | None) -> bool:
        """Whether ``caller`` may see this task: its owner, or staff.

        A task enqueued with no ``owner`` is nobody's, so only staff sees it;
        an anonymous caller (None, or no id) owns nothing.
        """
        if caller is None:
            return False
        if caller.is_staff:
            return True
        return (
            caller.id is not None
            and self.owner is not None
            and self.owner == str(caller.id)
        )


@dataclass(frozen=True, slots=True)
class CircuitPolicy:
    """The circuit-breaker settings a queue runs with."""

    failure_threshold: int
    recovery_seconds: float
    failure_window_seconds: float
    probe_lease_seconds: float


@dataclass(frozen=True, slots=True)
class ScheduleInfo:
    """One scheduled recurring task, as an operator lists it.

    ``cron`` is the expression it fires on (a daily, hourly, weekly or
    minutely time is compiled to one, evaluated in UTC); ``None`` for an
    interval. ``next_run_at`` is the instant it fires next.
    """

    schedule_id: str
    name: str
    task_name: str
    every_seconds: float | None
    cron: str | None
    enabled: bool
    next_run_at: datetime.datetime


@dataclass(slots=True)
class TaskQueueStats:
    """Comprehensive task queue statistics."""

    queued: int
    running: int
    finished: int
    dead_lettered: int
    retried: int
    workers: int
    queue_running: bool
    dead_letters: int
    scheduled: int
    avg_execution_time_ms: float
    tasks_per_second: float


@dataclass(frozen=True, slots=True)
class TaskPolicy:
    """How a task was asked to run: everything a replay re-applies.

    The enqueue-time options of a :class:`TaskMessage`, without its runtime
    state (task id, attempt count, enqueue time, the enqueuer's span) and
    without its tenant, which the letter records beside it. The defaults are
    ``TaskQueue.enqueue``'s.
    """

    priority: int = TaskPriority.NORMAL  # as TaskMessage carries it
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS
    max_retry_delay_seconds: float = DEFAULT_MAX_RETRY_DELAY_SECONDS
    retry_backoff: float = DEFAULT_RETRY_BACKOFF
    retry_on: tuple[type[BaseException], ...] | None = None
    on_success: Callable | None = None
    on_failure: Callable | None = None
    on_retry: Callable | None = None
    timeout_seconds: float | None = None
    owner: str | None = None
    idempotent: bool = DEFAULT_IDEMPOTENT


@dataclass(slots=True)
class DeadLetter:
    """A task that permanently failed after all retries exhausted."""

    task_id: str
    func_name: str
    args: tuple
    kwargs: dict[str, object]
    error: str
    traceback: str
    failed_at: datetime.datetime
    attempts: int
    # The function to run again on replay.
    func: Callable
    # The tenant the failed task acted inside. Part of what a replay needs:
    # retrying the letter without it would run the work against no tenant.
    tenant: TenantRef | None = None
    # The retry policy, hooks, timeout, priority and user the task was enqueued
    # with. A replay without them runs at the default priority, with no retries,
    # no timeout and none of the caller's hooks — a different task.
    policy: TaskPolicy = field(default_factory=TaskPolicy)


@dataclass(slots=True)
class CircuitBreakerState:
    """Per-function circuit breaker tracking."""

    state: CircuitState = CircuitState.CLOSED
    failure_count: int = 0
    success_count: int = 0
    # Monotonic readings, for the failure window and the recovery timeout.
    last_failure_monotonic: float = 0.0
    opened_monotonic: float = 0.0
    # The instant the circuit last opened (what an operator is shown).
    opened_at: datetime.datetime | None = None
    half_open_attempts: int = 0
    # The half-open probe's lease: which enqueued task holds it and until when.
    # A probe refused after it was granted (per-owner limit, full queue,
    # cancelled, rolled back) releases it at once; one that is never heard
    # from again releases it when the lease runs out.
    probe_task_id: str = ""
    probe_until: float = 0.0


@dataclass(slots=True)
class ScheduleEntry:
    """A scheduled recurring task."""

    task: TaskDecorator
    args: tuple
    kwargs: dict[str, object]
    every_seconds: float | None = None
    cron: str | None = None
    enabled: bool = True
    schedule_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tenant: TenantRef | None = None
    # The schedule's name: unique on its scheduler, the same in every process
    # that adds the same schedule.
    name: str = ""


# ---------------------------------------------------------------------------
# TaskHandle -- returned by .delay()
# ---------------------------------------------------------------------------


_TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {
        TaskState.FINISHED,
        TaskState.DEAD_LETTERED,
        TaskState.REFUSED,
        TaskState.CANCELLED,
    }
)


def _raise_unless_finished(task_id: str, tr: TaskResult) -> None:
    """Raise RuntimeError for a terminal task that did not finish."""
    if tr.state == TaskState.DEAD_LETTERED:
        raise RuntimeError(f"Task {task_id} failed: {tr.error}")
    if tr.state == TaskState.REFUSED:
        raise RuntimeError(f"Task {task_id} was refused: {tr.error}")
    if tr.state == TaskState.CANCELLED:
        raise RuntimeError(f"Task {task_id} was cancelled")


class TaskHandle:
    """Handle to a background task. Use to check state, get result, or cancel.

    Performance note: the `threading.Event` used by `result()`/`wait()` is
    created lazily (on first waiter), not eagerly in __init__. Under the
    `fire_and_forget` workload — the common case for background tasks
    that never call `.result()` — this saves ~1.5 μs per enqueue by
    skipping the Event + internal Condition + Lock object allocations.
    Measured at ~10 % throughput improvement on enqueue-dominated hot
    paths in task #188's cProfile audit.
    """

    def __init__(
        self,
        task_id: str,
        results: dict[str, TaskResult],
        lock: threading.Lock,
        queue: object
        | None = None,  # TaskQueue — forward ref, defined after this class
        owner: str | None = None,
        name: str = "",
        enqueued_at: datetime.datetime | None = None,
    ):
        self.task_id: str = task_id
        # What the task runs and when it was enqueued: read by TaskQueue.get.
        self._name: str = name
        self._enqueued_at: datetime.datetime = (
            enqueued_at if enqueued_at is not None else utc_now()
        )
        self._results: dict[str, TaskResult] = results
        self._lock: threading.Lock = lock
        # _done_event is created lazily by _ensure_event() the first time
        # a caller actually blocks on result()/wait(). Worker-side "mark
        # done" happens via mark_done() which signals only if an event
        # has already been created — otherwise the worker has nothing to
        # do beyond updating the results dict under _lock, and the next
        # state() / result() call will pick up the terminal state
        # directly from the dict without needing an event at all.
        self._done_event: threading.Event | None = None
        self._queue: TaskQueue | None = queue
        self._owner: str | None = owner
        # Terminal-result snapshot, cached by mark_done(). The shared results
        # dict is capacity-bounded and evicts old terminal entries (see
        # TaskQueue._maybe_cleanup), but a caller may hold this handle long
        # after that eviction. Caching the caller's own result here keeps it
        # readable for the handle's lifetime — eviction bounds the QUEUE's
        # memory, not the caller's view — and is freed when the handle is GC'd.
        self._final: TaskResult | None = None

    def _current_result(self) -> TaskResult | None:
        """This task's TaskResult: the live shared-dict entry, or the cached
        terminal snapshot if that entry was already evicted. MUST hold _lock."""
        tr = self._results.get(self.task_id)
        if tr is not None:
            return tr
        return self._final

    def _ensure_event(self) -> threading.Event:
        """Create the completion Event on demand.

        MUST be called while holding self._lock so the worker's
        `mark_done()` (which also runs under _lock) can never race with
        event creation.
        """
        if self._done_event is None:
            ev = threading.Event()
            # If the task already finished before any waiter showed up,
            # the event must be pre-signaled.
            tr = self._current_result()
            if tr is not None and tr.state in _TERMINAL_STATES:
                ev.set()
            self._done_event = ev
        return self._done_event

    def mark_done(self) -> None:
        """Signal task completion. MUST be called under self._lock AFTER
        writing the terminal TaskResult into self._results.

        If no waiter has called result()/wait() yet, this is a no-op —
        the next result() call will see the terminal state directly in
        the results dict.
        """
        # Snapshot the terminal result so this handle stays readable even after
        # the shared results dict evicts the entry (see _current_result). Runs
        # under _lock, immediately after the terminal TaskResult was written.
        self._final = self._results.get(self.task_id)
        if self._done_event is not None:
            self._done_event.set()

    def state(self) -> TaskState:
        """Return current task state."""
        with self._lock:
            tr = self._current_result()
        if tr is None:
            return TaskState.QUEUED
        return tr.state

    def result(self, timeout: float | None = None) -> object:
        """Block until the task is done and return its result.

        Raises RuntimeError if the task failed.
        Raises TimeoutError if timeout expires before completion.
        """
        # Fast path: if the task already finished, skip event creation
        # entirely and read the result directly.
        with self._lock:
            tr = self._current_result()
            if tr is not None and tr.state in _TERMINAL_STATES:
                _raise_unless_finished(self.task_id, tr)
                return tr.result
            evt = self._ensure_event()

        if not evt.wait(timeout=timeout):
            raise TimeoutError(
                f"Task {self.task_id} did not complete within {timeout}s"
            )
        with self._lock:
            # _current_result (not a bare subscript): the shared entry can be
            # evicted between the event firing and this read, but mark_done
            # cached the terminal result on this handle, so it stays readable.
            tr = self._current_result()
        _raise_unless_finished(self.task_id, tr)
        return tr.result

    def cancel(self) -> bool:
        """Cancel the task if it is still pending or retrying. Returns True if cancelled."""
        with self._lock:
            tr = self._current_result()
            if tr is None or tr.state in (TaskState.QUEUED, TaskState.RETRYING):
                # A RETRYING task has a pending retry Timer that will re-enqueue
                # it. The CANCELLED marker we write below is the worker's only
                # stop signal — but it is terminal and can be LRU-evicted before
                # the retry fires. Record the id in an eviction-immune set so the
                # worker still skips it. (QUEUED tasks are already in the queue
                # and their non-terminal marker is never evicted, so they need no
                # extra bookkeeping.)
                if (
                    tr is not None
                    and tr.state == TaskState.RETRYING
                    and self._queue is not None
                ):
                    self._queue._cancelled_retries.add(self.task_id)
                self._results[self.task_id] = TaskResult(
                    task_id=self.task_id,
                    state=TaskState.CANCELLED,
                    finished_at=utc_now(),
                )
                self.mark_done()
                # Decrement per-owner pending count on cancel
                if self._queue and self._owner:
                    self._queue._decrement_owner_pending(self._owner)
                # A cancelled half-open probe will never run, so it cannot be
                # the one that decides the circuit: hand the probe back.
                if self._queue is not None:
                    self._queue._release_probe(self.task_id)
                return True
            return False

    def _info(self) -> TaskInfo:
        """This task as a TaskInfo. MUST hold _lock."""
        tr = self._current_result()
        state = TaskState.QUEUED if tr is None else tr.state
        done = state in _TERMINAL_STATES
        return TaskInfo(
            task_id=self.task_id,
            name=self._name,
            state=state,
            owner=self._owner,
            enqueued_at=self._enqueued_at,
            started_at=None if tr is None else tr.started_at,
            finished_at=None if tr is None else tr.finished_at,
            attempts=0 if tr is None else tr.attempts,
            result=tr.result if done and tr is not None else None,
            error=tr.error if done and tr is not None else None,
        )

    def is_done(self) -> bool:
        """Return True if the task has finished (success, failed, or cancelled)."""
        with self._lock:
            tr = self._current_result()
            return tr is not None and tr.state in _TERMINAL_STATES


# ---------------------------------------------------------------------------
# Dead letters
# ---------------------------------------------------------------------------


class TaskDeadLetters:
    """Thread-safe dead letter storage with configurable max size, and the
    task queue's dead letters as ``deadletters.DeadLetters``: bound to its
    queue (the store), listed newest first, filtered by the task function's
    name (``of``), retried by task id.

    Belongs to one :class:`TaskQueue` — the queue whose failed tasks it holds —
    and replays onto that queue: a custom queue's letter replayed onto another
    queue (one that may never have been started) would sit there unrun, and the
    handle's ``result()`` would block. The letters live in this process's
    memory, so no command line reaches them; the application's own surfaces
    do (``services/task_queue``).
    """

    FILTER: ClassVar[str] = "func_name"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "task"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.TASKS
    )

    def __init__(self, queue: TaskQueue, max_size: int = 10000):
        self._queue: TaskQueue = queue
        self._letters: list[DeadLetter] = []
        self._lock: threading.Lock = threading.Lock()
        self._max_size: int = max_size
        self._by_id: dict[str, DeadLetter] = {}

    def push(self, letter: DeadLetter) -> None:
        """Add a dead letter. Drops oldest if max size exceeded."""
        with self._lock:
            if len(self._letters) >= self._max_size:
                evicted = self._letters.pop(0)
                self._by_id.pop(evicted.task_id, None)
            self._letters.append(letter)
            self._by_id[letter.task_id] = letter

    def pop(self) -> DeadLetter | None:
        """Remove and return the oldest dead letter."""
        with self._lock:
            if not self._letters:
                return None
            letter = self._letters.pop(0)
            self._by_id.pop(letter.task_id, None)
            return letter

    def peek(self, n: int = 10) -> Sequence[DeadLetter]:
        """Return up to n most recent dead letters without removing them."""
        with self._lock:
            return list(self._letters[-n:])

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[DeadLetter]:
        """The dead letters (of task function ``of``), newest first, at most
        ``limit``."""
        with self._lock:
            letters = list(reversed(self._letters))
        return [letter for letter in letters if of is None or letter.func_name == of][
            :limit
        ]

    async def retry(
        self,
        ids: Sequence[str] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[str]:
        """Replay the dead letters among ``ids`` (None: every one) of task
        function ``of`` (:meth:`replay`, each on this queue as it was asked
        to run). A letter the queue turns away (the owner's pending limit, an
        open circuit) is refused with why and stays a dead letter."""
        asked = None if ids is None else sorted(set(ids))
        with self._lock:
            held = {letter.task_id: letter for letter in self._letters}
        chosen = sorted(
            task_id
            for task_id, letter in held.items()
            if (asked is None or task_id in asked)
            and (of is None or letter.func_name == of)
        )[:MAX_BATCH]
        taken: list[str] = []
        unsendable: dict[str, str] = {}
        for task_id in chosen:
            if dry_run:
                taken.append(task_id)
                continue
            try:
                if self.replay(task_id) is not None:
                    taken.append(task_id)
            except (TaskOwnerLimitExceeded, TaskCircuitOpenError) as refused:
                unsendable[task_id] = str(refused)
        if taken and not dry_run:
            logger.info(
                "task dead letters {ids} replayed by actor {actor} ({via})",
                ids=taken,
                actor=actor.id,
                via=actor.via,
            )
        states = {task_id: TaskState.DEAD_LETTERED.value for task_id in held}
        if not dry_run:
            await deadletters.count_requeued(self.SUBSYSTEM, len(taken), None)
        return outcome_of(
            asked,
            taken,
            states,
            noun=self.NOUN,
            dry_run=dry_run,
            unsendable=unsendable,
        )

    def describe(self, row: DeadLetter) -> dict[str, JSONValue]:
        return {
            "id": row.task_id,
            "func_name": row.func_name,
            "attempts": row.attempts,
            "settled_at": format_datetime(row.failed_at),
            "last_error": row.error,
        }

    def replay(self, task_id: str) -> TaskHandle | None:
        """Re-enqueue a dead letter on the queue that owns it, as it was asked
        to run: :meth:`retry`'s one-letter step, for an in-process caller that
        waits on the replay's own handle (which a :class:`RetryOutcome`, an
        answer of ids, cannot carry).

        The replay carries the letter's tenant and its whole policy — priority,
        retries and their backoff, the exceptions retried on, the hooks, the
        timeout and the user it counts against. Returns the new TaskHandle, or
        None when no letter has this id.

        The letter is taken out before the enqueue, so two concurrent retries
        of one id replay it once. When the queue refuses the replay (the owner's
        pending limit, an open circuit), the refusal propagates and the letter
        is put back where it was: a replay that never ran must not lose the
        only record of the failed task.
        """
        with self._lock:
            letter = self._by_id.pop(task_id, None)
            if letter is None:
                return None
            position = next(i for i, dl in enumerate(self._letters) if dl is letter)
            del self._letters[position]

        policy = letter.policy
        try:
            return self._queue.enqueue(
                letter.func,
                *letter.args,
                priority=policy.priority,
                max_attempts=policy.max_attempts,
                retry_delay_seconds=policy.retry_delay_seconds,
                max_retry_delay_seconds=policy.max_retry_delay_seconds,
                retry_backoff=policy.retry_backoff,
                retry_on=policy.retry_on,
                on_success=policy.on_success,
                on_failure=policy.on_failure,
                on_retry=policy.on_retry,
                timeout_seconds=policy.timeout_seconds,
                owner=policy.owner,
                idempotent=policy.idempotent,
                tenant=letter.tenant,
                **letter.kwargs,
            )
        except TaskOwnerLimitExceeded, TaskCircuitOpenError:
            with self._lock:
                self._letters.insert(min(position, len(self._letters)), letter)
                self._by_id[letter.task_id] = letter
            raise

    def clear(self) -> None:
        """Remove all dead letters."""
        with self._lock:
            self._letters.clear()
            self._by_id.clear()

    @property
    def size(self) -> int:
        """Number of dead letters currently stored."""
        with self._lock:
            return len(self._letters)


# ---------------------------------------------------------------------------
# Task Queue
# ---------------------------------------------------------------------------


def _task_context(msg: TaskMessage) -> contextvars.Context:
    """A fresh copy of the worker's context, inside the task's tenant and trace.

    The tenant is written in both directions: a message that carries none
    clears the variable rather than trusting the copy to be empty, so a task
    enqueued unscoped runs unscoped even if something ever did leave a tenant
    in the worker's own context. The copy is discarded after the attempt, so
    nothing here needs resetting. Called once per attempt, which is how a
    retry keeps its tenant: the retry message carries the same fields.
    """
    ctx = contextvars.copy_context()
    tenant = msg.tenant
    if tenant is None:
        ctx.run(clear_tenant)
    else:
        ctx.run(
            set_tenant, tenant.tenant_id, tenant.hierarchy, tenant.kind, tenant.slug
        )
    span = msg.span
    if span is not None:
        ctx.run(_span_context.set, span)
    return ctx


def _positive_or_none(value: object, name: str) -> int | None:
    """A limit that is a positive int, or None for no limit; 0 is refused
    (``none`` is the one spelling of no limit)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"{name}={value!r}: a positive int, or None (none) for no limit; "
            "0 is not a spelling of no limit"
        )
    return value


def _at_least(value: int, floor: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < floor:
        raise ValueError(f"{name}={value!r}: an int of at least {floor}")
    return value


def _above_zero(value: float, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not (math.isfinite(value) and value > 0)
    ):
        raise ValueError(f"{name}={value!r}: a finite number of seconds above 0")
    return float(value)


class TaskQueue:
    """In-process priority-based background task queue.

    Uses a thread pool to execute tasks concurrently.
    Thread-safe for Python 3.14t free-threading.

    ``is_process_shared`` is False, always: the queue, its circuit breakers,
    per-owner limits and dead letters are this process's memory. With several
    server processes the doctor refuses it -- unless ``per_process=True`` says
    that is the point (the queue a per-process scheduler runs its own
    process's work on: see :class:`TaskScheduler`), which the doctor reads as
    such (``process_scope.install_authority(..., per_process=)``). A queue
    whose jobs every process shares is the job engine's
    (``hyperdjango.jobs.queue.JobQueue``).

    The owner limit and the circuit breaker are keyword parameters, named as
    :class:`~hyperdjango.jobs.queue.JobQueue` names them; each unsaid one is
    its ``TASK_*`` setting (``TASK_MAX_PENDING_PER_OWNER``, whose ``none`` is
    no limit; ``TASK_CIRCUIT_FAILURE_THRESHOLD``,
    ``TASK_CIRCUIT_RECOVERY_SECONDS``, ``TASK_CIRCUIT_FAILURE_WINDOW_SECONDS``,
    ``TASK_CIRCUIT_PROBE_LEASE_SECONDS``).
    """

    #: Where this queue's state lives: this process's memory.
    is_process_shared: bool = False

    def __init__(
        self,
        workers: int | None = None,
        max_queue_size: int | None = None,
        *,
        per_process: bool = False,
        max_pending_per_owner: int | None = None,
        circuit_failure_threshold: int | None = None,
        circuit_recovery_seconds: float | None = None,
        circuit_failure_window_seconds: float | None = None,
        circuit_probe_lease_seconds: float | None = None,
    ):
        #: Per-process state is the point (the doctor accepts this queue under
        #: several processes): the flag as given, never folded into
        #: ``is_process_shared``, which says where the state lives.
        self.per_process: bool = per_process
        _workers = workers if workers is not None else int(get_setting("TASK_WORKERS"))
        _max_q = (
            max_queue_size
            if max_queue_size is not None
            else int(get_setting("TASK_MAX_QUEUE_SIZE"))
        )
        self._queue: queue.PriorityQueue[TaskMessage | None] = queue.PriorityQueue(
            maxsize=_max_q
        )
        self._workers: list[threading.Thread] = []
        self._running: bool = False
        self._num_workers: int = _workers
        self._lock: threading.Lock = threading.Lock()

        # Shared, bounded executor for TIMED sync tasks. Running each timed task
        # in its own single-thread executor + shutdown(wait=False) orphaned one
        # thread per over-running task with NO bound (Python can't kill a
        # thread). A single pool caps how many orphaned/over-running timed tasks
        # can accumulate — beyond that, new timed tasks queue for a slot instead
        # of spawning unbounded threads. Lazily created on first timed task
        # (apps with no timed tasks never allocate it); shut down in stop().
        self._timed_executor: ContextIsolatingExecutor | None = None
        self._timed_executor_lock: threading.Lock = threading.Lock()

        # Results store
        self._results: dict[str, TaskResult] = {}
        self._results_lock: threading.Lock = threading.Lock()
        self._handles: dict[str, TaskHandle] = {}
        # Task ids cancelled WHILE RETRYING. The CANCELLED result is terminal and
        # therefore evictable by _maybe_cleanup; if it is evicted during the
        # retry delay, the worker's cancel-check (which reads _results directly)
        # would miss it and run the cancelled task anyway — also double-releasing
        # the per-owner slot. This set is NOT subject to LRU eviction, so the
        # pending retry is reliably skipped. Entries are removed when the retry
        # is observed (or its terminal result is written). Protected by
        # _results_lock. Bounded by the count of in-flight cancelled retries.
        self._cancelled_retries: set[str] = set()

        # Stats counters -- protected by _lock
        self._tasks_finished: int = 0
        self._tasks_dead_lettered: int = 0
        self._tasks_retried: int = 0
        self._tasks_running: int = 0
        self._total_execution_time_ms: float = 0.0
        self._stats_start_time: float = time.monotonic()

        # Cleanup tracking -- evict completed results after this many accumulate
        # Protected by _results_lock (same as _results and _handles)
        self._max_completed_results: int = int(
            get_setting("TASK_MAX_COMPLETED_RESULTS")
        )
        self._cleanup_counter: int = 0
        self._cleanup_interval: int = int(get_setting("TASK_CLEANUP_INTERVAL"))

        # Dead letters
        self.dead_letters: TaskDeadLetters = TaskDeadLetters(
            self, max_size=int(get_setting("TASK_DEAD_LETTERS_MAX_SIZE"))
        )

        # Per-owner pending task limits
        self._owner_pending: dict[str, int] = {}  # owner → pending count
        self._owner_pending_lock: threading.Lock = threading.Lock()
        # None: no limit (the setting's `none`, its default).
        self._max_pending_per_owner: int | None = _positive_or_none(
            max_pending_per_owner
            if max_pending_per_owner is not None
            else get_setting("TASK_MAX_PENDING_PER_OWNER"),
            "max_pending_per_owner",
        )

        # Circuit breaker per function name
        self._circuit_breakers: dict[str, CircuitBreakerState] = {}
        self._circuit_lock: threading.Lock = threading.Lock()
        self._circuit_failure_threshold: int = _at_least(
            circuit_failure_threshold
            if circuit_failure_threshold is not None
            else int(get_setting("TASK_CIRCUIT_FAILURE_THRESHOLD")),
            1,
            "circuit_failure_threshold",
        )
        self._circuit_recovery_seconds: float = _above_zero(
            circuit_recovery_seconds
            if circuit_recovery_seconds is not None
            else float(get_setting("TASK_CIRCUIT_RECOVERY_SECONDS")),
            "circuit_recovery_seconds",
        )
        self._circuit_failure_window_seconds: float = _above_zero(
            circuit_failure_window_seconds
            if circuit_failure_window_seconds is not None
            else float(get_setting("TASK_CIRCUIT_FAILURE_WINDOW_SECONDS")),
            "circuit_failure_window_seconds",
        )
        self._circuit_probe_lease_seconds: float = _above_zero(
            circuit_probe_lease_seconds
            if circuit_probe_lease_seconds is not None
            else float(get_setting("TASK_CIRCUIT_PROBE_LEASE_SECONDS")),
            "circuit_probe_lease_seconds",
        )
        # task id -> function name, for every task holding a half-open probe.
        # Protected by _circuit_lock; empty unless some circuit is half-open.
        self._probe_owners: dict[str, str] = {}

    def _get_timed_executor(self) -> ContextIsolatingExecutor:
        """Lazily create the shared, bounded executor for timed sync tasks.

        Isolating, so its threads start empty and no timed task's writes to
        its own context reach the next one; each item still runs inside the
        task's own context, which the worker passes explicitly.
        """
        ex = self._timed_executor
        if ex is not None:
            return ex
        with self._timed_executor_lock:
            if self._timed_executor is None:
                self._timed_executor = ContextIsolatingExecutor(
                    max_workers=max(1, self._num_workers),
                    thread_name_prefix="task-timed",
                )
            return self._timed_executor

    def start(self) -> None:
        """Start the worker threads.

        The running-check and worker spawn are done under self._lock so two
        concurrent first-callers (e.g. racing .delay() calls) can't both pass
        the check and each spawn a full set of worker threads. Spawning while
        holding the lock is safe: a fresh worker blocks on an empty queue and
        won't contend for self._lock until it dequeues a task, by which time
        start() has released it.
        """
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stats_start_time = time.monotonic()
            for i in range(self._num_workers):
                # An EMPTY context, not the starter's. On the free-threaded
                # build a new thread inherits a copy of the context that
                # started it, and the first `.delay()` — which starts the
                # queue — usually runs inside a request: its tenant, span and
                # locale would become every worker's baseline for the life of
                # the process, and every task copied from it would start there.
                t = platform_thread(self._worker_loop, name=f"task-worker-{i}")
                t.start()
                self._workers.append(t)
        # Sampled from here on. Registration follows a successful start so a
        # queue that was constructed and never started — every test that builds
        # one, for instance — contributes nothing to the gauges.
        _register_queue_for_sampling(self)
        install_authority(AuthorityRole.TASK_QUEUE, self, per_process=self.per_process)
        # And drained by the application's shutdown sequence from here on, for
        # the same reason: owning running worker threads is what puts a queue
        # on the shutdown path, not an application remembering to add a hook.
        with _started_lock:
            _started_queues.add(self)
        logger.info("Task queue started with {n} workers", n=self._num_workers)

    def is_running(self) -> bool:
        """True when the queue is started and every worker thread is alive —
        for a readiness check, so a queue whose workers died (and so runs
        nothing it is handed) is visible, as ``TaskScheduler.is_running``
        makes a stopped scheduler visible."""
        workers = self._workers
        return self._running and bool(workers) and all(t.is_alive() for t in workers)

    def stop(self, drain: bool = True) -> None:
        """Stop the worker threads.

        drain=True (default): wait for the already-queued tasks to be consumed
        before signalling workers to exit — a graceful drain bounded by
        TASK_SHUTDOWN_TIMEOUT_SECONDS. In-flight tasks always run to completion.

        drain=False: stop immediately. Workers finish their current in-flight
        task, then exit; any tasks still sitting in the queue are abandoned
        (this queue is in-memory and non-persistent by design).

        Note: retries scheduled via a delay Timer may re-enqueue after the
        drain window closes; the in-memory queue makes no delivery guarantee.
        """
        shutdown_timeout = int(get_setting("TASK_SHUTDOWN_TIMEOUT_SECONDS"))

        # Graceful drain: keep workers running (self._running stays True) and
        # wait, bounded, for the queue to empty and in-flight tasks to finish.
        # Done BEFORE the state flip so the `while self._running` worker guard
        # keeps pulling queued work instead of exiting on the next iteration.
        if drain and self._running:
            deadline = time.monotonic() + shutdown_timeout
            while time.monotonic() < deadline:
                with self._lock:
                    drained = self._queue.empty() and self._tasks_running == 0
                if drained:
                    break
                time.sleep(0.01)

        # Guard the check + state flip + sentinel enqueue under self._lock so it
        # pairs with start()'s guard (only one caller performs the shutdown).
        # The join() MUST happen outside the lock: worker loops still take
        # self._lock to finish their in-flight task, so holding it across join()
        # would deadlock.
        with self._lock:
            if not self._running:
                return
            self._running = False
            for _ in self._workers:
                # PriorityQueue needs comparable items; None won't work directly.
                # Use a sentinel TaskMessage with priority below CRITICAL so it dequeues
                # before any real task (our __lt__ treats higher numeric = dequeue first).
                sentinel = TaskMessage(
                    func=lambda: None,
                    args=(),
                    kwargs={},
                    task_id="__sentinel__",
                    priority=_SENTINEL_PRIORITY,
                    max_attempts=1,
                )
                self._queue.put(sentinel)
            workers = self._workers
            self._workers = []
        for t in workers:
            t.join(timeout=shutdown_timeout)
        # Tear down the shared timed-task executor. wait=False: don't block
        # shutdown on an over-running task that ignored its timeout.
        if self._timed_executor is not None:
            self._timed_executor.shutdown(wait=False)
            self._timed_executor = None
        # A stopped queue has no depth, no workers and no circuits to report;
        # leaving it registered would hold its last values in the gauges
        # forever, which reads as a live queue that stopped moving.
        _unregister_queue_for_sampling(self)
        with _started_lock:
            _started_queues.discard(self)
        logger.info(
            "Task queue stopped. Finished: {finished}, dead-lettered: {dead_lettered}",
            finished=self._tasks_finished,
            dead_lettered=self._tasks_dead_lettered,
        )

    def enqueue(
        self,
        func: Callable,
        *args: object,
        priority: TaskPriority = TaskPriority.NORMAL,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
        max_retry_delay_seconds: float = DEFAULT_MAX_RETRY_DELAY_SECONDS,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        retry_on: tuple[type[BaseException], ...] | None = None,
        on_success: Callable | None = None,
        on_failure: Callable | None = None,
        on_retry: Callable | None = None,
        timeout_seconds: float | None = None,
        owner: str | None = None,
        idempotent: bool = DEFAULT_IDEMPOTENT,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        after_commit: bool = True,
        using: Database | None = None,
        **kwargs: object,
    ) -> TaskHandle:
        """Add a task to the priority queue. Returns a TaskHandle.

        The options are the job engine's, with its meanings, defaults and
        refusals (``hyperdjango.jobs.enqueue_rules`` and
        ``hyperdjango.jobs.retry_strategies``), so a task ported to a job
        behaves the same: ``priority`` on its scale (LOWER runs first,
        default ``TaskPriority.NORMAL`` = 100), 10 attempts, idempotent.

        ``idempotent`` says running the task twice is harmless (the default).
        It is what lets a timed-out synchronous task that is still running be
        retried beside itself; nothing else reads it. Declare
        ``idempotent=False`` for a task whose side effects must not happen
        twice.

        ``tenant`` is the tenant the task runs inside: by default the caller's
        (``InheritTenant.INHERIT``), ``None`` for deliberately unscoped work, or a
        :class:`TenantRef`. The span active here is carried too, so the task's
        spans and log records belong to the enqueuer's trace.

        ``after_commit`` and ``using`` say which transaction the task rides,
        the same two options a job's enqueue takes: by default the one this
        flow is in (on ``using`` when it is given, else on whichever handle it
        was opened), and none with ``after_commit=False``. A task riding a
        transaction is admitted now (the circuit and per-owner checks below
        raise here, to the caller that can act on them) and the handle reads
        QUEUED, but it reaches the queue only after that COMMIT — so a worker
        can never run it against rows it cannot see yet — and a rollback
        cancels it, leaving the handle CANCELLED rather than waiting forever.
        With no transaction open it reaches the queue now.

        ``max_attempts`` counts every run, the first included: 0 and 1 never
        retry, 4 retries three times. Retry n waits the job engine's
        exponential delay: ``retry_delay_seconds * retry_backoff ** (n - 1)``,
        capped at ``max_retry_delay_seconds``, plus its jitter
        (``retry_strategies.calculate_retry_delay``). ``timeout_seconds``
        bounds one attempt in seconds (fractional, above 0); None is no bound.

        Raises ValueError (TypeError for a value of the wrong type) naming the
        option a policy the job engine would refuse; nothing is queued.
        Raises TaskOwnerLimitExceeded if owner has too many pending tasks.
        Raises TaskCircuitOpenError if the circuit breaker for this function is open.
        """
        if tenant is InheritTenant.INHERIT:
            tenant = get_tenant()
        elif tenant is not None and not isinstance(tenant, TenantRef):
            raise TypeError(
                f"tenant= takes a TenantRef, None or InheritTenant.INHERIT, "
                f"not {type(tenant).__name__}"
            )
        _check_enqueue_options(
            priority,
            max_attempts,
            retry_delay_seconds,
            max_retry_delay_seconds,
            retry_backoff,
            timeout_seconds,
        )
        func_name = func.__name__
        task_id = uuid.uuid4().hex

        # Circuit breaker check. When the circuit is half-open this task may be
        # granted its one probe; every refusal below hands it back.
        if self._circuit_failure_threshold > 0:
            rejection = self._check_circuit(func_name, task_id)
            if rejection:
                with self._results_lock:
                    self._results[task_id] = TaskResult(
                        task_id=task_id,
                        state=TaskState.REFUSED,
                        error=rejection,
                        finished_at=utc_now(),
                    )
                handle = TaskHandle(
                    task_id,
                    self._results,
                    self._results_lock,
                    owner=owner,
                    name=func_name,
                    enqueued_at=utc_now(),
                )
                with self._results_lock:
                    self._handles[task_id] = handle
                    handle.mark_done()
                _tasks_rejected_total.inc_tuple((_REJECT_CIRCUIT_OPEN,))
                raise TaskCircuitOpenError(rejection)

        # Per-user limit check
        limit = self._max_pending_per_owner
        if owner and limit is not None:
            # Decide under the owner-pending lock, record a rejection only after
            # releasing it: cancel() and the retry path take _results_lock
            # first and the owner-pending lock inside it, so taking them in the
            # opposite order here could deadlock against a concurrent cancel.
            with self._owner_pending_lock:
                current = self._owner_pending.get(owner, 0)
                over_limit = current >= limit
                if not over_limit:
                    self._owner_pending[owner] = current + 1
            if over_limit:
                self._release_probe(task_id)
                handle = TaskHandle(
                    task_id,
                    self._results,
                    self._results_lock,
                    owner=owner,
                    name=func_name,
                    enqueued_at=utc_now(),
                )
                with self._results_lock:
                    self._results[task_id] = TaskResult(
                        task_id=task_id,
                        state=TaskState.REFUSED,
                        error=f"Owner {owner} has {current} pending tasks (limit: {limit})",
                        finished_at=utc_now(),
                    )
                    self._handles[task_id] = handle
                    handle.mark_done()
                _tasks_rejected_total.inc_tuple((_REJECT_OWNER_LIMIT,))
                raise TaskOwnerLimitExceeded(
                    f"Owner {owner} exceeded per-owner task limit ({limit})"
                )

        msg = TaskMessage(
            func=func,
            args=args,
            kwargs=kwargs,
            task_id=task_id,
            priority=priority,
            max_attempts=max_attempts,
            retry_delay_seconds=retry_delay_seconds,
            max_retry_delay_seconds=max_retry_delay_seconds,
            retry_backoff=retry_backoff,
            retry_on=retry_on,
            on_success=on_success,
            on_failure=on_failure,
            on_retry=on_retry,
            timeout_seconds=timeout_seconds,
            owner=owner,
            idempotent=idempotent,
            tenant=tenant,
            span=_span_context.current(),
        )

        # TaskHandle construction is pure-Python attribute init — safe
        # to build outside the lock, then register both the QUEUED
        # result and the handle in a single `_results_lock` acquire.
        # Saves one lock round-trip per enqueue call on the happy
        # path, with the same atomicity guarantees (caller cannot see
        # a handle without a matching QUEUED result entry).
        handle = TaskHandle(
            task_id,
            self._results,
            self._results_lock,
            queue=self,
            owner=owner,
            name=func_name,
            enqueued_at=msg.enqueued_at,
        )
        with self._results_lock:
            self._results[task_id] = TaskResult(
                task_id=task_id,
                state=TaskState.QUEUED,
            )
            self._handles[task_id] = handle

        rides = transaction_db(using) if after_commit else None
        if rides is not None:
            rides.on_commit(lambda: self._put(msg, handle))
            rides.on_rollback(handle.cancel)
            return handle
        self._put(msg, handle)
        return handle

    def _put(self, msg: TaskMessage, handle: TaskHandle) -> None:
        """Hand an admitted task to the workers, or fail its handle if full."""
        try:
            self._queue.put_nowait(msg)
            _tasks_enqueued.inc(1)
        except queue.Full:
            _tasks_rejected_total.inc_tuple((_REJECT_QUEUE_FULL,))
            logger.warning(
                "Task queue full, dropping task: {name}", name=msg.func.__name__
            )
            with self._results_lock:
                self._results[msg.task_id] = TaskResult(
                    task_id=msg.task_id,
                    state=TaskState.REFUSED,
                    error="Queue full",
                    finished_at=utc_now(),
                )
                handle.mark_done()
            # Decrement owner pending on queue-full rejection
            if msg.owner:
                self._decrement_owner_pending(msg.owner)
            self._release_probe(msg.task_id)

    def _re_enqueue_after(self, delay: float, msg: TaskMessage) -> None:
        """Retry thread body: wait out the backoff, then re-enqueue."""
        time.sleep(delay)
        self._re_enqueue(msg)

    def _re_enqueue(self, msg: TaskMessage) -> None:
        """Re-enqueue a task for retry (internal use)."""
        try:
            self._queue.put_nowait(msg)
        except queue.Full:
            _tasks_rejected_total.inc_tuple((_REJECT_QUEUE_FULL,))
            # The retry cannot be re-queued. This is a TERMINAL outcome: mirror
            # enqueue()'s queue-full path so result() doesn't block forever
            # (RETRYING is not terminal) and the per-owner slot is released.
            # Guard against a task that was CANCELLED during the retry delay —
            # cancel() already wrote the terminal result and decremented, so we
            # must not overwrite it or double-decrement.
            finished = utc_now()
            with self._results_lock:
                tr = self._results.get(msg.task_id)
                # Treat an eviction-immune cancelled-retry id as terminal too:
                # cancel() already wrote CANCELLED + decremented, but that marker
                # may have been LRU-evicted (tr is None). Without this we would
                # overwrite it with DEAD_LETTERED and double-decrement the user slot.
                cancelled_evicted = msg.task_id in self._cancelled_retries
                already_terminal = (
                    tr is not None and tr.state in _TERMINAL_STATES
                ) or cancelled_evicted
                if cancelled_evicted:
                    self._cancelled_retries.discard(msg.task_id)
                if already_terminal:
                    return
                # The dead letter and the released user slot settle BEFORE the
                # terminal result is visible (result() reads it without
                # waiting). They run under _results_lock so cancel() cannot
                # interleave: cancel takes the owner-pending lock under this
                # same lock already, and TaskDeadLetters never takes
                # _results_lock while holding its own (retry() enqueues after
                # releasing it), so the order results → dead letters is safe.
                self._dead_letter(msg, "Queue full during retry")
                self._decrement_owner_pending(msg.owner)
                self._release_probe(msg.task_id)
                self._results[msg.task_id] = TaskResult(
                    task_id=msg.task_id,
                    state=TaskState.DEAD_LETTERED,
                    error="Queue full during retry",
                    finished_at=finished,
                    attempts=msg.attempt + 1,
                )
                handle = self._handles.get(msg.task_id)
                if handle is not None:
                    handle.mark_done()
            logger.warning(
                "Task queue full during retry, sent to the dead letters: {name}",
                name=msg.func.__name__,
            )

    def _dead_letter(self, msg: TaskMessage, error: str, tb_str: str = "") -> None:
        """Keep a failed task as a dead letter."""
        # Counted before the push, because the queue is bounded: a letter can
        # be evicted by a later one, and then the gauge no longer shows that
        # this task ever failed.
        deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.TASKS)
        # self._lock is a leaf (nothing is taken under it), so counting here
        # is safe from the retry path, which calls this under _results_lock.
        with self._lock:
            self._tasks_dead_lettered += 1
        letter = DeadLetter(
            task_id=msg.task_id,
            func_name=msg.func.__name__,
            args=msg.args,
            kwargs=msg.kwargs,
            error=error,
            traceback=tb_str,
            failed_at=utc_now(),
            attempts=msg.attempt + 1,
            func=msg.func,
            tenant=msg.tenant,
            policy=TaskPolicy(
                priority=msg.priority,
                max_attempts=msg.max_attempts,
                retry_delay_seconds=msg.retry_delay_seconds,
                max_retry_delay_seconds=msg.max_retry_delay_seconds,
                retry_backoff=msg.retry_backoff,
                retry_on=msg.retry_on,
                on_success=msg.on_success,
                on_failure=msg.on_failure,
                on_retry=msg.on_retry,
                timeout_seconds=msg.timeout_seconds,
                owner=msg.owner,
                idempotent=msg.idempotent,
            ),
        )
        self.dead_letters.push(letter)

    def _decrement_owner_pending(self, owner: str | None) -> None:
        """Decrement the pending task count for an owner (on task completion or rejection)."""
        if not owner:
            return
        with self._owner_pending_lock:
            count = self._owner_pending.get(owner, 0)
            if count <= 1:
                self._owner_pending.pop(owner, None)
            else:
                self._owner_pending[owner] = count - 1

    def _check_circuit(self, func_name: str, task_id: str = "") -> str:
        """Check circuit breaker for a function. Returns rejection reason or empty string.

        When the circuit is half-open the caller may be granted its single
        probe, as a lease held by ``task_id`` until ``TASK_CIRCUIT_PROBE_LEASE_SECONDS``
        runs out. Whatever refuses the task after this — the per-owner limit, a
        full queue, a cancel, a rollback — hands the lease back through
        :meth:`_release_probe`, so a probe that will never run cannot hold the
        circuit shut; a probe that is lost without any of those is outlived by
        its lease.

        Fast path: in the common case (no tracked breaker for this
        function) the dict lookup is thread-safe under free-threading
        and we can bail out without acquiring _circuit_lock. A tracked
        breaker is only added on the first recorded failure — tasks
        with a perfect success history never pay the lock cost.
        """
        if self._circuit_breakers.get(func_name) is None:
            return ""
        with self._circuit_lock:
            cb = self._circuit_breakers.get(func_name)
            if cb is None:
                return ""
            if cb.state == CircuitState.CLOSED:
                return ""
            now = time.monotonic()
            if cb.state == CircuitState.OPEN:
                # Check if recovery timeout has elapsed → transition to half-open
                elapsed = now - cb.opened_monotonic
                if elapsed >= self._circuit_recovery_seconds:
                    cb.state = CircuitState.HALF_OPEN
                    # This same call takes the single allowed probe.
                    self._grant_probe(cb, func_name, task_id, now)
                    logger.info(
                        "Circuit breaker half-open for {name} (after {s:.0f}s cooldown)",
                        name=func_name,
                        s=elapsed,
                    )
                    return ""  # Allow the probe through
                return f"Circuit breaker OPEN for {func_name}: {cb.failure_count} failures in window"
            # HALF_OPEN — one probe at a time, for as long as its lease runs.
            if cb.half_open_attempts > 0 and now < cb.probe_until:
                return f"Circuit breaker HALF_OPEN for {func_name}: probe in progress"
            if cb.probe_task_id:
                self._probe_owners.pop(cb.probe_task_id, None)
            self._grant_probe(cb, func_name, task_id, now)
            return ""

    def _grant_probe(
        self, cb: CircuitBreakerState, func_name: str, task_id: str, now: float
    ) -> None:
        """Give ``task_id`` the half-open probe. Caller holds _circuit_lock."""
        cb.half_open_attempts = 1
        cb.probe_task_id = task_id
        cb.probe_until = now + self._circuit_probe_lease_seconds
        if task_id:
            self._probe_owners[task_id] = func_name

    def _release_probe(self, task_id: str) -> None:
        """Hand back the probe ``task_id`` holds, if it holds one.

        Called on every path where an admitted task will not run to an outcome
        the breaker records: refused by the per-owner limit or a full queue,
        cancelled, rolled back. The circuit stays half-open with the probe free,
        so the next enqueue of the function probes instead of being refused
        until the process restarts.
        """
        # Lock-free miss: the map is empty unless a circuit is half-open.
        if not self._probe_owners:
            return
        with self._circuit_lock:
            func_name = self._probe_owners.pop(task_id, None)
            if func_name is None:
                return
            cb = self._circuit_breakers.get(func_name)
            if (
                cb is not None
                and cb.state == CircuitState.HALF_OPEN
                and cb.probe_task_id == task_id
            ):
                cb.half_open_attempts = 0
                cb.probe_task_id = ""
                cb.probe_until = 0.0

    def _record_circuit_success(self, func_name: str, task_id: str = "") -> None:
        """Record a successful execution for circuit breaker tracking.

        Fast path: skip the lock entirely when no breaker exists for
        this func_name. Concurrent readers in free-threaded Python see
        an atomic dict.get result, so racing with a failure that's
        just now adding a breaker is safe — the worst case is one
        success going unrecorded, which cannot mask a real outage.
        """
        if self._circuit_breakers.get(func_name) is None:
            return
        with self._circuit_lock:
            cb = self._circuit_breakers.get(func_name)
            if cb is None:
                return
            self._probe_owners.pop(task_id, None)
            if cb.state == CircuitState.HALF_OPEN:
                # Probe succeeded — close the circuit
                cb.state = CircuitState.CLOSED
                cb.failure_count = 0
                cb.success_count = 0
                cb.half_open_attempts = 0
                cb.probe_task_id = ""
                cb.probe_until = 0.0
                logger.info(
                    "Circuit breaker CLOSED for {name} (probe succeeded)",
                    name=func_name,
                )
            elif cb.state == CircuitState.CLOSED:
                cb.success_count += 1

    def _record_circuit_failure(self, func_name: str, task_id: str = "") -> None:
        """Record a failure for circuit breaker tracking."""
        now = time.monotonic()
        with self._circuit_lock:
            cb = self._circuit_breakers.get(func_name)
            if cb is None:
                cb = CircuitBreakerState()
                self._circuit_breakers[func_name] = cb
            self._probe_owners.pop(task_id, None)

            if cb.state == CircuitState.HALF_OPEN:
                # Probe failed — reopen the circuit
                cb.state = CircuitState.OPEN
                cb.opened_monotonic = now
                cb.opened_at = utc_now()
                cb.half_open_attempts = 0
                cb.probe_task_id = ""
                cb.probe_until = 0.0
                logger.warning(
                    "Circuit breaker re-OPENED for {name} (probe failed)",
                    name=func_name,
                )
                return

            # Reset failure count if outside rolling window
            if (
                cb.last_failure_monotonic > 0
                and (now - cb.last_failure_monotonic)
                > self._circuit_failure_window_seconds
            ):
                cb.failure_count = 0

            cb.failure_count += 1
            cb.last_failure_monotonic = now

            if cb.failure_count >= self._circuit_failure_threshold:
                cb.state = CircuitState.OPEN
                cb.opened_monotonic = now
                cb.opened_at = utc_now()
                logger.warning(
                    "Circuit breaker OPENED for {name}: {n} failures in {w:.0f}s window",
                    name=func_name,
                    n=cb.failure_count,
                    w=self._circuit_failure_window_seconds,
                )

    def get_owner_pending(self, owner: str) -> int:
        """Return the number of pending tasks for an owner."""
        with self._owner_pending_lock:
            return self._owner_pending.get(owner, 0)

    def get_circuit_breaker(self, func_name: str) -> CircuitBreakerState | None:
        """Return the circuit breaker state for a function, or None if not tracked."""
        with self._circuit_lock:
            return self._circuit_breakers.get(func_name)

    def get_all_circuit_breakers(self) -> dict[str, CircuitBreakerState]:
        """Return a snapshot of all circuit breaker states."""
        with self._circuit_lock:
            return dict(self._circuit_breakers)

    # -- Public lookup ------------------------------------------------------

    def get(self, task_id: str) -> TaskInfo | None:
        """The task with this id, or None when this queue does not know it.

        Answers for every task enqueued here until its finished record is
        evicted (``TASK_MAX_COMPLETED_RESULTS``). No access check: a request
        path asks :meth:`TaskInfo.visible_to` before it shows one.
        """
        with self._results_lock:
            handle = self._handles.get(task_id)
            if handle is None:
                return None
            return handle._info()

    def wait(self, task_id: str, timeout: float | None = None) -> TaskInfo:
        """Block until the task finishes and return it, finished.

        Raises :class:`TaskNotFound` when this queue does not know the task,
        and ``TimeoutError`` when it has not finished within ``timeout``. A
        failed or cancelled task is returned as such, not raised.
        """
        with self._results_lock:
            handle = self._handles.get(task_id)
        if handle is None:
            raise TaskNotFound(f"no task {task_id!r} on this queue")
        # A failed or cancelled task raises RuntimeError from result(); its
        # record says which, and that record is what is returned.
        with contextlib.suppress(RuntimeError):
            handle.result(timeout)
        with self._results_lock:
            return handle._info()

    def cancel(self, task_id: str, *, by: TaskCaller) -> bool:
        """Cancel a pending or retrying task on behalf of ``by``.

        Returns whether it was cancelled (False once it is running or done).
        Raises :class:`TaskNotFound` when this queue does not know the task,
        and :class:`TaskAccessRefused` when ``by`` is neither its owner nor
        staff — the refusal names the task. A request path that must not
        reveal another account's task answers both the same way.
        """
        with self._results_lock:
            handle = self._handles.get(task_id)
            info = None if handle is None else handle._info()
        if handle is None or info is None:
            raise TaskNotFound(f"no task {task_id!r} on this queue")
        if not info.visible_to(by):
            raise TaskAccessRefused(
                f"task {task_id!r} is not the caller's to cancel "
                "(only its owner or staff may)"
            )
        return handle.cancel()

    def pending_by_owner(self) -> dict[str, int]:
        """Each owner's count of pending tasks, a snapshot."""
        with self._owner_pending_lock:
            return dict(self._owner_pending)

    @property
    def max_pending_per_owner(self) -> int | None:
        """The per-owner pending limit this queue runs with; None is no limit."""
        return self._max_pending_per_owner

    @property
    def circuit_policy(self) -> CircuitPolicy:
        """The circuit-breaker settings this queue runs with."""
        return CircuitPolicy(
            failure_threshold=self._circuit_failure_threshold,
            recovery_seconds=self._circuit_recovery_seconds,
            failure_window_seconds=self._circuit_failure_window_seconds,
            probe_lease_seconds=self._circuit_probe_lease_seconds,
        )

    def _worker_loop(self) -> None:
        """Worker thread loop.

        NOTE: Retry waits run on daemon threads. If the process exits during a
        retry delay, that task is silently lost. This is acceptable for an
        in-process queue; persistent delivery requires an external broker.
        """
        loop = asyncio.new_event_loop()
        # An async task's run_in_executor(None, ...) lands in this loop's
        # default pool, which outlives every task: a stdlib pool would run it
        # in the context of whichever earlier task spawned the thread — that
        # task's tenant.
        isolate_default_executor(loop, f"{threading.current_thread().name}-offload")
        try:
            self._worker_loop_inner(loop)
        finally:
            loop.close()

    def _worker_loop_inner(self, loop: asyncio.AbstractEventLoop) -> None:
        """Inner worker loop, separated so the outer can guarantee loop.close()."""
        while self._running:
            try:
                msg = self._queue.get(timeout=1)
            except queue.Empty:
                continue

            if msg is None or msg.task_id == "__sentinel__":
                break

            # Fused cancellation check + SET RUNNING transition. The
            # previous split acquired `_results_lock` twice per task
            # (once for the cancel peek, once for the state write) —
            # merging them saves one lock round-trip on the hot path
            # and preserves identical semantics because nothing
            # happens between the two original blocks.
            started = utc_now()
            started_monotonic = time.monotonic()
            cancelled = False
            with self._results_lock:
                tr = self._results.get(msg.task_id)
                # Cancelled if the marker is present OR its id is in the
                # eviction-immune cancelled-retries set (the CANCELLED result may
                # have been LRU-evicted during the retry delay). Discarding on
                # sight keeps the set bounded.
                if (tr is not None and tr.state == TaskState.CANCELLED) or (
                    msg.task_id in self._cancelled_retries
                ):
                    cancelled = True
                    self._cancelled_retries.discard(msg.task_id)
                else:
                    self._results[msg.task_id] = TaskResult(
                        task_id=msg.task_id,
                        state=TaskState.RUNNING,
                        started_at=started,
                        attempts=msg.attempt + 1,
                    )

            if cancelled:
                # Do NOT decrement the per-owner pending count here.
                # TaskHandle.cancel() is the ONLY writer of the CANCELLED
                # state and it already released the slot for this same
                # enqueue when it wrote that result. Decrementing again would
                # double-count, letting the user under-report pending and
                # bypass TASK_MAX_PENDING_PER_OWNER. Exactly-one-decrement
                # ownership: enqueue-increment is released by exactly one of
                # {FINISHED, DEAD_LETTERED, queue-full, cancel()}.
                continue

            with self._lock:
                self._tasks_running += 1

            try:
                # Run each task in its OWN copy of the (clean) worker context so a
                # ContextVar it sets — tenant, locale, request-id, DB routing —
                # cannot leak to the next task on this reused worker thread. Copied
                # here on the worker thread (where the context stays pristine:
                # the thread was started with an empty context, and every task's
                # mutations are confined to its own copy), so each task starts
                # clean. Without this, a task that does set_tenant(A) without
                # reset would make the NEXT task run as tenant A — a cross-tenant
                # data leak in a shared task pool. Into that copy go the two
                # things the enqueuer decided for it: its tenant and its trace.
                task_ctx = _task_context(msg)
                if inspect.iscoroutinefunction(msg.func):
                    coro = msg.func(*msg.args, **msg.kwargs)
                    if msg.timeout_seconds is not None:
                        coro = asyncio.wait_for(coro, timeout=msg.timeout_seconds)
                    # Drive the loop inside the task's context copy — the
                    # awaited Task inherits it, so ContextVar writes stay scoped
                    # to this task and never touch the reused worker thread's
                    # context.
                    result_value = task_ctx.run(loop.run_until_complete, coro)
                else:
                    if msg.timeout_seconds is not None:
                        # Run the sync function on the SHARED timed-task executor
                        # with a timeout, inside task_ctx so the executor
                        # thread's context is not polluted across timed tasks.
                        # Past the timeout the task is asked to stop
                        # (task_stop_requested) and given the grace; one still
                        # running after it is abandoned — it stays on the shared
                        # pool, bounded by its size, and is not retried beside
                        # itself unless it is idempotent.
                        stop = threading.Event()
                        task_ctx.run(_task_stop.set, stop)
                        future = self._get_timed_executor().submit(
                            task_ctx.run, msg.func, *msg.args, **msg.kwargs
                        )
                        result_value = _await_timed_future(
                            future, msg.timeout_seconds, stop
                        )
                    else:
                        result_value = task_ctx.run(msg.func, *msg.args, **msg.kwargs)

                finished = utc_now()
                elapsed_ms = (time.monotonic() - started_monotonic) * 1000.0

                # The queue's own accounting settles BEFORE the terminal
                # result is published: a caller woken by handle.result()
                # that enqueues again must not meet its own finished task
                # still counted against its per-owner limit, nor stats
                # that do not yet include it.
                with self._lock:
                    self._tasks_finished += 1
                    self._tasks_running -= 1
                    self._total_execution_time_ms += elapsed_ms
                _tasks_finished.inc(1)

                # Decrement per-owner pending count
                self._decrement_owner_pending(msg.owner)

                # Record circuit breaker success
                self._record_circuit_success(msg.func.__name__, msg.task_id)

                # Fused SET FINISHED + mark_done in one `_results_lock`
                # block (one lock round-trip per completed task); the lazy
                # event-creation discipline is preserved because mark_done
                # runs under it.
                with self._results_lock:
                    self._results[msg.task_id] = TaskResult(
                        task_id=msg.task_id,
                        state=TaskState.FINISHED,
                        result=result_value,
                        started_at=started,
                        finished_at=finished,
                        attempts=msg.attempt + 1,
                    )
                    handle = self._handles.get(msg.task_id)
                    if handle is not None:
                        handle.mark_done()

                self._maybe_cleanup()

                # on_success hook
                if msg.on_success is not None:
                    try:
                        msg.on_success(result_value)
                    # blind-except: user-supplied on_success callback is best-effort; its failure is logged but must not fail the already-succeeded task.
                    except Exception:
                        logger.error(
                            "on_success hook failed for {name}:\n{tb}",
                            name=msg.func.__name__,
                            tb=tb_module.format_exc(),
                        )

            # We deliberately widened Exception → BaseException so a task that
            # raises SystemExit / KeyboardInterrupt / CancelledError can't kill a
            # worker thread (attriting the pool + leaking _tasks_running). We do
            # NOT re-raise them: worker threads are daemons and never the
            # interpreter's signal target, so process shutdown flows through
            # stop()/sentinels, not a task-raised exception.
            # blind-except: worker-loop resilience — every task failure (incl. BaseException raised by the task) is captured into a TaskResult (RETRYING/DEAD_LETTERED), metrics, and the dead letters below, so one poison task can neither kill a worker nor be silently dropped.
            except BaseException as exc:
                finished = utc_now()
                elapsed_ms = (time.monotonic() - started_monotonic) * 1000.0
                # TimeoutError has an empty str() — provide a useful message.
                # A TaskTimeoutError already says whether the task is still
                # running, which the retry decision below needs.
                if not isinstance(exc, TaskTimeoutError) and isinstance(
                    exc,
                    (
                        TimeoutError,
                        asyncio.TimeoutError,
                        concurrent.futures.TimeoutError,
                    ),
                ):
                    exc = TimeoutError(f"Task timed out after {msg.timeout_seconds}s")
                tb_str = tb_module.format_exc()

                with self._lock:
                    self._tasks_running -= 1
                    self._total_execution_time_ms += elapsed_ms

                should_retry = (
                    msg.attempt + 1 < msg.max_attempts
                    and (msg.retry_on is None or isinstance(exc, msg.retry_on))
                    and _retry_allowed_after(exc, msg.idempotent)
                )

                if should_retry:
                    # The job engine's exponential delay for retry n (n = the
                    # attempts made so far): saturating, capped at
                    # max_retry_delay_seconds, with its jitter.
                    total_delay = delta_seconds(
                        calculate_retry_delay(
                            msg.attempt + 1,
                            RetryStrategy.EXPONENTIAL,
                            initial_delay=msg.retry_delay_seconds,
                            max_delay=msg.max_retry_delay_seconds,
                            multiplier=msg.retry_backoff,
                        )
                    )

                    with self._results_lock:
                        self._results[msg.task_id] = TaskResult(
                            task_id=msg.task_id,
                            state=TaskState.RETRYING,
                            error=str(exc),
                            started_at=started,
                            finished_at=finished,
                            attempts=msg.attempt + 1,
                        )
                    with self._lock:
                        self._tasks_retried += 1
                    _tasks_retried.inc(1)

                    # on_retry hook
                    if msg.on_retry is not None:
                        try:
                            msg.on_retry(exc, msg.attempt + 1)
                        # blind-except: user-supplied on_retry callback is best-effort; its failure is logged but must not disrupt the retry schedule.
                        except Exception:
                            logger.error(
                                "on_retry hook failed for {name}:\n{tb}",
                                name=msg.func.__name__,
                                tb=tb_module.format_exc(),
                            )

                    logger.warning(
                        "Task {name} attempt {attempt}/{max} failed, retrying in {delay:.1f}s: {err}",
                        name=msg.func.__name__,
                        attempt=msg.attempt + 1,
                        max=msg.max_attempts,
                        delay=total_delay,
                        err=str(exc),
                    )

                    # Schedule retry after delay in a separate thread. The
                    # retry is the same message one attempt on — every field
                    # carried, so the tenant and trace the enqueuer fixed hold
                    # for every attempt and a field added later cannot be
                    # silently dropped here.
                    retry_msg = replace(
                        msg, attempt=msg.attempt + 1, enqueued_at=utc_now()
                    )
                    # A thread rather than a threading.Timer, because a Timer
                    # takes no context and so starts in a copy of this one;
                    # the retry needs nothing from it — the message carries
                    # its tenant and trace.
                    platform_thread(
                        _re_enqueue_later(self, total_delay, retry_msg),
                        name="task-retry",
                    ).start()

                else:
                    # Permanent failure — same discipline as the success
                    # path: stats, the per-owner pending decrement, the
                    # circuit breaker and the dead letter all settle BEFORE
                    # the terminal result is published, so a caller woken
                    # by handle.result() finds the letter in the dead letters and
                    # its limit released.
                    # Decrement per-owner pending count
                    self._decrement_owner_pending(msg.owner)

                    # Record circuit breaker failure
                    self._record_circuit_failure(msg.func.__name__, msg.task_id)

                    # Send to the dead letters
                    self._dead_letter(msg, str(exc), tb_str)

                    with self._results_lock:
                        self._results[msg.task_id] = TaskResult(
                            task_id=msg.task_id,
                            state=TaskState.DEAD_LETTERED,
                            error=str(exc),
                            started_at=started,
                            finished_at=finished,
                            attempts=msg.attempt + 1,
                        )
                        handle = self._handles.get(msg.task_id)
                        if handle is not None:
                            handle.mark_done()

                    self._maybe_cleanup()

                    # on_failure hook
                    if msg.on_failure is not None:
                        try:
                            msg.on_failure(exc)
                        # blind-except: user-supplied on_failure callback is best-effort; its own error is logged but must not mask the original task failure.
                        except Exception:
                            logger.error(
                                "on_failure hook failed for {name}:\n{tb}",
                                name=msg.func.__name__,
                                tb=tb_module.format_exc(),
                            )

                    logger.error(
                        "Task {name} permanently failed after {attempts} attempt(s):\n{tb}",
                        name=msg.func.__name__,
                        attempts=msg.attempt + 1,
                        tb=tb_str,
                    )

    def _maybe_cleanup(self) -> None:
        """Evict completed/failed/cancelled results to prevent unbounded growth.

        Called periodically from worker threads after task completion.

        Lock ordering: always _results_lock before _lock to match _worker_loop
        and prevent deadlocks.
        """
        with self._results_lock:
            # Use _results_lock to protect the counter too, avoiding a second
            # lock acquisition that would invert ordering with _worker_loop.
            self._cleanup_counter += 1
            if self._cleanup_counter < self._cleanup_interval:
                return
            self._cleanup_counter = 0

            if len(self._results) <= self._max_completed_results:
                return
            # Find completed task IDs sorted by finished_at, evict oldest
            completed: list[tuple[float, str]] = []
            for task_id, tr in self._results.items():
                if tr.state in _DONE_STATES and tr.finished_at is not None:
                    completed.append((tr.finished_at, task_id))
            if len(completed) <= self._max_completed_results // 2:
                return
            completed.sort()
            # Evict the oldest half
            evict_count = len(completed) - self._max_completed_results // 2
            for i in range(evict_count):
                task_id = completed[i][1]
                self._results.pop(task_id, None)
                self._handles.pop(task_id, None)

    @property
    def queued(self) -> int:
        """Number of tasks waiting in the queue (state QUEUED)."""
        return self._queue.qsize()

    @property
    def stats(self) -> TaskQueueStats:
        """Return comprehensive queue statistics."""
        elapsed = time.monotonic() - self._stats_start_time
        with self._lock:
            finished = self._tasks_finished
            dead_lettered = self._tasks_dead_lettered
            retried = self._tasks_retried
            running = self._tasks_running
            total_time = self._total_execution_time_ms

        avg_ms = total_time / finished if finished > 0 else 0.0
        tps = finished / elapsed if elapsed > 0 else 0.0

        return TaskQueueStats(
            queued=self.queued,
            running=running,
            finished=finished,
            dead_lettered=dead_lettered,
            retried=retried,
            workers=len(self._workers),
            queue_running=self._running,
            dead_letters=self.dead_letters.size,
            scheduled=0,  # filled by scheduler
            avg_execution_time_ms=avg_ms,
            tasks_per_second=tps,
        )


# ---------------------------------------------------------------------------
# Queue-state sampling
# ---------------------------------------------------------------------------
#
# Queues register themselves when they start and deregister when they stop, so
# the sampler describes what is actually running. References are weak: a queue
# nobody else holds is garbage, and a metric must never be the reason an object
# stays alive.
#
# Values are summed across running queues. A process almost always runs one —
# the module-level default that `@task` uses — so a per-queue label would carry
# one value in every deployment that has not deliberately built a second queue.

_sampled_queues: weakref.WeakSet[TaskQueue] = weakref.WeakSet()
_sampled_queues_lock = threading.Lock()

# ── The lifecycle registry ─────────────────────────────────────────────────
#
# Every queue and scheduler that has been STARTED, so the application's one
# shutdown sequence can drain them whether or not the application remembered
# to register a hook per subsystem. Workers are daemon threads: with nothing
# draining them, process exit kills them mid-task — in-flight tasks lose their
# on_failure hook, queued tasks are lost, and nothing reaches the dead letter
# queue. Weak, so a queue that is merely constructed and dropped (every test
# that builds one) holds nothing and contributes nothing.
_started_queues: weakref.WeakSet[TaskQueue] = weakref.WeakSet()
_started_schedulers: weakref.WeakSet[TaskScheduler] = weakref.WeakSet()


class StoppableWorkers(Protocol):
    """An owner of running worker threads the shutdown sequence stops — its
    own ``stop()`` bounds the wait for in-flight work."""

    def stop(self) -> None: ...


#: Started worker owners beyond the in-process queues — a job queue's embedded
#: workers register here when they start and leave when they stop — so the shutdown
#: sequence stops them as it drains the queues, and no application keeps a
#: hook to remember one.
_started_workers: weakref.WeakSet[StoppableWorkers] = weakref.WeakSet()


def track_started_workers(owner: StoppableWorkers) -> None:
    """Put ``owner`` on the shutdown path (it has started worker threads)."""
    with _started_lock:
        _started_workers.add(owner)


def untrack_started_workers(owner: StoppableWorkers) -> None:
    """Take ``owner`` off the shutdown path (it stopped its workers)."""
    with _started_lock:
        _started_workers.discard(owner)


_started_lock = threading.Lock()

# Priority value to the name its gauge member uses. Built from the enum so a
# new priority cannot be added without its gauge appearing too.
_PRIORITY_NAMES: frozendict[int, str] = frozendict(
    {p.value: p.name.lower() for p in TaskPriority}
)


def _re_enqueue_later(
    task_queue: TaskQueue, delay: float, msg: TaskMessage
) -> Callable[[], None]:
    """A retry thread's target, its arguments bound now: the worker that
    builds it goes on to its next message, rebinding its own variables
    before the thread is scheduled."""

    def run() -> None:
        task_queue._re_enqueue_after(delay, msg)

    return run


def _register_queue_for_sampling(queue_obj: TaskQueue) -> None:
    with _sampled_queues_lock:
        _sampled_queues.add(queue_obj)


def _unregister_queue_for_sampling(queue_obj: TaskQueue) -> None:
    with _sampled_queues_lock:
        _sampled_queues.discard(queue_obj)


def _sample_task_queue_gauges() -> None:
    """Sampler — publish the state of every running task queue.

    Registered with the telemetry sampler registry, so the drain worker calls
    it once per tick. Everything it reads is owned by threads this callback
    does not control, which is precisely the case the registry exists for:
    there is no single state-update site where these gauges could be set.

    The per-priority breakdown walks the pending messages under the queue's
    own mutex. That is O(depth) once per tick, bounded by TASK_MAX_QUEUE_SIZE,
    and it is the only way to see a backlog made entirely of low-priority work
    — a different incident from one holding up critical work.
    """
    with _sampled_queues_lock:
        queues = list(_sampled_queues)
    # No early return on an empty set: the gauges would keep the values of a
    # queue that has since stopped, and a frozen depth reads as a live queue
    # that went quiet — the same failure this whole change is about. With
    # nothing running, zero is the truth.
    depth = 0
    dead_letters = 0
    workers_live = 0
    workers_total = 0
    circuits_open = 0
    by_priority: dict[str, int] = dict.fromkeys(_PRIORITY_NAMES.values(), 0)
    for q in queues:
        depth += q._queue.qsize()
        dead_letters += q.dead_letters.size
        workers = q._workers
        workers_total += len(workers)
        workers_live += sum(1 for t in workers if t.is_alive())
        for breaker in q.get_all_circuit_breakers().values():
            if breaker.state != CircuitState.CLOSED:
                circuits_open += 1
        with q._queue.mutex:
            pending = list(q._queue.queue)
        for msg in pending:
            name = _PRIORITY_NAMES.get(msg.priority)
            if name is not None:
                by_priority[name] += 1
    _tasks_queue_depth.set(depth)
    deadletters.set_dead_letter_backlog(
        deadletters.DeadLetterSubsystem.TASKS, dead_letters
    )
    _tasks_workers_live.set(workers_live)
    _tasks_workers_total.set(workers_total)
    _tasks_circuits_open.set(circuits_open)
    for name, count in by_priority.items():
        _tasks_queue_depth_by_priority.set_tuple((name,), count)


_tel_metrics.register_sampler(_sample_task_queue_gauges)


# ---------------------------------------------------------------------------
# Task Scheduler
# ---------------------------------------------------------------------------

#: The zone every in-process schedule is evaluated in: "04:30" names the same
#: instant whichever host's timer fires it.
SCHEDULE_ZONE = "UTC"


def _utc_time(at: datetime.time, what: str) -> datetime.time:
    """A schedule's wall time as UTC: naive means UTC, an aware UTC time is
    kept, any other zone is refused, and so is a fraction of a second (the
    cron the time compiles to counts whole seconds).

    One clock for every schedule on every host: a host-local reading would let
    two hosts in different zones disagree.
    """
    offset = at.utcoffset()
    if offset:
        raise ValueError(
            f"{what} {at.isoformat()} carries a non-UTC zone: schedule times are UTC"
        )
    if at.microsecond:
        raise ValueError(
            f"{what} {at.isoformat()} names a fraction of a second: schedule "
            "times are whole seconds"
        )
    return at.replace(tzinfo=None)


def _cron_at(minute: str, hour: str, dow: str, second: int) -> str:
    """The cron expression for these fields, seconds column only when needed
    (croniter's layout: seconds is the SIXTH column, at the end)."""
    expr = f"{minute} {hour} * * {dow}"
    return expr if second == 0 else f"{expr} {second}"


@dataclass(frozen=True, slots=True)
class WeeklyAt:
    """A weekly schedule time: a weekday (:class:`hyperdjango.civil.Weekday`,
    Monday 0) and a UTC time of day -- ``WeeklyAt(Weekday.MONDAY, time(3))``."""

    day: Weekday
    at: datetime.time

    def __post_init__(self) -> None:
        if not isinstance(self.day, Weekday):
            raise TypeError(
                f"WeeklyAt.day is a civil.Weekday, got {type(self.day).__name__}"
            )


def _cron_dow(day: Weekday) -> str:
    """A ``Weekday`` (0 = Monday) as cron's day of week (0 = Sunday)."""
    return str((day + 1) % 7)


@dataclass(frozen=True, slots=True)
class _ScheduleTiming:
    """One schedule's timing: its name, and what it fires on — the job
    engine's :class:`~hyperdjango.jobs.timing.ScheduleTiming`, a cron
    expression evaluated in :data:`SCHEDULE_ZONE` or an interval counted from
    the Unix epoch (the engine's anchor, so ``every_seconds=3600`` fires on the
    hour wherever and whenever the schedule was added)."""

    label: str
    # A string: the dataclass reads its annotations at class creation, and a
    # bare name would resolve the lazy import (and croniter) at import time.
    timing: "ScheduleTiming"  # noqa: UP037 -- see above

    @property
    def cron(self) -> str | None:
        return self.timing.cron


def _schedule_timing(
    *,
    every_seconds: float | None,
    cron: str | None,
    daily: datetime.time | None,
    hourly: datetime.time | None,
    weekly: WeeklyAt | None,
    minutely: datetime.time | None,
) -> _ScheduleTiming:
    """The timing of exactly one timing method (the caller checked one).

    Every wall-clock method compiles to a cron expression the platform's cron
    (:mod:`hyperdjango.jobs.cron`) evaluates, so a daily time, a weekday and a
    cron string written by hand all mean what the job engine's schedules mean
    by them. A cron expression the platform's cron refuses is refused here,
    where it was added.
    """
    if every_seconds is not None:
        return _ScheduleTiming(
            f"every_seconds={every_seconds!r}", ScheduleTiming.from_every(every_seconds)
        )
    if cron is not None:
        expr = " ".join(cron.split())
        return _cron_timing(f"cron={expr}", expr)
    if daily is not None:
        at = _utc_time(daily, "daily")
        return _cron_timing(
            f"daily={daily.isoformat()}",
            _cron_at(str(at.minute), str(at.hour), "*", at.second),
        )
    if hourly is not None:
        at = _utc_time(hourly, "hourly")
        return _cron_timing(
            f"hourly={hourly.isoformat()}",
            _cron_at(str(at.minute), "*", "*", at.second),
        )
    if weekly is not None:
        at = _utc_time(weekly.at, "weekly")
        return _cron_timing(
            f"weekly={weekly.day.name}@{weekly.at.isoformat()}",
            _cron_at(str(at.minute), str(at.hour), _cron_dow(weekly.day), at.second),
        )
    if minutely is not None:
        at = _utc_time(minutely, "minutely")
        return _cron_timing(
            f"minutely={minutely.isoformat()}",
            _cron_at("*", "*", "*", at.second),
        )
    raise ValueError("no timing method")


def _cron_timing(label: str, expr: str) -> _ScheduleTiming:
    """A cron timing evaluated in :data:`SCHEDULE_ZONE`; an expression the
    platform's cron refuses is refused here, where it was added."""
    return _ScheduleTiming(label, ScheduleTiming.from_cron(expr, SCHEDULE_ZONE))


@dataclass(slots=True)
class _Timer:
    """When one schedule next fires, read and re-armed on the platform clock."""

    timing: _ScheduleTiming
    due: datetime.datetime

    def rearm(self, now: datetime.datetime) -> None:
        """The first tick strictly after ``now``: the cron's next one, or the
        interval's next epoch-anchored step (ticks the loop fell behind on are
        skipped rather than fired in a burst)."""
        self.due = self.timing.timing.next_after(now)


def _first_due(timing: _ScheduleTiming, now: datetime.datetime) -> datetime.datetime:
    """The schedule's first tick after it is added -- the engine's rule: an
    interval's ticks are ``epoch + k * every_seconds``, not counted from the
    moment of the ``add()``."""
    return timing.timing.next_after(now)


class TaskScheduler:
    """Runs scheduled tasks on this process's own timer thread.

    Supports every_seconds, daily, hourly, weekly, minutely, and cron
    expressions. Every wall-clock timing is a cron expression evaluated by the
    platform's cron (:mod:`hyperdjango.jobs.cron`) in UTC — the evaluator the
    job engine's schedules use — and every due time is read off the platform
    clock (:func:`hyperdjango.clock.utc_now`), so a test that moves that clock
    reaches the next tick without waiting for it.

    Every process that builds a scheduler runs every schedule on it: the
    schedule is this process's alone, ``is_process_shared`` is False (always),
    and the doctor refuses it under several server processes -- unless
    ``per_process=True`` says that is the point: work on state each process
    owns (its routing board, its gauges, its write buffer), which every
    process must run for itself. Work that should happen once across the
    fleet is a schedule on a job queue (``hyperdjango.jobs.queue.JobQueue.schedule``).
    """

    def __init__(
        self,
        task_queue: TaskQueue | None = None,
        *,
        per_process: bool = False,
    ):
        #: Every process running each schedule is the point (see above).
        self.per_process: bool = per_process
        self._entries: dict[str, ScheduleEntry] = {}
        # schedule_id -> when it next fires
        self._timers: dict[str, _Timer] = {}
        # schedule_id -> the fire its timer runs, for run_tick()
        self._fires: dict[str, Callable[[], TaskHandle | None]] = {}
        self._lock: threading.Lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running: bool = False
        self._queue: TaskQueue = task_queue or _task_queue
        # Set to wake the loop early when the schedule changes (add/remove/stop),
        # so it recomputes the next due time instead of oversleeping.
        self._wake: threading.Event = threading.Event()

    # Upper bound on how long the loop sleeps between due-time checks. Caps
    # drift from clock changes (a moved test clock, an NTP step) and keeps
    # stop() responsive.
    _MAX_SLEEP_SECONDS = 5.0

    #: Where the schedule lives: this process's memory.
    is_process_shared: bool = False

    def add(
        self,
        task_decorator: TaskDecorator,
        *,
        every_seconds: float | None = None,
        cron: str | None = None,
        daily: datetime.time | None = None,
        hourly: datetime.time | None = None,
        weekly: WeeklyAt | None = None,
        minutely: datetime.time | None = None,
        args: tuple = (),
        kwargs: dict[str, object] | None = None,
        max_active_runs: int | None = None,
        tenant: TenantRef | None = None,
        name: str | None = None,
    ) -> str:
        """Add a scheduled task. Returns the schedule_id.

        Specify exactly one timing method:
            every_seconds: Seconds between executions, on the job engine's
                ticks: ``epoch + k * every_seconds`` (``3600`` fires on the
                hour, ``86400`` at UTC midnight), the first one the next tick
                after the schedule is added -- not counted from the ``add()``,
                so every process that adds it fires on the same instants.
            cron: a cron expression, evaluated in UTC by the platform's cron
                (``minute hour day-of-month month day-of-week``, an optional
                sixth column of seconds at the END) -- the same meaning a job
                schedule gives it.
            daily: datetime.time — run at this UTC time every day.
            hourly: datetime.time — run at this minute:second every hour.
            weekly: ``WeeklyAt(Weekday.MONDAY, time(hour=3))`` — run weekly.
            minutely: datetime.time — run at this second every minute.

        A time is UTC: naive, or aware at offset zero; another zone or a
        fraction of a second is refused.

        max_active_runs: how many of this schedule's runs may be in flight
            (queued/running/retrying) at once; a tick that would exceed it is
            skipped, so a slow job cannot pile up backlogged instances. 1 runs
            one at a time -- the job schedules' ``max_active_runs``, the same
            name. None (the default): no limit, every tick fires.

        tenant: the tenant every run acts inside. A scheduled run has no
            request behind it, so there is no enqueuer's tenant to inherit —
            and the scheduler is not the request that happened to add the
            job. The default is therefore None (unscoped, stated explicitly
            on every fire); pass a TenantRef for a per-tenant recurring job.

        name: the schedule's identity on this scheduler. Defaults to the
            task's module and qualified name plus its timing (and a digest of its
            args, kwargs and tenant when it has any), the same in every process
            that adds the same schedule. An exact duplicate is refused.
        """
        timing_count = sum(
            x is not None
            for x in (every_seconds, cron, daily, hourly, weekly, minutely)
        )
        if timing_count == 0:
            raise ValueError(
                "Must specify a timing method (every_seconds, cron, daily, hourly, weekly, or minutely)"
            )
        if timing_count > 1:
            raise ValueError("Specify exactly one timing method")

        timing = _schedule_timing(
            every_seconds=every_seconds,
            cron=cron,
            daily=daily,
            hourly=hourly,
            weekly=weekly,
            minutely=minutely,
        )
        func = task_decorator._func
        schedule_name = name
        if schedule_name is None:
            schedule_name = f"{func.__module__}.{func.__qualname__}@{timing.label}"
            if args or kwargs or tenant is not None:
                # The same task on the same timing with other arguments or
                # another tenant is another schedule. Their text is part of the
                # name, digested so it stays short; it is the same in every
                # process that adds the same schedule.
                call = repr((args, sorted((kwargs or {}).items()), tenant))
                schedule_name += "#" + sha256_hex_truncated(call.encode(), 16)
        with self._lock:
            if any(e.name == schedule_name for e in self._entries.values()):
                raise ValueError(
                    f"a schedule named {schedule_name!r} is already added; pass "
                    f"name= to tell two schedules of the same task apart"
                )
        entry = ScheduleEntry(
            task=task_decorator,
            tenant=tenant,
            args=args,
            kwargs=kwargs if kwargs is not None else {},
            every_seconds=every_seconds,
            cron=timing.cron,
            name=schedule_name,
        )

        # Build the callable that fires the task via our TaskQueue
        task_args = args
        task_kwargs = kwargs if kwargs is not None else {}

        if max_active_runs is not None and max_active_runs < 1:
            raise ValueError(
                f"max_active_runs must be at least 1 (None: no limit), got {max_active_runs}"
            )
        # The runs this schedule fired that may still be in flight, for the
        # overlap guard; pruned to the active ones at every tick.
        _in_flight: list[TaskHandle] = []
        _ACTIVE_STATES = (
            TaskState.QUEUED,
            TaskState.RUNNING,
            TaskState.RETRYING,
        )

        def _fire() -> TaskHandle | None:
            if not self._queue._running:
                self._queue.start()
            if max_active_runs is not None:
                active: list[TaskHandle] = []
                for prev in _in_flight:
                    with prev._lock:
                        tr = prev._results.get(prev.task_id)
                    # A MISSING result means finished-and-evicted (only genuinely
                    # in-flight states count); this avoids permanently
                    # skipping once cleanup evicts the completed result — where
                    # state() would otherwise report PENDING for a missing id.
                    if tr is not None and tr.state in _ACTIVE_STATES:
                        active.append(prev)
                _in_flight[:] = active
                if len(active) >= max_active_runs:
                    logger.debug(
                        "Skipping scheduled task {name}: {count} run(s) still active "
                        "(max_active_runs {limit})",
                        name=task_decorator.__name__,
                        count=len(active),
                        limit=max_active_runs,
                    )
                    return None
            handle = task_decorator.delay(*task_args, tenant=tenant, **task_kwargs)
            if max_active_runs is not None:
                _in_flight.append(handle)
            return handle

        timer = _Timer(timing, _first_due(timing, utc_now()))
        with self._lock:
            self._entries[entry.schedule_id] = entry
            self._timers[entry.schedule_id] = timer
            self._fires[entry.schedule_id] = _fire

        # A new job may be due sooner than the loop's current sleep — wake it.
        self._wake.set()
        return entry.schedule_id

    def remove(self, schedule_id: str) -> bool:
        """Remove a scheduled task. Returns True if found and removed."""
        with self._lock:
            entry = self._entries.pop(schedule_id, None)
            self._timers.pop(schedule_id, None)
            self._fires.pop(schedule_id, None)
        if entry is None:
            return False
        self._wake.set()
        return True

    def next_run_at(self, schedule_id: str) -> datetime.datetime:
        """The instant schedule ``schedule_id`` next fires at (UTC)."""
        with self._lock:
            timer = self._timers.get(schedule_id)
        if timer is None:
            raise KeyError(f"no schedule {schedule_id!r} on this scheduler")
        return timer.due

    def run_tick(self, schedule_id: str) -> TaskHandle | None:
        """Fire one schedule now, exactly as its timer would.

        Returns the enqueued run's handle, or None when ``max_active_runs``
        runs were already in flight. For an operator's "run it now" and
        for proving a schedule's wiring.
        """
        with self._lock:
            fire = self._fires.get(schedule_id)
        if fire is None:
            raise KeyError(f"no schedule {schedule_id!r} on this scheduler")
        return fire()

    def schedule_ids(self) -> dict[str, str]:
        """Every schedule on this scheduler: its name → its schedule_id."""
        with self._lock:
            return {entry.name: sid for sid, entry in self._entries.items()}

    def start(self) -> None:
        """Start the scheduler background thread.

        The running-check + state flip + spawn run under self._lock (like
        TaskQueue.start) so two concurrent first-callers can't each pass the
        check and spawn a second scheduler thread — which would fire every job
        twice.
        """
        with self._lock:
            if self._running:
                return
            self._running = True
            # An empty context for the same reason as the task workers: the
            # scheduler is often started from inside a request, and on the
            # free-threaded build the thread would otherwise inherit its tenant.
            self._thread = platform_thread(self._scheduler_loop, name="task-scheduler")
            self._thread.start()
        with _started_lock:
            _started_schedulers.add(self)
        install_authority(
            AuthorityRole.TASK_SCHEDULER, self, per_process=self.per_process
        )
        logger.info("Task scheduler started")

    def is_running(self) -> bool:
        """True when the scheduler loop thread is alive — use in a readiness
        check so scheduled maintenance silently stopping is visible."""
        return self._running and self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        """Stop the scheduler."""
        if not self._running:
            return
        self._running = False
        self._wake.set()  # break the loop out of its sleep promptly
        if self._thread is not None:
            self._thread.join(timeout=int(get_setting("TASK_SHUTDOWN_TIMEOUT_SECONDS")))
            self._thread = None
        with _started_lock:
            _started_schedulers.discard(self)
        logger.info("Task scheduler stopped")

    def entries(self) -> tuple[ScheduleInfo, ...]:
        """Every schedule on this scheduler, in the order it was added."""
        with self._lock:
            return tuple(
                ScheduleInfo(
                    schedule_id=sid,
                    name=entry.name,
                    task_name=entry.task.__name__,
                    every_seconds=entry.every_seconds,
                    cron=entry.cron,
                    enabled=entry.enabled,
                    next_run_at=self._timers[sid].due,
                )
                for sid, entry in self._entries.items()
            )

    @property
    def count(self) -> int:
        """Number of scheduled entries."""
        with self._lock:
            return len(self._entries)

    def run_due(self) -> int:
        """Fire every schedule whose instant has come on the platform clock,
        and re-arm each to its next instant. Returns how many fired.

        The timer thread calls this; a test that moved the clock can call it
        too. A fire that raises is logged and the others still fire.
        """
        now = utc_now()
        due: list[Callable[[], TaskHandle | None]] = []
        with self._lock:
            for sid, timer in self._timers.items():
                if timer.due <= now:
                    due.append(self._fires[sid])
                    timer.rearm(now)
        for fire in due:
            try:
                fire()
            # blind-except: scheduler-loop resilience — a failing fire is logged and the others still fire; one bad schedule must not kill the timer thread.
            except Exception:
                logger.error(
                    "Scheduled task fire failed:\n{tb}",
                    tb=tb_module.format_exc(),
                )
        return len(due)

    def _seconds_until_next(self) -> float:
        """Seconds until the soonest due schedule, clamped to
        [0, _MAX_SLEEP_SECONDS]; _MAX_SLEEP_SECONDS when there is none."""
        now = utc_now()
        with self._lock:
            dues = [timer.due for timer in self._timers.values()]
        if not dues:
            return self._MAX_SLEEP_SECONDS
        soonest = delta_seconds(min(dues) - now)
        return max(0.0, min(soonest, self._MAX_SLEEP_SECONDS))

    def _scheduler_loop(self) -> None:
        """Background thread that fires due schedules.

        Sleeps until the next schedule is due (bounded by _MAX_SLEEP_SECONDS)
        instead of waking on a flat tick, waking early via self._wake when the
        schedule changes or on stop().
        """
        while self._running:
            self.run_due()
            # Wait until the next due time (or an add/remove/stop wakeup).
            self._wake.wait(timeout=self._seconds_until_next())
            self._wake.clear()


# ---------------------------------------------------------------------------
# Task Group
# ---------------------------------------------------------------------------


class TaskGroup:
    """Run multiple tasks in parallel and wait for all to complete."""

    def __init__(self):
        self._handles: list[TaskHandle] = []

    def add(
        self, task_decorator: TaskDecorator, *args: object, **kwargs: object
    ) -> TaskHandle:
        """Add a task to the group. Returns its TaskHandle.

        Enqueued through ``delay``, so each member runs inside the caller's
        tenant, and ``tenant=`` among ``kwargs`` overrides it the same way.
        """
        handle = task_decorator.delay(*args, **kwargs)
        self._handles.append(handle)
        return handle

    def run(self, timeout: float | None = None) -> list[TaskResult]:
        """Wait for all tasks to complete and return their results.

        Raises TimeoutError if any task does not finish within `timeout`.
        """
        deadline = time.monotonic() + timeout if timeout is not None else None
        results: list[TaskResult] = []

        for handle in self._handles:
            remaining = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("TaskGroup timed out waiting for tasks")

            # Route through handle.result() so it uses the lazy-event
            # machinery — catches TimeoutError and rewraps with the
            # task-specific message the original code produced. Raised
            # task errors propagate to TaskGroup callers via tr.state.
            try:
                handle.result(timeout=remaining)
            except TimeoutError:
                raise TimeoutError(
                    f"TaskGroup timed out waiting for task {handle.task_id}"
                )
            except RuntimeError:
                # Task failed or was cancelled — still want to collect
                # the TaskResult below so the caller sees it.
                pass
            with handle._lock:
                # _current_result (not a bare dict read): result() above may have
                # resolved from the handle's cached snapshot after the shared
                # entry was evicted — read the same durable view here so a
                # completed task is never mis-reported as PENDING.
                tr = handle._current_result()
            if tr is not None:
                results.append(tr)
            else:
                results.append(
                    TaskResult(
                        task_id=handle.task_id,
                        state=TaskState.QUEUED,
                    )
                )

        return results


# ---------------------------------------------------------------------------
# Global instances
# ---------------------------------------------------------------------------

_task_queue = TaskQueue()


def default_task_queue() -> TaskQueue:
    """The process's task queue: the one ``@app.task``/``@task`` enqueue on and
    a ``TaskScheduler`` built without a queue fires into."""
    return _task_queue


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskShutdownReport:
    """What the shutdown drain did, so a caller can say whether it finished.

    ``drained`` is True when every queue emptied and every in-flight task
    finished inside the bound; False means the bound closed first and
    ``queued`` names how much work was still queued when it did. A drain that
    ran out of time is a real operational event — it says work was lost — so it
    is reported rather than silently treated as success.
    """

    schedulers_stopped: int = 0
    workers_stopped: int = 0
    queues_drained: int = 0
    queued: int = 0
    drained: bool = True


def shutdown_tasks() -> TaskShutdownReport:
    """Stop every started scheduler, then every other started worker owner
    (a job queue's embedded workers), then drain every started queue.

    Called by ``HyperApp._shutdown`` — the application's one shutdown sequence —
    after the registered ``on_shutdown`` hooks and before the database pools
    disconnect, because a draining worker may still be running a task that
    queries. Schedulers stop first so nothing new is enqueued into a queue that
    is trying to empty.

    Each drain is bounded by ``TASK_SHUTDOWN_TIMEOUT_SECONDS`` (``TaskQueue.stop``'s own
    bound); in-flight tasks always run to completion. Idempotent: a queue an
    application stopped from its own hook is already off the registry.
    """
    with _started_lock:
        schedulers = list(_started_schedulers)
        workers = list(_started_workers)
        queues = list(_started_queues)

    for scheduler in schedulers:
        scheduler.stop()
    # The other worker owners (job queues' workers) after the schedulers that
    # feed them, each bounded by its own stop.
    for owner in workers:
        owner.stop()

    queued = 0
    for queue_obj in queues:
        queue_obj.stop(drain=True)
        queued += queue_obj._queue.qsize()

    report = TaskShutdownReport(
        schedulers_stopped=len(schedulers),
        workers_stopped=len(workers),
        queues_drained=len(queues),
        queued=queued,
        drained=queued == 0,
    )
    if queues or schedulers or workers:
        if report.drained:
            logger.info(
                "Task subsystem drained: {q} queue(s), {s} scheduler(s)",
                q=report.queues_drained,
                s=report.schedulers_stopped,
            )
        else:
            logger.error(
                "Task drain timed out after TASK_SHUTDOWN_TIMEOUT_SECONDS with "
                "{n} task(s) still queued — that work is lost",
                n=report.queued,
            )
    return report


# ---------------------------------------------------------------------------
# Task Decorator
# ---------------------------------------------------------------------------


class TaskDecorator:
    """Wraps a function to make it enqueueable as a background task.

    The wrapped function can be called normally (sync) or via .delay() (async background).
    """

    def __init__(
        self,
        func: Callable,
        task_queue: TaskQueue | None = None,
        priority: TaskPriority = TaskPriority.NORMAL,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
        max_retry_delay_seconds: float = DEFAULT_MAX_RETRY_DELAY_SECONDS,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        retry_on: tuple[type[BaseException], ...] | None = None,
        on_success: Callable | None = None,
        on_failure: Callable | None = None,
        on_retry: Callable | None = None,
        timeout_seconds: float | None = None,
        idempotent: bool = DEFAULT_IDEMPOTENT,
    ):
        # Refused where it is declared, not at the first .delay().
        _check_enqueue_options(
            priority,
            max_attempts,
            retry_delay_seconds,
            max_retry_delay_seconds,
            retry_backoff,
            timeout_seconds,
        )
        self._func: Callable = func
        self._queue: TaskQueue = task_queue or _task_queue
        self._priority: TaskPriority = priority
        self._max_attempts: int = max_attempts
        self._retry_delay_seconds: float = retry_delay_seconds
        self._max_retry_delay_seconds: float = max_retry_delay_seconds
        self._retry_backoff: float = retry_backoff
        self._retry_on: tuple[type[BaseException], ...] | None = retry_on
        self._on_success: Callable | None = on_success
        self._on_failure: Callable | None = on_failure
        self._on_retry: Callable | None = on_retry
        self._timeout_seconds: float | None = timeout_seconds
        self._idempotent: bool = idempotent
        self.__name__: str = func.__name__
        self.__doc__: str | None = func.__doc__

    def __call__(self, *args: object, **kwargs: object) -> object:
        """Call the function directly (synchronous)."""
        if inspect.iscoroutinefunction(self._func):
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(self._func(*args, **kwargs))
            finally:
                loop.close()
        return self._func(*args, **kwargs)

    def delay(
        self,
        *args: object,
        owner: str | None = None,
        tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
        after_commit: bool = True,
        using: Database | None = None,
        **kwargs: object,
    ) -> TaskHandle:
        """Enqueue the function for background execution. Returns a TaskHandle.

        Pass owner= to count the task against that owner's pending limit. The task runs inside
        the caller's tenant unless ``tenant=`` says otherwise: ``None`` runs it
        unscoped on purpose, a :class:`TenantRef` names one (see
        :class:`InheritTenant`).

        Called inside a transaction — on ``using``, or when that is omitted the
        one this flow is in, on whichever handle it was opened — the task is enqueued when the transaction
        COMMITS and cancelled if it rolls back: a task is almost always about
        the rows the caller just wrote, and a worker that picks it up before
        COMMIT reads the old rows (or none), while one enqueued for a write
        that then rolls back acts on a change that never happened. With no
        transaction open it is enqueued now. ``after_commit=False`` enqueues
        now regardless, for a task that must start before the transaction
        ends and does not read what it writes.

        ``owner``, ``tenant``, ``after_commit`` and ``using`` are therefore
        reserved: a task function cannot receive a keyword argument by one of
        those names through ``delay``.
        """
        if not self._queue._running:
            self._queue.start()
        return self._queue.enqueue(
            self._func,
            *args,
            priority=self._priority,
            max_attempts=self._max_attempts,
            retry_delay_seconds=self._retry_delay_seconds,
            max_retry_delay_seconds=self._max_retry_delay_seconds,
            retry_backoff=self._retry_backoff,
            retry_on=self._retry_on,
            on_success=self._on_success,
            on_failure=self._on_failure,
            on_retry=self._on_retry,
            timeout_seconds=self._timeout_seconds,
            owner=owner,
            idempotent=self._idempotent,
            tenant=tenant,
            after_commit=after_commit,
            using=using,
            **kwargs,
        )


# ---------------------------------------------------------------------------
# @task decorator
# ---------------------------------------------------------------------------


def task(
    func: Callable | None = None,
    *,
    queue: TaskQueue | None = None,
    priority: TaskPriority = TaskPriority.NORMAL,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    max_retry_delay_seconds: float = DEFAULT_MAX_RETRY_DELAY_SECONDS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    retry_on: tuple[type[BaseException], ...] | None = None,
    on_success: Callable | None = None,
    on_failure: Callable | None = None,
    on_retry: Callable | None = None,
    timeout_seconds: float | None = None,
    idempotent: bool = DEFAULT_IDEMPOTENT,
) -> TaskDecorator | Callable:
    """Decorator to make a function a background task.

    The options are ``TaskQueue.enqueue``'s: the job engine's meanings,
    defaults and refusals (10 attempts with its capped exponential retry
    delay, priority ``TaskPriority.NORMAL`` = 100, idempotent), refused here
    when the task is declared.

    ``idempotent`` (the default, True) declares that running the task twice
    is harmless. A timed synchronous task that is still running after its
    timeout (and the stop grace) is retried only when it is, because the retry
    runs beside the attempt Python could not stop: declare
    ``idempotent=False`` for one whose side effects must not happen twice.

    Usage:
        @task
        async def send_email(to, subject):
            ...

        @task(max_attempts=4, retry_delay_seconds=1.0, retry_backoff=2.0,
              retry_on=(ConnectionError, TimeoutError))
        async def fetch_data(url):
            ...

        # Call directly:
        send_email("user@example.com", "Hello")

        # Or enqueue for background:
        handle = send_email.delay("user@example.com", "Hello")
        handle.state()  # TaskState.QUEUED / RUNNING / FINISHED / ...

    Duplicate policy: no name is bound, so there is nothing to take over — the
    decorator wraps the function in a :class:`TaskDecorator` and hands it back,
    and the queue addresses a task by the callable it was given, never by name.
    Decorating two functions with the same ``__name__`` is therefore not a
    conflict, and decorating one function twice yields two independent
    decorators over the same callable. This is why ``@task`` is not a
    :class:`hyperdjango.extensions.Registry`: it is not a registration at all.
    What a queue DOES key by name is a dead-lettered task's id, which it
    generates itself.
    """
    if func is not None:
        return TaskDecorator(func, queue)

    def decorator(fn: Callable) -> TaskDecorator:
        return TaskDecorator(
            fn,
            task_queue=queue,
            priority=priority,
            max_attempts=max_attempts,
            retry_delay_seconds=retry_delay_seconds,
            max_retry_delay_seconds=max_retry_delay_seconds,
            retry_backoff=retry_backoff,
            retry_on=retry_on,
            on_success=on_success,
            on_failure=on_failure,
            on_retry=on_retry,
            timeout_seconds=timeout_seconds,
            idempotent=idempotent,
        )

    return decorator
