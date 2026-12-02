"""A node that can run before every upstream finished binds only what takes None.

Under every trigger rule but ``all_finished`` the run's gate can release a
node while an upstream failed, was cancelled, was skipped or has not
finished (``jorb_dag_node_verdict``); a result binding to such an upstream
then receives None. A node declaring such a rule and binding an upstream's
result to a parameter whose annotation refuses None is refused at
declaration, by name -- never a TypeError deep in the task, or a binding
refused at claim:

- every rule but ``all_finished`` refuses a binding annotated without None;
- ``X | None``, an unannotated parameter and ``all_finished`` are accepted;
- a mapped node's partial bindings are judged the same way, its mapped
  argument is not (its gate refuses to expand an upstream that did not
  finish);
- on a real run, ``all_done`` releases the join after a failure and the
  failed upstream's binding arrives as None, the finished one's as its
  result;
- an ANONYMOUS run's node (``DAGBuilder.add``) is judged the same way,
  against the task its job name is registered with in this process (a job
  this process does not register is not judged at add), and runs the same.
"""

from __future__ import annotations

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import DAGBuilder, DagRunState, TriggerRule, dag, job
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.testing import drive_inline, run_dag_inline


@job(name="dbtr_rows")
async def rows() -> list[int]:
    return [1, 2, 3]


@job(name="dbtr_broken", max_attempts=1)
async def broken() -> list[int]:
    raise RuntimeError("the source is down")


@job(name="dbtr_strict")
async def strict(found: list[int]) -> int:
    return sum(found)


@job(name="dbtr_lenient")
async def lenient(found: list[int] | None, other: list[int] | None = None) -> str:
    return f"found={found} other={other}"


@job(name="dbtr_untyped")
async def untyped(found) -> str:  # noqa: ANN001 -- unannotated on purpose
    return f"found={found}"


@job(name="dbtr_each")
async def each(item: int, scale: int) -> int:
    return item * scale


@job(name="dbtr_each_lenient")
async def each_lenient(item: int, scale: int | None) -> int:
    return item * (scale or 1)


@job(name="dbtr_scale")
async def scale() -> int:
    return 2


@pytest.mark.parametrize(
    "rule", sorted(r.value for r in TriggerRule if r is not TriggerRule.ALL_FINISHED)
)
def test_a_rule_that_can_run_early_refuses_a_binding_that_rejects_none(rule: str):
    with pytest.raises(
        ValueError, match=rf"trigger_rule='{rule}'.*\['found'\] is bound"
    ):

        @dag(name=f"dbtr.refused.{rule}")
        def refused() -> None:
            strict.node(found=rows.node(), trigger_rule=rule)


def test_all_finished_x_or_none_and_an_unannotated_parameter_are_accepted():
    @dag(name="dbtr.accepted")
    def accepted() -> None:
        found = rows.node()
        strict.node(found=found)  # all_finished: every upstream has a result
        lenient.node(found=found, trigger_rule="one_done")
        untyped.node(found=found, trigger_rule="always")

    assert {node.name for node in accepted.spec.nodes} == {
        "dbtr_rows",
        "dbtr_strict",
        "dbtr_lenient",
        "dbtr_untyped",
    }


def test_a_mapped_nodes_partial_binding_is_judged_its_mapped_argument_is_not():
    with pytest.raises(ValueError, match=r"\['scale'\] is bound"):

        @dag(name="dbtr.mapped.refused")
        def mapped_refused() -> None:
            each.expand(
                map_over="item",
                item=rows.node(),
                scale=scale.node(),
                trigger_rule="none_failed",
            )

    @dag(name="dbtr.mapped.accepted")
    def mapped_accepted() -> None:
        each_lenient.expand(
            map_over="item",
            item=rows.node(),
            scale=scale.node(),
            trigger_rule="none_failed",
        )

    assert mapped_accepted.spec.nodes[-1].map_over == "item"


@dag(name="dbtr.after_failure")
def after_failure() -> None:
    lenient.node(found=broken.node(), other=rows.node(), trigger_rule="all_done")


async def test_all_done_hands_a_failed_upstreams_binding_none(database: Database):
    run = await run_dag_inline(after_failure, using=database)
    # the run fails (an upstream dead-lettered), and the join still ran
    assert run.state is DagRunState.FAILED
    assert run.node_states["dbtr_broken"] == "dead_lettered"
    assert run.result("dbtr_lenient") == "found=None other=[1, 2, 3]"


# =============================================================================
# An anonymous run (DAGBuilder.add) is held to the same rule
# =============================================================================


def test_an_anonymous_node_is_checked_against_its_registered_task():
    builder = DAGBuilder("dbtr.anonymous")
    found = builder.add("dbtr_rows", name="rows")
    with pytest.raises(
        ValueError,
        match=r"DAGBuilder.add\('dbtr_strict'\) with trigger_rule='one_done'.*"
        r"\['found'\] is bound",
    ):
        builder.add("dbtr_strict", {"found": found}, trigger_rule="one_done")
    # X | None, and all_finished, are accepted as on a declared node
    builder.add("dbtr_lenient", {"found": found}, trigger_rule="one_done")
    builder.add("dbtr_strict", {"found": found}, name="strict")
    assert [node.job_name for node in builder.nodes] == [
        "dbtr_rows",
        "dbtr_lenient",
        "dbtr_strict",
    ]


def test_a_job_this_process_does_not_register_is_not_judged_here():
    builder = DAGBuilder("dbtr.elsewhere")
    found = builder.add("dbtr_rows", name="rows")
    node = builder.add(
        "elsewhere.jobs.Unregistered", {"found": found}, trigger_rule="always"
    )
    assert node.trigger_rule is TriggerRule.ALWAYS


async def test_an_anonymous_run_hands_a_failed_upstreams_binding_none(
    database: Database,
):
    builder = DAGBuilder("dbtr.anonymous_after_failure")
    builder.add(
        "dbtr_lenient",
        {
            "found": builder.add("dbtr_broken", name="broken"),
            "other": builder.add("dbtr_rows", name="rows"),
        },
        name="join",
        trigger_rule="all_done",
    )
    await builder.execute(JobClient(database))
    assert builder.dag_id is not None
    run = await drive_inline(builder.dag_id, using=database)
    assert run.state is DagRunState.FAILED
    assert run.result("join") == "found=None other=[1, 2, 3]"
