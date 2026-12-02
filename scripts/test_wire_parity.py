#!/usr/bin/env python3
"""One response, one wire: the ASGI path and the native path emit the same thing.

What was wrong. HTTP field names are case-insensitive, so ``Content-Length`` and
``content-length`` name the SAME header — but ``Response.headers`` is a plain
dict, and every body-rewriting middleware in the platform writes the lower-case
spelling (``CompressionMiddleware`` after gzipping, ``VersionMiddleware`` after
injecting its meta tag into an HTML document) beside whatever a handler had
already set. ``Response.send`` emitted every dict key, so the ASGI wire carried
two conflicting ``Content-Length`` headers; the native path did not, because
``_serialize_extra_headers`` dropped the header case-insensitively and Zig
frames the length from the real body — the two supported serving paths
disagreed about the same response. The same missing rule let a header value with
no wire form through: header values are Latin-1 on the wire, but
``_sanitize_header`` only stripped control characters, so a non-Latin-1 value —
``Content-Disposition: attachment; filename="résumé-履歴書.pdf"``, which
``services/forms_demo`` built by hand out of an uploaded file's own name —
reached ``Response.send``'s ``encode("latin-1")`` and raised
``UnicodeEncodeError`` there, OUTSIDE every error boundary (``handle()`` has
already returned by then), while the native serializer put the raw UTF-8 bytes
on the wire.

Why it mattered. Two ``Content-Length`` headers is the response-smuggling
shape: an intermediary that honours the first reads 41 bytes of a 3401-byte
body and parses the remainder as a second response, while an h11-backed server
rejects the response outright and turns a 200 into a connection error. And a
non-Latin-1 header meant a user who uploaded ``résumé.pdf`` could make the
download endpoint fail for themselves — under an external ASGI server not as a
500 with a body but as an exception thrown after the application returned, so
the server logs "Exception in ASGI application" and drops the connection with
no response at all, while the same request under the native server succeeded
with a header no proxy is required to accept.

Where the rule lives. In the two SERIALIZERS, which already walk a response's
headers once each, and not in the mapping: a header write runs for every header
of every request on every server thread, so it stays a plain dict store with no
Python and nothing shared on it. ``Response._wire_headers`` (ASGI) and
``app._serialize_extra_headers`` (native) each fold names to their lower-case
wire spelling, emit exactly one ``Content-Length``, sanitize, and drop — with a
warning naming the header — a value that has no Latin-1 form. Dropping rather
than raising is the point: by the time either runs, ``handle()`` has returned,
so an exception is a connection with no response at all instead of a response
missing one header.

What this proves. For a handler-set ``Content-Length`` under
``CompressionMiddleware`` and under ``VersionMiddleware``'s HTML injection, the
ASGI wire and the native tuple carry the same status, the same header set folded
to one spelling, exactly ONE ``Content-Length`` equal to the framed bytes, and
the same body. Every spelling a handler or middleware writes reaches the wire
folded, once. A header value that is not Latin-1 encodable leaves that header
absent from BOTH wires with a warning that names it, and no exception anywhere —
while a Latin-1 value such as ``café`` still goes out. No module under
``hyperdjango/`` or ``services/`` builds a ``Content-Disposition`` by hand. A
guarded WebSocket route refuses an anonymous connection on the ASGI backend,
before any accept, with the status the native upgrade gate would have written —
the same verdict ladder, evaluated by the same function. And a static asset
carries the same ``; charset=utf-8`` through ``Response.file``,
``HyperApp(static=…)`` and ``StaticFilesMiddleware``.

Reverting the ASGI serializer's Content-Length dedupe (letting a handler-set
value through beside the framed one) fails the one-Content-Length checks;
reverting either serializer's name folding fails the folding checks; reverting
the Latin-1 drop fails the drop checks and makes the ASGI path raise;
reverting the WebSocket guard evaluation in ``_handle_websocket`` lets an
anonymous connection into a guarded room; reverting the charset fails the four
static checks.

Peak RSS: 96 MB (run JSON ``peak_rss_mb``). No server, no database.

# hyper-test: unit

Usage:
    uv run hyper-test wire_parity
"""

