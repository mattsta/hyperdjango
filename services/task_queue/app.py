"""
Background Task Queue — Premier Task System Showcase.

Demonstrates every major task queue feature end-to-end:
  - @app.task decorator for sync and async background tasks
  - .delay() for background enqueue with TaskHandle
  - Priority levels (LOW, NORMAL, HIGH, CRITICAL)
  - Retry with exponential backoff + jitter
  - Conditional retry (retry_on specific exceptions)
  - Dead letters for permanently failed tasks
  - Task lifecycle hooks (on_success, on_failure, on_retry)
  - TaskGroup for parallel execution + wait-for-all
  - Cron scheduling (interval and cron expressions)
  - Task cancellation
  - Queue stats and monitoring API

Accounts are platform users (``hyper_users``): register / login / logout /
password are ``mount_account_routes`` under ``/auth``. Submitting and
inspecting tasks takes a signed-in account, and each task is enqueued under
the caller's account id, so the per-owner pending limit binds a person rather
than the whole service. Operating the queue — stats, the dead letters,
per-owner limits, circuit breakers, the schedule and the execution log — is
staff-only (``Require.staff()``, read from the session's RBAC groups). Request
bodies are declared by type: validated before the handler runs, documented in
OpenAPI, refused with the unified 400.

Run:
    uv run hyper service run task_queue

API:
    POST /auth/register                 → Create an account (signed in)
    POST /auth/login                    → Log in (session cookie)
    POST /auth/logout                   → Log out
    POST /auth/password                 → Change own password
    POST /api/tasks/send-email          → Enqueue email send task
    POST /api/tasks/process-data        → Enqueue data processing task (with priority)
    POST /api/tasks/fetch-url           → Enqueue URL fetch (retries on failure)
    POST /api/tasks/batch               → Enqueue parallel task group
    POST /api/tasks/fail                → Enqueue a task that always fails (dead-letter demo)
    GET  /api/tasks/{task_id}           → Check task state
    GET  /api/tasks/{task_id}/result    → Get task result (blocks until done)
    POST /api/tasks/{task_id}/cancel    → Cancel a pending task
    GET  /api/queue/stats               → Queue statistics (staff)
    GET  /api/queue/dead-letters        → View dead letters (staff)
    POST /api/queue/dead-letters/{id}/retry → Retry a dead letter (staff)
    GET  /api/schedule                  → List scheduled tasks (staff)
    GET  /health                        → Health check

The send_email / fetch_url tasks here are SIMULATED stubs; a real
implementation sends through an authenticated mailer and fetches only via
hyperdjango.outbound.request (resolved once, the judged address dialled, the
body bounded while read), never a raw client against user-supplied URLs.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.audit import actor_of
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.native import md5_hex_truncated
from hyperdjango.openapi import mount_docs
from hyperdjango.services_runner import app_database_url


@dataclass(slots=True)
class CircuitBreakerStatus:
    """Typed wire shape for the /api/queue/circuit-breakers endpoint.

    Replaces the previous `dict[str, object]` response body — the
    platform rule is "no `object` or `Any` in public shapes". A
    dataclass makes the contract obvious to anyone reading the
    OpenAPI spec or integrating the endpoint.
    """

    state: str
    failure_count: int
    success_count: int
    opened_at: datetime | None


from hyperdjango.standalone_middleware import (
    CORSMiddleware,
)
from hyperdjango.tasks import (
    CircuitBreakerState,
    TaskAccessRefused,
    TaskGroup,
    TaskInfo,
    TaskNotFound,
    TaskPriority,
    TaskScheduler,
    TaskState,
    default_task_queue,
)
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

# The process's task queue: every @app.task below enqueues on it.
_tasks = default_task_queue()

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("task_queue")

DATABASE_URL = get_setting("DATABASE_URL")
_DEBUG = get_setting("DEBUG")

app = HyperApp(
    title="Task Queue Demo",
    database=DATABASE_URL,
    debug=_DEBUG,
)

# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

# --- Native telemetry (v0.15.1) -----------------------------------------------
_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(_telemetry.prometheus_sink.handler)

# A session cookie authenticates these routes, and a typed body is read from a
# form post as readily as from JSON, so a cross-site form could submit work in
# a signed-in visitor's name: every unsafe method echoes the CSRF token.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    cors=CORSMiddleware(
        origins=["*"], methods=["GET", "POST"], headers=["Content-Type"]
    ),
    rate_limit=True,
)

# register / login / logout / password, JSON, with typed bodies.
mount_account_routes(app, auth=auth)

mount_docs(
    app,
    title="Task Queue API",
    version="1.0.0",
    description="Background task queue with priorities, retry, scheduling, and monitoring",
)

# HyperAdmin
admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Task Queue Admin",
)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TaskLog(TimestampMixin, Model):
    """One task run, as the task recorded it.

    ``input_data`` is the arguments the task was called with and
    ``result_data`` what it returned — each a JSON document that reads back as
    written, never a rendering of it.
    """

    class Meta:
        table = "tq_task_log"

    id: int = Field(primary_key=True, auto=True)
    task_name: str = Field()
    task_id: str = Field()
    state: TaskState = Field(default=TaskState.QUEUED)
    priority: TaskPriority = Field(default=TaskPriority.NORMAL)
    input_data: dict[str, JSONValue] = Field(default_factory=dict)
    result_data: JSONValue = Field(default=None, db_type="JSONB")
    error: str = Field(default="")
    attempts: int = Field(default=0)
    started_at: datetime | None = Field(default=None)
    finished_at: datetime | None = Field(default=None)


# No exception handlers: TaskOwnerLimitExceeded (429) and TaskCircuitOpenError
# (503) carry statuses the framework declares, so letting them escape produces
# the unified error body at the right status, and an unexpected fault is logged
# and answered with the generic 500 by the framework itself.


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@app.on_startup
async def _startup():
    # Start the task queue workers
    _tasks.start()
    logger.info("Task queue started with {w} workers", w=_tasks.stats.workers)

    # Start scheduler
    _scheduler.start()
    logger.info("Task scheduler started with {n} scheduled tasks", n=_scheduler.count)


# ---------------------------------------------------------------------------
# Task definitions — showcase all decorator options
# ---------------------------------------------------------------------------


def _on_email_success(result):
    """Lifecycle hook: called when send_email succeeds."""
    logger.info("Email task succeeded: {result}", result=result)


def _on_email_failure(exc):
    """Lifecycle hook: called when send_email permanently fails."""
    logger.error("Email task failed: {err}", err=str(exc))


@app.task(on_success=_on_email_success, on_failure=_on_email_failure)
async def send_email(to: str, subject: str, body: str):
    """Simulate sending an email (async task, normal priority).

    Demonstrates lifecycle hooks: on_success and on_failure.
    """
    await asyncio.sleep(0.1)  # Simulate I/O
    result = f"Email sent to {to}: {subject}"
    await TaskLog(
        task_name="send_email",
        task_id="",
        state=TaskState.FINISHED,
        input_data={"to": to, "subject": subject},
        result_data=result,
    ).save()
    return result


@app.task(priority=TaskPriority.HIGH)
async def process_data(dataset: str, operation: str):
    """High-priority data processing task."""
    await asyncio.sleep(0.05)  # Simulate processing
    checksum = md5_hex_truncated(f"{dataset}:{operation}".encode(), 8)
    result = {
        "dataset": dataset,
        "operation": operation,
        "checksum": checksum,
        "rows_processed": 1000,
    }
    await TaskLog(
        task_name="process_data",
        task_id="",
        state=TaskState.FINISHED,
        priority=TaskPriority.HIGH,
        input_data={"dataset": dataset, "operation": operation},
        result_data=result,
    ).save()
    return result


def _on_fetch_retry(exc, attempt):
    """Lifecycle hook: called on each fetch_url retry attempt."""
    logger.warning(
        "Fetch retry attempt {attempt}: {err}", attempt=attempt, err=str(exc)
    )


@app.task(
    max_attempts=4,
    retry_delay_seconds=0.5,
    retry_backoff=2.0,
    retry_on=(ConnectionError, TimeoutError, OSError),
    on_retry=_on_fetch_retry,
)
async def fetch_url(url: str):
    """Fetch a URL with automatic retry on connection errors.

    Demonstrates retry with exponential backoff + on_retry lifecycle hook.
    On the test endpoint, simulates transient failures.
    """
    await asyncio.sleep(0.05)

    # Simulate transient failures for testing
    if url.startswith("fail://"):
        raise ConnectionError(f"Connection refused: {url}")

    # Simulate success
    result = f"Fetched {url}: 200 OK, {len(url) * 10} bytes"
    return result


@app.task(priority=TaskPriority.CRITICAL)
async def critical_alert(message: str, severity: str):
    """Critical-priority alert task (always processed first)."""
    await asyncio.sleep(0.01)
    result = f"ALERT [{severity.upper()}]: {message}"
    await TaskLog(
        task_name="critical_alert",
        task_id="",
        state=TaskState.FINISHED,
        priority=TaskPriority.CRITICAL,
        input_data={"message": message, "severity": severity},
        result_data=result,
    ).save()
    return result


@app.task(priority=TaskPriority.LOW)
async def cleanup_old_logs(days: int = 30):
    """Low-priority cleanup task."""
    await asyncio.sleep(0.05)
    cutoff = utc_now() - timedelta(days=days)
    count = await TaskLog.objects.filter(created_at__lt=cutoff).delete()
    return {"deleted": count, "older_than_days": days}


@app.task(max_attempts=1)
async def always_fails(message: str):
    """A task that always raises an error (for dead-letter testing): one
    attempt, so its first failure is its dead letter (the default is the job
    engine's 10)."""
    raise ValueError(f"Intentional failure: {message}")


@app.task
def compute_sync(n: int):
    """Synchronous compute task (demonstrates non-async tasks)."""
    total = sum(range(n))
    return {"n": n, "sum": total}


@app.task(timeout_seconds=2, max_attempts=1)
async def slow_task(seconds: int):
    """Task with 2s timeout and one attempt. Used to test timeout enforcement.

    If seconds > 2, the task will be killed by the timeout enforcer
    and end up as a dead letter on that first overrun.
    """
    await asyncio.sleep(seconds)
    return {"slept": seconds}


# ---------------------------------------------------------------------------
# Scheduler — demonstrate cron and interval scheduling
# ---------------------------------------------------------------------------

_scheduler = TaskScheduler()

# Schedule cleanup every 5 minutes (interval-based)
_scheduler.add(cleanup_old_logs, every_seconds=300, args=(7,))

# Schedule a daily alert at midnight (cron expression: "0 0 * * *")
_scheduler.add(critical_alert, cron="0 0 * * *", args=("Daily health check", "info"))

# A scheduler thread that dies takes every scheduled job with it and answers a
# liveness probe no differently, so readiness asks it directly. The queue's own
# workers need no hook: starting it is what puts it on the shutdown drain.
app.add_health_check("scheduler", _scheduler.is_running)
app.add_health_check("task_queue", _tasks.is_running)


# ---------------------------------------------------------------------------
# Request bodies — a handler names one as a parameter's type; dispatch reads
# and validates it (JSON or a form), OpenAPI documents it, and a refusal is the
# unified 400 with an ``errors`` map.
# ---------------------------------------------------------------------------


class EmailIn(ValidatedModel):
    to: str = VField(min_length=1, max_length=254, strip_whitespace=True)
    subject: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    body: str = VField(default="", max_length=10_000)


class DatasetIn(ValidatedModel):
    dataset: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    operation: str = VField(default="transform", min_length=1, max_length=100)


class UrlIn(ValidatedModel):
    url: str = VField(min_length=1, max_length=2048, strip_whitespace=True)


class AlertIn(ValidatedModel):
    message: str = VField(min_length=1, max_length=1000, strip_whitespace=True)
    severity: str = VField(default="warning", min_length=1, max_length=20)


class BatchIn(ValidatedModel):
    """A TaskGroup of up to ten datasets."""

    items: list[str] = VField(min_length=1, max_length=10)


class FailIn(ValidatedModel):
    message: str = VField(default="test failure", max_length=1000)


class ComputeInput(ValidatedModel):
    n: int = VField(default=1000, ge=1, le=10_000_000)


class SlowIn(ValidatedModel):
    """Seconds the task sleeps against its 2 s timeout."""

    seconds: int = VField(default=1, ge=0, le=30)


def _owner(request) -> str:
    """The per-owner pending limit's key: the signed-in account."""
    return str(request.user.id)


# ---------------------------------------------------------------------------
# Root redirect
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.redirect("/docs/")


# ---------------------------------------------------------------------------
# API Routes — task submission (a signed-in account)
# ---------------------------------------------------------------------------


@app.post("/api/tasks/send-email")
@guard(Require.authenticated())
async def api_send_email(request, data: EmailIn):
    """Submit an email send task."""
    handle = send_email.delay(data.to, data.subject, data.body, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "send_email",
        },
        status=202,
    )


