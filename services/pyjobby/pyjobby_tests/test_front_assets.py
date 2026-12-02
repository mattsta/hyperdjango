"""The asset catalog on the front: the ``/api/assets`` routes and the pages.

- every acting route (materialize, backfill, observe, add dynamic partitions)
  is behind ``jobs.operate``: an anonymous caller is refused, a viewer and a
  key scoped to reading are 403, and none of them writes anything; an
  operator (and a key scoped to acting) acts; a cross-site post carrying only
  the session cookie is refused by the CSRF check;
- the reads answer a viewer: the catalog, one asset whole, its lineage,
  events, partitions and checks, the freshness misses; an unknown asset is the
  unified 404, a key that is no asset key the unified 400, a refused
  selection or partition the 400 naming why;
- an event's value and its inputs' value lineage, on the API and the asset
  page; an event's value read back through the EVENT
  (``/api/assets/{key}/events/{id}/value``, the page's link), after job
  retention deleted the job that wrote it -- a changed object 409, a missing
  one or no such event 404;
- every route is in the front's OpenAPI document;
- the pages: a viewer reads ``/assets`` and an asset's page and sees no
  action, an operator sees the materialize and backfill forms; an asset with
  10,000 hourly partitions pages its grid newest first, a page at a time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hyperdjango.jobs import (
    AssetContext,
    HourlyPartitions,
    MaterializeResult,
    StaticPartitions,
    asset,
)
from hyperdjango.jobs.access import OPERATE, VIEW
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.stored_results import StoredResults, sweep_stored_results
from hyperdjango.jobs.testing import materialize_inline
from hyperdjango.openapi import generate_openapi
from hyperdjango.storage import MemoryStorage
from hyperdjango.testing import TestResponse

from pyjobby_tests.utils.front import FrontHarness, Role


@asset(key="tfa_raw", partitions=StaticPartitions(["eu", "us"]), group="web")
async def tfa_raw(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(metadata={"region": ctx.asset_partition})


@asset(key="tfa_report", deps=["tfa_raw"], partitions=StaticPartitions(["eu", "us"]))
async def tfa_report(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult()


#: About 10,000 hourly partitions that have ended by now (the count the
#: test reads is the hours since this start, on the database's clock).
_HOURS_START = (datetime.now(UTC) - timedelta(hours=10_000)).replace(
    minute=0, second=0, microsecond=0
)

#: The hourly partitions that have ended at the database's now.
HOURS_SQL = "SELECT floor(extract(epoch FROM now() - $1) / 3600)::int"


@asset(key="tfa_hourly", partitions=HourlyPartitions(_HOURS_START))
async def tfa_hourly(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult()


async def _declared(front: FrontHarness, queue_name: str) -> JobQueue:
    queue = JobQueue(front.database, name=queue_name, workers=1)
    for declared in (tfa_raw, tfa_report, tfa_hourly):
        queue.asset(declared)
    await queue.sync_assets()
    return queue


def _acting() -> list[tuple[str, str, dict]]:
    return [
        ("POST", "/api/assets/materialize", {"keys": ["tfa_raw"], "partition": "eu"}),
        (
            "POST",
            "/api/assets/backfills",
            {"keys": ["tfa_raw"], "partitions": ["eu", "us"]},
        ),
        ("POST", "/api/assets/tfa_raw/observations", {"partition": "eu"}),
        ("POST", "/api/asset-partitions/tfa_dyn", {"keys": ["a"]}),
    ]


async def _counts(front: FrontHarness) -> tuple[int, int, int, int]:
    return (
        await front.database.query_val("SELECT count(*) FROM jorb_dag"),
        await front.database.query_val("SELECT count(*) FROM jorb_backfill"),
        await front.database.query_val("SELECT count(*) FROM jorb_asset_event"),
        await front.database.query_val("SELECT count(*) FROM jorb_asset_partition"),
    )


async def test_nobody_but_an_operator_acts_on_assets(
    front: FrontHarness, unique_queue: str
):
    await _declared(front, unique_queue)
    viewer = await front.client(Role.VIEWER)
    reader = front.script((await front.mint_key(Role.OPERATOR, scopes=(VIEW,))).key)
    anonymous = front.anonymous()
    for method, path, body in _acting():
        assert viewer.request(method, path, json=body).status == 403, path
        assert reader.request(method, path, json=body).status == 403, path
        assert anonymous.request(method, path, json=body).status in (401, 403), path
    assert await _counts(front) == (0, 0, 0, 0)
    operator = front.script(
        (await front.mint_key(Role.OPERATOR, scopes=(OPERATE,))).key
    )
    for method, path, body in _acting():
        response = operator.request(method, path, json=body)
        assert response.status in (200, 201), (path, response.text())
    runs, backfills, events, partitions = await _counts(front)
    assert runs >= 2 and backfills == 1 and events == 1 and partitions == 1


async def test_a_cross_site_materialize_is_refused(
    front: FrontHarness, unique_queue: str
):
    await _declared(front, unique_queue)
    operator = await front.client(Role.OPERATOR)
    forged = front.anonymous().post(
        "/api/assets/materialize",
        data={"keys": "tfa_raw", "partition": "eu"},
        headers=front.forged_headers(operator),
    )
    assert forged.status == 403
    assert await front.database.query_val("SELECT count(*) FROM jorb_dag") == 0


async def test_the_reads_and_the_refusals(front: FrontHarness, unique_queue: str):
    await _declared(front, unique_queue)
    operator = await front.client(Role.OPERATOR)
    made = operator.post(
        "/api/assets/materialize",
        json={"keys": ["tfa_raw", "tfa_report"], "partition": "us"},
    )
    assert made.status == 201, made.text()
    dag_id = made.json()["dag_id"]
    nodes = await front.database.query(
        "SELECT dag_node FROM jorb WHERE dag_id = $1 ORDER BY dag_node", dag_id
    )
    assert [n["dag_node"] for n in nodes] == ["tfa_raw", "tfa_report"]
    observed = operator.post(
        "/api/assets/tfa_raw/observations",
        json={"partition": "eu", "data_version": "v9", "metadata": {"rows": 2}},
    )
    assert observed.status == 201 and observed.json()["event_id"] > 0

    viewer = await front.client(Role.VIEWER)
    catalog = {a["key"]: a for a in viewer.get("/api/assets").json()}
    assert set(catalog) == {"tfa_raw", "tfa_report", "tfa_hourly"}
    assert catalog["tfa_raw"]["partitions_total"] == 2
    assert catalog["tfa_hourly"]["partitions_total"] >= 10_000
    detail = viewer.get("/api/assets/tfa_raw").json()
    assert detail["lineage"]["downstream"] == ["tfa_report"]
    assert [e["kind"] for e in detail["events"]] == ["observation"]
    assert detail["events"][0]["metadata"] == {"rows": 2}
    lineage = viewer.get("/api/assets/tfa_report/lineage?downstream=false").json()
    assert lineage["upstream"] == ["tfa_raw"]
    events = viewer.get("/api/assets/tfa_raw/events?partition=eu").json()["results"]
    assert [e["data_version"] for e in events] == ["v9"]
    again = operator.post(
        "/api/assets/tfa_raw/observations",
        json={"partition": "eu", "data_version": "v10", "metadata": {}},
    )
    assert again.status == 201, again.text()
    first = viewer.get("/api/assets/tfa_raw/events?partition=eu&limit=1").json()
    assert [e["data_version"] for e in first["results"]] == ["v10"]
    assert isinstance(first["next_cursor"], str)
    second = viewer.get(
        f"/api/assets/tfa_raw/events?partition=eu&limit=1&cursor={first['next_cursor']}"
    ).json()
    assert [e["data_version"] for e in second["results"]] == ["v9"]
    assert second["next_cursor"] is None
    # A cursor is signed for its asset and partition: on another asset's
    # listing it is refused by name (400), never that listing's first page.
    elsewhere = viewer.get(
        f"/api/assets/tfa_report/events?limit=1&cursor={first['next_cursor']}"
    )
    assert elsewhere.status == 400, elsewhere.text()
    assert "cursor signature" in elsewhere.json()["detail"]
    garbage = viewer.get("/api/assets/tfa_raw/events?limit=1&cursor=garbage")
    assert garbage.status == 400 and "cursor malformed" in garbage.json()["detail"]
    assert viewer.get("/api/assets/tfa_raw/checks").json() == []
    assert viewer.get("/api/asset-freshness-misses").json() == []
    partitions = viewer.get("/api/assets/tfa_raw/partitions").json()
    assert {p["partition"]: p["status"] for p in partitions["partitions"]} == {
        "eu": "missing",
        "us": "materializing",
    }

    assert viewer.get("/api/assets/tfa_nope").status == 404
    assert viewer.get("/api/assets/bad%20key").status == 400
    refused = operator.post(
        "/api/assets/materialize", json={"keys": ["tfa_raw"], "partition": "asia"}
    )
    assert refused.status == 400 and "asia" in refused.json()["detail"]
    unpartitioned = operator.post("/api/assets/materialize", json={"keys": ["tfa_raw"]})
    assert unpartitioned.status == 400
    assert "name the partition" in unpartitioned.json()["detail"]
    mixed = operator.post(
        "/api/assets/materialize",
        json={"keys": ["tfa_raw", "tfa_hourly"], "partition": "eu"},
    )
    assert mixed.status == 400 and "partitioned differently" in mixed.json()["detail"]
    unknown = operator.post("/api/assets/materialize", json={"keys": ["tfa_nope"]})
    assert unknown.status == 404


async def test_every_asset_route_is_in_the_openapi_document(front: FrontHarness):
    paths = generate_openapi(front.app)["paths"]
    for path, method in (
        ("/api/assets", "get"),
        ("/api/assets/{key}", "get"),
        ("/api/assets/{key}/lineage", "get"),
        ("/api/assets/{key}/events", "get"),
        ("/api/assets/{key}/events/{event_id}/value", "get"),
        ("/api/assets/{key}/partitions", "get"),
        ("/api/assets/{key}/checks", "get"),
        ("/api/asset-freshness-misses", "get"),
        ("/api/assets/materialize", "post"),
        ("/api/assets/backfills", "post"),
        ("/api/assets/{key}/observations", "post"),
        ("/api/asset-partitions/{name}", "post"),
    ):
        assert method in paths.get(path, {}), (path, method)


async def test_the_pages_for_a_viewer_and_an_operator(
    front: FrontHarness, unique_queue: str
):
    await _declared(front, unique_queue)
    for path in ("/assets", "/assets/tfa_raw"):
        response = front.anonymous().get(path)
        assert response.status in (302, 303), path
    viewer = await front.client(Role.VIEWER)
    assert viewer.get("/assets").status == 200
    page = viewer.get("/assets/tfa_raw").text()
    assert "Asset tfa_raw" in page and "Materialize" not in page
    assert viewer.get("/assets/tfa_nope").status == 404
    table = viewer.get("/api/assets?format=html").text()
    assert 'href="/assets/tfa_raw"' in table
    detail = viewer.get("/api/assets/tfa_raw?format=html").text()
    assert 'href="/assets/tfa_report"' in detail
    operator = await front.client(Role.OPERATOR)
    operator_page = operator.get("/assets/tfa_raw").text()
    assert "Materialize" in operator_page and "Backfill" in operator_page


@asset(key="tfa_value")
async def tfa_value(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value={"rows": [1, 2]})


@asset(key="tfa_from_value", ins={"doc": "tfa_value"})
async def tfa_from_value(
    ctx: AssetContext, doc: dict[str, list[int]]
) -> MaterializeResult:
    return MaterializeResult(value=sum(doc["rows"]))


async def test_an_events_value_and_its_lineage_on_the_api_and_the_page(
    front: FrontHarness,
):
    (run,) = await materialize_inline(
        ["tfa_value", "tfa_from_value"], using=front.database
    )
    upstream = await front.database.query_val(
        "SELECT id FROM jorb_asset_event WHERE dag_run_id = $1 AND asset_key = $2",
        run.dag_id,
        "tfa_value",
    )
    viewer = await front.client(Role.VIEWER)
    (event,) = viewer.get("/api/assets/tfa_from_value/events").json()["results"]
    assert event["value"] == 3 and event["value_stored"] == []
    assert [(i["upstream_key"], i["value_event_id"]) for i in event["inputs"]] == [
        ("tfa_value", upstream)
    ]
    detail = viewer.get("/api/assets/tfa_from_value?format=html").text()
    assert f"tfa_value @ {upstream}, value from {upstream}" in detail
    assert '<td class="event-value"><small><code>3</code></small></td>' in detail
    # an inline value reads back through its event too
    assert (
        event["value_url"] == f"/api/assets/tfa_from_value/events/{event['id']}/value"
    )
    assert viewer.get(event["value_url"]).json() == 3


STORE = MemoryStorage()
STORED_VALUES = StoredResults(STORE, name="tfa_values", prefix="tfa/values")


@asset(key="tfa_stored", result_store=STORED_VALUES)
async def tfa_stored(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult(value={"rows": [5, 6, 7]})


@asset(key="tfa_valueless")
async def tfa_valueless(ctx: AssetContext) -> MaterializeResult:
    return MaterializeResult()


def _unified(response: TestResponse, status: int) -> str:
    """The unified error body's detail, its status checked."""
    assert response.status == status, response.text()
    body = response.json()
    assert body["status"] == status and isinstance(body["detail"], str)
    return str(body["detail"])


