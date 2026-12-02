# DAGs: declared graphs of jobs and their runs

A **DAG** is a graph of jobs declared in code with `@dag`: its nodes are
`@job`s, its edges say which job waits for which. A **DAG run** is one
execution of it — one `jorb_dag` row and one job per node — for a **logical
instant**: the schedule tick it was fired for, the tick a backfill walked to,
or the instant a trigger named. Every job of a run reads that run as
`self.run` (`current_run()` in a function job): the run's id, its DAG, the
node it is, the logical instant, the data interval and the run's params.

This page covers declaring a DAG, the definition its queue writes, the data
that flows between its nodes, the control flow inside a run (trigger rules,
branches, short-circuits, mapping, child runs), its typed params, running it
(trigger, schedule, backfill), the limits on how much of it runs at once, the
graph version every run records, sensors and waiting without a worker, the
run policies (callbacks, SLAs, the run timeout), and operating runs -- clear,
rerun, mark, cancel, the attempt logs -- from the CLI, the admin API and the
front's pages. The imperative builder (`DAGBuilder`, `client.dag()`) is at the
end: it executes one anonymous run of a graph built at call time. Coming from
Airflow? [COMING_FROM_AIRFLOW.md](COMING_FROM_AIRFLOW.md) maps its concepts
onto these and translates a typical DAG.

## A complete example

A night's orders and customers are extracted and loaded, the load is
published once per region, and a branch picks the full or the delta report
by the run's params; a DAG wires them with its params typed, and a queue
declares it, schedules it nightly and runs its jobs.

<!-- dags-example: etl/jobs.py -->
```python
from datetime import datetime

from hyperdjango.jobs import (
    Branch,
    Job,
    Sensor,
    SensorTimeout,
    current_run,
    dag,
    job,
    require_run,
)
from hyperdjango.validation.core import BaseModel


class NightlyParams(BaseModel):
    full: bool = False


def export_ready(day: datetime) -> bool:
    return True  # stands in for "has the warehouse written that day's export?"


@job(name="etl_export_landed")
class ExportLanded(Sensor):
    poke_interval_seconds = 300  # between pokes the job holds no worker
    timeout_seconds = 3 * 3600  # from the first poke
    on_timeout = SensorTimeout.SKIP  # no export: the strict downstream skips

    async def poke(self) -> bool:
        return export_ready(self.run.logical_at)


@job(name="etl_extract")
async def extract(source: str) -> dict[str, str]:
    run = current_run()  # a function job reads its run here
    # the data interval this run is for: the previous tick to its tick
    return {
        "source": source,
        "since": run.interval_start.isoformat(),
        "until": run.interval_end.isoformat(),
    }


@job(name="etl_load")
class Load(Job):
    async def task(
        self, table: str, orders: dict[str, str], customers: dict[str, str]
    ) -> dict[str, str | bool | list[str]]:
        return {
            "table": table,
            "day": self.run.logical_at.date().isoformat(),  # the run's instant
            "full": self.require_run().params_as(NightlyParams).full,  # typed input
            "sources": [orders["source"], customers["source"]],  # upstream results
        }


@job(name="etl_regions")
async def regions() -> list[str]:
    return ["eu", "us"]


@job(name="etl_publish")
async def publish(region: str) -> str:
    return f"published {region}"


@job(name="etl_choose")
async def choose() -> Branch:
    full = require_run().params_as(NightlyParams).full  # the run's params, typed
    return Branch("full_report" if full else "delta_report")


@job(name="etl_report")
async def report(kind: str, published: list[str]) -> str:
    return f"{kind}: {', '.join(published)}"


@job(name="etl_notify")
async def notify() -> str:
    return "sent"


@job(name="etl_outcome")
async def run_outcome(dag_run_id: int, dag: str, outcome: str) -> str:
    return f"{dag} run {dag_run_id}: {outcome}"  # page someone, post to a channel


@job(name="etl_late")
async def late(dag_run_id: int, dag: str, node: str | None, sla_miss_id: int) -> str:
    return f"{dag} run {dag_run_id} late: {node or 'the run'}"


@dag(
    name="etl.nightly",
    max_active_runs=1,
    max_active_jobs=4,
    params=NightlyParams,
    sla_seconds=4 * 3600,  # done by 06:00 for the 02:00 tick
    on_sla_miss=late,
    run_timeout_seconds=6 * 3600,  # still going after six hours: failed
    on_finished=run_outcome,
    on_failed=run_outcome,
)
def nightly() -> None:
    landed = ExportLanded.node()
    orders = extract.node(node_name="orders", source="orders")
    customers = extract.node(node_name="customers", source="customers")
    landed >> [orders, customers]
    loaded = Load.node(
        table="facts",
        orders=orders,
        customers=customers,
        sla_seconds=3 * 3600,  # the load by 05:00
    )
    published = publish.expand(region=regions.node())
    loaded >> published
    full = report.node(node_name="full_report", kind="full", published=published)
    delta = report.node(node_name="delta_report", kind="delta", published=published)
    published >> choose.node() >> [full, delta]
    [full, delta] >> notify.node(trigger_rule="none_failed_min_one_finished")
```

<!-- dags-example: etl/app.py -->
```python
from hyperdjango import HyperApp
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue

from etl.jobs import nightly

app = HyperApp(title="ETL", database=get_setting("DATABASE_URL"))

etl = JobQueue(app.db, name="etl")
etl.dag(nightly)  # written to jorb_dag_definition when the queue starts
etl.schedule(
    nightly,
    cron="0 2 * * *",  # one run per tick: logical instant 02:00 each day
    timezone="Europe/Berlin",
    params={"full": False},  # each scheduled run's params
    name="etl.nightly@02:00",
)
etl.install(app)  # workers, the scheduler (which also tops up backfills)
```

```bash
uv run hyper setup --app etl.app:app
uv run hyper start --app etl.app:app
uv run hyper jobs dags trigger etl.nightly --params '{"full": true}'
uv run hyper jobs dags backfill etl.nightly \
    --start 2026-10-01T02:00:00+02:00 --end 2026-10-31T02:00:00+01:00 \
    --max-active-runs 2
```

What it does:

- **`@dag` runs the body once, at import**, collecting the nodes
  `some_job.node(...)` makes and the edges `>>` makes, and refuses by name
  what could never run: a cycle, two nodes with one name (pass `node_name=`
  to tell two nodes of one job apart), an argument the task does not take,
  an argument with no JSON form, a name another function already declared
  (`DuplicateDagName`). A node's arguments are fixed in the declaration;
  what varies per run is the run context.
- **`params=NightlyParams`**: every run's params are validated against it --
  `{"full": "yes"}` is refused by name, at the trigger, the schedule's
  declaration and the backfill alike.
- **`etl.dag(nightly)`** writes the declaration to `jorb_dag_definition`
  when the queue starts (`sync_dags`): its nodes, edges, queue, limits,
  params schema and version. A run is built from that row alone, so the
  scheduler process, the CLI and the admin API start runs without importing
  the application.
- **The schedule** fires one run per tick: logical instant the tick, data
  interval from the previous tick (`interval_start`) to the tick
  (`interval_end`), params the schedule's `kwargs`. Two schedulers firing
  the same tick land on the same run.
- **The data flow**: `Load` waits for exactly its two upstreams, `orders`
  and `customers`, and receives their results as its `orders` and
  `customers` arguments. `publish.expand(region=regions.node())` runs one
  `publish` job per region `regions` returns; the reports receive the list
  of their results, in order.
- **The branch**: `choose` returns `Branch("full_report")` or
  `Branch("delta_report")`; the other report is skipped, and `notify`, whose
  rule is `none_failed_min_one_finished`, runs after whichever ran.
- **`max_active_runs=1`**: a run started while another is running is
  created `queued` and admitted when that one ends, oldest logical instant
  first. **`max_active_jobs=4`**: at most four of one run's jobs are
  queued, claimed or running at once.
- **The sensor**: `ExportLanded` pokes `export_ready` every five minutes
  until it says yes, holding no worker between pokes, and the extracts wait
  for it; were the export still missing three hours after its first poke it
  would end `skipped`, and the extracts (and everything after them) with it.
- **The run policies**: a run not finished four hours after its logical
  instant (06:00 for the 02:00 tick) is an SLA miss, and so is a load not
  finished by 05:00 -- each recorded once and handed to `late`; a run still
  going after six hours is failed with its live jobs cancelled; `run_outcome`
  is enqueued once when a run finishes or fails, in the transaction that
  stores its outcome.

`services/pyjobby/pyjobby_tests/test_dags_page_example.py` imports these two
files from this page, syncs the definition (its policies included),
triggers a run, runs it on a worker (the sensor, the data flow, the mapping
and the branch included) and its `on_finished` callback after it, judges the
run's SLAs (a manual run for a past night is late from the start), refuses a
trigger with params of the wrong type, fires the schedule and backfills
three days.

## Declaring a DAG

```python
@dag(name="etl.nightly", max_active_runs=1, max_active_jobs=8, description="...")
def nightly() -> None:
    a = extract.node(source="a")
    b = extract.node(node_name="b", source="b")
    a >> b  # b waits for a
    a >> [b, c]  # b and c wait for a
    [a, b] >> c  # c waits for a and b
    c << d  # c waits for d (the same edge from the other end)
```

- **The name** (default: the function's name) is 1–255 letters, digits, `_`,
  `.`, `:` or `-`, starting with a letter or `_`. It is the DAG's identity on
  every surface. Declaring it again from the same function (a reload) replaces
  the declaration; another function declaring it is refused.
- **A node** is `SomeJob.node(**task_kwargs)` for any `@job` class or function.
  Its name defaults to the job's declared name (`@job(name=...)`), else its
  class or function name; `node_name=` names it. `trigger_rule=` and
  `short_circuit=` are its control flow (below). Its options are the enqueue
  options a run's job may carry: `queue` (default: the queue the DAG is
  declared on), `priority`, `capability`, `timeout_seconds`, `lane`, and the
  enqueue's five retry options — `max_attempts`, `retry_strategy`,
  `retry_delay_seconds`, `max_retry_delay_seconds`, `retry_backoff`. Each is
  checked when the DAG is declared. The options that would give a node a
  second gate or a dedupe promise — `idempotency_key`, `pending_key`,
  `debounce_key`, `waitfor_job`, `waitfor_group`, `run_group`,
  `use_result_from` — are refused by name.