@app.post("/api/tasks/process-data")
@guard(Require.authenticated())
async def api_process_data(request, data: DatasetIn):
    """Submit a data processing task (high priority)."""
    handle = process_data.delay(data.dataset, data.operation, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "process_data",
            "priority": "high",
        },
        status=202,
    )


@app.post("/api/tasks/fetch-url")
@guard(Require.authenticated())
async def api_fetch_url(request, data: UrlIn):
    """Submit a URL fetch task (retries on connection errors)."""
    handle = fetch_url.delay(data.url, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "fetch_url",
            "max_attempts": 4,
        },
        status=202,
    )


@app.post("/api/tasks/alert")
@guard(Require.authenticated())
async def api_critical_alert(request, data: AlertIn):
    """Submit a critical alert (highest priority)."""
    handle = critical_alert.delay(data.message, data.severity, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "critical_alert",
            "priority": "critical",
        },
        status=202,
    )


@app.post("/api/tasks/batch")
@guard(Require.authenticated())
async def api_batch_tasks(request, data: BatchIn):
    """Submit a batch of tasks using TaskGroup (parallel execution + wait-for-all)."""
    group = TaskGroup()
    for item in data.items:
        group.add(process_data, item, "batch_process", owner=_owner(request))

    # Wait for all tasks to complete (demonstrates TaskGroup.run())
    # to_thread runs group.run in a copy of THIS request's context, so the
    # members it enqueues capture this request's tenant — never the context of
    # whichever earlier request spawned a default-executor thread.
    results = await asyncio.to_thread(group.run, 30.0)

    return Response.json(
        {
            "group_size": len(results),
            "results": [
                {
                    "task_id": r.task_id,
                    "state": r.state,
                    "attempts": r.attempts,
                }
                for r in results
            ],
        }
    )


