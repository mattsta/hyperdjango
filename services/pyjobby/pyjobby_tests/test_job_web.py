"""A job class serves HTTP: ``Job.web`` on the application serving its queue.

The original engine let a Job class define ``web(request)``, served by a
listener of each worker's own (``[web_listen]``). The capability moved onto
the platform server: every class that overrides ``web`` is served at
``/jobs/web/<job_name>`` (and below it) by the PyJobby front and by any
application that ``JobQueue.install(app)``\\ s, behind the platform's guards:

* anonymous: 401, before anything is said about the class;
* a path naming no class this process defined, or a class that does not
  serve HTTP: the unified 404 -- and the path is never imported; a front
  imports the deployment's declared job packages (``[worker] jobs``, never
  the ``"*"`` wildcard) as a worker does at start, and serves what they
  register, never a module below them that a URL names;
* a caller without the class's ``web_permission`` (the operator permission
  unless the class names another): 403, and the handler does not run;
* the handler gets the request and a context naming the class and carrying
  the jobs database and a client on it (it can enqueue its own job);
* what the handler raises is the unified error body, as on every route.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hyperdjango import HyperApp, Response
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.body import read_body
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.jobs.access import VIEW
from hyperdjango.jobs.front import FrontSettings
from hyperdjango.jobs.job_web import JOB_WEB_PREFIX, JobWebContext, serving_class
from hyperdjango.jobs.pj import Job
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.registry import registry
from hyperdjango.request import Request
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

from pyjobby_tests.utils.front import PASSWORD, FrontClient, FrontHarness, Role


class EnqueueBody(BaseModel):
    """What a POST to :class:`EchoWeb` asks for."""

    queue: str = VField(max_length=200)
    note: str = VField(max_length=200)


#: Every handler call this module's classes received, in order.
CALLS: list[tuple[str, str, str]] = []


class EchoWeb(Job):
    """Serves its own path: answers who it is and what it was asked; a POST
    enqueues this job on the queue the body names."""

    def task(self, note: str = "") -> str:
        return note

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        CALLS.append((request.method, context.job_name, context.subpath))
        if request.method == "POST":
            body = await read_body(request, EnqueueBody)
            job_id = await context.client.enqueue(
                context.job_name, queue=body.queue, note=body.note
            )
            return Response.json({"enqueued": job_id}, status=201)
        return Response.json(
            {
                "class": context.job_name,
                "subpath": context.subpath,
                "method": request.method,
                "same_database": context.database is context.client.db,
            }
        )


class ViewerWeb(Job):
    """A read a viewer may make: declares the view permission."""

    web_permission = VIEW

    def task(self) -> None:
        return None

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        CALLS.append((request.method, context.job_name, context.subpath))
        return Response.json({"read": True})


class RefusingWeb(Job):
    """Refuses with its own status, or fails outright."""

    def task(self) -> None:
        return None

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        if context.subpath == "boom":
            raise RuntimeError("the handler's own failure text")
        raise HTTPException(409, "this job is busy")


class NoWeb(Job):
    """A job that does not serve HTTP."""

    def task(self) -> None:
        return None


ECHO = f"{__name__}.EchoWeb"
VIEWER = f"{__name__}.ViewerWeb"
REFUSING = f"{__name__}.RefusingWeb"


def _path(dotted: str, below: str = "") -> str:
    return f"{JOB_WEB_PREFIX}/{dotted}" + (f"/{below}" if below else "")


def _unified(response, status: int) -> None:
    assert response.status == status, response.text()
    body = response.json()
    assert body["status"] == status
    assert isinstance(body["detail"], str)


@pytest.fixture(autouse=True)
def _clear_calls():
    CALLS.clear()
    yield
    CALLS.clear()


def test_only_a_class_that_overrides_web_serves() -> None:
    assert serving_class(ECHO) is EchoWeb
    assert serving_class(f"{__name__}.NoWeb") is None
    assert serving_class("no.such.Class") is None
    assert serving_class("x" * 300) is None


@pytest.mark.asyncio
async def test_an_operator_reaches_the_class_with_its_context(front: FrontHarness):
    client = await front.client(Role.OPERATOR)
    response = client.get(_path(ECHO))
    assert response.status == 200, response.text()
    assert response.json() == {
        "class": ECHO,
        "subpath": "",
        "method": "GET",
        "same_database": True,
    }
    below = client.put(_path(ECHO, "items/7"))
    assert below.status == 200, below.text()
    assert below.json()["subpath"] == "items/7"
    assert below.json()["method"] == "PUT"
    assert CALLS == [("GET", ECHO, ""), ("PUT", ECHO, "items/7")]


@pytest.mark.asyncio
async def test_the_handler_enqueues_its_own_job_on_the_jobs_database(
    front: FrontHarness, unique_queue: str
):
    client = await front.client(Role.OPERATOR)
    response = client.post(_path(ECHO), json={"queue": unique_queue, "note": "hi"})
    assert response.status == 201, response.text()
    job_id = response.json()["enqueued"]
    row = await front.database.query_one(
        "SELECT job_name, queue, kwargs FROM jorb WHERE id = $1", job_id
    )
    assert row["job_name"] == ECHO
    assert row["queue"] == unique_queue
    assert row["kwargs"] == {"note": "hi"}


@pytest.mark.asyncio
async def test_anonymous_is_401_for_every_path(front: FrontHarness):
    anonymous = front.anonymous()
    for path in (_path(ECHO), _path("no.such.Class"), _path(ECHO, "a")):
        _unified(anonymous.get(path), 401)
    assert CALLS == []


@pytest.mark.asyncio
async def test_without_the_permission_is_403_and_the_handler_does_not_run(
    front: FrontHarness,
):
    viewer = await front.client(Role.VIEWER)
    _unified(viewer.get(_path(ECHO)), 403)
    nobody = await front.client(Role.NONE)
    _unified(nobody.get(_path(VIEWER)), 403)
    assert CALLS == []


@pytest.mark.asyncio
async def test_a_declared_permission_is_the_one_asked_for(front: FrontHarness):
    viewer = await front.client(Role.VIEWER)
    response = viewer.get(_path(VIEWER))
    assert response.status == 200, response.text()
    assert response.json() == {"read": True}


@pytest.mark.asyncio
async def test_an_unknown_or_non_serving_class_is_the_unified_404(
    front: FrontHarness,
):
    client = await front.client(Role.OPERATOR)
    _unified(client.get(_path("no.such.Class")), 404)
    _unified(client.get(_path(f"{__name__}.NoWeb")), 404)
    _unified(client.get(_path("x" * 300)), 404)


@pytest.mark.asyncio
async def test_a_path_is_never_imported(
    front: FrontHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The URL names the class; the registry answers. A module on the path
    that this process never imported stays unimported."""
    marker = tmp_path / "web_planted.imported"
    (tmp_path / "web_planted.py").write_text(
        "from pathlib import Path\n"
        "from hyperdjango.jobs.pj import Job\n"
        f"Path({str(marker)!r}).write_text('yes')\n\n"
        "class Planted(Job):\n"
        "    @classmethod\n"
        "    async def web(cls, request, context):\n"
        "        raise AssertionError('served')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "web_planted", raising=False)
    client = await front.client(Role.OPERATOR)
    _unified(client.get(_path("web_planted.Planted")), 404)
    assert not marker.exists()
    assert "web_planted" not in sys.modules


@pytest.mark.asyncio
async def test_what_the_handler_raises_is_the_unified_body(front: FrontHarness):
    client = await front.client(Role.OPERATOR)
    refused = client.get(_path(REFUSING))
    _unified(refused, 409)
    assert refused.json()["detail"] == "this job is busy"
    failed = client.get(_path(REFUSING, "boom"))
    _unified(failed, 500)
    assert "the handler's own failure text" not in failed.text()


@pytest.mark.asyncio
async def test_a_cross_site_post_on_the_session_is_refused(front: FrontHarness):
    """An unsafe method on the session cookie is CSRF-checked like every
    route: the forged request carries the cookie, never the token."""
    client = await front.client(Role.OPERATOR)
    forged = FrontClient(front.app).post(
        _path(ECHO),
        json={"queue": "q", "note": "x"},
        headers=front.forged_headers(client),
    )
    assert forged.status == 403, forged.text()
    assert CALLS == []


def _queue_app(database: Database, *queues: JobQueue) -> HyperApp:
    """An application of its own that staffs queues -- not the front."""
    app = HyperApp(title="an app with a queue")
    auth = SessionAuth.from_settings()
    use_web_stack(app, WebProfile.API, session=auth)
    mount_account_routes(app, auth=auth, templates=False, allow_register=False)
    for queue in queues:
        queue.install(app)
    return app


@pytest.mark.asyncio
async def test_an_app_that_installs_a_queue_serves_its_job_classes(
    front: FrontHarness, database: Database, unique_queue: str
):
    queue = JobQueue(database, name=unique_queue, workers=1)
    other = JobQueue(database, name=f"{unique_queue}_b", workers=1)
    app = _queue_app(database, queue, other)
    username = await front.account(Role.OPERATOR)
    client = FrontClient(app)
    signed_in = client.post(
        "/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert signed_in.status == 200, signed_in.text()
    response = client.post(_path(ECHO), json={"queue": unique_queue, "note": "app"})
    assert response.status == 201, response.text()
    job_id = response.json()["enqueued"]
    assert (
        await database.query_val("SELECT job_name FROM jorb WHERE id = $1", job_id)
        == ECHO
    )
    _unified(FrontClient(app).get(_path(ECHO)), 401)


def test_queues_of_one_app_on_two_databases_are_refused(database: Database) -> None:
    elsewhere = Database("postgresql://jobs@127.0.0.1:1/elsewhere")
    with pytest.raises(ValueError, match="another jobs database"):
        _queue_app(
            database,
            JobQueue(database, name="one", workers=1),
            JobQueue(elsewhere, name="two", workers=1),
        )


def _plant_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    """A module on sys.path defining a serving job class; importing it leaves
    a marker file."""
    marker = tmp_path / f"{name}.imported"
    (tmp_path / f"{name}.py").write_text(
        "from pathlib import Path\n"
        "from hyperdjango import Response\n"
        "from hyperdjango.jobs.pj import Job\n"
        f"Path({str(marker)!r}).write_text('yes')\n\n"
        "class Planted(Job):\n"
        "    @classmethod\n"
        "    async def web(cls, request, context):\n"
        "        return Response.json({'planted': context.job_name})\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return marker


@pytest.mark.asyncio
async def test_a_front_serves_a_class_in_the_declared_job_packages(
    front: FrontHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The bundled front imports no job module of its own: the deployment's
    ``[worker] jobs`` are imported on the first request, as a worker imports
    them at start, and the classes they register serve; outside them nothing
    is imported."""
    inside = _plant_web(tmp_path, monkeypatch, "web_declared_pkg")
    outside = _plant_web(tmp_path, monkeypatch, "web_undeclared_pkg")
    declared = front.with_settings(FrontSettings(job_packages=("web_declared_pkg",)))
    client = await declared.client(Role.OPERATOR)
    try:
        served = client.get(_path("web_declared_pkg.Planted"))
        assert served.status == 200, served.text()
        assert served.json() == {"planted": "web_declared_pkg.Planted"}
        assert inside.exists()
        _unified(client.get(_path("web_undeclared_pkg.Planted")), 404)
        assert not outside.exists()
    finally:
        registry.forget_module("web_declared_pkg")


@pytest.mark.asyncio
async def test_a_url_never_imports_a_module_inside_the_declared_packages(
    front: FrontHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The declared package is imported; a module below it that the package
    does not import itself is never imported because a URL named it -- the
    class's permission is asked only once a class is in hand, so an import
    the URL chose would run module code for any signed-in caller, one with
    no jobs permission at all."""
    package = tmp_path / "web_sub_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    marker = tmp_path / "web_sub_pkg.hidden.imported"
    (package / "hidden.py").write_text(
        "from pathlib import Path\n"
        "from hyperdjango.jobs.pj import Job\n"
        f"Path({str(marker)!r}).write_text('yes')\n\n"
        "class Planted(Job):\n"
        "    @classmethod\n"
        "    async def web(cls, request, context):\n"
        "        raise AssertionError('served')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("web_sub_pkg", "web_sub_pkg.hidden"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    declared = front.with_settings(FrontSettings(job_packages=("web_sub_pkg",)))
    try:
        for role in (Role.NONE, Role.OPERATOR):
            client = await declared.client(role)
            _unified(client.get(_path("web_sub_pkg.hidden.Planted")), 404)
        assert not marker.exists()
        assert "web_sub_pkg.hidden" not in sys.modules
    finally:
        registry.forget_module("web_sub_pkg")


@pytest.mark.asyncio
async def test_the_any_import_wildcard_never_opens_urls(
    front: FrontHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    marker = _plant_web(tmp_path, monkeypatch, "web_wildcard_pkg")
    wildcard = front.with_settings(FrontSettings(job_packages=("*",)))
    client = await wildcard.client(Role.OPERATOR)
    _unified(client.get(_path("web_wildcard_pkg.Planted")), 404)
    assert not marker.exists()
