"""A DAG run's policies: callbacks, SLAs, run timeouts.

- ``@dag(on_finished=, on_failed=)``: the run's outcome enqueues its callback
  job in the transaction that stores the outcome, once per outcome -- a failed
  run retried and failing again calls nobody twice, and two last jobs
  finishing in concurrent transactions make one callback; the callback runs on
  a worker with the run's id, DAG and outcome; a callback whose task does not
  take those is refused when the DAG is declared;
- SLAs on the platform's deadline ledger, written with the run: a run (or a
  node) not finished by its SLA instant is a miss -- recorded once, counted in
  ``hyperdjango_jobs_sla_missed_total{dag}``, handed to ``on_sla_miss`` in the
  same transaction, listed by the admin API and the CLI, reported by the
  doctor -- and one that finished in time records none; an SLA counted from
  the run's start is re-armed while the run waits to start; a backfill's run
  is not judged;
- ``run_timeout_seconds``: a run still running past it is failed, its queued
  and waiting jobs cancelled and its running ones asked to cancel (a live
  worker's job is cancelled), once, by its deadline; its on_failed callback
  follows; a run that finished first is left alone; the doctor names an
  engine deadline nothing fires;
- ``GET /api/sla-misses`` lists the misses for a viewer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta

import pytest
from hyperdjango import telemetry
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.clock import utc_now
from hyperdjango.deadlines import run_due
from hyperdjango.jobs import DagRunState, Job, dag, job
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dags import create_dag_run
from hyperdjango.jobs.db import DagRunTrigger
from hyperdjango.jobs.metrics import SLA_MISSED
from hyperdjango.jobs.queue import JobQueue

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.utils.cli import doctor_findings, run_cli, run_doctor
from pyjobby_tests.utils.front import FrontHarness, Role

#: How long a run may take on the test's worker before the test calls it stuck.
RUN_TIMEOUT_SECONDS = 30.0

#: The queue no worker serves: a node put there waits for the test to end it.
NOBODY = "tpol_nobody"

# =============================================================================
# The jobs and DAGs
# =============================================================================


@job(name="tpol_outcome")
async def outcome_callback(dag_run_id: int, dag: str, outcome: str) -> dict:
    return {"dag_run_id": dag_run_id, "dag": dag, "outcome": outcome}


@job(name="tpol_missed")
async def missed_callback(
    dag_run_id: int, dag: str, node: str | None, sla_miss_id: int
) -> dict:
    return {"dag_run_id": dag_run_id, "node": node, "sla_miss_id": sla_miss_id}


@job(name="tpol_step")
async def step() -> str:
    return "done"


@job(name="tpol_hang")
class Hang(Job):
    """Runs until it is cancelled."""

    async def task(self) -> None:
        await asyncio.sleep(3600)


@job(name="tpol_bad_callback")
async def bad_callback(run: int) -> None:
    return None


@dag(name="tpol.callbacks", on_finished=outcome_callback, on_failed=outcome_callback)
def callbacks() -> None:
    step.node(node_name="a", queue=NOBODY)
    step.node(node_name="b", queue=NOBODY)


@dag(name="tpol.live_callback", on_finished=outcome_callback)
def live_callback() -> None:
    step.node(node_name="only")


@dag(
    name="tpol.sla",
    sla_seconds=3600,
    on_sla_miss=missed_callback,
)
def sla() -> None:
    step.node(node_name="first", queue=NOBODY, sla_seconds=600) >> step.node(
        node_name="second", queue=NOBODY
    )


@dag(name="tpol.sla_start", sla_seconds=600, sla_anchor="run_start", max_active_runs=1)
def sla_start() -> None:
    step.node(node_name="only", queue=NOBODY)


@dag(name="tpol.timeout", run_timeout_seconds=60, on_failed=outcome_callback)
def timeout() -> None:
    step.node(node_name="root", queue=NOBODY) >> step.node(node_name="after")
    step.node(node_name="running", queue=NOBODY)


@dag(name="tpol.hung", run_timeout_seconds=1)
def hung() -> None:
    Hang.node(node_name="hang")


# =============================================================================
# Helpers
# =============================================================================


async def _declared(database, queue_name: str, *dags) -> JobQueue:
    queue = JobQueue(database, name=queue_name, workers=1, poll_interval_seconds=0.1)
    for declared in dags:
        queue.dag(declared)
    await queue.sync_dags()
    return queue


async def _jobs(database, dag_id: int) -> dict[str, dict]:
    rows = await database.query("SELECT * FROM jorb WHERE dag_id = $1", dag_id)
    return {row["dag_node"]: row for row in rows}


async def _end(database, job_id: int, state: str) -> None:
    await database.execute(
        "UPDATE jorb SET state = $2, finished_at = now() WHERE id = $1", job_id, state
    )


async def _run(database, dag_id: int) -> dict:
    return await database.query_one("SELECT * FROM jorb_dag WHERE id = $1", dag_id)


async def _callbacks(database, name: str, dag_id: int) -> list[dict]:
    rows = await database.query(
        "SELECT * FROM jorb WHERE job_name = $1 ORDER BY id", name
    )
    return [row for row in rows if row["kwargs"]["dag_run_id"] == dag_id]


async def _deadlines(database, kind: str, subject_type: str, subject_id: int) -> list:
    return await database.query(
        "SELECT seq, state, due_at FROM hyper_deadlines WHERE kind = $1 "
        "AND subject_type = $2 AND subject_id = $3 ORDER BY seq",
        kind,
        subject_type,
        subject_id,
    )


@pytest.fixture(autouse=True)
def telemetry_on() -> Iterator[None]:
    was_enabled = telemetry.is_enabled()
    telemetry.enable()
    try:
        yield
    finally:
        if not was_enabled:
            telemetry.disable()


def _missed(dag_name: str) -> int:
    return SLA_MISSED.value((dag_name,)) or 0


# =============================================================================
# Run callbacks
# =============================================================================


async def test_a_finished_run_enqueues_its_callback_once_in_the_outcomes_commit(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, callbacks)
    dag_id = (await queue.trigger(callbacks)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "finished")
    assert await _callbacks(database, "tpol_outcome", dag_id) == []
    await _end(database, jobs["b"]["id"], "finished")
    run = await _run(database, dag_id)
    assert run["state"] == DagRunState.FINISHED
    [called] = await _callbacks(database, "tpol_outcome", dag_id)
    assert run["on_finished_job_id"] == called["id"]
    assert called["state"] == "queued"
    assert called["queue"] == unique_queue
    assert called["kwargs"] == {
        "dag_run_id": dag_id,
        "dag": "tpol.callbacks",
        "outcome": "finished",
    }


async def test_a_failed_run_calls_on_failed_once_however_often_it_fails(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, callbacks)
    dag_id = (await queue.trigger(callbacks)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "dead_lettered")
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED
    [first] = await _callbacks(database, "tpol_outcome", dag_id)
    assert first["kwargs"]["outcome"] == "failed"
    await AdminAPI(database).retry_job(jobs["a"]["id"], actor=SYSTEM_ACTOR)
    assert (await _run(database, dag_id))["state"] == DagRunState.RUNNING
    await _end(database, jobs["a"]["id"], "dead_lettered")
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED
    assert [c["id"] for c in await _callbacks(database, "tpol_outcome", dag_id)] == [
        first["id"]
    ]


async def test_two_last_jobs_finishing_at_once_make_one_callback(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, callbacks)
    dag_id = (await queue.trigger(callbacks)).dag_id
    jobs = await _jobs(database, dag_id)
    other = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        await asyncio.gather(
            _end(database, jobs["a"]["id"], "finished"),
            _end(other, jobs["b"]["id"], "finished"),
        )
    finally:
        await other.disconnect()
    assert (await _run(database, dag_id))["state"] == DagRunState.FINISHED
    assert len(await _callbacks(database, "tpol_outcome", dag_id)) == 1


async def test_a_callback_runs_on_a_worker_with_its_run(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, live_callback)
    await live_worker()
    dag_id = (await queue.trigger(live_callback)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    callback_id = (await _run(database, dag_id))["on_finished_job_id"]
    assert await job_client.wait_for_result(
        callback_id, timeout=RUN_TIMEOUT_SECONDS
    ) == {"dag_run_id": dag_id, "dag": "tpol.live_callback", "outcome": "finished"}


def test_a_callback_that_does_not_take_the_runs_arguments_is_refused():
    with pytest.raises(TypeError, match=r"on_failed \(tpol_bad_callback\)"):

        @dag(name="tpol.bad", on_failed=bad_callback)
        def bad() -> None:
            step.node()

    with pytest.raises(TypeError, match="on_finished is a job"):

        @dag(name="tpol.not_a_job", on_finished=print)
        def not_a_job() -> None:
            step.node()


# =============================================================================
# SLAs
# =============================================================================


async def test_a_run_and_a_node_late_for_their_slas_miss_once_each(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, sla)
    logical_at = utc_now() - timedelta(hours=2)
    dag_id = (await queue.trigger(sla, logical_at=logical_at)).dag_id
    jobs = await _jobs(database, dag_id)
    before = _missed("tpol.sla")
    report = await run_due(runner=pjdb.DEADLINE_RUNNER, db=database)
    assert report.fired == 2
    misses = await AdminAPI(database).list_sla_misses("tpol.sla")
    assert {(m.node, m.job_id, m.state, m.open) for m in misses} == {
        (None, None, "running", True),
        ("first", jobs["first"]["id"], "queued", True),
    }
    run_miss = next(m for m in misses if m.node is None)
    assert run_miss.due_at == logical_at + timedelta(hours=1)
    assert _missed("tpol.sla") == before + 2
    # Each miss handed its callback job, in the commit that recorded it.
    for miss in misses:
        callback = await database.query_one(
            "SELECT * FROM jorb WHERE id = $1", miss.callback_job_id
        )
        assert callback["job_name"] == "tpol_missed"
        assert callback["kwargs"] == {
            "dag_run_id": dag_id,
            "dag": "tpol.sla",
            "node": miss.node,
            "sla_miss_id": miss.id,
        }
    # Once: nothing is due again, and a second judging records nothing.
    assert (await run_due(runner=pjdb.DEADLINE_RUNNER, db=database)).handled == 0
    assert len(await AdminAPI(database).list_sla_misses("tpol.sla")) == 2
    shown = await run_cli(
        "--database", database_url, "dags", "sla-misses", "--name", "tpol.sla"
    )
    assert shown.exit_code == 0, shown.output
    assert "first" in shown.output and "(run)" in shown.output
    findings = doctor_findings((await run_doctor(database_url)).stdout)
    assert findings["sla_misses"].status == "WARN"
    assert "tpol.sla (2, 2 open)" in findings["sla_misses"].message


async def test_a_run_finished_in_time_misses_nothing(database, unique_queue):
    queue = await _declared(database, unique_queue, sla)
    dag_id = (
        await queue.trigger(sla, logical_at=utc_now() - timedelta(minutes=5))
    ).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["first"]["id"], "finished")
    await _end(database, jobs["second"]["id"], "finished")
    report = await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(hours=2)
    )
    assert report.fired == 2
    assert await AdminAPI(database).list_sla_misses("tpol.sla") == []


async def test_an_sla_from_the_runs_start_waits_for_the_start(database, unique_queue):
    queue = await _declared(database, unique_queue, sla_start)
    now = utc_now()
    first = (await queue.trigger(sla_start, logical_at=now - timedelta(hours=1))).dag_id
    second = (await queue.trigger(sla_start, logical_at=now)).dag_id
    assert (await _run(database, second))["started_at"] is None
    await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=now + timedelta(minutes=11)
    )
    # The first run started at once and is late; the second, still queued
    # behind max_active_runs, is re-armed rather than judged.
    misses = await AdminAPI(database).list_sla_misses("tpol.sla_start")
    assert [m.dag_id for m in misses] == [first]
    assert [
        (row["seq"], row["state"])
        for row in await _deadlines(database, "jobs.sla", "jobs.dag_run", second)
    ] == [(0, "fired"), (1, "queued")]


async def test_a_backfills_run_is_not_judged(database, unique_queue):
    await _declared(database, unique_queue, sla)
    created = await create_dag_run(
        JobClient(database),
        "tpol.sla",
        logical_at=utc_now() - timedelta(days=30),
        interval_start=utc_now() - timedelta(days=31),
        interval_end=utc_now() - timedelta(days=30),
        params=None,
        trigger=DagRunTrigger.BACKFILL,
    )
    assert await _deadlines(database, "jobs.sla", "jobs.dag_run", created.dag_id) == []


# =============================================================================
# Run timeouts
# =============================================================================


async def test_a_run_past_its_timeout_fails_once_with_its_live_jobs_cancelled(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, timeout)
    dag_id = (await queue.trigger(timeout)).dag_id
    jobs = await _jobs(database, dag_id)
    await database.execute(
        "UPDATE jorb SET state = 'running', started_at = now() WHERE id = $1",
        jobs["running"]["id"],
    )
    # Not due yet: nothing happens.
    await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(seconds=30)
    )
    assert (await _run(database, dag_id))["timed_out_at"] is None
    report = await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(minutes=5)
    )
    assert report.fired == 1
    run = await _run(database, dag_id)
    assert run["state"] == DagRunState.FAILED
    assert run["timed_out_at"] is not None
    after = await _jobs(database, dag_id)
    assert after["root"]["state"] == "cancelled"
    assert "passed its run timeout of 60 seconds" in after["root"]["error_message"]
    assert after["after"]["state"] == "cancelled"
    assert (after["running"]["state"], after["running"]["cancel_requested"]) == (
        "running",
        True,
    )
    [called] = await _callbacks(database, "tpol_outcome", dag_id)
    assert called["kwargs"]["outcome"] == "failed"
    # Once: its deadline fired, and the run's gate releases nothing more.
    assert (
        await run_due(
            runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(hours=1)
        )
    ).handled == 0
    await _end(database, after["running"]["id"], "cancelled")
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED
    assert len(await _callbacks(database, "tpol_outcome", dag_id)) == 1


async def test_a_run_that_finished_first_keeps_its_timeout(database, unique_queue):
    queue = await _declared(database, unique_queue, timeout)
    dag_id = (await queue.trigger(timeout)).dag_id
    for row in (await _jobs(database, dag_id)).values():
        await _end(database, row["id"], "finished")
    assert (await _run(database, dag_id))["state"] == DagRunState.FINISHED
    await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(minutes=5)
    )
    run = await _run(database, dag_id)
    assert (run["state"], run["timed_out_at"]) == (DagRunState.FINISHED, None)


async def test_a_hung_job_on_a_live_worker_is_cancelled_by_its_runs_timeout(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, hung)
    await live_worker()
    dag_id = (await queue.trigger(hung)).dag_id
    hang = (await _jobs(database, dag_id))["hang"]
    await wait_for_job_state(
        database, hang["id"], ("running",), timeout=RUN_TIMEOUT_SECONDS
    )
    await run_due(
        runner=pjdb.DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(seconds=5)
    )
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED
    await wait_for_job_state(
        database, hang["id"], ("cancelled",), timeout=RUN_TIMEOUT_SECONDS
    )


async def test_the_doctor_names_an_engine_deadline_nothing_fires(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, timeout)
    dag_id = (await queue.trigger(timeout)).dag_id
    await database.execute(
        "UPDATE hyper_deadlines SET due_at = now() - interval '1 hour' "
        "WHERE subject_type = 'jobs.dag_run' AND subject_id = $1",
        dag_id,
    )
    findings = doctor_findings((await run_doctor(database_url)).stdout)
    assert findings["run_deadlines"].status == "WARN"
    assert (
        "1 SLA / run-timeout / freshness deadline(s) overdue"
        in findings["run_deadlines"].message
    )
    await run_due(runner=pjdb.DEADLINE_RUNNER, db=database)
    findings = doctor_findings((await run_doctor(database_url)).stdout)
    assert findings["run_deadlines"].status == "PASS"


async def test_the_api_lists_sla_misses_for_a_viewer(front: FrontHarness, unique_queue):
    queue = await _declared(front.database, unique_queue, sla)
    dag_id = (
        await queue.trigger(sla, logical_at=utc_now() - timedelta(hours=2))
    ).dag_id
    await run_due(runner=pjdb.DEADLINE_RUNNER, db=front.database)
    viewer = await front.client(Role.VIEWER)
    listed = viewer.get("/api/sla-misses?name=tpol.sla")
    assert listed.status == 200, listed.text()
    assert {(m["dag_id"], m["node"], m["open"]) for m in listed.json()} == {
        (dag_id, None, True),
        (dag_id, "first", True),
    }
    assert viewer.get("/api/sla-misses?name=tpol.elsewhere").json() == []
