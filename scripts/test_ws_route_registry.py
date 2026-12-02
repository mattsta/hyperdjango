"""WebSocket route registry: reference safety under concurrent re-registration.

# hyper-test: e2e

The registry is process-global and mutable at runtime — hot reload re-runs the
`@app.websocket` decorators, which replaces a live route's handler while
accepting workers may be mid-handshake on it. Two properties must hold:

  - **Reference safety.** A replaced handler's last reference must never be
    dropped while a worker is about to call it, and replacing a route must not
    leak references to the handler that stays.
  - **Transactional replacement.** A registration either fully installs the new
    route or leaves the previous one exactly as it was — never a half-written
    slot, never a silently-dropped route.

The live section drives the real race: the fixture app runs eight background
threads re-registering `/ws/churn` with a brand-new wrapper closure on every
iteration while this process opens, echoes over, and closes connections to that
same path. A borrowed-reference use-after-free shows up here as a crashed
server, not a failed assertion, so "the server is still answering and still
echoing at the end" IS the assertion.
"""

import base64
import gc
import os
import socket
import sys
import threading
import time

from e2e_helper import TEST_PORTS, AppRunner
from hyperdjango._hyperdjango_native import _server_add_ws_route

HOST = "127.0.0.1"
PORT = TEST_PORTS["ws_route_registry"]

THREADS = 8
ITERATIONS = 1000

PASS = 0
FAIL = 0


def ok(name, condition):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")
    return condition


def _handler_a(*args):
    return None


def _handler_b(*args):
    return None


def _guard(path, query_string, headers):
    return 0


# ── Registry-level tests (no server needed — the registry is process-global) ──


def test_replacement_is_refcount_stable() -> None:
    """Re-registering the same handler must not accumulate references."""
    _server_add_ws_route("/ws/refcount", _handler_a)
    gc.collect()
    before = sys.getrefcount(_handler_a)
    for _ in range(10_000):
        _server_add_ws_route("/ws/refcount", _handler_a)
    gc.collect()
    after = sys.getrefcount(_handler_a)
    ok(
        f"10k re-registrations of one handler leak nothing ({before} → {after})",
        after == before,
    )


def test_replaced_handler_is_released() -> None:
    """Replacing a route drops exactly one reference to the outgoing handler."""
    _server_add_ws_route("/ws/swap", _handler_a)
    gc.collect()
    a_held = sys.getrefcount(_handler_a)
    _server_add_ws_route("/ws/swap", _handler_b)
    gc.collect()
    a_free = sys.getrefcount(_handler_a)
    ok(
        f"replaced handler loses its registry reference ({a_held} → {a_free})",
        a_free == a_held - 1,
    )
    # Put A back so the path is left in a known state for the next test.
    _server_add_ws_route("/ws/swap", _handler_a)


def test_guard_reference_follows_the_route() -> None:
    """A guard is retained while registered and released when replaced."""
    _server_add_ws_route("/ws/guarded", _handler_a, None)
    gc.collect()
    unguarded = sys.getrefcount(_guard)
    _server_add_ws_route("/ws/guarded", _handler_a, _guard)
    gc.collect()
    guarded = sys.getrefcount(_guard)
    ok("registering a guard retains it", guarded == unguarded + 1)
    _server_add_ws_route("/ws/guarded", _handler_a, None)
    gc.collect()
    ok("replacing the route releases the guard", sys.getrefcount(_guard) == unguarded)


def test_explicit_none_guard_is_accepted() -> None:
    """An explicit None guard means 'no guard', not 'a non-callable guard'."""
    try:
        _server_add_ws_route("/ws/none-guard", _handler_a, None)
        ok("guard=None registers cleanly", True)
    except (ValueError, RuntimeError) as exc:
        ok(f"guard=None registers cleanly (raised {exc!r})", False)


def test_non_callable_is_rejected() -> None:
    """A non-callable handler or guard is refused at registration time."""
    try:
        _server_add_ws_route("/ws/bad-handler", 42)
        ok("non-callable handler rejected", False)
    except ValueError:
        ok("non-callable handler rejected", True)
    try:
        _server_add_ws_route("/ws/bad-guard", _handler_a, "nope")
        ok("non-callable guard rejected", False)
    except ValueError:
        ok("non-callable guard rejected", True)


def test_parameterized_replacement_is_refcount_stable() -> None:
    """Re-registering a PARAMETERIZED pattern must not accumulate anything.

    A pattern is published into the radix trie the first time it is seen, and
    only its Python references change afterwards — so a hot reload re-running
    the decorators must neither grow the trie nor take a reference it never
    gives back.
    """
    _server_add_ws_route("/ws/param/{room}/{rid:int}", _handler_a)
    gc.collect()
    before = sys.getrefcount(_handler_a)
    for _ in range(10_000):
        _server_add_ws_route("/ws/param/{room}/{rid:int}", _handler_a)
    gc.collect()
    after = sys.getrefcount(_handler_a)
    ok(
        f"10k re-registrations of one pattern leak nothing ({before} → {after})",
        after == before,
    )


