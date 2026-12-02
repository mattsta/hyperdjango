"""A missing signing secret is refused with the fix, and the CLI prints only that.

# hyper-test: unit

Run: uv run hyper-test secret_refusal_says_how

What was wrong
--------------
A bundled service builds ``SessionAuth.from_settings()`` when its module is
imported, and with DEBUG off and no secret configured that refuses — the
intended contract. But the refusal said only "set SECRET_KEY, or
SESSION_SIGNING_KEYS", naming neither the environment variable a fresh
checkout exports nor the development switch, and ``hyper setup --app
services.<name>.app:app`` on a fresh checkout printed it at the bottom of a
thirty-line import traceback.

What the fix is
---------------
The refusal names the variables to export (``HYPER_SECRET_KEY``, a ``.env``
entry, the Django setting, ``HYPER_SESSION_SIGNING_KEYS`` for rotation) and
``HYPER_DEBUG=1`` for local development; a weak secret's refusal names the
variable to replace. The ``hyper`` entry point prints a
``SettingNotConfigured`` as its one line and exits 1.

What this proves
----------------
* ``hyper setup`` of a bundled service, run with no ``HYPER_*`` variable set,
  exits 1 with the refusal naming ``HYPER_SECRET_KEY`` and ``HYPER_DEBUG=1``,
  and prints no traceback.
* The same refusal raised in process carries the rotation variable.

Memory: one CLI subprocess that fails at import; the run JSON records a peak
RSS of 226 MB.
"""

import os
import subprocess
import sys
from pathlib import Path

from hyperdjango.conf import SettingNotConfigured
from hyperdjango.signing import SESSION_SECRETS, deployment_secrets
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.settings import without_hyper_settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hyper_setup_on_a_fresh_checkout() -> None:
    env = without_hyper_settings(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "setup",
            "--app",
            "services.blog_platform.app:app",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = proc.stdout + proc.stderr
    check(
        "hyper setup refuses", proc.returncode == 1, f"exit={proc.returncode}\n{output}"
    )
    check("it names the variable to export", "HYPER_SECRET_KEY" in output, output)
    check("it names the development switch", "HYPER_DEBUG=1" in output, output)
    check("it prints no traceback", "Traceback" not in output, output)


def test_the_refusal_names_rotation() -> None:
    with (
        override_setting("DEBUG", False),
        override_setting("SECRET_KEY", ""),
        override_setting("SESSION_SIGNING_KEYS", []),
    ):
        try:
            deployment_secrets(SESSION_SECRETS)
            message = ""
        except SettingNotConfigured as exc:
            message = str(exc)
    check("a missing secret is refused", message != "")
    check(
        "the refusal names the rotation variable",
        "HYPER_SESSION_SIGNING_KEYS" in message,
        message,
    )


def main() -> bool:
    test_hyper_setup_on_a_fresh_checkout()
    test_the_refusal_names_rotation()
    return finish()


if __name__ == "__main__":
    run_main(main)
