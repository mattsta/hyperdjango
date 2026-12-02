# hyper-test: e2e
"""A percent-escape that decodes to bytes that are not UTF-8 is refused, not read as Latin-1.

What was wrong: ``url_decode`` and ``parse_query_string`` percent-decoded to
bytes and then built the ``str`` with "UTF-8 first, Latin-1 if that fails".
``%FF`` is not UTF-8, so it came back as ``'ÿ'`` — and ``%C3%BF``, the UTF-8
spelling of that same character, also came back as ``'ÿ'``. Two different byte
strings gave one answer, and the caller could not tell which decoding had been
applied. Every request's query string and every urlencoded form body goes
through that parser, so a handler was handed text the client never sent as
text; the form path even ran the body through ``decode("utf-8",
errors="replace")`` first, turning a raw non-UTF-8 byte into U+FFFD without a
word.

Why it matters: a value that means one thing to the client and another to the
server is the shape of every canonicalisation bug — a lookup, a signature, a
uniqueness check or a permission name compared against a reading the client
did not write.

What this proves: the text decoders refuse bytes that are not UTF-8 with a
UnicodeDecodeError that names the field (key or value) and the offset;
valid UTF-8 — including a non-BMP code point, ``+`` as space in a query
string and ``%2B`` as a literal plus — decodes exactly; ``url_decode_bytes``
gives every byte back; and on a running server ``?q=%FF`` (and a form body of
``q=%FF`` or a raw ``0xFF``) is a 400 carrying the unified ``{"detail",
"status"}`` body while ``?q=%C3%BF`` is ``'ÿ'``. A WebSocket handler that reads
a query string that is not UTF-8 closes the connection with 1007, the code the
native frame reader already uses for non-UTF-8 text, instead of 1011.

Peak RSS: 134 MB (one fixture server; every input is under 1 KiB).
"""

import base64
import json
import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get, http_post  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.exceptions import HTTPException  # noqa: E402
from hyperdjango.native import (  # noqa: E402
    parse_query_string,
    url_decode,
    url_decode_bytes,
    url_encode,
)
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.reads import field, parse_json_object  # noqa: E402

PORT = TEST_PORTS["url_decode_utf8"]

app = HyperApp(title="url-decode-utf8-fixture")


@app.get("/echo")
def echo_route(request):
    return Response.json({"q": request.query("q")})


@app.get("/slash/")
def slash_route(request):
    return Response.json({"q": request.query("q")})


@app.post("/form")
async def form_route(request):
    form = await request.form()
    return Response.json({"q": form["q"][0]})


@app.websocket("/ws")
async def ws_route(ws):
    await ws.accept()
    await ws.send_text(ws.query("q") or "")
    await ws.close()


def _fast_q(q):
    """A positional fast-path handler: the str the native layer built, exactly."""
    return (200, "application/json", json.dumps({"q": q}).encode(), None)


@app.on_startup
def _register_fast_routes():
    # A query-sourced str parameter on the native positional fast path: read
    # from the query string without a Request, so it must read it as
    # Request.query_params does — UTF-8 text or the same 400.
    native._server_add_route_fast(
        "GET", "/fastq", _fast_q, "simple_sync", "q:str", _fast_q
    )


# ── Unit: the decoders ───────────────────────────────────────────────────────


def _refusal(fn, arg: str) -> UnicodeDecodeError | None:
    try:
        fn(arg)
    except UnicodeDecodeError as exc:
        return exc
    return None


def test_two_byte_strings_are_no_longer_one_answer() -> None:
    check("%C3%BF decodes to 'ÿ'", url_decode("%C3%BF") == "\xff")
    exc = _refusal(url_decode, "%FF")
    check("%FF is refused", exc is not None)
    if exc is not None:
        check(
            "the refusal names what was refused",
            exc.reason.startswith("percent-decoded text:"),
            f"reason={exc.reason!r}",
        )
        check("the refusal names the offset", exc.start == 0, f"start={exc.start}")
    exc = _refusal(url_decode, "ab%C3%28")
    check(
        "an invalid continuation is refused at its offset in the decoded bytes",
        exc is not None and exc.start == 2 and exc.object == b"ab\xc3(",
        f"exc={exc!r}",
    )
    check(
        "the refusal is a ValueError",
        isinstance(_refusal(url_decode, "%80"), ValueError),
    )


def test_query_string_names_key_or_value() -> None:
    exc = _refusal(parse_query_string, "ok=1&%FF=1")
    check(
        "a key that is not UTF-8 is refused as the key",
        exc is not None and exc.reason.startswith("query-string key:"),
        f"exc={exc!r}",
    )
    exc = _refusal(parse_query_string, "ok=1&q=x%FF")
    check(
        "a value that is not UTF-8 is refused as the value, at its offset",
        exc is not None
        and exc.reason.startswith("query-string value:")
        and exc.start == 1,
        f"exc={exc!r}",
    )
    check(
        "a lone-surrogate encoding is refused",
        _refusal(parse_query_string, "q=%ED%A0%80") is not None,
    )
    check(
        "an overlong encoding is refused",
        _refusal(parse_query_string, "q=%C0%80") is not None,
    )


