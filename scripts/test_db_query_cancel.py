"""A cancelled await cancels the statement on the server.

What was missing: the native driver sent no PostgreSQL CancelRequest. A query
offloaded from a multiplexing event loop (the WebSocket loop pool, a job
fleet's loops) whose awaiting task was cancelled -- ``task.cancel()``,
``asyncio.timeout``, a job's deadline -- gave up the await and nothing else:
the statement ran on in the server until it ended or hit ``statement_timeout``,
holding its connection. asyncpg, which PyJobby used, cancelled it.

What this proves, against a throwaway cluster this file starts and stops (TLS
with a test CA; reached over TCP in clear text and over TLS through a recording
proxy, and over its Unix socket), every fact read back from the SERVER
(``pg_stat_activity``) or from the bytes on the wire:

- a ``pg_sleep(60)`` awaited from a multiplexing loop and cancelled: the task
  raises ``CancelledError``, the server process leaves the statement (it is
  ``idle`` again, well before the sleep could end), the pool's one connection
  serves the next query, and the pool is still at its size -- over clear-text
  TCP, over TLS, and over a Unix-domain socket;
- the cancel goes over TLS when the session is TLS (the proxy sees the cancel
  connection open with an SSLRequest, never a clear-text CancelRequest) and in
  clear text when the session is (the proxy sees the CancelRequest itself);
- a pipeline, a COPY TO and a COPY FROM cancelled the same way, and a statement
  inside a transaction (the shielded path: the task waits for the statement to
  settle, which the cancel now makes prompt);
- the finished-before-cancel race: a cancel that decided to send while the
  statement ran, and reached the server only after it finished (a test seam
  holds it), is resolved before the connection is handed on -- the statement's
  result comes back intact, the release waited for the cancel, and the next
  statement on the same connection is not cancelled;
- a cancel asked for before the operation's statement started refuses that
  statement (it is never sent);
- a cancel that reaches the server BETWEEN a statement's round trips -- a first
  ``pg_sleep`` is Parse + Describe, then a read of the pool's catalogue about
  its ``void`` result on a connection of its own (held here by the proxy),
  then Bind + Execute -- finds the server process idle, which PostgreSQL drops;
  the statement's next round is refused with SQLSTATE 57014 instead of sent,
  so the statement never runs, and the connection serves the next query;
- the same refusal between an ``executemany``'s batches inside the caller's
  transaction fails that transaction as the server's 57014 would: the next
  statement is refused with 25P02 and a COMMIT rolls back, so not one row of
  the batches already applied is committed;
- BackendKeyData bounded: a stand-in server's 256-byte key (protocol 3.2's
  most) is kept and sent back whole in the CancelRequest; 257 bytes, 3 bytes
  and a zero-length key are refused by name (run under the Debug build too).

Every cluster is stopped with ``pg_ctl stop`` on every exit path, and one a
killed earlier run left behind is stopped before a new one starts.

Peak RSS: 120 MB measured (ReleaseFast); this process only, the cluster runs as
its own processes.

Run: uv run hyper-test db_query_cancel
     uv run hyper-test db_query_cancel --build=debug
"""

# hyper-test: unit
# hyper-test-concurrency: low

from __future__ import annotations

import asyncio
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_cancel,
    _db_cancel_begin,
    _db_cancel_end,
    _db_cancel_stats,
    _db_close_pool,
    _db_configure,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_exec_many,
    _db_mark_per_op_thread,
    _db_query,
    _test_cancel_hold,
)

from hyperdjango.database import (  # noqa: E402
    Database,
    cancel_stats,
    mark_loop_multiplexing,
)
from hyperdjango.testkit import await_until, check, finish, run_main  # noqa: E402
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    Cluster,
    common_conf,
    initdb,
    make_certs,
    make_socket_dir,
    openssl_cli,
    pg_bindir,
    remove_work,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.testkit.pgwire import read_startup_packet  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "logs" / "pg_cancel"
SOCKET_DIR = socket_dir(WORK)
PASSWORD = "hd-cancel-test-pw"
DB = "hdcancel"
SUPERUSER = "hdcancel"
#: The connect budget every pool here gets (ms); a cancel is sent under it.
BUDGET_MS = 4000
#: How long the server is given to show a cancelled statement gone, and a
#: pool to settle. The statements cancelled run 60 s: one still running after
#: this was not cancelled.
SETTLE_S = 20.0
#: What every cancelled statement waits on.
SLEEP_SECONDS = 60
#: How long the first row of a paced executemany waits on the server (s).
PACED_FIRST_ROW_S = 2
#: Rows of the paced executemany and the text each carries: ~400 KiB of
#: parameters, past the driver's 256 KiB batch, so it is two batches.
PACED_ROWS = 400
PACED_TEXT = "x" * 1024

