"""File-based routes for Django: the views tree as urlpatterns.

The tree is read by :func:`hyperdjango.routing.scan.scan_views` -- the one
scanner, shared with the HyperApp front (``routing.file_router``) -- so a tree
serving both fronts has the same paths, names and parameter types on each::

    views/index.py          -> path('', view, name='index')
    views/about.py          -> path('about/', view, name='about')
    views/users/[id].py     -> path('users/<int:id>/', view, name='users-id')
    views/blog/[slug].py    -> path('blog/<slug:slug>/', view, name='blog-slug')
    views/api/health.py     -> path('api/health/', view, name='api-health')

A module exports ``view`` (every method), one function per method (``get`` …
``delete``, combined into one view answering 405 for the rest), or a
class-based view (a class with ``as_view``).

Usage::

    # urls.py
    from hyperdjango.routing import discover_file_routes

    urlpatterns = [
        path('admin/', admin.site.urls),
        *discover_file_routes('views'),
    ]
"""

from collections.abc import Callable
from pathlib import Path

from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.urls import URLPattern, path
from django.views import View

from hyperdjango.routing.scan import HTTP_METHODS, ScannedView, handlers, scan_views

__all__ = ["discover_file_routes", "django_route"]

#: The package name a Django project's view modules are imported under.
MODULE_PREFIX = "hyperdjango_views"

type DjangoView = Callable[..., HttpResponse]


def django_route(view: ScannedView, prefix: str = "") -> str:
    """``view``'s path in Django's route syntax, under ``prefix``:
    ``users/<int:id>/``, ``""`` for the root."""
    parts = [
        s.literal if s.param is None else f"<{s.param.kind}:{s.param.name}>"
        for s in view.segments
    ]
    route = "".join(f"{part}/" for part in parts)
    return f"{prefix}{route}"


def _view_callable(view: ScannedView) -> DjangoView | None:
    served = handlers(view)
    if served:
        distinct = set(map(id, served.values()))
        if len(served) == len(HTTP_METHODS) and len(distinct) == 1:
            return served["GET"]
        return _method_view(served)
    # The convention's last export: a class-based view in the module's
    # namespace (a django.views.View subclass).
    for value in vars(view.module).values():
        if isinstance(value, type) and issubclass(value, View) and value is not View:
            return value.as_view()
    return None


def _method_view(methods: dict[str, Callable[..., HttpResponse]]) -> DjangoView:
    """One view dispatching by method; 405 naming the allowed ones."""

    def method_dispatch_view(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        handler = methods.get(request.method or "")
        if handler is not None:
            return handler(request, *args, **kwargs)
        return HttpResponseNotAllowed(list(methods))

    return method_dispatch_view


def discover_file_routes(views_dir: str | Path, prefix: str = "") -> list[URLPattern]:
    """The urlpatterns of the views tree under ``views_dir`` (relative to the
    working directory unless absolute), each under ``prefix``: static paths
    before parameterised ones. A directory that does not exist has none."""
    base = Path(views_dir)
    if not base.is_absolute():
        base = Path.cwd() / base
    patterns: list[URLPattern] = []
    for view in scan_views(base, module_prefix=MODULE_PREFIX):
        callable_view = _view_callable(view)
        if callable_view is not None:
            patterns.append(
                path(django_route(view, prefix), callable_view, name=view.name)
            )
    return patterns
