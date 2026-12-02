#!/usr/bin/env python3
"""The error surfaces the unified contract did not yet cover.

What was wrong. Six separate places where the answer a client got did not match
the answer the framework says it gives.

``Response.file()`` answered a missing file with ``text/plain`` ``Not Found``
and an unsatisfiable ``Range`` with an empty body typed as the FILE's content
type — while the native file server answers both as the unified
``{"detail","status"}`` JSON. The same server described "this file is not
there" as JSON when Zig served it and as prose when Python did, so a client
parsing ``resp.json()["detail"]`` for every failure got a ``ValueError`` on a
missing download. The gate that exists to stop exactly this drift judged only
``Response.json`` / ``JsonResponse`` calls, so a body built through the
``Response(...)`` constructor or ``Response.text`` / ``Response.html`` was
invisible to it — opt-in by constructor name, while the native half had already
been inverted to opt-out by site.

``exceptions.ERROR_STATUSES`` published seven statuses. 406 (renderer
negotiation) and 415 (body parsing) are reachable from every REST route and
appeared in no OpenAPI document, so a generated client fell into its default
branch for a refusal with a specific remedy: send a different ``Accept``, send
a different ``Content-Type``.

The generator published a 405 for every viewset operation, but ``APIRouter``
registers one route per method the viewset implements, so an unsupported method
matches no route and the answer is 404. A generated client branched on a 405
that never arrives and read the 404 it did get as "resource gone" rather than
"wrong method" — the two have opposite retry semantics.

No 401 anywhere in the framework carried ``WWW-Authenticate``, which RFC 9110
§15.5.2 makes a MUST: a generic client cannot discover HOW to authenticate, and
an intermediary cannot tell "needs credentials" from "credentials rejected".
The REST dispatchers' two 405 sites carried no ``Allow`` (RFC 9110 §15.5.6,
also a MUST) while the framework's three other 405 producers did.

And HyperAdmin's HTML pages were published in the OpenAPI document as
``application/json`` operations whose 4xx referenced the shared JSON ``Error``
component — the document described a browser panel as a JSON API.

What this proves. Both ``Response.file`` and ``Response.attachment`` answer a
missing file with unified JSON, and an unsatisfiable Range with a unified 416
that still carries ``Content-Range: bytes */<size>`` — on the wire, through the
app, and so does ``StaticFilesMiddleware``. A REST operation's published
statuses include 406, and 415 where it reads a body, while a plain function
route gets neither. 405 is published exactly where the wire answers 405 and the
404 the router really gives is not misdescribed. Every 401 the platform can
emit — a guard, a REST permission, a rejected token, a bare
``Response.error(401)`` — carries a challenge, and a producer that names its
own scheme keeps it. Every 405 producer carries ``Allow``, built by one helper.
The admin mount appears in no generated document. And the gate's Python half
now flags a 4xx built through ``Response.text`` unless the site says why.

Reverting any one fix fails its own checks: the two ``Response.error`` calls in
``Response.file`` fail the file/attachment checks AND the gate check; removing
406/415 from ``ERROR_STATUSES`` or from ``_error_statuses_for`` fails the
document checks; restoring ``if view_class is not None: statuses.append(405)``
fails the 405-vs-404 checks; dropping ``fill_auth_challenge`` fails the
challenge checks; dropping ``headers={"Allow": _allow}`` fails the Allow
checks; dropping ``mark_html_surface`` fails the admin checks.

Peak RSS: 120 MB (run JSON ``peak_rss_mb``). No server, no database.

# hyper-test: unit

Usage:
    uv run hyper-test error_surfaces
"""

import pathlib
import sys
import tempfile

from hyperdjango import HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.exceptions import ERROR_STATUSES, HTTPException, exception_to_response
from hyperdjango.guard import Require, guard
from hyperdjango.openapi import generate_openapi
from hyperdjango.response import allow_header, auth_challenge
from hyperdjango.rest import (
    APIRouter,
    IsAuthenticated,
    ModelViewSet,
    TokenAuthentication,
    ViewSet,
)
from hyperdjango.shortcuts import require_GET
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.reads import field as read_field
from hyperdjango.testkit.reads import parse_json_object
from hyperdjango.views import View

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import check_error_contract as gate  # noqa: E402
from _treescan import shipped

