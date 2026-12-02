"""Resources: a task's clients injected by type, never stored, overridable in tests.

- the rule: a parameter annotated with a class that is not a JSON value type
  is a resource; str/int/BaseModel/Enum/containers/unions are arguments;
- an enqueue, a schedule or a DAG node passing a resource is refused by name,
  and the typed enqueue does not count one as missing;
- injection on the worker: the queue's provider, the application's
  (``app.provide``, read by ``install``) when the queue has none, the queue's
  winning; an override (``resources=``) in the inline runner; a parameter
  with a default is left to it;
- no provider: the job is dead-lettered at claim, naming the parameter and the
  type, and its task never ran;
- lifetime: factories (sync, async, async generator) build once when the
  resources start, generators close when they stop; ``queue.start()`` with
  unbuilt factories is refused; a running queue's fleet workers inject.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any  # the annotation the variadic case is about

import pytest
from hyperdjango import HyperApp
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.jobs import Job, JobFailedError, dag, job
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.resources import (
    JobResources,
    ResourceArgumentRefused,
    ResourcesNotStarted,
    is_resource_type,
    resource_params,
)
from hyperdjango.jobs.testing import run_dag_inline, run_inline
from hyperdjango.validation.core import BaseModel

#: How long a job may take on the queue's real worker.
RUN_TIMEOUT_SECONDS = 30.0


@dataclass
class Warehouse:
    """A client a job is handed: what it loaded, by day."""

    name: str
    loaded: list[str] = field(default_factory=list)

    async def load(self, day: str) -> int:
        self.loaded.append(day)
        return len(self.loaded)


@dataclass
class Mailer:
    sent: list[str] = field(default_factory=list)


class Shape(Enum):
    ROUND = "round"


class Params(BaseModel):
    n: int = 1


#: How many times each task body ran: a refused job's never did.
RAN: dict[str, int] = {}


@job(name="tr_load")
class LoadOrders(Job):
    async def task(self, day: str, wh: Warehouse) -> dict[str, str | int]:
        RAN["tr_load"] = RAN.get("tr_load", 0) + 1
        return {"warehouse": wh.name, "loads": await wh.load(day)}


@job(name="tr_notify")
async def notify(to: str, mailer: Mailer, wh: Warehouse | None = None) -> int:
    mailer.sent.append(to)
    return len(mailer.sent)


@job(name="tr_optional")
async def optional(mailer: Mailer = Mailer(sent=["default"])) -> list[str]:
    return mailer.sent


@job(name="tr_values")
async def values(
    a: str, b: int, c: Params, d: Shape, e: dict[str, int], f: list[str] | None = None
) -> int:
    return b


@job(name="tr_variadic")
async def variadic(*args: Warehouse, **kwargs: Any) -> int:
    return len(kwargs)


@dag(name="tr.nightly")
def nightly() -> None:
    LoadOrders.node(day="2026-11-01")


def test_a_class_that_is_not_a_json_value_type_is_a_resource():
    assert resource_params(LoadOrders.typed_task()) == {"wh": Warehouse}
    # a union is not a class: an optional client is a resource only by its
    # class, so `Warehouse | None` takes an argument
    assert resource_params(notify.typed_task()) == {"mailer": Mailer}
    assert resource_params(values.typed_task()) == {}
    for value_type in (str, int, float, bool, dict, list, Params, Shape, object, Any):
        assert not is_resource_type(value_type), value_type
    # *args / **kwargs take arguments whatever they are annotated with
    assert resource_params(variadic.typed_task()) == {}
    assert is_resource_type(Warehouse) and is_resource_type(Database)


def test_a_node_passing_a_resource_is_refused_and_omitting_one_is_not_missing():
    # checked with the node's arguments, before the @dag body is looked for
    with pytest.raises(
        ResourceArgumentRefused, match=r"wh \(Warehouse\) is a resource"
    ):
        LoadOrders.node(day="d", wh="w")
    # A DAG declared without its resource argument is accepted (nightly above).
    assert nightly.spec.nodes[0].kwargs == {"day": "2026-11-01"}


async def test_an_enqueue_or_schedule_naming_a_resource_is_refused(
    database: Database, unique_queue: str
):
    queue = JobQueue(database, name=unique_queue, workers=1)
    with pytest.raises(ResourceArgumentRefused, match="wh"):
        await queue.enqueue(LoadOrders, day="d", wh="not a warehouse")
    with pytest.raises(ResourceArgumentRefused, match="mailer"):
        await queue.enqueue_many(notify, [{"to": "a"}, {"to": "b", "mailer": 1}])
    with pytest.raises(ResourceArgumentRefused, match="wh"):
        queue.schedule(LoadOrders, every_seconds=60, kwargs={"day": "d", "wh": 1})
    with pytest.raises(ResourceArgumentRefused, match="wh"):
        await LoadOrders.enqueue(queue.client, day="d", wh=1)
    # the typed enqueue does not want it: it is not missing
    job_id = await LoadOrders.enqueue(queue.client, queue=unique_queue, day="d")
    stored = await database.query_val("SELECT kwargs FROM jorb WHERE id = $1", job_id)
    assert stored == {"day": "d"}
    assert await database.query_val("SELECT count(*) FROM jorb") == 1


async def test_the_queue_provider_is_injected_and_a_test_override_wins(
    database: Database, unique_queue: str
):
    queue = JobQueue(database, name=unique_queue, workers=1)
    real = Warehouse("real")
    queue.provide(Warehouse, real)
    assert await run_inline(LoadOrders, queue=queue, day="d1") == {
        "warehouse": "real",
        "loads": 1,
    }
    fake = Warehouse("fake")
    assert await run_inline(
        LoadOrders, queue=queue, resources={Warehouse: fake}, day="d2"
    ) == {"warehouse": "fake", "loads": 1}
    assert real.loaded == ["d1"] and fake.loaded == ["d2"]
    # replacing the provider with an instance is the test's other override
    queue.provide(Warehouse, fake)
    assert (await run_inline(LoadOrders, queue=queue, day="d3"))["warehouse"] == "fake"
    # never stored: the row keeps the arguments only
    rows = await database.query("SELECT kwargs FROM jorb ORDER BY id")
    assert [r["kwargs"] for r in rows] == [{"day": "d1"}, {"day": "d2"}, {"day": "d3"}]


async def test_a_dag_node_is_injected_too(database: Database, unique_queue: str):
    queue = JobQueue(database, name=unique_queue, workers=1)
    queue.provide(Warehouse, Warehouse("dag"))
    run = await run_dag_inline(nightly, queue=queue)
    assert run.result("tr_load") == {"warehouse": "dag", "loads": 1}


async def test_no_provider_dead_letters_the_job_at_claim_by_name(
    database: Database, unique_queue: str
):
    RAN.pop("tr_load", None)
    with pytest.raises(JobFailedError) as failed:
        await run_inline(LoadOrders, queue=unique_queue, using=database, day="d")
    message = str(failed.value)
    assert "'wh' needs a Warehouse" in message and "queue.provide(Warehouse" in message
    row = await database.query_one("SELECT state, started_at FROM jorb")
    # refused at claim: the task never started, let alone ran
    assert row["state"] == "dead_lettered" and row["started_at"] is None
    assert "tr_load" not in RAN


async def test_a_resource_with_a_default_is_left_to_it(database: Database):
    assert await run_inline(optional, using=database) == ["default"]


async def test_the_applications_provider_is_read_through_install(
    database: Database, unique_queue: str
):
    app = HyperApp(title="resources")
    queue = JobQueue(database, name=unique_queue, workers=1)
    queue.install(app)
    app.provide(Mailer, Mailer())
    app.provide(Warehouse, Warehouse("app"))
    assert await run_inline(notify, queue=queue, to="ops") == 1
    assert (await run_inline(LoadOrders, queue=queue, day="d"))["warehouse"] == "app"
    # the queue's own provider wins over the application's
    queue.provide(Warehouse, Warehouse("queue"))
    assert (await run_inline(LoadOrders, queue=queue, day="d"))["warehouse"] == "queue"


async def test_factories_build_once_and_their_generators_close():
    events: list[str] = []

    def sync_factory() -> Mailer:
        events.append("mailer built")
        return Mailer()

    async def warehouse_factory():
        events.append("warehouse opened")
        yield Warehouse("pooled")
        events.append("warehouse closed")

    resources = JobResources()
    resources.provide(Mailer, sync_factory)
    resources.provide(Warehouse, warehouse_factory)
    assert resources.needs_start
    await resources.start()
    await resources.start()  # once
    first = resources.get(Warehouse)
    assert isinstance(first, Warehouse) and first is resources.get(Warehouse)
    assert events == ["mailer built", "warehouse opened"]
    with pytest.raises(RuntimeError, match="after the resources started"):
        resources.provide(Mailer, sync_factory)
    await resources.stop()
    assert events[-1] == "warehouse closed"
    with pytest.raises(LookupError, match="factory that has not started"):
        resources.get(Warehouse)
    with pytest.raises(TypeError, match="JSON value type"):
        resources.provide(str, "x")


async def test_a_running_queues_workers_inject_and_unbuilt_factories_refuse_start(
    database: Database, unique_queue: str
):
    async def warehouse_factory():
        yield Warehouse("fleet")

    queue = JobQueue(
        database,
        name=unique_queue,
        workers=1,
        poll_interval_seconds=0.1,
        monitor=None,
        scheduler_interval_seconds=None,
    )
    queue.provide(Warehouse, warehouse_factory)
    with pytest.raises(ResourcesNotStarted, match="start_resources"):
        queue.start()
    await queue.start_resources()
    queue.start()
    try:
        job_id = await queue.enqueue(LoadOrders, day="d")
        result = await queue.client.wait_for_result(job_id, timeout=RUN_TIMEOUT_SECONDS)
        assert result == {"warehouse": "fleet", "loads": 1}
    finally:
        await asyncio.to_thread(queue.stop, 15)
        await queue.stop_resources()
