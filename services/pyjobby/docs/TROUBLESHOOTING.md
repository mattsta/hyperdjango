# Jobs: troubleshooting

A symptom index. Every entry names the check that confirms it and the
document that explains it — the playbooks live in
[OPERATIONS.md](OPERATIONS.md), the scaling failure modes in
[SCALE.md](SCALE.md), and this file does not restate either.

## Start with `doctor`

```bash
hyper doctor --category jobs     # the platform doctor's job-engine checks
hyper jobs doctor                     # the same run, with hyper jobs's -c / --database
```

The engine's health checks are the platform doctor's `jobs` category
(`hyperdjango/jobs/doctor.py`, one of the platform's own check modules,
`hyperdjango.doctor.PLATFORM_CHECK_MODULES`). `hyper jobs doctor` is its alias: the same checks, the platform's
report, with this invocation's `-c/--config`, `--database` and the
`--max-depth` / `--max-age-seconds` backlog thresholds. It is the executable
version of "is the platform healthy", it runs in well under a second, and
`hyper jobs doctor` exits 1 on any FAIL (so does `hyper doctor --ci`) — so it
works as a cron probe, a CI gate, and a deploy smoke test. Run it before
reading logs.

The default output is the platform's terminal report, with each WARN and
FAIL followed by its remedy; `--json` is the platform's JSON (one entry per
check, with `name`, `status`, `message`, `detail` and `hint`), and `--ci` is
one plain line per check, which is what the transcripts here show:

```console
$ hyper jobs doctor --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
PASS  jobs/schema: schema installed as the models declare it (33 tables)
PASS  jobs/triggers: all schema triggers present (20)
PASS  jobs/notify_queue: NOTIFY queue 0.0% full
WARN  jobs/workers: no live workers seen in last 60s
PASS  jobs/job_threads: 0 live worker(s) claiming
PASS  jobs/queues: 1 queue(s) within the backlog thresholds (thresholds: depth 10000, age 3600s)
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
$ echo $?
0
```

FAIL means the platform cannot function and is the only thing that changes
the exit code. Lost capacity is a WARN, deliberately: "no live workers at
all" is a WARN, so one worker of ten refusing to claim cannot be graver. A
SKIP is a check that could not be asked — no database for the run, a
database that cannot be reached, a configuration that cannot be used, or a
schema missing what the check reads — and it says which; the check that
FAILed for that reason is in the same report. `hyper doctor` with no
`--category` runs these checks too, against whatever database it is given:
one with no job-engine table at all is reported as `SKIP jobs/schema` there
(it is not a job database) and as a FAIL when the run asks about the job engine.

