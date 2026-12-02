"""Registering a route on a live server keeps every other route serving.

The native dispatch path does not resolve a route by probing hash maps. At start
the per-kind registration maps are folded into ONE dispatch map whose values are
pointers into those maps, and the ADDRESS of each dispatch-map entry is stamped
into the radix-trie node that matches it. Both layers of pointer were only ever
correct because nothing was expected to register a route after that fold.

Anything that does register later — a module reloaded in-process re-running its
route decorators, a test driving the registration entry points directly — breaks
both layers at once. One more key rehashes the handler map and relocates every
entry in it, so every dispatch-map pointer refers to moved-from storage; one more
key rehashes the dispatch map itself, so every address stamped into the trie is
stale. The newly registered route was not reachable either: its trie node was
stamped with nothing, and the fallback probe looked in a map that had never heard
of it.

What this file proves, against a server that is actually serving traffic:

* a route registered after the server is up is reachable, and answers with ITS
  handler, not a neighbour's;
* every route registered before it still answers with exactly the body it
  answered with before — across enough new registrations to rehash the handler
  map several times over;
* re-registering an existing path replaces the handler rather than shadowing it;
* requests in flight while registrations are happening all complete, with the
  right body — the registration path takes the route table exclusively rather
  than rewriting it under a live reader.

Runs the native server in a background thread of THIS process: the registration
entry points mutate process-global state, so a subprocess could not observe it.

# hyper-test: e2e
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402

PORT = TEST_PORTS["route_registry_live"]

# The handler map starts with a handful of routes; adding this many more walks it
# through several growth steps, which is the event that relocates every value.
LATE_PYTHON_ROUTES = 300
LATE_STATIC_ROUTES = 64
BASE_ROUTES = 12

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


app = HyperApp(title="route-registry-fixture")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


def _make_base(index: int):
    async def handler(request):
        return Response.text(f"base-{index}")

    return handler


for _i in range(BASE_ROUTES):
    app.get(f"/base/{_i}")(_make_base(_i))


def http_get(path: str, timeout: float = 5.0) -> tuple[int, str]:
    """One request, one connection. Returns (status, body)."""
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


def _make_late(name: str):
    async def handler(request):
        return Response.text(name)

    return handler


def register_late_python(path: str, body: str) -> None:
    """Register a Python route the way the app itself does, but after start."""
    wrapped = HyperApp._wrap_handler_for_zig(_make_late(body), app=app)
    native._server_add_route("GET", path, wrapped)


def all_base_routes_intact() -> tuple[bool, str]:
    for i in range(BASE_ROUTES):
        status, body = http_get(f"/base/{i}")
        if status != 200 or body != f"base-{i}":
            return False, f"/base/{i} -> {status} {body!r}"
    return True, ""


def run() -> None:
    server_thread = threading.Thread(
        target=app.run,
        kwargs={"host": "127.0.0.1", "port": PORT},
        name="route-registry-server",
        daemon=True,
    )
    server_thread.start()
    check("server came up", wait_ready(), f"port {PORT}")

    ok, detail = all_base_routes_intact()
    check("every pre-registered route answers before any late registration", ok, detail)

    # ── Late Python routes: enough to rehash the handler map repeatedly ──────
    for i in range(LATE_PYTHON_ROUTES):
        register_late_python(f"/late/{i}", f"late-{i}")

    ok, detail = all_base_routes_intact()
    check(
        f"pre-existing routes survive {LATE_PYTHON_ROUTES} new registrations",
        ok,
        detail,
    )

    bad = []
    for i in (
        0,
        1,
        LATE_PYTHON_ROUTES // 2,
        LATE_PYTHON_ROUTES - 2,
        LATE_PYTHON_ROUTES - 1,
    ):
        status, body = http_get(f"/late/{i}")
        if status != 200 or body != f"late-{i}":
            bad.append(f"/late/{i} -> {status} {body!r}")
    check("a route registered after start is reachable", not bad, "; ".join(bad))

    # Every late route, not just a sample — a stale trie stamp would serve some
    # OTHER route's entry, which only a full sweep catches.
    mismatched = 0
    for i in range(LATE_PYTHON_ROUTES):
        status, body = http_get(f"/late/{i}")
        if status != 200 or body != f"late-{i}":
            mismatched += 1
    check(
        "every late route resolves to its own handler",
        mismatched == 0,
        f"{mismatched}/{LATE_PYTHON_ROUTES} wrong",
    )

    # ── Late static routes: a different kind-map, same rehash exposure ───────
    for i in range(LATE_STATIC_ROUTES):
        native._server_add_static_route(
            "GET", f"/late-static/{i}", 200, "text/plain", f"static-{i}"
        )

    bad = []
    for i in range(LATE_STATIC_ROUTES):
        status, body = http_get(f"/late-static/{i}")
        if status != 200 or body != f"static-{i}":
            bad.append(f"/late-static/{i} -> {status} {body!r}")
    check("late static routes serve their own bytes", not bad, "; ".join(bad)[:200])

    ok, detail = all_base_routes_intact()
    check("pre-existing routes survive the static registrations too", ok, detail)

    status, body = http_get(f"/late/{LATE_PYTHON_ROUTES - 1}")
    check(
        "python routes still resolve after a different kind-map grew",
        status == 200 and body == f"late-{LATE_PYTHON_ROUTES - 1}",
        f"{status} {body!r}",
    )

    # ── Replacement: re-registering a live path swaps the handler ────────────
    register_late_python("/base/0", "base-0-replaced")
    status, body = http_get("/base/0")
    check(
        "re-registering a live route replaces its handler",
        status == 200 and body == "base-0-replaced",
        f"{status} {body!r}",
    )
    status, body = http_get("/base/1")
    check(
        "replacing one route leaves its neighbours alone",
        status == 200 and body == "base-1",
        f"{status} {body!r}",
    )
    # Put it back so the traffic check below has one stable expectation.
    register_late_python("/base/0", "base-0")

    # ── Registration under live traffic ──────────────────────────────────────
    # A reader mid-dispatch while the trie is being rewritten is the case the
    # exclusive window exists for. Every request must complete, with its own
    # body — no 404, no 500, no other route's answer.
    results: dict[str, int] = {"ok": 0, "bad": 0}
    stop = threading.Event()
    lock = threading.Lock()

    def hammer(index: int) -> None:
        local_ok = 0
        local_bad = 0
        while not stop.is_set():
            try:
                status, body = http_get(f"/base/{index}")
            except OSError:
                local_bad += 1
                continue
            if status == 200 and body == f"base-{index}":
                local_ok += 1
            else:
                local_bad += 1
        with lock:
            results["ok"] += local_ok
            results["bad"] += local_bad

    hammers = [
        threading.Thread(target=hammer, args=(i,), name=f"hammer-{i}", daemon=True)
        for i in range(4)
    ]
    for t in hammers:
        t.start()
    time.sleep(0.2)
    for i in range(200):
        register_late_python(f"/concurrent/{i}", f"concurrent-{i}")
    time.sleep(0.2)
    stop.set()
    for t in hammers:
        t.join(timeout=10.0)

    check(
        "traffic kept flowing while routes were being registered",
        results["ok"] > 0 and results["bad"] == 0,
        f"{results['ok']} ok / {results['bad']} bad",
    )

    bad = []
    for i in (0, 100, 199):
        status, body = http_get(f"/concurrent/{i}")
        if status != 200 or body != f"concurrent-{i}":
            bad.append(f"/concurrent/{i} -> {status} {body!r}")
    check("routes registered under load are reachable", not bad, "; ".join(bad))

    ok, detail = all_base_routes_intact()
    check("pre-existing routes survive registration under load", ok, detail)

    native._server_shutdown()
    server_thread.join(timeout=30.0)
    check("server shut down cleanly", not server_thread.is_alive())


def main() -> int:
    print("=" * 70)
    print("Route registration against a live server")
    print("=" * 70)
    run()
    print(f"\n{'=' * 70}")
    print(f"Results: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