def test_malformed_pattern_is_refused_by_name() -> None:
    """A pattern the trie cannot represent names the typo and changes nothing."""
    _server_add_ws_route("/ws/intact/{room}", _handler_a)
    gc.collect()
    held = sys.getrefcount(_handler_a)

    for pattern, fragment in (
        ("/ws/bad/{room", "unclosed"),
        ("/ws/bad/{}", "empty parameter name"),
        ("/ws/bad/*", "wildcard needs a name"),
        ("ws/bad", "must start with"),
    ):
        try:
            _server_add_ws_route(pattern, _handler_a)
            ok(f"{pattern!r} refused", False)
        except ValueError as exc:
            ok(f"{pattern!r} refused naming the typo", fragment in str(exc))

    gc.collect()
    ok(
        "a refused pattern takes no handler reference",
        sys.getrefcount(_handler_a) == held,
    )


def test_concurrent_parameterized_registration() -> None:
    """8 threads x 1000 registrations of contended PARAMETERIZED patterns.

    The first registration of each pattern publishes it into the trie while
    seven other threads are replacing the same slots — the window where a
    non-transactional insert would leave a trie entry with no handler behind it
    (or a handler the trie can no longer reach).
    """
    patterns = [f"/ws/prace{i}/{{room}}/{{rid:int}}" for i in range(4)]
    errors: list[BaseException] = []
    barrier = threading.Barrier(THREADS)

    def worker(_worker_id: int) -> None:
        barrier.wait()
        try:
            for i in range(ITERATIONS):
                _server_add_ws_route(patterns[i % len(patterns)], _handler_b, _guard)
        except BaseException as exc:
            errors.append(exc)

    gc.collect()
    before = sys.getrefcount(_handler_b)
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    gc.collect()
    after = sys.getrefcount(_handler_b)

    ok(
        f"{THREADS}x{ITERATIONS} concurrent parameterized registrations raised nothing",
        not errors,
    )
    ok(
        f"one reference per distinct pattern remains ({before} → {after})",
        after == before + len(patterns),
    )


def test_concurrent_registration() -> None:
    """8 threads x 1000 registrations across shared paths: no crash, no leak."""
    paths = [f"/ws/race{i}" for i in range(4)]
    errors: list[BaseException] = []
    barrier = threading.Barrier(THREADS)

    def worker(worker_id: int) -> None:
        barrier.wait()
        try:
            for i in range(ITERATIONS):
                # Every thread targets every path, so each slot is contended and
                # each iteration replaces some other thread's handler.
                _server_add_ws_route(paths[i % len(paths)], _handler_a, _guard)
        except BaseException as exc:
            errors.append(exc)

    gc.collect()
    before = sys.getrefcount(_handler_a)
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    gc.collect()
    after = sys.getrefcount(_handler_a)

    ok(f"{THREADS}x{ITERATIONS} concurrent registrations raised nothing", not errors)
    # One reference per distinct path remains held by the registry; nothing more.
    ok(
        f"concurrent replacement is reference-exact ({before} → {after})",
        after == before + len(paths),
    )


# ── Live test: re-registration racing real handshakes ───────────────────────


def _frame(opcode: int, payload: bytes) -> bytes:
    b = bytearray([0x80 | opcode])
    k = os.urandom(4)
    b.append(0x80 | len(payload))
    b += k
    b += bytes(ch ^ k[i % 4] for i, ch in enumerate(payload))
    return bytes(b)


def _echo_once(path: str, payload: bytes) -> bool:
    """One full connect → handshake → echo → close cycle."""
    key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(5)
    try:
        s.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                return False
            resp += chunk
        if b"101" not in resp:
            return False
        s.sendall(_frame(0x1, payload))
        data = s.recv(4096)
        return payload in data
    except TimeoutError, ConnectionResetError, OSError:
        return False
    finally:
        s.close()


def test_handshakes_survive_route_churn(runner: AppRunner) -> None:
    """Open connections against a path being re-registered continuously."""
    echoed = 0
    attempts = 120
    for i in range(attempts):
        if _echo_once("/ws/churn", f"churn-{i}".encode()):
            echoed += 1
    ok(f"{echoed}/{attempts} handshakes echoed during route churn", echoed == attempts)

    # The server must still be alive and answering plain HTTP afterwards — a
    # use-after-free in the registry kills the process, not just one connection.
    s = socket.create_connection((HOST, PORT), timeout=5)
    s.settimeout(5)
    try:
        s.sendall(f"GET /health HTTP/1.1\r\nHost: {HOST}\r\n\r\n".encode())
        health = s.recv(4096)
    finally:
        s.close()
    ok("server still serving HTTP after churn", health.startswith(b"HTTP/1.1 200"))
    ok(
        "server process still alive",
        runner._proc is not None and runner._proc.poll() is None,
    )


def main() -> int:
    print("=" * 60)
    print("WebSocket route registry — reference safety")
    print("=" * 60)
    test_replacement_is_refcount_stable()
    test_replaced_handler_is_released()
    test_guard_reference_follows_the_route()
    test_explicit_none_guard_is_accepted()
    test_non_callable_is_rejected()
    test_parameterized_replacement_is_refcount_stable()
    test_malformed_pattern_is_refused_by_name()
    test_concurrent_registration()
    test_concurrent_parameterized_registration()

    print("-" * 60)
    print("Live: handshakes racing continuous re-registration")
    print("-" * 60)
    runner = AppRunner(
        "scripts._ws_gate_fixture:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
        env={"WS_GATE_REREGISTER": "1"},
    )
    runner.start()
    try:
        # Let the churn threads get going before the handshakes start, so the
        # replacements genuinely overlap the accepts.
        time.sleep(0.2)
        test_handshakes_survive_route_churn(runner)
    finally:
        runner.stop()

    print(f"\nResults: {PASS}/{PASS + FAIL} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
