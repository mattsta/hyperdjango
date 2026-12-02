# Jobs: configuration reference

Every value the job engine (`hyperdjango.jobs`) can be configured with, where
it is written, and what reads it. The tables below are generated from the
declarations themselves (`scripts/gen_jobs_config_reference.py`); the prose
above them is the rules the tables follow.

## Where a value comes from

There are two kinds of knob, and one rule for spelling each in the
environment:

- **A platform setting** (`JOB_ENGINE_DATABASE_URL`, `JOB_ENGINE_LOG_LEVEL`, …) is read by
  every process on the jobs database, an application's embedded queues
  included, through the platform's settings tiers: the environment variable
  `HYPER_<NAME>` (`HYPER_JOB_ENGINE_LOG_LEVEL=DEBUG`), a Django setting, `.env`, the
  registry's default. The settings are named `JOB_ENGINE_*` so that no
  setting shares a name or a prefix with a `jobs.toml` variable.
- **A `jobs.toml` key** (`priority_ceiling`, `[worker] queue`, …) is read by
  the `hyper jobs` commands and the bundled front: the variable `JOBS_<KEY>`
  (a `[worker]` field: `JOBS_WORKER_<FIELD>`) overrides the file, and an
  explicit flag overrides both. `JOBS_*` is this namespace alone: a variable
  that names no key is refused by name.

`-c/--config` names the file (it must exist); without it, `./jobs.toml` is
read when there is one, else the environment and the defaults alone. **No
process needs a config file**: every key has a default and a variable. What a
`hyper jobs worker` must be told is which packages it may import job classes
from — `[worker] jobs`, `JOBS_WORKER_JOBS='["myapp.jobs"]'` or `--jobs
myapp.jobs` — or it refuses every row naming a class it has not already
loaded.

`hyper jobs worker --print-config` prints what a run would use — the
deployment's keys, the jobs database (password masked) and the `[worker]`
table — with each value's source after it (flag, variable, file, default,
setting).

