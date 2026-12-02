"""The front's two parts as servers of their own: ``hyper jobs web`` and
``hyper jobs ws``.

The original engine shipped ``pj-web`` and ``pj-ws``, separately deployable
with their own bind address. They are restored as two ``HyperApp`` servers
built the way the bundled front is built (``servers.build_server``), so
sign-in, keys and guards are the front's. What each must hold:

* the web server serves the admin -- pages, ``/api/*``, ``/api/keys``, the
  job classes' endpoints -- and not the feed;
* the ws server serves the dashboard at ``/``, the feed at ``/ws`` and its
  counters, and not the admin;
* both serve ``/health`` and the sign-in pages;
* the feed's snapshot interval is the deployment's ``snapshot_interval_seconds``
  (jobs.toml, ``JOBS_SNAPSHOT_INTERVAL_SECONDS``), a server's
  ``--snapshot-interval-seconds`` over it, and the bundled front reads the same key;
  a non-positive or non-finite interval is refused by name.

That each boots alone on the native server is the e2e's
(scripts/test_e2e_pyjobby.py, through the commands themselves).
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from hyperdjango.jobs.commandline import JobsOptions
from hyperdjango.jobs.config import ConfigError, load_jobs_config
from hyperdjango.jobs.front import FrontPart, FrontSettings
from hyperdjango.jobs.job_web import JOB_WEB_PREFIX
from hyperdjango.jobs.servers import FrontServer, build_server, serve, server_settings

from pyjobby_tests.utils.front import PASSWORD, FrontClient, FrontHarness, Role

WEB = frozenset({FrontPart.ADMIN})
WS = frozenset({FrontPart.LIVE})


def _server(
    front: FrontHarness, parts: frozenset[FrontPart], **settings
) -> FrontServer:
    """A server on the test's database (no startup runs: bound here)."""
    server = build_server(parts, FrontSettings(**settings))
    server.front.bind(front.database)
    return server


