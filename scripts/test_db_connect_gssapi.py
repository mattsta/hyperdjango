"""The native driver authenticates and encrypts with GSSAPI (Kerberos), as
libpq does.

What was missing: the driver refused ``krbsrvname``, ``gsslib``,
``gssdelegation`` and ``gssencmode=require`` by name and answered a server's
AuthenticationGSS with "not supported" -- a deployment whose PostgreSQL
authenticates with Kerberos (``gss`` in pg_hba.conf, ``hostgssenc``) could not
be reached at all, though the original PyJobby reached it through asyncpg.

What this proves, in two halves.

Against REAL Kerberos -- a throwaway MIT KDC this file starts on a registry
port (``krb5kdc`` / ``kdb5_util`` / ``kadmin.local``), a client ticket from
``kinit`` in a file credential cache, and a throwaway PostgreSQL cluster with
``krb_server_keyfile`` and ``hostgssenc`` / ``hostnogssenc`` lines -- each
fact read back from the SERVER (``pg_stat_gssapi``):

- ``gssencmode=require`` and the default ``prefer`` give a GSS-encrypted,
  GSS-authenticated session for the ticket's principal; ``disable`` takes the
  AuthenticationGSS exchange in clear text;
- ``krbsrvname`` names the service principal (a second one in the keytab
  works, an unknown one is refused with the KDC's reason);
  ``gssdelegation=1`` delegates the credentials and the default does not;
- results and statements far larger than one GSS packet cross intact, and a
  running statement is cancelled over GSS encryption;
- under ``prefer`` a GSS-encrypted session the server refuses is retried
  without GSS (and authenticates by password); with no credential cache
  ``prefer`` asks for nothing and ``require`` is refused by name; ``require``
  on a Unix socket is refused by name; a host whose GSSAPI library is missing
  (``_test_gss_mechanism("missing")``) connects under ``prefer`` and is
  refused by name where GSSAPI is needed.

Against a scripted stand-in server driving the in-process stand-in mechanism
(``_test_gss_mechanism("fake")``), which needs no KDC and so always runs: the
principal and flags the driver asks for, the packet framing in both
directions (every client packet within PQ_GSS_MAX_PACKET_SIZE, a statement
spanning several, a server packet at exactly the limit read), the
AuthenticationGSS / SSPI / GSSContinue exchange over several rounds, and the
hostile peers: a packet one byte over the limit, a handshake token one byte
over its limit, an AuthenticationGSSContinue token one byte over, a packet
without confidentiality, AuthenticationOk before the exchange completed, an
error inside the exchange (named, and retried without GSS under ``prefer``),
a server that answers ``N`` (refused under ``require``, the same socket used
under ``prefer``), and servers that never answer the GSSENCRequest or the
exchange -- each a named error inside the connect budget, never a hang.

The real-Kerberos half needs MIT Kerberos's KDC tools and a PostgreSQL built
with GSSAPI; without them it prints which tool is missing and runs only the
stand-in half. The KDC and cluster are stopped on every exit path.

Peak RSS: 160 MB measured (ReleaseFast and Debug); this process only, the KDC
and the cluster run as their own processes.

Run: uv run hyper-test db_connect_gssapi
"""

# hyper-test: unit
# hyper-test-concurrency: low

from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg_standin import (  # noqa: E402
    AUTH_OK,
    BIND_COMPLETE,
    CLOSE_COMPLETE,
    KEY_DATA,
    NO_PARAMS,
    PARAM,
    PARSE_COMPLETE,
    READY,
    _data_row,
    _msg,
    _result_formats,
    _row_description,
)
from e2e_helper import TEST_PORTS  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_cancel,
    _db_cancel_begin,
    _db_cancel_end,
    _db_close_pool,
    _db_configure,
    _db_mark_per_op_thread,
    _db_query,
    _dsn_parse,
    _test_gss_mechanism,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.acceptloop import AcceptLoop  # noqa: E402
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.pgactivity import (  # noqa: E402
    BackendMatch,
    count_backends_on_pool,
)
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    COMMAND_TIMEOUT_S,
    Cluster,
    common_conf,
    initdb,
    make_socket_dir,
    pg_bindir,
    remove_work,
    run,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.testkit.pgwire import (  # noqa: E402
    GSSENC_REQUEST_CODE,
    SSL_REQUEST_CODE,
)

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "logs" / "pg_gss"
SOCKET_DIR = socket_dir(WORK)
KDC_DIR = WORK / "kdc"
REALM = "HD.TEST"
#: The name the server's principals are made for. Connections go to 127.0.0.1
#: by ``hostaddr``; the principal is built from the host NAME, as libpq does.
PG_HOST = "pg.hd.test"
CLIENT = "hdgss"
PASSWORD = "hd-gss-test-pw"
DB = "hdgss"
SUPERUSER = "hdgsssu"
#: The connect budget every check gives a pool (ms).
BUDGET_MS = 8000
#: How long a stalled-peer check gives the connect (ms).
STALL_BUDGET_MS = 900

#: PQ_GSS_MAX_PACKET_SIZE and the token limits (zig/src/pg/gss.zig).
MAX_PACKET = 16384
MAX_PACKET_PAYLOAD = MAX_PACKET - 4
MAX_TOKEN = 65536 - 4
#: The flags the driver asks for on a GSS-encrypted connection (mutual,
#: replay, sequence, confidentiality, integrity) and in authentication
#: (mutual); delegation adds 1.
ENC_FLAGS = 2 | 4 | 8 | 16 | 32
AUTH_FLAGS = 2


# ── connecting ──────────────────────────────────────────────────────────────


