"""Serving requests rebinds no module global of the platform or a service.

The strict-module policy (3.15 house rules): after boot, ``sys.modules`` and
our modules' globals are read-mostly. A request path that rebinds a module
global is shared mutable state written from every thread, and it deoptimises
the specializer's global-load caches for the module it writes.

For every registered service, its database provisioned through ``hyper setup``,
this runs ``scripts/check_module_writes.py`` in a fresh process: the service
loaded and started, every ``hyperdjango.*`` / ``services.*`` module's globals
snapshotted, every route without path parameters requested twice through the
in-process client, and the globals compared. A PEP 810 lazy import reifying is
by design and not a write. Requires none — no allowlist. The same requests are
held to answering below 500: an anonymous GET of a route with no parameters
that errors is a defect whatever it does to module globals (it was printed,
not failed, until the service audit made it a check).

Measured: about 90 s and 0.35 GB peak RSS for all 24 services (one at a time,
the exclusive lane: each re-provisions the shared database).

    uv run hyper-test no_module_writes_after_boot
"""

# hyper-test: db_isolated
# hyper-test-concurrency: exclusive

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _service_env import service_env  # noqa: E402
from e2e_helper import hyper_setup  # noqa: E402

from hyperdjango.services_registry import SERVICES  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

ROOT = Path(__file__).resolve().parent.parent
DB_URL = isolated_database_url()
PROBE_TIMEOUT_S = 600


def _probe(app_path: str, env: dict[str, str]) -> tuple[list[str], list[str], str]:
    """The writes the probe found, the routes that answered 5xx, and its
    stderr tail when it produced no report."""
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_module_writes.py"),
            "--app",
            app_path,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_S,
        check=False,
    )
    try:
        report = json.loads(done.stdout)
    except ValueError:
        return ["(no report)"], [], done.stderr[-600:]
    writes = [
        f"{w['module']}.{w['name']} {w['kind']} ({w['before']} -> {w['after']})"
        for w in report["writes"]
    ]
    return writes, report["server_errors"], ""


def main() -> bool:
    print("\n── every service: no module global written while serving ──")
    for name in sorted(SERVICES):
        service = SERVICES[name]
        env = service_env(service, DB_URL)
        if service.needs_database:
            hyper_setup(service.app_path, seed=service.seed_path, drop=True, env=env)
        writes, errors, failure = _probe(service.app_path, env)
        check(
            f"{name}: serving rebinds no module global",
            not writes,
            "; ".join(writes) + (f" | {failure}" if failure else ""),
        )
        check(
            f"{name}: no parameterless GET answers 5xx",
            not errors,
            ", ".join(errors),
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
