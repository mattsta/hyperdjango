# Assets: declared data products, their lineage, materializations and automation

An **asset** is a named data product -- a table, a file, a model -- declared
in code with the assets it reads (its **lineage**) and produced by a job: its
**materializer**. Each success of that job records a **materialization** --
which asset, which **asset partition**, which run and job, its data and code
versions, its metadata, its **value** and the upstream versions it read -- in
the transaction that finishes the job. A downstream asset can take an
upstream's value as a parameter (Dagster's IO managers). An asset produced elsewhere is **external**: an outside
system reports **observations** of it. **Checks** judge each materialization;
a **blocking** one that fails holds everything downstream. **Staleness** is
computed from versions, **freshness** is a policy, and **automation**
materializes assets -- and starts DAG runs -- when the data they read moves.

The asset graph is stored like DAG definitions, so a scheduler, the CLI and
the front read it without the application's code, and materializing assets
builds a DAG run from it: the [DAGS.md](DAGS.md) machinery -- the run's gate,
trigger rules, clearing, marking, the run page -- applies unchanged.

This page covers declaring assets, partitions, materializing, checks,
staleness and freshness, automation (and DAGs scheduled on data), backfills,
and the catalog -- the CLI, the admin API and the front's `/assets` pages.

## A complete example

A day's orders are loaded into `raw_orders` -- whose value, the day's rows,
`orders_daily` takes as a parameter -- summed into `orders_daily` whenever a
new day lands (checked: every total must be positive, or nothing downstream
reads it), and rolled up with the CRM's accounts into a
`revenue_report` that must be at most a day old; a DAG announces each new
report.

<!-- assets-example: sales/assets.py -->
```python
from datetime import date

from hyperdjango.jobs import (
    AssetContext,
    Automation,
    CheckContext,
    CheckResult,
    DailyPartitions,
    Freshness,
    MaterializeResult,
    OnUpdate,
    asset,
    asset_check,
    current_run,
    dag,
    external_asset,
    job,
)

#: One partition per day from November 1st, 2026 (UTC).
DAYS = DailyPartitions(start=date(2026, 11, 1))

#: Stands in for the warehouse: the rows each table holds, by day.
WAREHOUSE: dict[str, list[dict[str, int | str]]] = {}

crm_accounts = external_asset(
    "crm_accounts", group="sales", description="Accounts the CRM exports nightly"
)


@asset(key="raw_orders", partitions=DAYS, group="sales")
async def raw_orders(ctx: AssetContext) -> MaterializeResult:
    day = ctx.asset_partition
    rows = [{"id": n, "day": day, "amount": 10 * n} for n in range(1, 4)]
    return MaterializeResult(
        value=rows,  # the asset's value: what an asset taking it receives
        metadata={"rows": len(rows)},
        data_version=f"{day}:{len(rows)}",
    )


@asset(
    key="orders_daily",
    ins={"rows": "raw_orders"},  # its value, for the same day (and the dependency)
    partitions=DAYS,
    group="sales",
    code_version="1",
    automation=Automation.eager(),  # a new raw_orders day materializes its day
)
async def orders_daily(
    ctx: AssetContext, rows: list[dict[str, int | str]]
) -> MaterializeResult:
    total = sum(int(row["amount"]) for row in rows)
    WAREHOUSE[f"orders:{ctx.asset_partition}"] = [
        {"day": ctx.asset_partition, "total": total}
    ]
    return MaterializeResult(metadata={"total": total}, data_version=str(total))


@asset_check(asset="orders_daily", blocking=True)
async def totals_are_positive(ctx: CheckContext) -> CheckResult:
    rows = WAREHOUSE[f"orders:{ctx.asset_partition}"]
    return CheckResult(
        passed=all(int(row["total"]) > 0 for row in rows), metadata={"rows": len(rows)}
    )


@asset(
    key="revenue_report",
    deps=["orders_daily", "crm_accounts"],
    group="sales",
    freshness=Freshness(max_lag_seconds=26 * 3600),
)
async def revenue_report(ctx: AssetContext) -> MaterializeResult:
    days = sorted(
        key.split(":", 1)[1] for key in WAREHOUSE if key.startswith("orders:")
    )
    return MaterializeResult(metadata={"days": days}, data_version=",".join(days))


@job(name="sales_announce")
async def announce_report() -> dict[str, str]:
    return {"trigger": current_run().trigger.value}


@dag(name="sales.announce", on_update=OnUpdate("revenue_report"))
def announce() -> None:
    announce_report.node()
```

