# hyper-test: e2e
"""A `:path` route serves a nested path, on the wire, and refuses a traversal.

Run: uv run hyper-test static_route_nested

What was wrong
--------------
``{name:path}`` is a documented URL converter — ``docs/routing.md`` calls it
"non-empty string including ``/``" and ``Route.CONVERTERS`` compiles it to
``(.+)`` — and it is what ``HyperApp.run`` registers for the static tree:
``/static/{filepath:path}``. But the radix trie every registration in the
platform resolves through knew only two shapes: a ``{name}`` parameter node
that matches exactly ONE segment, and a ``*name`` wildcard that takes the rest.
It stripped a converter annotation and made every ``{name:anything}`` the
former, ``{filepath:path}`` included.

So the native server answered ``/static/site.css`` and answered
``/static/css/site.css`` — the ordinary shape of a static tree, and the shape
``collectstatic`` produces — with a 404. The ASGI path did not show it: no
route is registered there at all, and ``_dispatch`` falls back to the
static server when the router misses, so the same request worked. Every
application registering a ``:path`` route got the same silent truncation —
``flatpages``' ``/pages/{url:path}`` could not serve a nested page either.

What this proves
----------------
Both ends, because the trie and the server can disagree:

* ``Router.resolve`` on the registered pattern answers the nested path, with
  the joined remainder as the parameter's value, and answers a single-segment
  path too; a route declared with a plain ``{name}`` still matches one segment
  and nothing deeper, so the fix did not make every parameter greedy.
* a real native server, booted on a real static tree, returns the FILE'S OWN
  BYTES for ``/static/css/site.css`` — the assertion is on content, not on the
  status, because a 200 carrying the wrong file would pass a status check —
  and refuses ``/static/../secret`` and its percent-encoded spelling with a
  404 rather than serving a file from outside the tree. The traversal requests
  go out over a raw socket, because an HTTP client normalises ``..`` out of a
  URL before it reaches the wire and would test nothing.

Reverting the fix fails this: take the trie back to stripping every annotation
to a parameter node and the nested resolve answers ``(None, {})`` and the
nested static request answers 404, while the single-segment checks stay green.

Measured peak RSS: 240 MB, one native server.
"""

import shutil
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.router import Router  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["static_route_nested"]

#: What the nested asset holds. Asserted byte for byte, because a 200 carrying
#: some other file would pass a status check and prove nothing.
NESTED_BODY = b"body{color:rebeccapurple}\n"
TOP_BODY = b"/* top level */\n"

#: A file OUTSIDE the static tree, next to it, which a traversal would reach.
SECRET_BODY = b"not-servable\n"


def _handler(request, **kwargs):  # pragma: no cover - never called
    return None


def _build_static_tree() -> Path:
    """A static directory with a nested asset, and a secret beside it."""
    root = Path(tempfile.mkdtemp(prefix="hyper_static_route_"))
    static = root / "static"
    (static / "css").mkdir(parents=True)
    (static / "css" / "site.css").write_bytes(NESTED_BODY)
    (static / "top.css").write_bytes(TOP_BODY)
    (root / "secret").write_bytes(SECRET_BODY)
    return root


def _raw_request(target: str, timeout: float = 5.0) -> bytes:
    """One GET whose request target reaches the wire exactly as written.

    ``http.client`` does not rewrite a request target, but a URL parser in
    front of it would, and the traversal cases are only meaningful if the
    server sees the dots. A hand-written request line removes the question.
    """
    payload = (
        f"GET {target} HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", PORT), timeout=timeout) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def _status_of(response: bytes) -> int:
    first = response.split(b"\r\n", 1)[0]
    parts = first.split(b" ")
    return int(parts[1]) if len(parts) > 1 else 0


def _body_of(response: bytes) -> bytes:
    _, _, body = response.partition(b"\r\n\r\n")
    return body


def test_registration_refuses_a_misplaced_path_parameter() -> None:
    """The pattern says something it cannot do, so it is refused, not reshaped.

    A path parameter takes every remaining segment, so a segment written after
    it can never match. The trie is what decides this — every registration path
    in the platform reaches the same parser — and the refusal names the pattern.
    """
    router = Router()
    refused = ""
    try:
        router.add("GET", "/docs/{rest:path}/edit", _handler)
    except ValueError as exc:
        refused = str(exc)
    check(
        "a path parameter before the end of a pattern is refused",
        "wildcard" in refused and "/docs/{rest:path}/edit" in refused,
        refused or "registered without complaint",
    )
    star = ""
    try:
        router.add("GET", "/docs/*rest/edit", _handler)
    except ValueError as exc:
        star = str(exc)
    check(
        "and so is the same thing spelled as a bare wildcard",
        "wildcard" in star,
        star or "registered without complaint",
    )
    router.finalize()
    route, _ = router.resolve("GET", "/docs/a/edit")
    check("a refused pattern registers nothing", route is None, repr(route))


