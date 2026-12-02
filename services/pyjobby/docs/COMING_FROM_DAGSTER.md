# Coming from Dagster

If you model your pipelines as Dagster assets, the job engine reads the same
way: `@asset` declares a data product and the assets it depends on, its
partitions, its code version, its freshness policy and its automation;
`@asset_check` judges each materialization; `MaterializeResult` carries the
metadata, the data version and the asset's value, which a downstream asset
takes as a parameter (`ins=`, the IO manager's load); `materialize_inline` is
`materialize()` in a test. What changes is underneath: an asset's materializer is a durable job in
PostgreSQL, so retries, timeouts, checkpointed steps, queues and limits apply
to it as to any job, and every materialization is recorded in the
transaction that finishes it -- exactly once, however often it was retried.

This page maps Dagster's concepts onto the engine's, translates a typical
Dagster project, and says how the parts Dagster has and the engine
deliberately does not are done here instead. Every example of ours on this
page is executed by `pyjobby_tests/test_coming_from_dagster_examples.py`,
from the page itself.

## Concepts, side by side

| Dagster | Here | Notes |
| --- | --- | --- |
| `@asset` | `@asset(key=..., deps=[...])` on a function taking an `AssetContext` (then its upstream values and resources), or on a `Job` class | Its materializer is registered as the job `asset:<key>`. Keys are flat (`orders_daily`). [Declaring assets](ASSETS.md#declaring-assets) |
| Asset dependencies, lineage | `deps=["raw_orders", AssetDep("fx_rates", ALL)]` | `hyper jobs assets lineage KEY`, and the asset's page. A dependency on an undeclared asset or a cycle is refused before anything is written. |
| `MaterializeResult(metadata=, data_version=)`, an asset's returned value | the same name; `MaterializeResult(value=...)` is the asset's value | Recorded with the run, the job, the code version and the upstream versions read. [Materializing](ASSETS.md#materializing) |
| `AssetObservation`, source and external assets | `external_asset(key)`; `hyper jobs assets observe KEY --data-version V`, `POST /api/assets/{key}/observations` | A job that produces it declares `@job(outlets=[key])`. |
| Partitions: `DailyPartitionsDefinition` and the rest | `HourlyPartitions`, `DailyPartitions`, `WeeklyPartitions`, `MonthlyPartitions`, `StaticPartitions`, `DynamicPartitions`, `MultiPartitions` | A partition is called an **asset partition** here; `ctx.asset_partition` is its key and `ctx.partition_window` its window. [Partitions](ASSETS.md#partitions) |
| Partition mappings | `IDENTITY`, `time_window_mapping(offset)`, `ALL` | |
| Materialize, partition backfill | `hyper jobs assets materialize KEYS --partition P`, `queue.materialize(...)`; `hyper jobs assets backfill KEYS --start --end [--missing-only] [--stale-only]` | A selection is one DAG run built from the asset graph. [Backfills](ASSETS.md#backfills) |
| `@asset_check(blocking=True)`, `AssetCheckResult` | `@asset_check(asset=..., blocking=True)` answering `CheckResult` | A blocking failure holds everything downstream until a re-run check passes. [Checks](ASSETS.md#checks) |
| `FreshnessPolicy` | `Freshness(max_lag_seconds=...)` | A miss is recorded once, counted and alerted on. [Freshness](ASSETS.md#freshness) |
| Declarative automation: `AutomationCondition.eager()`, `on_cron`, `on_missing` | `Automation.eager()`, `Automation.on_cron(...)`, `Automation.missing()`, `Automation.stale()` | Evaluated by every scheduler pass; each decision recorded once, with its reason. [Automation](ASSETS.md#automation-assets-and-dags-scheduled-on-data) |
| `code_version`, data versions, stale assets | `@asset(code_version=...)`, `MaterializeResult(data_version=...)`; `hyper jobs assets list --stale` | Staleness is computed, never stored. [Staleness](ASSETS.md#staleness-and-versions) |
| Ops, graphs, jobs (non-asset) | jobs, `@dag`, DAG runs | A DXE `step` inside a job is a finer, checkpointed unit than an op. [DAGs](DAGS.md) |
| Run config, `Config` classes | `@dag(params=Model)`; a task's typed parameters | Validated by type wherever a run is created, and read back as that type: `self.run.params` (`require_run().params_as(Model)` for a type checker). [Typed params](DAGS.md#typed-params) |
| Schedules | `queue.schedule(dag_or_job, cron=..., timezone=...)`; `Automation.on_cron(...)` for an asset | [Recurring scheduler](RECURRING_SCHEDULER.md) |
| Sensors (custom) | a `Sensor` job with a `poke()` | Holds no worker between pokes. [Sensors](DAGS.md#sensors-and-waiting-without-a-worker) |
| Asset sensors, multi-asset sensors | `@dag(on_update=OnUpdate("a", "b", mode="all"))`; `Automation.eager()` | |
| Run status sensors, `run_failure_sensor` | `@dag(on_finished=..., on_failed=...)`; a job's `on_failure` hook | Enqueued once, in the transaction that stores the outcome. [Run policies](DAGS.md#run-policies-callbacks-slas-run-timeout) |
| Retry policies (`RetryPolicy`, `Backoff`) | `max_attempts=`, `retry_delay_seconds=`, `retry_strategy=`; `retry_on`, `idempotent` on a `Job` class | [Retries](writing-jobs.md#retries-and-failure) |
| Run coordinator, op concurrency limits, tag concurrency | queue limits, declared `JobQueue(..., max_active_jobs=N, rate_limit=R, lane_limits=True)` or set live with `hyper jobs queues limits Q --max-active-jobs N --rate-limit R --lane-limits`; `@dag(max_active_runs=..., max_active_jobs=...)` | [Concurrency](#concurrency-is-queues-and-run-limits) |
| Resources (`ConfigurableResource`), test overrides | a parameter annotated with the client's type -- of a function asset (`def asset(ctx, api: Api)`), a check, a Job's task; `queue.provide(Type, provider)`; `resources={Type: fake}` in a test | [Resources](writing-jobs.md#resources-and-large-results) |
| IO managers: a returned value, `def downstream(upstream)`, `AssetIn` | `MaterializeResult(value=...)`; `@asset(ins={"param": "upstream"})`; a DAG node's `asset_value("upstream")`; `@asset(result_store=StoredResults(storage))` for large values (`@job` / `@dag(result_store=...)` for jobs and DAG nodes) | [IO managers are values and result stores](#io-managers-are-values-and-result-stores) |
| `materialize()`, `execute_in_process` in a test | `materialize_inline(...)`, `run_dag_inline(...)`, `run_inline(...)`; `drive_inline(dag_id)` for a run automation, a backfill or a schedule created | [Testing](#testing-materialize-is-materialize_inline) |
| Re-execute from failure | `hyper jobs dags rerun RUN --only-failed`, `hyper jobs dags clear RUN --node N`; `hyper jobs jobs fork ID --from-step S` | A job resumes from the step that failed, with completed steps kept. |
| Run history | `hyper jobs dags runs`, `hyper jobs assets history KEY`, `hyper jobs jobs history ID` | |
| Code locations, `Definitions` | the queue declarations in your application: `queue.asset(...)`, `queue.dag(...)`, `queue.schedule(...)`, `queue.provide(...)` | [Code locations](#code-locations-are-your-application) |
| The Dagster UI: asset catalog, lineage, partitions, backfills | `/assets`, `/assets/{key}`, `/dags`, `/dag-runs/{id}`, `/backfills` on the front | [The catalog](ASSETS.md#the-catalog) |
| Alerts | the shipped Prometheus rules (`JobsAssetFreshnessMissed`, `JobsAssetCheckBlocked`, ...) | [Operating it](#operating-it) |

## A typical Dagster project, translated

A weather service's readings are pulled once a day into `raw_readings`
through an API client, summarised into `daily_summary` as soon as a day
lands (checked: a mean temperature outside -60..60 holds everything
downstream), and rolled up into a `climate_report` expected at most a day
old; each new report is exported -- too big for a row, so through an IO
manager -- and published.

### In Dagster

<!-- doc-example: illustrative — Dagster's API, shown for comparison; not run here -->
```python
import dagster as dg

days = dg.DailyPartitionsDefinition(start_date="2026-11-01")


class WeatherApi(dg.ConfigurableResource):
    base_url: str

    def readings(self, day: str) -> list[dict]: ...


@dg.asset(
    partitions_def=days,
    group_name="weather",
    automation_condition=dg.AutomationCondition.on_cron("0 1 * * *"),
)
def raw_readings(context: dg.AssetExecutionContext, api: WeatherApi) -> list[dict]:
    rows = api.readings(context.partition_key)
    context.add_output_metadata({"stations": len(rows)})
    return rows  # stored by the readings IO manager


@dg.asset(
    partitions_def=days,
    group_name="weather",
    code_version="1",
    automation_condition=dg.AutomationCondition.eager(),
)
def daily_summary(
    context: dg.AssetExecutionContext, raw_readings: list[dict]
): ...  # raw_readings: the same day's rows, loaded by the IO manager


@dg.asset_check(asset=daily_summary, blocking=True)
def temperatures_plausible(context) -> dg.AssetCheckResult: ...


@dg.asset(
    deps=[daily_summary],
    group_name="weather",
    freshness_policy=dg.FreshnessPolicy(maximum_lag_minutes=26 * 60),
)
def climate_report(context): ...


@dg.op(out=dg.Out(io_manager_key="reports_io"))
def export_report() -> list[dict]: ...


@dg.op
def publish_report(rows: list[dict]) -> list[str]: ...


@dg.job
def publish():
    publish_report(export_report())


@dg.asset_sensor(asset_key=dg.AssetKey("climate_report"), job=publish)
def on_new_report(context, event):
    return dg.RunRequest()


defs = dg.Definitions(
    assets=[raw_readings, daily_summary, climate_report],
    asset_checks=[temperatures_plausible],
    jobs=[publish],
    sensors=[on_new_report],
    resources={
        "api": WeatherApi(base_url="https://weather.example/api"),
        "io_manager": dg.UPathIOManager(...),
        "reports_io": dg.UPathIOManager(...),
    },
)
```

### Here

The assets and the publishing DAG, one module:

<!-- dagster-example: weather/assets.py -->
```python
from dataclasses import dataclass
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
    dag,
    job,
)
from hyperdjango.jobs.stored_results import StoredResults
from hyperdjango.storage import default_storage

#: One partition per day from November 1st, 2026 (UTC).
DAYS = DailyPartitions(start=date(2026, 11, 1))

#: Stands in for the warehouse the daily summaries are rolled up from.
WAREHOUSE: dict[str, list[dict[str, str | float]]] = {}

#: The readings' IO manager: values kept in the platform's storage, a pointer
#: on the job and the materialization.
READINGS = StoredResults(
    default_storage(), name="weather_readings", prefix="weather/readings"
)


@dataclass
class WeatherApi:
    """The weather service's client: a resource, one per process."""

    base_url: str

    async def readings(self, day: str) -> list[dict[str, str | float]]:
        # stands in for GET {base_url}/readings?day=...
        return [
            {"station": "north", "celsius": 4.5},
            {"station": "south", "celsius": 9.5},
        ]


@asset(
    key="raw_readings",
    partitions=DAYS,
    group="weather",
    automation=Automation.on_cron("0 1 * * *"),  # the newest day, each night
    result_store=READINGS,
)
async def raw_readings(ctx: AssetContext, api: WeatherApi) -> MaterializeResult:
    day = ctx.asset_partition
    rows = await api.readings(day)  # api: a resource, injected by its type
    return MaterializeResult(
        value=rows,  # the asset's value, through READINGS
        metadata={"stations": len(rows)},
        data_version=f"{day}:{len(rows)}",
    )


@asset(
    key="daily_summary",
    ins={"rows": "raw_readings"},  # the same day's readings (and the dependency)
    partitions=DAYS,
    group="weather",
    code_version="1",
    automation=Automation.eager(),  # a new raw_readings day summarises that day
)
async def daily_summary(
    ctx: AssetContext, rows: list[dict[str, str | float]]
) -> MaterializeResult:
    mean = sum(float(row["celsius"]) for row in rows) / len(rows)
    summary: dict[str, str | float] = {"day": str(ctx.asset_partition), "mean": mean}
    WAREHOUSE[f"summary:{ctx.asset_partition}"] = [summary]  # for the rollup
    return MaterializeResult(
        value=summary, metadata={"mean_celsius": mean}, data_version=f"{mean:.2f}"
    )


@asset_check(asset="daily_summary", blocking=True)
async def temperatures_plausible(ctx: CheckContext) -> CheckResult:
    mean = ctx.materialization.metadata["mean_celsius"]
    return CheckResult(passed=-60 < float(mean) < 60, metadata={"mean": mean})


@asset(
    key="climate_report",
    deps=["daily_summary"],  # every day: an unpartitioned asset reads them all
    group="weather",
    freshness=Freshness(max_lag_seconds=26 * 3600),
)
async def climate_report(ctx: AssetContext) -> MaterializeResult:
    days = sorted(
        key.split(":", 1)[1] for key in WAREHOUSE if key.startswith("summary:")
    )
    return MaterializeResult(metadata={"days": days}, data_version=",".join(days))


#: The IO manager: results kept in the platform's storage, a pointer in the row.
REPORTS = StoredResults(
    default_storage(), name="weather_reports", prefix="weather/reports"
)


@job(name="weather_export", result_store=REPORTS)
async def export_report() -> list[dict[str, str | float]]:
    days = sorted(key for key in WAREHOUSE if key.startswith("summary:"))
    return [row for key in days for row in WAREHOUSE[key]]


@job(name="weather_publish")
async def publish_report(rows: list[dict[str, str | float]]) -> list[str]:
    return [str(row["day"]) for row in rows]  # rows: read back from the store


@dag(name="weather.publish", on_update=OnUpdate("climate_report"))
def publish() -> None:
    publish_report.node(rows=export_report.node())
```

The application, in place of `Definitions`:

<!-- dagster-example: weather/app.py -->
```python
from hyperdjango import HyperApp
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue

from weather.assets import (
    WeatherApi,
    climate_report,
    daily_summary,
    publish,
    raw_readings,
)

app = HyperApp(title="Weather", database=get_setting("DATABASE_URL"))

weather = JobQueue(app.db, name="weather")
weather.provide(WeatherApi, WeatherApi(base_url="https://weather.example/api"))
for declared in (raw_readings, daily_summary, climate_report):
    weather.asset(declared)  # with its checks
weather.dag(publish)
weather.install(app)  # workers, and the scheduler that evaluates automation
```

```bash
uv run hyper setup --app weather.app:app
uv run hyper start --app weather.app:app
uv run hyper jobs assets materialize raw_readings daily_summary --partition 2026-11-01
uv run hyper jobs assets backfill raw_readings \
    --start 2026-11-01T00:00:00+00:00 --end 2026-11-07T00:00:00+00:00 \
    --missing-only --max-active-runs 2
uv run hyper jobs assets list --stale
```

### What maps to what

- **`Definitions`** is the queue: `weather.asset(...)` writes each asset, its
  edges and its checks when the queue starts, `weather.dag(...)` the DAG, and
  `weather.provide(...)` the resource. The asset graph is stored, so a
  scheduler, the CLI and the front read it without importing your code.
- **Resources.** `raw_readings` names its client by type after its context,
  `api: WeatherApi`, as Dagster's `def asset(context, api: Api)` does; the
  queue provides it (an object, or a factory run once per process at
  startup), it is never stored as an argument, and a materializer whose
  resource has no provider is dead-lettered at claim, naming it. A `Job`
  class asset takes resources in its `task` the same way.
- **The asset's IO manager.** `raw_readings` answers its rows as
  `MaterializeResult(value=...)`, kept through `READINGS` (only a pointer on
  its job and its materialization); `daily_summary` takes them as `rows`
  (`ins={"rows": "raw_readings"}`, Dagster's `def daily_summary(raw_readings)`):
  the same day's latest materialization, read back and checked against its
  recorded size and SHA-256, typed by the annotation, and recorded as the
  summary's input lineage.
- **Partitions.** `DAYS` is Dagster's `DailyPartitionsDefinition`. A day's
  partition exists once its window has ended, and `ctx.asset_partition` is
  its key (`2026-11-01`).
- **Automation.** `Automation.on_cron("0 1 * * *")` materializes the newest
  day each night; `Automation.eager()` summarises a day as soon as its raw
  readings land -- once, however many schedulers evaluate it, and never from
  a materialization whose blocking check failed.
- **The check.** `temperatures_plausible` runs as a node after every
  `daily_summary` materialization; its failure dead-letters the node, marks
  the materialization `failed` and holds everything downstream of it until a
  re-run check passes.
- **Freshness.** `climate_report` is expected at most 26 hours old; past that
  a freshness miss is recorded once and alerted on.
- **The asset sensor and the job.** `@dag(on_update=OnUpdate("climate_report"))`
  is the asset sensor and the job in one: each new report starts one
  `weather.publish` run.
- **The ops' IO manager.** `export_report` keeps its result in the platform's
  storage (`REPORTS`), with only a pointer in its row; `publish_report`
  receives the value, checked against the size and SHA-256 recorded when it
  was written.
- **The rollup.** `climate_report` reads every day's summary, so it reads
  them from the warehouse the summaries are written to: a value is ONE
  materialization's, and a dependency reading several partitions takes none
  ([Values between assets](ASSETS.md#values-between-assets)).

## Testing: `materialize()` is `materialize_inline`

`hyperdjango.jobs.testing` materializes assets inside a test, on the test's
event loop, with no worker thread and nothing mocked: the engine's own
statements claim and record every job, each materialization is recorded by
the statement that finishes it, checks included. `resources=` replaces the
queue's providers for that call, as Dagster's `resources=` does.

<!-- dagster-example: weather/test_assets.py -->
```python
from hyperdjango.jobs import DagRunState
from hyperdjango.jobs.testing import materialize_inline, run_dag_inline

from weather.app import weather
from weather.assets import WeatherApi, publish


class FakeWeatherApi(WeatherApi):
    async def readings(self, day: str) -> list[dict[str, str | float]]:
        return [{"station": "test", "celsius": 20.0}]


async def test_a_day_materializes_and_passes_its_check() -> None:
    (day,) = await materialize_inline(
        ["raw_readings", "daily_summary"],
        partitions=["2026-11-01"],
        queue=weather,
        resources={WeatherApi: FakeWeatherApi(base_url="fake")},
    )
    assert day.state is DagRunState.FINISHED
    assert day.node_states == {
        "raw_readings": "finished",
        "daily_summary": "finished",
        "daily_summary:temperatures_plausible": "finished",
    }


async def test_the_report_is_published() -> None:
    (report,) = await materialize_inline(["climate_report"], queue=weather)
    assert report.state is DagRunState.FINISHED
    run = await run_dag_inline(publish, queue=weather)
    assert run.result("weather_publish") == ["2026-11-01"]
```

`materialize_inline` writes the assets and every declared asset upstream of
them first, then runs one materialization run per partition and answers the
runs; `run_dag_inline` does the same for a DAG. A run the test did not start
-- one automation decided (`evaluate_automations(client)`), a backfill's, an
`on_update` DAG's -- is driven by its id with `drive_inline(dag_id,
queue=weather)`. A durable sleep, a parked wait or a sensor still answering
`False` ends the drive with `InlineRunStalled`, naming what is still in
flight, instead of waiting. [Testing](TESTING.md#running-jobs-inline) has the
rest.

## What you do differently here

### IO managers are values and result stores

Dagster's IO manager stores what an asset returns and loads it into the
asset downstream; here the engine does both with its own primitives. An
asset's value is `MaterializeResult(value=...)`, kept as its job's result
and on the materialization -- inline JSON, or through the asset's
`@asset(result_store=StoredResults(storage))`, the one store jobs and DAG
nodes use (a pointer on the rows, the object's size and SHA-256 checked on
every read, the object deleted once neither the job nor the materialization
holds it). A downstream names a parameter for it, `@asset(ins={"rows":
"raw_readings"})`, and is handed the upstream's LATEST materialization's value
for the partition it reads (through the dependency's partition mapping),
typed by the annotation -- refused by name, before it runs, when that
upstream has no materialization with a value, or when that materialization's
blocking check failed or has not answered. A job in a DAG takes an asset's
value the same way, `publish.node(report=asset_value("climate_report"))`,
for the run's logical window where the asset is time-partitioned. The
asset's page and `GET /api/assets/{key}/events` show each materialization's
value and, for each input, the materialization its value came from.

What differs: a value is JSON (or a stored JSON document), not a pickled
DataFrame -- write a frame to your warehouse and pass its location, or its
rows; a value is one materialization's, so a dependency reading several
upstream partitions (an unpartitioned rollup over a daily asset) reads them
from your storage rather than as a dict of values; and there is no custom
IO-manager class to write -- the store is the platform's `Storage`. Between
nodes of a DAG run, values pass by binding: a node passed as an argument
receives the upstream's result ([large results](writing-jobs.md#resources-and-large-results)).

### Concurrency is queues and run limits

A queue is the run coordinator and the op concurrency limit:
`JobQueue(..., max_active_jobs=N)` caps its claimed and running jobs across
the fleet, `rate_limit=` (per `rate_period_seconds=`) caps starts per period,
and `lane_limits=True` applies both per lane (a job's `lane=`), so one tenant
cannot starve another. Declared in code they are written when the queue
starts; `hyper jobs queues limits Q --max-active-jobs N --rate-limit R
--lane-limits` sets the same row live, until the next start writes the
declared values back ([queue controls](OPERATIONS.md#queue-controls-live-no-restarts)).
`@dag(max_active_runs=..., max_active_jobs=...)` bounds a DAG's runs and the
jobs of one run, and a backfill takes `--max-active-runs`. A job has one
queue and one lane: there are no several orthogonal concurrency tags per job
-- a workload that needs its own cap goes on a queue of its own.

### Code locations are your application

There are no code servers. Your application declares its assets, DAGs,
schedules and resources on its queues, and its workers -- inside the
application (`queue.install(app)`) or a `hyper jobs worker` fleet -- are its
code location. A rolling deploy keeps in-flight work on the build that
started it with `app_version`
([code versions](OPERATIONS.md#pinning-in-flight-work-to-a-code-version)).

### External processes report through the API

Dagster Pipes has no counterpart: a process outside the engine that produces
an asset reports it as an observation, with `hyper jobs assets observe KEY
--data-version V` or `POST /api/assets/{key}/observations` and a platform API
key ([scripting the API](ADMIN_TOOLS.md#scripting-the-api-with-a-key)), or a
job that runs it declares the asset as an outlet, `@job(outlets=[...])`.

## Operating it

| Dagster | Here |
| --- | --- |
| `dagster asset materialize --select ... --partition P` | `hyper jobs assets materialize KEYS --partition P` |
| A backfill from the UI | `hyper jobs assets backfill KEYS --start --end [--missing-only] [--stale-only] --max-active-runs N`; progress in `hyper jobs dags backfills` and `/backfills` |
| The asset catalog | `hyper jobs assets list [--group G] [--stale] [--unfresh]`, `/assets` |
| One asset: lineage, partitions, events | `hyper jobs assets show KEY`, `assets partitions KEY`, `assets history KEY`, `assets lineage KEY`, `/assets/{key}` |
| Check results | `hyper jobs assets checks KEY` |
| "Why didn't this materialize?" | `hyper jobs assets show KEY`: every automation decision, with its reason |
| Report a runless event | `hyper jobs assets observe KEY --data-version V` |
| Dynamic partitions | `hyper jobs assets add-partitions NAME KEY...` |
| `dagster job launch`, re-execution | `hyper jobs dags trigger NAME`, `hyper jobs dags rerun RUN [--only-failed]`, `hyper jobs dags clear RUN --node N` |
| Run logs | `hyper jobs jobs logs ID --attempt N` |

Every read is `jobs.view` and every act `jobs.operate`, on the CLI, the admin
API and the front's pages alike ([the catalog](ASSETS.md#the-catalog),
[admin tools](ADMIN_TOOLS.md#the-web-admin-on-the-service-front)).

What to page on: `JobsAssetFreshnessMissed` (an asset is late),
`JobsAssetCheckBlocked` (a blocking check failed and holds its downstream),
`JobsDeadLettered`, `JobsNoLiveWorkers` and `JobsHousekeepingFailing`
(nothing evaluates automation), from the rule file the engine ships; each has
a runbook ([alerting](OPERATIONS.md#alerting-on-the-job-engine),
[an asset is stale or late](OPERATIONS.md#runbook-an-asset-is-stale-or-late),
[a blocking check failed](OPERATIONS.md#runbook-a-blocking-asset-check-failed)).
`hyper jobs doctor` reports freshness misses, blocked checks and automation
that nothing evaluates (`asset_freshness`, `asset_checks`, `asset_automation`).