def test_valid_utf8_decodes_exactly() -> None:
    check("non-BMP", url_decode("%F0%9F%98%80") == "\U0001f600")
    check("url_decode keeps '+' as itself", url_decode("a+b") == "a+b")
    check(
        "query string: '+' is a space and %2B is a plus",
        parse_query_string("q=a+b%2Bc") == {"q": ["a b+c"]},
        f"got {parse_query_string('q=a+b%2Bc')!r}",
    )
    check(
        "query string: non-BMP key and value",
        parse_query_string("%F0%9F%98%80=%E2%82%AC") == {"\U0001f600": ["€"]},
    )
    check(
        "query string: %C3%BF is 'ÿ'",
        parse_query_string("q=%C3%BF") == {"q": ["\xff"]},
    )
    for text in ("", "plain", "é ü", "\U0001f600€", "a+b&c=d%"):
        check(
            f"url_decode(url_encode({text!r})) is the text",
            url_decode(url_encode(text)) == text,
        )


def test_url_decode_bytes_gives_every_byte_back() -> None:
    every = bytes(range(256))
    check(
        "every byte survives url_encode → url_decode_bytes",
        url_decode_bytes(url_encode(every)) == every,
    )
    check("%FF is the byte 0xFF", url_decode_bytes("%FF") == b"\xff")
    check("%C3%BF is two bytes", url_decode_bytes("%C3%BF") == b"\xc3\xbf")
    check("empty is empty bytes", url_decode_bytes("") == b"")
    check("no escape is the input's bytes", url_decode_bytes("abc") == b"abc")
    check("a bare % is kept", url_decode_bytes("100%") == b"100%")


def test_request_answers_400() -> None:
    try:
        got = Request(query_string="q=%FF").query_params
    except HTTPException as exc:
        check("Request.query_params: 400", exc.status_code == 400, f"{exc.status_code}")
        check(
            "the 400 says the query string is not UTF-8",
            "Query string is not valid UTF-8" in exc.detail,
            exc.detail,
        )
    else:
        check("Request.query_params: 400", False, f"answered {got!r}")


# ── E2E: on the wire ─────────────────────────────────────────────────────────


def _assert_unified_400(label: str, status: int, body: str) -> None:
    check(f"{label}: 400", status == 400, f"got {status} {body[:200]!r}")
    parsed = parse_json_object(body)
    check(
        f"{label}: the unified body",
        field(parsed, "status", int) == 400
        and "not valid UTF-8" in field(parsed, "detail", str),
        f"body={parsed!r}",
    )


def _ws_first_frame(path: str) -> tuple[int, bytes]:
    """Upgrade on ``path`` and return the first server frame (opcode, payload)."""
    key = base64.b64encode(os.urandom(16))
    request = (
        (
            f"GET {path} HTTP/1.1\r\nHost: t\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
        ).encode()
        + b"Sec-WebSocket-Key: "
        + key
        + b"\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", PORT), timeout=10) as sock:
        sock.sendall(request)
        data = b""
        while b"\r\n\r\n" not in data:
            piece = sock.recv(4096)
            if not piece:
                return (-1, data)
            data += piece
        head, _, rest = data.partition(b"\r\n\r\n")
        if not head.startswith(b"HTTP/1.1 101"):
            return (-1, head)
        while len(rest) < 2 or len(rest) < 2 + (rest[1] & 0x7F):
            piece = sock.recv(4096)
            if not piece:
                break
            rest += piece
    if len(rest) < 2:
        return (-1, rest)
    length = rest[1] & 0x7F
    return (rest[0] & 0x0F, rest[2 : 2 + length])


def _raw_get(target: bytes) -> tuple[int, dict[str, str], bytes]:
    """One GET whose request target is sent as the given OCTETS, unescaped —
    what a client that does not percent-encode puts on the wire."""
    with socket.create_connection(("127.0.0.1", PORT), timeout=10) as sock:
        sock.sendall(
            b"GET " + target + b" HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n"
        )
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1])
    headers = {
        k.strip().lower(): v.strip()
        for k, _, v in (line.decode("latin-1").partition(":") for line in lines[1:])
    }
    return status, headers, body


def test_raw_octets_on_the_wire() -> None:
    """The server hands the query as the Latin-1 image of its octets; parsing
    that image's UTF-8 form read a raw UTF-8 'ÿ' (C3 BF) as 'Ã¿'."""
    status, _, body = _raw_get(b"/echo?q=\xc3\xbf")
    check(
        "a raw UTF-8 query reads as the text it spells",
        status == 200 and json.loads(body) == {"q": "\xff"},
        f"{status} {body!r}",
    )
    status, _, body = _raw_get(b"/echo?q=\xff")
    _assert_unified_400(
        "a raw 0xFF query byte", status, body.decode("utf-8", "replace")
    )
    status, headers, _ = _raw_get(b"/slash?q=\xc3\xbf&r=%26")
    check(
        "APPEND_SLASH redirects with the query's octets percent-encoded",
        status == 301 and headers.get("location") == "/slash/?q=%C3%BF&r=%26",
        f"{status} {headers.get('location')!r}",
    )


