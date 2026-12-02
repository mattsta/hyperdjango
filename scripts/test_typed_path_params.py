"""A path segment that does not read as its declared converter does not match.

What was wrong: the native HTTP server built typed path parameters with
``parseInt(i64, text) catch 0``, ``parseFloat(f64, text) catch 0.0`` and
"anything but ``true``/``1`` is false" (``zig/src/server.zig``,
``buildTypedPathParams`` and both vectorcall fast paths), and the trie strips
``:int`` from the pattern without judging the segment. So ``/items/abc``,
``/items/99999999999999999999`` and ``/items/1.5`` on an ``{id:int}`` route
reached the handler as ``id=0`` — the wrong row, never a 404 — and ``/b/yes`` on
a ``{v:bool}`` route arrived as ``False``. The Python router (ASGI dispatch and
the TestClient) disagreed with it: it ran ``int(text)``, which refuses ``abc``
but accepts whitespace, underscores, non-ASCII digits and integers of any size,
and it ran NOTHING for ``uuid`` and ``slug``, whose declared patterns no
dispatch path enforced.

Why it mattered: a converter is how a route says which requests it describes.
A value the converter could not have produced reaches a handler that trusts
its signature, and names a record the client never asked for.

What this proves, through a real native server AND the Python/ASGI dispatch
path (TestClient, and the ASGI WebSocket entry point): for every converter —
int, float, bool, uuid, slug, str — over valid, invalid, boundary,
out-of-range and percent-encoded segments, the handler receives exactly the
typed value the converter's grammar reads, or the request gets the same 404 an
unmatched path gets. Never a coerced value. The same table runs through the
native WebSocket upgrade gate (404 before any 101), the native fast routes
(path segment: 404; query value: 400, both cached and uncached dispatch), and
``Route.match``.

And a path whose octets, percent-decoded, are not UTF-8 names no route at all:
under ``{v}`` (which matches any segment) it is the unified 404 on the native
server (percent-encoded and raw octets, the fast route, the WebSocket gate),
under ASGI HTTP and WebSocket (judged from ``raw_path``, since ``path`` has had
the invalid bytes replaced) and through the TestClient. Before, the handler
got the segment with the bytes escaped natively and replaced with U+FFFD under
ASGI: one request, two values.

The grammar (one definition, ``zig/src/path_param.zig``): int is
``[+-]?[0-9]+`` inside the signed 64-bit range (leading zeros accepted); float
is a finite decimal or exponent literal (no nan/inf/hex/underscores); bool is
exactly ``true``/``false``/``1``/``0``; uuid is 8-4-4-4-12 hex in either
case (RFC 4122 §3 makes UUID text input case-insensitive), handed over as the
text sent; slug is ASCII ``[-A-Za-z0-9_]+``. Judged on the percent-decoded
segment, which is the path an ASGI server hands the router.

Two later defects are held here too. A uuid segment in upper or mixed case was
a 404 on every path because the declared pattern was lower-case only, though
it names the same identifier; it now reaches the handler as the text sent,
which is what round-trips for a str-valued converter. And an APPLICATION
converter — an entry added to ``Route.CONVERTERS`` with a callable and a
pattern — ran its callable under ASGI (the trie's resolve) and ignored its
pattern everywhere but ``Route.match``, while the native server registered its
segment as ``str`` (or typed it natively when the callable was ``int``) and
handed the handler the raw text: one request, two values. The table's
``hex``, ``even``, ``word``, ``shout`` and ``digits`` converters now run
through every path above (bar the raw fast routes, which take their types
from the native registration directly) and must give the handler the
identical value, or the unmatched-path 404 on all of them: the pattern is the
match test, the callable makes the value, and a callable that raises
ValueError is no match.

# hyper-test: e2e
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.app import _build_param_types_json  # noqa: E402
from hyperdjango.router import AppPathConverter, Route  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["typed_path_params"]
SOCKET_TIMEOUT_S = 10.0

type PathValue = int | float | bool | str

# ── The table ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Case:
    """One segment under one converter: the value it reads as, or None (404)."""

    converter: str
    segment: str
    expect: PathValue | None


I64_MAX = 2**63 - 1
I64_MIN = -(2**63)
UUID = "166b4751-d702-4fb9-9a2a-cd6b69ed18d7"
UUID_MIXED = "166B4751-d702-4FB9-9a2a-CD6B69ed18d7"


# ── Application converters (added before any route is built) ────────────────


def _hex(text: str) -> int:
    return int(text, 16)


def _even(text: str) -> int:
    n = int(text)
    if n % 2:
        raise ValueError("not even")
    return n


#: A callable and a pattern each: the pattern refuses what the callable would
#: accept (`FF` for hex, `-5` for digits), and `even`'s callable refuses what
#: its pattern admits, so each half of the converter is exercised on its own.
APP_CONVERTERS: dict[str, tuple[Callable[[str], PathValue], str]] = {
    "hex": (_hex, r"([0-9a-f]+)"),
    "even": (_even, r"([0-9]+)"),
    "word": (str, r"([a-z]+)"),
    "shout": (str.upper, r"([^/]+)"),
    "digits": (int, r"([0-9]{1,3})"),
}
Route.CONVERTERS.update(APP_CONVERTERS)

CASES: tuple[Case, ...] = (
    # int — valid, sign, leading zeros, boundaries
    Case("int", "42", 42),
    Case("int", "0", 0),
    Case("int", "007", 7),
    Case("int", "-5", -5),
    Case("int", "+5", 5),
    Case("int", "-0", 0),
    Case("int", str(I64_MAX), I64_MAX),
    Case("int", str(I64_MIN), I64_MIN),
    Case("int", "0" * 300 + "1", 1),
    # int — out of range, invalid
    Case("int", str(I64_MAX + 1), None),
    Case("int", str(I64_MIN - 1), None),
    Case("int", "99999999999999999999", None),
    Case("int", "1" * 300, None),
    Case("int", "abc", None),
    Case("int", "1.5", None),
    Case("int", "1_000", None),
    Case("int", "0x10", None),
    Case("int", "1e3", None),
    Case("int", "-", None),
    Case("int", "--5", None),
    # int — percent-encoded: judged decoded
    Case("int", "%31%32", 12),
    Case("int", "%2B5", 5),
    Case("int", "%2D7", -7),
    Case("int", "%30" * 100 + "5", 5),
    Case("int", "%205", None),
    Case("int", "5%20", None),
    Case("int", "%D9%A3", None),
    Case("int", "%EF%BC%91", None),
    # float
    Case("float", "1.5", 1.5),
    Case("float", "-.25", -0.25),
    Case("float", "3.", 3.0),
    Case("float", "7", 7.0),
    Case("float", "1E10", 1e10),
    Case("float", "+2.5e-3", 2.5e-3),
    Case("float", "1e-999", 0.0),
    Case("float", "1.7976931348623157e308", 1.7976931348623157e308),
    Case("float", "1e999", None),
    Case("float", "-1e999", None),
    Case("float", "nan", None),
    Case("float", "inf", None),
    Case("float", "-inf", None),
    Case("float", "0x1p3", None),
    Case("float", "1_0", None),
    Case("float", "abc", None),
    Case("float", ".", None),
    Case("float", "1e", None),
    Case("float", "1.5.2", None),
    Case("float", "%31.5", 1.5),
    Case("float", "%6E%61%6E", None),
    # bool
    Case("bool", "true", True),
    Case("bool", "1", True),
    Case("bool", "false", False),
    Case("bool", "0", False),
    Case("bool", "True", None),
    Case("bool", "FALSE", None),
    Case("bool", "yes", None),
    Case("bool", "no", None),
    Case("bool", "2", None),
    Case("bool", "01", None),
    Case("bool", "%74rue", True),
    Case("bool", "%30", False),
    # uuid
    Case("uuid", UUID, UUID),
    Case("uuid", UUID.upper(), UUID.upper()),
    Case("uuid", UUID_MIXED, UUID_MIXED),
    Case("uuid", "%31" + UUID.upper()[1:], UUID.upper()),
    Case("uuid", UUID.upper()[:-1] + "G", None),
    Case("uuid", UUID.replace("-", ""), None),
    Case("uuid", UUID[:-1], None),
    Case("uuid", UUID[:-1] + "g", None),
    Case("uuid", "abcdefghijklmnop", None),
    Case("uuid", "%31" + UUID[1:], UUID),
    # slug
    Case("slug", "hello-world_2", "hello-world_2"),
    Case("slug", "A", "A"),
    Case("slug", "a.b", None),
    Case("slug", "a%20b", None),
    Case("slug", "caf%C3%A9", None),
    Case("slug", "a%2Db", "a-b"),
    # str — every segment, decoded
    Case("str", "hello", "hello"),
    Case("str", "a%20b", "a b"),
    Case("str", "abc", "abc"),
    # application converters — pattern is the match test, callable the value
    Case("hex", "ff", 255),
    Case("hex", "0", 0),
    Case("hex", "%66f", 255),
    Case("hex", "FF", None),
    Case("hex", "0x1f", None),
    Case("hex", "zz", None),
    Case("even", "4", 4),
    Case("even", "%34", 4),
    Case("even", "3", None),
    Case("even", "abc", None),
    Case("word", "abc", "abc"),
    Case("word", "%61b", "ab"),
    Case("word", "ab1", None),
    Case("shout", "abc", "ABC"),
    Case("shout", "a%20b", "A B"),
    Case("digits", "123", 123),
    Case("digits", "007", 7),
    Case("digits", "1234", None),
    Case("digits", "-5", None),
)

ROUTE_PREFIX = {
    "int": "i",
    "float": "f",
    "bool": "b",
    "uuid": "u",
    "slug": "s",
    "str": "t",
    "hex": "h",
    "even": "e",
    "word": "w",
    "shout": "sh",
    "digits": "d",
}


def case_path(case: Case) -> str:
    return f"/{ROUTE_PREFIX[case.converter]}/{case.segment}"


def describe(value: PathValue) -> dict[str, str]:
    """The exact identity of a value: its type and its repr."""
    return {"type": type(value).__name__, "repr": repr(value)}


# ── Apps under test ──────────────────────────────────────────────────────────


async def _report(request, v):
    return Response.json(describe(v))


async def _ws_report(ws):
    await ws.accept()
    await ws.send_json(describe(ws.path_params["v"]))
    await ws.close()


def _build_app(title: str) -> HyperApp:
    built = HyperApp(title=title)
    for converter, prefix in ROUTE_PREFIX.items():
        pattern_tail = "{v}" if converter == "str" else f"{{v:{converter}}}"
        built.get(f"/{prefix}/{pattern_tail}")(_report)
        built.websocket(f"/ws/{prefix}/{pattern_tail}")(_ws_report)
    return built


#: Served in-process through the Python router (TestClient, ASGI).
app = _build_app("typed-path-params-asgi")
#: Served by the native server in a subprocess, with raw fast routes beside it.
native_app = _build_app("typed-path-params-native")


def _fast_n(n):
    """A positional fast-path handler: the int the native layer built, exactly."""
    return (200, "application/json", json.dumps(describe(n)).encode(), None)


@native_app.on_startup
def _register_fast_routes():
    # Path-sourced typed parameter on the positional fast path.
    native._server_add_route_fast(
        "GET", "/fp/{n}", _fast_n, "simple_sync", "n:int", _fast_n
    )
    # Query-sourced typed parameter on the positional fast path.
    native._server_add_route_fast(
        "GET", "/fq", _fast_n, "simple_sync", "n:int", _fast_n
    )
    # Cached dispatch for keys that fit; a key past the cache-key buffer is
    # answered by the uncached twin, which the padded requests below reach.
    native._server_enable_response_cache()


# ── Raw HTTP / WebSocket clients ─────────────────────────────────────────────


def raw_get(host: str, port: int, path: str | bytes) -> tuple[int, bytes]:
    """One GET; a ``bytes`` path is put on the wire as those octets, unescaped."""
    target = path if isinstance(path, bytes) else path.encode()
    req = (
        b"GET "
        + target
        + f" HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode()
    )
    chunks: list[bytes] = []
    with socket.create_connection((host, port), timeout=SOCKET_TIMEOUT_S) as s:
        s.settimeout(SOCKET_TIMEOUT_S)
        s.sendall(req)
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, body


def ws_first_message(host: str, port: int, path: str) -> tuple[int, bytes]:
    """Upgrade on `path`; the handshake status and, on 101, the first text frame."""
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    with socket.create_connection((host, port), timeout=SOCKET_TIMEOUT_S) as s:
        s.settimeout(SOCKET_TIMEOUT_S)
        s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            b = s.recv(4096)
            if not b:
                break
            buf += b
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        if status != 101:
            return status, b""
        while len(rest) < 2:
            rest += s.recv(4096)
        length = rest[1] & 0x7F
        offset = 2
        if length == 126:
            while len(rest) < 4:
                rest += s.recv(4096)
            length = int.from_bytes(rest[2:4], "big")
            offset = 4
        while len(rest) < offset + length:
            rest += s.recv(4096)
        return status, rest[offset : offset + length]


def asgi_ws_first_message(path: str) -> tuple[str, dict[str, str] | None]:
    """Drive the ASGI WebSocket entry with a decoded path, as an ASGI server does."""
    sent: list[dict[str, object]] = []
    inbox = [{"type": "websocket.connect"}, {"type": "websocket.disconnect"}]

    async def receive():
        return inbox.pop(0) if inbox else {"type": "websocket.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "websocket",
        "path": unquote(path),
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
        "subprotocols": [],
    }
    asyncio.run(app(scope, receive, send))
    for message in sent:
        if message["type"] == "websocket.send":
            return "sent", json.loads(message["text"])
        if message["type"] == "websocket.close":
            return f"close:{message.get('code')}", None
    return "nothing", None


# ── Checks ───────────────────────────────────────────────────────────────────


def expected_label(case: Case) -> str:
    return "404" if case.expect is None else f"{describe(case.expect)}"


def check_python_dispatch() -> None:
    client = TestClient(app)
    unmatched = client.get("/no/such/route")
    for case in CASES:
        path = case_path(case)
        resp = client.get(path)
        if case.expect is None:
            check(
                f"asgi {path} → the unmatched-path 404",
                resp.status == 404 and resp.body == unmatched.body,
                f"status={resp.status} body={resp.body[:120]!r}",
            )
        else:
            got = resp.json() if resp.status == 200 else None
            check(
                f"asgi {path} → {expected_label(case)}",
                resp.status == 200 and got == describe(case.expect),
                f"status={resp.status} got={got}",
            )


def check_native_http(host: str, port: int) -> None:
    unmatched_status, unmatched_body = raw_get(host, port, "/no/such/route")
    check(
        "native unmatched path is the unified 404",
        unmatched_status == 404
        and json.loads(unmatched_body) == {"detail": "Not Found", "status": 404},
        f"{unmatched_status} {unmatched_body!r}",
    )
    for case in CASES:
        path = case_path(case)
        status, body = raw_get(host, port, path)
        if case.expect is None:
            check(
                f"native {path} → the unmatched-path 404",
                status == 404 and body == unmatched_body,
                f"status={status} body={body[:120]!r}",
            )
        else:
            got = json.loads(body) if status == 200 else None
            check(
                f"native {path} → {expected_label(case)}",
                status == 200 and got == describe(case.expect),
                f"status={status} got={got}",
            )


def check_native_websocket(host: str, port: int) -> None:
    for case in CASES:
        path = "/ws" + case_path(case)
        status, frame = ws_first_message(host, port, path)
        if case.expect is None:
            check(
                f"native ws {path} → 404 before any 101",
                status == 404,
                f"status={status}",
            )
        else:
            got = json.loads(frame) if status == 101 and frame else None
            check(
                f"native ws {path} → {expected_label(case)}",
                status == 101 and got == describe(case.expect),
                f"status={status} got={got}",
            )


def check_asgi_websocket() -> None:
    for case in CASES:
        path = "/ws" + case_path(case)
        outcome, got = asgi_ws_first_message(path)
        if case.expect is None:
            check(
                f"asgi ws {path} → not routed (4004)",
                outcome == "close:4004",
                f"outcome={outcome} got={got}",
            )
        else:
            check(
                f"asgi ws {path} → {expected_label(case)}",
                outcome == "sent" and got == describe(case.expect),
                f"outcome={outcome} got={got}",
            )


#: Paths whose octets, percent-decoded, are not UTF-8: a lone continuation
#: byte, a truncated sequence, an encoded surrogate, an overlong slash. Each
#: sits under the ``str`` route, which matches ANY segment — so a 404 here is
#: the text rule, not a converter refusing it.
NOT_UTF8 = ("/t/%FF", "/t/%C3", "/t/%ED%A0%80", "/t/%C0%AF", "/t/ok%80ok")
#: The same octets sent raw rather than percent-encoded.
NOT_UTF8_RAW = (b"/t/\xff", b"/t/caf\xe9")


def asgi_http(path: str) -> tuple[int, bytes]:
    """Drive the ASGI HTTP entry with ``raw_path`` as the octets and ``path``
    as an ASGI server decodes it (invalid bytes replaced by U+FFFD)."""
    sent: list[dict[str, object]] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": unquote(path),
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
    }
    asyncio.run(app(scope, receive, send))
    status = next(int(m["status"]) for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, body


def check_not_utf8_python() -> None:
    """A path that is not UTF-8 names no route: the unified 404 through the
    TestClient and ASGI HTTP, no route through ASGI WebSocket — never a handler
    reading the segment with U+FFFD in place of what the client sent."""
    client = TestClient(app)
    unmatched = client.get("/no/such/route")
    good = client.get("/t/caf%C3%A9")
    check(
        "control: a UTF-8 segment reaches the str route as its text",
        good.status == 200 and good.json() == describe("café"),
        f"{good.status} {good.body[:120]!r}",
    )
    for path in NOT_UTF8:
        resp = client.get(path)
        check(
            f"testclient {path} → the unmatched-path 404",
            resp.status == 404 and resp.body == unmatched.body,
            f"status={resp.status} body={resp.body[:120]!r}",
        )
        status, body = asgi_http(path)
        check(
            f"asgi http {path} → the unified 404",
            status == 404
            and json.loads(body) == {"detail": "Not Found", "status": 404},
            f"status={status} body={body[:120]!r}",
        )
        outcome, got = asgi_ws_first_message("/ws" + path)
        check(
            f"asgi ws /ws{path} → not routed (4004)",
            outcome == "close:4004",
            f"outcome={outcome} got={got}",
        )
    resp = client.get("/t/\udcff")
    check(
        "testclient: a raw invalid octet (a lone surrogate in the test's str) → 404",
        resp.status == 404 and resp.body == unmatched.body,
        f"status={resp.status}",
    )


def check_not_utf8_native(host: str, port: int) -> None:
    """The same rule on the native server: HTTP, the fast route, and the
    WebSocket gate (404 before any 101)."""
    _, unmatched_body = raw_get(host, port, "/no/such/route")
    for path in (*NOT_UTF8, *NOT_UTF8_RAW, b"/fp/%FF"):
        status, body = raw_get(host, port, path)
        check(
            f"native {path!r} → the unmatched-path 404",
            status == 404 and body == unmatched_body,
            f"status={status} body={body[:120]!r}",
        )
    for path in NOT_UTF8:
        status, _ = ws_first_message(host, port, "/ws" + path)
        check(f"native ws /ws{path} → 404 before any 101", status == 404, f"{status}")


FAST_PAD = "&pad=" + "p" * 1100


def check_native_fast_routes(host: str, port: int) -> None:
    int_cases = [c for c in CASES if c.converter == "int"]
    unmatched_status, unmatched_body = raw_get(host, port, "/no/such/route")
    for case in int_cases:
        path = f"/fp/{case.segment}"
        status, body = raw_get(host, port, path)
        if case.expect is None:
            check(
                f"fast path {path} → the unmatched-path 404",
                status == unmatched_status and body == unmatched_body,
                f"status={status} body={body[:120]!r}",
            )
        else:
            got = json.loads(body) if status == 200 else None
            check(
                f"fast path {path} → {expected_label(case)}",
                status == 200 and got == describe(case.expect),
                f"status={status} got={got}",
            )
    for suffix, label in (("", "cached"), (FAST_PAD, "uncached")):
        for case in int_cases:
            path = f"/fq?n={case.segment}{suffix}"
            status, body = raw_get(host, port, path)
            name = f"fast query ({label}) n={case.segment[:40]}"
            # In a query string a literal `+` is a space, so `+5` is " 5".
            expect = None if "+" in case.segment else case.expect
            if expect is None:
                check(
                    f"{name} → 400",
                    status == 400
                    and json.loads(body)
                    == {"detail": "invalid query parameter", "status": 400},
                    f"status={status} body={body[:120]!r}",
                )
            else:
                got = json.loads(body) if status == 200 else None
                check(
                    f"{name} → {expected_label(case)}",
                    status == 200 and got == describe(expect),
                    f"status={status} got={got}",
                )


def check_route_match_and_metadata() -> None:
    for case in CASES:
        pattern_tail = "{v}" if case.converter == "str" else f"{{v:{case.converter}}}"
        route = Route("GET", f"/x/{pattern_tail}", _report)
        decoded = unquote(case.segment)
        got = route.match(f"/x/{decoded}")
        if case.expect is None:
            check(
                f"Route.match {case.converter} {case.segment[:40]!r} → no match",
                got is None,
                f"got={got}",
            )
        else:
            value = None if got is None else got["v"]
            check(
                f"Route.match {case.converter} {case.segment[:40]!r} → {expected_label(case)}",
                value is not None and describe(value) == describe(case.expect),
                f"got={got}",
            )
    route = Route("GET", "/m/{a:int}/{b:uuid}/{c:slug}/{d:float}/{e:bool}/{f}", _report)
    check(
        "the native server is told every built-in converter by name",
        _build_param_types_json(
            route.param_names, route.param_converters, route.param_kinds
        )
        == "a:int|b:uuid|c:slug|d:float|e:bool|f:str",
        _build_param_types_json(
            route.param_names, route.param_converters, route.param_kinds
        ),
    )
    app_route = Route("GET", "/m/{a:hex}/{b:digits}/{c:int}/{d:shout}", _report)
    check(
        "an application converter reaches the native server as text, even one "
        "whose callable is int (so its pattern is not skipped)",
        _build_param_types_json(
            app_route.param_names, app_route.param_converters, app_route.param_kinds
        )
        == "a:str|b:str|c:int|d:str",
        _build_param_types_json(
            app_route.param_names, app_route.param_converters, app_route.param_kinds
        ),
    )
    check(
        "the route names exactly its application-converter positions",
        [name for name, _ in app_route.app_converters] == ["a", "b", "d"]
        and all(type(c) is AppPathConverter for _, c in app_route.app_converters),
        repr(app_route.app_converters),
    )


def main() -> bool:
    print("=" * 70)
    print("Typed path parameters: the converter's value, or the unmatched 404")
    print("=" * 70)

    check_route_match_and_metadata()
    check_python_dispatch()
    check_asgi_websocket()
    check_not_utf8_python()

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    with AppRunner(
        "test_typed_path_params:native_app",
        port=PORT,
        env={"PYTHONPATH": pythonpath},
    ) as r:
        time.sleep(0.1)
        check_native_http(r.host, r.port)
        check_native_websocket(r.host, r.port)
        check_native_fast_routes(r.host, r.port)
        check_not_utf8_native(r.host, r.port)

    return finish()


if __name__ == "__main__":
    run_main(main)
