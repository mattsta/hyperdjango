"""
Lightweight HTTP Request object.

No Django dependency. Designed for speed — minimal allocations,
lazy parsing of body/query/cookies.
"""

import contextlib
import os
import tempfile as _tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from hyperdjango._hyperdjango_native import _read_body_chunk
from hyperdjango.client_ip import resolve_client_ip
from hyperdjango.conf import get_setting
from hyperdjango.exceptions import HTTPException
from hyperdjango.immortal import pin_class
from hyperdjango.limits import bounded_int, bounded_len, max_cookies, max_headers
from hyperdjango.types import JSONValue

if TYPE_CHECKING:
    from hyperdjango.app import HyperApp
    from hyperdjango.guard.types import GuardContext
    from hyperdjango.models import Model
    from hyperdjango.orgs.principal import OrgPrincipal
    from hyperdjango.response import Response
    from hyperdjango.validation.core import BaseModel as _BaseModel

# How much of a client-chosen form field name a refusal repeats back.
_ECHO_NAME_CHARS = 64


class AsgiScope(TypedDict, total=False):
    """ASGI HTTP connection scope."""

    type: str
    asgi: dict[str, str]
    http_version: str
    method: str
    path: str
    root_path: str
    scheme: str
    query_string: bytes
    headers: list[tuple[bytes, bytes]]
    client: tuple[str, int]
    server: tuple[str, int]
    path_params: dict[str, str]


from hyperdjango._hyperdjango_native import (
    parse_multipart_native as _parse_multipart,
)
from hyperdjango.native import (
    fast_json_loads,
    parse_cookies,
    parse_query_string,
)


