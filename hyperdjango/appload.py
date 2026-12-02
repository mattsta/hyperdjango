"""Objects loaded from an import path: ``module:attribute``.

The spelling every ``hyper`` command takes for ``--app`` (``app:app``,
``services.rest_api.app:app``) and for ``hyper setup --seed`` (``seed:run``):
:func:`split_import_path` is the ONE reader of it, :func:`load_app` loads an
application and :func:`load_callable` a function. A path with no ``:`` names
the module and the caller's default attribute (``app`` for an application,
``run`` for a seed). The current directory is importable, as it is for
``python -m``: an object is named relative to where the command runs.

A setting or a validated field names an object the application imports by
:func:`load_object` -- the dotted spelling (``myapp.validators.MyValidator``)
as well as ``module:attribute`` (:func:`split_object_path` reads it), from the
process's own import path. There is no other dotted-path loader.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

# Lazy: importing the application is what loads the native extension, and a
# command that never loads one (`hyper doctor --category build` on a machine
# where the extension is not built) must import this module without it.
lazy from hyperdjango.app import HyperApp
lazy from hyperdjango.database import Database


class NotAHyperApp(TypeError):
    """The import path names something that is not a :class:`HyperApp`."""


class NotCallable(TypeError):
    """The import path names something that is not a function."""


class BadImportPath(ValueError):
    """Text that is not a ``module:attribute`` import path."""


#: The variable a path naming only a module is read from.
DEFAULT_APP_VARIABLE = "app"

#: The function a ``--seed`` path naming only a module calls.
DEFAULT_SEED_FUNCTION = "run"


@dataclass(frozen=True, slots=True)
class ImportPath:
    """An import path read: the module to import and the attribute to read."""

    module: str
    attribute: str


def _dotted(text: str) -> bool:
    return bool(text) and all(
        part.isascii() and part.isidentifier() for part in text.split(".")
    )


def split_import_path(import_path: str, *, default: str) -> ImportPath:
    """``module:attribute`` read, the attribute ``default`` when there is no
    ``:``. A module that is not a dotted name, an attribute that is not a
    name, or a second ``:`` is refused by name (:class:`BadImportPath`)."""
    module, sep, attribute = import_path.partition(":")
    if not sep:
        attribute = default
    if not _dotted(module) or not (attribute.isascii() and attribute.isidentifier()):
        raise BadImportPath(
            f"{import_path[:120]!r} is not an import path (module:attribute, "
            "e.g. app:app or seed:run)"
        )
    return ImportPath(module=module, attribute=attribute)


def split_object_path(object_path: str) -> ImportPath:
    """An object path read: ``module:attribute``, or the dotted spelling a
    setting writes (``myapp.validators.MyValidator``, Django's
    ``AUTH_PASSWORD_VALIDATORS`` names), whose attribute is the last dotted
    name. Anything else is refused by name (:class:`BadImportPath`)."""
    if ":" in object_path:
        return split_import_path(object_path, default="")
    module, dot, attribute = object_path.rpartition(".")
    if (
        not dot
        or not _dotted(module)
        or not (attribute.isascii() and attribute.isidentifier())
    ):
        raise BadImportPath(
            f"{object_path[:120]!r} is not an object path (module.attribute or "
            "module:attribute, e.g. myapp.validators.MyValidator)"
        )
    return ImportPath(module=module, attribute=attribute)


def _attribute(module_name: str, attribute: str, shown: str) -> object:
    """``attribute`` of the module ``module_name``, imported. ImportError when
    the module does not import, AttributeError when it has no such attribute
    -- each naming ``shown``, the path as written."""
    module = importlib.import_module(module_name)
    # dynamic-attr: the attribute is named by an import path, a runtime
    # string; the module's attributes are not statically knowable.
    target = getattr(module, attribute, None)
    if target is None:
        raise AttributeError(f"{shown!r}: module {module_name!r} has no {attribute!r}")
    return target


def _resolve(import_path: str, *, default: str) -> object:
    """What ``import_path`` names. ImportError when the module does not
    import, AttributeError when it has no such attribute -- each naming the
    path."""
    path = split_import_path(import_path, default=default)
    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    return _attribute(path.module, path.attribute, import_path)


def load_object(object_path: str) -> object:
    """What ``object_path`` names: ``module:attribute``, ``module.attribute``
    (:func:`split_object_path`), or a module itself -- a dotted name with no
    attribute of that name is the submodule it names (``xml.etree``), and a
    single name the module (``json``). ValueError when it is not a path
    (:class:`BadImportPath`), ImportError when the module does not import,
    AttributeError when it has no such attribute -- each naming the path.
    Read from the process's own import path: a setting names an object the
    application can import, not one relative to where a command runs."""
    if ":" not in object_path and "." not in object_path:
        if not _dotted(object_path):
            raise BadImportPath(f"{object_path[:120]!r} is not an object path")
        return importlib.import_module(object_path)
    path = split_object_path(object_path)
    try:
        return _attribute(path.module, path.attribute, object_path)
    except AttributeError:
        if ":" in object_path:
            raise
        try:
            # A submodule its package has not imported is no attribute of it
            # yet: the dotted path names the module.
            return importlib.import_module(object_path)
        except ModuleNotFoundError as exc:
            if exc.name != object_path:
                raise
        raise


def load_app(import_path: str) -> HyperApp:
    """The :class:`HyperApp` at ``import_path``. ImportError when the module
    does not import, AttributeError when it has no such variable, TypeError
    when the variable is not an application (:class:`NotAHyperApp`, a
    TypeError), ValueError when the path is not one (:class:`BadImportPath`)
    -- each naming the path."""
    app = _resolve(import_path, default=DEFAULT_APP_VARIABLE)
    if not isinstance(app, HyperApp):
        raise NotAHyperApp(f"{import_path} is a {type(app).__name__}, not a HyperApp")
    return app


def load_callable(
    import_path: str, *, default: str
) -> Callable[[Database], Awaitable[None] | None]:
    """The function at ``import_path`` (``hyper setup --seed``), with the
    same refusals as :func:`load_app`; something that is not callable is
    :class:`NotCallable`."""
    target = _resolve(import_path, default=default)
    if not callable(target):
        raise NotCallable(f"{import_path} is a {type(target).__name__}, not a function")
    return target
