"""Re-registering a route under load never pulls memory out from under a request.

Dispatch resolves a route without taking a lock and then keeps what it resolved
for the rest of the request: the handler key the trie handed back, the entry box,
the incref'd Python callable, and every string the entry's parameter metadata
points into. Replacing that route released all of it the moment the map value was
overwritten — while a worker thread that had resolved it microseconds earlier was
still calling the handler. The window is small and the failure is a use-after-free
on a Python object, so it shows up as a crash or as nonsense, not as a clean error.

The registry now retires displaced memory instead of freeing it: it is held until
every request that could still be pointing at it has finished, and only then given
back. That has to be true without also leaking, so both halves are asserted here:

* eight threads dispatching the same route in a loop, while another thread
  re-registers it thousands of times, all complete — every response is one of the
  handlers that was actually installed, none is a 404, a 500 or a truncated read;
* the displaced handlers are genuinely released. Every wrapped handler is tracked
  by a weak reference; once traffic stops and one more registration drives
  reclamation, all of them are gone except the one still installed;
* the registry itself does not grow — one path re-registered N times is one route,
  and nothing is left pending on the retire list.

Runs the native server in a background thread of THIS process: the registration
entry points mutate process-global state, so a subprocess could not observe it.

# hyper-test: e2e
"""

from __future__ import annotations

import gc
import socket
import sys
import threading
import time
import weakref
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402

PORT = TEST_PORTS["route_registry_stress"]
HOT_PATH = "/hot"

DISPATCH_THREADS = 8
REQUESTS_PER_THREAD = 1400  # 11 200 dispatches total
REREGISTRATIONS = 2500
# Paced so the storm covers the whole traffic run instead of finishing in a burst.
REREGISTRATION_INTERVAL_S = 0.0004

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}" + (f" ({detail})" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}: {detail}")


app = HyperApp(title="route-registry-stress-fixture")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


@app.get(HOT_PATH)
async def hot(request):
    return Response.text("hot-0")


def http_get(path: str, timeout: float = 10.0) -> tuple[int, str]:
    req = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", PORT), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(req)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
    head, _, body = out.partition(b"\r\n\r\n")
    first = head.split(b"\r\n", 1)[0].split(b" ")
    status = int(first[1]) if len(first) > 1 else 0
    return status, body.decode("utf-8", "replace")