- **Node defaults** (Airflow's `default_args`) are
  `@dag(node_defaults={"max_attempts": 4, "retry_delay_seconds": 300})`: node
  options every node takes unless it names its own (a node's options are
  `{**node_defaults, **its own}`). They are checked like a node's own options
  (an unknown key is refused by name) and stored in each node's options, so
  changing one is a new version. A retry option neither the node nor the
  defaults name is the job class's setting, else the worker's
  ([Retries and failure](writing-jobs.md#retries-and-failure)). A child-run
  node takes none of the retry defaults: its outcome is its child run's, never
  a worker's retry ([Child DAG runs](#child-dag-runs)); its other defaults
  (`queue`, `priority`, ...) apply.
- **A mapped node** is `SomeJob.expand(arg=upstream, **other_kwargs)` (with
  `map_over="arg"` when other arguments bind upstreams too), and
  **a child-run node** is `other_dag.node(params=...)` (below).
- **The params type** is `@dag(params=SomeModel)`, a validation `BaseModel`
  (below).
- **The run policies** -- `sla_seconds`, `sla_anchor`, `on_sla_miss`,
  `run_timeout_seconds`, `on_finished`, `on_failed`, and a node's own
  `sla_seconds=` -- are below ([Run policies](#run-policies-callbacks-slas-run-timeout)).
- **The version** is the SHA-256 of the graph's canonical JSON
  (`DeclaredDag.spec_hash`). Every run records the version and the graph it
  was built from.

## The run context

`Job.run` (and `hyperdjango.jobs.current_run()`) is a `RunContext`:

| Field | A DAG run's job | A job a schedule fired |
| --- | --- | --- |
| `dag_run_id` | the run's id (`jorb_dag.id`) | `None` |
| `dag_name` | the DAG's name | `None` |
| `node` | this job's node name | `None` |
| `logical_at` | the run's logical instant | the tick (`jorb.scheduled_at`) |
| `interval_start` | the previous tick (a manual run: `logical_at`) | the previous tick (`jorb.interval_start`) |
| `interval_end` | the tick (`logical_at`) | the tick |
| `params` | the run's params: an instance of the DAG's params type when it declares one ([Typed params](#typed-params)), else a read-only mapping | empty |
| `raw_params` | the run's params exactly as stored (`jorb_dag.params`), a read-only mapping | empty |
| `trigger` | `manual`, `schedule`, `backfill` or `parent` (a child run) | `schedule` |
| `map_index` | a mapped node's child: its element's index | `None` |
| `upstream` | the results of its direct upstream nodes that finished, by node name (a mapped node's child: its mapped node's, [Dynamic mapping](#dynamic-mapping)) | empty |

It is read once, when the job is claimed: one primary-key read of the run row
(with its upstreams' results, by its edges) for a DAG run's job. A job that is
neither has `self.run` = `None`.

A job that is always a DAG node or a schedule's firing reads its context
typed, with no `None` to check: `self.require_run()` (a function job:
`require_run()`) answers the `RunContext`, or raises `NoRunContext` naming the
job when it has none. `run.params_as(NightlyParams)` answers the params typed
as that class -- `run.params` itself when the DAG declares it, else the params
validated into it (`DagParamsInvalid`, by field, when they do not fit). A
materializer or an asset check reads `self.require_asset()` /
`self.require_check()` the same way ([Assets](ASSETS.md)).

## Data flow: results by node

```python
report.node(a=sales_node, b=costs_node)  # two edges, two results bound
```

Passing a node as an argument makes it an upstream **and** binds its result
to that argument: the node's kwargs store a binding, `{"$node": "sales"}`,
and the worker replaces it with the upstream's stored result (`jorb.result`)
when the node's job is claimed. A fan-in node receives every bound result,
and reads all its direct upstreams' results as `self.run.upstream` (a
function job: `current_run().upstream`), by node name.

- **Typed through the platform's validation engine**: when the task
  annotates the parameter, the result is validated against it -- a dict
  bound to a `BaseModel` parameter arrives as the model, `list[int]` is
  checked element by element. A result that does not fit dead-letters the
  node once, by name (`BindingRefused`: the node, the parameter, what the
  engine said), never runs it with the wrong type.
- A binding is refused when the run is built if it names no upstream of its
  node; a caller's own dict carrying the key `"$node"` is refused at
  declaration (a binding is never mistaken for data). In an anonymous run
  (`DAGBuilder.add(..., {"rows": other_node})`) the bound node must be named
  and keep its result (`save_result=False` is refused).
- A bound upstream that did not finish -- only a trigger rule other than
  `all_finished` lets a node run before every upstream did -- binds `None`,
  and is absent from `run.upstream`. So a node declaring any rule but
  `all_finished` may bind an upstream's result only to a parameter whose
  annotation accepts `None` (`rows: list[int] | None`, or none at all):
  `load.node(rows=extract, trigger_rule="all_done")` with `rows: list[int]` is
  refused at declaration, by name, rather than failing when the run reaches
  it. A mapped node's mapped argument is not such a binding: its gate refuses
  to expand an upstream that did not finish. An anonymous run's
  `DAGBuilder.add("etl_load", {"rows": extract}, trigger_rule="all_done")` is
  held to the same rule, against the task `etl_load` is registered with in
  the process building it (a job that process does not register is judged
  at claim instead: a `None` its annotation refuses is `BindingRefused`).
- **Large results stay out of the rows**: `@dag(result_store=StoredResults(storage))`
  keeps every node's result in that storage (a job declaring
  `@job(result_store=...)` keeps its own), with only a pointer in
  `jorb.result`. A binding, `run.upstream`, `wait_for_result` and the run's
  pages read the value back transparently, checked against its recorded size
  and SHA-256 -- an object that changed or is gone dead-letters the node
  reading it, by name, before it runs. The list a mapped node expands over
  stays inline (the gate expands it in the database); the mapped children's
  results are stored. The definition records the store's name and every run
  copies it, so a worker that does not declare the store refuses the node at
  claim instead of putting its result in JSONB. See
  [writing-jobs.md](writing-jobs.md#resources-and-large-results), and for a
  task's clients -- `async def task(self, day: str, wh: Warehouse)` -- the
  resources beside it.
- **An asset's value**: `report.node(totals=asset_value("orders_daily"))`
  (the key, or the `@asset`) binds the asset's LATEST materialization's value
  (`MaterializeResult(value=...)`), resolved when the node's job is claimed
  by the resolution an asset's `ins=` uses
  ([ASSETS.md](ASSETS.md#values-between-assets)): read back from its store,
  typed by the parameter's annotation, and refused by name -- the node
  dead-lettered once -- when there is none, when its blocking check failed
  or has not answered, or when it carries no value. For a time-partitioned
  asset the partition is the run's: the newest window that has ended at the
  run's logical instant (a run for 02:00 on the 3rd reads the 2nd); an
  anonymous run (no logical instant) and a static, dynamic or multi
  partitioning name none, refused by name. It makes no edge -- the asset's
  materializations are outside the run -- so a DAG started
  `on_update=OnUpdate("orders_daily")` reads the value that started it. The
  key `"$asset"` in a caller's dict is refused like `"$node"`. **Lineage**:
  the materialization each argument came from is recorded with the node's
  job when it is claimed (`jorb_node_asset_value`: the job, the parameter,
  the asset, the partition read and the materialization event -- written
  while the attempt holds the job, a later attempt's binding replacing an
  earlier one's), as a materialization's inputs record theirs
  (`value_event_id`); `GET /api/dag-runs/{id}` carries it as each job's
  `asset_values`, and the run page shows it under the node with links to
  the asset and to that materialization's value.
- A run is tested without a worker by `await run_dag_inline(nightly,
  params=..., logical_at=...)` (`hyperdjango.jobs.testing`): the real
  statements on the test's loop, driven to the run's outcome --
  [TESTING.md](TESTING.md#running-jobs-inline). This page's complete example
  runs that way too (`pyjobby_tests/test_inline_page_examples.py`).

## Control flow

### Trigger rules

`trigger_rule=` decides when a node runs, judged over its direct upstreams'
outcomes. An upstream counts as **finished**, **failed** (dead-lettered, or
itself parked `upstream_failed`), **cancelled**, **skipped** (skipped, or a
branch that finished without choosing this node), or **pending**:

| Rule | Runs when |
| --- | --- |
| `all_finished` (default) | every upstream finished |
| `all_done` | every upstream reached an outcome, whichever |
| `all_failed` | every upstream failed |
| `one_finished` | as soon as one upstream finished |
| `one_failed` | as soon as one upstream failed |
| `none_failed` | every upstream finished or was skipped |
| `none_failed_min_one_finished` | every upstream finished or was skipped, and one finished |
| `all_done_min_one_finished` | every upstream reached an outcome, whichever, and one finished |
| `one_done` | as soon as one upstream finished, failed or was cancelled (anything but skipped) |
| `none_skipped` | every upstream reached an outcome, and none was skipped |
| `all_skipped` | every upstream was skipped |
| `always` | at once, with its run: it waits for no upstream |

A node with no upstream runs at once, whatever its rule; so does an `always`
node, whose edges order nothing (an upstream that short-circuits still skips
it, and a result it binds from an upstream that has not finished is `None`).
`always` is refused on a mapped node, which waits for the list it expands.
Every rule but `all_finished` can release a node with a bound upstream that
produced no result (failed, cancelled, skipped, not yet finished), so under
any of them a result binding must accept `None` -- refused at declaration
otherwise ([Data flow](#data-flow-results-by-node)).
When a rule can no longer be met:

- if reviving every failed or cancelled upstream could not change that (an
  upstream skipped under `all_finished`, one finished under `all_failed`),
  the node becomes **`skipped`** -- a terminal job state;
- otherwise it stays **parked** in `waiting`, flagged `upstream_failed`
  (`jorb.upstream_failed`): retrying the upstream (`hyper jobs dead-letters
  retry`) revives it, and its own downstream counts it as failed -- so an
  `all_done` cleanup after it still runs.

Skips carry down by the same rules. A run whose jobs all finished or were
skipped is `finished`. `wait_for_result` on a skipped job raises
`JobSkippedError`.

### Branch and short-circuit

```python
@job(name="choose")
async def choose(day: str) -> Branch:
    return Branch("full_load" if day == "sun" else "delta_load")


check.node(short_circuit=True)  # its task returns a bool
```

- **`Branch(*names)`** returned by a node's task runs the chosen DIRECT
  downstream nodes; every other direct downstream node counts this node as
  skipped, and its own rule decides what that means (an `all_finished` node
  is skipped, a `none_failed_min_one_finished` join after the branch runs).
  The node's stored result is the chosen names (`jorb.branch` holds them for
  the gate). A name that is not a direct downstream node dead-letters the
  node, naming both. A decision made in a checkpointed step replays: a retry
  returns the same branch.
- **`short_circuit=True`**: the node's task returns a bool. `False` skips
  **everything** downstream of it, whatever their rules (`jorb.skips_downstream`
  carries the skip down); `True` runs them as usual. Any other answer
  dead-letters it by name.

The decision is written with the node's finish (`STMTS["finished-decided"]`),
and the skips it causes are made by the same commit.

### Dynamic mapping

```python
out = transform.expand(row=raw)  # one transform job per element of raw's list
load.node(rows=out)  # receives their results, in order
```

When `raw` finishes, the commit that finishes it inserts one child job per
element of its list result into the run (`jorb.map_index`, the element in
place of the mapped argument, every other argument as declared): there is
no instant at which `raw` is finished and its children do not exist. The
mapped node (`jorb.map_over`, `map_count`) never runs on a worker: once
every child finished it finishes with their results as a list, in the
list's order.

```python
out = transform.expand(map_over="row", row=raw, schema=schema_node, mode="strict")
```

Further upstream nodes may be bound to other arguments (Airflow's
`.partial(schema=...)`): each is an upstream edge of the mapped node, and every
child receives its WHOLE result, bound and typed at claim like a plain node's
argument. With more than one upstream bound, `map_over=` names the argument
the children take an element of (one alone is the mapped one; several without
`map_over=`, or `map_over=` naming no upstream argument, are refused by name).
A child has no edge of its own: its `run.upstream` is its mapped node's --
the mapped list whole under its upstream's name, and every other upstream
that finished -- while its element is its mapped argument and its position
`run.map_index`.

- An empty list finishes the mapped node with `[]`, and its downstream runs.
- A list longer than **`JOB_ENGINE_MAX_MAP_LENGTH`** (default 1,000; a run records
  the value it was created with, `jorb_dag.max_map_length`) dead-letters the
  mapped node naming both numbers, writing no children; so does a result
  that is not a list.

### Child DAG runs

```python
ingest_eu = ingest.node(params={"region": "eu"})  # ingest is another @dag
```

`other_dag.node(params=...)` is a node that starts a **child run** of that
DAG -- its params validated against that DAG's params type at declaration
-- for its own run's logical instant and interval (trigger `parent`). In one
commit the child run is written, linked both ways (`jorb_dag.parent_dag_id`
and `parent_job_id`), and the node parks in `waiting` on it: it holds no
worker while the child runs. The child's outcome becomes the node's --
finished (result `{"dag_run_id", "state"}`), dead-lettered (naming the child
run) or cancelled -- in the commit that reaches it (`jorb_dag_child_moved`),
and a child run revived by a retry takes the node back to waiting on it. A
DAG has one run per logical instant, so a child whose DAG already has a run
for that instant is refused by name. `hyper jobs dags show` prints a run's
parent and its child runs.

A child-run node takes no retry option: its outcome is its child run's, set by
the run's gate, never by a worker retrying it. `other_dag.node(max_attempts=3)`
(or any retry option) is refused by name, and the declaring DAG's
`node_defaults` retry keys are left off it; the retries belong to the child
DAG's own nodes (and its own `node_defaults`). Its other options -- `queue`,
`priority`, `lane`, from the node or the defaults -- apply to the job that
starts the child run.

## Typed params

```python
class NightlyParams(BaseModel):
    source: str
    days: int = 1


@dag(name="etl.nightly", params=NightlyParams)
def nightly() -> None: ...
```

The definition stores the type's JSON Schema (`jorb_dag_definition
.params_schema`), and every run's params are validated against it through the
platform's validation engine -- by whichever process creates the run, from
that row alone -- before the run is written: a trigger (`queue.trigger`,
`hyper jobs dags trigger --params`, `POST /api/dags/{name}/trigger`), a
schedule's `kwargs` (at `queue.schedule`), a backfill's params (at its
creation, not once per run) and a child node's params (at declaration). A
wrong type, a missing field and a key the type does not declare are refused
by name (`DagParamsInvalid`, every field at fault). Params are stored exactly
as given (`self.run.raw_params`), and a job reads them typed: `self.run.params`
is the `NightlyParams` instance -- validated when the job is claimed, against
the declared class where the worker imports the DAG's declaration, else a
model built from the definition's stored schema, with the same fields -- and
`self.require_run().params_as(NightlyParams)` answers it statically typed as
`NightlyParams`. `hyper jobs dags list --params-schema NAME` prints the
schema.

The params type is part of the definition: its schema is hashed into the
DAG's version (`spec_hash`) with the graph, so a changed params class is a new
version like a changed node, and the queue's sync brings the definition to it.
A run keeps the type it was created under (`jorb_dag.params_schema`, copied
from the definition then), and its jobs read params typed by that type. A
worker that declares the DAG with ANOTHER params type -- the newer class after
a deploy, on a run created before it; or the older one -- refuses the run's
node when it claims it, by name (`DagParamsDrift`, a `DagParamsInvalid`: the
node is dead-lettered before its task runs, naming the class it declares and
that the run was created under another): reading the run's params through a
class they were never validated against could silently fill a new defaulted
field or rename one. Let a run finish on workers of its version (drain runs
before changing the params class), or cancel it and trigger it again; a
worker that does not import the DAG's declaration types the params from the
run's own schema. Params that do not fit the run's own type dead-letter the
node the same way.

## Starting runs

A DAG can also be scheduled on DATA: `@dag(on_update=OnUpdate("orders_daily",
mode="any"))` starts a run (trigger `automation`, params empty) once any --
or, `mode="all"`, every one -- of those assets has a new materialization or
observation since its last such run, evaluated by every scheduler pass
(Airflow's datasets; a job declaring `@job(outlets=[...])` records the assets
it produces). See [ASSETS.md § Automation](ASSETS.md#automation-assets-and-dags-scheduled-on-data).

**One run per logical instant.** A run's identity is its DAG and its
logical instant (`jorb_dag_logical_idx`): a trigger, a tick or a backfill for
an instant that already has a run answers that run and writes nothing.

| How | Logical instant | Data interval | Params |
| --- | --- | --- | --- |
| `await queue.trigger(nightly, params=, logical_at=)`, `client.trigger_dag(name, ...)`, `hyper jobs dags trigger NAME --params JSON [--logical-at ISO]`, `POST /api/dags/{name}/trigger` | `logical_at` (default: now, on the database clock) | `logical_at .. logical_at` | as given (a JSON object) |
| a schedule (`queue.schedule(nightly, cron=/every_seconds=)`, `hyper jobs schedules add NAME DAG CRON --dag`) | the tick | previous tick .. tick | the schedule's `params` (`--params`) |
| a backfill | each tick in the range | previous tick .. tick | the backfill's params (default: the schedule's `kwargs`) |

A trigger is written in the transaction the caller holds on the queue's
database (it commits with the change that caused it). `DagNotDeclared` names
a DAG no definition row has; `DagParamsInvalid` names params its params type
refuses. A schedule's `max_active_runs` counts its live
runs (queued or running); its `disable_after_failures` counts failed runs as
it counts dead-lettered jobs.

## Backfills

```python
backfill_id = await queue.backfill(
    nightly,
    start=datetime(2026, 10, 1, tzinfo=UTC),
    end=datetime(2026, 10, 31, tzinfo=UTC),
    max_active_runs=2,
)
```

A backfill (`jorb_backfill`) creates one run per tick of the DAG's schedule in
`[start, end]` — the schedule named with `schedule=` when the DAG has several
— never more than `max_active_runs` of its runs live at once. The row is the
whole state: its cursor (`next_tick_at`) advances as runs are created, every
scheduler pass tops each running backfill up as its runs end, and a restart
resumes where the cursor stopped. A tick that already has a run is passed
over, so the same backfill run twice repeats nothing. It finishes once every
tick has a run and none of its runs is live; `hyper jobs dags cancel-backfill
ID` stops the cursor and cancels its live runs' jobs. `hyper jobs dags
backfills` lists each with its progress (ticks walked, runs created, live,
finished, failed). A scheduler that was down still catches up only
`backfill_limit` missed ticks: a range is an operator's explicit decision.

## How much runs at once

- **`max_active_runs`** — runs of the DAG `running` at once. A run over it is
  created `queued` with every job `waiting`, and admitted (oldest logical
  instant first) in the transaction that ends a running one; the monitor's
  `dag runs` sweep admits any that edge missed.
- **`max_active_jobs`** — jobs of one run queued, claimed or running at once,
  copied onto each run when it is created. A ready job beyond it stays
  `waiting` and is released as a slot frees. The claim path is untouched:
  the limit is held where jobs leave `waiting`, so a queue without DAGs claims
  exactly as before.
- `hyper jobs dags limits NAME --max-active-runs N --max-active-jobs N` (0:
  unlimited) changes a definition's limits; its queue writes the
  declaration's again when it next starts.

## The run's gate and its outcome

A run's jobs are written `waiting` in one transaction with the run and its
edges (`jorb_dependency`), and leave `waiting` only through the run's gate
(`jorb_release_dag`): its trigger rule met over its own upstream edges, the
run admitted, a `max_active_jobs` slot free. A fan-in job waits for exactly
its own upstreams. The gate also moves the nodes no worker runs: skipped,
parked `upstream_failed`, a mapped node expanded and collected, a child-run
node mirroring its child. The trigger rules are evaluated in one place, the
view `jorb_dag_node_verdict` (one row per waiting node: its upstreams counted
by outcome and a verdict -- `ready`, `expand`, `collect`, `skip`,
`skip_downstream`, `blocked`, `parked`, `child_*`, `pending`), which the gate
acts on, the monitor's sweep looks for and an operator can `SELECT` from.
The gate runs in the transaction that finishes an upstream — whichever writer
ended it — and settles the run once (a skip reaching a hundred nodes is one
settling); the monitor's level sweep settles any it missed
(`hyperdjango_jobs_dag_sweep_repairs_total`).

The run's outcome is **one column**, `jorb_dag.state`, kept by the
`jorb_dag_complete` trigger as its jobs move:

| `state` | When |
| --- | --- |
| `queued` | created over `max_active_runs`, not admitted yet |
| `running` | admitted, and no job dead-lettered or cancelled |
| `failed` | a job dead-lettered: its downstream stays parked (retry it to resume); or the run passed its run timeout (for good) |
| `cancelled` | a job was cancelled |
| `finished` | every job finished or was skipped |

Independent branches of a failed run keep running; retrying the failed job
(`hyper jobs dead-letters retry`) returns it to the gate and the run to
`running`. `await client.wait_for_dag(dag_id, timeout=)` answers True for
`finished`, False for `failed` or `cancelled`, and raises `TimeoutError` past
its timeout; it waits on the `jorb_dag_done` notification like every other
client wait. `client.get_dag_run(dag_id, jobs_offset=, jobs_limit=)` is the
run in full -- a `DagRunDetail`: the run (`.run`, a `DagRun`: state, identity,
interval, params, job counts), the graph it was built from, ONE PAGE of its
jobs and the runs its nodes started. It is the one reader of a run: the admin
API's `get_dag_run`, `GET /api/dag-runs/{id}` (`offset`/`limit` page the jobs
in JSON as on the page) and `hyper jobs dags show RUN --json` answer the same
shape (`.to_json()`: the run's id is `dag_id`, as everywhere).

## Versions

Every run stores the graph it was built from (`jorb_dag.spec`, `spec_hash`;
the version hashes the graph and the params type's schema together -- see
[Typed params](#typed-params)), so a run made before a code change still shows
the shape that ran:
`hyper jobs dags show RUN --spec` prints it, and `hyper jobs dags list
--history NAME` lists the versions the DAG's runs were built from.

## Sensors and waiting without a worker

A **sensor** waits for something outside the job engine -- a file landed, a
partner's API answers, a table has today's rows. It is a `Sensor` subclass
whose `poke` checks the condition once; it pokes every
`poke_interval_seconds` until the condition holds or `timeout_seconds` (from
the first poke) passes:

```python
@job(name="file_landed")
class FileLanded(Sensor):
    poke_interval_seconds = 300
    timeout_seconds = 6 * 3600
    on_timeout = SensorTimeout.SKIP  # or FAIL (the default)

    async def poke(self, path: str) -> bool | SensorResult:
        size = await storage.size(path)  # None while absent
        return SensorResult(done=size is not None, value=size)
```

- **It holds no worker between pokes.** Each poke is a DXE step
  (`sensor.poke` in `hyper jobs jobs steps`), and the wait after it is a
  durable `sleep`: the attempt ends, and a worker claims the job again at the
  next poke's instant.
- **Its arguments are its poke's**: `FileLanded.node(path=...)` and
  `FileLanded.enqueue(client, path=...)` are checked against `poke`, and a
  bound upstream result is typed by it.
- **Its result** is the value the condition gave (`SensorResult.value`;
  None for a bare `True`) -- what its downstream nodes receive.
- **Its timeout** is recorded with the first poke, so retries and restarts
  measure from the same instant, and each poke decides on the database clock,
  inside its step, so a replay decides the same. When it passes,
  `on_timeout` says what happens: `fail` dead-letters it once, naming the
  timeout (never retried -- another attempt would only wait again); `skip`
  ends it `skipped`, and its downstream follows its trigger rules: an
  `all_finished` node after it is skipped, an `all_done` one runs.
- A poke that raises is a step failure like any other and spends the
  sensor's retry budget.

Any job can wait the same way for something INSIDE the engine, with the DXE
**parked waits**: `await self.wait_message(topic, timeout_seconds=)`,
`wait_event(job_id, key, ...)`, `wait_jobs([ids], ...)` and
`wait_dag_run(dag_id, ...)`. A wait that finds nothing parks the job --
`waiting`, holding no worker -- and the writer of what it waits on (the
send, the publish, the job's terminal transition, the run's outcome) wakes it
in its own transaction; [DXE](DXE.md#parked-waits-waiting-that-holds-no-worker)
has the details. A DAG node parked on a wait is its wait's to wake, never its
run's gate (the verdict view reports it `parked`).

## Run policies: callbacks, SLAs, run timeout

```python
@dag(
    name="etl.nightly",
    sla_seconds=4 * 3600,  # finished by 06:00 for the 02:00 run
    sla_anchor="logical_at",  # or "run_start"
    on_sla_miss=page_oncall,
    run_timeout_seconds=6 * 3600,
    on_finished=post_summary,
    on_failed=page_oncall_about_the_run,
)
def nightly() -> None:
    load = Load.node(sla_seconds=3 * 3600)  # a node's own SLA, same anchor
```

Each is copied onto a run when it is created (`jorb_dag.sla_seconds`,
`run_timeout_seconds`, `on_finished`, ...), so a run keeps the policy it
started under.

**Callbacks.** `on_finished` and `on_failed` are jobs (an `@job` class or
function) enqueued when the run reaches that outcome, **in the transaction
that stores it** (`jorb_release_dag`) -- never an in-process call, so a
worker dying the moment the run ends loses nothing. Exactly once per
outcome: the run row is locked while its outcome is stored, and the callback
job's id is written on it (`on_finished_job_id`, `on_failed_job_id`), so a
failed run retried and failing again calls nobody twice, and two last jobs
finishing at once make one callback. The callback runs on the DAG's queue, in
the run's tenant, with `dag_run_id`, `dag` and `outcome` -- its task must take
them (checked when the DAG is declared):

```python
@job(name="post_summary")
async def post_summary(dag_run_id: int, dag: str, outcome: str) -> None: ...
```

**SLAs.** `sla_seconds` is when a run is expected to have FINISHED, counted
from `sla_anchor`: the run's logical instant (the default -- "the 02:00 run is
done by 06:00"), or its start (`run_start`: when it was admitted, after any
wait behind `max_active_runs`). A node may declare its own
(`some_job.node(sla_seconds=...)`), on the same anchor. Each is a deadline on
the platform's ledger (`hyperdjango.deadlines`, kind `jobs.sla`), written in
the transaction that creates the run and judged when it fires: finished by
the SLA instant records nothing; anything else is an **SLA miss** --

- recorded once in `jorb_sla_miss` (one per run, one per node of it), with
  what the run (the node) was doing then;
- counted in `hyperdjango_jobs_sla_missed_total{dag}` (alert `JobsSlaMissed`);
- handed to `on_sla_miss`, a job enqueued in the same transaction with
  `dag_run_id`, `dag`, `node` (None for the run's own SLA) and `sla_miss_id`;
- listed by `hyper jobs dags sla-misses [--name DAG]`,
  `GET /api/sla-misses?name=`, `AdminAPI.list_sla_misses`, and reported by
  `hyper jobs doctor` (`sla_misses`: the last day's, and how many of those
  runs are still going -- an OPEN miss is a run late right now).

An SLA is judged for runs a schedule or a manual trigger created: a backfill
re-does instants whose SLA is long past, and a child run is measured by its
parent node's SLA. A manual run for a past instant (`--logical-at`) is late
from the start, and says so.

**Run timeout.** `run_timeout_seconds` after the run's start, a run still
running is failed: its queued and waiting jobs are cancelled, its claimed and
running ones asked to cancel (the cooperative cancel their workers honour --
an `async` task is cancelled at its next await), its child runs time out with
it, and its gate releases nothing more (`jorb_dag.timed_out_at`; its outcome
is FAILED from then on, so `on_failed` follows). Once, by a deadline (kind
`jobs.run_timeout`): a run that reached its outcome first keeps it. A
timed-out run stays failed: retrying one of its jobs does not revive it.

**Who fires them.** The monitor (`hyper jobs monitor`, or an installed queue's
housekeeping) runs the engine's due deadlines every cycle (its `run deadlines`
sweep) and deletes the ledger's settled rows past their retention. These kinds
are declared to the monitor's runner (`DeadlineKind.runner`, `jobs.monitor`),
so it fires only them: an application's own kinds on the same ledger are its
`DeadlineSweeper`'s, and neither loop fires the other's. A deadline
counting from a start that has not happened yet is re-armed at the instant it
is really due. `hyper jobs doctor` names an SLA or run-timeout deadline past
its moment that nothing fired, or one whose handler failed for good
(`run_deadlines`).

## Operating

Everything below is the same verb on three surfaces: the CLI (`hyper jobs
dags ...`, `hyper jobs jobs ...`), the admin API on the front (a signed-in
session or a platform API key: reads need `jobs.view`, acts `jobs.operate`),
and the front's pages. The Python verbs are `AdminAPI`'s, which both of the
others call.

| CLI (`hyper jobs dags ...`) | Admin API | What |
| --- | --- | --- |
| `list [--history NAME] [--params-schema NAME]` | `GET /api/dags`, `GET /api/dags/{name}` | declared DAGs, their versions, a DAG's params schema |
| `trigger NAME [--params] [--logical-at]` | `POST /api/dags/{name}/trigger` | start a run (201; 200 when it existed) |
| `runs [--name] [--state]` | `GET /api/dags/{name}/runs` | runs, newest first, with their state |
| | `GET /api/dags/{name}/grid` | the newest runs against the DAG's nodes, each node's state in each run |
| `show RUN [--spec]` | `GET /api/dag-runs/{id}` | one run: identity, interval, params, parent run, child runs, jobs (rule, `upstream_failed`, map index; the API adds each job's `asset_values`), graph |
| `visualize RUN` | | the run's levels |
| `limits NAME` | `PATCH /api/dags/{name}/limits` | set `max_active_runs` / `max_active_jobs` (an integer, or `none`) |
| `clear RUN --node N [--node M] [--no-downstream] [--only-failed] [--resume] [--cancel-running] [--reason]` | `POST /api/dag-runs/{id}/clear` | put nodes -- and everything after them -- back through the run's gate |
| `rerun RUN [--only-failed] [--resume] [--cancel-running] [--reason]` | `POST /api/dag-runs/{id}/rerun` | run the whole run again, in place |
| `mark RUN --node N --state finished\|dead_lettered\|skipped [--result JSON] [--reason]` | `POST /api/dag-runs/{id}/nodes/{node}/mark` | set a node's outcome by hand |
| `cancel RUN [--reason]` | `POST /api/dag-runs/{id}/cancel` | cancel every live job of the run and of its child runs |
| `backfill NAME --start --end [--max-active-runs] [--schedule] [--params]` | `POST /api/dags/{name}/backfills` | start a backfill |
| `backfills [--name]` | `GET /api/backfills` | backfills with their progress |
| `cancel-backfill ID` | `POST /api/backfills/{id}/cancel` | cancel a backfill and its live runs |
| `sla-misses [--name]` | `GET /api/sla-misses` | SLA misses, newest first, open ones marked |

A run's jobs are jobs like any other: `hyper jobs jobs mark ID --state ...`
(`POST /api/jobs/{id}/mark`) marks one by id (a mapped node's child too), and
`hyper jobs jobs logs ID [--attempt N] [--follow]` (`GET
/api/jobs/{id}/logs`) shows what it logged in each attempt.

### Clearing nodes, and rerunning a run

`dags clear RUN --node transform` puts `transform` and every node after it
(`--no-downstream`: only it) back to `waiting`, to be released again by the
run's gate by their trigger rules over their upstreams as they are now: a
finished upstream that was not cleared counts as finished, so clearing a
mid-graph node re-runs it and what follows, and nothing before it. In one
transaction, under the run's lock:

- a cleared node's attempt is gone -- its result, errors and error budget,
  its branch and skips, a parked wait -- and so are its DXE checkpoints and
  streams (`--resume` keeps them: completed steps fast-forward). Its history
  and its attempt logs are kept, and its next attempt is numbered after its
  last;
- a **mapped** node's children are its expansion: clearing it discards them
  (their rows, with their history) and the gate expands it again from its
  upstream's list once that has finished -- a list that changed length gets
  as many children as it now has;
- a node that started a **child run** waits on its own upstreams again
  (it follows its child run only once it has run), and its next attempt runs
  that child run again in place -- one run per logical instant -- and parks
  on it. A child run still going when its node is cleared is waited on, not
  restarted;
- a node a worker holds (claimed or running) is refused by name, unless
  `--cancel-running`: then its execution is asked to stop (`jorb_cancel`) and
  fenced out (its epoch moves on), and it is cleared with the rest;
- `--only-failed` keeps, of the nodes the selection reaches, only the
  dead-lettered and cancelled ones; what they parked (`upstream_failed`)
  follows them when they finish, as for a retry;
- a run that had reached its outcome, with no failure left after the clear,
  runs again: a declared DAG's run goes back through admission (`queued`, then
  `running` when the DAG is under its `max_active_runs`), an anonymous one
  runs at once. One with a dead-lettered or cancelled node left keeps its
  outcome, and its gate releases the cleared nodes as it releases a retried
  job. A run past its run timeout is timed out no longer, and its run timeout
  is armed again, counted from now. Its `on_finished` / `on_failed` callbacks
  were latched by its first outcome and are not called again; its SLA misses
  stay recorded.

`dags rerun RUN` is the clear of every node: the run again, in place -- the
same id, logical instant and params (a run is its DAG's one run for that
instant). `--only-failed` reruns its failed nodes.

### Marking an outcome

`dags mark RUN --node load --state finished --reason "loaded by hand"` sets
the node's outcome without running anything: `finished` (with `--result
JSON`, the result a node bound to it receives), `dead_lettered` (its error
names you and the reason) or `skipped`. Its dependents follow exactly as from
a worker's outcome: a dead letter marked finished releases its all_finished
downstream, a skip is judged by each downstream's trigger rule, and the run
settles from it (a failed run whose only failure was marked finished is
running again). No job hook runs (`on_success`, `on_failure`). Refused by
name: a node a worker holds (cancel it first), the state it is already in, a
node following a child run that is still going, and a mapped node with
children still to run -- their outcome would overturn the mark.

Every clear, rerun, mark and cancel is recorded in the jobs' history with the
operator as its actor -- an `hyperdjango.audit.Actor`, recorded as
`jorb_history.actor_id` / `actor_via`: the signed-in account (`session`), an
API key's owner (`api_key`), `cli` from the CLI (no account named: the host
login is not one) -- and the reason as `detail.reason`
(`hyper jobs jobs history ID`'s `By` column, the job's page) -- as is every
job verb's: a job's cancel, retry and rerun, its re-prioritise and re-pin
(their own `priority_set` / `app_version_set` events), and a fork or enqueue
by hand (on the new job's `enqueued` row); what the run's
gate does after it is the engine's. `hyperdjango_jobs_operator_actions_total{action}`
counts them (`clear`, `rerun`, `mark`, `cancel_run`).

### The pages

The front (`/`, signed in) has a page per level, each refreshing itself with
htmx like the rest of the admin, each an operator's actions behind
`jobs.operate` (a viewer sees no button; the routes refuse one anyway, and
every action carries the CSRF token):

| Page | What |
| --- | --- |
| `/dags` | the declared DAGs: queue, nodes, version, limits, runs running and queued |
| `/dags/{name}` | the DAG's definition and its **grid**: its newest runs (columns) against its nodes (rows), each cell the node's state in that run, a link to the run; an operator's trigger form (params as JSON, a logical date) |
| `/dag-runs/{id}` | the run: its state and identity; its **graph** (one box per node, coloured by state, a mapped node's children counted on it, laid out by level; a run of more than `run_views.MAX_GRAPH_NODES` nodes is listed, not drawn); its jobs, paged (`?offset=&limit=`), each with its **gantt** bar (its start and finish in the run's span) and the asset values it was handed (`param = asset[partition], value from <event>`); an operator's **Rerun**, **Rerun failed**, **Cancel run**, and per node **Clear**, **Clear only**, **Mark finished / failed / skipped** |
| `/jobs/{id}` | one job: its detail, its history with who acted, its attempts' **logs** (choose the attempt), an operator's rerun, cancel and mark |
| `/backfills` | the backfills: each one's ticks walked as a progress bar, its runs by state, an operator's cancel |

`hyper jobs jobs why ID` on a waiting node answers `waiting_on_dag` with its
rule, its upstreams by outcome and the gate's verdict. `hyper jobs doctor`
names waiting DAG jobs parked `upstream_failed` (`blocked_waiters`), gates no
monitor is settling (`dag_runs`), parked waits nothing woke (`parked_waits`),
the last day's SLA misses (`sla_misses`) and SLA or run-timeout deadlines
nothing fired (`run_deadlines`); a mapping or a binding refused, a branch
naming no downstream node and a failed child run are dead letters, named in
their errors. `hyperdjango_jobs_dag_runs_created_total{trigger}` counts runs
created; per-DAG numbers are the admin API's. The runbooks are in
[OPERATIONS.md](OPERATIONS.md#runbook-clearing-a-failed-dag-node).

## Anonymous runs: `DAGBuilder`

```python
builder = client.dag("adhoc-report", queue="reports")
extract = builder.add("etl_extract", {"source": "sales"})
load = builder.add("etl_load", {"table": "t"}, depends_on=[extract])
nodes = await builder.execute(client)  # {node: job_id}, one transaction
ok = await client.wait_for_dag(builder.dag_id, timeout=3600)
```

A graph built at call time and executed once, as a run with no definition,
logical instant or params. Its jobs go through the same gate, and any acyclic
graph is accepted. `add()` takes `trigger_rule=` and `short_circuit=`, a
named node passed in `kwargs` binds its result (checked against the job's
registered task under an early trigger rule, as a declared node is),
`asset_value(...)` an unpartitioned asset's value, and a task may return a
`Branch` naming named nodes; mapping and child runs are declared DAGs'. A
test drives the run by its id: `await drive_inline(builder.dag_id)`.
