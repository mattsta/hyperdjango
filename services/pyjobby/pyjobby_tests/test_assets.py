"""Assets: declared data products, materialized by jobs, on a real worker.

- declaration and the graph: ``@asset`` / ``external_asset`` / ``@asset_check``
  synced by ``queue.sync_assets()`` into rows any process reads; lineage up
  and down; a cycle, an undeclared dependency and a mapping its sides cannot
  carry are refused at sync and write nothing;
- partitions: every kind enumerates, parses and round-trips its keys; a
  daylight-saving day has 25 / 23 hourly partitions; a key outside the set or
  a window not yet ended is refused by name; dynamic keys are added and read;
- materializations: materializing a selection builds ONE DAG run from the
  graph (dependency order, the asset's queue); each success records one event
  with its partition, run, job, data and code versions, metadata and the
  upstream versions it read -- a retried materializer records one; a
  materializer whose answer is no MaterializeResult is refused by name; an
  external asset is refused; observations are recorded through the API;
- checks: every check runs after its asset in the run; a non-blocking failure
  is recorded and holds nothing; a blocking failure dead-letters its node,
  parks the asset's downstream and marks the event failed, and a re-run check
  that passes releases them;
- staleness (computed): a code_version bump makes the asset and its
  downstream stale; an upstream re-materialized with a new data version makes
  its reader stale, with the same data version it does not;
- freshness: a late asset records exactly one miss per lateness, counted;
- automation: eager fires one downstream run per upstream event however many
  passes evaluate it, a failed blocking check upstream holds it with a
  recorded reason, pending checks are waited for; missing materializes
  partitions never materialized; stale re-materializes a stale partition once
  per stale materialization; on_cron fires on a new tick; a DAG's
  on_update starts one run when its asset updates (an outlet job's success);
- backfill: a partition-aware backfill over a range holds at most its
  max_active_runs live, creates one run per partition, finishes once they
  have; missing_only materializes exactly the missing partitions.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import pytest
from hyperdjango import telemetry
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.deadlines import run_due
from hyperdjango.jobs import (
    AssetContext,
    Automation,
    CheckContext,
    CheckResult,
    DailyPartitions,
    DynamicPartitions,
    Freshness,
    HourlyPartitions,
    Job,
    MaterializeResult,
    MultiPartitions,
    OnUpdate,
    StaticPartitions,
    asset,
    asset_check,
    automation,
    current_run,
    dag,
    external_asset,
    job,
)
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.asset_partitions import (
    PartitionKeyRefused,
    partitions_from_json,
    time_window_mapping,
)
from hyperdjango.jobs.asset_runs import MaterializationRefused
from hyperdjango.jobs.asset_store import AssetGraphRefused, sync_assets
from hyperdjango.jobs.assets import AssetDep
from hyperdjango.jobs.automation import evaluate_automations
from hyperdjango.jobs.backfills import top_up_backfill
from hyperdjango.jobs.db import DEADLINE_RUNNER
from hyperdjango.jobs.metrics import FRESHNESS_MISSED
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.scheduler import Scheduler

from pyjobby_tests.utils.cli import run_cli

#: How long a run may take on the test's worker before the test calls it stuck.
RUN_TIMEOUT_SECONDS = 30.0

#: What each test's assets answer: the data version a materializer reports,
#: the checks' verdicts, the materializers that fail their first attempt.
DATA_VERSIONS: dict[str, str] = {}
CHECK_PASSES: dict[str, bool] = {}
FAIL_FIRST: set[str] = set()
ATTEMPTS: dict[str, int] = {}


def _answer(ctx: AssetContext) -> MaterializeResult:
    ATTEMPTS[ctx.asset_key] = ATTEMPTS.get(ctx.asset_key, 0) + 1
    if ctx.asset_key in FAIL_FIRST and ATTEMPTS[ctx.asset_key] == 1:
        raise RuntimeError(f"{ctx.asset_key}: the first attempt fails")
    return MaterializeResult(
        metadata={
            "partition": ctx.asset_partition,
            "window": None
            if ctx.partition_window is None
            else [
                ctx.partition_window.start.isoformat(),
                ctx.partition_window.end.isoformat(),
            ],
            "read": {key: list(keys) for key, keys in ctx.upstream_partitions.items()},
            "dag_run": None if ctx.run is None else ctx.run.dag_run_id,
        },
        data_version=DATA_VERSIONS.get(ctx.asset_key, "v1"),
    )


# =============================================================================
# The assets
# =============================================================================


@asset(key="ta_raw", group="core", description="raw rows")
async def ta_raw(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="ta_clean", deps=["ta_raw"], group="core", code_version="1")
async def ta_clean(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="ta_report", deps=[ta_clean], group="core")
class TaReport(Job):
    """A Job subclass materializer: it reads self.asset."""

    async def task(self) -> MaterializeResult:
        assert isinstance(self.asset, AssetContext)
        return _answer(self.asset)


@asset_check(asset="ta_clean", blocking=True)
async def ta_clean_ok(ctx: CheckContext) -> CheckResult:
    return CheckResult(
        passed=CHECK_PASSES.get("ta_clean_ok", True),
        description="no null ids",
        metadata={"event": ctx.materialization.event_id},
    )


@asset_check(asset="ta_clean", name="ta_clean_rows")
def ta_clean_rows(ctx: CheckContext) -> CheckResult:
    return CheckResult(passed=CHECK_PASSES.get("ta_clean_rows", True))


@asset(key="ta_bad")
async def ta_bad(ctx: AssetContext) -> dict:
    return {"not": "a MaterializeResult"}


DAY0 = date(2026, 1, 1)


@asset(key="tp_raw", partitions=DailyPartitions(DAY0))
async def tp_raw(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="tp_daily", deps=["tp_raw"], partitions=DailyPartitions(DAY0))
async def tp_daily(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(
    key="tp_rolling",
    deps=[AssetDep("tp_raw", time_window_mapping(-1))],
    partitions=DailyPartitions(DAY0),
)
async def tp_rolling(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="te_up")
async def te_up(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset_check(asset="te_up", name="te_up_ok", blocking=True)
async def te_up_ok(ctx: CheckContext) -> CheckResult:
    return CheckResult(passed=CHECK_PASSES.get("te_up_ok", True))


@asset(key="te_down", deps=["te_up"], automation=Automation.eager())
async def te_down(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(
    key="tm_daily",
    partitions=DailyPartitions(date.today() - timedelta(days=3)),
    automation=Automation.missing(),
)
async def tm_daily(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


REGIONS = StaticPartitions(["eu", "us", "ap"])


@asset(key="tr_up", partitions=REGIONS)
async def tr_up(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="tr_down", deps=["tr_up"], partitions=REGIONS, automation=Automation.eager())
async def tr_down(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="ts_stale", code_version="1", automation=Automation.stale())
async def ts_stale(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="tc_cron", automation=Automation.on_cron("* * * * *"))
async def tc_cron(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


@asset(key="tf_fresh", freshness=Freshness(max_lag_seconds=60))
async def tf_fresh(ctx: AssetContext) -> MaterializeResult:
    return _answer(ctx)


tx_ext = external_asset("tx_ext", description="exported by the exporter job")


@job(name="ta_exporter", outlets=["tx_ext"])
async def exporter() -> dict:
    return {"exported": True}


@job(name="ta_ghost_exporter", outlets=["tx_nowhere"])
async def ghost_exporter() -> None:
    return None


@job(name="ta_on_update_echo")
async def on_update_echo() -> dict:
    run = current_run()
    return {"trigger": run.trigger.value, "dag": run.dag_name}


@dag(name="ta.on_update", on_update=OnUpdate("tx_ext"))
def on_update_dag() -> None:
    on_update_echo.node()


# =============================================================================
# Helpers
# =============================================================================


@pytest.fixture(autouse=True)
def _reset_answers() -> Iterator[None]:
    """Each test starts with every asset answering v1 and every check
    passing, and with telemetry on (the counters read)."""
    DATA_VERSIONS.clear()
    CHECK_PASSES.clear()
    FAIL_FIRST.clear()
    ATTEMPTS.clear()
    was_enabled = telemetry.is_enabled()
    telemetry.enable()
    try:
        yield
    finally:
        if not was_enabled:
            telemetry.disable()


async def _queue(database, name: str, *assets) -> JobQueue:
    queue = JobQueue(database, name=name, workers=1, poll_interval_seconds=0.1)
    for declared in assets:
        queue.asset(declared)
    await queue.sync_assets()
    return queue


async def _events(database, key: str) -> list[dict]:
    return await database.query(
        "SELECT * FROM jorb_asset_event WHERE asset_key = $1 ORDER BY id", key
    )


async def _nodes(database, dag_id: int) -> dict[str, dict]:
    rows = await database.query(
        "SELECT * FROM jorb WHERE dag_id = $1 ORDER BY id", dag_id
    )
    return {row["dag_node"]: row for row in rows}


async def _run_state(database, dag_id: int) -> str:
    return await database.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)


async def _wait_job(database, job_id: int, states: tuple[str, ...]) -> dict:
    """The job once it reaches one of ``states`` (its row)."""
    for _ in range(int(RUN_TIMEOUT_SECONDS / 0.05)):
        row = await database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        if row["state"] in states:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {states}")


def _yesterday() -> str:
    return (datetime.now(UTC).date() - timedelta(days=1)).isoformat()


# =============================================================================
# Declaration and the graph
# =============================================================================


async def test_a_synced_graph_is_rows_any_process_reads(database, unique_queue):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean, TaReport)
    rows = {
        row["key"]: row
        for row in await database.query("SELECT * FROM jorb_asset ORDER BY key")
    }
    assert set(rows) == {"ta_raw", "ta_clean", "ta_report"}
    assert rows["ta_clean"]["job_name"] == "asset:ta_clean"
    assert rows["ta_clean"]["code_version"] == "1"
    assert rows["ta_raw"]["group_name"] == "core"
    edges = await database.query(
        "SELECT asset_key, upstream_key, mapping FROM jorb_asset_dependency "
        "ORDER BY asset_key"
    )
    assert [dict(e) for e in edges] == [
        {"asset_key": "ta_clean", "upstream_key": "ta_raw", "mapping": "all"},
        {"asset_key": "ta_report", "upstream_key": "ta_clean", "mapping": "all"},
    ]
    checks = await database.query(
        "SELECT name, blocking, job_name FROM jorb_asset_check ORDER BY name"
    )
    assert [dict(c) for c in checks] == [
        {
            "name": "ta_clean_ok",
            "blocking": True,
            "job_name": "asset_check:ta_clean:ta_clean_ok",
        },
        {
            "name": "ta_clean_rows",
            "blocking": False,
            "job_name": "asset_check:ta_clean:ta_clean_rows",
        },
    ]
    # A second sync of the same declarations writes nothing.
    again = await queue.sync_assets()
    assert again.unchanged == ("ta_raw", "ta_clean", "ta_report")
    api = AdminAPI(database)
    lineage = await api.asset_lineage("ta_clean")
    assert lineage.upstream == ("ta_raw",) and lineage.downstream == ("ta_report",)
    whole = await api.asset_lineage("ta_report", downstream=False)
    assert whole.upstream == ("ta_clean", "ta_raw")


async def test_a_cycle_an_undeclared_dependency_and_a_bad_mapping_are_refused(
    database, unique_queue
):
    await _queue(database, unique_queue, ta_raw, ta_clean)
    looped = dataclasses.replace(ta_raw, deps=(AssetDep("ta_clean"),))
    with pytest.raises(AssetGraphRefused, match="cycle: .*ta_raw"):
        await sync_assets(database, [looped], [], queue=unique_queue)
    orphan = dataclasses.replace(
        ta_raw, key="ta_orphan", deps=(AssetDep("ta_nowhere"),)
    )
    with pytest.raises(AssetGraphRefused, match="'ta_nowhere', which is not declared"):
        await sync_assets(database, [orphan], [], queue=unique_queue)
    hourly = dataclasses.replace(
        ta_raw,
        key="ta_hourly",
        partitions=HourlyPartitions(DAY0),
        deps=(AssetDep("tp_raw_missing"),),
    )
    with pytest.raises(AssetGraphRefused):
        await sync_assets(database, [hourly], [], queue=unique_queue)
    identity = dataclasses.replace(
        tp_daily,
        key="ta_identity",
        partitions=StaticPartitions(["a"]),
        deps=(AssetDep("ta_raw", time_window_mapping(0)),),
    )
    with pytest.raises(AssetGraphRefused, match="time_window mapping needs both"):
        await sync_assets(database, [identity], [], queue=unique_queue)
    # Nothing a refused sync named was written.
    keys = [r["key"] for r in await database.query("SELECT key FROM jorb_asset")]
    assert sorted(keys) == ["ta_clean", "ta_raw"]
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_asset_dependency WHERE asset_key = 'ta_raw'"
        )
        == 0
    )


# =============================================================================
# Partitions
# =============================================================================


def test_every_partition_kind_enumerates_parses_and_round_trips():
    now = datetime(2026, 1, 5, 12, tzinfo=UTC)
    daily = DailyPartitions(DAY0, "America/New_York")
    space = daily.space(now, {})
    assert space.keys() == ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"]
    assert space.index_of("2026-01-03") == 2
    with pytest.raises(PartitionKeyRefused, match="not ended"):
        space.index_of("2026-01-05")
    with pytest.raises(PartitionKeyRefused, match="not a partition key"):
        space.index_of("2026-1-3")
    window = daily.window_of("2026-01-02")
    assert window is not None
    assert (window.start, window.end) == (
        datetime(2026, 1, 2, 5, tzinfo=UTC),
        datetime(2026, 1, 3, 5, tzinfo=UTC),
    )
    static = StaticPartitions(["eu", "us"])
    multi = MultiPartitions(region=static, day=daily)
    multi_space = multi.space(now, {})
    assert multi_space.count == 8
    assert multi_space.key_at(0) == "2026-01-01|eu"
    assert multi_space.index_of("2026-01-04|us") == 7
    dynamic = DynamicPartitions("customers")
    assert dynamic.space(now, {"customers": ["acme", "bolt"]}).keys() == [
        "acme",
        "bolt",
    ]
    for definition in (
        daily,
        static,
        multi,
        dynamic,
        HourlyPartitions(DAY0, "Asia/Kolkata"),
    ):
        assert partitions_from_json(definition.to_json()) == definition
    with pytest.raises(ValueError, match="'|'"):
        StaticPartitions(["a|b"])


def test_daylight_saving_days_have_25_and_23_hourly_partitions():
    zone = "America/New_York"
    fall = HourlyPartitions(date(2026, 11, 1), zone)
    fall_keys = fall.space(datetime(2026, 11, 2, 5, tzinfo=UTC), {}).keys()
    assert len(fall_keys) == 25
    assert [k for k in fall_keys if "T01:" in k] == [
        "2026-11-01T01:00-04:00",
        "2026-11-01T01:00-05:00",
    ]
    spring = HourlyPartitions(date(2026, 3, 8), zone)
    spring_keys = spring.space(datetime(2026, 3, 9, 4, tzinfo=UTC), {}).keys()
    assert len(spring_keys) == 23
    assert not [k for k in spring_keys if "T02:" in k]
    for key in fall_keys:
        space = fall.space(datetime(2026, 11, 2, 5, tzinfo=UTC), {})
        assert space.key_at(space.index_of(key)) == key


async def test_dynamic_partitions_are_added_and_read(database):
    api = AdminAPI(database)
    assert await api.add_dynamic_partitions("tcust", ["acme", "bolt"]) == [
        "acme",
        "bolt",
    ]
    assert await api.add_dynamic_partitions("tcust", ["bolt", "core"]) == ["core"]
    with pytest.raises(PartitionKeyRefused):
        await api.add_dynamic_partitions("tcust", ["bad|key"])
    rows = await database.query(
        "SELECT key FROM jorb_asset_partition WHERE partitions_name = 'tcust' ORDER BY id"
    )
    assert [r["key"] for r in rows] == ["acme", "bolt", "core"]


# =============================================================================
# Materializations
# =============================================================================


async def test_materializing_a_selection_is_one_run_built_from_the_graph(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean, TaReport)
    await live_worker()
    dag_id = await queue.materialize("ta_report", "ta_raw", "ta_clean")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    nodes = await _nodes(database, dag_id)
    assert set(nodes) == {
        "ta_raw",
        "ta_clean",
        "ta_report",
        "ta_clean:ta_clean_ok",
        "ta_clean:ta_clean_rows",
    }
    assert {row["queue"] for row in nodes.values()} == {unique_queue}
    assert nodes["ta_clean"]["asset_key"] == "ta_clean"
    assert nodes["ta_clean:ta_clean_ok"]["asset_key"] == "ta_clean"
    # Dependency order: each materializer ran after its upstream (and the
    # report after ta_clean's blocking check).
    assert nodes["ta_raw"]["finished_at"] <= nodes["ta_clean"]["started_at"]
    assert (
        nodes["ta_clean:ta_clean_ok"]["finished_at"] <= nodes["ta_report"]["started_at"]
    )
    run = await database.query_one("SELECT * FROM jorb_dag WHERE id = $1", dag_id)
    assert run["definition_id"] is None and run["trigger"] == "manual"
    assert run["spec"]["edges"]
    raw, clean = (
        (await _events(database, "ta_raw"))[0],
        (await _events(database, "ta_clean"))[0],
    )
    assert raw["kind"] == "materialization" and raw["job_id"] == nodes["ta_raw"]["id"]
    assert raw["dag_run_id"] == dag_id and raw["data_version"] == "v1"
    assert clean["code_version"] == "1" and clean["check_status"] == "passed"
    assert clean["metadata"]["dag_run"] == dag_id
    inputs = await database.query(
        "SELECT * FROM jorb_asset_event_input WHERE event_id = $1", clean["id"]
    )
    assert [
        (i["upstream_key"], i["upstream_event_id"], i["upstream_data_version"])
        for i in inputs
    ] == [("ta_raw", raw["id"], "v1")]
    results = await database.query(
        "SELECT check_name, passed, blocking FROM jorb_asset_check_result "
        "WHERE event_id = $1 ORDER BY check_name",
        clean["id"],
    )
    assert [tuple(r.values()) for r in results] == [
        ("ta_clean_ok", True, True),
        ("ta_clean_rows", True, False),
    ]
    detail = await AdminAPI(database).asset_detail("ta_clean")
    assert detail.summary.last_materialized_at is not None
    assert [e.id for e in detail.events] == [clean["id"]]
    assert {c.name: c.last_passed for c in detail.checks} == {
        "ta_clean_ok": True,
        "ta_clean_rows": True,
    }


async def test_a_retried_materializer_records_one_event(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw)
    FAIL_FIRST.add("ta_raw")
    await live_worker()
    await database.execute(
        "UPDATE jorb SET retry_delay_seconds = 0 WHERE job_name = 'asset:ta_raw'"
    )
    dag_id = await queue.materialize("ta_raw")
    await database.execute(
        "UPDATE jorb SET retry_delay_seconds = 0.05 WHERE dag_id = $1", dag_id
    )
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    assert ATTEMPTS["ta_raw"] == 2
    assert len(await _events(database, "ta_raw")) == 1


async def test_a_materializer_answering_something_else_is_refused_by_name(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_bad)
    await live_worker()
    dag_id = await queue.materialize("ta_bad")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    node = (await _nodes(database, dag_id))["ta_bad"]
    assert node["state"] == "dead_lettered"
    assert "answers a MaterializeResult" in node["error_message"]
    assert await _events(database, "ta_bad") == []


async def test_partitioned_materializations_carry_their_partition_and_window(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, tp_raw, tp_daily, tp_rolling)
    await live_worker()
    with pytest.raises(PartitionKeyRefused, match="name the partition"):
        await queue.materialize("tp_raw")
    with pytest.raises(PartitionKeyRefused):
        await queue.materialize("tp_raw", partition="2026-13-01")
    for day in ("2026-01-01", "2026-01-02"):
        dag_id = await queue.materialize(
            "tp_raw", "tp_daily", "tp_rolling", partition=day
        )
        assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    run = await database.query_one("SELECT * FROM jorb_dag WHERE id = $1", dag_id)
    assert run["asset_partition"] == "2026-01-02"
    assert run["interval_start"] == datetime(2026, 1, 2, tzinfo=UTC)
    assert run["logical_at"] == datetime(2026, 1, 3, tzinfo=UTC)
    daily = await _events(database, "tp_daily")
    assert [e["asset_partition"] for e in daily] == ["2026-01-01", "2026-01-02"]
    assert daily[1]["metadata"]["window"] == [
        "2026-01-02T00:00:00+00:00",
        "2026-01-03T00:00:00+00:00",
    ]
    assert daily[1]["metadata"]["read"] == {"tp_raw": ["2026-01-02"]}
    rolling = await _events(database, "tp_rolling")
    # The rolling asset reads the previous day (offset -1).
    assert rolling[1]["metadata"]["read"] == {"tp_raw": ["2026-01-01"]}
    page = await AdminAPI(database).asset_partitions("tp_daily", offset=0, limit=500)
    statuses = {p.key: p.status for p in page.partitions}
    assert statuses["2026-01-01"] == "materialized"
    assert statuses[_yesterday()] == "missing"
    assert page.partitions[0].key == _yesterday()


async def test_an_external_asset_is_observed_not_materialized(database, unique_queue):
    queue = await _queue(database, unique_queue, tx_ext)
    with pytest.raises(MaterializationRefused, match="external"):
        await queue.materialize("tx_ext")
    api = AdminAPI(database)
    event_id = await api.observe_asset(
        "tx_ext", data_version="d1", metadata={"rows": 9}
    )
    (event,) = await _events(database, "tx_ext")
    assert event["id"] == event_id and event["kind"] == "observation"
    assert event["data_version"] == "d1" and event["metadata"] == {"rows": 9}


# =============================================================================
# Checks
# =============================================================================


async def test_a_failed_non_blocking_check_is_recorded_and_holds_nothing(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean, TaReport)
    CHECK_PASSES["ta_clean_rows"] = False
    await live_worker()
    dag_id = await queue.materialize("ta_raw", "ta_clean", "ta_report")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    clean = (await _events(database, "ta_clean"))[0]
    assert clean["check_status"] == "passed"
    results = await AdminAPI(database).asset_check_results(
        "ta_clean", check="ta_clean_rows"
    )
    assert [(r.passed, r.blocking) for r in results] == [(False, False)]


async def test_a_blocking_check_failure_holds_the_downstream_until_it_passes(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean, TaReport)
    CHECK_PASSES["ta_clean_ok"] = False
    await live_worker()
    dag_id = await queue.materialize("ta_raw", "ta_clean", "ta_report")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    nodes = await _nodes(database, dag_id)
    assert nodes["ta_clean:ta_clean_ok"]["state"] == "dead_lettered"
    assert (
        "blocking check 'ta_clean_ok'" in nodes["ta_clean:ta_clean_ok"]["error_message"]
    )
    assert nodes["ta_report"]["state"] == "waiting"
    assert nodes["ta_report"]["upstream_failed"] is True
    clean = (await _events(database, "ta_clean"))[0]
    assert clean["check_status"] == "failed"
    assert await _events(database, "ta_report") == []
    latest = await database.query_val(
        "SELECT check_status FROM jorb_asset_latest WHERE asset_key = 'ta_clean'"
    )
    assert latest == "failed"
    # The data is fixed; the check re-runs and passes: the report is released.
    CHECK_PASSES["ta_clean_ok"] = True
    await job_client.retry_job(nodes["ta_clean:ta_clean_ok"]["id"])
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    clean = (await _events(database, "ta_clean"))[0]
    assert clean["check_status"] == "passed"
    assert len(await _events(database, "ta_report")) == 1
    answers = await AdminAPI(database).asset_check_results(
        "ta_clean", check="ta_clean_ok"
    )
    assert [a.passed for a in answers] == [True, False]


# =============================================================================
# Staleness and freshness
# =============================================================================


async def test_a_code_version_bump_makes_the_asset_and_its_downstream_stale(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean, TaReport)
    await live_worker()
    dag_id = await queue.materialize("ta_raw", "ta_clean", "ta_report")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    api = AdminAPI(database)
    assert [s.key for s in await api.list_assets(stale_only=True)] == []
    bumped = dataclasses.replace(ta_clean, code_version="2")
    await sync_assets(database, [bumped], [], queue=unique_queue)
    stale = {s.key: s.stale_causes for s in await api.list_assets(stale_only=True)}
    assert stale == {
        "ta_clean": ("code_version changed",),
        "ta_report": ("upstream ta_clean stale",),
    }


async def test_an_upstream_with_a_new_data_version_makes_its_reader_stale(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ta_raw, ta_clean)
    await live_worker()
    dag_id = await queue.materialize("ta_raw", "ta_clean")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    api = AdminAPI(database)
    # Re-materialized with the SAME data version: not a change.
    same = await queue.materialize("ta_raw")
    assert await job_client.wait_for_dag(same, timeout=RUN_TIMEOUT_SECONDS)
    assert [s.key for s in await api.list_assets(stale_only=True)] == []
    DATA_VERSIONS["ta_raw"] = "v2"
    changed = await queue.materialize("ta_raw")
    assert await job_client.wait_for_dag(changed, timeout=RUN_TIMEOUT_SECONDS)
    stale = {s.key: s.stale_causes for s in await api.list_assets(stale_only=True)}
    assert stale == {"ta_clean": ("upstream ta_raw changed",)}


async def test_a_late_asset_records_exactly_one_freshness_miss(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, tf_fresh)
    before = FRESHNESS_MISSED.value()
    # Declared two minutes ago and never materialized: a minute late now.
    await database.execute(
        "UPDATE jorb_asset SET created_at = now() - interval '2 minutes' "
        "WHERE key = 'tf_fresh'"
    )
    now = datetime.now(UTC)
    await run_due(runner=DEADLINE_RUNNER, db=database, at=now + timedelta(minutes=2))
    await run_due(
        runner=DEADLINE_RUNNER, db=database, at=now + timedelta(minutes=2, seconds=30)
    )
    await run_due(runner=DEADLINE_RUNNER, db=database, at=now + timedelta(minutes=4))
    misses = await AdminAPI(database).freshness_misses("tf_fresh")
    assert len(misses) == 1 and misses[0].last_materialized_at is None
    assert FRESHNESS_MISSED.value() == before + 1
    unfresh = await AdminAPI(database).list_assets(unfresh_only=True)
    assert [s.key for s in unfresh] == ["tf_fresh"]
    # Materialized: fresh again, and late again a lag later -- one more miss.
    await live_worker()
    dag_id = await queue.materialize("tf_fresh")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    assert await AdminAPI(database).list_assets(unfresh_only=True) == []
    await run_due(
        runner=DEADLINE_RUNNER,
        db=database,
        at=datetime.now(UTC) + timedelta(minutes=10),
    )
    await run_due(
        runner=DEADLINE_RUNNER,
        db=database,
        at=datetime.now(UTC) + timedelta(minutes=20),
    )
    assert len(await AdminAPI(database).freshness_misses("tf_fresh")) == 2


# =============================================================================
# Automation
# =============================================================================


async def _decisions(database, consumer: str) -> list[dict]:
    return await database.query(
        "SELECT * FROM jorb_automation_decision WHERE consumer_name = $1 ORDER BY id",
        consumer,
    )


async def test_eager_fires_one_downstream_run_per_upstream_event(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, te_up, te_down)
    await live_worker()
    up = await queue.materialize("te_up")
    assert await job_client.wait_for_dag(up, timeout=RUN_TIMEOUT_SECONDS)
    scheduler = Scheduler(database)
    # Two passes (as two schedulers would) decide the event once.
    assert await scheduler.evaluate_automations() == 1
    assert await scheduler.evaluate_automations() == 0
    (decision,) = await _decisions(database, "te_down")
    assert decision["fired"] is True and decision["condition"] == "eager"
    run = await database.query_one(
        "SELECT * FROM jorb_dag WHERE id = $1", decision["dag_run_id"]
    )
    assert run["trigger"] == "automation" and run["run_key"] == decision["decision_key"]
    assert await job_client.wait_for_dag(run["id"], timeout=RUN_TIMEOUT_SECONDS)
    assert len(await _events(database, "te_down")) == 1
    # Up to date: nothing more to decide.
    assert await scheduler.evaluate_automations() == 0
    detail = await AdminAPI(database).asset_detail("te_down")
    assert [d.fired for d in detail.decisions] == [True]


async def test_a_failed_blocking_check_upstream_holds_eager_with_its_reason(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, te_up, te_down)
    CHECK_PASSES["te_up_ok"] = False
    await live_worker()
    up = await queue.materialize("te_up")
    assert await job_client.wait_for_dag(up, timeout=RUN_TIMEOUT_SECONDS) is False
    assert await evaluate_automations(job_client) is not None
    (decision,) = await _decisions(database, "te_down")
    assert decision["fired"] is False
    assert "a blocking check failed" in decision["reason"]
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_dag WHERE trigger = 'automation'"
        )
        == 0
    )


async def test_a_capped_pass_decides_the_rest_next_pass(
    database, unique_queue, live_worker, job_client, monkeypatch
):
    queue = await _queue(database, unique_queue, tr_up, tr_down)
    await live_worker()
    for region in ("eu", "us", "ap"):
        dag_id = await queue.materialize("tr_up", partition=region)
        assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    monkeypatch.setattr(automation, "MAX_RUNS_PER_CONSUMER_PASS", 1)
    started = [(await evaluate_automations(job_client)).runs_started for _ in range(4)]
    assert started == [1, 1, 1, 0]
    fired = {d["asset_partition"] for d in await _decisions(database, "tr_down")}
    assert fired == {"eu", "us", "ap"}


async def test_missing_materializes_the_partitions_never_materialized(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, tm_daily)
    first = (date.today() - timedelta(days=3)).isoformat()
    await live_worker()
    dag_id = await queue.materialize("tm_daily", partition=first)
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    outcome = await evaluate_automations(job_client)
    fired = {d["asset_partition"] for d in await _decisions(database, "tm_daily")}
    assert first not in fired
    assert outcome.runs_started == len(fired) >= 2
    assert (await evaluate_automations(job_client)).runs_started == 0


async def test_stale_rematerializes_once_per_stale_materialization(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, ts_stale)
    await live_worker()
    dag_id = await queue.materialize("ts_stale")
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    assert (await evaluate_automations(job_client)).runs_started == 0
    await sync_assets(
        database,
        [dataclasses.replace(ts_stale, code_version="2")],
        [],
        queue=unique_queue,
    )
    assert (await evaluate_automations(job_client)).runs_started == 1
    assert (await evaluate_automations(job_client)).runs_started == 0
    (decision,) = await _decisions(database, "ts_stale")
    assert decision["condition"] == "stale"
    assert decision["reason"] == "stale: code_version changed"
    assert await job_client.wait_for_dag(
        decision["dag_run_id"], timeout=RUN_TIMEOUT_SECONDS
    )
    events = await _events(database, "ts_stale")
    assert [e["code_version"] for e in events] == ["1", "2"]
    # Materialized under the new version: no longer stale, nothing decided.
    assert (await evaluate_automations(job_client)).runs_started == 0


async def test_on_cron_fires_once_per_new_tick(database, unique_queue, job_client):
    await _queue(database, unique_queue, tc_cron)
    # The first pass notes the tick it is at; a new tick fires once.
    assert (await evaluate_automations(job_client)).runs_started == 0
    await database.execute(
        "UPDATE jorb_automation_cursor SET last_tick_at = last_tick_at - interval '1 minute'"
    )
    assert (await evaluate_automations(job_client)).runs_started == 1
    assert (await evaluate_automations(job_client)).runs_started == 0
    (decision,) = await _decisions(database, "tc_cron")
    assert decision["condition"] == "on_cron" and decision["fired"] is True


async def test_an_outlet_job_records_its_asset_and_starts_the_on_update_dag(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, tx_ext)
    queue.dag(on_update_dag)
    await queue.sync_dags()
    await live_worker()
    job_id = await job_client.enqueue("ta_exporter", queue=unique_queue)
    await _wait_job(database, job_id, ("finished",))
    (event,) = await _events(database, "tx_ext")
    assert event["kind"] == "materialization" and event["job_id"] == job_id
    assert (await evaluate_automations(job_client)).runs_started == 1
    assert (await evaluate_automations(job_client)).runs_started == 0
    run = await database.query_one("SELECT * FROM jorb_dag WHERE name = 'ta.on_update'")
    assert run["trigger"] == "automation"
    assert await job_client.wait_for_dag(run["id"], timeout=RUN_TIMEOUT_SECONDS)
    # An outlet that names no declared asset refuses the job before it runs.
    ghost = await job_client.enqueue("ta_ghost_exporter", queue=unique_queue)
    row = await _wait_job(database, ghost, ("dead_lettered",))
    assert "tx_nowhere" in row["error_message"]


# =============================================================================
# Backfill
# =============================================================================


async def test_a_partition_backfill_is_capped_resumable_and_missing_only(
    database, unique_queue, live_worker, job_client
):
    queue = await _queue(database, unique_queue, tp_raw)
    api = AdminAPI(database)
    row = await api.backfill_assets(
        ["tp_raw"],
        max_active_runs=1,
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 3, tzinfo=UTC),
        created_by=SYSTEM_ACTOR,
    )
    assert row["target"] == "asset" and row["total"] == 3
    assert row["asset_partitions"] == ["2026-01-01", "2026-01-02", "2026-01-03"]
    # One live at most: a second top-up while it runs creates nothing.
    assert row["runs_created"] == 1
    assert (await top_up_backfill(job_client, row["id"])).runs_created == 0
    await live_worker()
    for _ in range(int(RUN_TIMEOUT_SECONDS / 0.1)):
        await top_up_backfill(job_client, row["id"])
        progress = await api.get_backfill(row["id"])
        assert progress["runs_queued"] + progress["runs_running"] <= 1
        if progress["state"] == "finished":
            break
        await asyncio.sleep(0.1)
    assert progress["state"] == "finished" and progress["runs_created"] == 3
    assert sorted(e["asset_partition"] for e in await _events(database, "tp_raw")) == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]
    # Over a wider range, missing_only materializes exactly the missing two.
    wider = await api.backfill_assets(
        ["tp_raw"],
        max_active_runs=5,
        partitions=[
            "2026-01-01",
            "2026-01-02",
            "2026-01-03",
            "2026-01-04",
            "2026-01-05",
        ],
        missing_only=True,
        created_by=SYSTEM_ACTOR,
    )
    assert wider["runs_created"] == 2
    runs = await database.query(
        "SELECT asset_partition FROM jorb_dag WHERE backfill_id = $1 ORDER BY id",
        wider["id"],
    )
    assert [r["asset_partition"] for r in runs] == ["2026-01-04", "2026-01-05"]


# =============================================================================
# The CLI
# =============================================================================


async def test_the_cli_reads_and_acts_on_assets(
    database, database_url, unique_queue, live_worker, job_client
):
    await _queue(database, unique_queue, ta_raw, ta_clean, TaReport, tp_raw, tx_ext)

    async def cli(*args: str):
        return await run_cli("--database", database_url, "assets", *args)

    made = await cli("materialize", "ta_raw", "ta_clean", "--json")
    assert made.exit_code == 0, made.output
    dag_id = json.loads(made.stdout)["dag_id"]
    await live_worker()
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)

    listed = await cli("list", "--json")
    assert listed.exit_code == 0, listed.output
    by_key = {a["key"]: a for a in json.loads(listed.stdout)}
    assert by_key["ta_clean"]["partitions_materialized"] == 1
    assert by_key["tx_ext"]["external"] is True
    table = await cli("list")
    assert "ta_clean" in table.stdout and "external" in table.stdout

    shown = await cli("show", "ta_clean")
    assert shown.exit_code == 0, shown.output
    assert (
        "upstream: ta_raw" in shown.stdout
        and "ta_clean_ok (blocking): passed" in shown.stdout
    )
    assert (await cli("show", "ta_nowhere")).exit_code != 0

    checks = await cli("checks", "ta_clean", "--json")
    assert {c["check"] for c in json.loads(checks.stdout)} == {
        "ta_clean_ok",
        "ta_clean_rows",
    }
    lineage = await cli("lineage", "ta_raw", "--json")
    assert json.loads(lineage.stdout)["downstream"] == ["ta_clean", "ta_report"]
    history = await cli("history", "ta_raw", "--json")
    page = json.loads(history.stdout)
    assert [e["kind"] for e in page["results"]] == ["materialization"]
    assert page["next_cursor"] is None

    refused = await cli("materialize", "tp_raw")
    assert refused.exit_code != 0 and "name the partition" in refused.output
    backfill = await cli(
        "backfill",
        "tp_raw",
        "--partition",
        "2026-01-01",
        "--partition",
        "2026-01-02",
        "--max-active-runs",
        "2",
        "--json",
    )
    assert backfill.exit_code == 0, backfill.output
    assert json.loads(backfill.stdout)["runs_created"] == 2

    observed = await cli(
        "observe", "tx_ext", "--data-version", "v7", "--metadata", '{"n": 1}'
    )
    assert observed.exit_code == 0, observed.output
    (event,) = await _events(database, "tx_ext")
    assert (event["data_version"], event["metadata"]) == ("v7", {"n": 1})
    added = await cli("add-partitions", "tcli", "a", "b")
    assert added.exit_code == 0 and "2 partition(s) added" in added.stdout
    pages = await cli("partitions", "tp_raw", "--limit", "3", "--json")
    assert len(json.loads(pages.stdout)["partitions"]) == 3
    assert (await cli("freshness", "--json")).stdout.strip() == "[]"
