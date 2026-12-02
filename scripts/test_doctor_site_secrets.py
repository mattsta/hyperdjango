"""``hyper doctor`` grades the SecretField values of the site configs it loads.

# hyper-test: unit

Run: uv run hyper-test doctor_site_secrets

What was missing
----------------
A site config's secret fields (``SecretField()``: a hub publish token, an
upstream credential) are graded when the config loads — with DEBUG off a
placeholder, the default committed in the source, or a value under the
field's minimum refuses the load by the variable's name. Nothing let an
operator see that before a deploy: the doctor had no check for them, so the
first sign of a committed or placeholder token was a production process that
would not import.

What was built
--------------
Every load records, per secret field, where its value came from, the variable
that sets it, and ``secret_refusal``'s answer whatever DEBUG is
(``site_config.site_secret_readings()``; never the value). The doctor check
``security/site_secrets`` reads those: FAIL with DEBUG off, WARN with DEBUG
on, one result per weak field naming the field and its source, with the
variable as the hint; PASS when every one is deployment-chosen; SKIP when no
site config is loaded. ``hyper doctor --app module:app`` imports the
application first, which is what loads its site config.

What this proves
----------------
* With nothing loaded the check is SKIP and says how to load one.
* A committed default under DEBUG on is a WARN naming ``Owner.field``, the
  source default and the variable; a placeholder in the environment under
  DEBUG off is refused at load and a FAIL naming the environment variable; a
  deployment-chosen value is a PASS. No result carries the value.
* ``hyper doctor --app`` of a probe application whose config carries a
  placeholder reports ``site_secrets`` as WARN under DEBUG on.

Memory: one probe config and one doctor subprocess; the run JSON records a
peak RSS of 337 MB.
"""

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.doctor import CheckStatus, DoctorContext
from hyperdjango.doctor._checks_security import check_site_secrets
from hyperdjango.site_config import (
    SecretField,
    SiteConfig,
    SiteConfigSecretError,
    load_site_config,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent

#: What the probe config commits in the source for its token.
COMMITTED = "probe-development-token-committed-in-source"
#: A value this deployment chose: random-looking and long enough.
CHOSEN = "Zq4v9WkR2mB7tYp1Lx8cHn3Jd6Fs0Ga5Ue2Io9Pr"
ENV_KEY = "SITESECRETPROBE_HUB_TOKEN"


@dataclass(frozen=True, slots=True)
class ProbeSiteConfig(SiteConfig):
    hub_token: str = SecretField(COMMITTED)


_PROBE_APP = """
from dataclasses import dataclass

from hyperdjango import HyperApp
from hyperdjango.site_config import SecretField, SiteConfig, load_site_config


@dataclass(frozen=True, slots=True)
class CliProbeConfig(SiteConfig):
    upstream_token: str = SecretField()


config = load_site_config(CliProbeConfig, "CLIPROBE")
app = HyperApp(title="site secrets probe")
"""


def _results(debug: bool):
    with override_setting("DEBUG", debug):
        return check_site_secrets(DoctorContext())


def test_nothing_loaded() -> None:
    results = _results(False)
    check(
        "with no site config loaded the check is SKIP",
        len(results) == 1 and results[0].status is CheckStatus.SKIP,
        repr(results),
    )
    check("and says how to load one", "--app" in results[0].hint, results[0].hint)


def test_readings_are_graded() -> None:
    os.environ.pop(ENV_KEY, None)
    with override_setting("DEBUG", True):
        load_site_config(ProbeSiteConfig, "SITESECRETPROBE")
    results = _results(True)
    ours = [r for r in results if "ProbeSiteConfig.hub_token" in r.message]
    check(
        "a committed default under DEBUG on is a WARN naming field and source",
        len(ours) == 1
        and ours[0].status is CheckStatus.WARN
        and "the default in the source" in ours[0].message
        and "committed in the source" in ours[0].message,
        repr(results),
    )
    check("and hints the variable", bool(ours) and ENV_KEY in ours[0].hint, repr(ours))

    os.environ[ENV_KEY] = "changeme"
    try:
        with override_setting("DEBUG", False):
            try:
                load_site_config(ProbeSiteConfig, "SITESECRETPROBE")
                refused = False
            except SiteConfigSecretError:
                refused = True
        check("a placeholder with DEBUG off is refused at load", refused)
        results = _results(False)
        ours = [r for r in results if "ProbeSiteConfig.hub_token" in r.message]
        check(
            "and is a FAIL naming the environment variable it came from",
            len(ours) == 1
            and ours[0].status is CheckStatus.FAIL
            and f"from the environment variable {ENV_KEY}" in ours[0].message
            and "placeholder" in ours[0].message,
            repr(results),
        )
        check(
            "no result carries the value",
            all(
                "changeme" not in r.message.lower().replace("placeholder", "")
                for r in results
            ),
            repr(results),
        )

        os.environ[ENV_KEY] = CHOSEN
        with override_setting("DEBUG", False):
            load_site_config(ProbeSiteConfig, "SITESECRETPROBE")
        results = _results(False)
        check(
            "a deployment-chosen value leaves the check PASS",
            len(results) == 1 and results[0].status is CheckStatus.PASS,
            repr(results),
        )
        check(
            "without printing it", CHOSEN not in results[0].message, results[0].message
        )
    finally:
        os.environ.pop(ENV_KEY, None)


def test_cli_loads_the_app() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        (workdir / "site_secrets_probe.py").write_text(_PROBE_APP, encoding="utf-8")
        env = dict(os.environ)
        env["HYPER_DEBUG"] = "1"
        env["CLIPROBE_UPSTREAM_TOKEN"] = "placeholder"
        env["PYTHONPATH"] = f"{workdir}{os.pathsep}{REPO_ROOT}"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hyperdjango.cli",
                "doctor",
                "--app",
                "site_secrets_probe:app",
                "--category",
                "security",
                "--no-db",
                "--json",
            ],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
    start = proc.stdout.find("{")
    try:
        report = json.loads(proc.stdout[start:]) if start >= 0 else {}
    except json.JSONDecodeError:
        report = {}
    checks = [
        chk
        for category in report.get("categories", [])
        for chk in category["checks"]
        if chk["name"] == "site_secrets"
    ]
    check(
        "hyper doctor --app reports the probe's placeholder as WARN under DEBUG on",
        len(checks) == 1
        and checks[0]["status"] == "warn"
        and "CliProbeConfig.upstream_token" in checks[0]["message"],
        f"exit={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}",
    )


def main() -> bool:
    test_nothing_loaded()
    test_readings_are_graded()
    test_cli_loads_the_app()
    return finish()


if __name__ == "__main__":
    run_main(main)