async def test_an_events_stored_value_reads_through_the_event_after_its_job_is_gone(
    front: FrontHarness,
):
    """The page's link used to be the materializer JOB's result: once job
    retention deleted the job, it was a 404 while the event still held the
    value. The event's own route reads it -- checked against its row (a
    changed object 409, a missing one 404), and a no-such-event 404."""
    (run,) = await materialize_inline(["tfa_stored"], using=front.database)
    event = await front.database.query_one(
        "SELECT e.id, e.job_id, s.path FROM jorb_asset_event e "
        "JOIN jorb_stored_result s ON s.asset_event_id = e.id "
        "WHERE e.dag_run_id = $1",
        run.dag_id,
    )
    url = f"/api/assets/tfa_stored/events/{event['id']}/value"
    viewer = await front.client(Role.VIEWER)
    (listed,) = viewer.get("/api/assets/tfa_stored/events").json()["results"]
    assert listed["value_url"] == url and listed["value_stored"][0]["store"] == (
        "tfa_values"
    )
    page = viewer.get("/api/assets/tfa_stored?format=html").text()
    assert f'<a href="{url}">read it</a>' in page
    assert "/api/jobs/" not in page
    # retention deletes the job: the job's result is gone, the event's is not
    await front.database.execute("DELETE FROM jorb WHERE id = $1", event["job_id"])
    await sweep_stored_results(front.database, grace_seconds=0)
    _unified(viewer.get(f"/api/jobs/{event['job_id']}/result"), 404)
    assert viewer.get(url).json() == {"rows": [5, 6, 7]}
    # the object changed: 409 naming the mismatch; gone: 404
    await STORE.delete(event["path"])
    await STORE.save(event["path"], b"[]")
    assert "its row recorded" in _unified(viewer.get(url), 409)
    await STORE.delete(event["path"])
    _unified(viewer.get(url), 404)
    # no such event of this asset (nor another asset's event): 404
    assert "has no event" in _unified(
        viewer.get("/api/assets/tfa_stored/events/999999999/value"), 404
    )
    _unified(viewer.get(f"/api/assets/tfa_value/events/{event['id']}/value"), 404)
    # an event carrying no value: null, and no link
    await materialize_inline(["tfa_valueless"], using=front.database)
    (valueless,) = viewer.get("/api/assets/tfa_valueless/events").json()["results"]
    assert valueless["value_url"] is None
    assert (
        viewer.get(f"/api/assets/tfa_valueless/events/{valueless['id']}/value").json()
        is None
    )
    assert front.anonymous().get(url).status in (401, 403)


