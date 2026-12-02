"""Declared DAGs and their runs.

- ``@dag`` builds the graph once, at declaration, from ``some_job.node()``
  nodes and ``>>`` edges, and refuses by name what cannot run: a cycle, two
  nodes with one name, a node outside a DAG body, an argument the task does
  not take or that is no JSON value, a name another function declared;
- ``queue.dag`` + ``sync_dags`` write ``jorb_dag_definition`` (created, left,
  brought to the declaration), and a run is built from that row alone;
- a run's jobs are released by their run's gate: a fan-in job waits on exactly
  its own upstream edges (the shape the old shared ``run_group`` refused now
  runs), ``max_active_jobs`` holds a run's queued/claimed/running jobs to its
  cap, ``max_active_runs`` queues a DAG's further runs and admits them oldest
  logical instant first as one ends;
- the run's outcome is ONE column (``jorb_dag.state``) the trigger keeps:
  failed on a dead letter, running again on a retry, finished at the end --
  and ``wait_for_dag`` returns on its notification;
- one run per logical instant: a repeated trigger answers the existing run, a
  DAG schedule's tick fired by two schedulers is one run whose interval is
  the previous tick to the tick, and a scheduled job's run context carries
  the same interval;
- every run records the graph version it was built from, which survives a
  changed declaration;
- a backfill creates one run per tick in its range, never more than its
  ``max_active_runs`` live, resumes from its row, passes over ticks that have
  a run, and a cancel stops it and cancels its live runs;
- end to end on a live worker: a triggered run's jobs read their run context
  (``self.run`` and ``current_run()``) and the run finishes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import (
    DagNotDeclared,
    DagRunState,
    DuplicateDagName,
    Job,
    current_run,
    dag,
    job,
)
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.backfills import top_up_backfill
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dags import DAGBuilder, DagRunCreated, load_run_context
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.jobs.timing import ScheduleTiming

from pyjobby_tests.utils.cli import run_cli
from pyjobby_tests.utils.front import FrontHarness, Role

# =============================================================================
# The jobs and DAGs under test
# =============================================================================


@job(name="tdags_extract")
async def extract(source: str = "warehouse") -> dict:
    """A function job: reads its run through current_run()."""
    run = current_run()
    assert run is not None
    return {
        "source": source,
        "dag": run.dag_name,
        "node": run.node,
        "dag_id": run.dag_run_id,
        "params": dict(run.params),
        "logical_at": run.logical_at.isoformat() if run.logical_at else None,
        "trigger": run.trigger.value if run.trigger else None,
    }


@job(name="tdags_step")
class Step(Job):
    """A class job: reads its run as self.run."""

    async def task(self, label: str = "") -> dict:
        run = self.run
        assert run is not None
        return {"label": label, "node": run.node, "params": dict(run.params)}


@dag(name="tdags.nightly")
def nightly() -> None:
    extract.node(source="db") >> Step.node(label="load")


@dag(name="tdags.shared")
def shared() -> None:
    # c waits on a and b; d waits on a and c. Under the old shared run_group,
    # d's group would have held c, which cannot finish before d starts --
    # refused as "Split the shared dependency". Edges wait on exactly their
    # own upstreams, so it runs.
    a = Step.node(node_name="a", label="a")
    b = Step.node(node_name="b", label="b")
    c = Step.node(node_name="c", label="c")
    d = Step.node(node_name="d", label="d")
    [a, b] >> c
    [a, c] >> d


@dag(name="tdags.serial", max_active_runs=1)
def serial() -> None:
    Step.node(node_name="only", label="x")


@dag(name="tdags.wide", max_active_jobs=2)
def wide() -> None:
    for i in range(5):
        Step.node(node_name=f"n{i}", label=str(i))


def _queue(database, name: str) -> JobQueue:
    return JobQueue(database, name=name, workers=1, poll_interval_seconds=0.1)


async def _declared(database, queue_name: str, *dags) -> JobQueue:
    queue = _queue(database, queue_name)
    for declared in dags:
        queue.dag(declared)
    await queue.sync_dags()
    return queue


async def _jobs(database, dag_id: int) -> dict[str, dict]:
    rows = await database.query(
        "SELECT * FROM jorb WHERE dag_id = $1 ORDER BY id", dag_id
    )
    return {row["dag_node"]: row for row in rows}


async def _finish(database, *job_ids: int) -> None:
    for job_id in job_ids:
        await database.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
            job_id,
        )


async def _state(database, dag_id: int) -> str:
    return await database.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)


# =============================================================================
# Declaration
# =============================================================================


def test_a_declaration_records_its_nodes_and_edges():
    assert [node.name for node in nightly.spec.nodes] == ["tdags_extract", "tdags_step"]
    assert nightly.spec.edges == (("tdags_extract", "tdags_step"),)
    node = nightly.spec.nodes[0]
    assert node.job_name == "tdags_extract"
    assert dict(node.kwargs) == {"source": "db"}
    assert len(nightly.spec_hash) == 64


def test_a_cycle_is_refused_at_declaration():
    with pytest.raises(ValueError, match="cycle"):

        @dag(name="tdags.cyclic")
        def cyclic() -> None:
            a = Step.node(node_name="a")
            b = Step.node(node_name="b")
            a >> b
            b >> a


def test_two_nodes_with_one_name_are_refused():
    with pytest.raises(ValueError, match="two nodes are named 'tdags_step'"):

        @dag(name="tdags.twice")
        def twice() -> None:
            Step.node(label="x") >> Step.node(label="y")


def test_a_node_outside_a_dag_body_is_refused():
    with pytest.raises(RuntimeError, match="inside an @dag"):
        Step.node(label="x")


def test_a_node_argument_the_task_does_not_take_is_refused():
    with pytest.raises(TypeError, match="unknown parameters"):

        @dag(name="tdags.badarg")
        def badarg() -> None:
            Step.node(nope=1)


def test_a_node_argument_with_no_json_form_is_refused():
    with pytest.raises(ValueError, match="label"):

        @dag(name="tdags.nojson")
        def nojson() -> None:
            Step.node(label=datetime(2026, 1, 1, tzinfo=UTC))


def test_a_name_another_function_declared_is_refused():
    with pytest.raises(DuplicateDagName, match="tdags.nightly"):

        @dag(name="tdags.nightly")
        def impostor() -> None:
            Step.node(label="x")


def test_a_node_option_a_run_owns_is_refused():
    with pytest.raises(ValueError, match="waitfor_job is not a DAG node option"):
        DAGBuilder().add("x", waitfor_job=5)


# =============================================================================
# Definitions
# =============================================================================


async def test_sync_creates_leaves_and_brings_a_definition_to_its_declaration(
    database, unique_queue
):
    queue = _queue(database, unique_queue)
    queue.dag(nightly)
    first = await queue.sync_dags()
    assert first.created == ("tdags.nightly",)
    again = await queue.sync_dags()
    assert again.unchanged == ("tdags.nightly",)
    row = await AdminAPI(database).get_dag_definition("tdags.nightly")
    assert row["queue"] == unique_queue
    assert row["spec_hash"] == nightly.spec_hash
    # An operator's limit is brought back to the declaration's at the next sync.
    await AdminAPI(database).set_dag_limits("tdags.nightly", max_active_runs=3)
    assert (await queue.sync_dags()).updated == ("tdags.nightly",)
    row = await AdminAPI(database).get_dag_definition("tdags.nightly")
    assert row["max_active_runs"] is None


async def test_a_trigger_of_an_undeclared_dag_is_refused_by_name(database):
    with pytest.raises(DagNotDeclared, match="tdags.nowhere"):
        await JobClient(database).trigger_dag("tdags.nowhere")


# =============================================================================
# The run's gate
# =============================================================================


async def test_a_run_is_built_from_its_definition_with_edges_and_roots_queued(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, nightly)
    dag_id = (await queue.trigger(nightly, params={"full": True})).dag_id
    jobs = await _jobs(database, dag_id)
    assert jobs["tdags_extract"]["state"] == "queued"
    assert jobs["tdags_step"]["state"] == "waiting"
    assert jobs["tdags_extract"]["queue"] == unique_queue
    assert dict(jobs["tdags_extract"]["kwargs"]) == {"source": "db"}
    edges = await database.query(
        "SELECT job_id, depends_on FROM jorb_dependency WHERE job_id = ANY($1::bigint[])",
        [row["id"] for row in jobs.values()],
    )
    assert [(e["job_id"], e["depends_on"]) for e in edges] == [
        (jobs["tdags_step"]["id"], jobs["tdags_extract"]["id"])
    ]
    await _finish(database, jobs["tdags_extract"]["id"])
    assert (await _jobs(database, dag_id))["tdags_step"]["state"] == "queued"


async def test_a_fan_in_job_waits_on_exactly_its_own_upstreams(database, unique_queue):
    queue = await _declared(database, unique_queue, shared)
    dag_id = (await queue.trigger(shared)).dag_id
    jobs = await _jobs(database, dag_id)
    assert {n: r["state"] for n, r in jobs.items()} == {
        "a": "queued",
        "b": "queued",
        "c": "waiting",
        "d": "waiting",
    }
    await _finish(database, jobs["a"]["id"])
    after_a = await _jobs(database, dag_id)
    # d waits on a and c, c on a and b: nothing more is ready yet.
    assert after_a["c"]["state"] == "waiting"
    assert after_a["d"]["state"] == "waiting"
    await _finish(database, jobs["b"]["id"])
    assert (await _jobs(database, dag_id))["c"]["state"] == "queued"
    await _finish(database, jobs["c"]["id"])
    assert (await _jobs(database, dag_id))["d"]["state"] == "queued"
    await _finish(database, jobs["d"]["id"])
    assert await _state(database, dag_id) == DagRunState.FINISHED


async def test_an_anonymous_builder_run_shares_the_gate(database, unique_queue):
    """A DAGBuilder fan-in node with a shared dependency -- refused before --
    is accepted, and released only by its own upstreams."""
    builder = DAGBuilder(name="tdags.builder", queue=unique_queue)
    a = builder.add("tdags_step", {"label": "a"})
    b = builder.add("tdags_step", {"label": "b"})
    c = builder.add("tdags_step", {"label": "c"}, depends_on=[a, b])
    d = builder.add("tdags_step", {"label": "d"}, depends_on=[a, c])
    ids = await builder.execute(JobClient(database))
    states = {
        node: await database.query_val(
            "SELECT state FROM jorb WHERE id = $1", ids[node]
        )
        for node in (a, b, c, d)
    }
    assert [states[a], states[b], states[c], states[d]] == [
        "queued",
        "queued",
        "waiting",
        "waiting",
    ]
    await _finish(database, ids[a], ids[b])
    assert await database.query_val("SELECT state FROM jorb WHERE id = $1", ids[c]) == (
        "queued"
    )
    assert await database.query_val("SELECT state FROM jorb WHERE id = $1", ids[d]) == (
        "waiting"
    )


async def test_max_active_jobs_holds_a_run_to_its_cap(database, unique_queue):
    queue = await _declared(database, unique_queue, wide)
    dag_id = (await queue.trigger(wide)).dag_id

    async def active() -> int:
        return await database.query_val(
            "SELECT count(*) FROM jorb WHERE dag_id = $1 "
            "AND state IN ('queued', 'claimed', 'running')",
            dag_id,
        )

    assert await active() == 2
    finished = 0
    while finished < 5:
        queued = await database.query(
            "SELECT id FROM jorb WHERE dag_id = $1 AND state = 'queued' ORDER BY id",
            dag_id,
        )
        assert 1 <= len(queued) <= 2
        await _finish(database, queued[0]["id"])
        finished += 1
        assert await active() <= 2
    assert await _state(database, dag_id) == DagRunState.FINISHED


async def test_max_active_runs_queues_a_run_and_admits_it_when_one_ends(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, serial)
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    first = (await queue.trigger(serial, logical_at=t0 + timedelta(hours=1))).dag_id
    second = (await queue.trigger(serial, logical_at=t0 + timedelta(hours=2))).dag_id
    assert await _state(database, first) == DagRunState.RUNNING
    assert await _state(database, second) == DagRunState.QUEUED
    assert (await _jobs(database, second))["only"]["state"] == "waiting"

    await _finish(database, (await _jobs(database, first))["only"]["id"])

    assert await _state(database, first) == DagRunState.FINISHED
    assert await _state(database, second) == DagRunState.RUNNING
    assert (await _jobs(database, second))["only"]["state"] == "queued"


async def test_a_raised_run_limit_admits_the_queued_runs(database, unique_queue):
    queue = await _declared(database, unique_queue, serial)
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    ids = [
        (await queue.trigger(serial, logical_at=t0 + timedelta(hours=h))).dag_id
        for h in range(3)
    ]
    assert [await _state(database, i) for i in ids] == ["running", "queued", "queued"]
    await AdminAPI(database).set_dag_limits("tdags.serial", max_active_runs=None)
    assert [await _state(database, i) for i in ids] == ["running"] * 3


# =============================================================================
# The run's outcome, stored once
# =============================================================================


async def test_the_run_state_follows_its_jobs_both_ways(database, unique_queue):
    queue = await _declared(database, unique_queue, nightly)
    dag_id = (await queue.trigger(nightly)).dag_id
    jobs = await _jobs(database, dag_id)
    await database.execute(
        "UPDATE jorb SET state = 'dead_lettered', finished_at = now() WHERE id = $1",
        jobs["tdags_extract"]["id"],
    )
    assert await _state(database, dag_id) == DagRunState.FAILED
    assert await database.query_val(
        "SELECT finished_at IS NOT NULL FROM jorb_dag WHERE id = $1", dag_id
    )
    # A retried dead letter re-enters the gate and is queued at once (its own
    # upstreams are none); the run is running again.
    await AdminAPI(database).retry_job(jobs["tdags_extract"]["id"], actor=SYSTEM_ACTOR)
    assert await _state(database, dag_id) == DagRunState.RUNNING
    assert (await _jobs(database, dag_id))["tdags_extract"]["state"] == "queued"
    assert (
        await database.query_val(
            "SELECT finished_at FROM jorb_dag WHERE id = $1", dag_id
        )
        is None
    )
    await _finish(database, jobs["tdags_extract"]["id"])
    await _finish(database, jobs["tdags_step"]["id"])
    assert await _state(database, dag_id) == DagRunState.FINISHED


async def test_a_retried_downstream_waits_for_its_upstream_again(
    database, unique_queue
):
    """A cancelled job whose upstream has not finished goes back to waiting
    on a retry, never straight to queued."""
    queue = await _declared(database, unique_queue, nightly)
    dag_id = (await queue.trigger(nightly)).dag_id
    jobs = await _jobs(database, dag_id)
    await AdminAPI(database).cancel_job(jobs["tdags_step"]["id"], actor=SYSTEM_ACTOR)
    assert await _state(database, dag_id) == DagRunState.CANCELLED
    await AdminAPI(database).retry_job(jobs["tdags_step"]["id"], actor=SYSTEM_ACTOR)
    assert (await _jobs(database, dag_id))["tdags_step"]["state"] == "waiting"
    assert await _state(database, dag_id) == DagRunState.RUNNING


async def test_wait_for_dag_answers_the_stored_outcome(
    database, unique_queue, job_client
):
    queue = await _declared(database, unique_queue, nightly)
    client = job_client
    dag_id = (await queue.trigger(nightly)).dag_id
    jobs = await _jobs(database, dag_id)
    with pytest.raises(TimeoutError):
        await client.wait_for_dag(dag_id, timeout=0.2)
    # the wait latched the run's demand before its first look
    assert await database.query_val(
        "SELECT awaited FROM jorb_dag WHERE id = $1", dag_id
    )
    await _finish(database, jobs["tdags_extract"]["id"], jobs["tdags_step"]["id"])
    assert await client.wait_for_dag(dag_id, timeout=10) is True
    with pytest.raises(LookupError):
        await client.wait_for_dag(-1, timeout=1)


# =============================================================================
# One run per logical instant
# =============================================================================


async def test_a_repeated_trigger_answers_the_run_it_already_has(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, nightly)
    at = datetime(2026, 11, 2, 2, tzinfo=UTC)
    first = (await queue.trigger(nightly, params={"n": 1}, logical_at=at)).dag_id
    again = await AdminAPI(database).trigger_dag(
        "tdags.nightly", params={"n": 2}, logical_at=at
    )
    assert again == DagRunCreated(dag_id=first, created=False)
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_dag WHERE name = 'tdags.nightly'"
        )
        == 1
    )
    run = (await JobClient(database).get_dag_run(first)).run
    assert run is not None
    assert run.logical_at == at
    assert run.interval_start == at == run.interval_end
    assert dict(run.params) == {"n": 1}
    assert run.trigger.value == "manual"


async def test_params_round_trip_exactly(database, unique_queue):
    queue = await _declared(database, unique_queue, nightly)
    params = {"s": "x", "i": 7, "f": 0.5, "b": False, "n": None, "l": [1, "2"], "o": {}}
    dag_id = (await queue.trigger(nightly, params=params)).dag_id
    run = (await JobClient(database).get_dag_run(dag_id)).run
    assert dict(run.params) == params
    with pytest.raises(ValueError, match="params"):
        await queue.trigger(nightly, params={"bad": float("nan")})


async def test_a_dag_schedule_tick_is_one_run_across_schedulers(database, unique_queue):
    queue = await _declared(database, unique_queue, nightly)
    queue.schedule(
        nightly,
        every_seconds=3600,
        params={"source": "tick"},
        name="tdags-hourly",
        max_active_runs=5,
    )
    await queue.sync_schedules()
    api = AdminAPI(database)
    fired = await api.run_schedule_now("tdags-hourly")
    dag_id = fired["dag_id"]
    run = (await JobClient(database).get_dag_run(dag_id)).run
    assert run.trigger.value == "schedule"
    assert run.interval_end == run.logical_at
    assert run.interval_start == ScheduleTiming.from_every(3600).previous_before(
        run.logical_at
    )
    assert run.logical_at - run.interval_start <= timedelta(hours=1)
    assert dict(run.params) == {"source": "tick"}

    # Two schedulers firing the same tick land on the one run.
    schedule = await api.get_schedule("tdags-hourly")
    for _ in range(2):
        outcome = await Scheduler(database).execute_schedule(schedule, run.logical_at)
        assert outcome.result == "skipped"
        assert outcome.skip_reason == "duplicate"
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_dag WHERE schedule_id = $1", schedule["id"]
        )
        == 1
    )
    logged = await database.query_val(
        "SELECT dag_id FROM jorb_schedule_log WHERE schedule_id = $1 "
        "AND result = 'fired'",
        schedule["id"],
    )
    assert logged == dag_id


async def test_a_scheduled_jobs_run_context_carries_its_interval(
    database, unique_queue
):
    queue = _queue(database, unique_queue)
    queue.schedule(Step, every_seconds=600, kwargs={"label": "s"}, name="tdags-step")
    await queue.sync_schedules()
    job_id = await queue.fire_schedule("tdags-step")
    row = await database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
    context = await load_run_context(database, row)
    assert context is not None
    assert context.dag_run_id is None
    assert context.logical_at == row["scheduled_at"]
    assert context.interval_end == row["scheduled_at"]
    assert context.interval_start == ScheduleTiming.from_every(600).previous_before(
        row["scheduled_at"]
    )
    assert row["interval_start"] == context.interval_start
    assert context.trigger.value == "schedule"


# =============================================================================
# Versions
# =============================================================================


def _versioned(report: bool):
    """Declare ``tdags.versioned`` from the SAME function each call (one
    origin, so re-declaring is a reload, never a duplicate), with or without
    its report node."""

    def versioned() -> None:
        load = extract.node(source="db") >> Step.node(label="load")
        if report:
            load >> Step.node(node_name="report", label="report")

    return dag(name="tdags.versioned")(versioned)


async def test_a_run_keeps_the_graph_version_it_was_built_from(database, unique_queue):
    before = _versioned(report=False)
    await _declared(database, unique_queue, before)
    old_run = (await JobClient(database).trigger_dag("tdags.versioned")).dag_id

    after = _versioned(report=True)
    assert after.spec_hash != before.spec_hash
    await _declared(database, unique_queue, after)
    new_run = (await JobClient(database).trigger_dag("tdags.versioned")).dag_id

    api = AdminAPI(database)
    old = await api.get_dag_run(old_run)
    new = await api.get_dag_run(new_run)
    assert old is not None and new is not None
    assert old.run.spec_hash == before.spec_hash
    assert [n["name"] for n in old.spec["nodes"]] == ["tdags_extract", "tdags_step"]
    assert len(old.jobs) == 2
    assert new.run.spec_hash == after.spec_hash
    assert [n["name"] for n in new.spec["nodes"]] == [
        "tdags_extract",
        "tdags_step",
        "report",
    ]
    versions = await api.dag_versions("tdags.versioned")
    assert {v["spec_hash"] for v in versions} == {before.spec_hash, after.spec_hash}


# =============================================================================
# Backfills
# =============================================================================


async def test_a_backfill_walks_its_range_capped_resumable_and_idempotent(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, nightly)
    queue.schedule(nightly, every_seconds=3600, name="tdags-bf")
    await queue.sync_schedules()
    start = datetime(2026, 10, 1, tzinfo=UTC)
    end = start + timedelta(hours=4)
    backfill_id = await queue.backfill(nightly, start=start, end=end, max_active_runs=2)
    api = AdminAPI(database)
    client = JobClient(database)

    async def live_runs() -> list[dict]:
        return await database.query(
            "SELECT id, logical_at FROM jorb_dag WHERE backfill_id = $1 "
            "AND state IN ('queued', 'running') ORDER BY logical_at",
            backfill_id,
        )

    row = await api.get_backfill(backfill_id)
    assert row["total_ticks"] == 5
    assert row["runs_created"] == 2
    assert [r["logical_at"] for r in await live_runs()] == [
        start,
        start + timedelta(hours=1),
    ]
    # A top-up with no room creates nothing.
    nothing = await top_up_backfill(client, backfill_id)
    assert nothing is not None and nothing.runs_created == 0

    while True:
        live = await live_runs()
        assert len(live) <= 2
        if not live:
            break
        for run in live:
            for job_row in (await _jobs(database, run["id"])).values():
                await _finish(database, job_row["id"])
        await top_up_backfill(client, backfill_id)

    row = await api.get_backfill(backfill_id)
    assert row["state"] == "finished"
    assert row["runs_created"] == 5
    assert row["runs_finished"] == 5
    runs = await database.query(
        "SELECT logical_at, interval_start, trigger FROM jorb_dag "
        "WHERE backfill_id = $1 ORDER BY logical_at",
        backfill_id,
    )
    assert [r["logical_at"] for r in runs] == [
        start + timedelta(hours=h) for h in range(5)
    ]
    assert all(
        r["interval_start"] == r["logical_at"] - timedelta(hours=1) for r in runs
    )
    assert {r["trigger"] for r in runs} == {"backfill"}

    # The same range again: every tick has a run, so none is created.
    again = await queue.backfill(nightly, start=start, end=end, max_active_runs=2)
    row = await api.get_backfill(again)
    assert row["runs_created"] == 0
    assert row["ticks_walked"] == 5
    assert row["state"] == "finished"


async def test_a_cancelled_backfill_stops_and_cancels_its_live_runs(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, nightly)
    queue.schedule(nightly, every_seconds=3600, name="tdags-bf-cancel")
    await queue.sync_schedules()
    start = datetime(2026, 9, 1, tzinfo=UTC)
    backfill_id = await queue.backfill(
        nightly, start=start, end=start + timedelta(hours=9), max_active_runs=3
    )
    api = AdminAPI(database)
    row = await api.cancel_backfill(backfill_id, actor=SYSTEM_ACTOR)
    assert row["state"] == "cancelled"
    assert row["runs_cancelled"] == 3
    assert await top_up_backfill(JobClient(database), backfill_id) is None
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_dag WHERE backfill_id = $1", backfill_id
        )
        == 3
    )


async def test_a_backfill_needs_one_schedule_to_take_ticks_from(database, unique_queue):
    queue = await _declared(database, unique_queue, nightly)
    start = datetime(2026, 9, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="no schedule"):
        await queue.backfill(nightly, start=start, end=start + timedelta(days=1))
    queue.schedule(nightly, every_seconds=3600, name="tdags-a")
    queue.schedule(nightly, every_seconds=7200, name="tdags-b")
    await queue.sync_schedules()
    with pytest.raises(ValueError, match="2 schedules"):
        await queue.backfill(nightly, start=start, end=start + timedelta(days=1))
    backfill_id = await queue.backfill(
        nightly,
        start=start,
        end=start + timedelta(hours=4),
        schedule="tdags-b",
    )
    assert (await AdminAPI(database).get_backfill(backfill_id))["total_ticks"] == 3


# =============================================================================
# End to end, on a live worker
# =============================================================================


async def test_a_triggered_run_runs_to_its_outcome_on_a_worker(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, nightly)
    await live_worker()
    at = datetime(2026, 11, 3, 2, tzinfo=UTC)
    dag_id = (await queue.trigger(nightly, params={"full": True}, logical_at=at)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=30) is True
    jobs = await _jobs(database, dag_id)
    seen = dict(jobs["tdags_extract"]["result"])
    assert datetime.fromisoformat(seen.pop("logical_at")) == at
    assert seen == {
        "source": "db",
        "dag": "tdags.nightly",
        "node": "tdags_extract",
        "dag_id": dag_id,
        "params": {"full": True},
        "trigger": "manual",
    }
    assert jobs["tdags_step"]["result"] == {
        "label": "load",
        "node": "tdags_step",
        "params": {"full": True},
    }


# =============================================================================
# The operator surfaces: CLI verbs and the admin API routes
# =============================================================================


async def test_the_cli_triggers_lists_and_shows_a_run(
    database, database_url, unique_queue
):
    await _declared(database, unique_queue, nightly)
    at = "2026-11-04T02:00:00+00:00"
    result = await run_cli(
        "--database",
        database_url,
        "dags",
        "trigger",
        "tdags.nightly",
        "--params",
        '{"source": "cli"}',
        "--logical-at",
        at,
        "--json",
    )
    assert result.exit_code == 0, result.output
    started = json.loads(result.stdout)
    assert started["created"] is True
    again = await run_cli(
        "--database",
        database_url,
        "dags",
        "trigger",
        "tdags.nightly",
        "--logical-at",
        at,
    )
    assert again.exit_code == 0, again.output
    assert f"already has run {started['dag_id']}" in again.output

    shown = await run_cli(
        "--database", database_url, "dags", "show", str(started["dag_id"]), "--json"
    )
    assert shown.exit_code == 0, shown.output
    run = json.loads(shown.stdout)
    assert run["params"] == {"source": "cli"}
    assert run["trigger"] == "manual"
    assert {job["dag_node"] for job in run["jobs"]} == {"tdags_extract", "tdags_step"}

    spec = await run_cli(
        "--database", database_url, "dags", "show", str(started["dag_id"]), "--spec"
    )
    assert spec.exit_code == 0, spec.output
    assert json.loads(spec.stdout)["edges"] == [["tdags_extract", "tdags_step"]]

    listed = await run_cli(
        "--database", database_url, "dags", "runs", "--name", "tdags.nightly", "--json"
    )
    assert [r["dag_id"] for r in json.loads(listed.stdout)] == [started["dag_id"]]

    definitions = await run_cli("--database", database_url, "dags", "list", "--json")
    assert [d["name"] for d in json.loads(definitions.stdout)] == ["tdags.nightly"]
    history = await run_cli(
        "--database",
        database_url,
        "dags",
        "list",
        "--history",
        "tdags.nightly",
        "--json",
    )
    assert [v["spec_hash"] for v in json.loads(history.stdout)] == [nightly.spec_hash]


async def test_the_cli_refuses_a_bad_trigger_by_name(database_url):
    missing = await run_cli(
        "--database", database_url, "dags", "trigger", "tdags.nowhere"
    )
    assert missing.exit_code == 1
    assert "tdags.nowhere" in missing.output + missing.stderr
    naive = await run_cli(
        "--database",
        database_url,
        "dags",
        "trigger",
        "tdags.nowhere",
        "--logical-at",
        "2026-11-04T02:00:00",
    )
    assert naive.exit_code == 2
    assert "names no instant" in naive.output + naive.stderr


async def test_the_cli_backfills_lists_and_cancels(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, nightly)
    queue.schedule(nightly, every_seconds=3600, name="tdags-cli-bf")
    await queue.sync_schedules()
    result = await run_cli(
        "--database",
        database_url,
        "dags",
        "backfill",
        "tdags.nightly",
        "--start",
        "2026-08-01T00:00:00+00:00",
        "--end",
        "2026-08-01T05:00:00+00:00",
        "--max-active-runs",
        "2",
        "--json",
    )
    assert result.exit_code == 0, result.output
    backfill = json.loads(result.stdout)
    assert backfill["total_ticks"] == 6
    assert backfill["runs_created"] == 2

    listed = await run_cli("--database", database_url, "dags", "backfills", "--json")
    assert [b["id"] for b in json.loads(listed.stdout)] == [backfill["id"]]

    cancelled = await run_cli(
        "--database", database_url, "dags", "cancel-backfill", str(backfill["id"])
    )
    assert cancelled.exit_code == 0, cancelled.output
    again = await run_cli(
        "--database", database_url, "dags", "cancel-backfill", str(backfill["id"])
    )
    assert again.exit_code == 1
    assert "not running" in again.output + again.stderr


async def test_the_cli_sets_run_limits(database, database_url, unique_queue):
    await _declared(database, unique_queue, nightly)
    result = await run_cli(
        "--database",
        database_url,
        "dags",
        "limits",
        "tdags.nightly",
        "--max-active-runs",
        "2",
        "--max-active-jobs",
        "4",
    )
    assert result.exit_code == 0, result.output
    row = await AdminAPI(database).get_dag_definition("tdags.nightly")
    assert (row["max_active_runs"], row["max_active_jobs"]) == (2, 4)
    cleared = await run_cli(
        "--database",
        database_url,
        "dags",
        "limits",
        "tdags.nightly",
        "--max-active-runs",
        "0",
    )
    assert cleared.exit_code == 0, cleared.output
    row = await AdminAPI(database).get_dag_definition("tdags.nightly")
    assert (row["max_active_runs"], row["max_active_jobs"]) == (None, 4)


async def test_the_api_reads_for_a_viewer_and_acts_for_an_operator(
    front: FrontHarness, unique_queue
):
    queue = await _declared(front.database, unique_queue, nightly)
    queue.schedule(nightly, every_seconds=3600, name="tdags-api-bf")
    await queue.sync_schedules()
    viewer = await front.client(Role.VIEWER)
    operator = await front.client(Role.OPERATOR)

    listed = viewer.get("/api/dags")
    assert listed.status == 200, listed.text()
    assert [d["name"] for d in listed.json()] == ["tdags.nightly"]
    assert viewer.get("/api/dags/tdags.nowhere").status == 404
    refused = viewer.post("/api/dags/tdags.nightly/trigger", json={"params": {}})
    assert refused.status == 403
    assert await front.database.query_val("SELECT count(*) FROM jorb_dag") == 0

    at = "2026-11-05T02:00:00+00:00"
    started = operator.post(
        "/api/dags/tdags.nightly/trigger", json={"params": {"n": 1}, "logical_at": at}
    )
    assert started.status == 201, started.text()
    dag_id = started.json()["dag_id"]
    repeated = operator.post("/api/dags/tdags.nightly/trigger", json={"logical_at": at})
    assert repeated.status == 200, repeated.text()
    assert repeated.json() == {
        "dag_id": dag_id,
        "created": False,
    }
    assert operator.post("/api/dags/tdags.nowhere/trigger", json={}).status == 404
    bad = operator.post(
        "/api/dags/tdags.nightly/trigger", json={"logical_at": "2026-11-05T02:00:00"}
    )
    assert bad.status == 400

    run = viewer.get(f"/api/dag-runs/{dag_id}")
    assert run.status == 200, run.text()
    assert run.json()["params"] == {"n": 1}
    runs = viewer.get("/api/dags/tdags.nightly/runs")
    assert [r["dag_id"] for r in runs.json()] == [dag_id]
    assert viewer.get("/api/dag-runs/999999999").status == 404

    created = operator.post(
        "/api/dags/tdags.nightly/backfills",
        json={
            "start": "2026-07-01T00:00:00+00:00",
            "end": "2026-07-01T02:00:00+00:00",
            "max_active_runs": 1,
        },
    )
    assert created.status == 201, created.text()
    backfill = created.json()
    assert backfill["total_ticks"] == 3
    assert [b["id"] for b in viewer.get("/api/backfills").json()] == [backfill["id"]]
    assert viewer.post(f"/api/backfills/{backfill['id']}/cancel").status == 403
    stopped = operator.post(f"/api/backfills/{backfill['id']}/cancel")
    assert stopped.status == 200, stopped.text()
    assert stopped.json()["state"] == "cancelled"
    assert operator.post(f"/api/backfills/{backfill['id']}/cancel").status == 404


# =============================================================================
# The data interval: the previous tick, on the series the firing path walks
# =============================================================================


@pytest.mark.parametrize(
    ("timing", "start"),
    [
        # a wall-clock-anchored expression across Berlin's fall back: it
        # fires once at 02:30 on Oct 25, and the tick before the next one is
        # that first pass, never the replay
        (
            ScheduleTiming.from_cron("30 2 * * *", "Europe/Berlin"),
            datetime(2026, 10, 22, tzinfo=UTC),
        ),
        # ...and across the spring forward, where 02:30 does not exist
        (
            ScheduleTiming.from_cron("30 2 * * *", "Europe/Berlin"),
            datetime(2026, 3, 26, tzinfo=UTC),
        ),
        # an interval expression keeps both passes of the repeated hour
        (
            ScheduleTiming.from_cron("0 * * * *", "Europe/Berlin"),
            datetime(2026, 10, 25, tzinfo=UTC),
        ),
        (
            ScheduleTiming.from_cron("*/15 * * * * 30"),
            datetime(2026, 11, 1, tzinfo=UTC),
        ),
        (ScheduleTiming.from_every(90), datetime(2026, 11, 1, tzinfo=UTC)),
        (
            ScheduleTiming.from_every(7 * 3600, datetime(2026, 1, 1, 2, tzinfo=UTC)),
            datetime(2026, 11, 1, tzinfo=UTC),
        ),
    ],
)
def test_the_previous_tick_is_the_tick_before_on_the_firing_series(timing, start):
    ticks = list(timing.ticks(start=start, end=start + timedelta(days=4)))
    assert len(ticks) >= 3
    for earlier, later in zip(ticks, ticks[1:], strict=False):
        assert timing.previous_before(later) == earlier
        # an instant between two ticks also has the earlier one before it
        # (stepped back on the instant: a wall clock has gaps and repeats)
        just_before = later.astimezone(UTC) - timedelta(microseconds=1)
        assert timing.previous_before(just_before) == earlier
    assert timing.count_ticks(start=ticks[0], end=ticks[-1]) == len(ticks)
