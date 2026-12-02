"""File-based routes for a HyperApp: the views tree as router entries.

The tree is read by :func:`hyperdjango.routing.scan.scan_views` -- the one
scanner, shared with the Django front (``routing.discovery``) -- and each view
becomes one route per method it serves, its pattern in the router's syntax
(``/users/{id:int}``) and its name the scanner's (``users-id``)::

    views/index.py          -> GET /
    views/users/[id].py     -> GET /users/{id:int}
    views/api/health.py     -> GET /api/health

A module exports ``get`` … ``delete``, or ``view`` for every method.
"""

from collections.abc import Callable
from pathlib import Path

from hyperdjango.routing.scan import ScannedView, handlers, scan_views

__all__ = ["discover_routes", "hyper_pattern"]

#: The package name a HyperApp's view modules are imported under.
MODULE_PREFIX = "hyper_views"


def hyper_pattern(view: ScannedView) -> str:
    """``view``'s path in the router's syntax: ``/users/{id:int}``, ``/`` for
    the root."""
    parts = [
        s.literal if s.param is None else f"{{{s.param.name}:{s.param.kind}}}"
        for s in view.segments
    ]
    return "/" + "/".join(parts)


def discover_routes(
    views_dir: str | Path,
) -> list[tuple[str, str, Callable[..., object], str]]:
    """Every route the views tree under ``views_dir`` declares, as
    ``(method, pattern, handler, name)``: static paths before parameterised
    ones. A directory that does not exist declares none."""
    routes: list[tuple[str, str, Callable[..., object], str]] = []
    for view in scan_views(Path(views_dir), module_prefix=MODULE_PREFIX):
        pattern = hyper_pattern(view)
        for method, handler in handlers(view).items():
            routes.append((method, pattern, handler, view.name))
    return routes
