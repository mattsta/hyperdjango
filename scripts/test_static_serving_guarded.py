"""Every static file the platform serves comes through a traversal guard.

``hyperdjango.streaming.static_cache.InMemoryStaticCache`` joined a requested
path onto its directories with no traversal check (the unification probe
read ``../outside.txt`` through it), never evicted, guessed its own content
type, and its ``STATIC_CACHE`` setting was read by nothing. It is gone with
its setting; the platform's static serving is ``StaticFilesMiddleware``
(finder + byte-budget cache + conditional requests), and
``HyperApp(static=)``, which serves through it; it refuses a path that leaves the
static directory.

Proven by the condition: a file beside the static directory is not served by
either path, under any spelling of ``..`` a client can send, while a file
inside it is.
"""

# hyper-test: unit

import shutil

from hyperdjango import HyperApp
from hyperdjango.staticfiles import StaticFilesMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.naming import scratch_dir

ROOT = scratch_dir("static_serving_guarded")
CSS = b"body { color: teal; }\n"
SECRET = b"OUTSIDE-THE-STATIC-DIRECTORY\n"

ESCAPES = (
    "/static/../outside.txt",
    "/static/css/../../outside.txt",
    "/static/%2e%2e/outside.txt",
    "/static/..%2Foutside.txt",
    "/static/..%5Coutside.txt",
    "/static/%2e%2e%2foutside.txt",
    "/static//../outside.txt",
)


def _tree() -> str:
    shutil.rmtree(ROOT, ignore_errors=True)
    static = ROOT / "static"
    (static / "css").mkdir(parents=True)
    (static / "css" / "site.css").write_bytes(CSS)
    (ROOT / "outside.txt").write_bytes(SECRET)
    return str(static)


def _never_serves_outside(label: str, client: TestClient) -> None:
    inside = client.get("/static/css/site.css")
    check(
        f"{label}: a file inside the static directory is served",
        inside.status == 200 and inside.body == CSS,
        f"status={inside.status}",
    )
    for path in ESCAPES:
        got = client.get(path)
        check(
            f"{label}: {path} does not leave the static directory",
            SECRET not in got.body,
            f"status={got.status}",
        )


def test_middleware_refuses_traversal() -> None:
    static = _tree()
    app = HyperApp("static-guard-mw")
    app.use(StaticFilesMiddleware(static_dirs=[static]))
    _never_serves_outside("StaticFilesMiddleware", TestClient(app))


def test_fallback_refuses_traversal() -> None:
    static = _tree()
    app = HyperApp("static-guard-fallback", static=static)
    _never_serves_outside("HyperApp(static=)", TestClient(app))


def main() -> bool:
    try:
        test_middleware_refuses_traversal()
        test_fallback_refuses_traversal()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
