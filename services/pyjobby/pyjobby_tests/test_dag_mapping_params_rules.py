"""What a declared DAG's nodes are given: further bound upstreams on a mapped
node, typed params and run/asset contexts, the trigger rules with no
all_finished-family counterpart, and a child-run node's options.

- a mapped node binds other upstreams besides the one it maps over
  (``map_over=`` names that one when several are bound): every child receives
  each of them whole, typed by its annotation, and reads its mapped node's
  upstreams as ``run.upstream``; ambiguous, wrong and ``always`` mappings are
  refused at declaration, by name;
- typed params arrive typed: ``run.params`` is the declared class's instance
  (a model built from the stored schema in a process that does not declare
  the DAG), ``params_as(Model)`` answers them as ``Model``, ``raw_params``
  keeps them as given; params the type no longer accepts dead-letter the node
  by name before its task runs; ``require_run()`` / ``Job.require_run()`` /
  ``require_asset()`` / ``require_check()`` answer the context or refuse by
  name;
- ``always``, ``one_done``, ``none_skipped``, ``all_skipped`` and
  ``all_done_min_one_finished`` decided by the run's gate on a real run
  (their verdict over every outcome is ``test_dag_flow``'s rule table);
- a child-run node takes no retry option: one given is refused by name, and
  the DAG's ``node_defaults`` retry keys are left off it (never written to
  its job), its other defaults kept.
"""

from __future__ import annotations

import contextvars
from datetime import UTC, datetime

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import (
    AssetContext,
    Branch,
    CheckContext,
    DagParamsInvalid,
    DagRunState,
    Job,
    NoAssetContext,
    NoRunContext,
    RunContext,
    dag,
    job,
    require_asset,
    require_check,
    require_run,
)
from hyperdjango.jobs.assets import CheckedMaterialization, bind_asset_context
from hyperdjango.jobs.dags import typed_run_params
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.testing import run_dag_inline
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel

#: How long a run may take on the test's worker before the test calls it stuck.
RUN_TIMEOUT_SECONDS = 30.0

# =============================================================================
# Mapped nodes binding further upstreams
# =============================================================================


class Scale(BaseModel):
    factor: int


@job(name="tmpr_items")
async def items() -> list[int]:
    return [1, 2, 3]


@job(name="tmpr_scale_of")
async def scale_of() -> dict[str, int]:
    return {"factor": 3}


@job(name="tmpr_scaled")
async def scaled(item: int, scale: Scale, label: str) -> dict[str, JSONValue]:
    run = require_run()
    return {
        "value": item * scale.factor,
        "scale_is_model": isinstance(scale, Scale),
        "label": label,
        "index": run.map_index,
        "upstream": dict(run.upstream),
    }


@job(name="tmpr_total")
async def total(rows: list[dict[str, JSONValue]]) -> int:
    return sum(row["value"] for row in rows)


@dag(name="tmpr.partial")
def partial() -> None:
    rows = scaled.expand(
        map_over="item", item=items.node(), scale=scale_of.node(), label="x"
    )
    total.node(rows=rows)


def test_a_mapped_node_binds_further_upstreams_as_edges_and_bindings():
    nodes = {node.name: node for node in partial.spec.nodes}
    mapped = nodes["tmpr_scaled"]
    assert mapped.map_over == "item"
    assert dict(mapped.kwargs) == {
        "item": {"$node": "tmpr_items"},
        "scale": {"$node": "tmpr_scale_of"},
        "label": "x",
    }
    assert ("tmpr_items", "tmpr_scaled") in partial.spec.edges
    assert ("tmpr_scale_of", "tmpr_scaled") in partial.spec.edges


async def test_every_child_receives_the_further_upstreams_whole_and_typed(
    database: Database,
):
    run = await run_dag_inline(partial, using=database)
    assert run.state is DagRunState.FINISHED
    upstream = {"tmpr_items": [1, 2, 3], "tmpr_scale_of": {"factor": 3}}
    assert run.result("tmpr_scaled") == [
        {
            "value": 3 * item,
            "scale_is_model": True,
            "label": "x",
            "index": index,
            # the mapped node's upstreams: the list whole, the bound config
            "upstream": upstream,
        }
        for index, item in enumerate([1, 2, 3])
    ]
    assert run.result("tmpr_total") == 18


