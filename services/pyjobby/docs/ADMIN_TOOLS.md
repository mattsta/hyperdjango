# Jobs: the admin surface

Three ways to drive a running platform, over one backend:

|                              | What it is                                         | Best for                    |
| ---------------------------- | -------------------------------------------------- | --------------------------- |
| `hyper jobs`                   | the operator CLI                                   | everything below; scripting |
| the web admin                | the service front's pages, JSON API and `/metrics` (or `hyper jobs web`) | dashboards, browsing, scripts with a key |
| `hyperdjango.jobs.admin_api.AdminAPI` | the Python API both of the above call              | custom automation           |

This is the reference for _what exists_. What to do with it when something
is wrong is [OPERATIONS.md](OPERATIONS.md) (playbooks) and
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) (symptoms). Every command here was
run against a live database; the outputs are real.

## Connecting

`hyper jobs` connects to the platform's database
(`hyperdjango.conf.resolve_database_url()`: a settings override, else
`HYPER_DATABASE_URL`, else `DATABASE_URL`, else the libpq `PG*` set), or to
the one `--database` names. The config file never chooses the database;
it is read for the fleet's numbers (`priority_ceiling`, `liveness_grace_seconds`),
and `JOBS_PRIORITY_CEILING` / `JOBS_LIVENESS_GRACE_SECONDS` override it
(see [the config file](deployment-guide.md#the-config-file)):

```bash
export DATABASE_URL=postgresql://user:pass@host:5432/jobs
hyper jobs doctor                                              # the platform's database
hyper jobs --database postgresql://user:pass@other:5432/jobs doctor
hyper jobs -c /etc/jobs/jobs.toml doctor                 # the fleet's numbers from there
JOBS_LIVENESS_GRACE_SECONDS=300 hyper jobs doctor           # or from the environment
```

A config file `hyper jobs` cannot use — one named with `-c` that does not
exist, or any file (named, or present at the default `./jobs.toml`) that
does not load — is refused by name before the command does anything,
including one whose `[db_params]` names a parameter the driver cannot
honour. Only an absent
default path means "no config file", and the platform defaults.

Every command is `hyper jobs <words>` on the platform's command framework
(`docs/commands.md` at the repository root). `-c/--config` and
`--database` belong to the `jobs` group, so they go before the
command's words or after them: `hyper jobs -c prod.toml jobs list` and
`hyper jobs jobs list -c prod.toml` are the same command. `hyper jobs`
(or any group, `hyper jobs jobs`) lists what is under it; `--help` after a
command shows its arguments and options.

```console
$ hyper jobs
Usage: hyper jobs <command> [OPTIONS]

  The job engine: durable jobs on PostgreSQL, operated from here, and the processes that run them

Options of jobs:
  -c, --config <str>  Config file path (default ./jobs.toml, when it exists): priority_ceiling, liveness_grace_seconds, app_version, snapshot_interval_seconds, [db_params] (connection parameters) and [worker] (what `hyper jobs worker` runs: --print-config shows it); the JOBS_* environment variables override it. A file named here must exist.
  --database <str>  PostgreSQL URL of the jobs database, used as given. Defaults to the JOB_ENGINE_DATABASE_URL setting (HYPER_JOB_ENGINE_DATABASE_URL), else the platform's database (HYPER_DATABASE_URL / DATABASE_URL / the PG* set), with the config file's [db_params] merged in

Commands:
  bench all             Run every benchmark and print one summary table.
  ...
  circuits list         List the per-job-class circuit breakers (jorb_circuit)
  ...
  dags runs             List DAG runs, newest first, with their stored state
  ...
  doctor                Run the job platform's health checks (exit 1 on any FAIL)
  jobs cancel           Cancel one or more jobs.
  ...
  web                   Serve the web admin alone: the pages, /api/*, /api/keys, /metrics and
  worker                Run a fleet of workers: --workers threads on EACH --queue, one process
  workers list          List registered workers (live and recently dead)
  workers stats         Show worker registry statistics
  ws                    Serve the live dashboard alone: the page at /, the feed at /ws and its
```

### Exit codes: scripts can rely on them

Operator-facing failures exit non-zero. A job that does not exist, a job in
the wrong state for the verb, an unusable config, an unreachable database,
or any `doctor` FAIL all exit 1:

```console
$ hyper jobs jobs inspect 999999999
Error: Job 999999999 not found
$ echo $?
1
```

Arguments that were wrong before anything was attempted exit **2**, the
status the command framework itself uses for a usage error — an unknown `--state`, a
malformed `--tag`, a limit that is not a number, a priority above the
worker ceiling:

```console
$ hyper jobs jobs list --state bogus
Error: Unknown job state: 'bogus'
Error: Valid states: queued, claimed, running, waiting, finished, dead_lettered, cancelled, skipped
$ echo $?
2
```

So `1` means "I tried and could not", `2` means "I did not try". An empty
_answer_ is not a failure either — `dead-letters list` on an empty dead-letter list, or `queues
show` for a queue with no jobs and no control row, exit 0.

Machine-readable output is `--json`, available on `jobs list`, `jobs
inspect`, `jobs why`, `jobs history`, `jobs steps`, `jobs retry-stats`,
`jobs timeout-stats`, `queues list`, `queues show`, `queues stats`, `workers
list`, `workers stats`, `dead-letters list`, `stats`, `schedules list`, `schedules
show`, `schedules history`, `schedules stats`, `dags list`, `dags
trigger`, `dags runs`, `dags show`, `dags visualize`, `dags backfill`, `dags
backfills`, `dags sla-misses`, `doctor` and `db status`. Every verb that
changes something takes `--json` too and prints its outcome -- the shape the
admin API and the front answer (`jobs cancel`, `jobs delete`: each outcome
and each refused id with why; a refusal exits 1 after every id is reported). The `dags` verbs
(list, trigger, backfill, limits, runs, SLA misses) are [DAGS.md § Operating](DAGS.md#operating).

```bash
hyper jobs dead-letters retry --all          # one statement, every dead letter
```

## `db` — schema setup and status

```console
$ hyper jobs db
Usage: hyper jobs db <command> [OPTIONS]

  Manage the database schema (setup / status)
...
Commands:
  setup   Build the schema the models declare, or bring this one to it
  status  Show how the schema differs from the models
```

The engine's schema is declared once, by its models (`hyperdjango/jobs/models.py`), and
`db setup` is exactly what `hyper setup --app services.pyjobby.app:app` does
to the engine's tables, run against `hyper jobs`'s database
(`hyperdjango.schema_setup.setup_schema` over the models, through
`hyperdjango.jobs.schema.install`):

- **A fresh database** gets every table in foreign-key order, then every
  declared function, trigger and view.
- **An existing database** is brought to the models: what is missing — a
  table, column, index, constraint, comment, storage parameter — is added,
  and a function, trigger or view that is not as declared is replaced. A
  change only an operator can decide (rows that would not convert, a NOT
  NULL column with no value for the rows already there) is refused by name,
  after everything else has been done, and the command exits 1.

There are no migration files and nothing records a version: the comparison
is always the live catalog against the models. It is idempotent, so it
belongs in every deploy — a deploy step or an init container rather than
every worker's startup. Setups of one schema run one at a time: a second
waits on the schema's setup lock (up to `SETUP_LOCK_WAIT_SECONDS`, 600 s),
then finds the work done.

```console
$ hyper jobs db setup
Schema set up as the models declare it: 33 table(s), 17 function(s), 20 trigger(s), 3 view(s)
```

`db status` is the read-only half: what `db setup` would change, and exit 1
unless it would change nothing.

```console
$ hyper jobs db status
Schema: 3 difference(s) from the models (run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup))
  table jorb_dag: Create index jorb_dag_retention_idx on jorb_dag(created_at)
  table jorb_worker: Create index jorb_worker_retention_idx on jorb_worker(shutdown_at)
  table jorb_schedule_log: Create index jorb_schedule_log_retention_idx on jorb_schedule_log(fired_at)
```

The differences are read out of the catalog by the platform's own
comparison — the repair plans `hyper setup` applies
(`SchemaRepairer.plan_many`) and the declared-object probes
(`schema_object_drift`) — so `db status`, `doctor` and `hyper setup` cannot
disagree. A healthy database prints `Schema: as the models declare it (15
tables, 8 functions, 10 triggers)`; one with no job-engine tables prints
`Schema: not installed (…)`. `--json` prints the same facts as
`{complete, missing_tables, table_drift, object_drift}`.

See
[deployment-guide.md § The database](deployment-guide.md#the-database) for
where it runs in a deploy.

## `doctor` — the health entry point

The checks are the platform doctor's `jobs` category (`hyperdjango/jobs/doctor.py`,
one of the platform's own check modules, `hyperdjango.doctor.PLATFORM_CHECK_MODULES`), so
`hyper doctor --category jobs` runs them, and `hyper jobs doctor` is its
alias with `hyper jobs`'s `-c/--config` and `--database` and two backlog
thresholds. One implementation of each check; the report, `--json` and
`--ci` are the platform's.

<!-- BEGIN generated jobs doctor help -->
<!-- regenerate: uv run python scripts/gen_jobs_doc_references.py --write -->

```console
$ hyper jobs doctor --help
Usage: hyper jobs doctor [OPTIONS]

  Run the job platform's health checks (exit 1 on any FAIL)

  The platform doctor scoped to its `jobs` category -- exactly
  `hyper doctor --category jobs --opt jobs.config=FILE --opt
  jobs.max_depth=N --opt jobs.max_age_seconds=S`, with this command's
  --config, --database and backlog thresholds. `hyper doctor --list
  --category jobs` lists the checks it runs and what each one asks. What
  this alias adds is a refusal: with no database configured it exits 1
  rather than reporting every check that reads one as skipped.

  The report is the platform's (--json and --ci are its formats); the exit
  code is its CI gate's: 1 when any check FAILs, 0 when every check passed,
  warned or skipped -- in every format.

Options:
  --max-depth <int>  (default: 10000)  WARN when a queue's runnable backlog exceeds this many jobs
  --max-age-seconds <int>  (default: 3600)  WARN when a queue's oldest runnable job is older than this many seconds
  --json  The platform's JSON report
  --ci  The platform's plain CI report
Options of jobs:
  -c, --config <str>  Config file path (default ./jobs.toml, when it exists): priority_ceiling, liveness_grace_seconds, app_version, snapshot_interval_seconds, [db_params] (connection parameters) and [worker] (what `hyper jobs worker` runs: --print-config shows it); the JOBS_* environment variables override it. A file named here must exist.
  --database <str>  PostgreSQL URL of the jobs database, used as given. Defaults to the JOB_ENGINE_DATABASE_URL setting (HYPER_JOB_ENGINE_DATABASE_URL), else the platform's database (HYPER_DATABASE_URL / DATABASE_URL / the PG* set), with the config file's [db_params] merged in
```

<!-- END generated jobs doctor help -->

The refusal prints `No database configured`: without it, every database
check would be SKIPped under exit 0.

A live platform, idle (`--ci`, the format that names each check; the
default terminal report shows the same findings under a `jobs` heading,
each WARN and FAIL followed by its remedy):

```console
$ hyper jobs doctor --ci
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
$ echo $?
0
```

`--json` is the platform's report shape: `summary` counts, and under
`categories` the `jobs` entry's `checks`, each with `name`, `status`
(`pass`/`warn`/`fail`/`skip`), `message`, `detail`, `hint` (the remedy) and
`duration_ms`. The exit code does not change with the format.

### What the `schema` check actually checks

Presence is not enough to certify a schema: a database installed from a
different revision has `jorb`, so "is jorb there" looks healthy while the
very next query dies on a missing column.

So the check is the **shape**: every table, column, constraint, index,
function and view the models declare, read out of the catalog by the same
comparison `hyper setup` acts on (`hyperdjango.jobs.schema.status`). Three verdicts:

| Verdict | Message                                                                              |
| ------- | ------------------------------------------------------------------------------------ |
| FAIL    | `schema not installed`                                                               |
| FAIL    | `schema installed, but N difference(s) from the models: …` — up to five named, then a count |
| PASS    | `schema installed as the models declare it (N tables)`                               |

Each FAIL's hint is the remedy: the setup command
(`run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup)`).
A database with no job-engine table at all is a FAIL when the run asked about
the job engine (`--category jobs`, `hyper jobs doctor`) and a SKIP in an unscoped
`hyper doctor`, which runs every category against whatever database it is
given.

A schema that differs, named:

```console
$ hyper jobs doctor --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
FAIL  jobs/schema: schema installed, but 3 difference(s) from the models: table jorb_dag: Create index jorb_dag_retention_idx on jorb_dag(created_at); table jorb_worker: Create index jorb_worker_retention_idx on jorb_worker(shutdown_at); table jorb_schedule_log: Create index jorb_schedule_log_retention_idx on jorb_schedule_log(fired_at)
...
$ echo $?
1
```

Neither FAIL ends the report in a traceback: every check below `schema`
whose query addresses something missing SKIPs, naming the missing object
(`not checked: the schema is missing what this check reads (see
jobs/schema)`), and every check whose query still runs answers.
`hyper jobs db status` prints every difference. When one of them is a change
`hyper setup` would refuse, the hint says so — `a change is refused:
reconcile the rows it names by hand, then run: hyper jobs db setup` — rather
than sending the operator to a command that will refuse.

Triggers get their own check, outside the schema verdict, because nothing
raises when one is missing: the platform just quietly stops waking waiters
or recording history. Every trigger the models declare
(`hyperdjango.jobs.schema.TRIGGERS`) is compared with its declaration, so a trigger that is present but edited is a FAIL too
(`FAIL  jobs/triggers: triggers not as declared: jorb_history_record on
jorb: not as declared`).

### The `unclaimable` check — work the fleet cannot see

The fleet-wide sweep for the condition
[`jobs why`](#why-is-this-job-not-running) answers one job at a time: a job
that is `queued`, due, and that **no live worker on its queue could ever
claim**. Three ways in, and the check names which one, per queue:

| Cause                  | The line says                                                   | Fix                                                                                    |
| ---------------------- | --------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| `above_worker_ceiling` | `N on 'queue' above every live worker's ceiling (priority …)`       | `hyper jobs worker --priority-ceiling` higher, or `hyper jobs jobs set-priority ID N` lower                     |
| `capability_unmet`     | `N on 'queue' needing capability 'x', which none … advertises`  | start a worker with `hyper jobs worker --queue Q --capabilities x`                                             |
| `app_version_unmet`    | `N on 'queue' needing app version 'x', which none … advertises` | start a worker with `hyper jobs worker --queue Q --app-version x`, or `hyper jobs jobs set-app-version` |

The causes are **disjoint**, in that order: a job that trips more than one is
counted under the first, so this check and `jobs why` never send you to
different remedies for the same row.

```console
$ hyper jobs doctor --ci
...
WARN  jobs/unclaimable: 5 claimable job(s) that no live worker can claim: 3 on 'reports' above every live worker's ceiling (priority 500; the highest --priority-ceiling among 1 live worker(s) is 100; e.g. jobs 1, 2, 3); 1 on 'reports' needing capability 'gpu', which none of the 1 live worker(s) advertises (they advertise: cpu; e.g. jobs 4); 1 on 'reports' needing app version '2026.07.01', which none of the 1 live worker(s) advertises (they advertise: 2026.07.28; e.g. jobs 5)
```

Its hint, under the line in the terminal report and `hint` in `--json`, is
the remedy for every cause, ending with `` `hyper jobs jobs why ID` explains any
one of them in full``.

It is a **WARN**: the platform is healthy, the workload is not. Up to three
(queue, cause) groups are named and then summarised; counts past 1000 per
group are reported as `N+`, and a handful of example ids come with each so
`hyper jobs jobs why ID` can be run on one of them.

A queue with **no live workers at all** is deliberately not reported here —
that is the `workers` check (and `no_live_workers` from `jobs why`), and it
is a different remedy: start a worker, rather than change what the running
ones accept. This check answers what neither of those can — the fleet is up
and the work is still invisible to it.

FAIL is otherwise reserved for "the platform cannot function" — a missing
trigger, a NOTIFY queue past half full — and is the only thing that changes
the exit code. Lost capacity is a WARN. Which check means what, and what to
do about each, is in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#start-with-doctor).

Defaults are `--max-depth 10000` and `--max-age-seconds 3600` (both
exclusive: a queue AT the depth passes). They are the platform's declared
doctor options `jobs.max_depth` and `jobs.max_age_seconds` (and `-c`
is `jobs.config`), so `hyper doctor --opt jobs.max_depth=50000` sets
the same number `hyper jobs doctor --max-depth 50000` does; `hyper doctor`
without `--opt` runs on the defaults. The `queues` check is one finding for every queue: its message
names the queues over a threshold, its detail lists them all. Age is the
more honest alarm: a deep queue that is draining is fine, an old queue is
not.

## `jobs`

```console
$ hyper jobs jobs
Usage: hyper jobs jobs <command> [OPTIONS]

  Manage jobs
...
Commands:
  cancel           Cancel one or more jobs.
  delete           Delete one or more jobs (permanent!)
  fork             FORK a job into a NEW job that starts at a given step
  history          Show a job's full history: transitions (with per-attempt errors) and edits
  inspect          Show detailed information about a job
  list             List jobs with optional filtering
  rerun            RE-RUN a terminal job — including a FINISHED one (repeats side effects)
  retry            Retry one or more dead-lettered jobs
  retry-stats      Show retry statistics from the jorb_history audit trail
  set-app-version  Re-pin (or unpin) a queued or waiting job's app version.
  set-priority     Change a queued or waiting job's priority.
  steps            Show a job's DXE step checkpoints
  timeout-stats    Show timeout statistics (from jorb.timeout_at/state)
  why              Explain, in one command, why a job is not running
```

### Finding jobs

```console
$ hyper jobs jobs list --limit 5
ID     State     Queue          Job Class      Priority  Created
----------------------------------------------------------------------
19615  finished  pjbench_e2e_6  hyperdjango.jobs.bench  100       2026-07-27T01
19616  finished  pjbench_e2e_6  hyperdjango.jobs.bench  100       2026-07-27T01
19612  finished  pjbench_e2e_6  hyperdjango.jobs.bench  100       2026-07-27T01
19609  finished  pjbench_e2e_6  hyperdjango.jobs.bench  100       2026-07-27T01
19617  finished  pjbench_e2e_6  hyperdjango.jobs.bench  100       2026-07-27T01

Showing 5 job(s). Use --limit and --offset for pagination.
```

Filters: `-q/--queue`, `-s/--state`, `--job-name` (patterns), `--uid`,
`--idempotency-key KEY`, `--tag KEY=VALUE` (repeat for AND), `-l/--limit`,
`-o/--offset`, `--json`. The table truncates long values for width — use
`--json` when you need the full queue name or class path.

`--idempotency-key` matches the caller's at-most-once key exactly and returns at
most one job, in whatever state it reached — the way to answer "did this
piece of work ever run?" from the name the application already has, with no
job id to look up. An empty result means the identity was never enqueued
**or** its job has aged out of retention; the two are the same answer,
because both mean the next enqueue of it creates a new job.

`--tag` matches jobs _carrying_ the pair, so extra tags on the job are
fine, and values are read as JSON when they look like it: `batch=7` matches
the number 7, `batch='"7"'` the string, and a value matches its own type only
(`batch=7.0`, a float, does not find the integer 7). Each pair is one probe
of `jorb_tag_lookup_idx`; a filter no stored tag could match (an integer past
64 bits, a value past 256 characters) exits 2.

### One job, end to end

```console
$ hyper jobs jobs inspect 48148

Job 48148 Details
--------------------------------------------------
State:           finished
Queue:           pjbench_e2e_3057f4d4
Job Class:       hyperdjango.jobs.bench.BenchJob
Priority:        100
Created:         2026-07-27T01:34:31.958272+00:00
Updated:         2026-07-27T01:34:40.001308+00:00
Run At:          2026-07-27T01:34:31.958272+00:00
Attempts:        1
Error Count:     0
Worker:          optionality.local:79115

Arguments:
{
  "n": 17748
}

Result:
{
  "n": 17748
}
```

Optional fields appear only when the job has them. `Identity:` is one of
them, and it is the one that changes what you can do next: a job holding an
`idempotency_key` cannot be replaced by re-submitting the same work, because
that enqueue returns this very job. `Debounce:` (with the window's `fires:`
and `cap:` while the row can still be bounced, or `window: closed` once it
has been claimed), `App Version:`, `Lane:`, `Forked From:` / `Forked Into:`,
`Capability:`, `User ID:` and `Tags:` behave the same way.

Three of those answer a question no other per-job view can. `Debounce:`
explains a queued job whose `Run At` keeps moving — producers are still
collapsing onto it. `App Version:` is why a healthy-looking queued job may
be claimable by nobody. `Lane:` is the `lane` this job counts
against, so on a queue with `lane_limits` it is what decides **which**
cap is holding it — `queues show` names the scope but never the lanes.

```console
$ hyper jobs jobs inspect 48210
...
Error Count:     0
Idempotency Key: order:4711:ship
```

```console
$ hyper jobs jobs history 48148

Job 48148 History
At                   Event     From     Epoch  Errors  Worker                Error
----------------------------------------------------------------------------------
2026-07-27T01:34:31  enqueued  -        -      -       -
2026-07-27T01:34:39  claimed   queued   1      0       optionality.local:79
2026-07-27T01:34:40  running   claimed  1      0       optionality.local:79
2026-07-27T01:34:40  finished  running  1      0       optionality.local:79

Total: 4 event(s)
```

A job keeps **one row for life**: retries requeue the same id, and `history`
is where the per-attempt trail (and each attempt's error) lives. `Epoch` is
the fencing token, not an attempt counter.

```console
$ hyper jobs jobs steps 48148
No step checkpoints for job 48148
```

`steps` shows the DXE checkpoints of a durable job — what completed, so
what a resume will skip. See [DXE.md](DXE.md).

### Why is this job not running?

`jobs why ID` answers it in one command. The answers come from the claim
path itself — `jorb_claim()`, the function every worker calls — so they
are exactly the ways a job can fail to be claimed, with the numbers behind
each one.

```console
$ hyper jobs jobs why 48821

Job 48821: above_worker_ceiling
queued  reports  myapp.jobs.NightlyRollup  priority 5000
--------------------------------------------------
This job's priority is 5000, above the ceiling of EVERY live worker on 'reports' (highest is 1000) — jorb_claim admits only priority <= the claiming worker's --priority-ceiling, so every one of the 1 live worker(s) is blind to it. Lower the job (`hyper jobs jobs set-priority`) or run a worker with a higher --priority-ceiling. Remember lower priority = more urgent.

    priority:                            5000
    live_priority_ceiling:                1000
    workers_live:                    1
    workers_at_or_above_prio:        0
```

That one is the reason the verb exists: the row is healthy, the fleet is
healthy, and every live worker is blind to it. Nothing fails, so nothing
reaches the dead letters. It is answerable at all because a worker publishes its
ceiling (`jorb_worker.priority_ceiling`) when it registers, next to its
capabilities.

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

$ hyper jobs jobs why 48831

Job 48831: waiting_on_job
waiting  reports  myapp.jobs.Load  priority 100
--------------------------------------------------
Waiting on job 48830 — that job is dead-lettered, and the wake fires only on 'finished', so this one will never start on its own.

    blocking_job_id:                 48830
    blocking_job_state:              dead_lettered
    blocking_job_name:              myapp.jobs.Extract
    waiting_seconds:                 46.892624

$ hyper jobs jobs why 48842

Job 48842: claimable
queued  reports  myapp.jobs.Email  priority 100
--------------------------------------------------
Nothing is blocking it: this job is claimable RIGHT NOW on 'reports' (1 live worker(s)), and 3 claimable job(s) sort ahead of it. If it is still sitting here, the fleet is behind — check `hyper jobs stats` and `hyper jobs doctor`.

    queue:                           reports
    workers_live:                    1
    jobs_ahead:                      3
    jobs_ahead_capped:               False
    queue_serialised:                False
```

The `reason` is a stable machine-readable code; the summary and the
indented block below it are the same answer for a human. Every reason:

| Reason                               | What it means                                                                                                                                 |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `finished` / `dead_lettered` / `cancelled` / `skipped` | Terminal. `dead_lettered` carries the error and names `dead-letters retry`; `cancelled` names `jobs rerun --resume`; `skipped` is a DAG node its run decided not to run (its trigger rule could never be met, a branch did not choose it, or a short-circuit). |
| `claimed` / `running`                | A worker has it — which one (host, pid), since when, its deadline, and **whether that worker is still heartbeating**.                         |
| `waiting_on_job`                     | Parked on job N, with N's state. Both dependency wakes fire only on `finished`, so a dead-lettered or missing upstream is reported as never-waking. |
| `waiting_on_group`                   | Parked on a group, with the count of members not yet finished.                                                                                |
| `waiting_on_dag`                     | A DAG run's node, queued only by its run's gate: its trigger rule, its upstreams counted by outcome (`finished`, `failed`, `cancelled`, `skipped`, `pending`), the gate's verdict (`jorb_dag_node_verdict`), `upstream_failed` when a dead-lettered or cancelled upstream holds it, or the child run it waits on. |
| `waiting_unblocked`                  | `waiting` with no dependency recorded: nothing anywhere can wake it.                                                                          |
| `deferred`                           | `run_at` is in the future, and by how long. Retry backoff, `enqueue_at` and durable sleep all look like this, and none of them is a fault. |
| `queue_paused`                       | The queue is paused; claims stop before any row is looked at.                                                                                 |
| `no_live_workers`                    | Nothing is on that queue — read the queue, not the fleet total.                                                                               |
| `above_worker_ceiling`               | The job's `priority` is above every live worker's `--priority-ceiling`.                                                                                   |
| `capability_unmet`                   | No live worker on the queue advertises the capability, and the answer names what they _do_ advertise.                                         |
| `app_version_unmet`                  | The job is pinned to an `app_version` no live worker on the queue advertises; the answer names the versions they _do_ run.                    |
| `queue_at_max_active_jobs`           | In-flight count against the cap.                                                                                                              |
| `rate_limited`                       | Admissions in the window against the limit.                                                                                                   |
| `claimable`                          | Nothing declines it: how many claimable jobs sort ahead of it in claim order (`priority`, then `run_at`).                                      |

`--json` emits the whole structure, which is what a monitoring script
wants — `reason` is the field to branch on:

```console
$ hyper jobs jobs why 48821 --json
{
  "job_id": 48821,
  "state": "queued",
  "queue": "reports",
  "job_name": "myapp.jobs.NightlyRollup",
  "priority": 5000,
  "capability": null,
  "app_version": null,
  "idempotency_key": null,
  "run_at": "2026-07-28T23:25:02.825604+00:00",
  "created_at": "2026-07-28T23:25:02.825604+00:00",
  "updated_at": "2026-07-28T23:25:02.825604+00:00",
  "reason": "above_worker_ceiling",
  "summary": "This job's priority is 5000, above the ceiling of EVERY live worker on 'reports' ...",
  "details": {
    "priority": 5000,
    "live_priority_ceiling": 1000,
    "workers_live": 1,
    "workers_at_or_above_prio": 0
  }
}

$ hyper jobs jobs why 99999
Error: Job 99999 not found
$ echo $?
1
```

Two ways `jorb_claim` declines that are deliberately **not** reasons: a
claimer losing the 50 ms queue lock, and `SKIP LOCKED` passing over a row
another claimer holds. Both mean the queue is being drained by somebody
else this millisecond, not that this job is blocked — so a claimable job on
a queue with a concurrency cap or rate limit reports `queue_serialised:
True` instead, which is why it can take a poll longer than one on an
uncontrolled queue.

Every query behind the verb is bounded (a primary-key lookup, an aggregate,
or a `LIMIT`), and all of them use indexes the schema already keeps — it is
safe to run against a table with hundreds of millions of rows, and safe to
run from a monitoring loop.

This verb needs a job id, which means somebody already suspects that job.
The same three fleet-shaped reasons — `above_worker_ceiling`,
`capability_unmet` and `app_version_unmet` — are swept for across every queue by
[`doctor`'s `unclaimable` check](#the-unclaimable-check-work-the-fleet-cannot-see),
which is how those jobs get found in the first place.

### Acting on jobs

```console
$ hyper jobs jobs rerun --help
Usage: hyper jobs jobs rerun [OPTIONS] JOB_ID

  RE-RUN a terminal job — including a FINISHED one (repeats side effects)

  By default the run is fresh: DXE checkpoints and durable streams are wiped
  and the job re-executes from step 1, streaming from seq 0, which is what
  "run it again" means. Pass --resume to keep both instead — completed steps
  fast-forward and execution continues where it left off, which is how an
  interrupted durable job is resumed.

  A dead-lettered job's own verb is `dead-letters retry` (one statement
  for any number, a fresh error budget, checkpoints kept). A cancelled job is
  run again here: `--resume` keeps its checkpoints.

Arguments:
  JOB_ID <int>  The job's id
Options:
  --resume  Keep DXE checkpoints and durable streams: completed steps fast-forward instead of re-executing
Options of jobs:
  ...
```

- `dead-letters retry ID...|--queue Q|--job-name N|--all` — the dead-lettered
  jobs, requeued in ONE statement with a fresh error budget. `--dry-run` names
  them and changes nothing; an id that is not dead-lettered is named and the
  command exits 1. (There is no `jobs retry`: a cancelled job is `jobs rerun
  --resume`.)
- `jobs rerun ID` — also accepts a **finished** job. Running successful
  work again repeats its side effects, which is why it is a separate verb.
- `jobs fork ID` — creates a **new** job from this one's checkpoint prefix
  and leaves this one alone (see below).
- `jobs cancel ID...` — queued and waiting jobs are cancelled immediately;
  a claimed or running job gets a cancellation _request_ delivered to its
  worker, reported distinctly, because a job whose worker has died stays
  running with only the request recorded.

Every verb that moves a job -- `jobs cancel`, `jobs rerun`, `jobs mark`,
`dead-letters retry`, the `dags` clear/rerun/mark/cancel verbs and `dags
cancel-backfill` -- edits one (`jobs set-priority`, `jobs set-app-version`),
or makes one by hand (`jobs enqueue`, `jobs fork`) takes `--reason TEXT` and
is recorded in the job's history with the CLI as its actor (`cli`: the host
login is not a platform account) and the reason (`jobs history`'s `By` and
`Error` columns). A move is recorded as the state it entered; an edit as its
own event, `priority_set` or `app_version_set`, with the value before and
after (`From` reads `100 -> 7`); an enqueue or fork on the new job's
`enqueued` row. An application's enqueue and edit (`JobClient`, no actor)
are recorded with no one in `By`.
- `jobs set-priority ID PRIORITY` — re-prioritise a **queued or waiting**
  job (lower numbers are claimed first). Once a job is claimed its priority
  no longer decides anything, so those are refused; a priority above the
  deployment's worker ceiling is refused too, since no worker would claim
  it. The ceiling comes from `JOBS_PRIORITY_CEILING`, else the config
  file's `priority_ceiling`, and `--priority-ceiling N` overrides it for one command.
- `jobs set-app-version ID [VERSION | --clear]` — re-pin (or unpin) a
  **queued or waiting** job. A pinned job is claimed only by a worker
  advertising the same `hyper jobs worker --app-version`, so a job pinned to a build nobody
  runs sits queued forever; `--clear` unpins it and every live worker on its
  queue becomes a candidate again. Refuses the same states `set-priority`
  does, for the same reason — a claimed job has already been matched to a
  worker. There is deliberately no ceiling-style refusal here: a version no
  worker advertises **yet** is what a deploy in progress looks like, and the
  stranding is reported loudly instead (see
  [the `unclaimable` check](#the-unclaimable-check-work-the-fleet-cannot-see)).
- `jobs delete ID...` — permanent, one line per id, prompts once for the
  whole list unless `-y/--yes`.
- `jobs mark ID --state finished|dead_lettered|skipped [--result JSON]
  [--reason TEXT]` — set the job's outcome by hand, running nothing: a dead
  letter marked finished (the work was done another way), a node marked
  skipped. Its dependents follow as from a worker's outcome (a DAG node's
  downstream through its run's gate, a `waitfor_job` dependent woken); no job
  hook runs. Refused for a claimed or running job (cancel it first) and for
  the state it is already in. Recorded in its history with the CLI (`cli`)
  as the actor and the reason (`jobs history`'s `By` column).
- `jobs logs ID [--attempt N] [--follow] [--json]` — what the job logged in
  one attempt (its newest by default): the lines it wrote through the platform
  logger while the attempt ran, kept per attempt (`jorb_log`), the newest
  `JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` of them with the count of earlier ones
  dropped shown first, and a failed attempt's last line the worker's note of
  how it failed. `--follow` prints new lines as the worker writes them (every
  `JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS`), into each new attempt, until the job
  ends.

The retry-versus-rerun-versus-fork distinction is expanded in
[OPERATIONS.md § Retry, re-run, fork](OPERATIONS.md#retry-re-run-fork).

### Forking a job

`retry` and `rerun` requeue the **same row**. `jobs fork` makes a **new
job** that re-executes this one's work from a given step, with the steps
before it copied in as checkpoints so they fast-forward — and does not
touch the source at all.

The incident shape: a durable job dead-lettered part way through, the cause is
fixed, and the expensive prefix must not be paid for twice.

```console
$ hyper jobs jobs steps 48821

Job 48821 Steps
Seq  Name     Epoch  Status  Duration  Error
-----------------------------------------------------------
1    extract  2      ok      0.000s
2    enrich   2      ok      0.000s
3    publish  2      error   0.000s    RuntimeError: upstre

Total: 3 step(s)

$ hyper jobs jobs fork 48821 --from-failure
Job 48822 forked from job 48821
  starts at step 3 (2 checkpoint(s) copied, fast-forwarded)
  queue reports  priority 100
```

`--from-failure` reads the first step whose checkpoint recorded an error and
starts there; `--from-step N` names it directly. **N is 1-based and names the
step the fork EXECUTES first**, so `--from-step 3` copies two checkpoints.
The two flags answer the same question, so passing both is a usage error.

The new job carries the prefix at epoch `0` — no attempt of the fork
recorded those rows, and its first claim moves the row to epoch 1:

```console
$ hyper jobs jobs steps 48822

Job 48822 Steps
Seq  Name     Epoch  Status  Duration  Error
--------------------------------------------
1    extract  0      ok      0.000s
2    enrich   0      ok      0.000s

Total: 2 step(s)
```

Lineage reads in both directions, and `jobs history` keeps it even after
retention reaps the source (the column is `ON DELETE SET NULL`, the history
row is not):

```console
$ hyper jobs jobs inspect 48822 | grep Forked
Forked From:     job 48821 at step 3 (2 checkpoint(s) copied)

$ hyper jobs jobs inspect 48821 | grep Forked
Forked Into:     48822

$ hyper jobs jobs history 48822

Job 48822 History
At                   Event     From  Epoch  Errors  Worker  Error
-----------------------------------------------------------------
2026-07-29T17:07:14  enqueued  -     -      -       -

Total: 1 event(s)
Forked from job 48821 at step 3 (2 checkpoint(s) copied)
```

There is no `forked` history **event**: `jorb_history` records state
transitions, and a fork transitions nothing — it inserts a row. So the
origin rides on the row that IS the fork's creation, and the source's trail
is untouched.

Other options: `--queue` and `--priority` move the fork somewhere else,
which is the second reason to fork (a retry cannot change either). A
`--priority` above the deployment's worker ceiling is refused exactly as
`set-priority` refuses it — no worker would claim the fork — and
`--priority-ceiling N` raises the ceiling for one command. The fork
inherits the job's class, arguments, capability, retry/timeout policy and
everything that says whose work it is — `uid`, `tags` and `lane`,
so a tenant's fork stays theirs and stays in their fair-share lane — and
inherits **no identity**: no `pending_key`, no `idempotency_key`, no
`debounce_key`, no schedule, no DAG or dependency edges. It is unpinned
unless `--app-version` says otherwise, because forking is usually how work
is re-run under new code. Streams, events and mail are the
source's output and are not copied
([DXE.md](DXE.md#forking-a-job-a-new-row-from-a-checkpoint-prefix)).

Refusals name the number you needed:

```console
$ hyper jobs jobs fork 48821 --from-step 9
Error: job 48821 recorded 3 step(s), so a fork may start at step 4 at the latest; got 9
```

### Aggregates

```console
$ hyper jobs jobs retry-stats

Retry Statistics (last 24h)
------------------------------------------------------------
No retried jobs found

$ hyper jobs jobs timeout-stats

Timeout Statistics (last 24h)
------------------------------------------------------------
No timeout data found
```

Both take `-q/--queue`, `--since-hours` and `--json`. `retry-stats` reads
`jorb_history` — an attempt is a `running` event, so a job with more than
one was retried.

## `queues`

```console
$ hyper jobs queues --help
Commands:
  limits   Set (or show, with no options) a queue's limits and circuit breaker
  list     List all queues with their pause/limit controls
  pause    Pause a queue (workers stop claiming from it immediately)
  pending  Show one owner's live jobs on a queue against its per-owner limit
  purge    Purge (delete) jobs from a queue
  resume   Resume a paused queue
  show     Show one queue's controls and statistics
  stats    Show statistics for every queue
```

Controls are live — they are rows in `jorb_queue`, read by the claim
statement, so a change takes effect on the next claim attempt:

```console
$ hyper jobs queues pause maintenance
Queue 'maintenance' paused

$ hyper jobs queues limits maintenance --max-active-jobs 8 --rate-limit 100 --rate-period-seconds 60
Queue 'maintenance' limits updated
Paused:              yes
Max active jobs:     8 (claimed+running cap; '-' = unlimited)
Rate limit:          100 start(s) per 60s ('-' = unlimited)

$ hyper jobs queues show maintenance

Queue 'maintenance'
--------------------------------------------------
Paused:              yes
Max active jobs:     8 (claimed+running cap; '-' = unlimited)
Rate limit:          100 start(s) per 60s ('-' = unlimited)
Lane limits:    no (limits count queue-wide; lane is inert labelling)
Max pending/owner:   - (live jobs one jorb.owner may have, decided at enqueue; '-' = unlimited)
Circuit breaker:     off (no failure threshold)

Depths:
  queued       0
  scheduled    0
  claimed      0
  running      0
  waiting      0
  finished     0
  dead_lettered      0
  cancelled    0
  total        0

$ hyper jobs queues resume maintenance
Queue 'maintenance' resumed
```

`queues limits NAME --max-active-jobs none` clears a limit.

`--lane-limits` re-scopes the two limits above to each distinct job
`lane`, so one tenant cannot take the whole cap:

```console
$ hyper jobs queues limits ingest --max-active-jobs 4 --lane-limits
Queue 'ingest' limits updated
Paused:              no
Max active jobs:     4 PER lane (claimed+running cap; '-' = unlimited)
Rate limit:          - start(s) per 60s PER lane ('-' = unlimited)
Lane limits:    yes (each lane gets the limits above; jobs with no key form one lane of their own)
```

It **re-scopes limits and adds none**: on a queue with neither limit set it
changes nothing, and the command says so rather than leaving you to notice.
`--no-lane-limits` puts the queue back to counting queue-wide. Jobs with
no `lane` form one lane of their own and are never hidden by it —
see
[Queue controls](OPERATIONS.md#lane_limits-the-same-limits-per-tenant).

`--max-pending-per-owner N` caps the live jobs one `owner` may have on the
queue; enqueues past it are refused (`OwnerLimitExceeded`) and write nothing.
`queues pending QUEUE OWNER` shows where an owner stands:

```console
$ hyper jobs queues limits reports --max-pending-per-owner 2
Queue 'reports' limits updated
...
Max pending/owner:   2 (live jobs one jorb.owner may have, decided at enqueue; '-' = unlimited)

$ hyper jobs queues pending reports user:42
Owner 'user:42' on queue 'reports': 2 live job(s) of 2 allowed
⚠ At the limit: the next enqueue for this owner is refused.
```

`--circuit-failure-threshold N` turns on the per-job-class circuit breaker (`none`
turns it off; `0` is refused, not read as off), `--circuit-recovery-seconds S` is how long an open circuit
holds its class, `--circuit-probe-lease-seconds S` how long a half-open probe holds
the circuit before a lost one lapses, and `--circuit-failure-window-seconds W` counts the N
failures inside a rolling W seconds instead of in a row (`none` returns to
in a row; `queues show` then reads `opens after 5 failure(s) within 600s`).
`circuits list [QUEUE] [--open]` lists the circuits — HOLDING is the
claim's own test, so an open circuit whose window has passed reads `no` — and `circuits reset QUEUE JOB_NAME`
closes one, releasing its held jobs on the next claim:

```console
$ hyper jobs circuits list payments --open
Queue     Job class              State  Failures  Holding  Queued  Recovers at                       Probe  Probes
----------------------------------------------------------------------------------------------------------------
payments  myapp.jobs.ChargeCard  open   5         yes      312     2026-11-05T21:14:03.120113+00:00  -      0

$ hyper jobs circuits reset payments myapp.jobs.ChargeCard
✓ Circuit for myapp.jobs.ChargeCard on queue 'payments' closed
```

See [The circuit breaker](OPERATIONS.md#the-circuit-breaker-holding-a-failing-job-class).

`queues list` and `queues stats` are the fleet-wide views:

```console
$ hyper jobs queues list
Queue        Paused  Max Conc  Rate Limit  Rate Period
------------------------------------------------------
ingest       no      4 /lane   -           60s
maintenance  no      8         100         60s

$ hyper jobs queues stats
Queue        Paused  Queued  Scheduled  Claimed  Running  Waiting  Finished  Dead-lettered  Cancelled  Total  Limits
----------------------------------------------------------------------------------------------------------------------------
ingest       no      0       0          0        0        0        0         0        0          0      conc=4 /lane
maintenance  no      0       0          0        0        0        0         0        0          0      conc=8, rate=100/60s
```

Every state the `Total` sums has a column, so the row adds up: `Queued` is
work claimable **now** and `Scheduled` is queued-but-deferred, the same split
`/metrics` and the websocket dashboard report.

The **`/lane` suffix is the scope**, and it is load-bearing. A queue with
`--lane-limits` counts both limits per `lane`, so a bare `4`
against a queue running forty jobs reads as a limit that has stopped
working — it is 4 per lane across ten lanes, doing exactly what it was set
to do. It is printed on the number itself, the same way the web dashboard's
queue table prints it and for the same reason `queues show` spells it out as
`PER lane`: a limit must never be read out of scope.

Both fleet-wide views carry it, and `queues stats` is where it matters most:
its `Limits` cell sits on the same row as `Running`, so a per-lane cap
printed bare is a cap that looks blown by the number right next to it.

`queues purge QUEUE` deletes **queued and waiting** jobs — work that has not
started — and asks first unless `-y/--yes`, naming the states it is about to
hit. `-s/--state` narrows it to one state instead, and is the only way to
reach a claimed or running job: deleting one of those does not stop its
worker, it strands the run. `--not-updated-for-days N` restricts the sweep
to rows quiesced that long. It is a blunt instrument for a test queue —
routine cleanup is retention's job
(see [deployment-guide.md § Retention](deployment-guide.md#retention-on-by-default)).

## `workers`

```console
$ hyper jobs workers list
ID  Host             PID    Queue            App Version  Status  Threads  Last Seen  Current Job
-------------------------------------------------------------------------------------------------
1   optionality.loc  75674  pjbench_e2e_9c5  -            live    0/8      5s ago     -
2   optionality.loc  75675  pjbench_e2e_9c5  -            live    0/8      5s ago     -
3   optionality.loc  75673  pjbench_e2e_9c5  -            live    0/8      5s ago     -
4   optionality.loc  75676  pjbench_e2e_9c5  -            live    0/8      5s ago     -
```

This reads the `jorb_worker` registry: live workers plus recently
shut-down ones, each with the job it currently holds. Three columns carry the
important signal:

- **Status** — `live`, or **`not claiming`** for a worker that heartbeats
  perfectly and does no work, because abandoned job threads fill its pool:

  ```
  2   host-b    9910   heavy  -  not claiming  8/8      3s ago     -
  ```

- **Threads** — `abandoned/pool`. `8/8` _is_ the refusing state; `7/8` is
  one timed-out job away from it and reads nothing like `0/8`.

- **App Version** — what this worker advertises (`hyper jobs worker --app-version`), `-` for
  a worker that advertises none. Mid-deploy a fleet has workers on two
  versions, and this column is the answer to "why is that pinned job still
  queued?" (see
  [CLIENT_LIBRARY.md § Pinning work to a code version](CLIENT_LIBRARY.md#7b-pinning-work-to-a-code-version)).

Both are explained in
[OPERATIONS.md § Abandoned job threads](OPERATIONS.md#abandoned-job-threads-when-a-worker-stops-claiming-on-purpose).

```console
$ hyper jobs workers stats

Worker Statistics
--------------------------------------------------
Live workers:      4
Stale workers:     0
Shut down:         0
Total registered:  4

Live Workers by Queue:
Queue                 Live Workers
----------------------------------
pjbench_e2e_67f5e7c6  4
```

## `dead-letters` — the dead-lettered jobs

The dead letters is not a separate table or an error-count heuristic: it is exactly
`state = 'dead_lettered'`, the terminal state a job reaches when its retries are
exhausted.

```console
$ hyper jobs dead-letters list
No dead-lettered jobs
```

`dead-letters list` takes `--queue`, `--job-name`, `--limit` and `--json`.
`dead-letters retry` requeues the dead letters it names -- ids, `--queue` /
`--job-name`, or `--all` (an empty command line is refused) -- in one
statement, each the same row with a fresh error budget; `--dry-run` changes
nothing. `dead-letters purge` (same selection, asks unless `-f`) deletes them. Triage a dead-lettered job with
`jobs history ID` (the per-attempt errors) and `jobs steps ID` (where a
durable pipeline stopped).

<a id="schedule-management"></a>

## `schedules` — schedule management

```console
$ hyper jobs schedules --help
Commands:
  add      Create new recurring schedule
  delete   Delete a recurring schedule
  disable  Disable an enabled schedule
  enable   Enable a disabled schedule
  history  Show schedule execution history
  list     List recurring schedules
  run      Fire a schedule now and print the id of the job that runs it
  show     Show schedule details
  stats    Show execution statistics for all schedules
```

A schedule's NAME is its identity here and on every other surface (the web
admin's `/api/schedules/{name}` routes, `AdminAPI`, a declared schedule):
every verb that acts on one takes the name. The numeric id is internal — it
is what a schedule's log rows and fired jobs point at — and `--json` still
carries it.

```console
$ hyper jobs schedules add nightly-cleanup examples.jobs.example_jobs.BasicJob "0 2 * * *" \
    --queue maintenance --kwargs '{"message":"cleanup"}'
✓ Schedule created: nightly-cleanup
  Next run: 2026-07-27 02:00:00+00:00
  Cron:     0 2 * * *
  Queue:    maintenance
```

`add` also takes `-p/--priority`, `--priority-ceiling`, `--capability`,
`--timezone`, `--jitter-seconds`, `--max-active-runs`, `--backpressure-threshold`,
`--disable-after-failures`, `--backfill-limit`, `--description` and `--disabled`.
`--backfill-limit N` is the opt-in for catching up on ticks missed while the
scheduler was down, and the bound on it —
[RECURRING_SCHEDULER.md § Missed fires after an outage](RECURRING_SCHEDULER.md#missed-fires-after-an-outage-backfill_limit-default-0).
`--priority-ceiling N`
overrides the deployment's worker priority ceiling for this one command,
exactly as it does for `jobs set-priority`: a schedule's priority is checked
against the ceiling when the schedule is created, because a schedule that
fires into an unclaimable priority is worse than one that never existed. The
cron expression and timezone are validated at this point too, not at fire
time.

```console
$ hyper jobs schedules show nightly-cleanup

Schedule: nightly-cleanup
------------------------------------------------------------
Enabled:               ✓ Yes
Description:           -

Schedule:
Cron Expression:       0 2 * * *
Timezone:              UTC
Next Run:              2026-07-27 02:00:00+00:00
Missed-Tick Backfill:  0 (missed ticks are skipped)

Job Configuration:
Job Class:             examples.jobs.example_jobs.BasicJob
Queue:                 maintenance
Priority:              100
Capability:            -
Arguments:             {"message": "cleanup"}

Safety Features:
Max Active Runs:       1
Jitter (seconds):      0
Backpressure Threshold:1000
Disable After:         5 failures

Statistics:
Total Runs:            0
Fired:                 0
Failed:                0
Skipped:               0
Consecutive Failures:  0
Last Run:              Never
Last Fired:            Never
Last Failed:           Never
```

`schedules history NAME` takes `--result fired|failed|skipped`,
`-l/--limit` and `--json`; `schedules stats` is the fleet view. A firing
renders as `✓` with its job id, a failed one as `✗` with the error, a skip as
`-` with the reason in Details:

```console
$ hyper jobs schedules history order-report --result skipped
Execution History: order-report
Time              Result  Job ID  Duration  Details
---------------------------------------------------
2026-07-29 01:16  -       -       -         max_active_runs

Total: 1 execution(s)
```

`schedules delete NAME` asks first unless `-y/--yes`, like every other
destructive verb here. Prefer `disable` to `delete` either way: it keeps
the execution log.

Everything a schedule _means_ — cron syntax, jitter, backpressure, the
circuit breaker, timezone handling — is in
[RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md). Nothing fires unless
`hyper jobs scheduler` is running; `doctor` warns about schedules overdue by more
than five minutes for exactly that reason.

## Mail, events and streams have no CLI verb, on purpose

There is no `mailbox`, `events` or `streams` group under `hyper jobs`. Durable mail, events
and streams are job-scoped data, and the job surfaces already carry them: a
`recv()`, `sleep()` or `stream_write()` is a checkpoint, so `hyper jobs jobs
steps ID` shows it by its implicit name (`dxe.recv:<topic>`, `dxe.sleep`,
`dxe.stream:<key>`, `dxe.stream-close:<key>`) with its status, and
`client.get_event(job_id, key)` reads a published event. `doctor`'s
`mailbox` check covers the aggregate failure (unread durable mail older
than a day — a sender using a topic nothing `recv()`s). For anything
finer, the `jorb_mailbox` table is the source of truth: `consumed_at` set
means delivered.

Streams work the same way, one level apart: `jobs steps` says what the job
**attempted** — one `dxe.stream:<key>` checkpoint per write, in call order,
whose output is the position that row took — and `jorb_stream` is the source
of truth for the **values**, keyed `(job_id, key, seq)` with `closed = TRUE`
on the end-of-stream marker. A checkpoint whose epoch is older than the job's
current one is a write that fast-forwarded on a retry rather than one that
appended twice, which is the question an operator reading a retried streaming
job actually has. Reading the values back is
`client.get_stream(job_id, key)`; retention reaps a finished job's stream on
`--checkpoint-retention-days`, with its checkpoints.

## `dags`

Declared DAGs and their runs: `list` (the DAGs, as `assets list` lists the assets), `trigger`, `runs`, `show`,
`visualize`, `limits`, `backfill`, `backfills`, `cancel-backfill`,
`sla-misses`, and the verbs that operate a run --

- `dags clear RUN --node N [--node M] [--no-downstream] [--only-failed]
  [--resume] [--cancel-running] [--reason TEXT]` — put the nodes, and every
  node after them, back through the run's gate: re-run fresh (`--resume`
  keeps their checkpoints), the finished nodes before them untouched;
- `dags rerun RUN [--only-failed] [--resume] [--cancel-running] [--reason
  TEXT]` — the whole run again, in place, back through admission;
- `dags mark RUN --node N --state finished|dead_lettered|skipped [--result
  JSON] [--reason TEXT]` — a node's outcome by hand;
- `dags cancel RUN [--reason TEXT]` — every live job of the run and of its
  child runs.

The four take `--json`, and each is recorded with you as the actor.
What each does, and the front's pages for the same, are in
[DAGS.md § Operating](DAGS.md#operating); the runbooks in
[OPERATIONS.md](OPERATIONS.md#runbook-clearing-a-failed-dag-node).

## `assets`

The asset catalog and its verbs ([ASSETS.md](ASSETS.md)):

- `assets list [--group G] [--stale] [--unfresh] [--json]` — every declared
  asset: its partitions (materialized of all), last materialization,
  freshness, staleness and check failures;
- `assets show KEY [--json]` — one asset: its lineage, checks, newest events
  (with their values and inputs, as `history` prints them) and automation
  decisions -- why it did or did not run;
- `assets lineage KEY [--no-upstream] [--no-downstream] [--json]`;
- `assets history KEY [--partition P] [--limit N] [--cursor C] [--json]` —
  materializations and observations, newest first, then each one's value (a
  stored one as its store, path, size and SHA-256, and the
  `/api/assets/{key}/events/{id}/value` route reading it back) and the
  upstream versions it read, each with the materialization its value came
  from (`value from <event>`);
- `assets partitions KEY [--offset N] [--limit N] [--json]` — a page of its
  partitions, newest first, each `missing`, `materialized`, `stale`,
  `check_failed`, `check_pending` or `materializing`;
- `assets checks KEY [--check NAME] [--limit N] [--json]` — check answers;
- `assets materialize KEY... [--partition P] [--json]` — one run
  materializing the selection and its checks;
- `assets backfill KEY... [--start ISO --end ISO | --partition P ...]
  [--max-active-runs N] [--missing-only | --stale-only] [--json]` — a backfill
  over the selection's partitions (listed by `dags backfills`, cancelled by
  `dags cancel-backfill`);
- `assets observe KEY [--partition P] [--data-version V] [--metadata JSON]` —
  an observation of an asset produced elsewhere;
- `assets add-partitions NAME KEY...` — keys added to a dynamic partitions
  set;
- `assets freshness [--key KEY] [--limit N] [--json]` — freshness misses.

## `stats`

```console
$ hyper jobs stats

System Stats (last 24h)
--------------------------------------------------
Throughput:        0.35 jobs/s (finished)
Arrivals:          0.35 jobs/s (created)
Balance:           +0.00 jobs/s (keeping up)
Retry Pressure:    0.00 attempts/s
Dead-lettered:     0.0000 jobs/s
Finished:          30000
Dead-lettered:           0
Cancelled:         0
Avg Duration:      0.00s
Avg Queue Wait:    7.00s
Max Queue Wait:    13.09s
Backlog:           0 claimable, oldest ready 0s
In Flight:         0 (0 stuck > 5.0m, oldest 0s)
NOTIFY Queue:      0.0% used
Dead Tuples:       79.8% of jorb

Storage:
  jorb              17.2MB total (10.6MB table + 6.5MB index), dead 79.8%
  jorb_history      35.3MB total (26.6MB table + 8.8MB index), dead 1.3%
  jorb_step         16.0KB total (8.0KB table + 8.0KB index), dead 0.0%

Jobs Created in Window, by State:
  finished     30000
```

Takes `-q/--queue`, `--since-hours` (default 24) and `--json`. Two kinds of
number live here and must not be confused: **rates** (`jobs/s`) are
measured over the window and comparable across window sizes; **levels**
(backlog, in flight, storage, NOTIFY usage) are instants.

- **Throughput vs Arrivals** is the only pair that can say "falling
  behind". Sustained arrivals above completions is the definition, and no
  single number expresses it.
- **Queue Wait vs Duration** are reported separately on purpose. Rising
  wait with flat duration is a capacity problem; rising duration is a code
  or dependency problem. A blended "how long did the job take" cannot tell
  those apart, so it is not reported. See
  [OPERATIONS.md § Reading the latency numbers](OPERATIONS.md#reading-the-latency-numbers).
- **Dead Tuples** is a survival question at rate — it answers "is
  autovacuum keeping up" and nothing else does. See
  [SCALE.md § Vacuum pressure](SCALE.md#4-vacuum-pressure).

## The web admin — on the service front

```bash
uv run hyper service run pyjobby        # prints the front's URL
```

The HTML admin, its JSON API and the Prometheus scrape are routes of the
service's platform front (`services/pyjobby/app.py`, `hyperdjango/jobs/web_admin.py`),
served by the native HTTP server beside its health, readiness and API docs.
The front reads `priority_ceiling`, `liveness_grace_seconds`, `snapshot_interval_seconds`
and `[db_params]` from the deployment's `jobs.toml` (its jobs database is the
`JOB_ENGINE_DATABASE_URL` setting, else its own) (`services/pyjobby/jobs.toml`;
the `JOBS_*` variables override it), the same file the declared processes
take.

**Everything here but the Prometheus scrape is behind the platform's
sign-in** (the scrape is behind the platform's scrape token). People are platform
accounts, signed in at `/auth/login` (`/auth/logout`, `/auth/password`);
there is no open registration — an operator creates an account
(`hyper createsuperuser`, or the seed's `operator` and `viewer`) and grants it
a role. What a signed-in account may do is two permissions, granted through
two roles (`hyperdjango/jobs/access.py`, provisioned by the seed):

| Route family                                       | Requires                                    | Roles                                            |
| -------------------------------------------------- | ------------------------------------------- | ------------------------------------------------ |
| pages (`/`, `/jobs`, …) and every `GET /api/*`     | `jobs.view`                                 | `jobs_viewer`, `jobs_operator`, superuser        |
| `GET /metrics`                                     | the platform's scrape token (`Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>`), not a session | a scraper, not a role (below) |
| every `POST`/`PATCH`/`DELETE` (retry, cancel, delete, pause, resume, enqueue, rerun, fork, mark, limits, dead letters, schedules, DAG runs: trigger, clear, rerun, mark, cancel, backfills; assets: materialize, backfill, observe, dynamic partitions) | `jobs.operate` | `jobs_operator`, superuser |

An anonymous browser asking for a page is sent to the sign-in page; an
anonymous API call is `401`; a signed-in account without the permission is
`403`, before any handler runs. Every action is an unsafe request on the
session cookie, so the web stack's CSRF check refuses it without the token
the account's own pages carry (`base.html` sends it on every htmx request); a
script presents a platform API key instead ([below](#scripting-the-api-with-a-key)),
which is not CSRF-checked. Creating a
schedule names a `job_name` that every worker then imports, so the operator
role is as privileged as the worker processes themselves (the API checks the
value is shaped like a dotted import path, which bounds typos and probes, not
intent).

Pages: `/`, `/jobs` (and `/jobs/{id}`: one job, its history and its attempt logs), `/queues`, `/workers`, `/dead-letters`, `/schedules`, `/dags` (and `/dags/{name}`: a DAG's grid of runs x nodes; `/dag-runs/{id}`: a run's graph, gantt and actions -- [DAGS.md § The pages](DAGS.md#the-pages)), `/assets` (and `/assets/{key}`: one asset's lineage, history, checks, why automation ran it, its partition grid paged newest first, and an operator's materialize and backfill -- [ASSETS.md § The catalog](ASSETS.md#the-catalog)), `/backfills`, and the
live dashboard at `/live` ([WEBSOCKET_DASHBOARD.md](WEBSOCKET_DASHBOARD.md)).

Input is the platform's: a path id is an integer segment (`/api/jobs/abc` names
no route, the unified `404`) bounded by the key column (`-1` is a `400`
naming `job_id`); a schedule's segment is its name (its identity; an
over-long one is a `400` naming `name`); query strings and the schedule form
are declared models, so
a malformed value is the unified `400 {"detail", "status", "errors"}` naming
the field. Listing endpoints take `limit` (1 to the platform's
`REQUEST_MAX_LIMIT`, 1000 by default; `0` or over the ceiling is a `400`,
never a silent clamp) and `offset` (0 to `REQUEST_MAX_OFFSET`), the same
ceilings every platform listing and `hyper jobs ... --limit` read, and
`/api/stats` takes `since_hours` (max 90 days).
`/api/jobs` refuses a parameter it does not read (a mistyped filter used to
answer with the whole queue), naming it and the ones it does.

JSON API:

| Method | Path                                                                            |
| ------ | ------------------------------------------------------------------------------- |
| GET    | `/api/jobs`, `/api/jobs/{id}` (a stored result's store, path, size and SHA-256 in `result_stored`), `/api/jobs/{id}/result` (the result as the task returned it, a stored one read from its store and checked: 404 missing, 409 changed), `/api/jobs/{id}/history`, `/api/jobs/{id}/steps`, `/api/jobs/{id}/logs` (`attempt=`, `after=` -- a page's `next_after`, `limit=`; the lines under `entries`) |
| POST   | `/api/jobs` (enqueue: `{job_name, kwargs, queue, priority, ...}`, 201), `/api/jobs/{id}/retry`, `/api/jobs/{id}/cancel`, `/api/jobs/{id}/rerun` (`{resume}`), `/api/jobs/{id}/fork` (`{from_step | from_failure, queue, priority, app_version, kwargs}`, 201), `/api/jobs/{id}/priority` (`{priority}`), `/api/jobs/{id}/app-version` (`{app_version}`, null unpins), `/api/jobs/{id}/mark` (`{state, result, reason}`) |
| DELETE | `/api/jobs/{id}` (`{job_id, state, deleted}`) |
| GET    | `/api/queues`, `/api/queues/{queue}/stats`                                      |
| POST   | `/api/queues/{queue}/pause`, `/api/queues/{queue}/resume`, `/api/queues/{queue}/purge` (`{states, not_updated_for_days}`) |
| PATCH  | `/api/queues/{queue}/limits` (each limit an integer or `"none"`; one absent is left alone) |
| GET    | `/api/circuits` (`queue=`, `format=html`)                                       |
| POST   | `/api/circuits/{queue}/{job_name}/reset`                                       |
| GET    | `/api/workers`, `/api/workers/stats`                                            |
| GET    | `/api/dead-letters`                                                             |
| POST   | `/api/dead-letters/{id}/retry`, `/api/dead-letters/retry`, `/api/dead-letters/purge` (`{job_ids, queue, job_name}` or `{all: true}`; `dry_run`) |
| GET    | `/api/stats`                                                                  |
| GET    | `/api/schedules`, `/api/schedules/{name}`, `/api/schedules/{name}/history`      |
| POST   | `/api/schedules` (201 with the schedule as JSON; the page's form asks `?format=html` for the refreshed table), `/api/schedules/{name}/enable`, `/api/schedules/{name}/disable` (the schedule as JSON; `?format=html` the refreshed table), `/api/schedules/{name}/run` |
| DELETE | `/api/schedules/{name}` (`{name, deleted}`; `?format=html` the refreshed table) |
| GET    | `/api/dags`, `/api/dags/{name}`, `/api/dags/{name}/runs`, `/api/dags/{name}/grid`, `/api/dag-runs/{id}` (the run as `DagRunDetail.to_json()`, its jobs paged by `offset`/`limit`, each with its `asset_values`: the asset, partition and materialization each `asset_value(...)` argument came from), `/api/backfills`, `/api/sla-misses` |
| POST   | `/api/dags/{name}/trigger`, `/api/dags/{name}/backfills`, `/api/backfills/{id}/cancel`, `/api/dag-runs/{id}/clear`, `/api/dag-runs/{id}/rerun`, `/api/dag-runs/{id}/cancel`, `/api/dag-runs/{id}/nodes/{node}/mark` |
| PATCH  | `/api/dags/{name}/limits`                                                       |
| GET    | `/api/assets` (`group=`, `stale=`, `unfresh=`, `format=html`), `/api/assets/{key}` (`format=html`), `/api/assets/{key}/lineage` (`upstream=`, `downstream=`), `/api/assets/{key}/events` (`partition=`, `cursor=` -- a page's `next_cursor`, `limit=`; `{results, next_cursor}`), `/api/assets/{key}/events/{id}/value` (the event's value whole, read through the event so it outlives its job; a stored one checked: 404 missing, 409 changed), `/api/assets/{key}/partitions` (`offset=`, `limit=`, `format=html`), `/api/assets/{key}/checks` (`check=`), `/api/asset-freshness-misses` (`key=`) |
| POST   | `/api/assets/materialize` (`{keys, partition}`, 201), `/api/assets/backfills` (`{keys, start, end, partitions, max_active_runs, missing_only, stale_only}`, 201), `/api/assets/{key}/observations` (`{partition, data_version, metadata}`, 201), `/api/asset-partitions/{name}` (`{keys}`) |

Every acting endpoint is the `AdminAPI` verb the CLI calls, documented in
the front's OpenAPI document (`/docs`, `/openapi.json`) with its body; a JSON
caller sends `{}` for an act with nothing to say. Each answers the verb's outcome as JSON
(`{job_id, state, cancel_requested}` for a cancel, `{job_id, state, fresh}`
for a retry or rerun, `{job_id, priority, app_version}` for a re-prioritise
or re-pin). A refusal is the unified
`400 {"detail", "status", "errors"}` naming why, "no such" the unified `404`;
an operator's act on a run or a job is recorded with who acted as its actor
(`audit.actor_of(request)`: the signed-in account, `session:<id>`, or a key's
owner, `api_key:<id>`). The pages' buttons post the same endpoints as forms
with `?format=html`, which answers the refreshed fragment.

The schedule form (`/schedules`, `POST /api/schedules`, urlencoded or JSON)
takes every field of `hyperdjango.jobs.schedule_spec.ScheduleSpec` -- the one
shape `JobQueue.schedule`, `hyper jobs schedules add` and
`AdminAPI.create_schedule(spec, created_by=)` take.
Its timing is exactly one of `cron` (five fields, or six with seconds)
and `every_seconds` (any positive number of seconds, `schedules add
--every-seconds`) with an optional `anchor` (an ISO 8601 instant with its offset, the
instant the ticks are counted from; default the Unix epoch). `tenant_kind`
(`tenant`, `org`, `team`, `project`) and `tenant_id` name the tenant every
fired job runs inside (an id alone is a plain tenant). Its target is exactly one
of `job_name` and `dag_name` (a declared DAG each tick starts a run of);
`kwargs` are a job's arguments and `params` a DAG run's (a JSON object each: in a JSON body, or as the text of the page form's textareas). The
rest are `name`, `queue`, `priority`, `capability`, `timezone`, `enabled`,
`description`, `max_active_runs`, `jitter_seconds`, `backfill_limit`,
`backpressure_threshold` and `disable_after_failures`. Each refusal is the unified `400` naming its
field: neither timing or both (`cron` and `every_seconds`), an anchor
with a cron expression or with no offset (`anchor`), an interval that is not
positive (`every_seconds`), a kind without an id (`tenant_id`), a kind that
is not one (`tenant_kind`); a taken name is `409`.

`GET /metrics` (not `/api/stats`) is the Prometheus scrape endpoint. It
is a machine's route, so it is not behind a session or a role: it answers a
request presenting the platform's scrape token
(`Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>`, which `hyper doctor`
presents too), and anything else is the unified `404` (with no token
configured it is served only with `DEBUG` on). It is the platform's
`PrometheusSink` handler and serves the platform's exposition — the telemetry registry's own
`hyperdjango_*` series, then the engine's, which are scrape-time collectors
(`hyperdjango.jobs.metrics`) evaluated per scrape, cached for a few seconds, and
isolated so a failing query costs only its own group of series (the groups
and their budgets are in
[deployment-guide.md § Metrics](deployment-guide.md#metrics)). `/api/stats`
and `hyper jobs stats` read the levels and window counts they share with the
scrape through the same `hyperdjango.jobs.metrics` readers, so the two cannot
disagree. The engine's gauges and counters it exposes:

```
hyperdjango_jobs_by_state              hyperdjango_jobs_enqueued_total
hyperdjango_jobs_backlog_depth              hyperdjango_jobs_backlog_oldest_age_seconds
hyperdjango_jobs_queue_paused               hyperdjango_jobs_inflight
hyperdjango_jobs_stuck                 hyperdjango_jobs_inflight_oldest_age_seconds
hyperdjango_jobs_started_recent        hyperdjango_jobs_terminal_recent
hyperdjango_jobs_duration_seconds       hyperdjango_jobs_notify_queue_usage_ratio
hyperdjango_jobs_workers_live               hyperdjango_jobs_workers_not_claiming
hyperdjango_jobs_unclaimable           hyperdjango_jobs_worker_job_threads_abandoned_max
hyperdjango_jobs_table_bytes                hyperdjango_jobs_table_index_bytes
hyperdjango_jobs_table_total_bytes          hyperdjango_jobs_table_live_tuples
hyperdjango_jobs_table_dead_tuples          hyperdjango_jobs_table_dead_tuple_ratio
```

The four worth alerting on first are `hyperdjango_jobs_notify_queue_usage_ratio`,
`hyperdjango_jobs_backlog_oldest_age_seconds` (age, not depth),
`hyperdjango_jobs_workers_not_claiming` and `hyperdjango_jobs_unclaimable`. The last is
labelled `(queue, reason)` and is the **only** series that goes non-zero for
stranded work — a job above every live worker's ceiling, wanting a
capability nobody advertises, or pinned to a build nobody runs never fails,
never retries and never reaches the dead letters, so every other number here reads
normal while it sits there. Alert on it above 0; it is the gauge form of
[`doctor`'s `unclaimable` check](#the-unclaimable-check-work-the-fleet-cannot-see).

Beside the scrape-time families, a few series are counted IN PROCESS, by
the process where the event happened, and each process's `/metrics` exposes
its own (so a fleet sums them across its scrape targets):

| Series                                          | Counted by           | Moves when                                                                                                                                                                                       |
| ----------------------------------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `hyperdjango_jobs_claimed_total{how="fresh"}`       | the worker           | its claim returned a job                                                                                                                                                                         |
| `hyperdjango_jobs_claimed_total{how="reclaimed"}`   | the monitor's sweeps | it took an in-flight job back from a lost worker (heartbeat past the liveness grace, or a claim stranded in `claimed`): requeued, or dead-lettered when it was running and is not idempotent |
| `hyperdjango_jobs_claimed_total{how="released"}`    | the worker           | a live worker put back a claim of its own it never ran, whose answer was lost with its database connection (a restart, a failover), at its next poll: requeued, nothing ran twice |
| `hyperdjango_jobs_attempts_total{outcome}`           | worker and monitor   | an attempt's outcome was recorded: `finished`, `retried`, `dead_lettered`, `cancelled` (the state it left the job in) — a timed-out attempt the monitor retried or dead-lettered included                              |
| `hyperdjango_jobs_attempts_superseded_total`             | the worker           | the epoch fence refused its outcome: the job was taken from it mid-run (reclaimed, timed out, or requeued by an operator)                                                                     |
| `hyperdjango_jobs_hook_errors_total{hook}`           | the worker           | a lifecycle hook raised or ran past `hook_timeout_seconds`                                                                                                                                               |
| `hyperdjango_jobs_owner_limit_refusals_total{queue}`     | the client           | an enqueue was refused by `max_pending_per_owner`                                                                                                                                                |
| `hyperdjango_jobs_owner_admission_timeouts_total{queue}` | the client           | an owned enqueue waited past `owner_admission_timeout_seconds`                                                                                                                                           |
| `hyperdjango_jobs_monitor_sweep_failures_total{sweep}` | the monitor (process or embedded) | a sweep raised (`timed_out_jobs`, `dead_workers`, `stuck_claims`, `expired_jobs`, ...); contained to that sweep and logged, so a sweep failing every cycle is otherwise only a repeating log line |
| `hyperdjango_jobs_housekeeping_pass_failures_total{pass}` | embedded housekeeping | `connect` (its database did not answer), `scheduler` (a pass raised), `monitor` (a cycle with a failed sweep); `<queue>.housekeeping` readiness goes false once no pass of a kind has succeeded for 3 intervals (120 s floor) |
| `hyperdjango_jobs_schedule_firing_failures_total{reason}` | the scheduler | `firing` (the enqueue raised), `refused` (the row was refused; disabled), `unevaluatable` (its timing; disabled), `pass` (the firing's transaction raised) |
| `hyperdjango_jobs_schedule_skips_total{reason}` | the scheduler | `max_active_runs`, `backpressure`, `duplicate`, `priority_ceiling` (above this scheduler's ceiling: skipped, never disabled), `backfill_limit` |
| `hyperdjango_jobs_schedules_disabled_total` | the scheduler | the engine disabled a schedule (`jorb_schedule.disabled_reason` says why; the doctor's `schedules` check names it) |
| `hyperdjango_jobs_fleet_worker_deaths_total{isolation}` | the fleet | a worker died while serving: `threads` (not restarted; readiness goes false) or `processes` (restarted with backoff) |
| `hyperdjango_jobs_fleet_worker_restarts_total` | a process fleet | a worker process was started again after a death |
| `hyperdjango_jobs_dag_runs_created_total{trigger}` | whoever created the run | a declared DAG's run was created: `manual`, `schedule` or `backfill` (a trigger answered by the run that existed counts nothing) |
| `hyperdjango_jobs_dag_sweep_repairs_total{kind}` | the monitor | its level sweep opened a DAG run gate no transition had: `admitted` (a queued run with room), `released` (a waiting job whose upstreams all finished) |

Alert on any increase of `hyperdjango_jobs_claimed_total{how="reclaimed"}`: a
worker was lost mid-job, and the job runs again (or sits in the dead letters).
`how="released"` is not an alert: it moves with every database restart or
failover, as live workers put back the claims whose answers the connection
lost.

For the realtime feed — `/ws` on the same front, its protocol and its
dashboard at `/live` — see [WEBSOCKET_DASHBOARD.md](WEBSOCKET_DASHBOARD.md).
It is admitted by the same sign-in and roles: a viewer subscribes and
watches, an operator also cancels, re-runs and re-prioritises jobs.

### Scripting the API with a key

A script — a deploy step pausing a queue, a cron job retrying the dead letters, a
monitor reading `/api/queues` — presents a **platform API key** instead of a
session, and needs no CSRF token. A key belongs to one platform account and
acts as it, with the account's roles as they stand at each request, narrowed
by the key's scopes: a viewer's key reads, an operator's key also acts, and
a demoted or deactivated owner's keys follow the owner on the next request.

Mint one from the command line, as the operator of the deployment
(`hyper jobs keys`, on the database the front signs people in against —
the platform's `DATABASE_URL`, or `--accounts-database`). The key is printed
once; only its hash is stored:

```bash
hyper jobs keys mint --user deploy --scopes jobs.view,jobs.operate --name ci \
    --expires-in-seconds 7776000      # 90 days; default and most: USER_API_KEY_MAX_LIFETIME_SECONDS
hyper jobs keys list --user deploy    # prefixes, scopes, expiry, last use -- never a key
hyper jobs keys revoke --user deploy --key KEY_ID
```

`--scopes` narrows the key below its owner's roles (`*`, the default, is
every permission the owner holds); the owner must exist and hold the roles
the key is to use (`jobs_viewer`, `jobs_operator`, seeded by the service or
granted with the platform's RBAC). Or mint one over HTTP, signed in as the
account the script acts as:

```bash
# BASE: the front's URL (`uv run hyper service run pyjobby` prints it)
# sign in (the login page issues the CSRF cookie the sign-in echoes)
curl -s -c jar -b jar $BASE/auth/login >/dev/null
TOKEN=$(awk '$6 == "csrftoken" {print $7}' jar)
curl -s -c jar -b jar -H "X-CSRFToken: $TOKEN" -H 'Content-Type: application/json' \
     -d '{"username": "operator", "password": "…"}' $BASE/auth/login
# mint: the key is in this response only
curl -s -b jar -H "X-CSRFToken: $TOKEN" -H 'Content-Type: application/json' \
     -d '{"name": "deploy"}' $BASE/api/keys
# {"key": "sk_jobs_…", "id": "…", "key_prefix": "…", "scopes": […], "expires_at": "…"}
```

| Route                    | What                                                                  |
| ------------------------ | --------------------------------------------------------------------- |
| `POST /api/keys`         | mint: `name`, `scopes` (any of `*`, `jobs.view`, `jobs.operate`; none named is all of them), `expires_in_seconds` (at most `USER_API_KEY_MAX_LIFETIME_SECONDS`) |
| `GET /api/keys`          | the account's live keys: prefixes, scopes, expiry, last use — never a key |
| `DELETE /api/keys/{id}`  | revoke one (its public id); in force on the next request              |

Then the script sends the key and nothing else:

```bash
export JOBS_KEY=sk_jobs_…
curl -H "Authorization: Bearer $JOBS_KEY" $BASE/api/queues
curl -X POST -H "X-API-Key: $JOBS_KEY" $BASE/api/queues/reports/pause
```

| The key                                         | Answer                                   |
| ----------------------------------------------- | ---------------------------------------- |
| absent                                          | `401` (as for an anonymous caller)       |
| forged, unknown, revoked, expired, or its owner deactivated | `401 Invalid or revoked API key` — never anonymous |
| valid, owner (or scopes) without the permission | `403`                                    |
| valid, owner holds it                           | the route's answer                       |

A request whose one credential is the key is not CSRF-checked: the header is
not something a browser attaches on its own, so a cross-site page cannot
forge it. A request that also carries a session cookie is the session's and
is checked as one. A key never mints a key (`403`: minting needs the person),
and a key is never read from a query string — a URL is logged by every proxy
it passes. The same key opens the live feed
([WEBSOCKET_DASHBOARD.md](WEBSOCKET_DASHBOARD.md#connection)) and reaches the
job classes' own endpoints (`/jobs/web/<job_name>`,
[writing-jobs.md](writing-jobs.md#serving-http-from-a-job-class)). Keys are
`jorb_api_key` rows beside the accounts (`hyperdjango/jobs/keys.py`),
signed from `API_KEY_SECRETS`, else `SECRET_KEY`.

#### Rotating keys

A key has an expiry (`--expires-in-seconds`, capped by
`USER_API_KEY_MAX_LIFETIME_SECONDS`), so rotation is routine, with no gap:

1. `hyper jobs keys mint --user deploy --name ci-next …` — the new key.
2. Put it where the script reads it (its secret store), and confirm a
   request with it answers.
3. `hyper jobs keys list --user deploy` — find the old key's id —
   then `hyper jobs keys revoke --user deploy --key OLD_ID`. It is refused
   (`401`) from the next request.

A key that leaked is revoked first and replaced after. Rotating the secret
the keys are signed with (`API_KEY_SECRETS`) is the platform's procedure,
which keeps old keys verifying while the new secret takes over:
[docs/runbooks.md § Key rotation](../../../docs/runbooks.md#key-rotation).

### The web admin as a server of its own

`hyper jobs web` serves exactly this section's routes — the pages, the JSON
API, `/api/keys`, `/metrics`, the job classes' endpoints — on a server of its
own, built from the same pieces as the front (sign-in, keys, guards, CSRF):

```bash
hyper jobs -c /etc/jobs/jobs.toml web --host 0.0.0.0 --port 8081 \
    --live-url https://feed.example/
```

`--host` (default `127.0.0.1`), `--port` (default 8081), `--priority-ceiling` (over
the file's `priority_ceiling`), `--live-url` (the pages' Live link; none by
default, since this server has no dashboard), and the group's `-c` and
`--database` (the jobs database). It serves `/health`, `/ready` and the
sign-in pages too; the live feed is `hyper jobs ws`
([WEBSOCKET_DASHBOARD.md](WEBSOCKET_DASHBOARD.md#the-feed-as-a-server-of-its-own)).
An embedding application builds the same server in Python:
`hyperdjango.jobs.servers.build_server(frozenset({FrontPart.ADMIN}), settings)`
returns its `HyperApp` (`.app`), or calls `install_front(app, settings, auth=,
keys=, parts=…)` on an application of its own.


## `AdminAPI` — the Python API

Everything above is a thin shell over `hyperdjango.jobs.admin_api.AdminAPI`, which
takes a platform `Database` (`hyperdjango.database.Database`). The caller
owns it — opens and disconnects it — and one is shared by every request of a
process, so an `AdminAPI` per request costs nothing:

```python
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI

database = await db.open_database()  # the platform's database
api = AdminAPI(database)  # also takes priority_ceiling=, liveness_grace_seconds=

dead_lettered = await api.list_jobs(state="dead_lettered", limit=10)
for job in dead_lettered:
    # who acted: audit.actor_of(request) on the web, CLI_ACTOR, SYSTEM_ACTOR
    await api.retry_job(job["id"], actor=SYSTEM_ACTOR)
```

Method groups, all `async`:

- **Jobs** — `list_jobs`, `get_job`, `get_job_history` (each row with its
  `actor_id` and `actor_via`), `get_job_steps`, `get_job_logs(job_id, attempt=, after=,
  limit=)` (an `AttemptLogPage`: the attempts that logged, the dropped count,
  the lines under `entries` and `next_after`), `enqueue_job`, `retry_job`, `retry_jobs`, `rerun_job`,
  `cancel_job`, `cancel_jobs` (each with `actor=, reason=`), `set_priority`, `mark_job(job_id, state,
  result=, actor=, reason=)`, `delete_job`, `delete_jobs`.
- **DAG runs** — `list_dag_definitions`, `get_dag_definition`,
  `dag_versions`, `set_dag_limits`, `list_dag_runs`, `get_dag_run`,
  `dag_run_view` (the run page's graph and gantt), `dag_grid`, `trigger_dag`,
  `clear_dag_run(dag_id, nodes=, downstream=, only_failed=, fresh=,
  cancel_running=, actor=, reason=)`, `rerun_dag_run`, `mark_dag_node`,
  `cancel_dag_run`, `create_backfill`, `list_backfills`, `cancel_backfill`,
  `list_sla_misses`. Every operating verb takes the `actor` it is recorded
  under (an `hyperdjango.audit.Actor`), and `create_backfill` /
  `create_schedule` / `backfill_assets` the `created_by` one.
- **Assets** — `list_assets(group=, stale_only=, unfresh_only=)`,
  `asset_detail`, `asset_lineage`, `asset_events`, `asset_partitions`,
  `asset_check_results`, `freshness_misses`, `materialize_assets(keys,
  partition=)`, `backfill_assets(keys, max_active_runs=, start=, end=,
  partitions=, missing_only=, stale_only=)`, `observe_asset`,
  `add_dynamic_partitions`; `list_backfills(asset=)` lists the backfills of
  selections holding an asset.
- **Queues** — `list_queues`, `queue_stats`, `purge_queue`,
  `list_queue_controls`, `get_queue_control`, `set_queue_control` (also
  `max_pending_per_owner` and the `circuit_*` breaker settings),
  `pause_queue`, `resume_queue`, `pending_for_owner`.
- **Circuit breakers** — `list_circuits`, `reset_circuit`.
- **Workers** — `list_workers`, `worker_stats`, `job_thread_stats`.
- **Health and metrics** — `get_stats`, `backlog_stats`,
  `inflight_stats`, `storage_stats`, `notify_queue_usage`.
- **Dead letters** — `dead_letters`, the platform's dead-letter protocol (`hyperdjango.deadletters.DeadLetters`, the verbs messaging, outcalls, webhooks, the change feed, the deadline ledger and the task queue answer too): `dead_letters.list(of=queue, job_name=, limit=)` (newest first, `JobView`s), `dead_letters.retry(ids | None, of=queue, job_name=, actor=, reason=, dry_run=)` (one statement; a `RetryOutcome`: the ids `taken` and each id `refused` with why), and `purge_dead_letters(selection, dry_run=)`, where `selection` is a `db.DeadLetterSelection(job_ids=, queue=, job_name=)`.
- **Schedules** — `list_schedules`, `get_schedule`, `create_schedule`,
  `update_schedule`, `delete_schedule`, `enable_schedule`,
  `disable_schedule`, `run_schedule_now` (fires it now: `{"name", "job_id"}`), `get_schedule_history`,
  `get_schedule_stats`; every one that acts on a schedule takes its name.

Three shapes are worth stating because they are easy to assume wrong:

- `retry_job` returns the **same** `job_id` it was given, and
  `dead_letters.retry` the ids it requeued (`taken`). A retry requeues the row a job has had since it was enqueued;
  there is no new id to follow.
- Every operator verb answers an outcome (`hyperdjango.jobs.operating`, each
  with `.to_json()`, the web's and `--json`'s answer) and refuses by name:
  `cancel_job` a `CancelOutcome` (`job_id`, `state`, `cancel_requested` --
  a running job is asked to stop, not stopped), `retry_job` / `rerun_job` a
  `RequeueOutcome` (`job_id`, `state`, `fresh`: whether its checkpoints and
  streams were wiped -- "restart from step 1" and "resume" are opposite
  answers to the same verb), `delete_job` a `DeleteOutcome`, `set_priority`
  / `update_job_app_version` an `EditOutcome` (the claim gates after), the
  run verbs `ClearOutcome` / `MarkOutcome` / `CancelRunOutcome`,
  `fork_job` / `fork_job_from_failure` a `ForkOutcome` (the NEW job's id,
  the step it starts at, the checkpoints copied), `retry_dead_letter` (one
  dead letter by id, as the dead-letters page's button) a `RequeueOutcome`,
  `delete_schedule` a `ScheduleDeleted`, `enable_schedule` /
  `disable_schedule` a `ScheduleSwitched` (`name`, `enabled`,
  `next_run_at`), `pause_queue` / `resume_queue` / `set_queue_control` a
  `QueueControlOutcome` (the queue's `jorb_queue` row after), `reset_circuit`
  a `CircuitReset`. A missing job is `JobNotFound`, a missing run
  `DagRunNotFound`, a missing schedule `ScheduleNotFound`, a circuit that
  does not exist `CircuitNotFound` (each the unified 404 on the web), a state
  the verb will not touch `OperatingRefused` naming the state (400). The
  bulk forms (`cancel_jobs`, `retry_jobs`) are ONE statement each and answer
  a `ManyOutcome`: each outcome, in the order asked, and each refused id with
  why, a refusal not stopping the rest. The application's client
  (`JobClient`) answers the same outcomes for its job verbs (they are these
  verbs, with `actor` optional there).
- `dead_letters.list()` is `state = 'dead_lettered'`, ordered by `updated_at`. It is not
  filtered on an error count.

The docstrings in `hyperdjango/jobs/admin_api.py` are the full reference, including
the exact keys each method returns.
