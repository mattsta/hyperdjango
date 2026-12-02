"""A route's path parameter types, checked at boot (``hyperdjango.body``).

``{peer_id}`` captures text. A handler taking ``peer_id: int`` behind it would
compare and look up text — the route answering 400 or 500 on every request
instead of what it meant — so the application refuses it when it settles
what it serves (``HyperApp._prepare_for_service``), naming the pattern and
the fix. With no database:

* an untyped capture into an ``int`` (or ``int | None``) parameter is
  refused at boot, the message naming ``{peer_id:int}``;
* ``{peer_id:int}`` into ``int``, ``{slug}`` into ``str`` and an unannotated
  parameter all boot, and a typed request reaches the handler as an ``int``.

Peak RSS: about 90 MB from the run JSON (one small application).

Run: uv run hyper-test path_parameter_types
"""

# hyper-test: unit

from hyperdjango.app import HyperApp
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def _boot_error(app: HyperApp) -> str:
    try:
        app._prepare_for_service()
    except TypeError as exc:
        return str(exc)
    return ""


def refused() -> None:
    print("\n── refused at boot ──")
    plain = HyperApp()

    @plain.get("/peers/{peer_id}")
    async def one(request, peer_id: int):
        return {"peer": peer_id}

    optional = HyperApp()

    @optional.get("/peers/{peer_id}")
    async def maybe(request, peer_id: int | None = None):
        return {"peer": peer_id}

    first = _boot_error(plain)
    second = _boot_error(optional)
    check(
        "an untyped capture into an int (or int | None) parameter is refused at "
        "boot, naming the pattern and {peer_id:int}",
        "GET /peers/{peer_id}" in first
        and "{peer_id:int}" in first
        and "{peer_id:int}" in second,
        f"{first!r} {second!r}",
    )


def allowed() -> None:
    print("\n── allowed ──")
    app = HyperApp()

    @app.get("/peers/{peer_id:int}")
    async def typed(request, peer_id: int):
        return {"peer": peer_id, "type": type(peer_id).__name__}

    @app.get("/models/{slug}")
    async def texts(request, slug: str):
        return {"slug": slug}

    @app.get("/raw/{anything}")
    async def untyped(request, anything):
        return {"raw": anything}

    booted = _boot_error(app)
    client = TestClient(app)
    answer = client.get("/peers/42")
    check(
        "{peer_id:int} into int, {slug} into str and an unannotated parameter "
        "boot; a typed request reaches the handler as an int",
        booted == ""
        and answer.status == 200
        and answer.json() == {"peer": 42, "type": "int"}
        and client.get("/models/llama").json() == {"slug": "llama"},
        f"{booted!r} {answer.status} {answer.body[:200]}",
    )


def main() -> bool:
    refused()
    allowed()
    return finish()


if __name__ == "__main__":
    run_main(main)
