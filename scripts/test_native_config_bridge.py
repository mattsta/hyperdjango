"""Every knob the native layer reads is carried by the settings->native bridge.

The bridge's own docstring called itself "the single, sanctioned
settings->native bridge ... so a value set in Django settings / DEFAULTS — not
just an env var — takes effect". It published five variables. The Zig sources
read fourteen. For the other nine the documented resolution order was a lie: a
`HYPER_*` environment variable reached them, and a Django setting or a DEFAULTS
entry did not.

Two of those nine — LISTEN_BACKLOG and SEND_TIMEOUT_MS — are declared,
validated settings with doctor checks. Set through the settings system the
doctor reported "Listen backlog: 128" while the native server listened with
4096, because the check read the setting it hoped had been delivered and called
that the running configuration.

So: the bridge now publishes every knob, the native layer resolves them all on
one single-threaded pass into one record, and `_native_config_snapshot()`
reports that record. This test starts a real native server in this process with
every knob set through settings only — no `HYPER_*` variable written by hand —
and asserts the native layer holds exactly what the settings said. It also
asserts the enumeration itself: every `HYPER_*` name in zig/src is either
carried by the bridge or on the short list of knobs the bridge derives instead
of copying.

Reverting the bridge to its five exports leaves the native layer on its
compiled-in defaults for the other nine, and the per-knob checks fail naming
each one.

# hyper-test: e2e
"""

from __future__ import annotations

import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hyperdjango._hyperdjango_native as native  # noqa: E402
from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.app import _export_native_config  # noqa: E402
from hyperdjango.conf import (  # noqa: E402
    DEFAULTS,
    NATIVE_ENV_EXPORTS,
    NATIVE_ENV_WHEN_NAMED,
    SETTING_DEFINITIONS,
    clear_settings_cache,
    get_setting,
)
from hyperdjango.doctor._checks_build import (  # noqa: E402
    check_native_config,
    compare_native_config,
    read_native_config,
)
from hyperdjango.doctor._registry import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["native_config_bridge"]
ALT_PORT = TEST_PORTS["native_config_bridge_alt"]
# server.zig DEFAULT_MAX_PENDING_FACTOR — the shed cap when nothing names one.
NATIVE_MAX_PENDING_FACTOR = 8

# Deliberately unusual values — none of them is a native default, so a knob
# reported at its default proves the setting did not arrive rather than being
# indistinguishable from success.
UNDER_TEST: dict[str, object] = {
    "HTTP_SERVER_MODEL": "threaded",
    "THREAD_POOL_SIZE": 6,
    "THREAD_STACK_SIZE": 2 * 1024 * 1024,
    "CPU_BUDGET": "2",
    "HTTP_REACTOR_COUNT": 3,
    "HTTP_MAX_PENDING": 77,
    "LISTEN_BACKLOG": 2048,
    "SEND_TIMEOUT_MS": 21_000,
    "IDLE_TIMEOUT_MS": 17_000,
    "TCP_NODELAY": False,
    "JSON_MAX_DEPTH": 321,
    "WS_SEND_HIGH_WATER": 3 * 1024 * 1024,
    "WS_SEND_HIGH_WATER_ALIAS": None,  # placeholder removed below
    "APPEND_SLASH": False,
    "WEBSOCKET_MAX_CONNECTIONS": 4321,
    # The fixture starts a real server, and a server refuses to boot without a
    # signing key. Nothing here depends on its value.
    "SECRET_KEY": "native-config-bridge-fixture-secret-key",
}
del UNDER_TEST["WS_SEND_HIGH_WATER_ALIAS"]

# What the native layer should hold for each of those, after its own clamps and
# "0 means my default" readings. Keyed by snapshot field.
EXPECTED: dict[str, object] = {
    "http_server_model": "threaded",
    "thread_pool_size": 6,
    "thread_stack_size": 2 * 1024 * 1024,
    "cpu_budget": 2,
    "max_pending": 77,
    "listen_backlog": 2048,
    "send_timeout_ms": 21_000,
    "idle_timeout_ms": 17_000,
    "tcp_nodelay": False,
    "json_max_depth": 321,
    "ws_send_high_water": 3 * 1024 * 1024,
    "append_slash": False,
    "ws_max_connections": 4321,
}

app = HyperApp(title="native-config-bridge-fixture")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


def http_get(port: int, path: str, timeout: float = 2.0) -> bytes:
    req = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(req)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
    return out


