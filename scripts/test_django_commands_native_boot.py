"""The Django management commands boot the native server the way HyperApp does.

``HyperApp`` validates every setting against its declaration and then
publishes the native knobs (thread count, listen backlog, timeouts, JSON depth,
WebSocket limits, ...) through the one settings->native bridge before it
constructs a ``HyperServer``. ``manage.py runziserver`` and ``manage.py poolui``
start the same server and did neither: they called ``HyperServer(host, port)``
straight after ``django.setup()``. On the Django path — the one place a
``HYPERDJANGO_*`` Django setting is the natural way to configure the server —
every native knob came from whatever the raw environment happened to hold, a
value outside its declared bounds was never refused, and the body-size
threshold was the native default rather than ``MAX_BODY_SIZE``.

Both commands now run ``prepare_native_server()``, the sequence HyperApp's
native path runs. This file configures each command through Django settings
only (every variable the bridge owns is removed from the environment first, so
the environment cannot answer), starts the command's real server in this
process, and reads ``_native_config_snapshot()`` — what the native layer holds —
against the values the settings named. It also proves a value outside its
declaration is refused by name before any server is built and before the bad
value is published into the environment.

# hyper-test: e2e
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")

import django  # noqa: E402

django.setup()

import hyperdjango._hyperdjango_native as native  # noqa: E402
from django.test import override_settings  # noqa: E402
from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.conf import (  # noqa: E402  # noqa: E402
    NATIVE_ENV_EXPORTS,
    NATIVE_ENV_WHEN_NAMED,
    SettingsError,
    clear_settings_cache,
)
from hyperdjango.serving.management.commands import (  # noqa: E402
    poolui,
    runziserver,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

RUNZI_PORT = TEST_PORTS["django_runziserver_boot"]
POOLUI_PORT = TEST_PORTS["django_poolui_boot"]

SECRET = "django-command-native-boot-fixture-secret-key"

# Values no native default matches, so a knob reported at its default proves
# the setting did not arrive. The two commands get different values, so the
# second snapshot cannot be the first server's record read again.
RUNZI_SETTINGS: dict[str, object] = {
    "HYPERDJANGO_SECRET_KEY": SECRET,
    "HYPERDJANGO_THREAD_POOL_SIZE": 6,
    "HYPERDJANGO_LISTEN_BACKLOG": 2048,
    "HYPERDJANGO_IDLE_TIMEOUT_MS": 17_000,
    "HYPERDJANGO_SEND_TIMEOUT_MS": 21_000,
    "HYPERDJANGO_JSON_MAX_DEPTH": 321,
    "HYPERDJANGO_TCP_NODELAY": False,
}
RUNZI_EXPECTED: dict[str, object] = {
    "thread_pool_size": 6,
    "listen_backlog": 2048,
    "idle_timeout_ms": 17_000,
    "send_timeout_ms": 21_000,
    "json_max_depth": 321,
    "tcp_nodelay": 0,
}
POOLUI_SETTINGS: dict[str, object] = {
    "HYPERDJANGO_SECRET_KEY": SECRET,
    "HYPERDJANGO_THREAD_POOL_SIZE": 5,
    "HYPERDJANGO_LISTEN_BACKLOG": 3072,
    "HYPERDJANGO_IDLE_TIMEOUT_MS": 19_000,
    "HYPERDJANGO_JSON_MAX_DEPTH": 222,
}
POOLUI_EXPECTED: dict[str, object] = {
    "thread_pool_size": 5,
    "listen_backlog": 3072,
    "idle_timeout_ms": 19_000,
    "json_max_depth": 222,
}
# JSON_MAX_DEPTH is declared with an upper bound far below this.
OUT_OF_RANGE_DEPTH = 10_000_000


def _clear_owned_env() -> dict[str, str | None]:
    """Remove every variable the bridge owns, so only a setting can answer."""
    names = (
        [env for env, _ in NATIVE_ENV_EXPORTS]
        + [env for env, _ in NATIVE_ENV_WHEN_NAMED]
        + ["HYPER_THREAD_POOL_SIZE", "HYPER_WEBSOCKET_MAX_CONNECTIONS"]
    )
    saved = {n: os.environ.get(n) for n in names}
    for n in names:
        os.environ.pop(n, None)
    clear_settings_cache()
    return saved


def _restore_env(saved: dict[str, str | None]) -> None:
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    clear_settings_cache()


def _wait_listening(port: int, deadline_s: float = 20.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                pass
            if native._native_config_snapshot()["resolved"] == 1:
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def _serve_and_snapshot(
    name: str, port: int, target, kwargs: dict[str, object]
) -> dict[str, object]:
    thread = threading.Thread(target=target, kwargs=kwargs, name=name, daemon=True)
    try:
        thread.start()
        check(f"{name}: the server came up", _wait_listening(port), f"port {port}")
        return dict(native._native_config_snapshot())
    finally:
        native._server_shutdown()
        thread.join(timeout=30.0)
        check(f"{name}: the server thread stopped", not thread.is_alive())


def _check_snapshot(
    name: str, snapshot: dict[str, object], expected: dict[str, object]
) -> None:
    for field, want in expected.items():
        check(
            f"{name}: native {field} is the setting's {want}",
            snapshot.get(field) == want,
            f"native holds {snapshot.get(field)!r}",
        )


def test_runziserver_boots_from_settings() -> None:
    saved = _clear_owned_env()
    try:
        with override_settings(**RUNZI_SETTINGS):
            snapshot = _serve_and_snapshot(
                "runziserver",
                RUNZI_PORT,
                runziserver.Command().handle,
                {
                    "addrport": f"127.0.0.1:{RUNZI_PORT}",
                    "threads": None,  # the flag not given
                    "no_reload": True,
                },
            )
        _check_snapshot("runziserver", snapshot, RUNZI_EXPECTED)
    finally:
        _restore_env(saved)


def test_poolui_boots_from_settings() -> None:
    saved = _clear_owned_env()
    try:
        with override_settings(**POOLUI_SETTINGS):
            snapshot = _serve_and_snapshot(
                "poolui",
                POOLUI_PORT,
                poolui.Command().handle,
                {"port": POOLUI_PORT, "pool": 0},
            )
        _check_snapshot("poolui", snapshot, POOLUI_EXPECTED)
    finally:
        _restore_env(saved)


def test_an_out_of_range_setting_is_refused_before_the_server() -> None:
    cases = (
        (
            "runziserver",
            runziserver.Command().handle,
            {
                "addrport": f"127.0.0.1:{RUNZI_PORT}",
                "threads": None,  # the flag not given
                "no_reload": True,
            },
        ),
        ("poolui", poolui.Command().handle, {"port": POOLUI_PORT, "pool": 0}),
    )
    for name, handle, kwargs in cases:
        saved = _clear_owned_env()
        try:
            with override_settings(
                HYPERDJANGO_SECRET_KEY=SECRET,
                HYPERDJANGO_JSON_MAX_DEPTH=OUT_OF_RANGE_DEPTH,
            ):
                refused: SettingsError | None = None
                try:
                    handle(**kwargs)
                except SettingsError as exc:
                    refused = exc
                check(
                    f"{name}: an out-of-range JSON_MAX_DEPTH refuses the boot",
                    refused is not None,
                )
                check(
                    f"{name}: the refusal names the setting",
                    refused is not None and "JSON_MAX_DEPTH" in refused.settings,
                    f"settings={refused.settings if refused else None}",
                )
                check(
                    f"{name}: the bad value was never published",
                    os.environ.get("HYPER_JSON_MAX_DEPTH") is None,
                    f"env={os.environ.get('HYPER_JSON_MAX_DEPTH')!r}",
                )
        finally:
            _restore_env(saved)


def main() -> bool:
    test_an_out_of_range_setting_is_refused_before_the_server()
    test_runziserver_boots_from_settings()
    test_poolui_boots_from_settings()
    return finish()


if __name__ == "__main__":
    run_main(main)
