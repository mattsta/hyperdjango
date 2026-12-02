"""Does serving requests rebind module globals in our own code?

The strict-module policy: once a serving process has booted, ``sys.modules``
and the globals of the platform's and the services' modules are read-mostly. A
request path that rebinds a module global is shared mutable state written from
every thread, and it deoptimises the 3.15 specializer's global-load caches for
that module (a dict-version bump invalidates every cached ``LOAD_GLOBAL``).

This loads an application, runs its startup, snapshots every ``hyperdjango.*``
and ``services.*`` module's globals (each name and the identity of its value),
drives a battery — a GET of every route without path parameters, through the
in-process client — snapshots again, and reports:

* globals REBOUND (same name, a different object) — except a PEP 810 lazy
  import reifying (a lazy placeholder replaced by its module, by design);
* globals ADDED to a module's namespace.

Prints one JSON document; exit 1 when anything was rebound or added.

    uv run python scripts/check_module_writes.py --app services.hypernews.app:app
"""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass
from types import ModuleType

from hyperdjango.cli import _load_app, collect_route_info
from hyperdjango.testing import TestClient

OURS = ("hyperdjango", "services")


@dataclass(frozen=True, slots=True)
class ModuleWrite:
    """One global written after boot."""

    module: str
    name: str
    kind: str  # "rebound" | "added"
    before: str
    after: str


def _ours(name: str) -> bool:
    return name.split(".", 1)[0] in OURS


def _is_lazy(value: object) -> bool:
    """A PEP 810 lazy-import placeholder (reifies into its module on use)."""
    return "lazy" in type(value).__name__.lower()


def snapshot() -> dict[str, dict[str, tuple[int, str]]]:
    """Every one of our modules' globals: name -> (identity, type name)."""
    taken: dict[str, dict[str, tuple[int, str]]] = {}
    for name, module in list(sys.modules.items()):
        if not isinstance(module, ModuleType) or not _ours(name):
            continue
        taken[name] = {
            key: (id(value), type(value).__name__)
            for key, value in list(module.__dict__.items())
        }
    return taken


def diff(
    before: dict[str, dict[str, tuple[int, str]]],
    after: dict[str, dict[str, tuple[int, str]]],
) -> list[ModuleWrite]:
    writes: list[ModuleWrite] = []
    for module, now in after.items():
        then = before.get(module)
        if then is None:
            continue  # imported during the battery (a lazy import resolving)
        for key, (ident, kind) in now.items():
            old = then.get(key)
            if old is None:
                writes.append(ModuleWrite(module, key, "added", "", kind))
            elif old[0] != ident and "lazy" not in old[1].lower():
                writes.append(ModuleWrite(module, key, "rebound", old[1], kind))
    return sorted(writes, key=lambda w: (w.module, w.name))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", required=True)
    args = parser.parse_args()
    app = _load_app(args.app)
    asyncio.run(app.startup())
    try:
        routes = [
            r.pattern
            for r in collect_route_info(app)
            if r.method == "GET" and "{" not in r.pattern
        ]
        client = TestClient(app)
        # Snapshot right after boot: a global first written by the first
        # request is a request-path write too. Two passes, both judged.
        before = snapshot()
        statuses: dict[str, int] = {}
        for _ in range(2):
            for path in routes:
                statuses[path] = client.get(path).status
        writes = diff(before, snapshot())
    finally:
        asyncio.run(app.shutdown())
    print(
        json.dumps(
            {
                "app": args.app,
                "routes": len(routes),
                "server_errors": sorted(p for p, s in statuses.items() if s >= 500),
                "writes": [asdict(w) for w in writes],
            },
            indent=2,
        )
    )
    return 1 if writes else 0


if __name__ == "__main__":
    raise SystemExit(main())