import asyncio
import pathlib
import shutil
import sys
import tempfile
from dataclasses import dataclass, field

from hyperdjango.app import (
    HyperApp,
    _native_upgrade_gate,
    _response_to_zig_tuple,
)
from hyperdjango.logging import logger
from hyperdjango.request import Request
from hyperdjango.response import (
    Response,
    content_disposition_attachment,
    guess_content_type,
)
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    VersionMiddleware,
)
from hyperdjango.staticfiles import StaticFilesMiddleware
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.websocket import UPGRADE_FAIL_CLOSED_STATUS, evaluate_upgrade_guard

# The shared source reader lives beside this file; the runner invokes scripts
# from the repository root, where that directory is not on the import path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]

#: A filename whose codepoints have no Latin-1 form at all — the exact shape an
#: uploaded file's own ``filename=`` can carry into a download header.
_NON_LATIN1 = "résumé-履歴書.pdf"


# ── wire readers ────────────────────────────────────────────────────────────


async def _asgi_wire(response: Response) -> tuple[int, list[tuple[str, str]], bytes]:
    """Drive ``Response.send`` against a recording ASGI ``send`` callable."""
    events: list[dict] = []

    async def send(message):
        events.append(message)

    await response.send(send)
    start = events[0]
    headers = [
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in start["headers"]
    ]
    body = b"".join(event.get("body", b"") for event in events[1:])
    return start["status"], headers, body


def _native_wire(response: Response) -> tuple[int, list[tuple[str, str]], bytes]:
    """Read the native enhanced-response tuple back as a header list.

    Zig owns Content-Type (the tuple's second field) and frames Content-Length
    from the body it is handed, so both are reconstructed here exactly as the
    native server writes them — that is what makes the two wires comparable.
    """
    status, content_type, body, extra = _response_to_zig_tuple(response)
    headers = [("content-type", content_type), ("content-length", str(len(body)))]
    for line in (extra or "").split("\r\n"):
        if not line:
            continue
        name, _, value = line.partition(":")
        headers.append((name.strip().lower(), value.strip()))
    return status, headers, body


def _request(path: str, headers: dict[str, str] | None = None) -> Request:
    return Request(
        method="GET",
        path=path,
        headers=headers or {},
        query_string="",
        body=b"",
    )


def _dispatch(app: HyperApp, path: str, headers: dict[str, str] | None = None):
    return asyncio.run(app.handle(_request(path, headers)))


def _count(headers: list[tuple[str, str]], name: str) -> int:
    return sum(1 for key, _ in headers if key.lower() == name)


def _sorted_names(headers: list[tuple[str, str]]) -> list[str]:
    return sorted(key.lower() for key, _ in headers)


# ── the matrix ──────────────────────────────────────────────────────────────


def _compression_app() -> HyperApp:
    app = HyperApp(title="wp-compress")
    app.use(CompressionMiddleware(min_size=100))

    payload = b"x" * 2000

    @app.get("/stale-length")
    async def stale_length(request):
        # The spelling a handler naturally writes, beside the one the
        # middleware writes after it rewrites the body.
        return Response(
            body=payload,
            content_type="text/plain",
            headers={"Content-Length": str(len(payload))},
        )

    @app.get("/plain")
    async def plain(request):
        return Response(body=payload, content_type="text/plain")

    return app


def _version_app() -> HyperApp:
    app = HyperApp(title="wp-version")
    app.use(VersionMiddleware())

    document = b"<html><head></head><body>hi</body></html>"

    @app.get("/page")
    async def page(request):
        return Response(
            body=document,
            content_type="text/html; charset=utf-8",
            headers={"Content-Length": str(len(document))},
        )

    return app


