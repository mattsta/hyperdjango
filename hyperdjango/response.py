"""
HTTP Response object with ergonomic static constructors.

No Django dependency. Supports JSON, HTML, text, redirect, streaming,
and file responses.
"""

import asyncio
import collections.abc
import http
import mimetypes
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from hyperdjango.cachecontrol import not_modified
from hyperdjango.conf import get_setting
from hyperdjango.immortal import object_setattr, pin_class, pin_constants
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import md5_hex
from hyperdjango.ratelimit_client import RATELIMIT_FIELDS, fold_ratelimit_spellings
from hyperdjango.shutdown import SERVER_SHUTDOWN, SHUTDOWN_REASON
from hyperdjango.tenantref import TenantRef, get_tenant, tenant_context
from hyperdjango.types import JSONValue

# Files at or below this size are read fully into memory (the fast buffered
# path); larger files are streamed from disk in bounded chunks so serving a big
# download never pins the whole file in RAM. See ``Response.file``.
_FILE_STREAM_THRESHOLD = 8 * 1024 * 1024  # 8 MiB
_FILE_CHUNK = 64 * 1024


# C0 controls + DEL, minus CR/LF which get truncation (not stripping) below.
_HEADER_CTL_TABLE = {c: None for c in range(0x20) if c not in (0x0D, 0x0A)}
_HEADER_CTL_TABLE[0x7F] = None


def _sanitize_header(value: str) -> str:
    """Neutralize header-injection vectors in a caller-supplied value.

    CR/LF TRUNCATES: everything after a header-split attempt is attacker
    payload, not part of the value — stripping used to concatenate
    "v1\\r\\nX-Injected: x" into the single token "v1X-Injected: x", which
    then reflected attacker text into error details. Remaining C0 controls
    and DEL are stripped so values landing in logs or echoed headers can't
    carry NUL/TAB smuggling. Printable values return unchanged (fast path).
    """
    if value.isprintable():
        return value
    r = value.find("\r")
    n = value.find("\n")
    cut = min(x for x in (r, n) if x != -1) if (r != -1 or n != -1) else -1
    if cut != -1:
        value = value[:cut]
    return value.translate(_HEADER_CTL_TABLE)


def _merge_vary_values(values: list[str]) -> str:
    """One ``Vary`` value from several: each field named once, first spelling kept."""
    tokens: list[str] = []
    seen: set[str] = set()
    for value in values:
        for token in value.split(","):
            token = token.strip()
            key = token.lower()
            if token and key not in seen:
                seen.add(key)
                tokens.append(token)
    return ", ".join(tokens)


def fold_header_spellings(headers: dict[str, str]) -> dict[str, str]:
    """``headers`` with one entry per field, under its lower-case wire name.

    HTTP field names are case-insensitive (RFC 9110 section 5.1), but
    ``Response.headers`` is a plain dict — a header write stays one C-level
    store — so a handler's ``RateLimit`` and a limiter's ``ratelimit``, or a
    handler's ``Vary`` and a middleware's ``vary``, are two entries naming one
    field. Emitted as they stand they are two field lines, and the platform's
    own writers, which read the lower-case name, never saw the other. The two
    serializers call this, and only for a response that carries a name not
    already in its wire spelling, so a response written in lower case pays
    nothing.

    Where one field was written under several spellings the values are
    combined into one, never two lines:

    * ``vary`` — the union of the fields named, each once;
    * the rate-limit fields — merged as a limiter merges into a response that
      already names a limit (:func:`fold_ratelimit_spellings`): each policy
      once with the least remaining, the legacy fields recomputed;
    * ``content-type`` — the lower-case spelling, the one the constructor
      writes and the native tuple reads, so both serializers frame the body
      with the same type (a Content-Type passed to the constructor in
      ``headers=`` under any spelling is already under that key, so this
      picks between spellings written after construction);
    * any other field — the distinct values joined with ``", "`` in the order
      they were written, which is the combination RFC 9110 section 5.3 defines
      for several lines of one field; a value written twice is said once.
    """
    spellings: dict[str, list[str]] = {}
    for name, value in headers.items():
        wire = name if name.islower() else name.lower()
        values = spellings.get(wire)
        if values is None:
            spellings[wire] = [value]
        else:
            values.append(value)
    folded: dict[str, str] = {}
    ratelimit_collided = False
    for wire, values in spellings.items():
        if len(values) == 1:
            folded[wire] = values[0]
        elif wire == "vary":
            folded[wire] = _merge_vary_values(values)
        elif wire == "content-type":
            folded[wire] = headers.get(wire, values[0])
        else:
            # The same value written twice (a handler's ``X-Content-Type-Options:
            # nosniff`` and a security middleware's) is said once: a repeat
            # adds nothing to a list and would malform a single-valued field.
            folded[wire] = ", ".join(dict.fromkeys(values))
            if wire in RATELIMIT_FIELDS:
                ratelimit_collided = True
    if ratelimit_collided:
        fold_ratelimit_spellings(
            folded,
            {name: spellings[name] for name in RATELIMIT_FIELDS if name in spellings},
        )
    return folded


# Cookies are assembled as "k=v; Path=..; Domain=.." strings, so a component
# carrying ';' would inject additional cookie ATTRIBUTES (Domain=evil.com,
# dropping Secure, …) and a CR/LF would split into new response headers. Strip
# all three from EVERY caller-supplied component (name, value, path, domain).
_COOKIE_UNSAFE = ("\r", "\n", ";")

# SameSite is a fixed enum; anything else is treated as the safe default so a
# forged value can't smuggle attributes through the SameSite= slot.
_COOKIE_SAMESITE = frozendict({"strict": "Strict", "lax": "Lax", "none": "None"})

# Cookie VALUES are percent-encoded on write so they round-trip through the
# read path (native parse_cookies percent-DECODES %XX). The safe set is the
# RFC 6265 cookie-octet punctuation MINUS '%' — '%' must itself be encoded
# (→ %25) so a literal '%XX' in a value isn't mis-decoded on read. Space,
# '"', ',', ';', '\\' and control chars are NOT safe → they get %-encoded,
# which also neutralizes attribute/header injection. Alphanumerics and this
# punctuation pass through unchanged, so base62 signed tokens are untouched.
_COOKIE_VALUE_SAFE = "!#$&'()*+/:<=>?@[]^`{|}~"


def _sanitize_cookie_component(value: str) -> str:
    """Strip CR/LF and ';' from a Set-Cookie component (name/path/domain)."""
    for ch in _COOKIE_UNSAFE:
        value = value.replace(ch, "")
    return value


def _encode_cookie_value(value: str) -> str:
    """Percent-encode a cookie value so it round-trips through the percent-
    decoding read path (request.cookies). Symmetric inverse of the native
    parse_cookies decoder."""
    return quote(value, safe=_COOKIE_VALUE_SAFE)


def _sse_field(value) -> str:
    """Strip CR/LF from an SSE field value (event/id/retry) — a newline would
    inject a spurious SSE field or a fake event. Same CRLF policy as headers."""
    return _sanitize_header(str(value))


