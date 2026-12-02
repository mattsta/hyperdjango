"""``hyper doctor --app`` names the application's tables that do not exist.

What was missing. A service served before ``hyper setup`` created its tables
boots and then fails every request that reads one. Bundled services each
guarded against that with a startup hook that counted rows, caught
``DatabaseError`` and logged "run hyper setup" — and booted anyway. The
question is the doctor's: ``database/app_tables`` reads the models registered
from the loaded application's package and FAILs naming every table one
declares that the database does not hold; the platform's own models are left
to their subsystems' checks.

What this proves, against this file's own schema, through the operator's
command (``hyper doctor --app services.notes_api.app:app --category database
--json``): before ``hyper setup`` the check FAILs and names notes_api's
tables; after it the check PASSes; without ``--app`` it is SKIPped.

Peak RSS: about 0.3 GB (one doctor process at a time).

Run: uv run hyper-test doctor_app_tables
"""

# hyper-test: db_isolated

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
SERVICE = SERVICES["notes_api"]
DOCTOR_TIMEOUT_S = 300


def _app_tables(env: dict[str, str], *, with_app: bool) -> dict[str, str]:
    """The app_tables result of one doctor run: status, message, detail."""
    argv = [sys.executable, "-m", "hyperdjango.cli", "doctor"]
    if with_app:
        argv += ["--app", SERVICE.app_path]
    argv += ["--category", "database", "--json", "--database", DB_URL]
    done = subprocess.run(
        argv,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=DOCTOR_TIMEOUT_S,
        check=False,
    )
    report = json.loads(done.stdout)
    for category in report["categories"]:
        for result in category["checks"]:
            if result["name"] == "app_tables":
                return {
                    "status": result["status"],
                    "message": result["message"],
                    "detail": result["detail"],
                }
    return {"status": "missing", "message": done.stderr[-400:], "detail": ""}


def main() -> bool:
    env = service_env(SERVICE, DB_URL)

    print("\n── before hyper setup ──")
    before = _app_tables(env, with_app=True)
    check(
        "app_tables FAILs and names the application's tables",
        before["status"] == "fail" and "notes_notes" in before["detail"],
        str(before),
    )

    print("\n── after hyper setup ──")
    hyper_setup(SERVICE.app_path, seed=None, drop=True, env=env)
    after = _app_tables(env, with_app=True)
    check("app_tables PASSes", after["status"] == "pass", str(after))

    print("\n── without --app ──")
    unnamed = _app_tables(env, with_app=False)
    check("app_tables is skipped", unnamed["status"] == "skip", str(unnamed))
    return finish()


if __name__ == "__main__":
    run_main(main)
