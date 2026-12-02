# Task Queue

Background task system showcasing @app.task, priority levels, retry with exponential backoff, dead letters, TaskGroup, and cron scheduling.

## Quick Start

```bash
uv run hyper service run task_queue     # setup + seed + serve on the registry port
```

Seeded accounts are platform users: `admin` (staff — operates the queue;
password from `HYPER_ADMIN_PASSWORD`) and `alice` (submits tasks; password
from `seed_password`, logged when unset). `POST /auth/register` creates more.

## Features

- `@app.task` decorator for async and sync background tasks
- `.delay()` for background enqueue returning a TaskHandle
- Four priority levels: LOW, NORMAL, HIGH, CRITICAL
- Retry with exponential backoff + jitter, conditional on exception type
- Dead letters for permanently failed tasks with retry capability
- Task lifecycle hooks: on_success, on_failure, on_retry
- TaskGroup for parallel execution with wait-for-all
- TaskScheduler with interval-based and cron expression scheduling
- Task cancellation
- Queue statistics and monitoring API
- Per-owner pending task limits (configurable via `TASK_MAX_PENDING_PER_OWNER`)
- Circuit breaker per task type (auto-opens after configurable failure threshold)
- Persistent task execution log in database
- OpenAPI docs at `/docs`

## Platform Features Demonstrated

- **@app.task** decorator with priority, retry, and lifecycle hooks
- **.delay()** returning TaskHandle with task_id, state, result, cancel
- **TaskPriority** levels (LOW, NORMAL, HIGH, CRITICAL) on the job engine's
  priority scale (NORMAL = 100, a job's default)
- **Retry** with max_attempts, retry_delay_seconds, retry_backoff,
  max_retry_delay_seconds, retry_on exception types: the job engine's options,
  defaults (10 attempts, capped exponential delay) and refusals; the
  dead-letter and timeout showcases state `max_attempts=1`
- **Dead letters** with peek and retry operations
- **TaskGroup** for parallel task execution
- **TaskScheduler** with interval and cron scheduling
- **Per-owner limits** via `owner=` on `.delay()` with `TaskOwnerLimitExceeded`
- **Circuit breaker** per function name: CLOSED -> OPEN -> HALF_OPEN state machine
- **mount_docs()** for OpenAPI generation, request bodies declared by type
  (validated before the handler runs; a refusal is the unified 400)
- **Platform accounts** (`hyper_users`) with `mount_account_routes`: register,
  login (shared lockout, security log), logout, password change
  (`change_password(current_password=)`). There is no service user table.
- **RBAC**: `@guard(Require.authenticated())` on submission and inspection,
  `@guard(Require.staff())` on every queue-operation route, read from the
  session's groups; each task is enqueued under the caller's account id
- **CSRFMiddleware** on the cookie-authenticated API

## API Endpoints

Accounts:

```
POST /auth/register                 Create an account (signed in)
POST /auth/login                    Log in (session cookie)
POST /auth/logout                   Log out
POST /auth/password                 Change own password
```

Task submission (signed in; all return 202 Accepted with task_id):

```
POST /api/tasks/send-email          Enqueue email task (lifecycle hooks demo)
POST /api/tasks/process-data        Enqueue high-priority data processing
POST /api/tasks/fetch-url           Enqueue URL fetch (retries on ConnectionError)
POST /api/tasks/alert               Enqueue critical-priority alert
POST /api/tasks/batch               Parallel TaskGroup execution
POST /api/tasks/fail                Always-failing task (dead-letter demo)
POST /api/tasks/compute             Synchronous compute task
```

Task status and results (signed in; a task is its submitter's and staff's —
anyone else gets 404, the same as for a task that does not exist):

```
GET  /api/tasks/{task_id}           Check task state and attempts
GET  /api/tasks/{task_id}/result    Get result (waits up to 10s)
POST /api/tasks/{task_id}/cancel    Cancel a pending task
```

Queue monitoring (staff):

```
GET  /api/queue/stats                       Queue statistics (pending, running, processed, failed)
GET  /api/queue/dead-letters                View dead letters
POST /api/queue/dead-letters/{id}/retry     Retry a dead letter
GET  /api/queue/owner-limits                 Per-owner pending task counts
GET  /api/queue/circuit-breakers            Circuit breaker status per task type
GET  /api/schedule                          List scheduled tasks
GET  /api/task-log                          Persistent task execution log
```

## HyperAdmin Panel

Admin panel at `/admin/` with the platform's user / group / permission
screens and the TaskLog model:

- Search by task_name/task_id
- Filter by state and priority
- Ordered by most recent

## Project Structure

```
task_queue/
    app.py          Task definitions, scheduler, submission and monitoring API, admin
    seed.py         admin (staff) + alice platform users
    templates/      (reserved for future dashboard UI)
```
