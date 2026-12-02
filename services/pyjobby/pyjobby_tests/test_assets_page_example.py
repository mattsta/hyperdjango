"""The complete example on ``services/pyjobby/docs/ASSETS.md`` runs as written.

The page's "A complete example" section is two files -- ``sales/assets.py`` and
``sales/app.py`` -- each a fenced block under a ``<!-- assets-example:
sales/<file> -->`` marker. This test reads those blocks from the page itself
(never a copy), writes them as a package, imports it against this file's
database and drives what the page promises:

* the queue writes the assets, their edges and the blocking check when it
  syncs, and the DAG with its ``on_update`` assets;
* materializing ``raw_orders`` for a day records one materialization of that
  partition on a worker, and the next scheduler pass materializes
  ``orders_daily`` for the same day through eager automation -- once, however
  many passes evaluate it -- with its blocking check passed;
* the external ``crm_accounts`` is observed, ``revenue_report`` reads every
  ``orders_daily`` day and the observation, and its materialization starts one
  ``sales.announce`` run (trigger ``automation``);
* observing ``crm_accounts`` at another data version makes the report stale;
* a missing-only backfill over two days materializes exactly those two, never
  more than two runs live, and finishes once they have.

So an API change that breaks the page's example breaks here first.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.assets import asset_registry
from hyperdjango.jobs.dags import dag_registry
from hyperdjango.jobs.registry import registry
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.testkit import override_setting

from .conftest import drive_backfill

PAGE = Path(__file__).resolve().parents[1] / "docs" / "ASSETS.md"
#: A file of the example: its marker, then the fenced block it names.
_EXAMPLE_FILE = immortal(
    re.compile(
        r"<!-- assets-example: (sales/\w+\.py) -->\n```python\n(.*?)\n```", re.DOTALL
    )
)
QUEUE = "sales"
#: The page's bound on how long a run may take on the test's worker.
RUN_TIMEOUT_SECONDS = 30.0


def example_files() -> dict[str, str]:
    """The page's example files, by path, as the page prints them."""
    files = dict(_EXAMPLE_FILE.findall(PAGE.read_text(encoding="utf-8")))
    assert set(files) == {"sales/assets.py", "sales/app.py"}, files
    return files


