# Retention

`hyperdjango.retention` lets a model say how long its rows live
(`Meta.retention`). One sweeper deletes the rest, in bounded batches, on a
schedule declared once for the whole application.

A hand-written cleanup (a `cleanup(days=)` method, a task on a scheduler, a
`DELETE … LIMIT` loop) has to be scheduled, and is often forgotten. It does not
report what it removed. And a single `DELETE` over a large table holds its
locks and its WAL for as long as the table is big. A declaration has none of
these problems: the sweeper finds every table that declares one, deletes in
batches, and counts what it removed.

## Declare a retention

```python
from datetime import timedelta

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.retention import Retention


class VoteEvent(TimestampMixin, Model):
    class Meta:
        table = "hn_vote_events"
        retention = Retention(keep=timedelta(days=180))

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field()
```

A row goes once its `created_at` is more than 180 days old.

`Retention(keep, field="created_at", where=None, batch=5000, expiry=False)`:

| Parameter | Meaning |
|---|---|
| `keep` | How long a row lives past `field`. Either a `timedelta`, or a callable returning one, which is read at every sweep (use it for a window from configuration). |
| `field` | The timestamp column the window is measured from. |
| `where` | A `Q` over the table's own columns that narrows which rows the window applies to. It is compiled once, when the class is created. A row it does not match is kept. |
| `batch` | The most rows one `DELETE` statement removes. |
| `expiry` | `field` holds the moment each row ends, not the moment it began. Build this form with `Retention.at_expiry` (below). |

A window read from configuration is a callable. Here is the security log's
own declaration:

```python
from datetime import timedelta

from hyperdjango.conf import get_setting
from hyperdjango.retention import Retention


class Meta:
    table = "hyper_security_log"
    retention = Retention(
        keep=lambda: timedelta(days=int(get_setting("SECURITY_LOG_RETENTION_DAYS"))),
        field="timestamp",
    )
```

### Different lifetimes for different rows: a tuple of rules

Some tables keep different kinds of rows for different spans. Rollup rows,
for example, might be kept 48 hours at minute resolution and 90 days at hour
resolution. Declare a tuple of rules, each narrowed by its own `where`:

```python
from datetime import timedelta

from hyperdjango.expressions import Q
from hyperdjango.retention import Retention


class Meta:
    table = "usage_rollups"
    retention = (
        Retention(keep=timedelta(hours=48), where=Q(bucket="minute")),
        Retention(keep=timedelta(days=90), where=Q(bucket="hour")),
    )
```

Each rule is swept on its own. A row that no rule reaches is kept.

### Rows that carry their own end: `Retention.at_expiry`

Some rows already say when they end: a session, a cache entry, an
idempotency key. They declare `Retention.at_expiry`. Such a row goes once the
moment in its `expires_at` column has passed:

```python
from datetime import timedelta

from hyperdjango.retention import Retention


class Meta:
    table = "hyper_onetime_links"
    write_authority = ("hyperdjango.onetime", "hyperdjango.retention")
    retention = Retention.at_expiry("expires_at", grace=timedelta(days=30))
```

The signature is `Retention.at_expiry(field="expires_at", *, grace=timedelta(0),
where=None, batch=5000)`.

- `grace` keeps the row that much longer after it expires. Zero is allowed.
- A row whose `field` is NULL never ends.

### Tables with one writer

