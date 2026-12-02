"""A client disconnecting while ``websocket_channel_handler``'s queue is full
and its outbound send has failed: the handler still returns.

What was wrong. The inbound pump (client → channel) ended the outbound pump
(channel → client) by putting an end-of-stream ``None`` on the bounded
delivery queue in its ``finally``. Only the outbound pump takes from that
queue, and a failed send ends it. Once it has ended, deliveries keep arriving
until the queue holds ``queue_size`` (1000) messages; when the client then
disconnects, the ``await queue.put(None)`` waits for room nothing will ever
make. The handler never returned: no unsubscribe, no presence leave, no
``on_disconnect``, the subscription kept taking deliveries forever.

What the fix is. One rule for every ending path (channel removal, disconnect,
error): the queue is ended by shutting it down, which never waits. The inbound
pump shuts it down when it ends (the outbound pump still sends what is queued,
then its ``get()`` raises ``QueueShutDown``); channel removal shuts it down
immediately.

What this proves, in a served app, in both WebSocket models (shared loops and
thread per connection). The app hands the handler its WebSocket wrapped so
sends fail once the test arms the failure — the outbound pump's one ending
the test can order. The test arms it, publishes once (the outbound pump's send
fails and it ends), then publishes ``queue_size + 1`` messages and waits for
the handler's own "WebSocket queue full" drop record (the witness that the
queue is full and nothing drains it). Then the client closes its socket. The
handler must return: its ``on_disconnect`` runs, the channel has no
subscriber and nobody present. Every bound is a hang detector.

Measured peak RSS: 209 MB ReleaseFast (run JSON ``peak_rss_mb``); two small
apps in turn.
"""

# hyper-test: e2e

import base64
import http.client
import json
import os
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The longest any one step may take before it is reported as hung.
HANG_BOUND_S = 60.0

#: The handler's queue size in the app; the test overfills it by one.
QUEUE_SIZE = 1000

_APP = """
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Response
from hyperdjango.channels import InMemoryChannelLayer, websocket_channel_handler
from hyperdjango.logging import logger
from hyperdjango.websocket import ZigWebSocket

QUEUE_SIZE = {queue_size}

app = HyperApp(title="channel-handler-full-queue")
layer = InMemoryChannelLayer()
room = layer.channel("room")


@dataclass(slots=True)
class State:
    fail_sends: bool = False
    failed_sends: int = 0
    dropped: int = 0
    disconnected: bool = False


state = State()


def drop_witness(record, message):
    if "WebSocket queue full" in str(message):
        state.dropped += 1


logger.add(drop_witness, level="DEBUG", enqueue=False)


@dataclass(slots=True)
class FailingSends:
    \"\"\"The connection's WebSocket, whose sends fail once the test arms it.\"\"\"

    ws: ZigWebSocket

    def iter_text(self):
        return self.ws.iter_text()

    async def send_text(self, text):
        if state.fail_sends:
            state.failed_sends += 1
            raise OSError("send refused by the test")
        await self.ws.send_text(text)

    async def send_json(self, data):
        if state.fail_sends:
            state.failed_sends += 1
            raise OSError("send refused by the test")
        await self.ws.send_json(data)


async def on_connect(ws, channel):
    await ws.send_text("subscribed")


def on_disconnect(ws, channel):
    state.disconnected = True


@app.websocket("/ws/room")
async def ws_room(ws):
    await ws.accept()
    await websocket_channel_handler(
        FailingSends(ws),
        room,
        user_id="u1",
        on_connect=on_connect,
        on_disconnect=on_disconnect,
        queue_size=QUEUE_SIZE,
    )


@app.get("/fail-sends")
async def fail_sends(request):
    state.fail_sends = True
    return Response.json({{"armed": True}})


@app.get("/publish-one")
async def publish_one(request):
    await room.publish({{"n": 0}})
    return Response.json({{"published": 1}})


@app.get("/overfill")
async def overfill(request):
    for n in range(QUEUE_SIZE + 1):
        await room.publish({{"n": n}})
    return Response.json({{"published": QUEUE_SIZE + 1}})


@app.get("/state")
async def get_state(request):
    return Response.json(
        {{
            "failed_sends": state.failed_sends,
            "dropped": state.dropped,
            "disconnected": state.disconnected,
            "subscribers": room.subscriber_count(),
            "present": room.presence_count(),
        }}
    )


app.run(host="127.0.0.1", port={port})
"""