@app.post("/api/tasks/fail")
@guard(Require.authenticated())
async def api_fail_task(request, data: FailIn):
    """Submit a task that always fails (dead letters demo)."""
    handle = always_fails.delay(data.message, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "always_fails",
            "note": "This task will fail and end up as a dead letter",
        },
        status=202,
    )


@app.post("/api/tasks/compute")
@guard(Require.authenticated())
async def api_compute(request, data: ComputeInput):
    """Submit a synchronous compute task."""
    handle = compute_sync.delay(data.n, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "compute_sync",
        },
        status=202,
    )


@app.post("/api/tasks/slow")
@guard(Require.authenticated())
async def api_slow_task(request, data: SlowIn):
    """Submit a slow task with a 2s timeout.

    Send {"seconds": 1} for success, {"seconds": 5} for timeout failure.
    The task has a 2s timeout — anything over 2s is killed.
    """
    handle = slow_task.delay(data.seconds, owner=_owner(request))
    return Response.json(
        {
            "task_id": handle.task_id,
            "state": "queued",
            "task": "slow_task",
            "timeout": 2,
            "requested_seconds": data.seconds,
        },
        status=202,
    )


# ---------------------------------------------------------------------------
# API Routes — task state and results
# ---------------------------------------------------------------------------


def _visible_task(request, task_id: str) -> TaskInfo | None:
    """The task, when the signed-in account may see it: its owner, or staff.

    Anyone else is told nothing about it — the same None as a task that does
    not exist — so a task id cannot be probed for another account's work.
    """
    info = _tasks.get(task_id)
    if info is None or not info.visible_to(request.user):
        return None
    return info