def _encode_location(url: str) -> str:
    """IRI→URI encode a redirect ``Location`` so it is always Latin-1-encodable.

    HTTP header values are Latin-1 on the wire (the ASGI ``send`` path encodes
    them as ``latin-1``, and the native serializer likewise). A raw Location
    carrying non-ASCII characters — a non-ASCII path or query such as
    ``/café/naïve?q=résumé#ünicode`` — raises ``UnicodeEncodeError`` at
    serialize time, turning a redirect into a 500.

    Per RFC 3987 we map the IRI to a URI by percent-encoding the UTF-8 bytes of
    every non-ASCII character while PRESERVING URL structure:

      * ``%`` is in the safe set, so input that is ALREADY percent-encoded is
        not double-encoded (``%C3%A9`` stays ``%C3%A9``);
      * the reserved / sub-delimiter / structural characters
        (``/ ? # [ ] = : ; $ & ( ) + , ! * @ ' ~``) are left intact, so the
        path / query / fragment boundaries and separators survive.

    ASCII URLs whose characters are all safe or unreserved pass through
    unchanged (the standard IRI→URI safe set per RFC 3987).
    """
    return quote(url, safe="/#%[]=:;$&()+,!?*@'~")


# Non-``text/`` content types that are still text/markup on the wire and so
# need an explicit ``; charset=utf-8``. ``text/*`` is handled by prefix in
# ``_with_charset``. Mirrors the text members of
# ``staticfiles._COMPRESSIBLE_TYPES`` for cross-path consistency.
_TEXT_CONTENT_TYPES = frozenset(
    {
        "application/javascript",
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/manifest+json",
        "image/svg+xml",
    }
)


def _with_charset(content_type: str) -> str:
    """Append ``; charset=utf-8`` to a text-based content type lacking a charset.

    Text/markup types — ``text/*`` and the known non-``text/`` text families
    like ``application/javascript`` and ``image/svg+xml`` (XML) — are UTF-8 on
    the wire, so a bare guessed type such as ``text/css`` must carry a charset
    or clients may misdecode it. Binary types (images, video,
    ``application/octet-stream``) are returned unchanged, and a type that
    already declares a charset is left as-is.
    """
    if "charset=" in content_type.lower():
        return content_type
    base = content_type.split(";", 1)[0].strip().lower()
    if base.startswith("text/") or base in _TEXT_CONTENT_TYPES:
        return f"{content_type}; charset=utf-8"
    return content_type


def rendered_content_type(content_type: str) -> str:
    """The content type of a rendered template body, which is UTF-8 on the wire.

    A rendered template is text and the renderer encodes it as UTF-8, so the
    header must say UTF-8 or say nothing a client could misread: a text type
    without a charset gains ``; charset=utf-8`` (``text/plain`` →
    ``text/plain; charset=utf-8``), a type that already declares UTF-8 (either
    spelling, any case, quoted or not) is kept as written, and a type naming
    any other charset is refused by name — the body would be UTF-8 bytes under
    a header claiming otherwise. An empty media type is refused too.
    """
    if not content_type.split(";", 1)[0].strip():
        raise ValueError("render content_type is empty; name a media type")
    for param in content_type.split(";")[1:]:
        name, sep, value = param.partition("=")
        if sep and name.strip().lower() == "charset":
            charset = value.strip().strip('"').lower()
            if charset not in ("utf-8", "utf8"):
                raise ValueError(
                    f"render content_type {content_type!r} declares charset "
                    f"{charset!r}; rendered templates are encoded as UTF-8"
                )
    return _with_charset(content_type)


def guess_content_type(path: str) -> str:
    """The ``Content-Type`` a static asset is served as — on EVERY path.

    The platform serves a file from two places: :meth:`Response.file` and
    ``StaticFilesMiddleware`` (which is also what ``HyperApp(static=…)``
    serves through). They used to guess the type differently, one dropping the
    ``; charset=utf-8`` the other adds — so a CSS or JS file with non-ASCII
    content was decoded with the user agent's fallback encoding (or the
    referring document's) depending only on which of them answered.
    Guessing and charset belong together, in one function both call.
    """
    return _with_charset(mimetypes.guess_type(path)[0] or "application/octet-stream")


#: The field a 401 MUST carry (RFC 9110 §15.5.2: "The server generating a 401
#: response MUST send a WWW-Authenticate header field containing at least one
#: challenge"). One spelling, so the fill below and every producer agree.
AUTH_CHALLENGE_HEADER = "WWW-Authenticate"


def auth_challenge(scheme: str, realm: str = "api", error: str = "") -> str:
    """One RFC 9110 §11.6.1 challenge, for the ``WWW-Authenticate`` field.

    ``scheme`` is the auth-scheme a client should present its credential under
    — ``Token`` for ``Authorization: Token …``, ``Bearer``, or the framework's
    own ``Session``/``ApiKey`` for the cookie and header schemes, which have no
    registered HTTP auth-scheme name but still have to name themselves: the
    requirement is a challenge, and an unregistered scheme token is one. Only
    ``Basic``/``Digest`` make a browser prompt, so naming these costs no dialog.

    ``error`` carries the RFC 6750 ``error`` parameter when the credential was
    seen and rejected, which is what lets an intermediary tell "no credential"
    from "bad credential".
    """
    # A scheme is a token; anything else would either split the field or quote
    # wrongly. These are our own constants, so a stray character is corrected
    # here rather than negotiated at every producer.
    safe_scheme = (
        "".join(c for c in scheme if c.isalnum() or c in "-._~+/") or "Session"
    )
    safe_realm = realm.replace("\\", "").replace('"', "")
    challenge = f'{safe_scheme} realm="{safe_realm}"'
    if error:
        safe_error = error.replace("\\", "").replace('"', "")
        challenge = f'{challenge}, error="{safe_error}"'
    return challenge


#: The challenge a 401 carries when its producer did not name a scheme. The
#: framework's built-in credential is the session cookie, so that is what a
#: generic refusal asks for.
DEFAULT_AUTH_CHALLENGE = auth_challenge("Session")


def fill_auth_challenge(status: int, headers: dict[str, str]) -> None:
    """Give a 401 a challenge when its producer did not name one.

    The single place the RFC 9110 §15.5.2 MUST is enforced, called by the two
    ways an error response is built — :meth:`Response.error` and
    ``exception_to_response`` — so a 401 raised by a guard, a decorator, or any
    code that never heard of authentication schemes still arrives answerable.
    A producer that DID name its scheme wins: the fill only adds.
    """
    if status != 401:
        return
    for name in headers:
        if name.lower() == "www-authenticate":
            return
    headers[AUTH_CHALLENGE_HEADER] = DEFAULT_AUTH_CHALLENGE


#: Canonical order for :func:`allow_header` — safe methods first, then the
#: writes, then the metadata methods, which is the order a reader scans for.
_ALLOW_ORDER: tuple[str, ...] = (
    "GET",
    "HEAD",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "OPTIONS",
    "TRACE",
)


def allow_header(methods: collections.abc.Iterable[str]) -> str:
    """The ``Allow`` field value for ``methods`` (RFC 9110 §10.2.1, §15.5.6).

    A 405 MUST carry ``Allow``, and every producer of one builds the value
    here: upper-cased, de-duplicated, in one canonical order, so two paths
    refusing the same method answer identically. ``HEAD`` is listed wherever
    ``GET`` is, because a handler that answers GET answers HEAD and a client
    reading ``Allow`` to decide what to send next may only want the headers.
    """
    upper = {m.upper() for m in methods}
    if "GET" in upper:
        upper.add("HEAD")
    ordered = [m for m in _ALLOW_ORDER if m in upper]
    return ", ".join(ordered + sorted(upper.difference(_ALLOW_ORDER)))


