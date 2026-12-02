"""Gate: static files are served by the platform's guarded paths only.

There were three static servers with an in-memory cache.
``hyperdjango.streaming.static_cache.InMemoryStaticCache`` joined the
requested path onto its directories with no check (the unification probe
read ``../outside.txt`` through it), never evicted, guessed its own content
type, and was configured by a ``STATIC_CACHE`` setting nothing read. It is
gone, with its setting. The ``HyperApp(static=)`` fallback kept its own
(``app._static_cache``: its own ETag and freshness rule, an 8 MiB budget, and
any unrouted path served from the directory, prefix or not); ``static=`` now
serves through a ``StaticFilesMiddleware`` over the directory, the one static
server.

Refused in ``hyperdjango/`` and ``services/``:

* a class named ``*StaticCache*``, or an attribute assigned under such a name,
  outside ``hyperdjango/staticfiles.py`` (the middleware's cache) -- a second
  static file cache;
* importing ``mimetypes`` outside ``hyperdjango/response.py``: a static
  file's ``Content-Type`` is ``response.guess_content_type`` (the guess AND
  its charset) on every path that serves one;
* the ``hyperdjango.streaming`` package and the ``STATIC_CACHE`` setting.

Traversal is proven refused on both remaining paths by
``scripts/test_static_serving_guarded.py``.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

from hyperdjango.conf import DEFAULTS, SETTING_DEFINITIONS  # noqa: E402

_ROOTS = ("hyperdjango", "services")

_CACHE_OWNER = "hyperdjango/staticfiles.py"
_MIME_OWNER = "hyperdjango/response.py"

_CACHE_NAME = re.compile(r"static_?cache", re.IGNORECASE)


def violations_in(source: str, label: str) -> list[str]:
    """Every second static cache and every content-type guess off the owner."""
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ClassDef)
            and label != _CACHE_OWNER
            and _CACHE_NAME.search(node.name)
        ):
            found.append(
                f"{label}:{node.lineno}: class {node.name} (a second static cache)"
            )
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
            and label != _CACHE_OWNER
            and _CACHE_NAME.search(node.attr)
        ):
            found.append(
                f"{label}:{node.lineno}: self.{node.attr} = ... (a second static cache)"
            )
        if label == _MIME_OWNER:
            continue
        if isinstance(node, ast.Import) and any(
            a.name == "mimetypes" for a in node.names
        ):
            found.append(
                f"{label}:{node.lineno}: import mimetypes (guess_content_type)"
            )
        if isinstance(node, ast.ImportFrom) and node.module == "mimetypes":
            found.append(
                f"{label}:{node.lineno}: from mimetypes import (guess_content_type)"
            )
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, str(path.relative_to(REPO_ROOT)))
    return out


def test_the_gate_refuses_a_second_static_server() -> None:
    """The detector, on planted source."""
    assert violations_in("class InMemoryStaticCache:\n    pass\n", "a.py")
    assert not violations_in("class _StaticCache:\n    pass\n", _CACHE_OWNER)
    fallback = "class App:\n    def __init__(self):\n        self._static_cache = {}\n"
    assert violations_in(fallback, "app.py"), "an application's own file cache"
    assert not violations_in("x = app._static_cache\n", "d.py"), "a read is not one"
    assert violations_in("import mimetypes\n", "b.py")
    assert violations_in("from mimetypes import guess_type\n", "c.py")
    assert not violations_in("import mimetypes\n", _MIME_OWNER)


def test_the_unguarded_cache_and_its_setting_are_gone() -> None:
    assert not (REPO_ROOT / "hyperdjango" / "streaming").exists()
    assert "STATIC_CACHE" not in DEFAULTS
    assert "STATIC_CACHE" not in SETTING_DEFINITIONS


def test_static_files_are_served_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} second static server piece(s). Serve static files with "
        "StaticFilesMiddleware (or HyperApp(static=)), and type them with "
        "hyperdjango.response.guess_content_type:\n" + "\n".join(found)
    )
