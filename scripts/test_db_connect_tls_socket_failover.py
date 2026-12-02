"""The native driver reaches PostgreSQL the ways libpq does: TLS in every
``sslmode``, client certificates, direct TLS, Unix-domain sockets, the password
and service files, and several hosts chosen by ``target_session_attrs``.

What was missing: the driver connected over TCP in clear text only, to exactly
one host. ``zig/src/dsn.zig`` refused every TLS ``sslmode`` ("this driver has
none"), a socket-directory host, a host list, ``service``, ``passfile`` and
``target_session_attrs`` -- so a deployment whose database demands TLS, lives
behind a Unix socket, or fails over between a primary and a standby could not
be reached at all.

What this proves, against throwaway clusters this file starts and stops (a TLS
primary with a test CA, a hot standby streaming from it, and a TLS-less
primary that is read-only by default), each fact read back from the SERVER
(``pg_stat_ssl``, ``inet_server_port()``, ``pg_is_in_recovery()``):

- every sslmode against a TLS and a non-TLS server: disable is clear text;
  allow is clear text, and TLS when the server refuses clear text; prefer is
  TLS, clear text from a server without TLS, and clear text when the server
  refuses the TLS session; require is TLS and is refused by a server that
  answers ``N``; require with a root certificate present verifies it, as libpq;
- verify-ca with the right and a wrong CA, verify-full refusing a host the
  certificate does not name (DNS and IP SAN both ways), a missing root
  certificate refused by name;
- a client certificate accepted by a ``cert`` pg_hba line, its absence refused
  by the server, a key with group/world access refused before any connect;
- direct TLS (``sslnegotiation=direct``) and SCRAM channel binding required;
- a server offering SCRAM-SHA-256-PLUS behind an Ed25519 certificate (whose
  signature names no digest, so there is no ``tls-server-end-point`` data):
  the exchange is refused before anything is sent, under ``channel_binding``
  require and prefer alike, never downgraded to unbound SCRAM (libpq);
- a Unix-domain socket directory in the authority and as ``?host=``;
- a password file found by libpq's rules, and one with group access refused;
  an empty password in the URL (``user:@host``) is no password, so the file
  still supplies it (libpq);
- a service file section supplying the target, and one naming an unsupported
  key refused by name;
- a host list that fails over past a dead host, every ``target_session_attrs``,
  and ``load_balance_hosts=random`` reaching both hosts;
- a named ``sslcrl`` / ``sslcrldir`` is checked with ``sslrootcert=system``
  too (the system store is pointed at the test CA by ``SSL_CERT_FILE``);
- LISTEN/NOTIFY and COPY over TLS, and a pool reconnect after its backend is
  terminated going through the same selection;
- hostile peers bounded: an oversized TLS record, an oversized PostgreSQL
  message inside a TLS session, and a server that accepts and never answers
  the SSLRequest or the TLS handshake -- each a named error inside the
  connect budget, never a hang or a crash (run under the Debug build too).

Every cluster is stopped with ``pg_ctl stop`` on every exit path, and clusters
a killed earlier run left behind are stopped before new ones start.

Peak RSS: 117 MB measured (ReleaseFast), 130 MB (Debug); this process only, the
clusters run as their own processes.

Run: uv run hyper-test db_connect_tls_socket_failover
"""

# hyper-test: unit
# hyper-test-concurrency: low

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_listen,
    _db_query,
    _db_unlisten,
    _dsn_parse,
    _test_resolver_stall,
    _tls_version,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    Certs,
    Cluster,
    common_conf,
    crl_hash,
    initdb,
    make_certs,
    make_crl,
    make_socket_dir,
    openssl_cli,
    pg_bindir,
    remove_work,
    run,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.testkit.pgwire import closed_loopback_port  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "logs" / "pg_tls"
SOCKET_DIR = socket_dir(WORK)
PASSWORD = "hd-tls-test-pw"
DB = "hdtls"
SUPERUSER = "hdtls"
#: The connect budget every check gives a pool (ms).
BUDGET_MS = 4000
#: How long a stalled-peer check gives the connect (ms): short, so the stall
#: is the only thing that can end it.
STALL_BUDGET_MS = 900


# ── clusters ─────────────────────────────────────────────────────────────────

PRIMARY_HBA = """\
local     all          all                       trust
host      replication  hdtls      127.0.0.1/32   trust
hostssl   all          certuser   127.0.0.1/32   cert
host      all          certuser   127.0.0.1/32   reject
hostssl   all          sslonly    127.0.0.1/32   scram-sha-256
host      all          sslonly    127.0.0.1/32   reject
hostnossl all          plainonly  127.0.0.1/32   scram-sha-256
host      all          plainonly  127.0.0.1/32   reject
host      all          all        127.0.0.1/32   scram-sha-256
"""

PLAIN_HBA = """\
local     all          all                       trust
host      all          all        127.0.0.1/32   scram-sha-256
"""


@dataclass(slots=True)
class Fleet:
    primary: Cluster
    standby: Cluster
    readonly: Cluster


