# Jobs: deployment

What to install, what to run, and what each process needs. Once it is
running, [OPERATIONS.md](OPERATIONS.md) is the runbook and
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) is the symptom index. Capacity and
tuning evidence is in [SCALE.md](SCALE.md); this document does not repeat
its numbers.

## Install

There is nothing to install beyond HyperDjango: the job engine is the
platform package `hyperdjango.jobs`, in HyperDjango's own distribution, and
it needs PostgreSQL and nothing else — no broker, no cache, no sidecar. The
package declares its schema as models (`hyperdjango/jobs/models.py`), so the
database is installed by the code rather than by a file you copy around.

`services/pyjobby/` is the bundled PyJobby service — a front for the web
admin, its seed and `jobs.toml`, and the engine's tests — not a package:
nothing there is built or installed. In a checkout, `uv sync` at the
repository root installs the platform and the tests' plugins (the `pyjobby`
dependency group, synced by default). The engine's
commands are `hyper` commands — the platform names the engine's command
module itself (`hyperdjango.commands.PLATFORM_COMMAND_GROUPS`, imported by
name, never through package metadata), so `uv run hyper jobs …` runs one
from anywhere in the checkout and `uv run hyper jobs` lists them. There
are no console scripts.

| Command                   | Declared in                     | Role                                                 |
| ------------------------- | ------------------------------- | ---------------------------------------------------- |
| `hyper jobs worker`    | `hyperdjango/jobs/fleet.py` (`worker`)   | the worker fleet: claim and execute jobs             |
| `hyper jobs monitor`   | `hyperdjango/jobs/monitor.py`            | the reaper: timeouts, dead-worker reclaim, retention |
| `hyper jobs scheduler` | `hyperdjango/jobs/scheduler.py`          | fires cron and interval schedules                    |
| `hyper jobs web`       | `hyperdjango/jobs/servers.py`            | the web admin, its JSON API and `/metrics`, as a server of its own |
| `hyper jobs ws`        | `hyperdjango/jobs/servers.py`            | the live dashboard and its feed, as a server of its own |
| `hyper jobs <verb> …`  | `hyperdjango/jobs/cli.py`                | operator CLI (see [ADMIN_TOOLS.md](ADMIN_TOOLS.md))  |
| `hyper jobs bench …`   | `hyperdjango/jobs/bench.py`              | benchmark and plan-regression harness                |

`uv run hyper jobs version` prints the platform's version; the engine is part of the platform and has none of its own.

## The database

The schema is declared once, by the engine's models (`hyperdjango/jobs/models.py`), and
built by the platform: `hyper setup` reads the models and creates every
table, index, constraint, function, trigger and view, in foreign-key order.
One command does it, on a fresh database and on every deploy after:

```console
$ uv run hyper setup --app services.pyjobby.app:app
```

