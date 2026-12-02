"""A refusal to boot has to say what to fix, and say it first.

Two things had to happen for a missing signing key to become an unreadable
failure. The settings validator was wired into the one startup sequence, so a
DEBUG-off application without ``SECRET_KEY`` now refuses to start rather than
serving sessions and CSRF on nothing — the correct contract. And the message
it refuses with opened with a count: "1 setting(s) violate their own
declaration", putting the name of the setting on the second line. An operator
meets that failure through a service-manager status line, a log tail, or a
supervisor that reports "exited during startup (code 1)" — all of which quote
the first line and stop. The diagnosis was present and invisible.

Three things now carry the name. The validator's message names every offending
setting on its first line. ``hyper doctor``'s security category FAILs on
"DEBUG off and SECRET_KEY unset" — the same condition the boot refuses in —
instead of the WARN it used for a merely short key, so the tool whose job is
to find this before a deploy does. And ``hyper start``, which used to write a
PID file and report success the instant the child process was spawned, waits
for the server to answer and prints what the child said when it is gone
instead.

The fourth defect is one of ordering: ``_run_native`` published every native
knob into the process environment through the settings->native bridge and THEN
let the startup sequence refuse the boot, so a rejected value was left in the
environment of the process that rejected it. Validation runs first now.

# hyper-test: unit
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from hyperdjango.app import HyperApp
from hyperdjango.conf import DEFAULTS, SettingsError, clear_settings_cache
from hyperdjango.doctor import run_doctor
from hyperdjango.doctor._registry import CheckStatus
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.settings import without_hyper_settings

# Above WORKER_HARD_MAX, so the declaration rejects it whatever the machine is.
OUT_OF_RANGE_WORKERS = 999_999

# Everything the settings->native bridge may write, so a run that publishes
# when it should not cannot leak into the rest of this process.
_BRIDGE_ENV_PREFIX = "HYPER_"

_APP_MODULE = """
from hyperdjango import HyperApp

app = HyperApp(title="refusal probe")
"""


@contextlib.contextmanager
def _settings(**values: object) -> Iterator[None]:
    """Resolve settings from DEFAULTS alone, with ``values`` applied."""
    saved = {k: v for k, v in os.environ.items() if k.startswith(_BRIDGE_ENV_PREFIX)}
    for k in saved:
        del os.environ[k]
    clear_settings_cache()
    try:
        with patch.dict(DEFAULTS, values):
            clear_settings_cache()
            yield
    finally:
        for k in [k for k in os.environ if k.startswith(_BRIDGE_ENV_PREFIX)]:
            del os.environ[k]
        os.environ.update(saved)
        clear_settings_cache()


class _ServerReached(Exception):
    """Raised in place of constructing the native server, so a test can tell
    that execution got that far without a socket being bound."""


def _reached_the_server(*_args: object, **_kwargs: object) -> None:
    raise _ServerReached


def _free_port() -> int:
    """A port nothing is listening on. Never bound by this test — the server
    under test refuses before it binds — only passed as an argument."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ── The refusal names the setting on its first line ──────────────────────────


def test_the_refusal_names_the_setting_first() -> None:
    app = HyperApp()
    raised: SettingsError | None = None
    with _settings(DEBUG=False, SECRET_KEY=""):
        try:
            app._validate_settings()
        except SettingsError as exc:
            raised = exc
    check("a DEBUG-off app without a key refuses to boot", raised is not None)
    if raised is None:
        return
    first_line = str(raised).splitlines()[0]
    check(
        "the first line of the failure names SECRET_KEY",
        "SECRET_KEY" in first_line,
        first_line,
    )
    check(
        "and the error carries the offending names for a caller to read",
        "SECRET_KEY" in raised.settings,
        str(raised.settings),
    )
    check(
        "the body still says what to set",
        "HYPER_SECRET_KEY" in str(raised),
        str(raised),
    )


def test_debug_on_still_generates_a_development_key() -> None:
    app = HyperApp()
    raised: SettingsError | None = None
    with _settings(DEBUG=True, SECRET_KEY=""):
        try:
            app._validate_settings()
        except SettingsError as exc:
            raised = exc
    check(
        "a development app without a key still boots",
        raised is None,
        str(raised) if raised else "",
    )