HBA = """\
local     all          all                       trust
host      all          all        127.0.0.1/32   scram-sha-256
"""

#: The first eight bytes of a connection that opens with an SSLRequest, and of
#: one that is a clear-text CancelRequest with a 4-byte key (length 16, code
#: 80877102).
SSL_REQUEST = b"\x00\x00\x00\x08\x04\xd2\x16\x2f"
CANCEL_REQUEST_4 = b"\x00\x00\x00\x10\x04\xd2\x16\x2e"


# ── the cluster ─────────────────────────────────────────────────────────────


def build_cluster(bindir: Path, openssl: str, stack: ExitStack) -> Cluster:
    certs = make_certs(openssl, WORK / "certs")
    cluster = Cluster(
        "primary", TEST_PORTS["pg_cancel_primary"], bindir, WORK, SOCKET_DIR, SUPERUSER
    )
    stack.callback(cluster.stop)
    initdb(bindir, cluster.data, superuser=SUPERUSER, password=PASSWORD)
    common_conf(
        cluster.data,
        f"ssl = on\nssl_cert_file = '{certs.primary_cert}'\n"
        f"ssl_key_file = '{certs.primary_key}'\nssl_ca_file = '{certs.ca}'\n",
    )
    (cluster.data / "pg_hba.conf").write_text(HBA)
    cluster.start()
    cluster.psql(f"CREATE ROLE pwuser LOGIN PASSWORD '{PASSWORD}'")
    cluster.psql(f"CREATE DATABASE {DB} OWNER pwuser")
    # A COPY FROM that is slow on the server: every row waits in a trigger.
    cluster.psql(
        "CREATE TABLE slow_sink (a int);"
        "CREATE FUNCTION slow_row() RETURNS trigger LANGUAGE plpgsql AS "
        f"$$ BEGIN PERFORM pg_sleep({SLEEP_SECONDS}); RETURN NEW; END $$;"
        "CREATE TRIGGER slow_row BEFORE INSERT ON slow_sink "
        "FOR EACH ROW EXECUTE FUNCTION slow_row();"
        "GRANT ALL ON slow_sink TO pwuser",
        database=DB,
    )
    # An executemany whose first batch is slow on the server: the row a = 0
    # waits in a trigger, every other row is written at once.
    cluster.psql(
        "CREATE TABLE paced_sink (a int, b text);"
        "CREATE FUNCTION paced_row() RETURNS trigger LANGUAGE plpgsql AS "
        f"$$ BEGIN IF NEW.a = 0 THEN PERFORM pg_sleep({PACED_FIRST_ROW_S}); END IF; "
        "RETURN NEW; END $$;"
        "CREATE TRIGGER paced_row BEFORE INSERT ON paced_sink "
        "FOR EACH ROW EXECUTE FUNCTION paced_row();"
        "GRANT ALL ON paced_sink TO pwuser",
        database=DB,
    )
    return cluster


def tcp_url(port: int, *, app: str, **params: str) -> str:
    query = "&".join(
        [f"application_name={app}", *(f"{k}={v}" for k, v in params.items())]
    )
    return f"postgresql://pwuser:{PASSWORD}@127.0.0.1:{port}/{DB}?{query}"


def unix_url(port: int, *, app: str) -> str:
    encoded = str(SOCKET_DIR).replace("/", "%2F")
    return (
        f"postgresql://pwuser:{PASSWORD}@{encoded}:{port}/{DB}?application_name={app}"
    )


