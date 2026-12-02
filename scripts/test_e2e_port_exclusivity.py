#!/usr/bin/env python3
"""No two test files the runner may run at once bind the same reserved port.

``scripts/test_e2e_hyperticket.py`` and ``scripts/test_hyperticket_features.py``
both booted ``services.hyperticket.app:app`` on ``TEST_PORTS["hyperticket"]``.
Run one at a time that is harmless; run under the parallel runner it is not.
The second file's ``AppRunner`` finds the port already answering its readiness
probe, so it never starts a server of its own and every request it makes goes
to the FIRST file's process — which is serving the first file's database, the
one the second file had just dropped and re-seeded underneath it. Every
authenticated page redirects to the login form and the second file reports
dozens of failures that have nothing to do with its subject. Reproduced on an
unmodified tree: 25-32 bogus failures.

The registry exists so a port has exactly one owner. Nothing enforced that two
files could not read the same entry, which is the one mistake the registry
cannot prevent by construction.

This scans every ``scripts/test_*.py`` for the ``TEST_PORTS["name"]`` entries it
reads and fails when a name has more than one test file behind it. WAIVERS
records the pairs that share deliberately, with the reason; a NEW collision
cannot slip in silently.

# hyper-test: unit
"""

import ast
import pathlib

from hyperdjango.testkit import check, finish, run_main

SCRIPTS = pathlib.Path(__file__).resolve().parent

#: The registry module itself names every key; it owns them rather than binding
#: one.
_NOT_A_BINDER = {"e2e_helper.py"}

# Files that share a reserved port on purpose, and why. Each entry is a port
# name -> the reason the files behind it cannot collide. Reviewed; a NEW shared
# name that is not listed here fails this gate.
#
# Empty, and meant to stay that way. The five entries it held were
# ``test_visual_apps.py`` reading the reserved ports of the five services it
# boots — the same hazard this gate exists for, written down instead of fixed.
# That file now has five keys of its own.
WAIVERS: dict[str, str] = {}


def _ports_read(path: pathlib.Path) -> set[str]:
    """Every ``TEST_PORTS["name"]`` this file subscripts, by name."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Subscript):
            continue
        target = node.value
        if not isinstance(target, ast.Name) or target.id != "TEST_PORTS":
            continue
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            found.add(key.value)
    return found


def _owners() -> dict[str, list[str]]:
    """Port name → the test files that bind it."""
    owners: dict[str, list[str]] = {}
    for path in sorted(SCRIPTS.glob("test_*.py")):
        if path.name in _NOT_A_BINDER:
            continue
        for name in _ports_read(path):
            owners.setdefault(name, []).append(path.name)
    return owners


def main() -> bool:
    owners = _owners()

    check(
        "the scan sees the port registry it is meant to check",
        len(owners) > 30,
        f"{len(owners)} port name(s) found — the detector drifted",
    )
    check(
        "and it sees the two files this gate was written for",
        owners.get("hyperticket") == ["test_e2e_hyperticket.py"]
        and owners.get("hyperticket_features") == ["test_hyperticket_features.py"],
        f"hyperticket={owners.get('hyperticket')} "
        f"features={owners.get('hyperticket_features')}",
    )

    # The visual-rendering suite boots five services that already have e2e
    # files of their own. It now reads five keys of its own, so each of the ten
    # has exactly one file behind it and no waiver is needed for any of them.
    visual = {
        "visual_full_stack": "full_stack",
        "visual_forms_demo": "forms_demo",
        "visual_hypernews": "hypernews",
        "visual_content_hub": "content_hub",
        "visual_notes_api": "notes_api",
    }
    for own_key, service_key in visual.items():
        check(
            f"the visual suite binds {own_key}, not the service's own port",
            owners.get(own_key) == ["test_visual_apps.py"]
            and "test_visual_apps.py" not in owners.get(service_key, []),
            f"{own_key}={owners.get(own_key)} {service_key}={owners.get(service_key)}",
        )

    shared = {
        name: files
        for name, files in owners.items()
        if len(files) > 1 and name not in WAIVERS
    }
    check(
        "no reserved port is bound by two test files",
        not shared,
        "; ".join(
            f"{name}: {', '.join(files)}" for name, files in sorted(shared.items())
        )
        or "none",
    )

    stale = [name for name in WAIVERS if len(owners.get(name, [])) < 2]
    check(
        "every waiver still names a port two files really share",
        not stale,
        "stale waivers: " + ", ".join(sorted(stale)),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
