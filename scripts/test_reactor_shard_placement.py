"""Queued work never waits beside an idle worker on another reactor shard.

# hyper-test: e2e
# hyper-test-concurrency: exclusive

Run: uv run hyper-test reactor_shard_placement
     uv run hyper-test reactor_shard_placement --build=debug

What was wrong
--------------
The reactor server splits its workers into shards of ~32, each with its own
reactor and work queue, so no single queue lock carries every worker. A
connection was pinned to shard ``fd % shards`` for its whole life, and every
request on it went to THAT shard's queue, served only by THAT shard's workers.

A descriptor number says nothing about load. The kernel hands out the lowest
free descriptor, so the numbers a burst receives follow whatever the process
closed before it — earlier connections, files, sockets of its own — and the
modulo follows the numbers. A shard that received more long-held requests than
it has workers queued them behind its busy workers while the workers of a shard
that received fewer sat idle for as long as the handlers held: an SSE stream, a
slow upstream, a long poll. ``test_route_epoch_slot_recycling`` saw it as 580
concurrent held requests waking only 502 of 560 workers in 60 s.

The rule now: a connection stays REGISTERED on its home shard's reactor (the
idle sweep, the carry stash and the re-arm all key on it), but a request that
its home queue cannot start at once — every home worker busy — is offered to a
sibling queue that has an idle worker, and a worker whose own queue is empty
takes a waiting request from a sibling before it sleeps. Balanced load never
crosses shards; only an imbalance does.

What this proves
----------------
Every held request below lands on ONE shard: descriptors are pre-occupied so
the only free numbers are congruent to one residue, and the per-shard stats
(``_server_reactor_shard_stats``) show every connection ``placed`` there. Then:

* **A burst of fresh connections reaches every worker.** As many held requests
  as there are workers run at once, and every shard reports all of its workers
  reached. Under ``fd % shards`` only one shard's workers ever ran them.
* **So do the later requests of keep-alive connections** homed on that shard:
  the same connections, already served once and re-armed on their home
  reactor, each send one held request, and again every worker runs one.
* **Short connections churn beside long requests homed on one shard.** All but
  four workers hold long requests whose connections are homed on one shard;
  two hundred short connections are then opened and closed one after another,
  their descriptors landing on every residue, and each is answered by one of
  the four free workers wherever it sits.

* **A half-sent request holds no worker.** Connections that sent part of a
  head, part of a body that fits the buffer, or part of a body larger than it
  stay parked on the reactor (bytes carried, a large body in the body stash);
  a full burst still runs on every worker at once, each is answered whole once
  the rest arrives, and a head sent one byte at a time is answered too. A
  reactor worker used to wait on the client for the rest (peak 56 of 64).

The first three fail under ``fd % shards`` placement: only the home shard's 16
workers ever run a held request (measured: peak 16 of 64, reached 16/16 on the
home shard and 0 elsewhere), so the bursts and the 60 long requests never all
run at once.

Measured peak RSS: 195 MB (one interpreter, 64 workers, ~200 descriptors).
"""

from __future__ import annotations

import os
import socket
import threading
import time

from e2e_helper import TEST_PORTS

from hyperdjango import HyperApp, Response
from hyperdjango import _hyperdjango_native as native
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, override_setting, run_main

PORT = TEST_PORTS["reactor_shard_placement"]

#: Workers and shards: four shards of sixteen, so one shard alone can run at
#: most a quarter of the burst.
WORKERS = 64
SHARDS = 4

#: The residue every burst connection's descriptor is forced onto.
HOME_RESIDUE = 1

#: Holes left above the burst for descriptors the process opens meanwhile, so a
#: stray open cannot push a burst connection off the forced residue.
HOLE_MARGIN = 16

#: Upper bound on how long a held request waits for the rest of the burst, so a
#: placement that cannot reach every worker fails by name rather than hanging.
HOLD_DEADLINE_S = 20.0

app = HyperApp(title="reactor-shard-placement-fixture")

#: Short connections churned while long requests hold most of the workers.
SHORTS = 200

#: Workers left free while the long requests are held.
FREE_WORKERS = 4

_hold_lock = threading.Lock()
_hold_state = {"running": 0, "peak": 0, "target": WORKERS}
_hold_release = threading.Event()
#: The first hold that ran out its deadline: (running, shard stats) then.
_hold_stall: list[tuple[int, list[dict[str, int]]] | None] = [None]


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


