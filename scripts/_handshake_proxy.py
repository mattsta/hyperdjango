"""A TCP front-end for PostgreSQL that aborts its first N handshakes.

Used to synthesise the failure a saturated server produces — the connection is
accepted and then torn down partway through the startup/authentication
exchange — without needing to actually overload PostgreSQL.

Each of the first `reset_count` connections is accepted and then closed with
SO_LINGER 0, so the client's socket read or write fails with ECONNRESET rather
than seeing a clean end-of-stream. When `read_startup` is set the proxy first
consumes the client's startup packet, putting the failure on the client's read
side; otherwise it resets immediately, putting it on the client's write side.
Every connection after the first `reset_count` is proxied byte-for-byte to the
real server — unless `stall` is set, in which case it is accepted and then held
open in silence, which is how an overloaded server that cannot fork a backend
in time looks from the client side.

The proxy runs as its own PROCESS, driven by `ProxyProcess` below. It cannot
run as a thread inside the test: the native connect path keeps its Python
thread state attached for the whole handshake, so a proxy thread that needs to
allocate would stall behind it and the connection it was meant to serve would
never be answered.

Child usage (not normally invoked by hand):
    python scripts/_handshake_proxy.py HOST PORT RESET_COUNT READ_STARTUP STALL STATS
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

_SCRIPT = pathlib.Path(__file__).resolve()


@dataclass(frozen=True, slots=True)
class ProxyStats:
    """How many connections the proxy accepted, reset, forwarded, and stalled."""

    accepted: int
    reset: int
    proxied: int
    stalled: int


@dataclass(slots=True)
class _Server:
    """The child-side proxy loop."""

    upstream_host: str
    upstream_port: int
    reset_count: int
    read_startup: bool
    stall: bool
    stats_path: str
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _accepted: int = 0
    _reset: int = 0
    _proxied: int = 0
    _stalled: int = 0

    def _publish(self) -> None:
        payload = json.dumps(
            {
                "accepted": self._accepted,
                "reset": self._reset,
                "proxied": self._proxied,
                "stalled": self._stalled,
            }
        )
        tmp = f"{self.stats_path}.tmp"
        pathlib.Path(tmp).write_text(payload, encoding="utf-8")
        pathlib.Path(tmp).replace(self.stats_path)

    def run(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        self._publish()
        sys.stdout.write(f"PORT {listener.getsockname()[1]}\n")
        sys.stdout.flush()
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with self._lock:
                self._accepted += 1
                index = self._accepted
                self._publish()
            threading.Thread(
                target=self._handle, args=(client, index), daemon=True
            ).start()

    def _handle(self, client: socket.socket, index: int) -> None:
        if index <= self.reset_count:
            self._abort(client)
        elif self.stall:
            self._stall(client)
        else:
            self._forward(client)

    def _stall(self, client: socket.socket) -> None:
        """Accept, take the startup packet, and never answer.

        This is the shape of a server too busy to produce a backend: the TCP
        handshake completes, the client's startup packet is consumed, and the
        client then waits on its own receive timeout.
        """
        with self._lock:
            self._stalled += 1
            self._publish()
        client.settimeout(None)
        try:
            while client.recv(65536):
                pass
        except OSError:
            pass
        finally:
            client.close()

    def _abort(self, client: socket.socket) -> None:
        if self.read_startup:
            client.settimeout(2.0)
            with contextlib.suppress(OSError):
                client.recv(4096)
        # linger-0 makes close() emit RST rather than FIN, so the peer sees
        # ECONNRESET instead of a clean end-of-stream.
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.close()
        with self._lock:
            self._reset += 1
            self._publish()

    def _forward(self, client: socket.socket) -> None:
        try:
            server = socket.create_connection(
                (self.upstream_host, self.upstream_port), timeout=5.0
            )
        except OSError:
            client.close()
            return
        with self._lock:
            self._proxied += 1
            self._publish()
        client.settimeout(None)
        server.settimeout(None)
        back = threading.Thread(target=_pump, args=(server, client), daemon=True)
        back.start()
        _pump(client, server)
        back.join(timeout=5.0)


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()


@dataclass(slots=True)
class ProxyProcess:
    """Parent-side handle on a `_Server` running in its own process."""

    upstream_host: str
    upstream_port: int
    reset_count: int
    read_startup: bool = True
    stall: bool = False
    port: int = 0
    _proc: subprocess.Popen[str] | None = None
    _stats_path: str = ""

    def start(self) -> None:
        handle, self._stats_path = tempfile.mkstemp(prefix="hyper_handshake_proxy_")
        os.close(handle)
        self._proc = subprocess.Popen(
            [
                sys.executable,
                _SCRIPT,
                self.upstream_host,
                str(self.upstream_port),
                str(self.reset_count),
                "1" if self.read_startup else "0",
                "1" if self.stall else "0",
                self._stats_path,
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self._proc.stdout is not None
        line = self._proc.stdout.readline().strip()
        if not line.startswith("PORT "):
            raise RuntimeError(f"proxy did not announce a port: {line!r}")
        self.port = int(line.split(" ", 1)[1])

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5.0)
            if self._proc.stdout is not None:
                self._proc.stdout.close()
            self._proc = None
        if self._stats_path and pathlib.Path(self._stats_path).exists():
            pathlib.Path(self._stats_path).unlink()
            self._stats_path = ""

    @property
    def stats(self) -> ProxyStats:
        # The child rewrites the file atomically; a read that lands between the
        # write and the rename sees the previous contents, never a torn one.
        for _ in range(50):
            try:
                with pathlib.Path(self._stats_path).open(encoding="utf-8") as handle:
                    raw = json.load(handle)
            except OSError, json.JSONDecodeError:
                time.sleep(0.01)
                continue
            return ProxyStats(
                accepted=raw["accepted"],
                reset=raw["reset"],
                proxied=raw["proxied"],
                stalled=raw["stalled"],
            )
        raise RuntimeError(f"proxy stats unreadable at {self._stats_path}")

    def __enter__(self) -> ProxyProcess:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()


def main() -> int:
    host, port, reset_count, read_startup, stall, stats_path = sys.argv[1:7]
    _Server(
        upstream_host=host,
        upstream_port=int(port),
        reset_count=int(reset_count),
        read_startup=read_startup == "1",
        stall=stall == "1",
        stats_path=stats_path,
    ).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
