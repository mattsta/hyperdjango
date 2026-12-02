"""The start of a PostgreSQL session, as a scripted stand-in server reads it.

The native driver opens every TCP connection the way libpq does with its
default ``sslmode=prefer``: an SSLRequest first, then -- once the server says
``N`` (no TLS here) -- the StartupMessage on the same socket. A stand-in that
speaks only clear text answers the request exactly as a PostgreSQL server
with ``ssl = off`` does; :func:`read_startup_packet` does that and returns the
StartupMessage body, so every stand-in reads the same session start.

:func:`clear_text_server` is the smallest such stand-in: it answers every
SSLRequest ``N`` and ends the session there. For checks that a client asking
for TLS (``sslmode=require``) refuses a server without it by name -- checked
against a server KNOWN to have no TLS, rather than against whatever the host's
PostgreSQL is configured with (CI's has TLS on).
"""

import socket
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from hyperdjango.enums import StrEnum
from hyperdjango.threadstart import platform_thread

#: The protocol code of an SSLRequest (1234 << 16 | 5679).
SSL_REQUEST_CODE: Final = 80877103
#: The protocol code of a GSSENCRequest (1234 << 16 | 5680).
GSSENC_REQUEST_CODE: Final = 80877104
#: How long the stand-in's accept waits before checking whether to stop.
_ACCEPT_POLL_S: Final = 0.1
#: How long one stand-in session may take to send its first packets.
_SESSION_TIMEOUT_S: Final = 5.0


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            return data
        data += chunk
    return data


def read_startup_packet(conn: socket.socket) -> bytes | None:
    """The StartupMessage the client sends, its length word excluded; ``None``
    when the client closed first. An SSLRequest (or GSSENCRequest) before it
    is answered ``N``, as a server without TLS answers it."""
    while True:
        head = _recv_exact(conn, 4)
        if len(head) < 4:
            return None
        (length,) = struct.unpack("!i", head)
        body = _recv_exact(conn, length - 4)
        if len(body) < length - 4:
            return None
        if length == 8:
            (code,) = struct.unpack("!i", body)
            if code in (SSL_REQUEST_CODE, GSSENC_REQUEST_CODE):
                conn.sendall(b"N")
                continue
        return body


def _serve_clear_text(listener: socket.socket, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        with conn:
            conn.settimeout(_SESSION_TIMEOUT_S)
            try:
                read_startup_packet(conn)
            except OSError:
                # A session the client abandons mid-packet just ends here;
                # the stand-in only ever answers the SSL negotiation.
                continue


@contextmanager
def clear_text_server() -> Iterator[int]:
    """A listener on 127.0.0.1 that answers every SSLRequest ``N`` -- as a
    PostgreSQL server with ``ssl = off`` does -- then closes the session.
    Yields its port; stops and closes when the block ends."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(_ACCEPT_POLL_S)
    stop = threading.Event()

    def serve() -> None:
        _serve_clear_text(listener, stop)

    thread = platform_thread(serve, name="clear-text-pg")
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join()
        listener.close()


def closed_loopback_port() -> int:
    """A loopback TCP port nothing listens on: bound, then released. What a
    connect to it meets depends on the host -- :func:`closed_port_answer`
    asks."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ClosedPortAnswer(StrEnum):
    """How this host answers a connect to a closed loopback port.

    A host answers with a reset and the connect fails (REFUSED), unless a
    firewall drops the SYN (macOS stealth mode, a packet filter) and the
    connect runs out its time (DROPPED). Neither is a defect of the code under
    test, so a check of what a client reports for a closed port expects the
    host's own answer, read by :func:`closed_port_answer` -- never one answer
    assumed for every host. (GitHub's macOS runners REFUSE: a CI connect
    there reported ConnectionTimedOut because the driver named its last,
    deadline-cut attempt instead of the refusals before it -- a driver defect,
    fixed in ``pg/pool.zig`` ``reportedConnectError``, not a host trait.)
    """

    REFUSED = "refused"
    DROPPED = "dropped"

    @property
    def driver_error(self) -> str:
        """The native driver's error name for this answer (``err=<name>``)."""
        return _DRIVER_ERROR[self]

    @property
    def driver_reason(self) -> str:
        """The ``connect_failures`` reason the driver counts this answer under."""
        return _DRIVER_REASON[self]


_DRIVER_ERROR: Final = frozendict(
    {
        ClosedPortAnswer.REFUSED: "ConnectionRefused",
        ClosedPortAnswer.DROPPED: "ConnectionTimedOut",
    }
)
_DRIVER_REASON: Final = frozendict(
    {ClosedPortAnswer.REFUSED: "refused", ClosedPortAnswer.DROPPED: "timeout"}
)
#: How long the probe waits before calling an unanswered connect DROPPED.
_PROBE_TIMEOUT_S: Final = 1.0


def closed_port_answer(port: int) -> ClosedPortAnswer:
    """Connect a plain socket to loopback ``port`` and say what came back.

    Raises when the connect succeeds (something listens there, so the port is
    not closed); any other failure propagates as itself."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(_PROBE_TIMEOUT_S)
        try:
            probe.connect(("127.0.0.1", port))
        except ConnectionRefusedError:
            return ClosedPortAnswer.REFUSED
        except TimeoutError:
            return ClosedPortAnswer.DROPPED
    raise RuntimeError(f"127.0.0.1:{port} accepted a connection: it is not closed")


__all__ = [
    "GSSENC_REQUEST_CODE",
    "SSL_REQUEST_CODE",
    "ClosedPortAnswer",
    "clear_text_server",
    "closed_loopback_port",
    "closed_port_answer",
    "read_startup_packet",
]