async def test_a_10000_partition_grid_pages_newest_first(
    front: FrontHarness, unique_queue: str
):
    await _declared(front, unique_queue)
    viewer = await front.client(Role.VIEWER)
    before = await front.database.query_val(HOURS_SQL, _HOURS_START)
    first = viewer.get("/api/assets/tfa_hourly/partitions?limit=500").json()
    after = await front.database.query_val(HOURS_SQL, _HOURS_START)
    assert before <= first["total"] <= after and first["total"] >= 10_000
    assert len(first["partitions"]) == 500
    keys = [p["partition"] for p in first["partitions"]]
    assert keys == sorted(keys, reverse=True)
    total = first["total"]
    last = viewer.get(
        f"/api/assets/tfa_hourly/partitions?offset={total - 100}&limit=500"
    ).json()
    assert len(last["partitions"]) in (100, 101)
    assert last["partitions"][-1]["partition"] == _HOURS_START.isoformat(
        timespec="minutes"
    )
    grid = viewer.get(
        "/api/assets/tfa_hourly/partitions?format=html&offset=500&limit=500"
    ).text()
    assert grid.count('class="cell st-missing"') == 500
    assert "newer" in grid and "older" in grid
    assert viewer.get("/api/assets/tfa_hourly/partitions?limit=5000").status == 400