@dataclass(slots=True)
class Observer:
    """A superuser session over the Unix socket that reads pg_stat_activity."""

    port: int
    handle: int = field(init=False)

    def __post_init__(self) -> None:
        encoded = str(SOCKET_DIR).replace("/", "%2F")
        self.handle = _db_configure(
            f"postgresql://{SUPERUSER}@{encoded}:{self.port}/postgres?application_name=observer",
            1,
            BUDGET_MS,
            0,
            None,
            None,
            1,
            None,
        )

    def running(self, app: str, needle: str) -> list[tuple[int, str]]:
        """(pid, query) of every statement of ``app`` that mentions ``needle``
        and is EXECUTING: inside ``pg_sleep``, where every statement this file
        cancels waits. ``state = 'active'`` alone also holds while the server
        parses a statement's first run, before the Bind + Execute round."""
        rows = _db_query(
            self.handle,
            "SELECT pid, query FROM pg_stat_activity WHERE application_name = $1 "
            "AND state = 'active' AND wait_event = 'PgSleep' "
            "AND position($2 in query) > 0",
            [app, needle],
        )
        return [(int(r[0]), str(r[1])) for r in rows]

    def idle(self, app: str, needle: str) -> list[tuple[int, str]]:
        """(pid, query) of every IDLE backend of ``app`` whose last statement
        mentions ``needle``."""
        rows = _db_query(
            self.handle,
            "SELECT pid, query FROM pg_stat_activity WHERE application_name = $1 "
            "AND state = 'idle' AND position($2 in query) > 0",
            [app, needle],
        )
        return [(int(r[0]), str(r[1])) for r in rows]

    def session(self, app: str) -> tuple[bool, bool]:
        """(over TLS, over the Unix socket) of ``app``'s one backend."""
        rows = _db_query(
            self.handle,
            "SELECT COALESCE(s.ssl, false), a.client_addr IS NULL FROM pg_stat_activity a "
            "LEFT JOIN pg_stat_ssl s USING (pid) WHERE a.application_name = $1",
            [app],
        )
        return (bool(rows[0][0]), bool(rows[0][1])) if rows else (False, False)

    def close(self) -> None:
        _db_close_pool(self.handle)


# ── a proxy that records how each connection opens ──────────────────────────


@dataclass(slots=True)
class Proxy:
    """A loopback TCP proxy to the cluster that records the first eight bytes
    of every connection made through it. A cancel goes to the address the
    session is connected to -- this proxy -- so it records the cancel's too.

    Armed (``hold_startups``), a connection that opens with a StartupMessage is
    held -- not passed upstream -- until ``release`` is set; a CancelRequest
    still goes straight through."""

    target_port: int
    openings: list[bytes] = field(default_factory=list)
    sock: socket.socket = field(init=False)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread = field(init=False)
    lock: threading.Lock = field(default_factory=threading.Lock)
    hold_startups: threading.Event = field(default_factory=threading.Event)
    holding: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.sock.getsockname()[1]

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                client, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        client.settimeout(None)
        opening = b""
        try:
            while len(opening) < 8 and (chunk := client.recv(8 - len(opening))):
                opening += chunk
        except OSError:
            client.close()
            return
        with self.lock:
            self.openings.append(opening)
        code = struct.unpack("!I", opening[4:8])[0] if len(opening) == 8 else 0
        if self.hold_startups.is_set() and code >> 16 == 3:
            self.holding.set()
            self.release.wait(SETTLE_S)
        upstream = socket.create_connection(("127.0.0.1", self.target_port), timeout=10)
        upstream.settimeout(None)
        upstream.sendall(opening)

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while chunk := src.recv(65536):
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    dst.shutdown(socket.SHUT_WR)

        back = threading.Thread(target=pump, args=(upstream, client), daemon=True)
        back.start()
        pump(client, upstream)
        back.join(SETTLE_S)
        client.close()
        upstream.close()

    def seen(self) -> list[bytes]:
        with self.lock:
            return list(self.openings)

    def close(self) -> None:
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


# ── cancelling an awaited operation ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Cancelled:
    """What a cancel of one awaited operation left behind."""

    raised: str
    #: (over TLS, over the Unix socket), read while the statement ran.
    session: tuple[bool, bool]
    #: The next query ran on the very server process the cancelled statement
    #: did (the connection was reused, not replaced).
    same_backend: bool
    left_statement: bool
    sent: int
    next_query: object
    total: int
    in_use: int


def run_on_multiplexing_loop[T](make: Callable[[], Awaitable[T]]) -> T:
    """``make()`` awaited on a loop flagged multiplexing, so every database op
    is offloaded -- the case a cancellation can interrupt."""

    async def main() -> T:
        mark_loop_multiplexing(asyncio.get_running_loop())
        return await make()

    return asyncio.run(main())