def wait_ready(deadline_s: float = 20.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            if http_get("/ping", timeout=1.0)[1] == "pong":
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


class KeepAliveClient:
    """One connection, many requests.

    A fresh connection per request would churn ~8 000 TCP handshakes a second
    from this one process, and an overflowing accept queue then shows up as a
    client timeout that has nothing to do with the route table. Keep-alive keeps
    the measurement on the dispatch path, and exercises the path where a matched
    handler key is reused across pipelined requests on the same worker.
    """

    __slots__ = ("_sock", "_buf")

    def __init__(self, timeout: float = 10.0) -> None:
        self._sock = socket.create_connection(("127.0.0.1", PORT), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = b""

    def close(self) -> None:
        self._sock.close()

    def _fill(self) -> None:
        chunk = self._sock.recv(65536)
        if not chunk:
            raise OSError("server closed the connection")
        self._buf += chunk

    def get(self, path: str) -> tuple[int, str]:
        self._sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n\r\n".encode()
        )
        while b"\r\n\r\n" not in self._buf:
            self._fill()
        head, _, rest = self._buf.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(rest) < length:
            self._buf = rest
            self._fill()
            rest = self._buf
        body = rest[:length]
        self._buf = rest[length:]
        first = head.split(b"\r\n", 1)[0].split(b" ")
        status = int(first[1]) if len(first) > 1 else 0
        return status, body.decode("utf-8", "replace")


def make_wrapped(body: str):
    """A handler wrapped exactly the way the app wraps its own."""

    async def handler(request):
        return Response.text(body)

    return HyperApp._wrap_handler_for_zig(handler, app=app)


def run() -> None:
    server_thread = threading.Thread(
        target=app.run,
        kwargs={"host": "127.0.0.1", "port": PORT},
        name="route-registry-stress-server",
        daemon=True,
    )
    server_thread.start()
    check("server came up", wait_ready(), f"port {PORT}")

    routes_before = native._server_route_registry_stats()["routes"]

    # Every body a dispatch is allowed to see. Anything else means the request
    # read an entry that was being replaced underneath it.
    valid_bodies = {"hot-0"} | {f"hot-{i + 1}" for i in range(REREGISTRATIONS)}

    tally = {"ok": 0, "bad_status": 0, "bad_body": 0, "error": 0}
    bad_samples: list[str] = []
    tally_lock = threading.Lock()
    registrations_done = threading.Event()

    def dispatcher() -> None:
        local = {"ok": 0, "bad_status": 0, "bad_body": 0, "error": 0}
        local_samples: list[str] = []
        sent = 0
        client = KeepAliveClient()
        # Keep going until the quota is met AND the re-registration storm is
        # over, so the whole storm happens under live traffic.
        while sent < REQUESTS_PER_THREAD or not registrations_done.is_set():
            sent += 1
            try:
                status, body = client.get(HOT_PATH)
            except OSError as exc:
                local["error"] += 1
                if len(local_samples) < 3:
                    local_samples.append(f"socket: {exc}")
                client = KeepAliveClient()
                continue
            if status != 200:
                local["bad_status"] += 1
                if len(local_samples) < 3:
                    local_samples.append(f"status {status} body {body!r}")
            elif body not in valid_bodies:
                local["bad_body"] += 1
                if len(local_samples) < 3:
                    local_samples.append(f"body {body!r}")
            else:
                local["ok"] += 1
        client.close()
        with tally_lock:
            for k, v in local.items():
                tally[k] += v
            bad_samples.extend(local_samples[: max(0, 6 - len(bad_samples))])

    threads = [
        threading.Thread(target=dispatcher, name=f"dispatch-{i}", daemon=True)
        for i in range(DISPATCH_THREADS)
    ]
    for t in threads:
        t.start()

    # Let traffic actually be in flight before the first replacement lands.
    time.sleep(0.3)

    # Paced so the replacements are spread across the whole traffic run rather
    # than finishing in a burst before most requests are even sent.
    tracked: list[weakref.ReferenceType] = []
    started = time.monotonic()
    for i in range(REREGISTRATIONS):
        wrapped = make_wrapped(f"hot-{i + 1}")
        tracked.append(weakref.ref(wrapped))
        native._server_add_route("GET", HOT_PATH, wrapped)
        del wrapped
        time.sleep(REREGISTRATION_INTERVAL_S)
    storm_seconds = time.monotonic() - started
    registrations_done.set()

    for t in threads:
        t.join(timeout=120.0)
    alive = [t.name for t in threads if t.is_alive()]
    check("every dispatch thread finished", not alive, ", ".join(alive))
    check(
        "the replacements really were spread across live traffic",
        storm_seconds >= 0.5,
        f"storm lasted {storm_seconds:.2f}s",
    )

    total = sum(tally.values())
    check(
        f"{DISPATCH_THREADS} threads dispatched through {REREGISTRATIONS} replacements",
        total >= DISPATCH_THREADS * REQUESTS_PER_THREAD,
        f"{total} requests in {storm_seconds:.1f}s of replacement",
    )
    check(
        "no request saw a torn or missing route entry",
        tally["bad_status"] == 0 and tally["bad_body"] == 0 and tally["error"] == 0,
        f"{tally} {bad_samples}",
    )

    # ── The registry did not grow ───────────────────────────────────────────
    stats = native._server_route_registry_stats()
    check(
        "one path re-registered N times is still one route",
        stats["routes"] == routes_before,
        f"{stats['routes']} vs {routes_before}",
    )

    # ── Nothing was stranded ────────────────────────────────────────────────
    # Traffic has stopped, so every borrow has ended. One more registration
    # drives reclamation to completion.
    native._server_add_route("GET", "/settle", make_wrapped("settle"))
    native._server_add_route("GET", "/settle", make_wrapped("settle"))
    stats = native._server_route_registry_stats()
    check(
        "nothing is left waiting on the retire list once traffic stops",
        stats["pending_retired"] == 0,
        str(stats),
    )

    gc.collect()
    # The last one registered is the one still installed, so it is expected to
    # be alive; every handler it displaced must be gone.
    live_displaced = sum(1 for ref in tracked[:-1] if ref() is not None)
    check(
        "every displaced handler was released, not leaked",
        live_displaced == 0,
        f"{live_displaced}/{len(tracked) - 1} still referenced",
    )
    check(
        "the handler still installed is still alive",
        tracked[-1]() is not None,
    )

    # The route still works, and serves the LAST handler registered.
    status, body = http_get(HOT_PATH)
    check(
        "the surviving route serves the last handler registered",
        status == 200 and body == f"hot-{REREGISTRATIONS}",
        f"{status} {body!r}",
    )

    native._server_shutdown()
    server_thread.join(timeout=30.0)
    check("server shut down cleanly", not server_thread.is_alive())


def main() -> int:
    print("=" * 70)
    print("Route re-registration under concurrent dispatch")
    print("=" * 70)
    run()
    print(f"\n{'=' * 70}")
    print(f"Results: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