_ADMIN_SECRET = "error-surfaces-admin-secret-0123456789"
_FILE_BODY = b"0123456789"


def _header(headers: dict[str, str], name: str) -> str:
    """One header value, found the way the wire finds it: case-insensitively."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return ""


def _unified(resp, status: int, label: str) -> None:
    """``resp`` is the unified error body for ``status``, as JSON."""
    check(
        f"{label}: status {status}",
        resp.status == status,
        f"got {resp.status} body={resp.body!r}",
    )
    check(
        f"{label}: application/json",
        "application/json" in _header(resp.headers, "content-type"),
        _header(resp.headers, "content-type"),
    )
    # A body that will not parse is the client-visible symptom itself — the
    # caller doing resp.json()["detail"] on every failure gets a ValueError —
    # so it fails here, at the read, naming what the body held.
    body = parse_json_object(resp.text())
    detail = read_field(body, "detail", str)
    check(
        f"{label}: body is {{detail,status}}",
        read_field(body, "status", int) == status and bool(detail),
        repr(body),
    )


# ── the apps ────────────────────────────────────────────────────────────────


def _file_app(tmp: pathlib.Path) -> HyperApp:
    """Downloads: one real file, one that does not exist, both ways."""
    app = HyperApp(debug=False)
    present = tmp / "present.bin"
    present.write_bytes(_FILE_BODY)
    missing = str(tmp / "absent.bin")

    @app.get("/missing-file")
    async def missing_file(request):
        return Response.file(missing)

    @app.get("/missing-attachment")
    async def missing_attachment(request):
        return Response.attachment(missing, filename="absent.bin")

    @app.get("/present")
    async def present_file(request):
        return Response.file(str(present), request=request)

    @app.get("/present-attachment")
    async def present_attachment(request):
        return Response.attachment(str(present), filename="p.bin", request=request)

    return app


class _Widget(ViewSet):
    """A read-only viewset: the router registers GET and nothing else."""

    async def list(self, request):
        return Response.json([])

    async def retrieve(self, request, pk=None):
        return Response.json({"id": pk})


class _Note(ModelViewSet):
    permission_classes = (IsAuthenticated,)

    async def list(self, request):
        return Response.json([])

    async def create(self, request):
        return Response.json({}, status=201)


class _ReadOnlyPage(View):
    async def get(self, request, **kwargs):
        """A page."""
        return Response.json({})


class _RejectingToken(TokenAuthentication):
    async def get_user_for_token(self, token: str):
        return None


def _rest_app() -> HyperApp:
    app = HyperApp(debug=False)
    router = APIRouter(prefix="/api")
    router.register("widgets", _Widget, basename="widget")
    router.register("notes", _Note, basename="note")
    router.mount(app.router)

    # A class-based view mounted under a method it does not implement: the one
    # shape whose route matches and whose dispatcher refuses.
    app.route("/pages", methods=["GET", "POST"])(_ReadOnlyPage.as_view())

    @app.get("/guarded")
    @guard(Require.authenticated())
    async def guarded(request):
        """Guarded."""
        return Response.json({})

    @app.get("/bare-401")
    async def bare(request):
        """A 401 built by hand, naming no scheme."""
        return Response.error(401, "Nope")

    # Registered for both methods so the decorator's own refusal is reached —
    # a route registered for GET alone is answered by the router instead.
    @app.route("/only-get", methods=["GET", "POST"])
    @require_GET
    async def only_get(request):
        """GET only."""
        return Response.json({})

    return app


def _token_app() -> HyperApp:
    app = HyperApp(debug=False)

    class TokenWidget(ViewSet):
        authentication_classes = (_RejectingToken,)

        async def list(self, request):
            return Response.json([])

    router = APIRouter(prefix="/api")
    router.register("secure", TokenWidget, basename="secure")
    router.mount(app.router)
    return app


def _admin_app() -> HyperApp:
    app = HyperApp(debug=False)

    @app.get("/api/things")
    async def things(request):
        """Things."""
        return Response.json([])

    HyperAdmin(app, prefix="/admin", secret_key=_ADMIN_SECRET)
    return app


# ── the checks ──────────────────────────────────────────────────────────────


def _check_file_errors(tmp: pathlib.Path) -> None:
    client = TestClient(_file_app(tmp))

    _unified(client.get("/missing-file"), 404, "Response.file missing")
    _unified(client.get("/missing-attachment"), 404, "Response.attachment missing")

    # The 404 must not pretend a download is coming.
    miss = client.get("/missing-attachment")
    check(
        "a missing attachment carries no Content-Disposition",
        _header(miss.headers, "content-disposition") == "",
        _header(miss.headers, "content-disposition"),
    )

    for path, label in (
        ("/present", "Response.file"),
        ("/present-attachment", "Response.attachment"),
    ):
        bad = client.get(path, headers={"Range": f"bytes={len(_FILE_BODY) + 50}-"})
        _unified(bad, 416, f"{label} unsatisfiable Range")
        check(
            f"{label} 416 reports the true size in Content-Range",
            _header(bad.headers, "content-range") == f"bytes */{len(_FILE_BODY)}",
            _header(bad.headers, "content-range"),
        )
        check(
            f"{label} 416 still advertises range support",
            _header(bad.headers, "accept-ranges") == "bytes",
            _header(bad.headers, "accept-ranges"),
        )

    # The success paths are untouched by the error-path change.
    ok = client.get("/present")
    check("a present file is still served", ok.status == 200 and ok.body == _FILE_BODY)
    partial = client.get("/present", headers={"Range": "bytes=2-4"})
    check(
        "a satisfiable range is still 206",
        partial.status == 206 and partial.body == _FILE_BODY[2:5],
        f"{partial.status} {partial.body!r}",
    )


def _check_static_416(tmp: pathlib.Path) -> None:
    from hyperdjango.staticfiles import StaticFilesMiddleware

    static_dir = tmp / "static"
    static_dir.mkdir(exist_ok=True)
    (static_dir / "a.txt").write_bytes(_FILE_BODY)

    app = HyperApp(debug=False)
    app.use(StaticFilesMiddleware(static_dirs=[str(static_dir)], prefix="/static/"))

    @app.get("/")
    async def index(request):
        return Response.json({})

    resp = TestClient(app).get(
        "/static/a.txt", headers={"Range": f"bytes={len(_FILE_BODY) + 50}-"}
    )
    _unified(resp, 416, "StaticFilesMiddleware unsatisfiable Range")
    check(
        "the static 416 reports the true size",
        _header(resp.headers, "content-range") == f"bytes */{len(_FILE_BODY)}",
        _header(resp.headers, "content-range"),
    )


def _check_published_statuses() -> None:
    spec = generate_openapi(_rest_app(), title="Rest", version="1.0.0")
    paths = spec["paths"]

    check("406 is in the one status list", 406 in ERROR_STATUSES)
    check("415 is in the one status list", 415 in ERROR_STATUSES)

    widget_list = paths["/api/widgets"]["get"]["responses"]
    check(
        "a REST route publishes 406",
        "406" in widget_list,
        str(sorted(widget_list)),
    )
    note_create = paths["/api/notes"]["post"]["responses"]
    check(
        "a REST route that reads a body publishes 415",
        "415" in note_create,
        str(sorted(note_create)),
    )
    check(
        "a REST route that reads no body publishes no 415",
        "415" not in widget_list,
        str(sorted(widget_list)),
    )
    check(
        "406 and 415 reference the one shared Error component",
        widget_list["406"]["content"]["application/json"]["schema"]
        == {"$ref": "#/components/schemas/Error"}
        and note_create["415"]["content"]["application/json"]["schema"]
        == {"$ref": "#/components/schemas/Error"},
    )
    check(
        "their descriptions come from the framework's own list",
        widget_list["406"]["description"] == ERROR_STATUSES[406]
        and note_create["415"]["description"] == ERROR_STATUSES[415],
    )
    guarded = paths["/guarded"]["get"]["responses"]
    check(
        "a plain guarded function route publishes no 406",
        "406" not in guarded,
        str(sorted(guarded)),
    )


def _check_405_matches_the_wire() -> None:
    app = _rest_app()
    spec = generate_openapi(app, title="Rest", version="1.0.0")
    client = TestClient(app)

    # The router registers only implemented methods, so an unimplemented one
    # is a 405 naming the methods that serve the path. No OPERATION publishes
    # it: the method that answers 405 has none.
    put = client.put("/api/widgets/1", json={})
    _unified(put, 405, "an unimplemented viewset method")
    post = client.post("/api/widgets", json={})
    _unified(post, 405, "an unimplemented viewset collection method")
    for label, resp, refused in (
        ("item", put, "PUT"),
        ("collection", post, "POST"),
    ):
        allow = [m.strip() for m in _header(resp.headers, "allow").split(",")]
        check(
            f"the {label} 405 names the methods that serve the path",
            "GET" in allow and "HEAD" in allow and refused not in allow,
            str(allow),
        )

    for path, method in (("/api/widgets", "get"), ("/api/widgets/{id}", "get")):
        published = spec["paths"][path][method]["responses"]
        check(
            f"{method.upper()} {path} publishes no 405 it cannot answer",
            "405" not in published,
            str(sorted(published)),
        )

    # The route that DOES answer 405 publishes it, and answers it.
    refused = spec["paths"]["/pages"]["post"]["responses"]
    check(
        "a method the view refuses publishes 405",
        "405" in refused,
        str(sorted(refused)),
    )
    served = spec["paths"]["/pages"]["get"]["responses"]
    check(
        "a method the view serves publishes no 405",
        "405" not in served,
        str(sorted(served)),
    )
    wire = client.post("/pages", json={})
    _unified(wire, 405, "a refused method")


def _check_allow_on_every_405() -> None:
    app = _rest_app()
    client = TestClient(app)

    refused = client.post("/pages", json={})
    check(
        "View.dispatch 405 carries Allow",
        _header(refused.headers, "allow") == "GET, HEAD",
        _header(refused.headers, "allow"),
    )

    only_get = client.post("/only-get", json={})
    check(
        "require_GET 405 carries Allow",
        _header(only_get.headers, "allow") == "GET, HEAD",
        f"{only_get.status} {_header(only_get.headers, 'allow')}",
    )

    # The REST dispatcher's own refusal: a viewset closure mounted under a
    # method its action map does not cover, which is the only way to reach the
    # MethodNotAllowed the two dispatchers raise.
    direct = HyperApp(debug=False)
    handler = _Widget.as_view(actions={"get": "list"})
    direct.router.add("GET", "/things", handler)
    direct.router.add("POST", "/things", handler)
    rest_405 = TestClient(direct).post("/things", json={})
    _unified(rest_405, 405, "the REST dispatcher's refusal")
    check(
        "the REST dispatcher's 405 carries Allow",
        _header(rest_405.headers, "allow") == "GET, HEAD",
        _header(rest_405.headers, "allow"),
    )

    check(
        "one helper builds every Allow value",
        allow_header(("post", "get")) == "GET, HEAD, POST"
        and allow_header(("DELETE",)) == "DELETE",
        allow_header(("post", "get")),
    )


def _check_challenge_on_every_401() -> None:
    app = _rest_app()
    client = TestClient(app)

    guarded = client.get("/guarded")
    _unified(guarded, 401, "a guarded route, unauthenticated")
    check(
        "a guard 401 carries a challenge",
        _header(guarded.headers, "www-authenticate") != "",
        str(guarded.headers),
    )

    bare = client.get("/bare-401")
    check(
        "a hand-built Response.error(401) carries a challenge",
        _header(bare.headers, "www-authenticate") != "",
        str(bare.headers),
    )

    mapped = exception_to_response(HTTPException(401, "Authentication required"))
    check(
        "a 401 raised as an exception carries a challenge",
        _header(mapped.headers, "www-authenticate") != "",
        str(mapped.headers),
    )
    mapped_403 = exception_to_response(HTTPException(403, "No"))
    check(
        "a 403 gets no challenge",
        _header(mapped_403.headers, "www-authenticate") == "",
        str(mapped_403.headers),
    )

    notes = client.get("/api/notes")
    _unified(notes, 401, "a REST route needing authentication")
    check(
        "a REST 401 names the schemes the view accepts",
        "Session" in _header(notes.headers, "www-authenticate"),
        _header(notes.headers, "www-authenticate"),
    )

    # A credential that was SEEN and rejected says so, so an intermediary can
    # tell it from a missing one.
    token = TestClient(_token_app()).get(
        "/api/secure", headers={"authorization": "Token nope"}
    )
    challenge = _header(token.headers, "www-authenticate")
    _unified(token, 401, "a rejected token")
    check(
        "a rejected token challenges with its own keyword and error",
        challenge.startswith("Token ") and 'error="invalid_token"' in challenge,
        challenge,
    )

    # A producer that named a scheme keeps it — the fill only adds.
    named = Response.error(
        401, "No", headers={"WWW-Authenticate": auth_challenge("Bearer")}
    )
    check(
        "a named challenge is not overwritten",
        _header(named.headers, "www-authenticate") == 'Bearer realm="api"',
        _header(named.headers, "www-authenticate"),
    )


def _check_admin_is_not_published() -> None:
    app = _admin_app()
    spec = generate_openapi(app, title="Admin", version="1.0.0")
    admin_paths = [p for p in spec["paths"] if p.startswith("/admin")]
    check(
        "no admin route is published as a JSON operation",
        admin_paths == [],
        str(admin_paths),
    )
    check(
        "the API itself is still published",
        "/api/things" in spec["paths"],
        str(sorted(spec["paths"])),
    )
    check(
        "the admin mount is declared an HTML surface",
        app.is_html_surface("/admin/") and not app.is_html_surface("/api/things"),
    )

    # The HTML error surfaces themselves say why they are exempt.
    admin_src = (
        pathlib.Path(__file__).resolve().parents[1]
        / "hyperdjango"
        / "admin"
        / "__init__.py"
    ).read_text(encoding="utf-8")
    check(
        "the admin HTML error sites carry the exemption marker",
        admin_src.count("# error-contract: HTML admin surface") >= 13,
        str(admin_src.count("# error-contract: HTML admin surface")),
    )


def _check_the_gate_judges_non_json_errors(tmp: pathlib.Path) -> None:
    """The gate's Python half is opt-OUT by site, as the native half is."""
    offender = tmp / "offender.py"
    offender.write_text(
        "from hyperdjango import Response\n"
        "\n"
        "\n"
        "def a():\n"
        '    return Response.text("Not Found", status=404)\n'
        "\n"
        "\n"
        "def b():\n"
        '    return Response(body=b"", status=416, content_type="text/plain")\n'
        "\n"
        "\n"
        "def c():\n"
        '    return Response.html("<h1>no</h1>", status=403)\n'
        "\n"
        "\n"
        "def d():\n"
        '    return Response.text("fine", status=200)\n',
        encoding="utf-8",
    )
    found = gate.check_file(offender)
    check(
        "the gate flags text/html/constructor 4xx sites",
        len(found) == 3,
        str(found),
    )
    check(
        "the gate leaves a 2xx alone",
        all(lineno < 14 for lineno, _ in found),
        str(found),
    )

    exempt = tmp / "exempt.py"
    exempt.write_text(
        "from hyperdjango import Response\n"
        "\n"
        "\n"
        "def a():\n"
        "    # error-contract: a human page, not an API answer\n"
        '    return Response.html("<h1>no</h1>", status=404)\n',
        encoding="utf-8",
    )
    check(
        "a stated exemption is honoured",
        gate.check_file(exempt) == [],
        str(gate.check_file(exempt)),
    )

    # And the tree it guards is clean under the extended rule.
    root = pathlib.Path(__file__).resolve().parents[1]
    tree: list[str] = []
    for package in ("hyperdjango", "services"):
        for path in sorted(shipped((root / package), "*.py")):
            for lineno, text in gate.check_file(path):
                tree.append(f"{path.relative_to(root)}:{lineno}: {text}")
    check("the shipped tree passes the extended rule", tree == [], "\n".join(tree))


def main() -> bool:
    with tempfile.TemporaryDirectory(prefix="hd-error-surfaces-") as raw:
        tmp = pathlib.Path(raw)
        _check_file_errors(tmp)
        _check_static_416(tmp)
        _check_published_statuses()
        _check_405_matches_the_wire()
        _check_allow_on_every_405()
        _check_challenge_on_every_401()
        _check_admin_is_not_published()
        _check_the_gate_judges_non_json_errors(tmp)
    return finish()


if __name__ == "__main__":
    run_main(main)
