"""Control and data flow inside a DAG run.

- results wired by node: passing a node as an argument makes the edge and
  binds its result; a fan-in node receives every bound upstream's result with
  exact types (a dict bound to a ``BaseModel`` parameter arrives as the model,
  through the platform's validation engine) and reads its upstreams as
  ``run.upstream``; a value that does not fit its annotation dead-letters the
  node by name; a binding that names no upstream, a caller's dict carrying the
  binding key and an anonymous upstream that keeps no result are refused;
- trigger rules, evaluated once (``jorb_dag_node_verdict``) and acted on by
  the run's gate: every rule over finished, dead-lettered, cancelled, skipped
  and pending upstreams -- ready, skipped, parked ``upstream_failed`` or still
  waiting; a parked node is revived when its upstream is retried; an
  ``all_done`` node after a parked one still runs; skips carry down and a run
  whose jobs all finished or skipped finishes; ``wait_for_result`` on a
  skipped job raises ``JobSkippedError``;
- branch and short-circuit on a live worker: the unchosen path is skipped, a
  none_failed_min_one_finished join after the branch runs, a branch naming a
  node that is not a direct downstream one dead-letters the node, a durable
  decision replays the same branch on a retry, a short-circuit's False skips
  everything after it whatever its rule and its True runs it;
- dynamic mapping: one child per element of an upstream's list in the same
  commit as the upstream's finish, 0 / 1 / N elements, results in list order,
  refused by name above ``JOB_ENGINE_MAX_MAP_LENGTH`` and for a result that is not
  a list;
- child DAG runs: a node starts another declared DAG's run (linked both ways
  as columns), parks on it holding no worker, completes with it, fails with
  it, follows it back when it is revived; the CLI shows both links;
- typed params: a DAG's declared params type refuses a wrong type, a missing
  field and an undeclared key by name at trigger, schedule, backfill and in a
  child node's declaration; valid params are stored exactly as given; the
  CLI prints the schema and refuses a bad trigger.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.database import jsonb_param
from hyperdjango.jobs import (
    Branch,
    DagParamsInvalid,
    DagRunState,
    Job,
    JobSkippedError,
    TriggerRule,
    current_run,
    dag,
    job,
)
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.dags import DAGBuilder, DagSpec, check_trigger_rule
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.testkit import override_setting
from hyperdjango.validation.core import BaseModel

from pyjobby_tests.utils.cli import run_cli

#: How long a run may take on the test's worker before the test calls it stuck.
RUN_TIMEOUT_SECONDS = 30.0

# =============================================================================
# The jobs
# =============================================================================


@job(name="tflow_value")
async def value(v: int = 0) -> int:
    """A root that answers its argument."""
    return v


@job(name="tflow_totals")
async def totals() -> dict:
    return {"count": 3, "label": "orders"}


@job(name="tflow_series")
async def series() -> list:
    return [1, 2, 3]


class Totals(BaseModel):
    count: int
    label: str


@job(name="tflow_report")
async def report(a: Totals, b: list[int]) -> dict:
    """A fan-in node: a is bound to a dict result and arrives as the model."""
    run = current_run()
    return {
        "a_is_model": isinstance(a, Totals),
        "count": a.count,
        "b": b,
        "upstream": dict(run.upstream),
    }


@job(name="tflow_needs_int")
async def needs_int(n: int) -> int:
    return n


@job(name="tflow_text")
async def text() -> str:
    return "not a number"


@job(name="tflow_step")
class Step(Job):
    async def task(self, label: str = "") -> str:
        return label


@job(name="tflow_choose")
async def choose(day: str) -> Branch:
    return Branch("full" if day == "sun" else "delta")


@job(name="tflow_choose_nowhere")
async def choose_nowhere() -> Branch:
    return Branch("nowhere")


#: What the durable chooser's step computed, attempt after attempt: it
#: answers "left" the first time and "right" every time after.
_PICKS: list[str] = []


@job(name="tflow_choose_durably")
class ChooseDurably(Job):
    """Decides in a checkpointed step, then fails its first attempt: the
    retry replays the step's answer instead of computing a new one."""

    async def task(self) -> Branch:
        async def pick() -> str:
            _PICKS.append("picked")
            return "left" if len(_PICKS) == 1 else "right"

        chosen = await self.step("pick", pick)
        if self.job["attempts"] == 1:
            raise RuntimeError("the first attempt fails after deciding")
        return Branch(chosen)


