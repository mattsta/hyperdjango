"""The reader-slot pool wraps, recycles, and still frees what it retired.

# hyper-test: e2e
# hyper-test-concurrency: exclusive
# hyper-test-max-rss-mb: 2048

Run: uv run hyper-test route_epoch_slot_recycling
     uv run hyper-test route_epoch_slot_recycling --build=debug

What was wrong
--------------
``route_epoch`` gives each dispatching thread a reader slot, and a retired
route-table allocation is freed only once every slot that had a borrower when
it was retired has been observed EMPTY again. The slot pool holds 512 entries,
a thread takes one on its first dispatch and keeps it for life, and the cursor
that handed them out only ever counted up: ``slot_pool[cursor % 512]``,
whatever was happening on that slot.

There is no thread-exit hook here and none is wanted — the platform's workers
live for the serve — so the cursor counts thread LIFETIMES, not live threads.
Past 512 of them it wraps, and the next thread was handed slot 0 even when slot
0 belonged to a worker in the middle of a request. Two threads whose borrows
overlap make a slot that may never be observed empty, and a retirement taken
while it was busy then waits not for the request it was conservative about but
for the TRAFFIC to stop. The module's own account of the bound — "the longest
live request" — stopped being true exactly there.

Assignment now wraps and RECYCLES: past the end of the pool it takes the first
slot that reads quiet at the moment of the hand-over, and shares the wrapped
index only when every slot in the pool has a live borrower — which is not an
accident but the one case where sharing is unavoidable, since more than 512
threads dispatching at once cannot have 512 slots to themselves. The lock-free
read on the dispatch path is untouched: this runs once per thread, before its
first request.

What this proves, and what it does not
--------------------------------------
This file drives the pool past its wrap for real: the server is started with
more worker threads than the pool has slots and a burst of concurrent slow
requests wakes every one of them, so the recycling path is what assigns the
last of them. "Every one" is a condition, not slack: the burst is released
when the server's per-shard stats (``_server_reactor_shard_stats``) say every
worker of every reactor shard has taken a request. That used to depend on
luck — a connection's requests ran only on the workers of shard ``fd % 17``,
so a burst whose descriptors fell unevenly left workers idle beside queued
requests (502 of 560 reached in 60 s, once) — and no longer does: a shard
with more held requests than workers hands the rest to a sibling with idle
ones (``scripts/test_reactor_shard_placement.py`` forces every descriptor onto
one shard to prove it). It asserts what an end-to-end run can assert:

* **The pool wrapped and recycled.** ``reader_slots_claimed`` passes the pool
  size and ``reader_slot_recycles`` is above zero, read from the registry
  stats rather than assumed. Without that the rest would be testing the
  never-wrapped path.
* **Sharing is only what saturation forces.** ``reader_slot_busy_shares``
  counts the claims that were handed a slot with a live borrower — computed
  AFTER the slot is chosen and independently of the rule that chose it, so it
  stays meaningful whatever the rule is. Here every share is accounted for by
  the excess of dispatching threads over slots, and the count never passes it.
* **Every response is a handler that was really installed** while routes are
  replaced four hundred times under live traffic on a pool whose slots are now
  recycled and partly shared. A freed route read by a dispatch in flight is a
  use-after-free on a Python object, which shows up as nonsense or as a crash.
* **Nothing is stranded.** Once traffic stops, one more registration drives
  reclamation and ``pending_retired`` settles to zero — on a wrapped pool,
  which is the state the old rule could leave waiting on traffic.

What it does NOT prove is the choice itself: that the slot handed over is the
quiet one rather than the wrapped index. Reaching that from here would need
more than 512 dispatching threads to exist while fewer than 512 of them are
dispatching, and within one process every route (restarting the server, waves
of connections) ends in the same place — a wrap can only happen while the pool
is saturated, and then every slot is busy and sharing is right. That half is
asserted in ``zig/src/reader_epoch.zig``'s own tests, which drive the cursor
and the census directly: "a recycled slot is one that reads quiet, not whatever
the cursor landed on", "a retirement taken while a slot is busy is not held by
the NEXT thread too", and "with every slot busy a claim shares one rather than
inventing a slot". Replacing the scan in ``claimSlot`` with ``&slot_pool[base]``
fails the first two by name, and fails this file's source check with them.

Measured peak RSS: 827 MB (one interpreter, one native server of 560 workers,
580 sockets held open at once). Observed on this machine: 535 claims, 23 of
them recycled, all 23 under a saturated pool.
"""