@app.get("/api/tasks/{task_id}")
@guard(Require.authenticated())
async def api_task_status(request, task_id: str):
    """Check the state of one of the caller's tasks (staff: any task)."""
    info = _visible_task(request, task_id)
    if info is None:
        return Response.error(404, "Task not found")

    result = {
        "task_id": task_id,
        "task": info.name,
        "state": info.state,
        "attempts": info.attempts,
    }
    if info.error:
        result["error"] = info.error
    # Instants (ISO 8601 on the wire), like every other *_at this service serves.
    if info.started_at is not None:
        result["started_at"] = info.started_at
    if info.finished_at is not None:
        result["finished_at"] = info.finished_at
        if info.started_at is not None:
            result["duration_ms"] = round(
                delta_seconds(info.finished_at - info.started_at) * 1000, 2
            )
    return Response.json(result)


@app.get("/api/tasks/{task_id}/result")
@guard(Require.authenticated())
async def api_task_result(request, task_id: str):
    """Get the result of one of the caller's tasks. Waits up to 10s."""
    if _visible_task(request, task_id) is None:
        return Response.error(404, "Task not found")

    # Wait for completion (up to 10s) via executor to avoid blocking the server thread
    try:
        info = await asyncio.to_thread(_tasks.wait, task_id, 10.0)
    except TaskNotFound:
        return Response.error(404, "Task not found")
    except TimeoutError:
        # The task id the caller already holds goes in the detail rather than a
        # field of its own: an error body is the one shape every client parses,
        # and the terminal state is already the status line.
        return Response.error(408, f"Task {task_id} did not complete within 10s")
    if info.state == TaskState.DEAD_LETTERED:
        return Response.error(500, f"Task {task_id} failed: {info.error}")
    if info.state == TaskState.REFUSED:
        return Response.error(500, f"Task {task_id} was refused: {info.error}")
    if info.state == TaskState.CANCELLED:
        return Response.error(500, f"Task {task_id} was cancelled")
    return Response.json(
        {
            "task_id": task_id,
            "state": "finished",
            "result": info.result,
        }
    )


