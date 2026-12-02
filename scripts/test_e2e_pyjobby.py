#!/usr/bin/env python3
# hyper-test: e2e
"""PyJobby as a bundled service, end to end (JobsPlan P0b).

* ``hyper setup`` builds PyJobby's schema from its models (the seed confirms
  it is the declared one), and the front's readiness says so (database +
  schema);
* the processes the registry declares for it -- worker, scheduler, monitor --
  start from this environment's console scripts, on the service's database;
* a job enqueued through the client is claimed by the declared worker and
  finishes with its result;
* the web surfaces are the front's, behind the platform's sign-in: an
  anonymous caller is refused (401 for the API and the scrape, a redirect to
  the sign-in page for a page), the seeded viewer reads and cannot act (403),
  the seeded operator reads the finished job through the API and acts, and
  the scrape carries PyJobby's series (its collectors bound at startup);
  the job's attempt log -- the line it logged, written by the declared
  worker -- reads back through the API, the job, DAG, backfill and asset
  catalog pages render for the viewer, and acting on a run or an asset is the
  operator's.
* `hyper jobs web` and `hyper jobs ws` boot alone, each serving its
  part only, and a platform API key reads and acts on the API and opens the
  feed with no session.

Usage:
    uv run hyper-test e2e_pyjobby
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.conf import scrape_authorization  # noqa: E402
from hyperdjango.jobs import db as pjdb  # noqa: E402
from hyperdjango.jobs.client import JobClient  # noqa: E402
from hyperdjango.services_registry import get_service  # noqa: E402
from hyperdjango.services_runner import (  # noqa: E402
    RunningProcess,
    start_process,
    stop_process,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    reads,  # noqa: E402
    run_main,
)

PORT = TEST_PORTS["pyjobby"]
#: The front's /metrics is gated by the platform scrape token; the server is
#: started with it and the scrape presents it, as Prometheus does.
SCRAPE_TOKEN = "pyjobby-e2e-scrape-token-0123456789"
APP = service_app("pyjobby")
SEED = service_seed("pyjobby")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()


def service_env() -> dict[str, str]:
    """The environment the service's processes get: its database, and no
    platform locator that would outrank it."""
    # env-boundary: the environment handed to the service's subprocesses.
    env = dict(os.environ)
    env.pop("HYPER_DATABASE_URL", None)
    env["DATABASE_URL"] = DB_URL
    return env


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def enqueue_and_wait() -> tuple[int, object]:
    database = await pjdb.open_database(DB_URL, min_size=1, max_size=4)
    try:
        client = JobClient(database)
        job_id = await client.enqueue(
            "services.pyjobby.demo_jobs.EchoJob", message="hello from the e2e"
        )
        return job_id, await client.wait_for_result(job_id, timeout=60)
    finally:
        await database.disconnect()


def signed_in(base_url: str, username: str) -> Session:
    """A browser session signed in as a seeded account (the login page
    first: it issues the CSRF cookie the sign-in post echoes)."""
    session = Session(base_url)
    session.get("/auth/login")
    session.post(
        "/auth/login", {"username": username, "password": SEED_PASSWORD}
    ).expect(200)
    return session


def check_web_surfaces(base_url: str, job_id: int) -> None:
    """Who may use the front, on the real native server."""
    anonymous = Session(base_url)
    check(
        "an anonymous API call is refused 401",
        anonymous.get("/api/jobs").status == 401,
    )
    check(
        "a scrape without the scrape token is the unified 404",
        anonymous.get("/metrics").status == 404,
    )
    page = anonymous.get("/jobs")
    check(
        "an anonymous page is sent to the sign-in page",
        page.status in (302, 303) and "/auth/login" in page.headers.get("location", ""),
        f"{page.status} {page.headers}",
    )

    viewer = signed_in(base_url, "viewer")
    check("the viewer reads the jobs page", viewer.get("/jobs").status == 200)
    check(
        "the viewer cannot act (403)",
        viewer.post("/api/queues/default/pause").status == 403,
    )

    operator = signed_in(base_url, "operator")
    job = operator.get(f"/api/jobs/{job_id}").expect(200)
    check(
        "the operator reads the finished job through the API",
        reads.field(job, "state", str) == "finished",
        repr(job),
    )
    paused = operator.post("/api/queues/e2e_paused/pause").expect(200)
    check("the operator acts (pauses a queue)", reads.field(paused, "paused", bool))
    logs = viewer.get(f"/api/jobs/{job_id}/logs").expect(200)
    check(
        "the job's attempt log holds the line it logged, written by the worker",
        reads.field(logs, "attempt", int) == 1
        and [reads.field(line, "message", str) for line in reads.objs(logs, "entries")]
        == ["echoing 1 argument(s)"],
        repr(logs)[:300],
    )
    check(
        "the job's page, the DAGs and the backfills pages render for the viewer",
        viewer.get(f"/jobs/{job_id}").status == 200
        and viewer.get("/dags").status == 200
        and viewer.get("/backfills").status == 200,
    )
    check(
        "the viewer cannot act on runs (403)",
        viewer.post("/api/dag-runs/1/cancel", {}).status == 403,
    )
    check(
        "the asset catalog renders for the viewer, and its acts are the operator's",
        viewer.get("/assets").status == 200
        and viewer.get("/api/assets").status == 200
        and viewer.post("/api/assets/materialize", {"keys": ["x"]}).status == 403,
    )
    scrape = anonymous.get(
        "/metrics", headers={"authorization": scrape_authorization(SCRAPE_TOKEN)}
    )
    check(
        "the scrape, presenting the platform's scrape token, carries the jobs series",
        scrape.status == 200 and "hyperdjango_jobs_" in scrape.body,
        scrape.body[:200],
    )
    check_live_feed(base_url, anonymous, viewer, operator, job_id)


def check_live_feed(
    base_url: str,
    anonymous: Session,
    viewer: Session,
    operator: Session,
    job_id: int,
) -> None:
    """The live dashboard on the native server: the upgrade is decided
    before the 101, and the event contract holds over the real socket."""
    refused = anonymous.websocket("/ws")
    check(
        "an anonymous upgrade is refused 401 before the handshake",
        refused.status_code == 401 and not refused.connected,
        repr(refused.status_code),
    )
    check(
        "the dashboard page is served behind the sign-in",
        anonymous.get("/live").status in (302, 303)
        and viewer.get("/live").status == 200,
    )

    ws = viewer.websocket("/ws")
    try:
        welcome = reads.obj(ws.recv_json(), "")
        check(
            "a signed-in viewer is admitted and greeted",
            ws.connected and reads.field(welcome, "type", str) == "connected",
            repr(welcome),
        )
        ws.send_json({"type": "watch_job", "job_id": job_id})
        watching = reads.obj(ws.recv_json(), "")
        check(
            "a watch of a finished job answers with its state",
            reads.field(watching, "type", str) == "watching"
            and reads.field(watching, "data.state", str) == "finished",
            repr(watching),
        )
        ws.send_json({"type": "cancel_job", "job_id": job_id})
        denied = reads.obj(ws.recv_json(), "")
        check(
            "a viewer's socket cannot act",
            reads.field(denied, "type", str) == "error"
            and "jobs.operate" in reads.field(denied, "detail", str),
            repr(denied),
        )
    finally:
        ws.close()

    ws = operator.websocket("/ws")
    try:
        ws.recv_json()
        ws.send_json({"type": "subscribe", "channels": ["jobs"]})
        subscribed = reads.obj(ws.recv_json(), "")
        dashboard = reads.obj(
            ws.recv_until(lambda frame: reads.field(frame, "type", str) == "dashboard"),
            "",
        )
        check(
            "a subscriber receives the aggregate snapshot from the feed's poll",
            reads.field(subscribed, "type", str) == "subscribed"
            and reads.has(dashboard, "data.totals"),
            repr(dashboard)[:200],
        )
    finally:
        ws.close()


def command_source(*argv: str) -> str:
    """An AppRunner program that IS the command: `hyper <argv>` through the
    platform CLI, serving until the runner stops it."""
    words = ", ".join(repr(word) for word in ("hyper", *argv))
    return (
        f"import sys\nfrom hyperdjango.cli import main\nsys.argv = [{words}]\nmain()\n"
    )


def check_standalone_servers() -> None:
    """`hyper jobs web` and `hyper jobs ws`, each booted alone on the
    native server against the service's database: each serves its part and
    not the other's, answers its probes, admits a platform API key (minted on
    the web server by a signed-in operator) on the API and on the feed's
    upgrade, and the ws server polls at its --snapshot-interval-seconds."""
    env = {"HYPER_DATABASE_URL": DB_URL, "HYPER_TELEMETRY_SCRAPE_TOKEN": SCRAPE_TOKEN}
    web_port, ws_port = TEST_PORTS["jobs_web"], TEST_PORTS["jobs_ws"]
    with (
        AppRunner(
            app_source=command_source(
                "jobs", "web", "--host", "127.0.0.1", "--port", str(web_port)
            ),
            port=web_port,
            readiness_path="/ready",
            env=env,
        ) as web,
        AppRunner(
            app_source=command_source(
                "jobs",
                "ws",
                "--host",
                "127.0.0.1",
                "--port",
                str(ws_port),
                "--snapshot-interval-seconds",
                "0.5",
            ),
            port=ws_port,
            readiness_path="/ready",
            env=env,
        ) as ws,
    ):
        anonymous_web = Session(web.url())
        check(
            "the web server is ready (database and schema) and serves the API",
            anonymous_web.get("/ready").status == 200
            and anonymous_web.get("/api/jobs").status == 401,
        )
        check(
            "the web server does not serve the feed",
            anonymous_web.get("/api/live").status == 404
            and anonymous_web.get("/live").status == 404,
        )
        anonymous_ws = Session(ws.url())
        check(
            "the ws server is ready, its dashboard at / behind the sign-in",
            anonymous_ws.get("/health").status == 200
            and anonymous_ws.get("/").status in (302, 303),
        )
        check(
            "the ws server does not serve the admin",
            anonymous_ws.get("/api/jobs").status == 404,
        )

        operator = signed_in(web.url(), "operator")
        minted = operator.post("/api/keys", {"name": "e2e"}).expect(201)
        key = reads.field(minted, "key", str)
        bearer = {"Authorization": f"Bearer {key}"}
        script = Session(web.url())
        check(
            "an operator's key reads the API with no session",
            script.get("/api/queues", headers=bearer).status == 200,
        )
        paused = Session(web.url()).post("/api/queues/e2e_keyed/pause", headers=bearer)
        check(
            "an operator's key acts with no session and no CSRF token",
            paused.status == 200,
            f"{paused.status} {paused.body[:200]}",
        )

        feed = Session(ws.url()).websocket("/ws", headers=bearer)
        try:
            welcome = reads.obj(feed.recv_json(), "")
            check(
                "the ws server admits the key before the 101",
                feed.connected and reads.field(welcome, "type", str) == "connected",
                repr(welcome),
            )
        finally:
            feed.close()
        forged = Session(ws.url()).websocket(
            "/ws", headers={"Authorization": "Bearer sk_jobs_forged"}
        )
        check(
            "a forged key is refused 401 before the handshake",
            forged.status_code == 401 and not forged.connected,
            repr(forged.status_code),
        )
        viewer = signed_in(ws.url(), "viewer")
        live = viewer.get("/api/live").expect(200)
        check(
            "the ws server polls at its --snapshot-interval-seconds",
            reads.field(live, "snapshot_interval_seconds", float) == 0.5,
            repr(live),
        )


def main() -> bool:
    print("=" * 64)
    print("pyjobby — the bundled service")
    print("=" * 64)
    if not check("database set up, PyJobby schema installed", setup_database()):
        return finish()
    service = get_service("pyjobby")
    processes: list[RunningProcess] = []
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/ready",
        env={"HYPER_TELEMETRY_SCRAPE_TOKEN": SCRAPE_TOKEN},
    ) as runner:
        ready = Session(runner.url()).get("/ready")
        check(
            "the front is ready: database and schema",
            ready.status == 200 and '"schema"' in ready.body,
            f"{ready.status} {ready.body[:200]}",
        )
        env = service_env()
        try:
            for spec in service.processes:
                processes.append(start_process(service, spec, env))
            check(
                "every declared process started (worker, scheduler, monitor)",
                [p.spec.name for p in processes] == ["worker", "scheduler", "monitor"]
                and all(p.process.poll() is None for p in processes),
                repr([(p.spec.name, p.process.poll()) for p in processes]),
            )
            job_id, result = asyncio.run(enqueue_and_wait())
            check(
                "a job enqueued through the client is finished by the declared worker",
                result == {"echo": {"message": "hello from the e2e"}},
                repr(result),
            )
            check(
                "the declared processes are still running after the job",
                all(p.process.poll() is None for p in processes),
                repr([(p.spec.name, p.process.poll()) for p in processes]),
            )
            check_web_surfaces(runner.url(), job_id)
            check_standalone_servers()
        finally:
            for live in reversed(processes):
                stop_process(live)
    check(
        "stopping them ends every one",
        all(p.process.poll() is not None for p in processes),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