def build_fleet(bindir: Path, certs: Certs, stack: ExitStack) -> Fleet:
    primary = Cluster(
        "primary", TEST_PORTS["pg_tls_primary"], bindir, WORK, SOCKET_DIR, SUPERUSER
    )
    standby = Cluster(
        "standby", TEST_PORTS["pg_tls_standby"], bindir, WORK, SOCKET_DIR, SUPERUSER
    )
    readonly = Cluster(
        "readonly", TEST_PORTS["pg_tls_readonly"], bindir, WORK, SOCKET_DIR, SUPERUSER
    )
    for c in (primary, standby, readonly):
        stack.callback(c.stop)

    initdb(bindir, primary.data, superuser=SUPERUSER, password=PASSWORD)
    common_conf(
        primary.data,
        (
            f"ssl = on\nssl_cert_file = '{certs.primary_cert}'\n"
            f"ssl_key_file = '{certs.primary_key}'\nssl_ca_file = '{certs.ca}'\n"
        ),
    )
    (primary.data / "pg_hba.conf").write_text(PRIMARY_HBA)
    primary.start()
    for role in ("pwuser", "sslonly", "plainonly"):
        primary.psql(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'")
    primary.psql("CREATE ROLE certuser LOGIN")
    primary.psql(f"CREATE DATABASE {DB}")
    primary.psql(f"GRANT ALL ON DATABASE {DB} TO pwuser")
    run(
        [
            str(bindir / "psql"),
            "-h",
            str(SOCKET_DIR),
            "-p",
            str(primary.port),
            "-U",
            SUPERUSER,
            "-d",
            DB,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "CREATE TABLE copied (a int, b text); GRANT ALL ON copied TO pwuser",
        ]
    )

    run(
        [
            str(bindir / "pg_basebackup"),
            "-h",
            "127.0.0.1",
            "-p",
            str(primary.port),
            "-U",
            SUPERUSER,
            "-D",
            str(standby.data),
            "-R",
            "-X",
            "stream",
            "--no-sync",
            "--checkpoint=fast",
        ]
    )
    standby.start(
        f"-c ssl_cert_file={certs.standby_cert}", f"-c ssl_key_file={certs.standby_key}"
    )

    initdb(bindir, readonly.data, superuser=SUPERUSER, password=PASSWORD)
    common_conf(readonly.data, "ssl = off\ndefault_transaction_read_only = on\n")
    (readonly.data / "pg_hba.conf").write_text(PLAIN_HBA)
    readonly.start()
    readonly.psql(f"CREATE ROLE pwuser LOGIN PASSWORD '{PASSWORD}'")
    readonly.psql(f"CREATE DATABASE {DB}")
    return Fleet(primary, standby, readonly)


# ── connecting ──────────────────────────────────────────────────────────────


def url(
    port: int,
    *,
    user: str = "pwuser",
    host: str = "127.0.0.1",
    password: str | None = PASSWORD,
    **params: str,
) -> str:
    auth = f"{user}:{password}@" if password is not None else f"{user}@"
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"postgresql://{auth}{host}:{port}/{DB}" + (f"?{query}" if query else "")


@dataclass(frozen=True, slots=True)
class Session:
    port: int
    tls: bool
    standby: bool
    unix: bool


SESSION_SQL = (
    "SELECT inet_server_port(), COALESCE((SELECT ssl FROM pg_stat_ssl WHERE pid = "
    "pg_backend_pid()), false), pg_is_in_recovery(), inet_server_addr() IS NULL"
)


def session(target: str, budget_ms: int = BUDGET_MS) -> Session | str:
    """What the server says the session it accepted for ``target`` is, or the
    error the connect raised."""
    try:
        handle = _db_configure(target, 1, budget_ms, 0, None, None, 1, None)
    except (RuntimeError, ValueError, OSError) as exc:
        return f"{type(exc).__name__}: {exc}"
    try:
        port, tls, standby, unix = _db_query(handle, SESSION_SQL, [])[0]
        return Session(
            port=port or 0, tls=bool(tls), standby=bool(standby), unix=bool(unix)
        )
    finally:
        _db_close_pool(handle)


def is_session(got: Session | str, **want: int | bool) -> bool:
    if not isinstance(got, Session):
        return False
    return all(getattr(got, k) == v for k, v in want.items())


def refused(got: Session | str, *needles: str) -> bool:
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


# ── hostile peers ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Peer:
    """One loopback listener that plays a scripted peer on every connection."""

    behaviour: Callable[[socket.socket], None]
    sock: socket.socket = field(init=False)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.sock.getsockname()[1]

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(10)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                self.behaviour(conn)
            except OSError:
                return

    def close(self) -> None:
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


def read_ssl_request(conn: socket.socket) -> bool:
    return conn.recv(8, socket.MSG_WAITALL) == b"\x00\x00\x00\x08\x04\xd2\x16\x2f"


def hold(conn: socket.socket, stop_after_s: float = 8.0) -> None:
    """Keep the connection open and silent until the peer goes."""
    conn.settimeout(stop_after_s)
    try:
        while conn.recv(4096):
            pass
    except OSError:
        return


def never_answers(conn: socket.socket) -> None:
    hold(conn)


def answers_s_then_silent(conn: socket.socket) -> None:
    if read_ssl_request(conn):
        conn.sendall(b"S")
    hold(conn)


def oversized_record(conn: socket.socket) -> None:
    if read_ssl_request(conn):
        # A handshake record claiming 65535 bytes: past the 16 KiB + 2 KiB
        # TLS allows (RFC 8446 §5.2), then bytes that are not one.
        conn.sendall(b"S" + b"\x16\x03\x03\xff\xff" + b"\x00" * 1024)
    hold(conn, 3.0)


def tls_then_oversized_message(certs: Certs) -> Callable[[socket.socket], None]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(certs.primary_cert), str(certs.primary_key))

    def behave(conn: socket.socket) -> None:
        if not read_ssl_request(conn):
            return
        conn.sendall(b"S")
        tls = ctx.wrap_socket(conn, server_side=True)
        (length,) = struct.unpack("!i", tls.recv(4))
        tls.recv(length - 4)
        # An authentication request claiming a two-gigabyte body.
        tls.sendall(b"R" + struct.pack("!I", 0x7FFFFFFF) + b"\x00" * 64)
        hold(tls, 3.0)

    return behave