async def cancel_while_running(
    url: str,
    observer: Observer,
    app: str,
    needle: str,
    op: Callable[[Database], Awaitable[object]],
) -> Cancelled:
    db = Database(url, min_size=1, max_size=1)
    await db.connect()
    try:
        task = asyncio.create_task(op(db))
        await await_until(
            lambda: bool(observer.running(app, needle)),
            SETTLE_S,
            desc=f"{app}: the statement running on the server",
        )
        session = observer.session(app)
        cancelled_pid = observer.running(app, needle)[0][0]
        sent_before = _db_cancel_stats()["sent"]
        task.cancel()
        try:
            await task
            raised = "returned"
        except asyncio.CancelledError:
            raised = "CancelledError"
        except Exception as exc:  # noqa: BLE001 — the outcome IS the subject
            raised = f"{type(exc).__name__}: {exc}"
        try:
            await await_until(
                lambda: not observer.running(app, needle),
                SETTLE_S,
                desc=f"{app}: the server process leaving the statement",
            )
            left = True
        except TimeoutError:
            left = False
        with suppress(TimeoutError):
            await await_until(lambda: db.pool_stats()["in_use"] == 0, SETTLE_S)
        sent = _db_cancel_stats()["sent"] - sent_before
        same_backend = False
        try:
            next_query: object = await db.query_val("SELECT 41 + 1")
            same_backend = (
                await db.query_val("SELECT pg_backend_pid()") == cancelled_pid
            )
        except Exception as exc:  # noqa: BLE001 — the outcome IS the subject
            next_query = f"{type(exc).__name__}: {exc}"
        stats = db.pool_stats()
        return Cancelled(
            raised,
            session,
            same_backend,
            left,
            sent,
            next_query,
            int(stats["total"]),
            int(stats["in_use"]),
        )
    finally:
        await db.disconnect()


def is_clean_cancel(got: Cancelled) -> bool:
    return (
        got.raised == "CancelledError"
        and got.left_statement
        and got.sent == 1
        and got.next_query == 42
        and got.total == 1
        and got.in_use == 0
        and got.same_backend
    )


SLEEP_SQL = f"SELECT pg_sleep({SLEEP_SECONDS})"


async def sleep_query(db: Database) -> object:
    return await db.query(SLEEP_SQL)


def transports(cluster: Cluster, observer: Observer) -> None:
    port = cluster.port
    with closing_proxy(port) as proxy:
        app = "hd_cancel_tcp"
        sent_before = cancel_stats().sent
        got = run_on_multiplexing_loop(
            lambda: cancel_while_running(
                tcp_url(proxy.port, app=app, sslmode="disable"),
                observer,
                app,
                "pg_sleep",
                sleep_query,
            )
        )
        check(
            "clear-text TCP: a cancelled pg_sleep is cancelled on the server",
            is_clean_cancel(got) and got.session == (False, False),
            got,
        )
        check(
            "the cancel is counted: cancel_stats().sent (and "
            "hyperdjango_db_cancel_total{result=sent})",
            cancel_stats().sent > sent_before,
            cancel_stats(),
        )
        openings = proxy.seen()
        check(
            "clear-text TCP: the cancel is a CancelRequest to the session's address",
            CANCEL_REQUEST_4 in openings,
            openings,
        )

    with closing_proxy(port) as proxy:
        app = "hd_cancel_tls"
        got = run_on_multiplexing_loop(
            lambda: cancel_while_running(
                tcp_url(proxy.port, app=app, sslmode="require"),
                observer,
                app,
                "pg_sleep",
                sleep_query,
            )
        )
        check(
            "TLS: a cancelled pg_sleep on an encrypted session is cancelled on the server",
            is_clean_cancel(got) and got.session == (True, False),
            got,
        )
        openings = proxy.seen()
        check(
            "TLS: the cancel connection opens with an SSLRequest, never a clear-text CancelRequest",
            len(openings) >= 2
            and all(o == SSL_REQUEST for o in openings)
            and CANCEL_REQUEST_4 not in openings,
            openings,
        )

    app = "hd_cancel_unix"
    got = run_on_multiplexing_loop(
        lambda: cancel_while_running(
            unix_url(port, app=app), observer, app, "pg_sleep", sleep_query
        )
    )
    check(
        "Unix socket: a cancelled pg_sleep is cancelled on the server",
        is_clean_cancel(got) and got.session == (False, True),
        got,
    )


@contextmanager
def closing_proxy(port: int) -> Iterator[Proxy]:
    proxy = Proxy(port)
    try:
        yield proxy
    finally:
        proxy.close()