def test_in_process_append_slash() -> None:
    """The in-process dispatch (TestClient, ASGI) answers APPEND_SLASH as the
    native server does: its redirect once raised NameError (a 500) when the
    request carried a query."""
    r = TestClient(app).get("/slash?q=%C3%BF&r=%26")
    check(
        "in process, APPEND_SLASH redirects with the query intact",
        r.status == 301 and r.headers.get("location") == "/slash/?q=%C3%BF&r=%26",
        f"{r.status} {r.headers.get('location')!r}",
    )


def test_on_the_wire() -> None:
    with AppRunner("scripts.test_url_decode_utf8:app", port=PORT) as runner:
        r = http_get(runner.url("/echo?q=%FF"))
        _assert_unified_400("GET ?q=%FF", r.status, r.body)

        r = http_get(runner.url("/echo?q=%C3%BF"))
        check(
            "GET ?q=%C3%BF is 'ÿ'",
            r.status == 200 and json.loads(r.body) == {"q": "\xff"},
            f"{r.status} {r.body!r}",
        )

        form_ct = "application/x-www-form-urlencoded"
        r = http_post(runner.url("/form"), body=b"q=%FF", content_type=form_ct)
        _assert_unified_400("POST form q=%FF", r.status, r.body)

        r = http_post(runner.url("/form"), body=b"q=\xff", content_type=form_ct)
        _assert_unified_400("POST form with a raw 0xFF byte", r.status, r.body)

        r = http_post(runner.url("/form"), body=b"q=%C3%BF", content_type=form_ct)
        check(
            "POST form q=%C3%BF is 'ÿ'",
            r.status == 200 and json.loads(r.body) == {"q": "\xff"},
            f"{r.status} {r.body!r}",
        )

        opcode, payload = _ws_first_frame("/ws?q=%C3%BF")
        check(
            "WebSocket ?q=%C3%BF sends 'ÿ'",
            opcode == 0x1 and payload == "\xff".encode(),
            f"opcode={opcode} payload={payload!r}",
        )

        opcode, payload = _ws_first_frame("/ws?q=%FF")
        code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else -1
        check(
            "WebSocket ?q=%FF closes with 1007",
            opcode == 0x8 and code == 1007,
            f"opcode={opcode} code={code} payload={payload!r}",
        )
        test_raw_octets_on_the_wire()
        test_fast_path_reads_the_query_as_request_does()


def _request_refusal(query: bytes) -> str:
    """The sentence Request.query_params refuses ``query`` (wire octets) with."""
    try:
        Request(query_string=query.decode("latin-1")).query_params
    except HTTPException as exc:
        return exc.detail
    return ""


def test_fast_path_reads_the_query_as_request_does() -> None:
    """The native positional fast path hands a query value to the handler
    without a Request. It once decoded that value as Latin-1: ``?q=%C3%BF``
    reached the handler as 'Ã¿' and ``?q=%FF`` as 'ÿ' — a value the parser
    every other path uses refuses. It now judges the whole query string as
    Request.query_params does, so a pair it does not bind that is not text
    refuses the request too, with the same sentence."""
    for query, label in (
        (b"q=%FF", "?q=%FF"),
        (b"q=\xff", "a raw 0xFF query byte"),
        (b"%FF=1&q=x", "another pair's NAME is not UTF-8"),
        (b"q=x&z=%C3", "another pair's value ends mid-character"),
    ):
        status, _, body = _raw_get(b"/fastq?" + query)
        text = body.decode("utf-8", "replace")
        _assert_unified_400(f"fast path, {label}", status, text)
        expected = _request_refusal(query)
        check(
            f"fast path, {label}: Request's sentence",
            status == 400
            and expected != ""
            and field(parse_json_object(body.decode("utf-8")), "detail", str)
            == expected,
            f"{text!r} vs {expected!r}",
        )
    for target, label in (
        (b"/fastq?q=%C3%BF", "fast path ?q=%C3%BF is 'ÿ'"),
        (
            b"/fastq?q=\xc3\xbf",
            "fast path, a raw UTF-8 query reads as the text it spells",
        ),
        (b"/fastq?%71=%C3%BF", "fast path, a percent-encoded NAME names the parameter"),
    ):
        status, _, body = _raw_get(target)
        check(
            label,
            status == 200 and json.loads(body) == {"q": "\xff"},
            f"{status} {body!r}",
        )


def main() -> bool:
    print("\n── the decoders ──")
    test_two_byte_strings_are_no_longer_one_answer()
    test_query_string_names_key_or_value()
    test_valid_utf8_decodes_exactly()
    test_url_decode_bytes_gives_every_byte_back()
    test_request_answers_400()
    test_in_process_append_slash()
    print("\n── on the wire ──")
    test_on_the_wire()
    return finish()


if __name__ == "__main__":
    run_main(main)
