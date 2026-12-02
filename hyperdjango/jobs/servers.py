"""The front's two parts as servers of their own: ``hyper jobs web`` and
``hyper jobs ws``.

The bundled front (``services/pyjobby/app.py``, ``hyper service run
pyjobby``) serves the web admin and the live feed from one process. A
deployment that wants them apart -- the admin on an internal host, the feed
scaled out on its own, each behind its own unit and bind address -- runs one
server per part, the way the original engine's ``pj-web`` (8081) and
``pj-ws`` (8082) were run::

    hyper jobs web --host 0.0.0.0 --port 8081 --live-url https://feed.example/
    hyper jobs ws  --host 0.0.0.0 --port 8082 --snapshot-interval-seconds 2

Each is a ``HyperApp`` built by :func:`build_server` exactly as the bundled
front is built -- the browser web stack, ``SessionAuth.from_settings()``, the
API-key identity (:mod:`hyperdjango.jobs.keys`), the platform's sign-in
routes, :func:`~hyperdjango.jobs.front.install_front` with the one part, the
health probes and the API docs -- so a session or a key that works on the
front works on either, by the same guards. The ``web`` server serves the
pages, ``/api/*``, ``/api/keys``, ``/metrics`` and the job classes' endpoints;
the ``ws`` server serves the dashboard at ``/``, the feed at ``/ws`` and its
counters at ``/api/live``. Both serve ``/health`` and ``/ready`` (the database
answers and the job engine's schema is installed) and the sign-in pages.

Both run on the native server (``HyperApp.run``) with the deployment's
configuration: ``-c/--config`` (``priority_ceiling``, ``liveness_grace_seconds``,
``snapshot_interval_seconds``, ``[db_params]``), the ``JOBS_*`` variables,
the jobs database (``--database``, else the ``JOB_ENGINE_DATABASE_URL`` setting)
and the platform's own database for the accounts. A session is signed with the deployment's ``SESSION_SIGNING_KEYS``
(else ``SECRET_KEY``), so the two servers -- and the bundled front -- read
each other's sessions when they share it and a cookie domain.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Final

from hyperdjango.commands import Option, command
from hyperdjango.conf import get_setting
from hyperdjango.logging import logger

# The application, the front and the key model are imported when a server is
# BUILT, never by `hyper jobs` listing its commands: the key model derives
# its signing keys when its class is created, and every other command starts
# without the web layer.
lazy from hyperdjango import HyperApp
lazy from hyperdjango.auth.sessions import SessionAuth
lazy from hyperdjango.auth.signin import mount_account_routes
lazy from hyperdjango.openapi import mount_docs
lazy from hyperdjango.web_stack import WebProfile, use_web_stack

from .commandline import GROUP, JobsOptions
from .config import (
    ConfigError,
    JobsConfig,
    check_snapshot_interval,
    load_deployment_config,
)
from .enqueue_rules import check_priority_range
lazy from . import schema
lazy from .front import (
    TEMPLATE_DIR,
    Front,
    FrontPart,
    FrontSettings,
    install_front,
)
lazy from .keys import front_key_auth
lazy from .live_feed import LIVE_DASHBOARD_PATH

#: The bind ports the original ``pj-web`` and ``pj-ws`` listened on.
DEFAULT_WEB_PORT: Final = 8081
DEFAULT_WS_PORT: Final = 8082
#: Where a server binds unless told otherwise: this host only.
DEFAULT_HOST: Final = "127.0.0.1"


@dataclass(frozen=True, slots=True)
class FrontServer:
    """A server :func:`build_server` built: the application to run, and what
    the front put on it (its jobs database is bound when it starts)."""

    app: HyperApp
    front: Front


def build_server(parts: frozenset[FrontPart], settings: FrontSettings) -> FrontServer:
    """A ``HyperApp`` serving ``parts`` of the front, built as the bundled
    front is (see the module docstring). The live dashboard is at ``/`` on a
    server that serves no admin pages (they own ``/``), else ``/live``."""
    app = HyperApp(title="Jobs", templates=TEMPLATE_DIR, debug=get_setting("DEBUG"))
    auth = SessionAuth.from_settings()
    keys = front_key_auth()
    use_web_stack(app, WebProfile.BROWSER, session=auth, identities=(keys,))
    mount_account_routes(app, auth=auth, templates=True, allow_register=False)
    front = install_front(
        app,
        settings,
        auth=auth,
        keys=keys,
        parts=parts,
        dashboard_path=LIVE_DASHBOARD_PATH if FrontPart.ADMIN in parts else "/",
    )

    async def schema_installed() -> bool:
        """Every job engine table and declared function exists in the jobs
        database."""
        return await schema.installed(front.jobs.database)

    app.add_health_check("schema", schema_installed)
    app.mount_health()
    mount_docs(app)
    return FrontServer(app=app, front=front)


def server_settings(
    options: JobsOptions,
    config: JobsConfig,
    *,
    priority_ceiling: int | None = None,
    snapshot_interval_seconds: float | None = None,
    live_url: str = "",
) -> FrontSettings:
    """The settings a server judges by: the deployment's (``-c``, the
    ``JOBS_*`` variables), each flag over its key, and the jobs database
    ``--database`` names (else the ``JOB_ENGINE_DATABASE_URL`` setting, resolved
    at startup). ValueError naming a flag out of range."""
    settings = FrontSettings.from_config(config)
    ceiling = (
        settings.priority_ceiling if priority_ceiling is None else priority_ceiling
    )
    check_priority_range(ceiling, "--priority-ceiling")
    interval = (
        settings.snapshot_interval_seconds
        if snapshot_interval_seconds is None
        else snapshot_interval_seconds
    )
    check_snapshot_interval(interval, "--snapshot-interval-seconds")
    return FrontSettings(
        priority_ceiling=ceiling,
        liveness_grace_seconds=settings.liveness_grace_seconds,
        snapshot_interval_seconds=interval,
        database_url=options.database or "",
        db_params=settings.db_params,
        live_url=live_url,
        job_packages=settings.job_packages,
    )


def serve(
    parts: frozenset[FrontPart],
    options: JobsOptions,
    host: str,
    port: int,
    *,
    priority_ceiling: int | None,
    snapshot_interval_seconds: float | None = None,
    live_url: str = "",
) -> int:
    """Load the deployment, build the server and run it until it is stopped;
    2 (a startup precondition) for a configuration or a flag it refuses."""
    try:
        config = load_deployment_config(options.config_path, named=options.config_named)
        settings = server_settings(
            options,
            config,
            priority_ceiling=priority_ceiling,
            snapshot_interval_seconds=snapshot_interval_seconds,
            live_url=live_url,
        )
    except (ConfigError, ValueError) as e:
        logger.error("{}", e)
        return 2
    build_server(parts, settings).app.run(host=host, port=port)
    return 0


@command(name=f"{GROUP} web")
def web(
    options: JobsOptions,
    host: Annotated[str, Option("Bind address")] = DEFAULT_HOST,
    port: Annotated[int, Option("Bind port")] = DEFAULT_WEB_PORT,
    priority_ceiling: Annotated[
        int | None,
        Option(
            "The priority ceiling this fleet's workers run with: schedules are "
            "refused above it. Unset: the deployment's priority_ceiling"
        ),
    ] = None,
    live_url: Annotated[
        str,
        Option(
            "Where the pages' Live link goes (the `hyper jobs ws` server's "
            "dashboard). Unset: no link"
        ),
    ] = "",
) -> int:
    """Serve the web admin alone: the pages, /api/*, /api/keys, /metrics and
    the job classes' endpoints, behind the platform's sign-in and API keys."""
    return serve(
        frozenset({FrontPart.ADMIN}),
        options,
        host,
        port,
        priority_ceiling=priority_ceiling,
        live_url=live_url,
    )


@command(name=f"{GROUP} ws")
def ws(
    options: JobsOptions,
    host: Annotated[str, Option("Bind address")] = DEFAULT_HOST,
    port: Annotated[int, Option("Bind port")] = DEFAULT_WS_PORT,
    priority_ceiling: Annotated[
        int | None,
        Option(
            "The priority ceiling this fleet's workers run with: "
            "set_priority refuses above it. Unset: the deployment's "
            "priority_ceiling"
        ),
    ] = None,
    snapshot_interval_seconds: Annotated[
        float | None,
        Option(
            "Seconds between aggregate dashboard snapshots: the feed's whole "
            "database cost (one query per interval, shared by every "
            "dashboard). Unset: the deployment's snapshot_interval_seconds (1 s)"
        ),
    ] = None,
) -> int:
    """Serve the live dashboard alone: the page at /, the feed at /ws and its
    counters at /api/live, behind the platform's sign-in and API keys."""
    return serve(
        frozenset({FrontPart.LIVE}),
        options,
        host,
        port,
        priority_ceiling=priority_ceiling,
        snapshot_interval_seconds=snapshot_interval_seconds,
    )


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_WEB_PORT",
    "DEFAULT_WS_PORT",
    "FrontServer",
    "build_server",
    "serve",
    "server_settings",
    "web",
    "ws",
]