def other_operations(cluster: Cluster, observer: Observer) -> None:
    port = cluster.port

    async def pipeline(db: Database) -> object:
        return await db.pipeline(["SELECT 1", SLEEP_SQL, "SELECT 2"])

    async def copy_to(db: Database) -> object:
        return await db.copy_to(f"COPY (SELECT pg_sleep({SLEEP_SECONDS})) TO STDOUT")

    async def copy_from(db: Database) -> object:
        return await db.copy_from("slow_sink", ["a"], [(1,), (2,)])

    async def in_transaction(db: Database) -> object:
        async with db.transaction():
            return await db.execute(SLEEP_SQL)

    for label, app, needle, op in (
        ("a pipeline", "hd_cancel_pipeline", "pg_sleep", pipeline),
        ("a COPY TO", "hd_cancel_copy_to", "COPY", copy_to),
        ("a COPY FROM", "hd_cancel_copy_from", "COPY", copy_from),
        ("a statement in a transaction", "hd_cancel_tx", "pg_sleep", in_transaction),
    ):
        got = run_on_multiplexing_loop(
            lambda app=app, needle=needle, op=op: cancel_while_running(
                tcp_url(port, app=app, sslmode="disable"), observer, app, needle, op
            )
        )
        check(
            f"{label}: cancelled on the server, the pool clean and at size",
            is_clean_cancel(got),
            got,
        )
    rows = _db_query(
        observer.handle,
        "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 AND state LIKE 'idle in transaction%'",
        [DB],
    )
    check("no session is left inside a transaction", rows[0][0] == 0, rows)


# ── the finished-before-cancel race, and a cancel before the statement ──────


@dataclass(slots=True)
class Worker:
    """One cancellable operation on a thread of its own: the token, then the
    statement's outcome."""

    handle: int
    sql: str
    token: int = 0
    began: threading.Event = field(default_factory=threading.Event)
    outcome: list[object] = field(default_factory=list)
    thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        # Per-op, as the offloaders' threads are: the connection goes back to
        # the pool after the statement, where the next one finds it.
        _db_mark_per_op_thread()
        self.token = _db_cancel_begin()
        self.began.set()
        try:
            self.outcome.append(_db_query(self.handle, self.sql, []))
        except RuntimeError as exc:
            self.outcome.append(f"{type(exc).__name__}: {exc}")
        finally:
            _db_cancel_end()


def finished_before_cancel(cluster: Cluster, observer: Observer) -> None:
    app = "hd_cancel_race"
    handle = _db_configure(
        tcp_url(cluster.port, app=app, sslmode="disable"),
        1,
        BUDGET_MS,
        0,
        None,
        None,
        1,
        None,
    )
    try:
        worker = Worker(handle, "SELECT pg_sleep(2), pg_backend_pid()")
        worker.thread.start()
        worker.began.wait(SETTLE_S)
        deadline = time.monotonic() + SETTLE_S
        while not observer.running(app, "pg_sleep") and time.monotonic() < deadline:
            time.sleep(0.02)
        before = _db_cancel_stats()
        outcome: list[str] = []
        # The cancel decides to send while the statement runs, and is held
        # until well after the statement has finished.
        _test_cancel_hold(6000)
        try:
            canceller = threading.Thread(
                target=lambda: outcome.append(_db_cancel(worker.token)), daemon=True
            )
            canceller.start()
            worker.thread.join(SETTLE_S)
            canceller.join(SETTLE_S)
        finally:
            _test_cancel_hold(0)
        after = _db_cancel_stats()
        result = worker.outcome[0] if worker.outcome else "<no outcome>"
        check(
            "race: the cancel decided to send while the statement ran",
            outcome == ["sent"],
            outcome,
        )
        check(
            "race: a statement that finished before its cancel reached the server returns its rows",
            isinstance(result, list) and len(result) == 1,
            result,
        )
        check(
            "race: the release waited for the cancel to be resolved before handing the connection on",
            after["waited_for_cancel"] > before["waited_for_cancel"],
            (before, after),
        )
        pid = result[0][1] if isinstance(result, list) else None
        nxt = _db_query(handle, "SELECT pg_sleep(0.5), pg_backend_pid()", [])
        check(
            "race: the next statement on the same connection is not cancelled",
            len(nxt) == 1 and nxt[0][1] == pid,
            (nxt, pid),
        )
    finally:
        _db_close_pool(handle)

    handle = _db_configure(
        tcp_url(cluster.port, app="hd_cancel_early", sslmode="disable"),
        1,
        BUDGET_MS,
        0,
        None,
        None,
        1,
        None,
    )
    try:
        done = threading.Event()
        token_box: list[int] = []
        result_box: list[object] = []

        def early() -> None:
            _db_mark_per_op_thread()
            token_box.append(_db_cancel_begin())
            done.wait(SETTLE_S)  # the cancel comes first
            try:
                result_box.append(_db_query(handle, "SELECT 1", []))
            except RuntimeError as exc:
                result_box.append(str(exc))
            try:
                result_box.append(_db_query(handle, "SELECT 2", []))
            except RuntimeError as exc:
                result_box.append(str(exc))
            _db_cancel_end()

        t = threading.Thread(target=early, daemon=True)
        t.start()
        deadline = time.monotonic() + SETTLE_S
        while not token_box and time.monotonic() < deadline:
            time.sleep(0.01)
        pending = _db_cancel(token_box[0])
        done.set()
        t.join(SETTLE_S)
        check(
            "a cancel before the operation's statement started: that statement is refused, never sent",
            pending == "pending"
            and len(result_box) == 2
            and "cancelled before this statement started" in str(result_box[0]),
            (pending, result_box),
        )
        check(
            "the refusal is once: the operation's next statement runs",
            len(result_box) == 2 and result_box[1] == [(2,)],
            result_box,
        )
        check(
            "a token for a finished operation finds it finished",
            _db_cancel(token_box[0]) == "finished",
            "",
        )
    finally:
        _db_close_pool(handle)