@dataclass(slots=True)
class AppState:
    """The app's ``/state`` answer."""

    failed_sends: int
    dropped: int
    disconnected: bool
    subscribers: int
    present: int


def _get_json(port: int, path: str) -> dict[str, int | bool]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_BOUND_S)
    try:
        conn.request("GET", path)
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def _state(port: int) -> AppState:
    return AppState(**_get_json(port, "/state"))


def _eventually(port: int, ready) -> AppState:
    """The app's state once ``ready(state)`` holds, or the last one read when
    the hang bound passes first."""
    last = _state(port)
    for _ in range(int(HANG_BOUND_S / 0.02)):
        if ready(last):
            return last
        time.sleep(0.02)
        last = _state(port)
    return last


def _connect(port: int) -> socket.socket:
    """A raw WebSocket client past the handshake and the "subscribed" frame."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=HANG_BOUND_S)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET /ws/room HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
    )
    received = b""
    while b"subscribed" not in received:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError(f"closed before subscribed: {received[:120]!r}")
        received += chunk
    if not received.startswith(b"HTTP/1.1 101"):
        raise ConnectionError(f"no 101: {received[:80]!r}")
    return sock


def _scenario(ws_model: str, port: int) -> None:
    label = f"[{ws_model}]"
    runner = AppRunner(
        app_source=_APP.format(port=port, queue_size=QUEUE_SIZE),
        port=port,
        env={"HYPER_WEBSOCKET_CONCURRENCY": ws_model},
    )
    runner.start()
    sock = _connect(port)
    try:
        at_start = _state(port)
        check(
            f"{label} the handler subscribed the WebSocket and joined presence",
            at_start.subscribers == 1 and at_start.present == 1,
            f"{at_start}",
        )
        check(
            f"{label} send failure armed",
            _get_json(port, "/fail-sends") == {"armed": True},
        )
        check(
            f"{label} one message published",
            _get_json(port, "/publish-one") == {"published": 1},
        )
        failed = _eventually(port, lambda s: s.failed_sends >= 1)
        check(
            f"{label} the outbound send failed (the outbound pump ended)",
            failed.failed_sends == 1,
            f"{failed}",
        )
        check(
            f"{label} queue_size + 1 messages published",
            _get_json(port, "/overfill") == {"published": QUEUE_SIZE + 1},
        )
        full = _eventually(port, lambda s: s.dropped >= 1)
        check(
            f"{label} the queue is full and nothing drains it (a delivery dropped)",
            full.dropped >= 1 and full.failed_sends == 1,
            f"{full}",
        )
        check(
            f"{label} the handler is still running before the disconnect",
            not full.disconnected and full.subscribers == 1,
            f"{full}",
        )

        sock.close()
        ended = _eventually(
            port,
            lambda s: s.disconnected and s.subscribers == 0 and s.present == 0,
        )
        check(
            f"{label} the handler returned after the disconnect (on_disconnect ran)",
            ended.disconnected,
            f"{ended}",
        )
        check(
            f"{label} the WebSocket was unsubscribed and left presence",
            ended.subscribers == 0 and ended.present == 0,
            f"{ended}",
        )
    finally:
        sock.close()
        runner.stop()


def main() -> bool:
    port = TEST_PORTS["channel_handler_full_queue_disconnect"]
    for ws_model in ("shared", "thread"):
        _scenario(ws_model, port)
    return finish()


if __name__ == "__main__":
    run_main(main)