def test_a_mapping_that_does_not_say_what_it_maps_over_is_refused_by_name():
    with pytest.raises(ValueError, match=r"\['item', 'scale'\] are upstream nodes"):

        @dag(name="tmpr.ambiguous")
        def ambiguous() -> None:
            scaled.expand(item=items.node(), scale=scale_of.node(), label="x")

    with pytest.raises(ValueError, match=r"expand\(map_over='label'\)"):

        @dag(name="tmpr.not_a_node")
        def not_a_node() -> None:
            scaled.expand(
                map_over="label", item=items.node(), scale=scale_of.node(), label="x"
            )

    with pytest.raises(ValueError, match="'always' waits for none"):

        @dag(name="tmpr.always_mapped")
        def always_mapped() -> None:
            scaled.expand(
                item=items.node(), scale={"factor": 1}, label="x", trigger_rule="always"
            )


# =============================================================================
# Typed params and the typed context accessors
# =============================================================================


class RunParams(BaseModel):
    source: str
    days: int = 1


@job(name="tmpr_typed_reader")
class TypedReader(Job):
    async def task(self) -> dict[str, JSONValue]:
        run = self.require_run()
        typed = run.params_as(RunParams)
        return {
            "is_declared_class": isinstance(run.params, RunParams),
            "same": typed is run.params,
            "source": typed.source,
            "days": typed.days,
            "raw": dict(run.raw_params),
        }


@job(name="tmpr_untyped_reader")
async def untyped_reader() -> dict[str, JSONValue]:
    run = require_run()
    return {
        "is_mapping": isinstance(run.params, frozendict),
        "params": dict(run.params),
        "as_model": run.params_as(RunParams).source,
    }


@dag(name="tmpr.typed", params=RunParams)
def typed() -> None:
    TypedReader.node()


@dag(name="tmpr.untyped")
def untyped() -> None:
    untyped_reader.node()


async def test_typed_params_arrive_as_the_declared_class(database: Database):
    run = await run_dag_inline(typed, params={"source": "api"}, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("tmpr_typed_reader") == {
        "is_declared_class": True,
        "same": True,
        "source": "api",
        "days": 1,  # the type's default
        "raw": {"source": "api"},  # stored as given
    }


async def test_untyped_params_are_the_mapping_and_params_as_types_them(
    database: Database,
):
    run = await run_dag_inline(untyped, params={"source": "cli"}, using=database)
    assert run.result("tmpr_untyped_reader") == {
        "is_mapping": True,
        "params": {"source": "cli"},
        "as_model": "cli",
    }


def _context(
    params: BaseModel | frozendict[str, JSONValue], raw: frozendict[str, JSONValue]
) -> RunContext:
    return RunContext(
        dag_run_id=1,
        dag_name="tmpr.somewhere",
        node="n",
        logical_at=None,
        interval_start=None,
        interval_end=None,
        params=params,
        raw_params=raw,
        trigger=None,
    )


def test_a_process_not_declaring_the_dag_types_params_from_the_stored_schema():
    raw = frozendict({"source": "s", "days": 4})
    params = typed_run_params("tmpr.undeclared", RunParams.model_json_schema(), raw)
    assert isinstance(params, BaseModel)
    assert not isinstance(params, RunParams)  # built from the schema
    assert (params.source, params.days) == ("s", 4)
    context = _context(params, raw)
    as_declared = context.params_as(RunParams)
    assert isinstance(as_declared, RunParams)
    assert (as_declared.source, as_declared.days) == ("s", 4)
    # no declared type: the mapping as given
    assert typed_run_params("tmpr.undeclared", None, raw) is raw


def test_params_that_do_not_fit_are_refused_by_name():
    raw = frozendict({"source": 5})
    with pytest.raises(DagParamsInvalid, match="tmpr.undeclared.*source"):
        typed_run_params("tmpr.undeclared", RunParams.model_json_schema(), raw)
    with pytest.raises(DagParamsInvalid, match="as RunParams: source"):
        _context(raw, raw).params_as(RunParams)


async def _declared(database: Database, queue_name: str, *dags) -> JobQueue:
    queue = JobQueue(database, name=queue_name, workers=1, poll_interval_seconds=0.1)
    for declared in dags:
        queue.dag(declared)
    await queue.sync_dags()
    return queue


async def test_params_the_type_no_longer_accepts_dead_letter_the_node_by_name(
    database, unique_queue, live_worker, job_client
):
    queue = await _declared(database, unique_queue, typed)
    dag_id = (await queue.trigger(typed, params={"source": "api"})).dag_id
    # what a changed params type meets: stored params it does not accept
    await database.execute(
        """UPDATE jorb_dag SET params = '{"source": 5}'::jsonb WHERE id = $1""", dag_id
    )
    await live_worker()
    assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS) is False
    node = await database.query_one("SELECT * FROM jorb WHERE dag_id = $1", dag_id)
    assert node["state"] == "dead_lettered"
    assert "the run's params were refused before the task ran" in node["error_message"]
    assert "source" in node["error_message"]
    assert node["attempts"] == 1