async def _signed_in(
    front: FrontHarness, server: FrontServer, role: Role
) -> FrontClient:
    username = await front.account(role)
    client = FrontClient(server.app)
    assert client.get("/auth/login").status == 200
    response = client.post(
        "/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status == 200, response.text()
    return client


@pytest.mark.asyncio
async def test_the_web_server_serves_the_admin_and_not_the_feed(front: FrontHarness):
    server = _server(front, WEB)
    anonymous = FrontClient(server.app)
    assert anonymous.get("/health").status == 200
    assert anonymous.get("/api/jobs").status == 401
    assert anonymous.get("/api/keys").status == 401
    assert anonymous.get(f"{JOB_WEB_PREFIX}/a.B").status == 401
    page = anonymous.get("/jobs")
    assert page.status in (302, 303) and "/auth/login" in page.headers["location"]
    for feed_path in ("/live", "/api/live", "/ws"):
        assert anonymous.get(feed_path).status == 404, feed_path
    viewer = await _signed_in(front, server, Role.VIEWER)
    assert viewer.get("/api/queues").status == 200
    jobs_page = viewer.get("/jobs")
    assert jobs_page.status == 200
    # No dashboard here and none named: the pages carry no Live link.
    assert 'href="/live"' not in jobs_page.text()


@pytest.mark.asyncio
async def test_the_web_server_links_to_the_feed_server_it_is_told_of(
    front: FrontHarness,
):
    server = _server(front, WEB, live_url="https://feed.example/")
    viewer = await _signed_in(front, server, Role.VIEWER)
    assert 'href="https://feed.example/"' in viewer.get("/jobs").text()


@pytest.mark.asyncio
async def test_the_ws_server_serves_the_feed_and_not_the_admin(front: FrontHarness):
    server = _server(front, WS)
    anonymous = FrontClient(server.app)
    assert anonymous.get("/health").status == 200
    assert anonymous.get("/api/live").status == 401
    dashboard = anonymous.get("/")
    assert dashboard.status in (302, 303)
    assert "/auth/login" in dashboard.headers["location"]
    for admin_path in ("/api/jobs", "/api/queues", "/jobs", "/api/keys", "/live"):
        assert anonymous.get(admin_path).status == 404, admin_path
    assert anonymous.get(f"{JOB_WEB_PREFIX}/a.B").status == 404
    viewer = await _signed_in(front, server, Role.VIEWER)
    page = viewer.get("/")
    assert page.status == 200
    assert "WS_URL" in page.text()
    live = viewer.get("/api/live")
    assert live.status == 200, live.text()
    assert live.json()["status"] == "healthy"


@pytest.mark.asyncio
async def test_the_ws_server_admits_a_signed_in_socket(front: FrontHarness):
    server = _server(front, WS)
    viewer = await _signed_in(front, server, Role.VIEWER)
    standalone = FrontHarness(
        app=server.app,
        feed=server.front.feed,
        front=server.front,
        database=front.database,
        roles=front.roles,
        settings=front.settings,
    )
    socket = await standalone.connect(viewer)
    try:
        welcome = await socket.receive()
        assert welcome is not None and welcome["type"] == "connected"
    finally:
        await standalone.close_sockets()


@pytest.mark.asyncio
async def test_the_snapshot_interval_reaches_the_feed(front: FrontHarness):
    server = _server(front, WS, snapshot_interval_seconds=0.25)
    assert server.front.feed is not None
    assert server.front.feed.snapshot_interval_seconds == 0.25
    viewer = await _signed_in(front, server, Role.VIEWER)
    assert viewer.get("/api/live").json()["snapshot_interval_seconds"] == 0.25


def test_the_interval_comes_from_the_file_the_environment_and_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "jobs.toml"
    path.write_text("snapshot_interval_seconds = 2.5\n")
    options = JobsOptions(config=str(path))
    monkeypatch.delenv("JOBS_SNAPSHOT_INTERVAL_SECONDS", raising=False)
    from_file = load_jobs_config(str(path))
    assert from_file.snapshot_interval_seconds == 2.5
    assert FrontSettings.from_config(from_file).snapshot_interval_seconds == 2.5
    assert server_settings(options, from_file).snapshot_interval_seconds == 2.5
    assert (
        server_settings(
            options, from_file, snapshot_interval_seconds=0.5
        ).snapshot_interval_seconds
        == 0.5
    )
    monkeypatch.setenv("JOBS_SNAPSHOT_INTERVAL_SECONDS", "4")
    from_env = load_jobs_config(str(path))
    assert from_env.snapshot_interval_seconds == 4.0
    assert FrontSettings.from_config(from_env).snapshot_interval_seconds == 4.0


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf"])
def test_a_snapshot_interval_that_is_not_a_positive_number_is_refused(
    tmp_path: Path, bad: str
):
    path = tmp_path / "jobs.toml"
    path.write_text(f"snapshot_interval_seconds = {bad}\n")
    with pytest.raises(ConfigError, match="snapshot_interval_seconds"):
        load_jobs_config(str(path))


@pytest.mark.parametrize("bad", [0.0, -2.0, math.inf, math.nan])
def test_a_snapshot_interval_flag_out_of_range_refuses_to_start(
    tmp_path: Path, bad: float
):
    """Exit 2 (a startup precondition) and nothing served."""
    path = tmp_path / "jobs.toml"
    path.write_text("")
    assert (
        serve(
            WS,
            JobsOptions(config=str(path)),
            "127.0.0.1",
            1,
            priority_ceiling=None,
            snapshot_interval_seconds=bad,
        )
        == 2
    )


def test_the_database_flag_names_the_jobs_database(tmp_path: Path):
    path = tmp_path / "jobs.toml"
    path.write_text('[db_params]\nsslmode = "disable"\n')
    config = load_jobs_config(str(path))
    unflagged = server_settings(JobsOptions(config=str(path)), config)
    # Unflagged: the setting, resolved at startup with [db_params] merged in.
    assert unflagged.database_url == ""
    assert unflagged.db_params == {"sslmode": "disable"}
    flagged = server_settings(
        JobsOptions(config=str(path), database="postgresql://jobs@db/flag"),
        config,
    )
    assert flagged.database_url == "postgresql://jobs@db/flag"