def recv_exact(conn: socket.socket, n: int) -> bytes:
    """``n`` bytes, or ``EOFError`` when the peer closes first."""
    out = b""
    while len(out) < n:
        chunk = conn.recv(n - len(out))
        if not chunk:
            raise EOFError
        out += chunk
    return out


#: AuthenticationSASL offering both mechanisms, as a PostgreSQL server over
#: TLS does.
SASL_PLUS_OFFER = b"SCRAM-SHA-256-PLUS\x00SCRAM-SHA-256\x00\x00"


@dataclass(slots=True)
class ScramPlusPeer:
    """A TLS peer behind ``cert``/``key`` that offers SCRAM-SHA-256-PLUS and
    records the first message each client sends after the offer: a
    SASLInitialResponse (``p``) when it authenticates, a Terminate (``X``) when
    it hangs up, or ``<closed>`` when it closes without a word."""

    cert: Path
    key: Path
    answers: list[bytes] = field(default_factory=list)
    recorded: threading.Condition = field(default_factory=threading.Condition)

    def behave(self, conn: socket.socket) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(self.cert), str(self.key))
        if not read_ssl_request(conn):
            return
        conn.sendall(b"S")
        tls = ctx.wrap_socket(conn, server_side=True)
        (length,) = struct.unpack("!i", recv_exact(tls, 4))
        recv_exact(tls, length - 4)  # the StartupMessage
        body = struct.pack("!i", 10) + SASL_PLUS_OFFER
        tls.sendall(b"R" + struct.pack("!i", len(body) + 4) + body)
        tls.settimeout(5)
        try:
            head = recv_exact(tls, 5)
            answer = head + recv_exact(tls, struct.unpack("!i", head[1:5])[0] - 4)
        except EOFError, OSError:
            answer = b"<closed>"
        with self.recorded:
            self.answers.append(answer)
            self.recorded.notify_all()
        if answer[:1] == b"p":
            error = b"SFATAL\x00C28P01\x00Mstand-in server\x00\x00"
            with suppress(OSError):
                tls.sendall(b"E" + struct.pack("!i", len(error) + 4) + error)

    def take(self) -> list[bytes]:
        """What the clients sent since the last take, once at least one
        connection's answer is recorded: the peer's thread records it after
        the client has already seen its outcome (a refused client sends its
        Terminate on the way out), so reading at once races that thread."""
        with self.recorded:
            # timing-window: the most the peer's thread may take to record an
            # answer the client already sent; the wait ends at the record.
            self.recorded.wait_for(lambda: bool(self.answers), timeout=10.0)
            got = list(self.answers)
            self.answers.clear()
            return got


def ed25519_certificate(openssl: str, where: Path) -> tuple[Path, Path]:
    """A self-signed Ed25519 certificate and its key: a signature with no
    digest, so no ``tls-server-end-point`` data exists for it."""
    where.mkdir(parents=True, exist_ok=True)
    key, cert = where / "ed25519.key", where / "ed25519.crt"
    run([openssl, "genpkey", "-algorithm", "ed25519", "-out", str(key)])
    run(
        [
            openssl,
            "req",
            "-x509",
            "-new",
            "-key",
            str(key),
            "-subj",
            "/CN=localhost",
            "-days",
            "2",
            "-out",
            str(cert),
        ]
    )
    return cert, key


def channel_binding_without_end_point(openssl: str) -> None:
    """A server (or a man in the middle) offering SCRAM-SHA-256-PLUS behind a
    certificate that yields no end-point data: libpq picks the bound
    mechanism and then fails; dropping to unbound SCRAM would hand the
    attacker exactly the downgrade channel binding exists to stop."""
    cert, key = ed25519_certificate(openssl, WORK / "ed25519")
    plus = ScramPlusPeer(cert, key)
    peer = Peer(plus.behave)
    try:
        for binding, error in (
            ("require", "ChannelBindingRequired"),
            ("prefer", "ChannelBindingUnavailable"),
        ):
            got = session(
                url(peer.port, sslmode="require", channel_binding=binding),
                STALL_BUDGET_MS * 3,
            )
            answers = plus.take()
            check(
                f"channel_binding={binding}: an Ed25519 certificate behind a PLUS offer "
                "is refused by name",
                refused(got, error, "names no digest"),
                got,
            )
            check(
                f"channel_binding={binding}: no SCRAM exchange, bound or unbound, is "
                "sent to it",
                bool(answers) and not any(a[:1] == b"p" for a in answers),
                answers,
            )
        session(
            url(peer.port, sslmode="require", channel_binding="disable"),
            STALL_BUDGET_MS * 3,
        )
        answers = plus.take()
        check(
            "channel_binding=disable: the unbound SCRAM-SHA-256 is what is asked for",
            bool(answers)
            and answers[0][:1] == b"p"
            # after the type byte and the length: the mechanism, unbound
            and answers[0][5:].startswith(b"SCRAM-SHA-256\x00")
            and b"n,,n=" in answers[0],
            answers,
        )
    finally:
        peer.close()


# ── the checks ───────────────────────────────────────────────────────────────


