"""Scripting the front with a platform API key instead of a session.

The original admin API and WebSocket feed answered anyone; the front put
them behind the platform's sign-in and RBAC, which left a deploy script with
nothing to present but a session cookie and a CSRF token. A
:class:`~hyperdjango.jobs.keys.JobsUserAPIKey` -- minted by its owner at
``POST /api/keys``, acting as that account -- is the script's credential:

* presented as ``Authorization: Bearer`` or ``X-API-Key`` it is decided by
  the same guards a session meets: a viewer's key reads and cannot act, an
  operator's key acts, a key scoped to ``jobs.view`` cannot act;
* a request whose one credential is the key is not CSRF-checked (no browser
  attaches it on its own) -- curl posts with nothing but the key;
* the feed's upgrade admits the key before the 101 (never from the query
  string) and the socket acts as its owner;
* a forged, unknown or revoked key is refused 401 by name, on the API and on
  the upgrade alike, and never reads as anonymous; a key cannot mint or
  revoke a key.
"""

from __future__ import annotations

import pytest
from hyperdjango import Response
from hyperdjango.jobs.access import OPERATE, VIEW
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.job_web import JOB_WEB_PREFIX, JobWebContext
from hyperdjango.jobs.keys import API_KEY_PREFIX
from hyperdjango.jobs.pj import Job
from hyperdjango.request import Request

from pyjobby_tests.utils.front import FrontHarness, Role, SocketRefused

INVALID = "Invalid or revoked API key"


class KeyedWeb(Job):
    """A job class a script calls (operator by default)."""

    def task(self) -> None:
        return None

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        return Response.json({"caller": request.user.username})


async def _queued_job(client: JobClient, queue: str) -> int:
    return await client.enqueue("app.jobs.Example", queue=queue)


async def _paused(front: FrontHarness, queue: str) -> bool:
    return bool(
        await front.database.query_val(
            "SELECT COALESCE(bool_or(paused), false) FROM jorb_queue WHERE name = $1",
            queue,
        )
    )


@pytest.mark.asyncio
async def test_a_viewer_key_reads_and_cannot_act(
    front: FrontHarness, unique_queue: str
):
    minted = await front.mint_key(Role.VIEWER)
    assert minted.key.startswith(API_KEY_PREFIX)
    script = front.script(minted.key)
    assert script.get("/api/jobs").status == 200
    assert script.get("/api/queues").status == 200
    refused = script.post(f"/api/queues/{unique_queue}/pause")
    assert refused.status == 403, refused.text()
    assert refused.json()["status"] == 403
    assert not await _paused(front, unique_queue)


@pytest.mark.asyncio
async def test_an_operator_key_acts_without_a_csrf_token(
    front: FrontHarness, unique_queue: str
):
    minted = await front.mint_key(Role.OPERATOR)
    script = front.script(minted.key)
    paused = script.post(f"/api/queues/{unique_queue}/pause")
    assert paused.status == 200, paused.text()
    assert await _paused(front, unique_queue)
    resumed = front.script(minted.key, header="x-api-key").post(
        f"/api/queues/{unique_queue}/resume"
    )
    assert resumed.status == 200, resumed.text()
    assert not await _paused(front, unique_queue)


@pytest.mark.asyncio
async def test_a_key_scoped_to_reading_cannot_act(
    front: FrontHarness, unique_queue: str
):
    minted = await front.mint_key(Role.OPERATOR, scopes=(VIEW,))
    script = front.script(minted.key)
    assert script.get("/api/jobs").status == 200
    assert script.post(f"/api/queues/{unique_queue}/pause").status == 403
    assert not await _paused(front, unique_queue)


@pytest.mark.asyncio
async def test_without_a_key_or_with_a_bad_one_is_401(front: FrontHarness):
    assert front.anonymous().get("/api/jobs").status == 401
    for bad in (f"{API_KEY_PREFIX}not-a-key", "garbage"):
        refused = front.script(bad).get("/api/jobs")
        assert refused.status == 401, (bad, refused.text())
        assert refused.json()["detail"] == INVALID


@pytest.mark.asyncio
async def test_a_revoked_key_is_refused(front: FrontHarness):
    minted = await front.mint_key(Role.OPERATOR)
    script = front.script(minted.key)
    assert script.get("/api/jobs").status == 200
    revoked = minted.owner.delete(f"/api/keys/{minted.id}")
    assert revoked.status == 204, revoked.text()
    refused = script.get("/api/jobs")
    assert refused.status == 401
    assert refused.json()["detail"] == INVALID