def test_the_run_accessors_refuse_by_name_outside_a_run():
    with pytest.raises(NoRunContext, match=r"require_run\(\): no run context"):
        require_run()
    reader = TypedReader(s=None, job={"id": 1})
    with pytest.raises(NoRunContext, match=r"tmpr_typed_reader\.require_run\(\)"):
        reader.require_run()
    with pytest.raises(NoAssetContext, match=r"require_asset\(\).*is in none"):
        reader.require_asset()


def _asset_context() -> AssetContext:
    return AssetContext(
        asset_key="tmpr_asset",
        asset_partition=None,
        partition_window=None,
        code_version=None,
        run=None,
        upstream_partitions={},
        inputs=(),
    )


def _check_context() -> CheckContext:
    return CheckContext(
        asset_key="tmpr_asset",
        asset_partition=None,
        partition_window=None,
        check_name="tmpr_check",
        materialization=CheckedMaterialization(1, None, {}),
        run=None,
    )


def _read_bound(
    context: AssetContext | CheckContext, read: str
) -> AssetContext | CheckContext:
    bind_asset_context(context)
    return require_asset() if read == "asset" else require_check()


def test_the_asset_accessors_answer_their_kind_and_refuse_the_other_by_name():
    asset_context = _asset_context()
    check = _check_context()
    run_in = contextvars.copy_context().run
    assert run_in(_read_bound, asset_context, "asset") is asset_context
    assert run_in(_read_bound, check, "check") is check
    with pytest.raises(NoAssetContext, match=r"require_check\(\).*is a materializer"):
        run_in(_read_bound, asset_context, "check")
    with pytest.raises(NoAssetContext, match=r"require_asset\(\).*is an asset check"):
        run_in(_read_bound, check, "asset")
    with pytest.raises(NoAssetContext, match="is in none"):
        require_check()
    materializer = TypedReader(s=None, job={"id": 1}, asset=asset_context)
    assert materializer.require_asset() is asset_context
    with pytest.raises(
        NoAssetContext, match=r"tmpr_typed_reader\.require_check\(\).*materializer"
    ):
        materializer.require_check()


# =============================================================================
# The trigger rules decided on a real run
# =============================================================================


@job(name="tmpr_pick")
async def pick() -> Branch:
    return Branch("taken")


@job(name="tmpr_step")
async def step() -> str:
    return require_run().node or ""