@job(name="tflow_gate")
async def gate(open_: bool) -> bool:
    return open_


@job(name="tflow_numbers")
async def numbers() -> list:
    """The list a mapped node expands over: 1..n, n from the run's params."""
    run = current_run()
    return list(range(1, int(run.params["n"]) + 1))


@job(name="tflow_scaled")
async def scaled(value: int, factor: int) -> int:
    return value * factor


@job(name="tflow_sum")
async def sum_of(values: list[int]) -> dict:
    return {"values": values, "sum": sum(values)}


@job(name="tflow_mapping")
async def mapping() -> dict:
    return {"not": "a list"}


@job(name="tflow_echo")
async def echo() -> dict:
    run = current_run()
    return {
        "dag": run.dag_name,
        "params": dict(run.raw_params),
        "trigger": run.trigger.value,
        "logical_at": run.logical_at.isoformat(),
    }


@job(name="tflow_boom")
async def boom() -> None:
    raise RuntimeError("the child's job always fails")


class ChildParams(BaseModel):
    region: str


class NightlyParams(BaseModel):
    source: str
    days: int = 1


# =============================================================================
# The DAGs
# =============================================================================


@dag(name="tflow.fan_in")
def fan_in() -> None:
    report.node(a=totals.node(), b=series.node())


@dag(name="tflow.wrong_type")
def wrong_type() -> None:
    needs_int.node(n=text.node())


def _rule_dag(rule: TriggerRule):
    @dag(name=f"tflow.rule.{rule.value}")
    def ruled() -> None:
        [Step.node(node_name="a"), Step.node(node_name="b")] >> Step.node(
            node_name="c", trigger_rule=rule
        )

    return ruled


RULE_DAGS = frozendict({rule: _rule_dag(rule) for rule in TriggerRule})


@dag(name="tflow.chain")
def chain() -> None:
    a = Step.node(node_name="a")
    b = Step.node(node_name="b")
    c = Step.node(node_name="c", trigger_rule="all_done")
    a >> b >> c


@dag(name="tflow.branch")
def branch() -> None:
    chooser = choose.node(day="mon")
    full = Step.node(node_name="full", label="full")
    delta = Step.node(node_name="delta", label="delta")
    chooser >> [full, delta]
    [full, delta] >> Step.node(
        node_name="join", label="join", trigger_rule="none_failed_min_one_finished"
    )
    [full, delta] >> Step.node(node_name="strict", label="strict")


@dag(name="tflow.branch_nowhere")
def branch_nowhere() -> None:
    choose_nowhere.node() >> Step.node(node_name="after")


@dag(name="tflow.branch_durable")
def branch_durable() -> None:
    chooser = ChooseDurably.node(max_attempts=2, retry_delay_seconds=0.0)
    chooser >> [Step.node(node_name="left"), Step.node(node_name="right")]


@dag(name="tflow.short_circuit")
def short_circuit() -> None:
    closed = gate.node(node_name="closed", short_circuit=True, open_=False)
    opened = gate.node(node_name="opened", short_circuit=True, open_=True)
    (
        closed
        >> Step.node(node_name="after_closed")
        >> Step.node(node_name="cleanup", trigger_rule="all_done")
    )
    opened >> Step.node(node_name="after_opened")


@dag(name="tflow.map")
def mapped() -> None:
    doubled = scaled.expand(value=numbers.node(), factor=10)
    sum_of.node(values=doubled)


