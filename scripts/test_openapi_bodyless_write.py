# hyper-test: unit
"""A write operation that reads no body no longer claims to accept any JSON.

The generator forced a ``requestBody`` onto every POST, PUT and PATCH. A
handler that declared no shape got the placeholder
``{"required": false, "schema": {"type": "object"}}`` — which does not mean
"takes no body". In OpenAPI it means the operation accepts any JSON document
whatsoever, optionally. That is a promise no consumer can act on: a generated
client gives the call an untyped body parameter it has no idea how to fill,
and Swagger's "Try it out" offers to send ``{}`` to an endpoint that will
never look at it. The way OpenAPI spells "this operation reads no body" is to
omit the member, and the generator had no way to say it.

That mattered most where it was most likely to be right. The organization
layer's ``POST /orgs/{slug}/switch`` takes the organization from the path and
the caller from the session and genuinely reads nothing off the wire; it was
the one operation in the layer with no serializer to declare, and so the one
the document described as accepting anything.

The rule is now the same for every method: an operation carries a
``requestBody`` exactly when its handler declared the shape, by serializer
annotation or by ``@api_input``, and a declared body is always required. What
does not change is the 400: a write handler that declares no serializer still
validates whatever it reads by hand, so it still answers 400 and the document
still says so.

What this proves: a bodyless POST carries no ``requestBody`` key and a POST
with ``@api_input`` carries its serializer's ``$ref`` marked required; the same
holds for PUT and PATCH; a bodyless write still declares 400; and a GET is
unaffected. Restoring the placeholder gives the bodyless operations a
``requestBody`` again and fails the checks that say they have none.

Run: uv run hyper-test openapi_bodyless_write
"""

from hyperdjango import HyperApp, Response
from hyperdjango.openapi import api_input, generate_openapi
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.testkit import check, finish, run_main


class SwitchRequest(Serializer):
    """A declared body, so the document has a shape to carry."""

    slug: str = SerializerField(min_length=1, max_length=64)
    remember: bool = SerializerField(required=False, default=False)


def build_app() -> HyperApp:
    """Two writes of each shape: one that reads a body, one that does not."""
    app = HyperApp(title="bodyless", debug=False)

    @app.post("/switch")
    async def switch(request):
        """Switch to the organization named by the session, reading no body."""
        return Response.json({"ok": True})

    @app.post("/declared")
    @api_input(SwitchRequest)
    async def declared(request):
        """Switch to the organization named in the body."""
        return Response.json({"ok": True})

    @app.put("/touch")
    async def touch(request):
        """Mark something seen. Takes nothing."""
        return Response.json({"ok": True})

    @app.patch("/nudge")
    async def nudge(request):
        """Nudge something. Takes nothing."""
        return Response.json({"ok": True})

    @app.get("/state")
    async def state(request):
        """Read the current state."""
        return Response.json({"ok": True})

    return app


def main() -> bool:
    spec = generate_openapi(build_app(), title="bodyless", version="1.0.0")
    paths = spec["paths"]

    print("\n── a write that reads no body declares none ──")
    for path, method in (("/switch", "post"), ("/touch", "put"), ("/nudge", "patch")):
        operation = paths[path][method]
        check(
            f"{method.upper()} {path} carries no requestBody",
            "requestBody" not in operation,
            repr(operation.get("requestBody")),
        )
        check(
            f"{method.upper()} {path} still declares 400",
            "400" in operation["responses"],
            str(sorted(operation["responses"])),
        )

    print("\n── a write that declares one carries its schema, required ──")
    declared = paths["/declared"]["post"]
    check(
        "POST /declared carries a requestBody",
        "requestBody" in declared,
        str(sorted(declared)),
    )
    body = declared["requestBody"]
    check(
        "the declared body is required",
        body["required"] is True,
        repr(body),
    )
    check(
        "and it is the serializer's component, not an open object",
        body["content"]["application/json"]["schema"]
        == {"$ref": "#/components/schemas/SwitchRequestInput"},
        repr(body["content"]["application/json"]["schema"]),
    )
    component = spec["components"]["schemas"]["SwitchRequestInput"]
    check(
        "the component names the fields a caller must send",
        sorted(component["properties"]) == ["remember", "slug"]
        and component["required"] == ["slug"],
        repr(component),
    )

    print("\n── a read is unaffected ──")
    state = paths["/state"]["get"]
    check(
        "GET /state carries no requestBody",
        "requestBody" not in state,
        repr(state.get("requestBody")),
    )
    check(
        "GET /state declares no 400",
        "400" not in state["responses"],
        str(sorted(state["responses"])),
    )

    return finish()


if __name__ == "__main__":
    run_main(main)
