"""A malformed WebSocket admission cap keeps the limit on; it never means "unlimited".

# hyper-test: e2e

What was wrong: the native reader of ``HYPER_WEBSOCKET_MAX_CONNECTIONS``
parsed it with ``parseInt(...) catch 0``, and 0 is the value that means "no
admission limit at all". So ``HYPER_WEBSOCKET_MAX_CONNECTIONS=1O0`` (a letter O
for a zero) on a server started without the settings bridge — the Django
``runziserver`` path, or any host that exports the variable and starts
``HyperServer`` directly — silently removed the only thing that keeps
WebSockets from pinning every worker, with nothing in the log.

Why it mattered: the admission cap is what turns a WebSocket flood into 503s
instead of a server that stops answering HTTP. A typo switching it off is the
worst direction a fallback can go.

What this proves: (1) the native layer, reading that malformed value itself,
holds the DECLARED default cap — the same number ``conf`` declares, pinned here
against the Zig constant — not 0; (2) the settings tier refuses the same
malformed or out-of-range value by name and the bridge publishes the declared
default in its place, so the one sanctioned path hands the native side a clean
number.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hyperdjango._hyperdjango_native as native  # noqa: E402
from e2e_helper import TEST_PORTS  # noqa: E402
from hyperdjango._hyperdjango_native import HyperServer  # noqa: E402

from hyperdjango.app import _export_native_config  # noqa: E402
from hyperdjango.conf import (  # noqa: E402
    DEFAULT_WEBSOCKET_MAX_CONNECTIONS,
    DEFAULTS,
    clear_settings_cache,
    load_env_settings,
    validate_settings,
)
from hyperdjango.doctor._checks_build import read_native_config  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
    wait_until,
)

PORT = TEST_PORTS["ws_max_connections_strict"]
ENV_NAME = "HYPER_WEBSOCKET_MAX_CONNECTIONS"
MALFORMED = "1O0"
_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "websocket_server.zig"


def test_python_default_is_the_native_default() -> None:
    match = re.search(
        r"pub const DEFAULT_WS_MAX_CONNECTIONS: usize = ([0-9_]+);", _ZIG.read_text()
    )
    native_default = int(match.group(1).replace("_", "")) if match else -1
    check(
        "conf's declared default equals the Zig fallback",
        native_default == DEFAULT_WEBSOCKET_MAX_CONNECTIONS
        and DEFAULTS["WEBSOCKET_MAX_CONNECTIONS"] == DEFAULT_WEBSOCKET_MAX_CONNECTIONS,
        f"zig={native_default} conf={DEFAULT_WEBSOCKET_MAX_CONNECTIONS}",
    )


def test_settings_tier_refuses_by_name() -> None:
    loaded = load_env_settings(env={ENV_NAME: MALFORMED})
    check(
        "a malformed env value is not taken as a setting",
        "WEBSOCKET_MAX_CONNECTIONS" not in loaded,
        f"loaded={loaded.get('WEBSOCKET_MAX_CONNECTIONS')!r}",
    )
    loaded = load_env_settings(env={ENV_NAME: "-3"})
    check(
        "an out-of-range env value is not taken as a setting",
        "WEBSOCKET_MAX_CONNECTIONS" not in loaded,
        f"loaded={loaded.get('WEBSOCKET_MAX_CONNECTIONS')!r}",
    )
    errors = validate_settings({"DEBUG": True, "WEBSOCKET_MAX_CONNECTIONS": -3})
    check(
        "boot validation names WEBSOCKET_MAX_CONNECTIONS on a negative cap",
        any(e.startswith("WEBSOCKET_MAX_CONNECTIONS") for e in errors),
        f"errors={errors}",
    )

    saved = os.environ.get(ENV_NAME)
    os.environ[ENV_NAME] = MALFORMED
    clear_settings_cache()
    try:
        with override_setting("WEBSOCKET_CONCURRENCY", "shared"):
            _export_native_config()
        published = os.environ.get(ENV_NAME)
    finally:
        if saved is None:
            os.environ.pop(ENV_NAME, None)
        else:
            os.environ[ENV_NAME] = saved
        clear_settings_cache()
    check(
        "the bridge replaces the malformed value with the declared default",
        published == str(DEFAULT_WEBSOCKET_MAX_CONNECTIONS),
        f"published={published!r}",
    )


def test_native_reader_keeps_the_cap_on() -> None:
    """Start the server the way runziserver does: no bridge, raw environment."""
    saved = os.environ.get(ENV_NAME)
    os.environ[ENV_NAME] = MALFORMED
    server = HyperServer("127.0.0.1", PORT)
    thread = threading.Thread(target=server.run, name="ws-cap-strict", daemon=True)
    try:
        thread.start()
        wait_until(
            lambda: read_native_config().resolved,
            timeout_s=30.0,
            desc="native configuration resolved",
        )
        cfg = read_native_config()
    finally:
        native._server_shutdown()
        thread.join(timeout=30.0)
        if saved is None:
            os.environ.pop(ENV_NAME, None)
        else:
            os.environ[ENV_NAME] = saved
    check(
        "a malformed cap is not read as unlimited",
        cfg.ws_max_connections != 0,
        f"ws_max_connections={cfg.ws_max_connections}",
    )
    check(
        "a malformed cap falls back to the declared default",
        cfg.ws_max_connections == DEFAULT_WEBSOCKET_MAX_CONNECTIONS,
        f"ws_max_connections={cfg.ws_max_connections}",
    )


def main() -> bool:
    test_python_default_is_the_native_default()
    test_settings_tier_refuses_by_name()
    test_native_reader_keeps_the_cap_on()
    return finish()


if __name__ == "__main__":
    run_main(main)