@dag(name="tflow.map_not_a_list")
def map_not_a_list() -> None:
    scaled.expand(value=mapping.node(), factor=1)


@dag(name="tflow.child", params=ChildParams)
def child() -> None:
    echo.node(node_name="inner") >> Step.node(node_name="inner_done")


@dag(name="tflow.parent")
def parent() -> None:
    first = echo.node(node_name="first")
    first >> child.node(params={"region": "eu"}) >> echo.node(node_name="after")


@dag(name="tflow.child_fails")
def child_fails() -> None:
    boom.node(max_attempts=1)


@dag(name="tflow.parent_of_failure")
def parent_of_failure() -> None:
    child_fails.node() >> echo.node(node_name="after")


@dag(name="tflow.typed", params=NightlyParams)
def typed() -> None:
    echo.node()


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
    """The run's jobs by node (a mapped node's children as ``node[i]``)."""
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
    """Put a run's job in ``state`` as a writer would (the trigger settles
    the run in this statement)."""
    await database.execute(
        "UPDATE jorb SET state = $2, result = $3::jsonb, finished_at = now() "
        "WHERE id = $1",
        job_id,
        state,
        jsonb_param(result),
    )


async def _run_state(database, dag_id: int) -> str:
    return await database.query_val("SELECT state FROM jorb_dag WHERE id = $1", dag_id)


_T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _at(hours: int) -> datetime:
    return _T0 + timedelta(hours=hours)


# =============================================================================
# Results by node
# =============================================================================


def test_a_node_argument_is_an_edge_and_a_binding():
    nodes = {node.name: node for node in fan_in.spec.nodes}
    assert dict(nodes["tflow_report"].kwargs) == {
        "a": {"$node": "tflow_totals"},
        "b": {"$node": "tflow_series"},
    }
    assert set(fan_in.spec.edges) == {
        ("tflow_totals", "tflow_report"),
        ("tflow_series", "tflow_report"),
    }


def test_a_callers_dict_carrying_the_binding_key_is_refused():
    with pytest.raises(ValueError, match=r"'\$node' is reserved"):

        @dag(name="tflow.forged")
        def forged() -> None:
            Step.node(label={"$node": "elsewhere"})


def test_a_binding_to_a_node_of_another_dag_is_refused():
    outside: list = []

    @dag(name="tflow.holder")
    def holder() -> None:
        outside.append(Step.node(node_name="held"))

    with pytest.raises(ValueError, match="not in this DAG"):

        @dag(name="tflow.borrower")
        def borrower() -> None:
            needs_int.node(n=outside[0])


def test_a_binding_naming_no_upstream_is_refused_when_the_run_is_built():
    document = fan_in.spec.to_json()
    document["edges"] = [["tflow_totals", "tflow_report"]]
    with pytest.raises(ValueError, match="binds b to node 'tflow_series'"):
        DagSpec.from_json(document)


def test_an_anonymous_upstream_that_keeps_no_result_cannot_be_bound():
    builder = DAGBuilder(name="tflow.anon")
    source = builder.add("tflow_series", name="source", save_result=False)
    builder.add("tflow_sum", {"values": source}, name="total")
    with pytest.raises(ValueError, match="save_result=False"):
        builder.validate()


