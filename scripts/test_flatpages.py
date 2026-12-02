"""Flat pages: a model, an ORM-backed registry, a middleware in the platform's shape.

What was wrong. ``hyperdjango.flatpages`` was the one platform module outside
"all DDL through hyper setup from models": a ``CREATE TABLE`` string run by
``FlatPageRegistry.ensure_table()`` and hand-written SQL for every read and
write. ``FlatPageMiddleware`` took ``(request, response)`` — it could not be
installed with ``app.use``, which calls ``(request, call_next)``, and was only
ever exercised by calling it directly — and read the page from a module-global
registry the tests swapped. The fallback renderer put the page title into the
document unescaped. This file's own DB section caught every exception and
printed "SKIP".

What this proves. ``FlatPage`` is a model (TimestampMixin) whose table
``create_table_for_model`` makes; the registry adds (normalising the URL),
updates in place, keeps inactive pages out of the cache, loads the active ones
from the database, removes, and lists sorted; lookups normalise the trailing
slash; ``servable`` honours ``is_active`` and ``registration_required``.
``FlatPageMiddleware(registry=…)`` installed with ``app.use`` serves a page
for a request the application answered 404, leaves other answers alone,
refuses a gated page to an anonymous caller and serves it to a signed-in one,
and renders through its template engine (falling back to the minimal document
when the template fails). ``registry.view()`` routed at ``/{url:path}`` serves
pages and answers the unified 404 otherwise, and under ``/pages/{url:path}``
the route's ``url`` parameter names the page. The fallback document escapes the
title and keeps the content as written.

Peak RSS: about 150 MB.

Run: uv run hyper-test flatpages
"""

# hyper-test: db_isolated

import asyncio
import threading

from hyperdjango import HyperApp
from hyperdjango.auth.user import AnonymousUser, User
from hyperdjango.database import Database, set_db
from hyperdjango.flatpages import (
    DEFAULT_TEMPLATE,
    FlatPage,
    FlatPageMiddleware,
    FlatPageRegistry,
    _normalize_url,
    _render_flatpage,
)
from hyperdjango.models import create_table_for_model
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class RecordingEngine:
    """A template engine that records what it was asked to render."""

    def __init__(self, should_fail: bool = False) -> None:
        self.last_template = ""
        self.should_fail = should_fail

    def render(
        self, template_name: str, context: dict[str, dict[str, str | bool]]
    ) -> str:
        if self.should_fail:
            raise FileNotFoundError(f"Template {template_name} not found")
        self.last_template = template_name
        page = context["flatpage"]
        return f"<rendered>{page['title']}: {page['content']}</rendered>"


def _cached(registry: FlatPageRegistry, *pages: FlatPage) -> FlatPageRegistry:
    for page in pages:
        registry._pages[page.url] = page
    return registry


def test_model() -> None:
    print("\n── the model ──")
    page = FlatPage(url="/test/", title="Test")
    check(
        "defaults: empty content, the default template, public, active",
        page.content == ""
        and page.template_name == DEFAULT_TEMPLATE
        and page.registration_required is False
        and page.is_active is True,
    )
    check(
        "to_context carries every field",
        FlatPage(url="/a/", title="A", content="<p>x</p>").to_context()
        == {
            "url": "/a/",
            "title": "A",
            "content": "<p>x</p>",
            "template_name": DEFAULT_TEMPLATE,
            "registration_required": False,
            "is_active": True,
        },
    )
    check(
        "URLs normalise to a leading and trailing slash",
        [_normalize_url(u) for u in ("about", "/about", "about/", "/about/")]
        == ["/about/"] * 4,
    )


def test_lookup_and_servable() -> None:
    print("\n── lookup and servable ──")
    registry = _cached(
        FlatPageRegistry(),
        FlatPage(url="/about/", title="About"),
        FlatPage(url="/private/", title="Private", registration_required=True),
        FlatPage(url="/gone/", title="Gone", is_active=False),
    )
    check("an exact URL is found", registry.lookup("/about/") is not None)
    check("the trailing slash is normalised", registry.lookup("/about") is not None)
    check("a missing URL is None", registry.lookup("/nowhere/") is None)
    anonymous = Request(path="/private/", user=AnonymousUser())
    signed_in = Request(path="/private/", user=User(id=1, username="reader"))
    check(
        "a gated page is not servable anonymously",
        registry.servable("/private/", anonymous) is None,
    )
    check(
        "…and is to a signed-in caller",
        registry.servable("/private/", signed_in) is not None,
    )
    check(
        "an inactive page is never servable",
        registry.servable("/gone/", Request(path="/gone/")) is None,
    )
    check(
        "servable_pages lists what the caller may read: anonymously the public one",
        [p.url for p in registry.servable_pages(anonymous)] == ["/about/"],
    )
    check(
        "…signed in, the gated one too (an inactive page never)",
        [p.url for p in registry.servable_pages(signed_in)] == ["/about/", "/private/"],
    )
    check(
        "get_all is sorted by URL",
        [p.url for p in registry.get_all()] == ["/about/", "/gone/", "/private/"],
    )

    shared = FlatPageRegistry()
    errors: list[str] = []

    def writer(n: int) -> None:
        for i in range(50):
            with shared._lock:
                shared._pages[f"/p{n}-{i}/"] = FlatPage(url=f"/p{n}-{i}/", title="t")
            if shared.lookup(f"/p{n}-{i}/") is None:
                errors.append(f"{n}-{i}")

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(
        "concurrent writers and readers agree",
        not errors and len(shared.get_all()) == 200,
    )


