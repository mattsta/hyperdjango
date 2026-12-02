"""A server's refusal never carries a credential to stderr or to an error.

What was wrong: when PostgreSQL refused a session, the native pool wrote the
server's message to stderr raw (``newConnection: pg error: ...``), and the
handshake-failure line beside it named the user and database. The server
echoes what it was sent -- ``role "svc:Tok3n" does not exist``, ``database
"svc:Tok3n@db2/orders" does not exist`` -- and a malformed connection string
sends a credential exactly there: a ``user:password`` typed into the user
name (``?user=svc:secret``, ``svc%3Asecret@host``), or userinfo written into
the database name (``postgresql://host:5432/svc:secret@db2/orders``). Those
lines had no connection string to redact against, so the credential reached
every captured log. The error raised for the refusal redacted only the URL's
password, which in these shapes is not where the credential is.

What this proves, against a stand-in server that refuses every session with
the names it was sent (so the echo is certain), for each malformed shape, a
distinct secret each:

* the stderr of the connect (the file descriptor, so the native writes are
  captured, under the Debug build's traces too) does not contain the secret;
* the error ``_db_configure`` raises, and the one ``Database.connect()``
  raises (its whole cause chain), do not contain it -- and still say what the
  server refused (its SQLSTATE) and show ``<redacted>`` where it was;
* the same names an operator needs -- the stand-in's host, the role's name
  before its colon -- survive.

Peak RSS: 60 MB measured (one interpreter, a stand-in on loopback, no database).

Run: uv run hyper-test server_refusal_redaction
     uv run hyper-test server_refusal_redaction --build=debug
"""

# hyper-test: unit

from __future__ import annotations

import asyncio
import os
import socket
import struct
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango._hyperdjango_native import _db_close_pool, _db_configure

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.pgwire import read_startup_packet

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "logs" / "server_refusal_redaction"
#: Short: the subject is the message, never the wait.
BUDGET_MS = 1500


def startup_params(body: bytes) -> dict[str, str]:
    """The name/value pairs of a StartupMessage body (protocol word first)."""
    parts = body[4:].split(b"\x00")
    out: dict[str, str] = {}
    for key, value in zip(parts[0::2], parts[1::2], strict=False):
        if key:
            out[key.decode()] = value.decode()
    return out


def error_response(code: str, text: str) -> bytes:
    body = (
        b"SFATAL\x00VFATAL\x00C"
        + code.encode()
        + b"\x00M"
        + text.encode()
        + b"\x00\x00"
    )
    return b"E" + struct.pack("!I", len(body) + 4) + body


@dataclass(slots=True)
class EchoingServer:
    """Refuses every session, echoing the role (28000) or -- when the
    database name holds userinfo -- the database (3D000) it was sent, as
    PostgreSQL does."""

    sock: socket.socket = field(init=False)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread = field(init=False)
    sessions: int = 0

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
            conn.settimeout(5)
            with conn, suppress(OSError):
                body = read_startup_packet(conn)
                if body is None:
                    continue
                self.sessions += 1
                params = startup_params(body)
                database = params.get("database", "")
                if "@" in database:
                    conn.sendall(
                        error_response("3D000", f'database "{database}" does not exist')
                    )
                else:
                    conn.sendall(
                        error_response(
                            "28000", f'role "{params.get("user", "")}" does not exist'
                        )
                    )

    def close(self) -> None:
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


@contextmanager
def captured_stderr(path: Path) -> Iterator[Path]:
    """File descriptor 2 into ``path`` for the block: the native writes go to
    the descriptor, not to ``sys.stderr``."""
    sys.stderr.flush()
    saved = os.dup(2)
    with path.open("wb") as fh:
        os.dup2(fh.fileno(), 2)
        try:
            yield path
        finally:
            sys.stderr.flush()
            os.dup2(saved, 2)
            os.close(saved)


@dataclass(frozen=True, slots=True)
class Shape:
    label: str
    #: The URL, with ``{port}`` for the stand-in's.
    url: str
    secret: str
    #: The SQLSTATE the stand-in answers with.
    code: str
    #: What an operator needs, which must survive.
    keeps: str


SHAPES: tuple[Shape, ...] = (
    Shape(
        "a user parameter typed as name:password",
        "postgresql://127.0.0.1:{port}/orders?user=svc:Tok3nUserQry&sslmode=disable",
        "Tok3nUserQry",
        "28000",
        'role "svc:',
    ),
    Shape(
        "a userinfo user name with its colon percent-encoded",
        "postgresql://svc%3ATok3nUserEnc@127.0.0.1:{port}/orders?sslmode=disable",
        "Tok3nUserEnc",
        "28000",
        'role "svc:',
    ),
    Shape(
        "userinfo written into the database name",
        "postgresql://127.0.0.1:{port}/svc:Tok3nDbName@db2.internal/orders?sslmode=disable",
        "Tok3nDbName",
        "3D000",
        "db2.internal/orders",
    ),
)


def error_texts(exc: BaseException) -> str:
    """``exc`` and every cause and context behind it, as text."""
    seen: list[str] = []
    cur: BaseException | None = exc
    while cur is not None and len(seen) < 8:
        seen.append(f"{type(cur).__name__}: {cur}")
        cur = cur.__cause__ or cur.__context__
    return "\n".join(seen)


def native_connect(url: str) -> str:
    try:
        handle = _db_configure(url, 1, BUDGET_MS, 0, None, None, 1, None)
    except (RuntimeError, ValueError) as exc:
        return error_texts(exc)
    _db_close_pool(handle)
    return "<connected>"


def database_connect(url: str) -> str:
    async def go() -> str:
        db = Database(url)
        try:
            await db.connect()
        except Exception as exc:  # noqa: BLE001 — the message IS the subject
            return error_texts(exc)
        await db.disconnect()
        return "<connected>"

    return asyncio.run(go())


def test_refusals_withhold_the_credential() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    server = EchoingServer()
    try:
        for n, shape in enumerate(SHAPES):
            url = shape.url.format(port=server.port)
            log = WORK / f"stderr_{n}.txt"
            before = server.sessions
            with captured_stderr(log):
                native = native_connect(url)
                via_db = database_connect(url)
            stderr = log.read_text(errors="replace")
            check(
                f"{shape.label}: the stand-in was reached and refused the session",
                server.sessions > before,
                server.sessions,
            )
            check(
                f"{shape.label}: stderr does not carry the credential",
                shape.secret not in stderr,
                stderr,
            )
            for where, text in (
                ("_db_configure", native),
                ("Database.connect", via_db),
            ):
                check(
                    f"{shape.label}: the error {where} raises does not carry it",
                    shape.secret not in text,
                    text,
                )
                check(
                    f"{shape.label}: the error {where} raises says what the server refused",
                    f"SQLSTATE {shape.code}" in text
                    and "<redacted>" in text
                    and shape.keeps in text,
                    text,
                )
    finally:
        server.close()


def main() -> bool:
    test_refusals_withhold_the_credential()
    return finish()


if __name__ == "__main__":
    run_main(main)
