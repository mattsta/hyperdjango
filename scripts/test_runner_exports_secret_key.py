"""The test runner gives setup and server one strong SECRET_KEY per run.

What was wrong. The runner exported fixed test values for the session, CSRF and
admin secrets but no ``SECRET_KEY``. An e2e file provisions its database with
``hyper setup --seed`` in one subprocess and starts its server in another, and
both run in DEBUG; a DEBUG process with no ``SECRET_KEY`` signs with a secret
minted for that process alone (``signing.deployment_secrets``, the signed-id key
derivation likewise). So an API key the seed minted — hyperai's demo
organization key — was signed under the setup process's secret and could never
verify in the server, and a test could only use keys it minted through the
running app.

What the fix is. ``test_runner.RUN_SECRET_KEY`` is minted once per run
(``secrets.token_urlsafe(48)``) and ``apply_run_secrets`` puts it in every
script and pytest subprocess's environment as ``HYPER_SECRET_KEY``, which the
file's own setup and server subprocesses inherit. ``API_KEY_SECRETS`` and
``PUBLIC_ID_SECRETS`` are left unset, so both derive from it. A non-empty
``HYPER_SECRET_KEY`` already in the environment wins — the developer's own, or
a parent runner's, so a nested run keeps one key.

What this proves: the environment the runner builds for two script files and a
pytest file carries the same ``HYPER_SECRET_KEY``, which is the run's key and
passes ``secret_key_refusal``; a key already exported wins and an empty one
does not; and, as the outcome that mattered, an API-key token minted in one
DEBUG child process under that environment verifies in a second, separate
child — while the same two processes without it do not agree.

# hyper-test: unit
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from hyperdjango import test_runner
from hyperdjango.conf import secret_key_refusal
from hyperdjango.test_runner import (
    RUN_SECRET_KEY,
    PytestSuite,
    TestResult,
    apply_run_secrets,
)
from hyperdjango.testkit import check, finish, run_main, scratch_dir
from hyperdjango.testkit.hostlanes import LanePool

ROOT = Path(__file__).resolve().parent.parent

CHILD = """
import sys

from hyperdjango.signing import TokenEngine, api_key_signing_keys

engine = TokenEngine(keys=api_key_signing_keys("runner_secret_probe_keys").derive())
if sys.argv[1] == "mint":
    print(engine.encode_ref("probe-reference"))
else:
    print(engine.decode_ref(sys.argv[2]) or "REFUSED")
"""


def _captured_envs() -> list[dict[str, str]]:
    """The environments the runner hands two script files and a pytest file."""
    captured: list[dict[str, str]] = []

    async def capture(
        name: str,
        cmd: list[str],
        cwd: str,
        env: dict[str, str],
        sem: LanePool | None = None,
        error_extract_fn=None,
        timeout: int = 0,
        max_rss_mb: int = 0,
        whole_host: bool = False,
    ) -> TestResult:
        captured.append(env)
        return TestResult(name=name)

    async def drive() -> None:
        await test_runner._run_test(ROOT / "scripts" / "test_a.py", sys.executable)
        await test_runner._run_test(
            ROOT / "scripts" / "test_b.py",
            sys.executable,
            env_override={"DATABASE_URL": "postgres://localhost/probe"},
        )
        await test_runner._run_pytest_subprocess(
            PytestSuite(name="gates", path="tests"), ROOT, sys.executable
        )

    with patch.object(test_runner, "_exec_subprocess", capture):
        asyncio.run(drive())
    return captured


def test_every_subprocess_gets_the_run_key() -> None:
    print("\n── One strong SECRET_KEY for every subprocess of the run ──")
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("HYPER_SECRET_KEY", None)
        envs = _captured_envs()
    keys = [env.get("HYPER_SECRET_KEY", "") for env in envs]
    check("two scripts and a pytest file were launched", len(envs) == 3, str(len(envs)))
    check(
        "each carries the run's SECRET_KEY",
        keys == [RUN_SECRET_KEY] * 3,
        str([k[:6] for k in keys]),
    )
    check(
        "the run's key is one secret_key_refusal accepts",
        secret_key_refusal(RUN_SECRET_KEY) is None,
        str(secret_key_refusal(RUN_SECRET_KEY)),
    )
    check(
        "API_KEY_SECRETS and PUBLIC_ID_SECRETS are left to derive from it",
        all(
            not env.get("HYPER_API_KEY_SECRETS")
            and not env.get("HYPER_PUBLIC_ID_SECRETS")
            for env in envs
        ),
    )


def test_an_exported_key_wins() -> None:
    print("\n── A key already in the environment wins; an empty one does not ──")
    mine = "developer-exported-secret-key-0123456789abcdef"
    env = {"HYPER_SECRET_KEY": mine}
    apply_run_secrets(env)
    check("an exported key is kept", env["HYPER_SECRET_KEY"] == mine)
    with patch.dict(os.environ, {"HYPER_SECRET_KEY": mine}, clear=False):
        envs = _captured_envs()
    check(
        "a nested run inherits its parent's key in every subprocess",
        [e["HYPER_SECRET_KEY"] for e in envs] == [mine] * 3,
    )
    blank = {"HYPER_SECRET_KEY": ""}
    apply_run_secrets(blank)
    check(
        "an empty one is replaced by the run's key",
        blank["HYPER_SECRET_KEY"] == RUN_SECRET_KEY,
    )


def _child(script: Path, env: dict[str, str], *args: str) -> str:
    done = subprocess.run(
        [sys.executable, str(script), *args],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    lines = done.stdout.strip().splitlines()
    return lines[-1] if lines else f"<no output> {done.stderr[-300:]}"


def test_a_key_minted_in_one_process_verifies_in_another() -> None:
    print("\n── What the seed signs verifies in the server ──")
    work = scratch_dir("runner_secret_probe")
    work.mkdir(parents=True, exist_ok=True)
    script = work / "probe_child.py"
    script.write_text(CHILD, encoding="utf-8")

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HYPER_SECRET_KEY", "HYPER_API_KEY_SECRETS")
    }
    env["HYPER_DEBUG"] = "1"
    bare = dict(env)
    apply_run_secrets(env)

    token = _child(script, env, "mint")
    check(
        "a token minted in the 'setup' process verifies in the 'server' process",
        _child(script, env, "verify", token) == "probe-reference",
        token[:40],
    )
    stray = _child(script, bare, "mint")
    check(
        "without the run's key the two DEBUG processes sign differently",
        _child(script, bare, "verify", stray) == "REFUSED",
    )


def main() -> bool:
    test_every_subprocess_gets_the_run_key()
    test_an_exported_key_wins()
    test_a_key_minted_in_one_process_verifies_in_another()
    return finish()


if __name__ == "__main__":
    run_main(main)
