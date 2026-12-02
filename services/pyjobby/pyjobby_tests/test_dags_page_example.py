"""The complete example on ``services/pyjobby/docs/DAGS.md`` runs as written.

The page's "A complete example" section is two files -- ``etl/jobs.py`` and
``etl/app.py`` -- each a fenced block under a ``<!-- dags-example: etl/<file>
-->`` marker. This test reads those blocks from the page itself (never a
copy), writes them as a package, imports it against this file's database and
drives what the page promises:

* the queue writes the declared DAG (its params schema and run policies
  included) and its schedule when it syncs;
* a trigger whose params the declared type refuses is refused by name and
  writes nothing;
* a triggered run's jobs run on a worker in dependency order and read their
  run (the params, the logical instant, the data interval) and their
  upstreams' results; the mapped node runs one job per region and collects
  their results in order; the branch runs the full report, skips the delta
  one, and the join after them runs; the sensor holds before the extracts;
* the finished run's on_finished job runs once, and its SLAs are judged: the
  run and its load, late from the start, miss once each and are handed to the
  on_sla_miss job;
* the schedule fires one run for its tick with the schedule's kwargs as
  params;
* a backfill over three days creates three runs, never more live than its
  cap, and finishes once they have.

So an API change that breaks the page's example breaks here first.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from hyperdjango.database import Database
from hyperdjango.deadlines import run_due
from hyperdjango.immortal import immortal
from hyperdjango.jobs.dags import DagParamsInvalid, dag_registry
from hyperdjango.jobs.db import DEADLINE_RUNNER
from hyperdjango.jobs.registry import registry
from hyperdjango.testkit import override_setting

from .conftest import drive_backfill

PAGE = Path(__file__).resolve().parents[1] / "docs" / "DAGS.md"
#: A file of the example: its marker, then the fenced block it names.
_EXAMPLE_FILE = immortal(
    re.compile(
        r"<!-- dags-example: (etl/\w+\.py) -->\n```python\n(.*?)\n```", re.DOTALL
    )
)
QUEUE = "etl"
DAG = "etl.nightly"
SCHEDULE = "etl.nightly@02:00"
#: The page's bound on how long a run may take on the test's worker.
RUN_TIMEOUT_SECONDS = 30.0


def example_files() -> dict[str, str]:
    """The page's example files, by path, as the page prints them."""
    files = dict(_EXAMPLE_FILE.findall(PAGE.read_text(encoding="utf-8")))
    assert set(files) == {"etl/jobs.py", "etl/app.py"}, files
    return files