async def test_a_fan_in_node_receives_every_bound_result_typed(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, fan_in)
    await live_worker()
    dag_id = (await queue.trigger(fan_in)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    result = (await _jobs(database, dag_id))["tflow_report"]["result"]
    assert result == {
        "a_is_model": True,
        "count": 3,
        "b": [1, 2, 3],
        "upstream": {
            "tflow_totals": {"count": 3, "label": "orders"},
            "tflow_series": [1, 2, 3],
        },
    }


async def test_a_bound_result_of_the_wrong_type_dead_letters_the_node_by_name(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, wrong_type)
    await live_worker()
    dag_id = (await queue.trigger(wrong_type)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    node = (await _jobs(database, dag_id))["tflow_needs_int"]
    assert node["state"] == "dead_lettered"
    assert "n is bound to node 'tflow_text'" in node["error_message"]
    assert "Expected int, got str" in node["error_message"]
    assert node["attempts"] == 1


# =============================================================================
# Trigger rules
# =============================================================================

#: (rule, a's outcome, b's outcome, what c becomes). An outcome of None
#: leaves the upstream pending. "blocked" is waiting with upstream_failed.
RULE_CASES = [
    ("all_finished", "finished", "finished", "queued"),
    ("all_finished", "finished", "skipped", "skipped"),
    ("all_finished", "finished", "dead_lettered", "blocked"),
    ("all_finished", "finished", "cancelled", "blocked"),
    ("all_finished", "finished", None, "waiting"),
    ("all_finished", "dead_lettered", "skipped", "skipped"),
    ("all_done", "finished", "dead_lettered", "queued"),
    ("all_done", "skipped", "cancelled", "queued"),
    ("all_done", "finished", None, "waiting"),
    ("all_failed", "dead_lettered", "dead_lettered", "queued"),
    ("all_failed", "dead_lettered", "finished", "skipped"),
    ("all_failed", "dead_lettered", "cancelled", "blocked"),
    ("all_failed", "dead_lettered", None, "waiting"),
    ("one_finished", "finished", None, "queued"),
    ("one_finished", "skipped", "skipped", "skipped"),
    ("one_finished", "dead_lettered", "skipped", "blocked"),
    ("one_finished", "dead_lettered", None, "waiting"),
    ("one_failed", "dead_lettered", None, "queued"),
    ("one_failed", "finished", "skipped", "skipped"),
    ("one_failed", "finished", "cancelled", "blocked"),
    ("one_failed", "finished", None, "waiting"),
    ("none_failed", "finished", "skipped", "queued"),
    ("none_failed", "skipped", "skipped", "queued"),
    ("none_failed", "finished", "dead_lettered", "blocked"),
    ("none_failed", "finished", None, "waiting"),
    ("none_failed_min_one_finished", "finished", "skipped", "queued"),
    ("none_failed_min_one_finished", "skipped", "skipped", "skipped"),
    ("none_failed_min_one_finished", "finished", "cancelled", "blocked"),
    ("none_failed_min_one_finished", "finished", None, "waiting"),
    # queued with the run, before either upstream has an outcome
    ("always", None, None, "queued"),
    ("always", "dead_lettered", "skipped", "queued"),
    ("one_done", "dead_lettered", None, "queued"),
    ("one_done", "cancelled", None, "queued"),
    ("one_done", "skipped", "skipped", "skipped"),
    ("one_done", "skipped", None, "waiting"),
    ("none_skipped", "finished", "dead_lettered", "queued"),
    ("none_skipped", "finished", "skipped", "skipped"),
    ("none_skipped", "cancelled", None, "waiting"),
    ("all_skipped", "skipped", "skipped", "queued"),
    ("all_skipped", "skipped", "finished", "skipped"),
    ("all_skipped", "skipped", "dead_lettered", "blocked"),
    ("all_skipped", "skipped", None, "waiting"),
    ("all_done_min_one_finished", "finished", "dead_lettered", "queued"),
    ("all_done_min_one_finished", "skipped", "skipped", "skipped"),
    ("all_done_min_one_finished", "skipped", "cancelled", "blocked"),
    ("all_done_min_one_finished", "finished", None, "waiting"),
]


def test_every_rule_has_cases_over_every_outcome():
    assert {case[0] for case in RULE_CASES} == {rule.value for rule in TriggerRule}
    seen = {o for case in RULE_CASES for o in case[1:3]}
    assert seen == {"finished", "dead_lettered", "cancelled", "skipped", None}
    assert check_trigger_rule(None) is TriggerRule.ALL_FINISHED
    with pytest.raises(ValueError, match="not a trigger rule"):
        check_trigger_rule("all_success")


@pytest.mark.parametrize(("rule", "a", "b", "expected"), RULE_CASES)
async def test_a_trigger_rule_over_its_upstreams_outcomes(
    database, unique_queue, rule, a, b, expected
):
    declared = RULE_DAGS[TriggerRule(rule)]
    queue = await _declared(database, unique_queue, declared)
    dag_id = (await queue.trigger(declared)).dag_id
    jobs = await _jobs(database, dag_id)
    assert jobs["c"]["trigger_rule"] == (None if rule == "all_finished" else rule)
    for node, outcome in (("a", a), ("b", b)):
        if outcome is not None:
            await _end(database, jobs[node]["id"], outcome)
    c = (await _jobs(database, dag_id))["c"]
    if expected == "blocked":
        assert (c["state"], c["upstream_failed"]) == ("waiting", True)
    else:
        assert (c["state"], c["upstream_failed"]) == (expected, False)


async def test_a_parked_node_is_revived_when_its_upstream_is_retried(
    database, unique_queue
):
    declared = RULE_DAGS[TriggerRule.ALL_FINISHED]
    queue = await _declared(database, unique_queue, declared)
    dag_id = (await queue.trigger(declared)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "dead_lettered")
    await _end(database, jobs["b"]["id"], "finished")
    assert (await _jobs(database, dag_id))["c"]["upstream_failed"] is True
    assert await _run_state(database, dag_id) == DagRunState.FAILED
    await AdminAPI(database).retry_job(jobs["a"]["id"], actor=SYSTEM_ACTOR)
    revived = await _jobs(database, dag_id)
    assert (revived["c"]["state"], revived["c"]["upstream_failed"]) == (
        "waiting",
        False,
    )
    assert await _run_state(database, dag_id) == DagRunState.RUNNING
    await _end(database, jobs["a"]["id"], "finished")
    assert (await _jobs(database, dag_id))["c"]["state"] == "queued"


async def test_an_all_done_node_after_a_parked_one_still_runs(database, unique_queue):
    queue = await _declared(database, unique_queue, chain)
    dag_id = (await queue.trigger(chain)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "dead_lettered")
    after = await _jobs(database, dag_id)
    assert (after["b"]["state"], after["b"]["upstream_failed"]) == ("waiting", True)
    assert after["c"]["state"] == "queued"
    assert await _run_state(database, dag_id) == DagRunState.FAILED


async def test_skips_carry_down_and_a_run_of_skips_finishes(
    database, unique_queue, job_client
):
    queue = await _declared(database, unique_queue, chain)
    dag_id = (await queue.trigger(chain)).dag_id
    jobs = await _jobs(database, dag_id)
    await _end(database, jobs["a"]["id"], "skipped")
    # b (all_finished) is skipped by a's skip; c (all_done) runs after it.
    assert await _states(database, dag_id) == {
        "a": "skipped",
        "b": "skipped",
        "c": "queued",
    }
    await _end(database, jobs["c"]["id"], "finished")
    run = (await job_client.get_dag_run(dag_id)).run
    assert run.state == DagRunState.FINISHED
    assert (run.skipped_jobs, run.finished_jobs) == (2, 1)
    with pytest.raises(JobSkippedError):
        await job_client.wait_for_result(jobs["b"]["id"], timeout=5)
    history = await database.query(
        "SELECT event FROM jorb_history WHERE job_id = $1 ORDER BY id",
        jobs["b"]["id"],
    )
    assert [row["event"] for row in history] == ["enqueued", "skipped"]


# =============================================================================
# Branch and short-circuit
# =============================================================================


async def test_a_branch_runs_the_chosen_path_and_skips_the_other(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, branch)
    await live_worker()
    dag_id = (await queue.trigger(branch)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    jobs = await _jobs(database, dag_id)
    assert {node: row["state"] for node, row in jobs.items()} == {
        "tflow_choose": "finished",
        "full": "skipped",
        "delta": "finished",
        "join": "finished",
        "strict": "skipped",
    }
    assert jobs["tflow_choose"]["result"] == ["delta"]
    assert jobs["tflow_choose"]["branch"] == ["delta"]
    assert jobs["join"]["result"] == "join"


async def test_a_branch_to_a_node_that_is_not_downstream_is_refused(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, branch_nowhere)
    await live_worker()
    dag_id = (await queue.trigger(branch_nowhere)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    node = (await _jobs(database, dag_id))["tflow_choose_nowhere"]
    assert node["state"] == "dead_lettered"
    assert "branched to ['nowhere']" in node["error_message"]
    assert "['after']" in node["error_message"]


async def test_a_durable_decision_replays_the_same_branch_on_a_retry(
    database, unique_queue, live_worker, job_client
):
    _PICKS.clear()
    queue = await _declared(database, unique_queue, branch_durable)
    await live_worker()
    dag_id = (await queue.trigger(branch_durable)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    jobs = await _jobs(database, dag_id)
    assert jobs["tflow_choose_durably"]["attempts"] == 2
    assert _PICKS == ["picked"]  # the retry replayed the checkpoint
    assert jobs["tflow_choose_durably"]["branch"] == ["left"]
    assert (jobs["left"]["state"], jobs["right"]["state"]) == ("finished", "skipped")


async def test_a_short_circuit_skips_everything_after_it_or_nothing(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, short_circuit)
    await live_worker()
    dag_id = (await queue.trigger(short_circuit)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    jobs = await _jobs(database, dag_id)
    assert {node: row["state"] for node, row in jobs.items()} == {
        "closed": "finished",
        "opened": "finished",
        "after_closed": "skipped",
        # all_done would run after a skip: a short-circuit skips it anyway
        "cleanup": "skipped",
        "after_opened": "finished",
    }
    assert jobs["closed"]["result"] is False
    assert jobs["closed"]["skips_downstream"] is True
    assert jobs["cleanup"]["skips_downstream"] is True
    assert jobs["opened"]["skips_downstream"] is False


# =============================================================================
# Dynamic mapping
# =============================================================================


@pytest.mark.parametrize("n", [0, 1, 4])
async def test_a_mapped_node_expands_over_its_upstreams_list_in_order(
    database, unique_queue, live_worker, job_client, n
):
    queue = await _declared(database, unique_queue, mapped)
    await live_worker()
    dag_id = (await queue.trigger(mapped, params={"n": n})).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    jobs = await _jobs(database, dag_id)
    expected = [10 * i for i in range(1, n + 1)]
    assert jobs["tflow_scaled"]["map_count"] == n
    assert jobs["tflow_scaled"]["result"] == expected
    assert [jobs[f"tflow_scaled[{i}]"]["result"] for i in range(n)] == expected
    assert jobs["tflow_sum"]["result"] == {"values": expected, "sum": sum(expected)}
    # the mapped node itself never ran on a worker
    assert jobs["tflow_scaled"]["attempts"] == 0


async def test_the_children_are_written_in_the_upstreams_own_commit(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, mapped)
    dag_id = (await queue.trigger(mapped, params={"n": 3})).dag_id
    source = (await _jobs(database, dag_id))["tflow_numbers"]["id"]

    class Crash(Exception):
        pass

    with pytest.raises(Crash):
        async with database.transaction():
            await _end(database, source, "finished", [1, 2, 3])
            assert len(await _jobs(database, dag_id)) == 3 + 3
            raise Crash
    # rolled back together: no finished upstream without its children
    after = await _jobs(database, dag_id)
    assert after["tflow_numbers"]["state"] == "queued"
    assert len(after) == 3
    await _end(database, source, "finished", [1, 2, 3])
    states = await _states(database, dag_id)
    assert [states[f"tflow_scaled[{i}]"] for i in range(3)] == ["queued"] * 3


async def test_a_mapping_above_the_bound_is_refused_by_name(database, unique_queue):
    queue = await _declared(database, unique_queue, mapped)
    with override_setting("JOB_ENGINE_MAX_MAP_LENGTH", 2):
        dag_id = (await queue.trigger(mapped, params={"n": 3})).dag_id
    assert (
        await database.query_val(
            "SELECT max_map_length FROM jorb_dag WHERE id = $1", dag_id
        )
        == 2
    )
    source = (await _jobs(database, dag_id))["tflow_numbers"]["id"]
    await _end(database, source, "finished", [1, 2, 3])
    node = (await _jobs(database, dag_id))["tflow_scaled"]
    assert node["state"] == "dead_lettered"
    assert "over 3 elements" in node["error_message"]
    assert "max_map_length 2 (JOB_ENGINE_MAX_MAP_LENGTH)" in node["error_message"]
    assert await _run_state(database, dag_id) == DagRunState.FAILED


async def test_a_mapping_over_something_not_a_list_is_refused_by_name(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, map_not_a_list)
    dag_id = (await queue.trigger(map_not_a_list)).dag_id
    source = (await _jobs(database, dag_id))["tflow_mapping"]["id"]
    await _end(database, source, "finished", {"not": "a list"})
    node = (await _jobs(database, dag_id))["tflow_scaled"]
    assert node["state"] == "dead_lettered"
    assert "whose result is object, not a list" in node["error_message"]


def test_a_mapped_node_maps_over_an_upstream():
    with pytest.raises(ValueError, match="the mapped argument is an upstream node"):

        @dag(name="tflow.map_none")
        def map_none() -> None:
            scaled.expand(value=1, factor=2)


# =============================================================================
# Child DAG runs
# =============================================================================


async def test_a_child_run_is_started_waited_on_without_a_worker_and_completes_the_node(
    database, database_url, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, child, parent)
    await live_worker()
    at = _at(2)
    dag_id = (await queue.trigger(parent, logical_at=at)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
    jobs = await _jobs(database, dag_id)
    node = jobs["tflow.child"]
    child_run = await database.query_one(
        "SELECT * FROM jorb_dag WHERE parent_job_id = $1", node["id"]
    )
    assert child_run["parent_dag_id"] == dag_id
    assert child_run["trigger"] == "parent"
    assert child_run["state"] == "finished"
    assert child_run["logical_at"] == at
    assert node["result"] == {"dag_run_id": child_run["id"], "state": "finished"}
    inner = (await _jobs(database, child_run["id"]))["inner"]["result"]
    assert inner == {
        "dag": "tflow.child",
        "params": {"region": "eu"},
        "trigger": "parent",
        "logical_at": at.isoformat(),
    }
    # it ran once, parked in 'waiting' (holding no worker), and the child's
    # finish finished it
    history = await database.query(
        "SELECT event FROM jorb_history WHERE job_id = $1 ORDER BY id", node["id"]
    )
    assert [row["event"] for row in history] == [
        "enqueued",
        "queued",
        "claimed",
        "running",
        "waiting",
        "finished",
    ]
    assert jobs["after"]["state"] == "finished"

    shown = await run_cli(
        "--database", database_url, "dags", "show", str(dag_id), "--json"
    )
    assert shown.exit_code == 0, shown.output
    assert [c["dag_id"] for c in json.loads(shown.stdout)["child_runs"]] == [
        child_run["id"]
    ]
    child_shown = await run_cli(
        "--database", database_url, "dags", "show", str(child_run["id"])
    )
    assert child_shown.exit_code == 0, child_shown.output
    assert f"Parent run:    {dag_id} (started by its job {node['id']})" in (
        child_shown.stdout
    )


async def test_a_failed_child_run_fails_its_node_and_a_revived_one_completes_it(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, child_fails, parent_of_failure)
    await live_worker()
    dag_id = (await queue.trigger(parent_of_failure, logical_at=_at(3))).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    node = (await _jobs(database, dag_id))["tflow.child_fails"]
    assert node["state"] == "dead_lettered"
    child_id = await database.query_val(
        "SELECT id FROM jorb_dag WHERE parent_job_id = $1", node["id"]
    )
    assert f"child DAG run {child_id} failed" in node["error_message"]
    assert await _run_state(database, child_id) == DagRunState.FAILED

    # The child's dead letter is resolved: the child run finishes, and the node
    # follows it -- back to waiting, then finished -- and its downstream runs.
    boomed = (await _jobs(database, child_id))["tflow_boom"]["id"]
    await _end(database, boomed, "finished")
    assert await _run_state(database, child_id) == DagRunState.FINISHED
    assert (await _jobs(database, dag_id))["tflow.child_fails"]["state"] == "finished"
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is True


def test_a_child_node_takes_its_dags_name_and_validated_params():
    nodes = {node.name: node for node in parent.spec.nodes}
    assert dict(nodes["tflow.child"].kwargs) == {
        "dag": "tflow.child",
        "params": {"region": "eu"},
    }
    with pytest.raises(DagParamsInvalid, match="region: Field required"):

        @dag(name="tflow.parent_bad")
        def parent_bad() -> None:
            child.node(params={})


# =============================================================================
# Typed params
# =============================================================================


async def test_typed_params_are_refused_by_name_and_kept_as_given(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, typed)
    with pytest.raises(DagParamsInvalid, match="source: Expected str, got int"):
        await queue.trigger(typed, params={"source": 1})
    with pytest.raises(DagParamsInvalid, match="source: Field required"):
        await queue.trigger(typed, params={})
    with pytest.raises(DagParamsInvalid, match="extra: not a declared param"):
        await queue.trigger(typed, params={"source": "a", "extra": 1})
    assert await database.query_val("SELECT count(*) FROM jorb_dag") == 0

    dag_id = (await queue.trigger(typed, params={"source": "api", "days": 3})).dag_id
    detail = await AdminAPI(database).get_dag_run(dag_id)
    assert detail is not None and detail.run.params == {"source": "api", "days": 3}
    definition = await AdminAPI(database).get_dag_definition("tflow.typed")
    assert definition["params_schema"] == NightlyParams.model_json_schema()


async def test_a_schedule_and_a_backfill_refuse_bad_params_by_name(
    database, unique_queue
):
    queue = await _declared(database, unique_queue, typed)
    with pytest.raises(DagParamsInvalid, match="days: Expected int, got str"):
        queue.schedule(
            typed, cron="0 2 * * *", params={"source": "s", "days": "x"}, name="bad"
        )
    queue.schedule(typed, cron="0 2 * * *", params={"source": "s"}, name="tflow.ok")
    await queue.sync_schedules()
    with pytest.raises(DagParamsInvalid, match="source: Expected str, got int"):
        await queue.backfill(
            typed,
            start=_at(0),
            end=_at(72),
            params={"source": 5},
        )
    assert await database.query_val("SELECT count(*) FROM jorb_backfill") == 0


async def test_the_cli_prints_the_params_schema_and_refuses_a_bad_trigger(
    database, database_url, unique_queue
):
    await _declared(database, unique_queue, typed)
    schema = await run_cli(
        "--database",
        database_url,
        "dags",
        "list",
        "--params-schema",
        "tflow.typed",
    )
    assert schema.exit_code == 0, schema.output
    assert json.loads(schema.stdout) == NightlyParams.model_json_schema()
    refused = await run_cli(
        "--database",
        database_url,
        "dags",
        "trigger",
        "tflow.typed",
        "--params",
        '{"days": "two"}',
    )
    assert refused.exit_code == 1
    said = refused.output + refused.stderr
    assert "source: Field required" in said
    assert "days: Expected int, got str" in said
