"""
Flatpages — serve simple, database-backed static pages.

Replaces django.contrib.flatpages with a native HyperDjango implementation.
A page is a :class:`FlatPage` row (its table is ``hyper setup``'s, like every
model's), cached in an in-memory :class:`FlatPageRegistry` for O(1) URL lookup.

Usage:
    from hyperdjango.flatpages import FlatPageMiddleware, FlatPageRegistry

    pages = FlatPageRegistry()

    @app.on_startup
    async def load_pages() -> None:
        await pages.load_all()                    # the active pages, once

    await pages.add("/about/", "About Us", "<h1>About</h1><p>Welcome.</p>")

    # Serve a page for any request the application answers 404 ...
    app.use(FlatPageMiddleware(registry=pages))

    # ... or route paths to the registry's view
    app.get("/pages/{url:path}")(pages.view())

The middleware answers a request the APPLICATION answered 404. Under the native
server an unrouted path is answered by the router itself, before any
middleware, so route the paths pages live under (``/{url:path}`` for all of
them) to :meth:`FlatPageRegistry.view`, or to a handler that falls through to
it.
"""

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import ClassVar

from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.native import html_escape
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.templating import TemplateEngine

#: The template a page renders with when it names none.
DEFAULT_TEMPLATE = "flatpages/default.html"

type Handler = Callable[[Request], Awaitable[Response]]
#: A route handler that takes the route's ``url`` path parameter.
type PageView = Callable[[Request, str], Awaitable[Response]]


class FlatPage(TimestampMixin, Model):
    """A single flat page.

    ``content`` is HTML the page's author wrote (an operator, through the
    admin or a seed) and is served as such; ``title`` is text.
    """

    class Meta:
        table = "hyperdjango_flatpages"

    url: str = Field(primary_key=True)
    title: str = Field()
    content: str = Field(default="")
    template_name: str = Field(default=DEFAULT_TEMPLATE)
    registration_required: bool = Field(default=False)
    is_active: bool = Field(default=True)

    def to_context(self) -> dict[str, str | bool]:
        """Return template context dict."""
        return {
            "url": self.url,
            "title": self.title,
            "content": self.content,
            "template_name": self.template_name,
            "registration_required": self.registration_required,
            "is_active": self.is_active,
        }


def _normalize_url(url: str) -> str:
    """Ensure URL starts with / and ends with /."""
    if not url.startswith("/"):
        url = "/" + url
    if not url.endswith("/"):
        url = url + "/"
    return url


def _servable_to(page: FlatPage, request: Request) -> bool:
    """Whether ``request`` may read ``page``: active, and signed in when the
    page requires it."""
    if not page.is_active:
        return False
    if not page.registration_required:
        return True
    user = request.user
    return user is not None and user.is_authenticated


def _render_flatpage(page: FlatPage, template_engine: TemplateEngine | None) -> str:
    """Render a flatpage to an HTML string.

    Through ``template_engine`` when there is one; otherwise — or when the
    template fails — the page's content in a minimal document, its title
    escaped (it is text; the content is the author's HTML).
    """
    if template_engine is not None:
        template_name = page.template_name or DEFAULT_TEMPLATE
        try:
            return template_engine.render(
                template_name, {"flatpage": page.to_context()}
            )
        # blind-except: optional template render; on any failure log and fall through to the built-in minimal HTML wrapper so the page still serves.
        except Exception as exc:
            logger.warning(
                "Template render failed for flatpage {url}: {err}",
                url=page.url,
                err=exc,
            )
    return (
        f"<html><head><title>{html_escape(page.title)}</title></head>"
        f"<body>{page.content}</body></html>"
    )