def sslmodes(fleet: Fleet, certs: Certs, home: Path) -> None:
    p, ro = fleet.primary.port, fleet.readonly.port
    with env("HOME", str(home)):  # the empty HOME main() set, said again here
        got = session(url(p, sslmode="disable"))
        check(
            "disable: clear text to a TLS server",
            is_session(got, port=p, tls=False),
            got,
        )
        got = session(url(p, sslmode="allow"))
        check("allow: clear text first", is_session(got, port=p, tls=False), got)
        got = session(url(p, user="sslonly", sslmode="allow"))
        check(
            "allow: TLS when the server refuses clear text",
            is_session(got, tls=True),
            got,
        )
        got = session(url(p))
        check(
            "no sslmode is prefer: TLS to a TLS server",
            is_session(got, port=p, tls=True),
            got,
        )
        got = session(url(ro, sslmode="prefer"))
        check(
            "prefer: clear text from a server without TLS",
            is_session(got, port=ro, tls=False),
            got,
        )
        got = session(url(p, user="plainonly", sslmode="prefer"))
        check(
            "prefer: clear text when the server refuses the TLS session",
            is_session(got, tls=False),
            got,
        )
        got = session(url(p, sslmode="require"))
        check("require: TLS", is_session(got, port=p, tls=True), got)
        got = session(url(ro, sslmode="require"))
        check(
            "require: a server that answers N is refused by name",
            refused(got, "TlsRefusedByServer", "requires it"),
            got,
        )
        got = session(url(p, sslmode="require", sslrootcert=str(certs.other_ca)))
        check(
            "require + a root certificate verifies the chain (libpq)",
            refused(got, "TlsCertificateVerifyFailed"),
            got,
        )
        got = session(url(p, sslmode="verify-ca", sslrootcert=str(certs.ca)))
        check("verify-ca with the right CA", is_session(got, tls=True), got)
        got = session(url(p, sslmode="verify-ca", sslrootcert=str(certs.other_ca)))
        check(
            "verify-ca with a wrong CA is refused",
            refused(got, "TlsCertificateVerifyFailed", "certificate verify failed"),
            got,
        )
        got = session(url(p, sslmode="verify-ca"))
        check(
            "verify-ca with no root certificate is refused naming the file",
            refused(got, "TlsRootCertificateMissing", "root.crt"),
            got,
        )
        got = session(
            url(p, host="localhost", sslmode="verify-full", sslrootcert=str(certs.ca))
        )
        check(
            "verify-full: the DNS name the certificate names",
            is_session(got, tls=True),
            got,
        )
        got = session(url(p, sslmode="verify-full", sslrootcert=str(certs.ca)))
        check(
            "verify-full: an address the certificate does not name is refused",
            refused(got, "TlsCertificateVerifyFailed", "mismatch"),
            got,
        )
        s = fleet.standby.port
        got = session(url(s, sslmode="verify-full", sslrootcert=str(certs.ca)))
        check("verify-full: an IP-address SAN", is_session(got, port=s, tls=True), got)
        got = session(
            url(s, host="localhost", sslmode="verify-full", sslrootcert=str(certs.ca))
        )
        check(
            "verify-full: a name an IP-only certificate does not carry is refused",
            refused(got, "TlsCertificateVerifyFailed", "mismatch"),
            got,
        )

        cert_params = {
            "sslmode": "require",
            "sslcert": str(certs.client_cert),
            "sslkey": str(certs.client_key),
        }
        got = session(url(p, user="certuser", password=None, **cert_params))
        check(
            "a client certificate is accepted by a cert pg_hba line",
            is_session(got, tls=True),
            got,
        )
        got = session(url(p, user="certuser", password=None, sslmode="require"))
        check(
            "without the client certificate the server refuses",
            refused(got, "certificate"),
            got,
        )
        got = session(
            url(
                p,
                user="certuser",
                password=None,
                sslmode="require",
                sslcert=str(certs.client_cert),
                sslkey=str(certs.client_key_open),
            )
        )
        check(
            "a client key with group/world access is refused by name",
            refused(got, "TlsClientKeyPermissions", "u=rw (0600)"),
            got,
        )

        got = session(url(p, sslmode="require", sslnegotiation="direct"))
        check(
            "direct TLS (sslnegotiation=direct)", is_session(got, port=p, tls=True), got
        )
        got = session(url(p, sslmode="require", channel_binding="require"))
        check("channel_binding=require over TLS", is_session(got, tls=True), got)
        got = session(url(ro, sslmode="prefer", channel_binding="require"))
        check(
            "channel_binding=require refuses a clear-text session",
            refused(got, "ChannelBindingRequired"),
            got,
        )


def unix_sockets(fleet: Fleet) -> None:
    p = fleet.primary.port
    encoded = str(SOCKET_DIR).replace("/", "%2F")
    got = session(f"postgresql://pwuser@{encoded}:{p}/{DB}")
    check(
        "a socket directory in the authority",
        is_session(got, port=0, unix=True, tls=False),
        got,
    )
    got = session(
        f"postgresql:///{DB}?user=pwuser&host={SOCKET_DIR}&port={p}&sslmode=require"
    )
    check(
        "a socket directory as ?host=, never encrypted (libpq)",
        is_session(got, unix=True, tls=False),
        got,
    )