@pytest.mark.asyncio
async def test_a_key_cannot_mint_a_key(front: FrontHarness):
    minted = await front.mint_key(Role.OPERATOR)
    refused = front.script(minted.key).post("/api/keys", json={"name": "child"})
    assert refused.status == 403, refused.text()


@pytest.mark.asyncio
async def test_a_key_cannot_revoke_a_key(front: FrontHarness):
    """A key scoped to reading passes the key routes' reader guard, and
    revoking is a write: a read-only key never ends its owner's other keys."""
    automation = await front.mint_key(Role.OPERATOR)
    response = automation.owner.post(
        "/api/keys", json={"name": "reader", "scopes": [VIEW]}
    )
    assert response.status == 201, response.text()
    reader = response.json()["key"]
    refused = front.script(reader).delete(f"/api/keys/{automation.id}")
    assert refused.status == 403, refused.text()
    assert front.script(automation.key).get("/api/jobs").status == 200


@pytest.mark.asyncio
async def test_a_key_reaches_a_job_classes_endpoint_as_its_owner(
    front: FrontHarness,
):
    operator = await front.mint_key(Role.OPERATOR)
    response = front.script(operator.key).post(f"{JOB_WEB_PREFIX}/{__name__}.KeyedWeb")
    assert response.status == 200, response.text()
    assert response.json()["caller"].startswith("u")
    viewer = await front.mint_key(Role.VIEWER)
    assert (
        front.script(viewer.key).get(f"{JOB_WEB_PREFIX}/{__name__}.KeyedWeb").status
        == 403
    )


@pytest.mark.asyncio
async def test_the_feed_admits_a_key_and_acts_as_its_owner(
    front: FrontHarness, job_client: JobClient, unique_queue: str
):
    job_id = await _queued_job(job_client, unique_queue)
    viewer = await front.mint_key(Role.VIEWER)
    socket = await front.connect_with_key(viewer.key)
    welcome = await socket.receive()
    assert welcome is not None and welcome["type"] == "connected"
    await socket.send_json({"type": "cancel_job", "job_id": job_id})
    denied = await socket.receive()
    assert denied is not None and denied["type"] == "error"
    assert "jobs.operate" in denied["detail"]

    operator = await front.mint_key(Role.OPERATOR)
    acting = await front.connect_with_key(operator.key)
    await acting.receive()
    await acting.send_json({"type": "cancel_job", "job_id": job_id})
    cancelled = await acting.receive()
    assert cancelled is not None and cancelled["type"] == "job_cancelled", cancelled
    assert (
        await front.database.query_val(
            "SELECT state::text FROM jorb WHERE id = $1", job_id
        )
        == "cancelled"
    )


@pytest.mark.asyncio
async def test_the_feed_refuses_a_bad_key_before_the_upgrade(front: FrontHarness):
    for bad in (f"{API_KEY_PREFIX}not-a-key", "garbage"):
        with pytest.raises(SocketRefused) as refused:
            await front.connect_with_key(bad)
        assert refused.value.status == 401
    minted = await front.mint_key(Role.OPERATOR)
    assert minted.owner.delete(f"/api/keys/{minted.id}").status == 204
    with pytest.raises(SocketRefused) as revoked:
        await front.connect_with_key(minted.key)
    assert revoked.value.status == 401


@pytest.mark.asyncio
async def test_the_feed_refuses_a_key_that_may_not_read(front: FrontHarness):
    """An operator's key scoped to acting alone does not carry the read the
    feed asks for: the scope narrows the owner's permissions."""
    minted = await front.mint_key(Role.OPERATOR, scopes=(OPERATE,))
    with pytest.raises(SocketRefused) as refused:
        await front.connect_with_key(minted.key)
    assert refused.value.status == 403


@pytest.mark.asyncio
async def test_the_feed_never_reads_a_key_from_the_query_string(front: FrontHarness):
    minted = await front.mint_key(Role.OPERATOR)
    with pytest.raises(SocketRefused) as refused:
        await front.connect_with_headers({}, query_string=f"api_key={minted.key}")
    assert refused.value.status == 401


@pytest.mark.asyncio
async def test_sessions_keep_working_beside_keys(front: FrontHarness):
    client = await front.client(Role.VIEWER)
    assert client.get("/api/jobs").status == 200
    socket = await front.connect(client)
    welcome = await socket.receive()
    assert welcome is not None and welcome["type"] == "connected"