<!-- assets-example: sales/app.py -->
```python
from hyperdjango import HyperApp
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue

from sales.assets import (
    announce,
    crm_accounts,
    orders_daily,
    raw_orders,
    revenue_report,
)

app = HyperApp(title="Sales", database=get_setting("DATABASE_URL"))

sales = JobQueue(app.db, name="sales")
for declared in (crm_accounts, raw_orders, orders_daily, revenue_report):
    sales.asset(declared)  # with its checks: written to jorb_asset at start
sales.dag(announce)
sales.install(app)  # workers, and the scheduler that evaluates automation
```

```bash
uv run hyper setup --app sales.app:app
uv run hyper start --app sales.app:app
uv run hyper jobs assets materialize raw_orders --partition 2026-11-01
uv run hyper jobs assets observe crm_accounts --data-version 2026-11-01
uv run hyper jobs assets materialize revenue_report
uv run hyper jobs assets backfill raw_orders \
    --start 2026-11-02T00:00:00+00:00 --end 2026-11-03T00:00:00+00:00 \
    --missing-only --max-active-runs 2
uv run hyper jobs assets show orders_daily
```

What it does:

- **`@asset`** declares the asset and registers its materializer as the job
  `asset:<key>` -- durable execution, retries, timeouts, queues and limits
  apply as to any job. The function is called with an `AssetContext`: the
  partition it materializes and that partition's time window, its declared
  code version, the upstream partitions it reads and their latest versions
  (`ctx.inputs`). It answers a `MaterializeResult` (or None). A `Job`
  subclass reads the same as `self.require_asset()` (a check:
  `self.require_check()`; `require_asset()` / `require_check()` in code it
  calls), which answers it typed or refuses by name (`NoAssetContext`) in a
  job that is not that materializer or check; `self.asset` and
  `current_asset()` are the untyped `AssetContext | CheckContext | None`.
- **`sales.asset(...)`** writes the asset, its edges and its checks when the
  queue starts (`sync_assets`). The graph it would leave is checked first: a
  dependency on an undeclared asset, a mapping its two sides cannot carry and a
  cycle are refused by name, and nothing is written.
