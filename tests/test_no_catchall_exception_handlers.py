"""Gate: no bundled service registers a catch-all exception handler.

Fourteen services carried ``@app.exception_handler(Exception)`` returning
``Response.error(500, "Internal server error")``. The platform resolves an
exception in a fixed order (``HyperApp._resolve_exception``): a specific
handler, then a declared status, then the catch-all, then the debug traceback
page, then the unified 500 from ``exception_to_response``, which logs the
traceback. A catch-all sits BEFORE the debug page, so a service that had one
never showed the traceback page in development; five of them did not log
either, so every unhandled fault in them left no trace at all. The platform
already does the whole job — log once, the unified ``{"detail","status"}``
body, the debug page for a browser — and a service copying the "hygiene"
replaces that with a weaker version of itself.

The scan walks every module under ``services/`` and refuses a registration
for ``Exception`` or ``BaseException`` — the decorator form and
``add_exception_handler``. A handler for a NAMED exception class is the
application deciding one failure's shape, and stays allowed.

``_NOT_YET_MIGRATED`` names the services whose migration packages own the
deletion; an entry whose service no longer registers a catch-all is reported
too, so the list shrinks to empty rather than outliving what it excuses.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_SERVICES = REPO_ROOT / "services"

#: Registration verbs on ``HyperApp``.
_REGISTRATION_NAMES: frozenset[str] = frozenset(
    {"exception_handler", "add_exception_handler"}
)

#: Exception classes whose handler catches every server fault.
_CATCH_ALL_CLASSES: frozenset[str] = frozenset({"Exception", "BaseException"})

#: Service directory -> why it still registers one. To be emptied.
_NOT_YET_MIGRATED: dict[str, str] = {}


def _catch_all_sites(source: str) -> list[int]:
    """Line numbers of every catch-all registration in ``source``."""
    sites: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else ""
        )
        if name not in _REGISTRATION_NAMES or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Name) and first.id in _CATCH_ALL_CLASSES:
            sites.append(node.lineno)
    return sites


def _scan() -> dict[str, list[str]]:
    """Service directory -> ``path:line`` of each catch-all it registers."""
    found: dict[str, list[str]] = {}
    for path in sorted(shipped(_SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        relative = path.relative_to(_SERVICES)
        for line in _catch_all_sites(source):
            found.setdefault(relative.parts[0], []).append(
                f"services/{relative.as_posix()}:{line}"
            )
    return found


def test_the_scan_recognises_both_registration_forms() -> None:
    source = (
        "@app.exception_handler(Exception)\n"
        "async def h(request, exc): ...\n"
        "app.add_exception_handler(BaseException, h)\n"
        "@app.exception_handler(ValueError)\n"
        "async def v(request, exc): ...\n"
    )
    assert _catch_all_sites(source) == [1, 3]


def test_no_service_registers_a_catch_all_exception_handler() -> None:
    found = _scan()
    offenders = [
        site
        for service, sites in sorted(found.items())
        if service not in _NOT_YET_MIGRATED
        for site in sites
    ]
    assert offenders == [], (
        "a catch-all exception handler pre-empts the platform's debug page and "
        "its logged unified 500 — delete it; register a handler only for a "
        "named exception class:\n" + "\n".join(offenders)
    )


def test_the_allowlist_names_only_services_that_still_have_one() -> None:
    found = _scan()
    stale = sorted(name for name in _NOT_YET_MIGRATED if name not in found)
    assert stale == [], (
        "these services no longer register a catch-all; remove them from "
        f"_NOT_YET_MIGRATED: {stale}"
    )