from __future__ import annotations

import socket
import threading
import time
import weakref
from pathlib import Path

from e2e_helper import TEST_PORTS

from hyperdjango import HyperApp, Response
from hyperdjango import _hyperdjango_native as native
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, override_setting, run_main

PORT = TEST_PORTS["route_epoch_slot_recycling"]
HOT_PATH = "/hot"

#: The reader-slot pool size the route table's epoch is configured with in
#: ``zig/src/reader_epoch.zig``. Named here because the run has to make more
#: claims than this or the recycling path never runs.
MAX_SLOTS = 512

#: Worker threads. Above MAX_SLOTS so the cursor wraps inside one server run.
WORKERS = 560

#: Concurrent connections in the wrap burst. Above the worker count so every
#: worker is woken and claims a slot.
BURST_CONNECTIONS = 580

#: A burst request holds its worker until every worker has taken one — so more
#: threads have claimed a slot than the pool holds — so the burst is concurrent
#: by condition, not by a guess at how long opening the sockets takes. A fixed
#: hold let the first workers finish and take queued connections on a slow
#: host, and the run then never wrapped (510 claims on a 512-slot pool).
_burst_release = threading.Event()

#: Upper bound on that hold, so a pool that cannot wrap fails the claims check
#: by name rather than hanging the file.
BURST_RELEASE_DEADLINE_S = 60.0

DISPATCH_THREADS = 8
REQUESTS_PER_THREAD = 250
REREGISTRATIONS = 400
REREGISTRATION_INTERVAL_S = 0.002

app = HyperApp(title="route-epoch-slot-recycling-fixture")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


@app.get("/slow")
async def slow(request):
    """Occupies its worker, so a burst holds the whole pool at once."""
    _burst_release.wait(timeout=BURST_RELEASE_DEADLINE_S)
    return Response.text("slow")


@app.get(HOT_PATH)
async def hot(request):
    return Response.text("hot-0")


class KeepAliveClient:
    """One connection, many requests.

    A fresh connection per request would churn thousands of TCP handshakes a
    second from this one process against a server holding 560 worker threads,
    and an overflowing accept queue then shows up as a client timeout that has
    nothing to do with the route table.
    """

    __slots__ = ("_sock", "_buf")

    def __init__(self, timeout: float = 30.0) -> None:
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


def one_shot_get(path: str, timeout: float = 30.0) -> tuple[int, str]:
    req = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(req)
        out = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
    head, _, body = out.partition(b"\r\n\r\n")
    first = head.split(b"\r\n", 1)[0].split(b" ")
    status = int(first[1]) if len(first) > 1 else 0
    return status, body.decode("utf-8", "replace")