@dataclass(init=False)
class Request:
    """HTTP request object.

    ``init=False`` with the constructor written out below is a SCALING
    requirement, not a style choice, and it is the same one ``Response``
    carries. ``@dataclass`` compiles its ``__init__`` with ``exec`` inside a
    wrapper function and hands the generated code the values it needs as that
    wrapper's arguments, so every default factory arrives as a CLOSURE CELL —
    this class had three (the has-default-factory sentinel, and one for each of
    ``headers`` and ``path_params``), read by ``LOAD_DEREF`` on the
    construction of every request. A cell is created once with the class and
    shared by every thread, and reading a shared cell does not parallelise even
    when the object inside it is immortal, which is why pinning cannot fix this
    and the cells have to go.

    ``scripts/bench_dataclass_init_shape_scaling.py`` prices the shapes side by
    side; ``benchmarks/scaling`` carries the end of it as ``request_construct``.

    Attributes:
        method: HTTP method (GET, POST, PUT, PATCH, DELETE, etc.)
        path: URL path (e.g., /users/123)
        headers: Dict of HTTP headers (case-insensitive keys)
        query_string: Raw query string
        body: Raw request body bytes
        path_params: Dict of path parameters extracted by the router
        scope: ASGI scope dict (if available)
    """

    method: str = "GET"
    path: str = "/"
    headers: CaseInsensitiveDict | dict[str, str] = field(default_factory=dict)
    query_string: str = ""
    body: bytes = b""
    path_params: dict[str, str] = field(default_factory=dict)
    scope: AsgiScope | None = None

    # App reference (set at the dispatch boundary, used by shortcuts.render)
    app: HyperApp | None = None

    # Correlation id minted at the dispatch boundary (honors an inbound
    # X-Request-ID / W3C traceparent, else a live telemetry trace id, else a
    # fresh uuid4). It is echoed as the X-Request-ID response header and injected
    # into the framework log context for the request scope. Declared as a real
    # field (never set via setattr) so BOTH dispatch paths and AccessLogMiddleware
    # read the same attribute. See HyperApp dispatch boundary (_resolve_request_id).
    request_id: str | None = None

    # The version of the page that issued this request, parsed by
    # VersionMiddleware from the X-Client-Version header (or the
    # hyper_client_version cookie) when APP_VERSION_CLIENT_BROADCAST is on.
    # "" when the client sent nothing or the broadcast feature is off.
    # Declared as a real field (never set via setattr) so handlers and
    # downstream middleware read the same attribute. See
    # hyperdjango.versioning.client_version() for the standalone parser.
    client_version: str = ""

    # Auth fields (set by SessionAuth: request.user + optional request._perm_checker)
    user: Any = None
    session_id: str | None = None
    # Session data bridge (set by SessionAuth to a dict-backed store proxy).
    # None when no session backend is active; flash messages and other session
    # consumers read/write it and SessionAuth persists mutations post-response.
    session: Any = None
    api_key: str | None = None
    api_key_valid: bool = False
    # The organization identity an API-key request acts as, set by
    # hyperdjango.orgs.api_keys.OrgAPIKeyAuth before the tenant resolver runs.
    # None on every unauthenticated or session-authenticated request. Declared
    # as a real field (never set via setattr) so BOTH dispatch paths — the
    # native server's Request(...) construction and from_asgi() — and every
    # middleware read the same attribute; the orgs package is opt-in, so the
    # type is only imported for checking and never at request-construction cost.
    api_principal: OrgPrincipal | None = None
    hyper_validated: _BaseModel | None = None
    hyper_data: JSONValue = None
    oauth2_provider: str | None = None

    # Guard context (set by @guard decorator, see hyperdjango.guard)
    guard: GuardContext | None = None

    # Middleware-injected fields (set at request time, never by constructor)
    _perm_checker: object | None = field(default=None, init=False, repr=False)
    _admin_user: object | None = field(default=None, init=False, repr=False)
    _admin_session_id: str | None = field(default=None, init=False, repr=False)

    # Lazy-parsed caches (private)
    _query_params: dict[str, list[str]] | None = field(
        default=None, init=False, repr=False
    )
    _json: JSONValue = field(default=None, init=False, repr=False)
    # One LIST of values per field name: HTML forms may repeat a name, and
    # both the urlencoded and the multipart parser build that shape.
    _form: dict[str, list[str]] | None = field(default=None, init=False, repr=False)
    # Every uploaded file part, in the order sent, grouped by field name: an
    # ``<input type=file multiple>`` sends one part per file under one name.
    _files: UploadedFiles | None = field(default=None, init=False, repr=False)
    _cookies: dict[str, str] | None = field(default=None, init=False, repr=False)
    _get_dict: dict[str, str] | None = field(default=None, init=False, repr=False)
    # Pre-parsed multipart parts from Zig server (zero-copy fast path).
    # When set, _parse_multipart() skips the FFI round-trip entirely.
    _multipart_parts: list[tuple[str, str | None, str, bytes]] | None = field(
        default=None, init=False, repr=False
    )
    # Streaming body: total Content-Length for bodies exceeding MAX_BODY_SIZE.
    # When > 0, request.stream() pulls chunks from the Zig socket reader
    # via _read_body_chunk() FFI — true streaming, bounded memory.
    _stream_content_length: int = field(default=0, init=False, repr=False)
    # The signed-in account's profile rows this request already read, by
    # profile model (hyperdjango.auth.profiles.profile_for). None until the
    # first read: a request that never asks allocates nothing.
    _profiles: dict[type[Model], Model] | None = field(
        default=None, init=False, repr=False
    )
    # The response handed to the middleware link being unwound: each link
    # reads what the link (or the handler) inside it returned and records
    # what its own middleware returned in its place. A link whose middleware
    # returned a DIFFERENT response, or raised, releases a dropped streaming
    # body there (``MiddlewareStack``) — the one release point where a
    # response is replaced. None until the innermost handler returns.
    _chain_response: Response | None = field(default=None, init=False, repr=False)
    # Earlier responses a middleware received and has not yet answered for:
    # one that calls ``call_next`` again (a retry) received the first pass's
    # response too, and the second pass would overwrite it in
    # ``_chain_response``. It is moved here instead, and that middleware's
    # link releases every one it did not return. None until a middleware
    # calls ``call_next`` twice.
    _chain_received: list[Response] | None = field(default=None, init=False, repr=False)

    def __init__(
        self,
        method: str = "GET",
        path: str = "/",
        headers: CaseInsensitiveDict | dict[str, str] | None = None,
        query_string: str = "",
        body: bytes = b"",
        path_params: dict[str, str] | None = None,
        scope: AsgiScope | None = None,
        app: HyperApp | None = None,
        request_id: str | None = None,
        client_version: str = "",
        user: Any = None,
        session_id: str | None = None,
        session: Any = None,
        api_key: str | None = None,
        api_key_valid: bool = False,
        api_principal: OrgPrincipal | None = None,
        hyper_validated: _BaseModel | None = None,
        hyper_data: JSONValue = None,
        oauth2_provider: str | None = None,
        guard: GuardContext | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults, same ``__post_init__`` call
        at the end — see the class docstring for why it is written rather than
        generated. ``headers=None`` and ``path_params=None`` mean "not given",
        which is what omitting them has always meant: the empty mapping the
        factory used to build. The fourteen private fields keep their class-level
        defaults exactly as the generated constructor left them — it emitted no
        assignment for an ``init=False`` field on a class without ``__slots__``,
        and neither does this.
        """
        self.method = method
        self.path = path
        self.headers = {} if headers is None else headers
        self.query_string = query_string
        self.body = body
        self.path_params = {} if path_params is None else path_params
        self.scope = scope
        self.app = app
        self.request_id = request_id
        self.client_version = client_version
        self.user = user
        self.session_id = session_id
        self.session = session
        self.api_key = api_key
        self.api_key_valid = api_key_valid
        self.api_principal = api_principal
        self.hyper_validated = hyper_validated
        self.hyper_data = hyper_data
        self.oauth2_provider = oauth2_provider
        self.guard = guard
        self.__post_init__()

    def __post_init__(self):
        self.method = self.method.upper()
        if not isinstance(self.headers, CaseInsensitiveDict):
            self.headers = CaseInsensitiveDict(self.headers or {})
        if isinstance(self.body, str):
            self.body = self.body.encode("utf-8")
        elif self.body is None:
            self.body = b""

    async def auser(self) -> Any:
        """The request's user, awaitable — ``await request.auser()`` — for
        async code written against Django's accessor. It reads
        ``request.user``, so it is always the same object; a method rather
        than a callable built per request (docs/performance-ramp.md rule 18).
        """
        return self.user

    @property
    def query_params(self):
        """Parse query string into dict of lists.

        Parsed by the SIMD parser, which is the only parser on this path.

        Enforces DATA_UPLOAD_MAX_NUMBER_FIELDS on the query string, mirroring
        the cap already applied to form bodies — an unbounded GET query string
        (``?a=1&a=2&…`` repeated) is otherwise a memory/CPU DoS vector.

        The cap goes INTO the parser. Counting the entries of a dict the parser
        has already built is the work the limit exists to prevent: 200,000
        fields are 200,000 str keys, str values and one-element lists, all
        allocated before any Python code looks at the count. The count check
        below stays as a second line of defence over a parser that was handed
        no cap.
        """
        if self._query_params is None:
            max_fields = get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS")
            try:
                # query_string is the Latin-1 image of the raw octets the
                # client sent; parsing those octets (not the image's UTF-8 form)
                # is what reads a raw UTF-8 query as the text it spells.
                parsed = parse_query_string(
                    self.query_string.encode("latin-1"), max_fields or 0
                )
            except UnicodeDecodeError as exc:
                # A key or value that percent-decodes to bytes that are not
                # UTF-8: the client sent text this request cannot read as text,
                # and the parser gives no second reading of it.
                raise HTTPException(
                    400, f"Query string is not valid UTF-8 ({exc.reason})."
                ) from exc
            except ValueError as exc:
                # The native parser refuses past the cap and says so; apart
                # from the UTF-8 refusal above, this is the only thing it
                # raises ValueError for.
                raise HTTPException(
                    400,
                    f"Too many query-string fields. Maximum is {max_fields}.",
                ) from exc
            if max_fields and parsed:
                total_fields = sum(
                    len(v) if isinstance(v, list) else 1 for v in parsed.values()
                )
                if total_fields > max_fields:
                    raise HTTPException(
                        400,
                        f"Too many query-string fields ({total_fields}). "
                        f"Maximum is {max_fields}.",
                    )
            self._query_params = parsed
        return self._query_params

    def query(self, key, default=None):
        """Get a single query parameter value.

        Usage: request.query("page", "1")
        """
        values = self.query_params.get(key)
        return values[0] if values else default

    @property
    def GET(self):
        """Flat query dict (first value per key).

        Provides dict-like access to query parameters:
            request.GET.get("page", "1")
            request.GET["q"]
        """
        if self._get_dict is None:
            # bounded: query_params passes DATA_UPLOAD_MAX_NUMBER_FIELDS INTO
            # the parser and refuses above it, so this flattens at most that
            # many entries and allocates one value per key rather than a list
            self._get_dict = {
                k: v[0] if v else "" for k, v in self.query_params.items()
            }
        return self._get_dict

    async def text(self) -> str:
        """The body as the text it spells, or a refusal naming why not.

        Decoded with the ``charset`` the ``Content-Type`` names, UTF-8 when it
        names none. Bytes that are not text in that charset are the client's
        error (400): replacing them with U+FFFD would hand the handler a value
        the client never sent, which is what ``form()`` and the multipart text
        fields already refuse. A charset this server has no text codec for is
        a media type it cannot read (415), never a guess at UTF-8.
        """
        if not self.body:
            return ""
        charset = _declared_charset(self.headers.get("content-type", ""))
        try:
            return self.body.decode(charset)
        except LookupError as exc:
            # bounded: the client's charset name is echoed cut to a fixed length
            shown = charset[:_ECHO_NAME_CHARS]
            raise HTTPException(
                415, f"Request body charset {shown!r} is not one this server reads."
            ) from exc
        except UnicodeDecodeError as exc:
            raise HTTPException(
                400,
                f"Request body is not valid {exc.encoding} ({exc.reason}).",
            ) from exc

    async def bytes(self) -> bytes:
        """Get raw body as bytes."""
        return self.body

    async def stream(self, chunk_size: int = 0) -> AsyncIterator[bytes]:
        """Stream request body in chunks directly from the TCP socket.

        For pass-through proxying to external services (S3, CDN) without
        buffering the full body in memory. The Zig server reads chunks
        from the socket on demand — bounded memory, zero disk::

            @app.post("/proxy-to-s3")
            async def proxy(request):
                async for chunk in request.stream():
                    await s3_client.write(chunk)

        When the body is already buffered (small requests, TestClient,
        ASGI), yields the buffered body in chunks instead.
        """
        if chunk_size == 0:
            chunk_size = int(get_setting("STREAM_BODY_CHUNK_SIZE"))

        # True streaming: pull chunks from Zig via FFI (large bodies)
        if self._stream_content_length > 0:
            while True:
                try:
                    chunk = _read_body_chunk(chunk_size)
                except TimeoutError as exc:
                    # Below REQUEST_BODY_MIN_RATE (or past the idle timeout):
                    # the client is not sending its body.
                    raise HTTPException(408, str(exc)) from None
                except ConnectionError as exc:
                    # The client closed before sending all it announced: what
                    # arrived is not the body, so it is never handed on as one.
                    raise HTTPException(400, str(exc)) from None
                if not chunk:
                    break
                yield chunk
            return

        # Fallback: yield buffered body in chunks (small bodies, TestClient)
        if self.body:
            data = self.body
            for i in range(0, len(data), chunk_size):
                yield data[i : i + chunk_size]

    @property
    def peer_ip(self) -> str:
        """The socket peer address from the ASGI scope, ignoring all headers.

        This is the only IP an attacker cannot spoof (short of spoofing at the
        TCP layer). ``client_ip`` falls back to this whenever forwarding headers
        are not trusted.
        """
        if self.scope:
            client = self.scope.get("client")
            if client:
                return client[0]
        return "127.0.0.1"

    @property
    def client_ip(self) -> str:
        """Best-effort real client IP, resistant to X-Forwarded-For spoofing.

        SECURITY: X-Forwarded-For / X-Real-IP are attacker-controlled unless the
        request actually passed through a reverse proxy we trust. Trusting them
        unconditionally lets an attacker present a unique IP per request —
        defeating IP-based rate limiting AND growing per-IP rate-limit buckets
        without bound (memory DoS). So forwarding headers are honored ONLY when:

          - ``TRUSTED_PROXY_COUNT`` > 0 (you run N reverse-proxy hops), or
          - the socket peer is listed in ``TRUSTED_PROXIES``.

        With neither configured (the default), the socket peer address is used.
        """
        return resolve_client_ip(
            self.peer_ip,
            self.headers.get("x-forwarded-for"),
            self.headers.get("x-real-ip"),
        )

    @property
    def is_secure(self) -> bool:
        """True if the request was made over HTTPS.

        Checks SECURE_PROXY_SSL_HEADER from conf.py first (e.g. X-Forwarded-Proto),
        then falls back to ASGI scope scheme, then x-forwarded-proto header.
        """
        proxy_header = get_setting("SECURE_PROXY_SSL_HEADER")
        if proxy_header:
            header_val = self.headers.get(proxy_header.lower(), "")
            if header_val == "https":
                return True
            if header_val:
                return False
        if self.scope:
            return self.scope.get("scheme") == "https"
        return self.headers.get("x-forwarded-proto") == "https"

    @property
    def host(self) -> str:
        """Get the request host, respecting USE_X_FORWARDED_HOST setting."""
        if get_setting("USE_X_FORWARDED_HOST"):
            forwarded_host = self.headers.get("x-forwarded-host", "")
            if forwarded_host:
                return forwarded_host.split(",")[0].strip()
        return self.headers.get("host", "")

    @property
    def port(self) -> str:
        """Get the request port, respecting USE_X_FORWARDED_PORT setting."""
        if get_setting("USE_X_FORWARDED_PORT"):
            forwarded_port = self.headers.get("x-forwarded-port", "")
            if forwarded_port:
                return forwarded_port.strip()
        host = self.headers.get("host", "")
        if ":" in host:
            return host.rsplit(":", 1)[1]
        if self.scope:
            server = self.scope.get("server")
            if server:
                return str(server[1])
        return "443" if self.is_secure else "80"

    async def json(self):
        """Parse body as JSON.

        Parsed by the SIMD parser, which is the only parser on this path.
        Raises HTTPException(400) on invalid JSON instead of 500.

        An empty request body is not valid JSON (``json.loads("")`` raises),
        so it also yields a 400 rather than silently returning ``None`` — which
        every caller would then trip over with ``None.get(...)`` → 500.
        """
        if self._json is None:
            if not self.body:
                raise HTTPException(400, "Empty request body (expected JSON)")
            try:
                self._json = fast_json_loads(self.body)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(400, "Invalid JSON in request body")
        return self._json

    async def form(self):
        """Parse body as form data (urlencoded or multipart).

        Enforces DATA_UPLOAD_MAX_NUMBER_FIELDS from settings.
        """
        if self._form is None:
            content_type = self.headers.get("content-type", "")
            if "application/x-www-form-urlencoded" in content_type:
                max_fields = get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS")
                # Strict on both layers: raw body bytes that are not UTF-8, and
                # percent-escapes that decode to bytes that are not UTF-8, are
                # the client's error. Replacing them with U+FFFD would hand the
                # handler a value the client never sent.
                try:
                    self._form = parse_query_string(
                        self.body.decode("utf-8"),
                        max_fields or 0,
                    )
                except UnicodeDecodeError as exc:
                    raise HTTPException(
                        400, f"Form body is not valid UTF-8 ({exc.reason})."
                    ) from exc
                except ValueError as exc:
                    raise HTTPException(
                        400, f"Too many form fields. Maximum is {max_fields}."
                    ) from exc
                # Second line of defence over a parser handed no cap.
                if max_fields and self._form:
                    total_fields = sum(
                        len(v) if isinstance(v, list) else 1
                        for v in self._form.values()
                    )
                    if total_fields > max_fields:
                        raise HTTPException(
                            400,
                            f"Too many form fields ({total_fields}). "
                            f"Maximum is {max_fields}.",
                        )
            elif "multipart/form-data" in content_type:
                self._parse_multipart()
            else:
                self._form = {}
        return self._form

    async def files(self) -> UploadedFiles:
        """The multipart body's uploaded files, every one, by field name.

        ``files.get(name)`` (or ``files[name]``) is the one file a single-file
        field sent; two files under that name are refused by name (400), never
        one of them silently kept. ``files.getlist(name)`` is every file sent
        under a name, in order — what ``<input type=file multiple>`` sends.
        Each is an ``UploadedFile`` (``.filename``, ``.content_type``,
        ``.data``, ``.chunks()``).
        """
        if self._files is None:
            content_type = self.headers.get("content-type", "")
            if "multipart/form-data" in content_type:
                self._parse_multipart()
            else:
                self._files = UploadedFiles()
        return self._files

    def _parse_multipart(self):
        """Parse multipart/form-data body using native Zig parser.

        Fast path: if ``_multipart_parts`` is set (pre-parsed by Zig server),
        skip the FFI round-trip entirely. This avoids re-copying the body
        and per-part data through the Python→Zig→Python boundary.
        """
        if self._multipart_parts is not None:
            parts = self._multipart_parts
        else:
            # Slow path: parse via FFI (ASGI, TestClient, non-Zig server)
            content_type = self.headers.get("content-type", "")
            boundary = None
            for part in content_type.split(";"):
                part = part.strip()
                if part.startswith("boundary="):
                    boundary = part[9:].strip('"')
                    break

            if not boundary or not self.body:
                self._form = {}
                self._files = UploadedFiles()
                return

            body = (
                self.body
                if isinstance(self.body, bytes)
                else self.body.encode("latin-1")
            )
            try:
                parts = _parse_multipart(body, boundary)
            except UnicodeDecodeError as exc:
                # A part's name, filename or content type is read as strict
                # UTF-8 by the parser. UnicodeDecodeError is a ValueError, so
                # without this arm it was reported as the part cap below.
                raise HTTPException(
                    400, f"Multipart part header is not valid UTF-8 ({exc.reason})."
                ) from exc
            except ValueError as exc:
                # The native parser stops at the part cap set from settings.
                raise HTTPException(
                    400,
                    "Too many form fields. Maximum is "
                    f"{get_setting('DATA_UPLOAD_MAX_NUMBER_FIELDS')}.",
                ) from exc

        form = {}
        # Every file part is kept, in the order sent: a name repeated by
        # ``<input type=file multiple>`` is several files, and keeping only
        # the last one threw the rest away without a word. Which reader may
        # take several is the reader's declaration (``UploadedFiles.get``
        # refuses a repeat; ``getlist`` takes them all).
        files: dict[str, list[UploadedFile]] = {}
        mem_threshold = int(get_setting("FILE_UPLOAD_MAX_MEMORY_SIZE"))
        # None: no per-file limit (the setting's `none`).
        max_file_size = get_setting("FILE_UPLOAD_MAX_SIZE")
        # Any exit that raises mid-parse (per-file 413, field/file-count limits,
        # os.write ENOSPC, or task cancellation) must NOT orphan the temp files
        # already spilled to disk for earlier parts. mkstemp files are not
        # auto-deleted, so unlink every spilled UploadedFile before propagating.
        try:
            for name, filename, ct, data in parts:
                if filename is not None:
                    if max_file_size is not None and len(data) > max_file_size:
                        raise HTTPException(
                            413,
                            f"File '{filename}' ({len(data)} bytes) exceeds FILE_UPLOAD_MAX_SIZE ({max_file_size}).",
                        )
                    if len(data) > mem_threshold:
                        # Spill to temp file
                        temp_dir = str(get_setting("FILE_UPLOAD_TEMP_DIR")) or None
                        fd, temp_path = _tempfile.mkstemp(
                            dir=temp_dir, prefix="hyper_upload_"
                        )
                        try:
                            os.write(fd, data)
                        except BaseException:
                            # ENOSPC / cancellation before the UploadedFile owns
                            # this path — reclaim it here (it is not yet in
                            # ``files``, so the outer handler won't see it).
                            _unlink_quiet(temp_path)
                            raise
                        finally:
                            os.close(fd)
                        upload = UploadedFile(
                            filename=filename,
                            content_type=ct,
                            _path=temp_path,
                            _size=len(data),
                        )
                    else:
                        upload = UploadedFile(
                            filename=filename,
                            content_type=ct,
                            _data=data,
                        )
                    files.setdefault(name, []).append(upload)
                else:
                    # A text field is held to what an urlencoded body is held
                    # to: bytes that are not UTF-8 are the client's error, and
                    # replacing them with U+FFFD would hand the handler a value
                    # the client never sent. A file part stays bytes.
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        # bounded: the name is echoed cut to a fixed length
                        shown = name[:_ECHO_NAME_CHARS]
                        raise HTTPException(
                            400,
                            f"Form field {shown!r} is not valid UTF-8 ({exc.reason}).",
                            errors={shown: [f"Not valid UTF-8 ({exc.reason})"]},
                        ) from exc
                    form.setdefault(name, []).append(text)

            # Enforce DATA_UPLOAD_MAX_NUMBER_FIELDS
            max_fields = get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS")
            if max_fields and form:
                total_fields = sum(
                    len(v) if isinstance(v, list) else 1 for v in form.values()
                )
                if total_fields > max_fields:
                    raise HTTPException(
                        400,
                        f"Too many form fields ({total_fields}). Maximum is {max_fields}.",
                    )

            # Enforce DATA_UPLOAD_MAX_NUMBER_FILES — over every file sent, not
            # over the names they were sent under.
            max_files = get_setting("DATA_UPLOAD_MAX_NUMBER_FILES")
            file_count = sum(len(sent) for sent in files.values())
            if max_files and file_count > max_files:
                raise HTTPException(
                    400,
                    f"Too many uploaded files ({file_count}). Maximum is {max_files}.",
                )
        except BaseException:
            for sent in files.values():
                for spilled in sent:
                    spilled.cleanup()
            raise

        self._form = form
        self._files = UploadedFiles(files)

    @property
    def content_type(self):
        return self.headers.get("content-type", "")

    @property
    def cookies(self):
        """Parse the Cookie header with the shared hardened parser.

        `hyperdjango.native.parse_cookies` already degrades a hostile or
        non-UTF-8 header to a best-effort split instead of raising, so reading
        req.cookies can never 500 a request. The WebSocket handshake reads its
        cookies through the same function, which is what keeps a session cookie
        parsed identically on both protocols.

        The COUNT is bounded even so. Degrading instead of raising keeps a
        hostile header from ending the request, but it does not stop one header
        from becoming a dict of a hundred thousand names — every one of them a
        str this process allocated because a client sent a semicolon. A cookie
        header carrying more than ``REQUEST_MAX_COOKIES`` names is refused,
        because no browser sends one and nothing downstream can use it.
        """
        if self._cookies is None:
            cookie_header = self.headers.get("cookie", "")
            if not cookie_header:
                self._cookies = {}
            else:
                # Counted from the separators, before the parse that would
                # allocate a name and a value for each of them.
                bounded_int(
                    cookie_header.count(";") + 1,
                    name="cookie",
                    lo=1,
                    hi=max_cookies(),
                )
                self._cookies = parse_cookies(cookie_header)
        return self._cookies

    @property
    def is_json(self):
        return "json" in self.content_type

    def __repr__(self):
        return f"Request({self.method} {self.path})"

    @classmethod
    def from_asgi(cls, scope, body=b""):
        """Create a Request from an ASGI scope."""
        # Drop header names containing '_'. HTTP headers use '-', and most
        # servers map both '-' and '_' to the same env var, letting an attacker
        # spoof X-Forwarded-For via X_Forwarded_For.
        # Bound the COUNT before decoding any of them. The ASGI server handed
        # us a list it built from the wire, and nothing in this process chose
        # its length: a hundred thousand headers are a hundred thousand decoded
        # str keys and values, and a dict of them, before a handler ever runs.
        # Checking the raw list means none of that happens.
        raw_headers = scope.get("headers", [])
        bounded_len(raw_headers, name="headers", hi=max_headers())

        headers = {}
        for key, value in raw_headers:
            name = key.decode("latin-1")
            if "_" in name:
                continue
            headers[name] = value.decode("latin-1")

        return cls(
            method=scope.get("method", "GET"),
            path=scope.get("path", "/"),
            headers=headers,
            query_string=scope.get("query_string", b"").decode("latin-1"),
            body=body,
            path_params=scope.get("path_params", {}),
            scope=scope,
        )


def _declared_charset(content_type: str) -> str:
    """The ``charset`` parameter of a Content-Type value, ``utf-8`` if none.

    Parameters follow the media type after ``;``; the name is
    case-insensitive and the value may be quoted (RFC 9110 section 8.3.1).
    """
    for param in content_type.split(";")[1:]:
        name, sep, value = param.partition("=")
        if sep and name.strip().lower() == "charset":
            return value.strip().strip('"').strip()
    return "utf-8"


def _unlink_quiet(path: str | None) -> None:
    """Best-effort unlink of a spilled temp path. Idempotent, never raises."""
    if path is None:
        return
    # Best-effort: temp-file cleanup — the file may already be gone or its dir
    # removed; a failed unlink must never propagate.
    with contextlib.suppress(OSError):
        Path(path).unlink()


@dataclass(slots=True)
class UploadedFile:
    """A file uploaded via multipart/form-data.

    Supports three storage modes transparently:

    1. **Memory** — small files (< ``FILE_UPLOAD_MAX_MEMORY_SIZE``).
       ``.data`` returns bytes directly.
    2. **Disk spill** — larger files written to temp files.
       ``.data`` reads from disk. ``.path`` gives the temp file path.
    3. **Streaming** — for pass-through proxying.
       ``.data`` raises ValueError. Use ``.chunks()`` to iterate.

    All modes support ``.chunks(chunk_size)`` for streaming reads::

        async for chunk in uploaded.chunks():
            await s3.write(chunk)
    """

    filename: str
    content_type: str
    _data: bytes | None = None
    _path: str | None = None
    _size: int = 0

    @property
    def data(self) -> bytes:
        """Full file content. Reads from disk if spilled."""
        if self._data is not None:
            return self._data
        if self._path is not None:
            return Path(self._path).read_bytes()
        raise ValueError(
            "Streaming file — use chunks() or save the stream before accessing .data"
        )

    @property
    def size(self) -> int:
        """File size in bytes."""
        if self._data is not None:
            return len(self._data)
        return self._size

    @property
    def path(self) -> str | None:
        """Temp file path (disk-spill mode), or None for in-memory."""
        return self._path

    @property
    def in_memory(self) -> bool:
        """True if file data is in memory (not spilled to disk)."""
        return self._data is not None

    async def chunks(self, chunk_size: int = 0) -> AsyncIterator[bytes]:
        """Stream file content in chunks. Works for all three modes.

        Default chunk_size reads ``STREAM_BODY_CHUNK_SIZE`` from settings.
        """
        if chunk_size == 0:
            chunk_size = int(get_setting("STREAM_BODY_CHUNK_SIZE"))
        if self._data is not None:
            for i in range(0, len(self._data), chunk_size):
                yield self._data[i : i + chunk_size]
        elif self._path is not None:
            with Path(self._path).open("rb") as f:
                while True:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk

    def cleanup(self) -> None:
        """Delete the backing temp file if this upload spilled to disk.

        Idempotent and best-effort: safe to call any number of times and never
        raises. After cleanup the on-disk data is gone, so ``.data``/``.chunks``
        for a spilled file are unreadable.

        Disk-spill temp files are created via ``mkstemp`` and are NOT
        auto-deleted by the OS, so a normally-consumed upload's temp file is
        reclaimed either by an explicit ``cleanup()``/``close()`` call once the
        handler is done with it, or as a best-effort backstop when this
        ``UploadedFile`` is garbage-collected (see ``__del__``).
        """
        path = self._path
        if path is not None:
            # Clear first so a concurrent/re-entrant call is a no-op and .data
            # cannot resurrect a path we are about to unlink.
            self._path = None
            _unlink_quiet(path)

    def close(self) -> None:
        """Alias for :meth:`cleanup` — release the backing temp file."""
        self.cleanup()

    def __del__(self) -> None:
        # Best-effort backstop: reclaim a spilled temp file on GC even if the
        # caller never called cleanup()/close(). Never raises out of __del__.
        self.cleanup()

    def __repr__(self) -> str:
        mode = (
            "memory" if self._data is not None else "disk" if self._path else "stream"
        )
        return f"UploadedFile({self.filename!r}, {self.size} bytes, {mode})"


@dataclass(slots=True, init=False)
class UploadedFiles:
    """A multipart body's uploaded files: every file part, in the order sent,
    grouped by the field name it was sent under.

    One rule, the one form fields follow (``body.split_form_fields``): a reader
    that takes one file asks ``get(name)`` / ``files[name]`` and is refused by
    name when the body sent more than one under that name, rather than handed
    one of them; a reader that takes several (``<input type=file multiple>``)
    asks ``getlist(name)``. ``len()``, iteration and ``in`` are over field
    names; ``all()`` is every file.
    """

    by_name: dict[str, list[UploadedFile]]

    def __init__(self, by_name: dict[str, list[UploadedFile]] | None = None) -> None:
        # Written, not generated: one is built per multipart request, and a
        # generated constructor reads its default factory from a closure cell
        # every thread shares.
        self.by_name = {} if by_name is None else by_name

    def getlist(self, name: str) -> list[UploadedFile]:
        """Every file sent under ``name``, in order; empty when none was."""
        return list(self.by_name.get(name, ()))

    def get(
        self, name: str, default: UploadedFile | None = None
    ) -> UploadedFile | None:
        """The one file sent under ``name``, or ``default`` when none was.

        Raises:
            HTTPException: 400 naming the field when more than one file was
                sent under it — a single-file reader keeps none of them.
        """
        sent = self.by_name.get(name)
        if not sent:
            return default
        if len(sent) > 1:
            # bounded: the name is echoed cut to a fixed length
            shown = name[:_ECHO_NAME_CHARS]
            message = f"Expected one file, got {len(sent)}"
            raise HTTPException(
                400,
                f"Upload field {shown!r}: {message}.",
                errors={shown: [message]},
            )
        return sent[0]

    def all(self) -> list[UploadedFile]:
        """Every file in the body, grouped by name in the order names first appeared."""
        return [upload for sent in self.by_name.values() for upload in sent]

    def __getitem__(self, name: str) -> UploadedFile:
        upload = self.get(name)
        if upload is None:
            raise KeyError(name)
        return upload

    def __contains__(self, name: object) -> bool:
        return name in self.by_name

    def __iter__(self):
        return iter(self.by_name)

    def __len__(self) -> int:
        return len(self.by_name)


class CaseInsensitiveDict(dict):
    """Dict with case-insensitive key access."""

    def __init__(self, data=None, **kwargs):
        # Lower-case every key up front, then hand the pairs to dict.__init__
        # (a single C-level bulk insert). This skips N Python-level __setitem__
        # calls — each of which would re-lower an already-lowered key — and is
        # ~40% faster than the per-key loop on a typical 12-header request.
        # Result is identical: last value wins on case-colliding keys.
        # The base is named, never reached through super(): a zero-argument
        # super() loads the method's __class__ closure cell on every call, and
        # a closure cell is one shared object every thread references — the
        # header get through super() measured four per cent of the machine's
        # control on twenty-four threads, the explicit base call the control.
        if data:
            if isinstance(data, dict):
                dict.__init__(self, [(k.lower(), v) for k, v in data.items()])
            else:
                dict.__init__(self, [(k.lower(), v) for k, v in data])
        else:
            dict.__init__(self)
        if kwargs:
            for k, v in kwargs.items():
                self[k] = v

    @classmethod
    def _adopt_lowercased(cls, d):
        """Adopt an ALREADY-lowercased mapping as backing — no per-key re-lower.

        Contract: every key in ``d`` is already lowercase. The native Zig server
        lowercases HTTP header names (an ASCII byte op — header field-names are
        ASCII tokens, so this equals ``str.lower()``) in the request arena before
        building the dict it hands to ``_wrap_handler_for_zig``. That makes the
        per-key ``k.lower()`` in ``__init__`` pure waste, and rebuilding the dict
        Python-side (the ``.enhanced`` path did this on every request) redundant.

        This bulk-copies the pairs at the C level (``dict.update`` bypasses the
        overridden ``__setitem__``, so nothing is re-lowered) into a fresh
        instance. ONLY the trusted native path may use this: a caller whose keys
        are not already lowercase must go through ``__init__`` (the default), or
        case-insensitive lookups would miss.
        """
        inst = cls.__new__(cls)
        dict.update(inst, d)
        return inst

    def __setitem__(self, key, value):
        dict.__setitem__(self, key.lower(), value)

    def __getitem__(self, key):
        return dict.__getitem__(self, key.lower())

    def __contains__(self, key):
        return dict.__contains__(self, key.lower())

    def get(self, key, default=None):
        return dict.get(self, key.lower(), default)


# Every class this module defines is built per request — `Request` once,
# `CaseInsensitiveDict` once inside it, and `UploadedFile` once per uploaded
# part — and pinning each of them takes their type machinery off that path.
# A class is read three ways on this path and only one of them is visible in
# the source: instantiating it, `isinstance` against it (which, when the answer
# is False, walks the argument's whole `__mro__`), and any attribute read that
# misses the instance and falls through to the class dict. All three read
# objects fixed when the class statement finished; on the free-threaded
# interpreter an unpinned one of those costs a contended reference count per
# read. These classes live for the process by construction — they are
# module-level class statements — so the pin adds no lifetime.
pin_class(Request)
pin_class(UploadedFile)
pin_class(UploadedFiles)
pin_class(CaseInsensitiveDict)
