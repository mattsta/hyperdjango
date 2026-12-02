# hyper-test: unit
"""The published API document declares every status the framework answers with.

``hyperdjango/exceptions.py`` enumerates seven statuses, one per thing the
caller must do differently. The OpenAPI generator declared two of them — 400
where a body was accepted and 404 where a path parameter existed — so a
generated client handled those and treated 401, 403, 405, 409 and 429 as
unknown. For 429 that means no back-off; for 401 it means no re-authentication.
The guarantee the document made to clients was narrower than the one the code
kept.

The statuses now come from ONE list, ``exceptions.ERROR_STATUSES``, which the
generator reads for both the set and the description of each error response. A
status can no longer be published with wording that disagrees with the rule, and
a status added to the rule cannot be left undeclared.

What this proves: every status in the list is declared on an operation that can
actually answer with it, each referencing the single shared ``Error`` component
rather than an anonymous copy; and the derivation stays honest in the other
direction — a collection endpoint gets no 404, an unguarded open endpoint gets
no 403, a plain function route gets neither 406 nor 415. Reverting the generator
to the two-status rule fails the first group; declaring the statuses
unconditionally fails the second.

405 is the case where the document and the wire had drifted apart: it was
published for every viewset operation, but ``APIRouter`` registers one route per
implemented method, so a method a viewset does not implement matches no route
and is answered 404 — a client branched on a 405 that never arrives and read the
404 it did get as "resource gone" rather than "wrong method". It is published
now only where the route matches and the dispatcher refuses, which is a
class-based view registered under a method it does not implement.
"""

from hyperdjango import HyperApp, Response
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.exceptions import ERROR_STATUSES
from hyperdjango.guard import Require, guard
from hyperdjango.openapi import generate_openapi
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.rest import (
    AllowAny,
    APIRouter,
    IsAuthenticated,
    ModelViewSet,
    UserRateThrottle,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import View

SECRET = "openapi-error-statuses-secret-0123456789"


def _authenticated_app() -> HyperApp:
    """An app shaped like a real service: auth, a rate limiter, a guarded
    route, a viewset with throttles, and a collection/detail pair."""
    app = HyperApp(debug=False)
    app.use(SessionAuth(secret=SECRET))
    app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))

    @app.get("/notes")
    async def list_notes(request):
        """Every note."""
        return Response.json([])

    @app.get("/notes/{note_id:int}")
    async def get_note(request, note_id: int):
        """One note."""
        return Response.json({"id": note_id})

    @app.post("/notes")
    async def create_note(request):
        """Add a note."""
        return Response.json({}, status=201)

    @app.get("/admin/audit")
    @guard(Require.role("admin"))
    async def audit(request):
        """Admin only."""
        return Response.json([])

    class ThrottledViewSet(ModelViewSet):
        permission_classes = (IsAuthenticated,)
        throttle_classes = (UserRateThrottle,)

        async def list(self, request):
            return Response.json([])

        async def create(self, request):
            return Response.json({}, status=201)

        async def retrieve(self, request, pk=None):
            return Response.json({})

    router = APIRouter()
    router.register("widgets", ThrottledViewSet, basename="widget")
    router.mount(app.router)

    # A class-based view registered under a method it does not implement: the
    # one shape that really answers 405, because the route matches and the
    # dispatcher refuses. Everything an APIRouter registers is a method the
    # viewset implements, so an unsupported method there matches no route at
    # all and the answer is a 404.
    class ReadOnlyPage(View):
        async def get(self, request, **kwargs):
            """A page."""
            return Response.json({})

    app.route("/pages", methods=["GET", "POST"])(ReadOnlyPage.as_view())
    return app


def _open_app() -> HyperApp:
    """The opposite shape: no auth, no limiter, no guards, no viewsets."""
    app = HyperApp(debug=False)

    @app.get("/ping")
    async def ping(request):
        """Liveness."""
        return Response.json({"ok": True})

    return app


def _responses(spec, path: str, method: str) -> dict:
    return spec["paths"][path][method]["responses"]


