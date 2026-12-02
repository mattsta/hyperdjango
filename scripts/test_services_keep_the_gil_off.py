"""Every bundled service, fully imported, leaves the GIL off.

The platform runs on the free-threaded build, but importing one C extension
that does not declare free-threading support re-enables the GIL for the whole
process — silently, and every worker thread then serializes. Nothing in the
suite noticed: a dependency upgrade (or a new one) could switch a service back
to one-thread-at-a-time and every test would still pass.

For each service in the registry this runs the operator's own check,
``hyper doctor --app <service> --category python --json``, in a fresh process
(the application and everything it imports loaded, as when it serves), and
requires ``python/free_threaded`` to PASS *after loading the application*. It
prints each service's third-party C extensions — the inventory the free-
threading decision rests on (services that load none are counted, not listed).

Measured peak RSS: about 0.8 GB in the run JSON (four doctor processes at a time).

    uv run hyper-test services_keep_the_gil_off
"""

# hyper-test: unit

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _service_env import service_env  # noqa: E402

from hyperdjango.services_registry import SERVICES, Service  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
AT_A_TIME = 4
DOCTOR_TIMEOUT_S = 300


def _free_threaded(service: Service) -> tuple[str, str, str]:
    """The free_threaded check's status, message and detail for ``service``;
    the doctor's failure output in the message when it produced no report."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "doctor",
            "--app",
            service.app_path,
            "--category",
            "python",
            "--json",
        ],
        cwd=ROOT,
        env=service_env(service),
        capture_output=True,
        text=True,
        timeout=DOCTOR_TIMEOUT_S,
        check=False,
    )
    try:
        report = json.loads(done.stdout)
    except ValueError:
        return "no-report", (done.stderr or done.stdout)[-400:], ""
    for category in report["categories"]:
        for result in category["checks"]:
            if result["name"] == "free_threaded":
                refused = [ln for ln in done.stderr.splitlines() if "was refused" in ln]
                detail = result["detail"] + (f" | {refused[-1]}" if refused else "")
                return result["status"], result["message"], detail
    return "missing", done.stderr[-400:], ""


def main() -> bool:
    print("\n── every service, imported as it serves ──")
    names = sorted(SERVICES)
    with ThreadPoolExecutor(max_workers=AT_A_TIME) as pool:
        results = dict(
            zip(
                names,
                pool.map(lambda n: _free_threaded(SERVICES[n]), names),
                strict=True,
            )
        )
    by_inventory: dict[str, list[str]] = {}
    for name in names:
        status, message, detail = results[name]
        check(
            f"{name}: the GIL is off after loading the application",
            status == "pass" and "after loading the application" in message,
            f"{status}: {message} {detail}",
        )
        by_inventory.setdefault(detail, []).append(name)
    for detail, owners in sorted(by_inventory.items()):
        print(f"  {len(owners)} service(s): {detail}")
    return finish()


if __name__ == "__main__":
    run_main(main)
