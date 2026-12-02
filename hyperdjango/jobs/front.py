"""The job engine's web surfaces, assembled onto a platform ``HyperApp``.

``services/pyjobby/app.py`` builds the bundled front's ``HyperApp`` -- the web
stack, the session, the API-key identity, the platform's sign-in, health and
docs -- and hands it here. :func:`install_front` adds what is the engine's, in
two parts (:class:`FrontPart`) a deployment may serve together or apart:

* ``ADMIN``: the admin's pages, JSON API and actions and the Prometheus
  scrape (:mod:`hyperdjango.jobs.web_admin`), the routes a signed-in account
  mints its API keys through (:mod:`hyperdjango.jobs.keys`), and every job
  class's own HTTP endpoint (:mod:`hyperdjango.jobs.job_web`);
* ``LIVE``: the live dashboard, its WebSocket feed and its counters
  (:mod:`hyperdjango.jobs.live_feed`).

The bundled front serves both. ``hyper jobs web`` and ``hyper jobs ws``
(:mod:`hyperdjango.jobs.servers`) each serve one, on a ``HyperApp`` built the
same way, so their sign-in, keys and guards are the front's.

The startup hook resolves the jobs database the way every jobs surface does
(``db.jobs_database_for``: a server's ``--database``, else the
``JOB_ENGINE_DATABASE_URL`` setting, else the application's own database), binds the
web admin, the job classes' endpoints, the engine's metric collectors and the
feed to it, and starts the feed's thread; the shutdown hook stops it. People
and their keys stay on the application's database (the platform's account
tables).

A test builds its own ``HyperApp`` the same way and calls the same function,
so the routes a test drives are the routes the service serves.
"""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from importlib.resources import files
from typing import Final

from hyperdjango import HyperApp
from hyperdjango.auth.key_routes import mount_user_api_key_routes
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user_api_keys import UserAPIKeyAuth
from hyperdjango.database import Database, get_db
from hyperdjango.enums import StrEnum
from hyperdjango.guard import Require

from .access import VIEW
from .config import JobsConfig
from .db import (
    DEFAULT_LIVENESS_GRACE_SECONDS,
    DEFAULT_SNAPSHOT_INTERVAL_SECONDS,
    BoundDatabase,
    ConnectParamValue,
    jobs_database_for,
)
from .enqueue_rules import DEFAULT_PRIORITY_CEILING
from .job_web import install_job_web
from .live_feed import LIVE_DASHBOARD_PATH, LiveFeed, install_live_feed
from .metrics import register_jobs_collectors, unregister_jobs_collectors
from .web_admin import WebAdminSettings, install_web_admin

# The key model's signing keys are derived from the deployment's secrets when
# its class is created: imported when a front is assembled, never by a module
# that only names the settings.
lazy from .keys import API_KEY_SCOPES, JobsUserAPIKey

#: The packaged templates, addressed through importlib.resources so they are
#: read out of the INSTALLED package. The front's template engine reads a
#: directory, so the package must be a directory on disk -- which an editable
#: install and a wheel unpacked into a virtualenv both are.
TEMPLATE_DIR: Final = str(files("hyperdjango.jobs") / "templates")


class FrontPart(StrEnum):
    """A part of the front a server serves (see the module docstring)."""

    ADMIN = "admin"
    LIVE = "live"


#: Both parts: the bundled front.
ALL_PARTS: Final = frozenset(FrontPart)


@dataclass(frozen=True, slots=True)
class FrontSettings:
    """What the deployment declares that the web surfaces judge by.

    priority_ceiling: the priority ceiling the worker fleet runs with (`hyper jobs worker
        --priority-ceiling`): the schedule form refuses a schedule above it.
    liveness_grace_seconds: seconds without a heartbeat before a worker is
        reported dead -- by the workers page, the /metrics live-worker gauge
        and the live dashboard alike, and it must be the number `hyper jobs monitor`
        sweeps with.
    snapshot_interval_seconds: seconds between the live dashboard's aggregate
        snapshots -- the feed's whole database cost: one query per interval,
        shared by every connected dashboard, none while nobody subscribes
        (``snapshot_interval_seconds`` in jobs.toml, ``JOBS_SNAPSHOT_INTERVAL_SECONDS``,
        ``hyper jobs ws --snapshot-interval-seconds``).
    database_url: the jobs database a server's ``--database`` names, used
        as given. Empty: the platform setting ``JOB_ENGINE_DATABASE_URL`` (with
        ``db_params`` merged in), else the application's database.
    live_url: where the admin pages' "Live" link goes when this server does
        not serve the dashboard itself (``hyper jobs web --live-url``);
        empty, no link.
    job_packages: the deployment's job packages (``[worker] jobs``): a job
        class inside one is served at ``/jobs/web/<job_name>``
        (imported on its first request, as a worker imports a row's class)
        beside the classes this process defined. The ``"*"`` wildcard opens
        rows, never URLs.
    """

    priority_ceiling: int = DEFAULT_PRIORITY_CEILING
    liveness_grace_seconds: float = DEFAULT_LIVENESS_GRACE_SECONDS
    snapshot_interval_seconds: float = DEFAULT_SNAPSHOT_INTERVAL_SECONDS
    database_url: str = ""
    #: The deployment's ``[db_params]`` (``JobsConfig.db_params``).
    db_params: frozendict[str, ConnectParamValue] = frozendict()
    live_url: str = ""
    job_packages: tuple[str, ...] = ()

    @staticmethod
    def from_config(config: JobsConfig) -> FrontSettings:
        """The settings a deployment's ``jobs.toml`` (and its
        ``JOBS_*`` overrides) declare."""
        return FrontSettings(
            priority_ceiling=config.priority_ceiling,
            liveness_grace_seconds=config.liveness_grace_seconds,
            snapshot_interval_seconds=config.snapshot_interval_seconds,
            db_params=config.db_params,
            job_packages=config.worker.jobs,
        )


