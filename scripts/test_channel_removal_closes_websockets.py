"""Removing a channel closes the WebSockets ``websocket_channel_handler`` serves
on it, with 1001.

What was wrong. ``websocket_channel_handler`` subscribed its WebSocket to the
channel without ``on_removed``. ``ChannelLayer.remove_channel`` drops a
channel's subscribers, so after it the client stayed connected to a channel
that would never deliver to it again: its socket open, its handler parked
waiting for the next client frame, nothing telling either side the channel
was gone.

What the fix is. The handler subscribes with an ``on_removed`` that wakes it
on its connection's loop; it then stops both pumps and closes the WebSocket
with 1001 (going away) and the reason ``channel removed``. Its cleanup —
unsubscribe, presence leave, ``on_disconnect`` — runs as on any disconnect.

What this proves, in a served app, in both WebSocket models (shared loops and
thread per connection): a client subscribed through the handler receives a
message published on the channel; removing the channel sends it close 1001
``channel removed``, the server then closes the connection, and the
handler's ``on_disconnect`` runs. Every bound here is a hang detector.

Measured peak RSS: 141 MB ReleaseFast (run JSON ``peak_rss_mb``); two small
apps in turn.
"""

# hyper-test: e2e

import base64
import http.client
import json
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The longest any one step may take before it is reported as hung.
HANG_BOUND_S = 60.0

_OP_TEXT = 0x1
_OP_CLOSE = 0x8

_APP = """
from hyperdjango import HyperApp, Response
from hyperdjango.channels import InMemoryChannelLayer, websocket_channel_handler

app = HyperApp(title="channel-removal-ws")
layer = InMemoryChannelLayer()


async def on_connect(ws, channel):
    await ws.send_text("subscribed")


disconnected = []


def on_disconnect(ws, channel):
    disconnected.append(channel.name)


@app.websocket("/ws/room")
async def room(ws):
    await ws.accept()
    await websocket_channel_handler(
        ws,
        layer.channel("room"),
        on_connect=on_connect,
        on_disconnect=on_disconnect,
    )


@app.get("/publish")
async def publish(request):
    await layer.channel("room").publish({{"text": "hello"}})
    return Response.json({{"published": True}})


@app.get("/remove")
async def remove(request):
    return Response.json({{"removed": layer.remove_channel("room")}})


@app.get("/disconnected")
async def was_disconnected(request):
    return Response.json({{"disconnected": disconnected == ["room"]}})


app.run(host="127.0.0.1", port={port})
"""


@dataclass(slots=True)
class WsClient:
    """A raw WebSocket client: the handshake and frames read in order."""

    port: int
    sock: socket.socket | None = None
    pending: bytearray = field(default_factory=bytearray)

    def connect(self, path: str) -> None:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=HANG_BOUND_S)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        self.sock = sock
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during the handshake")
            head += chunk
        response, _, rest = head.partition(b"\r\n\r\n")
        if not response.startswith(b"HTTP/1.1 101"):
            raise ConnectionError(f"no 101: {response[:80]!r}")
        self.pending += rest

    def _exact(self, n: int) -> bytes:
        while len(self.pending) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed mid-frame")
            self.pending += chunk
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data

    def read_frame(self) -> tuple[int, bytes]:
        header = self._exact(2)
        length = header[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._exact(8))[0]
        return header[0] & 0x0F, self._exact(length) if length else b""

    def read_to_end(self) -> bool:
        """Read until the server closes the TCP connection; True when it did."""
        try:
            while self.sock.recv(4096):
                pass
        except ConnectionResetError:
            return True
        except OSError:
            return False
        return True

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()


def _get_json(port: int, path: str) -> dict[str, bool]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_BOUND_S)
    try:
        conn.request("GET", path)
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def _eventually_disconnected(port: int) -> bool:
    """Whether the handler's ``on_disconnect`` has run, asked until it has or
    the hang bound passes: it runs just after the connection is released, on
    the handler's own loop."""
    for _ in range(int(HANG_BOUND_S / 0.02)):
        if _get_json(port, "/disconnected") == {"disconnected": True}:
            return True
        time.sleep(0.02)
    return False


def _scenario(ws_model: str, port: int) -> None:
    label = f"[{ws_model}]"
    runner = AppRunner(
        app_source=_APP.format(port=port),
        port=port,
        env={"HYPER_WEBSOCKET_CONCURRENCY": ws_model},
    )
    runner.start()
    ws = WsClient(port)
    try:
        ws.connect("/ws/room")
        opcode, payload = ws.read_frame()
        check(
            f"{label} the WebSocket is subscribed to the channel",
            opcode == _OP_TEXT and payload == b"subscribed",
            f"opcode={opcode} payload={payload!r}",
        )
        check(
            f"{label} a publish on the channel is sent",
            _get_json(port, "/publish") == {"published": True},
        )
        opcode, payload = ws.read_frame()
        check(
            f"{label} the client receives the published message",
            opcode == _OP_TEXT and json.loads(payload)["data"] == {"text": "hello"},
            f"opcode={opcode} payload={payload!r}",
        )

        check(
            f"{label} the channel is removed",
            _get_json(port, "/remove") == {"removed": True},
        )
        opcode, payload = ws.read_frame()
        code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 0
        check(
            f"{label} removing the channel closes the WebSocket 1001 'channel removed'",
            opcode == _OP_CLOSE and code == 1001 and payload[2:] == b"channel removed",
            f"opcode={opcode} payload={payload!r}",
        )
        check(
            f"{label} the server closes the connection after it",
            ws.read_to_end(),
        )
        check(
            f"{label} the handler's on_disconnect ran",
            _eventually_disconnected(port),
        )
    finally:
        ws.close()
        runner.stop()


def main() -> bool:
    port = TEST_PORTS["channel_removal_closes_websockets"]
    for ws_model in ("shared", "thread"):
        _scenario(ws_model, port)
    return finish()


if __name__ == "__main__":
    run_main(main)
