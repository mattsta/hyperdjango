# Jobs: the engine reference

The reference for the platform's job engine, `hyperdjango.jobs`: durable jobs
in PostgreSQL, workers in your application's processes or in a fleet of
their own, cron and interval schedules, durable execution. Start with
[Jobs](../../../docs/jobs.md) for the application's view (a queue, an
enqueue, a schedule, what it reports); every document below goes deeper.
Each entry is a file you can open.

## Where to start

| If you want to…                       | Read                                       |
| ------------------------------------- | ------------------------------------------ |
| add durable work to an application    | [Jobs](../../../docs/jobs.md)              |
| understand how the engine is shaped   | [ARCHITECTURE.md](ARCHITECTURE.md)         |
| get it running in production          | [deployment-guide.md](deployment-guide.md) |
| look up a setting, key or flag        | [Jobs configuration reference](../../../docs/jobs-configuration.md) |
| write your first job                  | [writing-jobs.md](writing-jobs.md)         |
| submit jobs from your application     | [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md)     |
| see whole applications, not snippets  | [EXAMPLES.md](EXAMPLES.md)                 |
| run a graph of jobs (DAGs, backfills) | [DAGS.md](DAGS.md)                         |
| declare data assets, their lineage and automation | [ASSETS.md](ASSETS.md) |
| move pipelines over from Airflow or Dagster | [COMING_FROM_AIRFLOW.md](COMING_FROM_AIRFLOW.md), [COMING_FROM_DAGSTER.md](COMING_FROM_DAGSTER.md) |
| model a workflow as a state machine   | [STATECHARTS.md](STATECHARTS.md)           |
| run and watch the fleet               | [OPERATIONS.md](OPERATIONS.md)             |
| answer an alert                       | [OPERATIONS.md § Runbooks](OPERATIONS.md#runbooks) |
| find out why something is broken      | [TROUBLESHOOTING.md](TROUBLESHOOTING.md)   |
| test code that enqueues or runs jobs  | [TESTING.md](TESTING.md)                   |

## The documents

### Understanding it

1. **[ARCHITECTURE.md](ARCHITECTURE.md)** — the components, the life of a
   job, why claiming lives in the database (and what else it filters on:
   capabilities, code-version pins, fair-share lanes), the families of
   columns on `jorb`, the three dedupe keys and their indexes, the
   notification model, and liveness/fencing/recovery.
2. **[DXE.md](DXE.md)** — the Durable Execution Engine: checkpointed
   `step()`, `transaction()`, durable `sleep()`, events, mailboxes,
   streams, forking a job from a checkpoint prefix, and the invariant that
   a completed step never runs twice.
3. **[SCALE.md](SCALE.md)** — every measured number, what breaks first at
   1M jobs/hour, and the design decisions on the write path that were
   rejected and why. All of it reproducible with `hyper jobs bench`.

### Building on it

4. **[writing-jobs.md](writing-jobs.md)** — what goes _inside_ one job:
   `task()`, sync vs async vs generator, choosing a dedupe primitive,
   which durable primitive to reach for, which of result/event/stream/mail
   fits the conversation, the determinism obligation, timeouts, retries,
   tags, and a checklist for a new job class.
5. **[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md)** — the enqueue API in full:
   `JobClient`, every `enqueue()` option, batches, pipelines,
   fan-out/fan-in, the three dedupe keys (`pending_key`, `idempotency_key`,
   `debounce()`), reading a job's stream, forking, lanes, code
   version pins, priority and the worker ceiling.
6. **[EXAMPLES.md](EXAMPLES.md)** — complete applications: accept-now/
   work-later, an ETL pipeline, the transactional outbox, a rate-limited
   third-party API, human-in-the-loop, batch import, live-streamed output,
   and a multi-tenant report pipeline. Every complete example is executed
   against a real worker by `pyjobby_tests/test_examples_doc.py`.
7. **[RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md)** — cron schedules:
   schedules declared in code and reconciled on start, `hyper jobs
   scheduler`, timezones and DST, the five safety features
   (`disable_after_failures`, max concurrent, backpressure, jitter, pending keys),
   and the bounded catch-up after an outage (`backfill_limit`).
8. **[DAGS.md](DAGS.md)** — declared DAGs (`@dag`) and their runs: the
   definition a queue writes, the run context every job reads
   (`self.run`), triggers, DAG schedules, range backfills,
   `max_active_runs` / `max_active_jobs`, the run's gate and stored
   outcome, graph versions, and the CLI and admin API that operate them.
   Its complete example is executed by `pyjobby_tests/test_dags_page_example.py`.
   **[ASSETS.md](ASSETS.md)** — software-defined assets (`@asset`): the asset
   graph and its lineage, materializations and observations, asset partitions
   (time windows, static, dynamic, multi), checks, staleness and freshness,
   data-aware automation (and DAGs scheduled on asset updates), partition
   backfills and the asset catalog. Its complete example is executed by
   `pyjobby_tests/test_assets_page_example.py`.
   **[COMING_FROM_AIRFLOW.md](COMING_FROM_AIRFLOW.md)** and
   **[COMING_FROM_DAGSTER.md](COMING_FROM_DAGSTER.md)** — each tool's
   concepts mapped onto the engine's, a typical DAG (or asset project)
   translated line by line, and what the engine does instead of the parts it
   does not have. Every example of ours is executed by
   `pyjobby_tests/test_coming_from_*_examples.py`.
9. **[STATECHARTS.md](STATECHARTS.md)** — durable state machines: declaring
   one with `StateMachineJob`, driving it with the `MachineHandle` client
   API, and running the queue they live on. A machine survives a crash,
   fences a stale worker, runs each action once, and can wait months — all
   on the existing schema.

### Running it

10. **[deployment-guide.md](deployment-guide.md)** — install, the database,
   configuration, the processes to run, systemd, containers, Kubernetes,
   exposure, backup/restore and how to verify a deployment.
11. **[OPERATIONS.md](OPERATIONS.md)** — the runbook: the process
    inventory, `hyper doctor --category jobs` (alias `hyper jobs doctor`), the state machine, timeouts, abandoned job
    threads, live queue controls (including per-tenant `lane_limits`),
    priority and the worker ceiling, pinning work to a code version,
    retention, retry/re-run/fork, the alert rules, and the runbooks (lost
    workers, dead letters, circuits, schedules that stopped firing, a
    database restart or failover).
12. **[ADMIN_TOOLS.md](ADMIN_TOOLS.md)** — the reference for _what exists_:
    every `hyper jobs` command with real output, the web admin on the service
    front, and the
    `AdminAPI` Python interface.
13. **[TROUBLESHOOTING.md](TROUBLESHOOTING.md)** — the symptom index. Start
    at `hyper jobs doctor`, then jump to the entry for what you are seeing.
14. **[WEBSOCKET_DASHBOARD.md](WEBSOCKET_DASHBOARD.md)** — the front's live
    feed (`/ws`) and the dashboard it serves at `/live`: live aggregates, per-job watches, and the
    demand-gated channels behind them.

### Changing it

15. **[TESTING.md](TESTING.md)** — testing your own jobs (a job under a
    test database, driving a declared schedule, the fixtures) and running
    the engine's suite through `hyper-test`
    (each file on its own schema of the run's database), the shared
    fixtures and helpers (`live_worker`, `wait_for_job_state`, the fault and
    plan helpers), how to measure, and why coverage is a diagnostic rather
    than a target.
16. **[The schema itself](../../../hyperdjango/jobs/models.py)** — the
    models, the one declaration `hyper setup` builds, commented end to end,
    including the measurements behind the indexes and autovacuum settings.

Configuration has a generated reference — every `JOB_ENGINE_*` platform setting,
`jobs.toml` key, `JOBS_<KEY>` variable, flag and `JobQueue` field with its
unit and default: [Jobs configuration
reference](../../../docs/jobs-configuration.md).
[deployment-guide.md § Configuration](deployment-guide.md#configuration)
explains which process reads what. (`services/pyjobby/jobs.toml` is the
bundled service's annotated copy.)

## Quick Reference

### Essential Files

- `hyperdjango/jobs/pj.py` - the worker: claiming, execution, state transitions
- `hyperdjango/jobs/client.py` - `JobClient`, the enqueue side
- `hyperdjango/jobs/enqueue_rules.py` - what an enqueue will and will not accept: the bounds, the validators and the refusal messages, in one import-free module every writer reaches — and the one import path for them (`from hyperdjango.jobs.enqueue_rules import ...`)
- `hyperdjango/jobs/lifecycle.py` - the job state machine, declared: the states, the legal transitions, and the state sets the SQL guards are built from
- `hyperdjango/jobs/models.py` - the schema: every table, index, constraint, function, trigger and view, as models (`MODELS`), with the PL/pgSQL bodies in `hyperdjango/jobs/sql/functions/`; `hyper setup --app services.pyjobby.app:app` (or `hyper jobs db setup`) builds it
- `hyperdjango/jobs/schema.py` - the schema on a live database: `install()` (the platform's `setup_schema` over the models), `status()` (how it differs, read-only), `installed()` (the readiness check), and the remedy every "schema not installed" message names
- `hyperdjango/jobs/dxe.py` - Durable Execution Engine semantics and SQL
- `hyperdjango/jobs/monitor.py` - the reaper (timeouts, dead-worker reclaim, retention)
- `hyperdjango/jobs/metrics.py` - every `hyperdjango_jobs_*` Prometheus series, as the platform's scrape-time collectors (`register_jobs_collectors(database)`), and the typed readers `/api/stats` shares with them
- `services/pyjobby/jobs.toml` - the bundled service's configuration (TOML, read as data — never executed)

### Common Commands

```bash
# Every command connects to the jobs database: --database, else the
# JOB_ENGINE_DATABASE_URL setting (HYPER_JOB_ENGINE_DATABASE_URL), else the platform's
export DATABASE_URL=postgresql://user:password@localhost:5432/jobs

# Build the schema the models declare, or bring an existing one to it
hyper jobs db setup
hyper jobs db status

# Is the platform healthy? (exits 1 on any FAIL, so it works as a CI gate)
hyper jobs doctor               # alias of: hyper doctor --category jobs

# Start workers: --workers is PER --queue, so this is 4 workers on `default`
# (threads of one process; add --isolation processes for a process each)
hyper jobs worker --queue default --workers 4 --jobs myapp.jobs --config ./jobs.toml

# The monitor (timeouts, dead-worker recovery, retention) and the scheduler:
# needed when no application process on this database runs a JobQueue,
# whose housekeeping thread runs both
hyper jobs monitor --config ./jobs.toml
hyper jobs scheduler --config ./jobs.toml

# One job by hand, and what to do with the ones that failed for good
hyper jobs jobs enqueue myapp.jobs.SendReceipt --queue default --kwargs '{"order_id": 7}'
hyper jobs dead-letters list
hyper jobs dead-letters retry --queue default --dry-run

# The web admin UI and the live dashboard are the service front's (signed
# in, RBAC):
uv run hyper service run pyjobby   # prints the front's URL; the dashboard is its /live

# ...or each as a server of its own, behind the same sign-in and API keys
hyper jobs web --config ./jobs.toml --port 8081
hyper jobs ws --config ./jobs.toml --port 8082 --snapshot-interval-seconds 2

# View help
hyper jobs worker --help

# Check version: the platform's (the engine has none of its own)
hyper jobs version
```

### Job Submission Template

```python
from hyperdjango.jobs import JobClient


async def submit_job(job_name: str, **kwargs):
    async with await JobClient.create() as client:  # the platform's database
        return await client.enqueue(job_name, queue="default", **kwargs)
```

Enqueue through the client rather than with a hand-written `INSERT`: the
client validates what the database cannot reject on its own — a `priority`
above the worker fleet's ceiling, an unusable `on_timeout`, tag values that
are not filterable — and a raw insert is the usual way an unclaimable row
gets into the table. Full API:
[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md).

### Job Class Template

```python
from hyperdjango.jobs import Job


class MyJob(Job):
    def task(self, arg1: str, arg2: int):
        # Your job logic here
        result = do_something(arg1, arg2)
        return {"status": "success", "result": result}
```

## Architecture at a Glance

```
hyper jobs worker → one process: --workers threads on EACH --queue named,
           each its own loop, each registers in jorb_worker
    ↓
Worker sleeps on LISTEN jorb_enqueued (poll is the fallback)
    ↓
Claim: jorb_claim() — FOR UPDATE SKIP LOCKED, enforcing jorb_queue
       (paused / max_active_jobs / rate_limit, per queue or per
       lane lane), skipping jobs whose capability or
       app_version this worker does not advertise, stamping
       claimed_at and bumping run_epoch
    ↓
claimed → running (records `started_at`; timeouts key off this)
    ↓
Load job class (the job registry, else an import from a [worker] jobs package) and bind DXE checkpoints
    ↓
Execute task(**kwargs) — steps/sleeps/events/messages are durable
    ↓
finished │ queued (same-row retry with backoff) │ dead_lettered (terminal: a dead letter)
         │ cancelled (operator request, delivered by NOTIFY)
    ↓
Wake dependents (waitfor_job / waitfor_group); every transition lands in
jorb_history; a monitor (hyper jobs monitor, or an app's embedded
housekeeping) reaps timeouts and jobs of dead workers
```

## Database Schema Summary

| Column              | Purpose                                                                                                                                                           |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`                | Primary key                                                                                                                                                       |
| `queue`             | Route jobs to specific workers                                                                                                                                    |
| `capability`        | A worker must advertise this to claim the job; NULL means anyone may                                                                                              |
| `app_version`       | Pin the job's remaining work to one build — only a worker advertising the same version claims it; NULL (the default) means any worker may                         |
| `state`             | Current status (queued → claimed → running → finished/dead_lettered)                                                                                                    |
| `priority`              | Priority as a finishing position: the **smallest** number is claimed first, and each worker claims only `priority <=` its own ceiling (`hyper jobs worker --priority-ceiling`, default 1000) |
| `run_at`         | Minimum start time                                                                                                                                                |
| `job_name`         | Python class path                                                                                                                                                 |
| `kwargs`            | Arguments (JSONB)                                                                                                                                                 |
| `result`            | Return value (JSONB)                                                                                                                                              |
| `error_backtrace`   | Stack trace on failure                                                                                                                                            |
| `waitfor_job`       | Dependency on specific job                                                                                                                                        |
| `waitfor_group`     | Dependency on job group                                                                                                                                           |
| `run_group`         | Group identifier for this job                                                                                                                                     |
| `pending_key`      | Unique key for singleton scheduling — among `queued` rows only, so it re-arms once the job is claimed                                                             |
| `idempotency_key`      | Caller-chosen at-most-once identity — unique in every state, for as long as retention keeps the row                                                               |
| `debounce_key`      | Caller-chosen name for a burst collapsed onto this row — unique among `queued` rows never claimed, so it is released for good when a worker claims the job        |
| `debounce_deadline_at` | The ceiling a bounce may not defer that row past, set by the first call of the burst; NULL when the caller asked for no cap                                       |
| `lane`     | The caller's fair-share lane (a tenant, a customer): inert until the queue sets `jorb_queue.lane_limits`, and then the queue's limits count per lane         |
| `schedule_id`       | The `jorb_schedule` row that fired this job; NULL for every direct enqueue                                                                                        |
| `forked_from`       | The job this one was forked from — lineage only, `ON DELETE SET NULL`, so a fork outlives the source retention reaps                                              |
| `tags`              | The caller's own labels -- not a column: `jorb_tag` rows, indexed for `search_jobs()` and `hyper jobs jobs list --tag`                                         |

## Example Workflows

### Simple Job

```python
# 1. Create job class
class SendEmail(Job):
    def task(self, to: str, subject: str):
        send_email(to, subject)
        return {"sent": True}


# 2. Start workers (2 threads of one process, both on `email`)
# $ hyper jobs worker --queue email --workers 2 --jobs job.email

# 3. Submit job
await client.enqueue(
    "job.email.SendEmail",
    queue="email",
    to="user@example.com",
    subject="Hello",
)
```

### Job Pipeline with Dependencies

```python
# Many units in parallel, then one job that runs when ALL of them finish.
items = [{"file": f} for f in ("a.jpg", "b.jpg", "c.jpg")]
job_ids, group_id = await client.create_fan_out("job.Thumbnail", items)

await client.enqueue("job.Aggregate", waitfor_group=group_id, expected=len(items))

# Execution: every Thumbnail runs in parallel
#            → when ALL of them finish, Aggregate runs
```

More of these, executed against a real worker on every test run:
[EXAMPLES.md](EXAMPLES.md).

## Performance Characteristics

Measured, not estimated, and all of it in one place:
**[SCALE.md](SCALE.md)** — what one job costs, what breaks first, sizing
per million jobs, and the reproduction commands (`hyper jobs bench`) for every
figure. It is the only set of numbers in this documentation, deliberately:
a second copy here would drift away from the benchmarks that produce them.

The two facts worth carrying out of it: enqueue is **not** the bottleneck
(measured throughput has roughly two orders of magnitude of headroom over
1M jobs/hour), and what breaks first is anything that has to read or retain
the _accumulated_ table — which is what retention exists for.

## Design Trade-offs

### Chosen: Simplicity over Raw Performance

**What we sacrificed**:

- Every state change writes to WAL
- FOR UPDATE SKIP LOCKED (not advisory locks)

Note that polling is _not_ on that list: enqueue fires a `NOTIFY` and an
idle worker wakes immediately. `--poll-interval-seconds` (5 s, jittered) is the
fallback for a missed wakeup, not the normal path.

**What we gained**:

- No pub/sub coordination outside the database
- One place to look when something is wrong: the tables
- Predictable behavior

### Chosen: PostgreSQL over Message Broker

**What we sacrificed**:

- Peak throughput vs Redis/RabbitMQ

**What we gained**:

- One dependency instead of two
- Durable by default
- Observable with SQL
- ACID guarantees, including enqueue-inside-your-own-transaction

## When to use jobs, and when tasks

**Jobs are the right tool** for work that must happen even if the process
that asked for it dies: a row in PostgreSQL, written in the caller's
transaction, run once across every process, retried, dead-lettered when its
retries are spent, resumable from its last checkpoint.

**Use an in-process task** (`@app.task`, [Tasks](../../../docs/tasks.md))
for a fire-and-forget side effect whose loss on a restart costs nothing: it
needs no table and no worker. The full decision table is on
[Jobs § Which background tool](../../../docs/jobs.md#which-background-tool).

**Not ideal for**: millions of tiny jobs per second (see [SCALE.md](SCALE.md)
for where the real ceilings are), sub-millisecond dispatch latency.

## Version

The engine is part of the platform and has no version of its own: a jobs
contract change is a platform change. `hyper jobs version` prints the
platform's version:

```console
$ uv run hyper jobs version
hyperdjango <the installed platform version>
```

A worker registers itself (`jorb_worker.version`) with the platform's
distribution version, which says exactly which code it runs.

There is no hand-maintained changelog here — `git log` is the record, and a
second copy of it in this file would only tell you what was true when
someone last remembered to update it.

## Next Steps

1. Read [ARCHITECTURE.md](ARCHITECTURE.md) for system design
2. Follow [deployment-guide.md](deployment-guide.md) to get it running
3. Study [writing-jobs.md](writing-jobs.md) to write your first job
4. Review [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md) for job submission
5. Work through [EXAMPLES.md](EXAMPLES.md) for whole applications
6. Check [DXE.md](DXE.md) for durable execution: checkpoints, fencing, exactly-once
7. Keep [ADMIN_TOOLS.md](ADMIN_TOOLS.md) and
   [TROUBLESHOOTING.md](TROUBLESHOOTING.md) open once it is running
