"""On SIGTERM idle keep-alive connections close and WebSockets go away first.

What was wrong. On SIGTERM the native server stops accepting, then waits up to
its drain bound (30 s) for every request in flight. Two kinds of connection
held that wait without doing anything:

- in the threaded connection model a worker parked reading an idle keep-alive
  connection's next request counts as in flight, so an idle client held the
  drain until its idle timeout;
- a native WebSocket open at that moment was never told the server was going:
  run on its accepting worker (``WEBSOCKET_CONCURRENCY=thread``) it held the
  drain until the client left, and on the shared loops (the default) it was
  cut without a close frame when the process exited.

In the reactor model an idle keep-alive connection held nothing, but it stayed
open through the drain: a client that sent its next request waited for an
answer no one would give until the drain ended. And a WebSocket close was not
a handshake: ``close()`` and the going-away close released the connection
without reading the client's close frame, so the kernel could answer that
frame with RST instead of ending with FIN; and ``close()`` did not wake a
receive parked in another task, which waited out the idle deadline.

What the fix is. When the shutdown begins the server shuts the read side of
every idle keep-alive read it has published (a read with any byte of a request
is never published, so no request is cut) and, in the reactor model, shuts
every parked connection (none is read again once the reactors stop); the
shutdown signal (``hyperdjango.shutdown.SERVER_SHUTDOWN``) sends every native
WebSocket a close frame with 1001 (going away): its handler ends when the
client answers. The drain waits for in-flight requests and open WebSockets, so
that close reaches the wire, and an ordinary request still finishes. A
WebSocket close reads the client's close frame (bounded) before the release,
and wakes a parked receive.

What this proves, per connection model (reactor, threaded) and WebSocket model
(shared, thread): a handler that closes while another of its tasks is parked
in a receive sees that receive end with the close code, and the client reads
the close, answers it and then reads end-of-stream (FIN, not a reset); with an
idle keep-alive client, an open WebSocket and an ordinary request in flight
when SIGTERM arrives, the WebSocket receives close 1001 / ``shutdown`` while
the request is still in flight, its handler's ``finally`` runs once the
client answers, and the client reads FIN; the idle client's connection is
closed while the request is still in flight and the shutdown names it; the
in-flight request completes with its answer; and the process exits cleanly
with the drain complete — no drain timeout. Every bound here is a hang
detector.

Measured peak RSS: 209 MB ReleaseFast (run JSON ``peak_rss_mb``); four small
apps in turn.
"""

# hyper-test: e2e

import base64
import http.client
import os
import signal
import socket
import struct
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The longest any one step may take before it is reported as hung.
HANG_BOUND_S = 60.0

#: Where the app and the test leave each other markers (the in-flight request
#: has started; the test releases it).
SCRATCH = (
    Path(__file__).resolve().parent.parent / "logs" / f"shutdown_idle_ws_{os.getpid()}"
)

_OP_TEXT = 0x1
_OP_CLOSE = 0x8

_APP = """
import asyncio
from pathlib import Path

from hyperdjango import HyperApp, Response
from hyperdjango.websocket import WebSocketDisconnect

app = HyperApp(title="shutdown-idle-ws")
started = Path({started!r})
release = Path({release!r})
receiver_outcome = Path({receiver_outcome!r})


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


@app.get("/slow")
async def slow(request):
    started.touch()
    while not release.exists():
        await asyncio.sleep(0.02)
    return Response.text("slow-done")


@app.websocket("/ws")
async def echo(ws):
    await ws.accept()
    try:
        await ws.send_text("ready")
        async for text in ws.iter_text():
            await ws.send_text(text)
    finally:
        print("WS-FINALLY", flush=True)


@app.websocket("/ws-close")
async def close_while_receiving(ws):
    # Close while another task is parked in a receive; record how that
    # receive ended.
    await ws.accept()
    parked = asyncio.Event()

    async def receive_twice():
        await ws.receive_text()
        # Set before the second receive parks; the handler runs only once
        # this task yields, which it does parked in that receive.
        parked.set()
        await ws.receive_text()

    receiving = asyncio.ensure_future(receive_twice())
    await ws.send_text("ready")
    await parked.wait()
    await ws.close(4000, "closing")
    await asyncio.wait((receiving,))
    exc = receiving.exception()
    code = exc.code if isinstance(exc, WebSocketDisconnect) else None
    receiver_outcome.write_text(f"{{type(exc).__name__}} {{code}}")


app.run(host="127.0.0.1", port={port})
"""