**Which database.** One URL for every process:
`--database` (one command's run, used as given), else the
`JOB_ENGINE_DATABASE_URL` setting (`HYPER_JOB_ENGINE_DATABASE_URL`), else the
platform's database (`DATABASE_URL`) — with `jobs.toml`'s `[db_params]`
merged in. The deployment guide owns the details:
[Jobs: deployment § Which database](jobs/deployment-guide.md#which-database).

**An application's queue does not read `jobs.toml`** except for its
worker count and its housekeeping: a `JobQueue` is configured by its
constructor, it starts `[worker] workers` workers unless given `workers=`,
and its housekeeping thread's monitor sweeps by the deployment's
`[monitor]` table (its policy and its `monitor_interval_seconds`) and
liveness grace, and its scheduler passes every `[scheduler]
scheduler_interval_seconds` -- `JOBS_MONITOR_<FIELD>`,
`JOBS_SCHEDULER_<FIELD>` and `JOBS_LIVENESS_GRACE_SECONDS`, else
`./jobs.toml` **in the process's working directory**, else the defaults
(60 s grace), exactly as `hyper jobs monitor` and `hyper jobs scheduler`
read them; a constructor argument overrides each. An application started from elsewhere sees no file:
set `JOBS_LIVENESS_GRACE_SECONDS` in the environment of every process (or pass
`JobQueue(monitor=MonitorPolicy(liveness_grace_seconds=...))`) so the
monitors and every report judge a worker by the same grace.

## The values

<!-- BEGIN generated jobs configuration reference -->
<!-- regenerate: uv run python scripts/gen_jobs_config_reference.py --write -->

### Platform settings

Read by every process on the jobs database -- an application's queues,
`hyper jobs` commands, the front -- through the platform's settings tiers:
the environment variable `HYPER_<NAME>`, a Django setting, `.env`, the
default. Never from `jobs.toml`: the settings are `JOB_ENGINE_*` and the
file's variables `JOBS_*`, so no name is in both.

| Setting | Environment | Type | Default | Range | What it decides |
| ------- | ----------- | ---- | ------- | ----- | --------------- |
| `JOB_ENGINE_DATABASE_URL` | `HYPER_JOB_ENGINE_DATABASE_URL` | string | unset (the platform's database) | — | PostgreSQL URL of the database the job engine's tables live on, when it is not the application's own -- the ONE place it is named. Every hyper jobs command (unless given --database), the front, the doctor, JobClient.create() / .from_config(), an embedded JobQueue and EmbeddedWorkers use it; empty: the platform's database (DATABASE_URL). An enqueue riding a transaction on the application's database is then refused by name (CrossDatabaseEnqueue). |
| `JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS` | `HYPER_JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS` | number | `5` | 0.1 – 3600 | Seconds between writes of a RUNNING attempt's buffered log lines to jorb_log; the attempt's end writes the rest. What a reader of a running job's logs lags by, and what a worker that dies mid-attempt can lose. |
| `JOB_ENGINE_LOG_LEVEL` | `HYPER_JOB_ENGINE_LOG_LEVEL` | string | `INFO` | — | The lowest level a job's attempt log captures: a record the job logs below it is not kept (it still reaches the process's own sinks). |
| `JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` | `HYPER_JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` | integer | `1000` | 1 – 100000 | The lines one attempt of a job keeps in its attempt log (jorb_log): what the job logs through the platform logger while the attempt runs. Past it the OLDEST are dropped -- the worker's buffer and the table keep the newest this many -- and readers show how many earlier lines were dropped (hyper jobs jobs logs, GET /api/jobs/{id}/logs). Each line is at most hyperdjango.jobs.attempt_logs.MAX_LINE_CHARS characters. There is no unbounded setting: a job looping on a log call must not grow the table without limit. |
| `JOB_ENGINE_MAX_MAP_LENGTH` | `HYPER_JOB_ENGINE_MAX_MAP_LENGTH` | integer | `1000` | 1 – 100000 | The most child jobs one mapped DAG node (some_job.expand(arg=upstream)) may be expanded into: a run records the value when it is created (jorb_dag.max_map_length), and a mapped node whose upstream returns a longer list is dead-lettered naming both numbers instead of writing the children. The bound on a run's fan-out from one upstream result. |
| `JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS` | `HYPER_JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS` | number | `5` | 0.001 – 3600 | Seconds an enqueue naming an owner, on a queue with max_pending_per_owner, waits for that owner's admission lock -- held by another enqueue for the same owner until its transaction ends. Past it the enqueue is refused (OwnerAdmissionTimeout) and writes nothing, instead of stalling behind a transaction held open. JobClient(owner_admission_timeout_seconds=) overrides it per client. |
| `JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS` | `HYPER_JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS` | number | `10` | 0.1 – 3600 | Seconds an embedded job fleet's graceful stop (the application's shutdown sequence, EmbeddedWorkers.stop() / JobQueue.stop() without a timeout) waits for each worker to finish the job it is running. A worker still running past it is left to finish if the process lives on; if it exits, the monitor reclaims the job. The in-process task queue's own bound is TASK_SHUTDOWN_TIMEOUT_SECONDS. The application's shutdown hooks as a whole are bounded by SHUTDOWN_HOOK_BUDGET_SECONDS, so keep this under it. |

### `jobs.toml` top-level keys

Every top-level key comes before the first `[table]` header. The
variable `JOBS_<KEY>` overrides the file; an explicit flag overrides both.

| Key | Environment | Type | Default | What it decides |
| --- | ----------- | ---- | ------- | --------------- |
| `priority_ceiling` | `JOBS_PRIORITY_CEILING` | integer | `1000` | The priority ceiling the worker fleet runs with: `hyper jobs worker` claims at or under it unless `--priority-ceiling` says otherwise, and the scheduler, `web`, `ws`, `jobs enqueue` and `JobClient.from_config` refuse a job above it -- no worker would ever claim it. LOWER is MORE urgent. |
| `app_version` | `JOBS_APP_VERSION` | string | `""` | The application code version this deployment pins work to: `hyper jobs worker` advertises it (unless `--app-version`) and a producer built with `JobClient.from_config` stamps it on every enqueue. Empty pins nothing: every worker claims every job. |
| `liveness_grace_seconds` | `JOBS_LIVENESS_GRACE_SECONDS` | number | `60` | Seconds without a heartbeat before a worker counts as dead: `hyper jobs monitor` and an embedded queue's housekeeping requeue its jobs by it; the doctor, `/metrics`, the workers page and the live dashboard report by it. At least twice `[worker] heartbeat_interval_seconds`. |
| `snapshot_interval_seconds` | `JOBS_SNAPSHOT_INTERVAL_SECONDS` | number | `1` | Seconds between the live dashboard feed's aggregate snapshots (the feed's whole database cost): the bundled front and `hyper jobs ws` read it; `--snapshot-interval-seconds` overrides it for one server. |

