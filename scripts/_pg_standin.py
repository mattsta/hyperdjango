"""A scripted PostgreSQL stand-in on a loopback socket, for connect-path tests.

It completes the startup handshake with no authentication and then answers
every extended-protocol statement (Parse / Describe / Bind / Execute / Sync)
with ONE row of int4 values the test chooses, recording the SQL of each Parse
and counting the Syncs — so a test can say exactly which statements a pool
open sent and how many round trips they took, without a real server.

Only what the native driver sends on the connect path is spoken: the
SSLRequest is answered ``N`` (``testkit.pgwire``), and there is no
authentication exchange and no simple-query protocol.

The server side dies on demand: ``reset_connections`` aborts every connection
(idle ones, from the client's side), ``abort_next_execute`` aborts the one whose
next Execute arrives (a statement in flight); ``accepted`` counts connections.
"""

from __future__ import annotations

import contextlib
import socket
import struct
import threading
from dataclasses import dataclass, field

from hyperdjango.testkit.acceptloop import AcceptLoop
from hyperdjango.testkit.pgwire import read_startup_packet


def _msg(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!i", len(body) + 4) + body


AUTH_OK = _msg(b"R", struct.pack("!i", 0))
KEY_DATA = _msg(b"K", struct.pack("!ii", 4242, 7))
READY = _msg(b"Z", b"I")
PARAM = _msg(b"S", b"server_version\x0018.3\x00")
PARSE_COMPLETE = _msg(b"1", b"")
BIND_COMPLETE = _msg(b"2", b"")
CLOSE_COMPLETE = _msg(b"3", b"")
NO_PARAMS = _msg(b"t", struct.pack("!h", 0))
INT4_OID = 23


def _abort(conn: socket.socket) -> None:
    """Close ``conn`` with a TCP RST (SO_LINGER 0), as a dead server side.

    ``shutdown(SHUT_RD)`` first: the connection's serving thread is usually
    blocked in ``recv`` on it, and on Linux a ``close`` from another thread
    does not wake that ``recv`` -- the blocked call keeps the socket alive, so
    no RST goes out until it returns, and the client never sees the abort.
    SHUT_RD wakes the reader and sends nothing to the peer; the linger-0
    close then releases the socket with the RST. (macOS wakes the reader on
    close, which is why this passed there without it.)
    """
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    with contextlib.suppress(OSError):
        conn.shutdown(socket.SHUT_RD)
    conn.close()


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    data = conn.recv(n, socket.MSG_WAITALL) if n else b""
    if len(data) < n:
        raise ConnectionError("peer closed")
    return data


def _row_description(width: int) -> bytes:
    fields = b"".join(
        f"c{i}".encode() + b"\x00" + struct.pack("!ihihih", 0, 0, INT4_OID, 4, -1, 0)
        for i in range(width)
    )
    return _msg(b"T", struct.pack("!h", width) + fields)


def _result_formats(body: bytes) -> list[int]:
    """The result-column format codes a Bind message asks for."""
    pos = body.index(b"\x00") + 1  # portal
    pos = body.index(b"\x00", pos) + 1  # statement
    (n_fmt,) = struct.unpack_from("!h", body, pos)
    pos += 2 + 2 * n_fmt
    (n_params,) = struct.unpack_from("!h", body, pos)
    pos += 2
    for _ in range(n_params):
        (length,) = struct.unpack_from("!i", body, pos)
        pos += 4 + max(length, 0)
    (n_res,) = struct.unpack_from("!h", body, pos)
    pos += 2
    return list(struct.unpack_from(f"!{n_res}h", body, pos))


def _data_row(row: tuple[int, ...], formats: list[int]) -> bytes:
    cells = b""
    for i, value in enumerate(row):
        binary = (formats[i] if len(formats) > 1 else formats[0] if formats else 0) == 1
        data = struct.pack("!i", value) if binary else str(value).encode()
        cells += struct.pack("!i", len(data)) + data
    return _msg(b"D", struct.pack("!h", len(row)) + cells)


@dataclass(slots=True)
class PgStandIn:
    """A loopback listener answering every statement with ``row``."""

    row: tuple[int, ...]
    # testkit.acceptloop: closed only after its accept thread has left, so the
    # descriptor is never reused under this stand-in's accept().
    loop: AcceptLoop = field(init=False)
    conns: list[socket.socket] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    parsed_sql: list[str] = field(default_factory=list)
    syncs: int = 0
    #: Connections accepted since the stand-in opened.
    accepted: int = 0
    #: Set: the next Execute is answered by aborting its connection (a TCP
    #: RST) -- the server side dying while a statement is in flight.
    abort_next_execute: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.loop = AcceptLoop(on_accept=self._accepted)

    @property
    def port(self) -> int:
        return self.loop.port

    def url(self, host: str = "127.0.0.1") -> str:
        return f"postgres://standin@{host}:{self.port}/standin"

    def _accepted(self, conn: socket.socket) -> None:
        with self.lock:
            self.conns.append(conn)
            self.accepted += 1
        threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            if read_startup_packet(conn) is None:
                return
            conn.sendall(AUTH_OK + PARAM + KEY_DATA + READY)
            formats: list[int] = []
            pending = b""
            while not self.stop.is_set():
                kind = _recv_exact(conn, 1)
                (length,) = struct.unpack("!i", _recv_exact(conn, 4))
                body = _recv_exact(conn, length - 4)
                match kind:
                    case b"P":
                        sql = body.split(b"\x00")[1].decode()
                        with self.lock:
                            self.parsed_sql.append(sql)
                        pending += PARSE_COMPLETE
                    case b"D":
                        pending += NO_PARAMS + _row_description(len(self.row))
                    case b"B":
                        formats = _result_formats(body)
                        pending += BIND_COMPLETE
                    case b"E" if self.abort_next_execute.is_set():
                        self.abort_next_execute.clear()
                        with self.lock:
                            if conn in self.conns:
                                self.conns.remove(conn)
                        _abort(conn)
                        return
                    case b"E":
                        pending += _data_row(self.row, formats) + _msg(
                            b"C", b"SELECT 1\x00"
                        )
                    case b"C":
                        pending += CLOSE_COMPLETE
                    case b"S":
                        with self.lock:
                            self.syncs += 1
                        conn.sendall(pending + READY)
                        pending = b""
                    case b"X":
                        return
        except OSError, ConnectionError:
            return

    def reset_connections(self) -> int:
        """Abort every connection accepted so far with a TCP RST; keep listening.

        What a client sees when the server side of an established connection is
        gone. Returns how many connections were reset.
        """
        with self.lock:
            victims, self.conns = self.conns, []
        for conn in victims:
            _abort(conn)
        return len(victims)

    def close(self) -> None:
        self.stop.set()
        self.loop.close()
        for conn in self.conns:
            conn.close()