@dataclass(slots=True)
class WsClient:
    """A raw WebSocket client: the handshake, frames read in order, and a
    masked close frame sent back."""

    port: int
    sock: socket.socket | None = None
    pending: bytearray = field(default_factory=bytearray)

    def connect(self, path: str = "/ws") -> None:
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

    def send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask + masked)

    def send_close(self, code: int) -> None:
        self.send_frame(_OP_CLOSE, struct.pack(">H", code))

    def read_to_fin(self) -> str:
        """Read until the server ends the TCP connection: ``fin`` when it
        ended with end-of-stream, else what ended it instead."""
        try:
            while self.sock.recv(4096):
                pass
        except ConnectionResetError:
            return "reset"
        except OSError as exc:
            return repr(exc)
        return "fin"

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()


@dataclass(slots=True)
class IdleClient:
    """One keep-alive connection that served a request and then sits idle."""

    port: int
    sock: socket.socket | None = None

    def serve_one(self) -> bool:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=HANG_BOUND_S)
        self.sock = sock
        sock.sendall(b"GET /ping HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                return False
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = sock.recv(4096)
            if not chunk:
                return False
            body += chunk
        return head.startswith(b"HTTP/1.1 200") and body == b"pong"

    def closed_by_server(self) -> bool:
        """Wait for the server to close the idle connection; True when it did."""
        try:
            return self.sock.recv(4096) == b""
        except ConnectionResetError:
            return True
        except OSError:
            return False

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()


@dataclass(slots=True)
class SlowRequest:
    """One ordinary request, in flight across the shutdown."""

    port: int
    status: int = 0
    body: str = ""
    error: str = ""
    done: threading.Event = field(default_factory=threading.Event)

    def run(self) -> None:
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", self.port, timeout=HANG_BOUND_S
            )
            conn.request("GET", "/slow")
            resp = conn.getresponse()
            self.status = resp.status
            self.body = resp.read().decode()
            conn.close()
        except OSError as exc:
            self.error = repr(exc)
        finally:
            self.done.set()


def _wait_for_file(path: Path, done: threading.Event) -> bool:
    """Wait for ``path`` to exist, giving up when ``done`` (the request it
    belongs to ended) or the hang bound passes."""
    for _ in range(int(HANG_BOUND_S / 0.02)):
        if path.exists():
            return True
        if done.wait(0.02):
            return path.exists()
    return path.exists()


def _close_while_receiving(label: str, port: int, outcome: Path) -> None:
    """A handler closes while another of its tasks is parked in a receive:
    that receive ends with the close, and the close is a handshake the client
    sees end with FIN."""
    ws = WsClient(port)
    try:
        ws.connect("/ws-close")
        opcode, payload = ws.read_frame()
        check(
            f"{label} the closing WebSocket is open",
            opcode == _OP_TEXT and payload == b"ready",
            f"opcode={opcode} payload={payload!r}",
        )
        # The first receive takes this; the second parks.
        ws.send_frame(_OP_TEXT, b"one")
        opcode, payload = ws.read_frame()
        code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 0
        check(
            f"{label} the handler's close reaches the client",
            opcode == _OP_CLOSE and code == 4000 and payload[2:] == b"closing",
            f"opcode={opcode} payload={payload!r}",
        )
        ws.send_close(4000)
        ended = ws.read_to_fin()
        check(
            f"{label} after the close handshake the connection ends with FIN, "
            "not a reset",
            ended == "fin",
            ended,
        )
        check(
            f"{label} the receive parked in another task ended with the close",
            _wait_for_file(outcome, threading.Event())
            and outcome.read_text() == "WebSocketDisconnect 4000",
            outcome.read_text() if outcome.exists() else "no outcome",
        )
    finally:
        ws.close()


