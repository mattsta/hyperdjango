"""A job class's own HTTP endpoints, served by the application serving its queue.

A :class:`~hyperdjango.jobs.pj.Job` subclass that overrides
:meth:`~hyperdjango.jobs.pj.Job.web` serves HTTP. :func:`install_job_web`
mounts every such class on an application -- the PyJobby front
(:func:`hyperdjango.jobs.front.install_front`) and any application that
``JobQueue.install(app)``\\ s -- at::

    /jobs/web/<job_name>              any method
    /jobs/web/<job_name>/<subpath>    the same handler, context.subpath

The original engine served these from a listener of each worker's own
(``[web_listen]``: a TCP or Unix socket per worker, an allowlist of class
paths, no authentication). The capability is the same -- a job class answers
HTTP addressed to it, with the class in hand -- and it is hosted by the
platform server instead, behind the platform's guards:

* an anonymous caller is refused 401 on every path, before anything else
  is said (whether the class exists included);
* a path naming no class in the job registry -- what this process defined,
  and on a front what the deployment's declared job packages register when
  they are imported (``[worker] jobs``, imported once, as a worker imports
  them at its start; never the ``"*"`` wildcard) -- or a class that does not
  override ``web``, is the unified 404. The URL is looked up, NEVER imported,
  inside the packages or out: it does not choose what module a server
  imports (the permission is asked of the class, so a lookup that imported
  would run module code for any signed-in caller);
* a caller without the class's :attr:`~hyperdjango.jobs.pj.Job.web_permission`
  (the operator permission unless the class names another) is refused 403;
* what the handler raises is answered as every platform route answers it:
  an ``HTTPException`` with its status in the unified body, anything else the
  unified 500.

A caller is a signed-in session or a platform API key whose owner holds the
permission (the application's identity establishers; the front installs
``hyperdjango.jobs.keys``). An unsafe method on a session cookie is
CSRF-checked by the web stack like every other route; a key-only request is
not (a cross-site forger cannot set the header).
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import Final

from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.types import GuardSpec
from hyperdjango.request import Request
from hyperdjango.response import Response
lazy from hyperdjango.app import HyperApp

from .client import JobClient
from .config import ANY_IMPORTABLE_JOB
from .db import BoundDatabase
from .pj import Job, JobClassResolver, JobPackageImportFailed
from .registry import registry

#: Where the job classes' endpoints live on an application.
JOB_WEB_PREFIX: Final = "/jobs/web"
#: The methods a job class's endpoint answers (the original dispatched every
#: method to ``web()``).
JOB_WEB_METHODS: Final = ("GET", "POST", "PUT", "PATCH", "DELETE")
#: The longest dotted class path a request may name. A registry lookup of a
#: longer one cannot match a class any process defined (a dotted path is
#: module names and a class name), so it is the 404 without the lookup.
MAX_JOB_NAME_LENGTH: Final = 255


@dataclass(slots=True, init=False)
class JobWebContext:
    """What a job class's ``web()`` is handed beside the request.

    Attributes:
        job_name: The dotted path the request addressed (the class's
            registry key, the name a row carries for it).
        subpath: The rest of the path below the class (empty for the class's
            own path), without a leading slash.
        database: The jobs database the application serving the queue keeps
            its rows on.
        client: A :class:`~hyperdjango.jobs.client.JobClient` on that
            database, this request's own (a client's waits belong to one
            event loop): what a handler enqueues with.
    """

    job_name: str
    subpath: str
    database: Database
    client: JobClient

    def __init__(
        self, job_name: str, subpath: str, database: Database, client: JobClient
    ) -> None:
        # Written out: one is built per request.
        self.job_name = job_name
        self.subpath = subpath
        self.database = database
        self.client = client


def serving_class(
    job_name: str, resolver: JobClassResolver | None = None
) -> type[Job] | None:
    """The class ``job_name`` names when it serves HTTP (overrides
    ``Job.web``); None otherwise.

    The class is looked up in the job registry, and only there. With a
    ``resolver`` -- the deployment's declared job packages, the ones a
    worker imports at its start -- those packages are imported first (once),
    so every class they register serves; the URL itself never names a module
    to import, inside the packages or out. A request is answered before the
    class's permission is asked (the 403 needs the class), so a lookup that
    imported what the URL named would run any module under the packages for
    any signed-in caller. Without a resolver nothing is imported."""
    if len(job_name) > MAX_JOB_NAME_LENGTH:
        return None
    cls = registry.get(job_name)
    if cls is None and resolver is not None:
        try:
            # a declared job name resolves from the registry only: the
            # packages that declare names are imported first, as a worker
            # imports them at start
            resolver.import_declared()
        # A declared package that does not import serves nothing: answered
        # as the 404, never as a class.
        except JobPackageImportFailed:
            return None
        cls = registry.get(job_name)
    if cls is None or cls.web.__func__ is Job.web.__func__:
        return None
    return cls


@dataclass(slots=True, eq=False)
class JobWebMount:
    """What one application's job-web routes read: the jobs database, where
    they are, and the resolver of the declared job packages (None: the job
    registry alone)."""

    jobs: BoundDatabase
    prefix: str
    resolver: JobClassResolver | None = None


#: Every application whose job-web routes are mounted, with what they read.
#: Duplicate policy: mounting again on the same application with the same
#: jobs database is a no-op (every queue an application installs mounts it),
#: and with another jobs database raises -- one path cannot answer for two.
_MOUNTED: weakref.WeakKeyDictionary[HyperApp, JobWebMount] = weakref.WeakKeyDictionary()


def _same_jobs(held: BoundDatabase, offered: BoundDatabase) -> bool:
    if held is offered:
        return True
    if held.is_bound and offered.is_bound:
        return held.database.url == offered.database.url
    return False


def install_job_web(
    app: HyperApp,
    jobs: BoundDatabase,
    *,
    prefix: str = JOB_WEB_PREFIX,
    packages: tuple[str, ...] = (),
) -> JobWebMount:
    """Mount every job class's ``web()`` on ``app`` under ``prefix`` (see the
    module docstring). ``jobs`` is the jobs database the handlers' context
    carries, read at request time. ``packages`` are the deployment's job
    packages (``[worker] jobs``): they are imported on the first request, as
    a worker imports them at its start, and the classes they register serve;
    the any-import wildcard is never one -- a URL does not open what a row
    may name. Returns the mount (the one already there
    when ``app`` has it on the same jobs database)."""
    held = _MOUNTED.get(app)
    if held is not None:
        if held.prefix == prefix and _same_jobs(held.jobs, jobs):
            return held
        raise ValueError(
            f"job classes' endpoints are already served on this application at "
            f"{held.prefix} over another jobs database: one path cannot answer "
            "for two (install the queues on one database)"
        )
    named = tuple(p for p in packages if p != ANY_IMPORTABLE_JOB)
    mount = JobWebMount(
        jobs=jobs,
        prefix=prefix,
        resolver=JobClassResolver(packages=named) if named else None,
    )

    async def dispatch(request: Request, job_name: str, subpath: str) -> Response:
        cls = serving_class(job_name, mount.resolver)
        if cls is None:
            raise HTTPException(404, f"No job class {job_name[:80]!r} serves HTTP")
        await evaluate_guard(
            request, GuardSpec(requirements=(Require.permission(cls.web_permission),))
        )
        database = mount.jobs.database
        return await cls.web(
            request,
            JobWebContext(
                job_name=job_name,
                subpath=subpath,
                database=database,
                client=JobClient(database),
            ),
        )

    @app.route(f"{prefix}/{{job_name}}", methods=list(JOB_WEB_METHODS))
    @guard(Require.authenticated())
    async def job_web(request: Request, job_name: str) -> Response:
        """A job class's own endpoint (``Job.web``)."""
        return await dispatch(request, job_name, "")

    @app.route(f"{prefix}/{{job_name}}/{{subpath:path}}", methods=list(JOB_WEB_METHODS))
    @guard(Require.authenticated())
    async def job_web_below(request: Request, job_name: str, subpath: str) -> Response:
        """A path below a job class's own endpoint (``context.subpath``)."""
        return await dispatch(request, job_name, subpath)

    _MOUNTED[app] = mount
    return mount


__all__ = [
    "JOB_WEB_METHODS",
    "JOB_WEB_PREFIX",
    "MAX_JOB_NAME_LENGTH",
    "JobWebContext",
    "JobWebMount",
    "install_job_web",
    "serving_class",
]