@pytest.fixture
def sales(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database_url: str
) -> Iterator[dict[str, ModuleType]]:
    """The example package, imported from the page against this database."""
    package = tmp_path / "sales"
    package.mkdir()
    (package / "__init__.py").write_text("")
    for path, source in example_files().items():
        (tmp_path / path).write_text(source + "\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("sales", "sales.assets", "sales.app"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    with override_setting("DATABASE_URL", database_url):
        import sales.app
        import sales.assets

        try:
            yield {"app": sales.app, "assets": sales.assets}
        finally:
            registry.forget_module("sales.assets")
            dag_registry.forget_module("sales.assets")
            asset_registry.forget_module("sales.assets")


async def _events(database: Database, key: str) -> list[dict]:
    return await database.query(
        "SELECT * FROM jorb_asset_event WHERE asset_key = $1 ORDER BY id", key
    )


async def _observe(database: Database, version: str) -> int:
    """The CRM's export of ``version``, observed through the admin API (what
    ``hyper jobs assets observe crm_accounts --data-version`` does)."""
    return await AdminAPI(database).observe_asset("crm_accounts", data_version=version)


async def _wait_until(predicate, what: str) -> None:
    """Poll ``predicate`` (an awaitable factory) until it holds."""
    deadline = time.monotonic() + RUN_TIMEOUT_SECONDS
    while not await predicate():
        assert time.monotonic() < deadline, f"never: {what}"
        await asyncio.sleep(0.1)


async def test_the_complete_example_runs_as_the_page_says(
    sales: dict[str, ModuleType], database: Database, live_worker, job_client
):
    app_module = sales["app"]
    queue = app_module.sales
    await app_module.app.db.connect()
    try:
        synced = await queue.sync_assets()
        assert synced.created == (
            "crm_accounts",
            "raw_orders",
            "orders_daily",
            "revenue_report",
        )
        assert (await queue.sync_dags()).created == ("sales.announce",)
        edges = await database.query(
            "SELECT asset_key, upstream_key, mapping FROM jorb_asset_dependency "
            "ORDER BY asset_key, upstream_key"
        )
        assert [tuple(e.values()) for e in edges] == [
            ("orders_daily", "raw_orders", "identity"),
            ("revenue_report", "crm_accounts", "all"),
            ("revenue_report", "orders_daily", "all"),
        ]
        assert await database.query_val(
            "SELECT blocking FROM jorb_asset_check WHERE name = 'totals_are_positive'"
        )
        assert await database.query_val(
            "SELECT on_update_assets FROM jorb_dag_definition WHERE name = 'sales.announce'"
        ) == ["revenue_report"]
        await live_worker(qname=QUEUE)
        scheduler = Scheduler(database)

        # A day of raw orders, then orders_daily for it through eager automation.
        dag_id = await queue.materialize("raw_orders", partition="2026-11-01")
        assert await job_client.wait_for_dag(dag_id, timeout=RUN_TIMEOUT_SECONDS)
        (raw,) = await _events(database, "raw_orders")
        assert raw["asset_partition"] == "2026-11-01"
        assert raw["metadata"] == {"rows": 3} and raw["data_version"] == "2026-11-01:3"
        assert await scheduler.evaluate_automations() == 1
        assert await scheduler.evaluate_automations() == 0

        async def orders_done() -> bool:
            return len(await _events(database, "orders_daily")) == 1

        await _wait_until(orders_done, "orders_daily materialized")
        (orders,) = await _events(database, "orders_daily")
        assert orders["asset_partition"] == "2026-11-01"
        assert orders["metadata"] == {"total": 60} and orders["code_version"] == "1"

        async def checked() -> bool:
            status = await database.query_val(
                "SELECT check_status FROM jorb_asset_event WHERE id = $1", orders["id"]
            )
            return status == "passed"

        await _wait_until(checked, "the blocking check passed")

        # The CRM's export, observed; the report reads it and every day.
        api_observed = await _observe(database, "2026-11-01")
        report_run = await queue.materialize("revenue_report")
        assert await job_client.wait_for_dag(report_run, timeout=RUN_TIMEOUT_SECONDS)
        (report,) = await _events(database, "revenue_report")
        assert report["metadata"] == {"days": ["2026-11-01"]}
        inputs = await database.query(
            "SELECT upstream_key, all_partitions, upstream_event_id "
            "FROM jorb_asset_event_input WHERE event_id = $1 ORDER BY upstream_key",
            report["id"],
        )
        assert [tuple(i.values()) for i in inputs] == [
            ("crm_accounts", False, api_observed),  # unpartitioned: its one
            ("orders_daily", True, orders["id"]),
        ]
        # ...and its new materialization starts one announcement.
        assert await scheduler.evaluate_automations() == 1
        announcement = await database.query_one(
            "SELECT id, trigger FROM jorb_dag WHERE name = 'sales.announce'"
        )
        assert announcement["trigger"] == "automation"
        assert await job_client.wait_for_dag(
            announcement["id"], timeout=RUN_TIMEOUT_SECONDS
        )

        # The CRM exports again with another version: the report is stale.
        await _observe(database, "2026-11-02")
        summaries = {
            s.key: s for s in await AdminAPI(database).list_assets(stale_only=True)
        }
        assert summaries["revenue_report"].stale_causes == (
            "upstream crm_accounts changed",
        )

        # A missing-only backfill over two more days: exactly those two.
        backfill = await queue.backfill_assets(
            "raw_orders",
            start=datetime(2026, 11, 2, tzinfo=UTC),
            end=datetime(2026, 11, 3, tzinfo=UTC),
            missing_only=True,
            max_active_runs=2,
        )
        row = await drive_backfill(
            database,
            queue.client,
            backfill,
            max_active_runs=2,
            timeout=RUN_TIMEOUT_SECONDS,
        )
        assert row["runs_created"] == 2
        days = [e["asset_partition"] for e in await _events(database, "raw_orders")]
        assert days == ["2026-11-01", "2026-11-02", "2026-11-03"]
    finally:
        await app_module.app.db.disconnect()
