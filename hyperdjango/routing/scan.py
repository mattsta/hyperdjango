"""The one file-based route scanner: a views tree read once, for every front.

A directory of view modules is a route table by convention::

    views/index.py              ->  /                 name "index"
    views/about.py              ->  /about            name "about"
    views/users/index.py        ->  /users            name "users"
    views/users/[id].py         ->  /users/<id:int>   name "users-id"
    views/blog/[slug].py        ->  /blog/<slug:slug> name "blog-slug"
    views/api/health.py         ->  /api/health       name "api-health"

A file or directory whose name starts with ``_`` or ``.`` is skipped. A
segment ``[name]`` (or ``{name}``) is a path parameter typed by its name
(:data:`PARAM_TYPES`: ``id``/``pk``/``year``/``month``/``day`` are ``int``,
``slug`` is ``slug``, ``uuid`` is ``uuid``, anything else ``str``). A route's
name is its non-``index`` segments joined by ``-``, a parameter by its name.

Two fronts read the tree: ``hyperdjango.routing.file_router`` (HyperApp,
``{id:int}`` patterns) and ``hyperdjango.routing.discovery`` (Django
urlpatterns, ``<int:id>``). Both take their paths, names, parameter types and
modules from :func:`scan_views`, so one tree serves both the same: before,
each walked it with its own grammar, and ``users/[id].py`` was an ``int`` named
``users-detail`` on one and an untyped ``{id}`` named ``users_id`` on the
other.

A module exports ``view`` (every method) or one function per method
(``get``, ``post``, ``put``, ``patch``, ``delete``): :func:`handlers`.
"""

import importlib.util
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Final

from hyperdjango.immortal import immortal
from hyperdjango.logging import logger

__all__ = [
    "HTTP_METHODS",
    "PARAM_TYPES",
    "PathParam",
    "ScannedView",
    "Segment",
    "handlers",
    "scan_views",
]

#: A path parameter's converter, by its name; any other name is ``str``.
PARAM_TYPES: Final = frozendict(
    {
        "id": "int",
        "pk": "int",
        "slug": "slug",
        "uuid": "uuid",
        "year": "int",
        "month": "int",
        "day": "int",
    }
)

#: The methods a module may export a handler for, in the order they are read.
HTTP_METHODS: Final = ("GET", "POST", "PUT", "PATCH", "DELETE")

_PARAM_SEGMENT = immortal(re.compile(r"\[(\w+)\]\Z|\{(\w+)\}\Z"))


@dataclass(frozen=True, slots=True)
class PathParam:
    """One path parameter: its name and its converter (``int``, ``slug``,
    ``uuid`` or ``str``)."""

    name: str
    kind: str


@dataclass(frozen=True, slots=True)
class Segment:
    """One path segment: a literal, or a parameter."""

    literal: str = ""
    param: PathParam | None = None


@dataclass(frozen=True, slots=True)
class ScannedView:
    """One view module of the tree: where it is, the path it serves (its
    segments, ``index`` contributing none), its route name and the module."""

    file: Path
    segments: tuple[Segment, ...]
    name: str
    module: ModuleType

    @property
    def params(self) -> tuple[PathParam, ...]:
        return tuple(s.param for s in self.segments if s.param is not None)


def _segment(name: str) -> Segment:
    match = _PARAM_SEGMENT.match(name)
    if match is None:
        return Segment(literal=name)
    param = match.group(1) or match.group(2)
    return Segment(param=PathParam(param, PARAM_TYPES.get(param, "str")))


def _name(segments: tuple[Segment, ...]) -> str:
    words = [s.param.name if s.param is not None else s.literal for s in segments]
    return "-".join(words) if words else "index"


def _import(file: Path, base: Path, module_prefix: str) -> ModuleType:
    """Import ``file`` as ``<module_prefix>.<its path under base>``. A module
    that raises while executing is a bug in the route file: logged with its
    path and raised, never a route that silently vanishes."""
    dotted = ".".join(file.relative_to(base).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(
        f"{module_prefix}.{dotted}", str(file)
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load route module {file}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        logger.error("Failed to import route module: {path}", path=str(file))
        raise
    return module


def _walk(
    directory: Path,
    base: Path,
    prefix: tuple[Segment, ...],
    module_prefix: str,
    found: list[ScannedView],
) -> None:
    for item in sorted(directory.iterdir()):
        if item.name.startswith(("_", ".")):
            continue
        if item.is_dir():
            _walk(item, base, (*prefix, _segment(item.name)), module_prefix, found)
        elif item.suffix == ".py":
            segments = (
                prefix if item.stem == "index" else (*prefix, _segment(item.stem))
            )
            found.append(
                ScannedView(
                    file=item,
                    segments=segments,
                    name=_name(segments),
                    module=_import(item, base, module_prefix),
                )
            )


def scan_views(views_dir: Path, *, module_prefix: str) -> list[ScannedView]:
    """Every view module under ``views_dir``, imported under
    ``module_prefix``: static paths before parameterised ones, then by path.
    A directory that does not exist has none."""
    if not views_dir.is_dir():
        return []
    found: list[ScannedView] = []
    _walk(views_dir, views_dir, (), module_prefix, found)
    found.sort(key=lambda v: (bool(v.params), v.name))
    return found


def handlers(view: ScannedView) -> dict[str, Callable[..., object]]:
    """The handler for each method ``view``'s module serves: its ``get`` …
    ``delete`` functions, or its ``view`` for every method when it exports
    none of those. Read from the module's namespace: the names are the
    convention's input."""
    namespace = vars(view.module)
    by_method = {
        method: namespace[method.lower()]
        for method in HTTP_METHODS
        if method.lower() in namespace
    }
    if by_method:
        return by_method
    every = namespace.get("view")
    if every is None:
        return {}
    return dict.fromkeys(HTTP_METHODS, every)