- **Materializing `raw_orders` for 2026-11-01** builds ONE DAG run from the
  graph (`raw_orders`, on the asset's queue); its success records a
  materialization of that partition with its metadata, data version and
  value (the day's rows).
- **`ins={"rows": "raw_orders"}`** makes `raw_orders` a dependency of
  `orders_daily` and hands its `rows` parameter the value of `raw_orders`'s
  latest materialization of the same day, typed by the annotation, read when
  the materializer's job is claimed -- see
  [Values between assets](#values-between-assets).
- **`Automation.eager()`**: the next scheduler pass sees the new
  `raw_orders` day and starts a run materializing `orders_daily` for the same
  day (the identity mapping between two daily assets) -- once, however many
  schedulers evaluate it. That run's `totals_are_positive` node runs after
  `orders_daily`; a failure would dead-letter it, mark the materialization
  `failed` and hold it from everything downstream.
- **The external `crm_accounts`** has no materializer: its observation (data
  version `2026-11-01`) is what `revenue_report` reads. Observing it again
  with another data version makes `revenue_report` **stale**.
- **`revenue_report`** reads every `orders_daily` partition (an
  unpartitioned asset over a partitioned one reads ALL of it) and the CRM's
  latest observation. Its **freshness policy** expects it at most 26 hours
  old: past that a freshness miss is recorded once, counted and alerted on.
- **`@dag(on_update=OnUpdate("revenue_report"))`** schedules a DAG on data
  (Airflow's datasets): each new `revenue_report` materialization starts one
  `sales.announce` run, trigger `automation`.
- **The backfill** walks the two days in its range, at most two runs live,
  only the days never materialized (`--missing-only`); each new day starts its
  `orders_daily` through eager automation.

`services/pyjobby/pyjobby_tests/test_assets_page_example.py` imports these
two files from this page, syncs them, runs the materializations, the eager
automation, the check, the observation, the report and its DAG on a worker,
makes the report stale, and backfills the missing days.
`pyjobby_tests/test_inline_page_examples.py` materializes the same assets
without a worker -- `materialize_inline` ([Testing](#testing-materializations)).

## Declaring assets

```python
@asset(
    key="orders_daily",  # default: the function's or class's name
    deps=["raw_orders", AssetDep("fx_rates", ALL)],  # keys, @assets, AssetDeps
    group="sales",  # how the catalog groups it
    description="...",
    partitions=DailyPartitions(start=date(2026, 1, 1)),
    code_version="2",  # bump it: it and its downstream go stale
    freshness=Freshness(max_lag_seconds=26 * 3600),
    automation=Automation.eager(),
)
async def orders_daily(ctx: AssetContext) -> MaterializeResult: ...


@asset(key="model_scores", deps=["orders_daily"])
class ModelScores(Job):  # a Job subclass: DXE steps, self.require_asset()
    async def task(self) -> MaterializeResult:
        rows = await self.step("score", score, self.require_asset().asset_partition)
        return MaterializeResult(metadata={"rows": rows})
```

- An asset key is 1-128 letters, digits, `_` or `-`; its materializer job is
  `asset:<key>`, a check's `asset_check:<key>:<name>`. A key another
  declaration holds is refused (`DuplicateAssetKey`).
- `external_asset(key, ...)` declares an asset produced elsewhere: no
  materializer; its events are observations (`hyper jobs assets observe`,
  `POST /api/assets/{key}/observations`) and materializations recorded by a
  job declaring it as an **outlet**: `@job(outlets=["orders_export"])` (or
  `outlets = ("orders_export",)` on a Job subclass) records a materialization
  of each outlet asset in the statement that finishes every run of the job.
  An outlet that names no declared asset dead-letters the job before it runs.
- A materializer answering anything but a `MaterializeResult` (or None) is
  dead-lettered once, by name -- the work ran; a retry would answer the same.
- A materializer that fails is retried like any job; only its success records
  a materialization, so a retried materializer records ONE.

Lineage: `hyper jobs assets lineage KEY [--no-upstream] [--no-downstream]`,
`GET /api/assets/{key}/lineage`, and the asset's page.

A materializer's parameters after its context (a function's `ctx`; a Job
subclass's `self`) are what the worker hands it, and nothing else:

- **upstream values**, the parameters named in `ins=` ([below](#values-between-assets));
- **resources**, by annotation, exactly as for a job's task
  ([writing-jobs.md](writing-jobs.md#resources-and-large-results)): a
  parameter annotated with a client's type is injected from the queue's
  providers when the job is claimed -- a function asset as much as a Job
  subclass, and an `@asset_check` function too:

```python
@asset(key="prices", deps=["raw_orders"])
async def prices(ctx: AssetContext, api: PricingApi) -> MaterializeResult:
    return MaterializeResult(value=await api.today(ctx.asset_partition))
```

  A resource nothing provides dead-letters the materializer before it runs,
  naming the parameter and the type (`ResourceUnavailable`); a test hands its
  fake with `materialize_inline(..., resources={PricingApi: FakeApi()})`.

A parameter that is neither, without a default, is refused at declaration by
name, as is a function with no positional first (context) parameter.

## Values between assets

An asset's VALUE is what its materializer answers as
`MaterializeResult(value=...)` -- any JSON value. It is kept as the
materializer job's result AND on the materialization (`jorb_asset_event
.value`), so it outlives the job (whose retention is its own) for as long as
the materialization does -- a partition's newest one always. A downstream
asset takes it by naming a parameter for it:

```python
@asset(key="raw_orders", partitions=DAYS, result_store=StoredResults(default_storage()))
async def raw_orders(ctx: AssetContext) -> MaterializeResult:
    rows = await load(ctx.partition_window)
    return MaterializeResult(value=rows, data_version=str(len(rows)))


@asset(key="orders_daily", partitions=DAYS, ins={"rows": "raw_orders"})
async def orders_daily(ctx: AssetContext, rows: list[Order]) -> MaterializeResult:
    return MaterializeResult(value={"total": sum(o.amount for o in rows)})
```

- **The carrier is `MaterializeResult(value=...)`**, beside the metadata and
  data version it already carried, not a plain `return rows`: a materializer's
  answer has three parts, one object keeps them together, and a plain value
  returned by mistake (a dict meant as metadata) is refused by name (the
  job dead-lettered once: `answers a MaterializeResult (or None)`) instead of
  silently becoming the asset's value. `value=None` (the default) is no value.
  A value with no JSON form (NaN, a datetime, bytes, a set, a non-str key)
  is refused where `MaterializeResult(value=...)` is built -- `ResultRefused`
  (a `ValueError`) naming `MaterializeResult(value=...)`, the check a job's
  result is held to -- so the materializer fails there, before anything is
  recorded. It is the refusal of the job's answer, not a failure a retry
  could fix: the job is dead-lettered once (`the task built a result that
  cannot be stored as JSON (...)`), whatever attempts it declares, and the
  task is not run again -- as a job result refused at its write is. The same
  holds for `MaterializeResult(metadata=...)` and `CheckResult(metadata=...)`.
- **`ins={"param": "upstream"}`** (a key, or the `@asset`) hands `param` the
  value of `upstream`'s LATEST materialization for the partition this one
  reads, through the dependency's partition mapping -- the binding a DAG node
  gets from an upstream passed as an argument (`{"$node": name}`), resolved
  from the asset's materializations rather than the run's nodes, so a
  downstream materialized on its own reads the upstream's newest value. A
  DAG node takes an asset's value the same way with `asset_value("key")`
  ([DAGS.md](DAGS.md#data-flow-results-by-node)). Named
  in `ins=` only, `upstream` becomes a dependency (default mapping); name it
  in `deps=` too to give the dependency a mapping.
- **Typed** through the platform's validation engine by the parameter's
  annotation, as a bound DAG result is: a dict arrives as a `BaseModel`
  parameter's model; a value that does not fit dead-letters the materializer
  before it runs, naming the parameter, the upstream and the materialization
  (`BindingRefused`).
- **Lineage**: the materialization each value came from is recorded with
  the new materialization, as that input's `value_event_id`
  (`jorb_asset_event_input`, beside the upstream event and data version
  staleness compares). A DAG node's `asset_value(...)` argument records its
  materialization with the node's job (`jorb_node_asset_value`), shown on
  the run's page and API ([DAGS.md](DAGS.md#data-flow-results-by-node)).
- **One materialization's value**: the dependency must read ONE upstream
  partition -- an unpartitioned upstream, an identity mapping, or a
  time-window offset between equal partitions definitions (`time_window_mapping(-1)`:
  yesterday's). A dependency reading several (an unpartitioned asset over a
  daily one, a weekly over a daily) is refused by name when the graph syncs
  (`AssetGraphRefused`): read those partitions from your storage in the
  materializer instead.
- **A blocking check gates the value.** The latest materialization's value
  is handed on only when its blocking checks passed (or it has none): one
  whose blocking check FAILED -- or has not answered yet (`pending`) -- is
  the materialization automation does not read either, and a downstream
  materialized on its own is refused rather than handed it. Re-running the
  check until it passes, or a new materialization that passes, releases it.
  Inside one materialization run the check sits between the two nodes, so
  the downstream waits for it.
- **Refused by name before the materializer runs** (its job dead-lettered
  once, `AssetValueRefused`): an upstream partition with no materialization,
  a latest materialization whose blocking check failed or has not answered,
  one that carries no value (`value=None`, or an older materializer), a
  stored value whose object is gone or changed.
- **Large values** go through the upstream asset's
  `@asset(result_store=StoredResults(storage))` -- the store, pointer, SHA-256
  check and retention sweep jobs and DAG nodes use ([DAGS.md](DAGS.md#data-flow-results-by-node)):
  the job's result and the materialization carry only the pointer
  `{"$stored": id}`, and the stored row is held by the materialization as well
  as the job, so retention deletes the object only once neither is left. The
  reader (the downstream's worker) must declare the store -- import the
  module declaring the upstream asset.
- **Tests** pass values the same way: `materialize_inline(["raw_orders",
  "orders_daily"], partitions=[...])` runs the real claim, so the downstream
  receives the upstream's value exactly as on a worker.

## Partitions

| Definition | Partitions | Key |
| --- | --- | --- |
| `HourlyPartitions(start, timezone)` | one per real hour from `start` | `2026-11-01T01:00-04:00` (local start with its offset) |
| `DailyPartitions(start, timezone)` | one per local day | `2026-11-01` |
| `WeeklyPartitions(start, timezone)` | seven local days from `start` | the week's first day |
| `MonthlyPartitions(start, timezone)` | one per local month (`start` a 1st) | the month's first day |
| `StaticPartitions(["eu", "us"])` | the declared set | the key |
| `DynamicPartitions("customers")` | keys added at run time | the key |
| `MultiPartitions(day=..., region=...)` | the product | `2026-11-01\|eu` (dimension-name order) |

- A time-window asset has a partition for each window that has ENDED: a
  partition whose window is still open is refused by name (`window that has not
  ended yet`). A day, week or month is a local calendar period, so a
  daylight-saving day is 23 or 25 hours; an hour is a real hour, so a fall-back
  day has 25 hourly partitions (`01:00-04:00` and `01:00-05:00`) and a
  spring-forward day 23. Every key parses back to its partition and renders
  back to itself; anything else is refused.
- Static and dynamic keys are 1-255 characters with no control character and
  no `|`. Dynamic keys are rows (`jorb_asset_partition`): `hyper jobs assets
  add-partitions customers acme bolt`, `POST /api/asset-partitions/{name}`.
- `ctx.asset_partition` is the key, `ctx.partition_window` its window (`start`
  and `end` instants) for a time-window or a multi definition with a time
  dimension.

A dependency maps a downstream partition to the upstream partitions it reads:

| Mapping | Reads | Default when |
| --- | --- | --- |
| `IDENTITY` | the same key | both sides partitioned the same way |
| `time_window_mapping(offset)` | the upstream windows overlapping the downstream window, shifted by `offset` downstream windows (`-1`: the day before) | both sides time windows (offset 0) |
| `ALL` | every upstream partition | the upstream or the downstream is unpartitioned |

Any other pair needs its mapping declared (`AssetDep("key", ALL)`).

## Materializing

```python
dag_id = await sales.materialize(raw_orders, orders_daily, partition="2026-11-01")
```

```bash
hyper jobs assets materialize raw_orders orders_daily --partition 2026-11-01
```

`POST /api/assets/materialize` (`{"keys": [...], "partition": "..."}`) and the
asset page's button do the same. A selection is materialized as ONE DAG run
built from the graph:

- a node per selected asset (named by its key), on the asset's queue, in
  dependency order -- the edges between selected assets;
- a node per check of each selected asset (`<key>:<check>`), after it; a
  BLOCKING check is also an upstream of every selected asset downstream of
  its asset;
- no definition: the run carries its spec (its page draws the graph that ran),
  its partition (`jorb_dag.asset_partition`) and its trigger (`manual`,
  `backfill`, `automation`); a time-window partition's run is FOR its window
  (`interval_start`/`interval_end` the window, `logical_at` its end).

Assets in one run share one partitions definition (refused by name otherwise),
and an external asset is refused. Clearing, rerunning, marking and cancelling
the run are the DAG verbs ([DAGS.md § Operating](DAGS.md#operating)): a
cleared asset node materializes again (a new materialization); a node MARKED
finished records none.

What is recorded, for each success (`hyper jobs assets history KEY`,
`GET /api/assets/{key}/events`): the asset, partition, kind
(`materialization`), the job and run, the data version, metadata and value the
materializer answered, the asset's code version, the check status of its
blocking checks (`none`, `pending`, `passed`, `failed`) and -- in
`jorb_asset_event_input` -- each upstream partition it read with that
partition's latest event and data version then, and the materialization
whose value it took (`value_event_id`). Every fact the catalog filters on is
a column; the metadata is a payload shown as it is, and the value one kept
as it is for the assets that take it. `GET /api/assets/{key}/events` (and
the asset's page, and `asset_events()`) show each event's `value` as it is
kept -- inline, or the pointer `{"$stored": id}` with its row described in
`value_stored` (store, path, size, SHA-256, settled; the object is not read,
as on a job's page) -- and its `inputs`, each upstream read with the event
then and the `value_event_id` its value came from. The value itself reads back
whole from `value_url`, `GET /api/assets/{key}/events/{id}/value` (the
page's "read it" link): through the EVENT, not its job, so it still reads
after job retention deleted the materializer's job (the event holds its
stored row) -- an inline value as it is, a stored one from its store,
checked against its size and SHA-256: a changed object is a 409, a missing
one (or no such event of the asset) a 404, the unified error body either way.
`null` for an event carrying no value.

A materializer -- a function or a Job subclass -- is handed its clients as
any task is, a parameter annotated with the client's type provided by the
queue (`queue.provide(Warehouse, ...)`; [Declaring assets](#declaring-assets)),
beside the upstream values it takes:

```python
@asset(key="orders_daily", ins={"rows": "raw_orders"}, partitions=DAYS)
class OrdersDaily(Job):
    async def task(self, rows: list[Order], wh: Warehouse) -> MaterializeResult: ...
```

### Testing materializations

```python
runs = await materialize_inline(
    ["raw_orders", "orders_daily"],
    partitions=["2026-11-01", "2026-11-02"],
    resources={Warehouse: FakeWarehouse()},
)
```

`hyperdjango.jobs.testing.materialize_inline` writes the assets and every
declared asset upstream of them, then runs one materialization run per
partition inside the test, on its loop, with the engine's own statements --
each event recorded by the statement finishing its job, checks and all --
and answers the runs ([TESTING.md](TESTING.md#running-jobs-inline)).

## Checks

```python
@asset_check(asset="orders_daily", blocking=True)
async def totals_are_positive(ctx: CheckContext) -> CheckResult:
    return CheckResult(
        passed=..., severity=CheckSeverity.ERROR, description="...", metadata={...}
    )
```

A check runs after every materialization of its asset, as a node of the
materializing run; `ctx.materialization` is the event it judges. Its answer is
recorded (`jorb_asset_check_result`: passed, severity, description,
metadata) in the statement that finishes its job:

- a **non-blocking** check that fails is recorded and holds nothing;
- a **blocking** check that fails dead-letters its node, naming the check:
  the run fails, every node downstream of the asset in it parks
  (`upstream_failed`), and the materialization's check status is `failed` --
  automation never reads it. Re-running the check (`hyper jobs dead-letters
  retry` on its node) after the data is fixed records a new answer; when it
  passes, the materialization becomes `passed` and the run's gate releases its
  downstream. While a blocking check has not answered the materialization is
  `pending`, and automation waits for it. Its value is held the same way: a
  downstream taking it (`ins=`, a DAG node's `asset_value(...)`) is refused
  by name while it is `failed` or `pending`.

`hyper jobs assets checks KEY [--check NAME]`, `GET /api/assets/{key}/checks`.

## Staleness and versions

Staleness is computed, never stored. A partition's latest materialization is
**stale** when:

- the asset's declared `code_version` is not the one it was made under; or
- an upstream partition it read has a newer event with ANOTHER data version
  (an upstream re-materialized with the same data version is not a change; an
  upstream with no data versions compares by event).

An asset with a stale partition makes every asset downstream of it stale
(`upstream <key> stale`). `hyper jobs assets list --stale`, the catalog's
`stale` badge, and each partition's status on the asset's page say which and
why.

## Freshness

`Freshness(max_lag_seconds=)` expects the asset to have been materialized
(any partition) within that many seconds. It is one `jobs.asset_freshness`
deadline on the platform's ledger (`hyperdjango.deadlines`), fired by the
monitor: when the asset is late a **freshness miss** is recorded ONCE for
that lateness (`jorb_asset_freshness_miss`), counted
(`hyperdjango_jobs_asset_freshness_missed_total`, alert
`JobsAssetFreshnessMissed`) and reported by the doctor (`asset_freshness`);
a materialization makes it fresh again. `hyper jobs assets list --unfresh`,
`hyper jobs assets freshness`, `GET /api/asset-freshness-misses`.

## Automation: assets and DAGs scheduled on data

Every scheduler pass (`hyper jobs scheduler`, or an installed queue's
housekeeping) evaluates each consumer once:

| Condition | Materializes |
| --- | --- |
| `Automation.eager()` | a partition an upstream partition it reads has a newer event for (a time-window asset fed through ALL: its newest partition) |
| `Automation.on_cron("0 6 * * *", timezone=, all_upstreams_updated=)` | on each new tick: its newest partition (time windows), the asset, or each partition (static / dynamic) -- with `all_upstreams_updated`, only once every upstream has an event newer than its own |
| `Automation.missing()` | partitions never materialized, newest first |
| `Automation.stale()` | partitions whose latest materialization is stale -- its code version changed, or an upstream it read has another data version -- once per stale materialization |
| `@dag(on_update=OnUpdate("a", "b", mode="any"))` | a run of the DAG once any (`all`: every one) of the assets has a new event since its last such run (trigger `automation`, params empty) |

- A DAG node takes an asset's value with `asset_value(...)` as an argument
  (`publish.node(report=asset_value("revenue_report"))`): the latest
  materialization's value, resolved at claim exactly as `ins=` resolves it
  -- for a time-partitioned asset, the newest window ended at the run's
  logical instant ([DAGS.md](DAGS.md#data-flow-results-by-node)). A DAG
  started `on_update` of the asset reads the value that started it (or a
  newer one, if another materialization landed first).
- An upstream event whose blocking check FAILED never starts anything: the
  decision is recorded, not fired, with that reason. One whose checks are
  still PENDING is waited for. A partition already materializing is decided
  again after it.
- Each decision is recorded ONCE (`jorb_automation_decision`, keyed
  `automation:<consumer>:<partition>:<what it decided on>`) with its reason,
  and the run it starts carries the same key (`jorb_dag.run_key`): any number
  of schedulers converge on one run per decision. `hyper jobs assets show KEY`
  ("why it did / didn't run") and the asset's page list them.
- At most 100 runs start per consumer per pass; the rest wait for the next.

## Backfills

```python
await sales.backfill_assets(
    raw_orders, start=nov_1, end=nov_30, missing_only=True, max_active_runs=4
)
```

```bash
hyper jobs assets backfill raw_orders --start 2026-11-01T00:00:00+00:00 \
    --end 2026-11-30T00:00:00+00:00 --missing-only --max-active-runs 4
hyper jobs assets backfill sales_by_region --partition eu --partition us
```

`POST /api/assets/backfills` and the asset page's form do the same. An asset
backfill is a `jorb_backfill` row of target `asset`: the selection and the
partitions it walks -- the time windows starting in `[start, end]`, the ones
named, or every one -- topped up by every scheduler pass at most
`max_active_runs` live, resumed from the row after a restart, one run per
partition keyed `backfill:<id>:<partition>` (never started twice).
`--missing-only` materializes only the partitions never materialized,
`--stale-only` the missing and the stale. Progress: `hyper jobs dags
backfills`, `/backfills`; cancel with `dags cancel-backfill ID`.

## The catalog

| Surface | |
| --- | --- |
| `hyper jobs assets list [--group G] [--stale] [--unfresh]` | every asset: partitions materialized of all, last materialization, freshness, staleness, check failures |
| `hyper jobs assets show KEY` | one asset: lineage, checks, newest events (each with its value and inputs, as `history` prints them), automation decisions |
| `hyper jobs assets partitions KEY [--offset] [--limit]` | a page of partitions, newest first, each `missing`, `materialized`, `stale`, `check_failed`, `check_pending` or `materializing` |
| `hyper jobs assets history KEY [--partition P]` | materializations and observations, then each one's value (an inline one cut at 160 characters, a stored one as its row -- store, path, size, SHA-256 -- and the route reading it back) and the upstream versions it read (`upstream[partition] @ event, value from event`); `--json` has them whole |
| `hyper jobs assets lineage KEY` | the graph up and down |
| `hyper jobs assets checks KEY` | check answers |
| `/assets`, `/assets/{key}` | the catalog page; one asset's page (detail, partition grid paged for any number of partitions, materialize and backfill for an operator) |

Every read is `jobs.view`, every act (`materialize`, `backfill`, `observe`,
`add-partitions`) `jobs.operate` -- the front's roles and API key scopes
([ADMIN_TOOLS.md](ADMIN_TOOLS.md)); the page's actions send the CSRF token.
Every `--json` and `/api/assets...` answer is the same record.

## What it reports

- Metrics: `hyperdjango_jobs_asset_events_total{kind}`,
  `hyperdjango_jobs_asset_checks_total{outcome=passed|failed|blocked}`,
  `hyperdjango_jobs_asset_freshness_missed_total`,
  `hyperdjango_jobs_automation_decisions_total{condition,fired}`; per-asset
  numbers are the catalog's, never a label.
- Doctor (`hyper jobs doctor`): `asset_freshness`, `asset_checks`,
  `asset_automation` (a consumer whose cursor stands behind its upstreams'
  events: nothing evaluates automation).
- Alerts: `JobsAssetFreshnessMissed`, `JobsAssetCheckBlocked`; runbooks in
  [OPERATIONS.md](OPERATIONS.md#runbook-an-asset-is-stale-or-late).
- Retention: the monitor ages out events no partition points at as its
  newest (with their inputs and check answers), automation decisions and
  freshness misses past `--retention-days`; a partition's newest
  materialization is kept.

## Coming from Dagster or Airflow

The short version is below; [COMING_FROM_DAGSTER.md](COMING_FROM_DAGSTER.md)
and [COMING_FROM_AIRFLOW.md](COMING_FROM_AIRFLOW.md) map every concept and
translate a typical project.

| Dagster / Airflow | Here |
| --- | --- |
| `@asset`, `deps=`, `AssetKey` | `@asset(key=, deps=)`; keys are flat (`orders_daily`) |
| `AssetSpec` / source asset, `observe` | `external_asset`; `hyper jobs assets observe` |
| `MaterializeResult(metadata=, data_version=)` | the same name, plus `value=` (the asset's value) |
| `DailyPartitionsDefinition` and friends | `DailyPartitions`, `HourlyPartitions`, `WeeklyPartitions`, `MonthlyPartitions`, `StaticPartitions`, `DynamicPartitions`, `MultiPartitions` |
| `TimeWindowPartitionMapping`, `AllPartitionMapping` | `time_window_mapping(offset)`, `ALL`, `IDENTITY` |
| `@asset_check(blocking=True)` | the same; a failure holds the downstream through the run's trigger rules |
| `AutomationCondition.eager()` / `on_cron` / `on_missing` | `Automation.eager()` / `on_cron(...)` / `missing()` |
| `FreshnessPolicy` | `Freshness(max_lag_seconds=)` |
| code version / data version / stale | the same, computed |
| asset job / `materialize([...])` | `queue.materialize(...)`: one DAG run from the graph |
| `materialize([...])` in a test, `execute_in_process` | `materialize_inline([...], partitions=, resources=)`, `run_dag_inline` (`hyperdjango.jobs.testing`) |
| resources (`ConfigurableResource`), test overrides | a parameter typed with the client -- of a function asset, a check, a Job's task -- `queue.provide(Type, provider)`; `resources={Type: fake}` |
| IO managers, `def downstream(upstream)` / `ins=` | `MaterializeResult(value=...)` + `@asset(ins={"param": "upstream"})`, large values through `@asset(result_store=StoredResults(storage))` |
| Airflow `Dataset` outlets, `schedule=[Dataset(...)]` | `@job(outlets=[...])`, `@dag(on_update=OnUpdate(...))` |
