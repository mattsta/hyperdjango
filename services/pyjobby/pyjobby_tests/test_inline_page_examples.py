"""The pages' examples, run through the inline runner (``hyperdjango.jobs.testing``).

Every complete example the job engine's pages print is read from the page
itself (never a copy), written as a package and run on this file's database
with no worker thread -- the inline runner's claim, execution and outcome
writes:

* ``writing-jobs.md``'s warehouse (resources and a result store) with
  ``TESTING.md``'s test of it, as the page prints it: a fake warehouse handed
  in, the export kept in its store and read back by the load;
* ``docs/jobs.md``'s shop jobs, each run once;
* ``DAGS.md``'s nightly run with ``full`` params: the sensor, both extracts,
  the load reading the run and its upstreams, the mapped publish in order,
  the branch to the full report with the delta one skipped, the join after
  the skip, and the on_finished job;
* ``ASSETS.md``'s sales assets: a day of raw orders and its totals with the
  blocking check passed, the CRM observed, the report over every day, and
  the announcement DAG.

The live-worker tests of the same pages (``test_*_page_example.py``) stay:
this file proves the inline runner runs what a worker runs.
"""

from __future__ import annotations

from datetime import UTC, datetime

from hyperdjango.database import Database
from hyperdjango.jobs import DagRunState
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.asset_store import sync_assets
from hyperdjango.jobs.stored_results import STORED_KEY
from hyperdjango.jobs.testing import materialize_inline, run_dag_inline, run_inline
from hyperdjango.testkit import override_setting

from pyjobby_tests.utils.pages import DOCS, REPO_DOCS, ExamplePage, import_example

WRITING_JOBS = ExamplePage(DOCS / "writing-jobs.md", "writing-jobs-example")
TESTING = ExamplePage(DOCS / "TESTING.md", "testing-example")
JOBS = ExamplePage(REPO_DOCS / "jobs.md", "jobs-example")
DAGS = ExamplePage(DOCS / "DAGS.md", "dags-example")
ASSETS = ExamplePage(DOCS / "ASSETS.md", "assets-example")


async def test_the_warehouse_example_and_its_test_run_as_the_pages_say(
    example, database: Database, database_url: str
):
    files = WRITING_JOBS.files()
    assert set(files) == {"warehouse/jobs.py", "warehouse/app.py"}, files
    tests = TESTING.files()
    assert set(tests) == {"warehouse/test_jobs.py"}, tests
    example({**files, **tests})
    with (
        override_setting("DATABASE_URL", database_url),
        override_setting("DEFAULT_FILE_STORAGE", "memory"),
    ):
        app_module = import_example("warehouse.app")
        test_module = import_example("warehouse.test_jobs")
        await app_module.app.db.connect()
        try:
            await test_module.test_a_day_is_exported_and_loaded()
            await test_module.test_the_nightly_schedule_loads_a_day()
        finally:
            await app_module.app.db.disconnect()
    # Every export went to the store, a pointer in each row; nothing else did.
    exports = await database.query(
        "SELECT j.result, s.id FROM jorb j JOIN jorb_stored_result s ON s.job_id = j.id "
        "WHERE j.job_name = 'wh_export' ORDER BY j.id"
    )
    assert [e["result"] for e in exports] == [{STORED_KEY: e["id"]} for e in exports]
    assert len(exports) == 3
    loads = await database.query(
        "SELECT j.result, d.trigger FROM jorb j JOIN jorb_dag d ON d.id = j.dag_id "
        "WHERE j.job_name = 'wh_load' ORDER BY j.id"
    )
    # the triggered run's load and the schedule's, driven by drive_inline
    assert [(row["result"], row["trigger"]) for row in loads] == [
        (3, "manual"),
        (3, "schedule"),
    ]
    # The warehouse was handed in, never stored as an argument.
    kwargs = [r["kwargs"] for r in await database.query("SELECT kwargs FROM jorb")]
    assert all("wh" not in k for k in kwargs), kwargs


async def test_the_shop_jobs_run_inline(example, database: Database):
    files = JOBS.files()
    example({"shop/jobs.py": files["shop/jobs.py"]})
    jobs = import_example("shop.jobs")
    assert await run_inline(jobs.SendReceipt, using=database, order_id=7) == {
        "order_id": 7
    }
    assert await run_inline(jobs.close_stale_carts, using=database) == 0


async def test_the_nightly_dag_runs_inline_as_the_page_says(
    example, database: Database
):
    example({"etl/jobs.py": DAGS.files()["etl/jobs.py"]})
    jobs = import_example("etl.jobs")
    at = datetime(2026, 11, 1, 1, tzinfo=UTC)
    run = await run_dag_inline(
        jobs.nightly, params={"full": True}, logical_at=at, using=database
    )
    assert run.state is DagRunState.FINISHED
    assert run.node_states["etl_export_landed"] == "finished"  # the sensor held
    window = {"since": at.isoformat(), "until": at.isoformat()}
    assert run.result("orders") == {"source": "orders", **window}
    assert run.result("customers") == {"source": "customers", **window}
    assert run.result("etl_load") == {
        "table": "facts",
        "day": "2026-11-01",
        "full": True,
        "sources": ["orders", "customers"],
    }
    assert run.result("etl_publish") == ["published eu", "published us"]
    assert run.result("full_report") == "full: published eu, published us"
    assert run.node_states["delta_report"] == "skipped"
    assert run.result("etl_notify") == "sent"
    outcome = await database.query_one(
        "SELECT state, result FROM jorb WHERE job_name = 'etl_outcome'"
    )
    assert outcome["state"] == "finished"
    assert outcome["result"] == f"etl.nightly run {run.dag_id}: finished"


async def test_the_sales_assets_materialize_inline_as_the_page_says(
    example, database: Database
):
    example({"sales/assets.py": ASSETS.files()["sales/assets.py"]})
    assets = import_example("sales.assets")
    (day,) = await materialize_inline(
        ["raw_orders", "orders_daily"], partitions=["2026-11-01"], using=database
    )
    assert day.state is DagRunState.FINISHED
    assert set(day.node_states.values()) == {"finished"}  # the check node too
    assert len(day.node_states) == 3
    events = {
        e["asset_key"]: e
        for e in await database.query("SELECT * FROM jorb_asset_event ORDER BY id")
    }
    assert events["raw_orders"]["metadata"] == {"rows": 3}
    assert events["raw_orders"]["data_version"] == "2026-11-01:3"
    assert events["orders_daily"]["metadata"] == {"total": 60}
    assert events["orders_daily"]["check_status"] == "passed"

    # The CRM's export is an external asset, written with the rest by the
    # page's queue (sales.asset(crm_accounts)); observed through the API.
    await sync_assets(database, [assets.crm_accounts], [], queue="sales")
    await AdminAPI(database).observe_asset("crm_accounts", data_version="2026-11-01")
    (report,) = await materialize_inline(["revenue_report"], using=database)
    assert report.state is DagRunState.FINISHED
    assert await database.query_val(
        "SELECT metadata FROM jorb_asset_event WHERE asset_key = 'revenue_report'"
    ) == {"days": ["2026-11-01"]}

    announced = await run_dag_inline(assets.announce, using=database)
    assert announced.result("sales_announce") == {"trigger": "manual"}