def password_file(fleet: Fleet) -> None:
    p = fleet.primary.port
    passfile = WORK / "pgpass"
    passfile.write_text(
        f"# test\n127.0.0.1:{p}:{DB}:other:wrong\n127.0.0.1:{p}:{DB}:pwuser:{PASSWORD}\n"
    )
    passfile.chmod(0o600)
    got = session(url(p, password=None, passfile=str(passfile)))
    check("the password file supplies the password", is_session(got, port=p), got)
    with env("PGPASSFILE", str(passfile)):
        got = session(url(p, password=None))
        check("$PGPASSFILE locates the password file", is_session(got, port=p), got)
    got = session(url(p, password="", passfile=str(passfile)))
    check(
        "an empty password in the URL is no password: the password file supplies it",
        is_session(got, port=p),
        got,
    )
    passfile.chmod(0o644)
    got = session(url(p, password=None, passfile=str(passfile)))
    check(
        "a password file with group/world access is refused by name",
        refused(got, "'passfile'", "group or world access"),
        got,
    )
    try:
        _dsn_parse(url(p, password=None, passfile=str(WORK / "pgpass-none")))
        missing = "<accepted>"
    except ValueError as exc:
        missing = str(exc)
    check(
        "a named password file that does not exist is refused by name",
        "'passfile'" in missing and "does not exist" in missing,
        missing,
    )


#: ``dsn.MAX_CONN_FILE_BYTES``: the largest password or service file read.
MAX_CONN_FILE_BYTES = 64 * 1024