Each check, what it asks, and the section here that takes it from a WARN
or FAIL to a fix. The middle column is the check's own description, the one
`hyper doctor --list --category jobs` prints; [the doctor
reference](../../../docs/doctor.md#category-jobs) has each in full.

<!-- BEGIN generated jobs doctor checks -->
<!-- regenerate: uv run python scripts/gen_jobs_doc_references.py --write -->

| Check | What it asks | Go to |
| ----- | ------------ | ----- |
| `database` | Can the run's database be reached? FAIL when it cannot: nothing in a job platform works without it, and every other check here SKIPs. | [Config and connection](#the-database-is-unreachable-or-the-config-is-wrong) |
| `config` | Is this deployment's configuration usable? | [Config and connection](#the-database-is-unreachable-or-the-config-is-wrong) |
| `schema` | Can the code that is running address this database? | [Schema is missing or stale](#the-schema-is-missing-or-stale) |
| `triggers` | Is every trigger the models declare (`schema.TRIGGERS`) present and as declared? | [Schema is missing or stale](#the-schema-is-missing-or-stale) |
| `notify_queue` | How full is the server's NOTIFY queue? Next to the triggers that fill it, and before anything about jobs: when this one goes, nothing else in the report can still be true -- enqueue and completion fail outright. | [NOTIFY queue saturation](#notify-queue-saturation) |
| `workers` | Is any worker alive, judged by THE liveness threshold `hyper jobs monitor` sweeps with -- this deployment's `liveness_grace_seconds`, not a constant? A literal here once drifted from `--liveness-grace-seconds` and called live workers dead. | [Nothing is being claimed](#nothing-is-being-claimed) |
| `job_threads` | Live workers that are claiming nothing. | [A worker is alive and doing nothing](#a-worker-is-alive-heartbeating-and-doing-nothing) |
| `queues` | Is any queue's backlog too deep or too old? | [The backlog is growing](#the-backlog-is-growing) |
| `lane_limits` | A queue that asked for per-lane limits and set no limits. | [One lane is backed up](#one-lane-is-backed-up-and-the-rest-of-the-queue-is-fine) |
| `backfill` | A schedule whose own concurrency cap swallows its backfill allowance. | [A schedule is not firing](#a-schedule-is-not-firing) |
| `unclaimable` | Work no live worker on its queue could ever claim. | [Jobs sit queued forever](#jobs-sit-queued-forever-and-nothing-is-wrong-with-the-workers) |
| `blocked_waiters` | Waiters parked on failed upstreams. | [Jobs are landing in the dead letters](#jobs-are-landing-in-the-dead-letters) |
| `dag_runs` | DAG runs held by a gate that should be open. | [DAGS.md § The run's gate](DAGS.md#the-runs-gate-and-its-outcome) |
| `parked_waits` | Jobs parked on a DXE wait (wait_message, wait_event, wait_jobs, wait_dag_run) that should have been woken: past their wait's timeout, or with what they wait on already there. The writer of that thing wakes a parked job in its own transaction and the monitor's sweep is the level trigger behind it; a parked wait left standing means the sweep is not running. | [DXE.md § Parked waits](DXE.md#parked-waits-waiting-that-holds-no-worker) |
| `sla_misses` | DAG runs and nodes that missed their SLA in the last day (`jorb_sla_miss`), by DAG, and how many of those runs are still going -- an OPEN miss is a run late right now. | [DAGS.md § Run policies](DAGS.md#run-policies-callbacks-slas-run-timeout) |
| `run_deadlines` | The engine's deadlines on the platform's ledger -- DAG run and node SLAs, run timeouts, assets' freshness policies: one past its moment unfired means nothing runs them (the monitor does), and one whose handler failed for good means an SLA or a freshness policy went unjudged or a run was never timed out. | [DAGS.md § Run policies](DAGS.md#run-policies-callbacks-slas-run-timeout) |
| `asset_freshness` | Assets past their freshness policy's max lag right now (their newest materialization, of any partition, older than it), and the freshness misses recorded in the last day (`jorb_asset_freshness_miss`). | [ASSETS.md § Freshness](ASSETS.md#freshness) |
| `asset_checks` | Asset partitions whose newest materialization a BLOCKING check failed: its downstream is held and automation does not read it until a re-run check passes. | [ASSETS.md § Checks](ASSETS.md#checks) |
| `asset_automation` | Automation consumers (assets with `automation=`, DAGs with `on_update=`) whose cursor has stood for five minutes behind an event of an asset they read: nothing is evaluating them. | [ASSETS.md § Automation](ASSETS.md#automation-assets-and-dags-scheduled-on-data) |
| `mailbox` | Unread durable mail older than a day. | [STATECHARTS.md § Waiting](STATECHARTS.md#waiting) |
| `dead_letters` | Dead-lettered jobs ('dead_lettered' is the terminal dead-letter state). | [Jobs are landing in the dead letters](#jobs-are-landing-in-the-dead-letters) |
| `schedules` | Enabled schedules more than five minutes past their next run (the scheduler is not running, or not keeping up), and schedules the ENGINE disabled -- disable_after_failures reached (firings that failed, or the schedule's jobs dead-lettering in a row), a firing it refused, a timing it cannot evaluate. Either stops a schedule's work with nothing else saying so; an operator's own pause is not reported. | [A schedule is not firing](#a-schedule-is-not-firing) |
| `circuits` | Circuit breakers holding a job class right now (open, or half-open with its probe out): the class's jobs are not claimed. WARN, naming each held (queue, job class) and how many of its jobs wait -- held work is not lost, but nothing else says it is not running. | [OPERATIONS.md § A circuit is open](OPERATIONS.md#runbook-a-circuit-is-open) |
| `housekeeping` | Is anything there to fire this schema's schedules? WARN when enabled schedules are more than five minutes overdue AND neither the standalone scheduler (`hyper jobs scheduler`) nor an application's embedded housekeeping is running on the schema: nothing will ever fire them. A running firer holds the schema-scoped firer lock (`pg_locks`, `jobs.db.FIRER_LOCK_KEY`), so another schema's scheduler in the same database does not count. | [A schedule is not firing](#a-schedule-is-not-firing) |

<!-- END generated jobs doctor checks -->

Age is the more honest queue alarm than depth: a deep queue that is
draining is fine; an old queue is not. Tune the thresholds per install with
`hyper jobs doctor --max-depth N --max-age-seconds S` (`hyper doctor` runs on
the defaults).

## Symptom index

| Symptom                                                       | Section                                                                                     |
| ------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| One named job is not running                                  | `hyper jobs jobs why ID`, then [Nothing is being claimed](#nothing-is-being-claimed)          |
| Jobs sit in `queued`, workers look idle                       | [Nothing is being claimed](#nothing-is-being-claimed)                                       |
| Jobs sit queued forever and the workers are fine              | [Jobs sit queued forever](#jobs-sit-queued-forever-and-nothing-is-wrong-with-the-workers)   |
| `jobs why` says `app_version_unmet`                           | [Jobs sit queued forever](#jobs-sit-queued-forever-and-nothing-is-wrong-with-the-workers)   |
| A worker heartbeats but never claims                          | [A worker is alive and doing nothing](#a-worker-is-alive-heartbeating-and-doing-nothing)    |
| Queue depth or age climbing                                   | [The backlog is growing](#the-backlog-is-growing)                                           |
| A debounced job looks stuck — `run_at` keeps moving        | [Nothing is being claimed § `run_at`](#nothing-is-being-claimed)                         |
| One tenant's jobs pile up while the rest of the queue drains  | [One lane is backed up](#one-lane-is-backed-up-and-the-rest-of-the-queue-is-fine) |
| `lane_limits` is on and nothing is being limited         | [One lane is backed up](#one-lane-is-backed-up-and-the-rest-of-the-queue-is-fine) |
| A stream reader never ends                                    | [A stream reader hangs](#a-stream-reader-hangs-or-a-job-dies-on-a-closed-stream)            |
| `StreamClosedError` in the dead letters                                | [A stream reader hangs](#a-stream-reader-hangs-or-a-job-dies-on-a-closed-stream)            |
| A finished job's stream came back empty                       | [A stream reader hangs](#a-stream-reader-hangs-or-a-job-dies-on-a-closed-stream)            |
| An enqueue returned an old, already-finished job              | [An enqueue returned an old job](#an-enqueue-returned-an-old-already-finished-job)          |
| The table grows even though retention is on                   | [Retention is falling behind](#retention-is-falling-behind)                                 |
| Enqueues start failing platform-wide                          | [NOTIFY queue saturation](#notify-queue-saturation)                                         |
| A cron schedule stopped running                               | [A schedule is not firing](#a-schedule-is-not-firing)                                       |
| Jobs stuck in `claimed` or `running`                          | [A job is stuck](#a-job-is-stuck-in-claimed-or-running)                                     |
| `dead_lettered` count rising                                        | [Jobs are landing in the dead letters](#jobs-are-landing-in-the-dead-letters)                                 |
| `column ... does not exist`, `relation "jorb" does not exist` | [Schema is missing or stale](#the-schema-is-missing-or-stale)                               |
| `Job class not found`                                         | [A job class cannot be imported](#a-job-class-cannot-be-imported)                           |
| A job ran twice                                               | [A job ran more than once](#a-job-ran-more-than-once)                                       |
| A process exits immediately at startup                        | [Config and connection](#the-database-is-unreachable-or-the-config-is-wrong)                |

---

## The database is unreachable, or the config is wrong

Every entry point exits non-zero when it cannot resolve or load its
configuration, and says which of the two failed. `doctor` reports them as two
checks, so a bad config file is never blamed on the database:

```console
$ hyper jobs -c /nonexistent.toml doctor --ci
PASS  jobs/database: database connected
FAIL  jobs/config: configuration unusable: Cannot use config file /nonexistent.toml: '/nonexistent.toml' doesn't exist
...
SKIP  jobs/workers: not checked: the configuration is unusable (see jobs/config)
$ echo $?
1
```

The checks that judge by the configuration (`workers`, `job_threads`,
`unclaimable` — the liveness grace) SKIP until it is fixed. With no database
configured at all, `hyper jobs doctor` refuses before running anything
(`Error: No database configured`, exit 1), as every `hyper jobs` verb does.

Every process resolves the jobs database one way
(`hyperdjango.jobs.db.jobs_database_url`): the URL its flag names
(`--database`, which every `hyper jobs …` command takes), else the
platform setting `JOB_ENGINE_DATABASE_URL` (`HYPER_JOB_ENGINE_DATABASE_URL`), else the
platform's database
(`HYPER_DATABASE_URL`, `DATABASE_URL`, the libpq `PG*` set, or the settings
tiers). The front (`services/pyjobby/app.py`) and `hyper jobs web` / `ws`
read their jobs through the same resolver (their accounts stay on their own
database, the service's under `hyper service run pyjobby`), and `hyper doctor
--category jobs` asks about it too unless the run names `--database`. With none of those set,
every `hyper jobs …` command says so by name (`No database configured`).
Every one reads its config file the same way: a file named with `-c/--config`
must exist (a container that names a config it does not mount fails at
startup, naming the file); without one, `./jobs.toml` is read when present
and the `JOBS_*` environment and the defaults otherwise. A
file that still carries a `[web_listen]` table is refused by every process,
naming what replaced it, and so is a `[db_params]` key the native driver
cannot honour (`statement_cache_size`, `requirepeer`, a value such as
`sslmode = "fastest"`), naming the key and why. So is a key the file may not hold
(a typo, an uppercase spelling, a branding key),
a `${NAME}` reference to a variable that is not set (named in the refusal:
set it, or write `$${` for a literal), and a value of the wrong type — in the file or in a
`JOBS_*` variable, which overrides the file:

```console
$ JOBS_PRIORITY_CEILING=ten hyper jobs doctor --ci
...
FAIL  jobs/config: configuration unusable: Cannot use the configuration: Invalid configuration in the JOBS_* environment: JOBS_PRIORITY_CEILING='ten': not a bare run of ASCII digits
...
```

The full matrix is in
[deployment-guide.md § Configuration](deployment-guide.md#configuration).

A database that goes away _after_ startup is not an incident: the platform
driver opens a new connection for the next statement, so a worker claims
again at its next poll, the scheduler retries its poll after 5 s, and the
monitor runs its next sweep. Nothing needs restarting, and restarting a
worker only abandons its in-flight jobs to the monitor. What a worker does
with a claim whose commit the dropped connection swallowed, and what the
logs, metrics and readiness show meanwhile:
[OPERATIONS.md § the database restarted or failed over](OPERATIONS.md#runbook-the-database-restarted-or-failed-over).

## The schema is missing or stale

Both cases are a `FAIL schema`, and both are fixed by the same command.

**No schema at all:**

```console
$ hyper jobs doctor --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
FAIL  jobs/schema: schema not installed
SKIP  jobs/triggers: triggers not checked: no jobs schema in this database
PASS  jobs/notify_queue: NOTIFY queue 0.0% full
SKIP  jobs/workers: not checked: the schema is missing what this check reads (see jobs/schema)
...
$ echo $?
1
```

**A schema of the wrong shape** — it has `jorb`, so a presence-only check
would pass it, but it is not what the models declare. `doctor` compares the
live catalog against the models (`hyperdjango/jobs/models.py`), the same comparison
`hyper setup` acts on, and names what differs:

```console
$ hyper jobs doctor --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
FAIL  jobs/schema: schema installed, but 3 difference(s) from the models: table jorb_dag: Create index jorb_dag_retention_idx on jorb_dag(created_at); table jorb_worker: Create index jorb_worker_retention_idx on jorb_worker(shutdown_at); table jorb_schedule_log: Create index jorb_schedule_log_retention_idx on jorb_schedule_log(fired_at)
...
$ echo $?
1
```

The remedy is the finding's hint — printed under it in the terminal report,
`hint` in `--json` — and it is the setup command
(`run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup)`)
unless the setup would refuse a change.

It names up to five and then counts the rest; `hyper jobs db status` lists
every one, and exits 1 until there are none:

```console
$ hyper jobs db status
Schema: 3 difference(s) from the models (run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup))
  table jorb_dag: Create index jorb_dag_retention_idx on jorb_dag(created_at)
  table jorb_worker: Create index jorb_worker_retention_idx on jorb_worker(shutdown_at)
  table jorb_schedule_log: Create index jorb_schedule_log_retention_idx on jorb_schedule_log(fired_at)
```

Neither ends the report in a traceback. Every check below `schema` whose
query addresses an object this database does not have answers
`SKIP … not checked: the schema is missing what this check reads (see
jobs/schema)`, naming the missing object in its detail; every check whose
query still runs (the server's NOTIFY queue, a table that is intact) answers
as usual. A dropped or edited **trigger** has a check of its own, because
nothing raises when one is missing
(`FAIL jobs/triggers: triggers not as declared: …`).

**Fix: `hyper setup --app services.pyjobby.app:app`** (or `hyper jobs db
setup` against `hyper jobs`'s database). On an empty database it builds the
whole schema; on an existing one it adds what is missing — a table, column,
index, constraint, comment — and replaces a function, trigger or view that
is not as declared. A change only an operator can decide — rows that would
not convert, a NOT NULL column with no value for the rows already there —
is refused by name after everything else is done; `doctor` and `db status`
then say `(a change is refused: reconcile the rows it names by hand, then
run: hyper jobs db setup)` instead of prescribing a command that would
refuse. See
[deployment-guide.md § The database](deployment-guide.md#the-database).

If a stale schema is reached by a command rather than by `doctor`, you get
a message instead of a traceback — `hyper jobs` turns every
undefined-table/column/function error into the same answer:

```console
$ hyper jobs workers list
Error: The database schema is missing or out of date: relation "jorb_worker" does not exist
Error: Install it (run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup)), then confirm with `hyper jobs doctor`.
$ echo $?
1
```

The same handler covers a missing _column_ (`column "job_threads" does not
exist`), a missing function and a missing schema, and it sits on the root
command group — so every `hyper jobs` subcommand, including ones added later,
answers a stale database the same way.

A worker or the monitor hitting the same condition logs the database's own
error — a `hyperdjango.db.ProgrammingError` carrying SQLSTATE `42703`
(undefined column) or `42P01` (undefined table). Either naming a `jorb*`
table means this database does not match this version of the engine; run
`hyper setup` and confirm with `doctor`. (`hyper jobs worker`, `hyper jobs monitor` and
`hyper jobs scheduler` also ask before they start, and exit 2 with the same remedy
when the schema is missing.)

## Nothing is being claimed

**If you have a job id, start with `hyper jobs jobs why ID`.** It is the
executable version of this whole section: it asks the claim path itself
which of these conditions is refusing the job and answers with the numbers
behind it — the paused queue, the cap and what is filling it, the missing
capability and what _is_ advertised, the app version the job is pinned to and
what the fleet runs, the priority ceiling, the `run_at`, the blocking job
and its state. The priority-ceiling and app-version cases in particular cannot
be reached any other way at runtime.

```console
$ hyper jobs jobs why 48822

Job 48822: capability_unmet
queued  reports  myapp.jobs.RenderVideo  priority 100  cap gpu
--------------------------------------------------
This job requires capability 'gpu' and none of the 1 live worker(s) on 'reports' advertises it (they advertise: cpu). Start a worker with `hyper jobs worker --queue reports --capabilities gpu`.

    capability:                      gpu
    workers_live:                    1
    workers_with_capability:         0
    advertised_capabilities:         cpu
```

`--json` gives a monitoring script the same answer with a stable `reason`
code; the reason table is in
[ADMIN_TOOLS.md § Why is this job not running?](ADMIN_TOOLS.md#why-is-this-job-not-running).

The rest of this section is the same walk by hand — for when the symptom is
"the queue is not moving" and there is no one job to point at:

1. **`hyper jobs doctor`.** A `WARN jobs/job_threads` finding names any
   worker that is alive and claiming nothing — that is a different problem,
   below. A `WARN jobs/unclaimable` finding names work that no live worker on that queue
   could ever claim, and is the next section.
2. **`hyper jobs queues show NAME`.** Is it `Paused: yes`? Is
   `Max active jobs` or `Rate limit` set and binding? Both are enforced in
   the database, so they bind every claimer, and a paused queue stops
   claims within a fraction of a second.
3. **`hyper jobs workers list`.** Are there live workers _on that queue_?
   Read the Queue column, not the worker count. `--workers` is **per
   queue**, and no worker is ever started on a queue you did not name:
   `hyper jobs worker --queue reports --workers 4` is four workers, all on `reports`, and
   `--queue reports --queue billing --workers 4` is eight workers, four
   on each. See
   [deployment-guide.md § Worker settings](deployment-guide.md#worker-settings).
4. **Capability.** A job with a `capability` no worker advertises is
   invisible to those workers. Workers advertise with `--capabilities`.
5. **App version.** A job with an `app_version` is claimed only by a worker
   advertising the same one (`hyper jobs worker --app-version`), so a job pinned to a build
   the fleet has rolled past is invisible to all of them. `hyper jobs workers
list` has an App Version column and `hyper jobs jobs inspect ID` prints the
   job's pin when it has one. An idle worker also logs the condition once a
   minute: grep its log for `PINNED to an app version`. Jobs with no pin are
   never affected — the job opts in, never the worker.
6. **Priority — and remember the direction.** A **lower** `priority` is
   claimed **sooner**; the big numbers are the ones nothing runs. Each
   worker has a ceiling (`hyper jobs worker --priority-ceiling`, default 1000) and claims only
   `priority <= ceiling`, so a job above every live worker's ceiling is
   invisible to all of them. `hyper jobs jobs inspect ID` shows the job's
   `Priority`; compare it against the `--priority-ceiling` the fleet was started
   with. Rows enqueued through `JobClient` cannot get into this state (the
   client refuses them), so when it happens the row arrived another way —
   raw SQL, a schedule, a tool. An idle worker also logs it once a minute:
   grep its log for `ABOVE this worker's priority ceiling`. Fix by lowering
   the job's `priority` or by running a worker with a `--priority-ceiling` that covers
   it — see
   [OPERATIONS.md § Priority](OPERATIONS.md#priority-and-the-ceiling-a-worker-claims-under).
7. **`run_at`.** A job with a future `run_at` is _supposed_ to be
   invisible — that is how retry backoff and durable sleep are
   implemented. `hyper jobs jobs inspect ID` shows it.

   **A debounced job is this case, working as designed**, and it is the one
   where `run_at` keeps moving while you watch. `client.debounce()` parks
   one job per key and every duplicate enqueue of that key pushes the row
   further out, so a busy key can sit `queued` for as long as its producers
   keep going. `hyper jobs jobs why ID` says so in as many words and gives the
   two numbers that settle it — when it fires, and the cap past which no
   bounce may defer it (`none` if the caller asked for no cap, in which case
   the answer is to look at the producers, not the fleet):

   ```console
   $ hyper jobs jobs why 51203

   Job 51203: deferred
   queued  search  myapp.jobs.ReindexDocument  priority 100
   --------------------------------------------------
   Deferred: run_at is 4s in the future (2026-07-29T11:02:19+00:00). This is how retry backoff, `enqueue_at` and durable sleep are implemented — nothing is wrong. This job is DEBOUNCED on key 'reindex:8814': every duplicate enqueue of that key moves run_at further out and replaces this row's arguments, so it fires once the burst stops — and no later than 2026-07-29T11:02:45+00:00, its cap.

       run_at:                       2026-07-29T11:02:19+00:00
       seconds_until_run_at:         4.0
       debounce_key:                    reindex:8814
       debounce_deadline_at:               2026-07-29T11:02:45+00:00
   ```

   See
   [CLIENT_LIBRARY.md § Debouncing a burst](CLIENT_LIBRARY.md#4c-debouncing-a-burst-debounce).

8. **The worker's own log**, for `NOT CLAIMING` (next section).

`hyper jobs queues pause` / `resume` and `queues limits` change all of this
live, with no restart — see
[OPERATIONS.md § Queue controls](OPERATIONS.md#queue-controls-live-no-restarts).

## Jobs sit queued forever and nothing is wrong with the workers

Every other signal reads healthy: the workers heartbeat, the queue is not
paused, no cap is binding, the dead letters is empty, and the jobs never fail —
because they are never _tried_. They are runnable and **invisible to every
live worker on their queue**, so nothing claims them, nothing times them
out, and no age-based check looks at `queued`. Left alone they sit there
forever.

`doctor` sweeps for exactly this:

```console
$ hyper jobs doctor --ci
...
PASS  jobs/workers: 1 live worker(s) seen in last 60s
PASS  jobs/job_threads: 1 live worker(s) claiming
PASS  jobs/queues: 1 queue(s) within the backlog thresholds (thresholds: depth 10000, age 3600s)
WARN  jobs/unclaimable: 5 claimable job(s) that no live worker can claim: 3 on 'reports' above every live worker's ceiling (priority 500; the highest --priority-ceiling among 1 live worker(s) is 100; e.g. jobs 1, 2, 3); 1 on 'reports' needing capability 'gpu', which none of the 1 live worker(s) advertises (they advertise: cpu; e.g. jobs 4); 1 on 'reports' needing app version '2026.07.01', which none of the 1 live worker(s) advertises (they advertise: 2026.07.28; e.g. jobs 5)
```

and its hint (under the line in the terminal report, `hint` in `--json`) is
the remedy: _they are runnable and INVISIBLE to every live worker on their
queue, so nothing ever claims them: they stay queued forever, never fail, and
never reach the dead letters. Raise the fleet's ceiling (hyper jobs worker --priority-ceiling N), start a
worker advertising the capability (hyper jobs worker --queue Q --capabilities C), start a worker on
the app version the job wants (hyper jobs worker --queue Q --app-version V), or change the
job (hyper jobs jobs set-priority ID N, hyper jobs jobs set-app-version ID
[V|--clear]). Remember lower priority = more urgent. `hyper jobs jobs why ID`
explains any one of them in full._

Three causes, and the finding says which, per queue:

- **Above every live worker's ceiling.** A worker claims only
  `priority <= --priority-ceiling` (default 1000) and **lower priority is more urgent**, so
  a big number is not "run it last", it is "run it never". Fix by raising
  the fleet's ceiling (`hyper jobs worker --queue reports --priority-ceiling 5000`, which must be
  declared on the client too — see
  [OPERATIONS.md § Priority](OPERATIONS.md#priority-and-the-ceiling-a-worker-claims-under))
  or by lowering the jobs: `hyper jobs jobs set-priority ID 900`.
- **A capability nobody advertises.** The line names what the fleet _does_
  advertise. Fix by starting a worker with it: `hyper jobs worker --queue reports --capabilities gpu`.
- **An app version nobody runs.** The job was pinned to a build
  (`app_version`) so that its in-flight work would not resume on new code,
  and the deploy moved past it. The line names the versions the fleet _does_
  advertise. Two fixes, both documented: run the version the job asked for
  (`hyper jobs worker --queue reports --app-version 2026.07.01`), or change the job —
  `hyper jobs jobs set-app-version ID 2026.07.28` to repin it to what is
  running, or `hyper jobs jobs set-app-version ID --clear` to unpin it so any
  worker will take it. Nothing can refuse this pin at enqueue time, because
  the fleet it has to match is whatever is running when the job is finally
  claimed — which is why it is swept for here.

Take an id from the line and `hyper jobs jobs why ID` for the full per-job
answer with the numbers behind it. Rows enqueued through `JobClient` cannot
reach the priority case (the client refuses them), so when it happens the
row arrived another way — raw SQL, a schedule, a tool.

The check is a **WARN**, never a FAIL: the platform is healthy, the workload
is not. A queue with **no live workers at all** is not reported here — that
is the `workers` check above it, and a different remedy (start a worker,
rather than change what the running ones accept). Alert on it the same way
you alert on the dead letters: it is a condition nothing else in the system will ever
tell you about.

From Prometheus, that alert is `hyperdjango_jobs_unclaimable > 0` — the same
sweep, labelled by queue and by cause:

```
hyperdjango_jobs_unclaimable{queue="reports",reason="above_worker_ceiling"} 3
hyperdjango_jobs_unclaimable{queue="reports",reason="capability_unmet"} 1
hyperdjango_jobs_unclaimable{queue="reports",reason="app_version_unmet"} 1
```

It sits beside `hyperdjango_jobs_workers_not_claiming` for the same reason: both name
a fleet that looks healthy on every other series. Backlog depth, throughput,
worker liveness and the dead letters all read normal while these jobs sit there, so
an alert built on them alone never fires. The label says which remedy above
applies; take an id from `doctor` or `hyper jobs jobs why ID` for the detail.

## One lane is backed up and the rest of the queue is fine

The queue drains, throughput looks normal, `doctor` is clean — and one
tenant's jobs are hours old while everyone else's run in seconds. On a queue
with `lane_limits` that is usually the feature working, not failing:
that tenant is at **its own share** of the limit, and its work waits while
the other lanes keep going.

Ask the job:

```console
$ hyper jobs jobs why 84213
reason: queue_at_max_active_jobs
lane 'acme' of queue 'ingest' is at its concurrency cap: 4 job(s) claimed
or running against a cap of 4 — this queue counts its limits PER
lane, so other lanes keep draining and only this one is held
back. ...
```

The `details` carry `lane_limits` and `lane`, and the count is
that **lane's** in-flight, not the queue's — so the number you would raise is
the one that is actually binding. Three real fixes, in order of how often
they are right:

1. **Nothing.** The lane is being throttled on purpose. Look at how far
   behind it is (`hyper jobs queues stats`, `hyper jobs stats`) and decide
   whether the share is wrong or the tenant is simply sending more than its
   share allows.
2. **Raise the share** — `hyper jobs queues limits ingest --max-active-jobs 8`.
   It is per lane, so this raises it for every tenant.
3. **Give that tenant its own queue** if its backlog is enormous. A lane
   parked at its cap with a huge backlog in front of the queue's claim order
   is the one shape that costs the claim path real work
   ([SCALE.md](SCALE.md#lane-limited-claims-what-fairness-costs)).

Two answers that mean something else:

- `reason: queue_at_max_active_jobs` with `lane_limits: false` — the
  limit is queue-wide and one tenant _is_ taking all of it. That is the
  condition `--lane-limits` exists to fix.
- Jobs with **no** `lane` piling up — they are their own lane, and
  they are at that lane's cap. They are never hidden: if they were, `jobs
why` would say so and `doctor`'s unclaimable sweep would find them.

A lane at its limit is **backlog, not unclaimable work**. `doctor` stays
silent about it deliberately: it is claimed the instant the lane lets go, so
reporting it would drown the sweep that finds work no worker can _ever_
claim.

### The opposite shape: `lane_limits` on, and nothing limited

```
WARN  jobs/lane_limits: 1 queue(s) set lane_limits with neither max_active_jobs nor rate_limit, so there is nothing to re-scope and every lane is unlimited: ingest
```

This is the failure the section above cannot show you, because nothing is
backed up: **`lane_limits` caps nothing on its own.** It is not a
limit, it is a **scope** — it makes `max_active_jobs` and `rate_limit` count
per distinct `lane` instead of per queue. Set with neither of them,
there is nothing to re-scope: every lane is unlimited, one tenant can take
the whole queue, and the deployment believes tenants are isolated.

Nothing else reveals it. `queues show` prints `Lane Limits: yes` and is
telling the truth about the column; `queues list` and `queues stats` print
`-` for both limits, which reads as "no cap here" rather than "the isolation
you configured is inert". Only `doctor` puts the two facts side by side.

Two fixes, and which one is right depends on what was meant:

```bash
hyper jobs queues limits ingest --max-active-jobs 8   # give it a limit to scope
hyper jobs queues limits ingest --no-lane-limits # or drop the scope
```

`queues limits ... --lane-limits` on a queue with neither limit set
says so at the time, too — the command reports that it changed the scope and
added no cap, rather than leaving you to notice.

## A worker is alive, heartbeating, and doing nothing

The worst shape of outage there is: on liveness alone this worker is
indistinguishable from a healthy idle one. It has abandoned job threads
filling its pool — synchronous jobs that blew their deadline, which nothing
can interrupt — so it refuses to claim work it cannot start.

`doctor` names up to three of them and then summarises, and
`hyper jobs workers list` shows the same state per worker:

```
WARN  jobs/job_threads: 1 of 4 live worker(s) not claiming -- worker 42 (host-b:9910, queue heavy) 8/8 job threads abandoned

ID  Host      PID    Queue  Status        Threads  Last Seen  Current Job
2   host-b    9910   heavy  not claiming  8/8      3s ago     -
```

Alert on `hyperdjango_jobs_workers_not_claiming > 0`, and watch
`hyperdjango_jobs_worker_job_threads_abandoned_max` for the approach: 7 of 8 is one
timed-out job away from a worker doing nothing and reads identically to 0
of 8.

It is a WARN, not a FAIL: the condition is self-healing — the threads
finish and the worker resumes. If it persists, that queue's job class
blocks far past its timeout, and the fix is a shorter timeout, an
interruptible implementation, or a dedicated queue and worker for it.
Raising `--job-threads` buys tolerance, not stoppability.

Full behaviour, the registry columns, and why both counts are published:
[OPERATIONS.md § Abandoned job threads](OPERATIONS.md#abandoned-job-threads-when-a-worker-stops-claiming-on-purpose).

## The backlog is growing

`doctor`'s `queues` check names each queue over a threshold (and lists every
queue in its detail); `hyper jobs stats` says whether it is capacity or
code:

```
Throughput:        0.35 jobs/s (finished)
Arrivals:          0.35 jobs/s (created)
Balance:           +0.00 jobs/s (keeping up)
...
Avg Duration:      0.00s
Avg Queue Wait:    7.00s
```

- **Arrivals sustained above throughput** is the definition of falling
  behind. Add workers, or raise `--max-active-jobs` if a cap is binding.
- **Rising queue wait with flat duration** is capacity.
- **Rising duration** is a code or dependency problem — profile the job,
  not the platform.

If the backlog is a runaway producer rather than missing capacity,
`hyper jobs queues pause NAME`, triage, then resume; for chronic pressure set
`--max-active-jobs` / `--rate-limit` instead of pausing.

## Retention is falling behind

Retention is on by default, and a sweep that cannot keep up is worse than
none — the dashboard says retention is enabled while the table grows
forever. So it says so, at WARNING:

```
Retention expired jobs: deleted 5000 and stopped on its 5.0s budget with a backlog still pending — retention is falling behind
```

Caught up looks like this, at INFO:

```
Retention expired jobs: deleted 1200, caught up
```

Raise `--retention-batch-size`, or `--retention-max-seconds` if the monitor
has headroom — but understand the trade: the budget is what stops a
retention backlog from delaying timeout enforcement and dead-worker
recovery, which decide how long a stuck job stays stuck. If the arrival
rate genuinely exceeds what one monitor can delete, shorten
`--retention-days` instead.

Confirm from the storage side with `hyper jobs stats`, which reports table
bytes and dead-tuple ratio per table. Background:
[SCALE.md § Retention falling behind ingest](SCALE.md#2-retention-falling-behind-ingest).

Do not write a cleanup cron alongside it. A hand-rolled `DELETE` competes
with the sweeps, misses the tables that hang off `jorb`, and can delete a
terminal job that a `waiting` job still depends on — retention refuses
those on purpose.

## NOTIFY queue saturation

The highest-severity failure mode in the system, because it is a cliff
rather than a gradient. PostgreSQL's async notification queue is
server-wide and bounded, and **at 100% every transaction that issues a
NOTIFY fails** — which means no job can be enqueued or completed anywhere.

```
WARN  jobs/notify_queue: NOTIFY queue 31.0% full, and it should be near empty
FAIL  jobs/notify_queue: NOTIFY queue 62.0% full -- at 100% every enqueue and completion fails platform-wide
```

`doctor` WARNs at 25% and FAILs past 50%, well before the edge;
`hyperdjango_jobs_notify_queue_usage_ratio` is the metric to alert on.

The queue drains only as fast as the **slowest connected listener**, so the
cause is almost always a consumer that stopped reading — a wedged
dashboard, a stuck front, an abandoned `LISTEN` session. Find it in
`pg_stat_activity` and end it. There is no channel to turn off for relief:
all six remaining channels are load-bearing, and five of them are already
demand-gated (an unobserved job emits none). The sixth,
`jorb_schedule_executed`, is **ungated on purpose** — its consumer, the
websocket dashboard, has no polling fallback, so a gate would drop events
rather than delay them — and it costs nothing here, because it fires once
per schedule _execution_ on `jorb_schedule_log`, at cron rate, never on a
job hot path. Full argument:
[SCALE.md § NOTIFY queue saturation](SCALE.md#3-notify-queue-saturation-the-cliff).

A missing trigger is the opposite failure and `doctor` checks it
separately, by name, over every trigger the schema installs
(`hyperdjango.jobs.schema.TRIGGERS`) — the six NOTIFY triggers plus
`jorb_history_record`, `jorb_dag_complete` and `jorb_circuit_outcome`.
Nothing raises when one goes missing: waiters silently degrade to their
polling fallback, the audit trail silently stops being written, or a job
class's circuit stops counting its outcomes. `FAIL jobs/triggers` names the
ones that are gone. That is a stale-schema symptom; see above.

## A schedule is not firing

```
WARN  jobs/schedules: 1 enabled schedule(s) overdue by >5m (is a scheduler running: `hyper jobs scheduler`, or an application's <queue>.housekeeping?)
```

In order:

1. **Is a scheduler running?** Two things fire schedules: `hyper jobs
   scheduler` (a process of its own), or an application's embedded queue,
   whose housekeeping thread fires them (readiness names it
   `<queue>.housekeeping`). Nothing fires without one of them.
2. **Is the schedule enabled?** `hyper jobs schedules show NAME`. Two things
   disable a schedule on their own, and both log at ERROR:
   - **`disable_after_failures`** — `Schedule 'X' disabled: Disabled after 5
     consecutive failures (threshold: 5)`, or `Disabled after 5 of its jobs
     dead-lettered in a row (threshold: 5)`; `schedules show` prints it on its
     `Disabled By Engine:` line. Fix the job, then
     `hyper jobs schedules enable NAME` (both failure counts start again).
     This is the schedule's own threshold, not the per-job-class circuit
     breaker (`jorb_circuit`, `hyper jobs circuits list`), which holds jobs
     and never disables a schedule.
   - **Unevaluatable** — `Schedule N disabled: ...`. A cron expression or
     timezone that cannot be evaluated can never get a new `next_run_at`, so
     leaving it enabled would make it due forever and fail on every poll.
     Disabling it is the only outcome that both stops the spin and is
     visible. Delete and re-add it with a valid expression; `schedules add`
     validates both up front.
3. **Was it skipped rather than failed?** `hyper jobs schedules history NAME
   --result skipped` (the results are `fired`, `failed` and `skipped`) —
   `max_active_runs`, the backpressure threshold and a priority above the
   scheduler's ceiling each skip a fire deliberately.
4. **Missed fires are not backfilled unless the schedule asked.** A scheduler
   that was down at fire time skips those ticks and `next_run_at` advances from
   now — that is `backfill_limit 0`, the default. A schedule created with
   `--backfill-limit N` instead fires the **N most recent** missed ticks on
   recovery (never more, however long the outage) and records the older excess
   as one `skipped` row with `skip_reason = 'backfill_limit'` naming how many
   ticks and which window. `hyper jobs schedules show NAME` reports the bound;
   `hyper jobs schedules history NAME --result skipped --json` shows what a
   recovery dropped. Backfilled fires are refused by `max_active_runs` and
   backpressure exactly like on-time ones, so a bound of N does not guarantee
   N fires — check the skip reasons. Full rules:
   [RECURRING_SCHEDULER.md § Missed fires after an outage](RECURRING_SCHEDULER.md#missed-fires-after-an-outage-backfill_limit-default-0).

Everything a schedule means is in
[RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md).

## A job is stuck in `claimed` or `running`

Usually it is not stuck — it is being handled.

```bash
hyper jobs jobs why ID       # who holds it, since when, and is that worker alive
hyper jobs jobs inspect ID   # the whole row
```

`jobs why` answers the question that decides what to do here: it names the
worker (host, pid), when the job was claimed, its deadline, and **whether
that worker is still heartbeating** — a registered worker the registry no
longer counts as live is the difference between "busy" and "the monitor is
about to requeue this".

If it is past its `timeout_at`, `hyper jobs monitor` will retry or dead-letter it
per its `on_timeout` policy on its next sweep (10s by default). If its
worker's host died, the monitor requeues its in-flight jobs within
`liveness_grace_seconds` (60s) and the job resumes from its last completed DXE
step. Both are automatic, and both need a monitor on the database — `hyper
jobs monitor`, or an application process whose `JobQueue` / `EmbeddedWorkers`
runs embedded housekeeping. With neither, a dead worker's jobs stay where
they are (a live worker takes back only its own lost claims). That is the
first thing to check.

To intervene now: `hyper jobs jobs cancel ID`. Running jobs receive the
cancellation within about a second and stop at their next await point.

**Do not requeue jobs with hand-written SQL.** An `UPDATE jorb SET state =
'queued'` writes no history row, skips the `on_timeout` policy, and hands
the row back to a claimer while the original execution may still be alive.
The platform's own recovery advances `run_epoch`, which is what fences a
superseded execution out of writing results or checkpoints; a manual update
does not, and the two executions race. Use `hyper jobs jobs rerun ID`.

A note on what a timeout can interrupt: async code is genuinely stopped at
its await point. A _synchronous_ `task()` runs in a worker thread — the
deadline fires on time and the job is recorded as timed out, but the thread
runs to completion and its result is discarded. That thread is the one that
later shows up as abandoned. Details in
[OPERATIONS.md § Timeouts](OPERATIONS.md#timeouts).

## Jobs are landing in the dead letters

The dead letters is exactly `state = 'dead_lettered'` — the terminal state after retries
are exhausted. There is no separate table and no error-count heuristic.

```bash
hyper jobs dead-letters list
hyper jobs jobs history ID     # every attempt, with its error
hyper jobs jobs steps ID       # where a durable pipeline stopped
```

`jobs history` is the useful one: the job has kept a single row since it
was enqueued, so the per-attempt trail is the only place the earlier
failures exist.

After a code fix, `hyper jobs dead-letters retry ID` requeues the same row with a
fresh attempt budget. A DXE job resumes from its last completed
checkpoint; `hyper jobs jobs rerun ID` wipes the checkpoints and
restarts from step 1 (`--resume` keeps them).

`hyper jobs jobs fork ID --from-failure` is the same recovery under a **new
id**: it creates a second job that starts at the step that failed, with the
completed prefix copied in as checkpoints, and leaves the dead-lettered original
untouched as the record of the incident. Take it instead of `dead-letters retry`
when the evidence must survive the recovery, when the fork needs a
different queue or priority (`--queue`, `--priority`), or when the job has
already been retried as far as it can be. See
[OPERATIONS.md § Retry, re-run, fork](OPERATIONS.md#retry-re-run-fork).

Watch `Dead-lettered` in `hyper jobs stats` and `Retry Pressure` next to it —
retries that eventually succeed cost throughput without ever reaching the
dead letters, so a flat dead letters with rising retry pressure is still a problem.

## A job class cannot be imported

```
FileNotFoundError: Job class not found: job.email.SendEmail; search path: [...]
TypeError: job.email.SendEmail is not a Job subclass (hyperdjango.jobs.Job; got ...)
```

The worker resolves `job_name` as a dotted path at execution time, so the
class must be importable _by the worker process_, not by whatever enqueued
it — and the message prints the search path it used. Check, in order: the
dotted path recorded on the job (`hyper jobs jobs inspect ID` prints it,
case-sensitively), the worker's `--sys-path` flags, and `PYTHONPATH` in the
unit or container that starts it. The `TypeError` variant means the path
resolved to something that is not a `hyperdjango.jobs.pj.Job` subclass — usually a
module, or the wrong name in the right module.

This crashes the job, so it retries and eventually dead-letters — the
signature is a whole job class arriving in the dead letters at once after a deploy
that moved a module.

## A job ran more than once

Retries re-run `task()` from the beginning unless the job checkpoints its
work. That is the design: at-least-once execution, with the tools to make
it exactly-once where it matters.

First rule out the one _configuration_ that repeats every long job: a
deployment `liveness_grace_seconds` at or below the worker heartbeat interval (10s
default, `hyper jobs worker --heartbeat-interval-seconds`). Live workers then look dead between
beats and their in-flight jobs are requeued mid-run, over and over — the
signature is the monitor logging `Requeued job ... from dead worker` for
workers that are alive, `attempts` and `error_count` climbing on jobs that
never finish (each lost running attempt counts as a failed one, so they
end in the dead letters at `max_attempts`), and a monitor startup WARNING
naming the two flags. Raise the grace (default 60s, 6× the heartbeat); a
`jobs.toml` or an embedded fleet that sets a grace under two heartbeats is
refused outright.

- **Durable steps** — `self.step(...)` records each completed step, and a
  completed step never runs twice, fenced by `run_epoch` against a zombie
  execution. This is the real answer for side effects. See
  [DXE.md](DXE.md).
- **`pending_key`** — a partial unique index makes one _queued_ row per
  `(pending_key, queue)`, so duplicate submissions collapse into one job.
  This is the enqueue-side guard, not the execution-side one. Note that it
  **re-arms**: the key is released the moment a worker claims the job, so it
  stops a duplicate that has not started and nothing after that.
- **`idempotency_key`** — the enqueue-side guard for work that must happen once
  and only once. Its unique index has no state predicate, so the row holds
  the key while it runs and after it terminates, and a second enqueue
  returns the existing job's id instead of raising. **Bounded by retention:**
  when the sweep reaps the terminal row the key is free again and the same
  identity creates a new job — so if you are seeing a second run days or
  weeks later, check `--retention-days` before suspecting the index, and
  scope keys to a time you can name (`nightly-rebuild:2026-07-29`, not
  `nightly-rebuild`). See
  [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#4b-at-most-once-work-idempotency-keys).
- **`client.debounce()`** — the enqueue-side guard for a _burst_: the
  duplicates are not refused and not answered with the existing job, they
  **move** it, so a hundred enqueues become one run carrying the last call's
  arguments. Use it when the duplicates are genuine (nine edits really did
  happen) and only the final state matters. See
  [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#4c-debouncing-a-burst-debounce).
- **Idempotent side effects** — the fallback when none of them applies.

Note that a re-run you asked for is a separate verb precisely because it
repeats side effects: `dead-letters retry` refuses a finished job, `jobs rerun`
accepts one. See
[OPERATIONS.md § Retry, re-run, fork](OPERATIONS.md#retry-re-run-fork).

---

## An enqueue returned an old, already-finished job

The quietest failure on the enqueue side, and the mirror image of the one
above: nothing raised, nothing warned, you were handed a job id — and it is
the id of a job that ran last Tuesday. `enqueue(..., idempotency_key=K)`
promises **at most one row per key, in any state**, so a key that some
earlier call already used does not create a second job; it returns the first
one. If your code then waits on that id it gets last Tuesday's result
immediately, and if it checks the state it finds `finished` before the work
it just asked for has happened at all.

Confirm it in one call, before doing anything else:

```python
existing = await client.get_job_by_identity("nightly-rebuild")
# JobView(id=91, state='finished', queue=..., job_name=..., priority=100,
#         created_at=<last Tuesday>) or None
```

`None` means the key is free and the enqueue really did create the job. A
`JobView` means the key is taken, and its `state` and `created_at` say by
what (`hyper jobs jobs inspect 91` has its `started_at` and `finished_at`).

The fix in the calling code is to stop guessing which of the two happened:

```python
job_id, created = await client.enqueue_identified(
    "myapp.jobs.Rebuild", idempotency_key="nightly-rebuild"
)
if not created:
    log.info("rebuild %s was already under way (or done) as job %s", ..., job_id)
```

`enqueue_identified` returns exactly the same job id as `enqueue` would; the
only difference is that it also tells you whether **this** call is the one
that created it. The plain `enqueue` returns a bare int because most callers
do not care — but the id alone can never distinguish the two, because both
outcomes return the same one.

Then fix the key. An `idempotency_key` never re-arms while its row exists, so
a key that names a recurring piece of work (`nightly-rebuild`) is claimed by
the first run **forever**, or until retention reaps it — which is the other
half of the surprise: the promise is at most once _for as long as the row
survives_ (`--retention-days`), so the same key comes back to life on
retention's schedule rather than never. Scope keys to a time or an object
you can name — `nightly-rebuild:2026-07-29`, `order:4711:ship` — and the
question stops arising. `hyper jobs jobs inspect ID` prints `Identity:` for
exactly this reason: it is the field that says re-submitting the work will
not produce a new job. See
[CLIENT_LIBRARY.md § At-most-once work](CLIENT_LIBRARY.md#4b-at-most-once-work-idempotency-keys).

If what you wanted was "collapse duplicates that have not started yet, and
re-arm once one is claimed", that is `pending_key`; if it was "collapse a
burst into one run with the latest arguments", that is `client.debounce()`.
Both are in the list in the previous section.

## A stream reader hangs, or a job dies on a closed stream

Durable streams (`self.stream_write` / `client.read_stream`) have three
failure shapes and they look nothing alike.

**The reader never ends.** `async for row in client.read_stream(id, key)`
stops on the first of two things: the closing marker that
`stream_close(key)` writes, or the job reaching a terminal state. A job that
never calls `stream_close` **and** never terminates satisfies neither, so
the reader waits — correctly, and forever. That is not a hang in the reader,
it is a job that has not finished; check the job first:

```bash
hyper jobs jobs why ID       # running? deferred? waiting on something?
hyper jobs jobs steps ID     # what it has completed
```

A long-lived durable machine is the usual case, and the answer is to bound
the read rather than the job: `asyncio.timeout()` around the loop. A stream
has no deadline of its own because the job's is the real one. Note the
second stop condition covers cancels and timeouts: a terminal job's stream
is over whether or not it was closed, and one final read happens after the
terminal state is observed, so a row committed just before the end is still
delivered.

**`StreamClosedError` in the dead letters.** The job appended to a stream it had
already closed, or closed the same key twice. It is recorded as a step
failure and consumes the job's retry budget exactly like any other raise,
so the symptom is a job that retries a few times and then dead-letters with
that error naming the job and the key. It is deliberately not idempotent: a
second `stream_close` is not a retry — the marker's own checkpoint
fast-forwards on replay — it is two call sites both believing they own the
end of the stream, and an append after the marker lands where no reader will
ever look. Fix the call site; there is no flag.

**A finished job's stream came back empty.** Stream rows are reaped on the
**checkpoint** window, not the job window: `jorb_stream` rows of `finished`
jobs older than `--checkpoint-retention-days` (default **1 day**) are
deleted while the job row itself stays for `--retention-days` (default 30).
So a job that succeeded last week still has its row, its result and its
history, and no stream at all — a stream exists to be read _while the job
runs_, and every reader stops at the terminal state anyway. If a stream's
contents are part of the answer rather than progress reporting, return them
(or a pointer to them) as the job's `result`, which lives on the job window.
`dead_lettered` and `cancelled` jobs keep their streams until the whole row ages
out, because a retry resumes from those rows.

---

## When you still need SQL

Everything above has a command, and the commands write history where hand
SQL does not. When you genuinely need to look at the raw tables, look —
but treat writes as out of bounds:

```sql
-- what the platform thinks it is doing, right now
SELECT state, count(*) FROM jorb GROUP BY state;

-- is autovacuum keeping up on the hot table
SELECT n_live_tup, n_dead_tup FROM pg_stat_user_tables WHERE relname = 'jorb';

-- who is not draining the notification queue
SELECT pg_notification_queue_usage();
```

`hyper jobs bench plans` is the tool for "is a query still using its index" — it
EXPLAINs every hot query against seeded data and exits non-zero on a
sequential scan. Run it in CI; it is the only check that catches this class
of problem before production.

## Reporting a problem

Include the version (`hyper jobs version`), the PostgreSQL version, the full `hyper jobs
doctor` output, and — if it concerns one job — `hyper jobs jobs history ID`
and `hyper jobs jobs steps ID`. Those four answer most questions without a
round trip.