`[db_params]` is a table of libpq connection parameters merged into the
jobs database's URL (see [PostgreSQL: connection URL
parameters](connecting.md#the-connection-url)); it has no variable.

### `[worker]`: what `hyper jobs worker` runs

Flags over `JOBS_WORKER_<FIELD>` over the file over the default; a list
is a TOML array in the variable (`JOBS_WORKER_QUEUE='["a", "b"]'`).
`hyper jobs worker --print-config` prints what a run would use and where
each value came from. An embedded queue builds its own settings from
`JobQueue` (below) and reads one key of this table: `workers`, its
count when it is given none.

| Key | Environment | Flag | Type | Default | What it decides |
| --- | ----------- | ---- | ---- | ------- | --------------- |
| `queue` | `JOBS_WORKER_QUEUE` | `--queue` | list of string | `["default"]` | Queue to process. Repeatable: EVERY named queue gets its own full set of --workers workers (2 queues x --workers 4 = 8 workers). Repeating the same name changes nothing. No worker is ever started on a queue you did not name. |
| `capabilities` | `JOBS_WORKER_CAPABILITIES` | `--capabilities` | list of string | `[]` | Capabilities these workers advertise (repeatable) |
| `workers` | `JOBS_WORKER_WORKERS` | `--workers` | integer | `4` | Workers to start PER --queue, each a thread of this one process or, with --isolation processes, a process of its own (total = this x the number of distinct queues named). The deployment's one count: an application's JobQueue(workers=None) starts this many too |
| `isolation` | `JOBS_WORKER_ISOLATION` | `--isolation` | `threads` · `processes` | `threads` | What holds the workers. 'threads': threads of this one process, sharing one interpreter, one database pool and one import of the job modules (the lighter fleet). 'processes': one OS process per worker, each with its own pool, supervised by this one -- a job that kills its interpreter (segfault, os._exit, OOM kill) or leaks memory takes down only its own worker, which is restarted with backoff while the monitor recovers its job, and no module state is shared between workers |
| `priority_ceiling` | `JOBS_WORKER_PRIORITY_CEILING` | `--priority-ceiling` | integer or `none` | unset: the deployment's priority_ceiling | Priority CEILING for these workers: they claim jobs whose priority is <= this and are blind to everything above it. LOWER priority is MORE urgent. Unset: the deployment's priority_ceiling |
| `app_version` | `JOBS_WORKER_APP_VERSION` | `--app-version` | string or `none` | unset: the deployment declares none: no version is advertised | APPLICATION code version these workers advertise: a job pinned to an app_version is claimed ONLY by a worker advertising the same one. Unset: the deployment's app_version |
| `sys_path` | `JOBS_WORKER_SYS_PATH` | `--sys-path` | list of string | `["."]` | Extra sys.path entries the job modules are imported from (repeatable) |
| `max_attempts` | `JOBS_WORKER_MAX_ATTEMPTS` | `--max-attempts` | integer | `10` | Attempts before a job is dead-lettered (state 'dead_lettered') when neither its enqueue nor its job class names max_attempts |
| `default_timeout_seconds` | `JOBS_WORKER_DEFAULT_TIMEOUT_SECONDS` | `--default-timeout-seconds` | number or `none` | `3600` | Deadline in seconds (fractional) of a job whose enqueue and class name none (1 hour); none: no timeout. 0 is refused |
| `poll_interval_seconds` | `JOBS_WORKER_POLL_INTERVAL_SECONDS` | `--poll-interval-seconds` | number | `5` | Seconds between job polls when idle (LISTEN/NOTIFY wakes workers sooner) |
| `job_threads` | `JOBS_WORKER_JOB_THREADS` | `--job-threads` | integer | `8` | Size of each worker's job-thread pool, and so how many ABANDONED threads (from timed-out synchronous jobs, which cannot be stopped) it tolerates before it stops claiming and logs that it is doing so |
| `heartbeat_interval_seconds` | `JOBS_WORKER_HEARTBEAT_INTERVAL_SECONDS` | `--heartbeat-interval-seconds` | number | `10` | Seconds between worker registry heartbeats (jorb_worker.last_seen_at). The deployment's liveness_grace_seconds judges death against this cadence and must stay comfortably above it |
| `jobs` | `JOBS_WORKER_JOBS` | `--jobs` | list of string | `[]` | A package (or module) job classes may be imported from: a row's job_name outside every one named here, and not already loaded by the process, is refused (repeatable). '*' alone imports ANY importable dotted path a row names (still refusing a non-Job): the original engine's behaviour, an explicit opt-in |
| `app` | `JOBS_WORKER_APP` | `--app` | string or `none` | unset: no application: these workers provide no resources, and a job whose task needs one is dead-lettered at claim, naming it | The application (module:variable) whose providers these workers inject into a task's resource parameters: the providers of the JobQueue it installs for each --queue (queue.provide), then its own (app.provide). Built once per worker process before the workers start, closed after they stop. Unset: no providers -- a job needing a resource is dead-lettered at claim, naming it |
| `reload` | `JOBS_WORKER_RELOAD` | `--reload` / `--no-reload` | boolean | `false` | Re-import a job's module when its source changes (development loop; off by default so production never re-executes module code on every job) |

### `[monitor]`: what `hyper jobs monitor` sweeps by

Flags over `JOBS_MONITOR_<FIELD>` over the file over the default, as
`[worker]`. An application's queue sweeps by the same table
(`JobQueue(monitor=...)` defaults to it, with the deployment's
`liveness_grace_seconds`), so a dedicated monitor and an embedded one
never sweep differently. The liveness threshold is the top-level
`liveness_grace_seconds`, never a monitor key: the doctor, `/metrics`,
the dashboard and the workers page judge by it too.

| Key | Environment | Flag | Type | Default | What it decides |
| --- | ----------- | ---- | ---- | ------- | --------------- |
| `monitor_interval_seconds` | `JOBS_MONITOR_MONITOR_INTERVAL_SECONDS` | `--monitor-interval-seconds` | number | `10` | Seconds between sweeps (the embedded monitor's interval too) |
| `claimed_grace_seconds` | `JOBS_MONITOR_CLAIMED_GRACE_SECONDS` | `--claimed-grace-seconds` | number | `300` | Age before a 'claimed' job counts as stuck and is requeued |
| `retention_days` | `JOBS_MONITOR_RETENTION_DAYS` | `--retention-days` | number | `30` | Delete terminal jobs (with their history, events, mailbox and checkpoints) older than this, plus the tables the job cascade cannot reach: emptied DAGs, schedule executions (each schedule keeps its latest) and retired worker registry rows. 0 keeps everything forever. |
| `checkpoint_retention_days` | `JOBS_MONITOR_CHECKPOINT_RETENTION_DAYS` | `--checkpoint-retention-days` | number | `1` | Delete the DXE checkpoints and streams of terminal jobs this long after they terminated, keeping the job itself. 0 keeps them as long as the job. |
| `retention_batch_size` | `JOBS_MONITOR_RETENTION_BATCH_SIZE` | `--retention-batch-size` | integer | `1000` | Rows deleted per retention batch (a cycle drains many batches) |
| `retention_max_seconds` | `JOBS_MONITOR_RETENTION_MAX_SECONDS` | `--retention-max-seconds` | number | `5` | Time budget per retention sweep per cycle. It drains its backlog until caught up or this runs out, so it can never delay timeout and dead-worker recovery. |
| `app` | `JOBS_MONITOR_APP` | `--app` | string or `none` | `none` | The application (module:variable) whose job modules, imported, declare the result stores (StoredResults) this monitor deletes stored results from when their job is gone. Unset: only the stores this process imports; rows of any other store are left for a monitor that declares it, and named in a warning. |

### `[scheduler]`: what `hyper jobs scheduler` runs

Flags over `JOBS_SCHEDULER_<FIELD>` over the file over the default.

| Key | Environment | Flag | Type | Default | What it decides |
| --- | ----------- | ---- | ---- | ------- | --------------- |
| `scheduler_interval_seconds` | `JOBS_SCHEDULER_SCHEDULER_INTERVAL_SECONDS` | `--scheduler-interval-seconds` | number | `5` | Seconds between scheduler passes: how late a schedule may fire (the embedded scheduler's interval too) |
| `priority_ceiling` | `JOBS_SCHEDULER_PRIORITY_CEILING` | `--priority-ceiling` | integer or `none` | unset: the deployment's priority_ceiling | The worker fleet's priority ceiling (`hyper jobs worker --priority-ceiling`). A schedule whose priority is above it is SKIPPED at fire time (a priority_ceiling row in its history) rather than minting jobs nobody will ever claim; a scheduler with a higher ceiling fires it. Unset: the deployment's priority_ceiling |

### An application's queue: `JobQueue(...)`

`hyperdjango.jobs.queue.JobQueue` fields, set in code. The queue's
controls (`max_pending_per_owner`, `circuit_*`) are written to its
`jorb_queue` row when it starts, so every process reads one value.

| Field | Type | Default | What it decides |
| ----- | ---- | ------- | --------------- |
| `db` | `Database` | required | The database its rows live on. Handed the application's own database while the `JOB_ENGINE_DATABASE_URL` setting names another, the queue moves to that one (one shared handle per process); a handle on any other database is kept as given. |
| `name` | string | required | The queue's name: what its rows carry, what `hyper jobs worker --queue` staffs, and its readiness names on `/ready`. |
| `workers` | integer | `configured_worker_count()` | Workers this process runs on the queue. Default: the deployment's `[worker] workers`, the count `hyper jobs worker` starts. |
| `poll_interval_seconds` | number | `5` | Seconds between polls when idle (NOTIFY wakes workers sooner). |
| `scheduler_interval_seconds` | number or `none` | `configured_scheduler_interval()` | Seconds between scheduler passes on the workers' housekeeping thread (`hyperdjango.jobs.housekeeping`); None: a scheduler process fires the schedules. Default: the deployment's `[scheduler] scheduler_interval_seconds`, as `hyper jobs scheduler` reads it. |
| `monitor` | `MonitorPolicy` or `none` | `configured_monitor_policy()` | What the monitor's sweeps on the workers' housekeeping thread do -- retention days, checkpoint retention, the claimed grace, the liveness grace (`MonitorPolicy`). Default: the deployment's (`configured_monitor_policy`: its `[monitor]` table and liveness grace, from jobs.toml and the JOBS_* environment, as `hyper jobs monitor` reads them). None: a `hyper jobs monitor` process sweeps. |
| `monitor_interval_seconds` | number | `configured_monitor_interval()` | Seconds between the monitor's sweeps on that thread. Default: the deployment's `[monitor] monitor_interval_seconds`, as `hyper jobs monitor` reads it. |
| `max_active_jobs` | integer or `none` | `none` | The most jobs claimed or running on the queue at once (jorb_queue.max_active_jobs: Airflow's pool size, Dagster's concurrency limit), written to its control row when the queue starts (`sync_controls()`) so every process's claim reads the same one. None leaves the row's value alone (an operator's `hyper jobs queues limits`), it does not clear it. |
| `rate_limit` | integer or `none` | `none` | The most jobs the queue starts per `rate_period_seconds` (jorb_queue.rate_limit), written the same way. None leaves it alone. |
| `rate_period_seconds` | number or `none` | `none` | The window `rate_limit` counts in, in seconds (jorb_queue.rate_period_seconds; 60 on a fresh row). None leaves it alone. |
| `lane_limits` | boolean or `none` | `none` | Count `max_active_jobs` and `rate_limit` PER `jorb.lane` instead of per queue (jorb_queue.lane_limits): fair-share lanes. It adds no limit of its own. None leaves it alone; False turns it off. |
| `max_pending_per_owner` | integer or `none` | `none` | The queue's per-owner pending limit (jorb_queue.max_pending_per_owner), written the same way. None leaves the row's value alone. |
| `circuit_failure_threshold` | integer or `none` | `none` | The circuit breaker (jorb_queue.circuit_*), written the same way: the failed attempts of one job class that open its circuit. None leaves the row's value alone (off unless an operator set one). |
| `circuit_failure_window_seconds` | integer or `none` | `none` | Seconds of the rolling window those failures are counted in; unset: consecutive failures. None leaves the row's value alone. |
| `circuit_recovery_seconds` | number or `none` | `none` | Seconds an open circuit holds its job class before one probe may run. None leaves the row's value alone. |
| `circuit_probe_lease_seconds` | number or `none` | `none` | Seconds a probe's lease lasts before another process may probe. None leaves the row's value alone. |

<!-- END generated jobs configuration reference -->

## Related

- [Jobs](jobs.md) — the application's view: a queue, recurring work, what it reports.
- [Jobs: deployment](jobs/deployment-guide.md) — the processes to run and what each needs.
- [Settings](settings.md) — every platform setting, the `JOBS_*` ones among them.
