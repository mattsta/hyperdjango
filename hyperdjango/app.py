"""
HyperApp — the core application class.

Combines routing, middleware, database lifecycle, templating,
and server management into a single ergonomic API.

Usage:
    from hyperdjango import HyperApp, Response

    app = HyperApp(title="My App")

    @app.get("/")
    async def index(request):
        return Response.json({"hello": "world"})

    if __name__ == "__main__":
        app.run()
"""

import asyncio
import contextlib
import faulthandler
import inspect
import os
import re
import secrets
import sys
import threading
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, is_dataclass
from types import FunctionType, MethodType
from typing import TYPE_CHECKING
from urllib.parse import quote

from hyperdjango import listen as listen_hub
from hyperdjango._hyperdjango_native import (
    HyperServer,
    _server_add_ws_route,
    _server_set_route_schema,
    _server_set_worker_start,
    configure_form_limits,
)
from hyperdjango.admission import AdmittingHandler
from hyperdjango.body import (
    BodyParameter,
    QueryParameter,
    body_parameter,
    check_path_parameter_types,
    query_parameter,
    read_body_parameter,
    read_query_parameter,
)
from hyperdjango.conf import (
    DEFAULTS,
    NATIVE_ENV_EXPORTS,
    NATIVE_ENV_WHEN_NAMED,
    NONE_LITERAL,
    SettingsError,
    get_setting,
    resolve_thread_count,
    secret_key_refusal,
    validate_settings,
)
from hyperdjango.context_processors import (
    ContextProcessor,
    RenderContext,
    request_context,
)
from hyperdjango.database import (
    Database,
    DefaultAdoption,
    adopt_default_db,
    get_db,
    open_db,
    release_default_db,
)
from hyperdjango.doctor_registration import AppDoctorChecks, CheckFunc
from hyperdjango.extensions import require_async_callable, require_sync_callable
from hyperdjango.freethreading import gil_enabled, gil_report
from hyperdjango.gcpolicy import freeze_boot_heap
from hyperdjango.immortal import (
    immortal,
    immortalize_values,
    pin_class,
    pin_dataclass_fields,
    pin_frozen_value,
)
from hyperdjango.logging import logger
from hyperdjango.logging._core import _core as _logger_core
from hyperdjango.logging._core import log_context
from hyperdjango.multi_db import get_connections
from hyperdjango.native import html_escape, parse_query_string, random_bytes
from hyperdjango.native._coro import (
    close_all_thread_loops,
    get_thread_event_loop,
    run_coro_on_loop,
)
from hyperdjango.native_schema import build_native_schema
from hyperdjango.openapi import OpenAPISpecCache
from hyperdjango.pathtext import scope_path
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import (
    Response,
    _sanitize_header,
    fold_header_spellings,
    rendered_content_type,
)
from hyperdjango.shortcuts import (
    NO_SENSITIVE_NAMES,
    SensitiveNames,
    declared_sensitive_post_parameters,
    declared_sensitive_variables,
)
from hyperdjango.shutdown import arm_server_shutdown

# Subsystems whose import defines models (tables `hyper setup` creates): an
# app that never declares a channel route or configures OAuth2 never imports
# them. PEP 810 lazy imports — bound here, imported on first use.
lazy from hyperdjango.auth.oauth2 import OAuth2
lazy from hyperdjango.auth.service_identity import ServiceIdentityAuth
lazy from hyperdjango.auth.sessions import SessionAuth
lazy from hyperdjango.channels import get_channel_layer, websocket_channel_handler
lazy from hyperdjango.telemetry.scrape import mount_metrics as _mount_metrics

# Telemetry context accessor, resolved ONCE at import. Telemetry stays
# zero-cost when disabled (module-level metric registration is the documented
# cheap pattern); the try/except keeps HyperApp importable even in a build
# where the telemetry package is absent entirely.
try:
    from hyperdjango.telemetry.context import current as _telemetry_current
except ImportError:  # pragma: no cover — telemetry package always ships today
    _telemetry_current = None
from hyperdjango.router import _APPEND_SLASH_REDIRECT, Route, Router
from hyperdjango.routing.file_router import discover_routes as _discover_routes
from hyperdjango.site_config import SiteConfig

# Imported for its effect: it declares the slow-query log's table as a model
# (so `hyper setup` creates it) and installs the log `Database` builds when
# DB_SLOW_QUERY_LOG_ENABLED is on.
from hyperdjango.slow_queries import SlowQueryLog as _SlowQueryLog  # noqa: F401
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    MiddlewareStack,
    NativeCorsAnswer,
    SecurityHeadersMiddleware,
    is_cors_preflight,
    publish_security_middleware_presence,
    release_dropped_response,
    stash_received,
)
from hyperdjango.staticfiles import (
    StaticFilesMiddleware,
    get_static_url,
    get_static_url_versioned,
    static_route_pattern,
)
from hyperdjango.tasks import shutdown_tasks
from hyperdjango.tasks import task as _task_decorator
from hyperdjango.templating import TemplateEngine
from hyperdjango.versioning import (
    get_app_version,
    mount_version_endpoints,
)
from hyperdjango.websocket import (
    QUERY_REFUSED_CLOSE_CODE,
    UPGRADE_DENY_CLOSE_CODES,
    UPGRADE_FAIL_CLOSED_STATUS,
    WS_ROUTE_METHOD,
    WebSocket,
    WebSocketConfig,
    WebSocketDisconnect,
    WebSocketQueryRefused,
    WebSocketUpgradeGuard,
    ZigWebSocket,
    _ws_loop_pool,
    evaluate_upgrade_guard,
    resolve_channel_name,
    serve_until_shutdown,
)

if TYPE_CHECKING:
    # Named only in an annotation; importing the auth package here would
    # load it into the application module's import.
    from hyperdjango.auth.user import SessionUser

_SKIP_INJECTION_PARAMS = frozenset({"return", "request"})

# Debug 500 page. Both schemes are declared on the page itself (a
# <meta name="color-scheme">), and every colour is chosen with light-dark() so
# the traceback stays legible under a dark UA instead of landing as dark text
# on a forced near-white block.
_DEBUG_PAGE_CSS = (
    "body{font-family:system-ui;margin:2em;"
    "background:light-dark(#fff,#121212);color:light-dark(#111,#e0e0e0);}"
    "h1{color:light-dark(#c00,#ff6b6b);}"
    ".msg{font-size:1.2em;}"
    "pre{background:light-dark(#f5f5f5,#1e1e1e);color:light-dark(#111,#e0e0e0);"
    "padding:1em;overflow:auto;border:1px solid light-dark(#ddd,#333);}"
    "table{border-collapse:collapse;}"
    "th,td{text-align:left;padding:0.25em 1em 0.25em 0;"
    "border-bottom:1px solid light-dark(#ddd,#333);vertical-align:top;}"
)


@dataclass(frozen=True, slots=True)
class _SensitiveDeclarations:
    """What the handler for one request declared sensitive.

    ``request_data`` is the union used for anything the debug page echoes back
    that is not specifically a POST body parameter.
    """

    variables: SensitiveNames
    post_parameters: SensitiveNames
    request_data: SensitiveNames


def _asked_for_html(request) -> bool:
    """Whether this client asked, in so many words, for HTML.

    The debug traceback page is a page — it is for a person looking at a
    browser. Everything else that can raise on a route is a client reading the
    unified ``{"detail","status"}`` body: curl, a fetch(), a mobile app, a
    health probe, the platform's own test drivers. Handing those an HTML
    document because the SERVER happens to be running with DEBUG on breaks the
    error contract on exactly the deployments where a developer is most likely
    to be pointing a client at it.

    So the page is rendered only for a request whose ``Accept`` NAMES
    ``text/html``, which every browser navigation does. An absent ``Accept``
    means "no opinion", and the machine-readable body is the right answer to no
    opinion; ``*/*`` — what an HTTP library sends when its caller said nothing —
    is the same statement and is treated the same way. This is deliberately
    stricter than the RFC's "absent means anything": between two acceptable
    answers, the contract wins.
    """
    accept = request.headers.get("accept", "")
    return "text/html" in accept or "application/xhtml+xml" in accept


#: The one row the debug page shows in place of parameters the parser refused.
DEBUG_REFUSED_ROW = "(refused)"


# Everything a query string may hold as itself: ASCII punctuation, so an escape
# the client already wrote (%26) and every separator survive a redirect intact.
_QUERY_SAFE = "!#$%&'()*+,/:;=?@[]~"


def _parse_query_pairs(query_string: str) -> dict[str, list[str]]:
    """Parse a query string for display on the debug page.

    Parses directly rather than through ``request.query_params`` so the
    field-count cap cannot raise from inside the error renderer — a second
    exception there would replace the report we are trying to show. It is the
    CAP that is bypassed, not the parser: this uses the same native
    ``parse_query_string`` the handler saw, so the page shows the request the
    handler was given rather than a second reading of it.

    A query string that is not UTF-8 is refused by that parser, and the handler
    was answered 400 for it; the page shows that refusal as its one row rather
    than raising from inside the renderer or inventing a reading the handler
    never had.
    """
    if not query_string:
        return {}
    try:
        return parse_query_string(query_string.encode("latin-1"))
    except UnicodeDecodeError as exc:
        return {DEBUG_REFUSED_ROW: [f"Query string is not valid UTF-8 ({exc.reason})."]}