def file_bounds(fleet: Fleet) -> None:
    """A password file at the bound is read; one byte over is refused unread,
    by name (one input at a time, each at most 64 KiB + 1)."""
    p = fleet.primary.port
    line = f"127.0.0.1:{p}:{DB}:pwuser:{PASSWORD}\n"
    passfile = WORK / "pgpass-bound"
    filler = "#" + "x" * 62 + "\n"
    body = line + filler * ((MAX_CONN_FILE_BYTES - len(line)) // len(filler))
    body += "#" * (MAX_CONN_FILE_BYTES - len(body) - 1) + "\n"
    passfile.write_text(body)
    passfile.chmod(0o600)
    at_bound = _dsn_parse(url(p, password=None, passfile=str(passfile)))
    check(
        "a password file of exactly the bound is read",
        passfile.stat().st_size == MAX_CONN_FILE_BYTES
        and at_bound["hosts"][0]["has_passfile_password"],
        (passfile.stat().st_size, at_bound["hosts"]),
    )
    passfile.write_text(body + "#")
    try:
        _dsn_parse(url(p, password=None, passfile=str(passfile)))
        over = "<accepted>"
    except ValueError as exc:
        over = str(exc)
    check(
        "one byte over the bound is refused by name, unread",
        "'passfile'" in over and "64 KiB" in over,
        over,
    )
    passfile.unlink()


def service_file(fleet: Fleet) -> None:
    p = fleet.primary.port
    services = WORK / "pg_service.conf"
    services.write_text(
        f"[hdsvc]\nhost=127.0.0.1\nport={p}\ndbname={DB}\nuser=pwuser\n"
        f"password={PASSWORD}\nsslmode=require\n\n[hdbad]\nhost=127.0.0.1\n"
        "connect_timeout=5\n"
    )
    got = session(f"postgresql:///?service=hdsvc&servicefile={services}")
    check(
        "a service section supplies the whole target",
        is_session(got, port=p, tls=True),
        got,
    )
    with env("PGSERVICEFILE", str(services)):
        got = session("postgresql:///?service=hdsvc&sslmode=disable")
        check(
            "the URL wins over the service section; $PGSERVICEFILE locates it",
            is_session(got, port=p, tls=False),
            got,
        )

        async def through_database() -> object:
            db = Database("postgresql:///?service=hdsvc")
            await db.connect()
            try:
                return await db.query_val("SELECT current_user")
            finally:
                await db.disconnect()

        who = asyncio.run(through_database())
        check("Database(url) connects through a service URL", who == "pwuser", who)
    got = session(f"postgresql:///?service=hdbad&servicefile={services}")
    check(
        "a service section with an unsupported key is refused by name",
        refused(got, "'connect_timeout'"),
        got,
    )


def multi_host(fleet: Fleet) -> None:
    p, s, ro = fleet.primary.port, fleet.standby.port, fleet.readonly.port
    dead = closed_loopback_port()

    def hosts(*ports: int, **params: str) -> str:
        listed = ",".join(f"127.0.0.1:{port}" for port in ports)
        query = "&".join(
            f"{k}={v}" for k, v in {"sslmode": "disable", **params}.items()
        )
        return f"postgresql://pwuser:{PASSWORD}@{listed}/{DB}?{query}"

    got = session(hosts(dead, p))
    check("failover past a host with nothing listening", is_session(got, port=p), got)
    got = session(hosts(s, p))
    check("any: the first host that answers", is_session(got, port=s), got)
    got = session(hosts(s, p, target_session_attrs="read-write"))
    check(
        "read-write passes the standby by", is_session(got, port=p, standby=False), got
    )
    got = session(hosts(p, s, target_session_attrs="standby"))
    check("standby passes the primary by", is_session(got, port=s, standby=True), got)
    got = session(hosts(p, s, target_session_attrs="read-only"))
    check("read-only: the standby", is_session(got, port=s), got)
    got = session(hosts(p, ro, target_session_attrs="read-only"))
    check(
        "read-only: a primary read-only by default counts",
        is_session(got, port=ro, standby=False),
        got,
    )
    got = session(hosts(ro, p, target_session_attrs="read-write"))
    check(
        "read-write passes a read-only-by-default primary by",
        is_session(got, port=p),
        got,
    )
    got = session(hosts(s, ro, target_session_attrs="primary"))
    check(
        "primary: a read-only primary is still a primary",
        is_session(got, port=ro, standby=False),
        got,
    )
    got = session(hosts(p, s, target_session_attrs="prefer-standby"))
    check("prefer-standby finds the standby", is_session(got, port=s), got)
    got = session(hosts(dead, p, target_session_attrs="prefer-standby"))
    check(
        "prefer-standby takes any server when no standby answers",
        is_session(got, port=p),
        got,
    )
    got = session(hosts(p, target_session_attrs="standby"))
    check(
        "no host of the asked-for kind is refused by name",
        refused(got, "WrongSessionType"),
        got,
    )
    reached = {
        g.port
        for g in (session(hosts(p, s, load_balance_hosts="random")) for _ in range(24))
        if isinstance(g, Session)
    }
    check("load_balance_hosts=random reaches every host", reached == {p, s}, reached)
    got = session(
        f"postgresql://pwuser:{PASSWORD}@/{DB}?host=127.0.0.1,127.0.0.1&port={dead},{p}&sslmode=disable"
    )
    check("host and port lists in the query string", is_session(got, port=p), got)


def listen_copy_reconnect(fleet: Fleet) -> None:
    p = fleet.primary.port
    tls_url = url(p, sslmode="require", application_name="hd_tls_listen")
    received: list[str] = []
    arrived = threading.Event()

    def on_notify(channel: str, payload: str) -> None:
        received.append(f"{channel}:{payload}")
        arrived.set()

    _db_listen(tls_url, "hd_tls_chan", on_notify)
    sender = _db_configure(
        url(p, sslmode="require"), 1, BUDGET_MS, 0, None, None, 1, None
    )
    try:
        deadline = time.monotonic() + 10
        while not arrived.is_set() and time.monotonic() < deadline:
            _db_query(sender, "SELECT pg_notify('hd_tls_chan', 'over tls')", [])
            arrived.wait(0.2)
        rows = _db_query(
            sender,
            "SELECT count(*) FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid) "
            "WHERE s.ssl AND a.application_name = 'hd_tls_listen' AND a.query ILIKE 'LISTEN%'",
            [],
        )
    finally:
        _db_close_pool(sender)
        _db_unlisten(tls_url, "hd_tls_chan")
    check("the LISTEN connection is encrypted", rows[0][0] >= 1, rows)
    check(
        "a NOTIFY arrives over a TLS LISTEN connection",
        "hd_tls_chan:over tls" in received,
        received,
    )

    async def copy_over_tls() -> int:
        db = Database(url(p, sslmode="require"))
        await db.connect()
        try:
            await db.copy_from(
                "copied", ["a", "b"], [(i, f"row\t{i}") for i in range(500)]
            )
            return int(
                await db.query_val("SELECT count(*) FROM copied WHERE b LIKE 'row%'")
            )
        finally:
            await db.disconnect()

    count = asyncio.run(copy_over_tls())
    check("COPY over TLS lands every row", count == 500, count)

    dead = closed_loopback_port()
    target = f"postgresql://pwuser:{PASSWORD}@127.0.0.1:{dead},127.0.0.1:{p}/{DB}?sslmode=require&application_name=hd_tls_reconnect"
    handle = _db_configure(target, 1, BUDGET_MS, 0, None, None, 1, None)
    try:
        killer = _db_configure(
            url(p, sslmode="disable"), 1, BUDGET_MS, 0, None, None, 1, None
        )
        try:
            _db_query(
                killer,
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = 'hd_tls_reconnect'",
                [],
            )
        finally:
            _db_close_pool(killer)
        # The terminated connection's last query fails; the next is a new one.
        with suppress(RuntimeError):
            _db_query(handle, "SELECT 1", [])
        port, tls, _, _ = _db_query(handle, SESSION_SQL, [])[0]
        check(
            "a reconnect goes through the same host selection and TLS",
            port == p and tls,
            (port, tls),
        )
    finally:
        _db_close_pool(handle)


def revocation_lists(fleet: Fleet, certs: Certs, openssl: str, home: Path) -> None:
    """sslcrl, sslcrldir and ~/.postgresql/root.crl, libpq's meaning: the
    standby's certificate is revoked by the test CA's list, the primary's is
    not."""
    p, s = fleet.primary.port, fleet.standby.port
    crls = WORK / "crls"
    empty = make_crl(openssl, certs, crls / "empty", ())
    revoked = make_crl(openssl, certs, crls / "revoked", (certs.standby_cert,))
    ca = str(certs.ca)

    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrl=str(revoked)))
    check(
        "sslcrl: a certificate the list does not revoke is accepted",
        is_session(got, port=p, tls=True),
        got,
    )
    got = session(url(s, sslmode="verify-ca", sslrootcert=ca, sslcrl=str(revoked)))
    check(
        "sslcrl: a revoked server certificate is refused by name",
        refused(got, "TlsCertificateVerifyFailed", "certificate revoked"),
        got,
    )
    got = session(url(s, sslmode="verify-ca", sslrootcert=ca, sslcrl=str(empty)))
    check(
        "sslcrl: a list from the CA that revokes nothing accepts the certificate",
        is_session(got, port=s, tls=True),
        got,
    )
    got = session(url(s, sslmode="verify-ca", sslrootcert=ca))
    check(
        "no list named and none at ~/.postgresql/root.crl: revocation is not checked",
        is_session(got, port=s, tls=True),
        got,
    )
    got = session(url(s, sslmode="require", sslrootcert=ca, sslcrl=str(revoked)))
    check(
        "sslmode=require with a root certificate verifies, so the list applies",
        refused(got, "certificate revoked"),
        got,
    )

    hashed = crls / "hashed"
    hashed.mkdir(parents=True, exist_ok=True)
    shutil.copy(revoked, hashed / f"{crl_hash(openssl, revoked)}.r0")
    got = session(url(s, sslmode="verify-ca", sslrootcert=ca, sslcrldir=str(hashed)))
    check(
        "sslcrldir: a revoked certificate is refused from the rehashed directory",
        refused(got, "certificate revoked"),
        got,
    )
    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrldir=str(hashed)))
    check(
        "sslcrldir: a certificate the directory's list does not revoke is accepted",
        is_session(got, port=p, tls=True),
        got,
    )
    nothing = crls / "nothing"
    nothing.mkdir(parents=True, exist_ok=True)
    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrldir=str(nothing)))
    check(
        "sslcrldir with no list for the issuer: checking is on, so the chain fails",
        refused(got, "certificate verify failed", "CRL"),
        got,
    )

    missing = crls / "missing.crl"
    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrl=str(missing)))
    check(
        "a named sslcrl that does not exist is refused by name",
        refused(got, "TlsRevocationListUnreadable", "does not exist", str(missing)),
        got,
    )
    bad = crls / "bad.crl"
    bad.write_text("this is not a revocation list\n")
    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrl=str(bad)))
    check(
        "an sslcrl that holds no list is refused by name",
        refused(
            got,
            "TlsRevocationListUnreadable",
            "could not read certificate revocation list",
        ),
        got,
    )
    got = session(url(p, sslmode="verify-ca", sslrootcert=ca, sslcrldir=str(missing)))
    check(
        "a named sslcrldir that does not exist is refused by name",
        refused(got, "TlsRevocationListUnreadable", "does not exist"),
        got,
    )

    # sslrootcert=system: OpenSSL's default trust store, which SSL_CERT_FILE
    # points at the test CA here. A list the URL names is checked against it
    # too (libpq ignores it there; a named list that is not checked is a
    # revocation check that does not happen).
    with env("SSL_CERT_FILE", ca):
        got = session(url(s, sslmode="verify-full", sslrootcert="system"))
        check(
            "sslrootcert=system trusts the test CA through SSL_CERT_FILE",
            is_session(got, port=s, tls=True),
            got,
        )
        got = session(
            url(s, sslmode="verify-full", sslrootcert="system", sslcrl=str(revoked))
        )
        check(
            "sslrootcert=system: a named sslcrl is checked, its revoked certificate refused",
            refused(got, "TlsCertificateVerifyFailed", "certificate revoked"),
            got,
        )
        got = session(
            url(s, sslmode="verify-full", sslrootcert="system", sslcrldir=str(hashed))
        )
        check(
            "sslrootcert=system: a named sslcrldir is checked, its revoked certificate refused",
            refused(got, "certificate revoked"),
            got,
        )
        got = session(
            url(s, sslmode="verify-full", sslrootcert="system", sslcrl=str(missing))
        )
        check(
            "sslrootcert=system: a named sslcrl that does not exist is refused by name",
            refused(got, "TlsRevocationListUnreadable", "does not exist"),
            got,
        )

    # The default list, beside the default root certificate (libpq reads
    # ~/.postgresql/root.crl whenever neither sslcrl nor sslcrldir is named).
    pgdir = home / ".postgresql"
    pgdir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy(certs.ca, pgdir / "root.crt")
        shutil.copy(revoked, pgdir / "root.crl")
        got = session(url(s, sslmode="verify-ca"))
        check(
            "~/.postgresql/root.crl beside root.crt revokes the standby's certificate",
            refused(got, "certificate revoked"),
            got,
        )
        got = session(url(p, sslmode="verify-ca"))
        check(
            "~/.postgresql/root.crl accepts the certificate it does not revoke",
            is_session(got, port=p, tls=True),
            got,
        )
        got = session(url(s, sslmode="verify-ca", sslcrl=str(empty)))
        check(
            "a named sslcrl replaces ~/.postgresql/root.crl",
            is_session(got, port=s, tls=True),
            got,
        )
        (pgdir / "root.crl").write_text("corrupt\n")
        got = session(url(p, sslmode="verify-ca"))
        check(
            "a ~/.postgresql/root.crl that exists and does not load is refused by name",
            refused(got, "TlsRevocationListUnreadable", "root.crl"),
            got,
        )
    finally:
        shutil.rmtree(pgdir, ignore_errors=True)


