# Jobs: operations

The runbook: what runs, how to check it, and what to do when something is
wrong. The executable version of the health section is
`hyper doctor --category jobs` (alias: `hyper jobs doctor`).

## The processes

| Process   | Command                                                       | Count                                     | Purpose                                                            |
| --------- | ------------------------------------------------------------- | ----------------------------------------- | ------------------------------------------------------------------ |
| Workers   | `hyper jobs worker --config ./jobs.toml --queue Q --workers N`            | N workers **per named queue**, per host: threads of one process, or with `--isolation processes` a process each | claim + execute jobs                                               |
| Monitor   | `hyper jobs monitor --config ./jobs.toml`                          | 1 (more are safe); 0 when an application on the database runs embedded housekeeping | timeout enforcement, dead-worker reclaim, stranded-waiter recovery, retention |
| Scheduler | `hyper jobs scheduler --config ./jobs.toml`                        | 1 (more are safe); 0 likewise             | fires cron and interval schedules                                  |
| Front     | `uv run hyper service run pyjobby` (the registry's port)      | 0 or more                                 | web admin, `/metrics`, live dashboard; sign-in + RBAC              |
| Web admin | `hyper jobs web --port 8081`                               | 0 or more                                 | the front's admin half alone (pages, `/api/*`, `/api/keys`, `/metrics`) |
| Live feed | `hyper jobs ws --port 8082 [--snapshot-interval-seconds S]`        | 0 or more                                 | the front's live-dashboard half alone (`/`, `/ws`, `/api/live`)   |

`--workers N` is **per queue**, and a worker is never started on a queue you
did not name:

```bash
hyper jobs worker --queue emails --workers 4                  # 4 workers, all on `emails`
hyper jobs worker --queue emails --queue billing --workers 4  # 4 on each: 8 workers
hyper jobs worker --queue emails --queue emails --workers 4   # 4 — a repeat asks for nothing extra
```

Naming another queue therefore never changes the capacity of the queues you
already named. Scale a single queue by raising `--workers`, or by starting
another `hyper jobs worker` — nothing coordinates between launchers.

Every process connects to the jobs database: a command's `--database`, else
the `JOB_ENGINE_DATABASE_URL` setting (`HYPER_JOB_ENGINE_DATABASE_URL`), else the
platform's database, with `jobs.toml`'s `[db_params]` merged in
([deployment-guide.md § Which database](deployment-guide.md#which-database)).
`jobs.toml` never names the database; it carries the fleet's numbers
(`priority_ceiling`, `app_version`, `liveness_grace_seconds`, the `[worker]`
table). Each has an environment variable that overrides the file —
`JOBS_PRIORITY_CEILING`, `JOBS_APP_VERSION`, `JOBS_LIVENESS_GRACE_SECONDS`,
`JOBS_WORKER_<FIELD>` — and a key the file may not hold, or a value of the
wrong type, fails the process at startup by name. Every key, setting and
flag is in the [configuration reference](../../../docs/jobs-configuration.md).

A dedicated monitor and scheduler are needed only when no process on the
jobs database runs an application's `JobQueue` / `EmbeddedWorkers`, whose
housekeeping thread runs both
([deployment-guide.md § The processes to run](deployment-guide.md#the-processes-to-run)).

Start order does not matter — every process connects independently and
tolerates the database being briefly unavailable. One command installs or
brings the schema to the models idempotently (it is `hyper setup --app services.pyjobby.app:app`):

```bash
hyper jobs db setup          # every table, index, function, trigger and view the models declare
hyper jobs db status
```

Every web surface — the front, `hyper jobs web` and `hyper jobs ws` — is
behind the platform's sign-in and RBAC (`jobs.view` reads, `jobs.operate`
acts) and accepts the platform API keys an account mints (`hyper jobs keys
mint`); `/metrics` is behind the scrape token. See
[deployment-guide.md § Exposure and access](deployment-guide.md#exposure-and-access).

## Shutdown (SIGTERM / SIGINT)

Every process handles `SIGTERM` and `SIGINT` (Ctrl-C) as a graceful stop, so
`systemctl stop`, `docker stop` and Kubernetes rollout all end cleanly rather
than killing work mid-flight. No process needs `SIGKILL` under normal
operation.

| Process                    | On SIGTERM                                                                                                                                                                                             |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Worker (`hyper jobs worker`)              | Every worker of the fleet stops claiming at once (parked ones are woken, not left to their next poll) and finishes the job it is running; then the process exits 0, or 1 if a worker crashed. A stop during startup starts no further worker. In-flight work is not abandoned; give the container a stop grace period at least as long as your longest job (or its timeout). A second signal only logs how many workers are still finishing. With `--isolation processes` the supervisor forwards SIGTERM to every worker process (each stops exactly so), restarts none, and exits once all have ended — 1 only when a worker's last process ended in a failure. |
| Monitor (`hyper jobs monitor`)     | Ends at the next clean point: it stops between sweeps, and a sweep that is mid-drain yields after the current batch rather than mid-statement.                                                         |
| Scheduler (`hyper jobs scheduler`) | Cuts its poll sleep short and exits before the next firing; a schedule already firing completes.                                                                                                       |
| Front (web admin, feed)    | Stops serving, stops the live feed's poll and LISTENs (its thread notices within one snapshot interval), then exits.                                                                                  |

A fleet that is killed with `SIGKILL` (or whose host dies) does not corrupt
anything: its workers are threads of the one process, so they all go with it
(with `--isolation processes`, each worker process sees its supervisor's
channel close and stops after its current job — none polls on
unsupervised), and their in-flight jobs are reclaimed by the monitor's dead-worker sweep
once their registry rows go stale, and run-epoch fencing prevents each
killed attempt from writing anything after it is reclaimed.
A running job whose class declares `idempotent = False` is the exception:
the killed attempt may already have done its work, so the sweep dead-letters
it (`Dead-lettered job ... was lost mid-run and the job is not idempotent`)
instead of running it again. Rerun it by hand (`hyper jobs jobs rerun`)
once you know what the lost attempt did.

A lost RUNNING attempt of an idempotent job is a **failed attempt**: the
sweep raises the row's `error_count` (its error says `the worker running
this attempt was lost mid-run`), so it spends the job's `max_attempts` and
counts on the queue's circuit breaker like any failure. The commonest reason
a worker vanishes mid-job is the job itself — a segfault in an extension, an
OOM kill — and such a job now dead-letters at its budget instead of killing
a worker on every attempt forever. A job still only `claimed` never ran its
code, and its requeue spends nothing.

## Readiness: the queue and its two halves

A job queue's `install(app)` reports it on the application's readiness route
by one rule the platform owns (`hyperdjango.jobs.embed.readiness_names`), so
no application spells a name:

| Readiness name          | Fails when                                                                          |
| ----------------------- | ----------------------------------------------------------------------------------- |
| `<queue>`               | either half below has stopped                                                       |
| `<queue>.workers`       | the queue's worker threads in this process died: nothing it is handed runs          |
| `<queue>.housekeeping`  | the thread that fires due schedules and runs the monitor's sweeps stopped, or has not completed a successful pass of a kind it runs (a scheduler pass; a monitor cycle with no failed sweep) for 3 of its intervals (at least 120 s) — a thread alive but retrying an unreachable database, or failing every pass, fires nothing |

`<queue>` is the queue's own name (`JobQueue(name=...)`; `queue.readiness`
holds all three). `task_queue` is never a job queue's: it names only the
in-process task queue (`hyperdjango.tasks`, the `task_queue` service).

The bundled services' job queues, each reported under those three names:

| Service                    | Job queues                                                              |
| -------------------------- | ----------------------------------------------------------------------- |
| hypernews                  | `hypernews.maintenance`                                                 |
| hyperticket                | `hyperticket.maintenance`, `hyperticket.messages`                       |
| hyperpager                 | `hyperpager.messages`, `hyperpager.maintenance`, `hyperpager.outbound`  |
| marketplace                | `marketplace.rating`, `marketplace.webhooks`, `marketplace.sweeps`      |
| hypersecret                | `hypersecret.outbound`, `hypersecret.maintenance`                       |
| hypermanager (ledger mode) | `hypermanager.maintenance`                                              |

See [docs/jobs.md](../../../docs/jobs.md).

## Health: `hyper doctor --category jobs`

```bash
hyper doctor --category jobs [--json | --ci] [--database URL] \
    [--opt jobs.max_depth=10000] [--opt jobs.max_age_seconds=3600] \
    [--opt jobs.config=/etc/jobs/jobs.toml]
hyper jobs doctor [--max-depth 10000] [--max-age-seconds 3600] [--json | --ci]
```

The thresholds and the config path are the platform doctor's declared
options for the `jobs` category: `--opt` sets them on `hyper doctor`, and
`hyper jobs doctor`'s flags set the same options. An `--opt` naming an option
that does not exist, or a value that is not a whole number, is refused with
exit 2 rather than running on the default.

The engine's health checks are the platform doctor's `jobs` category
(`hyperdjango/jobs/doctor.py`), one of the platform's own check modules
(`hyperdjango.doctor.PLATFORM_CHECK_MODULES`, imported by name, never through
package metadata) — so `hyper doctor` runs them beside every other category
for an application that loaded the job engine, and `--category jobs` runs
only them.
They read the JOBS database: without `--database`, the one every jobs
surface resolves (the `JOB_ENGINE_DATABASE_URL` setting, else the platform's
database) — the one `hyper jobs doctor`, the workers
and the front read; with `--database URL`, that URL.
`hyper jobs doctor` is the alias: the same run, with `hyper jobs`'s
`-c/--config`, `--database` and backlog thresholds, and an exit code of
1 on any FAIL (`hyper doctor` exits non-zero only under `--ci`). The report,
`--json` and `--ci` are the platform's formats; each WARN and FAIL carries
its remedy as the finding's hint.

Checks (FAIL exits nonzero; WARN and SKIP do not): database reachable, the
configuration usable, the schema's
**shape** against the manifest of objects this release addresses, every
schema trigger the models declare present by name, NOTIFY queue saturation, live workers seen
in the last 60s, workers that are alive but claiming nothing, per-queue
depth and oldest-runnable age, queues that set `lane_limits` with
neither limit for it to re-scope, enabled schedules whose `backfill_limit`
cannot land in full, jobs no live worker on their queue could
ever claim, waiters blocked on a dead-lettered or cancelled
upstream, DAG run gates nothing opened, parked waits nothing woke, the last
day's SLA misses, SLA and run-timeout deadlines nothing fired, unread durable
mail older than a day, dead-letter count, overdue schedules. Run it from cron/CI
as a platform health probe; scrape `GET /metrics` on the front for
Prometheus, presenting the platform's scrape token
(`Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>`; `hyper doctor` presents the
same one) — a sign-in is not what the scrape answers.

```console
$ hyper doctor --category jobs --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
PASS  jobs/schema: schema installed as the models declare it (33 tables)
PASS  jobs/triggers: all schema triggers present (20)
PASS  jobs/notify_queue: NOTIFY queue 0.0% full
WARN  jobs/workers: no live workers seen in last 60s
PASS  jobs/job_threads: 0 live worker(s) claiming
PASS  jobs/queues: no queued jobs
PASS  jobs/lane_limits: every queue with lane_limits has a limit to scope
PASS  jobs/backfill: every enabled schedule's backfill_limit fits its max_active_runs
PASS  jobs/unclaimable: no queued job is invisible to its queue's live workers
PASS  jobs/blocked_waiters: no waiting jobs blocked on failed upstreams
PASS  jobs/dag_runs: every DAG run gate that can open is open
PASS  jobs/parked_waits: 0 job(s) parked on a wait, none overdue
PASS  jobs/sla_misses: no SLA missed in the last day
PASS  jobs/run_deadlines: every SLA, run-timeout and freshness deadline is firing
PASS  jobs/asset_freshness: every one of 0 asset(s) with a freshness policy is fresh
PASS  jobs/asset_checks: no materialization is held by a failed check
PASS  jobs/asset_automation: automation is keeping up with the events
PASS  jobs/mailbox: no unread mail older than a day
PASS  jobs/dead_letters: no dead-lettered jobs
PASS  jobs/schedules: no overdue schedules
PASS  jobs/circuits: no circuit is holding a job class
PASS  jobs/housekeeping: 1 scheduler(s) firing this schema's schedules

24 checks: 23 passed, 1 warned, 0 failed, 0 skipped (96ms)
```

A schema check that FAILs names what differs, its hint names the remedy, and
every later check whose query addresses something missing SKIPs naming the
schema rather than crashing:

```console
FAIL  jobs/schema: schema installed, but 3 difference(s) from the models: table jorb_dag: Create index jorb_dag_retention_idx on jorb_dag(created_at); table jorb_worker: Create index jorb_worker_retention_idx on jorb_worker(shutdown_at); table jorb_schedule_log: Create index jorb_schedule_log_retention_idx on jorb_schedule_log(fired_at)
```

`hyper jobs db setup` fixes both that and a database with no schema at all;
`hyper jobs db status` lists every difference. Full reference:
[ADMIN_TOOLS.md § doctor](ADMIN_TOOLS.md#doctor-the-health-entry-point).

## How execution works (what the states mean)

```
queued -> claimed -> running -> finished          (success)
                          \-> queued (retry, same row, backoff)
                          \-> dead_lettered              (terminal: a dead letter)
                          \-> cancelled            (terminal)
waiting -> queued                                  (dependency satisfied)
```

- A job keeps **one row for life**. Retries requeue the same row;
  `run_epoch` increments on every claim and fences superseded executions
  out of writing anything. Per-attempt details are in `jorb_history`
  (`hyper jobs jobs history ID`).
- **`dead_lettered` is terminal**: the dead letters are exactly
  `state = 'dead_lettered'`. `hyper jobs dead-letters list` / `hyper jobs dead-letters retry ID`
  (errors reset) or `hyper jobs jobs rerun ID`.
- **DXE jobs** (using `self.step(...)`) resume from their last completed
  checkpoint on any retry — `hyper jobs jobs steps ID` shows what completed.
  `hyper jobs jobs rerun ID` wipes checkpoints **and durable streams** for a
  from-scratch rerun; `--resume` keeps both.
- **Durable sleeps** hold no worker: a sleeping job is simply `queued` with
  a future `run_at`.

## Timeouts

A job's timeout is its `timeout_seconds` column, else the job class's
`timeout`, else the worker's `--default-timeout-seconds` (3600s). `0` disables it.
It is **one** number, enforced in two places:

- **In-process, by the worker.** A single deadline wraps the whole
  execution, so a job configured for N seconds stops being run at N seconds
  — not at 2N because it spent time producing its coroutine, and not
  indefinitely because it streamed its results from an async generator.
  Reaching it applies `on_timeout` (`retry`, the default, or `fail`).
- **Out-of-process, by the monitor.** `jorb.timeout_at` is written when the
  job starts running and cleared by every terminal transition; the monitor
  sweeps rows past it and applies the same `on_timeout` policy. This is the
  backstop for everything the worker cannot enforce itself — a killed
  worker, a lost database connection, or a job that blocks so hard it
  cannot be interrupted.

**What the in-process deadline can actually interrupt.** It is delivered as
a cancellation at an await point, so async code is genuinely stopped where
it is suspended, `finally` blocks and all. A _synchronous_ `task()` runs in
a worker thread: the deadline still fires on time and the job is recorded as
timed out, but nothing stops the thread — it runs to completion in the
background and its result is discarded. Synchronous code called **inline**
from an async `task()` is worse: it blocks the event loop and starves the
timer, so its deadline is advisory until it returns. For both, the monitor
(or ending the process) is what bounds the rest. Note that `self.cancelled`
is the **operator** cancel signal (`hyper jobs jobs cancel`) and is _not_ set
by a timeout: a long synchronous loop that wants to stop itself early has to
watch its own clock.

**A job cannot report success past its own deadline.** Catching the
cancellation to clean up and re-raising is correct and unchanged. Catching it
and _returning a value_ used to store that value as a success — for an
attempt the worker had already given up on, and terminally, so the monitor
could never correct it. The worker now refuses that result and records the
timeout, applying `on_timeout` exactly as if the cancellation had propagated.
This is keyed on the deadline's timer having fired while the job was still
running, not on a clock read taken afterwards, so a job that finishes just
inside its deadline is still a success no matter how long the worker then
takes to store it. An _exception_ raised after the deadline is still recorded
as that exception (message and traceback intact), which means it follows
`max_attempts` rather than `on_timeout`.

## Abandoned job threads: when a worker stops claiming on purpose

Every job's `run()` is called in a thread from the worker's **own** pool,
sized by `--job-threads` (default 8). A timed-out synchronous job leaves its
thread running — nothing can stop it — so those threads accumulate on a
worker whose jobs keep blocking past their deadlines.

A worker runs one job at a time, so between jobs _every live job thread is an
abandoned one_. When they fill the pool the worker **stops claiming and says
so**, at ERROR, immediately and then every 30s until it recovers:

```
[q:1000] NOT CLAIMING: 8 abandoned job thread(s) fill this worker's pool of 8.
Timed-out synchronous jobs cannot be stopped; this worker resumes when they
finish. Refusing for 0s so far — if this persists, that job class blocks far
past its timeout and needs a shorter one, an interruptible implementation, or
its own worker.
```

It resumes (with a `Claiming again after Ns` warning) as soon as one thread
finishes. Nothing is claimed and abandoned to do this, so no job's retry
budget is spent on the worker's condition: the queue simply backs up where
other workers can drain it.

The dedicated pool matters on its own: job threads do not share asyncio's
default executor with the rest of the worker, so a runaway job class cannot
starve the worker's own use of it — it can only exhaust the budget that
exists for running jobs.

### How you find out (without reading that worker's log)

A worker in this state keeps heartbeating, so on liveness alone it is
indistinguishable from a healthy idle one — which is the worst shape of
outage there is. The worker therefore publishes the condition on its own
registry row, on the heartbeat statement that already ran every cycle:

| Column                              | Meaning                                        |
| ----------------------------------- | ---------------------------------------------- |
| `jorb_worker.job_threads`           | this worker's pool size (`--job-threads`)      |
| `jorb_worker.job_threads_abandoned` | live threads belonging to no job it is running |

`job_threads_abandoned >= job_threads` **is** the refusing state. Both counts
are published rather than that one boolean because the boolean hides the
approach: 7 of 8 is one timed-out job away from a worker doing nothing, and
reads identically to 0 of 8. A thread belonging to a job that is _currently
running_ is never counted, so a healthy worker reads 0 even mid-job.

Everything else reads that row:

```bash
hyper jobs doctor --ci     # WARN  jobs/job_threads: N of M live worker(s) not claiming -- worker 42 (host:pid, queue q) 8/8 job threads abandoned
hyper jobs workers list    # Status "not claiming", Threads "8/8"
```

```
hyperdjango_jobs_workers_not_claiming               1   # live workers claiming nothing
hyperdjango_jobs_worker_job_threads_abandoned_max   8   # the worst one: the approach
```

Alert on `hyperdjango_jobs_workers_not_claiming > 0`. It is a **WARN** in `doctor`, not
a FAIL (exit code stays 0): the condition is self-healing — the abandoned
threads finish and the worker resumes — and lost capacity is graded the same
way as `no live workers seen in last 60s`. If it is actually costing
throughput, the backlog check says so from the queue's side. The web
dashboard's worker table shows the same status, and `/api/stats` carries it
under `job_threads`.

`hyperdjango_jobs_workers_live` still counts these workers, deliberately: they _are_
alive. That is why the second gauge sits next to it.

**If you see it:** that queue's job class blocks far past its timeout. Fix it
with a shorter timeout, an interruptible (async, or self-clock-watching)
implementation, or a dedicated queue and worker for it. Raising
`--job-threads` buys tolerance for more simultaneously-abandoned threads; it
does not make them stoppable. Ending the process is still the only thing that
does — and note that those threads also delay the process's own exit.

## Queue controls (live; no restarts)

```bash
hyper jobs queues pause NAME          # workers stop claiming immediately
hyper jobs queues resume NAME
hyper jobs queues limits NAME --max-active-jobs 8 --rate-limit 100 --rate-period-seconds 60
hyper jobs queues limits NAME --max-active-jobs none      # clear a limit
hyper jobs queues limits NAME --lane-limits          # count them PER tenant
hyper jobs queues limits NAME --no-lane-limits       # back to queue-wide
hyper jobs queues limits NAME --max-pending-per-owner 5   # per-owner pending cap
hyper jobs queues limits NAME --circuit-failure-threshold 5 --circuit-recovery-seconds 60
hyper jobs queues limits NAME --circuit-failure-window-seconds 600     # count them in a rolling 600 s
hyper jobs queues limits NAME --circuit-failure-window-seconds none    # back to in a row
hyper jobs queues limits NAME --circuit-failure-threshold none    # breaker off
hyper jobs queues show NAME
hyper jobs queues pending NAME OWNER       # one owner's live jobs vs the cap
hyper jobs circuits list [NAME] [--open] # the circuit breakers
hyper jobs circuits reset NAME JOB_NAME
```

Controls live in `jorb_queue` and are enforced inside the worker's claim
statement — changes take effect on the next claim attempt (sub-second). The
per-owner cap is the exception: it is enforced by the ENQUEUE, on the next
enqueue. An application declares the same controls in code:

```python
JobQueue(
    db,
    name="ingest",
    max_active_jobs=8,  # --max-active-jobs
    rate_limit=100,  # --rate-limit
    rate_period_seconds=60,  # --rate-period-seconds
    lane_limits=True,  # --lane-limits
    max_pending_per_owner=5,  # --max-pending-per-owner
    circuit_failure_threshold=5,
)
```

They are written to the row when the queue starts (`queue.sync_controls()`,
which `install(app)`'s startup runs) through the same write and the same
validation as `hyper jobs queues limits` and `PATCH
/api/queues/{queue}/limits`: a value the verb refuses (`max_active_jobs=0`,
a non-positive rate period) is refused at start, by name. A field left None
leaves the row's value alone; None cannot clear a limit (`--max-active-jobs
none` does).

**When the code and an operator disagree, the code wins at the next start.**
An operator's `queues limits` change is live at once and holds until a
process declaring that queue starts again; that start writes the declared
values back over it. A limit meant to be tuned live is left undeclared (None)
in code; one declared in code is changed by changing the code. Fields the
code leaves None are never touched by a start.

## Priority, and the ceiling a worker claims under

`jorb.priority` is **inverted**: LOWER is MORE urgent. 100 is the default, 10
jumps the queue, 900 is background work. Every worker also has a **ceiling**
— `hyper jobs worker --priority-ceiling`, default 1000 — and claims only `priority <= ceiling`.

A priority above every live worker's ceiling is therefore not "very low
priority", it is **unclaimable**: the job is never claimed, never runs, never
fails, never retries, never reaches the dead letters, and no age-based check sees it,
because none of them look at `queued`. It simply sits there. Four things
stop that happening quietly:

- **`doctor` sweeps for it.** `WARN jobs/unclaimable` counts, per queue, the
  jobs that are runnable now and above the ceiling of every live worker on
  that queue — naming the highest `--priority-ceiling` in the fleet, the priorities
  blocked behind it, and example ids for `hyper jobs jobs why ID`. It is the
  only check that finds these without being handed a job id.

- **The scrape carries it.** `hyperdjango_jobs_unclaimable{queue,reason}` is the
  same sweep as a gauge, labelled by cause
  (`above_worker_ceiling`, `capability_unmet`, `app_version_unmet`):

  ```
  hyperdjango_jobs_unclaimable{queue="reports",reason="above_worker_ceiling"} 3
  ```

  Alert on it above 0. Nothing else in the exposition moves for these jobs —
  they never fail, never retry and never reach the dead letters — and a queue with no
  live workers at all is deliberately absent, because that is
  `hyperdjango_jobs_workers_live` and a different remedy. Counts saturate per queue
  per cause; "at least this many" is all an alert needs.

- **The client refuses the enqueue.** `client.enqueue(..., priority=5000)`
  raises `ValueError` naming the ceiling — at the caller, where it can still
  be fixed. The ceiling is a _worker_ setting the client cannot observe, so a
  deployment that really runs less-urgent work declares it once, and in both
  places:

  ```bash
  hyper jobs worker --config ./jobs.toml --queue backfill --priority-ceiling 5000
  ```

  ```python
  client = JobClient(
      db, priority_ceiling=5000
  )  # or JobClient.create(priority_ceiling=5000)
  ```

  Both halves are required. Declaring it on the client alone gets the job
  written and still never claimed; the flag alone is enough for a worker but
  the client will keep refusing to feed it.

- **An idle worker reports what is hiding above it.** For rows that arrived
  another way — raw SQL, a schedule, a tool — a worker with nothing to claim
  logs this at most once a minute, and never while it has work to do:

  ```
  [backfill:1000] 3 runnable job(s) on this queue are ABOVE this worker's priority
  ceiling of 1000 ... the lowest blocked one is 4200 ... unless another worker on
  this queue runs with a higher --priority-ceiling, those jobs stay queued forever.
  ```

To fix jobs already in that state: lower their priority
(`hyper jobs jobs set-priority ID 900`, or `client.set_priority(id,
900)`, both refused above the ceiling for the same reason), or start a
worker whose `--priority-ceiling` covers them.

## Pinning in-flight work to a code version

A rolling deploy replaces the code under jobs that are already queued. A job
enqueued with an `app_version` is claimed **only** by a worker advertising the
same one, so its remaining work runs on the build it was written for:

```bash
hyper jobs worker --config ./jobs.toml --queue default --app-version 2026.07.28+a1b2c3d
```

```python
await client.enqueue("myapp.jobs.MigrateTenant", app_version="2026.07.28+a1b2c3d")
# or declare it once per side: `app_version` in jobs.toml, or
# JOBS_APP_VERSION in the workers' environment (what `hyper jobs worker` advertises
# unless --app-version says otherwise), and JobClient(db, app_version=...)
```

**Only the job opts in.** A job with no `app_version` — the default — is
claimed by every worker, versioned ones included, so a deploy never stops the
fleet draining its ordinary backlog. There is no worker-side "matching work
only" flag.

Retry, re-run and dead-letter retry keep the pin (same row, same code). A fork does
not, unless asked: forking is how work is re-run under _new_ code. Schedule
firings are never pinned.

A job pinned to a build nobody runs is unclaimable in exactly the way a job
above every ceiling is, and the same four things stop it happening quietly:
`doctor`'s `WARN jobs/unclaimable` counts them per queue and names the versions the
fleet _does_ advertise, `hyperdjango_jobs_unclaimable{queue,reason}` carries that
same count on the scrape, `hyper jobs jobs why ID` answers `app_version_unmet`
with those numbers, and an idle worker logs it at most once a minute:

```
[default:1000] 3 runnable job(s) on this queue are PINNED to an app version this
worker does not advertise (e.g. '2026.07.01'; this worker advertises
'2026.07.28') ... those jobs stay queued forever
```

Nothing can refuse the pin at enqueue time — the fleet it must match is
whatever is running when the job is finally claimed — so the reporting is the
whole safety net. Two remedies: run the version the job asked for, or change
the job (`hyper jobs jobs set-app-version ID VERSION`, or `--clear` to unpin it).

## Retention: what it deletes, and what it refuses to

Retention is **on by default** (`--retention-days 30`) and runs in the
monitor. Two windows, and the second one exists because checkpoints are the
bulkiest rows in the system with the shortest useful life:

| Window                            | Deletes                                                                                                                                                                                                                                                                                                                                                 |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--retention-days` (30)           | terminal jobs — and with them, by cascade, their history, attempt logs, events, streams, mail and checkpoints — plus **the six tables no cascade reaches**: consumed mailbox rows of _live_ jobs, history rows and attempt-log lines of _live_ jobs (a durable machine that never terminates writes ~3 history rows and an attempt's lines per wake, forever), emptied DAGs, schedule executions, retired worker registry rows -- and **asset history**: materializations and observations no (asset, partition) points at as its newest (with their inputs and check answers; a partition's newest materialization is never aged out, so its staleness and freshness stay answerable), automation decisions and freshness misses |
| `--checkpoint-retention-days` (1) | the `jorb_step` checkpoints **and `jorb_stream` rows** of terminal jobs, keeping the job row itself. Both are `finished`-only: a `dead_lettered`/`cancelled` job is retryable, its retry fast-forwards completed checkpoints, and reaping either early would make the resumed job re-run steps or leave its stream missing what the first attempt wrote       |

`0` on either means keep forever; that sweep does not run at all.

**Stored results** (`@job(result_store=...)`, `@dag(result_store=...)`:
results kept in a storage, a pointer in the row) are deleted **with their
job, whatever the window**: a `jorb_stored_result` row's job is a foreign key
`ON DELETE SET NULL`, so whatever deletes the job -- this retention, an
operator's delete -- leaves the row, and the monitor's `stored results` sweep
(every cycle, retention on or off) deletes the object from its store and then
the row. A row its job never pointed at -- the attempt that wrote it was
superseded, or its process died between the object and the finish -- is
deleted once the job is no longer running and the row is an hour old; one its
job points at is marked settled and kept until the job goes. The sweep acts on
the stores its process declares (their names resolve to their storages there):
an application's embedded housekeeping declares its own, and a standalone
monitor declares the application's with `hyper jobs monitor --app
module:variable` (its startup line lists the stores it sweeps). A row whose job
is gone in a store this monitor does not declare is never dropped without its
object: it waits, and the monitor names the store, its count and this remedy in
a warning whenever that set of stores changes.

**One window covers all six job-scoped tables** rather than a knob per
table, because none of them has a lifetime of its own to argue for — they all
mean "as long as the work they describe". Checkpoints get the second knob
because they genuinely do, and streams share it rather than earning a third:
a stream is read while the job runs, and every reader stops at the terminal
state.

The three tables added last are the ones a cascade can never reach, and two
of them were leaking an _answer_, not just rows:

- **`jorb_dag`** — jobs point **at** a DAG (`ON DELETE SET NULL`), so
  deleting jobs never touches it. Left alone, `hyper jobs dags runs` fills up
  with DAGs reporting `total_jobs = 0` — DAGs that appear to have run
  nothing, forever, when in fact they completed and their jobs aged out. A
  DAG is reaped once it is past the window **and has no jobs left**; one with
  even a single job, in any state, is kept at any age.
- **`jorb_schedule_log`** — cascades only from `jorb_schedule`, which you
  disable rather than delete, so it had no upper bound at all. Each
  schedule's **most recent execution is never deleted**, however old: a
  quarterly schedule must not read as "never ran" in
  `hyper jobs schedules history` while `last_run_at` says otherwise.
- **`jorb_worker`** — one row per worker _process start_, previously only
  stamped `shutdown_at`, never removed; a fleet that redeploys daily
  accumulates rows indefinitely. Only rows that are both retired **and**
  silent for the whole window are candidates, so a live worker — or one the
  monitor retired during a blip that then came back — is never touched. A
  worker that still owns `claimed`/`running` jobs is refused whatever its
  age, because `worker_id` carries no foreign key and deleting the row
  would strand that work where no sweep can find it.

That last point is the general rule: **every retention sweep refuses to
delete a row something live still needs**, and the refusal is the half worth
knowing. Job retention keeps a terminal job that any **unfinished** job still
depends on — through `waitfor_job`, through `waitfor_group`, through a DAG
run's dependency edge (`jorb_dependency`), or through
`use_result_from` — whether that dependent is still parked in `waiting` or has
already been woken and is sitting in the queue. None of the three carries a
foreign key, so the refusal is the only thing standing between a long window
and a job that can never run: a waiter whose upstream is gone parks forever
(and is then cancelled by the monitor), and a `use_result_from` reader fails
on every attempt because the result it was told to read no longer exists.
These others keep a populated DAG, a schedule's last execution, and a worker
with jobs in flight.

One thing the job window deletes is not a row but a **promise**: reaping a
terminal job frees its `idempotency_key`, so the retention horizon _is_ the
bound on the platform's at-most-once guarantee — the same identity enqueued
after the window creates a new job
([CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#4b-at-most-once-work-idempotency-keys)).
Lengthening `--retention-days` lengthens that guarantee; shortening it
shortens it.

Nothing here is an operator action. Watch that the monitor logs
`caught up` rather than `stopped on its ... budget`
([TROUBLESHOOTING](TROUBLESHOOTING.md#retention-is-falling-behind)), and set
`--retention-days` to match your storage budget.

## Runbooks

Each runbook starts from what you see (an alert, a doctor finding, a log
line) and ends with the verb that fixes it. The alerts in
`services/pyjobby/alerts/jobs.rules.yml` link to these sections. The
platform-wide procedures (database failover, key rotation, circuit storms
across subsystems) are in [docs/runbooks.md](../../../docs/runbooks.md).

### Runbook: lost workers

**What you see.** `JobsNoLiveWorkers` (work queued, nobody alive),
`JobsFleetWorkersDying` (a process fleet's workers crash and restart), or
`JobsWorkReclaimed` (`hyperdjango_jobs_claimed_total{how="reclaimed"}`
rose: a monitor took jobs back from a worker that stopped heartbeating);
`hyper jobs workers list` shows workers `dead`; the doctor's `jobs/workers`
WARNs.

**What already happened.** Nothing for you to do for the jobs themselves.
A worker's registry heartbeat (`jorb_worker.last_seen_at`) goes stale; once
it is older than the liveness grace (`liveness_grace_seconds`, 60 s default)
a monitor — `hyper jobs monitor`, or an application's embedded housekeeping
— requeues its in-flight jobs (an idempotent running job spends one attempt;
a `claimed` one never ran and spends nothing; a running job whose class is
`idempotent = False` is dead-lettered instead) and retires the worker row.
Jobs resume from their last completed step. A job claimed by a worker that
never managed to register has no heartbeat to judge by; the monitor requeues
those by claim age, after `claimed_grace_seconds` (300 s). With no monitor
of either kind on the database, none of this happens
([deployment-guide.md § The processes to run](deployment-guide.md#the-processes-to-run)).

**What to do.**

1. `hyper jobs workers list` — which workers died, on which host and queue.
2. The dead process's log (its unit's journal, or
   `.hyper/run/service.<name>.<process>.log`) for why: an OOM kill, a
   segfault in an extension, a deploy that never restarted it. A process
   fleet logs each death with its exit status or signal.
3. Restore capacity: restart the unit, or start `hyper jobs worker` for the
   queue. `JobsNoLiveWorkers` clears once a worker heartbeats.
4. If a job keeps killing its worker, it dead-letters at its attempt budget
   (each lost running attempt counts). Read it with `hyper jobs jobs history
   ID`; run that class under `--isolation processes` so it takes down only
   its own worker.

`released` (`how="released"`) is not this runbook: a live worker put back a
claim of its own whose commit it never heard, after a dropped connection
([below](#runbook-the-database-restarted-or-failed-over)).

**Tuning the grace.** Workers heartbeat every 10 s
(`[worker] heartbeat_interval_seconds`), and the grace must stay comfortably
above it — keep the default 6× ratio when lowering both for faster
failover. A grace the heartbeat cannot reliably beat declares **live**
workers dead between beats and requeues their in-flight jobs out from under
them, over and over, while the monitor logs `Requeued job ... from dead
worker` for workers that are fine. Every process that knows both numbers
REFUSES such a pair: a `jobs.toml` whose `liveness_grace_seconds` is under
twice its `[worker] heartbeat_interval_seconds` does not load, and an
`EmbeddedWorkers` / `JobQueue` whose in-process monitor's grace is under two
of its workers' heartbeats is refused at construction.

**Change the grace where every process reads it.** `liveness_grace_seconds`
is read by every process that has an opinion about worker liveness:
`hyper jobs monitor` and embedded housekeeping (which act on it), and
`hyper jobs doctor`, `/metrics`, the workers page and the live dashboard
(which report it), and the monitor has no flag of its own for it, so they
cannot disagree. Set it in the deployment's `jobs.toml` for the
`hyper jobs` processes, and `JOBS_LIVENESS_GRACE_SECONDS` in the environment
of **every** process — an application's embedded housekeeping reads only
the variable and a `./jobs.toml` in its working directory
([configuration reference](../../../docs/jobs-configuration.md)).

### Runbook: dead letters

**What you see.** `JobsDeadLettered`, the doctor's `jobs/dead_letters`, or
rows in `hyper jobs dead-letters list`. A dead letter is a job whose retries
are spent (state `dead_lettered`): it stays, with every attempt's error,
until it is retried or purged.

**What to do.**

1. Read the failure: `hyper jobs dead-letters list --queue Q` (newest first),
   then `hyper jobs jobs history ID` for each attempt's error and
   `hyper jobs jobs steps ID` for where a durable job stopped.
2. Fix the cause — a code fix deployed, a dependency back, bad input
   corrected.
3. Requeue in one statement, each job keeping its id and checkpoints with a
   fresh error budget. Look first with `--dry-run`:

   ```bash
   hyper jobs dead-letters retry --queue Q --job-name myapp.jobs.SendReceipt --dry-run
   hyper jobs dead-letters retry --queue Q --job-name myapp.jobs.SendReceipt
   hyper jobs dead-letters retry 4211 4212          # by id
   ```

   An id that is not dead-lettered is named and the command exits 1. A
   cancelled job is run again with `hyper jobs jobs rerun ID --resume`, a
   finished one with `hyper jobs jobs rerun ID`.
4. Work that should not run again: `hyper jobs dead-letters purge --queue Q
   --job-name N` (asks first unless `-f`; the history goes with it).

The platform subsystems on a queue (messaging, outbound calls, the change
feed, deadlines) keep dead letters of their own, with the same verbs:
`hyper messaging|outcalls|changefeed|deadlines dead-letters list|retry`
([docs/jobs.md](../../../docs/jobs.md#platform-subsystems-on-a-queue)).

### Runbook: a circuit is open

**What you see.** `JobsCircuitOpen`
(`hyperdjango_jobs_circuits_open` above zero), or the doctor's
`jobs/circuits` WARN naming each held (queue, job class) and how many of its
jobs wait.

**What it means.** A job class failed `circuit_failure_threshold` attempts
in a row (or inside its window) on a queue that set one, so the claim skips
that class: its jobs stay **queued** — not refused, not dead-lettered —
until the recovery window passes and one probe, exactly one across the
fleet, succeeds ([The circuit breaker](#the-circuit-breaker-holding-a-failing-job-class)).

**What to do.**

1. `hyper jobs circuits list --open` — every circuit holding now, with its
   failure count and when it opened.
2. `hyper jobs jobs list --queue Q --job-name N --state queued` — what is
   waiting; `hyper jobs jobs history ID` on a recent failure for the error.
3. Fix the dependency or the code. Leave the circuit alone meanwhile: it
   probes by itself after `circuit_recovery_seconds`, and a passing probe
   closes it.
4. To release the held jobs at once, once fixed:
   `hyper jobs circuits reset Q N`. The next failure counts from one.

Many circuits opening at once across subsystems (outbound calls, messaging,
jobs) is one dependency down: see the platform's
[circuit storms runbook](../../../docs/runbooks.md#circuit-storms).

### Runbook: a schedule stopped firing

**What you see.** `JobsScheduleDisabled` (the engine disabled a schedule),
`JobsScheduleFiringFailures` (firings failing, by `reason`), the doctor's
`jobs/schedules` (overdue more than five minutes, or engine-disabled) or
`jobs/housekeeping` (overdue, and no scheduler or housekeeping running on
the schema).

**What to do.**

1. `hyper jobs schedules list`, then `hyper jobs schedules show NAME`: a
   schedule the engine disabled says why on its `Disabled By Engine:` line —
   `Disabled after N consecutive failures (threshold: N)`, or after N of its
   jobs dead-lettered in a row. The threshold is the schedule's
   `disable_after_failures`.
2. `hyper jobs schedules history NAME --result failed` (or `skipped`) for
   each firing's outcome and error.
3. **Overdue but enabled** — nothing is firing schedules on this database:
   no `hyper jobs scheduler` running, and no application process with a
   `JobQueue` / `EmbeddedWorkers` whose housekeeping runs the scheduler.
   Start one of them. A schedule above every scheduler's priority ceiling
   is skipped (`skip_reason = priority_ceiling` in its history), never fired.
4. **Disabled by the engine** — fix the cause, then `hyper jobs schedules
   enable NAME` (both failure counters start again), and, to run it now
   rather than at its next tick, `hyper jobs schedules run NAME`, which fires
   it at once and prints the job id. An operator's own pause is not reported
   as a failure; a code-declared schedule an operator disabled stays disabled
   across restarts.

Missed ticks while nothing fired are skipped, not backfilled, unless the
schedule has a `backfill_limit`
([RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md#missed-fires-after-an-outage-backfill_limit-default-0)).

### Runbook: the database restarted or failed over

**What the processes do.** Nothing needs a restart. The platform driver
opens a new connection for the next statement (with a host list and
`target_session_attrs=read-write` in the URL, on whichever host is primary
now — see "Before it happens" below). Each worker claims again at its next poll, and first takes
back any claim whose commit it never heard — the claim committed as the old
session ended — logging `took back claim N (job): its answer was lost when
the database connection dropped` and counting
`hyperdjango_jobs_claimed_total{how="released"}`; nothing ran twice. An
outcome a worker already knows (a job that finished while the database was
away) is written again with backoff until it lands (`recording 'finished'
failed (...); retrying in Ns` in its log) — never handed to the failure path,
so a finished job does not run again. Only a worker that is stopping while
the database is still away gives up (`'finished' NOT recorded`), and that
row is the monitor's once the worker's heartbeat lapses. The scheduler
retries its pass after its interval; the monitor runs its next cycle.

**What you see.**

| Signal | Meaning |
| ------ | ------- |
| the worker log's `took back claim N` and `how="released"` rising | expected; not an alert |
| `<queue>.housekeeping` failing on `/ready` | the housekeeping thread has had no successful pass for 3 of its intervals (at least 120 s): expected during a long outage, clears on the first good pass |
| `hyperdjango_jobs_housekeeping_pass_failures_total{pass="connect"}` | the housekeeping thread could not open the database (it retries every 5 s) |
| `how="reclaimed"` rising after it | a worker was lost with the old primary (its process died, not only its connection): [lost workers](#runbook-lost-workers) |

**Before it happens.** Give the jobs database a failover URL — every host,
and `target_session_attrs=read-write` so a connect lands on the primary — in
the URL itself, since an application's queues read the URL and never
`jobs.toml`:

```bash
HYPER_JOB_ENGINE_DATABASE_URL='postgresql://jobs@db-a:5432,db-b:5432/jobs?target_session_attrs=read-write'
```

(or in the platform's database URL when the jobs share it). A `hyper jobs`
process may instead take the parameter from `jobs.toml`'s
`[db_params] target_session_attrs = "read-write"`, merged into the same URL.

The platform procedure — the URL, readiness, what the pools do — is
[docs/runbooks.md § Database failover](../../../docs/runbooks.md#database-failover).

### Runbook: housekeeping failing

**What you see.** `JobsMonitorSweepFailing`
(`hyperdjango_jobs_monitor_sweep_failures_total{sweep}`) or
`JobsHousekeepingFailing`
(`hyperdjango_jobs_housekeeping_pass_failures_total{pass}`), `<queue>.housekeeping`
failing on `/ready`.

**What to do.** The process's log has the traceback for each failure (a
sweep's failure is contained to it; the others still run). `pass="connect"`
is the database unreachable ([above](#runbook-the-database-restarted-or-failed-over)).
A sweep failing on every cycle with a schema error means the schema is not
as the models declare it: `hyper jobs db status`, then `hyper jobs db setup`.
A sweep that times out under load: see the retention budget
([Retention](#retention-what-it-deletes-and-what-it-refuses-to)) and
[TROUBLESHOOTING](TROUBLESHOOTING.md#retention-is-falling-behind).

### Runbook: hook errors

**What you see.** `JobsHookErrors` (`hyperdjango_jobs_hook_errors_total{hook}`).
A job's `on_success` / `on_retry` / `on_failure` raised. The job's outcome
was recorded before the hook ran, so nothing about the job changed; only the
hook's own side effect is missing. The worker's log carries the traceback,
naming the job and the hook. Fix the hook; there is nothing to retry.

### Runbook: a DAG run missed its SLA

**What you see.** `JobsSlaMissed` (`hyperdjango_jobs_sla_missed_total{dag}`):
a run of that DAG -- or one of its nodes -- was not finished by its SLA
instant (`@dag(sla_seconds=)`, a node's `sla_seconds=`, counted from the
DAG's `sla_anchor`). Each miss is recorded once and handed to the DAG's
`on_sla_miss` job. `JobsDagRunTimedOut` (`hyperdjango_jobs_dag_runs_timed_out_total`):
a run passed its `run_timeout_seconds` and was failed, its live jobs cancelled.

**What to do.**

1. `hyper jobs dags sla-misses --name DAG` lists the misses, newest first:
   the run, the node (`(run)` for the run's own SLA), the instant it was due,
   what it was doing then, and whether the run is still going (`open`). The
   same list is `GET /api/sla-misses?name=DAG`, and `hyper jobs doctor`'s
   `sla_misses` check counts the last day's.
2. `hyper jobs dags show RUN` shows where the run is: a node still `queued`
   points at capacity (`hyper jobs queues show`, `jobs why ID`), one still
   `running` at the work itself, a parked `upstream_failed` node at a failed
   upstream ([dead letters](#runbook-dead-letters)).
3. A run that timed out stays FAILED (`jorb_dag.timed_out_at`): its jobs were
   cancelled and its gate releases nothing more. Fix the cause and run it
   again in place ([rerunning a DAG run](#runbook-rerunning-a-dag-run)): it is
   timed out no longer, and its run timeout is armed again from that start.
4. `hyper jobs doctor`'s `run_deadlines` WARNs when an SLA or run-timeout
   deadline is past its moment and unfired -- no monitor is running the
   engine's deadlines (`hyper jobs monitor`, or an installed queue's
   housekeeping) -- or when a deadline's handler failed for good: `hyper
   deadlines dead-letters list` names the error and `hyper deadlines
   dead-letters retry` re-arms it.

### Runbook: clearing a failed DAG node

**What you see.** A DAG run is `failed` (`hyper jobs dags runs --state
failed`, the DAG's grid on the front at `/dags/NAME` shows a red cell): one
of its nodes dead-lettered, and the nodes after it are parked
`upstream_failed` (`hyper jobs dags show RUN`).

**What to do.**

1. Find why: the node's error (`hyper jobs dags show RUN`, its job's page
   `/jobs/ID`), and what it logged in each attempt (`hyper jobs jobs logs ID
   [--attempt N]`, the job page's Logs).
2. Fix the cause (the code, the data, the upstream system), then clear the
   node and everything after it:

   ```bash
   hyper jobs dags clear RUN --node transform --reason "fixed the parser"
   ```

   The node and its downstream are `waiting` again with their attempts'
   outcomes gone (DXE checkpoints too; `--resume` keeps them), the finished
   nodes before them stay finished, and the run's gate releases them by their
   trigger rules; the run is `running` again. `--no-downstream` clears the node
   alone (what was parked behind it follows it when it finishes, as for a
   retry). On the front: the run's page (`/dag-runs/RUN`), **Clear** on the
   node's row; the API: `POST /api/dag-runs/RUN/clear {"nodes": ["transform"]}`.
3. If the work was done another way (loaded by hand, not needed), set the
   node's outcome instead -- the parked downstream runs as if it had finished:

   ```bash
   hyper jobs dags mark RUN --node load --state finished --reason "loaded by hand"
   ```

   `--state skipped` skips it (its downstream follows its trigger rules),
   `--state dead_lettered` fails it; `--result JSON` is a finished node's
   result, which a node bound to it receives.
4. A node a worker is running is refused by name: cancel it (`hyper jobs jobs
   cancel ID`) or clear with `--cancel-running`, which asks it to stop and
   clears it in one go.

Every clear and mark is in the jobs' history with you as the actor and the
reason you gave (`hyper jobs jobs history ID`, the `By` column; the job page),
and counted in `hyperdjango_jobs_operator_actions_total{action}`.

### Runbook: rerunning a DAG run

**What you see.** A run finished with a wrong answer (its input was fixed
upstream), or failed and every failure is now fixed, or it timed out.

**What to do.** Run it again in place -- the same run, the same logical
instant and params, its jobs keeping their history and attempt logs:

```bash
hyper jobs dags rerun RUN --reason "source data corrected"
hyper jobs dags rerun RUN --only-failed     # only its failed nodes and what they parked
```

The run goes back through admission (`queued`, then `running` when its DAG has
room under `max_active_runs`), every node is cleared, and the run's
`on_finished` / `on_failed` callbacks are not called a second time (each is
latched once per run). A node that started a child run reruns that child run
in place when it runs again; a mapped node is expanded again from its
upstream's list. On the front: **Rerun** / **Rerun failed** on the run's page;
the API: `POST /api/dag-runs/RUN/rerun`. To stop a run instead: `hyper jobs
dags cancel RUN` (every live job of it and of its child runs).

### Runbook: attempt logs not written

**What you see.** `JobsAttemptLogsNotWritten`
(`hyperdjango_jobs_attempt_log_write_failures_total`), and the worker logs
`attempt N: K log line(s) not written`: a worker could not write a batch of
a job's attempt-log lines to `jorb_log`. Those lines are lost; the job itself
is not affected.

**What to do.** It moves with the database's availability (a restart, a
failover: [the database restarted or failed
over](#runbook-the-database-restarted-or-failed-over)) and with a job deleted
while it ran. If it keeps moving, check `jorb_log`'s size
(`hyperdjango_jobs_table_total_bytes{table="jorb_log"}`) and the cap
(`JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT`): a job that logs in a tight loop keeps only
its newest lines (`hyperdjango_jobs_attempt_log_lines_dropped_total`), and
`JOB_ENGINE_LOG_LEVEL` raises the level captured.

### Runbook: an asset is stale or late

**What you see.** `JobsAssetFreshnessMissed`
(`hyperdjango_jobs_asset_freshness_missed_total`), the doctor's
`asset_freshness` WARN, a `late` badge on `/assets`, or `stale` there and in
`hyper jobs assets list --stale`. LATE is a freshness policy
(`Freshness(max_lag_seconds=)`): the asset's newest materialization, of any
partition, is older than its max lag -- recorded once per lateness
(`hyper jobs assets freshness`). STALE is computed: its declared
`code_version` changed since its newest materialization, an upstream it read
has a newer version with another data version, or an asset upstream of it is
stale.

**What to do.**

1. `hyper jobs assets show KEY` -- its causes, its newest events, and *why
   automation did or did not run it* (each decision with its reason: a failed
   blocking check upstream, a materialization already running, an upstream not
   yet updated under `on_cron(all_upstreams_updated=True)`).
2. Nothing decided at all: the doctor's `asset_automation` names consumers
   whose cursor stands behind their upstreams' events -- nothing runs the
   scheduler pass (`hyper jobs scheduler`, or an installed queue's
   housekeeping). An asset with no `automation=` is materialized only by hand,
   a backfill or a DAG: schedule it, or give it a condition.
3. A run was started and failed: its run page (`/dag-runs/ID`, linked from the
   decision) shows the node; clear or rerun it ([clearing a failed DAG
   node](#runbook-clearing-a-failed-dag-node)).
4. Materialize it now: `hyper jobs assets materialize KEY [--partition P]`, or
   the stale and missing partitions of a range:
   `hyper jobs assets backfill KEY --start ... --end ... --stale-only`.

### Runbook: a blocking asset check failed

**What you see.** `JobsAssetCheckBlocked`
(`hyperdjango_jobs_asset_checks_total{outcome="blocked"}`), the doctor's
`asset_checks` WARN, `check_failed` cells on the asset's partition grid. The
check's node dead-lettered with `blocking check '<name>' of asset '<key>'
failed`, its run failed, and every node downstream of the asset in that run is
parked (`upstream_failed`); automation reads nothing of that materialization.

**What to do.** `hyper jobs assets checks KEY` shows the answer and its
metadata. Fix the data -- materialize the asset again (a new materialization
gets fresh checks), or, when the data was fixed in place, re-run the check:
`hyper jobs dead-letters retry` on its node (or clear it on the run page). A
re-run check that passes moves the materialization to `passed` and the run's
gate releases its downstream; automation reads it from then on.

### Other playbooks

**A job is stuck running / hung.** `hyper jobs jobs inspect ID` — if past its
`timeout_at`, the monitor will retry/dead-letter it per its `on_timeout`
policy. To intervene now: `hyper jobs jobs cancel ID` (running jobs receive
the cancellation within ~1s and stop at their next await point).

**A queue is flooding the system.** `hyper jobs queues pause NAME`, then
inspect (`hyper jobs jobs list -q NAME`), bulk-cancel or fix, then resume.
For chronic pressure set `--max-active-jobs` / `--rate-limit` instead.

**A retry storm** (`rate(hyperdjango_jobs_attempts_total{outcome="retried"}[5m])` climbing,
one job class failing everywhere). Pause the queue (`hyper jobs queues pause
NAME`) or give the queue a circuit breaker
(`hyper jobs queues limits NAME --circuit-failure-threshold 5`, or
`JobQueue(circuit_failure_threshold=5)`), so the failing class is held
instead of retried into the ground; then follow [a circuit is
open](#runbook-a-circuit-is-open).

**Nothing is being claimed.** In order: `hyper jobs doctor` (a `WARN
jobs/job_threads` names any worker that is alive and claiming nothing; a
`WARN jobs/unclaimable` names work no live worker on that queue could ever claim);
`hyper jobs queues show NAME` (paused? limits hit?); `hyper jobs workers list`
(any live workers on that queue, and is any of them `not claiming`?); the
workers' own logs for `NOT CLAIMING` (abandoned job threads — see above) and
for `ABOVE this worker's priority ceiling` (jobs whose `priority` exceeds
`--priority-ceiling` — see [Priority, and the ceiling a worker claims
under](#priority-and-the-ceiling-a-worker-claims-under)) and for `PINNED to an
app version` (jobs pinned to a build this worker does not run — see [Pinning
in-flight work to a code
version](#pinning-in-flight-work-to-a-code-version)); and remember that a
`capability` no worker advertises is invisible in the same way.
`hyper jobs jobs why ID` answers it for one job.

## Alerting on the job engine

`services/pyjobby/alerts/jobs.rules.yml` is a Prometheus rule file for the
series the engine exports: load it into the Prometheus that scrapes the
application's `/metrics` (`mount_metrics`) or a standalone front's.
`scripts/test_jobs_alert_rules.py` holds every series and label it names to
the code, and every runbook to a section of this page.

| Alert                         | Series                                                    | Fires when                                                    | Runbook |
| ----------------------------- | --------------------------------------------------------- | ------------------------------------------------------------- | ------- |
| `JobsNoLiveWorkers`           | `hyperdjango_jobs_workers_live`, `hyperdjango_jobs_backlog_depth` | work is queued and no worker is alive, 5 m             | [lost workers](#runbook-lost-workers) |
| `JobsFleetWorkersDying`       | `hyperdjango_jobs_fleet_worker_deaths_total`              | more than 3 worker processes died in 15 m                     | [lost workers](#runbook-lost-workers) |
| `JobsWorkReclaimed`           | `hyperdjango_jobs_claimed_total{how="reclaimed"}`         | a monitor took work back from a dead worker. `released` — a live worker's own take-back after a dropped connection, which every database restart moves — does not count | [lost workers](#runbook-lost-workers) |
| `JobsDeadLettered`            | `hyperdjango_jobs_attempts_total{outcome="dead_lettered"}` | a job's retries were spent                                   | [dead letters](#runbook-dead-letters) |
| `JobsStuck`                   | `hyperdjango_jobs_stuck`                                  | jobs stuck in flight, 10 m                                    | [Timeouts](#timeouts) |
| `JobsBacklogOld`              | `hyperdjango_jobs_backlog_oldest_age_seconds`             | the oldest queued job waited over an hour                     | [Queue controls](#queue-controls-live-no-restarts) |
| `JobsCircuitOpen`             | `hyperdjango_jobs_circuits_open`                          | a circuit breaker holds a job class, 5 m                      | [a circuit is open](#runbook-a-circuit-is-open) |
| `JobsOwnerAdmissionTimeouts`  | `hyperdjango_jobs_owner_admission_timeouts_total`         | an owner's enqueue timed out on its admission lock            | [max_pending_per_owner](#max_pending_per_owner-one-callers-share-of-a-queue) |
| `JobsMonitorSweepFailing`     | `hyperdjango_jobs_monitor_sweep_failures_total`           | a monitor sweep failed                                        | [housekeeping failing](#runbook-housekeeping-failing) |
| `JobsHousekeepingFailing`     | `hyperdjango_jobs_housekeeping_pass_failures_total`       | in-process housekeeping (scheduler or monitor) failed         | [housekeeping failing](#runbook-housekeeping-failing) |
| `JobsScheduleFiringFailures`  | `hyperdjango_jobs_schedule_firing_failures_total`         | a schedule failed to fire                                     | [a schedule stopped firing](#runbook-a-schedule-stopped-firing) |
| `JobsScheduleDisabled`        | `hyperdjango_jobs_schedules_disabled_total`               | the engine disabled a schedule after repeated failures        | [a schedule stopped firing](#runbook-a-schedule-stopped-firing) |
| `JobsHookErrors`              | `hyperdjango_jobs_hook_errors_total`                      | a lifecycle hook raised                                       | [hook errors](#runbook-hook-errors) |
| `JobsSlaMissed`               | `hyperdjango_jobs_sla_missed_total{dag}`                  | a DAG run or node was not finished by its SLA instant         | [a DAG run missed its SLA](#runbook-a-dag-run-missed-its-sla) |
| `JobsDagRunTimedOut`          | `hyperdjango_jobs_dag_runs_timed_out_total`               | a DAG run passed its run timeout and was failed               | [a DAG run missed its SLA](#runbook-a-dag-run-missed-its-sla) |
| `JobsAssetFreshnessMissed`    | `hyperdjango_jobs_asset_freshness_missed_total`           | an asset was not materialized within its freshness policy     | [an asset is stale or late](#runbook-an-asset-is-stale-or-late) |
| `JobsAssetCheckBlocked`       | `hyperdjango_jobs_asset_checks_total{outcome="blocked"}`  | a blocking asset check failed, holding its asset's downstream | [a blocking asset check failed](#runbook-a-blocking-asset-check-failed) |
| `JobsAttemptLogsNotWritten`   | `hyperdjango_jobs_attempt_log_write_failures_total`       | a worker could not write a job's attempt log lines            | [attempt logs not written](#runbook-attempt-logs-not-written) |

The in-process counters (`claimed_total`, `attempts_total`, the failure
counters) are counted by the process that does the work, so scrape every
process that runs workers or housekeeping — each application serving
`mount_metrics`, and a `hyper jobs worker` fleet's — not only the front.

## Observability quick reference

| Question                            | Answer                                                                                  |
| ----------------------------------- | --------------------------------------------------------------------------------------- |
| Fleet health                        | `hyper doctor --category jobs` (`hyper jobs doctor`), `hyper jobs workers list`          |
| A worker is alive but doing nothing | `hyperdjango_jobs_workers_not_claiming`, `doctor`'s `job_threads` check                          |
| Queued work nothing can ever claim  | `hyperdjango_jobs_unclaimable`, `doctor`'s `unclaimable` check, then `hyper jobs jobs why ID` |
| Queue depths/ages                   | `hyper jobs queues list`, `/metrics` gauges                                               |
| What happened to job N              | `hyper jobs jobs history N`, `jobs steps N`                                               |
| Throughput/error rates              | `/metrics` rate gauges over the last 300 s + duration quantiles                         |
| A group of series missing a scrape  | `hyperdjango_telemetry_collector_errors_total{collector, reason}` on the same scrape    |
| Live event stream                   | the dashboard at `/live` on the front (`$BASE/live`, signed in; `$BASE` the front's URL) |
| Scripted access (deploys, cron, monitors) | a platform API key, `Authorization: Bearer <key>` on `/api/*` and the `/ws` upgrade (mint at `POST /api/keys`; [ADMIN_TOOLS.md](ADMIN_TOOLS.md#scripting-the-api-with-a-key)) |
| Progress of a running job           | `client.get_event(job_id, "progress")` (if the job publishes)                           |

The front's `/metrics` (behind the platform's scrape token,
`Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>`, not a session) is the platform's
Prometheus exposition: the telemetry registry's own `hyperdjango_*` series,
then the engine's, which are the platform's scrape-time collectors
(`hyperdjango.jobs.metrics`, registered by the front's startup with
`register_jobs_collectors(database)`). The series come in
five groups — live work, the 300 s window, the fleet, the unclaimable sweep,
the table footprint — each one query set, cached for its ttl (5–15 s; 60 s
for the footprint), bounded by its timeout, and shared by concurrent scrapes.
A group whose query fails or outlasts its bound is **absent** from that
scrape (never a stale value) while the others are served; with telemetry on,
the failure is counted in `hyperdjango_telemetry_collector_errors_total`.
The groups and their budgets are in the
[deployment guide](deployment-guide.md#metrics).

### Logs

Every job-engine process (`hyper jobs worker`, `hyper jobs scheduler`, `hyper jobs monitor`, the front,
`hyper jobs`) logs through the platform logger, `hyperdjango.logging`, to stderr,
configured the way every HyperDjango process is:

| Setting      | Environment               | Values                                   |
| ------------ | ------------------------- | ---------------------------------------- |
| `LOG_LEVEL`  | `HYPERDJANGO_LOG_LEVEL`   | `DEBUG`, `INFO` (default), `WARNING`, …  |
| `LOG_FORMAT` | `HYPERDJANGO_LOG_FORMAT`  | `text` (default) or `json` (one object per line, for a log aggregator) |

Under `hyper service run pyjobby` each process's output also goes to
`.hyper/run/service.pyjobby.<process>.log`; under systemd it is the unit's
journal (`journalctl -u hyperdjango-pyjobby-worker`). With telemetry on, a line
written inside a traced span carries `trace_id` / `span_id`.

What a JOB logs while an attempt of it runs is also kept with the job, per
attempt (`jorb_log`, `hyperdjango.jobs.attempt_logs`): read it with `hyper
jobs jobs logs ID [--attempt N] [--follow]`, `GET /api/jobs/ID/logs`, or the
job's page on the front (`/jobs/ID`). Each attempt keeps its newest
`JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` lines (default 1000; the count of earlier ones
dropped is shown first) at `JOB_ENGINE_LOG_LEVEL` and above, written by its worker
every `JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS` and before its outcome is recorded; a
failed attempt ends with the worker's note of how it failed. The lines are
deleted with the job, and a job that never terminates has them aged out at
`--retention-days`.

## Queue controls: what the limits actually promise

`max_active_jobs` and `rate_limit` are enforced by `jorb_claim()` in the
database, not by the workers, so they bind every claimer — a worker, a
script, anything that admits a job. Two consequences worth knowing:

- **The limits are exact, not approximate.** Claims for a queue that has
  either limit set are serialized against each other, so simultaneous
  claims cannot each read a stale count and admit past the cap.
- **They cost nothing when unset.** A queue with no limits never takes the
  lock and claims exactly as fast as it did before.

`rate_limit` counts **admissions** in the trailing `rate_period_seconds`
window — jobs picked up by a worker, not jobs that reached `running`. The two
differ by one statement, and counting the latter let a burst slip through.

### `lane_limits`: the same limits, per tenant

A queue-wide `max_active_jobs` is a fair-share scheme with one participant.
Put two tenants on the queue and the busier one takes the whole cap: the
other's work sits there queued, runnable, and never claimed, because the cap
is already full of somebody else's jobs.

`lane_limits` **re-scopes the limits that queue already has** to each
distinct `jorb.lane`:

```bash
hyper jobs queues limits ingest --max-active-jobs 4 --lane-limits
```

- `max_active_jobs 4` now means **4 in flight per key**, not 4 on the queue.
- `rate_limit R` per period now means **R admissions per key per window** —
  every key gets its own window.
- Jobs get their key at enqueue: `client.enqueue(..., lane="acme")`.
  It flows through every enqueue path (single, batch, `debounce`,
  `enqueue_identified`) and a **fork inherits it**, because it says whose
  work this is rather than which piece of work it is.

Three rules worth reading twice:

- **IT ADDS NO LIMIT OF ITS OWN.** On a queue with neither `max_active_jobs`
  nor `rate_limit` set, turning it on changes nothing at all — there is
  nothing to re-scope. `queues limits` warns when you do that.
- **THE NULL LANE IS A LANE.** Jobs enqueued without a `lane` form
  **one lane among the others**: counted, capped and admitted exactly like a
  named one. They are never hidden from the claim and never refused for being
  unlabelled. A fair-share scheme that quietly blackholes the work nobody
  remembered to label is a worse failure than the starvation it replaced, so
  the platform will not do it — you can adopt `lane` on a live queue
  one producer at a time.
- **Exactness is unchanged, and so is the cost tier.** A queue with a limit
  serialises its claims whether the limit is per queue or per lane, so the
  per-lane counts cannot be fooled by an uncommitted claim any more than the
  queue-wide ones could. A queue with **no** limit still never takes the lock,
  `lane_limits` set or not.

`hyper jobs queues show NAME` reports the scope on the limits themselves
(`Max active jobs: 4 PER lane`), and `hyper jobs jobs why ID` names
the lane a job is waiting behind and how many of that lane's jobs are in
flight. Work waiting on its lane's limit is **backlog, not unclaimable**:
`doctor`'s unclaimable sweep stays silent about it, because it is claimed the
moment the lane lets go.

What it costs is in [SCALE.md](SCALE.md#lane-limited-claims-what-fairness-costs).

### `max_pending_per_owner`: one caller's share of a queue

`lane_limits` shares what is IN FLIGHT; `max_pending_per_owner` bounds
what one caller may have PENDING at all. A job names its owner at enqueue —
`client.enqueue(..., owner=f"user:{uid}")`, `JobQueue.enqueue(..., owner=)`,
the typed `@job` enqueue, batches per row — and on a queue with the limit
set, an enqueue that would give the owner more than N **live** jobs (queued,
claimed, running, waiting) is refused with `OwnerLimitExceeded` and writes
nothing.

- **Exact across processes.** `jorb_admit_owners` takes a transaction-scoped
  advisory lock on (queue, owner) — the platform's `locked_key` lock, scoped
  to the install's schema — and counts AFTER it is granted, in a statement
  of its own, so it sees every enqueue for the owner that committed first.
  Inside a caller's transaction the lock is held until that commit, which is
  exactly as long as the caller's row is invisible to anyone else's count.
- **Scoped and cheap.** A job without an owner never calls the admission and
  keeps the plain enqueue statement; an owner on a queue with no limit costs
  one function call and a primary-key read. The count is an index-only scan
  of `jorb_owner_live_idx` (that owner's live rows only).
- **It is an admission, not a reservation.** Retry, rerun and fork keep or
  inherit the owner and are not refused by the cap — they are operator
  verbs — but what they revive counts from then on. Lowering the cap below
  an owner's backlog refuses that owner until the backlog drains.
- **The lock wait is bounded.** An enqueue for an owner whose lock another
  open transaction holds waits at most the client's `owner_admission_timeout_seconds`
  (`JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS`, default 5 s; each limited owner of a
  batch gets the bound), then is refused with `OwnerAdmissionTimeout`, writing
  nothing — a caller holding its transaction open cannot stall every enqueue
  for that owner behind it. The bound is a `lock_timeout` the admission sets
  for its own wait and restores at once (a refused wait's subtransaction
  rolls it back), so the caller's later statements keep their own; an
  uncontended admission takes the lock without waiting and sets nothing.

`hyper jobs queues pending QUEUE OWNER` shows an owner's count against the
cap; `hyperdjango_jobs_owner_limit_refusals_total{queue}` counts refusals and
`hyperdjango_jobs_owner_admission_timeouts_total{queue}` the lock waits that ran out
(per process: a refusal writes no row a scrape could count). A rising timeout
count names a caller that holds a transaction open across an owned enqueue.

### The circuit breaker: holding a failing job class

With `circuit_failure_threshold` N set on a queue, N consecutive failed
attempts (retried or dead-lettered — a cancel is not a failure) of one job
class — or, with `circuit_failure_window_seconds` W, N inside any W seconds —
OPEN that class's circuit, a `jorb_circuit` row every process reads:

1. **Open.** The claim skips the class's jobs for `circuit_recovery_seconds`.
   They are HELD: still `queued`, never refused, never dead-lettered, and the
   rest of the queue is claimed as usual. `jobs why ID` answers
   `circuit_open`.
2. **Half-open.** After the window, exactly one claim across the fleet takes
   a PROBE: in the same `jorb_claim` call that claims the job it writes
   `probe_job_id` and `probe_expires_at` on the circuit row, re-checked under the
   row's lock, so two claimers can never both probe.
3. **Settled.** The probe's success closes the circuit (count reset; the held
   jobs are claimed normally). Its dead letter re-opens it and restarts the
   window. Its retry or cancel hands the probe back without deciding — the
   next claim may probe again. A probe never heard from (worker lost) releases
   when its lease (`circuit_probe_lease_seconds`) lapses: the next claim
   treats it as free, and the monitor clears it from the row.

Without a window any success of the class resets the count, so the breaker
opens on N failures IN A ROW. With `circuit_failure_window_seconds` W it
opens on N failures within the last W seconds, successes between them
notwithstanding — the class that fails one call in three opens too. The
window is a ring of the class's last N failure times
(`jorb_circuit_failure`, one row per slot, bounded by N): each failure
overwrites the slot of the one N before it and the trigger reads one slot
back, so a failure costs O(1) however many the class has. The failures that
opened a circuit never count toward re-opening it once its probe succeeds,
nor do failures before a `circuits reset`. Outcomes are counted by the
`jorb_circuit_outcome` trigger, so the worker and the monitor's timeout and
lost-worker sweeps are all covered.

**Off costs nothing.** A queue without a threshold — every queue by default
— runs the claim it always ran and never reads `jorb_circuit`; its jobs carry
`circuit_guarded = false`, so the outcome trigger's WHEN filters them in C
without calling the function. With the breaker on, the claim walks past the
held rows that sort ahead of the first claimable one, like a saturated lane
under `lane_limits`.

`hyper jobs circuits list` lists the circuits (`--open` only the ones
holding work), `circuits reset QUEUE JOB_NAME` closes one by hand, the
web admin's Queues page shows and resets them, and `/metrics` carries
`hyperdjango_jobs_circuits_open{queue,job_name,state}` and
`hyperdjango_jobs_circuit_probes_total{queue,job_name}`.

## Retry, re-run, fork

Three verbs for "run this again", because they carry different risk. The
first two reuse the job's row; the third does not.

| Verb            | Row         | Starts from              | For                                                            |
| --------------- | ----------- | ------------------------ | -------------------------------------------------------------- |
| `dead-letters retry ID` | **same** id | its checkpoints (resume) | a dead-lettered job (any number, one statement)          |
| `jobs rerun ID` | **same** id | step 1 (or `--resume`)   | any terminal job, **including a finished one**                 |
| `jobs fork ID`  | **NEW** id  | `--from-step N`          | any job in any state, when the re-run must not be the same job |

- **Retry** — `hyper jobs dead-letters retry ID…|--queue|--job-name|--all`. Refuses a
  finished job: re-running successful work repeats its side effects, and
  that has to be asked for by name.
- **Re-run** — `hyper jobs jobs rerun ID`. Accepts a finished job. FRESH by
  default: the DXE step checkpoints **and the job's durable streams** are
  dropped and the job re-executes from step 1 — that is what "run it again"
  means. The streams go with the checkpoints because a stream position is one
  past the highest that key holds, so keeping them would have the new run's
  output land _after_ the old run's and every reader be handed the two runs
  concatenated as one. Add `--resume` to keep both instead; completed steps
  fast-forward (appending nothing, so the first attempt's rows stay the only
  copy) and the job continues where it stopped, which is how an interrupted
  durable job is resumed.
- **Fork** — `hyper jobs jobs fork ID --from-step N` (or `--from-failure`).
  Creates a **second job** that re-executes this one's work from step N,
  with steps 1..N-1 copied in as checkpoints so they fast-forward. The
  source is not touched at all — not its state, not its result, not its
  checkpoints — so it can be in _any_ state, running included.

Two more are for when the job is a DAG run's node, or nothing should run at
all: **clear** (`hyper jobs dags clear RUN --node N`, `dags rerun RUN` for
the whole run) re-runs nodes the way `jobs rerun` re-runs a job -- same rows,
fresh by default -- but through their run's gate, with everything after them;
**mark** (`hyper jobs jobs mark ID --state finished|dead_lettered|skipped`,
`dags mark RUN --node N`) sets an outcome by hand and runs nothing, its
dependents following as from a worker's. Both record you as the actor
([clearing a failed DAG node](#runbook-clearing-a-failed-dag-node)).

Reach for **fork** when the re-run must not be the same job:

- **replay an incident from just before the failing step.** Deploy the fix,
  `jobs fork ID --from-failure`, and the expensive prefix is not paid for a
  second time. The dead-lettered original stays dead-lettered as the record of what
  happened.
- **re-run an expensive pipeline's tail** under different behaviour, without
  destroying the run you already have.
- **change a row-level knob a retry cannot touch**: `--queue`, `--priority`,
  or different arguments.

What a fork inherits: job class, arguments, queue, priority, capability,
`uid`, tags, `lane`, and the retry/timeout policy — everything that
describes or labels the WORK (`uid` is a tenant tag and `lane` is a
tenant's fair-share lane, so a tenant's fork stays theirs and keeps counting
against their share).
What it does not: `pending_key`, `idempotency_key`, `debounce_key`,
`schedule_id`, DAG
membership, dependency edges, and every execution counter. A fork is a new
identity, so it cannot inherit one: two live rows sharing an idempotency key
would make that key mean nothing, and an `idempotency_key` promises there is
only one row holding it.

Streams, events and mailbox messages are **not** copied either — they are
the source's output, and the fork produces its own
([DXE.md](DXE.md#forking-a-job-a-new-row-from-a-checkpoint-prefix)).

Lineage is best-effort audit, not a dependency: `jobs inspect` shows
`Forked From` on the fork and `Forked Into` on the source, and retention may
reap the source at any time (the fork survives, and its own history row
keeps the id).

## Reading the latency numbers

`hyper jobs stats` reports queue wait and execution duration separately:

- **Avg/Max Queue Wait** — how long jobs sat before a worker picked them up
  (`claimed_at - run_at`). Rising wait with flat duration is a **capacity**
  problem: add workers, or raise `max_active_jobs`.
- **Avg Duration** — how long jobs ran once picked up (`finished - started`).
  Rising duration is a **code or dependency** problem.

A single blended "how long did the job take" number cannot tell these apart,
which is why it is not reported.
