"""The user an upgrade guard admitted a WebSocket as is the handler's ``ws.user``.

# hyper-test: e2e

What was wrong. ``websocket_upgrade_guard`` resolves the session cookie before
the 101 and decides on the user it finds, but its answer to the native gate was
a bare status: nothing carried WHO it admitted to the connection. A handler
that needed the user had to resolve the cookie again, so websocket_chat's
``/ws/chat`` stacked ``@guard_websocket`` behind the upgrade guard and every
connection resolved its session twice — two store reads, and two decisions
that could disagree (a session ended between the two admitted a socket the
handler then refused after the handshake). Under ASGI the guard could not run
at all: it drives its requirement chain with ``asyncio.run``, which raises
inside the ASGI server's running loop, so every guarded connection there was
refused with the fail-closed 403.

What the platform does now. The guard admits with ``UpgradeAdmission(user)``;
the verdict ladder turns that into ``UpgradeVerdict(0, user)``; the native gate
hands the pair ``(0, user)`` to the server, which keeps the reference across
the handshake and passes it to the connection callback, and ``ZigWebSocket``
and the ASGI ``WebSocket`` both expose it as ``ws.user``. The ASGI entry
evaluates the guard off its loop, as the native server does on its accept
worker.

What this proves, on the native server: an authenticated upgrade reaches the
handler with ``ws.user`` the ``SessionUser`` the cookie names, and exactly one
session resolution happened for it; an upgrade with no cookie is still 401
before any 101 with nothing resolved, and one with a forged cookie is 401
after one resolution; a route whose guard admits
anonymous connections hands ``None`` (and the signed-in user when there is
one); an unguarded route hands ``None``. The native gate's reading of the raw
pair, one shape at a time: ``(0, p)`` delivers exactly ``p``; ``(0, None)``
delivers None; ``(401, p)`` refuses 401; ``(True, p)``, ``("0", p)``, a
3-tuple (one over the pair) and a 1-tuple all refuse 403; and after forty
admissions and forty refusals with a principal, letting go of it frees it, so
the gate hands back every reference it takes. (Freed, not counted: 3.15 can
move a contended object to deferred reference counting mid-run, after which
``sys.getrefcount`` carries a 2**60 bias — a leaked reference keeps the object
alive under every counting regime.) Under ASGI, the same guard admits and hands the same
user with one resolution, and refuses an anonymous upgrade with 401.
"""

import asyncio
import base64
import gc
import hashlib
import json
import os
import socket
import struct
import threading
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path

from e2e_helper import TEST_PORTS, AppRunner, http_get
from hyperdjango._hyperdjango_native import _server_add_ws_route

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
from hyperdjango.guard import Require
from hyperdjango.guard.websocket import websocket_upgrade_guard
from hyperdjango.testkit import check, file_budget_seconds, finish, run_main
from hyperdjango.testkit.reads import field as read_field

# ── The app this file serves (the native server imports this module) ──
#
# A sign-in that issues a real session cookie, a count of how many times any
# cookie was resolved, WebSocket routes behind websocket_upgrade_guard whose
# handler reports ws.user, and routes registered straight on the native
# registry with guards that answer the raw (status, principal) pair, so every
# shape the native gate reads is reached.

app = HyperApp(title="ws-principal-fixture")


@dataclass(slots=True)
class _Tally:
    """How many cookies were resolved, across every serving thread."""

    count: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def bump(self) -> None:
        with self.lock:
            self.count += 1


_resolves = _Tally()


class _CountingSessionAuth(SessionAuth):
    """The platform SessionAuth, counting each resolution of a cookie."""

    async def resolve(self, cookie):
        _resolves.bump()
        return await SessionAuth.resolve(self, cookie)


auth = _CountingSessionAuth(
    secret="ws-principal-fixture-secret-0123456789abcdef",
    store=InMemorySessionStore(),
)


@dataclass(slots=True, weakref_slot=True)
class _Principal:
    """What the raw guards admit with: an ordinary (not immortal) object."""

    name: str


_RAW_PRINCIPAL = _Principal(name="raw")


@dataclass(slots=True)
class _Releasable:
    """The principal the leak check lets go of. Its guards read ``current``
    per call, so once released nothing in this module holds it; ``ref`` then
    says whether anything else still does."""

    current: _Principal | None
    ref: weakref.ref[_Principal]


def _releasable(name: str) -> _Releasable:
    principal = _Principal(name=name)
    return _Releasable(current=principal, ref=weakref.ref(principal))


_counted = _releasable("counted")


@app.get("/_fixture/login")
async def login(request):
    issued = await auth.issue_session({"id": 7, "username": "ada"})
    return {"cookie_name": auth.cookie_name, "cookie": issued.cookie}


@app.get("/_fixture/resolves")
async def resolves(request):
    return {"count": _resolves.count}


@app.get("/_fixture/principal-release")
async def principal_release(request):
    _counted.current = None
    return {"released": True}


@app.get("/_fixture/principal-alive")
async def principal_alive(request):
    gc.collect()
    return {"alive": _counted.ref() is not None}