@dataclass(slots=True, eq=False)
class Front:
    """What :func:`install_front` put on an application.

    jobs: the jobs database every route reads, bound by the startup hook
        (a test that runs no startup binds it itself).
    feed: the live feed, when the server serves ``LIVE``.
    keys: the API-key identity establisher the server admits keys through.
    """

    jobs: BoundDatabase
    feed: LiveFeed | None
    keys: UserAPIKeyAuth

    def bind(self, database: Database) -> None:
        """Read ``database`` as the jobs database: what the startup hook does,
        for a test that runs none."""
        self.jobs.bind(database)
        if self.feed is not None:
            self.feed.bind(database)


def url_path_segment(value: str | int) -> str:
    """Percent-encode a value for use as ONE URL path segment (the templates'
    ``urlpath`` filter).

    ``safe=""``, unlike the ``urlencode`` filter, which leaves ``/`` alone: a
    queue name is free-form text, and a slash left unencoded addresses a
    different route than the one the button says it does.
    """
    return urllib.parse.quote(str(value), safe="")


def configure_templates(app: HyperApp) -> None:
    """The packaged templates' engine settings.

    Autoescape is the engine's default and stays on: the pages render queue
    names, job classes, schedule names and error messages that a job's
    producer put in the database, and NOT escaping is what has to be spelled
    out (``| safe``). Undefined names are STRICT: a missing key is a bug in
    the handler, not a blank cell in an operator's dashboard. The templates
    are written for Jinja's whitespace control (``trim_blocks`` and
    ``lstrip_blocks``).
    """
    engine = app.template_engine
    engine.undefined = "strict"
    engine.trim_blocks = True
    engine.lstrip_blocks = True
    engine.add_filter("urlpath", url_path_segment)


def install_front(
    app: HyperApp,
    settings: FrontSettings,
    *,
    auth: SessionAuth,
    keys: UserAPIKeyAuth,
    feed: LiveFeed | None = None,
    parts: frozenset[FrontPart] = ALL_PARTS,
    dashboard_path: str = LIVE_DASHBOARD_PATH,
) -> Front:
    """Add the job engine's web surfaces -- ``parts`` of them -- to ``app`` (see the
    module docstring).

    ``auth`` is the server's session authentication and ``keys`` its API-key
    identity establisher (``hyperdjango.jobs.keys.front_key_auth``, installed
    by ``use_web_stack(..., identities=(keys,))``): the live feed's upgrade
    guard reads the session, or a presented key, from the handshake with
    them. ``feed`` is the live feed to serve (a test hands in one with its own
    limits); by default one judging by ``settings``. ``dashboard_path`` is
    where the dashboard page is served.
    """
    if not parts:
        raise ValueError("install_front serves at least one part")
    jobs = BoundDatabase()
    serves_live = FrontPart.LIVE in parts
    serves_admin = FrontPart.ADMIN in parts
    configure_templates(app)
    if serves_admin:
        install_web_admin(
            app,
            WebAdminSettings(
                priority_ceiling=settings.priority_ceiling,
                liveness_grace_seconds=settings.liveness_grace_seconds,
                live_url=dashboard_path if serves_live else settings.live_url,
            ),
            jobs,
        )
        mount_user_api_key_routes(
            app,
            model=JobsUserAPIKey,
            guard=(Require.authenticated(), Require.permission(VIEW)),
            scopes=API_KEY_SCOPES,
        )
        install_job_web(app, jobs, packages=settings.job_packages)

    live: LiveFeed | None = None
    if serves_live:
        live = (
            feed
            if feed is not None
            else LiveFeed(
                snapshot_interval_seconds=settings.snapshot_interval_seconds,
                priority_ceiling=settings.priority_ceiling,
                liveness_grace_seconds=settings.liveness_grace_seconds,
            )
        )
        install_live_feed(app, auth, live, keys=(keys,), dashboard_path=dashboard_path)
    front = Front(jobs=jobs, feed=live, keys=keys)

    async def start() -> None:
        # The application's database is the process default once startup has
        # connected it; the jobs database is that one unless the deployment
        # names another (connected here, once per process: one handle per
        # URL). Every hyperdjango_jobs_* series is a query over it, and the live feed
        # polls and LISTENs on it.
        database = jobs_database_for(
            get_db(), settings.db_params, explicit=settings.database_url
        )
        if not database.is_connected:
            await database.connect()
        front.bind(database)
        if serves_admin:
            register_jobs_collectors(
                database, liveness_grace_seconds=settings.liveness_grace_seconds
            )
        if live is not None:
            live.start()

    def stop() -> None:
        if live is not None:
            live.stop()
        if serves_admin:
            unregister_jobs_collectors()

    app.on_startup(start)
    app.on_shutdown(stop)
    return front


__all__ = [
    "ALL_PARTS",
    "TEMPLATE_DIR",
    "Front",
    "FrontPart",
    "FrontSettings",
    "configure_templates",
    "install_front",
    "url_path_segment",
]
