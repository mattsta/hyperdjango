"""``COMING_FROM_AIRFLOW.md``'s translated DAG runs as the page says.

The page translates a typical Airflow DAG into four files -- ``orders/jobs.py``,
``orders/dag.py``, ``orders/app.py`` and the page's own test,
``orders/test_orders.py`` -- each a fenced block under an ``<!--
airflow-example: orders/<file> -->`` marker. This file reads them from the page
(never a copy, ``utils.pages``), writes them as a package, runs the page's
tests on this file's database with the inline runner, and then holds what the
page's prose promises beyond them:

* the definition carries the Airflow DAG's policies -- one run at a time,
  eight jobs at once, the typed params, the SLA, the run timeout and the
  callbacks;
* the ``default_args`` translation (``node_defaults``) reaches every node,
  and the per-region loads run on the warehouse pool's queue;
* the run's ``on_finished`` callback ran once with its outcome;
* params the type refuses are refused by name, before any run exists;
* the schedule fires one run for its tick, with the schedule's kwargs as
  params and the data interval from the previous tick, and keeps its
  ``backfill_limit``; that run is driven to its outcome inline by its id
  (``drive_inline``);
* the warehouse pool's size, declared on its queue, reaches the queue's
  control row when the queue starts.

The Airflow code on the page is a reference block with no marker: it is never
read here.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import DagParamsInvalid, DagRunState
from hyperdjango.jobs.testing import drive_inline
from hyperdjango.testkit import override_setting

from pyjobby_tests.utils.pages import DOCS, ExamplePage, import_example

AIRFLOW = ExamplePage(DOCS / "COMING_FROM_AIRFLOW.md", "airflow-example")
DAG = "orders.nightly"
SCHEDULE = "orders.nightly@02:00"


async def test_the_translated_dag_runs_as_the_page_says(
    example: Callable[[dict[str, str]], None],
    database: Database,
    database_url: str,
) -> None:
    files = AIRFLOW.files()
    assert set(files) == {
        "orders/jobs.py",
        "orders/dag.py",
        "orders/app.py",
        "orders/test_orders.py",
    }, files
    example(files)
    with override_setting("DATABASE_URL", database_url):
        app_module = import_example("orders.app")
        page_tests = import_example("orders.test_orders")
        dag_module = import_example("orders.dag")
        jobs_module = import_example("orders.jobs")
        await app_module.app.db.connect()
        try:
            await page_tests.test_a_full_night()
            await page_tests.test_the_shell_step_alone()

            # The DAG's policies, as the Airflow DAG declared them.
            definition = await database.query_one(
                "SELECT queue, max_active_runs, max_active_jobs, params_schema, "
                "sla_seconds, run_timeout_seconds, on_finished, on_failed, "
                "on_sla_miss FROM jorb_dag_definition WHERE name = $1",
                DAG,
            )
            assert dict(definition) == {
                "queue": "orders",
                "max_active_runs": 1,
                "max_active_jobs": 8,
                "params_schema": jobs_module.OrdersParams.model_json_schema(),
                "sla_seconds": 4 * 3600,
                "run_timeout_seconds": 6 * 3600,
                "on_finished": "orders_outcome",
                "on_failed": "orders_outcome",
                "on_sla_miss": "orders_late",
            }

            # default_args, translated: node_defaults reach every node; the
            # loads ran on the warehouse pool's queue, one per region.
            assert {
                node.name: (
                    node.options["max_attempts"],
                    node.options["retry_delay_seconds"],
                    node.options["retry_strategy"],
                )
                for node in dag_module.nightly.spec.nodes
            } == {
                node.name: (4, 300, "exponential")
                for node in dag_module.nightly.spec.nodes
            }
            (dag_id,) = [
                row["id"]
                for row in await database.query(
                    "SELECT id FROM jorb_dag WHERE name = $1", DAG
                )
            ]
            loads = await database.query(
                "SELECT queue, max_attempts, retry_delay_seconds, retry_strategy, "
                "kwargs, state FROM jorb WHERE dag_id = $1 "
                "AND job_name = 'orders_load_region' AND map_index IS NOT NULL "
                "ORDER BY map_index",
                dag_id,
            )
            assert [row["kwargs"]["region"] for row in loads] == ["eu", "us"]
            for row in loads:
                assert row["queue"] == "orders.warehouse"
                assert (
                    row["max_attempts"],
                    row["retry_delay_seconds"],
                    str(row["retry_strategy"]),
                ) == (4, 300, "exponential")
                assert row["state"] == "finished"
            # a node that named no option of its own (notify) carries them too
            for node in ("orders_extract", "orders_notify"):
                row = await database.query_one(
                    "SELECT queue, max_attempts FROM jorb WHERE dag_id = $1 "
                    "AND dag_node = $2",
                    dag_id,
                    node,
                )
                assert dict(row) == {"queue": "orders", "max_attempts": 4}, node

            # on_finished: one callback job, its outcome the run's.
            callback = await database.query_one(
                "SELECT j.state, j.result FROM jorb_dag d "
                "JOIN jorb j ON j.id = d.on_finished_job_id WHERE d.id = $1",
                dag_id,
            )
            assert dict(callback) == {
                "state": "finished",
                "result": f"{DAG} run {dag_id}: finished",
            }

            # Params the type refuses never become a run.
            queue = app_module.orders
            with pytest.raises(DagParamsInvalid, match="full"):
                await queue.trigger(dag_module.nightly, params={"full": "yes"})
            assert (
                await database.query_val(
                    "SELECT count(*) FROM jorb_dag WHERE name = $1", DAG
                )
                == 1
            )

            # The schedule: Berlin's 02:00, the night's params, catchup bounded.
            await queue.sync_dags()
            await queue.sync_schedules()
            schedule = await database.query_one(
                "SELECT dag_name, timezone, backfill_limit, kwargs "
                "FROM jorb_schedule WHERE name = $1",
                SCHEDULE,
            )
            assert dict(schedule) == {
                "dag_name": DAG,
                "timezone": "Europe/Berlin",
                "backfill_limit": 3,
                "kwargs": {"full": False},
            }
            fired = await queue.fire_schedule(SCHEDULE)
            run = (await queue.client.get_dag_run(fired)).run
            assert run.trigger.value == "schedule"
            assert dict(run.params) == {"full": False}
            assert run.interval_start < run.interval_end == run.logical_at
            # ...and the run the schedule started is driven inline by its id,
            # as the page says: the night's params take the delta branch.
            night = await drive_inline(fired, queue=queue)
            assert night.state is DagRunState.FINISHED
            assert night.node_states["full_report"] == "skipped"
            assert night.result("delta_report") == "delta: 3 orders"

            # The pool's size, declared on its queue, reaches the queue's
            # control row when the queue starts.
            control = await app_module.warehouse.sync_controls()
            assert control is not None and control.max_active_jobs == 4
        finally:
            await app_module.app.db.disconnect()