def test_resolve_answers_a_nested_path() -> None:
    router = Router()
    router.add("GET", "/assets/{filepath:path}", _handler)
    router.add("GET", "/one/{segment}", _handler)
    router.finalize()

    route, params = router.resolve("GET", "/assets/css/vendor/site.css")
    check("a nested path resolves", route is not None)
    check(
        "the parameter carries the joined remainder",
        params == {"filepath": "css/vendor/site.css"},
        str(params),
    )
    route, params = router.resolve("GET", "/assets/site.css")
    check("a single-segment path resolves too", route is not None)
    check("with just that segment", params == {"filepath": "site.css"}, str(params))

    route, params = router.resolve("GET", "/one/a")
    check("a plain parameter still matches one segment", route is not None)
    route, params = router.resolve("GET", "/one/a/b")
    check(
        "and still does not match a deeper path",
        route is None and params == {},
        f"route={route!r} params={params!r}",
    )

    for traversal in (
        "/assets/../secret",
        "/assets/css/../../secret",
        "/assets/%2e%2e/secret",
    ):
        route, _ = router.resolve("GET", traversal)
        check(f"resolve refuses {traversal}", route is None)


def test_the_native_server_serves_a_nested_asset() -> None:
    root = _build_static_tree()
    try:
        source = (
            "from hyperdjango import HyperApp; "
            f"app = HyperApp(title='static-route-nested', static={str(root / 'static')!r}); "
            f"app.run(host='127.0.0.1', port={PORT})"
        )
        with AppRunner(app_source=source, port=PORT):
            top = _raw_request("/static/top.css")
            check(
                "a top-level asset is served",
                _status_of(top) == 200,
                str(_status_of(top)),
            )
            check(
                "with its own bytes",
                _body_of(top) == TOP_BODY,
                repr(_body_of(top)[:80]),
            )

            nested = _raw_request("/static/css/site.css")
            check(
                "a nested asset is served",
                _status_of(nested) == 200,
                str(_status_of(nested)),
            )
            check(
                "with its own bytes",
                _body_of(nested) == NESTED_BODY,
                repr(_body_of(nested)[:80]),
            )

            for traversal in ("/static/../secret", "/static/%2e%2e/secret"):
                answer = _raw_request(traversal)
                check(
                    f"{traversal} is refused",
                    _status_of(answer) == 404,
                    str(_status_of(answer)),
                )
                check(
                    f"{traversal} leaks nothing",
                    SECRET_BODY not in answer,
                    repr(_body_of(answer)[:80]),
                )

            missing = _raw_request("/static/css/nope.css")
            check(
                "a nested path with no file is a 404",
                _status_of(missing) == 404,
                str(_status_of(missing)),
            )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_the_native_server_reaches_an_installed_middleware() -> None:
    """A StaticFilesMiddleware installed with app.use() is reached natively.

    The native server answers an unrouted path itself, without entering
    Python, so a middleware alone was never asked for ``/assets/...`` there:
    every asset was a 404 on the native server and a 200 under ASGI. ``run()``
    routes each installed static server's prefix.
    """
    root = _build_static_tree()
    try:
        source = (
            "from hyperdjango import HyperApp; "
            "from hyperdjango.staticfiles import StaticFilesMiddleware; "
            "app = HyperApp(title='static-route-middleware'); "
            "app.use(StaticFilesMiddleware("
            f"static_dirs=[{str(root / 'static')!r}], prefix='/assets/')); "
            f"app.run(host='127.0.0.1', port={PORT})"
        )
        with AppRunner(app_source=source, port=PORT):
            nested = _raw_request("/assets/css/site.css")
            check(
                "an installed middleware serves a nested asset natively",
                _status_of(nested) == 200 and _body_of(nested) == NESTED_BODY,
                f"{_status_of(nested)} {_body_of(nested)[:80]!r}",
            )
            missing = _raw_request("/assets/css/nope.css")
            check(
                "and a miss under its prefix is a 404",
                _status_of(missing) == 404,
                str(_status_of(missing)),
            )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> bool:
    print("=" * 70)
    print("A :path route serves a nested path")
    print("=" * 70)
    test_registration_refuses_a_misplaced_path_parameter()
    test_resolve_answers_a_nested_path()
    test_the_native_server_serves_a_nested_asset()
    test_the_native_server_reaches_an_installed_middleware()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
