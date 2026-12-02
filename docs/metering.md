# Multi-Dimensional Usage Metering

Track any usage across any number of dimensions. A single API call can record requests, bytes transferred, tokens consumed, and duration — all as one event. Aggregates incrementally into time buckets. Billing providers are optional downstream hook consumers.

## Quick Start

```python
from hyperdjango.metering import MeterEngine, DimensionSpec, set_meter_engine

engine = MeterEngine(db)
await engine.ensure_tables()
set_meter_engine(engine)

# Define a meter with dimensions
await engine.define_meter(
    "api_usage",
    [
        DimensionSpec("requests", "counter", "requests", "sum"),
        DimensionSpec("bytes_in", "counter", "bytes", "sum"),
        DimensionSpec("bytes_out", "counter", "bytes", "sum"),
        DimensionSpec("duration_ms", "gauge", "ms", "avg"),
    ],
)

# Record a multi-dimensional event
await engine.record(
    "api_usage",
    account_id="acme_corp",
    dimensions={
        "requests": 1,
        "bytes_in": 943_718_400,
        "bytes_out": 2_147_483_648,
        "duration_ms": 4500,
    },
)

# Query aggregated usage
from datetime import datetime, UTC

report = await engine.query_multi(
    "api_usage",
    "acme_corp",
    ["requests", "bytes_in", "bytes_out", "duration_ms"],
    period="monthly",
    start=datetime(2026, 3, 1, tzinfo=UTC),
    end=datetime(2026, 4, 1, tzinfo=UTC),
)

print(f"Requests: {report['requests'].value_sum:,.0f}")
print(f"Data in: {report['bytes_in'].value_sum / 1e9:.1f} GB")
print(f"Avg latency: {report['duration_ms'].value_avg:.0f} ms")
```

## How It Works

1. **Define meters** with named dimensions — each dimension has a type, unit, and default aggregation
2. **Record events** — one call with a dict of dimension values
3. **Aggregates update incrementally** — a write upserts hourly, daily, and monthly rollups atomically, one event at a time from `record()` or a coalesced batch from the buffer
4. **Query aggregates** — read pre-computed rollups, not raw events
5. **Hooks fire** on every event — for quotas, alerts, billing export, or anything custom

All tables are **regular (LOGGED)** — financial/accounting data survives crashes.

### The write-behind buffer

`record()` writes before it returns, which is what a caller that needs the
event id requires. `record_buffered()` is the per-request counterpart: it
returns as soon as the event is in memory, and a background flusher writes
batches. Each batch is ONE statement — the events, their values, and every
aggregate bucket they land in — and it touches each aggregate row once however
many of the batch's events landed there, so the row every request from one
account contends for is updated once per flush instead of once per request.
That contention was a per-account ceiling — throughput peaked at four
concurrent connections and fell from there — and removing it is worth more
than any constant factor. `record()` runs the same statement for a batch of
one.

The buffer is a `hyperdjango.ledger.BufferedLedger`, the primitive the
`BatchWriter` also writes through:

- **A failed flush loses nothing.** The batch goes back to the front of the
  buffer and the next flush retries it.
- **A retried flush counts nothing twice.** Every event carries an idempotency
  key from the moment it is recorded — the one you pass, or one the ledger
  assigns — and the event insert is `ON CONFLICT (meter_id, account_id,
  idempotency_key) DO NOTHING`. The aggregates are computed from the events the
  insert actually returned, so a flush whose COMMIT landed but whose reply was
  lost is retried to exactly the same totals.
- **Durability is bounded, not guaranteed.** An event buffered when the process
  dies is lost, within `METERING_FLUSH_INTERVAL_SECONDS` (default 1.0 s). Register
  `engine.shutdown` on `app.on_shutdown` — `install_organizations` does it for
  you — so a deployment flushes instead of dropping.
- **Backpressure, then a counted bound.** Past `METERING_BUFFER_MAX_EVENTS`
  (default 10,000) a recording caller helps: it flushes inline when no flush is
  running, or waits for the running one — a bounded wait, 50 slices of 2 ms.
  Past ten times that depth the oldest events are dropped and counted, every
  one, in `hyperdjango_metering_dropped_total` (and
  `hyperdjango_ledger_rows_dropped_total{ledger="meter"}`); the log says so once
  when dropping starts and once, with the total, when a flush succeeds again.
  Only a database that refused every flush for that long can get there.
- **Hooks and `meter_event_recorded` fire after the flush commits and after it
  releases its lock**, once per event, in order. A hook's `on_events(contexts)`
  receives the whole batch; the default hands each event to `on_event`.
  `QuotaEnforcementHook` checks once per account and dimension per batch, not
  once per event. For `record()` inside your own transaction, the
  announcements wait for its COMMIT and are dropped with a rollback.

