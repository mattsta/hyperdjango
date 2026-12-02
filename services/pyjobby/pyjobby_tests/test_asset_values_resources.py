"""Values between assets, and resources in function assets.

Values (Dagster's IO managers, on the engine's primitives):

- ``MaterializeResult(value=...)`` is the asset's value: its materializer
  job's result and its materialization's ``value`` -- inline, or through the
  asset's ``@asset(result_store=...)`` (the stored-result row then held by the
  event, so it outlives the job until the event ages out);
- ``@asset(ins={"param": "upstream"})`` hands the parameter the upstream's
  LATEST materialization's value for the partition it reads (through its
  partition mapping), typed by the annotation, with that materialization
  recorded as the input's lineage (``value_event_id``); ``ins`` makes the
  dependency; a Job-subclass asset takes values the same way;
- a latest materialization whose BLOCKING check failed -- or has not
  answered -- is not handed on (refused by name at claim, as automation does
  not read it); the check passing on a new materialization releases it;
- the catalog's events carry their value (a stored one described by its
  row) and their inputs with each value's lineage (``value_event_id``), and
  ``hyper jobs assets history`` / ``show`` print them;
- a value with no JSON form is refused when ``MaterializeResult`` is built
  (``ResultRefused``), and its job dead-lettered once, by name, never re-run
  -- whatever attempts its class declares;
- refused by name: an upstream with no materialization, a latest one with no
  value, a value its annotation rejects (before the task runs, once); at
  declaration a parameter the materializer does not take, a value parameter
  annotated with a resource type, a parameter neither a value nor a
  resource; at sync a dependency reading several upstream partitions; a
  plain (non-MaterializeResult) answer.

Resources: a function asset (and check) takes resources by annotation after
its context, injected at claim from the queue's providers (``resources=`` in
the inline runner), and refused by name when nothing provides one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import (
    AssetContext,
    CheckContext,
    CheckResult,
    DagRunState,
    DailyPartitions,
    Job,
    MaterializeResult,
    asset,
    asset_check,
)
from hyperdjango.jobs.asset_catalog import asset_events
from hyperdjango.jobs.asset_store import AssetGraphRefused
from hyperdjango.jobs.stored_results import (
    STORED_KEY,
    ResultRefused,
    StoredResults,
    sweep_stored_results,
)
from hyperdjango.jobs.testing import InlineRun, materialize_inline
from hyperdjango.storage import MemoryStorage
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel

from pyjobby_tests.utils.cli import run_cli

STORAGE = MemoryStorage()
VALUES = StoredResults(STORAGE, name="avr_values", prefix="avr/values")
START = date(2026, 11, 1)

#: The values each materializer produced, by asset: what the test changes
#: between materializations.
PRODUCE: dict[str, list[int]] = {"avr_raw": [1, 2, 3]}


@dataclass
class Prices:
    """A resource: a client the application provides."""

    rate: int
    calls: list[str] = field(default_factory=list)


class Rows(BaseModel):
    rows: list[int]


# =============================================================================
# Values: unpartitioned
# =============================================================================


@asset(key="avr_raw")
async def raw(ctx: AssetContext) -> MaterializeResult:
    produced = list(PRODUCE["avr_raw"])
    return MaterializeResult(value=produced, data_version=str(sum(produced)))


@asset(key="avr_total", ins={"rows": "avr_raw"})
async def total(
    ctx: AssetContext, rows: list[int], prices: Prices
) -> MaterializeResult:
    prices.calls.append(ctx.asset_key)
    return MaterializeResult(
        value=sum(rows) * prices.rate, metadata={"read": len(rows)}
    )


@asset(key="avr_doc")
def doc(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value={"rows": [4, 5]})


@asset(key="avr_typed", ins={"doc": "avr_doc"})
class Typed(Job):
    async def task(self, doc: Rows) -> MaterializeResult:
        assert self.require_asset().asset_key == "avr_typed"
        return MaterializeResult(
            value={"is_model": isinstance(doc, Rows), "n": len(doc.rows)}
        )


async def _value_of(
    database: Database, run: InlineRun, node: str
) -> dict[str, JSONValue]:
    return await database.query_one(
        "SELECT id, value, job_id FROM jorb_asset_event "
        "WHERE dag_run_id = $1 AND asset_key = $2",
        run.dag_id,
        node,
    )


async def test_a_value_passes_downstream_typed_with_its_lineage(database: Database):
    prices = Prices(rate=10)
    (run,) = await materialize_inline(
        ["avr_raw", "avr_total"], resources={Prices: prices}, using=database
    )
    assert run.state is DagRunState.FINISHED
    # the value is the materializer job's result and its materialization's
    assert run.result("avr_raw") == [1, 2, 3]
    assert run.result("avr_total") == 60
    raw_event = await _value_of(database, run, "avr_raw")
    total_event = await _value_of(database, run, "avr_total")
    assert raw_event["value"] == [1, 2, 3] and total_event["value"] == 60
    lineage = await database.query_one(
        "SELECT upstream_key, upstream_event_id, value_event_id "
        "FROM jorb_asset_event_input WHERE event_id = $1",
        total_event["id"],
    )
    assert lineage["upstream_key"] == "avr_raw"
    assert lineage["value_event_id"] == raw_event["id"]
    assert prices.calls == ["avr_total"]  # the resource, injected at claim


async def test_a_downstream_alone_reads_the_upstreams_latest_value(database: Database):
    prices = Prices(rate=1)
    PRODUCE["avr_raw"] = [1, 1]
    await materialize_inline(["avr_raw"], using=database)
    PRODUCE["avr_raw"] = [5, 5]
    (latest,) = await materialize_inline(["avr_raw"], using=database)
    (run,) = await materialize_inline(
        ["avr_total"], resources={Prices: prices}, using=database
    )
    PRODUCE["avr_raw"] = [1, 2, 3]
    assert run.result("avr_total") == 10
    total_event = await _value_of(database, run, "avr_total")
    lineage = await database.query_val(
        "SELECT value_event_id FROM jorb_asset_event_input WHERE event_id = $1",
        total_event["id"],
    )
    assert lineage == (await _value_of(database, latest, "avr_raw"))["id"]


async def test_a_job_class_asset_takes_a_value_typed_as_a_model(database: Database):
    (run,) = await materialize_inline(["avr_doc", "avr_typed"], using=database)
    assert run.result("avr_typed") == {"is_model": True, "n": 2}


def test_ins_makes_the_dependency():
    assert [dep.key for dep in total.deps] == ["avr_raw"]
    assert dict(total.ins) == {"rows": "avr_raw"}


# =============================================================================
# Values: partitioned (identity), stored values and retention
# =============================================================================


@asset(
    key="avr_daily_raw",
    partitions=DailyPartitions(start=START),
    result_store=VALUES,
)
async def daily_raw(ctx: AssetContext) -> MaterializeResult:
    assert ctx.asset_partition is not None
    return MaterializeResult(value={"day": ctx.asset_partition})


@asset(
    key="avr_daily_echo",
    partitions=DailyPartitions(start=START),
    ins={"raw_day": "avr_daily_raw"},
)
async def daily_echo(ctx: AssetContext, raw_day: dict[str, str]) -> MaterializeResult:
    return MaterializeResult(
        value={"mine": ctx.asset_partition, "read": raw_day["day"]}
    )


async def test_a_partition_reads_its_mapped_partitions_value_from_the_store(
    database: Database,
):
    await materialize_inline(
        ["avr_daily_raw"], partitions=["2026-11-01", "2026-11-02"], using=database
    )
    (run,) = await materialize_inline(
        ["avr_daily_echo"], partitions=["2026-11-02"], using=database
    )
    assert run.result("avr_daily_echo") == {"mine": "2026-11-02", "read": "2026-11-02"}
    # the upstream's value is a stored result: a pointer on the event and job
    stored = await database.query_one(
        "SELECT e.value, e.job_id, s.id AS row_id, s.asset_event_id, e.id AS event_id "
        "FROM jorb_asset_event e JOIN jorb_stored_result s "
        "ON e.value = jsonb_build_object($2::text, s.id) "
        "WHERE e.asset_key = $1 AND e.asset_partition = '2026-11-02'",
        "avr_daily_raw",
        STORED_KEY,
    )
    assert stored["asset_event_id"] == stored["event_id"]
    # its job is deleted (retention, an operator): the event still holds the
    # row, so the sweep keeps it and the value still reads
    await database.execute("DELETE FROM jorb WHERE id = $1", stored["job_id"])
    await sweep_stored_results(database, grace_seconds=0)
    (again,) = await materialize_inline(
        ["avr_daily_echo"], partitions=["2026-11-02"], using=database
    )
    assert again.result("avr_daily_echo")["read"] == "2026-11-02"
    # the event aged out too: neither holds the row, and the sweep takes it
    await database.execute(
        "DELETE FROM jorb_asset_event WHERE id = $1", stored["event_id"]
    )
    await sweep_stored_results(database, grace_seconds=0)
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_stored_result WHERE id = $1", stored["row_id"]
        )
        == 0
    )


# =============================================================================
# Refusals at claim, by name
# =============================================================================


@asset(key="avr_never")
async def never(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value=1)


@asset(key="avr_from_never", ins={"n": "avr_never"})
async def from_never(ctx: AssetContext, n: int) -> MaterializeResult:
    return MaterializeResult(value=n)


@asset(key="avr_valueless")
async def valueless(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(metadata={"rows": 0})


@asset(key="avr_from_valueless", ins={"n": "avr_valueless"})
async def from_valueless(ctx: AssetContext, n: int) -> MaterializeResult:
    return MaterializeResult(value=n)


@asset(key="avr_from_doc_as_int", ins={"n": "avr_doc"})
async def from_doc_as_int(ctx: AssetContext, n: int) -> MaterializeResult:
    return MaterializeResult(value=n)


@asset(key="avr_plain")
async def plain(ctx: AssetContext) -> list[int]:
    return [1]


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


async def test_an_upstream_with_no_materialization_is_refused_by_name(
    database: Database,
):
    (run,) = await materialize_inline(["avr_from_never"], using=database)
    message = await _refused(database, run, "avr_from_never")
    assert "takes 'avr_never''s value (n=)" in message
    assert "has no materialization" in message


async def test_a_latest_materialization_without_a_value_is_refused_by_name(
    database: Database,
):
    (run,) = await materialize_inline(
        ["avr_valueless", "avr_from_valueless"], using=database
    )
    message = await _refused(database, run, "avr_from_valueless")
    assert "carries no value" in message and "MaterializeResult(value=...)" in message


async def test_a_value_its_annotation_rejects_is_refused_by_name(database: Database):
    (run,) = await materialize_inline(
        ["avr_doc", "avr_from_doc_as_int"], using=database
    )
    message = await _refused(database, run, "avr_from_doc_as_int")
    assert "an upstream asset's value was refused before the task ran" in message
    assert "asset 'avr_doc''s value (materialization" in message


async def test_a_plain_answer_is_refused_naming_the_value_carrier(database: Database):
    (run,) = await materialize_inline(["avr_plain"], using=database)
    message = await _refused(database, run, "avr_plain")
    assert "answers a MaterializeResult (or None), got list" in message
    assert "MaterializeResult(value=...)" in message


# =============================================================================
# Refusals at declaration and sync, by name
# =============================================================================


def test_ins_naming_no_parameter_is_refused():
    with pytest.raises(TypeError, match=r"takes no parameter 'rows'"):

        @asset(key="avr_bad_param", ins={"rows": "avr_raw"})
        async def bad_param(ctx: AssetContext, other: list[int]) -> None: ...


def test_a_value_annotated_with_a_resource_type_is_refused():
    with pytest.raises(TypeError, match=r"'rows' is annotated Prices, a resource type"):

        @asset(key="avr_bad_type", ins={"rows": "avr_raw"})
        async def bad_type(ctx: AssetContext, rows: Prices) -> None: ...


def test_a_parameter_neither_value_nor_resource_is_refused():
    with pytest.raises(TypeError, match=r"parameters \['day'\] are neither"):

        @asset(key="avr_unfed")
        async def unfed(ctx: AssetContext, day: str) -> None: ...


def test_a_function_without_a_context_parameter_is_refused():
    with pytest.raises(TypeError, match="takes its context as its first"):

        @asset(key="avr_no_context")
        async def no_context() -> None: ...


@asset(key="avr_rollup", ins={"days": "avr_daily_raw"})
async def rollup(ctx: AssetContext, days: dict[str, str]) -> MaterializeResult:
    return MaterializeResult(value=days)


async def test_a_value_over_several_partitions_is_refused_at_sync(database: Database):
    # unpartitioned, reading the daily asset: every partition (ALL)
    with pytest.raises(AssetGraphRefused, match="reads several partitions of it"):
        await materialize_inline(["avr_rollup"], using=database)


# =============================================================================
# Resources in function assets and checks
# =============================================================================


@asset(key="avr_priced")
async def priced(ctx: AssetContext, prices: Prices) -> MaterializeResult:
    prices.calls.append(ctx.asset_key)
    return MaterializeResult(value=prices.rate)


@asset_check(asset="avr_priced", name="avr_rate_positive")
def rate_positive(ctx: CheckContext, prices: Prices) -> CheckResult:
    prices.calls.append(ctx.check_name)
    return CheckResult(passed=prices.rate > 0)


async def test_a_function_asset_and_check_take_resources(database: Database):
    prices = Prices(rate=3)
    (run,) = await materialize_inline(
        ["avr_priced"], resources={Prices: prices}, using=database
    )
    assert run.state is DagRunState.FINISHED
    assert run.result("avr_priced") == 3
    assert prices.calls == ["avr_priced", "avr_rate_positive"]


async def test_a_resource_nothing_provides_is_refused_by_name(database: Database):
    (run,) = await materialize_inline(["avr_priced"], using=database)
    message = await _refused(database, run, "avr_priced")
    assert "task parameter 'prices' needs a Prices" in message


# =============================================================================
# A blocking check gates the value; the catalog shows values and lineage
# =============================================================================

#: Whether avr_gated's blocking check passes: what the test flips.
GATE: dict[str, bool] = {"passes": False}


@asset(key="avr_gated")
async def gated(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value=[7, 7])


@asset_check(asset="avr_gated", name="avr_gate", blocking=True)
def gate(ctx: CheckContext) -> CheckResult:
    return CheckResult(passed=GATE["passes"], description="gate closed")


@asset(key="avr_from_gated", ins={"rows": "avr_gated"})
async def from_gated(ctx: AssetContext, rows: list[int]) -> MaterializeResult:
    return MaterializeResult(value=sum(rows))


async def _gated_event(database: Database) -> dict[str, JSONValue]:
    return await database.query_one(
        "SELECT id, check_status FROM jorb_asset_event WHERE asset_key = 'avr_gated' "
        "ORDER BY id DESC LIMIT 1"
    )


async def test_a_failed_blocking_check_holds_the_value_from_downstream(
    database: Database,
):
    GATE["passes"] = False
    (held,) = await materialize_inline(["avr_gated"], using=database)
    assert held.node_states["avr_gated:avr_gate"] == "dead_lettered"
    event = await _gated_event(database)
    assert event["check_status"] == "failed"
    # a downstream materialized on its own does not take the held value
    (run,) = await materialize_inline(["avr_from_gated"], using=database)
    message = await _refused(database, run, "avr_from_gated")
    assert "takes 'avr_gated''s value (rows=)" in message
    assert f"(event {event['id']}) failed a blocking check" in message
    # the check passing on a new materialization releases it
    GATE["passes"] = True
    try:
        await materialize_inline(["avr_gated"], using=database)
        (released,) = await materialize_inline(["avr_from_gated"], using=database)
    finally:
        GATE["passes"] = False
    assert released.result("avr_from_gated") == 14


async def test_a_value_whose_blocking_check_has_not_answered_is_held(
    database: Database,
):
    GATE["passes"] = True
    try:
        await materialize_inline(["avr_gated"], using=database)
    finally:
        GATE["passes"] = False
    event = await _gated_event(database)
    assert event["check_status"] == "passed"
    # as a materialization whose check has not run yet stands
    await database.execute(
        "UPDATE jorb_asset_event SET check_status = 'pending' WHERE id = $1",
        event["id"],
    )
    (run,) = await materialize_inline(["avr_from_gated"], using=database)
    message = await _refused(database, run, "avr_from_gated")
    assert "has blocking checks that have not answered" in message


async def test_the_catalog_shows_each_events_value_and_its_inputs_lineage(
    database: Database,
):
    prices = Prices(rate=2)
    (run,) = await materialize_inline(
        ["avr_raw", "avr_total"], resources={Prices: prices}, using=database
    )
    raw_event = await _value_of(database, run, "avr_raw")
    (total,) = (await asset_events(database, "avr_total")).results
    assert total.value == 12 and total.value_stored == ()
    (read,) = total.inputs
    assert (read.upstream_key, read.upstream_event_id, read.value_event_id) == (
        "avr_raw",
        raw_event["id"],
        raw_event["id"],
    )
    document = total.to_json()
    assert document["value"] == 12
    assert document["inputs"][0]["value_event_id"] == raw_event["id"]
    # a stored value: the pointer, and its row described (as a job view does)
    await materialize_inline(
        ["avr_daily_raw"], partitions=["2026-11-03"], using=database
    )
    (day,) = (
        await asset_events(database, "avr_daily_raw", partition="2026-11-03")
    ).results
    assert day.value == {STORED_KEY: day.value_stored[0]["id"]}
    assert day.value_stored[0]["store"] == "avr_values"
    assert day.inputs == ()


async def test_the_cli_prints_each_events_value_and_its_inputs_lineage(
    database: Database, database_url: str
):
    """``hyper jobs assets history`` and ``show`` print, below the events
    table, each event's value (a stored one as its row and the route reading
    it back) and the upstream versions it read with each value's lineage --
    what ``--json`` carries."""
    (run,) = await materialize_inline(
        ["avr_raw", "avr_total"], resources={Prices: Prices(rate=2)}, using=database
    )
    raw_event = await _value_of(database, run, "avr_raw")
    total_event = await _value_of(database, run, "avr_total")
    lineage = f"read: avr_raw @ {raw_event['id']}, value from {raw_event['id']}"
    for verb in ("history", "show"):
        printed = await run_cli("--database", database_url, "assets", verb, "avr_total")
        assert printed.exit_code == 0, printed.output
        assert f"  event {total_event['id']}:\n    value: 12\n" in printed.stdout
        assert lineage in printed.stdout, printed.stdout
    whole = await run_cli(
        "--database", database_url, "assets", "history", "avr_total", "--json"
    )
    (event,) = json.loads(whole.stdout)["results"]
    assert event["value"] == 12
    assert event["inputs"][0]["value_event_id"] == raw_event["id"]
    # a stored value: its row, and where it reads back
    await materialize_inline(
        ["avr_daily_raw"], partitions=["2026-11-04"], using=database
    )
    (day,) = (
        await asset_events(database, "avr_daily_raw", partition="2026-11-04")
    ).results
    stored = day.value_stored[0]
    printed = await run_cli(
        "--database",
        database_url,
        "assets",
        "history",
        "avr_daily_raw",
        "--partition",
        "2026-11-04",
    )
    assert (
        f"value: stored in avr_values at {stored['path']} ({stored['size_bytes']} "
        f"bytes, sha256 {str(stored['sha256'])[:12]}), read it at "
        f"/api/assets/avr_daily_raw/events/{day.id}/value"
    ) in printed.stdout, printed.stdout


def test_a_value_with_no_json_form_is_refused_at_construction():
    with pytest.raises(ResultRefused, match=r"MaterializeResult\(value=\.\.\.\)"):
        MaterializeResult(value={"at": float("nan")})
    with pytest.raises(ResultRefused, match=r"MaterializeResult\(value=\.\.\.\)"):
        MaterializeResult(value={1: "a"})
    with pytest.raises(ResultRefused, match=r"CheckResult\(metadata=\.\.\.\)"):
        CheckResult(passed=True, metadata={"at": float("nan")})
    assert MaterializeResult(value=[1, "a", None]).value == [1, "a", None]


#: How often avr_unstorable's task body ran.
UNSTORABLE_RAN: dict[str, int] = {"n": 0}


@asset(key="avr_unstorable")
class Unstorable(Job):
    max_attempts = 3  # a budget the refusal must not spend

    async def task(self) -> MaterializeResult:
        UNSTORABLE_RAN["n"] += 1
        return MaterializeResult(value={"at": float("nan")})


async def test_a_value_refused_where_it_is_built_is_dead_lettered_once(
    database: Database,
):
    """The refusal is raised inside the task, and it is the refusal of the
    job's answer, not a failure a retry could fix: dead-lettered on the first
    of its three attempts, naming why, and the task not run again."""
    UNSTORABLE_RAN["n"] = 0
    (run,) = await materialize_inline(["avr_unstorable"], using=database)
    message = await _refused(database, run, "avr_unstorable")
    assert UNSTORABLE_RAN["n"] == 1
    assert (
        await database.query_val(
            "SELECT max_attempts FROM jorb WHERE dag_id = $1", run.dag_id
        )
        == 3
    )
    assert "the task built a result that cannot be stored as JSON" in message
    assert "MaterializeResult(value=...)" in message
