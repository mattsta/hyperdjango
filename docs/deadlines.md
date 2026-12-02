# Deadlines

`hyperdjango.deadlines` is a durable ledger of instants at which something
must happen — an acknowledgement timeout, an escalation step, the end of a
snooze, a heartbeat that did not arrive — fired exactly once across every
process, whether or not the process that set it is still alive.

An in-memory timer is lost with its process and fires once per process. A
periodic scan of "every open thing whose time has passed" is an unbounded
read that races the writes it scans. A deadline is a row instead.

## Register a kind

A kind names what firing a deadline does. Its handler runs inside the fire's
transaction:

```python
from hyperdjango.deadlines import DeadlineKind, Due, register_deadline_kind


async def escalate(due: Due, db) -> None:
    # due.subject is an EntityRef("incident", 42); due.seq tells its deadlines
    # apart; due.at is the instant the sweep fired at.
    ...  # database writes here commit with the deadline's FIRED


register_deadline_kind(
    DeadlineKind(
        "pager.escalate", escalate, max_attempts=5, retry_delay=timedelta(seconds=30)
    )
)
```

Register at import, in every process that schedules or fires the kind. A
process claims only the kinds it has registered, so two applications sharing
a database never fire each other's rows; scheduling an unregistered kind is
refused (`UnknownDeadlineKind`).

Every kind has ONE runner, `DeadlineKind.runner`: `SWEEPER_RUNNER`
(`"deadline_sweeper"`, the default) is the application's `DeadlineSweeper`.
The job engine declares its own kinds (`jobs.sla`, `jobs.run_timeout`,
`jobs.asset_freshness`) to its monitor's runner (`jobs.monitor`), and the
monitor fires only those. So a process that runs a sweeper beside a job
queue's housekeeping fires each kind from one loop, and each loop's readiness,
failure count and lag describe its own rows. `registered_kinds(runner)` lists
a runner's kinds.

## Schedule and cancel

```python
from hyperdjango.audit import EntityRef
from hyperdjango.deadlines import cancel, schedule

async with db.transaction():
    ...  # the state change the deadline belongs to
    await schedule("pager.escalate", EntityRef("incident", 42), due_at, seq=1, db=db)

await cancel("pager.escalate", EntityRef("incident", 42), db=db)  # every queued seq
```

- `schedule` writes on the handle it is given, so inside the caller's
  transaction the row appears at COMMIT and is gone on ROLLBACK.
- `(kind, subject, seq)` is unique: scheduling it again is one row. The call
  answers False and leaves the row unchanged.
- `due_at` must be aware.
- A row runs inside the tenant it was scheduled under, stored as its columns
  (`tenant_kind`, `tenant_id`, `tenant_hierarchy`, `tenant_slug` —
  `hyperdjango.tenancy.TenantColumns`). `delete_tenant_deadlines(tenant)`
  removes a tenant's rows by kind AND id: an organization's id and a plain
  tenant's are different id spaces.
- `cancel` touches only queued rows. A row being fired is locked by its
  firing and is not queued to anything else.

### Re-arming a timer: `reschedule`

A subject with at most one queued deadline of a kind — a heartbeat whose miss
timer every ping pushes out, an acknowledgement timeout re-armed by a snooze —
moves it in place:

```python
from hyperdjango.deadlines import reschedule

await reschedule(
    "pager.heartbeat_miss", EntityRef("heartbeat", 7), next_due, seq=ping_no, db=db
)
```

`reschedule(kind, subject, due_at, seq=, db=)` leaves queued exactly what
`cancel` then `schedule` would — the one row, due at `due_at` under `seq` —
without writing a cancelled row per move (a timer re-armed every minute would
otherwise leave a week of them for retention). With none queued, or the one
queued being fired at that moment (skipped, never waited on, as `cancel`
skips it), the deadline is scheduled anew. `seq` must be one the subject never
used; the kind must be registered.

## Firing: `run_due` and `DeadlineSweeper`

`run_due(at=None, limit=100, runner=SWEEPER_RUNNER, db=...)` fires up to
`limit` rows of `runner`'s kinds due by `at`, oldest first. `at` defaults to the platform clock (`hyperdjango.clock.utc_now`),
never the database's `now()`, so a test that names the instant, or moves the
clock, moves the firing.

