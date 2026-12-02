"""The inline runner (``hyperdjango.jobs.testing``): real statements, the test's loop.

- ``run_inline``: one job enqueued, claimed by ``jorb_claim``, run by the
  worker's own execution and recorded by its outcome write, on the calling
  loop with no worker thread and no registration; its result, or the error
  ``wait_for_result`` raises; a retry's backoff is not waited out; a job
  that waits on something outside it stalls by name instead of hanging;
- ``run_dag_inline``: a declared DAG's run driven to its outcome -- a branch
  runs one side and skips the other, a mapped node fans out and collects in
  order, a trigger rule runs a join after a skip, a short-circuit skips
  everything after it, a child run is started and mirrored, the run's
  on_finished job runs once; a failed node fails the run and parks what is
  behind it; params the DAG refuses are refused;
- ``materialize_inline``: the assets and their upstreams synced, one run per
  partition, each materialization recorded by the statement finishing its
  job, resources handed in;
- ``drive_inline``: a run the test did not start (a backfill's top-ups) driven
  to its outcome by its id; an id no run holds refused by name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.database import Database
from hyperdjango.jobs import (
    AssetContext,
    Branch,
    DagParamsInvalid,
    DagRunState,
    DailyPartitions,
    Job,
    JobFailedError,
    MaterializeResult,
    Sensor,
    asset,
    dag,
    job,
    require_run,
)
from hyperdjango.jobs.asset_store import sync_assets
from hyperdjango.jobs.backfills import create_asset_backfill, top_up_backfill
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.testing import (
    InlineRunStalled,
    drive_inline,
    materialize_inline,
    run_dag_inline,
    run_inline,
)
from hyperdjango.validation.core import BaseModel

#: How often each task body ran, by job: what the inline runner ran.
RAN: dict[str, int] = {}


def _ran(name: str) -> None:
    RAN[name] = RAN.get(name, 0) + 1


@job(name="ti_add")
async def add(a: int, b: int) -> int:
    _ran("ti_add")
    return a + b


@job(name="ti_flaky")
class Flaky(Job):
    async def task(self, fail_times: int) -> str:
        attempt = self.job["attempts"]
        if attempt <= fail_times:
            raise RuntimeError(f"attempt {attempt} fails")
        return f"ok on attempt {attempt}"


@job(name="ti_int_keys")
async def int_keys() -> dict[int, str]:
    RAN["ti_int_keys"] = RAN.get("ti_int_keys", 0) + 1
    return {1: "a"}


@job(name="ti_step_instant")
class StepInstant(Job):
    """A durable step whose output (a datetime) has no JSON form."""

    async def task(self) -> str:
        RAN["ti_step_instant"] = RAN.get("ti_step_instant", 0) + 1
        await self.step("when", _instant)
        return "unreachable"


async def _instant() -> datetime:
    return datetime(2026, 11, 1, tzinfo=UTC)


@job(name="ti_never")
class Never(Sensor):
    poke_interval_seconds = 60
    timeout_seconds = 3600

    async def poke(self) -> bool:
        return False


class Params(BaseModel):
    full: bool = False


@job(name="ti_extract")
async def extract() -> list[int]:
    return [3, 1, 2]


@job(name="ti_double")
async def double(x: int) -> int:
    return 2 * x


@job(name="ti_choose")
async def choose() -> Branch:
    params = require_run().params_as(Params)  # the run's params, typed
    return Branch("ti_full" if params.full else "ti_delta")


@job(name="ti_report")
async def report(kind: str, doubled: list[int]) -> str:
    return f"{kind}: {sum(doubled)}"


@job(name="ti_gate")
async def gate() -> bool:
    return False


@job(name="ti_after_gate")
async def after_gate() -> str:
    return "never"


@job(name="ti_join")
async def join() -> str:
    return f"joined {sorted(require_run().upstream)}"


@job(name="ti_done")
async def done(dag_run_id: int, dag: str, outcome: str) -> str:
    _ran("ti_done")
    return outcome


@dag(name="ti.child")
def child_dag() -> None:
    add.node(a=20, b=22)


@dag(name="ti.flow", params=Params, on_finished=done)
def flow() -> None:
    doubled = double.expand(x=extract.node())
    full = report.node(node_name="ti_full", kind="full", doubled=doubled)
    delta = report.node(node_name="ti_delta", kind="delta", doubled=doubled)
    doubled >> choose.node() >> [full, delta]
    [full, delta] >> join.node(trigger_rule="none_failed_min_one_finished")
    gate.node(short_circuit=True) >> after_gate.node()
    child_dag.node(node_name="ti_child")


@job(name="ti_boom")
async def boom() -> None:
    raise RuntimeError("boom")


@dag(name="ti.failing")
def failing() -> None:
    boom.node(max_attempts=2) >> add.node(a=1, b=1)


@dataclass
class Ledger:
    """The resource the materializer writes to."""

    days: list[str] = field(default_factory=list)


@asset(key="ti_orders", partitions=DailyPartitions(date(2026, 11, 1)))
async def ti_orders(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(metadata={"rows": 3}, data_version=ctx.asset_partition)


@asset(
    key="ti_totals", deps=["ti_orders"], partitions=DailyPartitions(date(2026, 11, 1))
)
class Totals(Job):
    async def task(self, ledger: Ledger) -> MaterializeResult:
        ledger.days.append(str(self.require_asset().asset_partition))
        return MaterializeResult(metadata={"days": len(ledger.days)})


async def test_run_inline_runs_one_real_cycle_on_this_loop(database: Database):
    RAN.pop("ti_add", None)
    assert await run_inline(add, using=database, a=2, b=3) == 5
    row = await database.query_one(
        "SELECT state, attempts, worker_id, queue, kwargs FROM jorb"
    )
    # claimed (attempts 1) and finished by the engine's statements, by no
    # registered worker, on a queue of its own
    assert row["state"] == "finished" and row["attempts"] == 1
    assert row["worker_id"] is None and row["queue"].startswith("inline.")
    assert row["kwargs"] == {"a": 2, "b": 3}
    assert RAN["ti_add"] == 1
    assert await database.query_val("SELECT count(*) FROM jorb_worker") == 0


async def test_failures_raise_as_wait_for_result_does_and_retries_are_not_waited(
    database: Database,
):
    with pytest.raises(JobFailedError, match="attempt 1 fails"):
        await run_inline(Flaky, using=database, fail_times=1)
    # three attempts with backoff between them, run back to back
    assert (
        await run_inline(Flaky, using=database, max_attempts=3, fail_times=2)
        == "ok on attempt 3"
    )


async def test_a_result_that_cannot_be_stored_is_dead_lettered_once(
    database: Database,
):
    """A result with an int key has no JSON form: the job succeeded and its
    result cannot be stored, so it is dead-lettered on its first attempt and
    the task is not run again (the bind writer's refusal was a TypeError for
    a key, which took the retry path)."""
    RAN.pop("ti_int_keys", None)
    with pytest.raises(JobFailedError, match="must be str"):
        await run_inline(int_keys, using=database, max_attempts=3)
    row = await database.query_one(
        "SELECT state, attempts FROM jorb WHERE job_name = 'ti_int_keys'"
    )
    assert row["state"] == "dead_lettered" and row["attempts"] == 1, dict(row)
    assert RAN["ti_int_keys"] == 1


async def test_a_step_output_that_cannot_be_stored_is_dead_lettered_once(
    database: Database,
):
    """A durable step's output is a stored output like a job's result: one
    with no JSON form is ResultRefused, naming the step, and the job is
    dead-lettered on its first attempt. It used to be a plain ValueError
    inside the task, which took the retry path and re-ran the step's side
    effects up to max_attempts times."""
    RAN.pop("ti_step_instant", None)
    with pytest.raises(JobFailedError, match="step 'when'"):
        await run_inline(StepInstant, using=database, max_attempts=3)
    row = await database.query_one(
        "SELECT state, attempts FROM jorb WHERE job_name = 'ti_step_instant'"
    )
    assert row["state"] == "dead_lettered" and row["attempts"] == 1, dict(row)
    assert RAN["ti_step_instant"] == 1


async def test_a_job_waiting_outside_the_run_stalls_by_name(database: Database):
    with pytest.raises(InlineRunStalled, match="ti_never") as stalled:
        await run_inline(Never, using=database)
    assert "sensor" in str(stalled.value)


async def test_run_dag_inline_drives_every_control_flow_to_the_outcome(
    database: Database,
):
    RAN.pop("ti_done", None)
    run = await run_dag_inline(
        flow,
        params={"full": True},
        logical_at=datetime(2026, 11, 1, 2, tzinfo=UTC),
        using=database,
    )
    assert run.state is DagRunState.FINISHED
    assert run.result("ti_double") == [6, 2, 4]  # mapped, in the list's order
    assert run.result("ti_full") == "full: 12"
    assert run.node_states["ti_delta"] == "skipped"  # the branch's other side
    assert run.result("ti_join") == "joined ['ti_full']"  # its trigger rule
    assert run.node_states["ti_after_gate"] == "skipped"  # the short-circuit
    child = await database.query_one(
        "SELECT id, state FROM jorb_dag WHERE parent_dag_id = $1", run.dag_id
    )
    # the child-run node mirrors its child run, which ran to its end inline
    assert run.result("ti_child") == {"state": "finished", "dag_run_id": child["id"]}
    assert child["state"] == "finished"
    assert (
        await database.query_val(
            "SELECT result FROM jorb WHERE dag_id = $1 AND dag_node = 'ti_add'",
            child["id"],
        )
        == 42
    )
    assert RAN["ti_done"] == 1  # on_finished, once
    with pytest.raises(KeyError, match="skipped"):
        run.result("ti_delta")


async def test_a_failing_node_fails_the_run_and_bad_params_are_refused(
    database: Database,
):
    run = await run_dag_inline(failing, using=database)
    assert run.state is DagRunState.FAILED
    assert run.node_states == {"ti_boom": "dead_lettered", "ti_add": "waiting"}
    assert (
        await database.query_val("SELECT attempts FROM jorb WHERE dag_node = 'ti_boom'")
        == 2
    )
    with pytest.raises(DagParamsInvalid, match="full"):
        await run_dag_inline(flow, params={"full": "yes"}, using=database)


async def test_materialize_inline_runs_one_run_per_partition_with_resources(
    database: Database,
):
    ledger = Ledger()
    runs = await materialize_inline(
        ["ti_orders", "ti_totals"],
        partitions=["2026-11-01", "2026-11-02"],
        resources={Ledger: ledger},
        using=database,
    )
    assert [r.state for r in runs] == [DagRunState.FINISHED, DagRunState.FINISHED]
    assert ledger.days == ["2026-11-01", "2026-11-02"]
    events = await database.query(
        "SELECT asset_key, asset_partition, metadata, data_version "
        "FROM jorb_asset_event ORDER BY id"
    )
    assert [(e["asset_key"], e["asset_partition"]) for e in events] == [
        ("ti_orders", "2026-11-01"),
        ("ti_totals", "2026-11-01"),
        ("ti_orders", "2026-11-02"),
        ("ti_totals", "2026-11-02"),
    ]
    assert events[0]["data_version"] == "2026-11-01"
    assert events[3]["metadata"] == {"days": 2}


async def test_drive_inline_drives_runs_the_test_did_not_start(database: Database):
    """A backfill's runs are created by its top-ups, not by the test: each is
    driven to its outcome by its id, and the next top-up makes the next one."""
    await sync_assets(database, [ti_orders], [], queue="default")
    client = JobClient(database)
    backfill_id = await create_asset_backfill(
        client,
        ["ti_orders"],
        max_active_runs=1,
        created_by=SYSTEM_ACTOR,
        partitions=["2026-11-01", "2026-11-02"],
    )
    driven: list[str | None] = []
    for _ in range(2):
        dag_id = await database.query_val(
            "SELECT id FROM jorb_dag WHERE backfill_id = $1 AND state = 'running'",
            backfill_id,
        )
        run = await drive_inline(dag_id, using=database)
        assert run.state is DagRunState.FINISHED
        driven.append(
            await database.query_val(
                "SELECT asset_partition FROM jorb_dag WHERE id = $1", run.dag_id
            )
        )
        await top_up_backfill(client, backfill_id)
    assert driven == ["2026-11-01", "2026-11-02"]
    assert (
        await database.query_val(
            "SELECT state FROM jorb_backfill WHERE id = $1", backfill_id
        )
        == "finished"
    )


async def test_drive_inline_refuses_a_run_that_does_not_exist(database: Database):
    with pytest.raises(LookupError, match="no DAG run 987654"):
        await drive_inline(987654, using=database)