def _debug_post_parameters(request) -> dict[str, list[str]]:
    """Best-effort POST parameters for the debug page.

    Reuses the already-parsed form when the handler touched it; otherwise
    parses a urlencoded body directly. A JSON, multipart-unparsed or streamed
    body yields nothing rather than being re-read on the error path.
    """
    # Reading Request's own parse cache: a second form() call here would be an
    # await on the error path, and the handler has usually parsed already.
    if request._form is not None:
        return request._form
    if "application/x-www-form-urlencoded" not in request.headers.get(
        "content-type", ""
    ):
        return {}
    body = request.body
    if not body:
        return {}
    # Strict, as Request.form() is: a body that is not UTF-8 was a 400 to the
    # handler, and U+FFFD in its place would show a body the client never sent.
    try:
        return parse_query_string(body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        return {DEBUG_REFUSED_ROW: [f"Form body is not valid UTF-8 ({exc.reason})."]}


def _render_param_rows(params: dict[str, list[str]], sensitive: SensitiveNames) -> str:
    """Render request parameters as escaped table rows, masking declared names."""
    rows = []
    for name, values in params.items():
        shown = (
            ", ".join(str(v) for v in values)
            if isinstance(values, list)
            else str(values)
        )
        rows.append(
            f"<tr><th>{html_escape(str(name))}</th>"
            f"<td><code>{html_escape(sensitive.mask(str(name), shown))}</code></td></tr>"
        )
    return "".join(rows)


def _get_app_version_string() -> str:
    """Template global: returns the current app version string."""
    return get_app_version().version


def _zig_exception_to_response(exc: Exception) -> Response:
    """Normalize an exception from a Zig-dispatched handler into a Response.

    Returning a Response (rather than letting the exception unwind past the
    middleware chain) is what lets response-decorating middleware — security
    headers, CORS, rate-limit headers, session cookie re-save — still run on
    error responses. The innermost dispatch calls this so every outer
    middleware sees a Response, never a raised exception.

    Delegates to the single framework-wide mapper (``exception_to_response``)
    so the Zig path emits the exact same unified body shape and forwards the
    same headers as the ASGI dispatch and REST viewset boundaries.
    """
    return exception_to_response(exc)


def _response_to_zig_tuple(result: Response) -> tuple:
    """Serialize a ``Response`` into the Zig enhanced-response tuple.

    ``(status:int, content_type:str, body:bytes, extra_headers:str|None)``,
    mirroring ``sendFullResponse``. Body stays bytes (no decode/re-encode).
    Used for BOTH the success path and the error safety-net so that error
    responses forward their headers (e.g. ``Retry-After`` on a 429, or any
    ``HTTPException.headers``) exactly like success responses.
    """
    body = result.body  # always bytes (Response normalizes in __init__)
    ct = result.headers.get("content-type", "application/json")

    extra_headers = _serialize_extra_headers(result)
    return (result.status, ct, body, extra_headers)


def _serialize_extra_headers(
    result: Response, *, exclude_framing: bool = False
) -> str | None:
    """Serialize a ``Response``'s headers into Zig's ``"\\r\\nKey: Value"`` block.

    Set-Cookie is emitted as one line PER cookie (from ``Response._cookie_lines``)
    rather than a single value with embedded CRLF, so 2+ cookies are distinct
    header lines on the wire. ``content-type``/``content-length`` are always
    dropped (Zig owns Content-Type via the tuple field and frames Content-Length
    from the body). ``exclude_framing`` additionally drops
    ``transfer-encoding``/``connection`` for the chunked-streaming path, where Zig
    emits those framing headers itself.
    """
    # Names are COMPARED case-insensitively and emitted folded. HTTP field
    # names are case-insensitive (RFC 9110 section 5.1), so a handler's
    # ``Content-Length`` and the ``content-length`` a body-rewriting middleware
    # wrote after it are the same header, and letting either spelling through
    # beside the length Zig frames from the real body is the response-smuggling
    # shape; a handler's ``RateLimit`` or ``Vary`` and the lower-case one a
    # middleware wrote are one field too, and must go out as one line.
    # ``Response._wire_headers`` folds identically on the ASGI path: the wire
    # form is the two serializers' job, which is what keeps a header write
    # itself a C-level dict store — it runs for every header of every request,
    # on 24 threads, and must touch nothing shared.
    headers = result.headers
    while True:
        extra_parts: list[str] = []
        for hk, hv in headers.items():
            # Fold, then sanitize, then decide — in that order. Sanitizing
            # BEFORE the drop tests is what stops a name spelled
            # ``Content-Length\r\nX`` from failing every comparison, being
            # truncated to ``content-length`` by the sanitizer, and landing in
            # the block as a second framing header beside the one Zig frames.
            # The fast path costs two C-level predicates and no allocation: a
            # name already in its wire spelling is reused as is, and a printable
            # name and value are already what the sanitizer would return. The
            # first name NOT in its wire spelling folds the whole map once
            # (``fold_header_spellings``, which merges a field written under two
            # spellings into one value) and the walk restarts over the folded
            # map; a map written in lower case never leaves this loop.
            if hk.islower():
                name = hk
            elif headers is result.headers:
                headers = fold_header_spellings(headers)
                break
            else:
                name = hk.lower()
            if hv.isprintable() and name.isprintable():
                value = hv
            else:
                # A value assigned AFTER Response construction — a handler
                # returning (body, status, {"X-Foo": user_value}), or middleware
                # writing resp.headers[k] = user — never passed the
                # construction-time guard, and one embedded CR/LF here injects a
                # spurious response header (the native block guard only catches
                # a full blank line). Same policy as the ASGI send path.
                name = _sanitize_header(name)
                value = _sanitize_header(hv)
            if name == "content-type":
                continue  # Already handled via content_type field
            if name == "content-length":
                # Zig always frames Content-Length from the actual body bytes.
                # Forwarding a header-set value too (VersionMiddleware/
                # CompressionMiddleware set it after rewriting the body) would
                # emit a DUPLICATE Content-Length — a response-smuggling vector.
                continue
            if name == "set-cookie":
                # Emitted per-cookie below (the joined header value carries an
                # embedded CRLF — never forward it as a single header value).
                continue
            if exclude_framing and (
                name == "transfer-encoding" or name == "connection"
            ):
                continue
            extra_parts.append(f"\r\n{name}: {value}")
        else:
            break
    for cookie in result._cookie_lines():
        extra_parts.append(f"\r\nset-cookie: {cookie}")
    if not extra_parts:
        return None
    block = "".join(extra_parts)
    if block.isascii():
        return block
    # One O(1) flag read per response buys the other half of the ASGI path's
    # rule: a value carrying a codepoint above U+00FF has no wire form at all
    # (header values are Latin-1, RFC 9110 section 5.5), and putting its raw
    # UTF-8 bytes on the native wire while the ASGI path drops it is the two
    # backends disagreeing about one response. Latin-1 text (``café``) is a
    # legal header value and comes back from here unchanged.
    return _drop_unwireable_header_lines(extra_parts)


def _drop_unwireable_header_lines(extra_parts: list[str]) -> str | None:
    """Rebuild a native header block without the values that have no wire form.

    The rare half of :func:`_serialize_extra_headers`, reached only for a block
    that is not pure ASCII — almost always a legal Latin-1 value, occasionally
    one that cannot be a header value at all. Dropping such a header with a
    warning rather than raising is what keeps a response whose serialization has
    already begun from becoming no response at all.
    """
    kept: list[str] = []
    for part in extra_parts:
        try:
            part.encode("latin-1")
        except UnicodeEncodeError:
            logger.warning(
                "Dropping response header {name}: the value has no Latin-1 wire "
                "form (RFC 9110 section 5.5). Carry non-ASCII text as an RFC 8187 "
                "encoded-value — for a filename use content_disposition_attachment().",
                name=part[2:].partition(":")[0],
            )
            continue
        kept.append(part)
    return "".join(kept) if kept else None


def _asgi_handshake_headers(scope) -> dict[str, str]:
    """The handshake headers as the upgrade guard expects them.

    Lower-cased names, Latin-1 decoded — the shape the native gate builds from
    the raw request bytes, so a guard reading ``headers["cookie"]`` finds the
    same thing whichever backend is serving.
    """
    return {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in scope.get("headers", ())
    }


async def _refuse_websocket_upgrade(scope, send, status: int) -> None:
    """Refuse a handshake before the accept, with the status the guard chose.

    Status-only, exactly as the native gate answers: a denial must not reflect
    anything back to a peer that has not authenticated. An ASGI server that
    implements the denial-response extension carries the real HTTP status, so a
    proxy and a rate limiter in front of it see what the native server would
    have written; one that does not can carry only a close code, and the
    mapping to it is the platform's single :data:`UPGRADE_DENY_CLOSE_CODES`.
    """
    extensions = scope.get("extensions") or {}
    if "websocket.http.response" in extensions:
        await send(
            {
                "type": "websocket.http.response.start",
                "status": status,
                "headers": [(b"content-length", b"0")],
            }
        )
        await send({"type": "websocket.http.response.body", "body": b""})
        return
    await send(
        {
            "type": "websocket.close",
            "code": UPGRADE_DENY_CLOSE_CODES.get(
                status, UPGRADE_DENY_CLOSE_CODES[UPGRADE_FAIL_CLOSED_STATUS]
            ),
        }
    )


def _native_upgrade_gate(
    guard: WebSocketUpgradeGuard | None,
    route: Route | None = None,
):
    """Wrap a route's guard in the verdict ladder before handing it to Zig.

    The native gate calls whatever object it was registered with. Handing it
    this wrapper rather than the application's own guard is what makes
    :func:`evaluate_upgrade_guard` the ONE place the meaning of a guard's
    return value is decided — the native gate then only has to act on an
    integer that is already a status.

    A route that declares an APPLICATION converter gets a gate even without a
    guard: the native gate judges the built-in converters itself but hands an
    application converter's segment through as text, and only Python can run
    the application's pattern and callable. A refusal is 404 before any 101 —
    the answer an unmatched path gets, and what the ASGI entry answers when
    its router refuses the same segment — and the guard sees the converted
    values, as it does under ASGI.
    """
    convert = route.apply_app_converters if route is not None else None

    def gate(
        path: str,
        query_string: str,
        headers: dict[str, str],
        path_params: dict[str, str | int | float | bool],
    ) -> int | tuple[int, SessionUser]:
        if convert is not None:
            converted = convert(path_params)
            if converted is None:
                return 404
            path_params = converted
        if guard is None:
            return 0
        verdict = evaluate_upgrade_guard(
            guard, path, query_string, headers, path_params
        )
        # An admission that named its user travels to the connection callback
        # as the native gate's (0, principal) pair.
        if verdict.user is not None:
            return (0, verdict.user)
        return verdict.status

    return gate


def _converted_ws_params(
    route: Route, path_params: dict[str, str | int | float | bool]
) -> dict[str, str | int | float | bool]:
    """A native WebSocket's parameters with the route's application converters
    applied, for the handler. The upgrade gate already admitted these values."""
    converted = route.apply_app_converters(path_params)
    if converted is None:
        raise ValueError(
            f"{route.pattern}: a path converter refused a segment the upgrade gate admitted"
        )
    return converted


# --- Shared dispatch helpers (used by BOTH the ASGI and native paths) ---------
# These exist so the two dispatch paths (`HyperApp._dispatch` under ASGI and
# `_wrap_handler_for_zig._inner_dispatch` under the native Zig server) route
# handler results, exceptions, request-ids, and streaming bodies through ONE
# code path and can never silently drift (the round-7 `_inject_services`
# extraction, generalized).


async def _unclaimed_options(request, **path_params):
    """The innermost answer to an ``OPTIONS`` nothing in the chain claimed.

    The native server's radix trie is keyed by method, so an ``OPTIONS`` on a
    path that registers none used to be answered 404 in Zig before any Python
    ran — which is also where a CORS preflight died. The registration sweep
    installs THIS as the ``OPTIONS`` entry point for every pattern without one,
    wrapped in the middleware chain, so a preflight reaches ``CORSMiddleware``.

    Reaching the handler itself means no middleware answered — the application
    installed no CORS middleware, or the request was a plain ``OPTIONS`` that is
    not a preflight at all. Either way the method genuinely has no handler here,
    which is the 404 the path gave before, and the ASGI path gives for the same
    request by resolving ``OPTIONS`` and finding nothing.
    """
    raise HTTPException(404, "Not Found")


def coerce_response(result) -> Response:
    """Normalize a handler's return value into a ``Response`` — ONE contract for
    both dispatch paths.

    Contract (chosen to match the historical ASGI behavior and avoid an XSS
    surprise — a bare ``str`` is NOT auto-treated as trusted HTML):

      - ``Response``                → returned unchanged
      - ``str``                     → ``Response.text`` (``text/plain; charset=utf-8``)
      - ``dict`` / ``list``         → ``Response.json`` (200)
      - ``(body, status)`` /
        ``(body, status, headers)`` → the body is coerced recursively, then the
        given integer status (and optional headers mapping) are applied. Only a
        2/3-tuple whose second element is a real ``int`` (not ``bool``) is treated
        as a status tuple; any other tuple is serialized as a JSON array.
      - anything else (``int``, ``float``, ``None``, dataclass, …)
                                    → ``Response.json(value)`` (200)

    The native and ASGI paths share this one contract: ``str`` is ``text/plain``
    and any unrecognized scalar is serialized as JSON, never a 500.
    """
    if isinstance(result, Response):
        return result
    # A handler may RETURN an HTTPException (as well as raise one) — map it to
    # the unified {"detail","status"} body. Both forms are ergonomic:
    #   raise HTTPException(404, "x")   |   return HTTPException(404, "x")
    if isinstance(result, HTTPException):
        return exception_to_response(result)
    if isinstance(result, str):
        return Response.text(result)
    if isinstance(result, (dict, list)):
        return Response.json(result)
    if isinstance(result, tuple):
        n = len(result)
        # (body, status): 2-tuple whose 2nd element is a real int (not bool).
        if n == 2 and isinstance(result[1], int) and not isinstance(result[1], bool):
            resp = coerce_response(result[0])
            resp.status = result[1]
            return resp
        # (body, status, headers): 3-tuple with an int status AND a dict of
        # headers. Anything else (e.g. an all-int (1, 2, 3)) is a JSON array.
        if (
            n == 3
            and isinstance(result[1], int)
            and not isinstance(result[1], bool)
            and isinstance(result[2], dict)
        ):
            resp = coerce_response(result[0])
            resp.status = result[1]
            for hk, hv in result[2].items():
                resp.headers[hk] = hv
            return resp
    return Response.json(result)


def _current_trace_id() -> str | None:
    """Return the active telemetry trace id (32-char hex) if a real span is live.

    The context accessor is imported at module top (`_telemetry_current`) —
    NEVER inside this function. A previous revision ran
    `from hyperdjango.telemetry.context import current` here, per request:
    the import system's locking across 64 free-threaded workers formed a
    convoy in SOME server instances from birth, pinning the whole process in
    a stable ~155k rps regime (vs ~550k) — the "bistable instance" mystery.
    In-process frame sampling put 89% of all samples on that import line.
    Import-in-function on a hot path is not lazy loading; it is a per-call
    trip through sys.modules + import locks.
    """
    if _telemetry_current is None:
        return None
    span = _telemetry_current()
    if span is not None and span.is_valid:
        return span.trace_id_hex
    return None


# A trusted-adopt allowlist for an inbound X-Request-ID: printable token chars
# only, bounded length. Anything else is treated as hostile and a fresh id is
# minted instead (see _resolve_request_id).
_REQUEST_ID_RE = immortal(re.compile(r"[A-Za-z0-9._-]{1,200}\Z"))


def _resolve_request_id(req: Request) -> str:
    """Mint (or adopt) the correlation id for a request — identical on both paths.

    Precedence: an inbound ``X-Request-ID`` header, else the trace id from a W3C
    ``traceparent`` header, else a live telemetry span's trace id, else a fresh
    version-4 UUID hex from the thread's own generator. The value is bounded so a hostile inbound header cannot bloat
    logs / the echoed response header.

    An inbound ``X-Request-ID`` is only ADOPTED when it is a bounded, safe token
    (``[A-Za-z0-9._-]``, 1..200 chars). A malformed / oversized inbound id is
    NOT trusted as the canonical correlation id — it is ignored and a fresh id
    minted below — so a client cannot pin an arbitrary string across requests or
    inject unexpected content into the correlation field / echoed header.
    """
    inbound = req.headers.get("x-request-id")
    if inbound:
        candidate = inbound.strip()
        # bounded: the pattern is one bounded character class repeated at most
        # 200 times and anchored at both ends, so it neither backtracks nor
        # walks past 200 characters of a header the native server already
        # refused above its 8 KiB request head
        if _REQUEST_ID_RE.match(candidate):
            return candidate
        # Fall through to mint our own — do not trust an unsafe client id.
    traceparent = req.headers.get("traceparent")
    if traceparent:
        # W3C trace-context: "version-traceid-spanid-flags"; field 1 is the trace id.
        parts = traceparent.split("-")
        if len(parts) >= 2 and parts[1]:
            return parts[1][:200]
    trace_id = _current_trace_id()
    if trace_id:
        return trace_id
    # Sixteen bytes from the thread's own native generator, stamped with the
    # RFC 4122 version-4 and variant bits so the hex parses as the uuid4 it
    # used to be. uuid.uuid4() asked os.urandom — the kernel's entropy path is
    # one shared resource every thread queued on — and then built a UUID through
    # the stdlib __init__; this mints the same id shape with nothing shared.
    raw = bytearray(random_bytes(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    return raw.hex()


def _request_log_context(request_id: str) -> dict:
    """Build the per-request log context injected for the request scope.

    Kept tiny and identical on both paths; AccessLogMiddleware later merges its
    own richer context (path/method/client_ip/user) on top of the same
    ``request_id`` because it reads ``request.request_id`` set here.
    """
    return {"request_id": request_id}


def _make_native_stream_pull(stream_iter, loop):
    """Build the sync pull callable Zig invokes to drive a streaming response.

    The native chunked-send loop (server.zig ``sendChunkedResponse``) calls this
    ONCE PER CHUNK: each call advances the async iterator by exactly one step on
    the worker's thread-local event loop (via ``_run_dispatch``, the same
    single-step driver the request path uses) and returns:

      - ``bytes``  — the next chunk to frame (an empty ``b""`` is skipped, not a
        stream terminator),
      - ``None``   — the stream is exhausted (``StopAsyncIteration``).

    Driving one chunk at a time — instead of materializing the whole iterator —
    is what makes an infinite ``Response.sse`` heartbeat stream memory-bounded
    and incremental (first bytes reach the client before the generator finishes),
    fixing the thread-pool DoS / OOM of the old ``_materialize_stream``. A genuine
    error mid-stream propagates out (Zig aborts the response and closes).

    A stream the client ABANDONS — the connection went away, so the chunk loop
    stops pulling — is closed too: the loop calls the pull's ``close()`` on
    every way out (:class:`_NativeStreamPull`).
    """
    return _NativeStreamPull(stream_iter, loop)


def _aclose_stream(stream_iter, loop) -> None:
    """Close ``stream_iter`` on ``loop`` now; what its teardown raises is
    raised. ``aclose()`` exists only on async generators (Response.stream
    also accepts a plain async iterator), so it is probed for."""
    # dynamic-attr: aclose is an optional async-generator capability on the AsyncIterator protocol, not guaranteed on every stream iterator
    aclose = getattr(stream_iter, "aclose", None)
    if aclose is not None:
        _run_dispatch(loop, aclose())


@dataclass(slots=True, eq=False)
class _NativeStreamPull:
    """The pull callable of one native streaming response (see
    :func:`_make_native_stream_pull`), and the owner of its iterator's close.

    The native chunk loop (server.zig ``releaseStreamPull``) calls
    :meth:`close` on every way out of a stream — exhausted, failed, refused,
    and the one only it can see: a write to the client failed, so the client
    went away before the end. Without that call nothing would close the
    suspended generator: its ``finally`` (releasing a file, closing an
    upstream connection, recording that the client left) would wait for the
    garbage collector, which cannot run an async ``finally`` at all. The
    close runs on the worker thread that drove the stream, after the
    handler's dispatch returned, so that thread's loop is not running. It is
    an explicit protocol, never a finalizer: a pull held in a reference
    cycle is closed as promptly as any other.
    """

    stream_iter: AsyncIterator[bytes | str]
    loop: asyncio.AbstractEventLoop
    open: bool = True

    def __call__(self) -> bytes | None:
        try:
            chunk = _run_dispatch(self.loop, self.stream_iter.__anext__())
        except StopAsyncIteration:
            self.open = False
            return None
        except BaseException:
            # A genuine error mid-stream propagates out to the Zig chunked-send
            # loop, which aborts the response. Release the async generator (and
            # any fd its `with open(...)` holds) before it does; its own
            # teardown must not mask the original error.
            self.open = False
            with contextlib.suppress(Exception):
                _aclose_stream(self.stream_iter, self.loop)
            raise
        if isinstance(chunk, str):
            return chunk.encode("utf-8")
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            return bytes(chunk)
        return str(chunk).encode("utf-8")

    def close(self) -> None:
        """Close the stream if it is still open (idempotent): ``aclose()``
        on the worker's loop, running the generator's ``finally`` now. What
        that raises reaches the chunk loop, which reports it."""
        if self.open:
            self.open = False
            _aclose_stream(self.stream_iter, self.loop)


# Built once per streamed response on every worker thread: a shared heap type's
# refcount would be a contended cache line (free-threading rule: pin classes).
pin_class(_NativeStreamPull)


def _response_to_zig_stream_tuple(result: Response, loop) -> tuple:
    """Serialize a STREAMING ``Response`` into the Zig chunked-response tuple.

    ``(status:int, content_type:str, b"", extra_headers:str|None, pull:callable)``
    — a 5-tuple whose trailing callable is the streaming sentinel: the presence of
    a callable 5th slot is how the Zig side distinguishes a chunked response from
    the ordinary 4-tuple ``(status, ct, body, extra_headers)``. Zig writes the
    status line + headers with ``Transfer-Encoding: chunked`` (owning that framing
    header + ``Connection`` itself, hence ``exclude_framing``), then repeatedly
    calls ``pull`` to stream chunk frames until it returns ``None``.
    """
    ct = result.headers.get("content-type", "application/octet-stream")
    extra_headers = _serialize_extra_headers(result, exclude_framing=True)
    pull = _make_native_stream_pull(result._stream_iter, loop)
    return (result.status, ct, b"", extra_headers, pull)


def _build_native_scope(kwargs: dict) -> dict | None:
    """Assemble a minimal ASGI-like scope for the native path so ``peer_ip`` /
    ``client_ip`` / ``is_secure`` resolve through the SAME ``Request`` code as
    the ASGI path. Without a scope, ``peer_ip`` collapses every production client
    to ``127.0.0.1`` (bucketing them together in RateLimitMiddleware and
    mis-attributing SecurityLog), so the peer address is threaded through here.

    The Zig server does NOT yet thread the accepted socket's peer address into
    the wrapper kwargs (see ``callPythonHandler`` in zig/src/server.zig — it
    builds method/path/body/query_string/headers/path_params only). When it does,
    it must populate ``_peer = (ip:str, port:int)`` — the NATIVE_PEER hook read
    here — and ``client_ip`` becomes byte-for-byte identical to ASGI.

    Until then ``client`` is deliberately left UNSET (``peer_ip`` falls back
    to ``127.0.0.1``): we must NOT fabricate the peer from
    ``X-Forwarded-For``/``X-Real-IP``, because ``peer_ip`` is contractually the
    unspoofable socket address that ``client_ip``'s trust logic relies on —
    seeding it from an attacker-controlled header would defeat the whole guard.

    TODO(native-wave): thread getpeername() from the accepting worker into
    ``_peer`` so native client_ip == ASGI client_ip. Flagged for the native side.
    """
    scope: dict = {}
    peer = kwargs.get("_peer")  # NATIVE_PEER hook: (ip, port) or None (not passed yet)
    if peer is not None:
        scope["client"] = (peer[0], int(peer[1]))
    return scope or None


async def _finalize_native(req: Request, chain) -> Response:
    """Shared native-path dispatch boundary: request-id observability.

    Mints/echoes the request id and installs the request-scope log context around
    the middleware→handler chain (identical policy to the ASGI ``handle`` path).
    A streaming ``Response`` is returned with its iterator INTACT — the native
    wrapper detects it and drives it incrementally through the Zig chunked-send
    path (see ``_response_to_zig_stream_tuple``); it is NOT materialized here.
    Materializing would buffer the whole stream, hanging a worker on an infinite
    SSE heartbeat and doubling peak memory on a large stream.
    """
    request_id = _resolve_request_id(req)
    req.request_id = request_id
    token = log_context.set(_request_log_context(request_id))
    try:
        response = await chain
    finally:
        log_context.reset(token)
    if isinstance(response, Response):
        response.headers.setdefault("x-request-id", request_id)
    return response


# Thread-local event loop for Zig worker threads: ONE loop per worker thread,
# created on first use, reused for every request, tracked for clean shutdown.
# The registry lives in hyperdjango.native._coro so EVERY native-path caller
# (this wrapper dispatch, the Zig direct-coroutine fallback, streaming
# drivers) shares the same per-thread loop — DB-offload policy is keyed by
# loop identity (database.mark_loop_multiplexing) and shutdown closes loops
# through the shared list.
_get_thread_event_loop = get_thread_event_loop


def _warm_worker_thread() -> None:
    """Build what this worker thread would otherwise build on its first
    request: its event loop, and — when the application's database is open —
    the connection the pool pins to this thread (a trivial query takes it).
    Never opens a database the application has not."""
    if not get_setting("WORKER_WARMUP"):
        return
    loop = get_thread_event_loop()
    db = open_db()
    if db is not None:
        run_coro_on_loop(loop, db.query_val("SELECT 1"))


def _run_dispatch(loop, coro):
    """Run a per-request dispatch coroutine to completion.

    Delegates to the shared eager-Task runner (`hyperdjango.native._coro`):
    a handler that never suspends on real I/O (the common case — DB
    round-trips are native/blocking, not asyncio futures) completes inside
    the eagerly-started Task with zero event-loop iterations (~0.5 µs); a
    genuinely-suspending handler finishes on this worker's persistent loop.

    History: an earlier hand-rolled version stepped the raw coroutine with a
    custom send/throw driver at the same fast-path cost — but it never
    registered a ``current_task()``, so any handler using
    ``asyncio.wait_for`` / ``asyncio.timeout`` / ``TaskGroup`` on the native
    path failed with ``RuntimeError("Timeout should be used inside a task")``.
    The eager Task keeps the fast path AND the full Task semantics.
    """
    return run_coro_on_loop(loop, coro)


_close_all_thread_loops = close_all_thread_loops


# Map Python converter types to Zig ParamType names.
# Used to build param_types_json for Zig-native type coercion.
_CONVERTER_TO_ZIG_TYPE: frozendict[type, str] = frozendict(
    {
        int: "int",
        float: "float",
        str: "str",
        bool: "bool",
    }
)


def _build_param_types_json(
    param_names: list[str],
    param_converters: list[type],
    param_kinds: list[str] | None = None,
) -> str:
    """Build Zig param_types_json from route converter metadata.

    Format: "name:type|name:type|..." where type is a converter the native
    server reads (int/float/bool/uuid/slug) or str. ``param_kinds`` — the
    converter names the pattern declared — decides when given: a built-in
    converter reaches the server by name, so ``{pk:uuid}`` is judged there,
    and every other name is ``str``. That includes an APPLICATION converter
    whose callable is ``int`` or ``float``: the native server hands its
    segment through as text and the route's handler wrapper runs the
    application's converter (pattern, then callable) over it, as the Python
    router does — typing it natively first would skip the pattern. Without
    ``param_kinds`` the converter's Python type decides. Empty string if no
    params.

    Examples:
        ["id"], [int]                        → "id:int"
        ["id", "slug"], [int, str]           → "id:int|slug:str"
        ["pk"], [str], ["uuid"]              → "pk:uuid"
        [], []                               → ""
    """
    if not param_names:
        return ""
    kinds = param_kinds if param_kinds is not None else ["str"] * len(param_names)
    parts: list[str] = []
    for name, conv, kind in zip(param_names, param_converters, kinds):
        if param_kinds is None:
            zig_type = _CONVERTER_TO_ZIG_TYPE.get(conv, "str")
        elif kind in Route.NATIVE_KINDS:
            zig_type = kind
        else:
            zig_type = "str"
        parts.append(f"{name}:{zig_type}")
    return "|".join(parts)


def resolve_ws_max_connections() -> int:
    """The WebSocket connection cap the native server should enforce.

    ``WEBSOCKET_MAX_CONNECTIONS`` is the operator's ceiling (None = no limit;
    the result is the native reader's number, where 0 is no limit). In
    ``thread`` concurrency each live connection pins an accept worker for its
    lifetime, so an unreduced cap lets WebSockets occupy the whole pool and the
    HTTP server goes silent with nothing to report it. There the cap is further
    reduced to the workers left after ``WEBSOCKET_HTTP_WORKER_RESERVE`` are held
    back for HTTP — never below 1, since a server that can accept no WebSocket
    at all is a worse answer than a small one. ``shared`` mode multiplexes
    connections over an event-loop pool and pins nothing, so the configured
    value stands.

    The reduction is against the RESOLVED worker count. Taken from the
    ``THREAD_POOL_SIZE`` setting it derived 20 on every machine, so a
    128-worker server refused its 21st WebSocket upgrade with 503 while 108
    workers sat idle.
    """
    configured = get_setting("WEBSOCKET_MAX_CONNECTIONS")
    if str(get_setting("WEBSOCKET_CONCURRENCY") or "shared").lower() != "thread":
        # The native reader spells "no admission limit" 0.
        return 0 if configured is None else int(configured)
    threads = resolve_thread_count().resolved
    reserve = max(1, int(get_setting("WEBSOCKET_HTTP_WORKER_RESERVE") or 1))
    derived = max(1, threads - reserve)
    return derived if configured is None else min(int(configured), derived)


def _native_env_value(value: object) -> str:
    """The environment spelling of a setting for the native reader.

    Booleans are written as 1/0 because that is the only spelling every Zig
    reader of a flag accepts, and integers are written plainly: the native
    parsers take a bare run of ASCII digits and reject anything else, so a
    value that round-trips through ``str`` unchanged is the contract.
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    if value is None:
        # A nullable knob's no limit, in the one spelling the setting itself
        # reads from the environment -- so a child process inheriting the
        # variable resolves the same value, and the native reader takes it too.
        return NONE_LITERAL
    return str(value)


def _export_native_config() -> None:
    """The single, sanctioned settings→native bridge.

    The native Zig HTTP server reads its knobs from the process environment at
    startup (it has no other channel into the running Python settings system);
    the WebSocket protocol limits and the multipart caps it takes through
    direct native calls instead. This is the ONE place that reads those
    settings via get_setting and hands them over, so a value set in Django
    settings / DEFAULTS — not just an env var — takes effect. Eliminating the
    env round-trip entirely needs a native-API change; until then every write
    lives here (never scattered), so the bridge is one auditable surface rather
    than ad-hoc `os.environ[...] = ...` writes spread through the server
    startup path.

    Every knob is published on every call, including the ones sitting at their
    default. The old conditional writes ("publish only a positive override")
    left the native side to apply its own default for that knob, which is a
    second copy of the decision: the two agreed only as long as nobody edited
    one of them, and what the doctor reported was always the Python copy.
    Publishing unconditionally means the value the server runs on is the value
    ``get_setting`` resolved, and ``_native_config_snapshot()`` can be read
    back and compared against it.
    """
    for env_name, setting_name in NATIVE_ENV_EXPORTS:
        os.environ[env_name] = _native_env_value(get_setting(setting_name))

    for env_name, setting_name in NATIVE_ENV_WHEN_NAMED:
        value = get_setting(setting_name)
        if value is None:
            # `none`: no limit -- the native reader's explicit 0.
            os.environ[env_name] = "0"
        elif int(value) > 0:
            os.environ[env_name] = str(int(value))
        else:
            # env-boundary: clearing the variable this bridge owns, not reading configuration — its ABSENCE is what asks the native side for its own default, so a value from an earlier configuration must not be left behind.
            os.environ.pop(env_name, None)

    # Worker pool size — the RESOLVED count, always published. The native
    # server has its own auto-sizer and reads HYPER_THREAD_POOL_SIZE itself, so
    # publishing only an explicit value used to leave the auto case to be
    # decided twice: once by the Zig equation for the pool it actually starts,
    # and once by every Python consumer reading the static setting. Those two
    # answers differ on every machine bigger than the auto floor. Python
    # resolves it once (the same equation, mirrored and pinned in lockstep by
    # test_capacity_scaling) and hands the answer over, so the pool that starts
    # and the number the pool sizing, the WebSocket admission cap, the doctor
    # and the shard arrays use are the same number by construction.
    os.environ["HYPER_THREAD_POOL_SIZE"] = str(resolve_thread_count().resolved)

    # Multipart field/file caps. The native parser runs before any Python code
    # sees the request, so this is the only channel into it — without it the
    # limits were counted off a list the parser had already finished building,
    # which is the work they exist to prevent. The query-string parser takes
    # its cap as a call argument instead, because one caller (the debug 500
    # page) must not apply one.
    configure_form_limits(
        int(get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS") or 0),
        int(get_setting("DATA_UPLOAD_MAX_NUMBER_FILES") or 0),
    )

    # WebSocket admission cap, already reduced to fit the worker pool in thread
    # concurrency. The native gate refuses an upgrade past it with 503.
    os.environ["HYPER_WEBSOCKET_MAX_CONNECTIONS"] = str(resolve_ws_max_connections())
    # WebSocket protocol limits go straight into the native server rather than
    # through the environment. Until this call existed they were compiled-in
    # constants no setting could reach.
    WebSocketConfig.from_settings().apply()


def refuse_invalid_settings() -> None:
    """Refuse to boot on a setting that violates its own declaration.

    Every setting carries a ``SettingDefinition`` with a type, and often a
    range or a set of choices. Those were enforced by a function nothing
    called, so a pool size of -5, a thread count of 999999 and a misspelt
    ``SESSION_COOKIE_SAMESITE`` all resolved without complaint — the last
    one silently becoming ``Lax``, which is a weaker cookie than the
    operator asked for.

    A setting out of its declared bounds is a misconfiguration, and the
    useful moment to say so is boot rather than the first request that
    trips over it. The message names every offending setting at once, so
    one restart fixes them all.

    It names them on the FIRST line, because that line is often all a
    reader gets. A DEBUG-off application without a SECRET_KEY refuses to
    boot — the right contract — and the refusal reached the operator as a
    log tail, a service-manager status line or "exited during startup
    (code 1)", none of which quoted anything past the first line. The
    diagnosis was in the message and nobody could see it.
    """
    errors = validate_settings()
    if not errors:
        return
    names = tuple(error.split(":", 1)[0] for error in errors)
    listed = "\n  ".join(errors)
    raise SettingsError(
        f"Refusing to start: {', '.join(names)} "
        f"{'violates' if len(names) == 1 else 'violate'} its own "
        f"declaration.\n  {listed}\n"
        f"Each names the bound it broke. Fix the value, or the "
        f"HYPER_* environment variable or Django setting supplying it.",
        names,
    )


def prepare_native_server() -> None:
    """Validate the settings, then hand them to the native server — every boot path.

    The one sequence a process runs before it constructs a ``HyperServer``:
    refuse a setting that violates its declaration, by name, BEFORE anything is
    published (so a refusing process does not leave a bad value in its
    environment), then publish every native knob through
    :func:`_export_native_config`. ``HyperApp`` runs it on its native path, and
    so do the Django management commands that start the same server
    (``runziserver``, ``poolui``). Before they shared it, those commands built
    the server straight from the raw environment: a Django setting never
    reached the thread count, the timeouts or the WebSocket limits, and a value
    outside its bounds was never refused.

    It also arms the shutdown signal (:func:`hyperdjango.shutdown.arm_server_shutdown`):
    the server tells long-lived responses — ``Response.sse`` streams — to end
    before it drains in-flight requests, so a deploy does not wait for them.
    """
    refuse_invalid_settings()
    _export_native_config()
    arm_server_shutdown()


# The classes a handler registration names when it means "anything at all".
# A handler registered for one of these is a catch-all — the LAST fallback in
# ``_resolve_exception``, never a reason to discard an exception's own declared
# HTTP status. Anything narrower names the failure and wins outright.
_CATCH_ALL_CLASSES = frozenset({Exception, BaseException})

#: Native auto-CRUD ops that address one row by its primary key.
_DB_ROUTE_ROW_OPS = frozenset({"select_one", "delete"})
#: Every op the native auto-CRUD responder serves.
_DB_ROUTE_OPS = frozenset(
    {
        "select_one",
        "select_list",
        "insert",
        "delete",
        "custom_query",
        "custom_query_single",
    }
)


#: How many links of a composed middleware chain the pin walk follows. A stack
#: deeper than this is not one any application ships; the ceiling is stated
#: here so the walk is bounded by a number this module owns rather than by
#: whatever a caller happened to compose.
MAX_CHAIN_LINKS = 64


def _chain_closure(link: object) -> tuple | None:
    """The closure of one chain link, or None when it does not carry one."""
    if isinstance(link, MethodType):
        link = link.__func__
    if isinstance(link, FunctionType):
        return link.__closure__
    return None


def _pin_handler_chain[T](chain: T) -> T:
    """Pin a composed middleware chain: every link, and every cell it reads.

    ``MiddlewareStack.wrap`` composes the stack into one callable by building a
    closure per link, each holding the middleware it calls and the link inside
    it. Every request then calls that whole nest, and calling a closure takes a
    reference on each of its cells — one shared cell per link, per request, on
    every thread at once, which is the shape that does not parallelise even
    when what the cell holds is already immortal.

    So both halves are pinned: the function objects the chain is made of, the
    closure tuple each one carries, the cells in it, and the callables those
    cells hold — which are the links themselves plus the innermost bound
    ``_guarded_dispatch``. A cell's contents are otherwise left alone: a cell
    can be rebound, and pinning today's value would be pinning a snapshot.

    The chain is process-lifetime because an application composes it once and
    serves every request through it. Recomposition — ``app.use()`` after the
    first request, which a hot reload produces — pins a second chain and leaves
    the first pinned, so the set is bounded by the number of times an
    application's stack changes while it is serving, never by requests.

    Returns ``chain``, so it reads as the wrapper it is at the assignment.
    """
    seen: set[int] = set()
    pending: list[object] = [chain]
    walked = 0
    while pending and walked < MAX_CHAIN_LINKS:
        link = pending.pop()
        if id(link) in seen:
            continue
        seen.add(id(link))
        walked += 1
        immortal(link)
        if isinstance(link, MethodType):
            # Calling a bound method takes a reference on the object it is
            # bound to, from every thread that calls it: a route handler that
            # is a view object's method read at 6 % of control stored and
            # ordinary, 112 % with method and object pinned. The chain already
            # holds the object for as long as it serves, so pinning it changes
            # what each call costs, not how long the object lives.
            bound_to = link.__self__
            immortal(bound_to)
            if not isinstance(bound_to, type):
                pin_class(type(bound_to))
        cells = _chain_closure(link)
        if cells is None:
            continue
        immortal(cells)
        for cell in cells:
            immortal(cell)
            try:
                held = cell.cell_contents
            except ValueError:
                # An unassigned cell — a closure over a name not yet bound.
                # There is nothing to follow and nothing to pin.
                continue
            if isinstance(held, (FunctionType, MethodType)):
                pending.append(held)
    return chain


async def _run_shutdown_hooks(hooks: list[Callable], timeout: int) -> None:
    """Run shutdown hooks in order: an async one awaited under ``timeout``, a
    sync one called; one that raises or overruns is logged and the rest run."""
    for hook in hooks:
        try:
            if inspect.iscoroutinefunction(hook):
                await asyncio.wait_for(hook(), timeout=timeout)
            else:
                hook()
        except TimeoutError:
            logger.error(
                "Shutdown hook {hook} timed out after {t}s", hook=hook, t=timeout
            )
        # blind-except: shutdown teardown — one failing hook is logged and must not abort the remaining hooks or the pool disconnects
        except Exception as exc:
            logger.error("Shutdown hook {hook} failed: {err}", hook=hook, err=exc)


@dataclass(frozen=True, slots=True)
class _AfterTaskDrain:
    """A shutdown hook that runs after the task subsystem has drained
    (``app.on_shutdown(fn, after_task_drain=True)``). Kept in the one hook
    list, so registration order is still the order within its phase."""

    func: Callable


class UnservedHealthCheckError(RuntimeError):
    """Health checks are registered but no readiness route runs them.

    ``app.add_health_check`` registers a check the readiness route of
    :meth:`HyperApp.mount_health` runs; nothing else runs it. Booting with
    checks and no such route would serve a readiness answer that never sees a
    failing check (the launcher's internal ``/_ready`` reports only that the
    process is up), so startup refuses it by name.
    """


def _static_door(
    server: StaticFilesMiddleware | None,
) -> Callable[..., Awaitable[Response]]:
    """The handler of a static prefix's route on the native server.

    ``server`` answers when it is ``static=``'s (not in the chain); a
    StaticFilesMiddleware in the stack has answered before any handler runs,
    so its route's handler (``server`` None) is reached only by a miss. A miss
    is the unified 404 (``HTTPException``, routed through the dispatch
    boundary's error contract).
    """

    async def static_door(request: Request, **kwargs: str) -> Response:
        if server is not None:
            resp = server.respond(request)
            if resp is not None:
                return resp
        raise HTTPException(404, "Not Found")

    return static_door


@dataclass(frozen=True, slots=True)
class _ServeRecord:
    """The application values a request path reads, in one slotted record.

    Every field here is also an ordinary attribute of the application, and the
    application's attribute stays the authority for everything that is not a
    request: registration, boot, the production guard. This record exists
    because of what the interpreter does with the OTHER copy.

    A read like ``self.router`` is only fast when its ``LOAD_ATTR``
    specialises, and whether it does is decided by ``instance_has_key``
    (CPython 3.14 ``Python/specialize.c:1124``): for a class whose instances
    use inline values, that function answers from the TYPE's shared-key table
    alone and never looks in the instance's dictionary. The table holds at most
    ``SHARED_KEYS_MAX_SIZE`` names, seeded at class creation from the sorted
    ``__static_attributes__`` (``Objects/dictobject.c:6802``), so a class that
    assigns more names to ``self`` than the table can hold loses the ones that
    sort last — permanently, on every instance of it. ``HyperApp`` assigns
    thirty-seven, and the seven that sort past the cut are exactly ``router``,
    ``secret_key``, ``site_config``, ``static_dir``, ``templates_dir``,
    ``title`` and ``views_dir``. A read that does not specialise runs the
    generic ``PyObject_GetAttr``, which takes the owner's per-object critical
    section, so every one of those reads off the one shared application
    serialised all twenty-four server threads: measured at three per cent of
    this machine's control, beside ninety-five to a hundred for the reads on
    either side of them.

    The record is reached through a SLOT (:class:`_ServeState`), and a slot is
    a member descriptor on the type — classified before the shared-key table is
    consulted at all — so ``self._serve`` specialises to ``LOAD_ATTR_SLOT`` no
    matter how many names the application class grows. The fields are the four
    past-the-cut values a request actually reads (``static_dir`` as the static
    server built over it, ``static_files``); the other three are read only
    while routes are being registered or while the process is booting, where a
    generic read costs nothing and happens once.

    Built in ``__init__`` and rebuilt (and pinned) by ``_prepare_for_service``,
    so an application reconfigured before it serves still serves what it was
    configured with.
    """

    router: Router
    #: ``static=``'s server (None without one), asked on a route miss.
    static_files: StaticFilesMiddleware | None
    templates_dir: str | None
    site_config: SiteConfig | None
    # The template context processors, in registration order. The record is
    # their authority rather than a copy: an attribute of their own on the
    # application would push one more of its names past the shared-key cut
    # described above, and a render reads them on every request that renders.
    context_processors: tuple[ContextProcessor, ...] = ()


@dataclass(slots=True, eq=False, repr=False)
class _ServeState:
    """The slots :class:`HyperApp` keeps out of its own attribute table: the
    serve record a request reads, and the readiness route startup checks.

    A base class rather than an attribute on ``HyperApp`` itself, for two
    reasons. A slot's read is classified ``OBJECT_SLOT`` and specialises to
    ``LOAD_ATTR_SLOT`` independently of the shared-key table the application
    class has long since exhausted. And because the assignment lives here,
    ``_serve`` never enters ``HyperApp.__static_attributes__``, so adding it
    does not push one more of the application's own names past the cut — which
    is exactly what an ordinary ``self._serve = ...`` in ``HyperApp.__init__``
    would have done to ``max_body_size``.

    ``eq`` and ``repr`` are off deliberately: this class is a storage detail of
    its subclass, and a generated ``__eq__`` would silently redefine what it
    means for two applications to be equal (and make them unhashable).
    """

    _serve: _ServeRecord
    # The readiness route mount_health() mounted, None until it does: the one
    # route that runs the registered health checks, so startup refuses checks
    # registered without it. A slot here for the reason `_serve` is one — a
    # `self._readiness_route = ...` in HyperApp would push one more of its names
    # past the shared-key cut (it pushed `debug`, read on the error path).
    _readiness_route: str | None
    # How many lifespan() blocks are open: the outermost runs startup and
    # shutdown, a nested one (a command run inside a seed or a test that
    # holds the application open) neither. A slot for the reason the others
    # are.
    _lifespan_depth: int

    def _install_serve(self, record: _ServeRecord) -> None:
        """Publish the serve record into the slot."""
        self._serve = record

    def _set_readiness_route(self, path: str | None) -> None:
        """Record the readiness route (None: none mounted yet)."""
        self._readiness_route = path

    def _reset_lifespan_depth(self) -> None:
        """No lifespan block open (at construction) — assigned here, not in
        ``HyperApp.__init__``, so the name stays out of its attribute table."""
        self._lifespan_depth = 0

    def _move_lifespan_depth(self, by: int) -> int:
        """Open (``by`` 1) or close (``by`` -1) a lifespan block; the depth
        before the move."""
        before = self._lifespan_depth
        self._lifespan_depth = before + by
        return before


class HyperApp(_ServeState):
    """The hyperdjango application.

    A Django-inspired, performance-first web framework.
    """

    def __init__(
        self,
        title="HyperDjango",
        database=None,
        templates=None,
        static=None,
        views=None,
        debug=None,
        max_body_size=None,
        secret_key=None,
        allowed_hosts=None,
        site_config: SiteConfig | None = None,
    ):
        self.site_config = site_config
        self.title = site_config.name if site_config is not None else title
        self.templates_dir = templates

        # database_url is PER-INSTANCE (this app's explicit DB, or None) — it
        # drives the "No database configured" raise and must NOT inherit a URL a
        # different app set globally. Push an explicit URL into settings so
        # get_db() can auto-create. The prod guard reads get_setting (below), not
        # this attr, so it stays truthful about what get_db actually uses.
        if database:
            DEFAULTS["DATABASE_URL"] = database
        self.database_url = database
        self.static_dir = static
        self.views_dir = views
        # What `static=` serves, served by the platform's one static server:
        # a StaticFilesMiddleware over the directory, under STATIC_URL's path
        # (its ETag/304, Cache-Control, gzip, bounded cache, traversal refusal
        # and content type). It answers a GET/HEAD the router did not claim
        # (_dispatch), and on the native server the route run() registers
        # for the prefix; a routed request never reaches it.
        self._static_files: StaticFilesMiddleware | None = (
            StaticFilesMiddleware(static_dirs=[static]) if static else None
        )
        # debug is PER-INSTANCE (constructor arg wins, else the DEBUG setting).
        # It is deliberately NOT written into the global DEFAULTS: doing so would
        # leak one app's debug flag into every later-constructed app in the same
        # process (and into get_setting). Constructor arg wins.
        self.debug = debug if debug is not None else get_setting("DEBUG")
        self.max_body_size = (
            max_body_size if max_body_size is not None else get_setting("MAX_BODY_SIZE")
        )
        # Bridge secret_key into settings (mirrors the DATABASE_URL bridge above).
        # Every signer — sessions, CSRF, password-reset, versioning HMAC — reads
        # get_setting("SECRET_KEY"), never self.secret_key, so a constructor key
        # that was only stored on the instance left them effectively keyless. Read
        # it back through get_setting so self.secret_key reflects exactly what the
        # signers see, keeping the prod guard (which checks self.secret_key) honest.
        if secret_key is not None:
            DEFAULTS["SECRET_KEY"] = secret_key
        self.secret_key = get_setting("SECRET_KEY")
        # DEFAULTS is the lowest tier: a Django setting or HYPER_SECRET_KEY in the
        # environment outranks it, and every signer reads the resolved value. A
        # constructor key that another authority silently outranked would sign
        # nothing it was given for, so two authorities naming different keys is
        # refused by name rather than resolved by precedence.
        if secret_key is not None and self.secret_key != secret_key:
            raise SettingsError(
                "HyperApp(secret_key=...) disagrees with SECRET_KEY set in the "
                "environment (HYPER_SECRET_KEY) or Django settings, which outrank "
                "it; name the key in one place"
            )
        # Same bridge for allowed_hosts: SecurityHeadersMiddleware validates the
        # Host header via get_setting("ALLOWED_HOSTS"), never self.allowed_hosts,
        # so a constructor value that was only stored on the instance left host
        # validation disabled while the prod warning falsely passed.
        if allowed_hosts is not None:
            DEFAULTS["ALLOWED_HOSTS"] = allowed_hosts
        self.allowed_hosts = get_setting("ALLOWED_HOSTS")

        # The plaintext port the native server actually binds, published before
        # the startup hooks run so a hook (e.g. an in-process mTLS terminator)
        # can forward to the app's real port instead of a hand-copied constant
        # that silently drifts whenever the app's port moves. None until run().
        self.bound_port: int | None = None

        self.router = Router()
        self._middleware = MiddlewareStack()
        self._on_startup: list[Callable] = []
        self._on_shutdown: list[Callable] = []
        self._on_worker_start: list[Callable[[], None]] = []
        self._ws_handlers: dict[str, Callable] = {}
        # Optional per-route pre-upgrade guards, keyed by the same pattern as
        # _ws_handlers. The native server calls these BEFORE writing the 101, so
        # a denial is an HTTP status rather than a WebSocket close code.
        self._ws_guards: dict[str, WebSocketUpgradeGuard] = {}
        # Radix-trie router for the ASGI backend's WebSocket dispatch, built
        # lazily on the first WebSocket route. The native backend keeps its own
        # trie; this is what makes a parameterized pattern resolve identically
        # when the app is served by an external ASGI server.
        self._ws_router: Router | None = None
        self._exception_handlers: dict[type, Callable] = {}
        self._health_checks: dict[str, Callable] = {}
        self._set_readiness_route(None)
        self._reset_lifespan_depth()
        # Doctor checks this application registers on itself
        # (@app.doctor_check); `hyper doctor --app` runs them. Never read on a
        # request path.
        self.doctor_checks = AppDoctorChecks()
        # File-based route discovery is a one-shot: the native path discovers
        # early (routes must exist before they are handed to the Zig server)
        # and the shared startup routine would otherwise register them twice.
        self._routes_discovered = False
        self._services: dict[type, object] = {}
        # Native auto-CRUD routes served entirely in Zig (see add_db_route).
        # (method, pattern, op, table, pk_column, pk_param, columns, using)
        self._db_routes: list[tuple[str, str, str, str, str, str, str, str]] = []

        # Database (lazy init). Guarded by _db_lock so a racing cold start on
        # free-threaded Python can't build two Database objects (two pools).
        self._db = None
        self._db_lock = threading.Lock()
        # What the startup's adopt_default_db did, for the shutdown to undo.
        self._default_adoption: DefaultAdoption | None = None

        # LISTEN/NOTIFY dedup registry: channel -> callback. Guards against a
        # hot-reload re-running @app.listen (or a double call) accumulating
        # native listener threads that are never released — mirrors the
        # double-checked registry PgChannelLayer._start_listener uses.
        self._listeners: dict[tuple[str, Callable], listen_hub.Subscription] = {}
        self._listeners_lock = threading.Lock()

        # Template engine (lazy init). Guarded by _template_lock so a racing
        # first render can't publish a half-configured engine.
        self._template_engine = None
        self._template_lock = threading.Lock()

        # Cached handler chain (lazy init)
        self._cached_handler = None
        # Whether the route tables have been finalised and everything this
        # application's request path reads has been pinned. One-shot per
        # application: see _prepare_for_service.
        self._prepared_for_service = False

        # OpenAPI spec caches, one OpenAPISpecCache per mount_docs()
        # call. invalidate_openapi_cache(app) walks this list to
        # reset all caches — useful for tests that add routes after
        # mount_docs() and want the new routes to show up, or for
        # hot-reload scenarios where the route set changes at runtime.
        self._openapi_caches: list[OpenAPISpecCache] = []

        # The record every request reads instead of reaching for the four
        # attributes above whose names the interpreter's shared-key table had
        # no room for. Installed through the base class so `_serve` never joins
        # this class's own static-attribute set; rebuilt and pinned by
        # _prepare_for_service. See _ServeRecord.
        self._install_serve(
            self._build_serve_record(context_processors=(request_context(),))
        )

    def _build_serve_record(
        self, *, context_processors: tuple[ContextProcessor, ...] | None = None
    ) -> _ServeRecord:
        """Snapshot the values a request reads, off the attributes that own them.

        The context processors are carried over from the record in place (they
        have no other home, see :class:`_ServeRecord`) unless given.
        """
        return _ServeRecord(
            router=self.router,
            static_files=self._static_files,
            templates_dir=self.templates_dir,
            site_config=self.site_config,
            context_processors=(
                self._serve.context_processors
                if context_processors is None
                else context_processors
            ),
        )

    # --- Route decorators (delegate to router) ---

    def mark_html_surface(self, prefix: str) -> None:
        """Declare ``prefix`` as a human HTML surface, not part of the API.

        Every route at or below it is left out of the generated OpenAPI
        document. ``HyperAdmin`` declares its own mount; declare a
        server-rendered section of your own the same way. The declaration lives
        with the route table, which is what the generator walks.
        """
        self.router.mark_html_surface(prefix)

    def is_html_surface(self, pattern: str) -> bool:
        """True when ``pattern`` lies at or below a declared HTML surface."""
        return self.router.is_html_surface(pattern)

    def get(self, pattern, name=None):
        return self.router.get(pattern, name)

    def post(self, pattern, name=None):
        return self.router.post(pattern, name)

    def put(self, pattern, name=None):
        return self.router.put(pattern, name)

    def patch(self, pattern, name=None):
        return self.router.patch(pattern, name)

    def delete(self, pattern, name=None):
        return self.router.delete(pattern, name)

    def route(self, pattern, methods=None, name=None):
        return self.router.route(pattern, methods, name)

    def add_db_route(
        self,
        method,
        pattern,
        *,
        table,
        op="select_one",
        pk_column: str | None = None,
        pk_param: str | None = None,
        columns="",
        using: str | None = None,
    ):
        """Register a NATIVE auto-CRUD route served entirely in Zig — the request
        is answered straight from the PostgreSQL wire protocol, without ever
        entering Python.

        ⚠️  SECURITY — read before using. This path **bypasses the entire Python
        request cycle**: no middleware runs, which means **no authentication, no
        SessionAuth, no tenancy scoping, no rate limiting, and no per-object
        permission checks**. A `select_one` route is a raw ``SELECT … WHERE
        {pk} = $1`` — anyone who can reach the URL can read (or, for insert/delete
        ops, write) any row by primary key. Use it **only** for data that is
        already fully public and non-tenant-scoped (e.g. a published article by
        slug, a public product catalog). For anything user-owned, tenant-scoped,
        or access-controlled, use a normal ``@app.get`` view or a ``ModelViewSet``
        so auth/tenancy middleware applies. See docs/database.md#native-auto-crud-routes.

        **What runs, exactly.** No middleware runs on the request. The two
        response headers that do appear come from configuration rendered into
        the native responder at startup, not from a chain: the static
        ``SecurityHeadersMiddleware`` block, and — when ``CORSMiddleware`` is
        installed — the CORS headers IT would have written for the request's
        ``Origin`` (:meth:`CORSMiddleware.native_answers`). Nothing else: no
        ``SessionAuth``, no rate limiting, no CSRF, no tenancy, no telemetry
        span, no access log line. A ``RateLimitMiddleware`` on the app does not
        count these requests, and no ``@app.middleware`` of yours observes one.

        The CORS PREFLIGHT for such a path is the exception, and it is not on
        this path at all: it is dispatched into the middleware chain like every
        other preflight, so ``CORSMiddleware`` answers it. A preflight is
        answered from the request alone, happens once per ``max_age`` per
        origin-and-method, and is not what a native route exists to make fast.

        These routes exist only on the native server. Served through ASGI the
        app has no such route, and the path 404s.

        Args:
            method: HTTP method (e.g. "GET", "POST", "DELETE").
            pattern: Route pattern with the pk as a path param, e.g. "/articles/{id}".
            table: Table name to query. Not user-controlled — never interpolate
                request input here.
            op: One of select_one, select_list, insert, delete, custom_query,
                custom_query_single. The op alone decides the SQL the route
                runs.
            pk_column: Primary-key column used in the WHERE clause of a
                ``select_one`` or ``delete`` (default ``"id"``). A
                ``select_list`` reads a page and addresses no row, so a key
                column given to it is refused rather than ignored. A custom
                query carries its parameter names here.
            pk_param: Path-param name carrying the pk value (must match
                `pattern`; default ``"id"`` for the row ops). Refused on a
                ``select_list`` for the same reason.
            columns: Comma-separated column list (op-specific; "" = all). An
                ``insert`` binds exactly these and needs at least one.

        Raises:
            ValueError: an op the responder does not serve, or arguments that
                contradict it — the route would otherwise register and then
                fail every request.
            using: Connection alias to answer from, as configured on
                :func:`hyperdjango.multi_db.get_connections` — the same
                vocabulary ``QuerySet.using()`` takes. Omit it in a
                single-database app and the route reads the app's own database.
                The alias is resolved to its pool ONCE, when the route is
                registered with the native server at startup, and the route
                answers from that pool for the life of the process; an alias
                that is not configured by then is a startup error, not a
                surprise at the first request.

        The response is the same lossless JSON the ``db.query_json`` fast path
        produces — see docs/database.md#result-serialization-to-json (NUMERIC
        comes back as its exact decimal string, a non-finite float as the bare
        token that reads back as the float, etc.).
        """
        if op not in _DB_ROUTE_OPS:
            raise ValueError(f"db route {method} {pattern}: unknown op {op!r}")
        if op in _DB_ROUTE_ROW_OPS:
            pk_column = "id" if pk_column is None else pk_column
            pk_param = "id" if pk_param is None else pk_param
            if not pk_column:
                raise ValueError(
                    f"db route {method} {pattern}: {op} addresses a row and needs a pk_column"
                )
        elif op == "select_list" and (pk_column or pk_param):
            raise ValueError(
                f"db route {method} {pattern}: select_list reads a page of rows; "
                "it takes no pk_column or pk_param"
            )
        elif op == "insert" and not columns:
            raise ValueError(
                f"db route {method} {pattern}: insert binds the columns it names and needs columns"
            )
        self._db_routes.append(
            (
                method.upper(),
                pattern,
                op,
                table,
                pk_column or "",
                pk_param or "",
                columns or "",
                using or "",
            )
        )

    def _db_route_pool_handle(
        self, using: str, method: str, pattern: str, default_handle: int
    ) -> int:
        """The pool a native auto-CRUD route answers from, resolved once.

        A route that named no alias reads the app's own database — by handle,
        not by "whichever pool the process configured last", which is what the
        route followed before it carried one. ``-1`` is the native side's
        fallback for an app that has no database at all. A route that named an
        alias is bound to THAT pool here, at startup, so its answer cannot
        change because some other component opened a pool later.
        """
        if not using:
            return default_handle
        connections = get_connections()
        if using not in connections:
            configured = ", ".join(sorted(connections.databases)) or "none"
            raise RuntimeError(
                f"native db route {method} {pattern} names database {using!r}, "
                f"which is not configured. Configured: {configured}. Connect it "
                f"before the server starts — a native route is bound to its pool "
                f"at registration and cannot pick one up later."
            )
        handle = connections[using].pool_handle
        if handle is None or handle < 0:
            raise RuntimeError(
                f"native db route {method} {pattern} names database {using!r}, "
                f"which has no open pool. Await its connect() before the server "
                f"starts."
            )
        return handle

    def _register_ws(
        self,
        pattern: str,
        handler: Callable,
        guard: WebSocketUpgradeGuard | None = None,
    ) -> None:
        """The one place a WebSocket route enters the app.

        Keeps the handler table, the guard table and the ASGI-side router in
        step. Routing a WebSocket pattern is not a string comparison — `{room}`
        has to resolve like it does on the HTTP side — so the ASGI backend gets
        the same radix-trie router the HTTP routes use, registered under the
        same synthetic method the native server uses.
        """
        self._ws_handlers[pattern] = handler
        if guard is not None:
            self._ws_guards[pattern] = guard
        if self._ws_router is None:
            self._ws_router = Router()
        self._ws_router.add(WS_ROUTE_METHOD, pattern, handler)

    def websocket(
        self,
        pattern,
        guard: WebSocketUpgradeGuard | None = None,
    ):
        """Register a WebSocket handler.

        Usage:
            @app.websocket("/ws/chat")
            async def chat(ws):
                await ws.accept()
                async for msg in ws.iter_text():
                    await ws.send_text(f"Echo: {msg}")

        The pattern may carry `{name}` / `{name:converter}` segments and a
        trailing `*rest` wildcard, resolved by the same radix trie the HTTP
        routes use. Captured values reach the handler as ``ws.path_params``,
        converted to the declared type; a segment that fails its converter is a
        404 before the handshake.

        guard: optional pre-upgrade policy callable, evaluated by the native
        server BEFORE the 101 handshake is written. It is called synchronously
        with (path, query_string, headers, path_params) and returns 0 or None to
        admit the connection, or one of 400/401/403/404/429/503 to refuse it
        with that HTTP status and no handshake at all. Build one with
        ``hyperdjango.guard.websocket_upgrade_guard``. Fail-closed: an
        exception, a coroutine, or any other return value refuses with 403.
        """

        def decorator(func):
            self._register_ws(pattern, func, guard)
            return func

        return decorator

    def channel(
        self,
        pattern: str,
        channel_name: str | None = None,
        guard: WebSocketUpgradeGuard | None = None,
        **handler_kwargs,
    ):
        """Register a WebSocket handler bridged to a Channel.

        Combines @app.websocket with websocket_channel_handler for ergonomic
        real-time features. A parameterized pattern gives each captured value
        its own channel, so ``/ws/chat/{room}`` is a room-per-URL chat with no
        further wiring.

        The channel name is derived from the pattern with every parameter
        replaced by its captured value, joined with ``:`` — ``/ws/chat/{room}``
        with ``room=lobby`` is the channel ``ws:chat:lobby``. Deriving it from
        the WHOLE pattern (rather than the last segment) is what keeps two
        different routes that happen to share a parameter value —
        ``/ws/chat/{room}`` and ``/ws/game/{room}`` — on separate channels.

        Pass ``channel_name=`` to name it yourself; ``{param}`` placeholders in
        that name are substituted the same way. ``guard=`` takes the same
        pre-upgrade policy callable :meth:`websocket` takes, so a channel route
        can refuse a connection before the handshake rather than after.

        Usage:
            @app.channel("/ws/chat/{room}")
            async def on_message(text, channel, ws):
                await channel.publish({"user": "alice", "text": text})

            # Or without a custom handler (auto-publishes received text as JSON):
            @app.channel("/ws/notifications", channel_name="notifications")
            async def on_connect(ws, channel):
                print(f"Client connected to {channel.name}")
        """

        # Importing the channels subsystem defines its ChannelMessage model,
        # and every defined model is a table `hyper setup` creates; an app that
        # declares no channel route must not get one: the module-top import
        # is LAZY (PEP 810), so it runs the first time these names are used
        # here, once per declaration at startup — never per connection.
        app = self
        takes_text_first = None

        def decorator(func):
            nonlocal takes_text_first
            takes_text_first = (
                "text" in (func.__code__.co_varnames[: func.__code__.co_argcount])
            )

            async def ws_handler(ws):
                await ws.accept()
                ch_name = resolve_channel_name(pattern, ws.path_params, channel_name)
                layer = get_channel_layer()
                ch = layer.channel(ch_name)

                # Determine callback role: on_message or on_connect
                if takes_text_first:
                    await websocket_channel_handler(
                        ws, ch, on_message=func, **handler_kwargs
                    )
                else:
                    await websocket_channel_handler(
                        ws, ch, on_connect=func, **handler_kwargs
                    )

            app._register_ws(pattern, ws_handler, guard)
            return func

        return decorator

    # --- Health checks ---

    def add_health_check(self, name: str, check):
        """Register a custom health check.

        check: async def check() -> bool, or sync def check() -> bool
        Returns True if healthy, False if unhealthy.

        Duplicate policy: keyed by name and REPLACE — this is per-application
        state, and an application has one check called "cache". Per-application
        state is built before anything serves, so no lock.

        A check is run by the readiness route :meth:`mount_health` mounts and
        by nothing else, so an application that registers one and mounts no
        readiness route is refused at startup (:class:`UnservedHealthCheckError`)
        rather than serving a check nobody runs.

        Usage:
            async def check_cache():
                return cache.ping()
            app.add_health_check("cache", check_cache)
        """
        self._health_checks[name] = check

    # --- Doctor checks ---

    def doctor_check(
        self, category: str, name: str, *, order: int = 100, replace: bool = False
    ) -> Callable[[CheckFunc], CheckFunc]:
        """Register a ``hyper doctor`` check that belongs to this application.

        A bundled service is not an installed distribution, so it cannot
        declare a ``hyperdjango.doctor`` entry point; it registers its checks
        here and ``hyper doctor --app module:app`` runs them beside the
        platform's (and ``--json`` reports them). Without ``--app`` they are
        not run.

        ``category`` is the application's own — a lowercase identifier of at
        most 32 characters, never one of the platform's, at most four per
        application. Duplicate policy is the platform's, on
        ``"<category>.<name>"``: the same function is a no-op, a different one
        raises naming both, ``replace=True`` takes the name over.

        Usage::

            @app.doctor_check("marketplace", "finalize_backlog")
            def finalize_backlog(ctx: DoctorContext) -> list[CheckResult]:
                ...
        """

        def decorator(func: CheckFunc) -> CheckFunc:
            return self.doctor_checks.register(
                category, name, func, order=order, replace=replace
            )

        return decorator

    def mount_health(self, liveness_path="/health", readiness_path="/ready"):
        """Mount health check endpoints.

        GET /health — liveness probe (always 200 if process is running)
        GET /ready — readiness probe (checks DB, custom checks)

        Usage:
            app.mount_health()  # defaults
            app.mount_health("/healthz", "/readyz")  # custom paths
        """
        app = self

        async def liveness(request):
            return Response.json({"status": "ok"})

        async def readiness(request):
            checks = {}
            healthy = True

            # Built-in: database check
            db = app._db
            if db is None and app.database_url:
                db = get_db()
            if db is not None:
                try:
                    await db.query("SELECT 1")
                    checks["database"] = "ok"
                # blind-except: readiness probe must report a DB failure as unhealthy status, not crash the health endpoint
                except Exception as e:
                    # Never serialize the raw DB exception into the (unauthenticated)
                    # readiness body — it can leak host/port/DSN fragments/SQLSTATE.
                    # Report a generic status and log the detail server-side.
                    logger.opt(exception=e).warning("Readiness DB check failed")
                    checks["database"] = "error"
                    healthy = False

            # Custom checks
            for name, check_fn in app._health_checks.items():
                try:
                    if inspect.iscoroutinefunction(check_fn):
                        result = await check_fn()
                    else:
                        result = check_fn()
                    checks[name] = "ok" if result else "unhealthy"
                    if not result:
                        healthy = False
                # blind-except: readiness probe must report a custom check's failure as unhealthy, not crash the health endpoint
                except Exception as e:
                    # Same info-leak guard as the DB check: generic status in the
                    # body, full detail only in the server-side log.
                    logger.opt(exception=e).warning(
                        "Readiness check {name} failed", name=name
                    )
                    checks[name] = "error"
                    healthy = False

            status = 200 if healthy else 503
            return Response.json(
                {"status": "ok" if healthy else "unhealthy", "checks": checks},
                status=status,
            )

        self.router.add("GET", liveness_path, liveness)
        self.router.add("GET", readiness_path, readiness)
        self._set_readiness_route(readiness_path)
        return self

    # --- Versioning ---

    def mount_version(
        self,
        version_path: str = "/version",
        bust_path: str = "/cache/bust",
    ) -> HyperApp:
        """Mount version metadata and cache bust endpoints.

        ``GET /version`` — returns app version, source, and component info.
        ``POST /cache/bust`` — manual cache invalidation (requires auth token).

        Usage::

            app.mount_version()  # defaults
            app.mount_version("/api/version", "/api/cache/bust")  # custom paths
        """
        mount_version_endpoints(self, version_path, bust_path)
        return self

    def mount_metrics(
        self,
        handler: Callable[[Request], Awaitable[Response]],
        *,
        permission: str | None = None,
        identities: ServiceIdentityAuth | None = None,
        path: str = "/metrics",
    ) -> HyperApp:
        """Serve the Prometheus exposition ``handler`` produces at the one
        ``/metrics``, gated by the one rule
        (:mod:`hyperdjango.telemetry.scrape`): the ``TELEMETRY_SCRAPE_TOKEN``
        presented as ``Authorization: Scrape <token>``; with ``permission``,
        also a signed-in holder of that RBAC permission; with ``identities``,
        also a service identity of that authority holding the ``metrics``
        scope; with no token configured, ``DEBUG`` on. Anything else is the
        unified 404, recorded in the security log and
        ``hyperdjango_telemetry_scrapes_refused_total``::

            telemetry = configure_from_settings(app)
            if telemetry is not None and telemetry.prometheus_sink is not None:
                app.mount_metrics(telemetry.prometheus_sink.handler)
        """
        _mount_metrics(
            self, handler, permission=permission, identities=identities, path=path
        )
        return self

    def register_version_component(self, name: str, paths: list[str]) -> HyperApp:
        """Register non-static files contributing to the app version hash.

        Use for templates, config files, or other assets not in the static
        pipeline but that affect the user experience::

            app.register_version_component("templates", [
                "templates/base.html",
                "templates/nav.html",
            ])
        """
        get_app_version().register_component(name, paths)
        return self

    def compute_app_version(self) -> str:
        """Compute the app version from manifest + registered components.

        Returns the resolved version string.
        """
        av = get_app_version()
        av.load_from_manifest()
        av.compute_from_components()
        return av.version

    # --- Exception handlers ---

    def exception_handler(self, exc_class: type):
        """Register a custom exception handler.

        Duplicate policy: keyed by exception class and REPLACE — this is
        per-application state, and an application has one handler for a given
        class. Per-application state is built before anything serves, so no
        lock.

        Usage (return the unified error body via HTTPException):
            @app.exception_handler(ValueError)
            async def handle_value_error(request, exc):
                return Response.error(400, str(exc))

            @app.exception_handler(PermissionError)
            async def handle_permission(request, exc):
                return Response.error(403, "Forbidden")
        """

        def decorator(func):
            self._exception_handlers[exc_class] = func
            return func

        return decorator

    def add_exception_handler(self, exc_class: type, handler):
        """Register an exception handler programmatically.

        handler signature: async def handler(request, exc) -> Response
        Sync handlers are also supported.

        Duplicate policy: as :meth:`exception_handler` — keyed by class and
        REPLACE.
        """
        self._exception_handlers[exc_class] = handler

    def _find_exception_handler(self, exc: Exception, *, catch_all: bool = True):
        """Find the best matching handler for an exception using MRO.

        Walks the exception's class hierarchy (most specific first)
        to find a registered handler.

        HTTPException precedence: an ``HTTPException`` is an *intentional* HTTP
        result — the handler raised it to produce a specific status/detail — so
        it carries its own built-in mapping (see ``_resolve_exception`` /
        ``_zig_exception_to_response``). Only a handler registered specifically
        for ``HTTPException`` or a subclass of it may override that mapping. A
        generic ``Exception`` (or ``BaseException``) catch-all — which every
        HTTPException also matches by MRO — must NOT swallow it into a 500.
        So when the exception is an HTTPException we skip any matched handler
        whose registered class is a strict superclass of HTTPException.

        Catch-all precedence: ``catch_all=False`` restricts the match to a
        handler registered for a class strictly narrower than ``Exception`` —
        one that names this failure rather than every failure. A bare
        ``@app.exception_handler(Exception)`` is the last fallback in
        ``_resolve_exception``, after the declared-status registry, so
        installing one does not turn every registered 409 into a 500.
        """
        is_http = isinstance(exc, HTTPException)
        for cls in type(exc).__mro__:
            if not catch_all and cls in _CATCH_ALL_CLASSES:
                continue
            handler = self._exception_handlers.get(cls)
            if handler is not None:
                if is_http and not issubclass(cls, HTTPException):
                    continue
                return handler
        return None

    # --- Dependency Injection ---

    def provide(self, service_type: type, instance):
        """Register a service instance for dependency injection.

        Handlers can receive injected services via type-annotated parameters.

        Usage:
            app.provide(Database, db)
            app.provide(PermissionChecker, checker)

            @app.get("/users")
            async def list_users(request, db: Database):
                return Response.json(await db.query("SELECT * FROM users"))
        """
        self._services[service_type] = instance

    def get_service(self, service_type: type):
        """Retrieve a registered service by type. Returns None if not registered."""
        return self._services.get(service_type)

    # --- LISTEN/NOTIFY ---

    def listen(self, channel, callback=None):
        """Listen for PostgreSQL NOTIFY events on a channel.

        Spawns a background thread that calls callback(channel, payload)
        for each notification received.

        Usage:
            @app.listen("new_orders")
            def on_new_order(channel, payload):
                print(f"New order: {payload}")

            # Or:
            app.listen("events", my_callback)
        """
        if callback is not None:
            self._start_listener(channel, callback)
            return callback

        def decorator(func):
            self._start_listener(channel, func)
            return func

        return decorator

    def _start_listener(self, channel, callback):
        if not self.database_url:
            raise RuntimeError("database URL required for LISTEN/NOTIFY")
        # One subscription per (channel, callback), through the process's
        # LISTEN hub (hyperdjango.listen): the SAME pair registered again (a
        # hot reload re-running @app.listen) is a no-op, and a DIFFERENT
        # callback on the same channel receives every NOTIFY too — the native
        # listener's one-callback-per-channel is the hub's to multiplex.
        with self._listeners_lock:
            key = (channel, callback)
            if key in self._listeners:
                return

            def receive(payload: str) -> None:
                callback(channel, payload)

            self._listeners[key] = listen_hub.subscribe(
                self.database_url, channel, receive
            )

    def _native_shutdown_databases(self):
        """Databases to disconnect during shutdown: the application's own.

        One authority for both serving paths, called from :meth:`_shutdown`.
        Both hand the native server and the ORM ``self.db`` — the one the
        startup connected — so it is the only Database this application opened.
        The process default is not the application's to close: when the startup
        adopted ``self.db`` it IS ``self.db``, and when it did not, it was
        installed by someone else (a test harness, ``hyper setup``, a second
        application) who still holds it. The native path once built that
        default itself before boot and closed it here by peeking the module
        global — which also closed a harness's default out from under it.
        """
        return [self._db] if self._db is not None else []

    def _drain_background_subsystems(self) -> None:
        """Step 2 of :meth:`_shutdown` — release what owns worker threads.

        Only the task subsystem owns any today. An application that started no
        queue and no scheduler drains nothing: ``shutdown_tasks`` walks the
        started registries, which are empty. The drain itself is bounded and
        reports what it could not finish.
        """
        try:
            shutdown_tasks()
        # blind-except: shutdown teardown — a failed drain is logged and must not abort the pool disconnects that follow
        except Exception as exc:
            logger.error("Task subsystem shutdown failed: {err}", err=exc)

    # --- Background tasks ---

    def task(self, func=None, **kwargs):
        """Register a background task.

        Usage:
            @app.task
            async def send_email(to, subject):
                ...

            send_email.delay("user@example.com", "Hello")
        """
        return _task_decorator(func, **kwargs)

    # --- OAuth2 ---

    def oauth2(self, providers, secret=None, **kwargs):
        """Configure OAuth2 authentication with one or more providers.

        Usage:
            from hyperdjango.auth.oauth2 import google, github
            app.oauth2([
                google(client_id="...", client_secret="..."),
                github(client_id="...", client_secret="..."),
            ], secret="your-secret")
        """
        # Importing the OAuth2 layer defines its OAuthNonce model and, through
        # the session layer, the user and RBAC models; every defined model is
        # a table `hyper setup` creates, so an app that never configures OAuth2
        # must not get them: the module-top imports are LAZY (PEP 810), so
        # they run here, the first time the names are used, at configuration.

        # Never sign session cookies with a hardcoded, source-known constant.
        # The old placeholder default was non-empty, so it slipped past the
        # prod-config validator while letting anyone who reads the source forge
        # session cookies. Resolve an explicit secret, then fall
        # back to configured settings; if still unset, fail closed in production
        # and (mirroring HyperAdmin) auto-generate a random dev key + warn.
        resolved_secret = (
            secret or get_setting("SESSION_SECRET") or get_setting("SECRET_KEY")
        )
        if not resolved_secret:
            if not self.debug:
                raise ValueError(
                    "app.oauth2() requires a secret in production. Pass "
                    "secret=... or set SESSION_SECRET / SECRET_KEY — refusing "
                    "to sign session cookies with an insecure default."
                )
            resolved_secret = secrets.token_urlsafe(32)
            logger.warning(
                "app.oauth2() using an auto-generated session secret "
                "(sessions won't survive restart). Set secret= or "
                "SESSION_SECRET / SECRET_KEY explicitly for production."
            )

        oauth = OAuth2(secret=resolved_secret, **kwargs)
        for provider in providers:
            oauth.add_provider(provider)

        # Auto-connect to session auth if available in middleware stack
        mw_list = self._middleware._middleware or []
        for mw in mw_list:
            if isinstance(mw, SessionAuth):
                oauth.set_session_auth(mw)
                break
        else:
            # The application's session auth, keyed by its settings like every
            # other: signed cookies, rotation through SESSION_SIGNING_KEYS, and
            # a missing secret refused by name outside DEBUG.
            sa = SessionAuth.from_settings()
            self.use(sa)
            oauth.set_session_auth(sa)

        self.use(oauth)
        return oauth

    # --- Middleware ---

    def use(self, middleware):
        """Add middleware to the stack.

        Middleware is an async callable: (request, call_next) -> response.
        Or an instance with an ``async def __call__(request, call_next)``.

        The chain awaits every middleware unconditionally, so a plain ``def``
        is checked here rather than failing on every request: it used to be
        accepted at registration and then raise
        ``TypeError: object Response can't be used in 'await' expression`` on
        each one — a total outage whose cause was a line that had succeeded.

        Duplicate policy: the stack is an ordered pipeline and STACKs, but the
        same object twice is refused — see :meth:`MiddlewareStack.add`. Use
        :meth:`remove_middleware` to take one back out.

        Usage:
            app.use(CORSMiddleware(origins=["*"]))

            @app.use
            async def timing(request, call_next):
                ...
        """
        if not callable(middleware):
            raise TypeError(
                f"app.use() takes a middleware callable (request, call_next), "
                f"and {middleware!r} is not callable."
            )
        require_async_callable(middleware, owner="app.use", param="middleware")
        self._middleware.add(middleware)
        # Invalidate the cached handler chain. Without this, middleware
        # registered after the chain was first built — hot reload, or any
        # post-first-request registration — is silently dropped on the ASGI path.
        self._cached_handler = None
        return middleware

    def middleware(self, func):
        """Decorator to add middleware. Same checks and policy as :meth:`use`."""
        return self.use(func)

    def remove_middleware(self, middleware) -> bool:
        """Take a middleware back out of the stack, by identity.

        Returns whether it was installed. Uninstalling a subsystem is a public
        operation — without it an uninstaller has to mutate the stack's private
        list and remember to invalidate the cached chain, which is the half
        that gets forgotten.
        """
        removed = self._middleware.remove(middleware)
        if removed:
            self._cached_handler = None
        return removed

    # --- Lifecycle hooks ---

    def on_startup(self, func):
        """Register a startup hook.

        Duplicate policy: an ordered pipeline — hooks STACK and run in
        registration order, so the same function registered twice runs twice.
        Per-application state built before anything serves, so no lock.
        """
        self._on_startup.append(func)
        return func

    def on_shutdown(self, func=None, *, after_task_drain: bool = False):
        """Register a shutdown hook: ``@app.on_shutdown``,
        ``@app.on_shutdown(after_task_drain=True)`` or
        ``app.on_shutdown(fn, after_task_drain=True)``.

        ``after_task_drain`` runs the hook AFTER the task subsystem has drained
        (step 2b of :meth:`_shutdown`) instead of before it — for a buffer that
        a task may still write into while it drains: a batch writer's pending
        rows, a meter engine's buffered events, the telemetry ring. Flushed
        before the drain, what a draining task records afterwards is lost.

        Duplicate policy: as :meth:`on_startup` — hooks STACK and run in
        registration order, each phase in its own order.
        """

        def register(fn):
            self._on_shutdown.append(_AfterTaskDrain(fn) if after_task_drain else fn)
            return fn

        return register if func is None else register(func)

    def on_worker_start(self, func: Callable[[], None]) -> Callable[[], None]:
        """Register a callable every native worker thread runs once, on its
        own thread, before it takes any request — for state the application
        keeps per thread, built at boot instead of by the first requests.

        The platform's own warm-up runs first (the worker's event loop, and
        the database connection pinned to it when the application's database
        is open). A hook that raises is logged and the worker serves anyway.
        Hooks STACK and run in registration order.
        """
        self._on_worker_start.append(func)
        return func

    def _start_worker(self) -> None:
        """What each native worker runs once before taking work (the native
        server calls it on the worker's thread state)."""
        for hook in (_warm_worker_thread, *self._on_worker_start):
            try:
                hook()
            # blind-except: a warm-up that fails leaves its work to the first request, as before it existed; the worker must serve regardless
            except Exception:
                logger.exception(
                    "worker start hook {hook} failed; the worker serves without it",
                    hook=hook.__qualname__,
                )

    # --- Database ---

    @property
    def db(self):
        """Access the database connection pool."""
        db = self._db
        if db is not None:
            return db
        if not self.database_url:
            raise RuntimeError("No database configured. Pass database= to HyperApp().")
        # Double-checked locking: build the Database fully, then publish it
        # under the lock so two concurrent cold-start callers can't each spin
        # up a Database (and its connection pool).
        with self._db_lock:
            if self._db is None:
                built = Database(self.database_url)
                # Built after this application began serving: it is the
                # process's from here on, so it is pinned the way the one
                # built before boot is (see _pin_process_lifetime).
                if self._prepared_for_service:
                    built.pin_process_lifetime()
                self._db = built
            return self._db

    # --- Templates ---

    def context_processor(self, fn: ContextProcessor) -> ContextProcessor:
        """Register a template context processor; usable as a decorator.

        ``fn(request) -> dict`` contributes names to the context of every
        ``render(..., request=request)``. It is synchronous and must only read
        (attributes of the request, of the application): it runs on every
        render. Processors merge in registration order after the built-in
        :func:`~hyperdjango.context_processors.request_context`, and the
        handler's own context is merged last, so a handler's value wins.

        Duplicate policy: an ordered pipeline — the same callable registered
        twice is kept once, at its first position.

        Registered while the application is being configured: once it serves,
        the processor tuple is pinned with the rest of what a request reads,
        and a registration then is refused.
        """
        require_sync_callable(fn, owner="app.context_processor", param="fn")
        if not callable(fn):
            raise TypeError(f"app.context_processor() takes a callable, not {fn!r}")
        if self._prepared_for_service:
            raise RuntimeError(
                "app.context_processor() after the application started serving: "
                "register processors while the application is being configured"
            )
        current = self._serve.context_processors
        if fn not in current:
            self._install_serve(
                self._build_serve_record(context_processors=(*current, fn))
            )
        return fn

    def template_context(
        self, request: Request, context: RenderContext | None = None
    ) -> RenderContext:
        """The context a template rendered for ``request`` sees: every
        processor's names in registration order, then ``context`` over them."""
        merged: RenderContext = {}
        for processor in self._serve.context_processors:
            merged.update(processor(request))
        if context:
            merged.update(context)
        return merged

    @property
    def template_engine(self) -> TemplateEngine:
        """The application's template engine, built and configured on first use."""
        engine = self._template_engine
        if engine is None:
            engine = self._build_template_engine()
        return engine

    def render(
        self,
        template_name: str,
        context: RenderContext | None = None,
        status: int = 200,
        *,
        request: Request | None = None,
        content_type: str = "text/html; charset=utf-8",
    ) -> Response:
        """Render a template and return a Response carrying ``content_type``.

        With ``request``, the context is :meth:`template_context` — the
        registered context processors' names (the signed-in user, ``is_staff``,
        the CSRF token, flash messages, …) under ``context``.

        The body is the rendered text encoded as UTF-8; ``content_type`` goes
        through :func:`~hyperdjango.response.rendered_content_type`, so a text
        type without a charset gains ``; charset=utf-8`` and one declaring any
        other charset is refused before the template renders.
        """
        header = rendered_content_type(content_type)
        engine = self._template_engine
        if engine is None:
            engine = self._build_template_engine()
        if request is not None:
            context = self.template_context(request, context)
        body = engine.render_utf8(template_name, context or {})
        return Response(body=body, status=status, content_type=header)

    def _build_template_engine(self) -> TemplateEngine:
        """Build, configure and publish the one template engine."""
        engine = self._template_engine
        if engine is None:
            # Double-checked locking. Build and FULLY configure the engine in a
            # local, then publish it as the single last assignment. Publishing
            # self._template_engine before registering the static/app_version/
            # site globals would let a concurrent renderer grab a
            # half-configured engine (missing {{ static(...) }} etc.).
            with self._template_lock:
                engine = self._template_engine
                if engine is None:
                    serve = self._serve
                    engine = TemplateEngine(
                        serve.templates_dir or "templates",
                        auto_reload=self.debug,
                    )
                    # Register static file helpers in templates
                    engine.add_global("static", get_static_url)
                    engine.add_filter("static", get_static_url)
                    # Versioned URL helper (dev: ?v=hash, prod: delegates to static)
                    engine.add_global("static_url", get_static_url_versioned)
                    engine.add_filter("static_url", get_static_url_versioned)
                    # App version string for manual injection in templates
                    engine.add_global("app_version", _get_app_version_string)
                    # Site config for white-label branding ({{ site.name }}, {{ site_css }})
                    if serve.site_config is not None:
                        engine.add_global("site", serve.site_config)
                        engine.add_global("site_css", serve.site_config.to_css_vars())
                    # Publish only after full configuration (single
                    # assignment), pinned: from here on every render on every
                    # thread reads this object off the application for the life
                    # of the process. One engine per application — the same
                    # bound the double-checked publication already enforces.
                    self._template_engine = immortal(engine)
        return engine

    # --- Request handling ---

    async def handle(self, request):
        """Handle a request through the middleware stack and router.

        Exception resolution order:
        1. Custom exception handlers (registered via @app.exception_handler)
        2. HTTPException → JSON {"detail": ...} with status code
        3. Other exceptions → debug HTML page or generic 500 JSON
        """
        # Build the handler chain: middleware → guarded router dispatch (cached).
        # _guarded_dispatch normalizes handler/router exceptions to a Response at
        # the innermost point, so every response-decorating middleware still runs
        # on error responses (security headers, CORS, rate-limit, cookie re-save).
        if self._cached_handler is None:
            # The one-shot that settles the route tables, for the callers that
            # serve without a lifespan — the in-process TestClient is the whole
            # of that set. It returns on a flag read after the first time, and
            # this branch is already only reached once per composed chain.
            self._prepare_for_service()
            self._cached_handler = _pin_handler_chain(
                self._middleware.wrap(self._guarded_dispatch, handler_records=True)
            )
        handler = self._cached_handler

        # Parity with the native path: expose the owning app to middleware BEFORE
        # the chain runs (the native wrapper sets req.app at construction), and
        # mint the request-id + install the request-scope log context up front so
        # every middleware and handler sees the same request.app / request.request_id.
        request.app = self
        request_id = _resolve_request_id(request)
        request.request_id = request_id
        token = log_context.set(_request_log_context(request_id))
        try:
            try:
                # A CORS preflight is judged by its PATH: it names a method it
                # intends to use, which is not necessarily registered and is
                # never OPTIONS, so it is dispatched to the chain whenever some
                # method serves the path. When none does, the chain must not see
                # it at all — CORSMiddleware answers a preflight without asking
                # the router, and would grant 204 for a path that does not
                # exist. The native path reaches the same decision by having no
                # preflight entry point for such a path (see _run_native).
                if is_cors_preflight(request) and not self._serve.router.serves_path(
                    request.path
                ):
                    raise HTTPException(404, "Not Found")
                # A request dispatched again (a caller reusing one) still holds
                # the response its last dispatch delivered: the chain would
                # read it as an earlier pass of a retry. It is not this one's.
                if request._chain_response is not None:
                    request._chain_response = None
                response = await handler(request)
            # blind-except: request error boundary — a middleware exception is normalized into a Response via _resolve_exception; handled, not swallowed
            except Exception as exc:
                # Safety net: reaching here means a middleware itself raised
                # (outside the inner boundary), or the preflight gate above
                # refused. Normalize it so we never leak a raw exception.
                response = await self._resolve_exception(request, exc)
        finally:
            log_context.reset(token)
        # Echo the correlation id (both dispatch paths do this identically); the
        # ASGI path keeps true chunked streaming, so bodies are NOT materialized.
        if isinstance(response, Response):
            response.headers.setdefault("x-request-id", request_id)
        return response

    async def _call_exception_handler(self, handler, request, exc):
        """Invoke a registered exception handler, sync or async."""
        if inspect.iscoroutinefunction(handler):
            return await handler(request, exc)
        return handler(request, exc)

    async def _resolve_exception(self, request, exc):
        """Normalize an exception into a Response.

        Resolution order, most specific first:

        1. A **specific** ``@app.exception_handler`` — one registered for the
           exception's own class or for a base narrower than ``Exception``,
           matched by MRO. The application named this failure, so it decides.
        2. The **declared status**: ``HTTPException``/``APIException``, or a
           ``register_exception_status`` registration (MRO-walked). A declared
           4xx is an intentional result, so neither debug mode nor a catch-all
           may downgrade it to a 500.
        3. The **catch-all** handler, registered for ``Exception`` or
           ``BaseException``. It is a last fallback — a server fault the
           application wants to shape — not a veto over (2). Without this
           ordering, shipping one ``@app.exception_handler(Exception)`` would
           silently turn every registered 409/403 into a 500.
        4. The debug traceback page, when ``debug`` is on AND the client asked
           for HTML — it is a page for a browser, and an API client reading
           this deployment gets the same body it gets in production.
        5. The generic 500 from the single mapper.

        Kept as a method so both the innermost dispatch boundary, the outer
        safety net and the native Zig wrapper share one policy.
        """
        specific_handler = self._find_exception_handler(exc, catch_all=False)
        if specific_handler is not None:
            return await self._call_exception_handler(specific_handler, request, exc)

        # Does the exception declare a status of its own? Asked through the
        # resolver rather than the response mapper so the catch-all below is
        # still the thing that logs a genuine server fault, exactly once.
        declared = _resolve_status(exc)
        if declared is None or declared[0] >= 500:
            catch_all_handler = self._find_exception_handler(exc)
            if catch_all_handler is not None:
                return await self._call_exception_handler(
                    catch_all_handler, request, exc
                )

        # Intentional HTTP results go through the single mapper — one body
        # shape, headers forwarded. That is every HTTPException/APIException,
        # and equally every foreign exception that DECLARED its status through
        # the registry (an authorization failure, a policy conflict): a declared
        # 4xx is an intentional result too, so debug mode must not turn it into
        # a 500 traceback page and lose both the status and the safe detail.
        # A declared 5xx still falls through to the debug page below, which is
        # where a server fault is worth a traceback.
        mapped = exception_to_response(exc)
        if isinstance(exc, HTTPException) or mapped.status < 500:
            return mapped
        if self.debug and _asked_for_html(request):
            return self._debug_error_page(request, exc, status=mapped.status)
        # Server fault — same unified {"detail","status"} body as everywhere
        # else, already built above. Also the answer in DEBUG for a client that
        # did not ask for a page: the traceback belongs in the log the operator
        # is already reading, not in a response an API client has to parse.
        return mapped

    def _resolve_sensitive_names(self, request) -> _SensitiveDeclarations:
        """Read the sensitive-name declarations of the handler for this request.

        The route is re-resolved rather than carried on the request: dispatch
        does not store it, and an exception may also come from a middleware
        that never reached a handler. Resolution is a radix-trie lookup and
        only happens on the debug error path.
        """
        route, _params = self._serve.router.resolve(request.method, request.path)
        if route is None or route is _APPEND_SLASH_REDIRECT:
            return _SensitiveDeclarations(
                NO_SENSITIVE_NAMES, NO_SENSITIVE_NAMES, NO_SENSITIVE_NAMES
            )
        handler = route.handler
        variables = declared_sensitive_variables(handler)
        post_params = declared_sensitive_post_parameters(handler)
        # The debug page echoes REQUEST data, not frame locals, so a name
        # declared under either decorator is masked wherever this page would
        # otherwise print it. A name is declared sensitive because the VALUE is
        # sensitive, not because of which container it arrived in.
        return _SensitiveDeclarations(
            variables, post_params, variables.merge(post_params)
        )

    def _debug_error_page(self, request, exc, *, status: int = 500) -> Response:
        """Render the debug 500 page: exception, request data, traceback.

        Request data (query string + POST parameters) is filtered through the
        handler's sensitive-name declarations before it reaches the page, so a
        credential submitted to a decorated handler is never echoed back.

        The page is theme-aware: it declares support for both schemes and picks
        every colour with light-dark(), because a hardcoded near-white
        <pre> background under a dark UA makes the traceback the least readable
        element on the one page that exists to show it.
        """
        declarations = self._resolve_sensitive_names(request)

        tb = html_escape(traceback.format_exc())
        exc_name = html_escape(type(exc).__name__)
        exc_msg = html_escape(str(exc))
        req_info = html_escape(f"{request.method} {request.path}")

        query_rows = _render_param_rows(
            _parse_query_pairs(request.query_string), declarations.request_data
        )
        post_rows = _render_param_rows(
            _debug_post_parameters(request), declarations.post_parameters
        )

        sections = [
            f"<h1>{exc_name}</h1>",
            f"<p class='msg'>{exc_msg}</p>",
            "<h3>Request</h3>",
            f"<p><code>{req_info}</code></p>",
        ]
        if query_rows:
            sections.append("<h3>Query parameters</h3>")
            sections.append(f"<table>{query_rows}</table>")
        if post_rows:
            sections.append("<h3>POST parameters</h3>")
            sections.append(f"<table>{post_rows}</table>")
        sections.append("<h3>Traceback</h3>")
        sections.append(f"<pre>{tb}</pre>")

        return Response.html(
            f"<html><head><meta name='color-scheme' content='light dark'>"
            f"<style>{_DEBUG_PAGE_CSS}</style></head><body>"
            + "".join(sections)
            + "</body></html>",
            # The mapped status, so an exception that declared its own code
            # keeps it here instead of every debug render claiming 500.
            status=status,
        )

    async def _guarded_dispatch(self, request):
        """Innermost boundary: route + normalize exceptions to a Response.

        Wrapping ``_dispatch`` here (rather than catching outside the middleware
        chain) means the middleware stack sees a Response for 4xx/5xx too, so
        response middleware decorates error responses just like success ones.

        The response is recorded as the one the innermost middleware link
        receives (``request._chain_response``): a link whose middleware drops
        it releases a streaming body (``MiddlewareStack``).
        """
        try:
            response = await self._dispatch(request)
        # blind-except: innermost dispatch boundary — any handler exception is normalized into a Response so response middleware sees it; handled, not swallowed
        except Exception as exc:
            response = await self._resolve_exception(request, exc)
        if request._chain_response is not None:
            stash_received(request)
        request._chain_response = response
        return response

    async def _dispatch(self, request):
        """Route a request to its handler."""
        serve = self._serve
        route, params = serve.router.resolve(request.method, request.path)

        # APPEND_SLASH: redirect to URL with trailing slash (301)
        if route is _APPEND_SLASH_REDIRECT:
            redirect_to = params.get("redirect_to", request.path + "/")
            qs = request.query_string
            if qs:
                # The query's own octets, percent-encoded where they are not
                # ASCII: header text is written as UTF-8, so the Latin-1 image
                # of a raw UTF-8 query would reach the client as mojibake.
                raw = qs.encode("latin-1")
                redirect_to = f"{redirect_to}?{quote(raw, safe=_QUERY_SAFE)}"
            return Response.redirect(redirect_to, status=301)

        if route is None:
            # A file under STATIC_URL's path in static=, by the one static
            # server (a GET or HEAD the router did not claim).
            static_files = serve.static_files
            if static_files is not None:
                static_response = static_files.respond(request)
                if static_response is not None:
                    return static_response
            # A path some OTHER method serves is a 405 naming those methods,
            # as the native server answers it. Not for an OPTIONS: one nobody
            # claimed is the "nobody claimed this" 404 on both paths
            # (_unclaimed_options), whatever else serves the path.
            allowed = (
                ()
                if request.method == "OPTIONS"
                else serve.router.allowed_methods(request.path)
            )
            if allowed:
                raise HTTPException(
                    405, "Method Not Allowed", headers={"Allow": ", ".join(allowed)}
                )
            raise HTTPException(404, "Not Found")

        request.path_params = params
        # request.app is set at the dispatch boundary (handle()) before the
        # middleware chain runs, so middleware sees it too; re-assert here as a
        # harmless idempotent fallback for any direct _dispatch() caller/test.
        request.app = self

        # Call the handler, injecting registered services
        handler = route.handler
        kwargs = dict(params)

        # The query and the request body the handler declares by typed
        # parameters, read and validated before it runs — the native path does
        # the same in _wrap_handler_for_zig. A refusal is the unified 400
        # naming the fields. A guarded handler's guard chain runs first: who
        # may send the request is decided before what it says is read. The
        # query is read before the body, so a refused query never waits on one.
        body = body_parameter(route)
        query = query_parameter(route)
        if body is not None or query is not None:
            if isinstance(handler, AdmittingHandler):
                refused = await handler.admit(request)
                if refused is not None:
                    return refused
                handler = handler.func
            if query is not None:
                kwargs[query.name] = read_query_parameter(request, query)
            if body is not None:
                kwargs[body.name] = await read_body_parameter(request, body)

        # Auto-inject services by type annotation (shared with the native path)
        self._inject_services(handler, kwargs)

        if route.is_async:
            response = await handler(request, **kwargs)
        else:
            response = handler(request, **kwargs)

        # Convert handler return to Response via the ONE shared contract so the
        # native path (_inner_dispatch) and ASGI path can never drift.
        return coerce_response(response)

    def _inject_services(self, handler, kwargs):
        """Auto-inject registered services into ``kwargs`` by type annotation.

        Shared by the ASGI (``_dispatch``) and native (``_wrap_handler_for_zig``)
        dispatch paths so service DI behaves identically regardless of which
        server is running — the two paths must never drift. Mutates ``kwargs``
        in place. The per-handler annotation scan is memoized on the handler.
        """
        if not self._services:
            return
        # The memo lives on the FUNCTION: a bound method (HyperAdmin's views,
        # any handler that is an instance's method) takes no attributes, and is
        # a new object at every attribute access anyway. It went unnoticed
        # while an app with method handlers registered no service; one that
        # does (an installed JobQueue records its resources with app.provide)
        # answered 500 on every such route.
        target = handler.__func__ if isinstance(handler, MethodType) else handler
        # dynamic-attr: memo attribute we attach to an arbitrary user handler callable; absent on first call
        injectable = getattr(
            target, "_injectable_params", None
        )  # cached annotation lookup
        if injectable is None:
            try:
                hints = target.__annotations__
            except AttributeError:
                hints = {}
            injectable = {
                k: v for k, v in hints.items() if k not in _SKIP_INJECTION_PARAMS
            }
            target._injectable_params = injectable
        for param_name, param_type in injectable.items():
            if param_name in kwargs:
                continue  # path param takes precedence
            service = self._services.get(param_type)
            if service is not None:
                kwargs[param_name] = service

    # --- File-based route discovery ---

    def discover_routes(self, views_dir=None):
        """Discover and register file-based routes.

        Registration is one-shot per application: discovering twice would add
        every file-based route a second time. Both serving paths may reach
        here (the native path discovers before handing routes to Zig, the
        shared startup routine discovers for the ASGI path), so the second
        call is a no-op rather than a duplicate router population.
        """
        if self._routes_discovered:
            return
        self._routes_discovered = True
        routes = _discover_routes(
            views_dir or self.views_dir or get_setting("FILE_ROUTING_DIR")
        )
        for method, pattern, handler, name in routes:
            self.router.add(method, pattern, handler, name)

    # --- ASGI interface ---

    async def __call__(self, scope, receive, send):
        """ASGI application interface.

        Works with uvicorn, hypercorn, granian, etc.
        """
        if scope["type"] == "lifespan":
            await self._handle_lifespan(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await self._handle_websocket(scope, receive, send)
            return

        if scope["type"] != "http":
            return

        # A path that is not UTF-8 names no route (hyperdjango.pathtext): the
        # unified 404, as the native server answers it. The judged text is
        # the path everything downstream reads.
        path = scope_path(scope)
        if path is None:
            await Response.error(404, "Not Found").send(send)
            return
        scope["path"] = path

        # Read request body (with size limit). MAX_BODY_SIZE is always positive
        # (conf rejects 0), so there is no "unlimited" case to special-case here
        # — and no way for the same number to mean "no cap" on this path while
        # the native server quietly keeps a cap of its own.
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if len(body) > self.max_body_size:
                response = Response.error(413, "Request body too large")
                await response.send(send)
                return
            if not message.get("more_body", False):
                break

        request = Request.from_asgi(scope, body)
        response = await self.handle(request)
        await response.send(send)

    async def _handle_websocket(self, scope, receive, send):
        """Handle WebSocket connections.

        The path resolves through the WebSocket router, so a parameterized
        pattern matches a real path here exactly as it does natively and the
        captured parameters reach the handler as ``ws.path_params``. An exact
        dictionary lookup used to be the whole of it, which meant a
        ``{param}`` route was unreachable on this backend too.

        The route's pre-upgrade guard is evaluated HERE, before the handler can
        accept, with the same verdict ladder the native gate applies — one
        function, :func:`evaluate_upgrade_guard`, decides for both. It was read
        on the native path only, so an application that declared
        ``@app.websocket(pattern, guard=...)`` and was served over ASGI (which
        this class's own ``__call__`` advertises) admitted every connection the
        guard refused, silently: no log, no warning, an authenticated-only
        socket open to everyone.
        """
        path = scope_path(scope)
        if path is None:
            # Not UTF-8: no route, the same answer as an unknown path.
            await send({"type": "websocket.close", "code": 4004})
            return
        scope["path"] = path
        route, path_params = (
            self._ws_router.resolve(WS_ROUTE_METHOD, path)
            if self._ws_router is not None
            else (None, {})
        )
        # A WebSocket handshake cannot follow a redirect, so the router's
        # append-slash sentinel is a miss here rather than a 301.
        if route is None or route is _APPEND_SLASH_REDIRECT:
            await send({"type": "websocket.close", "code": 4004})
            return
        handler = route.handler
        scope["path_params"] = path_params

        ws = WebSocket(scope, receive, send)
        # Wait for connect message
        msg = await receive()
        if msg["type"] != "websocket.connect":
            return

        guard = self._ws_guards.get(route.pattern)
        if guard is not None:
            # A guard is a synchronous callable the native server runs on an
            # accept worker, where no event loop is running; one that has async
            # work to do (websocket_upgrade_guard's requirement chain) drives
            # it with asyncio.run. Called here, on the ASGI server's own loop,
            # that raised — and the fail-closed ladder turned every guarded
            # connection into a 403. Off the loop it runs as it does natively.
            verdict = await asyncio.to_thread(
                evaluate_upgrade_guard,
                guard,
                path,
                scope.get("query_string", b"").decode("latin-1"),
                _asgi_handshake_headers(scope),
                path_params,
            )
            if verdict.status != 0:
                await _refuse_websocket_upgrade(scope, send, verdict.status)
                return
            # Who the guard admitted, as the native server hands it over.
            ws.user = verdict.user

        try:
            await handler(ws)
        except WebSocketDisconnect:
            pass
        except WebSocketQueryRefused:
            # The client's query string is not UTF-8: its error, not the
            # handler's, so 1007 rather than 1011.
            await ws.close(QUERY_REFUSED_CLOSE_CODE, "Invalid query string")
        # blind-except: websocket handler failure must close the socket with 1011, not propagate into the ASGI server
        except Exception:
            with contextlib.suppress(Exception):
                await ws.close(1011, "Internal error")

    async def _handle_lifespan(self, scope, receive, send):
        """Handle ASGI lifespan events (startup/shutdown)."""
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self._startup()
                    # Serving from here on: the boot heap leaves every
                    # later collection (hyperdjango.gcpolicy).
                    freeze_boot_heap()
                    await send({"type": "lifespan.startup.complete"})
                # blind-except: ASGI lifespan protocol requires reporting startup failure via lifespan.startup.failed, not raising into the server
                except Exception as e:
                    await send({"type": "lifespan.startup.failed", "message": str(e)})
                    return
            elif message["type"] == "lifespan.shutdown":
                await self._shutdown()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _startup(self):
        """Bring the application up — the ONE startup sequence, every path.

        Order, and why it is this order:

        1. File-based route discovery, so the router is complete before
           anything can serve (idempotent — the native path discovers earlier,
           because its routes must exist before they are handed to Zig).
        2. Connect the application's database, when one is configured, and
           make it the process default (:func:`adopt_default_db`). This
           happens BEFORE any hook runs: a startup hook that touches ``app.db``
           — the organizations installer's DDL, an application's own seed —
           must meet a connected pool wherever the application is served, not
           only under an ASGI lifespan, and a model it saves must write
           through that same Database.
        3. The registered ``on_startup`` hooks, in registration order.

        Before any of that, the two configuration checks: the settings this
        process resolved, and the middleware stack it composed. Both are
        cheap, both are pure, and both answer "is this application even
        coherent" — so they belong where every path passes, not in one
        entry point. A stack or a setting that is wrong is wrong under
        TestClient too.

        The ASGI lifespan (:meth:`_handle_lifespan`) and the native Zig server
        (:meth:`_run_native`) both call exactly this and nothing else, so the
        two serving paths cannot drift into different boot semantics.
        """
        self._validate_settings()

        # Enforce every ordering fact the composed stack's middlewares declare.
        # Generic — the platform reads MiddlewareOrder declarations and names no
        # middleware; see MiddlewareStack.validate / MiddlewareOrder.
        self._middleware.validate()

        # Publish which security middlewares this stack carries. Whether an
        # application installed security headers, CSRF or CORS is a fact about
        # the stack THIS process composed, and nothing outside the process can
        # see it — so it goes into the scrape here, where both serving paths
        # pass, and `hyper doctor` reads it back from a running server.
        publish_security_middleware_presence(self._middleware._middleware or [])

        if self.views_dir:
            self.discover_routes()

        if self.database_url:
            # ``self.db``, not ``self._db``: an application that declared a
            # database gets a connected one whether or not something touched
            # the property before boot. A hook is entitled to assume that, and
            # a second Database on the same URL costs nothing — pool handles
            # are deduplicated and refcounted by connection string.
            await self.db.connect()
            # And it is the process's default database from here on, so a
            # model's query and the application's own subsystems (the
            # organizations layer, a meter engine — built on app.db) share
            # one Database, and a transaction opened on either is the other's.
            # A default on another database was installed on purpose and
            # stays.
            self._default_adoption = adopt_default_db(self.db)

        for hook in self._on_startup:
            if inspect.iscoroutinefunction(hook):
                await hook()
            else:
                hook()

        # After the hooks, which may register checks of their own: a check is
        # run only by the readiness route, so one registered without it would
        # report nothing, ever — a stalled scheduler readiness never sees.
        if self._health_checks and self._readiness_route is None:
            raise UnservedHealthCheckError(
                f"{self.title}: health check(s) {sorted(self._health_checks)} "
                f"are registered but no readiness route runs them — call "
                f"app.mount_health() (or remove the checks)."
            )

        # Last, because a startup hook is entitled to register routes: this is
        # where the route tables stop being assembled and become the tables
        # this process serves.
        self._prepare_for_service()

    def _prepare_for_service(self) -> None:
        """Settle what this application serves, once, before it serves it.

        Two things happen here, and both are statements about lifetime rather
        than refinements.

        First, the route tables are finalised: each radix trie compresses its
        single-child chains and sorts its children, and the router record
        becomes a process-lifetime object (:meth:`Router.finalize` pins it, and
        its docstring carries the measurement — a resolve through an unpinned
        router reached 19 per cent of this machine's control across twenty-four
        threads and 95 per cent through a pinned one).

        Only ``listen()`` did this, and ``listen()`` is the native server's
        entry point alone. An application served over ASGI, or driven by the
        in-process TestClient, walked an uncompressed trie through an ordinary
        object for the life of the process — both halves of the loss, on the
        two paths a test suite actually exercises. The WebSocket router the
        ASGI backend resolves handshakes through was finalised by nothing at
        all, on any path.

        Then the application itself and everything its request path reads off
        it are pinned — :meth:`_pin_process_lifetime` carries that half and its
        reasons.

        Idempotent, and it does not close the route tables: a route registered
        after this point is inserted into the compressed trie exactly as
        before — the insert splits a compressed node when it has to — which is
        what keeps a hot reload, a test that mounts a route mid-run and the
        native server's own late readiness route working.

        Called from :meth:`_startup`, which is every serving path's one boot
        sequence, and from the first :meth:`handle` on an application whose
        chain has not been composed yet, because the TestClient calls
        ``handle`` without a lifespan and would otherwise be the one caller
        that never settles anything. That second call site is the branch that
        was already there to build the middleware chain, so nothing is added
        per request.
        """
        if self._prepared_for_service:
            return
        self._prepared_for_service = True
        self.router.finalize()
        # Every route's declared request body and query, resolved now: a
        # declaration that cannot mean anything (two bodies, a body on GET, two
        # query models) stops the boot here instead of answering its first
        # request with a 500.
        for route in self.router.routes():
            check_path_parameter_types(route)
            body_parameter(route)
            query_parameter(route)
        if self._ws_router is not None:
            self._ws_router.finalize()
        # Rebuilt here, not only in __init__: an application is configured
        # between construction and its first request, and this is the point at
        # which what it serves stops changing. Pinned with everything else the
        # request path reaches — see _pin_process_lifetime.
        self._install_serve(immortal(self._build_serve_record()))
        self._pin_process_lifetime()

    def _pin_process_lifetime(self) -> None:
        """Pin this application and everything its request path reads off it.

        **The mechanism.** Reaching a shared object that is not immortal does
        not parallelise, and it makes no difference whether the object is the
        receiver of the read or the thing being read: every thread that
        touches it writes the same reference count on the same cache line. The
        router measured it at its sharpest — a method on a shared instance
        reading one attribute off it ran at 4 per cent of this machine's
        control across twenty-four threads, and at 91 per cent with the
        identical code once the instance was pinned. ``__slots__`` does not
        help: a slot read still takes a reference on the value, and the
        receiver is still shared.

        ``HyperApp`` is the object with the most such reads on it and it was
        pinning nothing. A request reads ``self._serve.router`` to dispatch,
        ``self._cached_handler`` to enter the chain, ``self._services`` to
        inject, ``self._serve.static_files`` to decide whether a miss might be a
        file, and stores ``request.app = self``; an error reads
        ``self._exception_handlers`` and ``self.debug``; a readiness probe
        reads ``self._health_checks``; a render reads ``self._template_engine``
        (pinned where it is published, since it is built on first use). Every
        one of those was a contended write on a twenty-four-thread server.

        **The bound.** One ``HyperApp`` per serving process, pinned once, and
        with it a fixed set of tables the application finished building before
        it served. A test process builds many applications, so the set there is
        bounded by the number of applications a test run constructs AND serves
        through — one that never starts and never takes a request is never
        pinned.

        **The database.** ``self._db`` is the process's Database once the
        application serves, and every query through ``app.db`` reaches it as
        ``self`` of the query method, so it is pinned through
        :meth:`Database.pin_process_lifetime` — the same install path
        :func:`hyperdjango.database.set_db` takes. A Database owns no connection
        (its pool lives in the native registry and is released by
        ``disconnect``), which is why pinning it is allowed; one built after
        boot is pinned where the ``db`` property publishes it.

        **What is deliberately left ordinary.** The static cache's ENTRIES are
        evictable, so the dictionary is pinned and its contents are not. An
        ``OpenAPISpecCache``'s rendered bytes are replaced whenever the route
        set changes, so the record is pinned and the bytes are not. A
        middleware's attributes are pinned only through
        :func:`~hyperdjango.immortal.pin_dataclass_fields`, whose walk pins
        what cannot own anything (scalars, patterns, tuples, frozensets,
        frozendicts, frozen dataclasses; a dict or list a field holds, as a
        container) and leaves every other object as it is — this method cannot
        know which attribute holds a socket, a pool or a thread, and the walk
        never has to.
        """
        immortal(self)
        # The serve record's class, so the slot descriptor and the frozen
        # record's own field descriptors are process-lifetime too: a request
        # reaches `self._serve.router` through both of them.
        pin_class(_ServeState)
        pin_class(_ServeRecord)
        # The class, its MRO and its descriptors: `app.db` is a property, and
        # reaching a property is the read `pin_descriptors` exists for. Bounded
        # by the number of HyperApp classes in the program, not by instances.
        pin_class(type(self))

        # The composed stack, the list inside it, and every middleware in that
        # list. Middleware instances are built while the application is being
        # constructed and live exactly as long as it does.
        stack = self._middleware
        immortal(stack)
        pin_class(type(stack))
        entries = stack._middleware
        immortal(entries)
        for middleware in entries:
            immortal(middleware)
            middleware_class = type(middleware)
            if middleware_class is not FunctionType:
                pin_class(middleware_class)
            # What a request reads THROUGH the middleware — its configured
            # headers, host and origin tables, safe-method set — is as
            # process-lifetime as the instance.
            if is_dataclass(middleware):
                pin_dataclass_fields(middleware)
            # A static server in the chain lives as long as the application:
            # its store, lock and finder are pinned and its fronts turned on,
            # as for the one ``HyperApp(static=)`` builds.
            if isinstance(middleware, StaticFilesMiddleware):
                middleware.pin_process_lifetime()

        # Every route's handler, and what it closes over or is bound to: the
        # dispatch on every path calls it from every request thread, and a
        # bound method stored and called that way read at 6 % of control
        # (stored_bound_method_call), 112 % pinned with its object. The pinned
        # route record already holds the handler for the process; pinning it
        # changes what each call costs, not how long anything lives.
        for route in self.router.routes():
            _pin_handler_chain(route.handler)

        # The tables a request reads by name off the application, and their
        # values: reaching the table is only half of it, the answer is the
        # other half.
        for table in (
            self._services,
            self._exception_handlers,
            self._health_checks,
            self._ws_guards,
        ):
            immortal(table)
            immortalize_values(table)
        # An exception handler is found by walking the raised exception's MRO
        # against these keys, which is the `isinstance` shape `pin_class` was
        # written for.
        for exception_type in self._exception_handlers:
            pin_class(exception_type)

        immortal(self._openapi_caches)
        for cache in self._openapi_caches:
            immortal(cache)

        # The context processors a render calls: the tuple is pinned with the
        # record; each processor and, for a callable object, its class.
        for processor in self._serve.context_processors:
            immortal(processor)
            processor_class = type(processor)
            if processor_class is not FunctionType:
                pin_class(processor_class)

        # The scalars and records the dispatch path reads by name. `debug` is a
        # bool and `max_body_size` can be past the interpreter's small-integer
        # range, so both are named here rather than assumed to be permanent.
        immortal(self.max_body_size)
        immortal(self.debug)
        immortal(self.title)
        immortal(self.templates_dir)
        immortal(self.views_dir)
        immortal(self.database_url)
        immortal(self.secret_key)
        immortal(self.allowed_hosts)
        static_files = self._static_files
        if static_files is not None:
            # The static server a route miss asks, and what it reads on every
            # file it serves: its cache and the lock around it (never the
            # entries, which are evicted), its finder -- and, being the
            # process's, its per-thread fronts.
            static_files.pin_process_lifetime()
        immortal(self._template_lock)
        immortal(self._db_lock)
        if self._db is not None:
            self._db.pin_process_lifetime()
        if self.site_config is not None:
            # A render reads the config's fields and its cached CSS blocks
            # from every thread: the whole frozen graph is pinned, the default
            # blocks built first so the walk reaches them (a block for another
            # prefix, built later, is an ordinary string).
            self.site_config.to_css_vars()
            self.site_config.theme.to_css_vars()
            pin_frozen_value(self.site_config)
            pin_class(type(self.site_config))

    def _validate_settings(self) -> None:
        """Refuse to boot on a setting that violates its own declaration.

        See :func:`refuse_invalid_settings`, which every server boot path
        shares.
        """
        refuse_invalid_settings()

    async def _shutdown(self):
        """Take the application down — the ONE shutdown sequence, every path.

        The mirror of :meth:`_startup`, in this order and for these reasons:

        1. The registered ``on_shutdown`` hooks, in registration order. This is
           THE mechanism an application uses to release what it owns:
           ``@app.on_shutdown``, sync or async. An async hook is awaited, with
           ``TASK_SHUTDOWN_TIMEOUT_SECONDS`` as its bound; a sync one is called. It runs
           inside the event loop, while the database pools are still connected,
           so a hook may await a final write.

           ``atexit`` is NOT a substitute and never has been: it fires after the
           loop is gone, so nothing async can run there, and it cannot stop a
           daemon thread the interpreter is about to kill anyway. A subsystem
           that owns a resource belongs on this list, and the framework's own
           subsystems put themselves on it rather than asking every application
           to remember — ``configure_from_settings`` registers the telemetry
           drain, and the task subsystem is drained in step 2 by having been
           started, not by having been hooked.

        2. The background subsystems that own worker threads — today the task
           queue and its scheduler. They are drained HERE, after the
           application's own hooks (a hook may still enqueue a final task) and
           BEFORE the pools disconnect (a draining worker may still query).
           Their workers are daemon threads, so without this step process exit
           kills them mid-task and queued work is lost with no dead letter.

        2b. The hooks registered ``after_task_drain`` — the buffers a draining
           task may still have written into (a batch writer's pending rows,
           a meter engine's buffered events, the telemetry ring), flushed
           once nothing can write into them, while the pools are connected.

        3. Every database the application connected.

        Teardown is tolerant by construction. One hook that raises or overruns
        its bound is logged and the remaining hooks — and the drain, and the
        pool disconnects — still run, because a half-finished shutdown leaks
        connections and background threads into process exit.
        """
        timeout = int(get_setting("TASK_SHUTDOWN_TIMEOUT_SECONDS"))
        hooks = self._on_shutdown
        await _run_shutdown_hooks(
            [h for h in hooks if not isinstance(h, _AfterTaskDrain)], timeout
        )
        self._drain_background_subsystems()
        await _run_shutdown_hooks(
            [h.func for h in hooks if isinstance(h, _AfterTaskDrain)], timeout
        )

        for db_obj in self._native_shutdown_databases():
            try:
                await db_obj.disconnect()
            # blind-except: shutdown teardown — a failed disconnect is logged and must not abort the remaining disconnects
            except Exception as exc:
                logger.error("Database disconnect failed: {err}", err=exc)

        # The default this application displaced at startup goes back — a
        # seed's `hyper setup` connection, a test's — rather than leaving the
        # process pointed at the pool just disconnected.
        if self._default_adoption is not None:
            release_default_db(self._default_adoption)
            self._default_adoption = None

    # --- Lifecycle, outside a server ---

    async def startup(self) -> None:
        """Run the application's startup, for code that serves no socket.

        The same sequence every serving path runs — configuration checks,
        the database connected and made the process default, the
        ``on_startup`` hooks — for a seed, a management command or an
        in-process test that needs what the server's boot does. Pair it with
        :meth:`shutdown`, or use :meth:`lifespan`, which pairs them for you.
        """
        await self._startup()

    async def shutdown(self) -> None:
        """Run the application's shutdown: the mirror of :meth:`startup`.

        The ``on_shutdown`` hooks (a meter flusher writes what it buffered),
        the task subsystem drained, the pools disconnected — so nothing this
        process started is still writing afterwards.
        """
        await self._shutdown()

    @contextlib.asynccontextmanager
    async def lifespan(self) -> AsyncIterator[HyperApp]:
        """``async with app.lifespan():`` — startup on entry, shutdown on exit.

        Shutdown runs however the block leaves, so a seed that raises still
        stops the background work its startup began. Yields the application.
        Re-entrant: a block opened inside an open one (a command a seed or a
        test runs while it holds the application) neither starts nor shuts
        down — the outermost does both, so an inner exit never disconnects
        what the outer block is still using.
        """
        if self._move_lifespan_depth(1):
            try:
                yield self
            finally:
                self._move_lifespan_depth(-1)
            return
        try:
            await self.startup()
        except BaseException:
            self._move_lifespan_depth(-1)
            raise
        try:
            yield self
        finally:
            try:
                await self.shutdown()
            finally:
                self._move_lifespan_depth(-1)

    # --- Development server ---

    def run(self, host=None, port=None, prod: bool = False):
        """Start the server.

        Bind address resolution: explicit argument > HOST/PORT setting
        (env HYPER_HOST/HYPER_PORT or Django settings) > literal default. Passing
        host=None/port=None (the default) lets the setting take effect; the
        DEFAULTS carry the 127.0.0.1:8000 literal fallback.

        prod=True enables production mode:
        - Forces debug=False
        - Validates configuration (warns on default secrets, missing DATABASE_URL)
        - Disables hot reload
        - Installs SIGTERM/SIGINT graceful shutdown handler
        """
        if host is None:
            host = get_setting("HOST")
        if port is None:
            port = get_setting("PORT")

        if prod:
            self.debug = False

        # Production validation
        if prod or not self.debug:
            self._validate_production_config(prod=prod)

        # Discover file-based routes before anything
        if self.views_dir:
            self.discover_routes()

        # The native server answers an unrouted path itself (a 404 that never
        # enters Python), so every static server needs its prefix routed there
        # to be reached at all: static='s (not in the chain; its route serves
        # through it, as a route miss does under ASGI) and each
        # StaticFilesMiddleware in the stack (it answers in the chain before
        # the route's handler runs, so that handler only ever sees a miss).
        doors: dict[str, StaticFilesMiddleware | None] = {}
        for mw in self._middleware._middleware or []:
            if isinstance(mw, StaticFilesMiddleware):
                doors.setdefault(mw.prefix, None)
        if self._static_files is not None:
            doors[self._static_files.prefix] = self._static_files
        for prefix, server in doors.items():
            self.router.add("GET", static_route_pattern(prefix), _static_door(server))

        # Optimize router: compress paths, sort children
        self.router.finalize()

        # Signal handlers are installed in the Zig server (self-pipe + atomic flag).
        # SIGTERM/SIGINT cause server.run() to return, then Python-side cleanup runs.

        # The server writes no file into the directory it runs from: a
        # launcher that needs its pid (`hyper start`, `hyper service run`)
        # records it in RUNTIME_DIR itself (hyperdjango.runtime_files), and
        # every other supervisor (systemd, a test harness) already knows it.
        #
        # Crash observability: dump every thread's Python traceback on a
        # native fatal signal (SIGSEGV/SIGBUS/SIGFPE/SIGABRT from the Zig
        # extension) to stderr — which every launcher captures (the
        # `hyper start` log, a service log, the journal, the harness). ZERO
        # hot-path cost: faulthandler only installs signal handlers here.
        faulthandler.enable(all_threads=True)

        try:
            self._run_native(host, port)
        # blind-except: top-level native-server boundary — any startup/run failure is logged and the process exits non-zero via SystemExit
        except Exception:
            # exception(), not error(): the traceback is the ONLY diagnostic a
            # supervisor/test harness gets from an exit-1 startup failure.
            logger.exception("Zig server failed")
            sys.exit(1)

    def _validate_production_config(self, prod: bool = False):
        """Validate production configuration.

        When prod=True the signing key is graded by
        :func:`hyperdjango.conf.secret_key_refusal` — the same rule the boot
        validator applies — and an unusable one is fatal: sessions, CSRF and
        every signed token depend on it, so starting a production server on one
        is an insecure default we refuse rather than boot silently (fail
        closed). Everything else is a loud warning.

        This guard used to ask only ``if not self.secret_key``, which let
        through the entire class of key that exists but cannot do the job — a
        short constant, a copied placeholder — on the one code path whose whole
        purpose is to say "this is production". Emptiness is a special case of
        the rule, not the rule.

        ``--prod`` also settles the question DEBUG would otherwise settle. The
        boot validator grades the key only when DEBUG is off, because a
        development process is allowed to run on a generated one; the flag
        asserts production, so here the key is graded whatever DEBUG happens to
        say. Same rule, different answer to "is this production", which is the
        only thing the two surfaces are entitled to disagree about.
        """
        warnings: list[str] = []

        if self.debug:
            warnings.append(
                "debug=True in production — stack traces will leak to clients"
            )

        # Read the RESOLVED setting (constructor / HYPER_DATABASE_URL / Django),
        # not self.database_url — so the guard reflects exactly what get_db()
        # will use and can't false-warn when the URL came from the environment.
        if not get_setting("DATABASE_URL"):
            warnings.append("No DATABASE_URL configured")

        if not self.allowed_hosts:
            warnings.append("ALLOWED_HOSTS is empty — host header validation disabled")

        refusal = secret_key_refusal(str(self.secret_key or ""))
        if refusal is not None:
            if prod:
                # Everything else collected so far is printed first: an
                # operator meeting the refusal deserves the whole picture in
                # one run rather than one restart per problem.
                for w in warnings:
                    logger.warning("{msg}", msg=w)
                raise SettingsError(
                    f"SECRET_KEY is {refusal} — refusing to start a production "
                    "server with an insecure signing key. Set SECRET_KEY (env "
                    "HYPER_SECRET_KEY / Django settings) before running with "
                    "prod=True.",
                    ("SECRET_KEY",),
                )
            # Outside --prod the same grading is a warning: a development
            # server may run on a weak key, but not stay quiet about it.
            warnings.append(
                f"SECRET_KEY is {refusal} — sessions and CSRF will be insecure"
            )

        if warnings:
            for w in warnings:
                logger.warning("{msg}", msg=w)

    def _render_security_header_block(self) -> str:
        """Render the configured SecurityHeadersMiddleware's static header dict
        into a native "\\r\\nKey: Value" block, or "" if none is installed.

        Only the STATIC security headers (X-Frame-Options/nosniff/HSTS/CSP/
        Referrer-Policy/COOP/Permissions-Policy) — the per-request SSL/UA logic
        stays in the middleware for routed responses.
        """
        for mw in self._middleware._middleware or []:
            if isinstance(mw, SecurityHeadersMiddleware):
                return "".join(
                    f"\r\n{_sanitize_header(k)}: {_sanitize_header(v)}"
                    for k, v in mw._headers.items()
                )
        return ""

    def _db_route_cors_answers(self) -> tuple[NativeCorsAnswer, ...]:
        """What the installed CORS policy grants, as native-splice-ready bytes.

        Empty when no ``CORSMiddleware`` is installed — an app that serves no
        CORS gets a native auto-CRUD response with no CORS headers, exactly as
        before. The FIRST installed one wins, as it does in the chain, where the
        outermost writer is the one whose headers survive.
        """
        for mw in self._middleware._middleware or []:
            if isinstance(mw, CORSMiddleware):
                return mw.native_answers()
        return ()

    def _run_native(self, host, port):
        """Run with the native Zig HTTP server."""
        # Check the settings BEFORE publishing any of them. The bridge below
        # writes every native knob into the process environment, and _startup
        # refuses the boot afterwards on a value that violates its own
        # declaration — so an out-of-range knob used to be published first and
        # rejected second, leaving the environment of the refusing process
        # carrying the bad value for anything that reads it next (a Django
        # process started from the same environment, a native subsystem
        # configured outside this path, an operator's own inspection). The one
        # startup sequence still validates; this makes the check the first
        # thing that happens rather than the first thing after publication.
        #
        # Then hand the resolved settings down to the native Zig server. Every
        # knob the native side takes from settings — THREAD_POOL_SIZE included —
        # is published there. Both steps are the one shared boot sequence, so
        # the Django management commands that start this server run exactly
        # what this path runs.
        prepare_native_server()

        # Use the already-resolved constructor value (ctor arg > setting > env),
        # matching the ASGI __call__ path which enforces self.max_body_size, so a
        # HyperApp(max_body_size=...) override is honored on the native path too.
        max_body_size = int(self.max_body_size)
        server = HyperServer(host, port, max_body_size)

        # Give framework-generated (short-circuit) native responses — the no-route
        # 404, framing 400s, 500/503, CORS preflight — the SAME security headers
        # (X-Frame-Options/nosniff/HSTS/CSP) the Python SecurityHeadersMiddleware
        # sets on routed responses. Routed responses keep getting them from the
        # middleware (a separate writer), so this never double-applies.
        sec_block = self._render_security_header_block()
        if sec_block:
            server.configure_security_headers(sec_block)

        # Thread pool size is configured via HYPER_THREAD_POOL_SIZE env var
        # (read directly by the Zig server at startup)

        # Publish the REQUESTED bind port before the startup hooks run
        # (HyperServer binds in its constructor above), so a hook can wire a
        # front-door — e.g. an mTLS terminator's upstream — to it. This is the
        # port asked for, not necessarily the one the OS assigned: the native
        # HyperServer exposes no getsockname-style accessor, so an ephemeral
        # bind (PORT=0) publishes 0 here and the real port is NOT resolvable.
        # A consumer that forwards to bound_port (mTLS install()) must fail loudly
        # on 0 rather than forward to a bogus upstream — see MTLSTerminator.install.
        self.bound_port = port

        # Boot through the one shared startup routine — the same sequence the
        # ASGI lifespan runs, so a hook that touches app.db behaves identically
        # on both. Use a single event loop for it, then leave it as the main
        # thread's loop so the shutdown routine can reuse it.
        #
        # BEFORE the routes are handed to Zig, for two reasons. The startup
        # connects ``app.db``, and that connected pool is the one the native
        # server is given below: the server once built a second Database of
        # its own through ``get_db()`` first, which the startup then displaced
        # as the process default and the shutdown put back still connected —
        # one pool reference held to process exit, one more per in-process
        # restart. And a startup hook is entitled to register routes; handed
        # over afterwards, those reach the native server too.
        _startup_loop = asyncio.new_event_loop()
        # Single-flow loop: startup/shutdown hooks run one at a time — DB
        # calls run inline (the default; not flagged multiplexing).
        asyncio.set_event_loop(_startup_loop)
        _startup_loop.run_until_complete(self._startup())
        # Serving from here on: the boot heap leaves every later collection
        # (hyperdjango.gcpolicy). Once per process, however many restarts.
        freeze_boot_heap()

        # Configure database — ONE shared pool for both Zig server and Python
        # ORM: the application's own, connected by the startup above.
        # `default_db_handle` is the pool a native auto-CRUD route reads when it
        # names no alias: THIS app's, by handle. A route must not follow
        # whichever pool happened to be configured most recently, which is what
        # reading the active handle at request time meant in an app with more
        # than one.
        default_db_handle = -1
        if self.database_url:
            db = self.db
            server.configure_db_handle(db._pool_handle)
            if db.pool_handle is not None:
                default_db_handle = db.pool_handle

        # Read once for the whole registration sweep rather than per route.
        pre_validation = bool(get_setting("PRE_VALIDATION"))

        route_count = 0
        for route in self.router.routes():
            handler = route.handler
            method = route.method
            pattern = route.pattern

            # Build param_types_json for Zig-native type coercion.
            # Format: "name:type|name:type|..." where type is int/float/str/bool.
            # Zig creates typed Python objects (PyLong, PyFloat, etc.) directly
            # instead of returning all strings for Python to convert.
            param_types_json = _build_param_types_json(
                route.param_names,
                route.param_converters,
                route.param_kinds,
            )

            # Wrap handler for Request construction, middleware, and response formatting.
            # Middleware stack runs on each request (SessionAuth, CORS, etc.).
            # No converter logic needed — Zig delivers pre-typed path_params.
            body = body_parameter(route)
            query = query_parameter(route)
            # Pinned with its cells: every worker thread calls this one closure
            # (and the handler in it) for every request on the route, and an
            # ordinary closure's cells read at 76 % of control across eight
            # threads (a bound-method handler 69 %), pinned 98-99 % — the
            # native_wrapper_call rows. The server holds it for the process.
            wrapped = _pin_handler_chain(
                self._wrap_handler_for_zig(
                    handler,
                    self._middleware,
                    self._resolve_exception,
                    app=self,
                    converting=route if route.app_converters else None,
                    body=body,
                    query=query,
                )
            )

            # Register with Zig server — typed route for Zig-native coercion
            if param_types_json:
                server.add_route_typed(method, pattern, wrapped, param_types_json)
            else:
                server.add_route(method, pattern, wrapped)
            route_count += 1

            # Pre-GIL body validation: a handler that declares the shape of the
            # body it accepts gets that shape checked in Zig, on the worker
            # thread, before the request competes for the interpreter. The
            # schema hangs off the route just registered — this is the SAME
            # route, dispatched the same way, with a cheap filter in front of
            # it; the handler still sees a Request and still runs through the
            # middleware chain. See hyperdjango.native_schema for why the
            # descriptor carries only the checks Python would certainly make
            # too, and PRE_VALIDATION in docs/settings.md for the switch.
            # Not for a guarded route: the guard reads the session the
            # middleware chain establishes, which runs in Python after this
            # native check, so a schema here would answer an anonymous caller's
            # malformed body with 400 before its guard could answer 401. Such a
            # route's body is validated in Python, after its guard.
            if (
                pre_validation
                and body is not None
                and not isinstance(handler, AdmittingHandler)
            ):
                self._attach_body_schema(method, pattern, body.model)

        # Give a CORS preflight a way IN. A preflight is an OPTIONS judged by
        # its path — the method it names is one the browser intends to use next,
        # and an application registers no OPTIONS route for it — but this trie is
        # keyed by METHOD, so the native server answered 404 before the
        # middleware chain ran and CORSMiddleware, the documented way to serve
        # CORS, never saw a preflight at all. Every pattern that has no OPTIONS
        # route of its own gets one entry point into the chain, so a preflight
        # reaches CORSMiddleware for exactly the paths some method serves, and a
        # path nothing serves keeps its 404 by having no entry point to reach.
        # What is behind it is the "nobody claimed this" 404 (_unclaimed_options),
        # so an application with no CORS middleware still answers an OPTIONS it
        # never registered exactly as it did before. The ASGI path decides the
        # same thing in handle(), from the same two facts.
        preflight_entry = _pin_handler_chain(
            self._wrap_handler_for_zig(
                _unclaimed_options,
                self._middleware,
                self._resolve_exception,
                app=self,
            )
        )
        # A native auto-CRUD path is served by the Zig responder and appears in
        # no Python router, so the sweep above walks straight past it. Its
        # preflight still belongs in the chain — the rule is one rule, and a
        # preflight is answered from the request alone, so nothing is lost by
        # letting it cost a Python dispatch — so every db-route pattern nothing
        # else already claims for OPTIONS gets the same entry point.
        preflight_patterns = list(self.router.patterns_without_method("OPTIONS"))
        options_claimed = {
            r.pattern for r in self.router.routes() if r.method == "OPTIONS"
        }
        options_claimed.update(
            pattern for method, pattern, *_ in self._db_routes if method == "OPTIONS"
        )
        preflight_patterns.extend(
            sorted(
                {pattern for _method, pattern, *_ in self._db_routes}
                - options_claimed
                - set(preflight_patterns)
            )
        )
        for pattern in preflight_patterns:
            # Marked unclaimed: it reaches the chain for a preflight, and is no
            # OPTIONS handler a 405's Allow would name.
            server.add_route("OPTIONS", pattern, preflight_entry, unclaimed=True)

        # Register native auto-CRUD routes (served entirely in Zig — see
        # add_db_route; these deliberately bypass the Python middleware chain).
        for (
            method,
            pattern,
            op,
            table,
            pk_column,
            pk_param,
            columns,
            using,
        ) in self._db_routes:
            server.add_db_route(
                method,
                pattern,
                op,
                table,
                pk_column,
                pk_param,
                columns,
                self._db_route_pool_handle(using, method, pattern, default_db_handle),
            )

        # Hand the CORS policy to the native responder, which is the only way it
        # can reach a response Python never sees. What is handed over is not the
        # policy to re-decide but the bytes CORSMiddleware itself renders for
        # each origin it admits, so "which origins get what" stays decided in
        # one place and the native side does a string lookup. Nothing is
        # published when no CORS middleware is installed, and the responder then
        # writes what it always wrote.
        if self._db_routes:
            for answer in self._db_route_cors_answers():
                server.configure_db_route_cors(answer.origin, answer.block)

        # Register WebSocket handlers
        ws_count = 0
        if self._ws_handlers:
            for ws_path, ws_handler in self._ws_handlers.items():
                # Wrap the async ws handler for sync Zig callback
                ws_route = self._ws_router.registered(WS_ROUTE_METHOD, ws_path)
                converting = (
                    ws_route
                    if ws_route is not None and ws_route.app_converters
                    else None
                )
                wrapped_ws = self._wrap_ws_handler_for_zig(ws_handler, converting)
                ws_guard = self._ws_guards.get(ws_path)
                _server_add_ws_route(
                    ws_path,
                    wrapped_ws,
                    None
                    if ws_guard is None and converting is None
                    else _native_upgrade_gate(ws_guard, converting),
                )
                ws_count += 1

        # Internal readiness probe — registered LAST so its presence proves
        # all routes, middleware, and startup hooks are fully initialized.
        # e2e tests poll this to avoid the race where TCP accepts connections
        # before routes are registered (HyperServer binds in constructor).
        # It also names the serving process: a launcher that polls a port and
        # gets 200 has proved that SOMETHING answers there, not that it is the
        # child it just started — an orphan from an earlier run on the same
        # port answers first and serves the whole suite against a database
        # that no longer exists. The pid lets the launcher refuse that.
        ready_pid = os.getpid()

        def _ready_handler(request):
            return Response.json({"status": "ready", "pid": ready_pid})

        server.add_route(
            "GET",
            "/_ready",
            _pin_handler_chain(self._wrap_handler_for_zig(_ready_handler, app=self)),
        )

        logger.info(
            "HyperDjango '{title}' on http://{host}:{port}",
            title=self.title,
            host=host,
            port=port,
        )
        logger.info(
            "{route_count} routes + {ws_count} WebSocket handlers, native Zig HTTP serving",
            route_count=route_count,
            ws_count=ws_count,
        )
        # The worker count the native pool was started with, and the rule that
        # produced it. The same number every consumer sized itself against, so
        # an operator comparing the log line to `hyper doctor` sees one answer.
        thread_capacity = resolve_thread_count()
        logger.info(
            "{workers} worker thread(s) — {reason}",
            workers=thread_capacity.resolved,
            reason=thread_capacity.reason,
        )
        # Everything the application imports is loaded by now: a C extension
        # that does not declare free-threading support has re-enabled the GIL
        # for this whole process, silently, and every worker serializes.
        if gil_enabled():
            logger.error(
                "The GIL is enabled in this serving process — every worker "
                "thread serializes. {report}",
                report=gil_report(),
            )
        # Each worker builds its per-thread state before it takes work.
        _server_set_worker_start(self._start_worker)
        server.run()

        # server.run() returns after SIGTERM/SIGINT — tear down through the one
        # shared shutdown routine (hooks, then every connected pool), the same
        # sequence the ASGI lifespan runs.
        logger.info("Running on_shutdown hooks...")
        _startup_loop.run_until_complete(self._shutdown())

        # Close every LISTEN subscription (the last receiver of a channel
        # UNLISTENs) so a subsequent run() re-arms listeners cleanly.
        with self._listeners_lock:
            for subscription in self._listeners.values():
                subscription.close()
            self._listeners.clear()

        # Close all event loops cleanly to prevent __del__ fd=-1 errors
        _close_all_thread_loops()
        _startup_loop.close()
        logger.info("Cleanup complete. Exiting.")

        # Stop logger background writer before interpreter finalization.
        # Without this, the daemon writer thread may hold stdout lock when Python
        # finalizes, causing Fatal error: _enter_buffered_busy.
        with contextlib.suppress(Exception):
            _logger_core.stop_writer()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        # blind-except: best-effort stream flush during interpreter shutdown; nothing remains that could handle the error
        except Exception:
            pass

    @staticmethod
    def _wrap_ws_handler_for_zig(handler, converting: Route | None = None):
        """Wrap an async WebSocket handler for the native Zig server.

        Zig calls this ONCE on connect with
        (conn_id, headers, path, query_string, path_params, peer). We create a
        ZigWebSocket adapter and pass it to the handler, giving the handler full
        bidirectional I/O via _ws_send/_ws_recv plus the handshake metadata
        (captured path parameters and the socket peer).

        ``converting`` is the route when it declares an application converter:
        the native layer hands that segment through as text, so the values are
        converted here, exactly as the upgrade gate converted them to admit the
        connection. The gate and this callback are separate calls with nothing
        carried between them, so the converter runs once in each; a converter
        that refuses here what the gate admitted is not a deterministic
        converter, and the connection is refused rather than handed text.
        """
        # The ZigWebSocket is a self-managing connection object: entering its
        # context registers nothing extra and exiting it (finalize()) releases
        # everything the connection owns — selector reader, close frame,
        # telemetry, and the native fd/registry entry — exactly once. Both
        # wrappers below therefore just run the handler inside `with ws:`; no
        # site has to remember individual release steps. They run it through
        # serve_until_shutdown, so a server shutting down closes the
        # connection with 1001 instead of waiting on it.
        pool = _ws_loop_pool()

        if pool is None:
            # Thread-per-connection model (WEBSOCKET_CONCURRENCY=thread): run
            # the handler to completion on the accepting worker thread. Max
            # live connections == thread-pool size.
            def ws_callback(
                conn_id, headers, path, query_string, path_params, peer, user
            ):
                if converting is not None:
                    path_params = _converted_ws_params(converting, path_params)
                ws = ZigWebSocket(
                    conn_id, headers, path, query_string, path_params, peer, user
                )
                # If loop creation fails before `with ws:` takes ownership, the
                # native connection would leak (finalize never runs). finalize()
                # is idempotent, so release it here on a setup failure.
                try:
                    loop = asyncio.new_event_loop()
                except BaseException:
                    ws.finalize()
                    raise
                # Thread mode: one connection per loop — DB calls run inline
                # (the default). The shared-loop pool is the multiplexing model
                # and flags its loops for offload; see _WsLoopPool.
                try:
                    with ws:
                        try:
                            loop.run_until_complete(serve_until_shutdown(ws, handler))
                        except WebSocketDisconnect:
                            raise
                        except WebSocketQueryRefused:
                            # The client's query string is not UTF-8: its
                            # error, closed 1007, not a handler failure to log.
                            loop.run_until_complete(
                                ws.close(
                                    QUERY_REFUSED_CLOSE_CODE, "Invalid query string"
                                )
                            )
                        # blind-except: close 1011 (ASGI parity) before finalize, then re-raise to the outer logger
                        except Exception:
                            loop.run_until_complete(ws.close(1011, "Internal error"))
                            raise
                except WebSocketDisconnect:
                    pass
                # blind-except: per-connection websocket handler failure is logged; must not crash the accept-worker thread
                except Exception:
                    logger.exception("WebSocket handler error")
                finally:
                    loop.close()

            return ws_callback

        # Shared event-loop pool (WEBSOCKET_CONCURRENCY=shared, the default):
        # schedule the handler on a persistent event-loop pool and return the
        # accept-worker immediately, so live connections are bounded by
        # fds/memory instead of the thread pool.
        #
        # CONTRACT: handlers must be cooperative — they may await network I/O
        # (send/recv here are non-blocking + selector-driven) but must NOT park
        # a thread per connection for its lifetime (e.g.
        # `await loop.run_in_executor(None, blocking_queue.get)`). Many such
        # handlers on one shared loop exhaust that loop's default executor and
        # stall. Feed handlers from other threads via an asyncio.Queue +
        # call_soon_threadsafe (as the framework's channel/room helpers do), or
        # select WEBSOCKET_CONCURRENCY=thread.
        async def _run_on_loop(ws):
            try:
                with ws:
                    try:
                        await serve_until_shutdown(ws, handler)
                    except WebSocketDisconnect:
                        raise
                    except WebSocketQueryRefused:
                        # The client's query string is not UTF-8: its error,
                        # closed 1007, not a handler failure to log.
                        await ws.close(QUERY_REFUSED_CLOSE_CODE, "Invalid query string")
                    # blind-except: an unhandled handler error closes with 1011 (parity with the ASGI path), then re-raises to the outer logger
                    except Exception:
                        # Close with 1011 Internal Error (not the default 1000)
                        # BEFORE `with ws:` finalize()s — matches the ASGI path.
                        await ws.close(1011, "Internal error")
                        raise
            except WebSocketDisconnect:
                pass
            # blind-except: per-connection websocket handler failure is logged; must not kill the shared event-loop pool
            except Exception:
                logger.exception("WebSocket handler error")

        def ws_callback(conn_id, headers, path, query_string, path_params, peer, user):
            if converting is not None:
                path_params = _converted_ws_params(converting, path_params)
            ws = ZigWebSocket(
                conn_id, headers, path, query_string, path_params, peer, user
            )
            # Ownership of ws transfers to `with ws:` INSIDE _run_on_loop, but
            # that only runs once the coroutine is scheduled. If submit() raises
            # (pool saturated/shutting down), the coroutine is never awaited and
            # the native connection would leak — finalize it here. finalize() is
            # idempotent, so the handler's `with ws:` stays correct on success.
            coro = _run_on_loop(ws)
            try:
                pool.submit(coro, conn_id)
            except BaseException:
                coro.close()
                ws.finalize()
                raise

        return ws_callback

    @staticmethod
    def _attach_body_schema(method: str, pattern: str, model: type) -> None:
        """Give the native server the body shape this route's handler declares.

        ``model`` is the validation model the handler names as the type of its
        body parameter (``hyperdjango.body``) — the same declaration dispatch
        reads the body into and OpenAPI documents.

        What reaches the native side is a narrowed description of that model:
        only the checks Zig can make without ever disagreeing with the Python
        validator (see ``hyperdjango.native_schema``). A model that narrows down
        to nothing checkable is not attached at all, since a schema with no
        possible verdict is a per-request cost for no answer.
        """
        native = build_native_schema(model)
        if not native.checks_anything:
            return

        _server_set_route_schema(method, pattern, native.to_json())

    @staticmethod
    def _wrap_async_for_zig(handler):
        """Wrap async handler to be called synchronously from Zig.

        Reuses the per-worker-thread event loop and the _run_dispatch fast path
        instead of creating and closing a fresh loop on every request
        (new_event_loop + run_until_complete + close was ~29µs/request; the
        fast path is ~0.2µs when the handler completes without suspending).
        """

        def sync_wrapper(*args, **kwargs):
            loop = _get_thread_event_loop()
            return _run_dispatch(loop, handler(*args, **kwargs))

        # The handler's own name string, pinned: a registered handler lives for
        # the process, and its name may be an ordinary string (a view built
        # from a ``type()``-made class) that a wrapping decorator's coroutine
        # takes a reference on per request.
        sync_wrapper.__name__ = immortal(handler.__name__)
        sync_wrapper.__wrapped__ = handler
        return sync_wrapper

    @staticmethod
    def _wrap_handler_for_zig(
        handler,
        middleware_stack=None,
        exc_resolver=None,
        app=None,
        converting: Route | None = None,
        body: BodyParameter | None = None,
        query: QueryParameter | None = None,
    ):
        """Wrap handler for Zig enhanced dispatch.

        The Zig server calls enhanced handlers with **kwargs containing:
            method, path, body (bytes), query_string, headers (dict), path_params (dict)

        Path params arrive pre-typed from Zig (int, float, bool, str) — no Python-side
        conversion needed. Zig creates PyLong/PyFloat/PyBool/PyUnicode objects directly
        via the C API when param_types_json metadata is registered with the route.

        Middleware (SessionAuth, CORS, etc.) runs on each request before the handler.

        Our handlers expect (request, **path_params). This wrapper bridges that gap
        by constructing a Request from the Zig-provided kwargs.

        ``converting`` is the route when it declares an APPLICATION converter
        (an entry an application added to ``Route.CONVERTERS``). The native
        server judges and types built-in converters itself but can only hand an
        application converter's segment through as its decoded text; the
        innermost dispatch then runs the application's pattern and callable
        over it — the same ``AppPathConverter`` the Python router's resolve
        runs — so the handler gets the value it gets under ASGI. A refusal is
        the 404 ASGI answers for the same path (``HTTPException(404)`` through
        the same resolver, inside the middleware chain, as ``_dispatch``
        raises it). Routes without one get the plain dispatch: nothing is added
        to their path.

        ``body`` is the request body the handler declares by a typed parameter
        (``hyperdjango.body``). Such a route gets a dispatch that reads and
        validates the body before the handler runs, as ``_dispatch`` does under
        ASGI; every other route keeps the plain one, with nothing added.
        ``query`` is the query model it declares the same way, read by the same
        dispatch (query first, then body).
        """

        sig = inspect.signature(handler)
        params = list(sig.parameters.keys())
        has_request = len(params) > 0 and params[0] == "request"

        # Build the middleware-wrapped dispatch function once at registration time.
        # The inner async function dispatches to the route handler.
        async def _inner_dispatch(req):
            # Innermost exception-to-Response boundary: normalize any exception
            # raised by the user handler into a Response *before* the middleware
            # chain unwinds. This is what lets response-decorating middleware
            # (SecurityHeaders, CORS, RateLimit headers, SessionAuth cookie
            # re-save, Version, telemetry finalize) run on 4xx/5xx responses too:
            # a raised HTTPException/Exception is normalized before they unwind.
            try:
                call_kwargs = dict(req.path_params)
                # Auto-inject registered services by type annotation — identical
                # policy to the ASGI path (_dispatch) via the shared routine, so
                # a handler like `async def h(request, db: Database)` resolves
                # `db` on the native path exactly as under ASGI.
                if app is not None:
                    app._inject_services(handler, call_kwargs)
                if has_request:
                    result = handler(req, **call_kwargs)
                else:
                    result = handler(**call_kwargs)
                # Await coroutines (async handlers wrapped by _wrap_async_for_zig
                # are already sync, but decorators like @require_auth are async)
                if asyncio.iscoroutine(result):
                    result = await result
            # blind-except: request error boundary on the native path — any handler exception is normalized into a Response via the resolver, matching the ASGI path
            except Exception as exc:
                # Route through the app's resolver so custom
                # @app.exception_handler handlers fire on the Zig path exactly
                # as they do on the ASGI path (single policy). Falls back to the
                # module normalizer for internal routes wired without a resolver.
                if exc_resolver is not None:
                    response = await exc_resolver(req, exc)
                else:
                    response = _zig_exception_to_response(exc)
                if req._chain_response is not None:
                    stash_received(req)
                req._chain_response = response
                return response
            # ONE shared return-type contract with the ASGI path (coerce_response):
            # str→text/plain, dict/list→JSON 200, (body,status[,headers])→coerced,
            # any other scalar→JSON 200 — identical to ASGI, no divergence.
            # Recorded as the response the innermost middleware link receives,
            # as _guarded_dispatch does on the ASGI path.
            response = coerce_response(result)
            if req._chain_response is not None:
                stash_received(req)
            req._chain_response = response
            return response

        _handler_dispatch = _inner_dispatch
        if body is not None or query is not None:
            # A guarded handler's guard chain runs before the query and body
            # are read, as on the ASGI path: who may send the request is
            # decided before what it says. The guard is then not run a second
            # time — the protected function is called directly.
            guarded = handler if isinstance(handler, AdmittingHandler) else None
            body_handler = handler if guarded is None else guarded.func

            async def _body_dispatch(req):
                # The same boundary as _inner_dispatch, with the declared query
                # and body read into the handler's arguments first.
                try:
                    if guarded is not None:
                        refused = await guarded.admit(req)
                        if refused is not None:
                            response = coerce_response(refused)
                            if req._chain_response is not None:
                                stash_received(req)
                            req._chain_response = response
                            return response
                    call_kwargs = dict(req.path_params)
                    if query is not None:
                        call_kwargs[query.name] = read_query_parameter(req, query)
                    if body is not None:
                        call_kwargs[body.name] = await read_body_parameter(req, body)
                    if app is not None:
                        app._inject_services(body_handler, call_kwargs)
                    if has_request:
                        result = body_handler(req, **call_kwargs)
                    else:
                        result = body_handler(**call_kwargs)
                    if asyncio.iscoroutine(result):
                        result = await result
                # blind-except: the same request error boundary as _inner_dispatch — a refused body or a handler exception is normalized into a Response through the app's resolver, matching the ASGI path
                except Exception as exc:
                    if exc_resolver is not None:
                        response = await exc_resolver(req, exc)
                    else:
                        response = _zig_exception_to_response(exc)
                    if req._chain_response is not None:
                        stash_received(req)
                    req._chain_response = response
                    return response
                response = coerce_response(result)
                if req._chain_response is not None:
                    stash_received(req)
                req._chain_response = response
                return response

            _handler_dispatch = _body_dispatch

        _innermost = _handler_dispatch
        if converting is not None:
            convert = converting.apply_app_converters

            async def _converting_dispatch(req):
                try:
                    converted = convert(req.path_params)
                    if converted is None:
                        raise HTTPException(404, "Not Found")
                # blind-except: the same request error boundary as _inner_dispatch — a converter that raises (or refuses, as a 404) is normalized into a Response through the app's resolver, matching the ASGI path where the router's resolve raises inside _guarded_dispatch
                except Exception as exc:
                    if exc_resolver is not None:
                        response = await exc_resolver(req, exc)
                    else:
                        response = _zig_exception_to_response(exc)
                    if req._chain_response is not None:
                        stash_received(req)
                    req._chain_response = response
                    return response
                req.path_params = converted
                return await _handler_dispatch(req)

            _innermost = _converting_dispatch

        # Wrap with middleware stack if available
        if middleware_stack is not None and middleware_stack._middleware:
            # Every innermost dispatch above records its response as the one
            # the innermost link receives (req._chain_response), so a
            # middleware that drops a streaming response releases it.
            _dispatch_chain = middleware_stack.wrap(_innermost, handler_records=True)
        else:
            _dispatch_chain = _innermost

        def wrapper(
            method="GET",
            path="/",
            body=b"",
            query_string="",
            headers=None,
            path_params=None,
            multipart_parts=None,
            stream_content_length=None,
            peer=None,
            headers_lowercased=False,
        ):
            # POSITIONAL signature (round-9 Part 5): the native Zig server calls
            # this via PyObject_Vectorcall with a fixed positional arg vector —
            # no per-request kwargs dict on either side. Every parameter keeps a
            # default so the historical keyword-subset callers (the native-path
            # parity/dispatch unit tests that invoke this wrapper directly) still
            # work unchanged.
            #
            # Headers: the native server pre-lowercases header names (ASCII byte
            # op in the request arena) and passes headers_lowercased=True, so we
            # ADOPT the dict directly (Part 6) — skipping the per-key k.lower()
            # that CaseInsensitiveDict.__init__ runs. Any non-native caller omits
            # the flag (defaults False), so its keys are lowered normally and
            # mixed-case lookups keep working.
            if headers is None:
                req_headers = {}
            elif headers_lowercased:
                req_headers = CaseInsensitiveDict._adopt_lowercased(headers)
            else:
                req_headers = headers

            # A minimal scope (peer address when the Zig side threads it via the
            # _peer hook) makes peer_ip / client_ip / is_secure resolve through
            # the SAME Request code as ASGI instead of collapsing every client to
            # 127.0.0.1. Inlined _build_native_scope (identical policy).
            scope = {"client": (peer[0], int(peer[1]))} if peer is not None else None
            req = Request(
                method=method,
                path=path,
                headers=req_headers,
                query_string=query_string,
                body=body,
                path_params=path_params if path_params is not None else {},
                scope=scope,
            )

            # Parity with the ASGI path (handle() sets request.app before the
            # chain): the native path must also expose the owning HyperApp so
            # handlers/helpers that reach through request.app (e.g.
            # shortcuts.render → request.app.render(...)) work in production.
            req.app = app

            # Inject pre-parsed multipart — skips FFI round-trip in files()/form()
            if multipart_parts is not None:
                req._multipart_parts = multipart_parts

            # Streaming body: large uploads pulled from socket on demand
            if stream_content_length is not None:
                req._stream_content_length = int(stream_content_length)

            try:
                # Run through middleware → handler chain.
                # Thread-local event loop: created once per Zig worker thread,
                # reused for every request. 24 threads = 24 loops, never destroyed.
                loop = _get_thread_event_loop()
                # Fast-path dispatch: skips the event-loop round-trip when the
                # handler completes without suspending on real I/O (see
                # _run_dispatch). _finalize_native wraps the chain to add the
                # shared request-id observability.
                result = _run_dispatch(
                    loop, _finalize_native(req, _dispatch_chain(req))
                )

                # Enhanced-response contract to Zig:
                #   non-streaming → (status, content_type, body:bytes, extra_headers)
                #   streaming     → (status, content_type, b"", extra_headers, pull)
                # A streaming Response is driven ONE CHUNK AT A TIME by the Zig
                # chunked-send loop (Transfer-Encoding: chunked); pull() is bound
                # to THIS worker's event loop so the iterator advances on the same
                # loop/thread the handler ran on.
                if (
                    isinstance(result, Response)
                    and result._streaming
                    and result._stream_iter is not None
                ):
                    return _response_to_zig_stream_tuple(result, loop)
                return _response_to_zig_tuple(result)
            # blind-except: native-path safety net — a middleware/finalize exception is normalized into a Response via the resolver rather than leaked back to Zig
            except Exception as exc:
                # Safety net: _inner_dispatch normally converts exceptions to a
                # Response before unwinding, so reaching here means a middleware
                # (or _finalize_native) itself raised. Route through the app's
                # resolver — so custom @app.exception_handler + the debug page
                # fire on the native path exactly as on ASGI (parity with
                # _resolve_exception), not the bare exception_to_response mapper.
                loop = _get_thread_event_loop()
                # A stream the chain delivered but that never reached the chunk
                # loop (building its tuple raised) is dropped for the error
                # response: release it. A middleware that raised already
                # released what it received and cleared the record.
                dropped = req._chain_response
                if dropped is not None:
                    req._chain_response = None
                    _run_dispatch(loop, release_dropped_response(dropped, None))
                # Re-establish the request-id log context around the safety-net
                # resolution: _finalize_native already reset its token before this
                # exception unwound to here, so WITHOUT this the unhandled-500 log
                # line (emitted inside _resolve_exception → exception_to_response
                # → _logger.exception) would carry NO request_id — the hardest
                # native 500 to correlate. Mirror the ASGI path, which keeps its
                # safety net inside the same request-id context scope.
                ctx_token = None
                if req.request_id:
                    ctx_token = log_context.set(_request_log_context(req.request_id))
                try:
                    if app is not None:
                        resolved = _run_dispatch(loop, app._resolve_exception(req, exc))
                    else:
                        resolved = exception_to_response(exc)
                # blind-except: last-resort fallback — the exception resolver itself failed; emit a unified error response, never leak a raw exception back to Zig
                except Exception:
                    # Last resort: the resolver itself failed — never leak a raw
                    # exception back to Zig; emit the unified {"detail","status"}.
                    resolved = exception_to_response(exc)
                finally:
                    if ctx_token is not None:
                        log_context.reset(ctx_token)
                # Echo the correlation id on the safety-net response too (parity
                # with the success path + the ASGI 500 path).
                if isinstance(resolved, Response) and req.request_id:
                    resolved.headers.setdefault("x-request-id", req.request_id)
                return _response_to_zig_tuple(resolved)

        # Pinned for the reason ``_wrap_async_for_zig`` pins it.
        wrapper.__name__ = immortal(handler.__name__)
        wrapper.__wrapped__ = handler
        return wrapper


# Public re-export: HTTPException and exception_to_response are part of the
# hyperdjango.app surface; hyperdjango.exceptions is their canonical home.
from hyperdjango.exceptions import (  # noqa: F811,E402
    HTTPException,
    _resolve_status,  # the registry/protocol lookup behind exception_to_response
    exception_to_response,
)