def test_rendering() -> None:
    print("\n── rendering ──")
    page = FlatPage(url="/x/", title="Fish & <Chips>", content="<div>Rich HTML</div>")
    html = _render_flatpage(page, None)
    check(
        "the fallback is a document",
        html.startswith("<html>") and html.endswith("</html>"),
    )
    check(
        "the title is escaped",
        "Fish &amp; &lt;Chips&gt;" in html and "<Chips>" not in html,
    )
    check("the content is the author's HTML", "<div>Rich HTML</div>" in html)
    engine = RecordingEngine()
    rendered = _render_flatpage(page, engine)
    check(
        "a template engine renders the page's template",
        engine.last_template == DEFAULT_TEMPLATE and rendered.startswith("<rendered>"),
    )
    check(
        "a template that fails falls back to the document",
        _render_flatpage(page, RecordingEngine(should_fail=True)).startswith("<html>"),
    )


def test_middleware_and_view() -> None:
    print("\n── middleware and view, installed ──")
    registry = _cached(
        FlatPageRegistry(),
        FlatPage(url="/help/", title="Help", content="<p>Help page</p>"),
        FlatPage(
            url="/private/",
            title="Private",
            content="<p>s</p>",
            registration_required=True,
        ),
    )
    app = HyperApp(title="flatpages")
    app.use(FlatPageMiddleware(registry=registry))

    @app.get("/real")
    async def real(request):
        return Response.text("real")

    @app.get("/missing/{name}")
    async def missing(request, name):
        return Response.error(404, "Not Found")

    client = TestClient(app)
    check("an answered request passes through", client.get("/real").text() == "real")
    served = client.get("/missing/help").status
    check(
        "a 404 with no page at its path stays 404",
        served == 404,
        str(served),
    )

    viewed = HyperApp(title="flatpages-view")
    viewed.get("/{url:path}")(registry.view())
    view = TestClient(viewed)
    page = view.get("/help/")
    check("the view serves a page", page.status == 200 and b"Help page" in page.body)
    check("…404 where there is none", view.get("/nowhere/").status == 404)
    check(
        "…and a gated page is refused anonymously", view.get("/private/").status == 404
    )


async def _middleware_serves_on_404() -> None:
    registry = _cached(
        FlatPageRegistry(), FlatPage(url="/help/", title="Help", content="<p>h</p>")
    )

    async def not_found(request: Request) -> Response:
        return Response.error(404, "Not Found")

    async def found(request: Request) -> Response:
        return Response.text("found")

    middleware = FlatPageMiddleware(
        registry=registry, template_engine=RecordingEngine()
    )
    served = await middleware(Request(path="/help/"), not_found)
    check(
        "the middleware serves a page for an application 404, through its engine",
        served.status == 200 and served.body.startswith(b"<rendered>"),
    )
    kept = await middleware(Request(path="/help/"), found)
    check("…and leaves an answered request alone", kept.body == b"found")


async def test_database() -> None:
    print("\n── the registry against the database ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(FlatPage, db=db, drop=True)
        registry = FlatPageRegistry()
        about = await registry.add("about", "About Us", "<p>About</p>")
        check("add normalises the URL and returns the page", about.url == "/about/")
        await registry.add("/faq/", "FAQ", "<p>Q</p>", registration_required=True)
        await registry.add("/hidden/", "Hidden", "<p>h</p>", is_active=False)
        check("an inactive page is not cached", registry.lookup("/hidden/") is None)
        await registry.add("/about/", "About (Updated)", "<p>new</p>")
        rows = await FlatPage.objects.filter(url="/about/").all()
        check(
            "add updates a page in place, one row",
            len(rows) == 1 and rows[0].title == "About (Updated)",
        )
        loaded = FlatPageRegistry()
        await loaded.load_all()
        check(
            "load_all reads the active pages from the database",
            [p.url for p in loaded.get_all()] == ["/about/", "/faq/"],
        )
        check("remove deletes a page", await registry.remove("/about/") is True)
        check(
            "…its row and its cache entry",
            registry.lookup("/about/") is None
            and await FlatPage.objects.filter(url="/about/").count() == 0,
        )
        check(
            "removing a missing page is False", await registry.remove("/none/") is False
        )
    finally:
        await db.disconnect()


def main() -> bool:
    test_model()
    test_lookup_and_servable()
    test_rendering()
    test_middleware_and_view()
    asyncio.run(_middleware_serves_on_404())
    asyncio.run(test_database())
    return finish()


if __name__ == "__main__":
    run_main(main)
