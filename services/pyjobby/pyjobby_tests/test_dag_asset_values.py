"""A DAG node takes an asset's value: ``asset_value(...)`` as a node argument.

- ``some_job.node(param=asset_value("key"))`` binds the asset's LATEST
  materialization's value, resolved when the node's job is claimed by the
  resolution an asset's ``ins=`` uses -- read back from its store, typed by
  the parameter's annotation -- and makes no edge;
- for a time-partitioned asset, the partition is the run's: the newest
  window that has ended at the run's logical instant;
- the materialization each argument came from is recorded with the node's
  job (``jorb_node_asset_value``) and shown on the run's API and page;
- a DAG started ``on_update`` of the asset reads the value that started it
  (the run automation created, driven with ``drive_inline``);
- refused by name at claim, the node dead-lettered once: a value whose
  blocking check failed, an asset never materialized, a run whose logical
  instant names no window yet, a partitioning an instant names nothing of;
  at declaration a caller's dict carrying the binding key and an argument
  that is no asset key.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import (
    AssetContext,
    CheckContext,
    CheckResult,
    DagRunState,
    DailyPartitions,
    MaterializeResult,
    OnUpdate,
    StaticPartitions,
    asset,
    asset_check,
    asset_value,
    dag,
    job,
)
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.asset_store import sync_assets
from hyperdjango.jobs.automation import evaluate_automations
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.declared import sync_dag_definitions
from hyperdjango.jobs.testing import (
    InlineRun,
    drive_inline,
    materialize_inline,
    run_dag_inline,
)
from hyperdjango.validation.core import BaseModel

from pyjobby_tests.utils.front import FrontHarness, Role


class Doc(BaseModel):
    rows: list[int]


@asset(key="dav_doc")
async def dav_doc(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value={"rows": [4, 5, 6]})


@asset(key="dav_daily", partitions=DailyPartitions(start=date(2026, 11, 1)))
async def dav_daily(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value={"day": str(ctx.asset_partition)})


@asset(key="dav_regions", partitions=StaticPartitions(["eu", "us"]))
async def dav_regions(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value=1)


@asset(key="dav_gated")
async def dav_gated(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value=[1, 2])


@asset_check(asset="dav_gated", name="dav_never_passes", blocking=True)
def never_passes(ctx: CheckContext) -> CheckResult:
    return CheckResult(passed=False, description="held")


@job(name="dav_count")
async def count(doc: Doc) -> int:
    assert isinstance(doc, Doc)  # typed by its annotation
    return len(doc.rows)


@job(name="dav_day")
async def day_of(day: dict[str, str]) -> str:
    return day["day"]


@job(name="dav_sum")
async def total(rows: list[int]) -> int:
    return sum(rows)


@job(name="dav_region")
async def region(n: int) -> int:
    return n


@dag(name="dav.doc", on_update=OnUpdate("dav_doc"))
def doc_reader() -> None:
    count.node(doc=asset_value(dav_doc))


@dag(name="dav.day")
def day_reader() -> None:
    day_of.node(day=asset_value("dav_daily"))


@dag(name="dav.gated")
def gated_reader() -> None:
    total.node(rows=asset_value("dav_gated"))


@dag(name="dav.never")
def never_reader() -> None:
    total.node(rows=asset_value("dav_gated"))


@dag(name="dav.regions")
def regions_reader() -> None:
    region.node(n=asset_value("dav_regions"))


async def _refused(database: Database, run: InlineRun, node: str) -> str:
    assert run.state is DagRunState.FAILED
    assert run.node_states[node] == "dead_lettered"
    row = await database.query_one(
        "SELECT error_message, attempts FROM jorb WHERE dag_id = $1 AND dag_node = $2",
        run.dag_id,
        node,
    )
    assert row["attempts"] == 1  # refused once, never retried
    return str(row["error_message"])


def test_an_asset_value_makes_a_binding_and_no_edge():
    (node,) = doc_reader.spec.nodes
    assert dict(node.kwargs) == {"doc": {"$asset": "dav_doc"}}
    assert doc_reader.spec.edges == ()


async def test_a_node_takes_the_assets_latest_value_typed(database: Database):
    await materialize_inline(["dav_doc"], using=database)
    run = await run_dag_inline(doc_reader, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("dav_count") == 3


async def test_the_materialization_a_node_read_is_its_lineage_on_the_run(
    front: FrontHarness,
):
    """Which materialization a node's argument came from is recorded with
    its job (``jorb_node_asset_value``) and shown with the job on the run's
    API and page -- the newest materialization when the node was claimed,
    with the partition for a time-partitioned asset."""
    database = front.database
    await materialize_inline(["dav_doc"], using=database)
    await materialize_inline(["dav_doc"], using=database)
    newest = await database.query_val(
        "SELECT max(id) FROM jorb_asset_event WHERE asset_key = 'dav_doc'"
    )
    run = await run_dag_inline(doc_reader, using=database)
    assert run.state is DagRunState.FINISHED
    job_id = await database.query_val(
        "SELECT id FROM jorb WHERE dag_id = $1 AND dag_node = 'dav_count'",
        run.dag_id,
    )
    recorded = await database.query_one(
        "SELECT param, asset_key, asset_partition, event_id "
        "FROM jorb_node_asset_value WHERE job_id = $1",
        job_id,
    )
    assert dict(recorded) == {
        "param": "doc",
        "asset_key": "dav_doc",
        "asset_partition": None,
        "event_id": newest,
    }
    viewer = await front.client(Role.VIEWER)
    (node,) = viewer.get(f"/api/dag-runs/{run.dag_id}").json()["jobs"]
    assert node["asset_values"] == [
        {
            "param": "doc",
            "asset_key": "dav_doc",
            "asset_partition": None,
            "event_id": newest,
        }
    ]
    page = viewer.get(f"/api/dag-runs/{run.dag_id}?format=html").text()
    assert (
        f'doc = <a href="/assets/dav_doc">dav_doc</a>, value from '
        f'<a href="/api/assets/dav_doc/events/{newest}/value">{newest}</a>'
    ) in page
    assert viewer.get(f"/api/assets/dav_doc/events/{newest}/value").json() == {
        "rows": [4, 5, 6]
    }
    # a time-partitioned asset: the run's window is the partition read
    await materialize_inline(["dav_daily"], partitions=["2026-11-02"], using=database)
    day = await run_dag_inline(
        day_reader, logical_at=datetime(2026, 11, 3, 2, tzinfo=UTC), using=database
    )
    (read,) = (await AdminAPI(database).get_dag_run(day.dag_id)).jobs
    assert [(v["asset_key"], v["asset_partition"]) for v in read.asset_values] == [
        ("dav_daily", "2026-11-02")
    ]
    # a node that binds no asset value records none
    unbound = await database.query_val(
        "SELECT count(*) FROM jorb_node_asset_value v JOIN jorb j ON j.id = v.job_id "
        "WHERE j.dag_node <> ALL($1::text[])",
        ["dav_count", "dav_day"],
    )
    assert unbound == 0


async def test_a_dag_started_on_update_reads_the_value_that_started_it(
    database: Database,
):
    await sync_dag_definitions(database, [doc_reader], queue="default")
    await materialize_inline(["dav_doc"], using=database)
    client = JobClient(database)
    assert (await evaluate_automations(client)).runs_started == 1
    dag_id = await database.query_val(
        "SELECT id FROM jorb_dag WHERE name = 'dav.doc' AND trigger = 'automation'"
    )
    run = await drive_inline(dag_id, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("dav_count") == 3


async def test_a_time_partitioned_value_is_the_runs_logical_window(
    database: Database,
):
    await materialize_inline(
        ["dav_daily"], partitions=["2026-11-01", "2026-11-02"], using=database
    )
    # 02:00 on the 3rd: the newest day ended is the 2nd
    run = await run_dag_inline(
        day_reader, logical_at=datetime(2026, 11, 3, 2, tzinfo=UTC), using=database
    )
    assert run.result("dav_day") == "2026-11-02"
    # midnight ending the 1st names the 1st
    run = await run_dag_inline(
        day_reader, logical_at=datetime(2026, 11, 2, tzinfo=UTC), using=database
    )
    assert run.result("dav_day") == "2026-11-01"
    # before any window ended: nothing to name
    early = await run_dag_inline(
        day_reader, logical_at=datetime(2026, 11, 1, 6, tzinfo=UTC), using=database
    )
    message = await _refused(database, early, "dav_day")
    assert "a bound asset value was refused before the task ran" in message
    assert "no window of 'dav_daily'" in message


async def test_a_value_whose_blocking_check_failed_is_refused(database: Database):
    (held,) = await materialize_inline(["dav_gated"], using=database)
    assert held.node_states["dav_gated:dav_never_passes"] == "dead_lettered"
    run = await run_dag_inline(gated_reader, using=database)
    message = await _refused(database, run, "dav_sum")
    assert "node 'dav_sum' takes 'dav_gated''s value (rows=)" in message
    assert "failed a blocking check" in message


async def test_an_asset_never_materialized_and_a_static_partitioning_are_refused(
    database: Database,
):
    never = await run_dag_inline(never_reader, using=database)
    # no jorb_asset row names it: nothing synced the declaration here
    message = await _refused(database, never, "dav_sum")
    assert "no asset named 'dav_gated' is declared" in message
    await sync_assets(database, [dav_gated], [], queue="default")
    never = await run_dag_inline(
        never_reader, logical_at=datetime(2026, 11, 5, tzinfo=UTC), using=database
    )
    message = await _refused(database, never, "dav_sum")
    assert "'dav_gated' has no materialization: materialize it first" in message
    await materialize_inline(["dav_regions"], partitions=["eu"], using=database)
    regions = await run_dag_inline(regions_reader, using=database)
    message = await _refused(database, regions, "dav_region")
    assert "a run's logical instant names a time window" in message


def test_the_binding_key_is_reserved_and_the_key_checked():
    with pytest.raises(ValueError, match=r"'\$asset' is reserved"):

        @dag(name="dav.forged")
        def forged() -> None:
            total.node(rows={"$asset": "dav_doc"})

    with pytest.raises(ValueError):
        asset_value("not a key")