# ── a cancel that reaches the server between a statement's round trips ──────


def between_rounds(cluster: Cluster, observer: Observer) -> None:
    """A first ``pg_sleep`` on a pool: Parse + Describe + Sync, then -- its
    result type ``void`` has no decoder of its own -- the pool reads its
    catalogue on a connection of its own (the proxy holds that connection's
    startup), then Bind + Execute + Sync. The cancel is sent while the
    statement's server process sits idle in between."""
    app = "hd_cancel_rounds"
    with closing_proxy(cluster.port) as proxy:
        handle = _db_configure(
            tcp_url(proxy.port, app=app, sslmode="disable"),
            1,
            BUDGET_MS,
            0,
            None,
            None,
            1,
            None,
        )
        try:
            # The pool's one connection is open before the proxy holds any.
            warm = _db_query(handle, "SELECT 1", [])
            proxy.hold_startups.set()
            before = _db_cancel_stats()
            worker = Worker(handle, SLEEP_SQL)
            worker.thread.start()
            worker.began.wait(SETTLE_S)
            held = proxy.holding.wait(SETTLE_S)
            idle = observer.idle(app, "pg_sleep")
            try:
                outcome = _db_cancel(worker.token)
            finally:
                proxy.hold_startups.clear()
                proxy.release.set()
            worker.thread.join(SETTLE_S)
            after = _db_cancel_stats()
            result = worker.outcome[0] if worker.outcome else "<no outcome>"
            check(
                "between rounds: the statement's server process is idle while its "
                "pool reads the catalogue on a connection of its own",
                warm == [(1,)] and held and len(idle) == 1,
                (warm, held, idle),
            )
            check(
                "between rounds: the cancel sent then refuses the statement's next "
                "round with 57014 -- it never runs",
                outcome == "sent"
                and isinstance(result, str)
                and "canceling statement due to user request" in result
                and "between the statement's round trips" in result
                and after["refused_rounds"] == before["refused_rounds"] + 1,
                (outcome, result, before, after),
            )
            check(
                "between rounds: the statement never ran on the server",
                not observer.running(app, "pg_sleep"),
                observer.running(app, "pg_sleep"),
            )
            try:
                nxt: object = _db_query(handle, "SELECT 41 + 1, pg_backend_pid()", [])
            except RuntimeError as exc:
                nxt = f"{type(exc).__name__}: {exc}"
            check(
                "between rounds: the same connection serves the next query",
                bool(idle) and nxt == [(42, idle[0][0])],
                (nxt, idle),
            )
        finally:
            _db_close_pool(handle)


