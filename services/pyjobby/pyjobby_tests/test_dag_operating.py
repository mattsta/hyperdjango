"""Operating DAG runs by hand: clear, rerun, mark, cancel.

- clear: a mid-graph node and everything after it run again on a live worker
  while the finished upstream is untouched; ``downstream=False`` clears only
  the node; ``only_failed`` keeps the dead-lettered and cancelled ones; a
  node a worker holds is refused by name, and ``cancel_running`` asks it to
  stop and clears it (its execution fenced out); an unknown node is refused
  and nothing changes;
- a cleared node's attempt is gone (result, errors, branch) and its history
  is kept, the operator recorded as the actor with the reason; its next
  attempt is numbered after its last;
- rerun: a finished run runs again in place (same id, back through
  admission) and finishes again; under ``max_active_runs=1`` a rerun waits
  behind the running run; ``only_failed`` reruns the failed nodes and what
  was parked behind them;
- mapping: clearing a mapped node discards its children and the gate expands
  it again from its upstream's list; child runs: a cleared child-run node
  waits on its own upstreams, and its next attempt reruns its child run in
  place;
- a timed-out run cleared runs again, timed out no longer, its run timeout
  armed again (a new deadline);
- mark: a dead-lettered node marked finished releases its all_finished
  downstream and the run settles; skipped propagates by trigger rule; marks a
  worker's job, the state it is in, a node with a child run going and a
  result with any outcome but finished are refused; a waitfor dependent of a
  marked non-DAG job is woken;
- cancel: every live job of a run and of its child runs is cancelled;
- every statement the verbs write realises only declared transitions, and the
  CLI verbs do what the API does.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.audit import CLI_ACTOR, Actor, ActorVia
from hyperdjango.clock import utc_now
from hyperdjango.database import jsonb_param
from hyperdjango.deadlines import run_due
from hyperdjango.jobs import DagRunState, Job, dag, job
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.db import DEADLINE_RUNNER
from hyperdjango.jobs.lifecycle import (
    JOB_STATES,
    MARK_SOURCE_STATES,
    MARK_SOURCE_STATES_SQL,
    MARKABLE_STATES,
    is_legal,
)
from hyperdjango.jobs.operating import (
    CLEAR_NODES_SQL,
    MARK_SQL,
    DagRunNotFound,
    JobNotFound,
    OperatingRefused,
    cancel_dag_run,
    clear_dag_run,
    mark_dag_node,
    mark_job,
    markable_state,
    rerun_dag_run,
)
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.run_policies import RUN_SUBJECT, RUN_TIMEOUT_KIND

from pyjobby_tests.test_lifecycle import transition_in
from pyjobby_tests.utils.cli import run_cli

#: How long a run may take on the test's worker before the test calls it stuck.
RUN_TIMEOUT_SECONDS = 30.0
#: A queue no worker serves: a node on it stays queued until a test moves it.
NOBODY = "tops_nobody"
ACTOR = Actor(id=4242, via=ActorVia.SESSION)

# =============================================================================
# The jobs and DAGs
# =============================================================================


@job(name="tops_step")
class Step(Job):
    async def task(self, label: str = "") -> str:
        return label


@job(name="tops_numbers")
async def numbers(n: int = 3) -> list:
    return list(range(1, n + 1))


@job(name="tops_double")
async def double(value: int) -> int:
    return value * 2


@job(name="tops_total")
async def total(values: list[int]) -> int:
    return sum(values)


@dag(name="tops.chain")
def chain() -> None:
    a = Step.node(node_name="a", label="a")
    b = Step.node(node_name="b", label="b")
    c = Step.node(node_name="c", label="c")
    a >> b >> c


@dag(name="tops.parked", run_timeout_seconds=60)
def parked() -> None:
    a = Step.node(node_name="a", queue=NOBODY)
    b = Step.node(node_name="b", queue=NOBODY)
    c = Step.node(node_name="c", queue=NOBODY, trigger_rule="all_done")
    a >> b >> c


@dag(name="tops.pair", max_active_runs=1)
def pair() -> None:
    [
        Step.node(node_name="x", queue=NOBODY),
        Step.node(node_name="y", queue=NOBODY),
    ] >> (Step.node(node_name="z", queue=NOBODY, trigger_rule="all_done"))


@dag(name="tops.single", max_active_runs=1)
def single() -> None:
    Step.node(node_name="only", label="only")


@dag(name="tops.map")
def mapped() -> None:
    total.node(values=double.expand(value=numbers.node()))


@dag(name="tops.child")
def child() -> None:
    Step.node(node_name="inner", label="inner")


@dag(name="tops.parent")
def parent() -> None:
    first = Step.node(node_name="first", label="first")
    first >> child.node() >> Step.node(node_name="after", label="after")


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
    rows = await database.query(
        "SELECT * FROM jorb WHERE dag_id = $1 ORDER BY id", dag_id
    )
    return {
        (
            row["dag_node"]
            if row["map_index"] is None
            else f"{row['dag_node']}[{row['map_index']}]"
        ): row
        for row in rows
    }


async def _states(database, dag_id: int) -> dict[str, str]:
    return {node: row["state"] for node, row in (await _jobs(database, dag_id)).items()}


async def _end(database, job_id: int, state: str, result: object = None) -> None:
    await database.execute(
        "UPDATE jorb SET state = $2, result = $3::jsonb, started_at = now(), "
        "finished_at = now() WHERE id = $1",
        job_id,
        state,
        jsonb_param(result),
    )


async def _run(database, dag_id: int) -> dict:
    return await database.query_one("SELECT * FROM jorb_dag WHERE id = $1", dag_id)


async def _history(database, job_id: int) -> list[dict]:
    return await database.query(
        "SELECT event, actor_id, actor_via, detail FROM jorb_history WHERE job_id = $1 ORDER BY id",
        job_id,
    )


def _at(hours: int) -> datetime:
    return datetime(2026, 11, 1, tzinfo=UTC) + timedelta(hours=hours)


# =============================================================================
# Clear
# =============================================================================


async def test_clearing_a_mid_graph_node_reruns_it_and_everything_after(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, chain)
    await live_worker()
    dag_id = (await queue.trigger(chain)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    before = await _jobs(database, dag_id)

    outcome = await clear_dag_run(
        database, dag_id, nodes=["b"], actor=ACTOR, reason="bad input"
    )
    assert set(outcome.nodes) == {"b", "c"}
    assert outcome.run_state is DagRunState.RUNNING
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)

    after = await _jobs(database, dag_id)
    assert {n: r["state"] for n, r in after.items()} == {
        "a": "finished",
        "b": "finished",
        "c": "finished",
    }
    # a was untouched; b and c ran a second attempt, numbered after the first
    assert after["a"]["attempts"] == 1
    assert after["a"]["run_epoch"] == before["a"]["run_epoch"]
    assert (after["b"]["attempts"], after["c"]["attempts"]) == (2, 2)
    # history kept: the first attempt's rows, then the operator's clear
    history = await _history(database, after["b"]["id"])
    events = [row["event"] for row in history]
    assert events[:5] == ["enqueued", "queued", "claimed", "running", "finished"]
    cleared = history[5]
    assert (cleared["event"], cleared["actor_id"], cleared["actor_via"]) == (
        "waiting",
        ACTOR.id,
        ACTOR.via,
    )
    assert cleared["detail"]["reason"] == "bad input"
    # the gate's release that followed is the engine's, not the operator's
    assert history[6]["event"] == "queued" and history[6]["actor_via"] is None


async def test_without_downstream_only_the_node_is_cleared(database, unique_queue):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    for node in ("a", "b", "c"):
        await _end(database, jobs[node]["id"], "finished", node)
    assert (await _run(database, dag_id))["state"] == DagRunState.FINISHED

    outcome = await clear_dag_run(
        database, dag_id, nodes=["b"], downstream=False, actor=ACTOR
    )
    assert outcome.nodes == ("b",)
    states = await _states(database, dag_id)
    # b's upstream finished: the gate released it at once; c stays finished
    assert states == {"a": "finished", "b": "queued", "c": "finished"}
    b = (await _jobs(database, dag_id))["b"]
    assert (b["result"], b["finished_at"], b["started_at"]) == (None, None, None)
    assert (await _run(database, dag_id))["state"] == DagRunState.RUNNING


async def test_only_failed_clears_the_dead_letters_and_their_parked_downstream_follows(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "finished")
    await _end(database, jobs["b"]["id"], "dead_lettered")
    # c is all_done: it ran after b's dead letter
    await _end(database, jobs["c"]["id"], "finished")
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED

    outcome = await rerun_dag_run(database, dag_id, only_failed=True, actor=ACTOR)
    assert outcome.nodes == ("b",)
    assert await _states(database, dag_id) == {
        "a": "finished",
        "b": "queued",
        "c": "finished",
    }
    assert (await _run(database, dag_id))["state"] == DagRunState.RUNNING


async def test_a_failed_run_with_a_failure_left_keeps_its_outcome_and_runs_the_node(
    database, unique_queue
):
    """Clearing one of two failures: the run stays failed (its other dead
    letter stands, and it holds no admission slot it never asked for) while
    its gate releases the cleared node, as for a retried job."""
    queue = await _declared(database, unique_queue, pair)
    dag_id = (await queue.trigger(pair)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["x"]["id"], "dead_lettered")
    await _end(database, jobs["y"]["id"], "dead_lettered")
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED

    outcome = await clear_dag_run(
        database, dag_id, nodes=["x"], downstream=False, actor=ACTOR
    )
    assert outcome.run_state is DagRunState.FAILED
    states = await _states(database, dag_id)
    assert (states["x"], states["y"]) == ("queued", "dead_lettered")
    await clear_dag_run(database, dag_id, nodes=["y"], downstream=False, actor=ACTOR)
    # no failure left: the run runs again (admitted under max_active_runs=1)
    assert (await _run(database, dag_id))["state"] == DagRunState.RUNNING


async def test_a_node_a_worker_holds_is_refused_unless_cancel_running(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await database.execute(
        "UPDATE jorb SET state = 'running', started_at = now() WHERE id = $1",
        jobs["a"]["id"],
    )
    with pytest.raises(OperatingRefused, match=r"a worker holds a \(running\)"):
        await clear_dag_run(database, dag_id, nodes=["a"], actor=ACTOR)
    assert (await _jobs(database, dag_id))["a"]["state"] == "running"

    outcome = await clear_dag_run(
        database, dag_id, nodes=["a"], cancel_running=True, actor=ACTOR
    )
    assert outcome.cancelled_running == (jobs["a"]["id"],)
    a = (await _jobs(database, dag_id))["a"]
    # back through the gate (a root: released at once), its execution fenced
    assert a["state"] == "queued"
    assert a["run_epoch"] > jobs["a"]["run_epoch"]
    assert a["cancel_requested"] is False


async def test_an_unknown_node_or_run_is_refused_and_nothing_changes(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    before = await _states(database, dag_id)
    with pytest.raises(OperatingRefused, match="no node named 'nope'"):
        await clear_dag_run(database, dag_id, nodes=["a", "nope"], actor=ACTOR)
    with pytest.raises(DagRunNotFound):
        await clear_dag_run(database, 0, nodes=["a"], actor=ACTOR)
    assert await _states(database, dag_id) == before


async def test_a_clear_wipes_checkpoints_unless_it_resumes(database, unique_queue):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    for node in ("a", "b"):
        await database.execute(
            "INSERT INTO jorb_step (job_id, step_seq, name, output, run_epoch) "
            "VALUES ($1, 1, 'fetch', '1'::jsonb, 1)",
            jobs[node]["id"],
        )
        await _end(database, jobs[node]["id"], "finished")
    await clear_dag_run(
        database, dag_id, nodes=["a"], downstream=False, fresh=False, actor=ACTOR
    )
    await clear_dag_run(database, dag_id, nodes=["b"], downstream=False, actor=ACTOR)
    steps = {
        node: await database.query_val(
            "SELECT count(*) FROM jorb_step WHERE job_id = $1", jobs[node]["id"]
        )
        for node in ("a", "b")
    }
    assert steps == {"a": 1, "b": 0}


# =============================================================================
# Rerun
# =============================================================================


async def test_a_finished_run_reruns_in_place_and_finishes_again(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, chain)
    await live_worker()
    dag_id = (await queue.trigger(chain)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    first = await _run(database, dag_id)

    outcome = await rerun_dag_run(database, dag_id, actor=ACTOR)
    assert set(outcome.nodes) == {"a", "b", "c"}
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    again = await _run(database, dag_id)
    assert again["state"] == DagRunState.FINISHED
    assert again["started_at"] > first["started_at"]
    assert again["finished_at"] > first["finished_at"]
    assert {r["attempts"] for r in (await _jobs(database, dag_id)).values()} == {2}
    assert await database.query_val("SELECT count(*) FROM jorb_dag") == 1


async def test_a_rerun_waits_behind_max_active_runs(database, unique_queue):
    queue = await _declared(database, unique_queue, single)
    older = (await queue.trigger(single, logical_at=_at(1))).dag_id
    newer = (await queue.trigger(single, logical_at=_at(2))).dag_id
    assert (await _run(database, newer))["state"] == DagRunState.QUEUED
    await _end(database, (await _jobs(database, older))["only"]["id"], "finished")
    # the older run finished; the newer was admitted and is running
    assert (await _run(database, newer))["state"] == DagRunState.RUNNING

    outcome = await rerun_dag_run(database, older, actor=ACTOR)
    assert outcome.run_state is DagRunState.QUEUED
    assert (await _states(database, older)) == {"only": "waiting"}
    await _end(database, (await _jobs(database, newer))["only"]["id"], "finished")
    assert (await _run(database, older))["state"] == DagRunState.RUNNING
    assert (await _states(database, older)) == {"only": "queued"}


async def test_a_timed_out_run_reruns_with_its_timeout_armed_again(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await database.execute(
        "UPDATE jorb SET state = 'running', started_at = now() WHERE id = $1",
        jobs["a"]["id"],
    )
    await run_due(
        runner=DEADLINE_RUNNER, db=database, at=utc_now() + timedelta(minutes=5)
    )
    timed_out = await _run(database, dag_id)
    assert timed_out["state"] == DagRunState.FAILED
    assert timed_out["timed_out_at"] is not None
    await _end(database, jobs["a"]["id"], "cancelled")

    await rerun_dag_run(database, dag_id, actor=ACTOR)
    run = await _run(database, dag_id)
    assert (run["state"], run["timed_out_at"]) == (DagRunState.RUNNING, None)
    assert (await _states(database, dag_id))["a"] == "queued"
    deadlines = await database.query(
        "SELECT seq, state FROM hyper_deadlines WHERE kind = $1 AND subject_type = $2 "
        "AND subject_id = $3 ORDER BY seq",
        RUN_TIMEOUT_KIND,
        RUN_SUBJECT,
        dag_id,
    )
    assert [(d["seq"], d["state"]) for d in deadlines] == [
        (0, "fired"),
        (1, "queued"),
    ]


# =============================================================================
# Mapping and child runs
# =============================================================================


async def test_clearing_a_mapped_node_discards_its_children_and_expands_it_again(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, mapped)
    await live_worker()
    dag_id = (await queue.trigger(mapped)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    before = await _jobs(database, dag_id)
    old_children = {before[f"tops_double[{i}]"]["id"] for i in range(3)}

    outcome = await clear_dag_run(database, dag_id, nodes=["tops_numbers"], actor=ACTOR)
    assert outcome.discarded_children == 3
    assert set(outcome.nodes) == {"tops_numbers", "tops_double", "tops_total"}
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    after = await _jobs(database, dag_id)
    new_children = {after[f"tops_double[{i}]"]["id"] for i in range(3)}
    assert not old_children & new_children
    assert after["tops_double"]["map_count"] == 3
    assert after["tops_total"]["result"] == 12


async def test_a_cleared_child_run_node_reruns_its_child_run_in_place(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, child, parent)
    await live_worker()
    dag_id = (await queue.trigger(parent, logical_at=_at(3))).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    node = (await _jobs(database, dag_id))["tops.child"]
    child_id = await database.query_val(
        "SELECT id FROM jorb_dag WHERE parent_job_id = $1", node["id"]
    )

    await clear_dag_run(database, dag_id, nodes=["tops.child"], actor=ACTOR)
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    # the same child run, run again: its job ran a second attempt
    assert (
        await database.query_val(
            "SELECT id FROM jorb_dag WHERE parent_job_id = $1", node["id"]
        )
        == child_id
    )
    inner = (await _jobs(database, child_id))["inner"]
    assert (inner["state"], inner["attempts"]) == ("finished", 2)
    reran = [
        row
        for row in await _history(database, inner["id"])
        if row["detail"].get("reason")
    ]
    assert reran[0]["detail"]["reason"] == f"rerun by its parent node, job {node['id']}"
    after = await _jobs(database, dag_id)
    assert (after["tops.child"]["state"], after["after"]["attempts"]) == ("finished", 2)


# =============================================================================
# Mark
# =============================================================================


async def test_a_dead_letter_marked_finished_releases_its_downstream(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "dead_lettered")
    blocked = (await _jobs(database, dag_id))["b"]
    assert (blocked["state"], blocked["upstream_failed"]) == ("waiting", True)
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED

    outcome = await mark_dag_node(
        database,
        dag_id,
        "a",
        "finished",
        result={"rows": 10},
        actor=ACTOR,
        reason="loaded by hand",
    )
    assert (outcome.previous.value, outcome.state.value) == (
        "dead_lettered",
        "finished",
    )
    assert outcome.run_state is DagRunState.RUNNING
    after = await _jobs(database, dag_id)
    assert after["a"]["result"] == {"rows": 10}
    assert (after["b"]["state"], after["b"]["upstream_failed"]) == ("queued", False)
    marked = (await _history(database, jobs["a"]["id"]))[-1]
    assert (marked["event"], marked["actor_id"], marked["actor_via"]) == (
        "finished",
        ACTOR.id,
        ACTOR.via,
    )
    assert marked["detail"]["reason"] == "loaded by hand"


async def test_a_node_marked_skipped_skips_its_all_finished_downstream(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await mark_job(database, jobs["a"]["id"], "skipped", actor=ACTOR)
    # b (all_finished) is skipped by a's skip; c (all_done) runs
    assert await _states(database, dag_id) == {
        "a": "skipped",
        "b": "skipped",
        "c": "queued",
    }
    await mark_job(
        database, jobs["c"]["id"], "dead_lettered", actor=ACTOR, reason="by hand"
    )
    c = (await _jobs(database, dag_id))["c"]
    assert c["error_message"] == "marked dead_lettered by session:4242: by hand"
    assert (await _run(database, dag_id))["state"] == DagRunState.FAILED


async def test_the_marks_that_are_refused(database, unique_queue, job_client):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await database.execute(
        "UPDATE jorb SET state = 'running' WHERE id = $1", jobs["a"]["id"]
    )
    with pytest.raises(OperatingRefused, match="a worker holds it"):
        await mark_job(database, jobs["a"]["id"], "finished", actor=ACTOR)
    with pytest.raises(OperatingRefused, match="already waiting|is marked"):
        await mark_job(database, jobs["b"]["id"], "waiting", actor=ACTOR)
    await _end(database, jobs["c"]["id"], "skipped")
    with pytest.raises(OperatingRefused, match="already skipped"):
        await mark_job(database, jobs["c"]["id"], "skipped", actor=ACTOR)
    with pytest.raises(
        OperatingRefused, match="only given when marking a job finished"
    ):
        await mark_job(database, jobs["b"]["id"], "skipped", result=1, actor=ACTOR)
    with pytest.raises(OperatingRefused, match="no node named 'nope'"):
        await mark_dag_node(database, dag_id, "nope", "finished", actor=ACTOR)
    with pytest.raises(JobNotFound):
        await mark_job(database, 0, "finished", actor=ACTOR)
    assert (await _jobs(database, dag_id))["b"]["state"] == "waiting"


async def test_a_waitfor_dependent_of_a_marked_job_is_woken(
    database, unique_queue, job_client
):
    upstream = await job_client.enqueue("tops_step", queue=NOBODY)
    waiter = await job_client.enqueue(
        "tops_step", queue=unique_queue, waitfor_job=upstream
    )
    await database.execute(
        "UPDATE jorb SET state = 'dead_lettered' WHERE id = $1", upstream
    )
    await mark_job(database, upstream, "finished", actor=ACTOR)
    assert (
        await database.query_val("SELECT state FROM jorb WHERE id = $1", waiter)
        == "queued"
    )


# =============================================================================
# Cancel
# =============================================================================


async def test_cancelling_a_run_cancels_its_live_jobs(database, unique_queue):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "finished")
    outcome = await cancel_dag_run(database, dag_id, actor=ACTOR, reason="wrong day")
    assert outcome.reached == 2
    assert outcome.run_state is DagRunState.CANCELLED
    assert await _states(database, dag_id) == {
        "a": "finished",
        "b": "cancelled",
        "c": "cancelled",
    }
    cancelled = (await _history(database, jobs["b"]["id"]))[-1]
    assert (cancelled["event"], cancelled["actor_id"], cancelled["actor_via"]) == (
        "cancelled",
        ACTOR.id,
        ACTOR.via,
    )
    assert (await cancel_dag_run(database, dag_id, actor=ACTOR)).reached == 0


# =============================================================================
# The statements, and the CLI
# =============================================================================


def test_the_clear_realises_only_declared_transitions():
    """The clear is guarded like every statement that writes a state
    (``hyperdjango.jobs.lifecycle``); a waiting node cleared is written over
    its own state, which is no transition."""
    sources, targets = transition_in(CLEAR_NODES_SQL)
    assert targets == frozenset({"waiting"})
    assert sources == frozenset(JOB_STATES)
    illegal = sorted(
        (source, target)
        for source in sources
        for target in targets
        if source != target and not is_legal(source, target)
    )
    assert not illegal


def test_the_mark_realises_only_declared_transitions():
    """The mark's target is a parameter -- one of MARKABLE_STATES, refused
    otherwise before the statement runs -- and its guard is
    MARK_SOURCE_STATES (never a worker's in-flight states) and never the
    state the job is already in."""
    assert f"AND state IN ({MARK_SOURCE_STATES_SQL})" in MARK_SQL
    assert "AND state <> $2::text" in MARK_SQL
    illegal = sorted(
        (source, target)
        for source in MARK_SOURCE_STATES
        for target in MARKABLE_STATES
        if source != target and not is_legal(source, target)
    )
    assert not illegal
    for state in ("queued", "claimed", "running", "waiting", "cancelled"):
        with pytest.raises(OperatingRefused, match="a job is marked"):
            markable_state(state)


async def test_the_cli_clears_marks_reruns_and_cancels(
    database, database_url, unique_queue
):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "dead_lettered")

    marked = await run_cli(
        "--database", database_url, "dags", "mark", str(dag_id),
        "--node", "a", "--state", "finished", "--result", "[1, 2]",
        "--reason", "done by hand", "--json",
    )  # fmt: skip
    assert marked.exit_code == 0, marked.output
    assert json.loads(marked.stdout)["state"] == "finished"
    assert (await _jobs(database, dag_id))["a"]["result"] == [1, 2]

    history = await run_cli(
        "--database", database_url, "jobs", "history", str(jobs["a"]["id"])
    )
    assert history.exit_code == 0, history.output
    assert "done by hand" in history.stdout
    # The CLI names no account (the host login is not one): its act is the
    # CLI's, and the history's By column says so.
    by_cli = await database.query_one(
        "SELECT actor_id, actor_via FROM jorb_history WHERE job_id = $1 "
        "AND detail->>'reason' = 'done by hand'",
        jobs["a"]["id"],
    )
    assert (by_cli["actor_id"], by_cli["actor_via"]) == (None, "cli")

    cleared = await run_cli(
        "--database",
        database_url,
        "dags",
        "clear",
        str(dag_id),
        "--node",
        "a",
        "--json",
    )
    assert cleared.exit_code == 0, cleared.output
    assert set(json.loads(cleared.stdout)["nodes"]) == {"a", "b", "c"}

    refused = await run_cli("--database", database_url, "dags", "clear", str(dag_id))
    assert refused.exit_code == 2

    unknown = await run_cli(
        "--database", database_url, "dags", "mark", str(dag_id),
        "--node", "nope", "--state", "skipped",
    )  # fmt: skip
    assert unknown.exit_code == 1
    assert "no node named 'nope'" in unknown.output + unknown.stderr

    rerun = await run_cli("--database", database_url, "dags", "rerun", str(dag_id))
    assert rerun.exit_code == 0, rerun.output

    cancelled = await run_cli(
        "--database", database_url, "dags", "cancel", str(dag_id), "--json"
    )
    assert cancelled.exit_code == 0, cancelled.output
    assert json.loads(cancelled.stdout)["state"] == "cancelled"

    job_mark = await run_cli(
        "--database", database_url, "jobs", "mark", str(jobs["b"]["id"]),
        "--state", "finished",
    )  # fmt: skip
    assert job_mark.exit_code == 0, job_mark.output
    assert (await _jobs(database, dag_id))["b"]["state"] == "finished"


async def test_the_admin_api_wraps_the_verbs(database, unique_queue):
    queue = await _declared(database, unique_queue, parked)
    dag_id = (await queue.trigger(parked)).dag_id
    api = AdminAPI(database)
    marked = await api.mark_dag_node(dag_id, "a", "finished", actor=ACTOR)
    assert marked.state.value == "finished" and marked.dag_id == dag_id
    cleared = await api.clear_dag_run(dag_id, nodes=["a"], actor=ACTOR)
    assert cleared.run_state.value == "running" and "a" in cleared.nodes
    cancelled = await api.cancel_dag_run(dag_id, actor=ACTOR)
    assert cancelled.run_state.value == "cancelled"


async def test_a_jobs_history_says_who_cancelled_retried_and_reran_it(
    database, job_client
):
    """A job's cancel, retry and rerun record who acted -- the account (its
    id) and how it acted -- and why, as a run's verbs do; the engine's own
    moves record no one."""
    job_id = await job_client.enqueue("tops_step", queue=NOBODY)
    api = AdminAPI(database)
    cancelled = await api.cancel_job(job_id, actor=ACTOR, reason="wrong input")
    assert cancelled.state.value == "cancelled"
    assert (await api.retry_job(job_id, actor=CLI_ACTOR)).state.value == "queued"
    await api.cancel_job(job_id, actor=ACTOR)
    rerun = await api.rerun_job(job_id, actor=ACTOR, reason="again")
    assert rerun.state.value == "queued"
    history = await _history(database, job_id)
    acts = [
        (row["event"], row["actor_id"], row["actor_via"], row["detail"].get("reason"))
        for row in history
    ]
    assert acts == [
        ("enqueued", None, None, None),
        ("cancelled", ACTOR.id, "session", "wrong input"),
        ("queued", None, "cli", None),
        ("cancelled", ACTOR.id, "session", None),
        ("queued", ACTOR.id, "session", "again"),
    ]
    # The settings are the verb's statements' alone: a later statement in
    # the same session is the engine's again.
    await database.execute("UPDATE jorb SET state = 'cancelled' WHERE id = $1", job_id)
    last = (await _history(database, job_id))[-1]
    assert (last["event"], last["actor_via"]) == ("cancelled", None)
