"""The native server's start/stop lifecycle is guarded and reportable.

Everything ``_server_run`` drives is process-global — the worker pool, the
reactor shards, the shutdown self-pipe, the shutdown flag. A second concurrent
run used to spawn a second worker pool over that one set of globals and orphan
the first pool's threads, and ``_server_new`` could rewrite the bind target and
the max body size underneath a live listener with no way to observe it. Both are
now refused.

The shutdown flag is also reset on a clean start. It was set once at shutdown
and never cleared, so a second run in the same process came up with every worker
loop and the accept loop already told to exit — the listener bound, accepted
nothing, and served nothing.

Finally, the worker pool reports what it actually built. The spawn loop is
bounded: a host that cannot give the process every thread it asked for serves on
the ones it got instead of aborting, and ``_server_pool_stats()`` is what makes
that difference visible.

Runs the native server in a background thread of THIS process (the guards are
per-process state, so a subprocess could not observe them).

# hyper-test: e2e
"""

import os
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.conf import DEFAULTS  # noqa: E402

PORT = TEST_PORTS["server_lifecycle"]
ALT_PORT = TEST_PORTS["server_lifecycle_alt"]
WILDCARD_PORT = TEST_PORTS["server_lifecycle_wildcard"]
# Deliberately not one of the native auto-sizer's possible answers, so seeing it
# in the pool stats can only mean the setting was carried across.
POOL_SIZE_UNDER_TEST = 6

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}" + (f" ({detail})" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}: {detail}")


app = HyperApp(title="server-lifecycle-fixture")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


def http_get(port: str | int, path: str, timeout: float = 3.0) -> bytes:
    req = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(req)
        out = b""
        while True:
            b = s.recv(65536)
            if not b:
                break
            out += b
    return out


def http_get_from(host: str, port: int, path: str, timeout: float = 3.0) -> bytes:
    """Same request as http_get, but reaching the server by a given address.

    The Host header carries an IPv6 literal in brackets, which is how a client
    writes it, so the request is well-formed from either family.
    """
    host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(req)
        out = b""
        while True:
            b = s.recv(65536)
            if not b:
                break
            out += b
    return out


def ipv6_loopback_available() -> bool:
    """Whether this host can carry an IPv6 loopback connection at all.

    Probed rather than assumed: where IPv6 is switched off the companion
    listener is deliberately absent and the server serves the family it does
    have, which is a different assertion from the one this gates.
    """
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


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


def start_in_thread_on(host: str, port: int) -> threading.Thread:
    t = threading.Thread(
        target=app.run,
        kwargs={"host": host, "port": port},
        name=f"native-server-{port}",
        daemon=True,
    )
    t.start()
    return t


def start_in_thread(port: int) -> threading.Thread:
    return start_in_thread_on("127.0.0.1", port)


def stop_and_join(t: threading.Thread, deadline_s: float = 30.0) -> bool:
    native._server_shutdown()
    t.join(timeout=deadline_s)
    return not t.is_alive()