A table whose `Meta.write_authority` names its writers must include
`"hyperdjango.retention"` among them, as the example above does
([write authority](models.md#metawrite_authority-a-table-with-one-writer)).
Without it the sweeper would be deleting behind the owning service's back, so
the declaration is refused.

## What is refused

The constructor refuses these with `ValueError`:

- `batch` below 1.
- A `timedelta` `keep` of zero or less on an ordinary rule. Such a window
  would delete every row the moment it is written.
- A negative `grace` on an `at_expiry` rule.

Class creation (import) refuses these with `TypeError`, unless another
exception is named:

| Declaration | Why it is refused |
|---|---|
| Something other than a `Retention` or a tuple of them | No rule can be read from it. |
| An empty tuple | It declares no rule. |
| `field` is not a column of the table | There is nothing to measure the window from. |
| Several rules, and one of them has no `where` | That rule reaches every row and overrules the others. |
| A callable `keep` on an `append_only` table | The trigger fixes the window when it is installed (below). |
| A `where` that has no SQL spelling | Refused with `hyperdjango.constraints.ConstraintDefinitionError`, as a `Check` condition would be. |
| A `Meta.write_authority` that does not admit `hyperdjango.retention` | Refused with `hyperdjango.write_authority.WriteAuthorityError`. |

A callable `keep` that returns a window of zero or less is caught at sweep
time with the same `ValueError`. The sweeper logs it and skips that table
until the next tick.

## Schedule the sweep

Declare the sweep once, on the application's job queue
([jobs](jobs.md)):

```python
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.retention import add_retention_sweep

queue = JobQueue(app.db, name="maintenance")
add_retention_sweep(queue)  # every Meta.retention, hourly
queue.install(app)
```

`add_retention_sweep(queue, *, every_seconds=3600.0, max_batches=20)` returns
the schedule's name, the module constant `SWEEP_JOB_NAME`. That name is the
schedule's row in `jorb_schedule`.

- **One schedule for every process.** The name is the same in every process,
  so a declaration from any of them is the same row. The sweep fires once per
  tick across the whole fleet.
- **A durable job.** Each tick runs the job
  `hyperdjango.retention_jobs.RetentionSweep`. The job returns the rows it
  removed, by table.
- **Never two at once.** The schedule allows one active run, so a pass that
  runs long is not started again beside itself.
- **Safe to repeat.** The job is idempotent. Deleting what is past its window
  twice gives the same result as doing it once, so a retry does no harm.
- `every_seconds` must be positive. Zero or less is refused with
  `ValueError`.

### Without a job queue: `add_retention_sweep_in_process`

An application with no job queue runs the same pass on its own scheduler and
task queue ([tasks](tasks.md)):

```python
from hyperdjango.retention import add_retention_sweep_in_process
from hyperdjango.tasks import TaskQueue, TaskScheduler

queue = TaskQueue(workers=1)
scheduler = TaskScheduler(queue)
add_retention_sweep_in_process(scheduler, queue, every_seconds=3600.0)
```

`add_retention_sweep_in_process(scheduler, queue, *, every_seconds=3600.0,
max_batches=20)` returns the schedule's id on that scheduler. It also allows
one active run at a time. Adding it twice to one scheduler is refused with
`ValueError`.

The two functions differ in where the sweep runs:

- The job-queue form fires **once** per tick across every process.
- This form fires in **every** process that adds it. For a batched delete of
  rows past their window that is harmless, and a single-process application
  needs nothing more.

If the scheduler runs in several server processes, it must say so with
`TaskScheduler(per_process=True)`. Otherwise the doctor's
`config/process_local_authorities` check refuses it.

## One pass, by hand

```python
from datetime import timedelta

from hyperdjango.clock import utc_now
from hyperdjango.expressions import Q
from hyperdjango.retention import expire, purge, sweep_retention

report = await sweep_retention()  # every declared table, now
print(report.deleted, report.unfinished, report.total)

await expire(VoteEvent)  # one table's declared rules, now

# A cutoff of the caller's own (an organization's plan, say): here, one
# post's votes older than 30 days.
await purge(VoteEvent, before=utc_now() - timedelta(days=30), where=Q(post_id=7))
```

- **`sweep_retention(*, now=None, max_batches=20, db=None)`** runs the
  scheduled pass once and returns a `RetentionPass`.
    - It walks every declared table and deletes at most `max_batches` batches
      per table (`None` deletes until nothing is left).
    - `RetentionPass.deleted` maps each table to the rows removed from it, and
      `RetentionPass.total` is the sum. `RetentionPass.unfinished` names the
      tables that still had expired rows when the pass stopped. The next tick
      continues them.
    - `now` defaults to the platform clock (`hyperdjango.clock.utc_now`), so a
      test that moves the clock moves the cutoff.
    - A declared table this database does not have is skipped quietly. Every
      imported model with a declaration is registered, even when the
      application never provisioned its table.
    - Any other failure of one table (a lock timeout, a window callable that
      raised) is logged as `retention sweep of <table> failed`. It does not
      stop the other tables.
- **`expire(model, *, now=None, max_batches=None, db=None)`** runs the pass for
  one table: every rule it declares, until nothing is left. Use it from an
  operator command, a store that trims itself, or a test. It returns the
  number of rows deleted. A model that declares no `Meta.retention` is refused
  with `TypeError`. The check is by model, so call it with the model that
  carries the declaration.
- **`purge(model, *, before, field="created_at", where=None, batch=5000,
  max_batches=None, db=None)`** is the same batched delete with the cutoff
  supplied by the caller. It returns the number of rows deleted.
    - A naive `before` is refused with `ValueError`, and so is a `batch` below 1.
    - A `field` that is not a column is refused with `TypeError`.
    - A table whose `Meta.write_authority` does not admit this module is
      refused with `WriteAuthorityError`.

### How a batch deletes

Every pass deletes with the same statement:

```sql
DELETE FROM t WHERE ctid IN (SELECT ctid FROM t WHERE <field> < $1 [AND <where>] LIMIT <batch>)
```

- Each statement holds a bounded set of row locks.
- A table's pass ends when a batch comes back short.
- `max_batches` caps how many batches one table gets per tick, so one table
  with a huge backlog cannot take up a whole tick.

Give large tables an index on the retention column. The inner `SELECT` uses
it to find each batch.

## Append-only tables

A table with [`Meta.append_only`](models.md#metaappend_only-database-enforced-immutability)
can also declare a retention. Its rules are then written into the
append-only trigger (`hyperdjango.retention.delete_passage`).

A `DELETE` passes the trigger only when both of these hold:

1. The row is past a rule by the **database's** clock: its column is before
   `now()` minus the window, and it matches the rule's `where`.
2. The transaction-local setting `RETENTION_SWEEP_SETTING`
   (`hyper.retention_sweep`) is on.

The sweeper turns that setting on around its own `DELETE`, in a transaction
of its own, and turns it off again before that transaction ends. So:

- A session that sets the setting itself still cannot delete a row inside its
  window.
- Every other `DELETE`, and every `UPDATE`, is still refused.
- The sweeper's batches read only rows the trigger lets through, so a batch
  never aborts on a refused row.
- The window is fixed when the trigger is installed, so `keep` must be a
  `timedelta`. The database's clock decides what has expired: a sweep given a
  `now` later than the database's clock deletes nothing the trigger would
  refuse.

## What the platform declares

Platform tables declare their own lifetimes, so one call to
`add_retention_sweep` covers them as well as the application's tables:

| Table (model) | Rule |
|---|---|
| `hyper_sessions` (`HyperSession`), `hyper_rate_limits` (`RateLimitCounter`), `hyper_idempotency_keys` (`IdempotencyRecord`), `hyper_cache` (`DatabaseCacheEntry`, [cache](cache.md)) | `Retention.at_expiry("expires_at")` |
| `hyper_onetime_links` (`OneTimeLink`) | at expiry plus `hyperdjango.onetime.KEEP_EXPIRED` ([one-time links](onetime.md)) |
| `hyper_security_log` (`SecurityLogEntry`) | `SECURITY_LOG_RETENTION_DAYS` past `timestamp` ([security](security.md)) |
| `hyper_slow_queries` (`SlowQueryEntry`) | `SLOW_QUERY_RETENTION_DAYS` past `timestamp` ([pool](pool.md)) |
| `hyper_notifications` (`Notification`) | `NOTIFICATION_RETENTION_DAYS` past `created_at` ([notifications](notifications.md)) |
| `hyper_webhook_deliveries` (`WebhookDelivery`) | `WEBHOOK_RETENTION_DAYS` past `finished_at`, finished deliveries only ([webhooks](webhooks.md)) |
| `hyper_deadlines` (`Deadline`) | `hyperdjango.deadlines.KEEP_SETTLED` past `updated_at`, settled rows only ([deadlines](deadlines.md)) |
| `hyper_outbound_calls` (`OutboundCall`) | `hyperdjango.outcalls.KEEP_SETTLED` past `updated_at`, succeeded or dead-lettered calls only ([outbound calls](outcalls.md)) |
| `hyper_message_deliveries` (`MessageDelivery`) | `hyperdjango.messaging.KEEP_SETTLED` past `updated_at`, settled deliveries only ([messaging](messaging.md)) |
| `hyper_message_inbound` (`InboundReceipt`) | `hyperdjango.messaging.KEEP_SETTLED` past `created_at` |

`retained_models()` returns every registered table with its rules.
`declares_retention(table)` answers for one table.

The job engine's own tables are not swept here. Its monitor sweeps them
(`MonitorPolicy(retention_days=…)`, [jobs](jobs.md)).

## Observability

- `hyperdjango_retention_rows_deleted_total{table}` counts the rows deleted
  by `sweep_retention`, `expire` and `purge`.
- A pass that removed rows logs `retention sweep removed <n> rows`, with the
  rows per table.
- A table whose pass failed logs a warning naming it, and the next tick
  retries it.
