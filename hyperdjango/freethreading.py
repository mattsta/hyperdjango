"""Whether this process still runs without the GIL, and which C extensions it loaded.

The platform runs on the free-threaded build, but a free-threaded interpreter
does not guarantee a GIL-free process: importing a C extension that does not
declare ``Py_mod_gil = Py_MOD_GIL_NOT_USED`` makes CPython re-enable the GIL
for the whole process, and from then every thread serializes. Nothing raises.

This module is the one reading of that state, used where it matters:

* the native server's boot (``HyperApp.run``), after the application and
  everything it imports are loaded — an ERROR naming the third-party extension
  modules when the GIL came back;
* ``hyper doctor --app`` (``python/free_threaded``) — a FAIL with the same list;
* the gate ``scripts/test_services_keep_the_gil_off.py`` over every bundled
  service.

``scripts/check_gil_state.py`` imports candidates one at a time to name the
module that flipped it.
"""

import importlib.machinery
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from hyperdjango.enums import StrEnum

_EXTENSION_SUFFIXES = tuple(importlib.machinery.EXTENSION_SUFFIXES)
_STDLIB = Path(sysconfig.get_paths()["stdlib"]).resolve()
_PLATFORM = Path(__file__).resolve().parent


class ExtensionOwner(StrEnum):
    """Whose code an extension module is."""

    STDLIB = "stdlib"
    PLATFORM = "platform"
    THIRD_PARTY = "third_party"


@dataclass(frozen=True, slots=True)
class ExtensionModule:
    """One loaded C extension module."""

    name: str
    origin: str
    owner: ExtensionOwner


def gil_enabled() -> bool:
    """Whether the interpreter is serializing threads right now."""
    return sys._is_gil_enabled()  # noqa: SLF001 — CPython's one reading of it


def _owner(origin: Path) -> ExtensionOwner:
    if origin.is_relative_to(_PLATFORM):
        return ExtensionOwner.PLATFORM
    if origin.is_relative_to(_STDLIB) and "site-packages" not in origin.parts:
        return ExtensionOwner.STDLIB
    return ExtensionOwner.THIRD_PARTY


def loaded_extensions() -> list[ExtensionModule]:
    """Every C extension module loaded in this process, by name."""
    found: list[ExtensionModule] = []
    for name, module in list(sys.modules.items()):
        # Third-party code may put any object into sys.modules; only modules
        # have a spec.
        if not isinstance(module, ModuleType):
            continue
        spec = module.__spec__
        origin = spec.origin if spec is not None else None
        if not origin or not origin.endswith(_EXTENSION_SUFFIXES):
            continue
        path = Path(origin).resolve()
        found.append(ExtensionModule(name, str(path), _owner(path)))
    return sorted(found, key=lambda e: e.name)


def third_party_extensions() -> list[str]:
    """The names of the third-party C extensions loaded — the candidates when
    the GIL is on (stdlib and platform extensions declare free-threading
    support)."""
    return [
        e.name for e in loaded_extensions() if e.owner is ExtensionOwner.THIRD_PARTY
    ]


def gil_report() -> str:
    """One line naming the third-party extensions loaded and the tool that
    names the one that re-enabled the GIL."""
    third = third_party_extensions()
    named = ", ".join(third) if third else "none"
    return (
        f"third-party C extensions loaded: {named}; "
        "scripts/check_gil_state.py --modules <list> names the one that "
        "re-enabled it"
    )
