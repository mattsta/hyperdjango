# Jobs: the client library

Clean, well-encapsulated Python client for job submission and management with full type hint support, the platform's database (one pool, flow-scoped transactions), and high-performance batch operations.

## Features

- 🚀 **High Performance**: one platform `Database` pool (pg.zig), batch operations via PostgreSQL UNNEST
- 🎯 **Type Hints**: Full type annotations for IDE auto-completion and type checking
- 🔧 **Easy to Use**: Context manager support, simple API, minimal configuration
- 📦 **Complete**: Supports all engine features (scheduling, pipelines, priorities, capabilities, deadlines)
- ⚡ **Batch Operations**: Efficiently enqueue 1000+ jobs with single database roundtrip
- 🎨 **Patterns**: Built-in support for pipelines, fan-out/fan-in, and job dependencies

## Table of Contents

- [Installation](#installation)
- [Quick Start](#quick-start)
- [Core Concepts](#core-concepts)
- [API Reference](#api-reference)
- [Common Patterns](#common-patterns)
- [State Machines](#state-machines)
- [Advanced Usage](#advanced-usage)
- [Performance Tips](#performance-tips)

---

## Installation

The client is part of the platform's job engine, the package
`hyperdjango.jobs`, which ships inside HyperDjango: any code that imports the
platform imports it (`from hyperdjango.jobs import JobClient`), with nothing
else to install; its tables come from `hyper setup` (see
[Deployment: Install](deployment-guide.md#install)).

---

## Quick Start

### Simple Job Submission

```python
import asyncio
from hyperdjango.jobs.client import JobClient


async def main():
    # Context manager (recommended). With no URL the client opens the
    # platform's database: HYPER_DATABASE_URL / DATABASE_URL / PG* / settings.
    async with await JobClient.create() as client:
        # Enqueue a simple job
        job_id = await client.enqueue(
            "myapp.jobs.SendEmail",
            to="user@example.com",
            subject="Welcome!",
            body="Thanks for signing up!",
        )

        print(f"Job enqueued: {job_id}")


asyncio.run(main())
```

### On a Database the application already holds

```python
client = JobClient(app_db)  # app_db: the application's connected hyperdjango Database
job_id = await client.enqueue("myapp.jobs.ProcessData", data_id=123)
await client.close()  # closes the client's subscriptions, never app_db
```

---

## Core Concepts

### JobClient

The main interface for interacting with the job queue. Every statement it
runs goes through one platform `Database` (`hyperdjango.database.Database`,
pg.zig), and it provides methods for job submission and management.

**Creation Methods:**

```python
# Method 1: a client on its OWN Database, which close() disconnects
client = await JobClient.create()  # the platform's database
client = await JobClient.create(
    "postgresql://user:secret@localhost:5432/jobs",  # or a URL
    min_size=5,  # pool bounds; None (the default) lets the platform size it
    max_size=20,
)

# Method 2: on a Database you already hold. It stays YOURS: close() never
# disconnects a Database the client did not open.
client = JobClient(app_db)

# Both take priority_ceiling=, the priority ceiling THIS deployment's workers
# run with (`hyper jobs worker --priority-ceiling`, default 1000). It is a declaration, not
# something the client can observe; see "Priority, and the ceiling".
client = JobClient(app_db, priority_ceiling=5000)

# Always close when done
await client.close()

# Or use context manager (auto-closes)
async with await JobClient.create() as client:
    # Use client
    pass  # Automatically closed here
```

**Using the configuration file (Method 3).** `JobClient.from_config(path)`
builds a client on its own Database from the deployment's `jobs.toml` —
the file every `hyper jobs` daemon reads — so the producer half of a
version pin and of the priority ceiling reads the same declaration the
workers do:

```python
client = await JobClient.from_config("./jobs.toml")
# priority_ceiling = the file's priority_ceiling (else 1000)
# app_version  = the file's app_version (else None: unpinned)
# each after its JOBS_* environment override, as for every daemon

# Scripts and cron jobs: the same, synchronous
with SyncJobClient.from_config("./jobs.toml") as client:
    client.enqueue("myapp.jobs.Report", day="mon")
```

An argument given wins over the file (`priority_ceiling=0` is a ceiling, not
"unset"); `url=`, `min_size=` / `max_size=` and `owner_admission_timeout_seconds=`
are `create()`'s. Without `url=` the database is the jobs database (see
[deployment-guide.md](deployment-guide.md)). A file that is missing, or holds
an invalid value, is a `ConfigError` naming it — never a client built from
defaults nobody wrote. `JobClient(app_db)` and `create()` take
`priority_ceiling` / `app_version` as arguments only.

### Job States

Jobs flow through the following states:

- **queued** - Ready to run
- **claimed** - Worker has picked it up
- **running** - Currently executing
- **waiting** - Waiting for dependency (waitfor_job or waitfor_group)
- **finished** - Completed successfully
- **dead_lettered** - Failed with error
- **cancelled** - Manually cancelled

### Security: `job_name` is trusted input

`job_name` is a dotted import path, and the worker resolves it by importing
the named module before checking that the target is a `Job` subclass. That
import runs the module's top-level code. Being able to set `job_name` is
therefore equivalent to being able to name any importable module for the
worker to import — so `job_name` must come from your own code, never
straight from an untrusted source (a request body, a webhook payload). Put a
whitelist of allowed job names in front of `enqueue()` if end users can
influence what gets enqueued.

---

## API Reference

### One-call workflows

```python
# Enqueue and wait — request/response in one call. Raises what
# wait_for_result raises (JobFailedError, JobCancelledError, JobSkippedError, TimeoutError).
# `timeout` here is the WAIT budget, consumed by run() itself — it is never
# passed to task() (the payload/option collision rule below applies).
report = await client.run("myapp.jobs.Report", day="mon", timeout=60)

# Cancel and wait for the cancellation to LAND. 'cancel_requested' is a
# promise, not an outcome: this returns the terminal state — 'cancelled',
# or 'finished'/'dead_lettered' when the job outran the cancel — or None when
# there was nothing to cancel. It never raises TimeoutError: if the wait
# elapses (the default is finite), it returns the still-live state instead.
final = await client.cancel_and_wait(job_id, timeout=30)

# Await a whole fan-out. Returns the member count when every job in the
# group finished; raises if a member dead-lettered/was cancelled (the group can
# then never finish) or the group has no members.
job_ids, group_id = await client.create_fan_out("myapp.jobs.Resize", items)
await client.wait_for_group(group_id, timeout=600)
```

A payload key named like an option (`queue`, `priority`, ...) can always be
delivered by passing the payload as a dict instead of splatting it:
`enqueue("j.Job", job_kwargs={"queue": "the-jobs-own-argument"})` keeps
payload and options in separate namespaces.

Errors follow one contract: `get_*` methods are snapshots and return `None`
for a missing row; `wait_*`/`run` methods raise — `JobError` (with a
`.job_id` attribute) and its subclasses `JobFailedError`/`JobCancelledError`/
`JobSkippedError` (a DAG node its run skipped) for job outcomes, `TimeoutError` when your `timeout=` elapsed (never an
outcome), and plain `ValueError` for invalid arguments caught before any
database work.

### Job Submission

#### `enqueue(job_name, **kwargs)`

Enqueue a single job.

**Parameters:**

- `job_name` (str): Full Python class path (e.g., `'myapp.jobs.SendEmail'`)
- `queue` (str): Queue name (default: `'default'`)
- `priority` (int): Priority as a **finishing position** — a _smaller_
  number runs _sooner_, the way `priority=1` means "first" in a race
  (default: 100). Workers claim in ascending `priority` order and only take
  jobs at or below their ceiling (`hyper jobs worker --priority-ceiling`, default 1000), so a
  number above the ceiling is not "run last", it is "never run". This
  client **refuses** such an enqueue with `ValueError` rather than writing
  a row nothing would claim — see
  [Priority, and the ceiling](#5-priority-and-the-ceiling).
- `run_at` (datetime): An absolute instant you chose, written as given
  (default: the **database's** `now()`)
- `run_in_seconds` (float): Or how long after the database's `now()`, in
  seconds — a finite number `>= 0`, not with `run_at`; anything else is
  refused by name. The typed `@job` enqueue takes it too, and `tenant`.

**When a job may run is measured on the database's clock.** Every claim, the
scheduler and the sweeps judge `run_at <= now()` on the database, so the
enqueue statement computes the instant there: an omitted `run_at` is the
database's `now()`, and `run_in_seconds` is `now()` plus that interval. A
"run in an hour" is therefore `run_in_seconds=3600`, never `run_at=` the
application's clock plus an hour — an app host whose clock is skewed from the
database's (or a test that moved the platform's clock with
`shifted_wall_clock`) would write that job into the database's future or
past. `run_at` is for an instant that means itself: tomorrow at 09:00 UTC, the
start of a sale.
- `capability` (str): Required worker capability (default: None)
- `uid` (int): User/tenant ID for multi-tenancy (default: None)
- `run_group` (int): Group ID for tracking related jobs (default: None)
- `waitfor_job` (int): Wait for this job ID to complete (default: None)
- `waitfor_group` (int): Wait for all jobs in this group (default: None).
  A waiter is woken when its upstream finishes (the group: when its last
  member finishes). One whose wait is already answered when it is written --
  `job2 = enqueue(..., waitfor_job=job1)` after a fast worker finished `job1`
  -- is written `queued`, not `waiting`, so it never waits for the monitor.
  While the upstream is still live, the enqueue holds its row until the
  waiter commits, so the upstream's finish always sees the waiter.
- `pending_key` (str): Idempotency key that collapses duplicate submissions
  of work that has **not started** — one _queued_ row per
  `(pending_key, queue)`, so a second enqueue while the first is still
  queued raises `PendingKeyHeld`, and the key re-arms once a
  worker claims the job (default: None). Refused in combination with
  `idempotency_key` and with `waitfor_job`/`waitfor_group` (`ValueError`): a
  dependent job is inserted `waiting`, which is outside the unique index, and
  the wake clears `pending_key` on the way into `queued` — so the key would
  never collapse anything at any point in the row's life. Put it on the job
  that does the work and let an unidentified waiter depend on that job. See
  [Idempotent jobs](#4-idempotent-jobs-pending-keys).
- `idempotency_key` (str): This exact work happens **at most once**. Unique
  across _every_ state, so if a job with this key already exists — queued,
  running, finished, dead-lettered — the enqueue returns **that job's id** instead
  of writing a second row (default: None). It does not raise on the DUPLICATE,
  which is the point; it does raise `ValueError` when the existing job is a
  different `job_name` than the one you asked for, and
  `SpeculativeEnqueueExhausted` (a `RuntimeError`, exported from `hyperdjango.jobs`,
  carrying `.kind` and `.key`) in the pathological case where a stream of
  other writers claims the key past the speculative retry budget — the other
  cause of which is calling from a REPEATABLE READ transaction, where a retry
  reuses the snapshot and can never see the row. `debounce()` raises the same
  type for the same reason. Refused in combination with `pending_key`,
  `debounce_key`, `waitfor_job`/`waitfor_group` and DAG nodes — see
  [At-most-once work](#4b-at-most-once-work-idempotency-keys) for why each.
  Bounded by retention.
- `lane` (str): The fair-share **lane** this job belongs to — a
  tenant, an account, an api key (default: None). Inert labelling unless the
  job's queue has `lane_limits` set
  (`hyper jobs queues limits QUEUE --lane-limits`), and on such a queue
  that queue's `max_active_jobs` and `rate_limit` are counted **per key**, so
  one tenant filling its own share cannot starve the rest. Jobs with no key
  form **one lane of their own** — never hidden, never refused for being
  unlabelled. Inherited by a fork, like `uid` and `tags`. See
  [Queue controls](OPERATIONS.md#queue-controls-what-the-limits-actually-promise).
- `owner` (str): **Whose pending work** this job counts against — a user, an
  organization, any key you choose (default: None). Inert unless the job's
  queue sets `max_pending_per_owner`
  (`hyper jobs queues limits QUEUE --max-pending-per-owner N`); on such a
  queue the enqueue raises `OwnerLimitExceeded` — and writes nothing, not even
  its tag rows — when the owner already has N **live** jobs there (queued,
  claimed, running or waiting). The count is taken under a transaction-scoped
  advisory lock on (queue, owner), after the lock is granted, so concurrent
  enqueues from any number of processes never pass the limit; inside your
  transaction the lock is held until it commits. A job with no owner is never
  counted or refused. Kept by retry and rerun, inherited by a fork (those
  operator verbs are not refused by the limit, but what they revive counts).
  Not combinable with `idempotency_key` or `debounce()` (an enqueue that may
  write no row has nothing for the limit to admit). `OwnerLimitExceeded`
  carries `queue`, `owner`, `limit`, `pending` and `requested`, and is a
  `hyperdjango.tasks.TaskOwnerLimitExceeded`. Read the count with
  `await client.pending_for_owner(queue, owner)`. The WAIT for the owner's
  lock is bounded: another enqueue for the same owner holds it until its
  transaction ends, and an enqueue that waits longer than the client's
  `owner_admission_timeout_seconds` (`JobClient(db, owner_admission_timeout_seconds=2.0)`,
  default the platform setting `JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS`, 5 s) raises
  `OwnerAdmissionTimeout` (a `TimeoutError`, carrying `queue`, `owner`,
  `bound_ms`) and writes nothing. Like `OwnerLimitExceeded` it is an answer,
  not an error in your transaction: the transaction stays usable, and its own
  `lock_timeout` is untouched (the bound is the admission's alone). The
  admission is exact only at READ COMMITTED (it counts in a snapshot of its
  own, taken after the lock): an owned enqueue on a limited queue inside a
  REPEATABLE READ or SERIALIZABLE transaction raises
  `OwnerAdmissionIsolation` (carrying `queue`, `owner`, `isolation`) before
  taking any lock, and writes nothing.
- `app_version` (str): **Pin** this job to a code version — only a worker
  advertising the same `hyper jobs worker --app-version` will claim it (default: None, which
  means this client's declared version, and unpinned when it declared none).
  An unpinned job is claimed by every worker, versioned ones included, so the
  job opts in and the worker never does. Kept across retry and rerun (same
  row, same code); **not** inherited by a fork. Empty strings and versions
  longer than 128 characters raise `ValueError`. See
  [Pinning work to a code version](#7b-pinning-work-to-a-code-version).

  > **Every caller-chosen key is validated the same way.** `pending_key`,
  > `idempotency_key`, `debounce_key`, `lane` and `owner` must be **non-empty**
  > and at most **256 characters**; anything else raises `ValueError` before
  > any row is written. Empty is refused rather than stored because `''` is a
  > real value, not the absence of one: it takes a slot in that column's index,
  > so every other caller who passed an empty key collides with it — unrelated
  > jobs deduplicating against each other, or sharing one fair-share lane. It
  > is almost always an f-string over a value that was missing. `None` (the
  > default) is how a job says it is not using the feature.

- `admin_data` (dict): Your own free-form annotations about the job (default:
  None), stored exactly as given and opaque to the engine: no statement filters
  on them and no component reads them, whatever their keys are called. Every
  fact the engine acts on is a typed column of `jorb` instead, written from
  the enqueue's options -- see [What the row records](#what-the-row-records).
  There are no reserved keys.
- `tenant` (`TenantRef | None`): The tenant the job runs inside. By default
  the one the enqueuing code is inside (`get_tenant()`, read at the enqueue),
  so a job an organization-scoped request enqueues queries that
  organization's rows; `None` runs it unscoped on purpose. The enqueuing
  span travels with it too: the job runs as a `job <Class>` span, a child of
  the span that enqueued it. See
  [writing-jobs.md](writing-jobs.md#tenant-and-trace).
- `tags` (dict): Your own labels — customer, region, batch — that you can
  filter jobs by later (default: None). See [Job Tags](#8-job-tags).
- `save_result` (bool): Store the job's return value (default: True)
- `use_result_from` (int): Inject that job's result as `upstream_result`
  (default: None). Pair with `waitfor_job` so it has finished first.
- `retry_strategy` (str): `'exponential'`, `'linear'`, `'fibonacci'`,
  `'quadratic'` or `'fixed'` (unnamed: `'exponential'`)
- `max_attempts` (int): Attempts before the dead-letter state (unnamed: the
  worker's `--max-attempts`, default 10); 0 to 100,000
  (`retry_strategies.MAX_ATTEMPTS_CEILING`), refused by name outside it. A
  lost running attempt (its worker died mid-job) counts too.
- `retry_delay_seconds` / `max_retry_delay_seconds` (float): Backoff floor and ceiling
  in seconds, fractional — `0.05` is 50 ms, stored as given (unnamed: 1.0 and
  3600.0). Negative, NaN, infinite or over a year
  (`retry_strategies.RETRY_DELAY_CEILING_SECONDS`) is refused by name.
- `retry_backoff` (float): The exponential strategy's multiplier — retry n waits
  `retry_delay_seconds * retry_backoff ** (n - 1)` (unnamed: 2.0). Below 1,
  above 1000 (`RETRY_BACKOFF_CEILING`) or not finite is refused by name; the
  other strategies do not read it. The wait itself SATURATES at
  `max_retry_delay_seconds` however many attempts the budget allows (the
  growth is capped before it is computed, so attempt 2,000 of a doubling
  backoff waits the ceiling rather than overflowing).

  A retry option the enqueue does not name is written NULL and resolved by the
  worker that runs the job: the job class's setting (`max_attempts = 4` on
  the class, and the rest), else the worker's default above. The enqueue's own
  value wins over both; once the job has run its row carries the policy it ran
  under. See [writing-jobs.md](writing-jobs.md#retries-and-failure).
- `after_commit` (bool): `True` (default) rides the open transaction (below);
  `False` writes the row now, on its own connection, kept whatever the
  caller's transaction does.
- `using` (Database): Ride the transaction open on this handle instead of the
  flow's innermost one.
- `timeout_seconds` (int): This job's deadline, overriding the job class's
  `timeout` attribute and the worker's `--default-timeout-seconds`. `0` means no
  deadline at all; `None` (the default) defers to the class, then the worker.
- `on_timeout` (str): What a blown deadline means — `'retry'` (default) or
  `'fail'`, terminal on the first overrun. It governs **whichever** of those
  three deadlines binds, so passing it without `timeout_seconds` is
  meaningful: the class attribute and the worker default are deadlines too,
  and neither is visible from the enqueue site. Any other value raises
  `ValueError`.
- `**kwargs`: Job arguments passed to job class

**Returns:** Job ID (int) — of the job this call created, or, when
`idempotency_key` names a job that already exists, of that one.

**Examples:**

```python
# Simple job
job_id = await client.enqueue("myapp.jobs.SendEmail", to="user@example.com")

# Deferred job (run in 1 hour, on the database's clock)
job_id = await client.enqueue(
    "myapp.jobs.DailyReport",
    run_in_seconds=3600,
    report_type="sales",
)

# High priority job — LOWER is more urgent
job_id = await client.enqueue(
    "myapp.jobs.UrgentTask",
    priority=10,  # ahead of the default 100
    task_id=12345,
)

# Job requiring GPU capability
job_id = await client.enqueue(
    "myapp.jobs.TrainModel", capability="gpu", model_type="resnet50", dataset="imagenet"
)

# Idempotent job (safe to retry)
job_id = await client.enqueue(
    "myapp.jobs.ProcessPayment",
    pending_key=f"payment:{payment_id}",
    payment_id=payment_id,
    amount=99.99,
)

# At-most-once job — every call returns the SAME id while the row lives
job_id = await client.enqueue(
    "myapp.jobs.ShipOrder",
    idempotency_key=f"order:{order_id}:ship",
    order_id=order_id,
)

# Labelled with the user it is for (a label: it isolates nothing)
job_id = await client.enqueue(
    "myapp.jobs.GenerateReport",
    uid=user.id,
    report_type="monthly",
)

# Job with metadata tracking
job_id = await client.enqueue(
    "myapp.jobs.ProcessData",
    admin_data={
        "request_id": request_id,
        "user_agent": request.headers.get("User-Agent"),
        "ip_address": request.remote_addr,
    },
    data_id=123,
)

# Job labelled for later filtering
job_id = await client.enqueue(
    "myapp.jobs.ProcessData",
    tags={"customer": "acme", "region": "eu-west-1", "batch": 42},
    data_id=123,
)
```

#### What the row records

Every fact the engine filters, joins or updates on, or reads to decide what to
do with a job, is a typed column of `jorb`, written by every enqueue form
(plain, in your transaction, `enqueue_identified`, `debounce`,
`enqueue_batch`, the DAG and pipeline builders, the recurring scheduler) and
carried by a fork. `admin_data` holds none of them.

| Column                                                         | Written from                                                         | Read by                                                       |
| -------------------------------------------------------------- | -------------------------------------------------------------------- | ------------------------------------------------------------- |
| `tenant_kind`, `tenant_id`, `tenant_hierarchy`, `tenant_slug`  | `tenant=` or the enqueuing context (`TenantRef.as_columns()`)     | the worker, which runs the job in that tenant                 |
| `trace`                                                        | the enqueuing span's W3C `traceparent` (NULL outside a span)         | the worker, which runs the job's span as its child            |
| `save_result`                                                  | `save_result=` (default TRUE)                                        | the worker, which stores NULL as the result when FALSE        |
| `use_result_from`                                              | `use_result_from=` (NULL when absent)                                | the worker (`upstream_result`), the retention sweep's refusal |
| `retry_strategy`, `max_attempts`, `retry_delay_seconds`, `max_retry_delay_seconds`, `retry_backoff` | the retry options (NULL when unnamed: the worker resolves the class's, else its own, and writes it as the job starts) | the worker and the monitor's timeout and lost-job sweeps |
| `timeout_seconds`                                              | `timeout_seconds=` (NULL: the class `timeout`, else the worker's)    | the worker, `hyper jobs jobs timeout-stats`                |
| `on_timeout`                                                   | `on_timeout=` (default `retry`)                                      | the worker and the monitor's timeout handler                  |
| `idempotent`                                                   | the worker, FALSE as a non-idempotent class's attempt starts running | the monitor's lost-job and timeout sweeps                     |
| `fork_from_step`, `fork_steps_copied`                          | a fork (`fork_job`)                                                  | the worker (checkpoint load), `jobs inspect`, history         |

The tenant is four columns with a CHECK (`jorb_tenant_pair`): kind and id are
both NULL (the job runs in no tenant) or both set. `TenantColumns`
(`hyperdjango.tenancy`) is the codec -- `TenantColumns.of(ref)` to write,
`TenantColumns.stored(kind, tenant_id, hierarchy, slug).ref()` to read back,
refusing a half-set pair by name.

#### `enqueue_batch(jobs, **options)`

Enqueue multiple jobs in one INSERT, with the **same option set as
`enqueue()`** — retry strategy, timeout policy, tags, `pending_key`,
`capability`, dependencies. A batched job means exactly what the same
single enqueue means.

**Parameters:**

- `jobs`: a list of `(job_name, kwargs)` tuples, or
  `(job_name, kwargs, per_job_options)` — the third element is a dict of
  `enqueue()` options applying to that job only, layered over the shared
  ones. Per-job options are how a batch carries a per-item `pending_key`,
  `tags`, or `waitfor_job`.
- `**options`: any `enqueue()` option (`queue`, `priority`, `run_at`,
  `run_group`, `tags`, `max_attempts`, `timeout_seconds`, ...), applied to
  every job in the batch.

Payload and options never collide: the `kwargs` dict is delivered to the
job verbatim, even if it contains keys named like options.

A batch refuses two `enqueue()` options, shared or per-job, for two different
reasons. `idempotency_key`: a batch is one INSERT returning one id per row **in
order**, and an identity that already exists has no row in it to return —
enqueue identified jobs one at a time with `enqueue_identified()`.
`debounce_key`: a batch has no bounce statement in front of its INSERT, so a
key already held would violate `jorb_debounce_idx` and take the whole batch
down instead of collapsing — call `debounce()` per key.

An `owner` — shared or per job — is admitted per owner for the WHOLE batch:
an owner with 3 live jobs under a limit of 5 can batch 2 more, and a batch
that would take ANY owner past its queue's limit raises `OwnerLimitExceeded`
and writes no row at all.

**Returns:** List of job IDs, in the order given

**Examples:**

```python
# Enqueue 1000 jobs efficiently, each with its own idempotency key
jobs = [
    ("myapp.jobs.ProcessItem", {"item_id": i}, {"pending_key": f"item:{i}"})
    for i in range(1000)
]
job_ids = await client.enqueue_batch(jobs, queue="processing", max_attempts=5)

# Batch with scheduling: a day after the database's now()
jobs = [("myapp.jobs.SendReminder", {"user_id": user_id}) for user_id in user_ids]
job_ids = await client.enqueue_batch(
    jobs, run_in_seconds=24 * 3600, queue="notifications"
)

# Batch with group tracking
job_ids = await client.enqueue_batch(
    jobs,
    run_group=123,  # All jobs in same group
    priority=200,
)
```

### Job Management

#### `get_job(job_id)`

Get job information.

```python
job = await client.get_job(12345)
if job:
    print(f"Job {job.id}: {job.state}")
    print(f"  Class: {job.job_name}")
    print(f"  Queue: {job.queue}")
    print(f"  Priority: {job.priority}")
    print(f"  Created: {job.created_at}")
else:
    print("Job not found")
```

#### `cancel_job(job_id, *, actor=None, reason=None)`

Cancel a job wherever it is in its lifecycle. The client's job verbs are the
operator verbs of `hyperdjango.jobs.operating` — the ones the admin API, the
CLI and the live feed run — so they answer the same outcome and refuse by the
same names. `cancel_job` answers a `CancelOutcome` (`job_id`, `state`,
`cancel_requested`): a queued or waiting job is `cancelled` now, a running one
keeps its state with `cancel_requested` set and stops at its next await
point. A job that does not exist raises `JobNotFound`; one that already has
its outcome raises `OperatingRefused` naming its state (both in
`hyperdjango.jobs.operating`; on the web they are the unified 404 and 400).

`actor` is who asked — an `audit.Actor`, e.g. `audit.actor_of(request)` in a
handler acting for a signed-in account — and `reason` why; both are recorded
in the job's history. With neither, the verb is the one statement and the
history names no one.

```python
from hyperdjango.jobs.operating import JobNotFound, OperatingRefused

try:
    outcome = await client.cancel_job(12345)
except (JobNotFound, OperatingRefused) as refused:
    print(f"Not cancelled: {refused}")
else:
    print(f"Cancel: {outcome.state} (requested: {outcome.cancel_requested})")
```

#### `retry_job(job_id, *, actor=None, reason=None)`

Retry a dead-lettered or cancelled job. The job keeps its id — the same row is
requeued and the per-attempt history lives in `jorb_history`. Answers a
`RequeueOutcome` (`job_id`, `state` it was requeued into, `fresh`); a missing
job raises `JobNotFound`, a state retry refuses `OperatingRefused` (a job that
already finished is not retriable; see `rerun_job`).

```python
outcome = await client.retry_job(12345)
print(f"Job requeued: {outcome.state}")
```

#### `rerun_job(job_id, *, fresh=True, actor=None, reason=None)`

Run a terminal job again, including one that already finished (repeating its
side effects). Answers a `RequeueOutcome` whose `fresh` says which mode ran —
`True` wipes DXE checkpoints **and the job's durable streams** and restarts
from step 1 (so the new run's stream starts at seq 0 instead of being appended
to the last run's), `False` resumes from both. Refused like `retry_job`.

#### `fork_job(job_id, *, from_step=1, queue=None, priority=None, kwargs_override=None, app_version=None, actor=None, reason=None)`

Create a **NEW** job that re-executes this one's work from `from_step`, with
steps `1..from_step-1` copied in as checkpoints so they fast-forward. The
third verb, and the only one that does not reuse the row: `retry_job` and
`rerun_job` requeue the same id, a fork leaves the source completely alone —
any state, including `running`.

`from_step` is 1-based and names the step the fork **executes first**, so
`from_step=4` copies three checkpoints and `from_step=1` (the default)
copies none. Returns a `ForkOutcome` (the admin API's and the CLI's: `job_id`,
`source_job_id`, `from_step`, `steps_copied`, `queue`, `priority`, and
`.to_json()`), where `job_id` is the new job; `actor` and `reason` go on the
fork's `enqueued` history row.

```python
fork = await client.fork_job(12345, from_step=4, priority=10)
print(f"job {fork.job_id} skips {fork.steps_copied} step(s)")
result = await client.wait_for_result(fork.job_id)
```

The fork inherits the job class, arguments, queue, priority, capability,
retry/timeout policy, and everything that says **whose** work it is —
`uid`, `tags` and `lane`, so a tenant's fork stays theirs and
stays in the same fair-share lane. It does **not** inherit identity or
structure: `pending_key`, `idempotency_key`, `debounce_key`, `schedule_id`,
DAG membership and dependency edges are left unset, because two live rows
sharing an idempotency key would make that key mean nothing — and an
`idempotency_key` most of all, since its whole promise is that the row holding
it is the only one. It does not inherit the source's `app_version` either, nor
this client's: a fork is usually how work is re-run under **new** code, so
inheriting a pin would strand the fork on the build you just replaced — pass
`app_version=` to pin it deliberately. Streams, events and
mailbox messages are the source's output and are not copied either — see
[DXE.md](DXE.md#forking-a-job-a-new-row-from-a-checkpoint-prefix).

Raises `JobNotFound` when there is no such job, and `ForkRefused`
(`from hyperdjango.jobs import ForkRefused`, a `ValueError`) when `from_step`
is below 1, or when it is past the source's recorded step count + 1 — and
`ValueError` for a `priority` above this client's worker ceiling, the same
refusal `enqueue` makes.

#### `fork_job_from_failure(job_id, *, queue=None, priority=None, kwargs_override=None, app_version=None, actor=None, reason=None)`

`fork_job` from the first step whose checkpoint recorded an error — the
incident shape: deploy the fix, fork the dead-lettered job from the step that
broke, and the completed prefix is not paid for twice. Raises `ForkRefused`
when no step recorded a failure (a job that dead-lettered outside its steps has no
failing step to start from).

```python
fork = await client.fork_job_from_failure(12345)
```

### Queue Operations

#### `queue_depth(queue=None)`

How many jobs are claimable right now — every queue by default, or one
named queue. Jobs parked in the future (retry backoff, `run_at`) are not
counted: they are not waiting for a worker.

```python
depth = await client.queue_depth("emails")
print(f"Queue has {depth} jobs waiting")
```

#### `pending_for_owner(queue, owner)`

The live jobs (queued, claimed, running, waiting) one `owner` has on
`queue` — the number the queue's `max_pending_per_owner` is compared with at
the next enqueue. A read, not a reservation: the enqueue recounts under the
owner's lock. `SyncJobClient.pending_for_owner` is the same call.

```python
from hyperdjango.jobs import (
    OwnerAdmissionIsolation,
    OwnerAdmissionTimeout,
    OwnerLimitExceeded,
)

try:
    await client.enqueue(
        "myapp.jobs.BuildReport",
        queue="reports",
        owner=f"user:{user.id}",
        report_id=report_id,
    )
except OwnerLimitExceeded as refused:
    return Response.error(429, f"{refused.pending} reports already queued")
except OwnerAdmissionTimeout:
    # another request for this user still holds its transaction open
    return Response.error(503, "busy, try again")
except OwnerAdmissionIsolation:
    # a bug at the call site: enqueue owned work from READ COMMITTED
    raise
```

#### `queue_stats(queue=None, window=timedelta(hours=1))`

Per-state counts — every queue aggregated by default, or one named queue.
Live states (`queued`, `scheduled`, `claimed`, `running`, `waiting`) are
counted exactly; terminal states (`finished`, `dead_lettered`, `cancelled`, `skipped`) are
counted only within `window` (default: the last hour), a recent-activity
number rather than an all-time total.

`queued` means claimable **now**; a job deferred to the future is reported
as `scheduled` and is deliberately not counted as backlog.

```python
from datetime import timedelta

stats = await client.queue_stats("emails", window=timedelta(hours=24))
print(f"Queued: {stats['queued']}")
print(f"Running: {stats['running']}")
print(f"Finished (last 24h): {stats['finished']}")
print(f"Dead-lettered (last 24h): {stats['dead_lettered']}")
```

### Reading a job's stream

#### `read_stream(job_id, key, *, offset=0)`

Consume a job's durable stream as it is written. Jobs append with
`await self.stream_write(key, value)`; this is the reader, an async generator
that yields values in order and returns when the stream ends.

```python
async for row in client.read_stream(job_id, "progress"):
    print(row)
```

It stops on the closing marker the job wrote (`stream_close`), or on the job
reaching a terminal state — a dead-lettered or cancelled job ends its readers even
though no marker exists, and one final read happens after that state is
observed so nothing committed in the window is lost. A job that does not
exist raises `JobError` immediately rather than waiting for a stream nothing
will write.

Positions are dense and 0-based, so resuming is arithmetic: count what you
consumed and pass it back.

```python
seen = 0
async for row in client.read_stream(job_id, "progress"):
    seen += 1
    render(row)

# ...and after a disconnect, pick up exactly where that left off
async for row in client.read_stream(job_id, "progress", offset=seen):
    seen += 1
    render(row)
```

There is no `timeout=`: the read lasts as long as the job does, and a caller
that needs a bound puts one around the loop.

```python
async with asyncio.timeout(60):
    async for row in client.read_stream(job_id, "progress"):
        render(row)
```

The sync twin is a plain generator: `for row in sync_client.read_stream(...)`.

#### `get_stream(job_id, key)`

The snapshot form — everything written so far, and whether the stream is
closed — for a caller that wants a value rather than a feed.

```python
snapshot = await client.get_stream(job_id, "progress")
snapshot["values"]  # [{'pct': 10}, {'pct': 20}, ...]
snapshot["closed"]  # True once the job called stream_close()
```

An unwritten key is `{"values": [], "closed": False}`, not an error: a
snapshot is a query, so there is nothing to wait in vain for.

### Health Check

#### `health_check()`

Check database connection health.

```python
if await client.health_check():
    print("Database healthy")
else:
    print("Database connection failed")
```

### More methods

The rest of the public surface, one line each. Every async method has a
synchronous twin on `SyncJobClient` with the same signature, except the one
marked "async only" below.

**Inspection**

- `get_job(job_id)` — the job as a `JobView`: every column (kwargs, result, error, timestamps) and its tags, or None. `get_jobs()` / `search_jobs()` / `get_failed_jobs()` / `get_waiting_jobs()` answer lists of it; `get_jobs(order_by=)` refuses a column it does not offer, by name (`views.JOB_ORDER_COLUMNS`), as `AdminAPI.list_jobs` does.
- `get_job_by_identity(idempotency_key)` — the job holding that at-most-once key, or None (never enqueued, or already reaped by retention — the two are deliberately the same answer).
- `get_job_result(job_id)` — a finished job's stored result, without waiting.
- `wait_for_result(job_id, timeout=None)` — block until the job is terminal and return its result; raises `JobFailedError` / `JobCancelledError` / `JobSkippedError` / `TimeoutError`. The by-id form of `run()`, for a job enqueued earlier.
- `get_steps(job_id)` — a job's recorded DXE checkpoints, oldest first.
- `get_jobs(queue=None, state=None, limit=100, offset=0, order_by='created_at', ascending=False)` — list jobs, filtered and paginated.
- `get_failed_jobs(queue=None, limit=100)` / `get_waiting_jobs(limit=100)` — filtered views of `get_jobs`.
- `list_queues(window=timedelta(hours=1))` — every queue with per-state counts (same contract as `queue_stats`).

**Events & mail** (see also State Machines below)

- `send_message(dest_job_id, message, topic=None)` — put a durable message in a job's mailbox.
- `get_event(job_id, key, timeout=None)` — wait for a job's published event value.
- `wait_for_event(job_id, key, accept=None, timeout=None)` — wait until the event exists _and_ satisfies `accept`.
- `read_stream(job_id, key, offset=0)` — yield a job's stream values in order, as they are written (an async generator; the sync twin is a plain generator).
- `get_stream(job_id, key)` — everything written to that stream so far, and whether it is closed.

**Bulk operations** (the single-job verbs over a list of ids)

- `retry_jobs(job_ids)`, `cancel_jobs(job_ids)` — one statement each, answering a `ManyOutcome` (each job's outcome in the order asked, and each refused id with why); `bulk_delete(job_ids)` (each `DeleteOutcome`, a missing id refused) and `bulk_update_priority(job_ids, priority, *, actor=None, reason=None)` (each `EditOutcome`, a claimed or missing id refused) answer the same `ManyOutcome`.
- `delete_job(job_id)` (a `DeleteOutcome`; `JobNotFound` for none), `purge_queue(queue, states=None)` — delete one job, or a queue's jobs by state.

**Changing a queued job**

- `set_priority(job_id, priority, *, actor=None, reason=None)` — re-prioritise a **queued or waiting** job, answering an `EditOutcome` (its claim gates after); validated against this client's `priority_ceiling` for the same reason `enqueue` is.
- `update_job_app_version(job_id, app_version, *, actor=None, reason=None)` — re-pin (or, with `None`, unpin) a **queued or waiting** job. The remedy for work stranded by a deploy that moved past its pin; see [Pinning work to a code version](#7b-pinning-work-to-a-code-version).

**Advanced enqueue**

- `enqueue_identified(job_name, *, idempotency_key, ...)` — the at-most-once enqueue, returning `(job_id, created)` so a caller can tell "I started this" from "this was already under way". Plain `enqueue(..., idempotency_key=...)` does the same write and returns the bare id.
- `debounce(job_name, *, key, period, cap_seconds=None, ...)` — collapse a burst of equivalent enqueues onto one job that fires `period` seconds after the last of them, carrying that last call's arguments; returns `(job_id, created)`. See [Debouncing a burst](#4c-debouncing-a-burst-debounce).
- `enqueue_handle(...)` — enqueue and get a `JobHandle` (`.wait()` — alias `.result()` —, `.status()`, `.cancel()`, `.event()`) (async only; a handle's own methods are coroutines bound to the async client, so `run()` / `wait_for_result()` are the sync shapes of this workflow).
- `create_pipeline_with_results(stages, ...)` — a pipeline where each stage receives the previous stage's result.

There is no separate in-transaction enqueue: `enqueue()` (and every verb built on it) made while this flow has a `db.transaction()` open on the client's database is written in that transaction — see [The transactional outbox](#the-transactional-outbox).

**Property**

- `listening` — True when this client's waits ride LISTEN/NOTIFY (through the process's listener, `hyperdjango.listen`): every open client does; a closed one polls.

---

## Common Patterns

### 1. Job Pipeline (Sequential Processing)

Process data through multiple stages where each step waits for the previous.

```python
# Manual pipeline
job1 = await client.enqueue("myapp.jobs.FetchData", source="api")
job2 = await client.enqueue("myapp.jobs.TransformData", waitfor_job=job1, format="json")
job3 = await client.enqueue(
    "myapp.jobs.LoadData", waitfor_job=job2, destination="database"
)

# Or use helper method
job_ids = await client.create_pipeline(
    [
        ("myapp.jobs.FetchData", {"source": "api"}),
        ("myapp.jobs.TransformData", {"format": "json"}),
        ("myapp.jobs.LoadData", {"destination": "database"}),
    ]
)
print(f"Pipeline created: {job_ids}")
```

**Real-world ETL example:**

```python
async def process_daily_data(client, date):
    """ETL pipeline for daily data processing"""

    # Create pipeline
    job_ids = await client.create_pipeline(
        [
            # Step 1: Extract from multiple sources
            (
                "myapp.jobs.ExtractFromAPI",
                {"date": date.isoformat(), "endpoint": "sales"},
            ),
            # Step 2: Transform and validate
            (
                "myapp.jobs.TransformSalesData",
                {"validation_rules": ["check_totals", "verify_dates"]},
            ),
            # Step 3: Load to warehouse
            ("myapp.jobs.LoadToWarehouse", {"table": "sales_daily", "truncate": False}),
            # Step 4: Update analytics
            ("myapp.jobs.RefreshAnalytics", {"dashboards": ["sales", "revenue"]}),
        ],
        queue="etl",
        priority=200,
    )

    return job_ids
```

### 2. Fan-Out / Fan-In (Parallel Processing)

Process many items in parallel, then aggregate results.

```python
# Process 1000 orders in parallel
orders = [{"order_id": i, "total": i * 10.0} for i in range(1000)]

# Fan-out: Create parallel jobs
job_ids, group_id = await client.create_fan_out(
    "myapp.jobs.ProcessOrder", orders, queue="processing", priority=150
)

# Fan-in: Wait for all to complete
summary_job = await client.enqueue(
    "myapp.jobs.GenerateSummary", waitfor_group=group_id, report_type="daily_orders"
)

print(f"Created {len(job_ids)} processing jobs")
print(f"Summary job {summary_job} will run after all complete")
```

**Real-world image processing example:**

```python
async def process_user_uploads(client, user_id, image_urls):
    """Process multiple uploaded images in parallel"""

    # Create jobs for each image
    items = [
        {"user_id": user_id, "image_url": url, "size": "thumbnail"}
        for url in image_urls
    ]

    # Fan-out: Process images in parallel
    job_ids, group_id = await client.create_fan_out(
        "myapp.jobs.ResizeImage", items, queue="images", priority=100
    )

    # Fan-in: Generate gallery after all processed
    gallery_job = await client.enqueue(
        "myapp.jobs.CreateGallery",
        waitfor_group=group_id,
        user_id=user_id,
        image_count=len(image_urls),
    )

    return {
        "processing_jobs": job_ids,
        "gallery_job": gallery_job,
        "group_id": group_id,
    }
```

### 2b. DAG Workflows (Arbitrary Dependencies)

A graph that runs again and again — on a schedule, by trigger, over a
backfilled range — is DECLARED with `@dag` and started by name:
`await client.trigger_dag("etl.nightly", params={...}, logical_at=...)`
answers `DagRunCreated(dag_id, created)` -- the answer of every surface's
trigger (one run per logical instant: a repeat answers the run that exists,
`created` False). [DAGS.md](DAGS.md) is the whole surface.

A graph built once, at call time, is a `DAGBuilder`: `client.dag()` returns
one; `dag.add()` returns a node you pass to a later job's `depends_on`;
`execute_dag()` writes the run, every job and every edge in one transaction
and returns a node → job_id map.

```python
dag = client.dag("nightly-report", queue="reports")

extract = dag.add("etl.Extract", {"source": "sales"})
transform = dag.add("etl.Transform", depends_on=[extract])
load = dag.add("etl.Load", depends_on=[transform])
notify = dag.add("etl.Notify", depends_on=[load])

nodes = await client.execute_dag(dag)  # {node: job_id}
dag_id = dag.dag_id  # the run (jorb_dag) execute() wrote

# Wait for the run's outcome, or inspect it without waiting.
ok = await client.wait_for_dag(dag_id, timeout=3600)
detail = await client.get_dag_run(dag_id)  # DagRunDetail, or None
run = detail.run  # DagRun: state, logical instant, params, job counts
```

A job runs only once every job in its `depends_on` has finished — exactly
its own upstreams, through the run's dependency edges, so any acyclic graph
is accepted. The run's outcome is stored on the run (`jorb_dag.state`): a
member that dead-letters fails it and its downstream stays parked until the
member is retried (surfaced by `hyper jobs doctor`'s `blocked_waiters`);
`wait_for_dag` returns False for a failed or cancelled run and waits on the
`jorb_dag_done` notification.

### 3. Scheduled Jobs

Schedule jobs to run at specific times.

```python
from datetime import timedelta

from hyperdjango.clock import utc_now

# Run in 1 hour: a deferral, measured by the enqueue statement from the
# DATABASE's now() -- the clock every claim judges run_at on.
await client.enqueue(
    "myapp.jobs.SendReminder",
    run_in_seconds=3600,
    user_id=123,
)

# Run tomorrow at 9am UTC: an instant that means itself, written as given.
# Always pass an AWARE datetime: a naive one names no instant, and the
# platform's driver refuses it on a timestamptz write.
tomorrow_9am = utc_now().replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(
    days=1
)

await client.enqueue(
    "myapp.jobs.DailyReport",
    run_at=tomorrow_9am,
    report_date=(utc_now() - timedelta(days=1)).date(),
)
```

### 4. Idempotent Jobs (Pending Keys)

Prevent duplicate job creation using pending keys.

```python
from hyperdjango.jobs import PendingKeyHeld

# Payment processing - prevent duplicates
payment_id = "pay_abc123"

try:
    job_id = await client.enqueue(
        "myapp.jobs.ProcessPayment",
        pending_key=f"payment:{payment_id}",
        payment_id=payment_id,
        amount=99.99,
    )
    print(f"Payment job created: {job_id}")
except PendingKeyHeld:
    print("Payment already processing")

# Daily reports - one per day
date = datetime.now(UTC).date()
try:
    job_id = await client.enqueue(
        "myapp.jobs.DailyReport", pending_key=f"daily_report:{date}", report_date=date
    )
except PendingKeyHeld as held:
    print(f"Report for {date} already scheduled ({held.pending_key} on {held.queue})")
```

`PendingKeyHeld` (a `JobError`, exported from `hyperdjango.jobs`) is raised in place
of the database's unique violation, which is chained as its `__cause__`: the
duplicate was refused and nothing was written. It carries `pending_key` and
`queue` (the colliding pair; `None` for an `enqueue_batch()`, where the
database names the index but not the row) and `constraint_name`.

A `pending_key` is about work that has **not started**: the unique index
covers only `queued` rows, so the key is released the moment a worker claims
the job and the next enqueue is a legitimately new one. That is what you
want for "one pending digest at a time"; it is not what you want for "this
shipment happens once".

That predicate is also why a `pending_key` may not be combined with
`waitfor_job` / `waitfor_group`, and it is refused with `ValueError` at the
door. A dependent job is inserted `waiting` — outside the index, so it
refuses no duplicate there — and the wake **clears** `pending_key` on the way
into `queued`, because several waiters of one upstream may legally hold the
same key and the wake is one statement over all of them. The window would
therefore never open at any point in the row's life: the caller asks for
at-most-one-pending and silently gets every duplicate. `debounce_key` is
refused with the dependency edge for the same reason one index over.

### 4b. At-most-once work (Idempotency Keys)

An `idempotency_key` is your own name for a piece of work, and only one job can
carry it — **in any state**. A second enqueue does not raise: it returns the
id of the job that already exists.

```python
# Every call returns the same id: the queued one, then the running one,
# then the finished one. The work is done once.
job_id = await client.enqueue(
    "myapp.jobs.ShipOrder",
    idempotency_key=f"order:{order_id}:ship",
    order_id=order_id,
)
result = await client.wait_for_result(job_id)
```

Use `enqueue_identified()` when you need to know which call created it:

```python
job_id, created = await client.enqueue_identified(
    "myapp.jobs.ShipOrder",
    idempotency_key=f"order:{order_id}:ship",
    order_id=order_id,
)
if not created:
    log.info("order %s was already being shipped as job %s", order_id, job_id)
```

And `get_job_by_identity()` answers "did this ever run, and what became of
it" without an id you would have had to store:

```python
job = await client.get_job_by_identity(f"order:{order_id}:ship")
print("not shipped" if job is None else f"shipment {job.state}")
```

Two rules come with it:

- **The job class must match.** If the identity already names a job of a
  _different_ class, the enqueue raises `ValueError` naming both classes and
  the key. One identity means one piece of work; the platform will not hand
  back a job of the other class as if it were what you asked for.
- **Retention is the horizon.** The key is held by the _row_, so when the
  retention sweep reaps the terminal job (`--retention-days`, 30 by default)
  the key is free and the same identity enqueued afterwards creates a **new**
  job. This is the honest version of at-most-once: bounded by exactly the
  same window as everything else the platform remembers. If you need
  uniqueness beyond that window, put the time in the key —
  `order:4711:ship` is safe because order ids are not reused;
  `nightly-rebuild` is not, and `nightly-rebuild:2026-07-29` is.

**What an `idempotency_key` refuses, and why each one is not a limitation.** All
four are `ValueError` at the door, before anything is written:

- **`pending_key`** — the two answer "what happens to a duplicate?" with
  opposite answers (hand back the existing job for the life of the row, vs.
  raise and then re-arm at the claim). Pick one; see
  [writing-jobs.md § Choosing your dedupe primitive](writing-jobs.md#choosing-your-dedupe-primitive).
- **`debounce_key`** — the third answer to the same question (move the job and
  rewrite its arguments).
- **`waitfor_job` / `waitfor_group`** — an identified enqueue may return a job
  it did **not** create, and that job carries whatever dependency the enqueue
  that really made it asked for. Your edge would silently not be applied and
  the work would run unordered. Give the identity to the job that does the
  work and let an unidentified waiter depend on it.
- **A DAG node** (`DAGBuilder.add(..., idempotency_key=...)`, or a declared
  node) — a run's jobs are created together with the run, and an identity
  that already exists names a job the run did not create. Enqueue the
  identified job separately and have the work that needs it wait on it.

Identity is also **not** a batch option: `enqueue_batch()` returns one id per
row in order, and an identity that already exists has no row in that INSERT to
return, so it is refused rather than silently dropped.
An enqueue inside your open transaction **does** accept it, and it behaves
exactly as it does elsewhere: the identified statement runs inside your
transaction, returns
the existing job's id when the key is already held (discarding the row it would
have created), and its retry loop — which exists because a conflicting writer
committing after your snapshot leaves the statement with nothing to return —
re-runs inside that transaction, so it converges at `READ COMMITTED` and cannot
above it.

### 4c. Debouncing a burst (`debounce()`)

```python
job_id, created = await client.debounce(
    job_name, *, key, period, cap_seconds=None, **enqueue_options_and_kwargs
)
```

Collapse a burst of equivalent enqueues onto **one** job that runs once the
burst stops. The first call with a quiet `key` enqueues an ordinary job
parked `period` seconds in the future; every call after it, while that row is
still queued, **bounces** the row instead of writing another — `run_at`
moves to now + `period`, and the row's kwargs are replaced with this call's.
"Now" is the database's `now()` throughout — the parking, every bounce and the
cap are measured by the statements, never on the caller's clock — because a
claim judges the parked `run_at` on the database's clock.

```python
# nine edits in three seconds, one re-index -- of the last revision
job_id, created = await client.debounce(
    "myapp.jobs.ReindexDocument",
    key=f"reindex:{doc_id}",
    period_seconds=5.0,
    cap_seconds=30.0,
    doc_id=doc_id,
    revision=revision,
)
```

**Returns** `(job_id, created)`, the same shape and the same meaning as
`enqueue_identified()`: `created` is True only for the call that opened the
window.

**Parameters**

- `key` (str): your name for the burst. The row holds it while it is
  `queued`; a worker claiming the job releases it.
- `period` (float): the quiet window in seconds. It **restates** the wait
  rather than extending it, so a bounce asking for a shorter period pulls the
  job in — the last caller to bounce decides when it fires.
- `cap` (float | None): the longest the job may be deferred, measured from
  the **first** call. Written to the row, so bounces from other processes
  respect it even though they never saw it; a later call passing a different
  `cap` does not change the window it joined. `None` means an endlessly
  bounced key is deferred indefinitely — a legitimate choice for work that is
  worthless until the burst really stops, and a starvation bug otherwise.
- everything else `enqueue()` takes, plus the job's kwargs.

**Last writer wins on the arguments**, and that is the feature: the collapsed
job runs the freshest input. It also means `debounce()` is only for work
whose latest arguments are the right ones. Work that must run with the
arguments it was first submitted with wants `pending_key`.

**What it refuses**, all with `ValueError`:

- `idempotency_key` or `pending_key` in the same call. The three keys answer
  "what happens to a duplicate?" differently — return the existing job,
  refuse the duplicate, move the existing job — and a row carrying two of
  them would have to do two of those at once.
- `waitfor_job` / `waitfor_group`. A dependent job is inserted `waiting`, and
  the collapse window is held by a `queued` row, so nothing would ever
  collapse.
- a `key` already naming a job of a **different** class, exactly as
  `idempotency_key` does, and the parked row is left untouched when it happens.
- a non-positive `period` or `cap`, and a `priority` above the worker ceiling
  (see [Priority, and the ceiling](#5-priority-and-the-ceiling)).

It is also **not** a batch option: collapsing is a bounce-or-insert pair of
statements and `enqueue_batch()` is one INSERT with no bounce in front of it,
so a key already held would fail the batch rather than collapse into it.

**The window closes at the claim, not at `run_at`.** A duplicate arriving
after the wait has elapsed but before any worker has taken the row still
collapses onto it — the work has not started. Once a worker does claim it,
the key is free and the next burst opens a new window while the collapsed job
runs. That release is permanent: a job that failed and is retrying is queued
again, but it is not bounceable, so a burst collapses onto the open window
rather than onto a job that is already on its second attempt. The row keeps
the key as **provenance** — `hyper jobs jobs inspect` still names the window a
finished job came out of, and says the window is closed.

`hyper jobs jobs why` reports a parked debounced job as `deferred` and names
the key, when it fires, and what caps it — and says nothing about debouncing
for a retried one, whose deferral is ordinary backoff.

### 5. Priority, and the ceiling

Priority is a **finishing position**, not a rating: `priority=1` means
"first" the way it does in a race, and the big numbers are the ones that
wait. Sorting the calls by the number sorts them by when they run.

```python
await client.enqueue("myapp.jobs.UrgentTask", priority=10)  # runs first
await client.enqueue("myapp.jobs.ProcessData", priority=100)  # the default
await client.enqueue("myapp.jobs.BackgroundCleanup", priority=900)  # runs last
```

Each worker also has a **ceiling** — `hyper jobs worker --priority-ceiling`, default 1000 — and
claims only `priority <= ceiling`. Past it, a bigger number stops meaning
"later" and starts meaning "never": the job is never claimed, never fails,
never retries and never reaches the dead letters, and no age check looks at `queued`.

The client closes that at the call site rather than letting you find out
months later:

```python
await client.enqueue("myapp.jobs.Whenever", priority=5000)
# ValueError: priority 5000 is above the worker priority ceiling (1000):
# workers claim only jobs with priority <= their ceiling, so this job would sit
# 'queued' forever -- no error, no retry, no dead letter. LOWER numbers are MORE
# urgent, so least-urgent work wants a priority just UNDER the ceiling
# (e.g. 900), not a large one. If this deployment really runs its workers
# with `hyper jobs worker --priority-ceiling 5000` (or higher), declare it once:
# JobClient(database, priority_ceiling=5000).

await client.enqueue("myapp.jobs.Whenever", priority=1000)  # fine: the least urgent
```

A refused enqueue writes nothing.

**Raising the ceiling takes both halves.** The ceiling belongs to the worker
fleet and nothing about it is visible over a connection, so the client takes
it as a _declaration_ rather than trying to observe it:

```bash
hyper jobs worker --queue backfill --priority-ceiling 5000            # the workers that will claim it
```

```python
client = JobClient(app_db, priority_ceiling=5000)
# or: await JobClient.create(priority_ceiling=5000)
# or, for one call only:
await client.enqueue("myapp.jobs.Whenever", priority=5000, priority_ceiling=5000)
```

Declaring it on the client alone writes a job no default-ceiling worker will
claim; raising it only on the workers leaves the client refusing to feed
them. `set_priority()` is validated against the same ceiling, for the
same reason.

### 6. Multi-Tenant Jobs

Three options, each with one meaning — and `uid` is none of them:

| You want                                                     | Option                                       |
| ------------------------------------------------------------ | -------------------------------------------- |
| the job to run **inside** a tenant (`get_tenant()`, tenant-scoped queries) | `tenant=TenantRef(...)` — by default the enqueuing request's own |
| one tenant's burst not to starve the others                  | `lane=f"tenant:{tid}"` on a queue with `hyper jobs queues limits Q --max-active-jobs N --lane-limits` (N in flight **per** lane) |
| a cap on one caller's live jobs                              | `owner=f"user:{uid}"` on a queue with `max_pending_per_owner` (`OwnerLimitExceeded` past it) |
| to find a user's jobs later                                  | `uid=user.id` or `tags={"customer": "acme"}` — labels, nothing more |

```python
from hyperdjango.tenancy import TenantRef

job_id = await client.enqueue(
    "myapp.jobs.GenerateReport",
    queue="reports",  # ONE queue the fleet staffs
    tenant=TenantRef(tenant.id),  # runs inside this tenant
    lane=f"tenant:{tenant.id}",  # its own fair-share lane
    owner=f"user:{user.id}",  # counted against the per-owner cap
    uid=user.id,  # a label, for `jobs list --uid`
    report_type="monthly",
)
```

Do not give each user or tenant a queue of their own (`queue=f"user_{id}"`):
a worker serves only the queues it was started on, so a queue nobody
staffs is never run — its jobs wait forever — and staffing one per tenant
does not scale. Fairness between tenants on one queue is what
`lane` is for ([OPERATIONS.md §
lane_limits](OPERATIONS.md#lane_limits-the-same-limits-per-tenant)).

### 7. Capability-Based Routing

Route jobs to workers with specific capabilities.

```python
# GPU-required jobs
await client.enqueue(
    "myapp.jobs.TrainModel", capability="gpu", model="resnet50", dataset="imagenet"
)

# High-memory jobs
await client.enqueue(
    "myapp.jobs.ProcessLargeDataset", capability="high-memory", dataset_size="100GB"
)

# Geolocation-specific
await client.enqueue("myapp.jobs.SyncData", capability="us-west", region="us-west-1")
```

### 7b. Pinning work to a code version

A rolling deploy replaces the code under jobs that are already in flight. For
most work that is fine, and for a durable (DXE) job whose checkpoints were
written by the old build it is usually fine too — `NondeterminismError` catches
a resumed job whose step sequence really did change. When a deployment cannot
accept the risk, it says so on the job:

```python
# this job's remaining work belongs to THIS build
await client.enqueue(
    "myapp.jobs.MigrateTenant", app_version="2026.07.28+a1b2c3d", tenant="acme"
)
```

and starts its workers advertising the same version:

```console
$ hyper jobs worker --queue default --app-version 2026.07.28+a1b2c3d
```

**One rule: the job opts in.** A job with an `app_version` is claimed only by
a worker advertising that exact version. A job **without** one — the default —
is claimed by every worker, versioned ones included, so turning this on never
stops a fleet draining its ordinary backlog mid-deploy. There is no worker-side
"only take matching work" flag, because that would make claimability a matrix
of two settings instead of one rule.

Declare it once for a deployment that pins everything: in the config file the
workers read (`app_version = "..."`, which `hyper jobs worker --app-version` defaults to), and
on the client, which takes it as an argument:

```python
client = JobClient(app_db, app_version="2026.07.28+a1b2c3d")  # every enqueue
client = await JobClient.create(app_version="2026.07.28+a1b2c3d")
```

A per-call `app_version=` overrides the client's, so a deployment that wants
_most_ work unpinned leaves the client unset and pins the individual jobs.

**What keeps the pin:** `retry`, `rerun` and dead-letter retry — they requeue the same
row to re-execute the same code. **What does not:** a fork, unless you ask
(`fork_job(..., app_version=...)`), because a fork is usually how work is
re-run under _new_ code and inheriting the old pin would strand it. Jobs minted
by a recurring schedule are never pinned: a schedule describes recurring work,
not a deployment.

**Stranding is loud, in four places.** Nothing can refuse a pin at enqueue
time — the fleet it has to match is whatever is running when the job is finally
claimed — so a job pinned to a build nobody runs is reported by `hyper jobs
doctor`'s `unclaimable` check, explained by `hyper jobs jobs why ID` as
`app_version_unmet` with the versions the fleet _does_ run, logged once a
minute by every idle worker on that queue, and counted by
`hyperdjango_jobs_unclaimable{queue,reason}` on `GET /metrics` — that same sweep as
a gauge, and the only series that moves for a stranded job, so alert on it
above 0. Two remedies, either of which frees it:

```console
$ hyper jobs worker --queue default --app-version 2026.07.01          # run what it asked for
$ hyper jobs jobs set-app-version 48821 2026.07.28       # or repin it
$ hyper jobs jobs set-app-version 48821 --clear          # or unpin it
```

From code, `client.update_job_app_version(job_id, version_or_None)` does the
same for a **queued or waiting** job.

### 8. Job Tags

Find jobs by something _your application_ means — which customer, which
region, which nightly batch — rather than by queue and job class.

```python
job_id = await client.enqueue(
    "myapp.jobs.GenerateReport",
    tags={"customer": "acme", "region": "eu-west-1", "batch": 42},
    report_type="monthly",
)

# Every job for one customer, whatever else it is tagged with
jobs = await client.search_jobs(tags={"customer": "acme"})

# Narrow it: several pairs mean AND
jobs = await client.search_jobs(tags={"customer": "acme", "region": "eu-west-1"})
```

From the command line:

```bash
hyper jobs jobs list --tag customer=acme
hyper jobs jobs list --tag customer=acme --tag region=eu-west-1
hyper jobs jobs list --tag batch=42          # matches the NUMBER 42
hyper jobs jobs list --tag 'batch="42"'      # matches the STRING "42"
```

**Tags are not `admin_data`.** Both are yours, but `admin_data` is free-form
annotation that nothing filters on, so it is not indexed (indexing it would
tax every enqueue to make no query faster). `tags` are labels you filter by,
and they _are_ indexed.

**Tags are not `uid`.** `uid` is a single BIGINT, so it answers "which
tenant" and nothing else. Reach for it when integer tenancy is the whole
question: it is narrower, cheaper, and already there. Reach for `tags` when
you need more than one dimension, or a value that is not an integer.

**What the database records.** Each tag is a row of `jorb_tag` — the key,
its kind, and the value in the column of that kind (`text_value`,
`int_value`, `float_value`, `bool_value`; a `None` tag sets none) — written
in the same statement as the job row, copied by a fork, and deleted with the
job. Every read (`get_job()`, `search_jobs()`, `get_jobs()`, the admin
API, `hyper jobs jobs inspect`) gives them back as the mapping you passed.

Rules, all enforced at enqueue time with a `ValueError` (and the same rules
refuse a search no tag could match):

- keys are non-empty strings of at most `MAX_KEY_LENGTH` (256) characters;
- values are strings (at most `MAX_TAG_VALUE_LENGTH`, 256 characters),
  integers (64-bit), floats, booleans or `None` — no nested objects or
  arrays, because they cannot be expressed as `--tag key=value` and a tag
  you cannot filter by is not a tag;
- at most `MAX_TAGS` (64) tags per job: they are labels, not a payload;
- **a value matches its own type only**: the string `"1"`, the integer `1`,
  the float `1.0` and `True` are four different tags, and each comes back
  as exactly what went in. `{"note": None}` finds a job tagged `note=None`,
  not jobs without a `note` tag;
- matching is **every pair given**: asking for `{"customer": "acme"}` finds
  a job tagged with customer _and_ region _and_ batch. Extra tags never
  disqualify a job.

An untagged job costs nothing extra: its enqueue is the same bare INSERT it
always was, and only a tagged one runs the statement that also writes its
tag rows. A search is answered by `jorb_tag_lookup_idx`, one index range per
pair. `pyjobby_tests/test_job_tags.py` holds the plans;
`pyjobby_tests/test_job_tags_throughput.py` measures what tagging costs a
write.

---

## State Machines

A long-running workflow with named states — an order, an onboarding, an
approval, anything that waits for the outside world between steps — is a
[durable state machine](STATECHARTS.md). It is an ordinary job, so everything
above still applies; what follows is the vocabulary that makes driving one
readable.

### Starting one

```python
from myapp.orders import Order  # a StateMachineJob subclass

order = await client.start_machine(Order, kwargs={"customer": 42})
print(order.id)  # an ordinary job id
```

Pass the class when you can import it: the handle then holds the transition
table and can check events locally. `client.start_machine("myapp.orders.Order")`
works when you only have the name, at the cost of those checks.

Machines default to a **`machines` queue**. They park waiting for events, and
a worker parked on a machine is a worker not running ordinary jobs — so keep
them off the queues that serve your latency-sensitive work. Pass `queue=` to
choose another.

### Driving one

```python
await order.send("paid", amount=100)  # payload is yours
state = await order.wait_for_state("shipped", "refunded", timeout=600)
result = await order.result()  # whatever the machine's job returned
```

`wait_for_state()` waits for a **state**, not a transition, so it returns
immediately if the machine is already there — and raises rather than hanging
if the machine crashes or is cancelled on the way.

### Why `send()` refuses events

```python
await order.send("packed")
# UnhandledEventError: machine 41 is in 'awaiting_payment', which has no
# transition for 'packed'; it accepts ['cancel', 'paid']
```

This is not a nicety borrowed from in-process FSM libraries. There, an
unhandled event raises on the machine's thread and your event is still in your
hand. Here the event travels through a durable mailbox, and the machine
_consumes_ the message and checkpoints having consumed it whether or not any
transition fires. An event sent to the wrong state is not deferred, not
re-queued and not returned — it is gone, and the only symptom is that nothing
happened.

The check costs one read of the machine's state. Ask directly with
`await order.may("paid")`, or skip it with `send(..., check=False)` when you
are deliberately racing the machine or do not have the class.

### Reconnecting to one

A machine outlives the process that started it — usually by a lot. The normal
case is a handle rebuilt from an id you stored:

```python
order = client.machine(order_id, Order)  # cheap, no I/O
await order.send("cancel")
```

### Inspecting one

```python
await order.state()  # "packing"
await order.history()  # this turn's transitions, from jorb_step
order.diagram()  # Mermaid, rendered from the declaration
```

`history()` is the _current turn_: the machine compacts its checkpoint log at
each turn boundary so that replay stays bounded no matter how long it lives
(see [DXE.md](DXE.md#bounding-replay-compact)). For a permanent audit trail,
publish one — as machine events, or into your own table from inside a
`transaction()`.

### Synchronously

`SyncJobClient` mirrors JobClient's async surface, blocking, for scripts and
cron jobs — every method above except the one marked "async only"
(`enqueue_handle`) exists on it under the same name, with the same parameter
names and defaults (held complete and signature-identical by mirror tests).
It owns a private event loop and a `JobClient` on its own `Database`:
`SyncJobClient(url=None, *, min_size=None, max_size=None, priority_ceiling=1000,
app_version=None, owner_admission_timeout_seconds=None)`, with no URL meaning the
platform's database. Machines come back as `SyncMachine`:

```python
with SyncJobClient() as client:
    order = client.start_machine(Order)
    order.send("paid", amount=100)
    order.wait_for_state("shipped", timeout=600)
```

---

## Advanced Usage

### Sharing the application's Database

The client takes the platform `Database` the application already runs on, so
a web app's ORM and its job client share one pool:

```python
from hyperdjango.database import Database

app_db = Database(
    "postgresql://app_user:secret@db.example.com:5432/jobs_prod",
    min_size=10,
    max_size=50,
)
await app_db.connect()

client = JobClient(app_db)
try:
    await client.enqueue("myapp.jobs.ProcessData")
finally:
    await client.close()  # the client's subscriptions; app_db stays connected
```

Statement timeouts, TCP keepalive and the rest of the connection's behaviour
are the platform `Database`'s settings, not the client's.

### The transactional outbox

The platform's transactions are scoped to the flow that opened them, so an
enqueue made while your transaction is open is part of it — the job exists
if and only if the transaction commits:

```python
async with client.db.transaction():
    await client.db.execute("INSERT INTO orders (ref) VALUES ($1)", ref)
    await client.enqueue("myapp.jobs.FulfillOrder", ref=ref)
```

The transaction may be open on `client.db` or on any other `Database` handle
onto the same database (the application's own, beside the client's); the job
row is written on the connection that transaction holds. One open on a
different database raises `CrossDatabaseEnqueue` (a `ValueError`, exported
from the job engine): the row cannot be part of it, so enqueue after the commit or
open the transaction on the client's database. Every verb that enqueues
(`enqueue`, `enqueue_identified`, `debounce`, `enqueue_batch`, the pipelines
and the fan-out) joins the same way; [EXAMPLES.md](EXAMPLES.md#4-the-transactional-outbox) has the
executed example.

### Error Handling

Database errors are the platform's classes (`hyperdjango.db`:
`DatabaseError`, with `OperationalError` for a lost or refused connection
and `IntegrityError` for a constraint). A pending-key collision never
reaches you as one of those — it is `PendingKeyHeld`.

```python
import asyncio

from hyperdjango.db import OperationalError
from hyperdjango.jobs import PendingKeyHeld


async def enqueue_with_retry(client, job_name, max_attempts=3, **kwargs):
    """Enqueue job with retry logic"""

    for attempt in range(max_attempts):
        try:
            return await client.enqueue(job_name, **kwargs)

        except PendingKeyHeld as held:
            # Pending key collision - a queued job already holds it
            print(f"Job already queued (pending_key: {held.pending_key})")
            return None

        except OperationalError as e:
            # Database connection error
            if attempt < max_attempts - 1:
                await asyncio.sleep(2**attempt)  # Exponential backoff
                continue
            raise

        except Exception as e:
            # Other errors
            print(f"Failed to enqueue job: {e}")
            raise
```

### Monitoring Queue Health

```python
async def monitor_queues(client, queues=["default", "emails", "processing"]):
    """Monitor queue health and alert on issues"""

    for queue in queues:
        stats = await client.queue_stats(queue)
        depth = await client.queue_depth(queue)

        # Alert if queue is backing up
        if depth > 1000:
            print(f"ALERT: Queue '{queue}' has {depth} jobs waiting!")

        # Alert if many crashes. dead-lettered/finished are counted within
        # queue_stats' window (default: the last hour), so this is a RECENT
        # crash rate, not an all-time one. Divide by all terminal jobs in the
        # window (dead_lettered + finished), not by finished alone.
        terminal = stats["dead_lettered"] + stats["finished"]
        crash_rate = stats["dead_lettered"] / max(terminal, 1)
        if crash_rate > 0.1:  # > 10% crash rate
            print(f"ALERT: Queue '{queue}' has {crash_rate:.1%} crash rate!")

        # Print stats
        print(f"Queue: {queue}")
        print(f"  Queued: {stats['queued']}")
        print(f"  Running: {stats['running']}")
        print(f"  Finished: {stats['finished']}")
        print(f"  Dead-lettered: {stats['dead_lettered']}")
        print()
```

### Bulk Operations

```python
async def bulk_enqueue_from_csv(client, csv_file, job_name):
    """Read CSV and enqueue jobs in batches"""

    import csv

    batch_size = 1000
    batch = []

    with open(csv_file) as f:
        reader = csv.DictReader(f)

        for row in reader:
            batch.append((job_name, dict(row)))

            # Enqueue in batches of 1000
            if len(batch) >= batch_size:
                job_ids = await client.enqueue_batch(batch)
                print(f"Enqueued {len(job_ids)} jobs")
                batch = []

        # Enqueue remaining
        if batch:
            job_ids = await client.enqueue_batch(batch)
            print(f"Enqueued {len(job_ids)} jobs")


# Usage
await bulk_enqueue_from_csv(client, "data/orders.csv", "myapp.jobs.ProcessOrder")
```

---

## Performance Tips

### 1. Use Batch Operations

**❌ Slow (1000 round-trips):**

```python
for i in range(1000):
    await client.enqueue("myapp.jobs.ProcessItem", item_id=i)
```

**✅ Fast (1 round-trip):**

```python
jobs = [("myapp.jobs.ProcessItem", {"item_id": i}) for i in range(1000)]
await client.enqueue_batch(jobs)
```

### 2. One Client, One Pool

Build the client once and reuse it; better still, hand it the `Database`
the application already holds:

```python
# ❌ Opens (and closes) a whole Database pool for each job
for i in range(100):
    async with await JobClient.create() as client:
        await client.enqueue(...)

# ✅ Reuses the pool
async with await JobClient.create() as client:
    for i in range(100):
        await client.enqueue(...)
```

### 3. Pool Size

The platform sizes a `Database` pool when nothing says otherwise. A client
that opens its own can bound it:

```python
# For high-concurrency web servers
client = await JobClient.create(
    min_size=20,  # Keep 20 connections ready
    max_size=100,  # Allow bursts up to 100
)

# For low-concurrency batch scripts
client = await JobClient.create(min_size=2, max_size=5)
```

### 4. Queue Organization

Separate queues for different priorities:

```python
# High-priority queue
await client.enqueue("myapp.jobs.UrgentTask", queue="high-priority")

# Normal queue
await client.enqueue("myapp.jobs.NormalTask", queue="default")

# Background queue
await client.enqueue("myapp.jobs.Cleanup", queue="low-priority")
```

### 5. Minimize Metadata

Keep `kwargs` and `admin_data` lean:

```python
# ❌ Stores large data in database
await client.enqueue(
    'myapp.jobs.ProcessData',
    data={'huge': [... 1MB of data ...]}  # Don't do this
)

# ✅ Store reference instead
await client.enqueue(
    'myapp.jobs.ProcessData',
    data_key='s3://bucket/data/file123.json'  # Reference to data
)
```

---

## Complete Example: E-commerce Order Processing

```python
import asyncio
from hyperdjango.jobs.client import JobClient


class OrderProcessor:
    def __init__(self, client: JobClient):
        self.client = client

    async def process_new_order(self, order_id: int, items: list):
        """
        Process new order through multi-stage pipeline:
        1. Validate inventory
        2. Charge payment
        3. Ship items
        4. Send confirmation email
        """

        # Create pipeline for order processing
        pipeline_jobs = await self.client.create_pipeline(
            [
                (
                    "myapp.jobs.ValidateInventory",
                    {"order_id": order_id, "items": items},
                ),
                ("myapp.jobs.ChargePayment", {"order_id": order_id}),
                ("myapp.jobs.CreateShipment", {"order_id": order_id}),
                ("myapp.jobs.SendConfirmationEmail", {"order_id": order_id}),
            ],
            queue="orders",
            priority=200,
        )

        return pipeline_jobs

    async def process_bulk_shipments(self, order_ids: list):
        """
        Process bulk shipments in parallel, then generate manifest
        """

        items = [{"order_id": oid} for oid in order_ids]

        # Fan-out: Process shipments in parallel
        job_ids, group_id = await self.client.create_fan_out(
            "myapp.jobs.GenerateShippingLabel", items, queue="shipping", priority=150
        )

        # Fan-in: Generate manifest after all labels created
        manifest_job = await self.client.enqueue(
            "myapp.jobs.GenerateShippingManifest",
            waitfor_group=group_id,
            group_id=group_id,
            order_count=len(order_ids),
        )

        return {"label_jobs": job_ids, "manifest_job": manifest_job}

    async def schedule_abandoned_cart_reminders(self, cart_ids: list):
        """
        Schedule reminder emails for abandoned carts (24 hours later)
        """

        jobs = []

        for cart_id in cart_ids:
            # The per-job options dict carries each job's own pending_key,
            # so a cart already scheduled is not scheduled twice
            jobs.append(
                (
                    "myapp.jobs.SendAbandonedCartEmail",
                    {"cart_id": cart_id},
                    {"pending_key": f"cart_reminder:{cart_id}"},
                )
            )

        job_ids = await self.client.enqueue_batch(
            jobs,
            queue="emails",
            run_in_seconds=24 * 3600,  # a day after the database's now()
            priority=50,  # Low priority
        )

        return job_ids

    async def monitor_order_queues(self):
        """Monitor order processing queues"""

        for queue in ["orders", "shipping", "emails"]:
            stats = await self.client.queue_stats(queue)
            depth = await self.client.queue_depth(queue)

            print(f"\nQueue: {queue}")
            print(f"  Depth: {depth}")
            print(f"  Running: {stats['running']}")
            print(f"  Dead-lettered: {stats['dead_lettered']}")


# Usage
async def main():
    async with await JobClient.create() as client:
        processor = OrderProcessor(client)

        # Process new order
        order_jobs = await processor.process_new_order(
            order_id=12345, items=[{"sku": "ABC", "qty": 2}, {"sku": "XYZ", "qty": 1}]
        )
        print(f"Order pipeline: {order_jobs}")

        # Process bulk shipments
        shipment_result = await processor.process_bulk_shipments(
            order_ids=list(range(1000, 2000))
        )
        print(f"Shipment jobs: {len(shipment_result['label_jobs'])}")

        # Schedule cart reminders
        reminder_jobs = await processor.schedule_abandoned_cart_reminders(
            cart_ids=[111, 222, 333]
        )
        print(f"Scheduled {len(reminder_jobs)} reminders")

        # Monitor queues
        await processor.monitor_order_queues()


if __name__ == "__main__":
    asyncio.run(main())
```

---

## Next Steps

- See [ADMIN_TOOLS.md](ADMIN_TOOLS.md) for CLI and web interface documentation
- See [RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md) for cron-based scheduling
- See [ARCHITECTURE.md](ARCHITECTURE.md) for system design
- See [examples/](../examples/) for more real-world usage patterns
