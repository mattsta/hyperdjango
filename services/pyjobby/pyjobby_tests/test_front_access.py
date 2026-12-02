"""Who may use the front: the platform's sign-in, PyJobby's two roles, CSRF.

Every PyJobby web surface used to be served anonymously (``pj-web``, bound to
localhost, "put a proxy in front"). Served by the front, each answers by the
RBAC of :mod:`hyperdjango.jobs.access`:

* an anonymous caller gets 401 from every API route, before any handler
  runs -- and nothing is written;
* ``/metrics`` is a machine's route: it answers the platform's scrape token
  (``Authorization: Scrape <token>``) whoever presents it, and is the
  unified 404 to anyone else, a signed-in operator included;
* a signed-in account holding no PyJobby role gets 403;
* ``jobs_viewer`` reads everything and acts on nothing (403, no write);
* ``jobs_operator`` reads and acts;
* an action carrying the session cookie but not the CSRF token -- a
  cross-site form in the operator's browser -- is refused 403, no write.
"""

from __future__ import annotations

import pytest
from hyperdjango.jobs.client import JobClient

from pyjobby_tests.utils.front import FrontHarness, Role

#: One read per route family, and the scrape.
READS = (
    "/api/jobs",
    "/api/queues",
    "/api/circuits",
    "/api/workers",
    "/api/workers/stats",
    "/api/dead-letters",
    "/api/stats",
    "/api/schedules",
)


async def _crashed_job(client: JobClient, queue: str) -> int:
    job_id = await client.enqueue("app.jobs.Example", queue=queue)
    await client.db.execute(
        "UPDATE jorb SET state = 'dead_lettered' WHERE id = $1", job_id
    )
    return job_id


async def _state(client: JobClient, job_id: int) -> str:
    return await client.db.query_val(
        "SELECT state::text FROM jorb WHERE id = $1", job_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", READS)
async def test_anonymous_reads_are_401(front: FrontHarness, path: str):
    response = front.anonymous().get(path)
    assert response.status == 401, (path, response.text())
    assert response.json()["status"] == 401


@pytest.mark.asyncio
async def test_anonymous_actions_are_refused_and_write_nothing(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    job_id = await _crashed_job(job_client, unique_queue)
    anonymous = front.anonymous()
    for method, path in (
        ("POST", f"/api/jobs/{job_id}/retry"),
        ("POST", f"/api/jobs/{job_id}/cancel"),
        ("DELETE", f"/api/jobs/{job_id}"),
        ("POST", f"/api/dead-letters/{job_id}/retry"),
        ("POST", f"/api/queues/{unique_queue}/pause"),
    ):
        response = anonymous.request(method, path)
        # 401 from the guard, or 403 from the CSRF check in front of it:
        # either way refused before a handler runs.
        assert response.status in (401, 403), (method, path, response.status)
    assert await _state(job_client, job_id) == "dead_lettered"
    paused = await front.database.query_val(
        "SELECT COUNT(*) FROM jorb_queue WHERE name = $1", unique_queue
    )
    assert paused == 0


@pytest.mark.asyncio
async def test_an_account_without_a_role_is_403(front: FrontHarness):
    client = await front.client(Role.NONE)
    for path in READS:
        response = client.get(path)
        assert response.status == 403, (path, response.text())


@pytest.mark.asyncio
@pytest.mark.parametrize("path", READS)
async def test_a_viewer_reads(front: FrontHarness, path: str):
    response = (await front.client(Role.VIEWER)).get(path)
    assert response.status == 200, (path, response.text())


@pytest.mark.asyncio
async def test_a_viewer_cannot_act(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    job_id = await _crashed_job(job_client, unique_queue)
    viewer = await front.client(Role.VIEWER)
    for method, path in (
        ("POST", f"/api/jobs/{job_id}/retry"),
        ("POST", f"/api/jobs/{job_id}/cancel"),
        ("DELETE", f"/api/jobs/{job_id}"),
        ("POST", f"/api/dead-letters/{job_id}/retry"),
        ("POST", f"/api/queues/{unique_queue}/pause"),
        ("POST", f"/api/queues/{unique_queue}/resume"),
        ("POST", f"/api/circuits/{unique_queue}/app.jobs.X/reset"),
    ):
        response = viewer.request(method, path)
        assert response.status == 403, (method, path, response.text())
    response = viewer.post(
        "/api/schedules",
        data={"name": "v", "job_name": "app.jobs.X", "cron": "* * * * *"},
    )
    assert response.status == 403
    assert await _state(job_client, job_id) == "dead_lettered"
    assert await front.database.query_val("SELECT COUNT(*) FROM jorb_schedule") == 0


@pytest.mark.asyncio
async def test_an_operator_acts(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    job_id = await _crashed_job(job_client, unique_queue)
    operator = await front.client(Role.OPERATOR)
    response = operator.post(f"/api/jobs/{job_id}/retry")
    assert response.status == 200, response.text()
    assert await _state(job_client, job_id) == "queued"


@pytest.mark.asyncio
async def test_a_cross_site_action_is_refused_and_writes_nothing(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    """The operator's browser on another site's page: the session cookie is
    attached, the CSRF token is not. The CSRF check refuses it."""
    job_id = await _crashed_job(job_client, unique_queue)
    operator = await front.client(Role.OPERATOR)
    forged = front.anonymous().post(
        f"/api/jobs/{job_id}/retry", headers=front.forged_headers(operator)
    )
    assert forged.status == 403, forged.text()
    assert await _state(job_client, job_id) == "dead_lettered"


PAGES = ("/", "/jobs", "/queues", "/workers", "/dead-letters", "/schedules")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PAGES)
async def test_an_anonymous_page_is_sent_to_sign_in(front: FrontHarness, path: str):
    """A browser is redirected to the sign-in page, not shown a 401 body."""
    response = front.anonymous().get(path)
    assert response.status in (302, 303), (path, response.status)
    assert response.headers["location"].startswith("/auth/login"), response.headers


@pytest.mark.asyncio
async def test_a_page_without_the_role_is_403(front: FrontHarness):
    client = await front.client(Role.NONE)
    for path in PAGES:
        assert client.get(path).status == 403, path


@pytest.mark.asyncio
async def test_a_page_names_who_is_signed_in(front: FrontHarness):
    username = await front.account(Role.VIEWER)
    body = front.sign_in(username).get("/").text()
    assert f"<span>{username}</span>" in body
    assert 'action="/auth/logout"' in body


@pytest.mark.asyncio
async def test_the_sign_in_page_renders(front: FrontHarness):
    """The platform's default page, through the front's template engine."""
    response = front.anonymous().get("/auth/login")
    assert response.status == 200
    assert "<form" in response.text()


@pytest.mark.asyncio
async def test_nobody_registers_here(front: FrontHarness):
    """Accounts are an operator's to create and grant a role: there is no
    open registration route on the front."""
    assert front.anonymous().get("/auth/register").status == 404


@pytest.mark.asyncio
async def test_the_scrape_answers_the_scrape_token_and_nothing_else(
    front: FrontHarness,
):
    """``/metrics`` is gated by the platform's scrape token, not by sign-in:
    Prometheus presents the token and holds no session."""
    anonymous = front.anonymous()
    scraped = anonymous.scrape()
    assert scraped.status == 200 and "hyperdjango_jobs_" in scraped.text(), (
        scraped.status
    )
    assert anonymous.get("/metrics").status == 404
    wrong = anonymous.get("/metrics", headers={"authorization": "Scrape not-the-token"})
    assert wrong.status == 404
