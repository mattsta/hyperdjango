"""Operating runs and jobs on the front: the REST endpoints and the pages.

- every acting verb the CLI has is an endpoint behind ``jobs.operate``: an
  anonymous caller is refused, a viewer is 403 and a key scoped to reading is
  403 -- and none of them changes anything -- while an operator (or a key
  scoped to acting) acts; a cross-site post carrying only the session cookie
  is refused by the CSRF check;
- clear, rerun, mark, cancel a run, mark a job, enqueue, rerun, fork,
  re-prioritise and re-pin a job, set a queue's and a DAG's limits (``none``
  is no limit), clear a queue, fire a schedule, retry and purge dead letters,
  read a job's logs: each does what its AdminAPI verb does, the operator's
  account recorded as the actor; a refusal is the unified 400 naming why,
  "no such" the unified 404;
- each is in the front's OpenAPI document;
- the pages: the DAG list, a DAG's grid of runs x nodes, a run's graph and
  gantt (drawn for 1 and 100 nodes, listed and paged for 1,000), a job's
  detail and its attempt logs, the backfills -- a viewer reads them and sees
  no action, an operator sees the actions.
"""

from __future__ import annotations

from hyperdjango.jobs import Job, dag, job
from hyperdjango.jobs.access import OPERATE, VIEW
from hyperdjango.jobs.attempt_logs import AttemptLog
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.run_views import MAX_GRAPH_NODES
from hyperdjango.openapi import generate_openapi

from pyjobby_tests.utils.front import FrontHarness, Role

NOBODY = "tfop_nobody"


@job(name="tfop_step")
class Step(Job):
    async def task(self, label: str = "") -> str:
        return label


@dag(name="tfop.chain", max_active_runs=2)
def chain() -> None:
    a = Step.node(node_name="a", queue=NOBODY)
    b = Step.node(node_name="b", queue=NOBODY)
    a >> b


async def _run(front: FrontHarness, queue_name: str) -> tuple[int, dict[str, int]]:
    queue = JobQueue(front.database, name=queue_name, workers=1)
    queue.dag(chain)
    await queue.sync_dags()
    dag_id = (await queue.trigger(chain)).dag_id
    rows = await front.database.query(
        "SELECT id, dag_node FROM jorb WHERE dag_id = $1", dag_id
    )
    return dag_id, {row["dag_node"]: row["id"] for row in rows}


async def _dead_lettered(client: JobClient) -> int:
    job_id = await client.enqueue("tfop_step", queue=NOBODY)
    await client.db.execute(
        "UPDATE jorb SET state = 'dead_lettered' WHERE id = $1", job_id
    )
    return job_id


async def _state(front: FrontHarness, job_id: int) -> str:
    return await front.database.query_val(
        "SELECT state FROM jorb WHERE id = $1", job_id
    )


def _acting(dag_id: int, jobs: dict[str, int], job_id: int) -> list[tuple]:
    """(method, path, body) of every acting endpoint this batch added."""
    return [
        ("POST", "/api/jobs", {"job_name": "tfop_step", "queue": NOBODY}),
        ("POST", f"/api/jobs/{job_id}/rerun", {}),
        ("POST", f"/api/jobs/{job_id}/fork", {}),
        ("POST", f"/api/jobs/{job_id}/priority", {"priority": 5}),
        ("POST", f"/api/jobs/{job_id}/app-version", {"app_version": "v2"}),
        ("POST", f"/api/jobs/{job_id}/mark", {"state": "finished"}),
        ("PATCH", f"/api/queues/{NOBODY}/limits", {"max_active_jobs": 3}),
        ("POST", f"/api/queues/{NOBODY}/purge", {}),
        ("POST", "/api/dead-letters/retry", {"all": True}),
        ("POST", "/api/dead-letters/purge", {"all": True}),
        ("POST", "/api/schedules/nope/run", None),
        ("PATCH", "/api/dags/tfop.chain/limits", {"max_active_runs": 1}),
        ("POST", f"/api/dag-runs/{dag_id}/clear", {"nodes": ["a"]}),
        ("POST", f"/api/dag-runs/{dag_id}/rerun", {}),
        ("POST", f"/api/dag-runs/{dag_id}/cancel", {}),
        ("POST", f"/api/dag-runs/{dag_id}/nodes/a/mark", {"state": "skipped"}),
    ]


