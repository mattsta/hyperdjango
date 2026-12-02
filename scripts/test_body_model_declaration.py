#!/usr/bin/env python3
# hyper-test: e2e
"""A request body is declared once, by type, and every layer reads it.

What was wrong. A validation-engine model could validate a request body only
by the handler calling ``Model.model_validate(await request.json())`` itself.
Nothing else knew the handler had a body: the OpenAPI generator read request
bodies from serializer annotations and ``@api_input`` alone, so every such
operation was documented as taking no body; the native pre-GIL validator was
reachable only through a ``hyper_schema`` attribute nothing public set; and a
form post had no reader at all, so four services each carried their own
hand-written ``validate_form`` helper. The native validator also judged every
body on a schema'd route as JSON — a form post there was refused as malformed —
and keyed its ``errors`` map ``"body.title"`` where the Python validator, for
the same refusal, says ``"title"``.

What the fix is. A handler parameter typed as a validation-engine model is the
request body (``hyperdjango.body``). Dispatch reads it by content type — JSON
through ``model_validate``, a urlencoded or multipart form through
``model_validate_strings`` with repeated keys for list fields — before the
handler runs, on the native server and under ASGI alike; a refusal is the
unified 400 naming the fields. OpenAPI documents the model's JSON Schema as the
``requestBody`` for all three media types, its nested models as components.
With ``PRE_VALIDATION`` on, the same model is the native schema; the native
pass skips form bodies (Python reads those as fields) and names fields as
Python does.

A guarded route used to read its body first: the typed body was validated in
dispatch before the handler — and so before the ``@guard`` wrapping it — ran,
so an anonymous caller with a malformed body was answered 400, describing the
body, instead of 401. Dispatch now runs a guarded handler's guard chain before
it reads the body, on both paths, and a guarded route gets no native schema
(the guard reads the session the Python middleware establishes, which the
native pre-pass runs before).

What this proves. Under ASGI (TestClient): a JSON body arrives as the model; a
form body arrives coerced, list fields take repeated keys, the CSRF token is
dropped, a scalar sent twice is refused by name; multipart form fields are read;
a refused body is a 400 with ``errors`` keyed by field and never reaches the
handler; unknown keys follow the model's ``extra`` policy. Declarations that
cannot mean anything (two bodies, a body on GET, a path parameter as a body)
stop the boot; an ORM model parameter is not a body. The OpenAPI document
carries the body schema, its nested component, the three media types and the
400. On the native server with pre-validation on: a certainly-wrong JSON body is
refused before the middleware chain runs, keyed ``title``; a form post to the
same route is not refused as malformed JSON but read as fields; a refusal only
Python can make is the same 400 shape, after the chain.

Measured peak RSS: 350 MB (run JSON peak_rss_mb; the native server subprocess
included).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.auth.user import SessionUser  # noqa: E402
from hyperdjango.body import is_body_model, read_body  # noqa: E402
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field as ModelField  # noqa: E402
from hyperdjango.models import Model  # noqa: E402
from hyperdjango.openapi import generate_openapi  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.e2e import AppRunner, Session  # noqa: E402
from hyperdjango.testkit.reads import field, obj, strs  # noqa: E402
from hyperdjango.validation.core import (  # noqa: E402
    BaseModel,
    ConfigDict,
    Field,
    ValidationErrors,
)

PORT = TEST_PORTS["body_model_declaration"]


# ── App under test ───────────────────────────────────────────────────────────


class NoteIn(BaseModel):
    title: str = Field(min_length=3, max_length=40)
    body: str = ""
    revision: int = 1
    pinned: bool = False
    tags: list[str] = Field(default_factory=list)


class Contact(BaseModel):
    email: str = Field(min_length=3)


class PersonIn(BaseModel):
    name: str
    contact: Contact


class StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class NoteRow(TimestampMixin, Model):
    """A table row: a parameter of this type is not a request body."""

    class Meta:
        table = "body_decl_note_rows"

    id: int = ModelField(primary_key=True, auto=True)


app = HyperApp(title="body-model-declaration")

# Handler entries, and POSTs that reached the middleware chain. A body refused
# natively reaches neither; one refused in Python reaches the chain only.
COUNTS = {"notes": 0, "chain_posts": 0, "guarded": 0}

# A request carrying this header is signed in as a test account; any other is
# anonymous. It stands in for SessionAuth, which the guard reads the same way.
_SIGNED_IN = "x-test-signed-in"


@app.use
async def count_chain(request, call_next):
    if request.method == "POST":
        COUNTS["chain_posts"] += 1
    if request.headers.get(_SIGNED_IN):
        request.user = SessionUser({"id": 1, "username": "tester"})
    return await call_next(request)


@app.post("/guarded-notes")
@guard(Require.authenticated())
async def create_guarded_note(request, note: NoteIn):
    """Create a note, signed in."""
    COUNTS["guarded"] += 1
    return Response.json({"title": note.title}, status=201)


@app.post("/notes")
async def create_note(request, note: NoteIn):
    """Create a note."""
    COUNTS["notes"] += 1
    return Response.json(
        {"model": type(note).__name__, **note.model_dump()}, status=201
    )


@app.post("/people")
async def create_person(request, person: PersonIn):
    return Response.json(person.model_dump(), status=201)


@app.post("/strict")
async def create_strict(request, item: StrictIn):
    return Response.json(item.model_dump(), status=201)


@app.post("/form-page")
async def form_page(request):
    """A handler that answers its own refusal, as an HTML form page does."""
    try:
        note = await read_body(request, NoteIn)
    except ValidationErrors as exc:
        return Response.json({"refused": sorted(e.field for e in exc.errors)})
    return Response.json({"title": note.title, "revision": note.revision})


@app.get("/plain")
async def plain(request):
    return Response.json({"ok": True})


@app.get("/counts")
async def counts(request):
    return Response.json(COUNTS)


# ── ASGI path ────────────────────────────────────────────────────────────────


def _guard_before_body(post, guarded_count, label: str) -> None:
    """Who may send the request is decided before what it says is read."""
    signed_in = {_SIGNED_IN: "1"}
    before = guarded_count()
    status, _ = post("/guarded-notes", {"body": "no title"}, None)
    check(
        f"[{label}] anonymous + refused body → 401, not 400", status == 401, str(status)
    )
    status, _ = post("/guarded-notes", {"title": "valid"}, None)
    check(f"[{label}] anonymous + valid body → 401", status == 401, str(status))
    status, errors = post("/guarded-notes", {"body": "no title"}, signed_in)
    check(
        f"[{label}] signed in + refused body → 400 naming the field",
        status == 400 and "title" in errors,
        f"{status} {errors}",
    )
    status, _ = post("/guarded-notes", {"title": "valid"}, signed_in)
    check(f"[{label}] signed in + valid body → 201", status == 201, str(status))
    check(
        f"[{label}] the handler ran for that one request only",
        guarded_count() == before + 1,
        str(guarded_count() - before),
    )


def _asgi_dispatch() -> None:
    print("\n── dispatch (ASGI) ──")
    client = TestClient(app)

    def asgi_post(path: str, body: dict[str, str], headers: dict[str, str] | None):
        r = client.post(path, json=body, headers=headers)
        errors = r.json().get("errors", {}) if r.status == 400 else {}
        return r.status, errors

    _guard_before_body(asgi_post, lambda: COUNTS["guarded"], "ASGI")

    before = COUNTS["notes"]
    r = client.post("/notes", json={"title": "hello", "tags": ["a"]})
    got = r.json()
    check("a JSON body arrives as the declared model", got.get("model") == "NoteIn")
    check(
        "with its values and defaults",
        got.get("title") == "hello"
        and got.get("revision") == 1
        and got.get("tags") == ["a"],
        repr(got),
    )
    check("and the handler ran once", COUNTS["notes"] == before + 1)

    before = COUNTS["notes"]
    r = client.post("/notes", json={"body": "no title"})
    got = r.json()
    check("a refused JSON body is a 400", r.status == 400, str(r.status))
    check(
        "with the unified body naming the field",
        set(got) == {"detail", "status", "errors"}
        and got["status"] == 400
        and "title" in got["errors"],
        repr(got),
    )
    check("and the handler never ran", COUNTS["notes"] == before)

    r = client.post(
        "/notes", data=b"{not json", headers={"content-type": "application/json"}
    )
    check("a body that is not JSON is a 400", r.status == 400)

    r = client.post(
        "/notes",
        data="title=hello&revision=5&pinned=on&tags=a&tags=b&_csrf_token=tok",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    got = r.json()
    check("a form body arrives as the model", r.status == 201, repr(got))
    check(
        "its text coerced to the field types",
        got.get("revision") == 5 and got.get("pinned") is True,
        repr(got),
    )
    check("a list field takes every repeated value", got.get("tags") == ["a", "b"])
    check("the CSRF token is not part of the body", "_csrf_token" not in got)

    r = client.post(
        "/notes",
        data="title=hello&title=again",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    got = r.json()
    check(
        "a scalar sent twice is refused by name, not one of them kept",
        r.status == 400 and "title" in got.get("errors", {}),
        repr(got),
    )

    r = client.post(
        "/notes",
        data={"title": "multipart", "revision": "7"},
        files={"attachment": ("a.txt", b"file bytes", "text/plain")},
    )
    got = r.json()
    check(
        "multipart form fields are read",
        r.status == 201
        and got.get("title") == "multipart"
        and got.get("revision") == 7,
        repr(got),
    )

    r = client.post("/notes", json={"title": "hello", "surprise": 1})
    got = r.json()
    check(
        "an unknown key follows the default extra policy (ignored)",
        r.status == 201 and "surprise" not in got,
        repr(got),
    )
    r = client.post("/strict", json={"name": "x", "surprise": 1})
    check(
        "and extra='forbid' refuses it with the unified 400",
        r.status == 400 and "errors" in r.json(),
        repr(r.json()),
    )

    r = client.post("/people", json={"name": "n", "contact": {"email": "a@b.c"}})
    check(
        "a nested model arrives validated",
        r.status == 201 and r.json().get("contact") == {"email": "a@b.c"},
        repr(r.json()),
    )

    r = client.post(
        "/form-page",
        data="revision=zz",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    check(
        "read_body lets a handler answer its own refusal",
        r.json() == {"refused": ["revision", "title"]},
        repr(r.json()),
    )


def _declarations() -> None:
    print("\n── declarations ──")
    check("a validation model is a body model", is_body_model(NoteIn))
    check("an ORM model is not", not is_body_model(NoteRow))
    check("BaseModel itself is not", not is_body_model(BaseModel))

    def boot_error(register) -> str:
        bad = HyperApp(title="bad")
        register(bad)
        try:
            bad._prepare_for_service()
        except TypeError as exc:
            return str(exc)
        return ""

    def two_bodies(bad: HyperApp) -> None:
        @bad.post("/x")
        async def x(request, a: NoteIn, b: StrictIn):
            return {}

    def body_on_get(bad: HyperApp) -> None:
        @bad.get("/x")
        async def x(request, a: NoteIn):
            return {}

    def body_as_path_param(bad: HyperApp) -> None:
        @bad.post("/x/{a}")
        async def x(request, a: NoteIn):
            return {}

    def row_param(bad: HyperApp) -> None:
        @bad.post("/x")
        async def x(request, row: NoteRow | None = None):
            return {}

    check("two bodies stop the boot", "more than one" in boot_error(two_bodies))
    check("a body on GET stops the boot", "carries no body" in boot_error(body_on_get))
    check(
        "a path parameter as the body stops the boot",
        "path parameter" in boot_error(body_as_path_param),
    )
    check("an ORM model parameter boots", boot_error(row_param) == "")


def _openapi() -> None:
    print("\n── OpenAPI ──")
    spec = generate_openapi(app)
    schemas = spec["components"]["schemas"]
    post = spec["paths"]["/notes"]["post"]
    content = post.get("requestBody", {}).get("content", {})
    check(
        "the body is documented for JSON and both form encodings",
        set(content)
        == {
            "application/json",
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        },
        repr(sorted(content)),
    )
    check(
        "each as a reference to the model's component",
        all(
            v.get("schema") == {"$ref": "#/components/schemas/NoteIn"}
            for v in content.values()
        ),
        repr(content),
    )
    note_schema = schemas.get("NoteIn", {})
    check(
        "the component is the model's JSON Schema",
        note_schema.get("properties", {}).get("title", {}).get("minLength") == 3
        and note_schema.get("required") == ["title"],
        repr(note_schema),
    )
    check("a refused body is documented as a 400", "400" in post["responses"])
    person = schemas.get("PersonIn", {})
    check(
        "a nested model is its own component, referenced",
        person.get("properties", {}).get("contact")
        == {"$ref": "#/components/schemas/Contact"}
        and "email" in schemas.get("Contact", {}).get("properties", {}),
        repr(person),
    )
    check(
        "an operation declaring no body has none",
        "requestBody" not in spec["paths"]["/plain"]["get"],
    )


# ── Native path ──────────────────────────────────────────────────────────────


def _counts(s: Session) -> dict[str, int]:
    return s.get("/counts").json


def _native() -> None:
    print("\n── native server, PRE_VALIDATION on ──")
    runner = AppRunner(
        module_app="scripts.test_body_model_declaration:app",
        port=PORT,
        env={"HYPER_PRE_VALIDATION": "1"},
    )
    runner.start()
    try:
        s = Session(base_url=runner.url())

        def native_post(
            path: str, body: dict[str, str], headers: dict[str, str] | None
        ):
            r = s.post(path, body=body, headers=headers)
            errors = obj(r.expect(400), "errors") if r.status == 400 else {}
            return r.status, errors

        # The native pre-pass must not answer a guarded route: its guard reads
        # the session the middleware chain establishes, after the pre-pass.
        _guard_before_body(
            native_post, lambda: _counts(s)["guarded"], "native, PRE_VALIDATION on"
        )

        before = _counts(s)
        r = s.post("/notes", body={"body": "no title"})
        after = _counts(s)
        check("a JSON body missing a field is a 400", r.status == 400, str(r.status))
        got = r.expect(400)
        check(
            "keyed by the field's own name, as Python keys it",
            list(obj(got, "errors")) == ["title"],
            repr(got),
        )
        check(
            "refused before the middleware chain (natively)",
            after["chain_posts"] == before["chain_posts"]
            and after["notes"] == before["notes"],
            f"{before} -> {after}",
        )

        before = _counts(s)
        r = s.post("/notes", body={"title": "native ok", "revision": 3})
        check(
            "a valid JSON body reaches the handler as the model",
            field(r.expect(201), "model", str) == "NoteIn",
            r.body[:200],
        )
        check("once", _counts(s)["notes"] == before["notes"] + 1)

        r = s.post(
            "/notes",
            body="title=from+a+form&revision=4&tags=x&tags=y",
            content_type="application/x-www-form-urlencoded",
        )
        got = r.expect(201)
        check(
            "a form post on the same route is read as fields, not refused as JSON",
            field(got, "title", str) == "from a form"
            and field(got, "revision", int) == 4
            and strs(got, "tags") == ["x", "y"],
            r.body[:200],
        )

        r = s.post_multipart("/notes", {"title": "multipart native", "revision": "9"})
        check(
            "a multipart post too",
            field(r.expect(201), "revision", int) == 9,
            r.body[:200],
        )

        before = _counts(s)
        r = s.post(
            "/notes",
            body="body=no+title",
            content_type="application/x-www-form-urlencoded",
        )
        after = _counts(s)
        check(
            "a refused form is refused in Python with the same key",
            list(obj(r.expect(400), "errors")) == ["title"],
            r.body[:200],
        )
        check(
            "after the chain ran",
            after["chain_posts"] == before["chain_posts"] + 1
            and after["notes"] == before["notes"],
        )

        r = s.post("/notes", body={"title": "hello", "revision": "not a number"})
        check(
            "a refusal only Python makes is the same unified 400",
            "revision" in obj(r.expect(400), "errors"),
            r.body[:200],
        )
    finally:
        runner.stop()


def main() -> bool:
    _declarations()
    _asgi_dispatch()
    _openapi()
    _native()
    return finish()


if __name__ == "__main__":
    run_main(main)