async def _report_user(ws) -> None:
    """Tell the client what ``ws.user`` is, then close."""
    await ws.accept()
    user = ws.user
    if user is None:
        await ws.send_json({"user_type": "NoneType"})
    elif user is _RAW_PRINCIPAL:
        await ws.send_json({"user_type": "raw-principal"})
    elif isinstance(user, _Principal):
        await ws.send_json({"user_type": "counted-principal"})
    else:
        await ws.send_json(
            {
                "user_type": type(user).__name__,
                "id": user.id,
                "username": user.username,
                "is_authenticated": user.is_authenticated,
            }
        )
    await ws.close(1000)


# Behind the platform guard: authenticated only, and open to anyone.
app.websocket("/ws/who", guard=websocket_upgrade_guard(auth, Require.authenticated()))(
    _report_user
)
app.websocket("/ws/open", guard=websocket_upgrade_guard(auth))(_report_user)
app.websocket("/ws/unguarded")(_report_user)


def _answer(verdict):
    """A raw native guard that answers ``verdict`` as given."""

    def guard(path, query_string, headers, path_params):
        return verdict

    return guard


def _answer_counted(status: int):
    """A raw native guard answering ``(status, the releasable principal)``."""

    def guard(path, query_string, headers, path_params):
        return (status, _counted.current)

    return guard


# Each raw route and the answer its guard gives the native gate directly
# (bypassing the Python verdict ladder the application's own routes go through).
RAW_ROUTES: dict[str, tuple[int | bool | str | _Principal | None, ...]] = {
    "/ws/raw/pair": (0, _RAW_PRINCIPAL),
    "/ws/raw/pair-none": (0, None),
    "/ws/raw/pair-deny": (401, _RAW_PRINCIPAL),
    "/ws/raw/pair-bool": (True, _RAW_PRINCIPAL),
    "/ws/raw/pair-text": ("0", _RAW_PRINCIPAL),
    "/ws/raw/triple": (0, _RAW_PRINCIPAL, 0),
    "/ws/raw/single": (0,),
}


@app.on_startup
def _register_raw_routes() -> None:
    handler = HyperApp._wrap_ws_handler_for_zig(_report_user)
    for pattern, verdict in RAW_ROUTES.items():
        _server_add_ws_route(pattern, handler, _answer(verdict))
    _server_add_ws_route("/ws/raw/counted", handler, _answer_counted(0))
    _server_add_ws_route("/ws/raw/counted-deny", handler, _answer_counted(401))


app.mount_health()


HOST = "127.0.0.1"
PORT = TEST_PORTS["ws_upgrade_principal"]
# A last-resort bound on a hang, never a latency assertion.
SOCKET_TIMEOUT_S = min(file_budget_seconds() * 0.1, 30.0)
ADMISSIONS = 40


@dataclass(slots=True)
class Handshake:
    status_line: str
    sock: socket.socket | None
    pending: bytearray = field(default_factory=bytearray)

    def recv_exact(self, n: int) -> bytes:
        while len(self.pending) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            self.pending += chunk
        data = bytes(self.pending[:n])
        del self.pending[:n]
        return data


def upgrade(path: str, cookie: str = "") -> Handshake:
    key = base64.b64encode(os.urandom(16)).decode()
    extra = f"Cookie: {cookie}\r\n" if cookie else ""
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n{extra}\r\n"
    ).encode()
    s = socket.create_connection((HOST, PORT), timeout=SOCKET_TIMEOUT_S)
    s.settimeout(SOCKET_TIMEOUT_S)
    s.sendall(request)
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            break
        resp += chunk
    head, _, rest = resp.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n")[0].decode("latin-1")
    if " 101 " not in status_line:
        s.close()
        return Handshake(status_line, None)
    accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    )
    if accept not in head:
        s.close()
        raise ConnectionError("Sec-WebSocket-Accept mismatch")
    return Handshake(status_line, s, bytearray(rest))