@pytest.fixture
def etl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database_url: str
) -> Iterator[dict[str, ModuleType]]:
    """The example package, imported from the page against this database."""
    package = tmp_path / "etl"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for path, source in example_files().items():
        (tmp_path / path).write_text(source + "\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("etl", "etl.jobs", "etl.app"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    with override_setting("DATABASE_URL", database_url):
        import etl.app
        import etl.jobs

        try:
            yield {"app": etl.app, "jobs": etl.jobs}
        finally:
            registry.forget_module("etl.jobs")
            dag_registry.forget_module("etl.jobs")


async def _nodes(database: Database, dag_id: int) -> dict[str, dict]:
    """The run's nodes (a mapped node's children left out) by name."""
    rows = await database.query(
        "SELECT dag_node, state, result FROM jorb "
        "WHERE dag_id = $1 AND map_index IS NULL",
        dag_id,
    )
    return {row["dag_node"]: row for row in rows}


async def test_the_complete_example_runs_as_the_page_says(
    etl: dict[str, ModuleType], database: Database, live_worker, job_client
):
    app_module = etl["app"]
    queue = app_module.etl
    nightly = etl["jobs"].nightly
    await app_module.app.db.connect()
    try:
        assert (await queue.sync_dags()).created == (DAG,)
        assert (await queue.sync_schedules()).created == (SCHEDULE,)
        definition = await database.query_one(
            "SELECT queue, max_active_runs, max_active_jobs, params_schema, "
            "sla_seconds, sla_anchor, on_sla_miss, run_timeout_seconds, on_finished, "
            "on_failed FROM jorb_dag_definition WHERE name = $1",
            DAG,
        )
        assert dict(definition) == {
            "queue": QUEUE,
            "max_active_runs": 1,
            "max_active_jobs": 4,
            "params_schema": etl["jobs"].NightlyParams.model_json_schema(),
            "sla_seconds": 4 * 3600,
            "sla_anchor": "logical_at",
            "on_sla_miss": "etl_late",
            "run_timeout_seconds": 6 * 3600,
            "on_finished": "etl_outcome",
            "on_failed": "etl_outcome",
        }
        await live_worker(qname=QUEUE)

        # Params the declared type refuses are refused by name.
        with pytest.raises(DagParamsInvalid, match="full: Expected bool, got str"):
            await queue.trigger(nightly, params={"full": "yes"})
        assert await database.query_val("SELECT count(*) FROM jorb_dag") == 0

        # A trigger: params and logical instant reach every job, results flow.
        at = datetime(2026, 11, 2, 1, tzinfo=UTC)
        dag_id = (
            await queue.trigger(nightly, params={"full": True}, logical_at=at)
        ).dag_id
        assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
        nodes = await _nodes(database, dag_id)
        assert nodes["orders"]["result"] == {
            "source": "orders",
            "since": at.isoformat(),
            "until": at.isoformat(),
        }
        assert nodes["etl_load"]["result"] == {
            "table": "facts",
            "day": "2026-11-02",
            "full": True,
            "sources": ["orders", "customers"],
        }
        assert nodes["etl_publish"]["result"] == ["published eu", "published us"]
        assert nodes["etl_choose"]["result"] == ["full_report"]
        assert nodes["full_report"]["result"] == "full: published eu, published us"
        assert nodes["delta_report"]["state"] == "skipped"
        assert nodes["etl_notify"]["result"] == "sent"
        order = await database.query(
            "SELECT dag_node FROM jorb WHERE dag_id = $1 AND state = 'finished' "
            "AND map_index IS NULL ORDER BY finished_at",
            dag_id,
        )
        finished = [row["dag_node"] for row in order]
        assert finished.index("etl_load") > max(
            finished.index("orders"), finished.index("customers")
        )
        assert finished[-1] == "etl_notify"
        # The sensor held before the extracts, one poke, its condition true.
        assert nodes["etl_export_landed"]["state"] == "finished"
        assert finished.index("etl_export_landed") < finished.index("orders")
        # on_finished: enqueued in the commit that finished the run, run once.
        callback = await database.query_val(
            "SELECT on_finished_job_id FROM jorb_dag WHERE id = $1", dag_id
        )
        assert await job_client.wait_for_result(
            callback, timeout=RUN_TIMEOUT_SECONDS
        ) == (f"etl.nightly run {dag_id}: finished")
        # The SLAs, judged: a manual run for a past night was late from the
        # start -- the run (due 05:00 UTC) and its load (due 04:00) each miss
        # once, finished late, each handed to `late`.
        await run_due(runner=DEADLINE_RUNNER, db=database)
        misses = await database.query(
            "SELECT node, due_at, state, callback_job_id FROM jorb_sla_miss "
            "WHERE dag_id = $1",
            dag_id,
        )
        assert {(m["node"], m["due_at"], m["state"]) for m in misses} == {
            (None, datetime(2026, 11, 2, 5, tzinfo=UTC), "finished"),
            ("etl_load", datetime(2026, 11, 2, 4, tzinfo=UTC), "finished"),
        }
        for miss in misses:
            assert (
                await job_client.wait_for_result(
                    miss["callback_job_id"], timeout=RUN_TIMEOUT_SECONDS
                )
                == f"etl.nightly run {dag_id} late: {miss['node'] or 'the run'}"
            )

        # The schedule: one run for its tick, the schedule's kwargs as params.
        scheduled = await queue.fire_schedule(SCHEDULE)
        assert await job_client.wait_for_dag(scheduled, timeout=RUN_TIMEOUT_SECONDS)
        run = (await job_client.get_dag_run(scheduled)).run
        assert run.trigger.value == "schedule"
        assert dict(run.params) == {"full": False}
        assert run.interval_start < run.interval_end == run.logical_at
        # full is False: the branch ran the delta report this time
        scheduled_nodes = await _nodes(database, scheduled)
        assert scheduled_nodes["full_report"]["state"] == "skipped"
        assert scheduled_nodes["delta_report"]["state"] == "finished"

        # A backfill over three nightly ticks, two live at most.
        start = datetime.fromisoformat("2026-10-01T02:00:00+02:00")
        end = datetime.fromisoformat("2026-10-03T02:00:00+02:00")
        backfill_id = await queue.backfill(
            nightly, start=start, end=end, max_active_runs=2
        )
        row = await drive_backfill(
            database,
            queue.client,
            backfill_id,
            max_active_runs=2,
            timeout=RUN_TIMEOUT_SECONDS,
        )
        assert row["runs_created"] == 3
        days = await database.query(
            "SELECT logical_at, state FROM jorb_dag WHERE backfill_id = $1 "
            "ORDER BY logical_at",
            backfill_id,
        )
        assert [r["logical_at"] for r in days] == [
            datetime.fromisoformat(f"2026-10-0{d}T02:00:00+02:00") for d in (1, 2, 3)
        ]
        assert {r["state"] for r in days} == {"finished"}
    finally:
        await app_module.app.db.disconnect()