async def _snapshot(front: FrontHarness) -> tuple:
    """Everything an acting endpoint could change, read back."""
    return (
        await front.database.query_val("SELECT count(*) FROM jorb"),
        await front.database.query(
            "SELECT id, state, priority, app_version FROM jorb ORDER BY id"
        ),
        await front.database.query_val("SELECT count(*) FROM jorb_queue"),
        await front.database.query_val(
            "SELECT max_active_runs FROM jorb_dag_definition WHERE name = 'tfop.chain'"
        ),
    )


async def test_nobody_but_an_operator_acts_and_nothing_changes(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    dag_id, jobs = await _run(front, unique_queue)
    job_id = await _dead_lettered(job_client)
    before = await _snapshot(front)
    viewer = await front.client(Role.VIEWER)
    reader_key = await front.mint_key(Role.OPERATOR, scopes=(VIEW,))
    reader = front.script(reader_key.key)
    anonymous = front.anonymous()
    for method, path, body in _acting(dag_id, jobs, job_id):
        assert viewer.request(method, path, json=body).status == 403, (method, path)
        assert reader.request(method, path, json=body).status == 403, (method, path)
        refused = anonymous.request(method, path, json=body)
        assert refused.status in (401, 403), (method, path, refused.status)
    assert await _snapshot(front) == before


async def test_an_operator_key_scoped_to_acting_acts(
    front: FrontHarness, unique_queue: str
):
    dag_id, jobs = await _run(front, unique_queue)
    minted = await front.mint_key(Role.OPERATOR, scopes=(OPERATE,))
    response = front.script(minted.key).post(
        f"/api/dag-runs/{dag_id}/nodes/a/mark", json={"state": "finished"}
    )
    assert response.status == 200, response.text()
    assert await _state(front, jobs["a"]) == "finished"


async def test_a_cross_site_clear_is_refused(front: FrontHarness, unique_queue: str):
    dag_id, jobs = await _run(front, unique_queue)
    operator = await front.client(Role.OPERATOR)
    forged = front.anonymous().post(
        f"/api/dag-runs/{dag_id}/cancel",
        data={"reason": "forged"},
        headers=front.forged_headers(operator),
    )
    assert forged.status == 403
    assert await _state(front, jobs["a"]) == "queued"


async def test_the_run_verbs_through_the_api(front: FrontHarness, unique_queue: str):
    dag_id, jobs = await _run(front, unique_queue)
    username = await front.account(Role.OPERATOR)
    operator = front.sign_in(username)

    marked = operator.post(
        f"/api/dag-runs/{dag_id}/nodes/a/mark",
        json={"state": "finished", "result": {"rows": 3}, "reason": "by hand"},
    )
    assert marked.status == 200, marked.text()
    assert marked.json()["previous"] == "queued"
    assert await _state(front, jobs["b"]) == "queued"
    acted = await front.database.query_one(
        "SELECT actor_id, actor_via FROM jorb_history WHERE job_id = $1 "
        "ORDER BY id DESC LIMIT 1",
        jobs["a"],
    )
    # The account (its id, never its mutable name) and how it acted.
    assert (acted["actor_id"], acted["actor_via"]) == (
        front.account_ids[username],
        "session",
    )

    cleared = operator.post(
        f"/api/dag-runs/{dag_id}/clear", json={"nodes": ["a"], "reason": "redo"}
    )
    assert cleared.status == 200, cleared.text()
    assert set(cleared.json()["nodes"]) == {"a", "b"}
    assert await _state(front, jobs["a"]) == "queued"
    assert await _state(front, jobs["b"]) == "waiting"

    refused = operator.post(f"/api/dag-runs/{dag_id}/clear", json={"nodes": ["zz"]})
    assert refused.status == 400
    assert "no node named 'zz'" in refused.json()["detail"]
    missing = operator.post("/api/dag-runs/0/rerun", json={})
    assert (missing.status, missing.json()["status"]) == (404, 404)
    empty = operator.post(f"/api/dag-runs/{dag_id}/clear", json={"nodes": []})
    assert empty.status == 400 and "nodes" in empty.json()["errors"]

    rerun = operator.post(f"/api/dag-runs/{dag_id}/rerun", json={"only_failed": True})
    assert rerun.status == 200 and rerun.json()["job_ids"] == []

    cancelled = operator.post(f"/api/dag-runs/{dag_id}/cancel", json={})
    assert cancelled.status == 200, cancelled.text()
    assert cancelled.json()["state"] == "cancelled"

    again = operator.post(f"/api/jobs/{jobs['a']}/mark", json={"state": "cancelled"})
    assert again.status == 400 and "a job is marked" in again.json()["detail"]


async def test_the_job_queue_schedule_and_dag_verbs_through_the_api(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    operator = await front.client(Role.OPERATOR)
    enqueued = operator.post(
        "/api/jobs",
        json={"job_name": "tfop_step", "queue": NOBODY, "kwargs": {"label": "x"}},
    )
    assert enqueued.status == 201, enqueued.text()
    job_id = enqueued.json()["job_id"]
    assert await _state(front, job_id) == "queued"
    bad = operator.post("/api/jobs", json={"job_name": "/etc/passwd"})
    assert bad.status == 400 and "invalid job_name" in bad.json()["detail"]

    assert (
        operator.post(f"/api/jobs/{job_id}/priority", json={"priority": 7}).status
        == 200
    )
    pinned = operator.post(
        f"/api/jobs/{job_id}/app-version", json={"app_version": "v9"}
    )
    assert pinned.status == 200
    job = await front.database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
    assert (job["priority"], job["app_version"]) == (7, "v9")
    unpinned = operator.post(
        f"/api/jobs/{job_id}/app-version", json={"app_version": None}
    )
    assert unpinned.status == 200

    dead = await _dead_lettered(job_client)
    assert operator.post(f"/api/jobs/{dead}/rerun", json={}).status == 200
    assert await _state(front, dead) == "queued"
    not_yet = operator.post(f"/api/jobs/{job_id}/rerun", json={})
    assert not_yet.status == 400
    fork = operator.post(f"/api/jobs/{job_id}/fork", json={"queue": NOBODY})
    assert fork.status == 201 and fork.json()["source_job_id"] == job_id

    limits = operator.patch(
        f"/api/queues/{unique_queue}/limits",
        json={"max_active_jobs": 4, "rate_limit": "none"},
    )
    assert limits.status == 200, limits.text()
    assert (limits.json()["max_active_jobs"], limits.json()["rate_limit"]) == (4, None)
    unlimited = operator.patch(
        f"/api/queues/{unique_queue}/limits", json={"max_active_jobs": "none"}
    )
    assert unlimited.json()["max_active_jobs"] is None
    wrong = operator.patch(
        f"/api/queues/{unique_queue}/limits", json={"max_active_jobs": "lots"}
    )
    assert wrong.status == 400 and "max_active_jobs" in wrong.json()["errors"]
    # the range is the admin verb's, which JobQueue's declaration writes through
    zero = operator.patch(
        f"/api/queues/{unique_queue}/limits", json={"max_active_jobs": 0}
    )
    assert zero.status == 400
    assert "max_active_jobs must be a positive" in zero.json()["detail"]

    await _run(front, unique_queue)
    dag_limits = operator.patch(
        "/api/dags/tfop.chain/limits", json={"max_active_runs": "none"}
    )
    assert dag_limits.status == 200 and dag_limits.json()["max_active_runs"] is None
    assert operator.patch("/api/dags/tfop.chain/limits", json={}).status == 400
    assert (
        operator.patch("/api/dags/tfop.nope/limits", json={"max_active_runs": 1}).status
        == 404
    )

    dead = await _dead_lettered(job_client)
    unnamed = operator.post("/api/dead-letters/retry", json={})
    assert unnamed.status == 400 and "all" in unnamed.json()["errors"]
    dry = operator.post(
        "/api/dead-letters/purge", json={"job_ids": [dead], "dry_run": True}
    )
    assert dry.json() == {"job_ids": [dead], "dry_run": True}
    assert await _state(front, dead) == "dead_lettered"
    retried = operator.post("/api/dead-letters/retry", json={"job_ids": [dead]})
    assert retried.json() == {"dry_run": False, "taken": [dead], "refused": []}

    cleared = operator.post(f"/api/queues/{NOBODY}/purge", json={})
    assert cleared.status == 200 and cleared.json()["deleted"] >= 1

    schedule = operator.post(
        "/api/schedules",
        data={"name": "tfop-now", "job_name": "tfop_step", "cron": "0 3 * * *",
              "queue": NOBODY},
    )  # fmt: skip
    assert schedule.status == 201, schedule.text()
    fired = operator.post("/api/schedules/tfop-now/run")
    assert fired.status == 200, fired.text()
    assert await _state(front, fired.json()["job_id"]) == "queued"
    assert operator.post("/api/schedules/nope/run").status == 404


async def test_a_jobs_logs_through_the_api(front: FrontHarness, job_client: JobClient):
    job_id = await job_client.enqueue("tfop_step", queue=NOBODY)
    log = AttemptLog(job_id=job_id, attempt=1, max_lines=2)
    for i in range(3):
        log.note("INFO", f"line {i}")
    await log.write(front.database)
    viewer = await front.client(Role.VIEWER)
    page = viewer.get(f"/api/jobs/{job_id}/logs")
    assert page.status == 200, page.text()
    body = page.json()
    assert (body["attempt"], body["dropped"]) == (1, 1)
    assert [line["message"] for line in body["entries"]] == ["line 1", "line 2"]
    assert body["next_after"] == 3
    after = viewer.get(f"/api/jobs/{job_id}/logs?after=2").json()
    assert [line["seq"] for line in after["entries"]] == [3]
    caught_up = viewer.get(
        f"/api/jobs/{job_id}/logs?after={after['next_after']}"
    ).json()
    assert (caught_up["entries"], caught_up["next_after"]) == ([], 3)
    html = viewer.get(f"/api/jobs/{job_id}/logs?format=html").text()
    assert "1 earlier line(s) dropped" in html and "line 2" in html
    assert viewer.get("/api/jobs/0/logs").status == 404
    assert viewer.get(f"/api/jobs/{job_id}/logs?limit=0").status == 400


async def test_every_new_route_is_in_the_openapi_document(front: FrontHarness):
    paths = generate_openapi(front.app)["paths"]
    for path, method in (
        ("/api/jobs", "post"),
        ("/api/jobs/{job_id}/rerun", "post"),
        ("/api/jobs/{job_id}/fork", "post"),
        ("/api/jobs/{job_id}/priority", "post"),
        ("/api/jobs/{job_id}/app-version", "post"),
        ("/api/jobs/{job_id}/mark", "post"),
        ("/api/jobs/{job_id}/logs", "get"),
        ("/api/queues/{queue}/limits", "patch"),
        ("/api/queues/{queue}/purge", "post"),
        ("/api/dead-letters/retry", "post"),
        ("/api/dead-letters/purge", "post"),
        ("/api/schedules/{name}/run", "post"),
        ("/api/dags/{name}/limits", "patch"),
        ("/api/dags/{name}/grid", "get"),
        ("/api/dag-runs/{dag_id}/clear", "post"),
        ("/api/dag-runs/{dag_id}/rerun", "post"),
        ("/api/dag-runs/{dag_id}/cancel", "post"),
        ("/api/dag-runs/{dag_id}/nodes/{node}/mark", "post"),
    ):
        assert method in paths.get(path, {}), (path, method, sorted(paths))
    clear = paths["/api/dag-runs/{dag_id}/clear"]["post"]
    assert "requestBody" in clear


# =============================================================================
# The pages
# =============================================================================


PAGES = ("/dags", "/backfills")


async def test_the_pages_send_an_anonymous_browser_to_sign_in(
    front: FrontHarness, unique_queue: str
):
    dag_id, jobs = await _run(front, unique_queue)
    for path in (
        *PAGES,
        "/dags/tfop.chain",
        f"/dag-runs/{dag_id}",
        f"/jobs/{jobs['a']}",
    ):
        response = front.anonymous().get(path)
        assert response.status in (302, 303), path
        assert response.headers["location"].startswith("/auth/login")


async def test_a_viewer_reads_every_page_and_sees_no_action(
    front: FrontHarness, unique_queue: str
):
    dag_id, jobs = await _run(front, unique_queue)
    viewer = await front.client(Role.VIEWER)
    for path in (
        *PAGES,
        "/dags/tfop.chain",
        f"/dag-runs/{dag_id}",
        f"/jobs/{jobs['a']}",
    ):
        assert viewer.get(path).status == 200, path
    assert viewer.get("/dags/tfop.nope").status == 404
    assert viewer.get("/dag-runs/0").status == 404
    assert "tfop.chain" in viewer.get("/api/dags?format=html").text()
    grid = viewer.get("/api/dags/tfop.chain/grid?format=html").text()
    assert f'href="/dag-runs/{dag_id}"' in grid and "st-queued" in grid
    fragment = viewer.get(f"/api/dag-runs/{dag_id}?format=html").text()
    assert "<svg" in fragment and "Clear" not in fragment and "Rerun" not in fragment
    detail = viewer.get(f"/api/jobs/{jobs['a']}/detail").text()
    assert "Mark finished" not in detail
    dag_page = viewer.get("/dags/tfop.chain").text()
    assert "Trigger a run" not in dag_page


async def test_an_operator_sees_the_actions_and_they_swap_the_run_back_in(
    front: FrontHarness, unique_queue: str
):
    dag_id, jobs = await _run(front, unique_queue)
    operator = await front.client(Role.OPERATOR)
    fragment = operator.get(f"/api/dag-runs/{dag_id}?format=html").text()
    assert "Clear only" in fragment and "Mark skipped" in fragment
    assert "Rerun failed" in fragment
    assert "Trigger a run" in operator.get("/dags/tfop.chain").text()
    # a page's button: a form post, the run's fragment answered
    swapped = operator.post(
        f"/api/dag-runs/{dag_id}/nodes/a/mark?format=html", data={"state": "finished"}
    )
    assert swapped.status == 200, swapped.text()
    assert "<svg" in swapped.text()
    assert await _state(front, jobs["a"]) == "finished"
    cleared = operator.post(
        f"/api/dag-runs/{dag_id}/clear?format=html",
        data={"nodes": "a", "downstream": "false"},
    )
    assert cleared.status == 200, cleared.text()
    assert await _state(front, jobs["a"]) == "queued"
    marked = operator.post(
        f"/api/jobs/{jobs['b']}/mark?format=html", data={"state": "skipped"}
    )
    assert marked.status == 200 and "skipped" in marked.text()


async def _anonymous_run(client: JobClient, nodes: int) -> int:
    builder = client.dag(f"tfop-{nodes}", queue=NOBODY)
    previous = None
    for i in range(nodes):
        node = builder.add("tfop_step", {}, name=f"n{i}")
        if previous is not None and i % 10:
            previous >> node
        previous = node
    await builder.execute(client)
    assert builder.dag_id is not None
    return builder.dag_id


async def test_a_run_of_1_100_and_1000_nodes_renders(
    front: FrontHarness, job_client: JobClient
):
    viewer = await front.client(Role.VIEWER)
    for nodes in (1, 100, 1000):
        dag_id = await _anonymous_run(job_client, nodes)
        fragment = viewer.get(f"/api/dag-runs/{dag_id}?format=html").text()
        if nodes <= MAX_GRAPH_NODES:
            assert fragment.count("<rect") == nodes
            assert fragment.count("<line") == nodes - 1 - (nodes - 1) // 10
        else:
            assert "<svg" not in fragment
            assert f"{nodes} nodes: too many to draw" in fragment
        rows = fragment.count('class="gantt-track"')
        assert rows == min(nodes, 100)
        assert ("next &rarr;" in fragment) is (nodes > 100)
        assert viewer.get(f"/dag-runs/{dag_id}").status == 200
    last = viewer.get(f"/api/dag-runs/{dag_id}?format=html&offset=900&limit=100").text()
    assert last.count('class="gantt-track"') == 100
    assert "next &rarr;" not in last and "&larr; previous" in last