def main() -> bool:
    spec = generate_openapi(_authenticated_app(), title="Notes", version="1.0.0")
    paths = spec["paths"]

    declared: set[int] = set()
    ref = {"$ref": "#/components/schemas/Error"}
    for path_item in paths.values():
        for operation in path_item.values():
            for code, response in operation["responses"].items():
                status = int(code)
                if status < 400:
                    continue
                declared.add(status)
                check(
                    f"{path_item is not None and code} refs the one Error component",
                    response["content"]["application/json"]["schema"] == ref,
                    repr(response),
                )
                check(
                    f"{code} carries the framework's own description",
                    response["description"] == ERROR_STATUSES[status],
                    response["description"],
                )

    for status in ERROR_STATUSES:
        check(
            f"the document declares {status} somewhere",
            status in declared,
            f"declared={sorted(declared)}",
        )

    check(
        "the document declares nothing outside the rule",
        declared <= set(ERROR_STATUSES),
        f"declared={sorted(declared)}",
    )

    # Honest in the other direction: these are NOT declared where they cannot
    # happen. Without this half, "declare all seven" degenerates into declaring
    # seven statuses on every operation, which misleads a client just as much.
    collection = _responses(spec, "/notes", "get")
    check(
        "a collection GET has no 404", "404" not in collection, str(sorted(collection))
    )
    check(
        "a collection GET has no 409", "409" not in collection, str(sorted(collection))
    )
    check(
        "a collection GET has no 400", "400" not in collection, str(sorted(collection))
    )
    check(
        "a collection GET has no 405", "405" not in collection, str(sorted(collection))
    )
    # A plain function route renders no representation of its own choosing and
    # parses no body through the REST parser: neither refusal is reachable.
    check("a plain function route has no 406", "406" not in collection, str(collection))
    check(
        "a plain function route has no 415",
        "415" not in _responses(spec, "/notes", "post"),
        str(_responses(spec, "/notes", "post")),
    )

    detail = _responses(spec, "/notes/{note_id}", "get")
    check("a detail GET has a 404", "404" in detail, str(sorted(detail)))

    create = _responses(spec, "/notes", "post")
    check("a POST has a 400", "400" in create, str(sorted(create)))
    check("a POST has a 409", "409" in create, str(sorted(create)))

    guarded = _responses(spec, "/admin/audit", "get")
    check("a guarded route has a 403", "403" in guarded, str(sorted(guarded)))
    check("a guarded route has a 401", "401" in guarded, str(sorted(guarded)))

    viewset = _responses(spec, "/widgets", "get")
    check("a throttled viewset route has a 429", "429" in viewset, str(sorted(viewset)))
    # Content negotiation runs for every REST view, so 406 is reachable on all
    # of them; the body parser only runs where a body is read.
    check("a viewset route has a 406", "406" in viewset, str(sorted(viewset)))
    check("a viewset GET has no 415", "415" not in viewset, str(sorted(viewset)))
    viewset_post = _responses(spec, "/widgets", "post")
    check("a viewset POST has a 415", "415" in viewset_post, str(sorted(viewset_post)))

    # The router registers only the methods the viewset implements, so an
    # unsupported method never reaches the dispatcher: the answer is 404, and
    # a published 405 would send a client down a branch that never arrives.
    check(
        "a viewset route the router fully covers has no 405",
        "405" not in viewset,
        str(sorted(viewset)),
    )
    refused = _responses(spec, "/pages", "post")
    check("a method the view refuses has a 405", "405" in refused, str(sorted(refused)))
    served = _responses(spec, "/pages", "get")
    check(
        "a method the view serves has no 405", "405" not in served, str(sorted(served))
    )

    open_spec = generate_openapi(_open_app(), title="Ping", version="1.0.0")
    ping = _responses(open_spec, "/ping", "get")
    check(
        "an unauthenticated app declares no 401", "401" not in ping, str(sorted(ping))
    )
    check("an unlimited app declares no 429", "429" not in ping, str(sorted(ping)))
    check("an open route declares no 403", "403" not in ping, str(sorted(ping)))

    # AllowAny is the open default and must not read as a policy check.
    check(
        "AllowAny is the name the derivation treats as open",
        AllowAny.__name__ == "AllowAny",
    )

    return finish()


if __name__ == "__main__":
    run_main(main)