def first_message(path: str, cookie: str = "") -> dict[str, str | int | bool] | str:
    """The handler's report of ``ws.user``, or the refusal's status line."""
    hs = upgrade(path, cookie)
    if hs.sock is None:
        return hs.status_line
    try:
        header = hs.recv_exact(2)
        length = header[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", hs.recv_exact(2))[0]
        return json.loads(hs.recv_exact(length))
    finally:
        hs.sock.close()


def resolves() -> int:
    return http_get(f"http://{HOST}:{PORT}/_fixture/resolves").json["count"]


def refused_with(answer: dict[str, str | int | bool] | str, status: int) -> bool:
    return isinstance(answer, str) and answer.startswith(f"HTTP/1.1 {status} ")


def test_native_platform_guard(cookie: str) -> None:
    before = resolves()
    got = first_message("/ws/who", cookie)
    check(
        "native: the handler's ws.user is the SessionUser the cookie names",
        got
        == {
            "user_type": "SessionUser",
            "id": 7,
            "username": "ada",
            "is_authenticated": True,
        },
        got,
    )
    check(
        "native: one session resolution for that upgrade",
        resolves() - before == 1,
        resolves() - before,
    )

    before = resolves()
    got = first_message("/ws/who")
    check(
        "native: an anonymous upgrade is 401 before any 101",
        refused_with(got, 401),
        got,
    )
    check("native: …with nothing to resolve", resolves() - before == 0)
    before = resolves()
    got = first_message("/ws/who", cookie.split("=", 1)[0] + "=forged")
    check("native: a forged cookie is 401 before any 101", refused_with(got, 401), got)
    check("native: …decided by one resolution", resolves() - before == 1)

    got = first_message("/ws/open")
    check(
        "native: a guard admitting anonymous connections hands None",
        got == {"user_type": "NoneType"},
        got,
    )
    got = first_message("/ws/open", cookie)
    check(
        "native: …and the signed-in user when there is one",
        isinstance(got, dict) and read_field(got, "username", str) == "ada",
        got,
    )
    got = first_message("/ws/unguarded", cookie)
    check(
        "native: an unguarded route hands None", got == {"user_type": "NoneType"}, got
    )


def test_native_gate_reads_the_pair() -> None:
    got = first_message("/ws/raw/pair")
    check("(0, p) delivers exactly p", got == {"user_type": "raw-principal"}, got)
    got = first_message("/ws/raw/pair-none")
    check("(0, None) delivers None", got == {"user_type": "NoneType"}, got)
    got = first_message("/ws/raw/pair-deny")
    check("(401, p) refuses with 401", refused_with(got, 401), got)
    for path, label in (
        ("/ws/raw/pair-bool", "(True, p)"),
        ("/ws/raw/pair-text", '("0", p)'),
        ("/ws/raw/triple", "a 3-tuple, one over the pair"),
        ("/ws/raw/single", "a 1-tuple"),
    ):
        got = first_message(path)
        check(f"{label} fails closed with 403", refused_with(got, 403), got)

    for _ in range(ADMISSIONS):
        first_message("/ws/raw/counted")
        first_message("/ws/raw/counted-deny")
    http_get(f"http://{HOST}:{PORT}/_fixture/principal-release")
    # The last connection's teardown can still be releasing its reference when
    # its frame arrives; the bound only ends a hang, the condition decides.
    deadline = time.monotonic() + SOCKET_TIMEOUT_S
    alive = http_get(f"http://{HOST}:{PORT}/_fixture/principal-alive").json["alive"]
    while alive and time.monotonic() < deadline:
        time.sleep(0.01)
        alive = http_get(f"http://{HOST}:{PORT}/_fixture/principal-alive").json["alive"]
    check(
        f"after {ADMISSIONS} admissions and refusals, a released principal is freed",
        not alive,
        "the native gate still holds a reference",
    )


@dataclass(slots=True)
class AsgiRun:
    sent: list[dict[str, object]] = field(default_factory=list)


async def asgi_connect(path: str, cookie: str) -> AsgiRun:
    run = AsgiRun()
    inbox = [{"type": "websocket.connect"}, {"type": "websocket.disconnect"}]

    async def receive() -> dict[str, object]:
        return inbox.pop(0) if inbox else {"type": "websocket.disconnect"}

    async def send(message: dict[str, object]) -> None:
        run.sent.append(message)

    headers = [(b"cookie", cookie.encode())] if cookie else []
    scope = {
        "type": "websocket",
        "path": path,
        "headers": headers,
        "query_string": b"",
        "extensions": {"websocket.http.response": {}},
    }
    await app(scope, receive, send)
    return run


async def test_asgi() -> None:
    issued = await auth.issue_session({"id": 9, "username": "grace"})
    cookie = f"{auth.cookie_name}={issued.cookie}"
    before = _resolves.count
    run = await asgi_connect("/ws/who", cookie)
    texts = [json.loads(m["text"]) for m in run.sent if m["type"] == "websocket.send"]
    check(
        "ASGI: the guard admits and ws.user is the SessionUser",
        texts
        == [
            {
                "user_type": "SessionUser",
                "id": 9,
                "username": "grace",
                "is_authenticated": True,
            }
        ],
        run.sent,
    )
    check("ASGI: one session resolution", _resolves.count - before == 1)
    run = await asgi_connect("/ws/who", "")
    statuses = [
        m["status"] for m in run.sent if m["type"] == "websocket.http.response.start"
    ]
    check("ASGI: an anonymous upgrade is refused 401", statuses == [401], run.sent)


def main() -> bool:
    asyncio.run(test_asgi())
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    runner = AppRunner(
        "test_ws_upgrade_hands_user_to_handler:app",
        host=HOST,
        port=PORT,
        readiness_path="/health",
        env={"PYTHONPATH": scripts_dir + (os.pathsep + existing if existing else "")},
    )
    runner.start()
    try:
        login = http_get(f"http://{HOST}:{PORT}/_fixture/login").json
        cookie = f"{login['cookie_name']}={login['cookie']}"
        test_native_platform_guard(cookie)
        test_native_gate_reads_the_pair()
    finally:
        runner.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