def _scenario(model: str, ws_model: str, port: int) -> None:
    label = f"[{model}/{ws_model}]"
    scratch = SCRATCH / f"{model}_{ws_model}"
    scratch.mkdir(parents=True, exist_ok=True)
    started = scratch / "slow-started"
    release = scratch / "slow-release"
    receiver_outcome = scratch / "receiver-outcome"
    for marker in (started, release, receiver_outcome):
        marker.unlink(missing_ok=True)
    runner = AppRunner(
        app_source=_APP.format(
            started=str(started),
            release=str(release),
            receiver_outcome=str(receiver_outcome),
            port=port,
        ),
        port=port,
        env={
            "HYPER_HTTP_SERVER_MODEL": model,
            "HYPER_WEBSOCKET_CONCURRENCY": ws_model,
        },
    )
    runner.start()
    ws = WsClient(port)
    idle = IdleClient(port)
    try:
        _close_while_receiving(label, port, receiver_outcome)
        ws.connect()
        opcode, payload = ws.read_frame()
        check(
            f"{label} the WebSocket is open",
            opcode == _OP_TEXT and payload == b"ready",
            f"opcode={opcode} payload={payload!r}",
        )
        check(f"{label} a keep-alive client served one request", idle.serve_one())
        slow = SlowRequest(port)
        threading.Thread(target=slow.run, name=f"slow-{label}", daemon=True).start()
        check(
            f"{label} an ordinary request is in flight",
            _wait_for_file(started, slow.done),
            slow.error,
        )

        runner.send_signal(signal.SIGTERM)

        opcode, payload = ws.read_frame()
        code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 0
        check(
            f"{label} SIGTERM sends the WebSocket close 1001 'shutdown' while a "
            "request is still in flight",
            opcode == _OP_CLOSE
            and code == 1001
            and payload[2:] == b"shutdown"
            and not slow.done.is_set(),
            f"opcode={opcode} payload={payload!r} slow_done={slow.done.is_set()}",
        )
        ws.send_close(1001)
        ended = ws.read_to_fin()
        check(
            f"{label} the server closes the WebSocket after the client's close, "
            "with FIN, not a reset",
            ended == "fin",
            ended,
        )
        check(
            f"{label} the idle keep-alive connection is closed while a "
            "request is still in flight",
            idle.closed_by_server() and not slow.done.is_set(),
            f"slow_done={slow.done.is_set()}",
        )

        release.touch()
        check(
            f"{label} the in-flight request still completes during the drain",
            slow.done.wait(HANG_BOUND_S)
            and slow.status == 200
            and slow.body == "slow-done",
            f"status={slow.status} body={slow.body!r} error={slow.error}",
        )

        try:
            exit_code = runner.wait_exit(HANG_BOUND_S)
        except TimeoutError as exc:
            check(f"{label} the process exits", False, str(exc))
            return
        output = runner.captured_output
        check(f"{label} the process exits cleanly", exit_code == 0, f"exit={exit_code}")
        check(
            f"{label} the drain completed: no drain timeout",
            "Drain timeout" not in output and "Server stopped cleanly" in output,
            output[-1500:],
        )
        check(
            f"{label} the WebSocket handler's finally ran",
            "WS-FINALLY" in output,
            output[-1500:],
        )
        check(
            f"{label} the shutdown named the idle connection it closed",
            "Closed 1 idle keep-alive connection(s)" in output,
            output[-1500:],
        )
    finally:
        ws.close()
        idle.close()
        runner.stop()
        for marker in (started, release, receiver_outcome):
            marker.unlink(missing_ok=True)


def main() -> bool:
    port = TEST_PORTS["shutdown_idle_and_websockets"]
    for model in ("reactor", "threaded"):
        for ws_model in ("shared", "thread"):
            _scenario(model, ws_model, port)
    return finish()


if __name__ == "__main__":
    run_main(main)