def check_one_content_length_on_both_paths() -> None:
    """A middleware that rewrites the body leaves ONE Content-Length behind."""
    cases = [
        (
            "compression over a handler-set Content-Length",
            _compression_app(),
            "/stale-length",
            {"accept-encoding": "gzip"},
        ),
        (
            "compression, no handler-set header",
            _compression_app(),
            "/plain",
            {"accept-encoding": "gzip"},
        ),
        (
            "version HTML injection over a handler-set Content-Length",
            _version_app(),
            "/page",
            {},
        ),
    ]
    for label, app, path, request_headers in cases:
        asgi_response = _dispatch(app, path, request_headers)
        native_response = _dispatch(app, path, request_headers)

        status, headers, body = asyncio.run(_asgi_wire(asgi_response))
        n_status, n_headers, n_body = _native_wire(native_response)

        count = _count(headers, "content-length")
        check(
            f"{label}: exactly one Content-Length on the ASGI wire",
            count == 1,
            f"{count} header(s): {[v for k, v in headers if k.lower() == 'content-length']}",
        )
        values = [v for k, v in headers if k.lower() == "content-length"]
        check(
            f"{label}: the ASGI Content-Length equals the framed bytes",
            values == [str(len(body))],
            f"header={values} body={len(body)}",
        )
        check(
            f"{label}: same status on both paths",
            status == n_status,
            f"asgi={status} native={n_status}",
        )
        check(
            f"{label}: same body on both paths",
            body == n_body,
            f"asgi={len(body)}B native={len(n_body)}B",
        )
        # x-request-id is a fresh uuid per dispatch, so compare the header SET.
        check(
            f"{label}: same header set on both paths",
            _sorted_names(headers) == _sorted_names(n_headers),
            f"asgi={_sorted_names(headers)} native={_sorted_names(n_headers)}",
        )
        check(
            f"{label}: the native Content-Length equals the framed bytes",
            dict(n_headers)["content-length"] == str(len(n_body)),
            f"{dict(n_headers)['content-length']} vs {len(n_body)}",
        )


def check_header_names_are_folded_by_both_serializers() -> None:
    """Whatever spelling is written, ONE lower-case name reaches each wire."""
    check(
        "a Response's headers are a plain dict, so a write costs one dict store",
        type(Response(headers={"A": "b"}).headers) is dict,
        type(Response(headers={"A": "b"}).headers).__name__,
    )

    def _capitalised() -> Response:
        response = Response.text("pong")
        response.headers["X-Cache"] = "HIT"
        response.headers["Vary"] = "Accept-Encoding"
        return response

    _status, headers, _body = asyncio.run(_asgi_wire(_capitalised()))
    _n_status, n_headers, _n_body = _native_wire(_capitalised())
    for label, wire in (("ASGI", headers), ("native", n_headers)):
        check(
            f"{label}: a capitalised name goes out in its lower-case wire spelling",
            ("x-cache", "HIT") in wire and ("vary", "Accept-Encoding") in wire,
            repr(wire),
        )
        check(
            f"{label}: no name reaches the wire with an upper-case letter in it",
            all(name == name.lower() for name, _v in wire),
            repr([n for n, _ in wire]),
        )
        check(
            f"{label}: a name written once is emitted once",
            _count(wire, "x-cache") == 1 and _count(wire, "vary") == 1,
            repr(wire),
        )
    check(
        "both wires fold a capitalised name to the same header set",
        _sorted_names(headers) == _sorted_names(n_headers),
        f"asgi={_sorted_names(headers)} native={_sorted_names(n_headers)}",
    )

    # Both spellings of the framing header, set by a handler, and neither
    # survives: the length that goes out is the one framed from the body.
    both = Response(
        body=b"12345", headers={"Content-Length": "5", "content-length": "9"}
    )
    _s, asgi_headers, asgi_body = asyncio.run(_asgi_wire(both))
    check(
        "two spellings of Content-Length collapse to the framed one (ASGI)",
        [v for k, v in asgi_headers if k == "content-length"] == [str(len(asgi_body))],
        repr(asgi_headers),
    )
    _ns, native_headers, native_body = _native_wire(
        Response(body=b"12345", headers={"Content-Length": "5", "content-length": "9"})
    )
    check(
        "two spellings of Content-Length collapse to the framed one (native)",
        [v for k, v in native_headers if k == "content-length"]
        == [str(len(native_body))],
        repr(native_headers),
    )

    # A name is sanitized BEFORE it is compared, so a header written as
    # "Content-Length\r\nX-Injected" cannot fail the comparison, be truncated
    # to "content-length" by the sanitizer, and arrive as a SECOND framing
    # header beside the framed one.
    def _smuggled() -> Response:
        response = Response(body=b"12345", content_type="text/plain")
        response.headers["Content-Length\r\nX-Injected"] = "9"
        return response

    _ss, s_headers, s_body = asyncio.run(_asgi_wire(_smuggled()))
    _sns, sn_headers, sn_body = _native_wire(_smuggled())
    for label, wire, framed in (
        ("ASGI", s_headers, s_body),
        ("native", sn_headers, sn_body),
    ):
        check(
            f"{label}: a CRLF-smuggled framing name does not become a second "
            "Content-Length",
            [v for k, v in wire if k == "content-length"] == [str(len(framed))],
            repr(wire),
        )
        check(
            f"{label}: nothing after the CR/LF in a header name reaches the wire",
            not any("injected" in k for k, _v in wire),
            repr(wire),
        )


