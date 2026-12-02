#!/usr/bin/env python3
# hyper-test: e2e
"""A request's query string is declared once, by type, and every layer reads it.

What was wrong. The platform read request BODIES by type (``hyperdjango.body``)
but had no counterpart for the QUERY STRING, so every service hand-parsed
``request.GET`` / ``request.query(...)`` and each got the conversion wrong in
its own way: ``int(request.GET.get("state_id"))`` answered ``?state_id=x``
with a 500 and an oversized id with a PostgreSQL overflow 500; a lenient
helper turned a non-numeric cursor into 0, so a parse failure became a value;
an unknown export ``format`` silently became CSV. None of those parameters
appeared in the OpenAPI document either.

What the fix is. A model that subclasses ``hyperdjango.body.QueryParams``
declares the query when it types a handler parameter. Dispatch reads it from
the parsed query string with the form reader's rule (a scalar sent twice is
refused by name, a list field takes every value, each text coerced by
``model_validate_strings``; an empty number is absent, so its default applies)
before the handler runs — under ASGI and on the native server alike, after a
guarded handler's guard. A refusal is the same unified 400 a refused body is.
``read_query(request, Model)`` is the same reader for a handler that answers
its own refusal. Two query models, or a query model named as a path parameter,
stop the boot. OpenAPI lists every field as a parameter ``in: query``.

What this proves. On both dispatch paths (TestClient, and the native server
through AppRunner): a valid query arrives typed; a non-numeric int is the 400
naming it; an oversized bounded int is the 400; a scalar sent twice is refused
by name; a list field takes every value; an absent field takes its default; an
empty number is absent; a ``Literal`` refuses an unknown choice; a guarded
route answers an anonymous caller 401 before it judges the query; a parameter
the model does not declare is the 400 naming it (every QueryParams); a query and a
body on one route both arrive. ``read_query`` raises the same refusal.
Declarations that cannot mean anything stop the boot; a query model is not a
body model. OpenAPI documents the fields ``in: query`` with their schemas and
``required``, and the 400.

Measured peak RSS: 247 MB (run JSON peak_rss_mb; the native server subprocess
included).
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, QueryParams, Response  # noqa: E402
from hyperdjango.auth.user import (
    SessionUser,  # noqa: E402
    User,  # noqa: E402
)
from hyperdjango.body import (  # noqa: E402
    is_body_model,
    is_query_model,
    read_query,
)
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.models import row_id_ceiling  # noqa: E402
from hyperdjango.openapi import generate_openapi  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.e2e import AppRunner, Session  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    has,
    nullable,
    obj,
    objs,
    strs,
)
from hyperdjango.types import JSONValue  # noqa: E402
from hyperdjango.validation.core import (  # noqa: E402
    BaseModel,
    Field,
    ValidationErrors,
)

PORT = TEST_PORTS["typed_query_params"]


# ── App under test ───────────────────────────────────────────────────────────


#: A SERIAL key's ceiling (the account table's), standing in for the status
#: table a real helpdesk would bound by.
_STATE_ID_MAX = row_id_ceiling(User)


class TicketQuery(QueryParams):
    state_id: int | None = Field(default=None, ge=1, le=_STATE_ID_MAX)
    page: int = Field(default=1, ge=1, le=1000)
    tag: list[str] = Field(default_factory=list)
    mode: Literal["open", "closed"] = "open"
    search: str = ""


class NamedQuery(QueryParams):
    name: str = Field(min_length=1)


class StrictQuery(QueryParams):
    name: str = ""


class NoteIn(BaseModel):
    title: str = Field(min_length=1)


app = HyperApp(title="typed-query-params")

# A request carrying this header is signed in as a test account; any other is
# anonymous. It stands in for SessionAuth, which the guard reads the same way.
_SIGNED_IN = "x-test-signed-in"


@app.use
async def sign_in_by_header(request, call_next):
    if request.headers.get(_SIGNED_IN):
        request.user = SessionUser({"id": 1, "username": "tester"})
    return await call_next(request)


@app.get("/tickets")
async def tickets(request, q: TicketQuery):
    """List tickets, filtered."""
    return Response.json({"model": type(q).__name__, **q.model_dump()})


@app.get("/named")
async def named(request, q: NamedQuery):
    return Response.json({"name": q.name})


@app.get("/strict")
async def strict(request, q: StrictQuery):
    return Response.json({"name": q.name})


@app.get("/guarded")
@guard(Require.authenticated())
async def guarded(request, q: TicketQuery):
    return Response.json({"page": q.page})


@app.post("/notes")
async def create_note(request, q: TicketQuery, note: NoteIn):
    return Response.json({"page": q.page, "title": note.title}, status=201)


@app.get("/self-answering")
async def self_answering(request):
    """A handler that answers its own refusal."""
    try:
        q = read_query(request, TicketQuery)
    except ValidationErrors as exc:
        return Response.json({"refused": sorted(e.field for e in exc.errors)})
    return Response.json({"page": q.page})


@app.get("/plain")
async def plain(request):
    return Response.json({"ok": True})


# ── The scenario, once per dispatch path ─────────────────────────────────────

type Get = Callable[[str, dict[str, str] | None], tuple[int, JSONObject]]


def _errors(body: JSONObject) -> JSONObject:
    return obj(body, "errors")


def _refused(label: str, get: Get, path: str, name: str) -> None:
    status, body = get(path, None)
    check(
        f"[{label}] {path} → the unified 400 naming {name!r}",
        status == 400
        and set(body) == {"detail", "status", "errors"}
        and field(body, "status", int) == 400
        and name in _errors(body),
        f"{status} {body}",
    )


def _scenario(label: str, get: Get) -> None:
    status, body = get("/tickets?state_id=7&page=3&mode=closed&search=a+b", None)
    check(f"[{label}] a valid query is answered", status == 200, f"{status} {body}")
    check(
        f"[{label}] and arrives as the declared model, typed",
        field(body, "model", str) == "TicketQuery"
        and field(body, "state_id", int) == 7
        and field(body, "page", int) == 3
        and field(body, "mode", str) == "closed"
        and field(body, "search", str) == "a b",
        repr(body),
    )

    status, body = get("/tickets", None)
    check(
        f"[{label}] an absent field takes its default",
        status == 200
        and nullable(body, "state_id", int) is None
        and field(body, "page", int) == 1
        and strs(body, "tag") == []
        and field(body, "mode", str) == "open",
        f"{status} {body}",
    )

    status, body = get("/tickets?state_id=&page=", None)
    check(
        f"[{label}] an empty number is absent: its default applies",
        status == 200
        and nullable(body, "state_id", int) is None
        and field(body, "page", int) == 1,
        f"{status} {body}",
    )

    status, body = get("/tickets?tag=a&tag=b&tag=c", None)
    check(
        f"[{label}] a list field takes every value sent",
        status == 200 and strs(body, "tag") == ["a", "b", "c"],
        f"{status} {body}",
    )

    _refused(label, get, "/tickets?state_id=x", "state_id")
    _refused(label, get, f"/tickets?state_id={_STATE_ID_MAX + 1}", "state_id")
    _refused(label, get, "/tickets?state_id=" + "9" * 40, "state_id")
    _refused(label, get, "/tickets?state_id=0", "state_id")
    _refused(label, get, "/tickets?page=1001", "page")
    _refused(label, get, "/tickets?page=2&page=3", "page")
    _refused(label, get, "/tickets?mode=archived", "mode")
    _refused(label, get, "/named", "name")
    _refused(label, get, "/strict?name=a&surprise=1", "surprise")
    # Every QueryParams refuses a parameter it does not declare -- a dropped
    # filter answers like a filter that matched everything.
    _refused(label, get, "/tickets?surprise=1", "surprise")
    _refused(label, get, "/tickets?statuss_id=2", "statuss_id")

    status, body = get("/guarded?page=x", None)
    check(
        f"[{label}] a guarded route answers anonymous 401 before it judges the query",
        status == 401,
        f"{status} {body}",
    )
    status, body = get("/guarded?page=x", {_SIGNED_IN: "1"})
    check(
        f"[{label}] and signed in, the refused query is the 400",
        status == 400 and "page" in _errors(body),
        f"{status} {body}",
    )
    status, body = get("/guarded?page=4", {_SIGNED_IN: "1"})
    check(
        f"[{label}] and a valid one reaches the handler",
        status == 200 and field(body, "page", int) == 4,
        f"{status} {body}",
    )

    status, body = get("/self-answering?page=x&state_id=y", None)
    check(
        f"[{label}] read_query raises the same refusal, for the handler to answer",
        status == 200 and strs(body, "refused") == ["page", "state_id"],
        f"{status} {body}",
    )


def _asgi() -> None:
    print("\n── dispatch (ASGI / TestClient) ──")
    client = TestClient(app)

    def get(path: str, headers: dict[str, str] | None) -> tuple[int, JSONObject]:
        r = client.get(path, headers=headers)
        body: JSONValue = r.json()
        return r.status, obj(body)

    _scenario("ASGI", get)

    r = client.post("/notes?page=5", json={"title": "hello"})
    body = obj(r.json())
    check(
        "[ASGI] a query and a body on one route both arrive",
        r.status == 201
        and field(body, "page", int) == 5
        and field(body, "title", str) == "hello",
        f"{r.status} {body}",
    )
    r = client.post("/notes?page=x", json={"title": "hello"})
    check(
        "[ASGI] the query is judged on a POST too",
        r.status == 400 and "page" in _errors(obj(r.json())),
        f"{r.status}",
    )


def _native() -> None:
    print("\n── dispatch (native server) ──")
    runner = AppRunner(module_app="scripts.test_typed_query_params:app", port=PORT)
    runner.start()
    try:
        s = Session(base_url=runner.url())

        def get(path: str, headers: dict[str, str] | None) -> tuple[int, JSONObject]:
            r = s.get(path, headers=headers)
            return r.status, r.object()

        _scenario("native", get)

        r = s.post("/notes?page=5", body={"title": "hello"})
        body = r.expect(201)
        check(
            "[native] a query and a body on one route both arrive",
            field(body, "page", int) == 5 and field(body, "title", str) == "hello",
            repr(body),
        )
        r = s.post("/notes?page=x", body={"title": "hello"})
        check(
            "[native] the query is judged on a POST too",
            "page" in _errors(r.expect(400)),
        )
    finally:
        runner.stop()


def _declarations() -> None:
    print("\n── declarations ──")
    check("a QueryParams model is a query model", is_query_model(TicketQuery))
    check("and not a body model", not is_body_model(TicketQuery))
    check("a body model is not a query model", not is_query_model(NoteIn))
    check("QueryParams itself is neither", not is_query_model(QueryParams))

    def boot_error(register: Callable[[HyperApp], None]) -> str:
        bad = HyperApp(title="bad")
        register(bad)
        try:
            bad._prepare_for_service()
        except TypeError as exc:
            return str(exc)
        return ""

    def two_queries(bad: HyperApp) -> None:
        @bad.get("/x")
        async def x(request, a: TicketQuery, b: NamedQuery):
            return {}

    def query_as_path_param(bad: HyperApp) -> None:
        @bad.get("/x/{a}")
        async def x(request, a: TicketQuery):
            return {}

    def query_on_get(bad: HyperApp) -> None:
        @bad.get("/x")
        async def x(request, a: TicketQuery):
            return {}

    def query_and_body(bad: HyperApp) -> None:
        @bad.post("/x")
        async def x(request, a: TicketQuery, b: NoteIn):
            return {}

    check(
        "two query models stop the boot",
        "more than one query model" in boot_error(two_queries),
    )
    check(
        "a path parameter as the query stops the boot",
        "cannot also be the query" in boot_error(query_as_path_param),
    )
    check("a query model on GET boots", boot_error(query_on_get) == "")
    check("a query model beside a body boots", boot_error(query_and_body) == "")


def _openapi() -> None:
    print("\n── OpenAPI ──")
    spec = obj(generate_openapi(app))
    operation = obj(spec, "paths./tickets.get")
    params = objs(operation, "parameters")
    by_name = {field(p, "name", str): p for p in params}
    check(
        "every field of the query model is a parameter",
        set(by_name) == {"state_id", "page", "tag", "mode", "search"},
        repr(sorted(by_name)),
    )
    check(
        "each in: query",
        all(field(p, "in", str) == "query" for p in params),
        repr(params),
    )
    check(
        "none required when every field has a default",
        not any(field(p, "required", bool) for p in params),
        repr(params),
    )
    page = obj(by_name["page"], "schema")
    check(
        "a field's schema is the model's (type and bounds)",
        field(page, "type", str) == "integer"
        and field(page, "minimum", int) == 1
        and field(page, "maximum", int) == 1000,
        repr(page),
    )
    tag = obj(by_name["tag"], "schema")
    check("a list field is an array", field(tag, "type", str) == "array", repr(tag))
    check(
        "a Literal is its choices",
        strs(obj(by_name["mode"], "schema"), "enum") == ["open", "closed"],
        repr(by_name["mode"]),
    )
    check("a refused query is documented as a 400", has(operation, "responses.400"))
    check("and the operation has no body", not has(operation, "requestBody"))

    named_params = objs(spec, "paths./named.get.parameters")
    check(
        "a field without a default is required",
        [field(p, "required", bool) for p in named_params] == [True],
        repr(named_params),
    )
    notes = obj(spec, "paths./notes.post")
    check(
        "a route with both lists the query and keeps its body",
        has(notes, "requestBody")
        and {field(p, "in", str) for p in objs(notes, "parameters")} == {"query"},
        repr(notes),
    )
    check(
        "an operation declaring no query has no parameters",
        not has(obj(spec, "paths./plain.get"), "parameters"),
    )


def main() -> bool:
    _declarations()
    _asgi()
    _openapi()
    _native()
    return finish()


if __name__ == "__main__":
    run_main(main)