or, against the jobs database ([Which database](#which-database)), the same
thing through the engine's own CLI:

```console
$ hyper jobs db setup
Schema set up as the models declare it: 33 table(s), 17 function(s), 20 trigger(s), 3 view(s)
```

```console
$ hyper jobs db status
Schema: as the models declare it (33 tables, 17 functions, 20 triggers)
```

Both are `hyperdjango.schema_setup.setup_schema` over `hyperdjango.jobs.models.MODELS`
(`hyperdjango.jobs.schema.install`), so they build the same schema. **A fresh
database** gets every table and declared object. **An existing database** is
brought to the models: a missing column, index, constraint, comment or
storage parameter is added, a function, trigger or view not as declared is
replaced, and a change only an operator can decide — rows that would not
convert, a NOT NULL column with no value to give the rows already there — is
refused by name, after everything else has been done. There are no migration
files and no record of versions: the comparison is always the live catalog
against the models.

It is idempotent, so running it on every deploy is the intended usage. Setups
of one schema run one at a time: a second (another deploy host, an init
container per replica) waits on the schema's setup lock, up to
`HYPER_SETUP_LOCK_WAIT_SECONDS` (600 s), then finds the work done; past the
bound it is refused naming the session that holds it. A deploy step or an
init container is still the place for it, rather than every worker's
startup: a worker that boots never does DDL.

**Verify before you cut traffic over.** `hyper jobs doctor`'s schema check
compares the catalog against the models (the same comparison `hyper setup`
acts on), so it FAILs by name on a database that is present but not as
declared, and `db status` lists every difference:

```console
$ hyper jobs doctor --ci
PASS  jobs/database: database connected
PASS  jobs/config: configuration usable (liveness grace 60s, priority ceiling 1000)
FAIL  jobs/schema: schema installed, but 2 difference(s) from the models: table jorb_worker: missing columns job_threads; function jorb_claim(text, text[], integer, text, integer, text, bigint): missing
...
SKIP  jobs/job_threads: not checked: the schema is missing what this check reads (see jobs/schema)
...
```

The remedy is the finding's hint (the setup command). Every check that would
query the columns it has just reported missing SKIPs naming the schema rather
than ending in a traceback. Every other `hyper jobs` command reports
the same condition in one line, naming the same remedy, instead of a
traceback:

```console
$ hyper jobs workers list
Error: The database schema is missing or out of date: column w.job_threads does not exist
Error: Install it (run: hyper setup --app services.pyjobby.app:app (or: hyper jobs db setup)), then confirm with `hyper jobs doctor`.
```

Do not hand-write DDL, and do not load the schema from a copy checked into
your own repository. The schema is the models, versioned with the code
that queries them, and the test suite rebuilds it whenever what the models
build changes — a hand-maintained duplicate is a database the platform has never
been tested against.

The schema also sets its own autovacuum thresholds and fillfactor on `jorb`
and `jorb_history`. That is part of the install, not a step you perform: see
[SCALE.md § Vacuum pressure](SCALE.md#4-vacuum-pressure). If you customise
those tables, verify the settings survived.

## Configuration

### Which database

This is the one rule every page links to. Every process — every `hyper jobs`
command, the front, `hyper doctor --category jobs`, `JobClient.create()` /
`from_config()`, an application's `JobQueue` and `EmbeddedWorkers` — resolves
the jobs database the same way (`hyperdjango.jobs.db.jobs_database_url`):

1. a command's `--database`, used as given, for that one run;
2. else the platform setting `JOB_ENGINE_DATABASE_URL` (environment
   `HYPER_JOB_ENGINE_DATABASE_URL`, a Django setting, `.env`);
3. else the platform's own database (`hyperdjango.conf.resolve_database_url()`:
   a settings override, else `HYPER_DATABASE_URL`, else `DATABASE_URL`, else
   the libpq `PG*` set);

and the config file's `[db_params]` is merged into the URL from 2 or 3
([below](#connection-parameters-db_params)). `jobs.toml` never names the
database. With neither setting, the jobs database is the application's:

```bash
export DATABASE_URL="postgresql://jobs:password@postgres.internal:5432/jobs"
```

**A jobs database apart from the application's** is one URL, named in one
place — the platform setting `JOB_ENGINE_DATABASE_URL` (env
`HYPER_JOB_ENGINE_DATABASE_URL`, the Django setting, `.env`; a bare
`JOB_ENGINE_DATABASE_URL` in the environment is refused by name, naming that
spelling) — and every jobs surface resolves it the same way (`hyperdjango.jobs.db.jobs_database_url`):
every `hyper jobs` command, `JobClient.create()` / `from_config()` without
`url=`, an embedded `JobQueue` and `EmbeddedWorkers`, the front and `hyper
jobs web` / `ws` (their job reads), and `hyper doctor --category jobs` run
without `--database`. Unset, they all use the platform's database. A
command's `--database` overrides it for that one run. No config file names
it: an application's queues never read one, so a second place to say it
would be a second answer.

```bash
export HYPER_JOB_ENGINE_DATABASE_URL="postgresql://jobs:secret@jobs-db.internal:5432/jobs"
```

The front (`services/pyjobby/app.py`) and the standalone servers resolve it
the same way when they start — a server's `--database`, else the setting,
else their own database: the admin's reads and actions, the live
feed, `/metrics` and the readiness check's schema probe run there, while the
accounts, sessions and API keys stay on the application's database (the
platform's account tables). `hyper doctor --category jobs` asks about the
same jobs database unless the run names one with `--database` (then that
one), so it and `hyper jobs doctor` judge the same tables.

An application's queues (`JobQueue(app.db, …)`) move to that database with
the setting — one shared handle per process, connected when the app starts;
a queue handed a `Database` on any other database keeps it. An enqueue that
would ride a transaction open on the application's database is then refused
by name (`CrossDatabaseEnqueue`): the job row and the application's rows are
in different databases, so pass `after_commit=False` or enqueue after the
commit.

Every process takes the same two options, the `jobs` group's: the URL
from `--database`, the config file from `-c/--config` (default
`./jobs.toml`, optional), before the command's words or after them —
`hyper jobs -c prod.toml worker …` and `hyper jobs worker -c prod.toml …`
are the same command.

"Optional" means an absent **default** path is no config file and the
`JOBS_*` environment and the defaults; a file named on the command line
must exist, and any file that is there must load. A `JOBS_*` variable is a
key's override (`JOBS_<KEY>`, `JOBS_WORKER_<FIELD>`) or it is refused naming
the keys (a typo). The engine's platform settings are another namespace,
`JOB_ENGINE_*` (`JOB_ENGINE_DATABASE_URL`, `JOB_ENGINE_LOG_LEVEL`, ...),
set as every platform setting is: `HYPER_JOB_ENGINE_<NAME>`, a Django
setting, `.env`. The pool is the platform `Database`'s, sized by the
platform; it is not configured from the file. Each installation lives in the
database's current schema (the one `search_path` resolves to), so one
database can hold several, one per schema; a URL can carry the
`search_path` (`?options=-csearch_path%3Dmy_jobs`).

### Connection parameters: `[db_params]`

Everything a connection can be told beyond its address — TLS, a password or
service file, failover across hosts, session settings — is a `[db_params]`
table in `jobs.toml`, merged into the jobs URL above by the platform's one
helper (`hyperdjango.connparams`). Keys are libpq's connection parameters
and nothing else (the full table: [docs/connecting.md § The connection
URL](../../../docs/connecting.md#the-connection-url)):

```toml
[db_params]
passfile = "/etc/jobs/pgpass"    # or password = "${JOBS_DB_PASSWORD}"
sslmode = "verify-full"
sslrootcert = "/etc/jobs/db-ca.crt"
sslcert = "/etc/jobs/client.crt" # a client certificate, with sslkey (0600)
sslkey = "/etc/jobs/client.key"
target_session_attrs = "read-write" # with a host list: the primary, wherever it is now
options = "-c statement_timeout=300000 -c application_name=jobs -c work_mem=32MB"
```

The table refines the connection; it never names another database: an
address key (`host`, `port`, `dbname`, `user`) that says something different
from the URL is refused. Another driver's spelling of a libpq parameter is
refused naming the one to write — `database` (`dbname`), `ssl` (`sslmode`,
with `sslrootcert = "system"` for the system roots), `direct_tls`
(`sslnegotiation = "direct"`), `server_settings` and `command_timeout`
(`options = "-c name=value"`, `-c statement_timeout=<milliseconds>`). A key
the native driver does not support (`statement_cache_size`, `requirepeer`, …)
is refused with its reason.

Cancellation: the workers' loops offload every statement,
so a job whose task is cancelled (its timeout, a cancel from the admin API, a
worker shutting down) sends PostgreSQL a CancelRequest for the statement it
has in flight -- over TLS when the session is -- and the statement stops with
57014 instead of running on until `statement_timeout`, holding the
connection. The connection goes back to the pool clean (see
[docs/connecting.md § Cancelling a statement](../../../docs/connecting.md#cancelling-a-statement)).

A key the driver does not support, a value it refuses (`sslmode =
"fastest"`, a password file other users can read), or a key that says
something different from the jobs database's URL is refused **when the file loads**,
by name — never at the first connect, and never silently. A top-level
setting written after the `[db_params]` header (TOML reads it as part of the
table) is refused naming where it belongs. `${NAME}` references expand inside
the table like everywhere else. An explicit `--database` is used as given;
`[db_params]` applies to every URL the file resolves.

A client built in code takes the same parameters: `JobClient.create(host=...,
port=..., dbname=..., user=..., password=..., sslmode=..., ...)` and
`SyncJobClient(...)` build the URL through the same helper (beside a `url`,
a keyword contradicting it is refused).

**On your laptop**, the whole setup is three commands — a database, the
schema, and the health check:

```bash
createdb myapp_jobs
export DATABASE_URL=postgresql://localhost:5432/myapp_jobs
hyper jobs db setup
hyper jobs doctor
```

### The config file

`jobs.toml` carries the fleet's numbers (the jobs database is the
`JOB_ENGINE_DATABASE_URL` setting, above):

```toml
# /etc/jobs/jobs.toml
priority_ceiling = 1000           # must match what your `hyper jobs worker` workers claim under
liveness_grace_seconds = 60   # when a silent worker counts as dead
```

It is loaded through the platform's site-config authority, so every key has
an environment variable beside it (`JOBS_<KEY>`; a `[worker]` field
`JOBS_WORKER_<FIELD>`), and **the environment wins over the file**. Every
key, variable, flag and platform setting, with its type, unit and default,
is in the generated [Jobs configuration
reference](../../../docs/jobs-configuration.md).

An explicit flag (`--priority-ceiling` or `--priority-ceiling`, `--app-version`,
`hyper jobs ws --snapshot-interval-seconds`) wins over both. The daemons'
own tables, `[worker]`, `[monitor]` and `[scheduler]`, are read the same way
for each field: the flag, else `JOBS_<TABLE>_<FIELD>`, else the file. A value that varies per deployment — a
build stamp — belongs in the environment: `JOBS_APP_VERSION="$GIT_SHA"`,
or a `${NAME}` reference in the file, which is replaced by that variable's
value when the file loads:

```toml
app_version = "2026.11.06+${GIT_SHA}"   # whole value or part of one
```

A reference to a variable that is not set is refused by name (`references
the environment variable GIT_SHA, which is not set`) — never read as an
empty string, which would pin the fleet to no version. `$${` is a literal
`${`. A value from the environment is inserted as it is (not expanded again)
and is a string, so a number comes from the key's own `JOBS_<KEY>`. The
key's own variable still wins over the file, reference or not. Every config
file the platform loads takes `${NAME}` the same way (a service's
`site.toml`, a command's `--config` file).

Those are the only top-level keys (beside the `[worker]` and `[db_params]` tables); any other key — a typo, an uppercase
spelling, a branding key from another service's config — is refused by
name, because a typo would otherwise silently leave the setting at its
default. A `[web_listen]` table is refused by name too: there is no per-worker listener any more — a job
class that overrides `web()` is served by the application serving its queue
(the front, `hyper jobs web`, any app that `JobQueue.install(app)`s) at
`/jobs/web/<job_name>`, behind the class's `web_permission`, so there
are no sockets to declare and no `paths` allowlist ([writing-jobs.md](writing-jobs.md#serving-http-from-a-job-class)). A
value of the wrong type (`priority_ceiling = "1000"`, `app_version = 20260728`)
is refused at startup naming the key, in the file or in the environment.

The file is **data, never code**: it is parsed with the standard library's
`tomllib` and nothing in it can execute. (A `.py` config is refused by name:
an executable config format means every daemon runs arbitrary code from
whatever path it is pointed at.)

`priority_ceiling` (an int) is the worker fleet's priority ceiling, read by
`hyper jobs worker` when its `--priority-ceiling` is not given, by `hyper jobs`, `hyper jobs scheduler`,
`web` and `ws` when their `--priority-ceiling` is not given, and by the service front (`services/pyjobby/app.py`, which
reads `services/pyjobby/jobs.toml`) — one declaration instead of the same number
repeated on every command line. An explicit flag always wins. A producer
reads the same declaration with `JobClient.from_config("jobs.toml")` /
`SyncJobClient.from_config(...)` (its `priority_ceiling` and `app_version`,
after their `JOBS_*` overrides; [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md)),
or passes the number itself (`JobClient(db, priority_ceiling=...)`,
`JobClient.create(priority_ceiling=...)`).

`app_version` (a string, optional) is this deployment's application code
version. `hyper jobs worker` advertises it when `--app-version` is not given; a producer
stamps the same string on its enqueues by building its client with
`app_version=...`. Omit it and nothing is pinned, which is the default and
what most deployments want; see
[OPERATIONS.md § Pinning in-flight work to a code version](OPERATIONS.md#pinning-in-flight-work-to-a-code-version).
A deployment that sets it usually takes it from the build, in the environment
of every `hyper jobs worker` (`JOBS_APP_VERSION=2026.07.28+a1b2c3d`), or writes it into
the file:

```toml
app_version = "2026.07.28+a1b2c3d"
```

`liveness_grace_seconds` (a number, default 60) is how long a worker may go
without a heartbeat before the platform calls it dead. **Three processes read
it, and only one of them acts on it**: `hyper jobs monitor` requeues a dead worker's
in-flight jobs, while `hyper jobs doctor`, the front's `/metrics`, workers
page and live dashboard merely report the same judgement. That is why it is
a deployment key (the file, or `JOBS_LIVENESS_GRACE_SECONDS`) and the monitor
has no flag of its own for it: a monitor flag once let one run disagree with
every UI, which went on calling those workers dead five minutes before
anything reclaimed their jobs.

Keep it comfortably above **twice** the worker heartbeat interval (`hyper jobs worker
--heartbeat-interval-seconds`, default 10s). A grace the heartbeat cannot reliably
beat makes LIVE workers look dead mid-job and requeues their work out from
under them, repeatedly -- and, since a lost running attempt counts against
`max_attempts`, dead-letters it. A file whose `liveness_grace_seconds` is
under twice its `[worker] heartbeat_interval_seconds` is refused when it
loads; `hyper jobs monitor` (which cannot see the workers' flag) warns at
startup when its grace is under twice the default heartbeat.

**No process needs a config file on disk**: without `-c` and without a
`./jobs.toml`, a process runs on the `JOBS_*` environment and the defaults.
What a `hyper jobs worker` must be told is its job packages — the `[worker]
jobs` allowlist, `JOBS_WORKER_JOBS='["myapp.jobs"]'` or `--jobs myapp.jobs` —
or it refuses every row naming a class it has not loaded (see [Worker
settings](#worker-settings)). A container image can carry all of it in the
environment.

Every entry point exits non-zero when it cannot resolve or load its
configuration, so a supervisor's restart-on-failure and a deploy script's
`set -e` both work:

```console
$ hyper jobs -c /nonexistent.toml doctor --ci
PASS  jobs/database: database connected
FAIL  jobs/config: configuration unusable: Cannot use config file /nonexistent.toml: '/nonexistent.toml' doesn't exist
...
$ echo $?
1
```

## The processes to run

| Process        | Count                        | Required?                         |
| -------------- | ---------------------------- | --------------------------------- |
| workers: `hyper jobs worker`, or an application's `JobQueue` / `EmbeddedWorkers` | per queue and host as needed | yes — nothing executes without one |
| `hyper jobs monitor`   | 1 (more are safe)            | **yes, unless** a process on the same database runs embedded housekeeping (below) |
| `hyper jobs scheduler` | 1 (more are safe)            | only if you have schedules **and** no process on the database runs embedded housekeeping |
| the front      | 0 or more                    | for the web admin, `/metrics` and the live dashboard |
| `hyper jobs web` / `ws` | 0 or more each     | the front's two halves as servers of their own (below) |

**The one rule for the monitor and the scheduler.** Recovery, retention and
schedule firing are database work, not worker work: they need *some* process
on the jobs database to run them, not one per host. An application that
installs a `JobQueue` (or an `EmbeddedWorkers`) runs both on its
housekeeping thread by default — so a dedicated `hyper jobs monitor` /
`scheduler` is required **only when no process on that database runs a
`JobQueue` or `EmbeddedWorkers` with them on** (`monitor=None`,
`scheduler_interval_seconds=None` turn each off). A fleet of nothing but
`hyper jobs worker` processes therefore needs both. Running a dedicated one
beside embedded housekeeping is always safe.

```text
  app process (JobQueue.install)          hyper jobs worker      hyper jobs monitor / scheduler
  ┌───────────────────────────────┐       ┌───────────────┐      ┌───────────────────────────┐
  │ request threads ─ enqueue ──┐ │       │ worker threads│      │ only needed when no app   │
  │ worker threads ─ claim/run  │ │       │  claim / run  │      │ process runs embedded     │
  │ housekeeping thread:        │ │       └──────┬────────┘      │ housekeeping              │
  │   scheduler pass  (5 s)     │ │              │               └────────────┬──────────────┘
  │   monitor sweeps (10 s)     │ │              │                            │
  └─────────────┬───────────────┘ │              │                            │
                └─────────────────┴──────────────┴────────────────────────────┘
                                         PostgreSQL (jorb, jorb_schedule, …)
```

A live worker also takes back its own claims: a claim whose commit it never
heard (its connection dropped as a restart or failover ended the session) is
put back at its next poll, without waiting for any monitor (counted as
`hyperdjango_jobs_claimed_total{how="released"}`). What only a monitor
recovers is the work of a worker that is gone.

Start order does not matter: every process connects independently, and when
the database goes away the platform driver opens a new connection for the
next statement.

### Workers inside the application process

An application can staff its queues from the process that serves it instead
of a `hyper jobs worker` process: the same fleet, as threads of the app.

```python
from hyperdjango.jobs.config import WorkerSettings
from hyperdjango.jobs.embed import EmbeddedWorkers

RATING = EmbeddedWorkers(
    WorkerSettings(
        queue=("marketplace.rating",), workers=2, jobs=("services.marketplace.jobs",)
    ),
)
RATING.install(app)
```

`install` starts the fleet in the application's startup, reports it on the
readiness route by the platform's rule — each queue it serves under the
queue's own name (`is_running()`), and its halves as `<queue>.workers` and
`<queue>.housekeeping` (a fleet whose workers died — its database
unreachable, a crash — fails the probe instead of a green process that runs
no jobs) — and the application's shutdown sequence stops it
with every other started worker owner, each worker finishing the job it is
running, bounded by `JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS` (10 s per worker;
`HYPER_JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS`). `start()` / `stop()` /
`is_running()` are there to call directly. The settings are
`WorkerSettings`, as for the command; `sys_path` (the command's import-path
extension) is refused — the application's import path is its own — and the
ceiling defaults to the platform's.

An embedded fleet runs the monitor and the scheduler itself, on one
housekeeping thread per database per process (`hyperdjango.jobs.housekeeping`)
that every embedded fleet and `JobQueue` on that database shares — each
started fleet holds a lease on it, the shortest interval asked wins, a
firing is checked against the highest priority ceiling among the fleets,
each distinct `MonitorPolicy` still gets its cycle, and the last fleet to
stop stops it (measured 2026-11-06, four single-worker queues on one
database: 16 → 9 backends, 580 → 203 statements a minute) —
independent of how busy its workers are: the monitor's sweeps — timeouts,
dead workers, stuck claims, stranded waiters, retention — every
`monitor_interval_seconds` seconds (default 10, policy `monitor=MonitorPolicy(...)`),
and a scheduler pass every `scheduler_interval_seconds` seconds (default 5) that
fires every due schedule once per tick across processes. So the jobs a
crashed process held are recovered, and the schedules fire, with no
`hyper jobs monitor` or `scheduler` to deploy. Both are safe beside other
monitors and schedulers, so those processes may run as well; pass
`monitor=None` / `scheduler_interval_seconds=None` when they do all of it. A
`JobQueue` (`docs/jobs.md`) declares schedules in code
(`queue.schedule(Job, every_seconds=3600)`), written to `jorb_schedule` as its
workers start.

Housekeeping a subsystem owes its rows runs on the same fleet, with no
schedule to remember: `RATING.on_idle("ratings.sweep", sweep, every_seconds=30)`
runs the coroutine function `sweep` on a worker that found nothing to claim,
at most once per interval in the process (the fleet's workers share one
registry, `hyperdjango.jobs.idle`), so it must be safe to run in several processes at
once. A failure is logged with its traceback and runs again next interval;
the worker goes on claiming. One name holds one function.

### Some process must run the monitor

The monitor — a `hyper jobs monitor` process, or the housekeeping thread of
any application process running a `JobQueue` / `EmbeddedWorkers` on the same
database — is what recovers the work of a worker that is gone. With no
monitor of either kind on the database:

- a job whose worker host died stays `claimed` or `running` until a
  monitor runs — a live worker takes back only its own lost claims;
- a job that blew its timeout in a way the worker could not interrupt (a
  synchronous task, a killed process) stays `running`;
- every terminal job, its history, its events, its mailbox and its
  checkpoints accumulate without limit, because retention lives here.

The worker enforces timeouts in-process as well, but only for the failures
it survives. One monitor per database is enough, wherever it runs — not one
per host. A missing scheduler is visible to `hyper doctor --category jobs`
(`jobs/housekeeping`: overdue schedules and no scheduler or housekeeping
running on the schema); a missing monitor shows as jobs that stay `claimed` past
their worker's death (`hyper jobs workers list` shows the worker dead,
`hyper jobs jobs list --state claimed` the jobs still held).

```console
$ hyper jobs monitor --config /etc/jobs/jobs.toml
Starting monitor (check every 10.0s)...
Database: localhost:5432/jobs
Retention: jobs older than 30.0d, checkpoints 1.0d after the job terminates
Monitor started (interval 10.0s, liveness grace 60.0s, job retention 30.0d, checkpoint retention 1.0d)
```

It states its whole policy on startup, so a misconfigured retention window
is visible in the first four lines of the log rather than in a table six
months later.

Several instances are safe — every sweep is a single atomic statement or a
transaction holding its own row locks.

## Production settings that matter

### Retention — on by default

`hyper jobs monitor` deletes terminal jobs older than `--retention-days` (**30**)
and the DXE checkpoints of terminal jobs older than
`--checkpoint-retention-days` (**1**). `0` on either means keep forever.
Deleting a job takes its history, events, mailbox, checkpoints and DAG
edges with it by `ON DELETE CASCADE`; the same window also reaps orphaned
DAGs, the schedule log, retired worker registry rows and consumed mailbox
messages.

The defaults are on so that an install nobody revisits does not grow
forever — they are not a guess at your storage budget. Set them
deliberately. The design argument for the two independent windows is in
[ARCHITECTURE.md § Retention](ARCHITECTURE.md#retention).

Two knobs control how hard it works:

- `--retention-batch-size` (1000) — rows per delete batch.
- `--retention-max-seconds` (5.0) — time budget per sweep per cycle. A
  sweep keeps taking batches until it is caught up or the budget runs out,
  so it can catch up on a busy install without ever delaying timeout
  enforcement or dead-worker recovery.

Falling behind is reported at WARNING; see
[TROUBLESHOOTING.md](TROUBLESHOOTING.md#retention-is-falling-behind).

### Worker settings

Every worker setting is one field of `WorkerSettings` (`hyperdjango/jobs/config.py`),
and each field can be written three ways, the later winning: the
`[worker]` table of the deployment's `jobs.toml`, a
`JOBS_WORKER_<FIELD>` variable (a list field as a TOML array:
`JOBS_WORKER_QUEUE='["reports", "exports"]'`), or the flag of the same name.
So a deployment writes its fleet down once:

```toml
# /etc/jobs/jobs.toml
[worker]
jobs = ["myapp.jobs"]        # the packages job classes may be imported from
queue = ["reports", "exports"]
workers = 4
max_attempts = 10
default_timeout_seconds = 3600
job_threads = 8
```

`workers` is the deployment's one worker count (`JOBS_WORKER_WORKERS`,
`--workers` for one run, default 4): an application's embedded queue
(`JobQueue(workers=None)`) starts the same many.

```bash
hyper jobs -c /etc/jobs/jobs.toml worker                 # the file's fleet
hyper jobs -c /etc/jobs/jobs.toml worker --workers 8     # one run's count
hyper jobs -c /etc/jobs/jobs.toml worker --print-config  # what a run would use
```

`--print-config` prints what the run would use and exits: the deployment's
top-level keys (`priority_ceiling`, `app_version`, …) and `[db_params]`, the
jobs database it resolves (password masked) and where it came from, then
the `[worker]` table — every
key followed by its source (`--flag`, `JOBS_WORKER_<FIELD>`, the file,
`default`), and a key the table leaves unset as the value the run resolves it
to (`priority_ceiling`/`app_version` from the deployment's own keys). A key
the table does not declare (a typo) is refused by name, exit 2, as is a file
named with `-c` that is not there.

**`jobs` is the one key every deployment sets.** A worker imports a row's
job class only from the packages it names (a class the process has already
loaded resolves anyway); a row naming anything else is refused by name
before anything is imported, and retries until the package is declared. See
[writing-jobs.md](writing-jobs.md) for the rule.

#### Job packages and the any-import opt-in

`jobs = ["*"]` (`--jobs '*'`, `JOBS_WORKER_JOBS='["*"]'`) restores the
original engine's resolution: a worker imports **any** importable dotted path
a row names, and still refuses one that is not a `Job` subclass by name. It
must stand alone — `["*", "myapp.jobs"]` is refused at startup, because it
says two things — and every launch logs a warning naming it.

Every declared entry is imported when the worker starts (the wildcard names
nothing to import), so the jobs that declare a stable name
(`@job(name=...)`, see [writing-jobs.md](writing-jobs.md#a-stable-name-apart-from-the-module))
have registered before the first claim: a bare name is resolved from the
registry only, never imported, the wildcard included. An entry that does
not import stops the worker at start, naming it.

**Security note.** The allowlist exists because a row's `job_name` is text:
with the wildcard, anyone who can write a job row or a schedule (a
`jobs.operate` holder, an API key carrying it, a producer with the jobs
database's credentials) chooses which module every worker imports, and
importing a module runs its top-level code. Take the opt-in only where those
people can already deploy code to the workers; otherwise declare the
packages. The wildcard never reaches HTTP: a front serves job classes'
endpoints only from the declared packages (and the classes it defined).

**`--workers` is per queue.** That command starts four workers on `reports`
and nothing anywhere else. Naming a second queue adds four more on it —
`--queue reports --queue exports --workers 4` is eight workers, four on
each — so adding a queue never changes the capacity of the queues you already
named.

| Flag                | Default           | What it decides                                                                                   |
| ------------------- | ----------------- | ------------------------------------------------------------------------------------------------- |
| `--queue`           | `default`         | a queue to staff; repeatable, duplicates collapse                                                 |
| `--capabilities`    | none              | capabilities this host advertises; repeatable                                                     |
| `--workers`         | `[worker] workers` (4) | workers **per queue**, threads of the one fleet process (the count an embedded `JobQueue` reads too) |
| `--isolation`       | `threads`         | `threads` of one process, or `processes`: one supervised OS process per worker (see [Isolation](#isolation-threads-or-processes)) |
| `--priority-ceiling`        | the deployment's `priority_ceiling` (1000) | priority ceiling; jobs above it are not claimed                                                   |
| `--app-version`     | config, else none | the app code version these workers advertise; a job pinned to another one is not claimed here     |
| `--max-attempts`     | 10                | attempts before a job is dead-lettered (`dead_lettered`)                                                |
| `--default-timeout-seconds` | 3600              | fallback job timeout in seconds; `none` is no timeout (`0` is refused)                            |
| `--poll-interval-seconds`  | 5.0               | idle poll interval; LISTEN/NOTIFY wakes workers sooner                                            |
| `--job-threads`     | 8                 | this worker's own job-thread pool                                                                 |
| `--sys-path`        | `.`               | extra import paths for job classes; repeatable                                                    |
| `--reload`          | off               | re-import a job module when its source changes                                                    |

Leave `--reload` off in production: on it re-executes module code on every
job.

### Isolation: threads or processes

```toml
[worker]
isolation = "processes"   # or JOBS_WORKER_ISOLATION=processes, or --isolation processes
```

By default a fleet's workers are threads of the one `hyper jobs worker`
process: one interpreter, one pool, one import of the job modules. A job
that kills its interpreter — a segfault in a native extension, `os._exit`,
the kernel's OOM killer — takes every worker of that fleet with it, memory a
job leaks is the fleet's, and module-level state in job code is shared by
every worker.

`isolation = "processes"` runs each worker as an OS process of its own,
supervised by the `hyper jobs worker` process:

- a worker process that dies is logged with its exit status or signal
  (`[worker 1 on queue reports] process 4242 died (exit 13) after 3.1s ...
  restarting it in 1.0s`) and restarted, after 1 s doubling per death in a
  row up to 60 s; the job it was running is recovered by the monitor once
  its heartbeat is past `liveness_grace_seconds` — requeued and retried, or
  dead-lettered when its class is `idempotent = False` — so a process
  fleet needs a monitor on its database like any fleet (`hyper jobs monitor`,
  or an application's embedded housekeeping);
- the other workers keep serving throughout, and no module global one job
  sets is seen by a job in another worker;
- each worker has a pool of its own (`fleet_pool_size(1)`: up to 12
  connections) and a LISTEN connection of its own, so budget connections
  per worker, not per fleet;
- each worker process registers its own `jorb_worker` row with its own pid:
  `hyper jobs workers list`, `hyperdjango_jobs_workers_live` and the doctor count
  them as they count threads;
- a stop forwards SIGTERM to every worker process, each finishes its
  current job, and the supervisor exits once all have — the same
  `TimeoutStopSec` rule as below. A supervisor killed outright takes its
  workers with it: each sees the channel to it close and stops after its
  current job.

What it costs is measured in [SCALE.md § When isolation is worth it](SCALE.md#when-isolation-is-worth-it-isolation-processes):
about 90–110 MB and a CPU-second to start per worker, and roughly twice the
fleet CPU per job at 2–4 workers. An embedded fleet (`EmbeddedWorkers`,
`JobQueue`) is threads only and refuses `processes` by name — the
application server owns its process; run `hyper jobs worker --isolation
processes` beside it instead.

`--job-threads` is a production setting, not a performance knob. Every
job's `run()` executes in a thread from this pool, and a synchronous job
that blows its deadline leaves its thread running forever — nothing can
stop it. When abandoned threads fill the pool the worker stops claiming and
says so, while still heartbeating and still counting as live capacity.
Raising the number buys tolerance for more simultaneously-abandoned
threads; it does not make them stoppable. The full behaviour, the registry
columns that expose it, and the metric to alert on are in
[OPERATIONS.md § Abandoned job threads](OPERATIONS.md#abandoned-job-threads-when-a-worker-stops-claiming-on-purpose).

### Queue caps

Concurrency and rate limits live in the `jorb_queue` table, are enforced
inside the claim statement, and change live with no restart:

```bash
hyper jobs queues limits reports --max-active-jobs 8 --rate-limit 100 --rate-period-seconds 60
hyper jobs queues limits reports --max-active-jobs none      # clear one
hyper jobs queues show reports
```

A worked session with real output is in
[ADMIN_TOOLS.md § queues](ADMIN_TOOLS.md#queues).

Because they are enforced in the database they bind every claimer, not just
`hyper jobs worker` processes. They cost nothing when unset. See
[OPERATIONS.md § Queue controls](OPERATIONS.md#queue-controls-what-the-limits-actually-promise).

### Connection budget

Every process holds one platform `Database` pool. A pool opens `min_size`
connections when it connects and grows on demand to `max_size`; unless the
code fixes them, both come from the platform's settings (`POOL_MIN_SIZE`,
default 2; `POOL_SIZE`, else derived from the thread count — see the
platform's pool sizing). A process that LISTENs adds the platform listener's
one connection per database (`hyperdjango.listen`), shared by everything in
that process that waits on a channel.

| Process                    | Pool                                   | Listener |
| -------------------------- | -------------------------------------- | -------- |
| `hyper jobs worker` (the fleet) | `workers × 4 + 8`, up to 1024 — ONE pool every worker shares | 1        |
| `hyper jobs scheduler`             | platform-sized                         | —        |
| `hyper jobs monitor`               | 1–2 (fixed by the code)                | —        |
| the front (`app.py`)       | platform-sized                         | 1 (the live feed) |
| `hyper jobs web`        | platform-sized                         | —        |
| `hyper jobs ws`         | platform-sized                         | 1 (the live feed) |
| each `hyper jobs` invocation | `min_size=1`, for its lifetime         | —        |
| an application's client    | `JobClient.create(min_size=, max_size=)`, or the `Database` you hand it | 1 while it waits |

With a jobs database apart from the application's (the `JOB_ENGINE_DATABASE_URL` setting,
above), the front and `hyper jobs web` / `ws` hold two pools — the
accounts' on the application's database and one on the jobs database, which
the live feed's listener also uses — so count each of them on both servers.

`hyper jobs worker` is one process however many workers it runs (unless
`isolation = "processes"`: then each worker process holds a pool of
`fleet_pool_size(1)` = 12 and a listener of its own): its workers share one
pool and one listener. The pool's `max_size` is
`workers × 4 + 8` (each worker has four DB threads of its own, the rest is
headroom for synchronous jobs' calls), but connections open on demand: a
24-worker fleet measured 6–11 backends parked and holds about two per busy
worker. The cap is what it may reach when every worker is mid-statement at
once — check THAT against PostgreSQL's `max_connections`, once per fleet.

A worker's heartbeat runs on that worker's one `Database`, as its own task:
there is no second private connection for it.

## Running under systemd

`hyper service install` writes the units. The services registry declares
PyJobby's front (the HyperApp on the registry's port) and the three processes that run
beside it — `worker` (`hyper jobs worker` on the `default` queue), `scheduler`
(`hyper jobs scheduler`) and `monitor` (`hyper jobs monitor`), each with
`services/pyjobby/jobs.toml` — and install writes one unit per piece:

```bash
uv run hyper service install pyjobby --dry-run              # print every unit and the env file; writes nothing
sudo uv run hyper service install pyjobby --enable --start  # install, enable and start them
journalctl -u 'hyperdjango-pyjobby*' -f
sudo uv run hyper service uninstall pyjobby                 # remove the units and their env file
```

| Unit                                       | Runs                                                    |
| ------------------------------------------ | ------------------------------------------------------- |
| `hyperdjango-pyjobby.service`              | the front: health probes, readiness checks the schema   |
| `hyperdjango-pyjobby-worker.service`       | `.venv/bin/hyper jobs worker -c services/pyjobby/jobs.toml --queue default` |
| `hyperdjango-pyjobby-scheduler.service`    | `.venv/bin/hyper jobs scheduler -c services/pyjobby/jobs.toml` |
| `hyperdjango-pyjobby-monitor.service`      | `.venv/bin/hyper jobs monitor -c services/pyjobby/jobs.toml` |

Every process unit is `After=` and `PartOf=` the front's unit, reads the same
0600 environment file (`/etc/hyperdjango/hyperdjango-pyjobby.env`, which
carries `DATABASE_URL`), runs from the repository root as the installing
account, and carries the same limits and hardening as the front. Restarting
or stopping the front restarts or stops its processes. The ordering model,
`--user` mode and what install refuses are in
[running-services.md](../../../docs/running-services.md#running-a-service-permanently-systemd-units).

**More queues, or your own config.** The registry's worker serves the
`default` queue. A second fleet is one more unit running the installed
`hyper` directly — `.venv/bin/hyper jobs worker` (see [Install](#install)).
A template, one instance per queue, with the checkout at `/opt/hyperdjango`:

```ini
# /etc/systemd/system/jobs@.service
[Unit]
Description=jobs worker (%i)
After=hyperdjango-pyjobby.service
PartOf=hyperdjango-pyjobby.service

[Service]
Type=exec
User=jobs
WorkingDirectory=/opt/hyperdjango
EnvironmentFile=/etc/hyperdjango/hyperdjango-pyjobby.env
# %i is the queue name: `systemctl start jobs@reports`
ExecStart=/opt/hyperdjango/.venv/bin/hyper jobs worker \
    --config /etc/jobs/jobs.toml \
    --queue %i --workers 4
Restart=on-failure
RestartSec=10s
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
```

```bash
systemctl enable --now jobs@reports.service
```

The front is a platform service unit (`hyper service install pyjobby`,
below); the live dashboard is part of it. Workers exit non-zero on a bad
config, so a restart policy will not mask a broken deploy — the unit will
flap and `systemctl status` will show it.

A stop waits for every worker's CURRENT job, so give the unit a
`TimeoutStopSec` above your longest job. Threads abandoned by timed-out
synchronous jobs do not hold the exit: once every worker has stopped, the
fleet logs how many are still running and exits without them. A process
fleet (`--isolation processes`) stops the same way, one worker process per
worker, and its unit's `KillMode` (the default `control-group`) reaches every
worker process if the timeout expires.

## Containers

An image is the HyperDjango checkout with its environment built — `uv sync`
for the Python side, `uv run hyper-build` for the native extension the
platform's `Database` runs on — working in `services/pyjobby/`. It needs your
job classes on the import path, `DATABASE_URL` in the environment, and, for
`hyper jobs worker`, a config file mounted at runtime; it does not need the schema, which
travels inside the package.

In the examples below `hyper jobs worker`, `hyper jobs` and `hyper jobs monitor` name those entry
points. Nothing installs them as executables, so the image provides each one
as a command that runs its launcher argv (see [systemd](#running-under-systemd)
for the exact form) — a one-line wrapper script per command, for example.

```yaml
services:
  postgres:
    image: postgres:17
    environment:
      POSTGRES_DB: jobs
      POSTGRES_USER: jobs
      POSTGRES_PASSWORD: secret
    volumes: [postgres_data:/var/lib/postgresql/data]

  schema:
    build: .
    depends_on: [postgres]
    environment:
      DATABASE_URL: postgresql://jobs:secret@postgres:5432/jobs
    command: ["hyper", "jobs", "db", "setup"]
    restart: "no"

  monitor:
    build: .
    depends_on: [schema]
    environment:
      DATABASE_URL: postgresql://jobs:secret@postgres:5432/jobs
    command: ["hyper", "jobs", "monitor"]
    restart: always

  worker-default:
    build: .
    depends_on: [schema]
    volumes:
      - ./jobs.toml:/etc/jobs/jobs.toml:ro
    command:
      [
        "hyper",
        "jobs",
        "worker",
        "--config",
        "/etc/jobs/jobs.toml",
        "--queue",
        "default",
        "--workers",
        "4",
      ]
    restart: always

volumes:
  postgres_data:
```

No process needs a mounted config file: `DATABASE_URL` (or `HYPER_JOB_ENGINE_DATABASE_URL`) and the `JOBS_*` variables are enough, so long as the workers are told their job packages (`JOBS_WORKER_JOBS`). Mount `jobs.toml` when you would rather keep the numbers in one reviewed file.

## Kubernetes

Run `hyper jobs db setup` as a Job (or an init container) before the
Deployments, one Deployment per queue, and exactly one replica of the
monitor.

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: jobs-schema
spec:
  template:
    spec:
      restartPolicy: OnFailure
      containers:
        - name: schema
          image: myregistry/myapp:latest
          command: ["hyper", "jobs", "db", "setup"]
          env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef: { name: jobs-db, key: url }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: jobs-monitor
spec:
  replicas: 1
  selector:
    matchLabels: { app: jobs-monitor }
  template:
    metadata:
      labels: { app: jobs-monitor }
    spec:
      containers:
        - name: monitor
          image: myregistry/myapp:latest
          command: ["hyper", "jobs", "monitor"]
          env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef: { name: jobs-db, key: url }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: jobs-worker-default
spec:
  replicas: 3
  selector:
    matchLabels: { app: jobs-worker, queue: default }
  template:
    metadata:
      labels: { app: jobs-worker, queue: default }
    spec:
      containers:
        - name: worker
          image: myregistry/myapp:latest
          command:
            [
              "hyper",
              "jobs",
              "worker",
              "--config",
              "/etc/jobs/jobs.toml",
              "--queue",
              "default",
              "--workers",
              "4",
            ]
          volumeMounts:
            - { name: config, mountPath: /etc/jobs, readOnly: true }
          resources:
            requests: { memory: "512Mi", cpu: "500m" }
            limits: { memory: "2Gi", cpu: "2000m" }
      volumes:
        - name: config
          configMap: { name: jobs-config }
```

A worker that has lost its database is still a healthy process — the
platform driver opens a new connection for its next statement, and it claims
again at its next poll. Do not attach a liveness probe that restarts it
for that; restarting only abandons its in-flight jobs to the monitor. If
you want a fleet-level probe, run `hyper jobs doctor` from a CronJob and
alert on its exit code.

## Exposure and access

The web admin, its API and `/metrics` are the service front's
(`services/pyjobby/app.py`, on the registry's port under `hyper service run`). `/metrics`
is a machine's route, behind the platform's scrape token
([Metrics](#metrics)); the rest is behind the platform's sign-in: platform
accounts, sessions, and two RBAC roles —
`jobs_viewer` reads, `jobs_operator` also cancels, retries, deletes,
pauses and creates schedules
([ADMIN_TOOLS.md](ADMIN_TOOLS.md#the-web-admin-on-the-service-front)). A
schedule names a class every worker imports, so the operator role is as
privileged as the workers: grant it as you would shell access to them. Every
action is CSRF-checked (the web stack's double-submit token), so a page the
operator is reading cannot submit one in their name. The live dashboard's
WebSocket (`/ws`) is admitted by the same session before the handshake, and
its writes take the operator role too.

The front runs each admin request in a transaction with a 30-second
`statement_timeout`: an admin query that cannot answer in that time must not
hold one of the pool's connections.

**Scripts present a platform API key** instead of a session: the operator
mints one for an account with `hyper jobs keys mint --user NAME [--scopes
jobs.view,jobs.operate] [--expires-in-seconds N]` (printed once; `keys list`,
`keys revoke`), or the account mints its own, signed in, at `POST /api/keys`
(listed at `GET /api/keys`, revoked at `DELETE /api/keys/{id}`); a deploy
script sends it as
`Authorization: Bearer <key>` or `X-API-Key: <key>` to `/api/*`, the job
classes' endpoints and the feed's upgrade. The key acts as its owner — a
viewer's key reads, an operator's key acts — narrowed by its scopes, and a
request whose one credential is the key is not CSRF-checked. A forged,
revoked or expired key is the 401 by name; a key never travels in a query
string ([ADMIN_TOOLS.md](ADMIN_TOOLS.md#scripting-the-api-with-a-key)). The
keys live in `jorb_api_key` beside the accounts (`hyper setup` builds it),
signed from `API_KEY_SECRETS`, else `SECRET_KEY`.

**Job classes' own endpoints.** A job class that overrides `web()` is served
at `/jobs/web/<job_name>` by the front and `hyper jobs web` (a class the
`[worker] jobs` packages register when they are imported, once, as a worker
imports them at start — a URL never imports a module itself) and by any application that installs a `JobQueue` (the classes it
defines): 401 for an anonymous caller, 404 for a class nobody serves, 403
without the class's `web_permission` (the operator permission unless it names
another). This replaces the old per-worker `[web_listen]` sockets: put the
route behind your load balancer like the rest of the front.

### The web admin and the live feed as servers of their own

The front serves both halves from one process. To deploy them apart — the
admin on an internal host, the feed scaled out on its own, each with its own
unit and bind address — run one server per half, each the front's own pieces on the native server:

```bash
hyper jobs -c /etc/jobs/jobs.toml web --host 0.0.0.0 --port 8081 \
    --live-url https://feed.internal.example/
hyper jobs -c /etc/jobs/jobs.toml ws  --host 0.0.0.0 --port 8082 \
    --snapshot-interval-seconds 2
```

| Server               | Serves                                                               |
| -------------------- | -------------------------------------------------------------------- |
| `hyper jobs web`  | the pages, `/api/*`, `/api/keys`, `/metrics`, `/jobs/web/…`       |
| `hyper jobs ws`   | the dashboard at `/`, the feed at `/ws`, its counters at `/api/live` |
| both                 | `/auth/login` (the platform's sign-in), `/health`, `/ready` (database + schema), `/docs` |

Both take the group's `-c/--config` and `--database` (the jobs database;
the accounts are the platform's `DATABASE_URL`), `--host` (default
`127.0.0.1`), `--port` and `--priority-ceiling`; `web` takes `--live-url` (where the
pages' Live link goes; none by default) and `ws` takes `--snapshot-interval-seconds`
(over the file's `snapshot_interval_seconds`). A bad flag or config is exit 2 before
anything binds. Sessions are signed from `SESSION_SIGNING_KEYS` (else
`SECRET_KEY`), so give both servers — and the front, if it also runs — the
same secrets and cookie domain and one sign-in serves all of them; keys work on
both as they do on the front. Each is a unit of its own under systemd
(`ExecStart=… hyper jobs web …`) behind its own proxy location.

For the database, give the platform a role that can write every `jorb*`
table. It needs `DELETE` — retention is a delete — and it needs to create
the schema on first deploy. Do not narrow it to `SELECT, INSERT, UPDATE`
on `jorb` alone; the platform owns every table the job engine's models
declare, and the monitor deletes from most of them. They are
`hyperdjango.jobs.schema.TABLES`, in the order `hyper setup` creates them --
every `jorb*` table, and the platform's deadline ledger `hyper_deadlines`,
which a DAG's SLAs and run timeout schedule on:

<!-- BEGIN generated jobs schema tables -->
<!-- regenerate: uv run python scripts/gen_jobs_doc_references.py --write -->

- `jorb_dag_definition`
- `jorb_backfill`
- `jorb_dag`
- `jorb_sla_miss`
- `jorb_asset`
- `jorb_asset_dependency`
- `jorb_asset_event`
- `jorb_asset_event_input`
- `jorb_asset_latest`
- `jorb_asset_partition`
- `jorb_asset_check`
- `jorb_asset_check_result`
- `jorb_automation_cursor`
- `jorb_automation_decision`
- `jorb_asset_freshness_miss`
- `jorb`
- `jorb_tag`
- `jorb_queue`
- `jorb_circuit`
- `jorb_circuit_failure`
- `jorb_worker`
- `jorb_step`
- `jorb_node_asset_value`
- `jorb_event`
- `jorb_mailbox`
- `jorb_stream`
- `jorb_history`
- `jorb_log`
- `jorb_stored_result`
- `jorb_schedule`
- `jorb_schedule_log`
- `jorb_dependency`
- `hyper_deadlines`

<!-- END generated jobs schema tables -->

## Metrics

Scrape the front's `GET /metrics` (or `hyper jobs web`'s). It is gated by
the platform's scrape token, not by a session or a role: set
`TELEMETRY_SCRAPE_TOKEN` on the server and have the scraper present it as
`Authorization: Scrape <token>` (Prometheus: `authorization: { type: Scrape,
credentials_file: ... }`); any other request is the unified `404`, and with
no token configured the route is served only with `DEBUG` on. `hyper doctor`
presents the same token when it reads a scrape. It is the platform's `PrometheusSink` handler and
serves the platform's Prometheus exposition (`text/plain; version=0.0.4`): the
telemetry registry's own `hyperdjango_*` series, then every `hyperdjango_jobs_*` series
([ADMIN_TOOLS.md](ADMIN_TOOLS.md#the-web-admin-on-the-service-front) lists
them). The engine's series are the platform's scrape-time collectors, defined
in `hyperdjango.jobs.metrics` and bound to the process's `Database` by one call,
`register_jobs_collectors(database, liveness_grace_seconds=...)`, which the
front's startup makes with the configured grace — any process that serves the
platform's `/metrics` makes the same call.

Each collector is one group of statements, run in one transaction whose
`statement_timeout` is the collector's timeout, and evaluated at most once
per ttl however many scrapers ask (concurrent scrapes share one
evaluation):

Every series is named in full (each begins `hyperdjango_jobs_`):

| Collector             | Series                                                                                                          | ttl  | timeout |
| --------------------- | --------------------------------------------------------------------------------------------------------------- | ---- | ------- |
| `hyperdjango_jobs_live_work`   | `hyperdjango_jobs_by_state`, `hyperdjango_jobs_backlog_depth`, `hyperdjango_jobs_backlog_oldest_age_seconds`, `hyperdjango_jobs_inflight`, `hyperdjango_jobs_stuck`, `hyperdjango_jobs_inflight_oldest_age_seconds` | 5 s  | 5 s     |
| `hyperdjango_jobs_window`      | `hyperdjango_jobs_terminal_recent`, `hyperdjango_jobs_started_recent`, `hyperdjango_jobs_duration_seconds` (300 s window; rates are `rate()` of `hyperdjango_jobs_attempts_total{outcome}` and `hyperdjango_jobs_enqueued_total`) | 10 s | 10 s    |
| `hyperdjango_jobs_fleet`       | `hyperdjango_jobs_enqueued_total`, `hyperdjango_jobs_queue_paused`, `hyperdjango_jobs_workers_live`, `hyperdjango_jobs_workers_not_claiming`, `hyperdjango_jobs_worker_job_threads_abandoned_max`, `hyperdjango_jobs_notify_queue_usage_ratio`, `hyperdjango_jobs_circuits_open`, `hyperdjango_jobs_circuit_probes_total` | 5 s  | 5 s     |
| `hyperdjango_jobs_unclaimable` | `hyperdjango_jobs_unclaimable`                                                                                  | 15 s | 10 s    |
| `hyperdjango_jobs_footprint`   | `hyperdjango_jobs_table_total_bytes`, `hyperdjango_jobs_table_bytes`, `hyperdjango_jobs_table_index_bytes`, `hyperdjango_jobs_table_live_tuples`, `hyperdjango_jobs_table_dead_tuples`, `hyperdjango_jobs_table_dead_tuple_ratio` | 60 s | 10 s    |

Beside them, each worker, monitor and housekeeping thread counts what it
does in process — claims (`hyperdjango_jobs_claimed_total{how}`), attempt
outcomes, superseded attempts, sweep and pass failures, schedule firing
failures and skips, disabled schedules, fleet worker deaths and restarts,
owner refusals and admission timeouts, hook errors — on the `/metrics` of
the process that does it (a `hyper jobs worker` with telemetry on, or the
application whose queue runs it). [ADMIN_TOOLS.md](ADMIN_TOOLS.md#the-web-admin-on-the-service-front)
lists every series; the alert rules that watch them are
`services/pyjobby/alerts/jobs.rules.yml`
([OPERATIONS.md § Alerting](OPERATIONS.md#alerting-on-the-job-engine)).

Every statement is answered from an index or the catalog
(`pyjobby_tests/test_metrics_scrape_cost.py` plans them), so a scrape's cost
follows the work in flight, never the size of the job table. A collector
that fails or outlasts its timeout contributes **no** series to that scrape
— a stale value served as current would mislead an alert — while the other
groups and the registry's series are still served; with telemetry enabled
the failure is counted in
`hyperdjango_telemetry_collector_errors_total{collector, reason}`, and it is
not cached, so the next scrape asks again. A 15-second scrape interval sees
every group fresh except the footprint.

```yaml
scrape_configs:
  - job_name: jobs
    scrape_interval: 15s
    static_configs:
      - targets: ["127.0.0.1:<port>"]  # the front's: `uv run hyper service info pyjobby`
```

## Backup and restore

`pg_dump` the whole database. There is nothing outside PostgreSQL to back
up, and nothing that has to be quiesced first: every state transition is a
single committed transaction, and a restored snapshot is a consistent
platform state.

```bash
pg_dump -Fc -d "$DATABASE_URL" -f jobs-$(date +%Y%m%d-%H%M%S).dump
```

Do not write your own archive-and-delete job. Retention already deletes on
a schedule, in retention order, through the index built for it, in bounded
batches that cannot starve recovery. A hand-rolled `DELETE ... WHERE
updated_at < ...` competes with it, misses the tables that hang off `jorb`,
and can delete a terminal job that a `waiting` job still depends on.

To restore: stop the workers, `pg_restore`, run `hyper jobs db setup` (it
is a no-op if the dump was current), then `hyper jobs doctor` before starting
anything.

## Verifying a deployment

In order, on the target database:

```bash
hyper jobs db status         # exits 1 unless the schema is as the models declare it
hyper jobs doctor            # exits 1 on any FAIL
hyper jobs bench plans             # exits non-zero if any hot query lost its index
```

`hyper jobs doctor` is the platform doctor's `jobs` category with
`hyper jobs`'s `-c/--config` and `--database`; on a host that runs the
platform's `hyper` command the same check is

```bash
hyper doctor --category jobs --ci   # exits 1 on any FAIL
```

with no `--database`: like every jobs surface it asks the jobs database
([Which database](#which-database)), where `--database "$DATABASE_URL"`
would ask the application's — the wrong one when the jobs database is apart.

and `--json` gives a deploy pipeline the platform's JSON report (each check's
`name`, `status`, `message`, `detail` and `hint`) to archive or assert on.

Then start one worker and run the real end-to-end path — `hyper jobs bench e2e`
launches actual `hyper jobs worker` processes against actual jobs, in its own uniquely
named queue that it deletes afterwards:

```console
$ hyper jobs bench e2e --jobs 30000 -w 4 --repeat 1 --no-warmup --timeout-seconds 300
metric                             value
---------------------------------------------------------------------
workers                            4
jobs per run                       30,000
finished jobs/s                    2,462.65
spread                             0%
headroom vs 278/s                  8.86x
enqueue->finished p50/p95/p99/max  6.922 / 12.496 / 12.960 / 13.077 s
claim->finished p50/p95/p99/max    0.001 / 0.001 / 0.002 / 0.022 s
drained within timeout             yes
```

Those two latency rows are the ones to read: `claim->finished` is what the
platform costs, `enqueue->finished` is queue wait on top of it, and the gap
between them is capacity. Run this against a database that is otherwise
idle — the command refuses by default if more than 1000 jobs are already
there, because their contention would be measured as yours.

`hyper jobs bench plans` belongs in CI. It is the only check here that catches a
problem before it reaches production.

## Capacity

Sizing, throughput ceilings, what breaks first, and the pre-flight
checklist for running at rate are all in [SCALE.md](SCALE.md). The short
version: the wall is plans, not volume, and the three things worth alerting
on are `hyperdjango_jobs_notify_queue_usage_ratio`, backlog **age**
(`hyperdjango_jobs_backlog_oldest_age_seconds`, not depth), and completions
(`sum(rate(hyperdjango_jobs_attempts_total{outcome=~"finished|dead_lettered|cancelled|skipped"}[5m]))`)
against arrivals (`sum(rate(hyperdjango_jobs_enqueued_total[5m]))`).