@dataclass(slots=True)
class _WarningSink:
    """Every WARNING the platform logger emits while this sink is installed."""

    messages: list[str] = field(default_factory=list)
    handler_id: int = -1

    def __enter__(self) -> _WarningSink:
        self.handler_id = logger.add(
            self._write, level="WARNING", enqueue=False, colorize=False
        )
        return self

    def __exit__(self, *_exc) -> None:
        # The platform logger dispatches through a background writer thread, so
        # a record emitted a microsecond ago may not have reached this sink yet.
        logger.complete()
        logger.remove(self.handler_id)

    def _write(self, _record, message) -> None:
        self.messages.append(str(message))

    def naming(self, header: str) -> list[str]:
        return [m for m in self.messages if header in m]


def check_non_latin1_header_is_dropped_on_both_wires() -> None:
    """A value with no wire form leaves the header off BOTH wires, with a warning.

    It cannot be refused at the write — a plain dict has no write hook, and
    putting one there would put Python on every header of every request — and it
    must not raise at serialize time either, because ``handle()`` has already
    returned by then and an exception is a dropped connection rather than a
    response. So each serializer drops that one header and says so.
    """
    value = f'attachment; filename="{_NON_LATIN1}"'

    def _subject() -> Response:
        response = Response(body=b"PDF", content_type="application/octet-stream")
        response.headers["Content-Disposition"] = value
        response.headers["X-Note"] = "café"  # Latin-1: legal, must survive
        response.headers["X-Plain"] = "ascii"
        return response

    with _WarningSink() as sink:
        status, headers, body = asyncio.run(_asgi_wire(_subject()))
    check(
        "ASGI: the unwireable header is absent from the wire",
        _count(headers, "content-disposition") == 0,
        repr(headers),
    )
    check(
        "ASGI: the response is still sent, whole",
        status == 200 and body == b"PDF",
        f"status={status} body={body!r}",
    )
    check(
        "ASGI: the other headers are untouched, Latin-1 included",
        ("x-note", "café") in headers and ("x-plain", "ascii") in headers,
        repr(headers),
    )
    check(
        "ASGI: exactly one warning, naming the header it dropped",
        len(sink.naming("content-disposition")) == 1,
        repr(sink.messages),
    )
    check(
        "ASGI: every value on the wire has a Latin-1 form",
        all(_is_latin1(v) for _k, v in headers),
        repr(headers),
    )

    with _WarningSink() as sink:
        n_status, n_headers, n_body = _native_wire(_subject())
    check(
        "native: the unwireable header is absent from the block",
        _count(n_headers, "content-disposition") == 0,
        repr(n_headers),
    )
    check(
        "native: the response is still serialized, whole",
        n_status == 200 and n_body == b"PDF",
        f"status={n_status} body={n_body!r}",
    )
    check(
        "native: the other headers are untouched, Latin-1 included",
        ("x-note", "café") in n_headers and ("x-plain", "ascii") in n_headers,
        repr(n_headers),
    )
    check(
        "native: exactly one warning, naming the header it dropped",
        len(sink.naming("content-disposition")) == 1,
        repr(sink.messages),
    )
    check(
        "native: every value in the block has a Latin-1 form",
        all(_is_latin1(v) for _k, v in n_headers),
        repr(n_headers),
    )

    # And through a real dispatch: the handler's response reaches the client as
    # itself, not as a 500 and not as a dropped connection.
    app = HyperApp(title="wp-drop")

    @app.get("/download")
    async def download(request):
        return Response(
            body=b"PDF",
            content_type="application/octet-stream",
            headers={"Content-Disposition": value},
        )

    response = _dispatch(app, "/download")
    check(
        "a handler that sets a non-Latin-1 header still answers its request",
        response.status == 200,
        f"status={response.status}",
    )
    with _WarningSink():
        status, headers, body = asyncio.run(_asgi_wire(response))
        native_status, native_headers, _native_body = _native_wire(
            _dispatch(app, "/download")
        )
    check(
        "both paths answer the same status for it",
        status == native_status == 200,
        f"asgi={status} native={native_status}",
    )
    check(
        "neither path puts the unwireable header on the wire",
        _count(headers, "content-disposition") == 0
        and _count(native_headers, "content-disposition") == 0,
        f"asgi={headers} native={native_headers}",
    )