def wait_ready(port: int, deadline_s: float = 20.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            if b"pong" in http_get(port, "/ping", timeout=1.0):
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def _clear_owned_env() -> dict[str, str | None]:
    """Remove every variable the bridge owns, and remember what was there.

    The whole question is whether a SETTING reaches the native layer, so the
    environment must not be able to answer it. The test runner exports some of
    these into every subprocess.
    """
    names = (
        [env for env, _ in NATIVE_ENV_EXPORTS]
        + [env for env, _ in NATIVE_ENV_WHEN_NAMED]
        + ["HYPER_THREAD_POOL_SIZE", "HYPER_WEBSOCKET_MAX_CONNECTIONS"]
    )
    saved = {n: os.environ.get(n) for n in names}
    for n in names:
        os.environ.pop(n, None)
    # The env tier is cached on first read; dropping a variable without
    # dropping the cache leaves get_setting answering from the environment this
    # test just removed.
    clear_settings_cache()
    return saved


def _restore_env(saved: dict[str, str | None]) -> None:
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    clear_settings_cache()


# ── The enumeration ──────────────────────────────────────────────────────────

_ZIG_SRC = Path(__file__).resolve().parent.parent / "zig" / "src"
# A name that is READ, not merely mentioned: a doc comment naming a setting and
# a diagnostic string quoting a variable are not channels into the server.
_ENV_READ = re.compile(r'(?:getenv|envUnsigned)\(\s*"(HYPER_[A-Z0-9_]+)"')
# Knobs the bridge derives rather than copies, each named where it is derived.
_DERIVED = {
    "HYPER_THREAD_POOL_SIZE": "conf.resolve_thread_count",
    "HYPER_WEBSOCKET_MAX_CONNECTIONS": "app.resolve_ws_max_connections",
}


def test_every_native_env_name_is_accounted_for() -> None:
    """A knob added to Zig without a setting is the defect, restated.

    Nine knobs were unreachable from settings for as long as nobody counted
    them, so the count is the test.
    """
    found: set[str] = set()
    for path in sorted(_ZIG_SRC.rglob("*.zig")):
        found.update(_ENV_READ.findall(path.read_text()))
    carried = {env for env, _ in NATIVE_ENV_EXPORTS} | {
        env for env, _ in NATIVE_ENV_WHEN_NAMED
    }
    unaccounted = sorted(found - carried - set(_DERIVED))
    check(
        "every HYPER_* name in zig/src is carried by the bridge or derived",
        not unaccounted,
        f"unaccounted: {unaccounted}",
    )
    check(
        "the bridge does not claim knobs the native layer never reads",
        not sorted(carried - found),
        f"exported but unread: {sorted(carried - found)}",
    )


def test_every_carried_knob_is_a_declared_setting() -> None:
    """A knob with no declaration has no bounds, so nothing refuses a bad one."""
    carried = list(NATIVE_ENV_EXPORTS) + list(NATIVE_ENV_WHEN_NAMED)
    missing_default = [s for _, s in carried if s not in DEFAULTS]
    missing_definition = [s for _, s in carried if s not in SETTING_DEFINITIONS]
    check(
        "every carried knob has a DEFAULTS entry",
        not missing_default,
        str(missing_default),
    )
    check(
        "every carried knob has a validated declaration",
        not missing_definition,
        str(missing_definition),
    )


def test_out_of_range_values_are_refused_before_the_server_starts() -> None:
    """Declared bounds are what makes a typo a refusal instead of a clamp.

    Without a declaration the native layer clamped silently and the operator
    was told the number they typed was in force.
    """
    from hyperdjango.conf import validate_settings

    for name, bad in (
        ("JSON_MAX_DEPTH", 10_000_000),
        ("HTTP_REACTOR_COUNT", 4096),
        ("IDLE_TIMEOUT_MS", -1),
        # 0 used to mean "no limit"; `none` is the only spelling of that now.
        ("IDLE_TIMEOUT_MS", 0),
        ("THREAD_STACK_SIZE", -1),
        ("WS_SEND_HIGH_WATER", 1),
    ):
        with patch.dict(DEFAULTS, {name: bad}):
            errors = validate_settings()
        check(
            f"{name}={bad} is refused and named",
            any(name in e for e in errors),
            f"errors={errors}",
        )


# ── The live server ──────────────────────────────────────────────────────────


def test_an_unset_shed_cap_does_not_switch_shedding_off() -> None:
    """Zero means two different things on the two sides of the bridge.

    To the setting it means "use the native default of workers x 8"; to the
    native reader a PRESENT zero is an explicit "accept without bound, never
    shed". Publishing the unset default unconditionally would therefore turn
    load-shedding off on every threaded server — the cap would be gone from
    exactly the model that needs it, and the snapshot would report 0 as if
    that had been asked for.
    """
    saved = _clear_owned_env()
    try:
        with patch.dict(DEFAULTS, {"HTTP_MAX_PENDING": 0}):
            _export_native_config()
            check(
                "an unset shed cap publishes no variable at all",
                "HYPER_HTTP_MAX_PENDING" not in os.environ,
                f"env={os.environ.get('HYPER_HTTP_MAX_PENDING')!r}",
            )
        with patch.dict(DEFAULTS, {"HTTP_MAX_PENDING": 512}):
            _export_native_config()
            check(
                "a named shed cap is published",
                os.environ.get("HYPER_HTTP_MAX_PENDING") == "512",
                f"env={os.environ.get('HYPER_HTTP_MAX_PENDING')!r}",
            )
        with patch.dict(DEFAULTS, {"HTTP_MAX_PENDING": 0}):
            _export_native_config()
            check(
                "and unsetting it removes the earlier value rather than leaving it",
                "HYPER_HTTP_MAX_PENDING" not in os.environ,
                f"env={os.environ.get('HYPER_HTTP_MAX_PENDING')!r}",
            )
        with patch.dict(DEFAULTS, {"HTTP_MAX_PENDING": None}):
            _export_native_config()
            check(
                "`none` (no limit, never shed) is the native reader's explicit 0",
                os.environ.get("HYPER_HTTP_MAX_PENDING") == "0",
                f"env={os.environ.get('HYPER_HTTP_MAX_PENDING')!r}",
            )
    finally:
        _restore_env(saved)
        _export_native_config()


def _serve_and_snapshot(port: int, settings: dict[str, object]):
    """Start the native server on `port` with `settings`, read the native
    configuration back, stop it, and return the snapshot."""
    thread = None
    try:
        with patch.dict(DEFAULTS, settings):
            thread = threading.Thread(
                target=app.run,
                kwargs={"host": "127.0.0.1", "port": port},
                name=f"native-config-server-{port}",
                daemon=True,
            )
            thread.start()
            check(f"the server on {port} came up", wait_ready(port), f"port {port}")
            return read_native_config()
    finally:
        native._server_shutdown()
        if thread is not None:
            thread.join(timeout=30.0)


def test_an_unnamed_shed_cap_reaches_the_server_as_the_native_default() -> None:
    """The consequence of the two meanings of zero, measured on a live server.

    Threaded mode sheds past workers x 8 so that a connection storm gets a
    fast 503 instead of being accepted and starved. Publishing the unset
    setting's 0 would arrive as "never shed" and that protection would be gone
    from every default deployment.
    """
    settings = dict(UNDER_TEST)
    del settings["HTTP_MAX_PENDING"]
    saved = _clear_owned_env()
    try:
        cfg = _serve_and_snapshot(ALT_PORT, settings)
    finally:
        _restore_env(saved)
        _export_native_config()
    check(
        "an unnamed shed cap is the native default, not zero",
        cfg.max_pending == cfg.thread_pool_size * NATIVE_MAX_PENDING_FACTOR,
        f"max_pending={cfg.max_pending} workers={cfg.thread_pool_size}",
    )


def test_the_native_layer_holds_what_the_settings_said() -> None:
    before = read_native_config()
    check(
        "nothing is claimed before a server starts",
        not before.resolved,
        str(before),
    )

    saved = _clear_owned_env()
    thread = None
    try:
        with patch.dict(DEFAULTS, UNDER_TEST):
            thread = threading.Thread(
                target=app.run,
                kwargs={"host": "127.0.0.1", "port": PORT},
                name="native-config-server",
                daemon=True,
            )
            thread.start()
            ready = wait_ready(PORT)
            check("the configured server came up", ready, f"port {PORT}")
            cfg = read_native_config()
            check(
                "the snapshot reports a resolved configuration", cfg.resolved, str(cfg)
            )
            actual = {
                "http_server_model": cfg.http_server_model,
                "thread_pool_size": cfg.thread_pool_size,
                "thread_stack_size": cfg.thread_stack_size,
                "cpu_budget": cfg.cpu_budget,
                "max_pending": cfg.max_pending,
                "listen_backlog": cfg.listen_backlog,
                "send_timeout_ms": cfg.send_timeout_ms,
                "idle_timeout_ms": cfg.idle_timeout_ms,
                "tcp_nodelay": cfg.tcp_nodelay,
                "json_max_depth": cfg.json_max_depth,
                "ws_send_high_water": cfg.ws_send_high_water,
                "append_slash": cfg.append_slash,
                "ws_max_connections": cfg.ws_max_connections,
            }
            for knob, want in EXPECTED.items():
                check(
                    f"native {knob} is the configured {want!r}",
                    actual[knob] == want,
                    f"native holds {actual[knob]!r}",
                )
            # Reactor groups: this fixture runs the threaded model, where the
            # configured group count is deliberately not applied.
            check(
                "reactor groups are not created in the threaded model",
                cfg.reactor_count == 0,
                str(cfg.reactor_count),
            )
            disagreements = [str(c) for c in compare_native_config(cfg) if not c.agrees]
            check(
                "the doctor's settings-against-native comparison agrees on all of them",
                not disagreements,
                "; ".join(disagreements),
            )
            result = check_native_config(DoctorContext(database_url=""))[0]
            check(
                "and the doctor check passes against the running server",
                result.status is CheckStatus.PASS,
                f"{result.status} — {result.message}: {result.detail}",
            )
    finally:
        native._server_shutdown()
        if thread is not None:
            thread.join(timeout=30.0)
        _restore_env(saved)
        # Leave the process's native config describing the settings that are
        # current again, so a later reader is not looking at this fixture's.
        _export_native_config()


def test_no_idle_limit_is_none_on_both_sides_of_the_bridge() -> None:
    """`none` is the platform's one spelling of no limit, and it crosses the
    bridge as itself.

    The idle timeout used to read 0 as "no limit" — the tightest-looking bound
    removing the bound. The setting refuses 0 now, the bridge writes `none`
    (the spelling the settings loader reads from the same variable, so a child
    process inheriting it resolves the same value), and the native reader
    takes `none` as no limit and refuses 0. The snapshot reports None, so the
    doctor compares like with like.
    """
    saved = _clear_owned_env()
    try:
        with patch.dict(DEFAULTS, {"IDLE_TIMEOUT_MS": None}):
            _export_native_config()
            check(
                "`none` is exported as `none`, not as a number",
                os.environ.get("HYPER_IDLE_TIMEOUT_MS") == "none",
                f"env={os.environ.get('HYPER_IDLE_TIMEOUT_MS')!r}",
            )
        # Outside the patch DEFAULTS says 30000 again, so only the exported
        # variable can make the setting read None.
        clear_settings_cache()
        check(
            "and the exported variable reads back as None through the settings",
            get_setting("IDLE_TIMEOUT_MS") is None,
            repr(get_setting("IDLE_TIMEOUT_MS")),
        )
    finally:
        _restore_env(saved)
        clear_settings_cache()
        _export_native_config()

    settings = dict(UNDER_TEST)
    settings["IDLE_TIMEOUT_MS"] = None
    saved = _clear_owned_env()
    try:
        cfg = _serve_and_snapshot(ALT_PORT, settings)
        with patch.dict(DEFAULTS, settings):
            disagreements = [str(c) for c in compare_native_config(cfg) if not c.agrees]
    finally:
        _restore_env(saved)
        _export_native_config()
    check(
        "a server configured with no idle limit holds None",
        cfg.idle_timeout_ms is None,
        f"idle_timeout_ms={cfg.idle_timeout_ms!r}",
    )
    check(
        "and the doctor's comparison agrees",
        not disagreements,
        "; ".join(disagreements),
    )


def main() -> bool:
    print("── the enumeration ──")
    test_every_native_env_name_is_accounted_for()
    test_every_carried_knob_is_a_declared_setting()
    test_out_of_range_values_are_refused_before_the_server_starts()
    test_an_unset_shed_cap_does_not_switch_shedding_off()
    print("\n── the running server ──")
    test_the_native_layer_holds_what_the_settings_said()
    test_an_unnamed_shed_cap_reaches_the_server_as_the_native_default()
    test_no_idle_limit_is_none_on_both_sides_of_the_bridge()
    return finish()


if __name__ == "__main__":
    run_main(main)