def content_disposition_attachment(filename: str) -> str:
    """Build a safe ``Content-Disposition: attachment`` value for ``filename``.

    A raw ``filename="..."`` breaks when the name contains a ``"`` (quote-escape)
    and raises ``UnicodeEncodeError`` on the ASGI ``latin-1`` header encode for a
    non-latin-1 name. We escape quotes/backslashes for the plain ``filename=``
    ASCII fallback and always add an RFC 5987 ``filename*=UTF-8''...`` parameter
    (percent-encoded) so modern clients recover the exact UTF-8 name.
    """
    return _content_disposition("attachment", filename)


def content_disposition_inline(filename: str) -> str:
    """Build a safe ``Content-Disposition: inline`` value for ``filename``.

    The same escaping as :func:`content_disposition_attachment`, for a response
    a browser may display in place (an uploaded image an upload policy marks
    inline-safe) while still carrying the name a "save as" should use.
    """
    return _content_disposition("inline", filename)


def _content_disposition(kind: str, filename: str) -> str:
    escaped = filename.replace("\\", "\\\\").replace('"', '\\"')
    # ASCII/latin-1 fallback for the plain filename= parameter (header values are
    # latin-1 on the ASGI path); non-latin-1 codepoints are dropped here and
    # carried losslessly by filename* below.
    ascii_fallback = escaped.encode("latin-1", "ignore").decode("latin-1")
    quoted = quote(filename, safe="")
    return f"{kind}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted}"


# Sentinel: a syntactically-valid Range that cannot be satisfied → 416.
_RANGE_UNSATISFIABLE = object()


def _parse_byte_range(range_header: str | None, size: int):
    """Parse a single RFC 7233 ``Range: bytes=...`` header against ``size``.

    Returns an inclusive ``(start, end)`` tuple for a satisfiable range,
    ``_RANGE_UNSATISFIABLE`` for a well-formed but out-of-bounds range (→ 416),
    or ``None`` to ignore the Range and serve the full body (→ 200): no header,
    an unsupported unit, MULTIPLE ranges (multipart/byteranges is intentionally
    not supported — a single range covers media seeking + resumable downloads),
    or malformed syntax. Only ``bytes`` is a valid unit per the RFC.
    """
    if not range_header:
        return None
    spec = range_header.strip()
    if not spec.lower().startswith("bytes="):
        return None
    spec = spec[6:].strip()
    if "," in spec or "-" not in spec:  # multi-range or malformed → ignore
        return None
    start_s, _, end_s = spec.partition("-")
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if start_s == "":
            # Suffix range: last N bytes ("bytes=-500").
            if end_s == "":
                return None
            n = int(end_s)
            if n <= 0:
                return _RANGE_UNSATISFIABLE
            if size <= 0:
                return _RANGE_UNSATISFIABLE
            return (max(0, size - n), size - 1)
        start = int(start_s)
        end = int(end_s) if end_s != "" else size - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= size:
        return _RANGE_UNSATISFIABLE
    return (start, min(end, size - 1))


async def aclose_stream[T](iterator: AsyncIterator[T]) -> None:
    """Close a wrapped stream iterator now, when it can be closed: the
    release every body wrapper runs from its ``aclose()``."""
    # dynamic-attr: aclose is an optional async-generator capability on the AsyncIterator protocol, not guaranteed on every stream iterator
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()


@dataclass(slots=True, eq=False)
class _TenantBoundStream:
    """Advance a streamed body inside the tenant that created the response.

    Both consumers of a streaming body advance the iterator ONE step at a
    time — ``Response.send`` on the ASGI path and the native chunked ``pull``
    (``app._make_native_stream_pull``) on the Zig path — and an async
    generator runs in the context of whoever resumes it. Restoring the tenant
    around each advance therefore puts the generator's own frame back under
    the tenant context for both paths, at the single seam where streaming
    bodies are created.

    A class, never an async generator: the wrapper is what a consumer closes
    (the client went away, or the stream was never started), and an async
    generator closed before its first step runs none of its code — its
    ``finally`` could not release the wrapped iterator. :meth:`aclose`
    releases it whether the stream ran or not (idempotent).
    """

    iterator: AsyncIterator[bytes | str]
    tenant: TenantRef
    closed: bool = False

    def __aiter__(self) -> _TenantBoundStream:
        return self

    async def __anext__(self) -> bytes | str:
        if self.closed:
            raise StopAsyncIteration
        tenant = self.tenant
        with tenant_context(
            tenant.tenant_id, tenant.hierarchy, tenant.kind, tenant.slug
        ):
            return await self.iterator.__anext__()

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        tenant = self.tenant
        # The wrapped iterator's own teardown runs under its tenant too.
        with tenant_context(
            tenant.tenant_id, tenant.hierarchy, tenant.kind, tenant.slug
        ):
            await aclose_stream(self.iterator)


def _bind_stream_tenant(
    iterator: AsyncIterator[bytes | str],
) -> AsyncIterator[bytes | str]:
    """Wrap a streaming body in its tenant context, when one is active.

    Returns the iterator UNCHANGED when the request carries no tenant — the
    common case, and the one that must stay free of any per-chunk cost.
    """
    tenant = get_tenant()
    if tenant is None:
        return iterator
    return _TenantBoundStream(iterator, tenant)


def _sse_frame(event: JSONValue) -> str:
    """One server-sent event as its wire frame: a mapping's ``event`` /
    ``id`` / ``retry`` fields (CR/LF stripped from their values — a newline
    would inject a spurious field or a fake event) and its ``data`` split
    into ``data:`` lines; anything else one ``data:`` line.

    ``data`` that is text is sent as it is; any other value (a document, a
    list, a number) is sent as its JSON, by the one codec — never as
    ``str()``, which writes a mapping as its Python repr, a spelling no
    client can read back."""
    if isinstance(event, dict):
        parts = []
        if "event" in event:
            parts.append(f"event: {_sse_field(event['event'])}")
        if "id" in event:
            parts.append(f"id: {_sse_field(event['id'])}")
        if "retry" in event:
            parts.append(f"retry: {_sse_field(event['retry'])}")
        raw = event.get("data", "")
        data = raw if isinstance(raw, str) else fast_json_dumps(raw).decode()
        for line in data.split("\n"):
            parts.append(f"data: {line}")
        parts.append("")
        return "\n".join(parts) + "\n"
    return f"data: {event}\n\n"


#: What an idle server-sent events stream writes: a comment line, which every
#: client ignores (the SSE grammar's ``:`` line).
SSE_HEARTBEAT_FRAME = ": heartbeat\n\n"


def sse_shutdown_frame() -> str:
    """The last frame of a stream the server's shutdown ended: an ``ended``
    event, data ``{"reason": "shutdown"}``, with the ``retry`` hint
    ``SSE_SHUTDOWN_RETRY_MS`` the browser waits before it reconnects."""
    return _sse_frame(
        {
            "event": "ended",
            "retry": get_setting("SSE_SHUTDOWN_RETRY_MS"),
            "data": {"reason": SHUTDOWN_REASON},
        }
    )