@dag(name="tmpr.rules")
def rules() -> None:
    chooser = pick.node()
    taken = step.node(node_name="taken")
    passed = step.node(node_name="passed")
    chooser >> [taken, passed]
    [taken, passed] >> step.node(node_name="none_skipped", trigger_rule="none_skipped")
    passed >> step.node(node_name="all_skipped", trigger_rule="all_skipped")
    taken >> step.node(node_name="all_skipped_not", trigger_rule="all_skipped")
    [taken, passed] >> step.node(node_name="one_done", trigger_rule="one_done")
    [taken, passed] >> step.node(
        node_name="min_one", trigger_rule="all_done_min_one_finished"
    )
    chooser >> step.node(node_name="always", trigger_rule="always")


async def test_the_added_rules_decide_a_branched_run(database: Database):
    run = await run_dag_inline(
        rules, logical_at=datetime(2026, 11, 1, tzinfo=UTC), using=database
    )
    assert run.state is DagRunState.FINISHED
    assert run.node_states == {
        "tmpr_pick": "finished",
        "taken": "finished",
        "passed": "skipped",  # the branch did not choose it
        "none_skipped": "skipped",  # one upstream skipped
        "all_skipped": "finished",  # its only upstream skipped
        "all_skipped_not": "skipped",  # its only upstream finished
        "one_done": "finished",
        "min_one": "finished",
        "always": "finished",
    }


async def test_an_always_node_is_queued_with_its_run(database, unique_queue):
    queue = await _declared(database, unique_queue, rules)
    dag_id = (await queue.trigger(rules)).dag_id
    states = {
        row["dag_node"]: row["state"]
        for row in await database.query(
            "SELECT dag_node, state FROM jorb WHERE dag_id = $1", dag_id
        )
    }
    # nothing has run: the chooser and the always node are both claimable
    assert states["tmpr_pick"] == "queued"
    assert states["always"] == "queued"
    assert states["taken"] == "waiting"


# =============================================================================
# A child-run node's options
# =============================================================================


@dag(name="tmpr.child")
def child() -> None:
    step.node(node_name="inner")


@dag(
    name="tmpr.parent",
    node_defaults={"max_attempts": 4, "retry_delay_seconds": 5, "priority": 3},
)
def parent() -> None:
    step.node(node_name="plain") >> child.node()


def test_a_child_run_node_leaves_the_retry_defaults_off():
    nodes = {node.name: node for node in parent.spec.nodes}
    assert dict(nodes["tmpr.child"].options) == {"priority": 3}
    assert dict(nodes["plain"].options) == {
        "max_attempts": 4,
        "retry_delay_seconds": 5,
        "priority": 3,
    }


def test_a_retry_option_on_a_child_run_node_is_refused_by_name():
    with pytest.raises(ValueError, match=r"\['max_attempts'\] are retry options"):

        @dag(name="tmpr.retried_child")
        def retried_child() -> None:
            child.node(max_attempts=2)

    with pytest.raises(TypeError, match=r"\['bogus'\] are not options"):

        @dag(name="tmpr.bogus_child")
        def bogus_child() -> None:
            child.node(bogus=1)


async def test_a_child_run_nodes_job_is_written_without_the_retry_defaults(
    database: Database,
):
    run = await run_dag_inline(
        parent, logical_at=datetime(2026, 11, 2, tzinfo=UTC), using=database
    )
    assert run.state is DagRunState.FINISHED
    rows = {
        row["dag_node"]: (
            row["max_attempts"],
            row["retry_delay_seconds"],
            row["priority"],
        )
        for row in await database.query(
            "SELECT j.dag_node, j.max_attempts, j.retry_delay_seconds, j.priority "
            "FROM jorb j JOIN jorb_dag r ON r.id = j.dag_id "
            "WHERE r.id = $1 OR r.parent_dag_id = $1",
            run.dag_id,
        )
    }
    assert rows["plain"] == (4, 5, 3)  # the node_defaults
    # the child-run node's retries are what the worker resolves for a job that
    # names none -- the same as the child run's own node, whose DAG has no
    # node_defaults -- while its other default (priority) is kept
    assert rows["tmpr.child"][:2] == rows["inner"][:2]
    assert rows["tmpr.child"][:2] != (4, 5)
    assert rows["tmpr.child"][2] == 3