def wait_ready(deadline_s: float = 60.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            if one_shot_get("/ping", timeout=2.0)[1] == "pong":
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def make_wrapped(body: str):
    """A handler wrapped exactly the way the app wraps its own."""

    async def handler(request):
        return Response.text(body)

    return HyperApp._wrap_handler_for_zig(handler, app=app)


def claims() -> tuple[int, int, int]:
    """(threads that claimed a slot, recycled claims, claims onto a busy slot)."""
    stats = native._server_route_registry_stats()
    return (
        stats["reader_slots_claimed"],
        stats["reader_slot_recycles"],
        stats["reader_slot_busy_shares"],
    )


def every_worker_reached() -> bool:
    """Every worker of every reactor shard has taken at least one request."""
    return all(
        s["workers_reached"] == s["workers"]
        for s in native._server_reactor_shard_stats()
    )


def wrap_the_pool() -> int:
    """Hold every worker inside a request at once, so the cursor wraps.

    One thread, many sockets: every request is sent before any of them is read,
    so they are all in flight together. A thread per connection would spend the
    burst in the scheduler instead.
    """
    socks: list[socket.socket] = []
    request = (
        f"GET /slow HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: close\r\n\r\n"
    ).encode()
    try:
        for _ in range(BURST_CONNECTIONS):
            sock = socket.create_connection(("127.0.0.1", PORT), timeout=120.0)
            sock.settimeout(120.0)
            sock.sendall(request)
            socks.append(sock)
        # Every burst request is parked in its handler, so each connection past
        # the first few hundred can only be served by a worker that has not
        # dispatched yet: release them once every worker has taken one. That is
        # the server's own count, and it is reachable whatever shard each
        # connection's descriptor homes it on — a shard with more held
        # requests than workers hands the rest to a sibling with idle ones.
        end = time.monotonic() + BURST_RELEASE_DEADLINE_S
        while not every_worker_reached() and time.monotonic() < end:
            time.sleep(0.02)
        _burst_release.set()
        served = 0
        for sock in socks:
            out = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                out += chunk
            if out.endswith(b"slow"):
                served += 1
        return served
    finally:
        # Never leave a worker parked in the burst handler.
        _burst_release.set()
        for sock in socks:
            sock.close()


def test_the_pool_wraps_and_recycles() -> None:
    served = wrap_the_pool()
    check(
        "the burst was served by the server, not refused",
        served >= WORKERS,
        f"{served} of {BURST_CONNECTIONS} connections got a response",
    )
    claimed, recycled, shared = claims()
    print(f"    claims={claimed} recycled={recycled} busy_shares={shared}")
    stats = native._server_reactor_shard_stats()
    print(
        "    placed / reached of workers by shard: "
        + ", ".join(
            f"{s['placed']}/{s['workers_reached']}of{s['workers']}" for s in stats
        )
    )
    check(
        "the burst reached every worker of every reactor shard",
        every_worker_reached(),
        repr(stats),
    )
    check(
        "so every worker claimed a reader slot",
        claimed == WORKERS,
        f"{claimed} claims, {WORKERS} workers",
    )
    check(
        "more threads claimed a slot than the pool holds",
        claimed > MAX_SLOTS,
        f"{claimed} claims, pool holds {MAX_SLOTS}",
    )
    check(
        "so the recycling path is the one that assigned the last of them",
        recycled > 0,
        f"{recycled} recycled claims",
    )
    check(
        "every recycled claim is accounted for by the wrap",
        recycled == claimed - MAX_SLOTS,
        f"{recycled} recycles, {claimed - MAX_SLOTS} claims past the pool",
    )
    check(
        "a claim was only ever put on a live slot when the pool had no quiet one",
        shared <= recycled,
        f"{shared} busy share(s) out of {recycled} recycled claims",
    )


def test_replacement_under_traffic_on_a_wrapped_pool() -> None:
    valid_bodies = {"hot-0"} | {f"hot-{i + 1}" for i in range(REREGISTRATIONS)}
    tally = {"ok": 0, "bad_status": 0, "bad_body": 0, "error": 0}
    samples: list[str] = []
    tally_lock = threading.Lock()
    registrations_done = threading.Event()

    def dispatcher() -> None:
        local = {"ok": 0, "bad_status": 0, "bad_body": 0, "error": 0}
        local_samples: list[str] = []
        sent = 0
        client = KeepAliveClient()
        while sent < REQUESTS_PER_THREAD or not registrations_done.is_set():
            sent += 1
            try:
                status, body = client.get(HOT_PATH)
            except OSError as exc:  # noqa: BLE001 — counted, and asserted on below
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
            for key, value in local.items():
                tally[key] += value
            samples.extend(local_samples[: max(0, 6 - len(samples))])

    threads = [
        threading.Thread(target=dispatcher, name=f"dispatch-{i}", daemon=True)
        for i in range(DISPATCH_THREADS)
    ]
    for one in threads:
        one.start()
    time.sleep(0.3)

    tracked: list[weakref.ReferenceType] = []
    for i in range(REREGISTRATIONS):
        wrapped = make_wrapped(f"hot-{i + 1}")
        tracked.append(weakref.ref(wrapped))
        native._server_add_route("GET", HOT_PATH, wrapped)
        del wrapped
        time.sleep(REREGISTRATION_INTERVAL_S)
    registrations_done.set()

    for one in threads:
        one.join(timeout=180.0)
    alive = [one.name for one in threads if one.is_alive()]
    check("every dispatch thread finished", not alive, ", ".join(alive))
    check(
        "every response was a handler that was really installed",
        tally["bad_status"] == 0 and tally["bad_body"] == 0 and tally["error"] == 0,
        f"{tally} {samples}",
    )
    check(
        "the run dispatched through every replacement",
        tally["ok"] >= DISPATCH_THREADS * REQUESTS_PER_THREAD,
        f"{tally['ok']} responses",
    )

    # Traffic has stopped, so every borrow has ended. Two more registrations
    # drive reclamation to completion on a pool that has wrapped.
    native._server_add_route("GET", "/settle", make_wrapped("settle"))
    native._server_add_route("GET", "/settle", make_wrapped("settle"))
    stats = native._server_route_registry_stats()
    check(
        "nothing is left waiting on the retire list once traffic stops",
        stats["pending_retired"] == 0,
        str(stats),
    )
    check(
        "the route still serves the last handler registered",
        one_shot_get(HOT_PATH)[1] == f"hot-{REREGISTRATIONS}",
        one_shot_get(HOT_PATH)[1],
    )


def test_the_source_states_the_rule() -> None:
    """`claimSlot` still scans for a quiet slot rather than taking the wrap.

    The choice itself cannot be reached from a running server (see the module
    docstring), so this is where the shape is held from Python: the body of
    ``claimSlot`` is read and asserted to walk the pool asking
    ``slotIsQuiet``. Replacing the scan with ``&slot_pool[base]`` fails here.
    """
    source = (
        Path(__file__).resolve().parent.parent / "zig" / "src" / "reader_epoch.zig"
    ).read_text()
    check(
        "there is a claim function and a quietness test to go with it",
        "fn claimSlot()" in source and "fn slotIsQuiet(" in source,
        "claimSlot/slotIsQuiet are gone from reader_epoch.zig",
    )
    start = source.find("fn claimSlot()")
    end = source.find("\n        }\n", start)
    body = source[start:end] if start >= 0 and end > start else ""
    check(
        "and the claim walks the pool for a quiet slot instead of taking the wrap",
        "while (i < config.slots)" in body and "slotIsQuiet(s)" in body,
        f"claimSlot body does not scan: {body!r}",
    )


def main() -> bool:
    print("=" * 70)
    print(f"route_epoch reader-slot recycling — build under test: {build_mode}")
    print(f"{WORKERS} workers against a {MAX_SLOTS}-slot pool")
    print("=" * 70)
    with override_setting("THREAD_POOL_SIZE", WORKERS):
        server = threading.Thread(
            target=app.run,
            kwargs={"host": "127.0.0.1", "port": PORT},
            name="route-epoch-server",
            daemon=True,
        )
        server.start()
        if not check("the server came up", wait_ready(), f"port {PORT}"):
            return finish()
        try:
            test_the_pool_wraps_and_recycles()
            test_replacement_under_traffic_on_a_wrapped_pool()
            test_the_source_states_the_rule()
        finally:
            native._server_shutdown()
            server.join(timeout=60.0)
    check("the server shut down cleanly", not server.is_alive())
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