@app.post("/api/tasks/{task_id}/cancel")
@guard(Require.authenticated())
async def api_cancel_task(request, task_id: str):
    """Cancel one of the caller's pending tasks (staff: any task)."""
    try:
        cancelled = _tasks.cancel(task_id, by=request.user)
    except TaskNotFound, TaskAccessRefused:
        # Another account's task is answered as a missing one.
        return Response.error(404, "Task not found")
    return Response.json(
        {
            "task_id": task_id,
            "cancelled": cancelled,
        }
    )


# ---------------------------------------------------------------------------
# API Routes — queue monitoring
# ---------------------------------------------------------------------------


@app.get("/api/queue/stats")
@guard(Require.staff())
async def api_queue_stats(request):
    """Get task queue statistics."""
    s = _tasks.stats
    return Response.json(
        {
            "queued": s.queued,
            "running": s.running,
            "finished": s.finished,
            "dead_lettered": s.dead_lettered,
            "retried": s.retried,
            "workers": s.workers,
            "queue_running": s.queue_running,
            "dead_letters": s.dead_letters,
            "scheduled": _scheduler.count,
            "avg_execution_time_ms": round(s.avg_execution_time_ms, 2),
            "tasks_per_second": round(s.tasks_per_second, 2),
        }
    )


@app.get("/api/queue/dead-letters")
@guard(Require.staff())
async def api_dead_letters(request):
    """List the newest dead letters (the platform's dead-letter protocol)."""
    letters = _tasks.dead_letters
    return Response.json(
        {
            "count": letters.size,
            "results": [letters.describe(dl) for dl in await letters.list(limit=20)],
        }
    )