def _is_latin1(text: str) -> bool:
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def check_attachment_helper_is_the_only_content_disposition_builder() -> None:
    """Nothing hand-builds the header the RFC 5987 helper exists for."""
    offenders: list[str] = []
    for directory in ("hyperdjango", "services"):
        for path in sorted(shipped((_ROOT / directory), "*.py")):
            source = read_source(path)
            if source is None:
                continue
            if path.name == "response.py" and path.parent.name == "hyperdjango":
                continue
            for number, line in enumerate(source.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                lowered = stripped.lower()
                if "filename=" in lowered and "attachment" in lowered:
                    offenders.append(f"{path.relative_to(_ROOT)}:{number}: {stripped}")
    check(
        "platform: Content-Disposition is built only by the RFC 5987 helper",
        offenders == [],
        " | ".join(offenders),
    )

    # And the helper produces something that survives both wires.
    response = Response(body=b"PDF", content_type="application/octet-stream")
    response.headers["content-disposition"] = content_disposition_attachment(
        _NON_LATIN1
    )
    status, headers, body = asyncio.run(_asgi_wire(response))
    disposition = dict(headers)["content-disposition"]
    check(
        "the helper's value carries the exact UTF-8 name in an RFC 5987 parameter",
        "filename*=UTF-8''" in disposition and "%C3%A9" in disposition,
        disposition,
    )
    native_status, native_headers, _body = _native_wire(response)
    check(
        "the helper's value is byte-identical on both paths",
        dict(native_headers)["content-disposition"] == disposition,
        f"{dict(native_headers).get('content-disposition')!r} vs {disposition!r}",
    )


# ── the WebSocket upgrade guard ─────────────────────────────────────────────


@dataclass(slots=True)
class _RecordingWebSocketScope:
    """One ASGI WebSocket handshake, driven and recorded in process.

    ``sent`` is what the application wrote back; ``ran`` records which of the
    guard and the handler was reached, which is the whole question: a guard
    that is never consulted and a handler that runs anyway are the same defect
    seen from two sides.
    """

    path: str
    extensions: dict[str, dict[str, str]] = field(default_factory=dict)
    headers: list[tuple[bytes, bytes]] = field(default_factory=list)
    sent: list[dict] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)

    def scope(self) -> dict:
        return {
            "type": "websocket",
            "path": self.path,
            "headers": self.headers,
            "query_string": b"",
            "extensions": self.extensions,
        }

    async def drive(self, app: HyperApp) -> None:
        queued = [
            {"type": "websocket.connect"},
            {"type": "websocket.disconnect", "code": 1000},
        ]

        async def receive():
            return (
                queued.pop(0)
                if queued
                else {"type": "websocket.disconnect", "code": 1000}
            )

        async def send(message):
            self.sent.append(message)

        await app._handle_websocket(self.scope(), receive, send)