def hostaddr(fleet: Fleet, certs: Certs) -> None:
    """hostaddr: the connection goes to the address, never looked up; host
    stays the name TLS verifies and the password file's key."""
    p = fleet.primary.port
    ca = str(certs.ca)
    before = _test_resolver_stall(0)
    got = session(url(p, host="db.invalid", sslmode="disable", hostaddr="127.0.0.1"))
    lookups = _test_resolver_stall(0) - before
    check(
        "hostaddr is connected to, and a host name beside it is never looked up",
        is_session(got, port=p, tls=False) and lookups == 0,
        (got, lookups),
    )
    got = session(
        url(
            p,
            host="localhost",
            hostaddr="127.0.0.1",
            sslmode="verify-full",
            sslrootcert=ca,
        )
    )
    check(
        "verify-full checks the certificate against host, not hostaddr",
        is_session(got, port=p, tls=True),
        got,
    )
    got = session(
        url(
            p,
            host="db.invalid",
            hostaddr="127.0.0.1",
            sslmode="verify-full",
            sslrootcert=ca,
        )
    )
    check(
        "verify-full refuses a host the certificate does not name, whatever hostaddr is",
        refused(got, "TlsCertificateVerifyFailed"),
        got,
    )
    only_addr = (
        f"postgresql://pwuser:{PASSWORD}@/{DB}?hostaddr=127.0.0.1&port={p}"
        f"&sslmode=verify-full&sslrootcert={ca}"
    )
    got = session(only_addr)
    check(
        "verify-full with only a hostaddr is refused: there is no name to verify",
        refused(got, "TlsHostNameMissing", "host name must be specified"),
        got,
    )
    dead = closed_loopback_port()
    got = session(
        f"postgresql://pwuser:{PASSWORD}@/{DB}?hostaddr=127.0.0.1,127.0.0.1"
        f"&port={dead},{p}&sslmode=disable"
    )
    check(
        "a hostaddr list fails over past a dead address", is_session(got, port=p), got
    )
    for bad, why in (
        ("db.example", "not a numeric IPv4 or IPv6 address"),
        ("127.0.0.256", "not a numeric IPv4 or IPv6 address"),
    ):
        got = session(url(p, hostaddr=bad))
        check(
            f"hostaddr={bad} is refused by name",
            refused(got, "'hostaddr'", why),
            got,
        )
    got = session(
        f"postgresql://pwuser:{PASSWORD}@a,b:{p}/{DB}?hostaddr=127.0.0.1&sslmode=disable"
    )
    check(
        "a host list not as long as the hostaddr list is refused by name",
        refused(got, "'hostaddr'", "number of host names"),
        got,
    )
    passfile = WORK / "pgpass-hostaddr"
    passfile.write_text(f"localhost:{p}:{DB}:pwuser:{PASSWORD}\n")
    passfile.chmod(0o600)
    keyed = url(
        p, host="localhost", password=None, hostaddr="127.0.0.1", passfile=str(passfile)
    )
    found = _dsn_parse(keyed)["hosts"][0]
    got = session(keyed)
    check(
        "the password file is matched by host, not hostaddr",
        found["has_passfile_password"]
        and found["hostaddr"] == "127.0.0.1"
        and is_session(got, port=p),
        (found, got),
    )
    by_addr = url(
        p,
        host="db.invalid",
        password=None,
        hostaddr="127.0.0.1",
        passfile=str(passfile),
    )
    check(
        "a password file line for another host name does not match the address",
        not _dsn_parse(by_addr)["hosts"][0]["has_passfile_password"],
        _dsn_parse(by_addr)["hosts"],
    )