def between_batches(cluster: Cluster, observer: Observer) -> None:
    """An ``executemany`` inside the caller's transaction, two batches. The
    cancel decides to send while the first batch runs (its first row waits in
    a trigger) and is held until that batch has finished, so it reaches a
    server process idle in the transaction, which PostgreSQL drops; the second
    batch is refused with 57014. A cancel that took effect would have aborted
    the transaction; so must the refusal, or a caller that catches the 57014
    and commits commits the first batch's rows."""
    app = "hd_cancel_batches"
    handle = _db_configure(
        tcp_url(cluster.port, app=app, sslmode="disable"),
        1,
        BUDGET_MS,
        0,
        None,
        None,
        1,
        None,
    )
    try:
        rows = [[i, PACED_TEXT] for i in range(PACED_ROWS)]
        token_box: list[int] = []
        began = threading.Event()
        outcome: list[str] = []

        def run() -> None:
            _db_mark_per_op_thread()
            pinned = _db_conn_acquire(handle)
            try:
                _db_conn_execute(pinned, "BEGIN", [])
                token_box.append(_db_cancel_begin())
                began.set()
                try:
                    _db_exec_many(
                        pinned, "INSERT INTO paced_sink (a, b) VALUES ($1, $2)", rows
                    )
                    outcome.append("executemany returned")
                except RuntimeError as exc:
                    outcome.append(f"executemany: {exc}")
                finally:
                    _db_cancel_end()
                # What a caller that caught the 57014 does next.
                try:
                    _db_conn_execute(pinned, "SELECT 1", [])
                    outcome.append("next statement ran")
                except RuntimeError as exc:
                    outcome.append(f"next statement: {exc}")
                try:
                    _db_conn_execute(pinned, "COMMIT", [])
                    outcome.append("committed")
                except RuntimeError as exc:
                    outcome.append(f"commit: {exc}")
            finally:
                _db_conn_release(pinned)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        began.wait(SETTLE_S)
        deadline = time.monotonic() + SETTLE_S
        while not observer.running(app, "paced_sink") and time.monotonic() < deadline:
            time.sleep(0.02)
        first_batch_running = bool(observer.running(app, "paced_sink"))
        before = _db_cancel_stats()
        sent: list[str] = []
        _test_cancel_hold(PACED_FIRST_ROW_S * 3000)
        try:
            canceller = threading.Thread(
                target=lambda: sent.append(_db_cancel(token_box[0])), daemon=True
            )
            canceller.start()
            worker.join(SETTLE_S)
            canceller.join(SETTLE_S)
        finally:
            _test_cancel_hold(0)
        after = _db_cancel_stats()
        landed = _db_query(handle, "SELECT count(*) FROM paced_sink", [])
        check(
            "between batches: the cancel decided to send while the first batch ran",
            first_batch_running and sent == ["sent"],
            (first_batch_running, sent),
        )
        check(
            "between batches: the second batch is refused with 57014",
            len(outcome) == 3
            and "canceling statement due to user request" in outcome[0]
            and "between the statement's round trips" in outcome[0]
            and after["refused_rounds"] == before["refused_rounds"] + 1,
            (outcome, before, after),
        )
        check(
            "between batches: the caller's transaction is failed as the cancel would "
            "fail it -- the next statement is refused with 25P02",
            len(outcome) == 3
            and outcome[1].startswith("next statement:")
            and "current transaction is aborted" in outcome[1],
            outcome,
        )
        check(
            "between batches: a COMMIT after the 57014 commits not one row of the "
            "batch already applied",
            len(outcome) == 3 and outcome[2] == "committed" and landed == [(0,)],
            (outcome, landed),
        )
        check(
            "between batches: the connection serves the next query",
            _db_query(handle, "SELECT 41 + 1", []) == [(42,)],
            "",
        )
    finally:
        _db_close_pool(handle)


# ── BackendKeyData bounds, against a stand-in server ────────────────────────

#: The most a secret key may be (protocol 3.2) and the least (3.0).
MAX_KEY = 256
MIN_KEY = 4


def message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


@dataclass(slots=True)
class KeyServer:
    """A stand-in server that authenticates every session at once, gives it a
    BackendKeyData with a secret of ``key_len`` bytes, and holds the first
    statement until a CancelRequest arrives, which it records and answers
    with 57014."""

    key_len: int
    pid: int = 777
    sock: socket.socket = field(init=False)
    cancels: list[bytes] = field(default_factory=list)
    statement_waiting: threading.Event = field(default_factory=threading.Event)
    cancelled: threading.Event = field(default_factory=threading.Event)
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

    @property
    def key(self) -> bytes:
        return bytes(i % 251 for i in range(self.key_len))

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(SETTLE_S)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn, suppress(OSError):
            head = conn.recv(8, socket.MSG_WAITALL)
            (length, code) = struct.unpack("!ii", head)
            if code == 80877102:
                self.cancels.append(head + conn.recv(length - 8, socket.MSG_WAITALL))
                self.cancelled.set()
                return
            if code == 80877103:
                conn.sendall(b"N")
                body = read_startup_packet(conn)
            else:
                body = conn.recv(length - 8, socket.MSG_WAITALL)
            if body is None:
                return
            conn.sendall(
                message(b"R", struct.pack("!i", 0))
                + message(b"K", struct.pack("!i", self.pid) + self.key)
                + message(b"Z", b"I")
            )
            # Read the first statement to its Sync (extended protocol) or
            # its Query, then answer only once a cancel has come.
            while True:
                kind = conn.recv(1, socket.MSG_WAITALL)
                if not kind or kind == b"X":
                    return
                (size,) = struct.unpack("!i", conn.recv(4, socket.MSG_WAITALL))
                conn.recv(size - 4, socket.MSG_WAITALL)
                if kind in (b"S", b"Q"):
                    break
            self.statement_waiting.set()
            if not self.cancelled.wait(SETTLE_S):
                return
            conn.sendall(
                message(
                    b"E",
                    b"SERROR\x00VERROR\x00C57014\x00Mcanceling statement due to user request\x00\x00",
                )
                + message(b"Z", b"I")
            )
            # Then whatever the connection is asked on its way back to the
            # pool (the session reset, a simple Query of several commands),
            # each command completed, until the client says goodbye.
            while True:
                kind = conn.recv(1, socket.MSG_WAITALL)
                if not kind or kind == b"X":
                    return
                (size,) = struct.unpack("!i", conn.recv(4, socket.MSG_WAITALL))
                body = conn.recv(size - 4, socket.MSG_WAITALL)
                if kind == b"Q":
                    done = message(b"C", b"OK\x00") * (body.count(b";") + 1)
                    conn.sendall(done + message(b"Z", b"I"))

    def close(self) -> None:
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


