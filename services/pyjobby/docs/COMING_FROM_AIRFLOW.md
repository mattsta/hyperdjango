# Coming from Airflow

If you write Airflow DAGs today, you already know most of what the job engine
asks of you. A DAG is a function decorated with `@dag` whose body wires
nodes together with `>>`; a task is a node of an `@job`; a run has a logical
instant and a data interval; a schedule fires one run per tick; a backfill
walks a range of ticks. What changes is underneath: every task is a durable
job in PostgreSQL, so a run survives restarts, a task can checkpoint its own
steps, a sensor waits without holding a worker, and the scheduler, the
workers and your application share one database and one transaction.

This page maps Airflow's concepts onto the engine's, translates a typical
Airflow DAG line by line, and says how the parts Airflow has and the engine
deliberately does not are done here instead. Every example of ours on this
page is executed by `pyjobby_tests/test_coming_from_airflow_examples.py`,
from the page itself.

## Concepts, side by side

| Airflow | Here | Notes |
| --- | --- | --- |
| DAG (`@dag`, `DAG(...)`) | `@dag` on a function whose body builds the graph; `queue.dag(fn)` declares it on a queue | The body runs once, at import, and the graph is written to `jorb_dag_definition` when the queue starts: a scheduler, the CLI and the API start runs from that row without importing your code. [DAGs](DAGS.md#declaring-a-dag) |
| Task, `@task` (TaskFlow) | a node: `some_job.node(...)` of an `@job` function or a `Job` class | Each node of a run is one job row with its own attempts, history and logs. [Writing jobs](writing-jobs.md) |
| `>>`, `<<`, `set_upstream` | `a >> b`, `a >> [b, c]`, `[a, b] >> c`, `b << a`; passing a node as an argument also makes the edge | A cycle, two nodes with one name, or an argument the task does not take is refused at import. |
| Operators (Python, Bash, SQL, HTTP, ...) | a job | [Operators are jobs](#operators-are-jobs) |
| XCom, TaskFlow return values | a node passed as an argument binds its result to that parameter; `self.run.upstream` (`current_run().upstream` in a function) has every finished upstream's result by node name | Typed against the parameter's annotation. A large result lives in a result store, not in the row. [Data flow](DAGS.md#data-flow-results-by-node) |
| `schedule=` (cron, timedelta), timetables | `queue.schedule(dag, cron=..., timezone=...)`, or `every_seconds=` with `anchor=` | Timezones and daylight saving are handled by the cron series. A custom timetable is a cron expression or a fixed interval. [Recurring scheduler](RECURRING_SCHEDULER.md#a-schedule-that-starts-a-dag-run) |
| Logical date, `data_interval_start` / `data_interval_end` | `self.run.logical_at`, `self.run.interval_start`, `self.run.interval_end` | The `RunContext` every job of a run reads. [The run context](DAGS.md#the-run-context) |
| `catchup=True`, `airflow dags backfill` | `backfill_limit=N` on the schedule; `hyper jobs dags backfill` / `queue.backfill(...)` for a range | [Catchup is a bounded backfill](#catchup-is-a-bounded-backfill) |
| Trigger a run with `conf`; `params` | `hyper jobs dags trigger NAME --params JSON`, `queue.trigger(dag, params=...)`, `POST /api/dags/{name}/trigger`; `@dag(params=Model)` types them | Params are validated against the type wherever a run is created, and refused by field name. [Typed params](DAGS.md#typed-params) |
| Sensors, `mode="reschedule"`, deferrable operators and triggers | a `Sensor` subclass with a `poke()`; the parked waits `wait_message`, `wait_event`, `wait_jobs`, `wait_dag_run` | A sensor holds no worker between pokes; a parked wait is woken by the writer of what it waits for. `soft_fail=True` is `on_timeout = SensorTimeout.SKIP`. [Sensors](DAGS.md#sensors-and-waiting-without-a-worker) |
| Trigger rules | `trigger_rule=` on the node | Every Airflow rule has one here: `all_success` is `all_finished`, `one_success` is `one_finished`, `none_failed_min_one_success` is `none_failed_min_one_finished`, `all_done_min_one_success` is `all_done_min_one_finished`; `all_done`, `all_failed`, `all_skipped`, `one_failed`, `one_done`, `none_failed`, `none_skipped` and `always` keep their names. Airflow's older spellings are the same rules: `none_failed_or_skipped` is `none_failed_min_one_finished`, `dummy` is `always`. `all_done_setup_success` is the rule of Airflow's teardown tasks, which have no counterpart: a cleanup here is an `all_done` node. A *cancelled* upstream (an operator's cancel; Airflow has none) counts as done for `all_done`, `one_done` and `none_skipped`. [Trigger rules](DAGS.md#trigger-rules) |
| `@task.branch`, `BranchPythonOperator` | the task returns `Branch("node", ...)` | The other direct downstream nodes count the branch as skipped. [Branch and short-circuit](DAGS.md#branch-and-short-circuit) |
| `@task.short_circuit` | `.node(short_circuit=True)`; the task returns a bool | `False` skips everything downstream. |
| Dynamic task mapping, `.expand()`; `.partial(x=...).expand(y=...)` | `some_job.expand(arg=upstream_node)`; `some_job.expand(map_over="y", y=list_node, x=other_node)` | One child job per element of the upstream's list, collected in order; at most `JOB_ENGINE_MAX_MAP_LENGTH`. A `.partial()` argument, a value or another upstream node, is the same for every child (a node's whole result); `map_over=` names the mapped argument when several are nodes. [Dynamic mapping](DAGS.md#dynamic-mapping) |
| `TriggerDagRunOperator`, SubDAGs | `other_dag.node(params=...)` starts a child run and finishes with it | The node waits on the child run without a worker. Its retries are the child DAG's nodes': a retry option on the node is refused, `node_defaults`' retry keys are left off it. [Child DAG runs](DAGS.md#child-dag-runs) |
| TaskGroups | node names (`extract.orders`, `extract.customers`) | [TaskGroups](#taskgroups) |
| Pools | a queue: `queue=` on the node, its size declared with `JobQueue(..., max_active_jobs=N)` (or set live with `hyper jobs queues limits Q --max-active-jobs N`) | A queue also takes a rate limit and fair-share lanes. [Pools are queues](#pools-are-queues) |
| `max_active_runs`, `max_active_tasks` | `@dag(max_active_runs=..., max_active_jobs=...)` | `hyper jobs dags limits NAME` changes them live. [How much runs at once](DAGS.md#how-much-runs-at-once) |
| `priority_weight` | `priority=` on the node or the enqueue | Lower is more urgent. There are no weight rules. |
| `retries`, `retry_delay`, `retry_exponential_backoff`, `max_retry_delay` | `max_attempts=`, `retry_delay_seconds=`, `retry_strategy=`, `retry_backoff=`, `max_retry_delay_seconds=` on the node, or the same settings on the `Job` class | `max_attempts` counts attempts, not retries: Airflow's `retries=3` is `max_attempts=4`. A `Job` class adds `retry_on` and `idempotent`. [Retries](writing-jobs.md#retries-and-failure) |
| `default_args` | `@dag(node_defaults={...})` | Node options every node takes unless it names its own. [Declaring a DAG](DAGS.md#declaring-a-dag) |
| `sla`, `sla_miss_callback` | `@dag(sla_seconds=..., on_sla_miss=...)`, a node's own `sla_seconds=` | A miss is recorded once and handed to a job. [Run policies](DAGS.md#run-policies-callbacks-slas-run-timeout) |
| `execution_timeout`, `dagrun_timeout` | `Job.timeout_seconds` (or `timeout_seconds=` on the node); `@dag(run_timeout_seconds=...)` | Steps take their own `timeout=`. [Timeouts](writing-jobs.md#timeouts) |
| DAG `on_success_callback` / `on_failure_callback` | `@dag(on_finished=..., on_failed=...)`: jobs | Enqueued once, in the transaction that stores the run's outcome. |
| Task callbacks | `Job.on_success`, `on_retry`, `on_failure`; `@job(on_failure=...)` | [Lifecycle hooks](writing-jobs.md#lifecycle-hooks-act-on-an-outcome-once-it-is-recorded) |
| Clear a task (and downstream), clear a run | `hyper jobs dags clear RUN --node N`, `hyper jobs dags rerun RUN` | [Operating it](#operating-it) |
| Mark success / mark failed | `hyper jobs dags mark RUN --node N --state finished`, `dead_lettered` or `skipped` | |
| Grid, Graph and Gantt views | `/dags/{name}` (grid) and `/dag-runs/{id}` (graph and gantt) on the front | [The pages](DAGS.md#the-pages) |
| Task logs per try | `self.log` in a job; `hyper jobs jobs logs ID --attempt N` | |
| Variables, Connections | settings, HyperSecret, the platform's clients | [Variables and Connections](#variables-and-connections) |
| Datasets, data-aware scheduling | `@job(outlets=[...])` records an asset; `@dag(on_update=OnUpdate(...))` runs on its updates | [Assets](ASSETS.md#automation-assets-and-dags-scheduled-on-data) |
| DAG versioning | every run stores the graph it was built from and its hash | `hyper jobs dags show RUN --spec`, `hyper jobs dags list --history NAME`. |
| RBAC, multi-tenancy | the `jobs_viewer` / `jobs_operator` roles, platform API keys, a job runs in its enqueuer's tenant | [Admin tools](ADMIN_TOOLS.md#the-web-admin-on-the-service-front) |
| Executors, worker queues | `queue.install(app)` (workers inside your application), `hyper jobs worker` fleets, `--isolation processes`, `capability=` | [Executors are workers on queues](#executors-are-workers-on-queues) |
| REST API | `/api/...` on the front, behind a session or an API key | [Scripting the API](ADMIN_TOOLS.md#scripting-the-api-with-a-key) |
| CLI | `hyper jobs ...` | [Operating it](#operating-it) |

## A typical Airflow DAG, translated

A night's orders are extracted once the export has landed, loaded once per
region into the warehouse pool, and reported on in full or as a delta
depending on the run's params; a notification follows whichever report ran,
a cleanup runs whatever happened, and the run has an SLA, a timeout and
callbacks.

### In Airflow

<!-- doc-example: illustrative — Airflow's API, shown for comparison; not run here -->
```python
from datetime import datetime, timedelta

from airflow.decorators import dag, task
from airflow.operators.bash import BashOperator
from airflow.sensors.filesystem import FileSensor
from airflow.utils.trigger_rule import TriggerRule


@dag(
    dag_id="orders.nightly",
    schedule="0 2 * * *",
    start_date=datetime(2026, 1, 1, tz="Europe/Berlin"),
    catchup=True,
    max_active_runs=1,
    max_active_tasks=8,
    params={"full": False},
    dagrun_timeout=timedelta(hours=6),
    sla_miss_callback=late,
    on_success_callback=run_outcome,
    on_failure_callback=run_outcome,
    default_args={
        "retries": 3,
        "retry_delay": timedelta(minutes=5),
        "retry_exponential_backoff": True,
        "sla": timedelta(hours=4),
    },
)
def orders_nightly():
    landed = FileSensor(
        task_id="export_landed",
        filepath="/exports/{{ ds }}/orders.csv",
        poke_interval=300,
        timeout=3 * 3600,
        mode="reschedule",
        soft_fail=True,
    )

    @task
    def extract(data_interval_start=None, data_interval_end=None) -> list[str]:
        rows = fetch_orders(data_interval_start, data_interval_end)
        save_rows(rows)
        return sorted({row["region"] for row in rows})

    @task(pool="warehouse")
    def load_region(region: str) -> int: ...

    @task.branch
    def choose(params=None) -> str:
        return "full_report" if params["full"] else "delta_report"

    @task
    def full_report(counts: list[int]) -> str: ...

    @task
    def delta_report(counts: list[int]) -> str: ...

    @task(trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS)
    def notify() -> str: ...

    cleanup = BashOperator(
        task_id="cleanup",
        bash_command="echo cleaned up",
        trigger_rule=TriggerRule.ALL_DONE,
    )

    regions = extract()
    landed >> regions
    counts = load_region.expand(region=regions)
    reports = [full_report(counts), delta_report(counts)]
    counts >> choose() >> reports
    reports >> notify()
    reports >> cleanup


orders_nightly()
```

### Here

The jobs, one module:

<!-- airflow-example: orders/jobs.py -->
```python
import asyncio
from datetime import datetime

from hyperdjango.jobs import (
    Branch,
    Sensor,
    SensorTimeout,
    current_run,
    job,
    require_run,
)
from hyperdjango.validation.core import BaseModel

#: Stands in for the warehouse: the rows each night and region holds.
WAREHOUSE: dict[str, list[dict[str, str | int]]] = {}


class OrdersParams(BaseModel):
    full: bool = False


def export_ready(night: datetime) -> bool:
    return True  # stands in for "has that night's export landed?"


def fetch_orders(since: datetime, until: datetime) -> list[dict[str, str | int]]:
    # stands in for reading the source system between the two instants
    return [
        {"id": 1, "region": "eu", "amount": 10},
        {"id": 2, "region": "us", "amount": 20},
        {"id": 3, "region": "eu", "amount": 30},
    ]


@job(name="orders_export_landed")
class ExportLanded(Sensor):
    poke_interval_seconds = 300  # mode="reschedule": no worker held between pokes
    timeout_seconds = 3 * 3600  # from the first poke
    on_timeout = SensorTimeout.SKIP  # soft_fail=True

    async def poke(self) -> bool:
        return export_ready(self.run.logical_at)


@job(name="orders_extract")
async def extract() -> list[str]:
    run = current_run()
    # {{ data_interval_start }} .. {{ data_interval_end }}: previous tick to this one
    rows = fetch_orders(run.interval_start, run.interval_end)
    WAREHOUSE[f"orders:{run.logical_at.date()}"] = rows
    # small, unlike the rows: what the next node maps over
    return sorted({str(row["region"]) for row in rows})


@job(name="orders_load_region")
async def load_region(region: str) -> int:
    night = current_run().logical_at.date()
    rows = [row for row in WAREHOUSE[f"orders:{night}"] if row["region"] == region]
    WAREHOUSE[f"loaded:{night}:{region}"] = rows
    return len(rows)


@job(name="orders_choose")
async def choose() -> Branch:
    params = require_run().params_as(OrdersParams)  # {{ params }}, typed
    return Branch("full_report" if params.full else "delta_report")


@job(name="orders_report")
async def report(kind: str, counts: list[int]) -> str:
    return f"{kind}: {sum(counts)} orders"


@job(name="orders_notify")
async def notify() -> str:
    return "sent"  # post to a channel


@job(name="orders_cleanup")
async def cleanup(command: str) -> str:
    # BashOperator: a subprocess inside a job
    process = await asyncio.create_subprocess_exec(
        "sh", "-c", command, stdout=asyncio.subprocess.PIPE
    )
    out, _ = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"{command!r} exited {process.returncode}")
    return out.decode().strip()


@job(name="orders_outcome")
async def run_outcome(dag_run_id: int, dag: str, outcome: str) -> str:
    return f"{dag} run {dag_run_id}: {outcome}"  # page someone, post to a channel


@job(name="orders_late")
async def late(dag_run_id: int, dag: str, node: str | None, sla_miss_id: int) -> str:
    return f"{dag} run {dag_run_id} late: {node or 'the run'}"
```

The DAG:

<!-- airflow-example: orders/dag.py -->
```python
from hyperdjango.jobs import dag

from orders.jobs import (
    ExportLanded,
    OrdersParams,
    choose,
    cleanup,
    extract,
    late,
    load_region,
    notify,
    report,
    run_outcome,
)


@dag(
    name="orders.nightly",
    params=OrdersParams,
    max_active_runs=1,
    max_active_jobs=8,  # max_active_tasks
    sla_seconds=4 * 3600,  # done by 06:00 for the 02:00 run
    on_sla_miss=late,
    run_timeout_seconds=6 * 3600,  # dagrun_timeout
    on_finished=run_outcome,
    on_failed=run_outcome,
    # default_args: every node takes these unless it names its own
    node_defaults={
        "max_attempts": 4,  # retries=3: the engine counts attempts
        "retry_delay_seconds": 300,
        "retry_strategy": "exponential",
    },
)
def nightly() -> None:
    landed = ExportLanded.node()
    regions = extract.node()
    landed >> regions
    counts = load_region.expand(region=regions, queue="orders.warehouse")
    full = report.node(node_name="full_report", kind="full", counts=counts)
    delta = report.node(node_name="delta_report", kind="delta", counts=counts)
    counts >> choose.node() >> [full, delta]
    [full, delta] >> notify.node(trigger_rule="none_failed_min_one_finished")
    [full, delta] >> cleanup.node(command="echo cleaned up", trigger_rule="all_done")
```

The application that schedules it and runs its jobs:

<!-- airflow-example: orders/app.py -->
```python
from hyperdjango import HyperApp
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue

from orders.dag import nightly

app = HyperApp(title="Orders", database=get_setting("DATABASE_URL"))

orders = JobQueue(app.db, name="orders")
orders.dag(nightly)
orders.schedule(
    nightly,
    cron="0 2 * * *",
    timezone="Europe/Berlin",
    params={"full": False},  # each scheduled run's params
    backfill_limit=3,  # after an outage: the three most recent missed nights
    name="orders.nightly@02:00",
)
orders.install(app)  # workers, and the scheduler and monitor beside them

# The "warehouse" pool: a queue of its own, four slots across the fleet
warehouse = JobQueue(app.db, name="orders.warehouse", workers=4, max_active_jobs=4)
warehouse.install(app)
```

```bash
uv run hyper setup --app orders.app:app
uv run hyper start --app orders.app:app
uv run hyper jobs dags trigger orders.nightly --params '{"full": true}'
uv run hyper jobs dags backfill orders.nightly \
    --start 2026-10-01T02:00:00+02:00 --end 2026-10-31T02:00:00+01:00 \
    --max-active-runs 2
```

### What maps to what

- **The schedule.** `schedule="0 2 * * *"` with a Berlin `start_date` is
  `orders.schedule(nightly, cron="0 2 * * *", timezone="Europe/Berlin")`. Each
  tick starts one run whose logical instant is the tick and whose data
  interval runs from the previous tick to it, so `extract` reads exactly what
  Airflow's `data_interval_start` and `data_interval_end` gave it. Any number
  of schedulers firing the same tick land on the same run: a DAG has one run
  per logical instant.
- **Catchup.** A scheduler that was down fires at most `backfill_limit` missed
  ticks, the most recent first; anything older is a backfill you start on
  purpose, with `hyper jobs dags backfill` or `await orders.backfill(nightly,
  start=..., end=..., max_active_runs=2)`.
- **Retries.** `default_args` is `node_defaults`: every node takes those
  options unless it names its own, so a node that needs another budget says
  `.node(max_attempts=...)`. Airflow's `retries=3` is `max_attempts=4`: the
  engine counts attempts. A retry policy that belongs to the job itself, not
  to this DAG, goes on its class (`max_attempts = 4` beside `task`) and holds
  wherever the job is enqueued; a node or `node_defaults` value wins over it.
  `retry_exponential_backoff` is the `exponential` strategy (each wait twice
  the last; `retry_backoff=` changes the multiplier) and `max_retry_delay` is
  `max_retry_delay_seconds`.
- **The sensor.** `ExportLanded` pokes every five minutes and holds no worker
  in between (each poke is a checkpointed step, the wait a durable sleep).
  `soft_fail=True` is `on_timeout = SensorTimeout.SKIP`: past three hours it
  ends `skipped`, and every node after it is skipped with it but `cleanup`,
  whose `all_done` rule runs it whatever its upstreams did.
- **XCom.** `extract` returns the regions; `load_region.expand(region=regions)`
  receives one each, and the reports receive the list of the loads' results,
  in order, as their `counts` argument. Passing a node as an argument is both
  the edge and the XCom pull. Rows stay in the warehouse; what flows through
  the run is small.
- **The branch.** `choose` returns `Branch("full_report")` or
  `Branch("delta_report")`; the other report is skipped. `notify`'s rule,
  `none_failed_min_one_finished`, is Airflow's `NONE_FAILED_MIN_ONE_SUCCESS`,
  and `cleanup`'s `all_done` is Airflow's `ALL_DONE`.
- **Params.** `params={"full": False}` becomes a type, `OrdersParams`: a
  trigger with `{"full": "yes"}` is refused by name before any run exists.
  A job reads them typed: `current_run().params` is an `OrdersParams`, and
  `require_run().params_as(OrdersParams)` says so to a type checker (and
  refuses by name outside a run, where `current_run()` is `None`).
- **The pool.** The loads run on the queue `orders.warehouse`. Its
  `max_active_jobs=4` is the pool's size across every worker, written to the
  queue's control row when the application starts; `workers=4` is how many
  of this process's workers serve it. `hyper jobs queues limits
  orders.warehouse --max-active-jobs 6` changes it live, until the next
  start writes the declared 4 back.
- **SLA, timeout, callbacks.** `sla_seconds=4 * 3600` is the run's SLA,
  measured from its logical instant; a miss is recorded once and handed to
  `late`. `run_timeout_seconds` is `dagrun_timeout`: a run still going after
  six hours is failed and its live jobs cancelled. `run_outcome` is enqueued
  once when the run finishes or fails, in the transaction that stores the
  outcome, so a worker dying at that moment loses nothing.

## Testing: `dag.test()` is `run_dag_inline`

`hyperdjango.jobs.testing` runs a whole run inside a test, on the test's event
loop, with no worker thread and nothing mocked: the engine's own statements
claim and record every job, and the database decides the branch, the mapping
and the skips as it does in production.

<!-- airflow-example: orders/test_orders.py -->
```python
from datetime import UTC, datetime

from hyperdjango.jobs import DagRunState
from hyperdjango.jobs.testing import run_dag_inline, run_inline

from orders.app import orders
from orders.dag import nightly
from orders.jobs import cleanup


async def test_a_full_night() -> None:
    run = await run_dag_inline(
        nightly,
        queue=orders,
        params={"full": True},
        logical_at=datetime(2026, 11, 1, 1, tzinfo=UTC),
    )
    assert run.state is DagRunState.FINISHED
    assert run.result("orders_extract") == ["eu", "us"]
    assert run.result("orders_load_region") == [2, 1]  # one per region, in order
    assert run.result("full_report") == "full: 3 orders"
    assert run.node_states["delta_report"] == "skipped"  # the branch not taken
    assert run.result("orders_notify") == "sent"
    assert run.result("orders_cleanup") == "cleaned up"


async def test_the_shell_step_alone() -> None:
    assert await run_inline(cleanup, queue=orders, command="echo hello") == "hello"
```

`run.node_states` has every node's state and `run.result(node)` its result; a
sensor that keeps answering `False`, a durable sleep or a run held by
`max_active_runs` ends the drive with `InlineRunStalled`, naming what is still
in flight, instead of waiting. A run the test did not start -- the
schedule's (`await orders.fire_schedule("orders.nightly@02:00")` answers its
run id), a backfill's -- is driven the same way with `drive_inline(dag_id,
queue=orders)`. [Testing](TESTING.md#running-jobs-inline) has the rest.

## What you do differently here

### Operators are jobs

There is no operator library: a job is the operator, and the engine's
primitives make the common ones a few lines.

- **Python**: an `@job` function or a `Job` class.
- **Bash**: a subprocess inside a job, as `cleanup` above. Run the workers
  with `hyper jobs worker --isolation processes` when a crashing command must
  not take its neighbours with it.
- **SQL against this database**: `await self.transaction("load", fn, ...)`
  runs `fn(db)` and the step's checkpoint in one commit, so the write happens
  exactly once however often the job is retried
  ([transaction()](writing-jobs.md#transaction-exactly-once-for-writes-to-this-database)).
  SQL against another system is a client call inside `await self.step(...)`.
- **HTTP**: `hyperdjango.outcalls` sends a request with its own retries and
  dead letters ([outcalls](../../../docs/outcalls.md)), or a client call
  inside a step.
- **Anything with side effects**: wrap it in `self.step(name, fn, ...)`; a
  completed step is never run again on retry.

### Variables and Connections

The platform's settings are the variables: `get_setting("NAME")`, resolved
from your settings module, `HYPER_*` environment variables or a `.env` file
([settings](../../../docs/settings.md)). Secrets live in the HyperSecret
service, which rotates them while your workers run
([HyperSecret](../../hypersecret/README.md)). A connection is a client:
build it once per process and hand it to the tasks that ask for it with
`queue.provide(Warehouse, connect_warehouse)` and a task parameter annotated
`wh: Warehouse` ([resources](writing-jobs.md#resources-and-large-results)).
There is no second key/value store inside the job engine.

### Templated fields are the run context

There is no Jinja in task arguments. What `{{ ds }}`, `{{ data_interval_start
}}` or `{{ params.full }}` gave you is typed on the run context:
`self.run.logical_at`, `self.run.interval_start`, `self.run.params` -- an
instance of the DAG's params type (a function job reads `current_run()`, or
`require_run()` with no `None` to check). A node's arguments are fixed when the
DAG is declared; what varies per run is the run context.

### Catchup is a bounded backfill

Unbounded catchup does not exist: a scheduler that was down fires at most a
schedule's `backfill_limit` missed ticks (default none), and records the rest
as one skip. Re-running history is an explicit backfill over a range, with
at most `--max-active-runs` of its runs live, resumable after a restart, and
passing over ticks that already have a run
([backfills](DAGS.md#backfills),
[missed fires](RECURRING_SCHEDULER.md#missed-fires-after-an-outage-backfill_limit-default-0)).

### Executors are workers on queues

There is no executor to choose. Workers run inside your application
(`queue.install(app)`) or as a fleet (`hyper jobs worker --queue Q --workers
N`, as threads or `--isolation processes`), on any number of hosts, all
claiming from the same tables. A node goes to particular workers with
`queue=` or `capability=`, and a rolling deploy keeps in-flight work on the
build that started it with `app_version`
([code versions](OPERATIONS.md#pinning-in-flight-work-to-a-code-version)).
`hyper service install` writes the systemd units; a container platform runs
`hyper jobs worker` like any other process.

### Pools are queues

A queue is a pool: `JobQueue(..., max_active_jobs=N)` caps its claimed and
running jobs across the whole fleet, `rate_limit=` (per
`rate_period_seconds=`) caps starts per period, and `lane_limits=True`
applies those limits per lane (a node's `lane=`), so one tenant cannot
starve the others. Declared in code, they are written when the queue starts;
`hyper jobs queues limits Q --max-active-jobs N --rate-limit R --lane-limits`
sets the same row live, and a start writes the declared values back over it
([queue controls](OPERATIONS.md#queue-controls-live-no-restarts)). There are
no pool slot weights: a heavy task goes on a queue of its own.

### TaskGroups

There is no group object and no folding in the pages: name a group's nodes
with a common prefix (`node_name="extract.orders"`) and declare them
together -- the grid lists nodes in the order the DAG declares them. When a
group is really a pipeline of its own, make it a DAG and start it as a child
run with `other_dag.node(params=...)`: it is a run of its own, and `hyper
jobs dags show` prints a run's parent and its child runs.

### Datasets are assets

An Airflow Dataset is an asset here. A job that produces one declares it with
`@job(outlets=["orders_export"])`, and a DAG scheduled on it is
`@dag(on_update=OnUpdate("orders_export"))`: one run per update, however many
schedulers evaluate it. An outlet records that the dataset changed, not what
it holds, so its consumer reads it from storage as in Airflow; an asset whose
materializer answers `MaterializeResult(value=...)` (`@asset`) hands that
value to a node directly, `load.node(rows=asset_value("orders_daily"))`,
refused by name while a blocking check holds it. Assets go further -- partitions, checks, staleness,
freshness -- and [Coming from Dagster](COMING_FROM_DAGSTER.md) and
[Assets](ASSETS.md) cover them.

## Operating it

The Airflow UI's actions and the `airflow` CLI's commands are `hyper jobs`
verbs, admin API calls and buttons on the front's pages -- the same verb on
each surface ([DAGs: operating](DAGS.md#operating)).

| Airflow | Here |
| --- | --- |
| `airflow dags trigger -c` | `hyper jobs dags trigger NAME --params JSON [--logical-at ISO]` |
| `airflow dags backfill` | `hyper jobs dags backfill NAME --start --end --max-active-runs N`; progress in `hyper jobs dags backfills` |
| `airflow dags list`, `dags list-runs` | `hyper jobs dags list`, `hyper jobs dags runs --name NAME` (`list` lists the DAGs, as Airflow's does; their runs are `runs`) |
| `airflow dags pause` | `hyper jobs schedules disable NAME` (a schedule), `hyper jobs queues pause Q` (a queue) |
| Clear a task with downstream | `hyper jobs dags clear RUN --node N` (`--no-downstream`, `--only-failed`, `--resume`) |
| Clear a whole run | `hyper jobs dags rerun RUN [--only-failed]` |
| Mark success / failed / skipped | `hyper jobs dags mark RUN --node N --state finished` (`dead_lettered`, `skipped`) `--reason` |
| Task log for try N | `hyper jobs jobs logs ID --attempt N [--follow]` |
| Why is this task not running? | `hyper jobs jobs why ID` |
| `airflow tasks test` | `run_inline(SomeJob, ...)` in a test |
| `airflow dags test` | `run_dag_inline(dag, ...)` in a test; `drive_inline(dag_id)` for a run a schedule, backfill or trigger created |
| SLA misses | `hyper jobs dags sla-misses [--name NAME]` |
| Pools page | `hyper jobs queues list`, `hyper jobs queues limits Q` (live; `JobQueue(max_active_jobs=...)` in code) |

Every clear, rerun, mark and cancel is recorded in the job's history with who
did it and why. The front's pages (signed in) are `/dags` (the declared DAGs),
`/dags/{name}` (the grid of recent runs, and a trigger form), `/dag-runs/{id}`
(the graph, the gantt and the per-node actions), `/jobs/{id}` (one job and its
attempt logs) and `/backfills`; a viewer sees them and an operator acts on
them ([the pages](DAGS.md#the-pages),
[admin tools](ADMIN_TOOLS.md#the-web-admin-on-the-service-front)).

What to page on: `JobsSlaMissed`, `JobsDagRunTimedOut`, `JobsDeadLettered`,
`JobsNoLiveWorkers` and `JobsScheduleDisabled`, from the rule file the
engine ships; each has a runbook
([alerting](OPERATIONS.md#alerting-on-the-job-engine),
[clearing a failed node](OPERATIONS.md#runbook-clearing-a-failed-dag-node)).
`hyper jobs doctor` names what is wrong right now: runs whose gate nothing
settles, nodes parked behind a failure, SLA misses still open, deadlines
nothing fired.