Each row is fired in one transaction:

1. The row is claimed with `SELECT … FOR UPDATE SKIP LOCKED`.
2. The handler runs in a savepoint.
3. The row is marked FIRED before COMMIT.

What that guarantees:

- **No double fire.** Two processes never fire one row.
- **Crash-safe.** A process that dies mid-fire rolls back both the effect and
  the claim, and the next sweep fires the row again.
- **Exactly-once database effects.** A handler's database writes happen exactly
  once.
- **External effects go through a job queue.** Enqueue them from the
  handler onto a `JobQueue` (docs/jobs.md), whose enqueue rides the same
  transaction. Never perform them inline.

A handler that raises has its savepoint rolled back and the attempt recorded:

- the row is due again after the kind's backoff, `retry_delay` doubled per
  attempt, at most one day;
- once `max_attempts` are spent it is DEAD_LETTERED (`dead_lettered`), with the error in `last_error`.

A retry moves the row's `due_at`; its `first_due_at` (the instant `schedule`
was given) never moves. The handler's `Due` carries both: `due.due_at` is when
this attempt was due, `due.first_due_at` when the deadline was. Measure how
late a fire was from `first_due_at`, so a retried fire is not reported as on
time. Record that measurement with `db.on_commit`, so an attempt that rolls
back records nothing.

`DeadlineSweeper(db, interval_seconds=1.0, batch=100)` is the runner, a
`hyperdjango.periodic.PeriodicPass` (its own platform thread and event loop,
the platform's readiness rule). It calls `run_due` every `interval_seconds`
seconds, and again at once while a batch came back full. `install(app)` runs it
with the application: started when the app starts (which puts it on the
shutdown path) and reported on `/ready` as `deadline_sweeper`
(`DEADLINE_SWEEPER_READINESS`) through `is_running()`. That is true from the
moment the sweeper starts while its thread is alive and a sweep COMPLETED
within `stale_after()` — at least `stale_seconds` (30 s by default) and at
least three intervals. A sweep that raises (the database restarting, a schema
error) does not count, so a sweeper whose every sweep fails goes not-ready
once that window passes, and comes back with its first good sweep:

```python
deadlines = DeadlineSweeper(app.db)
deadlines.install(app)
```

## Observability and retention

- `hyperdjango_deadlines_total{kind, outcome}`: `fired`, `retried` and `dead_lettered`
  attempts; a dead letter is also `hyperdjango_dead_letters_total{subsystem="deadlines"}`
  ([dead letters](deadletters.md)).
- `hyperdjango_deadlines_lag_seconds{runner}`: how long the oldest due row of
  the runner's kinds had waited when its last sweep began.
- `hyperdjango_deadlines_sweeps_failed_total`: sweeps that raised — nothing was
  fired by them; the sweeper logs each and tries again after its interval.
- `SweepReport` (the return of `run_due`, and `DeadlineSweeper.last_report`)
  carries the same numbers.

Fired, cancelled and dead-lettered rows are deleted by the platform [retention sweep](retention.md)
seven days after they settled (`hyperdjango.deadlines.KEEP_SETTLED`) — a
dead-lettered row too, so a dead-lettered deadline must be read (and re-armed, below) within
seven days, or the evidence of the action that never happened is gone.

A dead-lettered deadline -- its handler raised on every attempt its kind allows --
can be re-armed once the cause is fixed: `DeadlineDeadLetters(db)`, the platform's [dead-letter protocol](deadletters.md), lists them (`.list(of=kind)`)
and `.retry(ids|None, of=kind, actor=)` makes them queued, due now, with
the kind's full attempt budget. From the command line: `hyper deadlines
dead-letters list [--kind K]` and `hyper deadlines dead-letters retry
ID…|--kind K|--all [--dry-run]`. `hyper doctor`'s `deadlines` category covers
every kind: `deadlines/dead_letters` (WARN with the count) and `deadlines/lag`
(WARN when the oldest due deadline has waited past
`DEADLINE_LAG_WARN_SECONDS`, 60 s: no sweeper, or one behind).
