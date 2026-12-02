# Tasks -- In-Process Background Task Queue

In-process background task queue using Python's free-threading (3.15t). No external dependencies. Priority queue, result tracking, retry with exponential backoff, timer-based scheduling (cron evaluated by the platform's cron, `hyperdjango.jobs.cron`, on the platform clock), dead letters, task groups, lifecycle hooks, per-owner pending limits, and circuit breakers.

**WARNING: This task system is NOT persistent.** All pending tasks, results, schedules, and dead letters exist only in memory. If the process restarts, crashes, or is killed -- everything is lost. Do NOT use this for tasks that must reliably execute (billing, critical notifications, scheduled reports).

**Use this for:** Fire-and-forget side effects (send email after signup, resize image, push webhook), short-lived retryable operations (API calls with retry), and periodic housekeeping within a running process (clear expired sessions, flush metrics).

**Do NOT use this for:** Nightly reports, billing cycles, scheduled jobs that must survive deploys/restarts, distributed task processing across multiple workers, or anything where a missed execution has business consequences.

## Which background tool

| You need | Use | Survives a restart | Runs once across N processes |
| -------- | --- | ------------------ | ---------------------------- |
| A fire-and-forget side effect of a request (send a welcome email, resize an image) | `@app.task` / `task.delay()` (this page) | no | n/a — runs in the process that enqueued it |
| Work that must happen: billing, notifications, anything a lost task costs you | `JobQueue.enqueue` ([Jobs](jobs.md)) — the row rides the request's transaction | yes | yes |
| A recurring job (nightly report, hourly rollup) | `JobQueue.schedule(fn, cron=...)` / `every_seconds=` ([Jobs](jobs.md)) | yes | yes — one fire per tick across the fleet |
| Something due at a time tied to a row (an SLA breach, a trial expiry, an escalation step) | `hyperdjango.deadlines.schedule(...)` ([Deadlines](deadlines.md)) | yes | yes — claimed `FOR UPDATE SKIP LOCKED` |
| Process-local housekeeping that SHOULD run in every process (flush this process's buffer, refresh its cache) | `JobQueue.on_idle(name, fn, every_seconds=)` on an idle job worker ([Jobs](jobs.md#recurring-work)), or `TaskScheduler(per_process=True)` (this page) | no | no — by design, once per process |
| An HTTP call to another system with retries and a dead-letter list | outbound calls, messaging, webhooks on a `JobQueue` ([Jobs](jobs.md#platform-subsystems-on-a-queue), [Messaging](messaging.md), [Webhooks](webhooks.md)) | yes | yes |

**For durable, multi-process work** use the job engine (`JobQueue`, see [Jobs](jobs.md)): jobs, retries, dead letters and schedules kept in PostgreSQL rows every process shares. With `PROCESS_COUNT` above 1, `hyper doctor` FAILs the in-process queue and scheduler unless they are declared `per_process=True`.

```
Request --> Handler --> task.delay() --> Response (immediate)
                            |
                            +--> Worker Thread --> Execute Task
                                     |
                                     +--> on_success / on_failure / on_retry hooks
                                     +--> Dead letters (on permanent failure)
```

```python
from hyperdjango import HyperApp

app = HyperApp()


@app.task
async def send_email(to, subject, body):
    await email_service.send(to, subject, body)


# Call directly (synchronous):
send_email("user@example.com", "Hello", "Body")

# Enqueue for background execution:
handle = send_email.delay("user@example.com", "Hello", "Body")
handle.state()  # TaskState.QUEUED / RUNNING / FINISHED / DEAD_LETTERED
handle.result()  # blocks until done, returns result
```

---

## @task Decorator

The `@task` decorator wraps a function so it can be called normally (synchronous) or enqueued for background execution via `.delay()`. Both async and sync functions are supported.

### Basic Usage

```python
from hyperdjango.tasks import task


@task
async def process_order(order_id):
    order = await db.query_one("SELECT * FROM orders WHERE id = $1", order_id)
    await charge_payment(order)
    await send_confirmation(order)
    return order_id


# Synchronous call (blocks until done):
result = process_order(42)

# Background call (returns immediately):
handle = process_order.delay(42)
```

Sync functions work the same way:

```python
@task
def generate_report(report_id):
    data = compute_report(report_id)
    save_report(report_id, data)
    return report_id
```

### With Options

```python
from hyperdjango.tasks import task, TaskPriority


@task(
    priority=TaskPriority.HIGH,
    max_attempts=4,
    retry_delay_seconds=1.0,
    retry_backoff=2.0,
    retry_on=(ConnectionError, TimeoutError),
    on_success=lambda result: print(f"Done: {result}"),
    on_failure=lambda exc: alert_team(str(exc)),
    on_retry=lambda exc, attempt: print(f"Retry {attempt}: {exc}"),
)
async def fetch_external_data(url):
    async with httpx.AsyncClient() as client:
        resp = await client.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json()
```

### Custom Task Queue

```python
from hyperdjango.tasks import task, TaskQueue

my_queue = TaskQueue(workers=8, max_queue_size=50000)


@task(queue=my_queue)
async def heavy_task(data): ...
```

---

## Task Priority Levels

Tasks are processed in priority order. A **lower** number is dequeued first --
the platform's one direction, and the job engine's scale: `NORMAL` is a job's
default priority (`hyperdjango.jobs.enqueue_rules.DEFAULT_PRIORITY`), so a
task's priority ported to a job means the same urgency. A priority is refused
above the job engine's default worker ceiling, as a job's is.

| Priority                | Value | Use Case                              |
| ----------------------- | ----- | ------------------------------------- |
| `TaskPriority.CRITICAL` | 0     | Payment processing, security alerts   |
| `TaskPriority.HIGH`     | 50    | User-triggered actions, notifications |
| `TaskPriority.NORMAL`   | 100   | Default -- most tasks                 |
| `TaskPriority.LOW`      | 500   | Batch jobs, cleanup, reports          |

```python
from hyperdjango.tasks import task, TaskPriority


@task(priority=TaskPriority.CRITICAL)
async def process_payment(payment_id): ...


@task(priority=TaskPriority.LOW)
async def generate_daily_report(): ...
```

---

## TaskHandle -- Tracking Results

`.delay()` returns a `TaskHandle` for monitoring the task.

### `handle.state()`

Returns the current `TaskState`:

| State           | Description                                                                 |
| --------------- | --------------------------------------------------------------------------- |
| `QUEUED`        | Waiting for a worker (or for the COMMIT of the transaction it rides)        |
| `RUNNING`       | Currently executing                                                         |
| `RETRYING`      | An attempt failed; waiting out the backoff before the next one             |
| `FINISHED`      | Returned without raising (terminal)                                         |
| `DEAD_LETTERED` | Out of attempts; held in the queue's dead letters for a replay (terminal)   |
| `REFUSED`       | Never queued: an open circuit, the owner's limit, a full queue (terminal)   |
| `CANCELLED`     | Cancelled before it ran (terminal)                                          |

The values are the platform's one lifecycle vocabulary: a job
(`hyperdjango.jobs`, `JobState`) is `queued`, `claimed`, `running`,
`waiting`, `finished`, `dead_lettered` or `cancelled`, the shared ones in the
same words. A job has two states a task does not: `claimed` (a worker has
taken the row and not yet started it — a crash there spends no attempt) and
`waiting` (parked until the job or group it waits for finishes —
`waitfor_job` / `waitfor_group` — holding no worker). `RETRYING` and `REFUSED` have no job state (a
job waiting out a backoff is `queued` with a later `run_at`; a refused job
enqueue writes no row).

```python
handle = send_email.delay("user@example.com", "Hello", "Body")
print(handle.state())  # TaskState.QUEUED
```

### `handle.result(timeout=None)`

Block until the task completes and return its result. Raises `RuntimeError` if the task was dead-lettered, refused or cancelled. Raises `TimeoutError` if the timeout expires.

```python
handle = process_order.delay(42)
result = handle.result(timeout=30.0)  # blocks up to 30 seconds
print(result)  # 42 (the return value)
```

### `handle.cancel()`

Cancel the task if it is still pending. Returns `True` if successfully cancelled.

```python
handle = slow_task.delay()
cancelled = handle.cancel()  # True if it hadn't started yet
```

### `handle.is_done()`

Non-blocking check whether the task is terminal (finished, dead-lettered, refused, or cancelled).

```python
if handle.is_done():
    print("Task completed")
```

### Looking a task up by id — and whose it is

A request that names a task by id has no handle, so the queue answers for it.
`default_task_queue()` is the queue `@app.task` / `@task` enqueue on.

```python
from hyperdjango.tasks import TaskAccessRefused, TaskNotFound, default_task_queue

tasks = default_task_queue()

info = tasks.get(task_id)  # TaskInfo, or None if the queue does not know it
if info is None or not info.visible_to(request.user):
    return Response.error(404, "Task not found")  # another account's task: say nothing
info.name, info.state, info.owner, info.attempts  # result/error once finished

done = tasks.wait(task_id, timeout=10.0)  # the finished TaskInfo (failed ones too)
tasks.cancel(task_id, by=request.user)  # owner or staff; else TaskAccessRefused
tasks.pending_by_owner()  # {"7": 2, ...}
tasks.max_pending_per_owner, tasks.circuit_policy
```

A task belongs to the `owner` it was enqueued with (`.delay(..., owner=str(user.id))`)
and to staff: `TaskInfo.visible_to(caller)` is True for exactly those. A task
enqueued with no `owner` is staff's alone. Every `*_at` is an instant: an aware
UTC `datetime` read off the platform clock (`hyperdjango.clock.utc_now`), as on
`TaskResult`, `DeadLetter` and `CircuitBreakerState.opened_at` — what a client
renders as a time. Durations the queue measures stay on the monotonic clock
(`*_monotonic`) and are never served as instants.

---

## Retry with Exponential Backoff

A task's options are the job engine's, with the same meanings, defaults and
refusals (`hyperdjango.jobs.enqueue_rules` and
`hyperdjango.jobs.retry_strategies`): unsaid, a task gets the job engine's
retry budget and its exponential delay, and is idempotent.

| Option                    | Default                            | Meaning                                                                                  |
| ------------------------- | ---------------------------------- | ---------------------------------------------------------------------------------------- |
| `priority`                | `TaskPriority.NORMAL` (100)        | dequeue order: LOWER first                                                               |
| `max_attempts`            | 10                                 | every run, the first included; 0 and 1 never retry                                       |
| `retry_delay_seconds`     | 1.0                                | the first retry's wait (fractional seconds)                                              |
| `retry_backoff`           | 2.0                                | each retry waits this many times the one before (at least 1)                             |
| `max_retry_delay_seconds` | 3600.0                             | the cap on any one retry's wait                                                          |
| `timeout_seconds`         | none                               | one attempt's deadline (fractional seconds above 0)                                      |
| `idempotent`              | True                               | running it twice is harmless: an abandoned timed task may be retried beside itself      |

A policy the job engine would refuse for a job is refused here, by name, when
the task is declared (`@task`) or enqueued: a negative, NaN or infinite delay,
a backoff below 1, a budget outside 0..100000, a timeout that is not a finite
number above 0, a priority above the default worker ceiling. A task whose
single attempt is what it means says `max_attempts=1`.

```python
@task(
    max_attempts=6,  # the first run and up to 5 retries
    retry_delay_seconds=1.0,  # initial delay: 1 second
    retry_backoff=2.0,  # multiply delay by 2 each attempt
    retry_on=(ConnectionError, TimeoutError),  # only retry these exceptions
)
async def call_external_api(endpoint): ...
```

Retry n waits `retry_delay_seconds * retry_backoff ** (n - 1)`, capped at
`max_retry_delay_seconds`, plus jitter -- the job engine's calculator
(`retry_strategies.calculate_retry_delay`). Retry timing with the above
settings:

| Retry | Delay (base) | With Jitter (approx) |
| ----- | ------------ | -------------------- |
| 1     | 1.0s         | 1.0 - 1.1s           |
| 2     | 2.0s         | 2.0 - 2.2s           |
| 3     | 4.0s         | 4.0 - 4.4s           |
| 4     | 8.0s         | 8.0 - 8.8s           |
| 5     | 16.0s        | 16.0 - 17.6s         |

Jitter is random between 0 and 10% of the delay, at most 5 seconds, preventing
a thundering herd on retries; the delay with its jitter never passes the cap.

If `retry_on` is `None` (default), all exceptions trigger a retry. Set it to a tuple of specific exception types to only retry those.

After all retries are exhausted, the task becomes a dead letter.

---

## Task Scheduling

Schedule tasks using `TaskScheduler`: one timer thread that sleeps until the next due instant, each instant computed by the job engine's schedule timing (`hyperdjango.jobs.timing.ScheduleTiming` — the platform's cron, and epoch-anchored intervals) and read off the platform clock. No poll loops.

```python
class TaskScheduler:
    def __init__(
        self,
        task_queue: TaskQueue | None = None,
        *,
        per_process: bool = False,
    )
```

If `task_queue` is `None`, the global default queue is used.

**Several processes:** every process that builds the scheduler runs every
schedule. Work that should happen once across the fleet (a [retention sweep](retention.md), a
billing pass) is a schedule on a job queue instead — `queue.schedule(fn,
every_seconds=3600)`, docs/jobs.md. Work on state each process owns (its routing
board, its gauges, its write buffer) is the in-process scheduler's, and says
so: `per_process=True` on the scheduler and on the queue it runs on, so the
doctor's `config/process_local_authorities` knows N processes are correct.
The flag is recorded as itself (`queue.per_process`); `is_process_shared`
stays False, because it says where the state lives — this process — and the
doctor reads the two facts apart:

```python
queue = TaskQueue(workers=1, per_process=True)
scheduler = TaskScheduler(queue, per_process=True)
scheduler.add(task(refresh_board, queue=queue), every_seconds=15, max_active_runs=1)
```

A schedule's identity on its scheduler is its `name=` (default: the task's
module and qualified name plus its timing); a duplicate is refused.

### Timing Methods

The `add()` method accepts exactly one timing parameter:

| Parameter  | Type            | Description                                              |
| ---------- | --------------- | -------------------------------------------------------- |
| `every_seconds` | `float`    | Seconds between executions, on epoch-anchored ticks (`3600` fires on the hour) |
| `daily`    | `datetime.time` | Run at this time every day                               |
| `hourly`   | `datetime.time` | Run at this minute:second every hour                     |
| `weekly`   | `WeeklyAt`      | Run on a weekday at a UTC time (`WeeklyAt(Weekday.MONDAY, time(hour=9))`) |
| `minutely` | `datetime.time` | Run at this second every minute                          |
| `cron`     | `str`           | Cron expression, evaluated by the platform's cron in UTC |

An `every_seconds` interval ticks where the job engine's does: at `epoch + k *
every_seconds`, the first tick after `add()` -- not `every_seconds` after the
`add()` -- so two processes that add the same schedule fire on the same
instants, and `every_seconds=86400` fires at UTC midnight.

Every timing but `every_seconds` is a cron expression: `daily`, `hourly`,
`weekly` and `minutely` compile to one (`daily=time(4, 30)` is `30 4 * * *`),
and `entries()` lists it. All of them are evaluated by `hyperdjango.jobs.cron`
— the evaluator a job queue's `schedule(cron=...)` uses — so one expression
fires at the same instants in both schedulers. Due times are read off the
platform clock (`hyperdjango.clock.utc_now`), so a test that moves it with
`testkit.clock.shifted_wall_clock` reaches the next tick and `run_due()` fires
it; `next_run_at(schedule_id)` says when a schedule fires next.

### Interval Scheduling

```python
from hyperdjango.tasks import TaskScheduler, task

scheduler = TaskScheduler()


@task
async def cleanup_expired_sessions():
    await db.execute("DELETE FROM sessions WHERE expires_at < NOW()")


# Run every 5 minutes (300 seconds)
schedule_id = scheduler.add(cleanup_expired_sessions, every_seconds=300.0)

scheduler.start()  # starts the scheduler background thread
```

### Daily / Hourly / Weekly Scheduling

```python
from datetime import time
from hyperdjango.civil import Weekday
from hyperdjango.tasks import TaskScheduler, WeeklyAt, task

scheduler = TaskScheduler()


@task
async def send_daily_digest():
    users = await db.query("SELECT * FROM users WHERE digest_enabled = true")
    for user in users:
        await send_digest_email(user)


# Every day at 8:00 AM
scheduler.add(send_daily_digest, daily=time(hour=8))

# Every hour at :30
scheduler.add(check_health, hourly=time(minute=30))

# Every Monday at 9:30 AM
scheduler.add(
    generate_weekly_report, weekly=WeeklyAt(Weekday.MONDAY, time(hour=9, minute=30))
)

# Every Friday at 6 PM
scheduler.add(send_weekly_summary, weekly=WeeklyAt(Weekday.FRIDAY, time(hour=18)))
```

Weekday triggers available: `Monday`, `Tuesday`, `Wednesday`, `Thursday`, `Friday`, `Saturday`, `Sunday` — all re-exported from `hyperdjango.tasks`.

**Schedule times are UTC**, on every host: a naive `time` means UTC, an aware
UTC time is accepted, and a time in any other zone — or a fraction of a
second — is refused at `add()`. Every schedule is evaluated in UTC, so a tick
names the same instant whichever host fired it. A schedule that must follow a
local wall clock across daylight saving belongs on a job queue
(`JobQueue.schedule(cron=..., timezone=...)`), whose cron is the same one.

### Cron Scheduling

A cron expression means what the platform's cron (`hyperdjango.jobs.cron`,
croniter underneath) says it means — the meaning a job schedule gives it:

```python
# Minutes 0, 15, 30 and 45 of every hour
scheduler.add(check_health, cron="*/15 * * * *")

# Half past every even hour: 00:30, 02:30, 04:30 ...
scheduler.add(rotate_keys, cron="30 */2 * * *")

# 09:00 on the 1st of every month
scheduler.add(monthly_invoice, cron="0 9 1 * *")

# Weekdays at 18:00:30 (seconds are the SIXTH column, at the end)
scheduler.add(close_books, cron="0 18 * * 1-5 30")
```

Steps count from the field's start (`*/7` fires at :00, :07 … :56, then :00
again), an offset is kept (`5/10` is :05, :15 …), and the day-of-month, month
and day-of-week fields are cron's. An expression the platform's cron refuses is
refused at `add()` with a `ValueError` naming it.

### Managing Schedules

```python
# Add with arguments
schedule_id = scheduler.add(
    process_queue,
    every_seconds=60.0,
    args=("high-priority",),
    kwargs={"batch_size": 100},
)

# Remove a schedule
scheduler.remove(schedule_id)  # returns True if found

# Check count
print(scheduler.count)  # number of scheduled entries

# List them: ScheduleInfo(schedule_id, name, task_name, every_seconds, cron, enabled, next_run_at)
for entry in scheduler.entries():
    print(entry.task_name, entry.every_seconds or entry.cron)

# Stop the scheduler
scheduler.stop()
```

---

## Dead letters

Tasks that permanently fail (all retries exhausted) become dead letters, kept for inspection and manual retry.

```python
from hyperdjango.tasks import TaskQueue

queue = TaskQueue()
queue.start()

# Inspect dead letters
letters = queue.dead_letters.peek(10)  # last 10 dead letters
for letter in letters:
    print(f"{letter.func_name}: {letter.error}")
    print(f"  Args: {letter.args}")
    print(f"  Attempts: {letter.attempts}")
    print(f"  Traceback: {letter.traceback}")

# Replay one dead letter: it runs again on THIS queue, with the priority,
# retry policy, hooks, timeout, user and tenant it was enqueued with
# (letter.policy, letter.tenant); the handle is the replay's own
handle = queue.dead_letters.replay(letter.task_id)
if handle is not None:
    result = handle.result(timeout=30)

# The platform's dead-letter protocol (hyperdjango.deadletters.DeadLetters),
# the two verbs every queued subsystem answers: newest first, filtered by the
# task function's name, retried by id (None: every one) by an audit.Actor
newest = await queue.dead_letters.list(of="send_report", limit=20)
outcome = await queue.dead_letters.retry(None, of="send_report", actor=actor)
print(outcome.to_json())  # {"dry_run": false, "taken": [...], "refused": [...]}

# Pop the oldest dead letter
letter = queue.dead_letters.pop()

# Clear all dead letters
queue.dead_letters.clear()

# Check size
print(queue.dead_letters.size)
```

### DeadLetter Fields

| Field       | Type    | Description                    |
| ----------- | ------- | ------------------------------ |
| `task_id`   | `str`   | Original task ID               |
| `func_name` | `str`   | Function name                  |
| `args`      | `tuple` | Positional arguments           |
| `kwargs`    | `dict`  | Keyword arguments              |
| `error`     | `str`   | Error message                  |
| `traceback` | `str`   | Full traceback                 |
| `failed_at` | `datetime` | When it failed (aware UTC instant) |
| `attempts`  | `int`   | Total attempts made            |
| `tenant`    | `TenantRef \| None` | Tenant the task ran inside; `replay()` and `retry()` run it there |

The dead letters has a configurable max size (default 10,000). When full, the oldest entries are evicted. Configure via the `TASK_DEAD_LETTERS_MAX_SIZE` setting.

---

## Tenant and Trace Context

A task runs later, on a worker thread, with no request around it. The tenant it
acts inside is decided when it is enqueued: by default `.delay()` captures the
caller's tenant (`hyperdjango.tenancy.get_tenant()` — an organization context
set by the orgs layer included), and the worker re-enters it for the task. A
tenant-scoped query inside a task enqueued by an organization-scoped request
therefore sees that organization's rows, and nothing else.

```python
# Inside a request scoped to organization 7:
rebuild_index.delay(project_id)  # runs inside organization 7
purge_expired.delay(tenant=None)  # deliberately unscoped
report.delay(tenant=TenantRef(9, kind=TenantKind.ORGANIZATION))  # names one
```

The tenant holds for every retry, for each `TaskGroup` member (`group.add`
forwards `tenant=` too), and is recorded on the dead letter so
`dead_letters.replay()` (and `retry()`) runs the task inside the same tenant. Scheduled tasks
have no request behind them: they run unscoped unless the schedule names one
with `scheduler.add(job, every_seconds=60, tenant=ref)`.

`owner`, `tenant`, `after_commit` and `using` are keyword arguments of `delay()`/`enqueue()` itself,
so a task function cannot receive arguments with those names through `delay()`.

The span active at enqueue is carried the same way: spans the task opens join
the enqueuer's trace, and its log records carry that `trace_id`. Worker and
scheduler threads start with an empty context, so nothing else from the
request that started the queue (a locale, a request id) becomes the baseline of
every later task.

---

## Per-Owner Task Limits

Prevent any single owner (an account, an API key, a tenant: whatever key you pass) from flooding the queue by setting a per-owner pending task limit. The job engine names the same thing `owner` (`max_pending_per_owner` on a job queue).

```python
from hyperdjango.tasks import TaskOwnerLimitExceeded, TaskQueue, task

# The limit is a constructor parameter (unsaid: TASK_MAX_PENDING_PER_OWNER,
# whose default `none` is no limit; 0 is refused, not read as "no limit")
queue = TaskQueue(max_pending_per_owner=10)


@task(queue=queue)
async def send_email(to, subject, body): ...


# Pass owner when enqueuing
handle = send_email.delay("user@example.com", "Hello", "Body", owner="user_42")

# If user_42 already has 10 pending tasks:
try:
    handle = send_email.delay("user@example.com", "Again", "Body", owner="user_42")
except TaskOwnerLimitExceeded:
    # The owner has too many pending tasks — return 429 or similar
    pass

# Check current pending count
count = queue.get_owner_pending("user_42")
```

The pending count is decremented automatically when a task completes (success, failure, or cancellation). `queue.max_pending_per_owner` is the limit the queue runs with (None: no limit); the default queue's comes from the `TASK_MAX_PENDING_PER_OWNER` setting (`HYPER_TASK_MAX_PENDING_PER_OWNER=none` for no limit).

---

## Circuit Breaker

Automatically stop submitting tasks to a function that keeps failing. The circuit breaker tracks failures per function name over a rolling window:

- **CLOSED** (normal): Tasks execute normally. Failures are counted.
- **OPEN** (tripped): New submissions for this function are rejected with `TaskCircuitOpenError`. Opens after `failure_threshold` failures within the rolling window.
- **HALF_OPEN** (probing): After the recovery timeout, one task is allowed through as a probe. If it succeeds, the circuit closes. If it fails, the circuit re-opens.

```python
from hyperdjango.tasks import TaskCircuitOpenError, TaskQueue, default_task_queue

# Configure a queue's breaker (defaults shown; each unsaid one is its TASK_* setting)
queue = TaskQueue(
    circuit_failure_threshold=5,  # failures before opening
    circuit_recovery_seconds=30.0,  # seconds before half-open probe
    circuit_failure_window_seconds=300.0,  # rolling window in seconds
    circuit_probe_lease_seconds=300.0,  # how long a half-open probe holds the circuit
)

# Check circuit breaker state
cb = default_task_queue().get_circuit_breaker("fetch_url")
if cb is not None:
    print(f"State: {cb.state}")  # closed / open / half_open
    print(f"Failures: {cb.failure_count}")

# Handle rejection
try:
    handle = fetch_url.delay("https://flaky-api.example.com")
except TaskCircuitOpenError:
    # Circuit is open — the target is known to be failing
    pass

# View all circuit breakers
all_breakers = default_task_queue().get_all_circuit_breakers()
```

The parameters are named as a job queue names them (`JobQueue(circuit_failure_threshold=..., ...)`); the default queue reads the settings `TASK_CIRCUIT_FAILURE_THRESHOLD`, `TASK_CIRCUIT_RECOVERY_SECONDS`, `TASK_CIRCUIT_FAILURE_WINDOW_SECONDS`, `TASK_CIRCUIT_PROBE_LEASE_SECONDS`. `queue.circuit_policy` is what a queue runs with.

---

## Task Groups

Run multiple tasks in parallel and wait for all to complete.

```python
from hyperdjango.tasks import TaskGroup, TaskState

group = TaskGroup()

# Add tasks to the group
group.add(fetch_user_data, account_id=1)
group.add(fetch_user_data, account_id=2)
group.add(fetch_user_data, account_id=3)
group.add(generate_thumbnail, image_id=42)

# Wait for all tasks (returns list of TaskResult)
results = group.run(timeout=30.0)

for result in results:
    print(f"Task {result.task_id}: {result.state}")
    if result.state == TaskState.FINISHED:
        print(f"  Result: {result.result}")
    elif result.state == TaskState.DEAD_LETTERED:
        print(f"  Error: {result.error}")
```

Each `group.add()` call enqueues the task immediately and returns a `TaskHandle`. `group.run()` blocks until all tasks complete or the timeout expires (raises `TimeoutError`).

### TaskResult Fields

| Field         | Type             | Description                                 |
| ------------- | ---------------- | ------------------------------------------- |
| `task_id`     | `str`            | Task identifier                             |
| `state`       | `TaskState`      | Final state                                 |
| `result`      | `object \| None` | Return value (if FINISHED)                  |
| `error`       | `str \| None`    | Error message (if DEAD_LETTERED or REFUSED) |
| `started_at`  | `datetime \| None` | When execution started (aware UTC instant)  |
| `finished_at` | `datetime \| None` | When execution finished (aware UTC instant) |
| `attempts`    | `int`            | Total execution attempts                    |

---

## Durable, Multi-Process Work -- the Job Engine

Work that must survive a restart, run once across every process, or be
retried and dead-lettered in PostgreSQL is the job engine's:
`hyperdjango.jobs.queue.JobQueue` ([Jobs](jobs.md)). Its enqueue rides the
caller's transaction, its jobs run in the enqueuer's tenant and trace, and
`queue.schedule(fn, every_seconds=3600)` fires a recurring job once per tick across
the fleet.

## Timeouts and Abandoned Tasks

A synchronous task with a `timeout_seconds` runs on a pool thread Python cannot stop.
Past the timeout it is asked to stop — `task_stop_requested()` turns true — and
given `TASK_TIMEOUT_STOP_GRACE_SECONDS`. A task that ends inside the grace is an
ordinary timeout and its retry policy applies. One still running is
**abandoned** (`TaskTimeoutError(abandoned=True)`,
`hyperdjango_tasks_abandoned_total`) and retried only when it is idempotent
(the default, as for a job): a retry would run beside it. Declare
`idempotent=False` for a task whose side effects must not happen twice.

```python
from hyperdjango.tasks import task, task_stop_requested


@task(timeout_seconds=30, max_attempts=3)
def export(rows):
    for row in rows:
        if task_stop_requested():
            return  # stops cleanly; the retry runs after, not beside
        write(row)
```

## Lifecycle Hooks

Attach callbacks to task success, failure, and retry events.

```python
from hyperdjango.tasks import task


def on_payment_success(result):
    send_receipt(result["order_id"])


def on_payment_failure(exc):
    alert_ops_team(f"Payment failed: {exc}")


def on_payment_retry(exc, attempt):
    logger.warning(f"Payment retry {attempt}: {exc}")


@task(
    max_attempts=4,
    retry_delay_seconds=5.0,
    on_success=on_payment_success,
    on_failure=on_payment_failure,
    on_retry=on_payment_retry,
)
async def process_payment(order_id, amount):
    result = await payment_gateway.charge(order_id, amount)
    return {"order_id": order_id, "charge_id": result.id}
```

| Hook         | Signature                       | When Called                                     |
| ------------ | ------------------------------- | ----------------------------------------------- |
| `on_success` | `fn(result)`                    | After successful execution                      |
| `on_failure` | `fn(exception)`                 | After all retries exhausted (permanent failure) |
| `on_retry`   | `fn(exception, attempt_number)` | Before each retry                               |

Exceptions in hooks are caught and logged -- they do not affect the task result.

---

## TaskQueueStats -- Monitoring

Get comprehensive queue statistics for dashboards and health checks.

```python
from hyperdjango.tasks import TaskQueue

queue = TaskQueue(workers=8)
queue.start()

stats = queue.stats
print(f"Queued: {stats.queued}")
print(f"Running: {stats.running}")
print(f"Finished: {stats.finished}")
print(f"Dead-lettered: {stats.dead_lettered}")
print(f"Retried: {stats.retried}")
print(f"Workers: {stats.workers}")
print(f"Queue running: {stats.queue_running}")
print(f"Dead letters: {stats.dead_letters}")
print(f"Scheduled: {stats.scheduled}")
print(f"Avg execution time: {stats.avg_execution_time_ms:.1f}ms")
print(f"Throughput: {stats.tasks_per_second:.1f} tasks/sec")
```

### TaskQueueStats Fields

| Field                   | Type    | Description                        |
| ----------------------- | ------- | ---------------------------------- |
| `pending`               | `int`   | Tasks waiting in the queue         |
| `running`               | `int`   | Tasks currently executing          |
| `processed`             | `int`   | Total successfully completed tasks |
| `failed`                | `int`   | Total permanently failed tasks     |
| `retried`               | `int`   | Total retry attempts               |
| `workers`               | `int`   | Number of worker threads           |
| `queue_running`         | `bool`  | Whether the queue is active        |
| `dead_letters`          | `int`   | Number of dead letters             |
| `scheduled`             | `int`   | Number of scheduled entries        |
| `avg_execution_time_ms` | `float` | Average task execution time        |
| `tasks_per_second`      | `float` | Task throughput                    |

---

## TaskQueue Configuration

```python
from hyperdjango.tasks import TaskQueue

queue = TaskQueue(
    workers=8,  # number of worker threads
    max_queue_size=50000,  # max pending tasks
    per_process=False,  # True: per-process state is the point (see Several processes)
    max_pending_per_owner=None,  # per-owner pending limit; unsaid: the setting
    circuit_failure_threshold=None,  # circuit knobs; unsaid: the TASK_CIRCUIT_* settings
)

queue.start()
# ... use the queue ...
queue.stop()  # graceful shutdown, waits up to 5s per worker
```

The queue starts automatically on the first `.delay()` call. Worker threads are daemon threads.

### Settings

These settings are defined in `hyperdjango.conf` and can be configured via `HYPERDJANGO_*` in Django settings, `HYPER_*` environment variables, or a `.env` file. See [settings.md](settings.md) for full details.

| Setting               | Default | Range        | Description                           |
| --------------------- | ------- | ------------ | ------------------------------------- |
| `TASK_WORKERS`        | `4`     | 1--64        | Number of worker threads              |
| `TASK_MAX_QUEUE_SIZE` | `10000` | 1--1,000,000 | Maximum pending tasks before dropping |
| `TASK_DEAD_LETTERS_MAX_SIZE`   | `10000` | 1--1,000,000 | Maximum dead letters retained         |

### Queue Full Behavior

When the queue reaches `max_queue_size`, new tasks are dropped with a warning log and the task handle state is set to `REFUSED` with error `"Queue full"` (never queued, so there is no dead letter to replay).

---

## Worker Thread Architecture

Each worker thread creates its own `asyncio` event loop:

- Async tasks run in their own event loop, isolated from the main server loop
- Each worker processes one task at a time
- Workers pick tasks from a shared `PriorityQueue` (thread-safe)
- Workers use a sentinel message pattern for graceful shutdown
- Free-threaded Python 3.15t allows true parallel execution across workers

---

## Common Patterns

### Email Sending

```python
@task
async def send_welcome_email(user_id):
    user = await db.query_one("SELECT * FROM users WHERE id = $1", user_id)
    await send_mail(subject="Welcome!", to=[user.email], message=f"Hi {user.name}!")


@app.post("/register")
async def register(request):
    data = await request.json()
    user_id = await db.execute("INSERT INTO users ...")
    send_welcome_email.delay(user_id)
    return Response.json({"id": user_id}, status=201)
```

### Report Generation

```python
@task
async def generate_report(report_id):
    report = await db.query_one("SELECT * FROM reports WHERE id = $1", report_id)
    data = await compute_report_data(report)
    pdf = await render_pdf(data)
    await storage.save(f"reports/{report_id}.pdf", pdf)
    await db.execute("UPDATE reports SET state='complete' WHERE id = $1", report_id)


@app.post("/reports")
async def create_report(request):
    report_id = await db.execute(
        "INSERT INTO reports (state) VALUES ('pending') RETURNING id"
    )
    generate_report.delay(report_id)
    return Response.json({"id": report_id, "state": "pending"}, status=202)
```

### Webhook Delivery with Retry

```python
@task(
    max_attempts=6,
    retry_delay_seconds=2.0,
    retry_backoff=3.0,
    retry_on=(ConnectionError, TimeoutError),
)
async def deliver_webhook(webhook_url, payload):
    async with httpx.AsyncClient() as client:
        resp = await client.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
    return resp.status_code
```

### Parallel Fan-Out

```python
from hyperdjango.tasks import TaskGroup


@app.post("/process-batch")
async def process_batch(request):
    data = await request.json()
    items = data["items"]

    group = TaskGroup()
    for item in items:
        group.add(process_item, item_id=item["id"])

    results = group.run(timeout=60.0)
    succeeded = sum(1 for r in results if r.state == TaskState.FINISHED)
    return {"total": len(items), "succeeded": succeeded}
```

---

## Full Example

```python
from hyperdjango import HyperApp
from hyperdjango.tasks import task, TaskPriority, TaskGroup, TaskScheduler

app = HyperApp(title="Order System", database="postgres://localhost/orders")

# --- Task definitions ---


@app.task(
    max_attempts=4,
    retry_delay_seconds=2.0,
    retry_backoff=2.0,
    retry_on=(ConnectionError,),
)
async def charge_payment(order_id, amount):
    result = await payment_api.charge(order_id, amount)
    return result.charge_id


@app.task(priority=TaskPriority.HIGH)
async def send_order_confirmation(order_id, email):
    order = await app.db.query_one("SELECT * FROM orders WHERE id = $1", order_id)
    await send_email(
        email, "Order Confirmed", render_template("order_email.html", order)
    )


@app.task(priority=TaskPriority.LOW)
async def update_analytics(event_type, data):
    await app.db.execute(
        "INSERT INTO analytics (event, data, created_at) VALUES ($1, $2, NOW())",
        event_type,
        data,
    )


# --- API endpoint ---


@app.post("/orders")
async def create_order(request):
    data = await request.json()
    order_id = await app.db.execute(
        "INSERT INTO orders (user_id, total) VALUES ($1, $2) RETURNING id",
        data["user_id"],
        data["total"],
    )
    charge_payment.delay(order_id, data["total"])
    send_order_confirmation.delay(order_id, data["email"])
    update_analytics.delay("order_created", {"order_id": order_id})
    return {"order_id": order_id, "state": "processing"}


# --- Scheduled tasks ---

scheduler = TaskScheduler()


@app.task
async def cleanup_expired_carts():
    await app.db.execute(
        "DELETE FROM carts WHERE updated_at < NOW() - INTERVAL '7 days'"
    )


@app.task
async def send_daily_summary():
    count = await app.db.query_one(
        "SELECT COUNT(*) FROM orders WHERE created_at > NOW() - INTERVAL '1 day'"
    )
    await send_email("ops@company.com", "Daily Summary", f"{count} orders today")


scheduler.add(cleanup_expired_carts, cron="0 3 * * *")  # 03:00 UTC daily
scheduler.add(send_daily_summary, cron="0 18 * * 1-5")  # 18:00 UTC, Monday to Friday

# --- Health endpoint ---


@app.get("/health/tasks")
async def task_health(request):
    stats = app.task_queue.stats
    return {
        "queued": stats.queued,
        "running": stats.running,
        "finished": stats.finished,
        "dead_lettered": stats.dead_lettered,
        "throughput": f"{stats.tasks_per_second:.1f}/s",
        "avg_time_ms": f"{stats.avg_execution_time_ms:.1f}",
        "dead_letters": stats.dead_letters,
    }


scheduler.start()
app.run(port=8000)
```

---

## Thread Safety

`TaskQueue` is fully thread-safe for Python 3.15t free-threading:

- The internal `PriorityQueue` is inherently thread-safe (Python `queue.PriorityQueue` uses a lock).
- Task result storage uses explicit `threading.Lock` for all reads and writes.
- Dead-letter operations are protected by the same lock.
- Worker threads each create their own isolated `asyncio` event loop -- no event loop sharing.
- Stats computation acquires the lock atomically to produce consistent snapshots.
- No deadlock risk: all locks are acquired in a consistent order (single lock per operation).

---

## See Also

- [settings.md](settings.md) -- `TASK_WORKERS`, `TASK_MAX_QUEUE_SIZE`, `TASK_DEAD_LETTERS_MAX_SIZE` settings
- [realtime.md](realtime.md) -- Real-time WebSocket patterns (tasks can trigger real-time notifications)
- [formats.md](formats.md) -- Locale-aware formatting (for formatting dates/numbers in task outputs)
