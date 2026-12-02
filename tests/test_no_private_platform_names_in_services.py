"""Gate: a bundled service reaches the platform only through its public names.

A name with a leading underscore is the platform's own business: it can change
shape without notice, and nothing tells the code that borrowed it. hypernews
imported ``rest._encode_cursor``/``_decode_cursor`` to page its listings; the
codec moved to type-tagged tuples, the service kept passing a string, and every
``?cursor=`` request raised for as long as nobody paged. The same shape is
``app._startup()`` run by hand instead of ``app.startup()`` /
``async with app.lifespan()``, and
``Post._id_manager`` instead of the model's own verbs. When a service needs
something only a private name provides, the platform grows a public verb
(``paginator.keyset_page``, ``IDMixin.encode_external_id``) and the service
calls that.

This gate refuses, under ``services/``: importing a ``_``-prefixed name from a
``hyperdjango`` module (``from hyperdjango.rest import _x``), importing a
``_``-prefixed ``hyperdjango`` module (``hyperdjango.native._crypto``), and
reaching a ``_``-prefixed attribute of the application object
(``app._startup()``). Dunder names are not private. The allowlist names the
sites that predate the rule, per service; it only shrinks — an entry whose
use is gone fails here, so the list is emptied as the services move.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: (path under services/, private name) → why it is still here. Only shrinks,
#: and is empty: a test fixture that needs a private name lives in scripts/.
_ALLOWED: dict[tuple[str, str], str] = {}


@dataclass(frozen=True, slots=True)
class Reach:
    """One use of a private platform name in a service."""

    path: str
    name: str
    line: int


def _private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _private_module(module: str) -> bool:
    return any(_private(part) for part in module.split("."))


def reaches_in(source: str, path: str) -> list[Reach]:
    """Every private platform name ``source`` imports or reaches."""
    found: list[Reach] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module != "hyperdjango" and not node.module.startswith(
                "hyperdjango."
            ):
                continue
            if _private_module(node.module):
                found.append(Reach(path, node.module, node.lineno))
            found.extend(
                Reach(path, alias.name, node.lineno)
                for alias in node.names
                if _private(alias.name)
            )
        elif isinstance(node, ast.Import):
            found.extend(
                Reach(path, alias.name, node.lineno)
                for alias in node.names
                if alias.name.startswith("hyperdjango.") and _private_module(alias.name)
            )
        elif (
            isinstance(node, ast.Attribute)
            and _private(node.attr)
            and isinstance(node.value, ast.Name)
            and node.value.id == "app"
        ):
            found.append(Reach(path, f"app.{node.attr}", node.lineno))
    return found


def _service_reaches() -> list[Reach]:
    tracked = repo_files(REPO_ROOT)
    found: list[Reach] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(reaches_in(source, str(path.relative_to(SERVICES))))
    return found


def test_the_detector_finds_each_shape() -> None:
    source = (
        "from hyperdjango.rest import _decode_cursor, CursorPagination\n"
        "from hyperdjango.native._crypto import signing_key\n"
        "import hyperdjango._hyperdjango_native\n"
        "from hyperdjango import __version__\n"
        "async def boot():\n"
        "    await app._startup()\n"
        "    app.__class__\n"
    )
    names = sorted(r.name for r in reaches_in(source, "x.py"))
    assert names == [
        "_decode_cursor",
        "app._startup",
        "hyperdjango._hyperdjango_native",
        "hyperdjango.native._crypto",
    ], names


def test_no_service_reaches_a_private_platform_name() -> None:
    offending = [
        f"services/{r.path}:{r.line}: {r.name}"
        for r in _service_reaches()
        if (r.path, r.name) not in _ALLOWED
    ]
    assert not offending, (
        "a service reaches a private platform name; give the platform a public "
        "verb for it and call that:\n  " + "\n  ".join(offending)
    )


def test_the_allowlist_only_names_live_uses() -> None:
    live = {(r.path, r.name) for r in _service_reaches()}
    stale = sorted(
        f"{path}: {name}" for path, name in _ALLOWED if (path, name) not in live
    )
    assert not stale, (
        "these allowlist entries name a use that is gone; delete them:\n  "
        + "\n  ".join(stale)
    )