@app.post("/sink")
async def sink(request):
    """The body's length, so a resumed body is shown whole."""
    return Response.text(str(len(request.body)))


@app.get("/hold")
async def hold(request):
    """Occupies its worker until ``target`` requests hold one, or the deadline."""
    with _hold_lock:
        _hold_state["running"] += 1
        _hold_state["peak"] = max(_hold_state["peak"], _hold_state["running"])
        if _hold_state["running"] >= _hold_state["target"]:
            _hold_release.set()
    released = _hold_release.wait(timeout=HOLD_DEADLINE_S)
    with _hold_lock:
        if not released and _hold_stall[0] is None:
            # The burst never filled every worker: what the shards held at
            # that moment names why — work queued beside a parked worker, a
            # connection never dispatched, or a worker that took one and has
            # not reached this handler.
            _hold_stall[0] = (_hold_state["running"], shard_stats())
        _hold_state["running"] -= 1
    return Response.text("held")


def reset_hold(target: int = WORKERS) -> None:
    """Held requests release themselves once ``target`` are running at once.

    A target above what will ever run holds them until the test sets
    ``_hold_release`` (or the deadline).
    """
    with _hold_lock:
        _hold_state["running"] = 0
        _hold_state["peak"] = 0
        _hold_state["target"] = target
        _hold_stall[0] = None
    _hold_release.clear()


def request_bytes(path: str, close: bool) -> bytes:
    conn = "close" if close else "keep-alive"
    return (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nConnection: {conn}\r\n\r\n"
    ).encode()


