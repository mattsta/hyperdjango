#!/usr/bin/env python3
# hyper-test: unit
"""``hyper doctor --list --app`` lists the application's own checks.

What was wrong. ``hyper doctor --app`` runs an application's
``@app.doctor_check`` checks beside the platform's, but ``--list`` ignored
``--app``: the listing an operator reads to see what a run will ask silently
left the application's checks out, with nothing saying so.

What the fix is. ``list_checks(category, app_checks)`` builds the same table a
run executes (``checks_for_run``) and lists from it; ``hyper doctor --list
--app module:app`` loads the application and hands its checks over. A refused
import is reported by name with exit 2 -- a listing has nothing to show past
it.

What this proves: ``list_checks`` with an application's checks lists them,
docstring and all, under their category, beside the platform's; without them
it does not; the CLI with ``--app`` pointing at this module prints the
application check, and without ``--app`` it does not.

Measured peak RSS: ~375 MB (the CLI subprocesses import every check module).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from hyperdjango.app import HyperApp
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext, list_checks
from hyperdjango.testkit import check, finish, run_main

app = HyperApp(title="doctor-list-app-checks")


@app.doctor_check("listprobe", "configured")
def check_configured(ctx: DoctorContext) -> list[CheckResult]:
    """Is the probe application configured.

    The listing shows this paragraph as the check's detail.
    """
    return [CheckResult(name="configured", status=CheckStatus.PASS, message="ok")]


def _cli_names(*extra: str) -> tuple[set[str], str]:
    here = Path(__file__).resolve().parent
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(here), env.get("PYTHONPATH", "")) if p
    )
    shown = subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", "doctor", "--list", "--json", *extra],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    if shown.returncode != 0:
        return set(), shown.stderr[-800:]
    names = {f"{c['category']}/{c['name']}" for c in json.loads(shown.stdout)["checks"]}
    return names, shown.stderr[-800:]


def main() -> bool:
    with_app = list_checks("", app.doctor_checks.snapshot())
    probe = [c for c in with_app.checks if c.category == "listprobe"]
    check(
        "list_checks lists an application's check under its category",
        len(probe) == 1 and probe[0].name == "configured",
        repr(probe),
    )
    if probe:
        check(
            "…with its docstring as summary and detail",
            probe[0].summary == "Is the probe application configured."
            and "detail" in probe[0].detail,
            repr(probe[0]),
        )
    check(
        "…beside the platform's checks",
        any(c.category == "build" for c in with_app.checks),
    )
    check(
        "without the application's checks it is not listed",
        not any(c.category == "listprobe" for c in list_checks().checks),
    )
    names, stderr = _cli_names("--app", "test_doctor_list_app_checks:app")
    check(
        "hyper doctor --list --app prints the application's check",
        "listprobe/configured" in names and "security/metrics_ungated" in names,
        stderr,
    )
    names, stderr = _cli_names()
    check(
        "hyper doctor --list without --app does not",
        "listprobe/configured" not in names and "build/native_extension" in names,
        stderr,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
