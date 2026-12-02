"""
End-to-end tests for Task Queue service.

# hyper-test: e2e

The service used to declare its own ``tq_users`` table with a
``password_hash`` column beside ``hyper_users`` (seeded, and read by nothing)
and served every route to anyone: task submission, other people's results,
the dead letters and their retry. Accounts are platform users now, the
account endpoints are ``mount_account_routes``, submitting and inspecting
tasks takes a signed-in account (each task enqueued under it, so the per-owner
limit binds a person), and operating the queue is staff-only.

Proves: no service user table and no password column outside
``hyper_users``; a registered account is an argon2id ``hyper_users`` row that
can submit work; an anonymous caller is refused; a plain session is refused
the operator routes with 403 while staff reads them; a wrong current password
is a 400 naming the field; and then the full background task system:
- Task submission via API (.delay() behind the scenes)
- Task status polling
- Task result retrieval (blocking wait)
- Priority ordering (CRITICAL > HIGH > NORMAL > LOW)
- Retry with exponential backoff
- Dead letters for permanently failed tasks
- Task cancellation
- TaskGroup batch execution
- Synchronous compute tasks
- Queue stats monitoring
- Scheduled tasks listing
- Task execution log
"""

import asyncio
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_get,
)

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.tasks import TaskPriority
from hyperdjango.testkit import hyper_setup, isolated_database_url
from hyperdjango.testkit.reads import JSONObject, field, nullable, obj, objs, strs

DB_URL = isolated_database_url()
NEW_PASSWORD = "quartz-meadow-lantern-83"

#: The integers a log's priority column holds: the members' own values (the
#: job engine's scale, TaskPriority.NORMAL = 100).
_PRIORITY_VALUES: frozenset[int] = frozenset(member.value for member in TaskPriority)
#: The hidden field an admin form carries its own CSRF token in.
_ADMIN_CSRF_FIELD = re.compile(r'name="_csrf_token" value="([^"]*)"')

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name, response, expected_status=200):
    global PASS, FAIL
    if response.status == expected_status:
        PASS += 1
        print(f"  PASS  {name} ({response.status})")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected_status}, got {response.status}"
    print(msg)
    ERRORS.append(msg)
    if response.body:
        print(f"        body: {response.body[:300]}")
    return False


def check_true(name, condition):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: condition was False"
    print(msg)
    ERRORS.append(msg)
    return False


def check_val(name, actual, expected):
    global PASS, FAIL
    if actual == expected:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}: expected {expected!r}, got {actual!r}"
    print(msg)
    ERRORS.append(msg)
    return False