def read_response(sock: socket.socket) -> bytes:
    """One Content-Length response off a keep-alive socket; returns its body."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            return b""
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(rest) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        rest += chunk
    return rest[:length]


def wait_ready(deadline_s: float = 60.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=2.0) as sock:
                sock.sendall(request_bytes("/ping", close=True))
                if read_response(sock) == b"pong":
                    return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def shard_stats() -> list[dict[str, int]]:
    return native._server_reactor_shard_stats()


def connect_on_one_residue(count: int) -> list[socket.socket]:
    """``count`` connections whose SERVER-side descriptors all share one residue.

    The client sockets are created first, so connecting them allocates no
    descriptor in this process. Then every free number up to well past the
    burst is occupied, and only the ones congruent to ``HOME_RESIDUE`` are
    released again: the kernel hands the lowest free descriptor to each
    ``accept``, so every connection the server takes lands on the same shard
    under ``fd % shards``.
    """
    socks = [socket.socket(socket.AF_INET, socket.SOCK_STREAM) for _ in range(count)]
    fillers: list[int] = []
    holes: list[int] = []
    while len(holes) < count + HOLE_MARGIN:
        fd = os.open(os.devnull, os.O_RDONLY)
        if fd % SHARDS == HOME_RESIDUE:
            holes.append(fd)
        else:
            fillers.append(fd)
    for fd in holes:
        os.close(fd)
    placed_before = sum(s["placed"] for s in shard_stats())
    try:
        for sock in socks:
            sock.settimeout(HOLD_DEADLINE_S * 3)
            sock.connect(("127.0.0.1", PORT))
        # No filler is released until the server has armed every connection:
        # the placement counter is the server's own word that it took them.
        end = time.monotonic() + HOLD_DEADLINE_S
        while (
            sum(s["placed"] for s in shard_stats()) - placed_before < count
            and time.monotonic() < end
        ):
            time.sleep(0.01)
    finally:
        for fd in fillers:
            os.close(fd)
    return socks


def placed_by_shard(before: list[dict[str, int]]) -> list[int]:
    after = shard_stats()
    return [a["placed"] - b["placed"] for a, b in zip(after, before, strict=True)]


def held_burst(socks: list[socket.socket]) -> tuple[int, int]:
    """Send one held request on each socket; (peak concurrent, responses)."""
    reset_hold()
    for sock in socks:
        sock.sendall(request_bytes("/hold", close=False))
    served = sum(1 for sock in socks if read_response(sock) == b"held")
    return _hold_state["peak"], served


def reached_every_worker(stats: list[dict[str, int]]) -> bool:
    return all(s["workers_reached"] == s["workers"] for s in stats)


def test_the_stats_see_the_shards() -> None:
    stats = shard_stats()
    check(
        "the server runs the shards it was configured with",
        len(stats) == SHARDS and sum(s["workers"] for s in stats) == WORKERS,
        repr(stats),
    )


def test_a_fresh_burst_on_one_shard_reaches_every_worker() -> None:
    before = shard_stats()
    socks = connect_on_one_residue(WORKERS)
    try:
        placed = placed_by_shard(before)
        print(f"    placed by shard: {placed}")
        check(
            "every burst connection was placed on the one home shard",
            placed[HOME_RESIDUE] == WORKERS,
            f"placed by shard {placed}",
        )
        peak, served = held_burst(socks)
        stats = shard_stats()
        print(f"    peak concurrent held={peak} served={served}")
        print(
            "    reached/workers by shard: "
            + ", ".join(f"{s['workers_reached']}/{s['workers']}" for s in stats)
        )
        check(
            "every worker ran a held request at once",
            peak == WORKERS,
            f"peak {peak} of {WORKERS} workers; at the first timed-out hold "
            f"(running, shards): {_hold_stall[0]!r}",
        )
        check("every held request was answered", served == WORKERS, str(served))
        check(
            "and every shard's workers were reached",
            reached_every_worker(stats),
            repr(stats),
        )
    finally:
        for sock in socks:
            sock.close()


def test_keep_alive_requests_homed_on_one_shard_reach_every_worker() -> None:
    """The same connections, re-armed on their home reactor, hold again."""
    before = shard_stats()
    socks = connect_on_one_residue(WORKERS)
    try:
        placed = placed_by_shard(before)
        check(
            "the keep-alive connections are homed on one shard",
            placed[HOME_RESIDUE] == WORKERS,
            f"placed by shard {placed}",
        )
        # One quick request each: every connection is served and re-armed on
        # its home reactor before any held request is sent on it.
        for sock in socks:
            sock.sendall(request_bytes("/ping", close=False))
        check(
            "every connection answered its first request",
            all(read_response(sock) == b"pong" for sock in socks),
        )
        for _round in range(2):
            peak, served = held_burst(socks)
            check(
                f"round {_round + 1}: every worker ran a held keep-alive request",
                peak == WORKERS and served == WORKERS,
                f"peak {peak}, served {served} of {WORKERS}; at the first "
                f"timed-out hold (running, shards): {_hold_stall[0]!r}",
            )
    finally:
        for sock in socks:
            sock.close()


#: Connections left holding half a request head while a burst runs.
HALF_HEADS = 8

#: A body that fits the connection buffer with its head, and one that does not.
SMALL_BODY = 1_000
LARGE_BODY = 100_000


def post_head(length: int) -> bytes:
    return (
        f"POST /sink HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\n"
        f"Connection: close\r\nContent-Length: {length}\r\n\r\n"
    ).encode()


def test_half_sent_heads_hold_no_worker() -> None:
    """A request that arrives in part waits on the reactor, not a worker.

    A reactor worker used to read the rest of a head with a blocking read, so a
    client that sent half a head held a worker until it finished or the 30 s
    receive timeout fired: eight half-sent heads took eight of sixty-four
    workers out of a burst for its whole hold deadline (peak 56 of 64). The
    worker now carries what arrived and re-arms the connection; the rest of the
    head resumes it.
    """
    print("\n== half-sent requests: heads, small bodies, large bodies ==")
    half = []
    for _ in range(HALF_HEADS):
        sock = socket.create_connection(("127.0.0.1", PORT))
        sock.settimeout(HOLD_DEADLINE_S * 3)
        sock.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        half.append(sock)
    bodies = []
    for length in (SMALL_BODY,) * 4 + (LARGE_BODY,) * 4:
        sock = socket.create_connection(("127.0.0.1", PORT))
        sock.settimeout(HOLD_DEADLINE_S * 3)
        sock.sendall(post_head(length) + b"x" * (length // 5))
        bodies.append((sock, length))
    socks = []
    try:
        for _ in range(WORKERS):
            sock = socket.create_connection(("127.0.0.1", PORT))
            sock.settimeout(HOLD_DEADLINE_S * 3)
            socks.append(sock)
        peak, served = held_burst(socks)
        check(
            "a burst reaches every worker while heads and bodies are half-sent",
            peak == WORKERS and served == WORKERS,
            f"peak {peak}, served {served} of {WORKERS}; at the first timed-out "
            f"hold (running, shards): {_hold_stall[0]!r}",
        )
        for sock in half:
            sock.sendall(b"Connection: close\r\n\r\n")
        answers = [read_response(sock) for sock in half]
        check(
            "each parked head, once finished, is answered from its carried bytes",
            answers == [b"pong"] * HALF_HEADS,
            str(answers),
        )
        for sock, length in bodies:
            sock.sendall(b"x" * (length - length // 5))
        lengths = [read_response(sock) for sock, _ in bodies]
        check(
            "each parked body, small or larger than the buffer, arrives whole",
            lengths == [str(length).encode() for _, length in bodies],
            str(lengths),
        )
        drip = socket.create_connection(("127.0.0.1", PORT))
        drip.settimeout(HOLD_DEADLINE_S)
        try:
            for byte in request_bytes("/ping", close=True):
                drip.sendall(bytes([byte]))
            check(
                "a head sent one byte at a time is answered",
                read_response(drip) == b"pong",
                "no pong",
            )
        finally:
            drip.close()
    finally:
        for sock in half + socks + [b[0] for b in bodies]:
            sock.close()


def test_short_connections_churn_beside_long_requests_homed_on_one_shard() -> None:
    """Long requests on one shard hold all but a few workers; shorts still run.

    Every long request's connection is homed on one shard, and there are more
    of them than that shard has workers. Short connections are then opened and
    closed one after another while the long ones hold: their descriptors land
    on every residue, the home shard's included, and each one must be answered
    by one of the few workers left free — wherever that worker's shard is.
    """
    longs = WORKERS - FREE_WORKERS
    socks = connect_on_one_residue(longs)
    try:
        reset_hold(target=WORKERS + 1)
        for sock in socks:
            sock.sendall(request_bytes("/hold", close=False))
        end = time.monotonic() + HOLD_DEADLINE_S
        while _hold_state["running"] < longs and time.monotonic() < end:
            time.sleep(0.01)
        check(
            "every long request is running at once",
            _hold_state["running"] == longs,
            f"{_hold_state['running']} of {longs} long requests running",
        )
        answered = 0
        for _ in range(SHORTS):
            try:
                with socket.create_connection(
                    ("127.0.0.1", PORT), timeout=HOLD_DEADLINE_S / 4
                ) as short:
                    short.settimeout(HOLD_DEADLINE_S / 4)
                    short.sendall(request_bytes("/ping", close=True))
                    if read_response(short) == b"pong":
                        answered += 1
            except OSError:
                break
        still_held = _hold_state["running"]
        _hold_release.set()
        served = sum(1 for sock in socks if read_response(sock) == b"held")
        check(
            "every short connection was answered while the long ones held",
            answered == SHORTS and still_held == longs,
            f"{answered} of {SHORTS} answered, {still_held} long still held",
        )
        check("every long request was answered", served == longs, str(served))
    finally:
        _hold_release.set()
        for sock in socks:
            sock.close()


def main() -> bool:
    print("=" * 70)
    print(f"reactor shard placement — build under test: {build_mode}")
    print(f"{WORKERS} workers over {SHARDS} shards")
    print("=" * 70)
    with (
        override_setting("THREAD_POOL_SIZE", WORKERS),
        override_setting("HTTP_REACTOR_COUNT", SHARDS),
        override_setting("HTTP_SERVER_MODEL", "reactor"),
    ):
        server = threading.Thread(
            target=app.run,
            kwargs={"host": "127.0.0.1", "port": PORT},
            name="reactor-placement-server",
            daemon=True,
        )
        server.start()
        if not check("the server came up", wait_ready(), f"port {PORT}"):
            return finish()
        try:
            test_the_stats_see_the_shards()
            test_a_fresh_burst_on_one_shard_reaches_every_worker()
            test_keep_alive_requests_homed_on_one_shard_reach_every_worker()
            test_short_connections_churn_beside_long_requests_homed_on_one_shard()
            test_half_sent_heads_hold_no_worker()
        finally:
            _hold_release.set()
            native._server_shutdown()
            server.join(timeout=60.0)
    check("the server shut down cleanly", not server.is_alive())
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
