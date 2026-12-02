"""Importing a model whose keys are the deployment's needs no secret.

# hyper-test: unit

Run: uv run hyper-test signing_keys_at_first_use

``TokenConfig.keys = api_key_signing_keys(table)`` derived the keys when the
class was created, so importing ``services.hyperpager.commands`` (and the
platform's own key models: jobs, organizations, user keys, service
identities, resource keys) raised ``SettingNotConfigured`` without
``SECRET_KEY`` -- a documentation gate had to wrap its imports in a made-up
secret. The keys are a description now (``DerivedSigningKeys``) and are
derived when the model first signs or reads a token, once per process, the
engine pinned.

Proven by the condition, in a child process with DEBUG off and no secret in
any tier: the imports succeed; the first signing refuses by name; with a
secret the engine is built once and is the same object on every later use.

Measured peak RSS: ~200 MB (one child interpreter importing the services).
"""

import os
import subprocess
import sys
from pathlib import Path

from hyperdjango.immortal import is_immortal
from hyperdjango.jobs.keys import JobsUserAPIKey
from hyperdjango.signing import DerivedSigningKeys, api_key_signing_keys
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.naming import scratch_dir

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Imported with no secret configured anywhere; each declares API-key models.
_MODULES = (
    "services.hyperpager.commands",
    "hyperdjango.jobs.keys",
    "hyperdjango.orgs.keys",
    "hyperdjango.auth.service_identity",
)

_CHILD = """
import importlib
for name in {modules!r}:
    importlib.import_module(name)
print("imported")
from hyperdjango.conf import SettingNotConfigured
from hyperdjango.jobs.keys import JobsUserAPIKey
try:
    JobsUserAPIKey.token_engine()
except SettingNotConfigured as exc:
    print("refused:", str(exc)[:80])
"""


def _child_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if "SECRET" not in k and k not in ("HYPER_DEBUG", "DEBUG")
    }
    env["HYPER_DEBUG"] = "0"
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def test_import_needs_no_secret() -> None:
    root = scratch_dir("signing_keys_at_first_use")
    root.mkdir(parents=True, exist_ok=True)
    script = root / "child.py"
    script.write_text(_CHILD.format(modules=_MODULES), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=script.parent,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    out = done.stdout
    check(
        "the modules import with no secret",
        done.returncode == 0 and "imported" in out,
        (out + done.stderr)[-2000:],
    )
    check(
        "the first signing refuses by name",
        "refused:" in out and "SECRET_KEY" in out,
        out[-400:],
    )


def test_derived_once_and_pinned() -> None:
    keys = api_key_signing_keys("some_table")
    check("api_key_signing_keys describes", isinstance(keys, DerivedSigningKeys))
    with override_setting("SECRET_KEY", "first-use-signing-" + "k" * 40):
        engine = JobsUserAPIKey.token_engine()
        check("built once", JobsUserAPIKey.token_engine() is engine)
        check("pinned", is_immortal(engine))
        signed = engine.encode_ref("reference")
        check("it signs and reads back", engine.decode_ref(signed) == "reference")


def main() -> bool:
    test_import_needs_no_secret()
    test_derived_once_and_pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