def wait_for_task(
    session: Session, task_id: str, timeout: float = 10.0
) -> JSONObject | None:
    """Poll a task until a terminal state or the timeout. Every task
    answer carries ``state``; one without it raises naming the field."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = session.get(f"/api/tasks/{task_id}")
        if r.status == 200:
            data = r.expect(200)
            if field(data, "state", str) in (
                "finished",
                "dead_lettered",
                "refused",
                "cancelled",
            ):
                return data
        time.sleep(0.1)
    return None


def wait_for(pred, timeout: float = 10.0, interval: float = 0.05) -> bool:
    """Poll ``pred`` until true or the deadline — a condition wait, not a sleep.

    Asynchronous consequences (a task reaching a terminal state, a dead-letter
    row landing) must be WAITED for, never slept past: a fixed sleep is right
    only on an unloaded machine and turns into an intermittent failure on a busy
    one. The bound is a generous ceiling; the poll returns the moment the
    condition holds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the schema the service was set up in actually holds."""

    service_tables: tuple[str, ...]
    password_tables: tuple[str, ...]


async def _read_catalog() -> Catalog:
    db = Database(DB_URL)
    await db.connect()
    try:
        tables = await db.query(
            "SELECT c.relname AS name FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') "
            "AND c.relname LIKE 'tq%' ORDER BY 1"
        )
        password_tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
    finally:
        await db.disconnect()
    return Catalog(
        service_tables=tuple(row["name"] for row in tables),
        password_tables=tuple(row["name"] for row in password_tables),
    )


async def _password_hash_of(username: str) -> str:
    db = Database(DB_URL)
    await db.connect()
    try:
        value = await db.query_val(
            "SELECT password_hash FROM hyper_users WHERE username = $1", username
        )
    finally:
        await db.disconnect()
    return "" if value is None else str(value)


def _session(base: str) -> Session:
    """A session holding the CSRF cookie its unsafe requests echo."""
    session = Session(base)
    session.get("/health")
    return session


def _signed_in(base: str, username: str, password: str) -> Session:
    session = _session(base)
    r = session.post("/auth/login", body={"username": username, "password": password})
    check(f"{username} logs in", r, 200)
    return session


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("Task Queue E2E Tests")
    print("=" * 60)

    port = TEST_PORTS["task_queue"]

    # Setup tables + seed
    hyper_setup("services.task_queue.app:app", seed="services.task_queue.seed:run")

    # ── One identity authority ──────────────────────────────
    catalog = asyncio.run(_read_catalog())
    check_val(
        "only the service's own task log table",
        catalog.service_tables,
        ("tq_task_log",),
    )
    check_val(
        "no password column outside hyper_users",
        catalog.password_tables,
        ("hyper_users",),
    )

    with AppRunner(
        "services.task_queue.app:app",
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        print(f"\nServer running at {base}\n")

        # ── Accounts ────────────────────────────────────────────
        print("--- Accounts ---")
        anon = _session(base)
        r = anon.post("/api/tasks/compute", body={"n": 10})
        check("anonymous task submission refused", r, 401)
        name = f"worker_{int(time.time()) % 100000}"
        user = _session(base)
        r = user.post(
            "/auth/register", body={"username": name, "password": SEED_PASSWORD}
        )
        check("register 201 (signed in)", r, 201)
        check_true(
            "the account is an argon2id hyper_users row",
            asyncio.run(_password_hash_of(name)).startswith("$argon2id$"),
        )
        r = user.post(
            "/auth/password",
            body={"current_password": "not-the-password", "new_password": NEW_PASSWORD},
        )
        check("wrong current password → 400", r, 400)
        check_true(
            "the refusal names current_password",
            r.status == 400 and len(strs(r.object(), "errors.current_password")) > 0,
        )
        r = user.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": NEW_PASSWORD},
        )
        check("right current password → 200", r, 200)
        _signed_in(base, name, NEW_PASSWORD)
        r = user.get("/api/queue/dead-letters")
        check("plain session: operator route 403", r, 403)
        admin = _signed_in(base, "admin", ADMIN_PASSWORD)
        alice = _signed_in(base, "alice", SEED_PASSWORD)

        # ── Health ──────────────────────────────────────────────
        print("--- Health ---")
        r = http_get(f"{base}/health")
        check("health endpoint", r, 200)
        if r.status == 200:
            check_val("health status ok", r.field("status", str), "ok")

        # ── OpenAPI ─────────────────────────────────────────────
        print("\n--- OpenAPI ---")
        r = http_get(f"{base}/docs")
        check("swagger UI", r, 200)
        r = http_get(f"{base}/openapi.json")
        check("openapi spec", r, 200)

        # ── Task: Send Email ────────────────────────────────────
        print("\n--- Task: Send Email ---")
        r = user.post(
            f"/api/tasks/send-email",
            body={
                "to": "user@example.com",
                "subject": "Test Email",
                "body": "Hello from task queue!",
            },
        )
        check("submit email task", r, 202)
        email_task_id = None
        if r.status == 202:
            data = r.expect(202)
            email_task_id = field(data, "task_id", str)
            check_true("has task_id", email_task_id != "")
            check_val("task type", field(data, "task", str), "send_email")

        # Wait for completion
        if email_task_id:
            result = wait_for_task(user, email_task_id)
            check_true("email task completed", result is not None)
            if result:
                check_val("email task state", field(result, "state", str), "finished")
                check_true("has duration_ms", field(result, "duration_ms", float) >= 0)
                # started_at / finished_at are instants (ISO 8601, aware), like
                # every *_at the service serves -- not monotonic readings a
                # client would render as 1970.
                started = datetime.fromisoformat(field(result, "started_at", str))
                finished = datetime.fromisoformat(field(result, "finished_at", str))
                check_true(
                    "started_at/finished_at are wall instants within a day of now",
                    started.tzinfo is not None
                    and abs(utc_now() - started) < timedelta(days=1)
                    and started <= finished,
                )

        # Get result via blocking endpoint
        if email_task_id:
            r = user.get(f"/api/tasks/{email_task_id}/result")
            check("get email result", r, 200)
            if r.status == 200:
                check_true(
                    "result contains 'Email sent'",
                    "Email sent" in r.field("result", str),
                )

        # ── Task: Process Data (High Priority) ──────────────────
        print("\n--- Task: Process Data (High Priority) ---")
        r = user.post(
            f"/api/tasks/process-data",
            body={
                "dataset": "users_2026",
                "operation": "aggregate",
            },
        )
        check("submit data task", r, 202)
        data_task_id = None
        if r.status == 202:
            data = r.expect(202)
            data_task_id = field(data, "task_id", str)
            check_val("priority", field(data, "priority", str), "high")

        if data_task_id:
            result = wait_for_task(user, data_task_id)
            check_true("data task completed", result is not None)
            if result:
                check_val("data task state", field(result, "state", str), "finished")

            r = user.get(f"/api/tasks/{data_task_id}/result")
            check("get data result", r, 200)
            if r.status == 200:
                res = obj(r.expect(200), "result")
                check_val("result dataset", field(res, "dataset", str), "users_2026")
                check_true("result has checksum", field(res, "checksum", str) != "")
                check_true(
                    "result has rows_processed", field(res, "rows_processed", int) > 0
                )

        # ── Task: Fetch URL (Success) ───────────────────────────
        print("\n--- Task: Fetch URL ---")
        r = user.post(
            f"/api/tasks/fetch-url",
            body={
                "url": "https://example.com/data",
            },
        )
        check("submit fetch task", r, 202)
        fetch_task_id = None
        if r.status == 202:
            fetch_task_id = r.field("task_id", str)

        if fetch_task_id:
            result = wait_for_task(user, fetch_task_id)
            check_true("fetch task completed", result is not None)
            if result:
                check_val("fetch task state", field(result, "state", str), "finished")

        # ── Task: Critical Alert ────────────────────────────────
        print("\n--- Task: Critical Alert ---")
        r = user.post(
            f"/api/tasks/alert",
            body={
                "message": "Server overload detected",
                "severity": "critical",
            },
        )
        check("submit alert task", r, 202)
        alert_task_id = None
        if r.status == 202:
            data = r.expect(202)
            alert_task_id = field(data, "task_id", str)
            check_val("alert priority", field(data, "priority", str), "critical")

        if alert_task_id:
            result = wait_for_task(user, alert_task_id)
            check_true("alert task completed", result is not None)
            if result:
                check_val("alert state", field(result, "state", str), "finished")

        # ── Task: Sync Compute ──────────────────────────────────
        print("\n--- Task: Sync Compute ---")
        r = user.post(f"/api/tasks/compute", body={"n": 100})
        check("submit compute task", r, 202)
        compute_id = None
        if r.status == 202:
            compute_id = r.field("task_id", str)

        if compute_id:
            result = wait_for_task(user, compute_id)
            check_true("compute task completed", result is not None)
            if result:
                check_val("compute state", field(result, "state", str), "finished")

            r = user.get(f"/api/tasks/{compute_id}/result")
            check("get compute result", r, 200)
            if r.status == 200:
                check_val("sum(0..100)", r.field("result.sum", int), 4950)

        # ── Task: Batch (TaskGroup) ─────────────────────────────
        print("\n--- Task: Batch (TaskGroup) ---")
        r = user.post(
            f"/api/tasks/batch",
            body={
                "items": ["dataset_a", "dataset_b", "dataset_c"],
            },
        )
        check("submit batch (group.run waits for all)", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_val("group size", field(data, "group_size", int), 3)
            results = objs(data, "results")
            check_true("has results", len(results) == 3)
            check_true(
                "all batch succeeded",
                len(results) == 3
                and all(field(item, "state", str) == "finished" for item in results),
            )

        # ── Task: Fail → Dead letters ──────────────────────
        print("\n--- Task: Fail → Dead letters ---")
        r = user.post(f"/api/tasks/fail", body={"message": "test dead letters"})
        check("submit failing task", r, 202)
        fail_task_id = None
        if r.status == 202:
            fail_task_id = r.field("task_id", str)

        # Wait for it to fail
        if fail_task_id:
            result = wait_for_task(user, fail_task_id, timeout=5.0)
            check_true("failing task finished", result is not None)
            if result:
                check_val("fail state", field(result, "state", str), "dead_lettered")

        # Check the dead letters. The dead-letter append happens after the task's
        # terminal transition, so wait for the endpoint that reports it instead
        # of sleeping a guess at how long that takes.
        wait_for(
            lambda: (
                field(admin.get("/api/queue/dead-letters").expect(200), "count", int)
                > 0
            )
        )
        r = admin.get("/api/queue/dead-letters")
        check("dead letters endpoint", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("has dead letters", field(data, "count", int) > 0)
            letters = objs(data, "results")
            failed = [
                letter for letter in letters if field(letter, "id", str) == fail_task_id
            ]
            check_val("the failed task is a dead letter", len(failed), 1)
            if failed:
                check_true(
                    "dead letter has error",
                    "test dead letters" in field(failed[0], "last_error", str),
                )
                check_val(
                    "dead letter has func_name",
                    field(failed[0], "func_name", str),
                    "always_fails",
                )

        # ── Task: Cancellation ──────────────────────────────────
        print("\n--- Task: Cancellation ---")
        # Submit multiple tasks quickly and try to cancel one
        r = user.post(
            f"/api/tasks/send-email",
            body={
                "to": "cancel@test.com",
                "subject": "Will be cancelled",
                "body": "This task may be cancelled",
            },
        )
        cancel_task_id = None
        if r.status == 202:
            cancel_task_id = r.field("task_id", str)

        if cancel_task_id:
            r = user.post(f"/api/tasks/{cancel_task_id}/cancel")
            check("cancel task endpoint", r, 200)
            if r.status == 200:
                # May or may not be cancelled (might have already started),
                # but the answer always says which, as a bool.
                cancelled = r.field("cancelled", bool)
                check_true(
                    "cancel response has cancelled field", cancelled in (True, False)
                )

        # ── Queue Stats ─────────────────────────────────────────
        print("\n--- Queue Stats ---")
        r = admin.get("/api/queue/stats")
        check("queue stats", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true("stats has workers", field(data, "workers", int) > 0)
            check_true(
                "stats has dead_lettered", field(data, "dead_lettered", int) >= 0
            )
            check_true("stats has queued", field(data, "queued", int) >= 0)
            check_true("stats has running", field(data, "running", int) >= 0)
            check_true("stats has dead_letters", field(data, "dead_letters", int) > 0)
            check_true("stats has scheduled", field(data, "scheduled", int) > 0)
            check_true(
                "stats has avg_execution_time_ms",
                field(data, "avg_execution_time_ms", float) >= 0,
            )
            check_true(
                "stats has tasks_per_second",
                field(data, "tasks_per_second", float) >= 0,
            )
            check_true("finished > 0", field(data, "finished", int) > 0)
            check_true("queue is running", field(data, "queue_running", bool))

        # ── Scheduled Tasks ─────────────────────────────────────
        print("\n--- Scheduled Tasks ---")
        r = admin.get("/api/schedule")
        check("schedule endpoint", r, 200)
        if r.status == 200:
            tasks = objs(r.expect(200), "scheduled_tasks")
            check_true("has scheduled tasks", len(tasks) > 0)
            # Each entry names its task; an interval entry its seconds, a
            # cron entry null there.
            intervals = {
                field(t, "task", str): nullable(t, "every_seconds", float)
                for t in tasks
            }
            check_true("scheduled task has name", "" not in intervals)
            check_true(
                "scheduled task has interval",
                any(value == 300.0 for value in intervals.values()),
            )

        # ── Task Log (DB persistence) ───────────────────────────
        print("\n--- Task Log ---")
        r = admin.get("/api/task-log")
        check("task log endpoint", r, 200)
        if r.status == 200:
            data = r.expect(200)
            logs = objs(data, "logs")
            check_true("has log entries", field(data, "total", int) > 0)
            check_val("total counts the listed entries", len(logs), data["total"])
            check_true(
                "log has task_name",
                len(logs) > 0 and all(field(e, "task_name", str) != "" for e in logs),
            )
            check_true(
                "log has state",
                len(logs) > 0 and all(field(e, "state", str) != "" for e in logs),
            )
            check_true(
                "log priority reads back as its member's value",
                len(logs) > 0
                and all(field(e, "priority", int) in _PRIORITY_VALUES for e in logs),
            )
            # The log keeps a task's arguments and result as documents, not
            # as a rendering of them.
            written = {"dataset": "users_2026", "operation": "aggregate"}
            data_logs = [
                e
                for e in logs
                if field(e, "task_name", str) == "process_data"
                and obj(e, "input_data") == written
            ]
            check_true(
                "the data task's arguments read back as the document written",
                len(data_logs) == 1,
            )
            if data_logs:
                result_data = obj(data_logs[0], "result_data")
                check_true(
                    "its result reads back as the dict the task returned",
                    field(result_data, "dataset", str) == "users_2026"
                    and field(result_data, "rows_processed", int) == 1000,
                )

        # ── Validation ──────────────────────────────────────────
        print("\n--- Validation ---")
        r = user.post(f"/api/tasks/send-email", body={})
        check("email without required fields → 400", r, 400)

        r = user.post(f"/api/tasks/process-data", body={})
        check("process-data without dataset → 400", r, 400)

        r = user.post(f"/api/tasks/fetch-url", body={})
        check("fetch-url without url → 400", r, 400)

        r = user.post(f"/api/tasks/alert", body={})
        check("alert without message → 400", r, 400)

        r = user.post(f"/api/tasks/batch", body={})
        check("batch without items → 400", r, 400)

        r = user.post(f"/api/tasks/compute", body={"n": 100_000_000})
        check("compute with n too large → 400", r, 400)

        # ── Task Timeout ───────────────────────────────────────
        print("\n--- Task Timeout ---")
        # Fast task (1s sleep, 2s timeout) should succeed
        r = user.post(f"/api/tasks/slow", body={"seconds": 0})
        check("submit fast slow_task", r, 202)
        if r.status == 202:
            tid = r.json["task_id"]
            # Wait for the terminal transition itself, not a guess at its cost.
            wait_for_task(user, tid, timeout=15.0)
            r = user.get(f"/api/tasks/{tid}")
            check("fast task completed", r, 200)
            if r.status == 200:
                check_val("fast task finished", r.field("state", str), "finished")

        # Slow task (5s sleep, 2s timeout) should fail with timeout
        r = user.post(f"/api/tasks/slow", body={"seconds": 5})
        check("submit slow slow_task", r, 202)
        if r.status == 202:
            tid = r.json["task_id"]
            # The task's own 2s timeout drives it to `failed`; wait for that
            # terminal state rather than sleeping past the deadline and hoping.
            wait_for_task(user, tid, timeout=20.0)
            r = user.get(f"/api/tasks/{tid}")
            check("slow task timed out", r, 200)
            if r.status == 200:
                check_val(
                    "slow task dead-lettered", r.field("state", str), "dead_lettered"
                )
                err = r.field("error", str)
                check_true("timeout in error", "timed out" in err.lower())

        # ── Ownership ───────────────────────────────────────────
        # A task is its owner's and staff's. Another signed-in account is told
        # nothing about it — the same 404 as a task that does not exist — and
        # cannot cancel it.
        print("\n--- Ownership ---")
        r = user.post("/api/tasks/slow", body={"seconds": 1})
        check("owner submits a slow task", r, 202)
        owned_id = r.json["task_id"] if r.status == 202 else "missing"
        r = alice.get(f"/api/tasks/{owned_id}")
        check("another account: status → 404", r, 404)
        r = alice.get(f"/api/tasks/{owned_id}/result")
        check("another account: result → 404", r, 404)
        r = alice.post(f"/api/tasks/{owned_id}/cancel")
        check("another account: cancel → 404", r, 404)
        r = user.get(f"/api/tasks/{owned_id}")
        check("owner sees their task", r, 200)
        if r.status == 200:
            check_true(
                "the refused cancel left it uncancelled",
                r.field("state", str) != "cancelled",
            )
            check_val("status names the task", r.field("task", str), "slow_task")
        r = admin.get(f"/api/tasks/{owned_id}")
        check("staff sees any task", r, 200)

        # ── Unknown Task ────────────────────────────────────────
        print("\n--- Edge Cases ---")
        r = user.get(f"/api/tasks/nonexistent-id-12345")
        check("unknown task status → 404", r, 404)

        r = user.get(f"/api/tasks/nonexistent-id-12345/result")
        check("unknown task result → 404", r, 404)

        r = user.post(f"/api/tasks/nonexistent-id-12345/cancel")
        check("cancel unknown task → 404", r, 404)

        # ── User Limits Endpoint ─────────────────────────────────
        print("\n--- User Limits + Circuit Breakers ---")
        r = admin.get("/api/queue/owner-limits")
        check("owner-limits endpoint", r, 200)
        if r.status == 200:
            data = r.expect(200)
            limit = nullable(data, "max_pending_per_owner", int)
            check_true(
                "max_pending_per_owner is null (no limit) or a positive cap",
                limit is None or limit > 0,
            )
            users = obj(data, "owners")
            check_true(
                "has owners dict",
                all(field(users, u, int) >= 0 for u in users),
            )

        r = admin.get("/api/queue/circuit-breakers")
        check("circuit-breakers endpoint", r, 200)
        if r.status == 200:
            data = r.expect(200)
            check_true(
                "has failure_threshold", field(data, "failure_threshold", int) > 0
            )
            check_true(
                "has recovery_seconds", field(data, "recovery_seconds", float) > 0
            )
            breakers = obj(data, "breakers")
            check_true(
                "has breakers dict",
                all(field(breakers, f"{name}.state", str) != "" for name in breakers),
            )

        # ── OpenAPI ─────────────────────────────────────────────
        print("\n--- OpenAPI ---")
        r = http_get(f"{base}/openapi.json")
        check("openapi.json loads", r, 200)
        if r.status == 200:
            spec = r.expect(200)
            check_true("Has openapi version", field(spec, "openapi", str) != "")
            check_true("Has paths", len(obj(spec, "paths")) > 0)

        r = http_get(f"{base}/docs")
        check("Swagger UI loads", r, 200)

        # ── HyperAdmin ─────────────────────────────────────────
        print("\n--- HyperAdmin ---")
        r = http_get(f"{base}/admin/login/")
        check("admin login page", r, 200)
        check_true("admin login has form", "username" in r.body)

        r = http_get(f"{base}/admin/")
        check_true(
            "admin requires auth",
            r.status in (302, 303) or "login" in r.body.lower(),
        )

        # An admin write as a browser makes it: the form's own _csrf_token
        # field, the cookies, no script-added X-CSRFToken header. The admin
        # owns its CSRF (a token bound to its session); the stack's CSRF must
        # not judge that field by its own cookie and refuse every admin form.
        panel = Session(base)
        r = panel.post(
            "/admin/login/",
            body=f"username=admin&password={ADMIN_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        check_true("admin login", r.status in (302, 303))
        form = panel.get("/admin/tasklog/add/")
        token = _ADMIN_CSRF_FIELD.search(form.body)
        check_true(
            f"the admin add form a browser loads carries its _csrf_token "
            f"(status={form.status})",
            token is not None,
        )
        submitted = panel.submit_form(
            "/admin/tasklog/add/",
            {
                "_csrf_token": token.group(1) if token else "",
                "task_name": "admin-form-write",
                "task_id": "admin-form-write-1",
            },
        )
        check_true(
            f"a browser-shaped admin form write is not refused by the stack's "
            f"CSRF (status={submitted.status} body={submitted.body[:120]!r})",
            not (submitted.status == 403 and "CSRF token" in submitted.body),
        )
        forged = panel.submit_form(
            "/admin/tasklog/add/", {"task_name": "no-token", "task_id": "x"}
        )
        check_true(
            f"…and the admin's own CSRF still refuses a form without its token "
            f"(status={forged.status})",
            forged.status == 403,
        )

    # ── Summary ─────────────────────────────────────────────
    print("\n" + "=" * 60)
    print(f"Results: {PASS} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for err in ERRORS:
            print(f"  {err}")
    print("=" * 60)

    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