def _guarded_app(verdict) -> tuple[HyperApp, list[str]]:
    """An app with one guarded WebSocket route whose guard returns ``verdict``."""
    app = HyperApp(title="wp-ws")
    ran: list[str] = []

    def guard(path, query_string, headers, path_params):
        ran.append("guard")
        if isinstance(verdict, BaseException):
            raise verdict
        return verdict

    @app.websocket("/ws/secret", guard=guard)
    async def secret(ws):
        ran.append("handler")
        await ws.accept()
        await ws.close(1000, "done")

    return app, ran


def check_websocket_guard_is_enforced_on_the_asgi_path() -> None:
    """The guard decides before the accept, on the backend __call__ advertises."""
    app, ran = _guarded_app(401)
    handshake = _RecordingWebSocketScope(
        path="/ws/secret",
        extensions={"websocket.http.response": {}},
    )
    asyncio.run(handshake.drive(app))
    check(
        "the guard runs on the ASGI path",
        "guard" in ran,
        f"ran={ran}",
    )
    check(
        "an anonymous connection never reaches the guarded handler",
        "handler" not in ran,
        f"ran={ran}",
    )
    kinds = [message["type"] for message in handshake.sent]
    check(
        "the connection is never accepted",
        "websocket.accept" not in kinds,
        f"sent={kinds}",
    )
    check(
        "the refusal carries the status the guard chose",
        handshake.sent
        and handshake.sent[0]["type"] == "websocket.http.response.start"
        and handshake.sent[0]["status"] == 401,
        repr(handshake.sent),
    )
    check(
        "the refusal is status-only — nothing is reflected to the peer",
        all(message.get("body", b"") == b"" for message in handshake.sent),
        repr(handshake.sent),
    )

    # A server without the denial-response extension gets the close code the
    # platform maps that status to.
    app2, ran2 = _guarded_app(401)
    plain = _RecordingWebSocketScope(path="/ws/secret")
    asyncio.run(plain.drive(app2))
    check(
        "without the denial extension the refusal is the mapped close code",
        plain.sent == [{"type": "websocket.close", "code": 4001}],
        repr(plain.sent),
    )
    check(
        "and the handler still never runs",
        "handler" not in ran2,
        f"ran={ran2}",
    )

    # An admitted connection still reaches the handler.
    app3, ran3 = _guarded_app(0)
    admitted = _RecordingWebSocketScope(path="/ws/secret")
    asyncio.run(admitted.drive(app3))
    check(
        "a guard that admits lets the handler accept",
        "handler" in ran3
        and any(m["type"] == "websocket.accept" for m in admitted.sent),
        f"ran={ran3} sent={[m['type'] for m in admitted.sent]}",
    )


