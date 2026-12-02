"""``COMING_FROM_DAGSTER.md``'s translated project runs as the page says.

The page translates a typical Dagster project into three files --
``weather/assets.py``, ``weather/app.py`` and the page's own test,
``weather/test_assets.py`` -- each a fenced block under a ``<!--
dagster-example: weather/<file> -->`` marker. This file reads them from the
page (never a copy, ``utils.pages``), writes them as a package, runs the
page's tests on this file's database with the inline runner, and then holds
what the page's prose promises beyond them:

* the asset graph is written as declared -- groups, partitions, code
  version, freshness, both automation conditions;
* the day's materializations were recorded with the fake client's data (the
  test's ``resources=`` replaced the queue's provider, handed to a function
  asset), the summary's blocking check passed, and the client was never
  stored as an argument;
* the readings' value went through its store (a pointer on the
  materialization, the row held by it) and the summary took it as a
  parameter, its materialization recorded as the input's lineage;
* the report read every summarised day;
* the export -- the IO manager -- kept its result in the store, a pointer
  in its row, and the publish received the value;
* the publishing DAG is scheduled on the report's updates.

The Dagster code on the page is a reference block with no marker: it is never
read here.
"""

from __future__ import annotations

from collections.abc import Callable

from hyperdjango.database import Database
from hyperdjango.jobs.stored_results import STORED_KEY
from hyperdjango.testkit import override_setting

from pyjobby_tests.utils.pages import DOCS, ExamplePage, import_example

DAGSTER = ExamplePage(DOCS / "COMING_FROM_DAGSTER.md", "dagster-example")


async def test_the_translated_project_runs_as_the_page_says(
    example: Callable[[dict[str, str]], None],
    database: Database,
    database_url: str,
) -> None:
    files = DAGSTER.files()
    assert set(files) == {
        "weather/assets.py",
        "weather/app.py",
        "weather/test_assets.py",
    }, files
    example(files)
    with (
        override_setting("DATABASE_URL", database_url),
        override_setting("DEFAULT_FILE_STORAGE", "memory"),
    ):
        app_module = import_example("weather.app")
        page_tests = import_example("weather.test_assets")
        await app_module.app.db.connect()
        try:
            await page_tests.test_a_day_materializes_and_passes_its_check()
            await page_tests.test_the_report_is_published()
        finally:
            await app_module.app.db.disconnect()

    # The asset graph, as declared.
    assets = {
        row["key"]: row
        for row in await database.query(
            "SELECT key, group_name, queue, code_version, partitions, "
            "freshness_max_lag_seconds, automation, automation_cron "
            "FROM jorb_asset ORDER BY key"
        )
    }
    assert set(assets) == {"raw_readings", "daily_summary", "climate_report"}
    assert {row["group_name"] for row in assets.values()} == {"weather"}
    assert {row["queue"] for row in assets.values()} == {"weather"}
    assert str(assets["raw_readings"]["automation"]) == "on_cron"
    assert assets["raw_readings"]["automation_cron"] == "0 1 * * *"
    assert str(assets["daily_summary"]["automation"]) == "eager"
    assert assets["daily_summary"]["code_version"] == "1"
    assert assets["daily_summary"]["partitions"] is not None
    assert assets["climate_report"]["partitions"] is None
    assert assets["climate_report"]["freshness_max_lag_seconds"] == 26 * 3600
    edges = {
        (row["asset_key"], row["upstream_key"])
        for row in await database.query(
            "SELECT asset_key, upstream_key FROM jorb_asset_dependency"
        )
    }
    assert edges == {
        ("daily_summary", "raw_readings"),
        ("climate_report", "daily_summary"),
    }

    # The day, materialized with the fake client's readings, its check passed.
    events = {
        row["asset_key"]: row
        for row in await database.query(
            "SELECT asset_key, asset_partition, metadata, data_version, "
            "code_version, check_status FROM jorb_asset_event ORDER BY id"
        )
    }
    assert events["raw_readings"]["asset_partition"] == "2026-11-01"
    assert events["raw_readings"]["metadata"] == {"stations": 1}
    assert events["raw_readings"]["data_version"] == "2026-11-01:1"
    assert events["daily_summary"]["metadata"] == {"mean_celsius": 20.0}
    assert events["daily_summary"]["code_version"] == "1"
    assert str(events["daily_summary"]["check_status"]) == "passed"
    assert events["climate_report"]["metadata"] == {"days": ["2026-11-01"]}
    kwargs = [r["kwargs"] for r in await database.query("SELECT kwargs FROM jorb")]
    assert all("api" not in k for k in kwargs), kwargs

    # The asset's IO manager: the readings' value in its store, a pointer on
    # the materialization; the summary took it, with that lineage.
    readings = await database.query_one(
        "SELECT e.id, e.value, s.id AS row_id, s.store, s.asset_event_id "
        "FROM jorb_asset_event e JOIN jorb_stored_result s "
        "ON s.asset_event_id = e.id WHERE e.asset_key = 'raw_readings'"
    )
    assert readings["value"] == {STORED_KEY: readings["row_id"]}
    assert readings["store"] == "weather_readings"
    summary = await database.query_one(
        "SELECT e.value, i.value_event_id FROM jorb_asset_event e "
        "JOIN jorb_asset_event_input i ON i.event_id = e.id "
        "WHERE e.asset_key = 'daily_summary'"
    )
    assert summary["value"] == {"day": "2026-11-01", "mean": 20.0}
    assert summary["value_event_id"] == readings["id"]

    # The IO manager: the export's value in the store, a pointer in its row.
    export = await database.query_one(
        "SELECT j.result, s.id, s.store FROM jorb j "
        "JOIN jorb_stored_result s ON s.job_id = j.id "
        "WHERE j.job_name = 'weather_export'"
    )
    assert export["result"] == {STORED_KEY: export["id"]}
    assert export["store"] == "weather_reports"

    # The publishing DAG is scheduled on the report's updates.
    on_update = await database.query_one(
        "SELECT on_update_assets, on_update_mode FROM jorb_dag_definition "
        "WHERE name = 'weather.publish'"
    )
    assert on_update["on_update_assets"] == ["climate_report"]
    assert str(on_update["on_update_mode"]) == "any"