def configure(port: int) -> int | str:
    try:
        return _db_configure(
            f"postgresql://u:p@127.0.0.1:{port}/d?sslmode=disable&application_name=k",
            1,
            BUDGET_MS,
            0,
            None,
            None,
            1,
            None,
        )
    except (RuntimeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"


def backend_key_bounds() -> None:
    server = KeyServer(MAX_KEY)
    try:
        handle = configure(server.port)
        check(
            "a 256-byte cancel key (protocol 3.2's most) is accepted",
            isinstance(handle, int),
            handle,
        )
        if isinstance(handle, int):
            try:
                worker = Worker(handle, "SELECT 1")
                worker.thread.start()
                worker.began.wait(SETTLE_S)
                server.statement_waiting.wait(SETTLE_S)
                outcome = _db_cancel(worker.token)
                worker.thread.join(SETTLE_S)
                want = (
                    struct.pack("!iii", 12 + MAX_KEY, 80877102, server.pid) + server.key
                )
                check(
                    "the CancelRequest carries the 256-byte key back whole",
                    outcome == "sent" and server.cancels == [want],
                    (outcome, [len(c) for c in server.cancels]),
                )
                check(
                    "the cancelled statement ends in the server's 57014",
                    bool(worker.outcome)
                    and "canceling statement due to user request"
                    in str(worker.outcome[0]),
                    (worker.outcome, worker.thread.is_alive(), _db_cancel_stats()),
                )
            finally:
                _db_close_pool(handle)
    finally:
        server.close()
    for key_len, label in (
        (MAX_KEY + 1, "257 bytes, one past protocol 3.2's most"),
        (MIN_KEY - 1, "3 bytes, one under protocol 3.0's 4"),
        (0, "no key at all"),
    ):
        server = KeyServer(key_len)
        try:
            got = configure(server.port)
            check(
                f"a BackendKeyData key of {label} is refused by name",
                isinstance(got, str) and "BackendKeyDataInvalid" in got,
                got,
            )
            if isinstance(got, int):
                _db_close_pool(got)
        finally:
            server.close()


def main() -> bool:
    # This thread acquires a pool connection per operation, as the platform's
    # own threads do: a pool of one is then shared by the loop's operations
    # and this file's direct calls instead of being pinned here for life.
    _db_mark_per_op_thread()
    bindir = pg_bindir()
    openssl = openssl_cli()
    have = check("initdb / pg_ctl are installed", bindir is not None, "")
    have = check("an openssl command is installed", openssl is not None, "") and have
    backend_key_bounds()
    if bindir is None or openssl is None or not have:
        return finish()
    stop_leftovers(bindir, WORK)
    make_socket_dir(SOCKET_DIR)
    home = WORK / "home"
    home.mkdir(parents=True, exist_ok=True)
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(home)
    try:
        with ExitStack() as stack:
            cluster = build_cluster(bindir, openssl, stack)
            observer = Observer(cluster.port)
            stack.callback(observer.close)
            transports(cluster, observer)
            other_operations(cluster, observer)
            finished_before_cancel(cluster, observer)
            between_rounds(cluster, observer)
            between_batches(cluster, observer)
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
    # The cluster is stopped (the ExitStack); its directory goes too.
    remove_work(WORK)
    return finish()


if __name__ == "__main__":
    run_main(main)