@app.post("/api/queue/dead-letters/{task_id}/retry")
@guard(Require.staff())
async def api_retry_dead_letter(request, task_id: str):
    """Retry a dead letter: its RetryOutcome, 404 for one that is not there,
    409 for one the queue turned away."""
    outcome = await _tasks.dead_letters.retry([task_id], actor=actor_of(request))
    outcome.require(task_id)
    return Response.json(outcome.to_json(), status=202)


@app.get("/api/schedule")
@guard(Require.staff())
async def api_schedule(request):
    """List scheduled tasks."""
    entries = [
        {
            "schedule_id": entry.schedule_id,
            "task": entry.task_name,
            "every_seconds": entry.every_seconds,
            "cron": entry.cron,
            "enabled": entry.enabled,
        }
        for entry in _scheduler.entries()
    ]
    return Response.json({"scheduled_tasks": entries})


@app.get("/api/task-log")
@guard(Require.staff())
async def api_task_log(request):
    """View persistent task execution log from DB."""
    rows = await TaskLog.objects.order_by("-id").limit(50).all()
    logs = [
        row.to_dict(
            include={
                "id",
                "task_name",
                "state",
                "priority",
                "input_data",
                "result_data",
                "error",
                "created_at",
            }
        )
        for row in rows
    ]
    return Response.json({"total": len(logs), "logs": logs})


# ---------------------------------------------------------------------------
# Per-owner limits + Circuit breakers
# ---------------------------------------------------------------------------


@app.get("/api/queue/owner-limits")
@guard(Require.staff())
async def api_owner_limits(request):
    """View per-owner pending task counts."""
    return Response.json(
        {
            "max_pending_per_owner": _tasks.max_pending_per_owner,
            "owners": _tasks.pending_by_owner(),
        }
    )


def _circuit_breaker_to_wire(cb: CircuitBreakerState) -> CircuitBreakerStatus:
    """Typed adapter from the task queue's internal CircuitBreakerState
    to the public wire shape."""
    return CircuitBreakerStatus(
        state=cb.state.value,
        failure_count=cb.failure_count,
        success_count=cb.success_count,
        opened_at=cb.opened_at,
    )


@app.get("/api/queue/circuit-breakers")
@guard(Require.staff())
async def api_circuit_breakers(request):
    """View circuit breaker status per task type."""
    breakers = _tasks.get_all_circuit_breakers()
    # Typed pass-through via CircuitBreakerStatus dataclass; the wire
    # format is a plain dict built from the dataclass fields so the
    # JSON shape is stable regardless of internal task queue changes.
    wire_breakers: dict[str, dict[str, str | int | datetime | None]] = {}
    for func_name, cb in breakers.items():
        status = _circuit_breaker_to_wire(cb)
        wire_breakers[func_name] = {
            "state": status.state,
            "failure_count": status.failure_count,
            "success_count": status.success_count,
            "opened_at": status.opened_at,
        }
    policy = _tasks.circuit_policy
    return Response.json(
        {
            "failure_threshold": policy.failure_threshold,
            "recovery_seconds": policy.recovery_seconds,
            "failure_window_seconds": policy.failure_window_seconds,
            "breakers": wire_breakers,
        }
    )


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


app.mount_health()


# ---------------------------------------------------------------------------
# HyperAdmin model registration
# ---------------------------------------------------------------------------

# The platform's own user / group / permission screens.
admin.register_auth_models()
admin.register(
    TaskLog,
    list_display=[
        "id",
        "task_name",
        "task_id",
        "state",
        "priority",
        "attempts",
        "created_at",
    ],
    search_fields=["task_name", "task_id"],
    list_filter=["state", "priority"],
    ordering="-id",
)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8910)
