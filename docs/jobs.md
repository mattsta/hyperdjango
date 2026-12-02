# Jobs

The platform's job engine (`hyperdjango.jobs`): durable jobs in PostgreSQL,
run by workers inside your application's own processes. Nothing extra to
install or run — the engine is part of the platform, its tables come from
`hyper setup`, and an application that uses it staffs its queues from the
processes that serve it. For a fire-and-forget side effect whose loss on a
restart costs nothing, a job is more than you need: use an in-process
[task](tasks.md) (the table below). (Running a dedicated fleet instead — `hyper jobs
worker`, `scheduler`, `monitor` as their own processes — is covered by the
[job engine reference](jobs/reference.md) and its
[deployment guide](jobs/deployment-guide.md).)

## Which background tool

| You need | Use | Survives a restart | Runs once across N processes |
| -------- | --- | ------------------ | ---------------------------- |
| A fire-and-forget side effect of a request (send a welcome email, resize an image) | `@app.task` / `task.delay()` ([Tasks](tasks.md)) | no | n/a — runs in the process that enqueued it |
| Work that must happen: billing, notifications, anything a lost task costs you | `JobQueue.enqueue` (this page) — the row rides the request's transaction | yes | yes |
| A recurring job (nightly report, hourly rollup) | `JobQueue.schedule(fn, cron=...)` / `every_seconds=` (this page) | yes | yes — one fire per tick across the fleet |
| Something due at a time tied to a row (an SLA breach, a trial expiry, an escalation step) | `hyperdjango.deadlines.schedule(...)` ([Deadlines](deadlines.md)) | yes | yes — claimed `FOR UPDATE SKIP LOCKED` |
| Process-local housekeeping that SHOULD run in every process (flush this process's buffer, refresh its cache) | `JobQueue.on_idle(name, fn, every_seconds=)` on an idle job worker ([below](#recurring-work)), or `TaskScheduler(per_process=True)` ([Tasks](tasks.md)) | no | no — by design, once per process |
| An HTTP call to another system with retries and a dead-letter list | outbound calls, messaging, webhooks on a `JobQueue` ([below](#platform-subsystems-on-a-queue), [Messaging](messaging.md), [Webhooks](webhooks.md)) | yes | yes |

## Producing, running, housekeeping: the three choices

Every deployment makes three choices, independently:

| Choice | Option | Use it when |
| ------ | ------ | ----------- |
| **Produce** (who writes the row) | `queue.enqueue(Job, ...)` on a `JobQueue` | the application that owns the queue: a typed class, written in the request's transaction |
| | `JobClient.enqueue("name", queue=..., ...)` ([client library](jobs/CLIENT_LIBRARY.md)) | a script, a cron job or another service enqueuing by name; `JobClient.create()` / `JobClient.from_config("jobs.toml")` |
| | `hyper jobs jobs enqueue NAME --kwargs '{...}'` | by hand: a smoke test, a one-off |
| **Run** (who executes it) | `queue.install(app)`: worker threads in the application's own processes | the default: nothing else to deploy; `[worker] workers` (or `JobQueue(workers=)`) per queue per process |
| | `hyper jobs worker` ([deployment](jobs/deployment-guide.md#worker-settings)): a fleet of threads apart from the web tier | jobs that should not share the web processes' CPU, or scale apart from them |
| | `hyper jobs worker --isolation processes` | a job that can kill its interpreter (a native extension, an OOM) or leaks memory: each worker a supervised process |
| **Housekeeping** (who fires schedules and recovers lost work) | embedded: on by default in every process running a `JobQueue` or `EmbeddedWorkers` | any process on the jobs database runs a queue |
| | `hyper jobs scheduler` + `hyper jobs monitor` | no process on the database runs a queue (every worker is `hyper jobs worker`), or the application turns its own off (`JobQueue(monitor=None, scheduler_interval_seconds=None)`) |

The choices mix freely: an application can enqueue and run its own queues
while a `hyper jobs worker` fleet runs another queue on the same database,
and any number of schedulers and monitors may run at once. Every value each
of them reads is in the [configuration reference](jobs-configuration.md).

## A complete application

A shop that sends a receipt when an order is paid, closes stale carts every
hour, and lets its staff see the receipts backlog. Three files; the job
classes are importable by the workers because the application defines them.

<!-- jobs-example: shop/jobs.py -->
```python
from hyperdjango import Response
from hyperdjango.jobs import Job, job
from hyperdjango.jobs.access import VIEW
from hyperdjango.jobs.job_web import JobWebContext
from hyperdjango.request import Request


@job(name="send_receipt")  # rows carry this name, not the module path
class SendReceipt(Job):
    """Email an order's receipt."""

    timeout_seconds = 60  # one attempt's deadline
    web_permission = VIEW  # a viewer may read its endpoint (default: operators)

    async def task(self, order_id: int) -> dict[str, int]:
        # ... render and send the receipt for order_id ...
        return {"order_id": order_id}

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        # GET /jobs/web/send_receipt: how many receipts wait to be sent
        waiting = await context.database.query_val(
            "SELECT count(*) FROM jorb WHERE job_name = $1 AND state = 'queued'",
            context.job_name,
        )
        return Response.json({"queued": waiting})


@job(name="close_stale_carts")
async def close_stale_carts() -> int:
    # ... close carts idle for a day; return how many ...
    return 0
```

<!-- jobs-example: shop/app.py -->
```python
from hyperdjango import HyperApp, Response
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import get_setting
from hyperdjango.guard import Require, guard
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.web_stack import WebProfile, use_web_stack

from shop.jobs import SendReceipt, close_stale_carts

app = HyperApp(title="Shop", database=get_setting("DATABASE_URL"))
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth)
mount_account_routes(app, auth=auth, allow_register=False)

receipts = JobQueue(
    app.db,
    name="shop.receipts",
    circuit_failure_threshold=5,  # hold the class after 5 failures in a row
    circuit_recovery_seconds=60,
)
receipts.schedule(close_stale_carts, cron="0 * * * *", name="shop.close_stale_carts")
receipts.install(app)  # workers, housekeeping, /ready, /jobs/web/<job_name>
app.mount_health()


@app.post("/orders/{order_id:int}/paid")
@guard(Require.authenticated())
async def order_paid(request, order_id: int):
    async with app.db.transaction():
        # ... mark the order paid, in this transaction ...
        job_id = await receipts.enqueue(
            SendReceipt,
            idempotency_key=f"receipt:{order_id}",  # one receipt per order, ever
            order_id=order_id,
        )
    return Response.json({"receipt_job": job_id})
```

<!-- jobs-example: shop/seed.py -->
```python
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.database import Database, get_db
from hyperdjango.jobs.access import ensure_roles


async def run(db: Database | None = None) -> None:
    checker = PermissionChecker(db if db is not None else get_db())
    await checker.ensure_tables()
    roles = await ensure_roles(checker)  # jobs_viewer, jobs_operator
    admin = await checker.ensure_admin_user()
    await checker.grant_role(admin.id, roles.operator)
```

```bash
uv run hyper setup --app shop.app:app --seed shop.seed:run   # platform + job tables, roles
uv run hyper start --app shop.app:app
```

What it does, line by line:

- **The enqueue rides the request's transaction**: if marking the order paid
  rolls back, so does the receipt job. The `idempotency_key` makes a retried
  request return the first job's id instead of sending a second receipt.
- **`install(app)`** starts `[worker] workers` worker threads on `shop.receipts`
  in each serving process, one housekeeping thread per database (the
  scheduler and the monitor — so `shop.close_stale_carts` fires once an hour
  across every process, and a crashed process's jobs are recovered by the
  others), reports `shop.receipts`, `shop.receipts.workers` and
  `shop.receipts.housekeeping` on `/ready`, and serves
  `GET /jobs/web/send_receipt` to a signed-in viewer.
- **The seed** gives the platform's RBAC the job engine's two roles
  (`jobs.access.ensure_roles`): `jobs_viewer` holds `jobs.view` (what
  `web_permission = VIEW` asks for) and `jobs_operator` also `jobs.operate`
  (the default `web_permission`, and every acting verb). Without it no
  account can reach `/jobs/web/*`: every caller is refused 403.
- **The circuit breaker** holds `SendReceipt` after five failed attempts in a
  row (say the mail provider is down): its jobs stay queued, one probe runs
  after 60 s, and a success releases them all.

`docs/jobs.md`'s complete example is executed as written —
`services/pyjobby/pyjobby_tests/test_jobs_page_example.py` imports these
three files from this page, seeds a database, posts an order twice, reads the
job's endpoint, fires the schedule and runs both jobs on a worker.

## A queue

```python
from hyperdjango.jobs import Job
from hyperdjango.jobs.queue import JobQueue


class SendReceipt(Job):
    async def task(self, order_id: int) -> None: ...


receipts = JobQueue(app.db, name="shop.receipts")
receipts.install(app)  # workers start with the app; readiness under "shop.receipts"

await receipts.enqueue(SendReceipt, order_id=order.id)
```

- **A jobs database of its own**: with the setting `JOB_ENGINE_DATABASE_URL`
  (`HYPER_JOB_ENGINE_DATABASE_URL`) set, a queue handed the application's
  database keeps its rows on that one instead (one shared handle per
  process, connected at startup), and so do `JobClient.create()`,
  `EmbeddedWorkers` and every `hyper jobs` command (which also take
  `--database` for one run). No config file names it. A queue
  handed a `Database` on another database keeps it. The enqueue then cannot
  ride the application's transaction (refused by name, below).
- **The enqueue rides the caller's transaction**: written with the change
  that caused it, gone on ROLLBACK; a transaction on another database is
  refused by name (`CrossDatabaseEnqueue`). `enqueue_many(Job, [{...}, ...])`
  writes many in one statement. Two options choose another transaction (on
  `enqueue`, `enqueue_many`, `JobClient.enqueue` / `enqueue_batch` and a
  `@job` class's `enqueue`):
  - `using=handle` rides the transaction open on THAT `Database` handle rather
    than the flow's innermost one — a caller writing through its own handle
    while an outer transaction is open on another (webhooks' `emit(db=)` does
    this). A handle in a transaction on another database is refused by name; a
    handle with no transaction open names none, and the row is written now.
  - `after_commit=False` writes the row NOW, on its own connection: workers
    see it at once and it stays whether the caller's transaction commits or
    rolls back. It is refused while the flow has a transaction open on the
    queue's own handle, since a statement through that handle cannot be
    outside that transaction.
- **Every enqueue option, typed**: see [Enqueue options](#enqueue-options)
  below.
- **The monitor's policy is the queue's**: the housekeeping thread's sweeps
  run by `JobQueue(..., monitor=MonitorPolicy(retention_days=7,
  checkpoint_retention_days=1, claimed_grace_seconds=300, ...),
  monitor_interval_seconds=10)`. By default the policy is the deployment's
  `[monitor]` table, its sweep interval included — **terminal jobs deleted after 30 days, DXE
  checkpoints 1 day after their job ends**, a claim stuck 300 s requeued,
  unless the table says otherwise; the table `hyper jobs monitor` reads —
  with the deployment's liveness grace: `JOBS_MONITOR_<FIELD>` and
  `JOBS_LIVENESS_GRACE_SECONDS`, else a `./jobs.toml` in the process's
  working directory, else the defaults (60 s grace). Set the variable in every process
  so the embedded monitor and every report agree. `monitor=None` leaves the
  sweeps to a `hyper jobs monitor` process. Every field:
  [configuration reference](jobs-configuration.md#monitor-what-hyper-jobs-monitor-sweeps-by).
- **By hand**: `hyper jobs jobs enqueue myapp.jobs.SendReceipt --queue
  shop.receipts --kwargs '{"order_id": 7}' [--priority N --owner O --tag K=V
  --idempotency-key K]` writes one job by name through the same client and
  prints its id (a smoke test, a hand-run); `hyper jobs jobs list --owner O`
  lists one owner's jobs; `hyper jobs schedules run NAME` fires a schedule
  NOW and prints the id of the job that runs it (`queue.fire_schedule(name)`,
  `AdminAPI.run_schedule_now(name)`); `hyper jobs dead-letters retry
  ID…|--queue Q|--job-name N|--all [--dry-run]` requeues dead letters in one
  statement (`purge` deletes them); `hyper jobs keys mint|list|revoke --user
  NAME` manages an account's front API keys (`jobs.view`, `jobs.operate`).
- **Alerting**: `services/pyjobby/alerts/jobs.rules.yml` is a Prometheus rule
  file for the engine's series (workers, backlog, circuits, housekeeping,
  schedules, hooks), held to the code by `scripts/test_jobs_alert_rules.py`;
  [Operations](jobs/OPERATIONS.md) ("Alerting on the job engine") is its
  runbook. `hyper doctor --category jobs` adds `circuits` (a class held) and
  `housekeeping` (overdue schedules and no scheduler or housekeeping running
  on the schema -- each running one holds a schema-scoped advisory lock, so a
  scheduler of another schema in the same database does not count).
- **The job runs in the enqueuer's tenant and trace**: `get_tenant()` inside
  the job answers the tenant the request had (`tenant=None` for unscoped,
  or a `TenantRef`), and its spans are children of the request's.
- **Retries**: `max_attempts` (attempts), `retry_delay_seconds` (seconds,
  fractional: `0.05` is a 50 ms first retry, stored as given), `retry_backoff`
  (the exponential strategy's multiplier, default 2.0: retry n waits
  `retry_delay_seconds * retry_backoff ** (n - 1)`, capped at
  `max_retry_delay_seconds`). A delay that is negative, NaN or infinite, or a
  backoff below 1, is refused by name at enqueue, and the `jorb` CHECK
  constraints hold every other writer to the same bounds. A Job class
  declares its own policy with the same names as class settings
  (`max_attempts = 4`, `retry_backoff = 3.0`, ...); for each option the
  enqueue's (or DAG node's) own value wins, then the DAG's
  `node_defaults`, then the class's, then the worker's `--max-attempts` and
  the defaults -- resolved by the worker, so it holds for an enqueue by name,
  a schedule and a DAG run alike. `Job.retry_on`
  refuses a retry for any other exception,
  and `Job.idempotent = False` dead-letters an attempt that was lost or timed
  out instead of running it again. A function job declares all of them --
  the retry settings, `timeout_seconds`, `retry_on`, `idempotent` -- on its
  decorator (`@job(max_attempts=4, retry_on=(ConnectionError,))`), checked as
  a class's own.
- **Lifecycle hooks**: override `on_success(self, result)`,
  `on_retry(self, error, attempt, delay)` and `on_failure(self, error)` (dead
  letter) on a Job — `def` or `async def` — or pass them to
  `@job(on_success=..., ...)` for a function job. The worker calls each once
  its outcome is recorded (a hook cannot change it), in the job's tenant and
  trace; what a hook raises is logged and counted
  (`hyperdjango_jobs_hook_errors_total{hook}`), and a cancel fires none. See
  [Writing jobs](jobs/writing-jobs.md).
- **What a row may name**: a class the process defined, or one under the
  worker's job packages (`[worker] jobs`) — never an arbitrary import,
  unless a deployment opts in with `jobs = ["*"]` (any importable `Job`
  path, the standalone engine's resolution; logged at every launch). A job
  declared `@job(name="send_receipt")` is written to its rows, schedules and
  subsystems by that name rather than its module path, so a queued row still
  runs after the class moves; a bare name resolves from the registry only and
  is never imported, and a name two classes claim is refused
  (`DuplicateJobName`). See [Writing jobs](jobs/writing-jobs.md) ("A
  stable name, apart from the module").
- **One caller's share**: `JobQueue(..., max_pending_per_owner=5)` caps the
  live jobs (queued, claimed, running, waiting) one owner may have on the
  queue; `enqueue(Job, owner=f"user:{uid}", ...)` / `enqueue_many(...,
  owner=)` past it raise `OwnerLimitExceeded` (a `TaskOwnerLimitExceeded`) and
  write nothing. Decided at enqueue under a lock on (queue, owner), so it
  holds across every process; a job with no owner is never counted. The wait
  for that lock is bounded (`JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS`, 5 s, or
  `JobClient(owner_admission_timeout_seconds=)`): an enqueue for an owner whose lock
  another open transaction holds past it raises `OwnerAdmissionTimeout`,
  writing nothing, instead of stalling behind that transaction.
- **A failing job class is held, not retried into the ground**:
  `JobQueue(..., circuit_failure_threshold=5, circuit_recovery_seconds=60,
  circuit_probe_lease_seconds=300)` opens a class's circuit after 5
  consecutive failed attempts — or, with `circuit_failure_window_seconds=600`,
  after 5 inside any 600 s, successes between them notwithstanding; its jobs
  stay queued (never dead-lettered) until the recovery window passes and one
  probe — exactly one, across the fleet — succeeds. Off by default, and free when off.
- **How much runs at once**: `JobQueue(..., max_active_jobs=8,
  rate_limit=100, rate_period_seconds=60, lane_limits=True)` caps the jobs
  claimed or running on the queue across the fleet (Airflow's pool size,
  Dagster's concurrency limit), the starts per period, and -- with
  `lane_limits` -- counts both per `lane=` instead of per queue.
- These controls live in the queue's `jorb_queue` row, which every process
  reads; the declared values are written when the queue starts
  (`await queue.sync_controls()`) through the write and validation `hyper
  jobs queues limits` uses, and a field left None leaves an operator's
  setting alone. A declared value replaces an operator's run-time change at
  the next start ([queue controls](jobs/OPERATIONS.md#queue-controls-live-no-restarts)).
- `queue.start()` / `stop()` / `is_running()` run the workers by hand;
  `install(app)` wires all three into the app (and is what you want).
- `install(app)` also serves every job class's own HTTP endpoint: a `Job`
  that overrides the `web(request, context)` classmethod answers at
  `/jobs/web/<job_name>` (and below it) on the app, behind the
  class's `web_permission` (the operator permission unless it names
  another): 401 anonymous, 404 for a class the app does not define, 403
  without the permission, the unified error body for what the handler
  raises. `context` names the class and carries the queue's database and a
  `JobClient` on it. Every queue an app installs mounts the same routes, so
  they share one jobs database (a queue on another raises at install).
  See [Writing jobs](jobs/writing-jobs.md) ("Serving HTTP from a job
  class").

### Enqueue options

`queue.enqueue(Job, *, <options>, **task_arguments)` passes each option
to `JobClient.enqueue` with its
meaning there, and the rest to `task()` (stored as JSON):

| Option | Default | What it decides |
| ------ | ------- | --------------- |
| `priority` | `100` | claim order: LOWER is MORE urgent; refused above the fleet's ceiling (`priority_ceiling`, 1000) |
| `run_at` / `run_in_seconds` | the database's `now()` | not before this aware instant (written as given) / this many seconds after the database's `now()` |
| `timeout_seconds` | the class's `timeout_seconds`, else the worker's 3600 | one attempt's deadline, in seconds (fractional: `0.5` is half a second; above 0) |
| `max_attempts` | the class's `max_attempts`, else the worker's 10 | attempts before the job is dead-lettered |
| `retry_delay_seconds` / `max_retry_delay_seconds` / `retry_backoff` / `retry_strategy` | the class's, else `1.0` / `3600.0` / `2.0` / `"exponential"` | the wait before each retry (**Retries** above; `linear`, `fibonacci`, `quadratic`, `fixed` also) |
| `pending_key` | none | one queued job per key on the queue: a second enqueue while one waits raises `PendingKeyHeld` |
| `idempotency_key` | none | at most one job ever with the key: a repeat returns the existing job's id |
| `lane` | none | the fair-share lane on a queue with lane limits |
| `tags` | none | labels to find it by (`hyper jobs jobs list --tag K=V`) |
| `app_version` / `capability` | none | only a worker advertising the same version / capability claims it |
| `owner` | none | whose pending work it is, counted against `max_pending_per_owner` |
| `tenant` | the caller's | the tenant the job runs inside (`None`: unscoped) |
| `after_commit` / `using` | `True` / none | which transaction the row rides (above) |

`enqueue_many(Job, [{...}, ...])` takes the retry options, `tenant`,
`run_in_seconds`, `owner`, `after_commit` and `using` for the whole batch.
`JobClient.enqueue` has more (dependencies, groups, result passing,
`on_timeout`, `admin_data`): [client library](jobs/CLIENT_LIBRARY.md).

## Recurring work

Two kinds, and they are different things:

**A schedule** — work that should happen once per tick across the whole
fleet (a retention sweep, a rollup, a settlement), as a job:

```python
receipts.schedule(PurgeOldReceipts, every_seconds=3600)  # on the hour
receipts.schedule(DailyDigest, cron="30 4 * * *", kwargs={"region": "eu"})
receipts.schedule(close_stale_carts, every_seconds=600, name="shop.close_stale_carts")
receipts.schedule(heartbeat, every_seconds=0.5)  # twice a second
receipts.schedule(
    Rebalance, every_seconds=7 * 3600, anchor=datetime(2026, 1, 1, 2, tzinfo=UTC)
)
receipts.schedule(TenantReport, cron="0 6 * * * 30", tenant=acme, args=("weekly",))
add_retention_sweep(receipts)  # every Meta.retention, hourly
```

`add_retention_sweep` is the platform's one retention sweep
([retention](retention.md)).

A schedule fires a `Job` subclass or a module-level async function (wrapped
into a job under the function's own path). Name a schedule (`name=`) when its
identity should outlive a rename of the code; the default is the job's path
and its timing.

Its timing is exactly one of:

- `every_seconds=` — ANY positive number of seconds (sub-second, 90, 7 hours, two
  days), ticking at `anchor + k * every`. The ticks are computed from the
  schedule's row, so every process names the same instants. `anchor=` (an
  aware datetime) sets the phase; the default is the Unix epoch, which puts
  `every_seconds=3600` on the hour and `every_seconds=86400` at UTC midnight. Time zones do
  not enter: an interval is elapsed time.
- `cron=` — a cron expression in `timezone=`: five fields at minute grain,
  or six with a SECONDS column at the END (`"0 6 * * * 30"` is 06:00:30).

`kwargs=` are the job's arguments; `args=` are bound to the task's
parameters by position (a scheduled job's arguments are stored by name, so a
value for `*args` or a positional-only parameter is refused by name).
`tenant=` (a `TenantRef`) is the tenant every fired job runs inside —
unscoped by default, since a schedule has no request to inherit one from.

The declaration is written to `jorb_schedule` when the queue's workers start
(created, brought to the declaration if the code changed, left alone if it
matches; never re-enabled if an operator paused it; operator-made schedules
untouched). It fires once per tick however many processes run the queue,
with the engine's backfill, jitter, backpressure and circuit breaker, and
each firing is a job — retried, dead-lettered, visible in the admin. A
non-positive or non-finite `every_seconds=`, or one under a microsecond, is refused
by name. `await queue.fire_schedule(name)` fires one now, as its next tick would
(an operator's "run it now"; how a test drives a declared schedule), and
returns the job's id; `queue.declared` lists what the code declared.

**An idle job** — work that belongs to each process (flushing its buffer,
reading its own state):

```python
receipts.on_idle("shop.flush", flush_buffer, every_seconds=15)
```

It runs on a worker of this process that found nothing to claim, at most
once per interval in the process; it must be safe to run in several
processes at once.

## DAGs

A **DAG** is a graph of jobs declared in code; a **DAG run** is one execution
of it for a logical instant (a schedule tick, a backfill tick, or the instant
a trigger names):

```python
from hyperdjango.jobs import Branch, Job, current_run, dag, job, require_run
from hyperdjango.validation.core import BaseModel


class NightlyParams(BaseModel):  # the type of a run's params
    full: bool = False


@job(name="etl_extract")
async def extract(source: str) -> dict[str, str]:
    run = current_run()  # the run this job is part of
    return {"source": source, "until": run.interval_end.isoformat()}


@job(name="etl_load")
class Load(Job):
    async def task(self, orders: dict[str, str], customers: dict[str, str]) -> int:
        full = self.require_run().params_as(NightlyParams).full  # the typed input
        ...  # orders / customers are the two extracts' results


@job(name="etl_regions")
async def regions() -> list[str]:
    return ["eu", "us"]


@job(name="etl_publish")
async def publish(region: str) -> str:  # one child job per region
    return f"published {region}"


@job(name="etl_choose")
async def choose() -> Branch:
    full = require_run().params_as(NightlyParams).full  # the run's params, typed
    return Branch("full_report" if full else "delta_report")


@job(name="etl_report")
async def report(kind: str, published: list[str]) -> str:
    return f"{kind}: {', '.join(published)}"


@dag(name="etl.nightly", max_active_runs=1, max_active_jobs=8, params=NightlyParams)
def nightly() -> None:
    loaded = Load.node(
        orders=extract.node(node_name="orders", source="orders"),  # edge + result
        customers=extract.node(node_name="customers", source="customers"),
    )
    published = publish.expand(region=regions.node())  # mapped over a list
    loaded >> published
    full = report.node(node_name="full_report", kind="full", published=published)
    delta = report.node(node_name="delta_report", kind="delta", published=published)
    published >> choose.node() >> [full, delta]  # the branch runs one of them


etl = JobQueue(app.db, name="etl")
etl.dag(nightly)  # jorb_dag_definition, at start
etl.schedule(nightly, cron="0 2 * * *", params={"full": False})  # a run per tick
dag_id = await etl.trigger(nightly, params={"full": True})  # a run now
await etl.backfill(nightly, start=oct_1, end=oct_31, max_active_runs=2)
```

- `@dag` runs its body once, at import, and refuses by name a cycle, two
  nodes with one name, an argument the task does not take or that has no JSON
  form, and a name another function declared. `SomeJob.node(**kwargs)` makes
  a node of any `@job`; `>>` (with lists on either side) makes the edges.
- The queue writes the declaration to `jorb_dag_definition`, so a run is
  built from that row alone: the scheduler, `hyper jobs dags trigger NAME
  --params JSON [--logical-at ISO]` and `POST /api/dags/{name}/trigger`
  start runs without the application's code. One run per logical instant:
  a repeat answers the run that exists.
- `params=` declares the params type (a validation `BaseModel`): every
  trigger, schedule, backfill and child run is refused by name
  (`DagParamsInvalid`) when its params do not validate against it, and a job
  reads them as that type (`run.params`; `run.params_as(NightlyParams)`
  typed for the checker, `run.raw_params` as stored); `hyper jobs dags
  list --params-schema NAME` prints the schema. The type is part of
  the DAG's version (`spec_hash`), each run keeps the one it was created
  under, and a worker declaring another refuses the run's node by name
  (`DagParamsDrift`).
- Every job of a run reads `self.run` (a function job: `current_run()`): the
  run's id, DAG, node, logical instant, data interval (the previous tick to
  the tick), params and its direct upstreams' results (`run.upstream`). A
  job a schedule fired reads its tick and interval the same way.
  `self.require_run()` / `require_run()` answer it with no `None` to check,
  or raise `NoRunContext` naming the job.
- **Data flow**: a node passed as an argument is an upstream whose result
  that argument receives, typed by the task's annotation.
  **Control flow**: `trigger_rule=` (`all_finished` by default, `all_done`,
  `all_failed`, `one_finished`, `one_failed`, `none_failed`,
  `none_failed_min_one_finished`, `all_done_min_one_finished`, `one_done`,
  `none_skipped`, `all_skipped`, `always`) decides when a node runs (under
  any rule but `all_finished` a bound upstream may have produced no result,
  so the binding must be annotated to accept `None` -- refused at
  declaration otherwise); a node
  whose rule can never be met is `skipped` (a terminal job state); a task
  returning `Branch(...)` runs the chosen downstream nodes and skips the
  others; `short_circuit=True` makes a node's `False` skip everything after
  it; `some_job.expand(arg=upstream)` writes one child job per element of the
  upstream's list (at most `JOB_ENGINE_MAX_MAP_LENGTH`; further upstreams bound to
  other arguments reach every child whole, `map_over=` naming the mapped
  one); `other_dag.node(params=)` starts a child run and completes with it,
  holding no worker (and takes no retry option: its outcome is the child
  run's).
- A job leaves `waiting` through its run's gate: its trigger rule met over
  its own upstreams, its run admitted under `max_active_runs`, room under
  `max_active_jobs`. The run's outcome is one column, `jorb_dag.state`
  (`queued`, `running`, `finished`, `failed`, `cancelled`), which
  `client.wait_for_dag` waits on.
- A backfill (`hyper jobs dags backfill NAME --start --end
  [--max-active-runs N]`) creates one run per tick of the DAG's schedule in
  the range, never more than N live, resuming from its row and passing over
  ticks that already have a run.
- Every run records the graph version it was built from (`dags show RUN
  --spec`, `dags list --history NAME`).
- A `Sensor` pokes an external condition every `poke_interval_seconds` up
  to its `timeout_seconds`, holding no worker between pokes, and on its
  timeout fails or ends `skipped` (`on_timeout`); any job can wait for a
  message, an event, other jobs or a run the same way -- `wait_message`,
  `wait_event`, `wait_jobs`, `wait_dag_run` PARK it, and the writer of
  what it waits on wakes it in its own transaction.
- The run policies: `@dag(on_finished=, on_failed=)` enqueue a job once per
  run outcome, in the transaction that stores it; `sla_seconds` (and a
  node's own) records a run not finished by then as an SLA miss, once
  (`hyper jobs dags sla-misses`, `hyperdjango_jobs_sla_missed_total{dag}`,
  `on_sla_miss`); `run_timeout_seconds` fails a run still running past it
  and cancels its live jobs -- both deadlines on `hyperdjango.deadlines`,
  fired by the monitor.
- Operating a run: `hyper jobs dags clear RUN --node N` puts a node and
  everything after it back through the run's gate (`dags rerun RUN`: the
  whole run, in place), `dags mark RUN --node N --state
  finished|dead_lettered|skipped` sets an outcome by hand, `dags cancel RUN`
  stops it -- each recorded with the operator as its actor, each an admin
  API endpoint and a button on the front's run page (`/dag-runs/{id}`: the
  run's graph and gantt; `/dags/{name}`: a grid of runs x nodes).
- What a job logs while an attempt runs is kept per attempt, the newest
  `JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` lines: `hyper jobs jobs logs ID
  [--attempt N] [--follow]`, `GET /api/jobs/{id}/logs`, the job's page.

The whole surface — the run context, data and control flow, starting runs,
backfills, limits, the gate, versions, sensors, the run policies and
operating them — is
[jobs/DAGS.md](jobs/DAGS.md), whose complete example is executed by
`services/pyjobby/pyjobby_tests/test_dags_page_example.py`.

Coming from Airflow? [jobs/COMING_FROM_AIRFLOW.md](jobs/COMING_FROM_AIRFLOW.md)
maps its concepts onto these and translates a typical DAG.

## Assets

An **asset** is a data product declared with the assets it reads (its
lineage) and produced by a job, its materializer; each success records a
**materialization** -- asset, partition, run, data and code versions,
metadata, its value, the upstream versions it read -- in the transaction that
finishes the job:

```python
from datetime import date

from hyperdjango.jobs import (
    AssetContext,
    Automation,
    CheckContext,
    CheckResult,
    DailyPartitions,
    Freshness,
    MaterializeResult,
    OnUpdate,
    asset,
    asset_check,
    dag,
    external_asset,
)
from hyperdjango.jobs.queue import JobQueue

DAYS = DailyPartitions(start=date(2026, 11, 1))
crm_accounts = external_asset("crm_accounts")  # observed, produced elsewhere


@asset(key="raw_orders", partitions=DAYS)
async def raw_orders(ctx: AssetContext, wh: Warehouse) -> MaterializeResult:
    rows = await wh.load_day(ctx.partition_window)  # wh: a resource, by its type
    return MaterializeResult(value=rows, data_version=str(len(rows)))


@asset(
    key="orders_daily",
    ins={"rows": "raw_orders"},  # raw_orders' value for the same day
    partitions=DAYS,
    code_version="1",
    automation=Automation.eager(),  # materialized when a raw_orders day lands
)
async def orders_daily(ctx: AssetContext, rows: list[Order]) -> MaterializeResult: ...


@asset_check(asset="orders_daily", blocking=True)  # a failure holds the downstream
async def totals_are_positive(ctx: CheckContext) -> CheckResult: ...


@asset(
    key="revenue_report",
    deps=["orders_daily", "crm_accounts"],
    freshness=Freshness(max_lag_seconds=26 * 3600),
)
async def revenue_report(ctx: AssetContext) -> MaterializeResult: ...


@dag(name="sales.announce", on_update=OnUpdate("revenue_report"))  # on data
def announce() -> None: ...


sales = JobQueue(app.db, name="sales")
for declared in (crm_accounts, raw_orders, orders_daily, revenue_report):
    sales.asset(declared)  # jorb_asset, its edges and checks, at start
dag_id = await sales.materialize(raw_orders, partition="2026-11-01")
await sales.backfill_assets(raw_orders, start=nov_1, end=nov_30, missing_only=True)
```

- The asset graph is synced like DAG definitions (`jorb_asset`,
  `jorb_asset_dependency`, `jorb_asset_check`), refusing a cycle, an
  undeclared dependency or a mapping its sides cannot carry by name; any
  process reads it without the application's code.
- **Values between assets** (Dagster's IO managers): `MaterializeResult(value=...)`
  is the asset's value, kept as its job's result and on the materialization
  -- inline, or through `@asset(result_store=StoredResults(...))`;
  `@asset(ins={"rows": "raw_orders"})` hands `rows` the upstream's latest
  materialization's value for the partition it reads, typed by the
  annotation, with that materialization recorded as the input's lineage --
  refused by name when there is none, when a blocking check of that
  materialization failed or has not answered, or when the dependency reads
  several upstream partitions. A value with no JSON form is refused where
  `MaterializeResult` is built (`ResultRefused`), and its job dead-lettered
  once, never retried. A DAG node takes an asset's value the same
  way, `report.node(rows=asset_value("orders_daily"))` (for the run's
  logical window where the asset is time-partitioned). A materializer's
  other parameters are resources, by annotation, as for any task.
- Materializing a selection builds ONE DAG run from the graph -- a node per
  asset in dependency order, a node per check after its asset -- so the run's
  gate, trigger rules and operating verbs are the DAGs' (`hyper jobs assets
  materialize KEY... [--partition P]`, `POST /api/assets/materialize`).
- **Partitions**: `HourlyPartitions`, `DailyPartitions`, `WeeklyPartitions`,
  `MonthlyPartitions` (time windows from a start in a time zone, a partition
  per ended window), `StaticPartitions`, `DynamicPartitions` (keys added at
  run time) and `MultiPartitions`; dependencies map partitions by identity,
  by time window (`time_window_mapping(offset)`) or ALL.
- **Checks** run after each materialization and are recorded with it; a
  failed BLOCKING check dead-letters its node, parks the asset's downstream in
  the run and keeps automation from reading it until a re-run passes.
- **Staleness** is computed: a changed `code_version`, or an upstream with a
  newer event of another data version, makes an asset (and everything
  downstream) stale. **Freshness** is a policy: an asset later than its max
  lag records one freshness miss, counted
  (`hyperdjango_jobs_asset_freshness_missed_total`) and alerted on.
- **Automation**, evaluated by every scheduler pass: `Automation.eager()`,
  `Automation.on_cron(...)`, `Automation.missing()`, `Automation.stale()`,
  and a DAG's
  `on_update=` (Airflow's datasets; a job's `@job(outlets=[...])` records the
  assets it produces). Each decision is recorded once with its reason, and N
  schedulers start one run per decision.
- **Backfills** walk partitions -- a range of windows, a list, or all -- at
  most `max_active_runs` live, resumable, `--missing-only` / `--stale-only`
  (`hyper jobs assets backfill`).
- **The catalog**: `hyper jobs assets list|show|lineage|history|partitions|checks`,
  `/api/assets...`, and the front's `/assets` pages -- the partition grid, the
  lineage, the history, why automation did or did not run it, and (for an
  operator) materialize and backfill.

The whole surface is [jobs/ASSETS.md](jobs/ASSETS.md), whose complete example
is executed by `services/pyjobby/pyjobby_tests/test_assets_page_example.py`.

Coming from Dagster? [jobs/COMING_FROM_DAGSTER.md](jobs/COMING_FROM_DAGSTER.md)
maps its concepts onto these and translates a typical asset project.

## Resources, large results, and testing without a worker

- **Resources**: a task names its clients by type --
  `async def task(self, day: str, wh: Warehouse)` -- and the queue provides
  them: `queue.provide(Warehouse, connect_warehouse)` (the object, or a
  factory built once per process when the queue starts and closed when it
  stops); the application's `app.provide` types are injected too. A resource
  is never an argument (an enqueue passing one is refused by name) and a job
  whose resource nothing provides is dead-lettered at claim, naming it.
- **Large results**: `@job(result_store=StoredResults(default_storage()))`
  (or `@dag(result_store=...)`) keeps the result in `hyperdjango.storage`,
  only a pointer in the row; every reader gets it back checked against its
  SHA-256, and it is deleted with its job.
- **Testing**: `await run_inline(Job, **kwargs)`, `await run_dag_inline(dag,
  params=)` and `await materialize_inline([...], partitions=)`
  (`hyperdjango.jobs.testing`) run inside the test, on its loop, with the
  engine's own statements -- `resources={Warehouse: fake}` hands in fakes.

Both are in [jobs/writing-jobs.md](jobs/writing-jobs.md#resources-and-large-results),
the testing in [jobs/TESTING.md](jobs/TESTING.md#running-jobs-inline); this
page's `shop/jobs.py` and the DAG and asset pages' examples also run inline
(`services/pyjobby/pyjobby_tests/test_inline_page_examples.py`).

## What a running queue reports

The engine's operator surface — its admin pages and JSON API, the
`hyper jobs` verbs, the live dashboard, the series below, the `jobs` doctor
category, the `jobs.view` / `jobs.operate` permissions and each job's history
with its actor — is the platform's pattern for every integration:
[The operator surface](operator-surface.md).

`install(app)` puts the engine's series on the app's `/metrics` (backlog, in
flight, `hyperdjango_jobs_stuck`, workers live, ...) and the queue's readiness
on `/ready`, named by one rule the platform owns so no application spells
them (`queue.readiness`):

| Readiness name         | Fails when                                                                |
| ---------------------- | ------------------------------------------------------------------------- |
| `<queue>`              | either half below has stopped                                             |
| `<queue>.workers`      | the queue's worker threads in this process died                           |
| `<queue>.housekeeping` | the thread that fires due schedules and runs the monitor's sweeps stopped, or has completed no successful pass of a kind it runs for 3 of its intervals (120 s floor): a database that never answers, a failing pass |

`shop.receipts` is reported as `shop.receipts`, `shop.receipts.workers` and
`shop.receipts.housekeeping`. `task_queue` is never a job queue's name on
`/ready`: it is the in-process task queue's (`hyperdjango.tasks`). Its workers
and monitor also count, in process, every claim
(`hyperdjango_jobs_claimed_total{how="fresh"|"reclaimed"|"released"}` —
reclaimed is a job the monitor took back from a lost worker, alert on any
increase; released is a claim a live worker put back because its answer was
lost with a database connection, which every restart moves, not an alert), every
recorded attempt outcome (`hyperdjango_jobs_attempts_total{outcome}`) and every
attempt whose outcome the epoch fence discarded
(`hyperdjango_jobs_attempts_superseded_total`); see the table in
[Admin tools](jobs/ADMIN_TOOLS.md). A running queue is a
process-shared job queue and job scheduler (the `job_queue` and
`job_scheduler` roles) to `hyper doctor`'s
`config/process_local_authorities`: its jobs, schedules and ticks are rows
every process shares.

## What the workers run beside the jobs

Each process running queues also runs ONE housekeeping thread per database
(independent of how busy the workers are, so a full queue still fires its
schedules), shared by every queue on that database: both passes work over
all of its jobs, never one queue's, so four queues on one database run one
scheduler and one monitor, not four. The shortest interval any of them asks
for wins, a schedule's firing is checked against the highest priority
ceiling among them (a schedule above it is skipped, never disabled: another
deployment on the database may claim higher), and the thread stops with the
last queue that wanted it:

- **the scheduler** every 5 s (`scheduler_interval_seconds=`): every due schedule
  fires, once per tick across processes (row locks, the database clock).
  After each pass it reads the earliest enabled schedule's next tick and
  wakes for it when that is sooner (never under 50 ms), so `every_seconds=1` fires
  every second; a tick finer than the floor is skipped, never stormed
  (`backfill_limit` bounds any catch-up). A schedule written while the thread
  sleeps is first seen by the next pass;
- **the monitor** every 10 s: timeouts, workers that died, stuck claims,
  stranded waiters and retention — so a crashed process's jobs are recovered
  by the processes still running. A claim a live worker lost to a dropped
  connection (it committed as a restart or failover ended the session) is
  that worker's to take back at its next poll, not the stuck-claims grace.

Both are safe beside any number of others, including dedicated
`hyper jobs scheduler` / `monitor` processes.

Neither runs in `hyper setup`'s seed, and neither do the queue's idle jobs
(`queue.on_idle(name, fn, every_seconds=)`: the change feed's drain, the
webhook sweep, an application's fold). A seed that opens the application's
lifespan starts its queues' workers -- they drain what the seed enqueues --
but the setup command runs the seed under `hyperdjango.provisioning`, and a
fleet started there takes no housekeeping: firing the deployment's due
schedules, sweeping and the idle jobs are the serving processes' work, so
what a seed run writes never depends on the minute it ran or on how long the
host took to boot it. The fleet's start line says
`(provisioning: no scheduler, monitor or idle jobs in this process)`, and
`EmbeddedWorkers.idle_job_names()` is empty.

## Platform subsystems on a queue

`install_changefeed(q, ...)`,
`install_webhooks(q)`, `install_outcalls(q)`, `install_messaging(q)` each put
their work on the `JobQueue` you give them — install the queue on the app
and they run with it. `install_webhooks` returns its delivery job class
(`AttemptDelivery`); `install_outcalls(q, retry_delay_seconds=)` and
`install_messaging(q, retry_delay_seconds=)` take the first retry's delay in seconds,
fractional, and store it unrounded.

What these subsystems give up on has the same two operator verbs as the
engine's own dead letters -- `list`, and `retry` by id, by filter or `--all`
(an empty command line is refused), with `--dry-run`; an id the retry did not
take is named with why and exits 1. Each is the platform's dead-letter
protocol ([Dead letters](deadletters.md): `list(of=)`, `retry(ids, of=,
actor=)` → `RetryOutcome`), the job engine's included
(`AdminAPI.dead_letters`). `--database` (else `DATABASE_URL`) names the
application's database; a message, call or webhook retry enqueues its send on
`--send-queue`, the application's queue name:

| Command | What it lists / retries | Python |
| --- | --- | --- |
| `hyper messaging dead-letters list\|retry [--channel C] [--send-queue Q]` | dead-lettered message deliveries | `messaging.MessageDeadLetters` |
| `hyper outcalls dead-letters list\|retry [--kind K] [--send-queue Q]` | dead-lettered outbound calls (each retry recorded as `outcall.retried`) | `outcalls.OutcallDeadLetters` |
| `hyper changefeed dead-letters list\|retry [--kind K]` | change records the hub refused (dead-lettered), oldest first | `changefeed.ChangeFeedDeadLetters` |
| `hyper deadlines dead-letters list\|retry [--kind K]` | deadlines dead-lettered (their handler failed every attempt) | `deadlines.DeadlineDeadLetters` |
| `hyper webhooks dead-letters list\|retry [--event-type T] [--send-queue Q]` | dead-lettered webhook deliveries | `webhooks.WebhookDeadLetters` |
