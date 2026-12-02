"""A DAG's params type is part of its definition, and of every run's.

- The params class's schema is hashed into the definition's version
  (``spec_hash``): the same graph under another params class is another
  version, and the declared-DAG sync brings the definition to it like any
  other change.
- A run keeps the params type it was created under (``jorb_dag.params_schema``,
  copied from its definition) and its jobs read params typed by it.
- A worker declaring the DAG with another params type than the run's --
  a newer class with a defaulted field, or none at all -- refuses the run's
  node at claim, by name (``DagParamsDrift``: its class is a version the run
  was not created under), instead of re-reading the params as its own. A
  process that does not declare the DAG types them from the run's schema.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import (
    DagParamsDrift,
    DagParamsInvalid,
    DagRunState,
    DeclaredDag,
    dag,
    job,
    require_run,
)
from hyperdjango.jobs.dags import typed_run_params
from hyperdjango.jobs.declared import sync_dag_definitions
from hyperdjango.jobs.testing import run_dag_inline
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel


class SourceV1(BaseModel):
    source: str


class SourceV2(BaseModel):
    """V1 with a defaulted field: params a V1 run was created with still
    validate against it -- the silent drift the comparison exists for."""

    source: str
    days: int = 7


@job(name="dpd_reader")
async def reader() -> dict[str, JSONValue]:
    run = require_run()
    return {"type": type(run.params).__qualname__, "raw": dict(run.raw_params)}


def _declare(name: str, params: type[BaseModel] | None) -> DeclaredDag:
    """Declare DAG ``name`` with ``params`` from ONE function statement, so
    a second call is the same declaration made again (a deploy changing the
    class), which replaces the first in the registry."""

    def body() -> None:
        reader.node()

    declare: Callable[[Callable[[], object]], DeclaredDag] = dag(
        name=name, params=params
    )
    return declare(body)


def test_the_params_type_is_part_of_the_version():
    first = _declare("dpd.version", SourceV1)
    again = _declare("dpd.version", SourceV1)
    changed = _declare("dpd.version", SourceV2)
    untyped = _declare("dpd.version", None)
    assert first.spec == changed.spec == untyped.spec  # the same graph
    assert again.spec_hash == first.spec_hash
    assert len({first.spec_hash, changed.spec_hash, untyped.spec_hash}) == 3


async def test_the_sync_brings_the_definition_to_a_changed_params_type(
    database: Database,
):
    first = _declare("dpd.sync", SourceV1)
    await sync_dag_definitions(database, [first], queue="dpd")
    changed = _declare("dpd.sync", SourceV2)
    report = await sync_dag_definitions(database, [changed], queue="dpd")
    assert report.updated == ("dpd.sync",)
    row = await database.query_one(
        "SELECT spec_hash, params_schema FROM jorb_dag_definition WHERE name = $1",
        "dpd.sync",
    )
    assert row["spec_hash"] == changed.spec_hash != first.spec_hash
    assert sorted(row["params_schema"]["properties"]) == ["days", "source"]


async def test_a_run_keeps_the_type_it_was_created_under(database: Database):
    declared = _declare("dpd.kept", SourceV1)
    run = await run_dag_inline(declared, params={"source": "api"}, using=database)
    assert run.state is DagRunState.FINISHED
    assert run.result("dpd_reader") == {"type": "SourceV1", "raw": {"source": "api"}}
    stored = await database.query_one(
        "SELECT spec_hash, params_schema FROM jorb_dag WHERE id = $1", run.dag_id
    )
    assert stored["spec_hash"] == declared.spec_hash
    assert sorted(stored["params_schema"]["properties"]) == ["source"]


async def test_a_worker_declaring_another_params_type_refuses_the_run_by_name(
    database: Database,
):
    # the definition a run is created from is V1's (an older deploy synced
    # it); this process declares V2 -- the newer worker on the older run
    older = _declare("dpd.drift", SourceV1)
    _declare("dpd.drift", SourceV2)
    run = await run_dag_inline(older, params={"source": "api"}, using=database)
    assert run.state is DagRunState.FAILED
    assert run.node_states["dpd_reader"] == "dead_lettered"
    node = await database.query_one(
        "SELECT error_message, attempts FROM jorb WHERE dag_id = $1", run.dag_id
    )
    assert "the run's params were refused before the task ran" in node["error_message"]
    assert "declares it with params type SourceV2" in node["error_message"]
    assert "created under another params type" in node["error_message"]
    assert node["attempts"] == 1  # refused once, never re-read as V2


async def test_a_worker_declaring_no_type_refuses_a_typed_run(database: Database):
    older = _declare("dpd.dropped", SourceV1)
    _declare("dpd.dropped", None)
    run = await run_dag_inline(older, params={"source": "api"}, using=database)
    assert run.state is DagRunState.FAILED
    node = await database.query_one(
        "SELECT error_message FROM jorb WHERE dag_id = $1", run.dag_id
    )
    assert "of no declared type" in node["error_message"]


def test_the_comparison_is_by_document_not_key_order():
    _declare("dpd.order", SourceV1)
    schema = SourceV1.model_json_schema()
    reordered = dict(reversed(list(schema.items())))
    params = typed_run_params("dpd.order", reordered, frozendict({"source": "x"}))
    assert isinstance(params, SourceV1)
    with pytest.raises(DagParamsDrift, match="dpd.order.*SourceV1") as refused:
        typed_run_params(
            "dpd.order", SourceV2.model_json_schema(), frozendict({"source": "x"})
        )
    assert isinstance(refused.value, DagParamsInvalid)  # the dead-letter path's
    # a process that does not declare the DAG reads the run's own type
    built = typed_run_params(
        "dpd.not_declared_here",
        SourceV2.model_json_schema(),
        frozendict({"source": "x"}),
    )
    assert isinstance(built, BaseModel) and not isinstance(built, SourceV2)