def session_rows(
    target: str, sql: str, budget_ms: int = BUDGET_MS
) -> list[tuple] | str:
    """The rows ``sql`` returns on a pool built from ``target``, or the error
    the connect (or the statement) raised."""
    try:
        handle = _db_configure(target, 1, budget_ms, 0, None, None, 1, None)
    except (RuntimeError, ValueError, OSError) as exc:
        return f"{type(exc).__name__}: {exc}"
    try:
        return _db_query(handle, sql, [])
    except (RuntimeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        _db_close_pool(handle)


def refused(got: list[tuple] | str, *needles: str) -> bool:
    return isinstance(got, str) and all(n in got for n in needles)


@contextmanager
def env(name: str, value: str | None) -> Iterator[None]:
    old = os.environ.get(name)
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old


@contextmanager
def mechanism(mode: str) -> Iterator[None]:
    before = _test_gss_mechanism(mode)
    try:
        yield
    finally:
        _test_gss_mechanism(before)


# ── the stand-in server ─────────────────────────────────────────────────────


def recv_exact(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise ConnectionError("peer closed")
        data += chunk
    return data


def frame(token: bytes) -> bytes:
    return struct.pack("!I", len(token)) + token


@dataclass(slots=True)
class Wire:
    """The server's side of one connection: clear text, or the stand-in
    mechanism's packets (``W`` + plaintext) once ``gss`` is set."""

    conn: socket.socket
    gss: bool = False
    #: Plaintext bytes per packet the server sends.
    packet_plain: int = MAX_PACKET_PAYLOAD - 1
    pending: bytes = b""
    #: The total size (length word included) of every packet the client sent.
    client_packets: list[int] = field(default_factory=list)

    def recv(self, n: int) -> bytes:
        if not self.gss:
            return recv_exact(self.conn, n)
        while len(self.pending) < n:
            (length,) = struct.unpack("!I", recv_exact(self.conn, 4))
            token = recv_exact(self.conn, length)
            self.client_packets.append(length + 4)
            if token[:1] != b"W":
                raise ConnectionError(f"client packet not wrapped: {token[:8]!r}")
            self.pending += token[1:]
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def send(self, data: bytes) -> None:
        if not self.gss:
            self.conn.sendall(data)
            return
        for i in range(0, len(data), self.packet_plain):
            self.conn.sendall(frame(b"W" + data[i : i + self.packet_plain]))


def read_request_code(conn: socket.socket) -> int:
    """The code of the 8-byte request a connection opens with (SSLRequest,
    GSSENCRequest), or -1 for a StartupMessage (left unread past its length)."""
    head = recv_exact(conn, 8)
    length, code = struct.unpack("!ii", head)
    return code if length == 8 else -1


def read_startup(wire: Wire) -> bytes:
    """The StartupMessage body on ``wire``; SSLRequest and GSSENCRequest in
    clear text are answered ``N`` first."""
    while True:
        (length,) = struct.unpack("!i", wire.recv(4))
        body = wire.recv(length - 4)
        if length == 8 and struct.unpack("!i", body)[0] in (
            SSL_REQUEST_CODE,
            GSSENC_REQUEST_CODE,
        ):
            wire.conn.sendall(b"N")
            continue
        return body


def serve_statements(wire: Wire, greeting: bytes = AUTH_OK) -> None:
    """Greet (``greeting``, then ParameterStatus, BackendKeyData,
    ReadyForQuery) and answer every extended-protocol statement with one row:
    the length of the SQL text, as an int4."""
    wire.send(greeting + PARAM + KEY_DATA + READY)
    formats: list[int] = []
    pending = b""
    sql_len = 0
    while True:
        kind = wire.recv(1)
        (length,) = struct.unpack("!i", wire.recv(4))
        body = wire.recv(length - 4)
        match kind:
            case b"P":
                sql_len = len(body.split(b"\x00")[1])
                pending += PARSE_COMPLETE
            case b"D":
                pending += NO_PARAMS + _row_description(1)
            case b"B":
                formats = _result_formats(body)
                pending += BIND_COMPLETE
            case b"E":
                pending += _data_row((sql_len,), formats) + _msg(b"C", b"SELECT 1\x00")
            case b"C":
                pending += CLOSE_COMPLETE
            case b"S":
                wire.send(pending + READY)
                pending = b""
            case b"X":
                return


def gss_handshake(
    conn: socket.socket, tokens: list[bytes], replies: list[bytes]
) -> None:
    """After `G`: read one client token per reply and answer it, recording
    each client token in ``tokens``."""
    for reply in replies:
        (length,) = struct.unpack("!I", recv_exact(conn, 4))
        tokens.append(recv_exact(conn, length))
        conn.sendall(reply)


@dataclass(slots=True)
class Peer:
    """A loopback stand-in running ``behaviour`` on every connection, which
    records what it saw in ``seen``."""

    behaviour: Callable[[Peer, socket.socket], None]
    seen: list[object] = field(default_factory=list)
    connections: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    noted: threading.Condition = field(init=False)
    loop: AcceptLoop = field(init=False)

    def __post_init__(self) -> None:
        self.noted = threading.Condition(self.lock)
        self.loop = AcceptLoop(on_accept=self._accepted)

    def items(self, kind: str) -> list[object]:
        with self.lock:
            return [
                item[1]
                for item in self.seen
                if isinstance(item, tuple) and item[0] == kind
            ]

    def settle(self, timeout_s: float = 10.0) -> None:
        """Wait until every connection served so far has noted the packets
        its client sent (the server thread notes them when the client closes,
        which can come after the client's call returned)."""
        with self.noted:
            self.noted.wait_for(
                lambda: (
                    sum(
                        1
                        for item in self.seen
                        if isinstance(item, tuple) and item[0] == "client_packets"
                    )
                    >= self.connections
                ),
                timeout_s,
            )

    def reset(self) -> None:
        self.settle()
        with self.lock:
            self.seen.clear()
            self.connections = 0

    @property
    def port(self) -> int:
        return self.loop.port

    def url(self, host: str = "standin.hd.test", **params: str) -> str:
        params.setdefault("hostaddr", "127.0.0.1")
        query = "&".join(f"{k}={v}" for k, v in params.items())
        return f"postgresql://standin@{host}:{self.port}/standin?{query}"

    def note(self, item: object) -> None:
        with self.noted:
            self.seen.append(item)
            self.noted.notify_all()

    def _accepted(self, conn: socket.socket) -> None:
        with self.lock:
            self.connections += 1
        conn.settimeout(10)
        threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                self.behaviour(self, conn)
            except OSError, ConnectionError, struct.error:
                return

    def close(self) -> None:
        self.loop.close()


ACCEPT = frame(b"FAKE-GSS-ACCEPT")


def enc_session(
    packet_plain: int = MAX_PACKET_PAYLOAD - 1, big_param: int = 0
) -> Callable[[Peer, socket.socket], None]:
    """GSS encryption, then a session over it: the client token recorded,
    the server's packets ``packet_plain`` plaintext bytes each, and a
    ParameterStatus of ``big_param`` bytes in the greeting."""

    def behaviour(peer: Peer, conn: socket.socket) -> None:
        code = read_request_code(conn)
        peer.note(("request", code))
        if code != GSSENC_REQUEST_CODE:
            return
        conn.sendall(b"G")
        tokens: list[bytes] = []
        gss_handshake(conn, tokens, [ACCEPT])
        peer.note(("token", tokens[0]))
        wire = Wire(conn, gss=True, packet_plain=packet_plain)
        startup = read_startup(wire)
        peer.note(("startup", startup))
        greeting = AUTH_OK
        if big_param:
            greeting += _msg(b"S", b"hd_big\x00" + b"x" * big_param + b"\x00")
        try:
            serve_statements(wire, greeting)
        finally:
            peer.note(("client_packets", list(wire.client_packets)))

    return behaviour


def enc_answer_n(peer: Peer, conn: socket.socket) -> None:
    """`N` to the GSSENCRequest, then a clear-text session on the same socket."""
    code = read_request_code(conn)
    peer.note(("request", code))
    if code in (GSSENC_REQUEST_CODE, SSL_REQUEST_CODE):
        conn.sendall(b"N")
    else:
        return
    wire = Wire(conn)
    read_startup(wire)
    serve_statements(wire)


def enc_then(
    after: Callable[[socket.socket], None],
) -> Callable[[Peer, socket.socket], None]:
    """`G` and an accepted exchange, then ``after`` on the raw socket."""

    def behaviour(peer: Peer, conn: socket.socket) -> None:
        if read_request_code(conn) != GSSENC_REQUEST_CODE:
            return
        conn.sendall(b"G")
        gss_handshake(conn, [], [ACCEPT])
        after(conn)

    return behaviour


def exchange_reply(reply: bytes) -> Callable[[Peer, socket.socket], None]:
    """`G`, then ``reply`` to the client's first token; hold the socket."""

    def behaviour(peer: Peer, conn: socket.socket) -> None:
        if read_request_code(conn) != GSSENC_REQUEST_CODE:
            return
        conn.sendall(b"G")
        gss_handshake(conn, [], [reply])
        hold(conn)

    return behaviour


def exchange_error_then_plain(peer: Peer, conn: socket.socket) -> None:
    """An ErrorResponse inside the GSS exchange; any later connection gets a
    clear-text session (recording how it opened)."""
    code = read_request_code(conn)
    peer.note(("request", code))
    if code == GSSENC_REQUEST_CODE:
        conn.sendall(b"G")
        recv_exact(conn, struct.unpack("!I", recv_exact(conn, 4))[0])
        body = b"SFATAL\x00C28000\x00Mno pg_hba.conf entry for GSS\x00\x00"
        conn.sendall(_msg(b"E", body))
        return
    if code == SSL_REQUEST_CODE:
        conn.sendall(b"N")
    wire = Wire(conn)
    read_startup(wire)
    serve_statements(wire)


def hold(conn: socket.socket, stop_after_s: float = 8.0) -> None:
    deadline = time.monotonic() + stop_after_s
    while time.monotonic() < deadline:
        try:
            if not conn.recv(4096):
                return
        except TimeoutError:
            continue


def never_answers(peer: Peer, conn: socket.socket) -> None:
    read_request_code(conn)
    hold(conn)


def g_then_silent(peer: Peer, conn: socket.socket) -> None:
    read_request_code(conn)
    conn.sendall(b"G")
    hold(conn)


def auth_exchange(
    kind: int, replies: list[bytes], then: bytes | None = AUTH_OK
) -> Callable[[Peer, socket.socket], None]:
    """Clear text; the server asks for GSSAPI (``kind`` 7) or SSPI (9) and
    answers each GSSResponse with the next of ``replies`` (each a whole
    message); ``then`` follows the last (None: hold)."""

    def behaviour(peer: Peer, conn: socket.socket) -> None:
        code = read_request_code(conn)
        peer.note(("request", code))
        if code == -1:
            return
        conn.sendall(b"N")
        wire = Wire(conn)
        read_startup(wire)
        wire.send(_msg(b"R", struct.pack("!i", kind)))
        for reply in replies:
            if wire.recv(1) != b"p":
                return
            (length,) = struct.unpack("!i", wire.recv(4))
            peer.note(("token", wire.recv(length - 4)))
            wire.send(reply)
        if then is None:
            hold(conn)
            return
        serve_statements(wire, then)

    return behaviour


def gss_continue(token: bytes) -> bytes:
    return _msg(b"R", struct.pack("!i", 8) + token)


def stand_in(results: dict[str, Peer]) -> None:
    print("\n── stand-in server, stand-in mechanism (no KDC) ──")
    with mechanism("fake"):
        stand_in_encryption(results)
        stand_in_hostile(results)
        stand_in_auth(results)
    stand_in_refusals()


def stand_in_encryption(results: dict[str, Peer]) -> None:
    peer = Peer(enc_session(packet_plain=7, big_param=3 * MAX_PACKET))
    results["enc"] = peer
    try:
        big_sql = "SELECT " + "1+" * 30000 + "1"
        got = session_rows(peer.url(), f"SELECT '{'y' * 9}'")
        check(
            "GSS encryption (prefer, the default) carries a session",
            got == [(18,)],
            got,
        )
        tokens = peer.items("token")
        check(
            "the driver asks for GSS encryption first and names krbsrvname@host from the host NAME, not the hostaddr",
            tokens[:1]
            == [
                f"FAKE-GSS-INIT name=postgres@standin.hd.test flags={ENC_FLAGS}".encode()
            ],
            tokens,
        )
        startups = peer.items("startup")
        check(
            "the StartupMessage travels inside the GSS packets",
            bool(startups)
            and isinstance(startups[0], bytes)
            and b"user\x00standin\x00" in startups[0],
            startups[:1],
        )
        peer.reset()
        got = session_rows(peer.url(), big_sql)
        check(
            "a statement of 60 KB crosses as several packets",
            got == [(len(big_sql),)],
            got,
        )
        peer.settle()
        sizes = [
            s
            for packets in peer.items("client_packets")
            if isinstance(packets, list)
            for s in packets
        ]
        check(
            "every packet the driver sends is within PQ_GSS_MAX_PACKET_SIZE, and the large one used several",
            bool(sizes)
            and max(sizes) <= MAX_PACKET
            and sum(1 for s in sizes if s == MAX_PACKET) >= 3,
            (max(sizes) if sizes else None, len(sizes)),
        )
        peer.reset()
        got = session_rows(
            peer.url(gssencmode="require", gssdelegation="1", krbsrvname="custom"),
            "SELECT 1",
        )
        tokens = peer.items("token")
        check(
            "krbsrvname names the service, gssdelegation=1 asks for delegation",
            got == [(8,)]
            and tokens[:1]
            == [
                f"FAKE-GSS-INIT name=custom@standin.hd.test flags={ENC_FLAGS | 1}".encode()
            ],
            (got, tokens),
        )
        peer.reset()
        got = session_rows(
            f"postgresql://standin@/standin?hostaddr=127.0.0.1&port={peer.port}&gssencmode=require",
            "SELECT 1",
        )
        tokens = peer.items("token")
        check(
            "a hostaddr-only target names the principal by the address, as libpq's PQhost",
            got == [(8,)]
            and tokens[:1]
            == [f"FAKE-GSS-INIT name=postgres@127.0.0.1 flags={ENC_FLAGS}".encode()],
            (got, tokens),
        )
    finally:
        peer.close()

    # channel_binding=require: GSS encryption can never carry the binding, so
    # it is not asked for even with credentials (the clear-text session that
    # follows is then refused for authenticating without SCRAM).
    cb_peer = Peer(enc_answer_n)
    try:
        got = session_rows(cb_peer.url(channel_binding="require"), "SELECT 1")
        codes = cb_peer.items("request")
        check(
            "channel_binding=require never asks for GSS encryption",
            GSSENC_REQUEST_CODE not in codes and refused(got, "ChannelBindingRequired"),
            (got, codes),
        )
    finally:
        cb_peer.close()

    # A server packet of exactly the limit is read (the greeting fills it).
    at_limit = Peer(
        enc_session(packet_plain=MAX_PACKET_PAYLOAD - 1, big_param=2 * MAX_PACKET)
    )
    try:
        got = session_rows(at_limit.url(gssencmode="require"), "SELECT 1")
        check(
            "a server packet of exactly PQ_GSS_MAX_PACKET_SIZE is read",
            got == [(8,)],
            got,
        )
    finally:
        at_limit.close()

    n_peer = Peer(enc_answer_n)
    try:
        got = session_rows(n_peer.url(), "SELECT 1")
        codes = n_peer.items("request")
        check(
            "prefer: a server that answers N keeps the same connection for the next method",
            got == [(8,)]
            and codes == [GSSENC_REQUEST_CODE]
            and n_peer.connections == 1,
            (got, codes, n_peer.connections),
        )
        got = session_rows(n_peer.url(gssencmode="require"), "SELECT 1")
        check(
            "require: a server that answers N is refused by name",
            refused(got, "GssRefusedByServer", "gssencmode=require"),
            got,
        )
        with n_peer.lock:
            n_peer.seen.clear()
        got = session_rows(n_peer.url(gssencmode="disable"), "SELECT 1")
        codes = n_peer.items("request")
        check(
            "disable: no GSSENCRequest is sent",
            got == [(8,)] and GSSENC_REQUEST_CODE not in codes,
            (got, codes),
        )
    finally:
        n_peer.close()


def oversize_packet(conn: socket.socket) -> None:
    # The client's wrapped StartupMessage, then a packet header one over.
    (length,) = struct.unpack("!I", recv_exact(conn, 4))
    recv_exact(conn, length)
    conn.sendall(struct.pack("!I", MAX_PACKET_PAYLOAD + 1))
    hold(conn)


def unconfidential_packet(conn: socket.socket) -> None:
    (length,) = struct.unpack("!I", recv_exact(conn, 4))
    recv_exact(conn, length)
    conn.sendall(frame(b"P" + AUTH_OK))
    hold(conn)


def stand_in_hostile(results: dict[str, Peer]) -> None:
    peers: list[Peer] = []
    try:
        cases: list[
            tuple[str, Callable[[Peer, socket.socket], None], tuple[str, ...]]
        ] = [
            (
                "a server packet one byte over PQ_GSS_MAX_PACKET_SIZE is refused by name, not read",
                enc_then(oversize_packet),
                ("GssPacketTooLarge", f"{MAX_PACKET_PAYLOAD + 1} bytes"),
            ),
            (
                "a packet without confidentiality is refused",
                enc_then(unconfidential_packet),
                ("GssNotConfidential",),
            ),
            (
                "a handshake token one byte over its limit is refused by name, not read",
                exchange_reply(struct.pack("!I", MAX_TOKEN + 1)),
                ("GssTokenTooLarge", f"{MAX_TOKEN + 1} bytes"),
            ),
            (
                "a handshake token at the limit is read and handed to the mechanism (which refuses it)",
                exchange_reply(frame(b"x" * MAX_TOKEN)),
                ("GssInitFailed", "fake GSSAPI mechanism"),
            ),
            (
                "an error inside the exchange is named with the server's message",
                exchange_error_then_plain,
                ("GssHandshakeFailed", "no pg_hba.conf entry for GSS"),
            ),
        ]
        for name, behaviour, needles in cases:
            peer = Peer(behaviour)
            peers.append(peer)
            got = session_rows(peer.url(gssencmode="require"), "SELECT 1")
            check(name, refused(got, *needles), got)

        fallback = Peer(exchange_error_then_plain)
        peers.append(fallback)
        got = session_rows(fallback.url(), "SELECT 1")
        codes = fallback.items("request")
        check(
            "prefer: an exchange the server refuses is retried without GSS on a new connection",
            got == [(8,)]
            and codes[:1] == [GSSENC_REQUEST_CODE]
            and GSSENC_REQUEST_CODE not in codes[1:],
            (got, codes),
        )

        silent = Peer(never_answers)
        g_silent = Peer(g_then_silent)
        peers += [silent, g_silent]
        # GssTimedOut is raised by the deadline itself, and the connect's
        # accounting names the budget it was given.
        got = session_rows(
            silent.url(gssencmode="require"), "SELECT 1", STALL_BUDGET_MS
        )
        check(
            "a server that never answers the GSSENCRequest ends the connect at its budget",
            refused(got, "GssTimedOut", "GSSENCRequest", f"budget {STALL_BUDGET_MS}ms"),
            got,
        )
        got = session_rows(
            g_silent.url(gssencmode="require"), "SELECT 1", STALL_BUDGET_MS
        )
        check(
            "an exchange the server never continues ends the connect at its budget",
            refused(
                got, "GssTimedOut", "GSSAPI exchange", f"budget {STALL_BUDGET_MS}ms"
            ),
            got,
        )
    finally:
        for peer in peers:
            peer.close()


def stand_in_auth(results: dict[str, Peer]) -> None:
    peers: list[Peer] = []
    try:
        rounds = Peer(
            auth_exchange(
                7,
                [gss_continue(b"FAKE-GSS-MORE"), gss_continue(b"FAKE-GSS-ACCEPT")],
            )
        )
        peers.append(rounds)
        got = session_rows(rounds.url(gssencmode="disable"), "SELECT 1")
        tokens = rounds.items("token")
        check(
            "AuthenticationGSS: tokens go out as GSSResponse and GSSContinue tokens come back, over several rounds",
            got == [(8,)]
            and tokens
            == [
                f"FAKE-GSS-INIT name=postgres@standin.hd.test flags={AUTH_FLAGS}".encode(),
                b"FAKE-GSS-MORE-ACK",
            ],
            (got, tokens),
        )
        sspi = Peer(auth_exchange(9, [gss_continue(b"FAKE-GSS-ACCEPT")]))
        peers.append(sspi)
        got = session_rows(
            sspi.url(gssencmode="disable", gssdelegation="1"), "SELECT 1"
        )
        tokens = sspi.items("token")
        check(
            "AuthenticationSSPI is answered through GSSAPI (libpq without SSPI), with delegation when asked",
            got == [(8,)]
            and tokens
            == [
                f"FAKE-GSS-INIT name=postgres@standin.hd.test flags={AUTH_FLAGS | 1}".encode()
            ],
            (got, tokens),
        )
        early = Peer(auth_exchange(7, [AUTH_OK + PARAM + KEY_DATA + READY], then=None))
        peers.append(early)
        got = session_rows(early.url(gssencmode="disable"), "SELECT 1")
        check(
            "AuthenticationOk before the exchange authenticated the server is refused",
            refused(got, "GssMutualAuthIncomplete"),
            got,
        )
        over = Peer(auth_exchange(7, [gss_continue(b"x" * (MAX_TOKEN + 1))], then=None))
        peers.append(over)
        got = session_rows(over.url(gssencmode="disable"), "SELECT 1")
        check(
            "an AuthenticationGSSContinue token one byte over the limit is refused by name",
            refused(got, "GssTokenTooLarge", f"{MAX_TOKEN + 1} bytes"),
            got,
        )
        at = Peer(auth_exchange(7, [gss_continue(b"x" * MAX_TOKEN)], then=None))
        peers.append(at)
        got = session_rows(at.url(gssencmode="disable"), "SELECT 1")
        check(
            "an AuthenticationGSSContinue token at the limit reaches the mechanism",
            refused(got, "GssInitFailed", "fake GSSAPI mechanism"),
            got,
        )
        with mechanism("missing"):
            got = session_rows(rounds.url(gssencmode="disable"), "SELECT 1")
            check(
                "a host with no GSSAPI library refuses a server's AuthenticationGSS by name",
                refused(got, "GssUnavailable", "no GSSAPI library"),
                got,
            )
            plain = Peer(enc_answer_n)
            peers.append(plain)
            got = session_rows(plain.url(), "SELECT 1")
            codes = plain.items("request")
            check(
                "prefer on a host with no GSSAPI library asks for nothing and connects",
                got == [(8,)] and GSSENC_REQUEST_CODE not in codes,
                (got, codes),
            )
            got = session_rows(plain.url(gssencmode="require"), "SELECT 1")
            check(
                "require on a host with no GSSAPI library is refused by name",
                refused(got, "GssUnavailable"),
                got,
            )
        with mechanism("fake-no-credentials"):
            plain = Peer(enc_answer_n)
            peers.append(plain)
            got = session_rows(plain.url(), "SELECT 1")
            codes = plain.items("request")
            check(
                "prefer with no credential cache asks for nothing and connects",
                got == [(8,)] and GSSENC_REQUEST_CODE not in codes,
                (got, codes),
            )
            got = session_rows(plain.url(gssencmode="require"), "SELECT 1")
            check(
                "require with no credential cache is refused by name",
                refused(got, "GssNoCredentials", "kinit"),
                got,
            )
    finally:
        for peer in peers:
            peer.close()


def stand_in_refusals() -> None:
    target = _dsn_parse("postgresql://u@h/db")
    check(
        "a URL naming no GSSAPI parameter reads libpq's defaults",
        (target["gssencmode"], target["krbsrvname"], target["gssdelegation"])
        == ("prefer", "postgres", False),
        target,
    )
    target = _dsn_parse(
        "postgresql://u@h/db?gssencmode=require&krbsrvname=svc&gsslib=gssapi&gssdelegation=1"
    )
    check(
        "the GSSAPI parameters are read",
        (target["gssencmode"], target["krbsrvname"], target["gssdelegation"])
        == ("require", "svc", True),
        target,
    )
    for url, needle in (
        ("postgresql://u@h/db?gsslib=sspi", "'gsslib'"),
        ("postgresql://u@h/db?krbsrvname=" + "s" * 64, "'krbsrvname'"),
        ("postgresql://u@h/db?krbsrvname=a@b", "'krbsrvname'"),
        (
            "postgresql://u@h/db?gssencmode=require&channel_binding=require",
            "'gssencmode'",
        ),
    ):
        try:
            _dsn_parse(url)
            got = "accepted"
        except ValueError as exc:
            got = str(exc)
        check(f"refused by name: {url.split('?', 1)[1][:40]}", needle in got, got)
    got = session_rows(
        f"postgresql://u@/db?host={SOCKET_DIR}&gssencmode=require",
        "SELECT 1",
        STALL_BUDGET_MS,
    )
    check(
        "require on a Unix-domain socket is refused by name",
        refused(got, "GssEncryptionUnixSocket"),
        got,
    )


# ── real Kerberos ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class KrbTools:
    krb5kdc: Path
    kdb5_util: Path
    kadmin_local: Path
    kinit: Path


#: Where MIT Kerberos's tools are looked for: Homebrew (Apple silicon, Intel),
#: then the Linux layout. macOS's own /usr/bin/kinit is Heimdal's, whose flags
#: differ; the KDC tools come with their own kinit.
KRB_PREFIXES = (
    Path("/opt/homebrew/opt/krb5"),
    Path("/usr/local/opt/krb5"),
    Path("/usr"),
)


def find_krb_tools() -> KrbTools | str:
    """MIT Kerberos's KDC tools, or the name of the first one missing."""
    for prefix in KRB_PREFIXES:
        sbin, bin_ = prefix / "sbin", prefix / "bin"
        paths = (
            sbin / "krb5kdc",
            sbin / "kdb5_util",
            sbin / "kadmin.local",
            bin_ / "kinit",
        )
        if all(p.exists() for p in paths):
            return KrbTools(*paths)
    for name in ("krb5kdc", "kdb5_util", "kadmin.local"):
        if shutil.which(name) is None:
            return name
    return "kinit (MIT)"


def pg_has_gssapi(bindir: Path) -> bool:
    pg_config = bindir / "pg_config"
    if not pg_config.exists():
        return False
    out = subprocess.run(
        [str(pg_config), "--configure"],
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_S,
    )
    return "--with-gssapi" in out.stdout


@dataclass(slots=True)
class Kdc:
    tools: KrbTools
    port: int
    proc: subprocess.Popen[bytes] | None = None
    krb5_conf: Path = KDC_DIR / "krb5.conf"
    kdc_conf: Path = KDC_DIR / "kdc.conf"
    server_keytab: Path = KDC_DIR / "server.keytab"
    client_keytab: Path = KDC_DIR / "client.keytab"
    ccache: Path = KDC_DIR / "ccache"

    def env(self) -> dict[str, str]:
        # env-boundary: the Kerberos tools are handed this process's environment with their two configuration files named.
        return {
            **os.environ,
            "KRB5_CONFIG": str(self.krb5_conf),
            "KRB5_KDC_PROFILE": str(self.kdc_conf),
        }

    def create(self) -> None:
        KDC_DIR.mkdir(parents=True, exist_ok=True)
        self.krb5_conf.write_text(
            "[libdefaults]\n"
            f"  default_realm = {REALM}\n"
            "  dns_lookup_kdc = false\n  dns_lookup_realm = false\n"
            "  dns_canonicalize_hostname = false\n  rdns = false\n"
            "  forwardable = true\n  udp_preference_limit = 1\n"
            "[realms]\n"
            f"  {REALM} = {{\n    kdc = 127.0.0.1:{self.port}\n  }}\n"
            "[domain_realm]\n"
            f"  {PG_HOST} = {REALM}\n  .hd.test = {REALM}\n"
        )
        self.kdc_conf.write_text(
            "[kdcdefaults]\n"
            f"  kdc_listen = 127.0.0.1:{self.port}\n  kdc_tcp_listen = 127.0.0.1:{self.port}\n"
            "[realms]\n"
            f"  {REALM} = {{\n"
            f"    database_name = {KDC_DIR / 'principal'}\n"
            f"    key_stash_file = {KDC_DIR / 'stash'}\n"
            f"    acl_file = {KDC_DIR / 'kadm5.acl'}\n"
            "    max_life = 10h\n    max_renewable_life = 1d\n"
            "    supported_enctypes = aes256-cts-hmac-sha1-96:normal aes128-cts-hmac-sha1-96:normal\n"
            "  }\n"
            "[logging]\n"
            f"  kdc = FILE:{KDC_DIR / 'kdc.log'}\n"
        )
        (KDC_DIR / "kadm5.acl").write_text("")
        e = self.env()
        run(
            [
                str(self.tools.kdb5_util),
                "create",
                "-s",
                "-r",
                REALM,
                "-P",
                "hd-kdc-master",
            ],
            env=e,
        )
        for query in (
            f"addprinc -randkey {CLIENT}",
            f"addprinc -randkey postgres/{PG_HOST}",
            f"addprinc -randkey custom/{PG_HOST}",
            f"ktadd -k {self.client_keytab} {CLIENT}",
            f"ktadd -k {self.server_keytab} postgres/{PG_HOST} custom/{PG_HOST}",
        ):
            run([str(self.tools.kadmin_local), "-r", REALM, "-q", query], env=e)

    def start(self) -> None:
        log = (KDC_DIR / "krb5kdc.out").open("wb")
        self.proc = subprocess.Popen(
            [str(self.tools.krb5kdc), "-n", "-r", REALM],
            env=self.env(),
            stdout=log,
            stderr=log,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"krb5kdc exited {self.proc.returncode}: see {KDC_DIR / 'krb5kdc.out'}"
                )
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("krb5kdc did not listen within 15 s")

    def kinit(self) -> None:
        run(
            [
                str(self.tools.kinit),
                "-f",
                "-k",
                "-t",
                str(self.client_keytab),
                "-c",
                f"FILE:{self.ccache}",
                f"{CLIENT}@{REALM}",
            ],
            env=self.env(),
        )

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)


GSS_HBA = f"""\
local        all  all                   trust
hostgssenc   all  {CLIENT}  127.0.0.1/32  gss include_realm=0 krb_realm={REALM}
hostnogssenc all  {CLIENT}  127.0.0.1/32  gss include_realm=0 krb_realm={REALM}
hostgssenc   all  pwuser    127.0.0.1/32  reject
hostnogssenc all  pwuser    127.0.0.1/32  scram-sha-256
"""

SESSION_SQL = (
    "SELECT current_user::text, g.gss_authenticated, g.encrypted, COALESCE(g.principal, ''), "
    "g.credentials_delegated FROM pg_stat_gssapi g WHERE g.pid = pg_backend_pid()"
)


def gss_url(
    port: int, *, user: str = CLIENT, password: str | None = None, **params: str
) -> str:
    params.setdefault("hostaddr", "127.0.0.1")
    auth = f"{user}:{password}@" if password is not None else f"{user}@"
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"postgresql://{auth}{PG_HOST}:{port}/{DB}?{query}"


def real_kerberos(bindir: Path, tools: KrbTools) -> None:
    print(
        "\n── real Kerberos: MIT KDC, kinit ticket, PostgreSQL with krb_server_keyfile ──"
    )
    kdc = Kdc(tools, TEST_PORTS["krb5_kdc"])
    cluster = Cluster("gss", TEST_PORTS["pg_gss"], bindir, WORK, SOCKET_DIR, SUPERUSER)
    with (
        ExitStack() as stack,
        env("KRB5_CONFIG", str(kdc.krb5_conf)),
        env("KRB5CCNAME", f"FILE:{kdc.ccache}"),
    ):
        stack.callback(kdc.stop)
        stack.callback(cluster.stop)
        kdc.create()
        kdc.start()
        kdc.kinit()
        initdb(bindir, cluster.data, superuser=SUPERUSER, password=PASSWORD)
        common_conf(
            cluster.data,
            f"krb_server_keyfile = '{kdc.server_keytab}'\ngss_accept_delegation = on\n",
        )
        (cluster.data / "pg_hba.conf").write_text(GSS_HBA)
        cluster.start()
        cluster.psql(f"CREATE ROLE {CLIENT} LOGIN")
        cluster.psql(f"CREATE ROLE pwuser LOGIN PASSWORD '{PASSWORD}'")
        cluster.psql(f"CREATE DATABASE {DB}")
        port = cluster.port
        principal = f"{CLIENT}@{REALM}"

        got = session_rows(gss_url(port, gssencmode="require"), SESSION_SQL)
        check(
            "require: a GSS-encrypted session authenticated as the ticket's principal",
            got == [(CLIENT, True, True, principal, False)],
            got,
        )
        got = session_rows(gss_url(port), SESSION_SQL)
        check(
            "prefer (the default): GSS-encrypted when the process has a ticket",
            got == [(CLIENT, True, True, principal, False)],
            got,
        )
        got = session_rows(gss_url(port, gssencmode="disable"), SESSION_SQL)
        check(
            "disable: the AuthenticationGSS exchange in clear text authenticates the principal",
            got == [(CLIENT, True, False, principal, False)],
            got,
        )
        got = session_rows(
            gss_url(port, gssencmode="require", krbsrvname="custom"), SESSION_SQL
        )
        check(
            "krbsrvname names another service principal in the keytab (encrypted)",
            got == [(CLIENT, True, True, principal, False)],
            got,
        )
        got = session_rows(
            gss_url(port, gssencmode="disable", krbsrvname="custom"), SESSION_SQL
        )
        check(
            "krbsrvname in the authentication exchange",
            got == [(CLIENT, True, False, principal, False)],
            got,
        )
        got = session_rows(
            gss_url(port, gssencmode="require", krbsrvname="nosuch"), SESSION_SQL
        )
        check(
            "an unknown service principal is refused with the KDC's reason",
            refused(
                got, "GssInitFailed", "could not initiate the GSSAPI security context"
            ),
            got,
        )
        got = session_rows(
            gss_url(port, gssencmode="require", gssdelegation="1"), SESSION_SQL
        )
        check(
            "gssdelegation=1 delegates the credentials",
            got == [(CLIENT, True, True, principal, True)],
            got,
        )
        got = session_rows(
            gss_url(port, gssencmode="disable", gssdelegation="1"), SESSION_SQL
        )
        check(
            "gssdelegation=1 in the authentication exchange",
            got == [(CLIENT, True, False, principal, True)],
            got,
        )

        big = "z" * 70000
        got = session_rows(
            gss_url(port, gssencmode="require"),
            f"SELECT length('{big}'), repeat('q', 200000)",
        )
        check(
            "a 70 KB statement and a 200 KB result cross GSS encryption intact",
            isinstance(got, list) and got[0][0] == 70000 and got[0][1] == "q" * 200000,
            got if isinstance(got, str) else (got[0][0], len(got[0][1])),
        )

        cancel_over_gss(port)

        got = session_rows(gss_url(port, user="pwuser", password=PASSWORD), SESSION_SQL)
        check(
            "prefer: a GSS-encrypted session the server refuses is retried without GSS (and the password authenticates)",
            got == [("pwuser", False, False, "", False)],
            got,
        )
        got = session_rows(
            gss_url(port, user="pwuser", password=PASSWORD, gssencmode="require"),
            SESSION_SQL,
        )
        check(
            "require: the server's refusal of the GSS-encrypted session is the error",
            refused(got, "pg_hba.conf"),
            got,
        )

        with env("KRB5CCNAME", f"FILE:{KDC_DIR / 'no-such-ccache'}"):
            got = session_rows(
                gss_url(port, user="pwuser", password=PASSWORD), SESSION_SQL
            )
            check(
                "prefer with no credential cache connects without GSS",
                got == [("pwuser", False, False, "", False)],
                got,
            )
            got = session_rows(gss_url(port, gssencmode="require"), SESSION_SQL)
            check(
                "require with no credential cache is refused by name",
                refused(got, "GssNoCredentials"),
                got,
            )
            got = session_rows(gss_url(port, gssencmode="disable"), SESSION_SQL)
            check(
                "the server's AuthenticationGSS with no credential cache is refused with the library's reason",
                refused(got, "GssInitFailed"),
                got,
            )

        with mechanism("missing"):
            got = session_rows(
                gss_url(port, user="pwuser", password=PASSWORD), SESSION_SQL
            )
            check(
                "no GSSAPI library: prefer connects without GSS",
                got == [("pwuser", False, False, "", False)],
                got,
            )
            got = session_rows(gss_url(port, gssencmode="disable"), SESSION_SQL)
            check(
                "no GSSAPI library: the server's AuthenticationGSS is refused by name",
                refused(got, "GssUnavailable"),
                got,
            )


@dataclass(slots=True)
class Worker:
    handle: int
    sql: str
    token: int = 0
    began: threading.Event = field(default_factory=threading.Event)
    outcome: list[object] = field(default_factory=list)
    thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        _db_mark_per_op_thread()
        self.token = _db_cancel_begin()
        self.began.set()
        try:
            self.outcome.append(_db_query(self.handle, self.sql, []))
        except RuntimeError as exc:
            self.outcome.append(f"{type(exc).__name__}: {exc}")
        finally:
            _db_cancel_end()


def cancel_over_gss(port: int) -> None:
    handle = _db_configure(
        gss_url(port, gssencmode="require", application_name="hd_gss_cancel"),
        1,
        BUDGET_MS,
        0,
        None,
        None,
        1,
        None,
    )
    observer = _db_configure(
        gss_url(port, gssencmode="require"), 1, BUDGET_MS, 0, None, None, 1, None
    )
    try:
        worker = Worker(handle, "SELECT pg_sleep(30)")
        worker.thread.start()
        worker.began.wait(10)
        # Inside pg_sleep, executing: the backend is also listed with this
        # query while it sits idle between the statement's Parse round and
        # its Bind + Execute (the pool reads its catalogue about pg_sleep's
        # void result in between, on a GSS connection of its own).
        running = BackendMatch(
            application_name="hd_gss_cancel",
            query_like="SELECT pg_sleep%",
            wait_event="PgSleep",
        )
        wait_until(
            lambda: count_backends_on_pool(observer, running) == 1,
            timeout_s=10,
            desc="the GSS-encrypted statement is running",
        )
        outcome = _db_cancel(worker.token)
        worker.thread.join(15)
        result = worker.outcome[0] if worker.outcome else "<no outcome>"
        check(
            "a running statement is cancelled over GSS encryption",
            outcome == "sent"
            and isinstance(result, str)
            and "canceling statement due to user request" in result,
            (outcome, result),
        )
    finally:
        _db_close_pool(handle)
        _db_close_pool(observer)


def main() -> bool:
    bindir = pg_bindir()
    if bindir is not None:
        stop_leftovers(bindir, WORK)
    WORK.mkdir(parents=True, exist_ok=True)
    make_socket_dir(SOCKET_DIR)
    stand_in({})
    tools = find_krb_tools()
    if bindir is None:
        print("  SKIP  real-Kerberos checks: initdb / pg_ctl are not installed")
    elif not pg_has_gssapi(bindir):
        print(
            f"  SKIP  real-Kerberos checks: the PostgreSQL in {bindir} was built without --with-gssapi"
        )
    elif isinstance(tools, str):
        print(f"  SKIP  real-Kerberos checks: MIT Kerberos's {tools} is not installed")
    else:
        real_kerberos(bindir, tools)
    remove_work(WORK)
    return finish()


if __name__ == "__main__":
    run_main(main)
