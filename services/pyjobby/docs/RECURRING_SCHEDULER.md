# Jobs: the recurring scheduler

Cron schedules that live in the database instead of a crontab: a row per
schedule, with execution history, statistics, an enable/disable switch, and
the safety limits that stop a slow job turning a schedule into a runaway.

A schedule does not _run_ anything. It creates an ordinary job at the right
instant; a worker runs it like any other. Everything in
[writing-jobs.md](writing-jobs.md) applies unchanged to a scheduled job.

**Two things here are subtle enough to be worth reading before you write a
schedule**: the [cron column layout](#cron-expressions) (the sixth field is
seconds _at the end_, not the Quartz seconds-first layout) and
[what happens at a DST transition](#daylight-saving-time). Both are pinned by
`pyjobby_tests/test_cron_semantics.py`; the scheduler's failure handling is pinned by
`pyjobby_tests/test_scheduler_correctness.py`.

## The moving parts

| Piece                   | Where                                 | What it does                                                                                                      |
| ----------------------- | ------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `jorb_schedule`         | `hyperdjango/jobs/models.py (Schedule)` | one row per schedule: the job to create, the cron expression, the safety limits, the next fire time, the counters |
| `jorb_schedule_log`     | same                                  | one row per firing: result, skip reason, created job, duration, queue depth, jitter applied                       |
| `hyperdjango/jobs/cron.py`       | —                                     | all cron and timezone evaluation. Owns the column layout and the DST rules so no caller can get them half right   |
| `Scheduler`       | `hyperdjango/jobs/scheduler.py`                | the poll loop: find due schedules, apply the safety checks, create the job, advance `next_run_at`                    |
| `ScheduleSafetyManager` | same                                  | concurrency, backpressure, `disable_after_failures`, jitter                                                       |
| `ScheduleManager`       | same                                  | create, next-run arithmetic, the bookkeeping updates                                                              |
| `AdminAPI.*_schedule`   | `hyperdjango/jobs/admin_api.py`                | the management API the CLI and the web interface both use                                                         |

## Running it

Two things fire schedules, and either is enough:

- **an application's queue** — every process that installs a `JobQueue`
  (or runs an `EmbeddedWorkers`) runs a scheduler pass every 5 s on its
  housekeeping thread (`scheduler_interval_seconds=`; `None` turns it off),
  one thread per database however many queues share it;
- **a scheduler process**, for a deployment whose workers are all
  `hyper jobs worker` processes:

```bash
hyper jobs scheduler --config ./jobs.toml          # a pass every 5 s, as the embedded scheduler
hyper jobs scheduler --config ./jobs.toml --scheduler-interval-seconds 15
```

Any number of either may run at once: each firing is one transaction under
the schedule's row lock. With neither on the database, nothing fires, and the
doctor's `jobs/housekeeping` says so.

The scheduler process connects to the jobs database — `--database`, else the
`JOB_ENGINE_DATABASE_URL` setting, else the platform's
([deployment-guide.md § Which database](deployment-guide.md#which-database)).
The config file is optional and read only for
`priority_ceiling` (which `--priority-ceiling` overrides) and the database's
connection parameters (`[db_params]`); a file that does not load is refused by name. It is a separate process from
the workers — the scheduler creates jobs, it does not execute them, so you
still need workers (`hyper jobs worker`, or an application's queue) on the
schedule's queue.

**Run more than one for redundancy.** Each firing is done inside a
transaction that re-locks the schedule row `FOR UPDATE SKIP LOCKED`, and the
created job carries a pending key of `schedule:<id>:<scheduled_at>`, so a
second instance is a no-op rather than a duplicate.

`SIGTERM` and `SIGINT` cut the poll sleep short rather than waiting out the
interval, so a 60-second poll does not mean a 60-second shutdown.

## Creating a schedule

### In code: `JobQueue.schedule`

An application declares the schedules it owns beside the queue that runs
them, and they are written to `jorb_schedule` when the queue's workers start:

```python
from datetime import UTC, datetime

from hyperdjango.jobs.queue import JobQueue

reports = JobQueue(app.db, name="reports")
reports.schedule(
    DailyRevenueReport,
    cron="0 2 * * *",
    timezone="America/New_York",
    kwargs={"region": "emea"},
    name="daily-revenue",
)
reports.schedule(
    Rebalance, every_seconds=7 * 3600, anchor=datetime(2026, 1, 1, 2, tzinfo=UTC)
)
reports.install(app)
```

**Reconciled on every start, by name.** When the workers start
(`install(app)`'s startup, or `await reports.sync_schedules()`), each
declaration is created if absent, brought to the declaration if the code
changed it (job, arguments, tenant, queue, timing, safety knobs), and left
alone if it matches. Replicas booting together are safe: each name's
read-compare-write runs under a lock on the name. The code owns only what
it declares: a schedule an operator added with `schedules add` is never
touched, and whether a declared schedule is **enabled** is operational
state — an operator's disable, or the engine's `disable_after_failures` — so a
start never re-enables one. Removing a declaration does not delete its row;
`hyper jobs schedules delete NAME` does. Name a schedule (`name=`) when its
identity should outlive a rename of the code; the default is the job's path
and its timing. `queue.declared` lists what the code declared, and
`await queue.fire_schedule(name)` fires one now and returns its job id (how
a test drives one). The rest of the declaration API is in
[docs/jobs.md § Recurring work](../../../docs/jobs.md#recurring-work).

### CLI

```bash
hyper jobs schedules add daily-revenue \
    myapp.reports.DailyRevenueReport \
    "0 2 * * *" \
    --timezone America/New_York \
    --queue reports \
    --kwargs '{"region": "emea"}' \
    --max-active-runs 1 \
    --disable-after-failures 3 \
    --description "Daily revenue report at 2am Eastern"

hyper jobs schedules list
hyper jobs schedules show daily-revenue
hyper jobs schedules disable daily-revenue
hyper jobs schedules enable daily-revenue           # also resets the failure streak
hyper jobs schedules run daily-revenue              # fired now; prints the job that runs it
hyper jobs schedules history daily-revenue --result failed
hyper jobs schedules stats
hyper jobs schedules delete daily-revenue --yes     # asks without -y/--yes
```

Every command that names a schedule takes its name — the one identity a
schedule has on every surface. The job is the class's dotted path
(`myapp.reports.DailyRevenueReport`): `schedules add` runs in a process that
has not loaded the application's job classes, so a name a class declared
with `@job(name=...)` is accepted only where that class is loaded — a
`JobQueue.schedule` in the application, or `AdminAPI.create_schedule` in a
process that imported it. A bare name no loaded class declares is refused
by name, like any misshapen job name. `--priority`,
`--priority-ceiling`, `--capability`, `--jitter-seconds`, `--backpressure-threshold`,
`--backfill-limit`, `--disabled` (create it switched off), `--tenant-id` /
`--tenant-kind` (the tenant every fired job runs inside) and `--params` (a
`--dag` target's run params; `--kwargs` are a job's) are the remaining `add`
options, and `list`, `show`, `history` and `stats` all take `--json`;
`hyper jobs schedules --help` is authoritative.

`--args '[2026, "emea"]'` gives a job's arguments by POSITION, as
`JobQueue.schedule(args=)` does: each value is bound to the task's parameter
at its position and stored by name beside `--kwargs` (a scheduled job is
called `task(**kwargs)`). A position means nothing without the task's
signature, so `--args` resolves the class exactly as a worker resolves the
row's job name — through the deployment's `[worker] jobs` packages (and
`sys_path`) in the config file. A deployment that declares none there (its
workers' `--jobs` are their own command line's) is refused by name, exit 2:
give the arguments by name with `--kwargs`. Values that do not fit (too
many, a `*args` or positional-only parameter, one given twice) are refused
the same way. The front's schedule form takes `kwargs` / `params` as a JSON
object in a textarea.

`--priority` is refused above the deployment's worker priority ceiling — a
schedule firing into a priority no worker will claim produces a job that sits
`queued` forever — and `--priority-ceiling N` raises the ceiling this one command
checks against, exactly as it does for `hyper jobs jobs set-priority`.
`schedules delete` asks for confirmation unless given `-y/--yes`; with no
terminal to ask and no `--yes` it is refused (exit 2).

At FIRE time a schedule whose priority is above the firing scheduler's
ceiling is **skipped**, never disabled: the firing is a `skipped` row with
`skip_reason = priority_ceiling` in its history (and
`hyperdjango_jobs_schedule_skips_total{reason="priority_ceiling"}`), no job
is minted, and the schedule stays enabled. Every scheduler fires every due
schedule in the database, and one database may serve fleets with different
ceilings — an application's embedded `JobQueue` at the default 1000 beside a
`hyper jobs worker --priority-ceiling 5000` deployment — so only a scheduler
whose ceiling covers the schedule fires it. (Disabling there used to let the
embedded queue switch off the other deployment's schedule.)

### Python

```python
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.schedule_spec import ScheduleSpec

database = await db.open_database()  # the platform's database
schedule = await AdminAPI(database).create_schedule(
    ScheduleSpec(
        name="daily-revenue",
        job_name="myapp.reports.DailyRevenueReport",
        cron="0 2 * * *",
        timezone="America/New_York",
        queue="reports",
        kwargs={"region": "emea"},
        max_active_runs=1,
        disable_after_failures=3,
        description="Daily revenue report at 2am Eastern",
    ),
    created_by=SYSTEM_ACTOR,  # who: an audit.Actor (actor_of(request) on the web)
)
```

`AdminAPI` takes any platform `Database` onto the jobs database —
`hyperdjango.jobs.db.open_database()`, or the one a `JobClient` already holds
(`client.db`). The platform binds the `kwargs` dict to its JSONB column and
reads it back unchanged; `pyjobby_tests/test_examples_doc.py` pins the round
trip.

`create_schedule()` and `update_schedule()` evaluate the expression before
they write, so a malformed cron or an unknown timezone is rejected at the
point it was entered rather than silently never firing. Changing `cron`
or `timezone` through `update_schedule()` recomputes `next_run_at` with it.

An **interval** schedule is the other timing a row can carry (exactly one of
the two: the CHECK `jorb_schedule_one_timing`): `every_seconds=` any
positive number of seconds, ticking at `anchor + k * every_seconds`
(`anchor=` an aware datetime, the Unix epoch by default):

```python
await AdminAPI(database).create_schedule(
    ScheduleSpec(
        name="rebalance",
        job_name="myapp.jobs.Rebalance",
        every_seconds=7 * 3600,  # 0.5, 90, two days: any positive seconds
        anchor=datetime(2026, 1, 1, 2, tzinfo=UTC),
        tenant=TenantRef(41, kind=TenantKind.ORGANIZATION),  # the fired jobs' tenant
    ),
    created_by=SYSTEM_ACTOR,
)
```

The ticks are a function of the row, so every scheduler names the same
instants and fires each once. `update_schedule(name, every_seconds=...)`
turns a cron schedule into an interval one (and `cron=` back), clearing
the other form and recomputing `next_run_at`. From the CLI:
`hyper jobs schedules add NAME JOB --every-seconds SECONDS [--anchor ISO]`.
Second precision on the calendar is a sixth cron field (seconds, at the
end): `"0 2 * * * 30"` is 02:00:30. A scheduler loop wakes for the earliest
next tick when it comes before its poll interval (`NEXT_TICK_SQL`, a 50 ms
floor), so sub-minute schedules fire on their ticks.

The other methods: `list_schedules(enabled=..., queue=...)`,
`get_schedule(name)`, `enable_schedule(name)`, `disable_schedule(name)`,
`run_schedule_now(name)` (fires it now, under the scheduler's row lock: `{"name", "job_id"}`), `delete_schedule(name)`,
`get_schedule_history(name, limit=, result_filter=)`, `get_schedule_stats()`.
A schedule's NAME is its identity on every surface — these methods, the CLI's
`hyper jobs schedules` verbs and the web admin's `/api/schedules/{name}`
routes; the numeric id is internal (what its log rows and fired jobs point
at).

### Web

`/schedules` on the service front (the URL `hyper service run pyjobby` prints, signed
in; creating, enabling, disabling and deleting take the operator role) lists
every schedule with its
statistics, creates new ones from a form, and enables, disables or deletes
with one click. It refreshes every 10 seconds.

### A schedule that starts a DAG run

A schedule's target is a job **or** a declared DAG (`@dag`), never both
(`jorb_schedule_one_target`): `queue.schedule(nightly, cron="0 2 * * *",
params={"full": False})` in code, `hyper jobs schedules add NAME DAG CRON
--dag --params '{"full": false}'` from the CLI,
`create_schedule(ScheduleSpec(name=, dag_name=, params=, ...), created_by=)`
in Python.
Each tick starts one run of the DAG: its logical instant is the tick, its
data interval runs from the previous tick to the tick, and its params are
the schedule's `params` -- the name every way of starting a run uses
(`trigger_dag(params=)`, a backfill, `dags trigger --params`); a job
schedule's arguments are its `kwargs`, and each refuses the other. A tick fired by several schedulers is still one
run (a DAG has one run per logical instant), recorded as a `duplicate` skip
by the others; `max_active_runs` counts the schedule's live runs (queued or
running); a failed run counts toward `disable_after_failures` as a
dead-lettered job does. The firing's log row names the run (`dag_id`).
A job the scheduler fires reads its own tick the same way: `self.run.logical_at`
is the tick and `self.run.interval_start` the previous one. Backfilling a
range of a DAG schedule's ticks is [DAGS.md § Backfills](DAGS.md#backfills);
`backfill_limit` below stays the only catch-up after an outage.

## Cron expressions

The engine delegates parsing and next-fire arithmetic to
[croniter](https://github.com/kiorky/croniter), through `hyperdjango/jobs/cron.py`.
That makes croniter's exact behavior part of the platform's contract, so it
is pinned against real datetimes in `pyjobby_tests/test_cron_semantics.py` rather than
assumed from documentation.

**The column layout is croniter's default, and it is not Quartz:**

```
 ┌───────────── minute        (0-59)
 │ ┌─────────── hour          (0-23)
 │ │ ┌───────── day of month  (1-31)
 │ │ │ ┌─────── month         (1-12)
 │ │ │ │ ┌───── day of week   (0-7; 0 and 7 are Sunday)
 │ │ │ │ │ ┌─── seconds       (0-59)   OPTIONAL, and at the END
 │ │ │ │ │ │ ┌─ year                   OPTIONAL
 │ │ │ │ │ │ │
 * * * * * * *
```

> **The sixth field is seconds at the END.** Quartz and Spring put seconds
> _first_, so the same six numbers mean different times under the two
> conventions. `0 2 * * * 30` here is **02:00:30 daily**, not "every 2am
> minute, 30 seconds in". If you are porting expressions from a Quartz-based
> scheduler, re-read every six-column one.

Five columns is the ordinary form and the one to prefer.

```bash
"0 2 * * *"        # 02:00 every day
"0 */6 * * *"      # every 6 hours
"0 0 * * 0"        # Sunday at midnight
"*/15 * * * *"     # every 15 minutes
"0 9-17 * * 1-5"   # hourly, 09:00-17:00, Mon-Fri
"0 0 1 * *"        # first of the month
"0 2 * * * 30"     # 02:00:30 every day  (6 columns: seconds LAST)
"0 2 * * * 0 2028" # 02:00:00, only in 2028 (7 columns: + year)
```

The next fire time is always **strictly after** the instant it is computed
from, so a schedule that has just fired cannot select itself again.

## Timezones

`timezone` is an IANA name resolved with the standard library's `zoneinfo`;
the default is `UTC`. The computed `next_run_at` is timezone-aware and carries
the schedule's own zone, so the `timestamptz` column records the intended
instant.

```
UTC · America/New_York · America/Los_Angeles · Europe/London · Asia/Tokyo
```

**UTC has no transitions**, which makes it the right choice for anything that
means "every 24 hours" rather than "at this time on the clock". Everything in
the next section applies only to zones that observe daylight saving.

## Daylight saving time

Two days a year, "02:00 daily" is ambiguous or impossible, and the
right answer depends on what the schedule _means_. The engine distinguishes the
two cases by the **hour field**: an expression that enumerates hours is
anchored to the wall clock, and one with a wildcard or a step is an interval.
That is the rule vixie cron settled on, for the same reason.

```python
is_wall_clock_anchored("30 1 * * *")  # True  — a named hour
is_wall_clock_anchored("0 2,14 * * *")  # True  — several named hours
is_wall_clock_anchored("0 * * * *")  # False — every hour
is_wall_clock_anchored("*/15 * * * *")  # False — every 15 minutes
is_wall_clock_anchored("0 */2 * * *")  # False — every 2 hours
```

### Falling back: the hour that happens twice

On 2027-11-07 `America/New_York` repeats 01:00–02:00. 01:30 occurs twice —
once at UTC-4, once at UTC-5 — and croniter yields both, because as a
wall-clock expression both really are matches.

- **A wall-clock-anchored schedule fires ONCE.** `30 1 * * *` means "once a
  day, at half past one". Firing on both passes would run a daily job twice
  and duplicate every side effect it has: a second invoice, a second email, a
  second charge. `next_cron_run()` skips the pass marked `fold=1` — the
  replay of a wall-clock time the schedule has already fired at — and the
  schedule resumes normally the next day.
- **An interval schedule fires on BOTH passes.** `0 * * * *` means every hour
  of _real_ time. Skipping one would leave a two-hour gap, which is the
  opposite mistake. Measured in UTC, the cadence through the transition is
  exactly 3600 seconds per step.

A trap worth knowing while debugging one of these: subtracting two datetimes
that share a `tzinfo` is naive arithmetic — Python ignores `fold` — so the
two 01:30s appear to be zero seconds apart. Convert to UTC before measuring
elapsed time across a transition.

### Springing forward: the hour that does not happen

On 2027-03-14 `America/New_York` jumps 02:00 → 03:00, so 02:30 does not
exist. A schedule of `30 2 * * *` is **not skipped**: it fires at 03:00, the
instant the clock lands on, and returns to 02:30 the following day. A daily
job silently not running is worse than one running half an hour late.

## Safety features

All four are per-schedule columns with defaults, and all four are checked in
this order before a job is created.

### 1. Disable after failures — `disable_after_failures` (default 5)

Two kinds of failure in a row are counted, each against the threshold:

- **firings that failed** (`consecutive_failures`): the enqueue raised; a
  firing that enqueues resets it;
- **the schedule's jobs dead-lettering** (`consecutive_job_failures`):
  counted as each job the schedule made ends dead-lettered, by the
  `jorb_schedule_job_outcome` trigger (so the worker, the monitor's timeout
  and lost-worker sweeps and an operator are all counted alike); one that
  finishes resets it, a cancelled one is neither.

On reaching the threshold — either count — the next firing **disables** the
schedule, writes why into `disabled_reason`, and it stays disabled until
someone re-enables it, which resets both counters and clears the reason. A
schedule whose jobs always crash stops instead of filling the dead letters
on a timer. `hyper jobs doctor`'s `schedules` check names every schedule the
engine disabled, with its reason (an operator's own pause has none and is
not reported); `hyperdjango_jobs_schedules_disabled_total` counts them.

```bash
hyper jobs schedules show flaky-job      # Job Dead Letters: 5 in a row, Enabled: No
hyper jobs schedules enable flaky-job    # after fixing the cause
```

Suggested values: 3–5 for critical schedules that should fail fast; 10–20 for
ordinary ones; higher when occasional failures are expected.

### 2. Max active runs — `max_active_runs` (default 1)

Counts this schedule's jobs still in `queued`, `claimed`, `running` or
`waiting`. At the limit, the firing is **skipped** and recorded as such.

This is the guard against a schedule outrunning its job: an hourly job that
takes 90 minutes would otherwise accumulate one more copy every hour, forever.

Use `1` for anything that must not overlap (backups, migrations, anything
writing the same rows), 3–5 for jobs that may overlap but not unboundedly,
higher for fast stateless ones.

### 3. Backpressure — `backpressure_threshold` (default 1000, `None` disables)

Counts `queued`, `claimed` and `running` rows in the schedule's **queue** —
not just this schedule's jobs, and _not_ `waiting` ones, which are blocked on
a dependency rather than competing for a worker. Over the threshold, the
firing is skipped: adding work to an overloaded queue makes the overload
worse, and a skipped run of a non-critical schedule is cheap.

100–500 catches overload early on a queue that should stay shallow;
1000–5000 suits an ordinary queue; `None` for a schedule that must always
fire.

### 4. Jitter — `jitter_seconds` (default 0)

A random 0..N second offset that is **added to the created job's
`run_at`** — the scheduler does not sleep. That distinction matters: a
scheduler that slept would stall every schedule queued behind the jittery one,
and one slow schedule would delay the whole install.

Use 0 for time-critical schedules, 60–300 to spread a thundering herd of jobs
that all want the same external API at the top of the hour, 600–1800 for
background work with flexible timing.

### 5. Pending keys — automatic

Every created job carries `pending_key = schedule:<id>:<scheduled_at>`,
which is unique across queued rows. Two scheduler instances firing the same
schedule at the same instant produce one job; the loser records a `duplicate`
skip. Nothing to configure.

The window this narrows is not zero, and it is worth knowing its exact shape:
a `pending_key` is unique across **queued** rows, so it stops a second job
only while the first is still queued. Two instances whose passes overlap
mid-flight, or one instance retrying a tick inside a single poll interval,
can therefore fire the same tick twice if a worker claimed the first job in
between — the key re-armed at that claim, and the second enqueue is a
legitimately new job as far as the index is concerned. It is a small window
and it is **recorded**: both fires appear in `jorb_schedule_log` against the
same `scheduled_at`, so `schedules history` shows it rather than hiding it.
Work that must not run twice regardless should be idempotent, or should carry
its own `idempotency_key` (which has no state predicate and holds for the life of
the row).

The created job also carries `schedule_id` — a **column** on `jorb`, not an
`admin_data` key — plus `admin_data.schedule_name` and
`admin_data.scheduled_at`. `schedule_id` is how the concurrency check finds
its own jobs and how a job identifies the schedule that made it
(`self.job["schedule_id"]`, a `bigint`, `None` for a job nobody scheduled).

It is a column because it is the one thing about a scheduled job that anything
_queries by_, and while it lived in the `admin_data` blob no index could serve
that query — see [Performance](#performance). The `admin_data` copy is **gone**
rather than kept alongside: two copies of one fact disagree eventually.
There is nothing to backfill: `jorb.schedule_id` is a column of the **Job
model** (`hyperdjango/jobs/models.py`), so `hyper jobs db setup` installs it
with the rest of the schema on any database this release creates, and no
release that wrote the `admin_data` key has ever shipped.

## Missed fires after an outage — `backfill_limit` (default 0)

A scheduler that was not running at 02:00 did not fire the 02:00 tick, and
when it comes back the tick is in the past. What happens to it is a
per-schedule choice, and the default is to let it go.

```bash
hyper jobs schedules add hourly-rollup myapp.Rollup "0 * * * *" --backfill-limit 3
hyper jobs schedules show hourly-rollup      # Missed-Tick Backfill: 3 most recent missed tick(s)
```

- **`0` (the default) never backfills.** The missed ticks are skipped and
  `next_run_at` advances from now. This is what most schedules want: nobody needs
  last Tuesday's report, and a schedule that means "keep this fresh" is served
  by the next ordinary fire.
- **`N > 0` fires the `N` most RECENT missed ticks**, plus the tick the
  schedule was actually due for, and records the rest. The freshest ticks, not
  the oldest, because the value of a late fire decays — an hourly rollup that
  was down for nine hours wants the last three hours, not the three hours from
  nine hours ago.

The single integer is both the opt-in and the bound, deliberately. **There is
no way to ask for "all of them."** A day-long outage of a minutely schedule
is 1,440 missed ticks, and firing them all lands 1,440 jobs at once on a queue
that is, by construction, already behind — the moment a queue can least afford
it. `backfill_limit` is a hard ceiling of `N + 1` enqueues per recovery
however long the outage lasted.

**What was dropped is recorded**, as ONE `skipped` row with
`skip_reason = 'backfill_limit'`, whose `error_message` carries the count and
the window it covers:

```console
$ hyper jobs schedules history hourly-rollup --result skipped --json
[{"result": "skipped", "skip_reason": "backfill_limit",
  "scheduled_at": "2026-07-29T01:00:00+00:00",
  "error_message": "7 older missed tick(s) not backfilled (backfill_limit=3): 2026-07-29T01:00:00+00:00 .. 2026-07-29T07:00:00+00:00"}]
```

One row and not one per dropped tick: a per-second schedule down for a day
misses 86,400 of them, and describing an outage must not become its own denial
of service. The scheduler logs the same sentence at `WARNING`. It is there so
that a bound set too low is _visible_ — silence about the dropped work is how
unbounded backfill hides in the implementations that offer it.

The rest follows from backfilled fires going through the ordinary fire path:

- **`max_active_runs` and `backpressure_threshold` apply unchanged.** A
  recovery burst is not a way around the safety limits — otherwise
  `max_active_runs 1` could be defeated by stopping the scheduler and
  starting it again. A backfilled tick the limits refuse is recorded as the
  skip it is, with its own reason.

  **They BIND, and at the defaults they bind completely — size them together.**
  The rule is `max_active_runs >= backfill_limit + 1`; the `+1` is the
  currently-due tick, which fires before the backfill runs and is still in
  flight while it does. `max_active_runs` defaults to **1**, so a schedule
  created with `--backfill-limit 3` and nothing else fires the due tick,
  finds its one slot taken, and records all three backfilled ticks as
  `max_active_runs` skips — the feature is switched on and inert. `hyper jobs
schedules add` prints a warning to stderr naming both numbers when they are
  set this way; it does not refuse, because "catch up on what fits" is a
  legitimate request.

  **Fires go newest-first**, which is what makes a partial recovery useful: the
  cap is spent on the freshest ticks and the ticks it costs you are the oldest.
  That is the same principle that collects only the newest `N` in the first
  place — the value of a late fire decays.

- **`disable_after_failures` counts a backfilled enqueue failure** like any other.
- **Two schedulers recovering at once converge.** Each backfilled tick carries
  the same per-tick `pending_key` an on-time fire carries, so the loser
  records a `duplicate` skip rather than writing a second job.
- **Jitter is NOT applied.** Jitter spreads a thundering herd of _on-time_
  fires across a window; a backfilled tick is already late, so delaying it
  further costs the operator the only thing they wanted.
- **A backfilled fire logs its SCHEDULED time.** `fired_at` far ahead of
  `scheduled_at` is the marker that a fire was a catch-up — rewriting
  `scheduled_at` to the moment it really ran would erase the outage from the
  history. The created job's `run_at` is its tick, so it is claimable
  immediately.

DST is handled by the same rule the firing path uses, because it is the same
code: the window is walked with `hyperdjango/jobs/cron.py`'s one fire series, so a
backfill cannot enqueue an instant an on-time fire would have skipped. See
[Daylight saving time](#daylight-saving-time).

Cost: one croniter step per missed tick, once per recovery. That is the price
of an exact dropped count, and it is nothing next to the cost the bound
removes — enqueueing those ticks.

`--backfill-limit` is an `add` option; there is no `schedules update` verb, so
change it on an existing schedule with
`AdminAPI.update_schedule(name, backfill_limit=N)` (or the web form, on a new
schedule). `hyper jobs schedules show` reports it.

## When a schedule cannot be evaluated

A cron expression or timezone the platform cannot evaluate — a hand-edited
row, or an expression a newer croniter no longer accepts — is a special case,
because such a schedule can never compute a new `next_run_at` and would
therefore be due forever.

The scheduler resolves the _following_ fire time **before** it fires. If that
fails, the schedule is **disabled** with the error as its `disabled_reason`,
the failure is counted once (`run_count`, `failed_count`,
`consecutive_failures`, `last_run_at`, `last_failed_at`), and a `failed` row
naming the error is written to `jorb_schedule_log`. `next_run_at` is
deliberately left alone. A firing the shared row builder refuses (an
invalid option or tenant on the row) is disabled the same way, and is
likewise counted once.

Disabling is the only outcome that both stops the spin and is visible to an
operator: leaving it enabled means re-selecting and re-failing it on every
poll, with the failing transaction rolling its own bookkeeping back, so
nothing is recorded anywhere anyone would look. `pyjobby_tests/test_scheduler_correctness.py`
pins both directions — the broken schedule disabled and counted, and a working
schedule alongside it still advancing.

## Monitoring

```bash
hyper jobs schedules stats                          # fired %, failures and next run
hyper jobs schedules history daily-revenue          # last 50 firings
hyper jobs schedules history daily-revenue --result failed
hyper jobs schedules history daily-revenue --json   # for scripting
```

`jorb_schedule_log` records, per firing: `scheduled_at` (when it was due)
and `fired_at` (when it really ran), `result`
(`fired` / `failed` / `skipped`), `skip_reason`, the `job_id` created,
`error_message`, `duration_ms`, `queue_depth_at_run`,
`concurrent_jobs_at_run` and `jitter_applied_seconds` — enough to answer "why
did this not run" without guessing. Rows cascade away with their schedule.

Log levels the scheduler uses: `INFO` for a firing, `WARNING` for a skip or a
prevented duplicate, `ERROR` for a failure or a schedule the engine disabled
(`disable_after_failures`).

### A schedule is not running

1. `hyper jobs schedules show <name>` — is it enabled? Did the engine disable
   it (`Disabled By Engine` names why: `Consecutive Failures` or `Job Dead
   Letters` at the threshold, a refused firing, an unevaluatable timing)?
   `hyper jobs doctor` lists every such schedule.
2. Is `next_run_at` in the future? Read it in the schedule's own timezone before
   concluding it is wrong; a DST transition moves it by an hour on purpose.
3. Is anything firing schedules on this database — a `hyper jobs scheduler`,
   or an application process with a `JobQueue` / `EmbeddedWorkers` whose
   housekeeping runs the scheduler? `hyper doctor --category jobs` WARNs on
   `jobs/housekeeping` when schedules are overdue and neither is running on
   the schema (each running one holds a schema-scoped advisory lock; one
   extra connection per scheduler process or housekeeping thread).
4. `hyper jobs schedules history <name>` — a run of `skipped` rows names the
   safety check that skipped them.
5. If firings succeed but nothing happens, the _jobs_ are the problem, not
   the schedule: is a worker running on that queue, and does it advertise the
   schedule's `capability`?

## Performance

Finding the due schedules is a single indexed query
(`jorb_schedule_due_idx ON (next_run_at) WHERE enabled`), so the cost of a poll
is proportional to the schedules actually due, not to the number configured.
Each firing is one short transaction, and the created job is one INSERT.

The safety checks run once per firing, and the concurrency one is why
`jorb.schedule_id` is a COLUMN with a partial index rather than an
`admin_data` key: no index can serve an expression inside a jsonb blob, so
counting that way would sequentially scan the whole job table on **every
firing** — a cost set by how many jobs the install has ever run rather than
by anything about the schedule, invisible on a young database and never
announcing itself.

`schedule_id` is now a column with a partial index over it:

```sql
CREATE INDEX jorb_schedule_id_idx ON jorb (schedule_id)
    WHERE schedule_id IS NOT NULL
      AND state IN ('queued', 'claimed', 'running', 'waiting');
```

Both halves of that predicate are load-bearing. `schedule_id IS NOT NULL` keeps
every client-enqueued job out of the index, so the hot enqueue path writes
nothing to it — measured at 27,941 vs 28,010 jobs/s across nine interleaved
`hyper jobs bench enqueue --concurrency 16 --repeat 3` pairs, which is no difference.
The live-state list is what stops the fix becoming the original problem: a
schedule accumulates jobs forever (a minutely one, ~525k a year), so an index
on `schedule_id` alone would hand the check every job the schedule had _ever_
created and make it discard the finished ones — an index scan that reads a
table's worth of rows costs a table's worth. Restricted to the live states, the
check reads only in-flight work, which `max_active_runs` itself bounds.

The catch of a partial index is that a query may use it only when its own
clauses **imply** the predicate, and PostgreSQL proves that syntactically — so
the check spells out the same state list rather than binding it as a parameter.
`pyjobby_tests/test_scale_plans.py` EXPLAINs the scheduler's own statement and fails on
a sequential scan, on a wrong access method, and on rows read and thrown away.

The backpressure check counts unfinished rows in the schedule's _queue_, which
is a different question and unaffected by any of this.

## Migrating to it

**From crontab**: you gain centralized management, the safety limits above,
execution history, and enable/disable without editing a file on a box. You
lose nothing — the cron expression is the same five columns.

**From Celery Beat**: no Redis, no separate result backend; history and
statistics are rows in the same database as the jobs. Note the [column
layout](#cron-expressions) if you are carrying over six-column expressions.

## See also

- [writing-jobs.md](writing-jobs.md) — what goes inside the scheduled job
- [EXAMPLES.md](EXAMPLES.md#9-a-recurring-report) — the whole path, end to end
- [ADMIN_TOOLS.md](ADMIN_TOOLS.md) — the rest of `hyper jobs`
- [OPERATIONS.md](OPERATIONS.md) — running the workers that execute the jobs