def check_upgrade_verdict_ladder_is_one_function() -> None:
    """The verdict ladder is the native gate's, and both paths call it."""
    ladder: list[tuple[str, object, int]] = [
        ("None admits", None, 0),
        ("0 admits", 0, 0),
        ("True admits", True, 0),
        ("False refuses fail-closed", False, UPGRADE_FAIL_CLOSED_STATUS),
        ("401 refuses with 401", 401, 401),
        ("503 refuses with 503", 503, 503),
        ("418 is not a deny status, so fail-closed", 418, UPGRADE_FAIL_CLOSED_STATUS),
        ("a string is not a verdict", "ok", UPGRADE_FAIL_CLOSED_STATUS),
        ("None-but-negative refuses fail-closed", -1, UPGRADE_FAIL_CLOSED_STATUS),
    ]
    for label, verdict, expected in ladder:
        got = evaluate_upgrade_guard(
            lambda *_args, _v=verdict: _v, "/ws/x", "", {}, {}
        ).status
        check(f"verdict ladder: {label}", got == expected, f"got {got}")

    def raiser(*_args):
        raise RuntimeError("secret detail the peer must never see")

    got = evaluate_upgrade_guard(raiser, "/ws/x", "", {}, {}).status
    check(
        "verdict ladder: a raising guard refuses fail-closed",
        got == UPGRADE_FAIL_CLOSED_STATUS,
        f"got {got}",
    )

    async def coroutine_guard(*_args):
        return 0

    got = evaluate_upgrade_guard(coroutine_guard, "/ws/x", "", {}, {}).status
    check(
        "verdict ladder: an async guard refuses fail-closed (no loop at the gate)",
        got == UPGRADE_FAIL_CLOSED_STATUS,
        f"got {got}",
    )

    # And the native registration path hands Zig the SAME ladder rather than
    # the application's raw guard, so neither backend owns its own copy.
    app, _ran = _guarded_app(401)
    gate = _native_upgrade_gate(app._ws_guards["/ws/secret"])
    check(
        "the native side is handed the shared ladder, not the raw guard",
        gate("/ws/secret", "", {}, {}) == 401,
        repr(gate("/ws/secret", "", {}, {})),
    )


# ── static content type ─────────────────────────────────────────────────────


def check_static_charset_is_the_same_on_every_path() -> None:
    """One content type for a static asset, whichever path serves it."""
    root = pathlib.Path(tempfile.mkdtemp(prefix="wp5-static-"))
    asset = root / "styles.css"
    asset.write_text("/* café */\nbody { content: 'naïve'; }\n", encoding="utf-8")

    from_response = Response.file(asset)
    app = HyperApp(title="wp-static", static=str(root))
    from_app = app._static_files.respond(_request("/static/styles.css"))
    middleware = StaticFilesMiddleware(static_dirs=[str(root)], prefix="/static/")
    from_middleware = middleware._serve_file(
        "styles.css", _request("/static/styles.css")
    )

    types = {
        "Response.file": from_response.headers["content-type"],
        "HyperApp(static=...)": from_app.headers["content-type"],
        "StaticFilesMiddleware": from_middleware.headers["content-type"],
    }
    for label, value in types.items():
        check(
            f"{label}: a text asset carries an explicit charset",
            value == "text/css; charset=utf-8",
            value,
        )
    check(
        "all three static paths agree on the content type",
        len(set(types.values())) == 1,
        repr(types),
    )
    check(
        "the charset comes from the one guess helper",
        guess_content_type(str(asset)) == "text/css; charset=utf-8"
        and guess_content_type("/x/logo.png") == "image/png",
        guess_content_type(str(asset)),
    )
    shutil.rmtree(root, ignore_errors=True)


def main() -> bool:
    check_one_content_length_on_both_paths()
    check_header_names_are_folded_by_both_serializers()
    check_non_latin1_header_is_dropped_on_both_wires()
    check_attachment_helper_is_the_only_content_disposition_builder()
    check_websocket_guard_is_enforced_on_the_asgi_path()
    check_upgrade_verdict_ladder_is_one_function()
    check_static_charset_is_the_same_on_every_path()
    return finish()


if __name__ == "__main__":
    run_main(main)