def hostile_peers(certs: Certs) -> None:
    peers: list[Peer] = []
    try:
        silent = Peer(never_answers)
        s_then_silent = Peer(answers_s_then_silent)
        oversized = Peer(oversized_record)
        big_message = Peer(tls_then_oversized_message(certs))
        peers += [silent, s_then_silent, oversized, big_message]

        got = session(url(silent.port, sslmode="require"), STALL_BUDGET_MS)
        check(
            "a server that never answers the SSLRequest ends the connect inside its budget",
            refused(got, "TlsHandshakeTimedOut", "SSLRequest"),
            got,
        )
        got = session(url(s_then_silent.port, sslmode="require"), STALL_BUDGET_MS)
        check(
            "a TLS handshake that never completes ends inside the budget",
            refused(got, "TlsHandshakeTimedOut", "handshake"),
            got,
        )
        got = session(url(oversized.port, sslmode="require"))
        check(
            "an oversized TLS record is refused by name",
            refused(got, "TlsHandshakeFailed"),
            got,
        )
        got = session(url(big_message.port, sslmode="require"))
        check(
            "an oversized message inside a TLS session is refused, not allocated",
            refused(got, "InvalidMessageLength"),
            got,
        )
    finally:
        for peer in peers:
            peer.close()


def main() -> bool:
    check(
        "the driver is linked to OpenSSL 3 or later",
        _tls_version().startswith(("OpenSSL 3", "OpenSSL 4")),
        _tls_version(),
    )
    bindir = pg_bindir()
    openssl = openssl_cli()
    have_tools = check(
        "initdb / pg_ctl / pg_basebackup are installed", bindir is not None, ""
    )
    have_tools = (
        check("an openssl command is installed", openssl is not None, "") and have_tools
    )
    if bindir is None or openssl is None or not have_tools:
        return finish()
    stop_leftovers(bindir, WORK)
    make_socket_dir(SOCKET_DIR)
    # An empty HOME: no ~/.postgresql certificates, ~/.pgpass or
    # ~/.pg_service.conf of the host's own can change what a check sees.
    home = WORK / "home"
    home.mkdir(parents=True, exist_ok=True)
    certs = make_certs(openssl, WORK / "certs")
    with (
        ExitStack() as stack,
        env("HOME", str(home)),
        env("PGPASSFILE", None),
        env("PGSERVICEFILE", None),
    ):
        fleet = build_fleet(bindir, certs, stack)
        sslmodes(fleet, certs, home)
        unix_sockets(fleet)
        password_file(fleet)
        file_bounds(fleet)
        service_file(fleet)
        multi_host(fleet)
        listen_copy_reconnect(fleet)
        revocation_lists(fleet, certs, openssl, home)
        hostaddr(fleet, certs)
        hostile_peers(certs)
        channel_binding_without_end_point(openssl)
    remove_work(WORK)
    return finish()


if __name__ == "__main__":
    run_main(main)