Quotas read the buffer as well as the written rows, so a cap cannot be
overshot inside a flush interval. The buffered usage a quota reads only ever
takes away what it added: a read that finds it taking out an event it never
took in — or a counter's buffered usage below zero — does not subtract it, and
is counted in `hyperdjango_meter_pending_overdrawn_total`. Non-zero there is a
ledger defect; it never lets usage the database already holds through a cap. `await engine.flush_buffer()` writes
everything pending, for a read that must see its own writes and for tests; it
is refused inside a transaction, whose rollback would destroy events the flush
had reported written.

### Values are finite numbers, stored exactly

A dimension value is an `int`, a `float` or a `Decimal`. It is checked when it
is recorded — by the validation engine's `refuse_number` — and refused with a
`MeterValueError` that names the meter, the dimension, the value and why:
NaN and the infinities are refused everywhere, a counter may not be negative,
magnitudes are below 10^20 and a `Decimal` carries at most 18 decimal places. A
gauge or distribution may be negative. The database holds the same rules as
CHECK constraints on `hyper_meter_event_values` and `hyper_meter_aggregates`,
so no writer can store what `record()` refuses. Recorded usage that must go
down is lowered by a [correction](#corrections), never by a negative event.

Values and aggregates are `NUMERIC`, not float8: a float's shortest spelling
(the number you wrote) is stored exactly and every sum the database keeps is
exact. `AggregateResult.exact_sum` is that total as a `Decimal` — what billing
rates — beside the float fields used for display and quotas.

### Time: when the usage happened, bucketed in UTC

An event's time is the instant it was recorded — `recorded_at=` on either
`record` method for usage reported later, otherwise now — and it is stored on
the event row. Every bucket is computed from it with
`date_trunc(unit, timestamp, 'UTC')`, whatever the connection's session
TimeZone and whenever the flush ran, so rebuilding aggregates from events
reproduces exactly what was billed.

## Defining Meters

A meter has a name and a list of dimensions. Each dimension defines what it measures:

```python
from hyperdjango.metering import DimensionSpec

# LLM API usage — 5 dimensions per event
await engine.define_meter(
    "llm_usage",
    [
        DimensionSpec("requests", "counter", "requests", "sum"),
        DimensionSpec("tokens_in", "counter", "tokens", "sum"),
        DimensionSpec("tokens_out", "counter", "tokens", "sum"),
        DimensionSpec("cost_units", "counter", "units", "sum"),
        DimensionSpec("duration_ms", "gauge", "ms", "avg"),
    ],
)

# Storage tracking — gauge type (latest value matters, not sum)
await engine.define_meter(
    "storage",
    [
        DimensionSpec("total_bytes", "gauge", "bytes", "last"),
        DimensionSpec("file_count", "gauge", "files", "last"),
    ],
)

# Seat tracking — peak in period
await engine.define_meter(
    "seats",
    [
        DimensionSpec("active_users", "gauge", "users", "max"),
        DimensionSpec("concurrent_sessions", "gauge", "sessions", "max"),
    ],
)
```

### DimensionSpec Fields

| Field            | Values                                             | Description                                                                                  |
| ---------------- | -------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `name`           | any string                                         | Dimension identifier (e.g., "tokens_in")                                                     |
| `dimension_type` | `"counter"` `"gauge"` `"distribution"`             | Counter = summed over time. Gauge = point-in-time value. Distribution = percentile analysis. |
| `unit`           | any string                                         | Human-readable unit (e.g., "bytes", "ms", "tokens", "users")                                 |
| `default_agg`    | `"sum"` `"count"` `"last"` `"max"` `"min"` `"avg"` | Default aggregation function for reports                                                     |

`define_meter` is idempotent — calling it again updates the dimensions.

### Adding dimensions to a live meter

`define_meter` is a declaration: it restates every dimension, puts them in the
order given and drops every thread's cached engine state. A meter whose
dimensions follow a set that grows while the service runs — a metric catalog
extended by a row, each new code a dimension the first time it is recorded —
adds them instead:

```python
from hyperdjango.metrics_catalog import metric_of

added = await engine.add_dimensions(
    "marketplace_usage",
    [metric_of("reasoning_tokens").dimension_spec()],
)
# ("reasoning_tokens",) the first time, () every time after
```

Only what is missing is written — one insert (`ON CONFLICT DO NOTHING`)
appended after the meter's last dimension, so two processes adding one name
leave one row — and a name this engine has already resolved costs no
statement. Nothing already defined moves (type, unit, aggregation, order), so
no cached state is dropped; an engine in another process resolves the new
dimension from its row on first use. Refused with nothing written: a name the
meter defines with another type (`DimensionConflictError`), a name given
twice, a meter that is not defined. Inside a transaction open on the
engine's database the addition joins it, and the engine's shared cache learns
the new ids only after its COMMIT: until then only that transaction sees the
rows (its own records resolve them from the database), and another thread
finds the dimension undefined rather than taking an id whose row it cannot
see. On a rollback nothing was published, so the next call adds the name
again. A `define_meter` that changes a dimension's type (counter ↔ gauge)
raises the metering generation, so every other process's engine drops the
dimensions it resolved and reads the new kind.

## Recording Events

### Single event

```python
await engine.record(
    "llm_usage",
    account_id="acme_corp",
    dimensions={
        "requests": 1,
        "tokens_in": 1_000_000,
        "tokens_out": 2_000_000,
        "cost_units": 15.5,
        "duration_ms": 4500,
    },
)
```

One call. Five dimensions. Each value is stored as a separate `MeterEventValue` row (fully relational, no JSON). The engine also atomically upserts 5×3 = 15 aggregate rows (5 dimensions × hourly/daily/monthly buckets).

### With idempotency key (prevent duplicates)

```python
await engine.record(
    "llm_usage",
    "acme_corp",
    dimensions={"requests": 1, "tokens_out": 500_000},
    idempotency_key="req-abc-123",
)
# Second call with same key is a no-op (returns None)
await engine.record(
    "llm_usage",
    "acme_corp",
    dimensions={"requests": 1, "tokens_out": 500_000},
    idempotency_key="req-abc-123",
)  # Returns None — duplicate, not recorded
```

`record()` returns the new integer `event_id` on success, or `None` when the
`idempotency_key` matched an already-recorded event. Distinguish the two with
`if event_id is not None:` — the deduplicated case is never a usable id.

A key identifies one event of one account on one meter: the unique constraint
is `(meter_id, account_id, idempotency_key)`, so a key another account happens
to use never drops yours. `record_buffered()` takes the same parameter.

### With explicit tenant

```python
await engine.record(
    "llm_usage",
    "acme_corp",
    dimensions={"requests": 1},
    tenant=TenantRef(42, kind=TenantKind.ORGANIZATION),
)
```

If `tenant` is not passed, it is the active tenant (`get_tenant()`, set by
TenantMiddleware or `tenant_context()`). The tenant is a `TenantRef`, never
a bare id: events, aggregates and corrections store `tenant_kind` beside
`tenant_id` (NULL together, by CHECK; indexed together), because an
organization's id and a plain tenant's are different id spaces — organization
42's usage and plain tenant 42's are told apart by the kind. An aggregate
carries its latest event's tenant, kind and id together; a correction of an
event carries that event's. Hooks receive it as `MeterHookContext.tenant`.
`MeterAccount.tenant_id` is the one exception: only the organizations layer
writes it, and it always holds an organization id.

### Storage/gauge reporting

For gauge dimensions (storage size, seat count), record the **current value** periodically:

```python
# Cron job or background task: report current storage size
current_bytes = await get_storage_usage(account_id="acme_corp")
await engine.record(
    "storage",
    "acme_corp",
    dimensions={
        "total_bytes": current_bytes,
        "file_count": file_count,
    },
)
```

The aggregate's `value_last` captures the most recent value. `value_max` captures the peak.

### Deactivating a meter or an account

```python
await engine.set_meter_active("llm_usage", False)  # the meter records nothing
await engine.set_account_active("acme_corp", False)  # the account records nothing
```

A deactivated meter or account keeps its rows, events and aggregates, and every
read and report still answers for it; `record` and `record_buffered` refuse it
with `MeterInactiveError`, whose `subject` (`"meter"` or `"account"`) and `name`
say which. `MeteringMiddleware` serves the request anyway and counts the
refusal in `hyperdjango_meter_records_refused_total{subject}`. An account that
was never provisioned in `hyper_meter_accounts` records as active.

Each engine caches a meter's row and the accounts it has seen active, so a
meter's flag, and an account's deactivation, is written with a raise of the
shared **metering generation** (the `metering` row of `hyper_auth_generations`)
in one transaction. The process that made the change drops its cached states
at COMMIT; every other process reads the generation at most once per
`METERING_STATE_TTL_SECONDS` (1 s by default) on its record path, so a deactivation
elsewhere is honoured within that window. The organization layer's
`deactivate_member_account` and `deactivate_org_accounts` raise it the same way.
An account is never cached as deactivated — a refused account is read again on
its next record — so re-activating one (`set_account_active(..., True)`, or the
one-statement `provision_*_account` upsert) is seen at once, everywhere.
`Meter.is_active` is owned by the engine (`Meta.write_authority`); the admin
shows it read-only.

## Querying Usage

### Single dimension

```python
result = await engine.query(
    "llm_usage",
    "acme_corp",
    "tokens_out",
    period="monthly",
    start=datetime(2026, 3, 1, tzinfo=UTC),
    end=datetime(2026, 4, 1, tzinfo=UTC),
)

print(f"Total tokens out: {result.value_sum:,.0f}")
print(f"Event count: {result.value_count}")
print(f"Peak single event: {result.value_max:,.0f}")
print(f"Average per event: {result.value_avg:,.0f}")
```

### Multiple dimensions

```python
report = await engine.query_multi(
    "llm_usage",
    "acme_corp",
    ["requests", "tokens_in", "tokens_out", "cost_units", "duration_ms"],
    period="monthly",
    start=start,
    end=end,
)

for name, agg in report.items():
    print(
        f"  {name}: sum={agg.value_sum:,.1f} {agg.unit} "
        f"(avg={agg.value_avg:,.1f}, max={agg.value_max:,.1f})"
    )
```

### AggregateResult fields

| Field            | Type            | Description                    |
| ---------------- | --------------- | ------------------------------ |
| `dimension_name` | `str`           | Dimension identifier           |
| `unit`           | `str`           | Unit label from dimension spec |
| `value_sum`      | `float`         | Sum of all values in period    |
| `value_count`    | `int`           | Number of events in period     |
| `value_min`      | `float \| None` | Minimum value                  |
| `value_max`      | `float \| None` | Maximum value                  |
| `value_last`     | `float \| None` | Most recent value              |
| `value_avg`      | `float`         | Computed: sum / count          |
| `exact_sum`      | `Decimal`       | The sum exactly as stored — what billing rates |

### Hierarchical rollup (org → team → sub-account)

```python
# Register account hierarchy
await db.execute(
    "INSERT INTO hyper_meter_accounts (account_id, display_name, account_type, parent_account_id) "
    "VALUES ($1, $2, $3, $4)",
    "team-eng",
    "Engineering",
    "team",
    "acme_org",
)

# Query across entire hierarchy
org_total = await engine.query_hierarchy(
    "llm_usage", "acme_org", "tokens_out", "monthly", start, end
)
# Includes acme_org + all sub-accounts (team-eng, team-sales, etc.)
```

One query, whatever the depth of the tree. The walk is bounded, so a corrupted
`parent_account_id` cycle terminates instead of spinning.

### Per-child breakdown (who inside the org is using it)

`query_children` gives one row per **direct** child of an account, each summed
over that child's own subtree — the shape a member-usage dashboard needs:

```python
per_member = await engine.query_children(
    "llm_usage", "acme_org", "tokens_out", "monthly", start, end
)
for account_id, usage in per_member.items():
    print(f"{account_id}: {usage.value_sum:,.0f} {usage.unit}")
```

Children with no usage in the window appear with a zero result. Usage recorded
directly against `acme_org` is not in the breakdown; `query_hierarchy` gives
that total. Two queries: the child list, then one grouped subtree sum.

### Periods

| Period      | Bucket                     | Use case                              |
| ----------- | -------------------------- | ------------------------------------- |
| `"hourly"`  | `date_trunc('hour', ...)`  | Real-time dashboards, spike detection |
| `"daily"`   | `date_trunc('day', ...)`   | Daily reports, trend analysis         |
| `"monthly"` | `date_trunc('month', ...)` | Billing cycles, invoicing             |

## Quotas

Set usage limits per account, per dimension, per period. **A quota binds the
whole subtree beneath the account that carries it**: a limit on `acme_org`
counts everything its teams and members record, so no single member can spend
past the shared limit.

```python
# Limit tokens_out to 10M per month, reject when exceeded
await engine.set_quota(
    "acme_corp",
    "llm_usage",
    "tokens_out",
    period="monthly",
    limit_value=10_000_000,
    action="reject",
)

# Warn at 1M requests per day
await engine.set_quota(
    "acme_corp",
    "api_usage",
    "requests",
    period="daily",
    limit_value=1_000_000,
    action="warn",
)
```

### Check quota manually

```python
decision = await engine.check_quota("acme_corp", "llm_usage", "tokens_out", "monthly")
print(f"Allowed: {decision.allowed}")
print(f"Remaining: {decision.remaining:,.0f}")
print(f"Limit: {decision.limit_value:,.0f}")
print(f"Action: {decision.action}")
```

`check_quota` evaluates the account **and every ancestor**. Each account in
that chain that holds an active quota for the dimension and period is checked
against the sum over its own subtree for the current bucket, and the tightest
result wins — smallest `remaining`, with denial winning a tie. `limit_value`
and `action` come from the row that bound, so a member with a small personal
limit is rejected by its own row while a member with none is rejected by the
organization's. When nothing in the chain has a quota the decision is allowed
with `remaining == inf`.

```python
# team-eng records 60, then 50, against a 100/month quota on acme_org
decision = await engine.check_quota("team-eng", "llm_usage", "tokens_out", "monthly")
# decision.allowed is False, decision.remaining == 0.0,
# decision.limit_value == 100 (the org's row), decision.action == "reject"
```

Cost: two queries — one recursive walk up the account tree joined to its quota
rows, then one grouped subtree sum covering every quota-bearing ancestor at
once. A chain with no quota at all costs one query. Meter and dimension ids are
process-cached. Nothing else is cached, so a quota change and freshly recorded
usage both bind on the very next check.

### Automatic enforcement via middleware

```python
from hyperdjango.metering import MeteringMiddleware

app.use(
    MeteringMiddleware(
        engine=engine,
        meter_name="api_usage",
        dimension_extractor=my_extractor,
        quota_enforced=True,  # Returns 429 when quota exceeded
    )
)
```

`quota_enforced` is the flag that turns a declared cap into a denial; without
it the quota rows are written and never read. Building the middleware yourself
means setting it yourself. `install_organizations` sets it from
`ORG_ENFORCE_QUOTAS` (default `True`) and refuses at startup to install a plan
registry whose `Enforcement.REJECT` limits would be left unenforced — see
[Organizations](organizations.md#enforcement).

The rejection carries `Retry-After`, the seconds until the next bucket starts,
because a quota is periodic and "when can I try again" has a real answer. Every
decision bumps `hyperdjango_quota_decisions_total{result}`, so an all-`allow`
series under a declared `REJECT` cap says the enforcement half is missing.

## Corrections

A counter never records a negative value, and a recorded event is never
edited. Usage that turns out to be wrong — an accepted dispute, a provider
reporting fewer tokens than the response trailer said — is corrected with a
**correction**: its own append-only record (`hyper_meter_corrections` plus one
`hyper_meter_correction_values` row per dimension) that names what it corrects,
carries a signed delta per counter dimension and a reason, and is folded into
the aggregate buckets in the same transaction. The event log keeps saying what
was observed; the correction says what was decided about it.

```python
from datetime import UTC, datetime

from hyperdjango.metering import BucketSize, CorrectsEvent, CorrectsWindow

# One request's usage, by the idempotency key it was recorded under.
outcome = await engine.correct(
    "llm_usage",
    "acme_corp",
    CorrectsEvent("req-7f3a"),
    {"tokens_out": -1_200},
    idempotency_key="dispute-42",
    reason="accepted dispute: 1200 output tokens never streamed",
)

# One whole bucket of an account's usage: a credit for a month.
await engine.correct(
    "llm_usage",
    "acme_corp",
    CorrectsWindow(BucketSize.MONTHLY, datetime(2026, 8, 1, tzinfo=UTC)),
    {"requests": -500},
    idempotency_key="credit-2026-08",
    reason="outage credit",
)
```

**Where it lands.** An event correction lands exactly where the event did: the
hourly, daily and monthly buckets of the event's own timestamp. A window
correction lands in its bucket and every coarser one containing it — a monthly
credit is visible to monthly reads and not spread over hours it did not happen
in. `outcome.grain` and `outcome.applies_at` name the buckets.

**Who sees it.** Every reader reads the aggregates, so every reader sees the
corrected total from the commit on: `query`, `query_hierarchy` and
`query_children` (a member's correction rolls up to its organization),
`export_period`, the organizations `usage_report`, and quota decisions. The
event count (`value_count`) is unchanged — a correction is not an event — and
so are a bucket's min, max and last value, which describe the events.
`reaggregate` folds corrections back in after rebuilding from events, so a
rebuild keeps them.

**Once.** `idempotency_key` is required and names one correction of this
account on this meter. A replay of the same correction writes nothing and
returns the stored one with `applied=False`; the key reused for another target,
other deltas or another reason raises `CorrectionKeyConflictError`. Concurrent
submissions of one correction apply exactly once.

**Refused by name, nothing written** (all subclasses of `MeterCorrectionError`):

| Refusal                     | When                                                                                                                         |
| --------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `CorrectionBelowZeroError`  | the delta would take the event's own value (recorded value plus every earlier correction of it) or any bucket below zero     |
| `CorrectionOnMeasureError`  | the dimension is a gauge or distribution: its values are readings, not quantities — record the right reading instead         |
| `CorrectionTargetError`     | no event under the key (outside a transaction this process's buffer is flushed first; inside one — `db=` a caller's open transaction — nothing is flushed, since a flush would write every buffered event into that transaction, so call `flush_buffer()` before opening it; one still buffered in another process is not visible yet), or a window that is not one whole bucket. A correction already stored under the key is a replay even when retention has since deleted its event |
| `CorrectionKeyConflictError`| the key already names a different correction                                                                                 |

A zero or non-finite delta and an empty reason are refused too. A deactivated
meter or account is corrected like any other: the correction is about usage
already recorded.

**Closed billing periods.** A correction never touches the charge ledger. The
next close of the window (`billing.close_period`) finds the corrected total and
writes the difference as an `ADJUSTMENT` line — negative for a lowering; a
window corrected all the way to zero is closed at zero. The posted lines are
never edited. Adjustments are keyed by the window's new total and how many
lines it already had, so a total that goes down and comes back is still billed
at every step. `MeterHook.on_correction` (and the `meter_correction_recorded`
signal) fires once per applied correction after COMMIT: that is where a
billing consumer re-closes the window. A close summing buckets finer than a
window correction's grain cannot see it and is refused with
`BillingWindowError` — close at the correction's grain. Every usage close of
one account tree takes one advisory lock (`billing.usage_close_lock_key(root)`)
inside its transaction BEFORE it reads the usage, so a scheduled close that
read the total just before a correction and the correction's own re-close run
one after the other: the stale close can never write its old total back over
the corrected one.

**Quotas.** No retroactive enforcement: a request a quota refused stays
refused and a breach announced stays announced. A correction to the current
period raises the `remaining` of the next check; one to a past period changes
that period's totals and nothing that enforces.

**Concurrency.** A correction locks the corrected event (so two corrections of
one event cannot each spend its value) and every target bucket in the flush's
lock order, so it lands before or after a concurrent flush, never between its
check and its write. It joins a caller's transaction when given `db=` (the one
accepting the dispute), and its hooks wait for that COMMIT.

Every call bumps `hyperdjango_meter_corrections_total{result}` — `applied`,
`replayed` or `refused`.

## Hooks (Downstream Consumers)

Hooks are pluggable. The engine knows nothing about billing providers.

### Built-in hooks

```python
from hyperdjango.metering import QuotaEnforcementHook, AlertHook

# Auto-check quotas on every event
engine.register_hook(QuotaEnforcementHook(engine))


# Alert when tokens_out exceeds threshold in a single event
def alert_callback(ctx, dim_name, value, threshold):
    print(f"ALERT: {ctx.account_id} {dim_name}={value} > {threshold}")


engine.register_hook(
    AlertHook(
        thresholds={"tokens_out": 5_000_000},
        callback=alert_callback,
    )
)
```

### Custom billing hook (Stripe example)

```python
from hyperdjango.billing import PeriodClose
from hyperdjango.metering import MeterHook


class StripeSyncHook(MeterHook):
    def __init__(self, stripe_client):
        self.stripe = stripe_client

    async def on_period_close(self, close: PeriodClose) -> None:
        for line in close.records:  # the ledger rows THIS close wrote
            await self.stripe.invoice_items.create(
                customer=lookup_stripe_id(line.account_id),
                amount=int(line.amount * 100),
                currency=line.currency.lower(),
                description=f"{line.meter}/{line.dimension} ({line.kind.value})",
                idempotency_key=line.idempotency_key,
            )


engine.register_hook(StripeSyncHook(stripe_client))
```

`on_period_close` is announced by the period close itself —
`hyperdjango.billing.close_period`, the call that rates a window and writes the
charge ledger — with the `PeriodClose` it returns. It fires after the ledger
write commits (after the caller's COMMIT when the close runs inside a
transaction, and not at all when that transaction rolls back), and only when
the close wrote at least one row: `close.records` are the rows written by this
close — the adjustment lines alone on a re-close that found late usage — and
`close.charges` the whole bill for the window. A re-close that finds every line
in place announces nothing, so a hook acts on each ledger line once. A
recurring (plan) close — `hyperdjango.billing.close_recurring` — announces the
same way to the engine passed as its `engine=`, so one hook sees plan lines and
usage lines alike.

### Export period data

`export_period` is a read of one account's usage for a window, every dimension
of a meter in one grouped query. It closes nothing and announces nothing.

```python
export = await engine.export_period(
    "llm_usage",
    "acme_corp",
    period_start=datetime(2026, 3, 1, tzinfo=UTC),
    period_end=datetime(2026, 4, 1, tzinfo=UTC),
)

for dim_name, result in export.dimensions.items():
    print(f"  {dim_name}: {result.value_sum:,.0f} {result.unit}")
```

## MeteringMiddleware

Auto-records multi-dimensional events per HTTP request:

```python
from hyperdjango.metering import MeteringMiddleware


def extract_llm_dims(request, response) -> dict[str, float]:
    """Extract dimensions from request/response."""
    return {
        "requests": 1,
        "tokens_in": int(response.headers.get("x-tokens-in", 0)),
        "tokens_out": int(response.headers.get("x-tokens-out", 0)),
        "bytes_transferred": len(response.body) if hasattr(response, "body") else 0,
    }


app.use(
    MeteringMiddleware(
        engine=engine,
        meter_name="llm_usage",
        account_resolver=lambda r: str(r.user.id) if r.user else None,
        dimension_extractor=extract_llm_dims,
        quota_enforced=True,
    )
)
```

### Default behavior

Without `dimension_extractor`, records `{"requests": 1}` per request.
Without `account_resolver`, the account comes from `resolve_account(request)`
(see [Organizations](#organizations)): the request's organization API-key
principal, else the authenticated user's membership account, else the user's own
account. An anonymous request resolves to `None` and is not metered.

## Organizations

With [Organizations](organizations.md) installed, accounts are provisioned
rather than free-text, and member usage rolls up to the organization.

### Account scheme

`hyperdjango.orgs.metering` is the single definition of these ids — build them
with the functions, never by formatting a string:

| Identity                      | Account id                                          | Account type | Parent  |
| ----------------------------- | --------------------------------------------------- | ------------ | ------- |
| Organization                  | `org_account(org_id)` → `org:7`                     | `ORG`        | none    |
| Member inside an organization | `member_account(user_id, org_id)` → `user:11:org:7` | `USER`       | `org:7` |
| User with no organization     | `user_account(user_id)` → `user:11`                 | `USER`       | none    |

`parse_account(account_id)` turns any of them back into an `AccountRef`
(`kind`, `org_id`, `user_id`) and raises `ValueError` on anything else, so a
foreign account id is never mistaken for a member.

### Meters

`ensure_org_meters(engine)` declares the meters the organization layer records
and caps against — `HTTP_REQUESTS_METER` (`"http_requests"`, one `requests`
counter dimension), which its metering middleware records every request against
and its plans project metered limits onto.

```python
from hyperdjango.orgs.metering import ensure_org_meters

await engine.ensure_tables()
await ensure_org_meters(engine)
```

The installer declares them from its startup hook, so a running server needs
nothing. Anything that binds a plan _without_ starting a server — a seed, a
migration, a management command, a test — runs this first: `set_quota` refuses
an undefined meter, so `set_plan` would fail on a plan's metered limit. It is
idempotent, and it re-asserts its own dimensions without dropping extra ones an
application added by redefining the same meter.

### Provisioning

```python
from hyperdjango.orgs.metering import (
    deactivate_member_account,
    provision_member_account,
    provision_org_account,
)

await provision_org_account(org.id, display_name=org.name)
await provision_member_account(user.id, org.id, display_name=user.username)
```

Both are idempotent insert-or-update writes keyed on the unique `account_id`,
so concurrent callers produce one row and both get it back, and calling them
again re-activates an account and refreshes its parent link. A `display_name`
is only written when supplied, so a later call never erases an earlier name.

`deactivate_member_account(user_id, org_id)` is what a departure does: the row
and every event recorded against it stay, so the organization's usage history
does not change because somebody left.

### Rollup and reporting

A member account's parent is its organization's account, so the engine's
recursive walks do the rest:

```python
from hyperdjango.orgs.metering import member_usage_breakdown, org_usage

total = await org_usage(
    engine, org.id, "http_requests", "requests", "monthly", start, end
)
per_member = await member_usage_breakdown(
    engine, org.id, "http_requests", "requests", "monthly", start, end
)
# {user_id: AggregateResult} — members with no usage read zero
```

`org_usage` is `query_hierarchy` on the organization account: its own usage
plus every member's, in one query. `member_usage_breakdown` is `query_children`
keyed by user id; child accounts that are not member accounts are left out of
the breakdown but still counted in the total.

### Quotas and the middleware

A quota set on the organization account binds every member, because
`check_quota` evaluates the account and each ancestor against that ancestor's
whole subtree:

```python
await engine.set_quota(
    org_account(org.id), "http_requests", "requests", "monthly", 10_000, action="reject"
)
```

`MeteringMiddleware` then rejects a member's request with 429 once the
organization's shared limit is reached — and records nothing for the rejected
request — while a member-level quota still binds first when it is tighter. The
middleware `install_organizations` builds enforces by default; one you build
yourself enforces only with `quota_enforced=True`. An organization-owned API
key meters against its creating member,
or against the organization itself when the key has no creating user; the key
pins the organization, so a principal always wins over session state.

## Maintenance

### Rebuild aggregates

If aggregates get corrupted or schema changes, rebuild from raw events:

```python
count = await engine.reaggregate(
    "llm_usage",
    start=datetime(2026, 3, 1, tzinfo=UTC),
    end=datetime(2026, 4, 1, tzinfo=UTC),
)
print(f"Rebuilt {count} aggregate rows")
```

The rebuild runs in one transaction that holds the aggregate table against
concurrent flushes, and uses the same aggregate statement the writes use, so it
reproduces exactly the buckets and sums that were billed. It is refused, with
nothing touched, when a bound is naive or not the start of a bucket of every
size (an unaligned range would delete whole months and rebuild part of them),
and when the range starts before `Meter.events_retained_from` — the instant
`cleanup` last deleted raw events up to — because aggregates whose events are
gone cannot be rebuilt.

### Cleanup old data

```python
deleted = await engine.cleanup(
    retain_events_days=90,  # keep raw events for 90 days
    retain_aggregates_days=730,  # keep aggregates for 2 years
)
```

## Admin Integration

```python
from hyperdjango.metering import register_metering_admin

register_metering_admin(admin)
# Registers: Meter, MeterDimension, MeterAccount, MeterQuota, MeterAggregate, MeterCorrection
# With search, filter, readonly fields for audit trail
```

## Data Model

7 fully relational tables (no JSON blobs):

| Table                      | Purpose                    | Key columns                                                                           |
| -------------------------- | -------------------------- | ------------------------------------------------------------------------------------- |
| `hyper_meters`             | Meter definitions          | name, description, is_active                                                          |
| `hyper_meter_dimensions`   | Dimension specs per meter  | meter_id FK, name, type, unit, agg                                                    |
| `hyper_meter_events`       | Raw event log              | meter_id FK, account_id, timestamp                                                    |
| `hyper_meter_event_values` | Dimension values per event | event_id FK, dimension_id FK, value                                                   |
| `hyper_meter_aggregates`   | Pre-computed time buckets  | meter_id, dimension_id, account_id, bucket_size, bucket_start, sum/count/min/max/last |
| `hyper_meter_accounts`     | Account registry           | account_id, type, tier, parent_account_id                                             |
| `hyper_meter_quotas`       | Usage limits               | account_id, dimension_id, period, limit, action                                       |

All tables use proper FK relationships, every one `ON DELETE CASCADE` — a
dimension without its meter, or an aggregate without its dimension, is not a row
anyone can read. Admin can CRUD all models with inline editing.

The seven `Model` classes in `hyperdjango/metering.py` are the only description
of this schema: `hyper setup` reads them, and `MeterEngine.ensure_tables()`
builds the same tables from the same models, so an application gets one schema
whichever way it provisions. `hyper_meter_events`, `hyper_meter_event_values`
and `hyper_meter_aggregates` carry `BIGSERIAL` keys and `BIGINT` foreign keys,
because they are the tables that grow one row per billable request.

## API Reference

### MeterEngine

| Method                                                                              | Description                                                          |
| ----------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `ensure_tables()`                                                                   | Create every metering table + its indexes from the models            |
| `define_meter(name, dimensions, description)`                                       | Define a meter with dimensions                                       |
| `record(meter_name, account_id, dimensions, tenant, idempotency_key, recorded_at)` | Record a multi-dimensional event, written before it returns          |
| `record_buffered(meter_name, account_id, dimensions, tenant, idempotency_key, recorded_at)` | Record into the write-behind buffer; no event id                  |
| `set_meter_active(meter_name, active)`                                              | Activate/deactivate a meter in every process (`MeterInactiveError` on record) |
| `set_account_active(account_id, active)`                                            | Activate/deactivate a provisioned account in every process           |
| `flush_buffer(wait=True)`                                                           | Write everything buffered; returns the event count                   |
| `flush_before_read(window_end)`                                                     | Flush, refusing a window not yet settled (`WindowNotSettledError`)   |
| `shutdown(timeout=5.0)`                                                             | Stop the flusher, writing what is still buffered                     |
| `query(meter_name, account_id, dimension_name, period, start, end)`                 | Query single dimension                                               |
| `query_multi(meter_name, account_id, dimension_names, period, start, end)`          | Query multiple dimensions                                            |
| `query_hierarchy(meter_name, root_account_id, dimension_name, period, start, end)`  | Query across account hierarchy                                       |
| `query_children(meter_name, parent_account_id, dimension_name, period, start, end)` | Per-direct-child usage breakdown                                     |
| `check_quota(account_id, meter_name, dimension_name, period)`                       | Check the account + every ancestor quota                             |
| `set_quota(account_id, meter_name, dimension_name, period, limit, action)`          | Set quota; `valid_until=` + `next_limit_value=`/`next_action=` name the cap that holds from that instant (checked from the same row, no job) |
| `export_period(meter_name, account_id, period_start, period_end)`                   | One account's usage for a window, every dimension; a read, closes nothing |
| `correct(meter_name, account_id, target, deltas, idempotency_key=, reason=)`        | Signed correction of recorded counter usage (see [Corrections](#corrections)) |
| `reaggregate(meter_name, start, end)`                                               | Rebuild aggregates from events (and corrections)                     |
| `cleanup(retain_events_days, retain_aggregates_days)`                               | Delete old data                                                      |
| `register_hook(hook)`                                                               | Register downstream consumer                                         |

### MeterHook

| Method                             | Description                     |
| ---------------------------------- | ------------------------------- |
| `on_event(ctx)`                    | Called for every recorded event |
| `on_quota_exceeded(ctx, decision)` | Called when quota check fails   |
| `on_correction(outcome)`           | Called once per applied correction, after COMMIT |
| `on_period_close(close)`           | Called when `billing.close_period`, or a `billing.close_recurring` given `engine=`, writes the ledger, with its `PeriodClose` |
