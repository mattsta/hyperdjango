"""The static URL prefix has one source: STATIC_URL.

``{{ static() }}`` / ``{{ static_url() }}`` linked ``/static/`` whatever
``STATIC_URL`` said, while ``StaticFilesMiddleware`` served ``STATIC_URL``
(and treated an explicit ``prefix="/static/"`` as "unset"), so
``STATIC_URL=/assets/`` 404ed every asset a template linked. Now
``staticfiles.static_url_prefix()`` is the one reading: the middleware serves
it, both template helpers link it, and the application's ``static=`` fallback
strips it.

Proven by the condition: under ``STATIC_URL=/assets/`` a page rendered with
``{{ static('css/site.css') }}`` and ``{{ static_url('css/site.css') }}``
links ``/assets/...`` and the middleware serves exactly those links; the
``static=`` fallback serves ``/assets/...`` too; and an explicit middleware
``prefix=`` is honoured rather than mistaken for the default.
"""

# hyper-test: unit

import re
import shutil

from hyperdjango import HyperApp
from hyperdjango.staticfiles import (
    StaticFilesMiddleware,
    get_static_url,
    get_static_url_versioned,
    static_path_prefix,
    static_url_prefix,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.naming import scratch_dir

ROOT = scratch_dir("static_url_prefix")
CSS = b"body { color: teal; }\n"


def _tree() -> tuple[str, str]:
    shutil.rmtree(ROOT, ignore_errors=True)
    static = ROOT / "static"
    templates = ROOT / "templates"
    (static / "css").mkdir(parents=True)
    templates.mkdir(parents=True)
    (static / "css" / "site.css").write_bytes(CSS)
    (templates / "page.html").write_text(
        "<link href=\"{{ static('css/site.css') }}\">"
        "<link href=\"{{ static_url('css/site.css') }}\">"
    )
    return str(static), str(templates)


def _hrefs(html: str) -> list[str]:
    return re.findall(r'href="([^"]+)"', html)


def test_templates_link_what_the_middleware_serves() -> None:
    static, templates = _tree()
    with override_setting("STATIC_URL", "/assets/"):
        check("the prefix is STATIC_URL", static_url_prefix() == "/assets/")
        check(
            "get_static_url links STATIC_URL",
            get_static_url("css/site.css") == "/assets/css/site.css",
        )
        check(
            "get_static_url_versioned links STATIC_URL",
            get_static_url_versioned("css/site.css").startswith("/assets/css/site.css"),
        )
        app = HyperApp("static-prefix", templates=templates)
        app.use(StaticFilesMiddleware(static_dirs=[static]))

        @app.get("/page")
        async def page(request):
            return app.render("page.html")

        client = TestClient(app)
        hrefs = _hrefs(client.get("/page").text())
        check(
            "both helpers link under /assets/",
            len(hrefs) == 2
            and all(h.startswith("/assets/css/site.css") for h in hrefs),
            repr(hrefs),
        )
        for href in hrefs:
            got = client.get(href)
            check(
                f"the middleware serves the rendered link {href}",
                got.status == 200 and got.body == CSS,
                f"status={got.status}",
            )
        check(
            "the old literal prefix is not served",
            client.get("/static/css/site.css").status == 404,
        )


def test_static_fallback_strips_static_url() -> None:
    static, templates = _tree()
    with override_setting("STATIC_URL", "/assets/"):
        app = HyperApp("static-fallback", templates=templates, static=static)

        @app.get("/page")
        async def page(request):
            return app.render("page.html")

        client = TestClient(app)
        href = _hrefs(client.get("/page").text())[0]
        got = client.get(href)
        check(
            "the static= fallback serves the rendered link",
            got.status == 200 and got.body == CSS,
            f"{href} status={got.status}",
        )


def test_explicit_prefix_is_honoured() -> None:
    static, _templates = _tree()
    with override_setting("STATIC_URL", "/assets/"):
        explicit = StaticFilesMiddleware(static_dirs=[static], prefix="/static/")
        check(
            "an explicit prefix equal to the old default is not taken for 'unset'",
            explicit.prefix == "/static/",
            explicit.prefix,
        )
        default = StaticFilesMiddleware(static_dirs=[static])
        check("no prefix is STATIC_URL", default.prefix == "/assets/", default.prefix)
    check(
        "the default STATIC_URL links /static/",
        get_static_url("css/site.css") == "/static/css/site.css",
    )


def test_cdn_static_url() -> None:
    """A CDN STATIC_URL is linked as written and served at its path (the
    CDN pulls that path from this origin)."""
    static, _templates = _tree()
    with override_setting("STATIC_URL", "https://cdn.example.com/assets"):
        check(
            "templates link the CDN URL",
            get_static_url("css/site.css")
            == "https://cdn.example.com/assets/css/site.css",
            get_static_url("css/site.css"),
        )
        check(
            "the served path is the CDN URL's path", static_path_prefix() == "/assets/"
        )
        mw = StaticFilesMiddleware(static_dirs=[static])
        check("the middleware serves that path", mw.prefix == "/assets/", mw.prefix)


def main() -> bool:
    try:
        test_templates_link_what_the_middleware_serves()
        test_static_fallback_strips_static_url()
        test_explicit_prefix_is_honoured()
        test_cdn_static_url()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