@dataclass
class FlatPageRegistry:
    """Thread-safe in-memory registry of active flatpages.

    Stores url -> FlatPage mapping for O(1) lookup. Backed by the
    :class:`FlatPage` table: :meth:`load_all` populates it from the database,
    :meth:`add` / :meth:`remove` write through and update the cache.
    """

    _pages: dict[str, FlatPage] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    async def load_all(self) -> None:
        """Load all active flatpages from the database into memory."""
        pages = await FlatPage.objects.filter(is_active=True).all()
        with self._lock:
            self._pages.clear()
            for page in pages:
                self._pages[page.url] = page

    def lookup(self, url: str) -> FlatPage | None:
        """O(1) lookup of a flatpage by URL.

        Tries the exact URL first, then with trailing slash normalization.
        """
        with self._lock:
            page = self._pages.get(url)
            if page is not None:
                return page
            normalized = _normalize_url(url)
            if normalized != url:
                return self._pages.get(normalized)
            return None

    def servable(self, url: str, request: Request) -> FlatPage | None:
        """The page at ``url`` that ``request`` may read, or None."""
        page = self.lookup(url)
        if page is None or not _servable_to(page, request):
            return None
        return page

    async def add(
        self,
        url: str,
        title: str,
        content: str = "",
        template_name: str = DEFAULT_TEMPLATE,
        registration_required: bool = False,
        is_active: bool = True,
    ) -> FlatPage:
        """Add or update a flatpage (by URL) in the database and the cache."""
        page, _ = await FlatPage.objects.update_or_create(
            url=_normalize_url(url),
            defaults={
                "title": title,
                "content": content,
                "template_name": template_name,
                "registration_required": registration_required,
                "is_active": is_active,
            },
        )
        with self._lock:
            if page.is_active:
                self._pages[page.url] = page
            else:
                # Inactive pages are not in the lookup cache
                self._pages.pop(page.url, None)
        return page

    async def remove(self, url: str) -> bool:
        """Remove a flatpage from the database and the cache. True if removed."""
        url = _normalize_url(url)
        removed = await FlatPage.objects.filter(url=url).delete() != 0
        with self._lock:
            self._pages.pop(url, None)
        return removed

    def get_all(self) -> list[FlatPage]:
        """All cached active flatpages, sorted by URL. For sitemap generation."""
        with self._lock:
            return sorted(self._pages.values(), key=lambda p: p.url)

    def servable_pages(self, request: Request) -> list[FlatPage]:
        """The pages ``request`` may read, sorted by URL — what a page index
        lists. :meth:`get_all` is every page, sign-in-only ones included: a
        listing built from it hands their content to anyone."""
        return [page for page in self.get_all() if _servable_to(page, request)]

    def view(self, template_engine: TemplateEngine | None = None) -> PageView:
        """A route handler for a route with a ``{url:path}`` parameter: the page
        that parameter names (``/pages/{url:path}`` serves ``/pages/about/``
        from the page ``/about/``) — 404 when there is none the request may
        read."""
        registry = self

        async def flatpage(request: Request, url: str) -> Response:
            page = registry.servable(_normalize_url(url), request)
            if page is None:
                return Response.error(404, "Not Found")
            return Response.html(_render_flatpage(page, template_engine))

        return flatpage


#: The process's default registry, for an application that keeps one.
registry = FlatPageRegistry()


def _default_registry() -> FlatPageRegistry:
    return registry


@dataclass
class FlatPageMiddleware:
    """Serve a page for a request the application answered 404.

    The page comes from ``registry`` (the module's default registry unless one
    is given) and renders through ``template_engine`` when there is one. Under
    the native server an unrouted path is answered before any middleware runs
    — route the paths pages live under to :meth:`FlatPageRegistry.view`.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement of its own; an auth-gated page reads request.user, "
            "so register it inside the identity establisher when any page is "
            "gated."
        )
    )

    registry: FlatPageRegistry = field(default_factory=_default_registry)
    template_engine: TemplateEngine | None = None

    async def __call__(self, request: Request, call_next: Handler) -> Response:
        response = await call_next(request)
        if response.status != 404:
            return response
        page = self.registry.servable(request.path, request)
        if page is None:
            return response
        return Response.html(_render_flatpage(page, self.template_engine))


#: The default registry's view, for ``app.get("/pages/{url:path}")(flatpage_view)``.
flatpage_view: PageView = registry.view()