def run() -> None:
    # ── Before any start: the pool reports nothing running ──────────────────
    stats = native._server_pool_stats()
    check(
        "pool stats readable before any start",
        set(stats)
        == {"requested_threads", "started_threads", "reactor_shards", "running"},
        str(stats),
    )
    check("not running before start", stats["running"] == 0, str(stats))

    # ── First start ─────────────────────────────────────────────────────────
    t1 = start_in_thread(PORT)
    check("server came up", wait_ready(PORT), f"port {PORT}")

    stats = native._server_pool_stats()
    check("pool reports running", stats["running"] == 1, str(stats))
    check(
        "pool started at least one worker",
        stats["started_threads"] >= 1,
        str(stats),
    )
    check(
        "pool never reports more workers than it asked for",
        stats["started_threads"] <= stats["requested_threads"],
        str(stats),
    )
    check(
        "every worker's requested count is honored on a healthy host",
        stats["started_threads"] == stats["requested_threads"],
        str(stats),
    )
    # THREAD_POOL_SIZE is set as a SETTING (see main), never as HYPER_* directly —
    # this is the assertion that fails without the settings→native bridge, which
    # is how the setting came to be documented, validated, and inert.
    check(
        "THREAD_POOL_SIZE set via settings reached the native pool",
        stats["requested_threads"] == POOL_SIZE_UNDER_TEST,
        f"{stats} (wanted {POOL_SIZE_UNDER_TEST})",
    )
    check(
        "reactor shards are sized from the workers that started",
        1 <= stats["reactor_shards"] <= max(stats["started_threads"], 1),
        str(stats),
    )

    # ── Both IP families reach a default-configured server ──────────────────
    # The configured host here is the IPv4 loopback, which is also the default.
    # A client that reaches for ::1 — what resolving "localhost" hands back
    # first on a dual-stacked machine, and what http://[::1]:PORT/ asks for
    # outright — must find the same server, not a closed port.
    if ipv6_loopback_available():
        try:
            body = http_get_from("::1", PORT, "/ping")
        except OSError as exc:
            body = f"connection failed: {exc}".encode()
        check(
            "an IPv6 client reaches a server configured on the IPv4 loopback",
            b"pong" in body,
            repr(body[:160]),
        )
        check(
            "and the IPv4 client it was configured for still reaches it",
            b"pong" in http_get_from("127.0.0.1", PORT, "/ping"),
        )
    else:
        # No IPv6 on this host: the companion listener is absent by design and
        # the server must still be serving the family it does have.
        check(
            "without IPv6 the server still serves its configured family",
            b"pong" in http_get_from("127.0.0.1", PORT, "/ping"),
            "host has no IPv6 loopback",
        )

    # ── Re-entry is refused, and does NOT disturb the running server ────────
    try:
        native._server_run()
        check("second _server_run refused", False, "no exception raised")
    except RuntimeError as exc:
        check("second _server_run refused", "already running" in str(exc), str(exc))

    try:
        native._server_new("127.0.0.1", ALT_PORT)
        check("_server_new refused while running", False, "no exception raised")
    except RuntimeError as exc:
        check(
            "_server_new refused while running",
            "already running" in str(exc),
            str(exc),
        )

    check(
        "server still serving after refused re-entry",
        b"pong" in http_get(PORT, "/ping"),
    )
    check(
        "refused re-entry did not rebind the listener",
        native._server_pool_stats()["running"] == 1,
    )

    # ── Clean shutdown ──────────────────────────────────────────────────────
    check("first server stopped cleanly", stop_and_join(t1))
    check(
        "pool reports not running after shutdown",
        native._server_pool_stats()["running"] == 0,
        str(native._server_pool_stats()),
    )

    # ── Restart in the same process (the shutdown flag must have been reset) ─
    t2 = start_in_thread(ALT_PORT)
    check("server restarted on a new port", wait_ready(ALT_PORT), f"port {ALT_PORT}")
    check("restarted server serves requests", b"pong" in http_get(ALT_PORT, "/ping"))

    stats = native._server_pool_stats()
    check("restarted pool started workers", stats["started_threads"] >= 1, str(stats))
    check("restarted pool reports running", stats["running"] == 1, str(stats))

    check("restarted server stopped cleanly", stop_and_join(t2))

    # ── The wildcard host reaches both families too ─────────────────────────
    # 0.0.0.0 is the other host that names a place rather than an address, and
    # its counterpart is the IPv6 wildcard. The two listeners must coexist on
    # one port rather than the second colliding with the first.
    t3 = start_in_thread_on("0.0.0.0", WILDCARD_PORT)
    check(
        "server bound to the IPv4 wildcard came up",
        wait_ready(WILDCARD_PORT),
        f"port {WILDCARD_PORT}",
    )
    check(
        "IPv4 reaches the wildcard-bound server",
        b"pong" in http_get_from("127.0.0.1", WILDCARD_PORT, "/ping"),
    )
    if ipv6_loopback_available():
        try:
            body = http_get_from("::1", WILDCARD_PORT, "/ping")
        except OSError as exc:
            body = f"connection failed: {exc}".encode()
        check(
            "IPv6 reaches the wildcard-bound server",
            b"pong" in body,
            repr(body[:160]),
        )
    check("wildcard-bound server stopped cleanly", stop_and_join(t3))


def main() -> int:
    print("=" * 70)
    print("Native server lifecycle (re-entry guard, restart, pool reporting)")
    print("=" * 70)
    # Configure the pool through the SETTING, never through HYPER_THREAD_POOL_SIZE
    # directly: whether the native pool ends up this size is exactly what proves
    # the settings→native bridge carries it. Deliberately small — this test starts
    # the server twice and cares about the guards, not throughput.
    os.environ.pop("HYPER_THREAD_POOL_SIZE", None)
    try:
        with patch.dict(DEFAULTS, {"THREAD_POOL_SIZE": POOL_SIZE_UNDER_TEST}):
            run()
    finally:
        os.environ.pop("HYPER_THREAD_POOL_SIZE", None)
    print(f"\nResults: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