# ── The doctor fails in the condition the boot refuses in ────────────────────


def _secret_key_check() -> object:
    report = run_doctor(output_format="json", category_filter="security")
    for category in report.categories:
        for result in category.checks:
            if result.name == "secret_key":
                return result
    return None


def test_the_doctor_fails_before_the_boot_does() -> None:
    with _settings(DEBUG=False, SECRET_KEY=""):
        result = _secret_key_check()
    check("the security category has a secret_key check", result is not None)
    if result is None:
        return
    check(
        "DEBUG off with no key is a FAIL, not a warning",
        result.status is CheckStatus.FAIL,
        f"{result.status} — {result.message}",
    )
    check(
        "and the message says the server will refuse to start",
        "refuse to start" in result.message,
        result.message,
    )


def test_the_doctor_only_warns_in_development() -> None:
    with _settings(DEBUG=True, SECRET_KEY=""):
        result = _secret_key_check()
    check(
        "DEBUG on with no key stays a warning",
        result is not None and result.status is CheckStatus.WARN,
        f"{result.status} — {result.message}" if result else "no check",
    )


def test_a_configured_key_passes() -> None:
    with _settings(DEBUG=False, SECRET_KEY="k" * 64):
        result = _secret_key_check()
    check(
        "a real key passes",
        result is not None and result.status is CheckStatus.PASS,
        f"{result.status} — {result.message}" if result else "no check",
    )


# ── Nothing is published before it is validated ──────────────────────────────


def test_a_refused_knob_is_not_left_in_the_environment() -> None:
    """The bridge must not publish a value the validator is about to refuse.

    Publishing first did more than litter the environment. The bridge writes
    the RESOLVED worker count, which is the requested one clamped to the hard
    maximum, and the validator reads settings back through the environment —
    so an out-of-range ``THREAD_POOL_SIZE`` was published as a legal number
    and then validated as legal. The refusal did not happen at all; the
    server started on a count the operator never asked for.

    The native server is stubbed out so this test can observe the order
    without starting one: reaching its constructor at all means the settings
    were published before they were checked.
    """
    app = HyperApp()
    outcome: Exception | None = None
    published: list[str] = []
    with (
        _settings(THREAD_POOL_SIZE=OUT_OF_RANGE_WORKERS, SECRET_KEY="k" * 64),
        patch("hyperdjango.app.HyperServer", _reached_the_server),
    ):
        try:
            app._run_native("127.0.0.1", _free_port())
        except (SettingsError, _ServerReached) as exc:
            outcome = exc
        published = sorted(k for k in os.environ if k.startswith(_BRIDGE_ENV_PREFIX))
    check(
        "an out-of-range worker count is refused before a server is built",
        isinstance(outcome, SettingsError) and "THREAD_POOL_SIZE" in str(outcome),
        f"{type(outcome).__name__}: {outcome}",
    )
    check(
        "and the bridge published nothing into the environment first",
        published == [],
        f"published={published}",
    )


# ── `hyper start` reports the child's diagnosis, not its exit code ───────────


def test_hyper_start_prints_why_the_server_would_not_start() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        (workdir / "probe_app.py").write_text(_APP_MODULE, encoding="utf-8")
        env = without_hyper_settings(os.environ)
        env["HYPER_DEBUG"] = "0"
        env["PYTHONPATH"] = f"{workdir}{os.pathsep}{Path.cwd()}"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hyperdjango.cli",
                "start",
                "--app",
                "probe_app:app",
                "--port",
                str(_free_port()),
            ],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    output = proc.stdout + proc.stderr
    check(
        "`hyper start` fails when the server it started refused to boot",
        proc.returncode != 0,
        f"exit={proc.returncode}\n{output}",
    )
    check(
        "and the operator is told which setting to fix",
        "SECRET_KEY" in output,
        output,
    )
    check(
        "instead of being told a server is running",
        "Started HyperDjango" not in output,
        output,
    )


def main() -> bool:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