@dataclass(slots=True, eq=False)
class _SseStream:
    """A server-sent events body: the caller's events, framed one per step.

    A class, never an async generator, for the reason
    :class:`_TenantBoundStream` is: closing it (the client went away, a
    consumer aborted, or the server never started the stream) closes the
    caller's iterator too — an ``async for`` does not close what it iterates,
    and a generator closed before its first step would close nothing — so
    the caller's release (an upstream connection, a record that the client
    left) runs now, never waiting for the collector, which cannot run it.

    Idle, it writes :data:`SSE_HEARTBEAT_FRAME` every ``heartbeat_seconds``
    (``SSE_HEARTBEAT_SECONDS``). A client that went away is found only by a
    write that fails — the native chunk loop then closes this stream and its
    worker thread is free — so a stream with nothing to send, a dashboard of
    a quiet organization, would otherwise hold its thread until its next
    event: never, and a server whose clients closed enough idle tabs has no
    thread left. The wait for the next event is a task kept across steps: a
    heartbeat step does not cancel it, so no event is lost to a heartbeat;
    closing the stream cancels it.

    It also waits for the server's shutdown (:data:`SERVER_SHUTDOWN`): once
    the shutdown begins, its next frame is :func:`sse_shutdown_frame` and the
    step after that closes it — the caller's iterator with it — and ends the
    body, so the native drain does not wait for a stream that would never
    finish by itself. An event the caller's iterator produced in the same
    instant is not sent: the browser reconnects and reads the state afresh.
    """

    events: AsyncIterator[JSONValue]
    heartbeat_seconds: float
    closed: bool = False
    _next: asyncio.Future[JSONValue] | None = None
    _shutdown: asyncio.Future[None] | None = None
    _ended: bool = False

    def __aiter__(self) -> _SseStream:
        return self

    async def __anext__(self) -> str:
        if self._ended:
            await self.aclose()
        if self.closed:
            raise StopAsyncIteration
        shutdown = self._shutdown
        if shutdown is None:
            shutdown = self._shutdown = SERVER_SHUTDOWN.waiter()
        if self._next is None:
            self._next = asyncio.ensure_future(self.events.__anext__())
        done, _ = await asyncio.wait(
            (self._next, shutdown),
            timeout=self.heartbeat_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if shutdown.done():
            self._ended = True
            return sse_shutdown_frame()
        if not done:
            return SSE_HEARTBEAT_FRAME
        step, self._next = self._next, None
        try:
            return _sse_frame(step.result())
        except BaseException:
            # The caller's iterator ended or failed: this stream will not be
            # stepped again, and a consumer that is not the native chunk loop
            # may never close it, so the shutdown stops tracking it now.
            self._forget_shutdown()
            raise

    def _forget_shutdown(self) -> None:
        shutdown, self._shutdown = self._shutdown, None
        if shutdown is not None:
            SERVER_SHUTDOWN.forget(shutdown)

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._forget_shutdown()
        pending, self._next = self._next, None
        if pending is not None:
            if not pending.done():
                pending.cancel()
                await asyncio.wait((pending,))
            # The abandoned wait's own outcome is not this close's to report
            # (what the caller's iterator raises on release is, below); read
            # so the event loop does not report it as never retrieved.
            if not pending.cancelled():
                pending.exception()
        await aclose_stream(self.events)


@dataclass(slots=True, eq=False)
class MappedStream[T]:
    """A streamed body that is ``transform(item)`` for each item of ``source``.

    The one shape for a body built from another iterator — rows rendered as
    NDJSON lines, events as frames, chunks re-encoded — in place of an
    ``async def`` generator that does ``async for item in source: yield ...``.
    Such a generator leaks what it wraps: closed before its first step it
    runs none of its code, and an ``async for`` never closes its source, so
    closing it (the client went away, the native chunk loop's ``close()``, the
    middleware chain releasing a response it dropped) never reaches the
    source's release (an upstream connection, a database cursor, a file).
    :meth:`aclose` closes ``source`` whether or not a step ran, exactly once::

        return Response.stream(MappedStream(rows, render_line))

    ``source`` is owned from here on: an exhausted source is left as it is,
    anything else is closed with the stream.
    """

    source: AsyncIterator[T]
    transform: Callable[[T], bytes | str]
    closed: bool = False

    def __aiter__(self) -> MappedStream[T]:
        return self

    async def __anext__(self) -> bytes | str:
        if self.closed:
            raise StopAsyncIteration
        return self.transform(await self.source.__anext__())

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        await aclose_stream(self.source)


pin_class(MappedStream)


@dataclass(frozen=True, slots=True, init=False)
class CookiePolicy:
    """The complete attribute set of one cookie — the single authority the
    write and the clear both read.

    RFC 6265 §4.1.2 identifies a stored cookie by (name, Domain, Path), and a
    user agent replaces a stored cookie only when all three match. A clearing
    Set-Cookie written with a different Domain or Path therefore removes
    nothing: it stores a SECOND, empty cookie beside the original and the
    browser keeps presenting both. Secure matters too — under Strict Secure
    Cookies a non-Secure write over a plain-HTTP hop cannot overwrite a Secure
    cookie at all.

    Holding the attributes in one frozen value that both ``apply`` and
    ``clear`` consume makes that divergence unrepresentable: there is no way to
    write a cookie at one scope and expire it at another.
    """

    name: str
    max_age: int | None = None
    path: str = "/"
    domain: str | None = None
    httponly: bool = True
    secure: bool = False
    samesite: str = "Lax"

    def __init__(
        self,
        name: str,
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        httponly: bool = True,
        secure: bool = False,
        samesite: str = "Lax",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults. Frozen — which is the whole
        point of this class — so the fields are written through the pinned
        ``object.__setattr__`` rather than through the closure cell the
        generated constructor reads once per field. A policy is built per
        session write, which is once per authenticated request that touches one.
        """
        object_setattr(self, "name", name)
        object_setattr(self, "max_age", max_age)
        object_setattr(self, "path", path)
        object_setattr(self, "domain", domain)
        object_setattr(self, "httponly", httponly)
        object_setattr(self, "secure", secure)
        object_setattr(self, "samesite", samesite)

    def apply(self, response: Response, value: str) -> Response:
        """Write the cookie with this policy's attributes."""
        return response.set_cookie(
            self.name,
            value,
            max_age=self.max_age,
            path=self.path,
            domain=self.domain,
            httponly=self.httponly,
            secure=self.secure,
            samesite=self.samesite,
        )

    def clear(self, response: Response) -> Response:
        """Expire the cookie at exactly the scope ``apply`` wrote it to.

        Every attribute but the lifetime is the one the write used, so the
        clearing cookie addresses the stored cookie instead of landing beside
        it.
        """
        return response.delete_cookie(
            self.name,
            path=self.path,
            domain=self.domain,
            httponly=self.httponly,
            secure=self.secure,
            samesite=self.samesite,
        )


@dataclass(slots=True, init=False)
class Response:
    """HTTP response.

    Use the static constructors for ergonomic response creation:
        Response.json(data)
        Response.html(content)
        Response.text(content)
        Response.redirect(url)

    ``init=False`` with the constructor written out below is a SCALING
    requirement, not a style choice. ``@dataclass`` compiles its ``__init__``
    with ``exec`` inside a wrapper function, so every default factory and every
    ``init=False`` default it has to apply arrives as a CLOSURE CELL — this
    class had five (``__dataclass_HAS_DEFAULT_FACTORY__`` and one per default it
    carries), read by ``LOAD_DEREF`` on every single construction. A cell is
    created once with the class and shared by every thread, and reading a shared
    cell does not parallelise even when the object inside it is immortal, which
    is why pinning could not fix this and the cells had to go.

    ``scripts/bench_dataclass_init_shape_scaling.py`` re-derives all of it in
    one process: these seven fields built by the generated constructor hold
    1.6-1.8 M/s from eight threads to twenty-four — no faster with three times
    the threads, 9-12% of this machine's own control — and built by a written
    constructor over the same fields reach 11.5-13.1 M/s and 21.4-22.2 M/s. The
    same fields with plain defaults, still generated, scale as well as the
    written one, which is what says the decorator is not the problem and the
    cells are.

    The rule this leaves behind: a dataclass on a per-request path declares
    ``init=False`` and writes its constructor. Anything else puts one shared
    cell read per default in the middle of every request.
    """

    body: bytes = b""
    status: int = 200
    # A plain dict, so a header write is a C-level store with no Python on it.
    # Header names ARE case-insensitive on the wire, but folding them is the
    # SERIALIZERS' job — ``Response.send`` and ``_serialize_extra_headers`` each
    # walk these once per response and each emit one spelling. Folding at the
    # write instead would put a Python call and a shared fold cache on every
    # header of every request, which is what a 24-thread free-threaded server
    # cannot afford: a shared read serializes the threads that take it.
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str | None = None
    _streaming: bool = field(default=False, init=False, repr=False)
    _stream_iter: AsyncIterator[bytes] | None = field(
        default=None, init=False, repr=False
    )
    # Set-Cookie is modelled as a LIST (one entry per cookie), not a single
    # header value: multiple cookies are DISTINCT header lines on the wire, and
    # cramming them into one dict value forced a CRLF into a single header value
    # (rejected by h11/uvicorn on the ASGI path). ``send()`` and the native tuple
    # serializer emit one line per entry. ``headers['set-cookie']`` is kept as a
    # joined compat mirror so callers/tests that read it directly still work.
    _cookies: list[str] = field(default_factory=list, init=False, repr=False)

    def __init__(
        self,
        body: bytes | str = b"",
        status: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults, same ``__post_init__`` call
        at the end — see the class docstring for why it is written rather than
        generated. ``headers=None`` means "no headers", which is what omitting
        the argument has always meant and what every ``Response.*`` constructor
        already spells ``dict(headers or {})``.
        """
        self.body = body
        self.status = status
        self.headers = {} if headers is None else headers
        self.content_type = content_type
        self._streaming = False
        self._stream_iter = None
        self._cookies = []
        self.__post_init__()

    def __post_init__(self):
        if isinstance(self.body, str):
            self.body = self.body.encode("utf-8")
        elif not isinstance(self.body, bytes):
            self.body = str(self.body).encode("utf-8")

        # Sanitize all header values against CRLF injection
        headers = {k: _sanitize_header(v) for k, v in self.headers.items()}
        self.headers = headers

        # A Content-Type the caller put in ``headers`` is the caller's choice
        # and wins over ``content_type`` — which the static constructors fill
        # with their own type — and over the text/plain default, under ANY
        # spelling: field names are case-insensitive (RFC 9110 section 5.1).
        # It is moved to the lower-case key here because that key is the one
        # both serializers frame the body with (the native tuple reads it
        # directly, and the fold keeps it over any other spelling); left under
        # ``Content-Type`` it lost to the default written beside it. The walk
        # runs only when the lower-case key is absent, costs one C-level
        # predicate per header, and none for the headerless common case.
        if "content-type" not in headers:
            spelled = None
            for name in headers:
                if not name.islower() and name.lower() == "content-type":
                    spelled = name
                    break
            if spelled is not None:
                headers["content-type"] = headers.pop(spelled)
            elif self.content_type:
                headers["content-type"] = _sanitize_header(self.content_type)
            else:
                headers["content-type"] = "text/plain; charset=utf-8"

    # --- Static constructors ---
    #
    # Declared as PLAIN FUNCTIONS in the class body — no ``@classmethod``, no
    # ``@staticmethod``, no ``cls`` — and that is a scaling decision rather than
    # an oversight. ``Response.json(...)`` is what every handler writes, so this
    # name load runs once per response before any work is done, and what it
    # costs depends entirely on what the attribute's descriptor hands back:
    #
    #   @classmethod    a NEW bound method object per access, holding the class
    #   @staticmethod   the underlying function, through a descriptor call
    #   plain function  the underlying function, on the interpreter's
    #                   specialized class-attribute path
    #
    # Measured on this machine, reaching the name across twenty-four threads:
    # classmethod 4.7 M/s at 0.67x, staticmethod 4.6 M/s at 0.26x, plain
    # function 106.6 M/s at 3.94x. Calling it: 4.0, 4.5 and 106.0 M/s, the last
    # at 5.51x. Twenty-two times, from the declaration alone.
    #
    # What the shape costs: as far as the descriptor protocol is concerned
    # these are instance methods, so ``some_response.json(x)`` would bind the
    # response as ``data``. Nothing calls them that way — they are documented
    # and used as constructors ON the class, which is how every call site in
    # the platform reads — and there is no Response subclass anywhere, so
    # nothing relied on ``cls`` either.

    def json(
        data: JSONValue, status: int = 200, headers: dict[str, str] | None = None
    ) -> Response:
        """Create a JSON response.

        Uses SIMD-accelerated JSON serialization when the Zig native
        extension is available. Falls back to optimized Python JSON.
        """
        body = fast_json_dumps(data)
        return Response(
            body=body,
            status=status,
            headers=dict(headers or {}),
            content_type="application/json; charset=utf-8",
        )

    def error(
        status: int,
        detail: str = "",
        *,
        errors: JSONValue | None = None,
        headers: dict[str, str] | None = None,
    ) -> Response:
        """Create a unified error response — body ``{"detail", "status"}`` (plus
        an optional ``"errors"`` map for field validation).

        The one ergonomic way to RETURN an error from a handler or middleware::

            return Response.error(404, "Order not found")
            return Response.error(400, "Invalid", errors={"email": ["required"]})

        To signal an error from deeper code (a service, serializer, guard),
        ``raise HTTPException(status, detail)`` instead — the framework maps it
        to this exact same body. ``detail`` defaults to the standard reason
        phrase for ``status``.
        """
        if not detail:
            try:
                detail = http.HTTPStatus(status).phrase
            except ValueError:
                detail = "Error"
        body: dict = {"detail": detail, "status": status}
        if errors is not None:
            body["errors"] = errors
        h = dict(headers or {})
        fill_auth_challenge(status, h)
        return Response.json(body, status=status, headers=h)

    def html(
        content: str, status: int = 200, headers: dict[str, str] | None = None
    ) -> Response:
        """Create an HTML response."""
        return Response(
            body=content.encode("utf-8"),
            status=status,
            headers=dict(headers or {}),
            content_type="text/html; charset=utf-8",
        )

    def text(
        content: str, status: int = 200, headers: dict[str, str] | None = None
    ) -> Response:
        """Create a plain text response."""
        return Response(
            body=content.encode("utf-8"),
            status=status,
            headers=dict(headers or {}),
            content_type="text/plain; charset=utf-8",
        )

    def redirect(
        url: str, status: int = 302, headers: dict[str, str] | None = None
    ) -> Response:
        """Create a redirect response.

        The ``Location`` value is IRI→URI encoded (see ``_encode_location``) at
        this single choke point so every redirect feeder — ``shortcuts.redirect``
        and ``redirects.RedirectMiddleware`` both route through here — gets a
        Latin-1-encodable header without duplicating the encoding.
        """
        h = dict(headers or {})
        h["location"] = _encode_location(url)
        return Response(body=b"", status=status, headers=h)

    def stream(
        iterator,
        status: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str = "text/plain",
    ) -> Response:
        """Create a streaming response.

        The body keeps the TENANT the handler was serving. A streaming handler
        returns before a single chunk is produced, so the tenant contextvar
        ``TenantMiddleware`` set is already reset by the time either consumer
        pulls — a ``TenantMixin`` query inside the generator would otherwise
        fail closed. See :class:`_TenantBoundStream`.
        """
        resp = Response(
            body=b"",
            status=status,
            headers=dict(headers or {}),
            content_type=content_type,
        )
        resp._streaming = True
        resp._stream_iter = _bind_stream_tenant(iterator)
        return resp

    def empty(status: int = 204, headers: dict[str, str] | None = None) -> Response:
        """Create an empty response."""
        return Response(body=b"", status=status, headers=dict(headers or {}))

    def sse(
        iterator, status: int = 200, headers: dict[str, str] | None = None
    ) -> Response:
        """Create a Server-Sent Events streaming response. ``iterator`` is
        any async iterable of events (a mapping with ``data`` and optional
        ``event`` / ``id`` / ``retry``, or a value sent as one ``data:``
        line); closing the response's stream closes it (:class:`_SseStream`).
        When the server begins shutting down the stream ends itself with an
        ``ended`` event (``{"reason": "shutdown"}``, ``retry``
        ``SSE_SHUTDOWN_RETRY_MS``) and closes, so the drain does not wait
        for it (:mod:`hyperdjango.shutdown`)."""
        resp = Response.stream(
            _SseStream(aiter(iterator), float(get_setting("SSE_HEARTBEAT_SECONDS"))),
            status=status,
            headers=dict(headers or {}),
            content_type="text/event-stream",
        )
        resp.headers["cache-control"] = "no-cache"
        resp.headers["connection"] = "keep-alive"
        return resp

    def file(
        path: str,
        content_type: str | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
        request=None,
    ) -> Response:
        """Serve a file from disk with automatic content-type detection.

        Files at or below ``_FILE_STREAM_THRESHOLD`` (8 MiB) are read fully into
        memory (fast buffered path with a real ``Content-Length``). Larger files
        are STREAMED from disk in ``_FILE_CHUNK`` blocks via the chunked path, so
        a big download is never materialized in RAM at once. Streamed responses
        are framed with ``Transfer-Encoding: chunked`` (no ``Content-Length``).

        Pass ``request=`` to enable HTTP ``Range`` support (RFC 7233): a valid
        single byte-range yields ``206 Partial Content`` with ``Content-Range``,
        an unsatisfiable one yields ``416``, and every response advertises
        ``Accept-Ranges: bytes``. This is what makes ``<video>``/``<audio>``
        seeking and resumable downloads work; without a ``request`` the whole
        file is served. Only a single range is honored;
        multi-range requests fall back to the full body.
        """
        file_path = Path(path)
        try:
            st = file_path.stat()
        except OSError:
            # The unified body, exactly as the native file server answers the
            # same question: a client that parses `detail` out of every failure
            # must not get prose back because Python rather than Zig served the
            # download.
            return Response.error(404, "Not Found")
        if not content_type:
            # Guessed text/markup types (text/*, application/javascript,
            # image/svg+xml, …) get an explicit charset; binary stays bare.
            content_type = guess_content_type(str(file_path))

        size = st.st_size
        range_spec = (
            _parse_byte_range(request.headers.get("range"), size)
            if request is not None
            else None
        )

        # Well-formed but out-of-bounds Range → 416, reporting the true size in
        # Content-Range and the refusal in the unified body. An empty body typed
        # as the FILE's content type said the request had been satisfied with
        # zero bytes of that type; the size a client needs to re-ask with is in
        # the header either way.
        if range_spec is _RANGE_UNSATISFIABLE:
            h = dict(headers or {})
            h["accept-ranges"] = "bytes"
            h["content-range"] = f"bytes */{size}"
            h.setdefault("x-content-type-options", "nosniff")
            return Response.error(416, "Range Not Satisfiable", headers=h)

        # Satisfiable single range → 206 Partial Content over just that window.
        if range_spec is not None:
            start, end = range_spec
            length = end - start + 1
            rh = dict(headers or {})
            rh["accept-ranges"] = "bytes"
            rh["content-range"] = f"bytes {start}-{end}/{size}"
            rh.setdefault("x-content-type-options", "nosniff")
            if length > _FILE_STREAM_THRESHOLD:
                # Large window (e.g. "seek to N, play to end") — stream it bounded
                # instead of buffering; never materialize the whole slice in RAM.
                async def _range_chunks(fp=file_path, s=start, n=length):
                    remaining = n
                    with fp.open("rb") as fh:
                        fh.seek(s)
                        while remaining > 0:
                            chunk = fh.read(min(_FILE_CHUNK, remaining))
                            if not chunk:
                                break
                            remaining -= len(chunk)
                            yield chunk

                return Response.stream(
                    _range_chunks(), status=206, headers=rh, content_type=content_type
                )
            with file_path.open("rb") as fh:
                fh.seek(start)
                content = fh.read(length)
            rh["content-length"] = str(len(content))
            return Response(
                body=content, status=206, headers=rh, content_type=content_type
            )

        if size > _FILE_STREAM_THRESHOLD:
            # Stream large files in bounded chunks instead of buffering the whole
            # file. Reads run one chunk at a time as the iterator is driven (by
            # the native chunked-send loop or the ASGI send loop).
            async def _file_chunks(fp=file_path):
                with fp.open("rb") as fh:
                    while True:
                        chunk = fh.read(_FILE_CHUNK)
                        if not chunk:
                            break
                        yield chunk

            stream_headers = dict(headers or {})
            # Served INLINE with a guessed content-type — stop the browser from
            # MIME-sniffing a user-uploaded .svg/.html into active content
            # (stored-XSS in this origin). Caller override wins.
            stream_headers.setdefault("x-content-type-options", "nosniff")
            stream_headers.setdefault("accept-ranges", "bytes")
            return Response.stream(
                _file_chunks(),
                status=status,
                headers=stream_headers,
                content_type=content_type,
            )

        content = file_path.read_bytes()
        h = dict(headers or {})
        h["content-length"] = str(len(content))
        # Served INLINE with a guessed content-type — block MIME-sniffing so a
        # user-uploaded .svg/.html can't execute as active content (stored XSS).
        h.setdefault("x-content-type-options", "nosniff")
        # Advertise range support so clients know they can resume / seek.
        h.setdefault("accept-ranges", "bytes")
        return Response(
            body=content, status=status, headers=h, content_type=content_type
        )

    def attachment(
        path: str,
        filename: str = None,
        headers: dict[str, str] | None = None,
        request=None,
    ) -> Response:
        """Serve a file as a downloadable attachment.

        Pass ``request=`` to enable ``Range`` support so interrupted downloads can
        be resumed (see :meth:`file`).
        """
        resp = Response.file(path, headers=headers, request=request)
        if resp.status in (404, 416):
            return resp
        if not filename:
            filename = Path(path).name
        resp.headers["content-disposition"] = content_disposition_attachment(filename)
        # Defense-in-depth alongside the attachment disposition: block
        # MIME-sniffing so the download can't be reinterpreted as active
        # content. (file() already sets this for the 200 path; make it explicit
        # here so the guarantee survives independent of file()'s internals.)
        resp.headers.setdefault("x-content-type-options", "nosniff")
        return resp

    @property
    def is_streaming(self):
        return self._streaming

    def take_stream(self) -> AsyncIterator[bytes] | None:
        """Take ownership of this response's body iterator away from it.

        A middleware that builds a NEW response streaming this one's body
        (``Response.stream(old.take_stream(), status=...)``) takes the body
        with this: the old response no longer owns it, so the middleware
        chain, dropping the old response, does not close a body the new one
        is still streaming. Returns ``None`` when there is nothing to take.
        """
        stream = self._stream_iter
        self._stream_iter = None
        return stream

    async def release_stream(self) -> None:
        """Close the body of a streaming response that will never be sent.

        The explicit release a consumer calls when it DROPS a streaming
        response instead of streaming it — the middleware chain, when a
        middleware replaced the response it received or raised after
        receiving it. ``aclose()`` on the body runs its release now (an
        upstream connection closed, a file closed, a relay's cancel
        reported); nothing waits for the collector, which cannot run an
        async ``finally`` at all. Idempotent: the body is detached first.
        """
        stream = self._stream_iter
        if stream is None:
            return
        self._stream_iter = None
        await aclose_stream(stream)

    def set_etag(self, etag=None):
        """Set ETag header. Auto-generates from body hash if not provided."""
        if etag is None:
            etag = md5_hex(self.body)
        self.headers["etag"] = f'"{etag}"'
        return self

    def cache_control(
        self,
        public=False,
        private=False,
        no_cache=False,
        no_store=False,
        max_age=None,
        s_maxage=None,
    ):
        """Set Cache-Control header."""
        parts = []
        if public:
            parts.append("public")
        if private:
            parts.append("private")
        if no_cache:
            parts.append("no-cache")
        if no_store:
            parts.append("no-store")
        if max_age is not None:
            parts.append(f"max-age={max_age}")
        if s_maxage is not None:
            parts.append(f"s-maxage={s_maxage}")
        self.headers["cache-control"] = ", ".join(parts)
        return self

    def check_not_modified(self, request) -> bool:
        """Check If-None-Match against ETag (:func:`cachecontrol.not_modified`,
        the one reader). Returns True and sets 304 if match."""
        etag = self.headers.get("etag")
        if not etag:
            return False
        if not_modified(request.headers, etag):
            self.status = 304
            self.body = b""
            return True
        return False

    def set_cookie(
        self,
        key: str,
        value: str = "",
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        httponly: bool = True,
        secure: bool = False,
        samesite: str = "Lax",
    ):
        """Set a response cookie.

        Args:
            key: Cookie name.
            value: Cookie value.
            max_age: Lifetime in seconds (None = session cookie).
            path: Cookie path scope.
            domain: Cookie domain scope.
            httponly: Not accessible via JavaScript.
            secure: HTTPS-only cookie.
            samesite: "Strict", "Lax", or "None".
        """
        # A cookie holds text, and what request.cookies reads back is text: a
        # value that is not a str would be written as its str() — None as
        # "None", bytes as "b'...'", a dict as its repr — and read back as that
        # string, a different value of a different type. Refused instead.
        if not isinstance(key, str) or not isinstance(value, str):
            bad = value if isinstance(key, str) else key
            raise TypeError(
                f"set_cookie takes a str name and a str value, not "
                f"{type(bad).__name__}; convert it to the text the cookie should hold"
            )
        # Sanitize EVERY caller-supplied component so neither a CR/LF (header
        # injection) nor a ';' (cookie-attribute injection, e.g. a forged
        # Domain= that re-scopes the cookie or drops Secure) can be smuggled in.
        key = _sanitize_cookie_component(key)
        # Percent-encode the value (symmetric with the percent-decoding read
        # path) so it round-trips losslessly and can't smuggle ';'/CRLF/space.
        value = _encode_cookie_value(value)
        path = _sanitize_cookie_component(str(path))
        # SameSite is an allowlisted enum; an unrecognized value falls back to
        # the safe default rather than being interpolated verbatim.
        samesite = (
            _COOKIE_SAMESITE.get(str(samesite).lower(), "Lax") if samesite else samesite
        )
        if samesite and samesite.lower() == "none":
            secure = True
        cookie = f"{key}={value}; Path={path}; SameSite={samesite}"
        if max_age is not None:
            cookie += f"; Max-Age={int(max_age)}"
        if domain:
            cookie += f"; Domain={_sanitize_cookie_component(str(domain))}"
        if httponly:
            cookie += "; HttpOnly"
        if secure:
            cookie += "; Secure"
        # LIST model: each cookie is a distinct header line. Keep a joined
        # compat mirror in headers['set-cookie'] (the same "\r\nset-cookie: "
        # separator the TestClient splits on) so direct readers keep working;
        # send()/native emit one line per entry from self._cookies.
        self._cookies.append(cookie)
        self.headers["set-cookie"] = "\r\nset-cookie: ".join(self._cookies)
        return self

    def _cookie_lines(self) -> list[str]:
        """Return one cookie string per Set-Cookie line to emit.

        Prefers the structured ``_cookies`` list (set via ``set_cookie``). Falls
        back to splitting a directly-assigned ``headers['set-cookie']`` value for
        callers that bypass ``set_cookie`` and write the header themselves.
        """
        if self._cookies:
            return self._cookies
        raw = self.headers.get("set-cookie")
        if raw:
            return raw.split("\r\nset-cookie: ")
        return []

    def delete_cookie(
        self,
        key: str,
        path: str = "/",
        domain: str | None = None,
        httponly: bool = True,
        secure: bool = False,
        samesite: str = "Lax",
    ):
        """Expire a cookie by writing it empty with ``Max-Age=0``.

        Takes the SAME attribute set ``set_cookie`` does, because a browser
        replaces a stored cookie only when (name, Domain, Path) match — a
        clearing cookie written at the defaults when the original carried a
        Domain or a non-root Path stores a second, empty cookie and leaves the
        original in the jar. A caller that owns a cookie should build one
        ``CookiePolicy`` and use ``apply``/``clear``, so the write and the
        clear cannot drift apart.
        """
        return self.set_cookie(
            key,
            "",
            max_age=0,
            path=path,
            domain=domain,
            httponly=httponly,
            secure=secure,
            samesite=samesite,
        )

    def __repr__(self):
        return f"Response(status={self.status}, content_type={self.headers.get('content-type', '?')})"

    # --- ASGI interface ---

    def _wire_headers(self) -> list[tuple[bytes, bytes]]:
        """The header block this response puts on the ASGI wire.

        The wire form of a response belongs to the serializer that writes it,
        and this is the ASGI serializer's half — the native half is
        ``app._serialize_extra_headers`` plus the tuple ``_response_to_zig_tuple``
        hands Zig. This one does the same things in the same order, because a
        response must not depend on which backend served it:

        * the two framing headers are the SERIALIZER's, not the header dict's.
          Content-Type is emitted once, from the same key the native tuple
          reads; Content-Length is framed from the bytes actually sent, exactly
          as Zig frames it, and every header-set spelling is dropped. Two
          conflicting lengths is the response-smuggling shape, where an
          intermediary honouring the first reads a truncated body and parses
          the remainder as a second response. A streaming response has no
          framed length here, so the spellings that were set are forwarded as
          they are;
        * every other name goes out in its lower-case wire spelling. HTTP field
          names are case-insensitive (RFC 9110 section 5.1) and that is what
          HTTP/2 and HTTP/3 require;
        * values are sanitized against header injection and encoded Latin-1,
          which is what a header value is on the wire (RFC 9110 section 5.5). A
          value with no Latin-1 form is DROPPED with a warning naming the
          header rather than raised: ``handle()`` has already returned by the
          time this runs, so an exception here is outside every error boundary
          and an external ASGI server answers the request with no response at
          all instead of a response missing one header.
        """
        # Set-Cookie is emitted as ONE header tuple PER cookie (never a single
        # value with embedded CRLF, which h11/uvicorn reject), from
        # _cookie_lines below.
        streaming = self._streaming
        source = self.headers
        while True:
            headers: list[tuple[bytes, bytes]] = []
            for header, raw in source.items():
                # Fold, then sanitize, then decide — the same order and the same
                # two C-level predicates on the fast path as the native
                # serializer. The first name not in its wire spelling folds the
                # whole map once (fold_header_spellings) and the walk restarts
                # over it, so a field written under two spellings goes out as
                # ONE line; a map written in lower case never leaves this loop.
                # Sanitizing BEFORE the drop tests is what stops a name spelled
                # ``Content-Length\r\nX`` from failing the comparison and then
                # being truncated into a second framing header.
                if header.islower():
                    name = header
                elif source is self.headers:
                    source = fold_header_spellings(source)
                    break
                else:
                    name = header.lower()
                if raw.isprintable() and name.isprintable():
                    value = raw
                else:
                    name = _sanitize_header(name)
                    value = _sanitize_header(raw)
                if name == "content-type" or name == "set-cookie":
                    continue
                if name == "content-length" and not streaming:
                    continue
                try:
                    headers.append((name.encode("latin-1"), value.encode("latin-1")))
                except UnicodeEncodeError:
                    logger.warning(
                        "Dropping response header {name}: the value has no Latin-1 "
                        "wire form (RFC 9110 section 5.5). Carry non-ASCII text as "
                        "an RFC 8187 encoded-value — for a filename use "
                        "content_disposition_attachment().",
                        name=name,
                    )
            else:
                break
        content_type = source.get("content-type", "application/json")
        try:
            headers.append(
                (b"content-type", _sanitize_header(content_type).encode("latin-1"))
            )
        except UnicodeEncodeError:
            logger.warning(
                "Dropping response header content-type: the value has no Latin-1 "
                "wire form (RFC 9110 section 5.5): {value!r}",
                value=content_type,
            )
        if not streaming:
            headers.append((b"content-length", str(len(self.body)).encode("latin-1")))
        for cookie in self._cookie_lines():
            try:
                headers.append((b"set-cookie", cookie.encode("latin-1")))
            except UnicodeEncodeError:
                logger.warning(
                    "Dropping a Set-Cookie: the cookie has no Latin-1 wire form."
                )
        return headers

    async def send(self, send_func):
        """Send this response via ASGI send."""
        headers = self._wire_headers()

        if self._streaming:
            await send_func(
                {
                    "type": "http.response.start",
                    "status": self.status,
                    "headers": headers,
                }
            )
            # Drive the iterator under try/finally so the async generator (and,
            # for Response.file, the fd its `with open(...)` holds) is released
            # if the client disconnects or send_func raises mid-stream. Without
            # this the suspended generator lingers until GC, leaking the fd.
            stream = self._stream_iter
            try:
                async for chunk in stream:
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    await send_func(
                        {
                            "type": "http.response.body",
                            "body": chunk,
                            "more_body": True,
                        }
                    )
                await send_func(
                    {
                        "type": "http.response.body",
                        "body": b"",
                        "more_body": False,
                    }
                )
            finally:
                # aclose() is idempotent (a no-op on an already-exhausted gen)
                # and exists only on async generators — Response.stream also
                # accepts a plain async iterator — so probe for it. On normal
                # completion the gen is already closed; this only bites on the
                # abort/exception path.
                # dynamic-attr: aclose is an optional async-generator capability on the AsyncIterator protocol, not guaranteed on every stream iterator
                aclose = getattr(stream, "aclose", None)
                if aclose is not None:
                    await aclose()
        else:
            await send_func(
                {
                    "type": "http.response.start",
                    "status": self.status,
                    "headers": headers,
                }
            )
            await send_func(
                {
                    "type": "http.response.body",
                    "body": self.body,
                    "more_body": False,
                }
            )


# Every constant this module reads while building a response, pinned for the
# life of the process. Each one is created once at import and read on a
# per-request path afterwards — the CRLF translation table behind every header
# value, the cookie sanitiser's unsafe set and its SameSite enum, the charset
# decision's text-type set, the Allow ordering a 405 emits, the unsatisfiable
# Range sentinel Response.file compares against on every ranged download, the
# challenge every 401 carries, and the two file-serving thresholds. On the
# free-threaded interpreter an ordinary shared object costs a contended
# reference count on every read, so these were twenty-four threads' worth of
# atomics for values that never change; pinned, the reads are free. The set is
# bounded by this list: these are all of the module's constants, and nothing
# here is built from a request.
pin_constants(
    globals(),
    (
        "_HEADER_CTL_TABLE",
        "_COOKIE_UNSAFE",
        "_COOKIE_SAMESITE",
        "_TEXT_CONTENT_TYPES",
        "DEFAULT_AUTH_CHALLENGE",
        "_ALLOW_ORDER",
        "_RANGE_UNSATISFIABLE",
        "_FILE_STREAM_THRESHOLD",
        "_FILE_CHUNK",
        # The two classes themselves. A class read by name is normally free —
        # the interpreter defers the reference count of a type loaded from a
        # module global, and instantiating one uses a per-thread type refcount,
        # which is why the bare constructor scales without this. A BOUND METHOD
        # does not: ``Response.json`` builds a method object holding the class
        # as ``__self__``, and a reference STORED in an object is a real one, so
        # every ``Response.json(...)`` a handler writes was an incref and a
        # decref of this class that all twenty-four threads contended for.
        # Pinning it measured +32% on the json row and +39% at twenty-four
        # threads. CookiePolicy is constructed per session write for the same
        # reason.
        "Response",
        "CookiePolicy",
    ),
)


# Both classes are also pinned WITH their type machinery: `pin_constants` above
# pins the class objects, which is what a bound `Response.json` needs, and this
# pins the `__mro__` every `isinstance` against them walks and the constants
# their class bodies declare. A response is type-tested on every dispatch — the
# handler-result contract asks `isinstance(result, Response)` — and a check that
# answers False walks the whole MRO of whatever the handler did return.
pin_class(Response)
pin_class(CookiePolicy)
pin_class(_SseStream)
pin_class(_TenantBoundStream)
pin_class(MappedStream)
