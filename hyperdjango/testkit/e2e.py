"""End-to-end HTTP/WebSocket primitives for driving a live app server.

Provides:
- :class:`AppRunner`: starts a Zig HTTP server subprocess with threaded output
  streaming, waits for it to accept connections and report readiness, and tears
  it down cleanly.
- :class:`Session`: a cookie-persisting HTTP client (CSRF double-submit aware).
- :class:`E2EResponse` plus ``http_get`` / ``http_post`` / ``http_put`` /
  ``http_delete``, ``sse_post``, and ``build_multipart``.

All output from the server process is captured and printed to stderr in real
time via background threads (required because Zig worker threads write to
different file descriptors than Python).

The suite-local port registry ``TEST_PORTS`` is NOT part of this module; it
lives in ``scripts/e2e_helper.py`` alongside the seed-credential constants.
"""

import ast
import atexit
import base64
import contextlib
import errno
import fcntl
import hashlib
import http.client
import json
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.backoff import exponential
from hyperdjango.conf import resolve_database_url
from hyperdjango.digits import ascii_digits
from hyperdjango.procsignal import (
    ProcessFacts,
    kill_reclaimed_listener,
    stop_owned_group,
)
from hyperdjango.testkit.dbsetup import file_budget_seconds
from hyperdjango.testkit.reads import (
    EXCERPT_CHARS,
    E2EContractError,
    JSONObject,
    parse_json_list,
    parse_json_object,
)
from hyperdjango.testkit.reads import field as read_field
from hyperdjango.threadstart import platform_thread
from hyperdjango.types import JSONValue

# The follower frame lives with the clock it moves; that module needs the
# native extension, which a runner that never moves a clock does not.
lazy from hyperdjango.testkit.clock import offset_frame, read_frame

# The checkout this harness belongs to. Every server AppRunner starts runs with
# this as its working directory, which is what distinguishes a stale server this
# run may reclaim from a live one belonging to a sibling worktree.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# Ceiling for HYPER_TEST_PORT_OFFSET: the highest reserved base port is under
# 20000, so this keeps every shifted port inside the 16-bit range.
_MAX_PORT_OFFSET = 40000

# A linked git worktree (its `.git` is a FILE pointing at the main repository)
# runs its suites beside the main checkout and beside other worktrees — agents
# work in them concurrently. Each gets its own band of the reserved ports by
# default, chosen from its path, so their servers do not meet on one number.
# The reserved bases span 18100–19990, so a band is 2000 wide; bands 1..14
# (offsets 2000..28000) keep every shifted port below 49152, where the
# kernel's ephemeral range starts on macOS and Linux's default, so a band can
# never collide with an outgoing connection's local port. Two worktrees whose
# paths hash to the same band still meet, and the port-ownership check
# (PortHeldElsewhereError) names it; HYPER_TEST_PORT_OFFSET overrides.
_WORKTREE_BAND_WIDTH = 2000
_WORKTREE_BANDS = 14

# Runs on one host that both choose a band hold it by lease: an exclusive
# flock on ``<root>/<offset>.lock`` taken when the band is chosen and held for
# the life of the runner process. Probing for foreign listeners alone cannot
# separate two runs started together — neither has bound anything yet, both
# see the same clear band, and the second one's servers then meet the first's
# on every port. ``BANDS_DIR_ENV`` gives a test its own lease directory.
BANDS_DIR_ENV = "HYPER_TEST_BANDS_DIR"
DEFAULT_BANDS_ROOT = Path.home() / ".hyper-test-bands"


def _worktree_default_offset() -> int:
    """This checkout's default port band: 0 for the main checkout, a band
    derived from the worktree path for a linked worktree."""
    if not (_REPO_ROOT / ".git").is_file():
        return 0
    band = zlib.crc32(str(_REPO_ROOT).encode("utf-8")) % _WORKTREE_BANDS
    return _WORKTREE_BAND_WIDTH * (band + 1)


# Track all AppRunner instances for atexit cleanup
_active_runners: list[AppRunner] = []

# Connect-time transients under full-suite pressure: the OS ephemeral-port
# range and accept queues are shared by every parallel test, so a client
# connect can fail with EADDRNOTAVAIL ("Can't assign requested address") /
# EADDRINUSE from TIME_WAIT churn, or ECONNREFUSED / EAGAIN from a
# momentarily full accept queue. None of these mean the server is broken —
# they clear as ports and queue slots recycle. The deadline mirrors the
# framework's own policy for this exact class (serviceclient's
# _LOCAL_RESOURCE_RETRY_DEADLINE); a shorter local budget is what let this
# class keep resurfacing per-file.
CONNECT_RETRY_DEADLINE_S = 30.0

# How long a stopped server's output readers may take to reach EOF. They end
# the moment its pipes close; longer means a process it started still holds one.
READER_JOIN_S = 10.0
CONNECT_RETRY_BACKOFF_S = 0.05
_TRANSIENT_CONNECT_ERRNOS = frozenset(
    {
        errno.EADDRNOTAVAIL,
        errno.EADDRINUSE,
        errno.ECONNREFUSED,
        errno.EAGAIN,
    }
)


def connect_with_retry(
    host: str,
    port: int,
    timeout: float = 5.0,
    deadline_s: float = CONNECT_RETRY_DEADLINE_S,
) -> socket.socket:
    """Open a TCP connection, waiting out connect-time local-resource
    exhaustion — the ONE retry policy every test client shares.

    Returns the connected socket. Re-raises the underlying OSError once the
    deadline elapses, so a genuinely-down server still fails (and fails with
    the real errno), rather than being masked by retries.
    """
    deadline = time.monotonic() + deadline_s
    failures = 0
    while True:
        try:
            return socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            if exc.errno not in _TRANSIENT_CONNECT_ERRNOS:
                raise
            if time.monotonic() >= deadline:
                raise
            failures += 1
            time.sleep(exponential(failures, first=CONNECT_RETRY_BACKOFF_S, cap=0.5))


def _cleanup_all_runners():
    """Kill all server subprocesses on interpreter exit.

    This catches cases where a test script crashes without reaching
    AppRunner.__exit__. Without this, Zig server processes become
    zombies holding ports indefinitely.
    """
    for runner in list(_active_runners):
        runner.stop()
    _active_runners.clear()


atexit.register(_cleanup_all_runners)


@dataclass
class E2EResponse:
    status: int
    headers: dict[str, str]
    body: str
    # Every Set-Cookie value the response carried, in order. ``headers`` is a
    # flat name→value dict, so a response setting BOTH a session and a CSRF
    # cookie would keep only the last one there; the list is the authority
    # ``cookies`` parses, and the dict stays for header assertions.
    set_cookies: list[str] = field(default_factory=list)
    # The request that produced this response, named in every strict-read
    # failure so a contract error says which call broke.
    method: str = ""
    url: str = ""

    @property
    def json(self) -> dict | list:
        return json.loads(self.body)

    @property
    def context(self) -> str:
        """``METHOD url -> status``: the request a strict read names."""
        return f"{self.method} {self.url} -> {self.status}"

    def _contract(self, error: E2EContractError) -> E2EContractError:
        error.context = self.context
        return error

    def object(self) -> JSONObject:
        """The body as a JSON object, whatever the status; a body that is not
        a JSON object raises :class:`E2EContractError` naming the request."""
        try:
            return parse_json_object(self.body)
        except E2EContractError as error:
            raise self._contract(error) from error.__cause__

    def expect(self, *statuses: int) -> JSONObject:
        """The body as a JSON object, once the status is one of ``statuses``.

        A different status, or a body that is not a JSON object, raises
        :class:`E2EContractError` naming the request, the status and the
        body: the read that required the answer fails, not a later check."""
        if self.status not in statuses:
            wanted = " or ".join(str(s) for s in statuses)
            raise E2EContractError(
                "",
                f"status {wanted}",
                f"status {self.status}",
                self.body[:EXCERPT_CHARS],
                self.context,
            )
        return self.object()

    def expect_list(self, *statuses: int) -> list[JSONValue]:
        """The body as a JSON list, once the status is one of ``statuses``."""
        if self.status not in statuses:
            wanted = " or ".join(str(s) for s in statuses)
            raise E2EContractError(
                "",
                f"status {wanted}",
                f"status {self.status}",
                self.body[:EXCERPT_CHARS],
                self.context,
            )
        try:
            return parse_json_list(self.body)
        except E2EContractError as error:
            raise self._contract(error) from error.__cause__

    def field[T: (str, int, float, bool)](self, path: str, kind: type[T]) -> T:
        """The required scalar at ``path`` of the body (whatever the status);
        see :func:`hyperdjango.testkit.reads.field`."""
        body = self.object()
        try:
            return read_field(body, path, kind)
        except E2EContractError as error:
            raise self._contract(error) from None

    @property
    def cookies(self) -> dict[str, str]:
        """Every cookie the response set, name → value."""
        result: dict[str, str] = {}
        raw_values = self.set_cookies
        if not raw_values:
            single = self.headers.get("set-cookie", "")
            raw_values = [single] if single else []
        for raw in raw_values:
            # set-cookie: name=value; Path=/; ...
            pair = raw.split(";")[0]
            if "=" in pair:
                k, v = pair.split("=", 1)
                result[k.strip()] = v.strip()
        return result

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 400


class Session:
    """HTTP session that persists cookies across requests.

    Usage:
        s = Session(base_url="http://localhost:8000")
        s.get("/login")          # sets CSRF cookie
        s.post("/login", ...)    # sends CSRF cookie, captures session cookie
        s.get("/dashboard")      # sends session + CSRF cookies
    """

    def __init__(self, base_url: str = ""):
        self.base_url = base_url.rstrip("/")
        self.cookie_jar: dict[str, str] = {}

    def _merge_cookies(self, response: E2EResponse) -> None:
        """Add every cookie the response set to the jar."""
        self.cookie_jar.update(response.cookies)

    def _cookie_header(self) -> str:
        """Build Cookie header from jar."""
        return "; ".join(f"{k}={v}" for k, v in self.cookie_jar.items())

    def _headers(
        self, extra: dict[str, str] | None = None, include_csrf: bool = False
    ) -> dict[str, str]:
        h = dict(extra or {})
        cookie = self._cookie_header()
        if cookie:
            h["Cookie"] = cookie
        # For non-GET requests, include CSRF token as header (double-submit pattern)
        if include_csrf and "csrftoken" in self.cookie_jar:
            h["X-CSRFToken"] = self.cookie_jar["csrftoken"]
        return h

    def get(self, path: str, headers: dict[str, str] | None = None) -> E2EResponse:
        r = http_get(f"{self.base_url}{path}", headers=self._headers(headers))
        self._merge_cookies(r)
        return r

    def head(self, path: str, headers: dict[str, str] | None = None) -> E2EResponse:
        """``HEAD`` — the status and headers a ``GET`` would answer, no body."""
        r = _http_request(
            "HEAD", f"{self.base_url}{path}", headers=self._headers(headers)
        )
        self._merge_cookies(r)
        return r

    def post(
        self,
        path: str,
        body: str | bytes | dict | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> E2EResponse:
        r = http_post(
            f"{self.base_url}{path}",
            body=body,
            content_type=content_type,
            headers=self._headers(headers, include_csrf=True),
        )
        self._merge_cookies(r)
        return r

    def submit_form(self, path: str, fields: dict[str, str]) -> E2EResponse:
        """POST ``fields`` exactly as a browser submits an HTML form: the
        session's cookies and a urlencoded body, and NO script-added header —
        no ``X-CSRFToken`` echoed from the cookie. A page's CSRF token reaches
        the server only if the form carries it as a field, which is what a
        server-rendered form must survive; :meth:`post` adds the header the way
        a script would, and so cannot see a form the CSRF layer refuses."""
        r = http_post(
            f"{self.base_url}{path}",
            body=urllib.parse.urlencode(fields),
            content_type="application/x-www-form-urlencoded",
            headers=self._headers(None, include_csrf=False),
        )
        self._merge_cookies(r)
        return r

    def put(
        self,
        path: str,
        body: str | bytes | dict | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> E2EResponse:
        r = http_put(
            f"{self.base_url}{path}",
            body=body,
            content_type=content_type,
            headers=self._headers(headers, include_csrf=True),
        )
        self._merge_cookies(r)
        return r

    def patch(
        self,
        path: str,
        body: str | bytes | dict | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> E2EResponse:
        r = _http_request(
            "PATCH",
            f"{self.base_url}{path}",
            body=body,
            content_type=content_type,
            headers=self._headers(headers, include_csrf=True),
        )
        self._merge_cookies(r)
        return r

    def post_multipart(
        self,
        path: str,
        fields: dict[str, MultipartValue | list[tuple[str, bytes, str]]],
        headers: dict[str, str] | None = None,
    ) -> E2EResponse:
        """POST multipart/form-data with file upload support."""
        body, ct = build_multipart(fields)
        r = _http_request(
            "POST",
            f"{self.base_url}{path}",
            body=body,
            content_type=ct,
            headers=self._headers(headers, include_csrf=True),
        )
        self._merge_cookies(r)
        return r

    def delete(self, path: str, headers: dict[str, str] | None = None) -> E2EResponse:
        r = http_delete(
            f"{self.base_url}{path}",
            headers=self._headers(headers, include_csrf=True),
        )
        self._merge_cookies(r)
        return r

    def websocket(
        self,
        path: str,
        timeout: float = 5.0,
        headers: dict[str, str] | None = None,
    ) -> WSClient:
        """Open a WebSocket to ``path`` carrying this session's cookies (and
        ``headers``: an API key a script presents)."""
        parsed = urllib.parse.urlsplit(self.base_url)
        return WSClient.connect(
            parsed.hostname or "127.0.0.1",
            parsed.port or 80,
            path,
            cookies=self._cookie_header(),
            headers=headers,
            timeout_seconds=timeout,
        )

    def sse(
        self,
        path: str,
        *,
        last_event_id: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> SseReader:
        """Open a server-sent events stream at ``path`` carrying this
        session's cookies (and ``Last-Event-ID`` to resume)."""
        extra = {} if last_event_id is None else {"Last-Event-ID": last_event_id}
        return SseReader.open(
            f"{self.base_url}{path}",
            self._headers(extra),
            timeout_seconds=timeout_seconds,
        )


@dataclass(frozen=True, slots=True)
class SseEvent:
    """One server-sent event as received: its ``event`` (``message`` when
    unnamed), ``id`` (empty when none) and ``data`` (its data lines joined)."""

    event: str
    id: str
    data: str


def _dechunk(body: bytes) -> bytes:
    """The payload of every COMPLETE chunk of a chunked body so far."""
    out: list[bytes] = []
    at = 0
    while True:
        end = body.find(b"\r\n", at)
        if end < 0:
            break
        size = int(body[at:end].split(b";", 1)[0] or b"0", 16)
        if size == 0 or end + 2 + size + 2 > len(body):
            break
        out.append(body[end + 2 : end + 2 + size])
        at = end + 2 + size + 2
    return b"".join(out)


def parse_sse(text: str) -> list[SseEvent]:
    """The complete events of an SSE body (an event ends at a blank line)."""
    events: list[SseEvent] = []
    for block in text.replace("\r\n", "\n").split("\n\n")[:-1]:
        name, ident, data = "message", "", []
        for line in block.split("\n"):
            key, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if key == "event":
                name = value
            elif key == "id":
                ident = value
            elif key == "data":
                data.append(value)
        if data or ident or name != "message":
            events.append(SseEvent(name, ident, "\n".join(data)))
    return events


class SseReader:
    """An open server-sent events stream, read on a platform thread.

    ``status`` and ``headers`` are the response's; :meth:`events` is every
    complete event received so far (decoded from a chunked body); wait for
    one with :func:`~hyperdjango.testkit.determinism.wait_until` on
    ``lambda: reader.first("book.watch")``. Close it (or use ``with``) to
    end the stream — the server sees the connection go."""

    def __init__(
        self, sock: socket.socket, status: int, headers: dict[str, str], rest: bytes
    ) -> None:
        self.sock = sock
        self.status = status
        self.headers = headers
        self._body = bytearray(rest)
        self._chunked = headers.get("transfer-encoding", "").lower() == "chunked"
        self._closed = False
        self._thread = platform_thread(self._read, name="testkit.sse-reader")
        self._thread.start()

    @classmethod
    def open(
        cls, url: str, headers: dict[str, str], *, timeout_seconds: float = 10.0
    ) -> SseReader:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        sock = socket.create_connection((host, port), timeout=timeout_seconds)
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Accept: text/event-stream\r\n{lines}\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        raw_head, _, rest = head.partition(b"\r\n\r\n")
        status_line, *header_lines = raw_head.decode("latin-1").split("\r\n")
        parts = status_line.split(" ")
        status = int(parts[1]) if len(parts) > 1 and ascii_digits(parts[1]) else 0
        parsed_headers = {
            k.strip().lower(): v.strip()
            for k, _, v in (h.partition(":") for h in header_lines)
        }
        # Past the head, reads wait in short slices so close() is prompt.
        sock.settimeout(0.5)
        return cls(sock, status, parsed_headers, rest)

    def _read(self) -> None:
        while not self._closed:
            try:
                chunk = self.sock.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                return
            if not chunk:
                return
            self._body.extend(chunk)

    def events(self) -> list[SseEvent]:
        body = bytes(self._body)
        payload = _dechunk(body) if self._chunked else body
        return parse_sse(payload.decode("utf-8", errors="replace"))

    def first(self, event: str) -> SseEvent | None:
        """The first event named ``event`` received so far, or None."""
        return next((e for e in self.events() if e.event == event), None)

    def close(self) -> None:
        self._closed = True
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self._thread.join()

    def __enter__(self) -> SseReader:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


_WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@dataclass(slots=True)
class WSClient:
    """A minimal RFC 6455 client for driving a live server's WebSockets.

    Masked text frames out, JSON text frames in, pings answered, and the
    server's close frame recorded: ``close_code`` holds the code the server
    closed with (None while open), so a test can assert a refusal's code.
    """

    sock: socket.socket
    status_code: int
    connected: bool
    close_code: int | None = None
    _buffer: bytes = b""

    @classmethod
    def connect(
        cls,
        host: str,
        port: int,
        path: str,
        *,
        cookies: str = "",
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 5.0,
    ) -> WSClient:
        sock = socket.create_connection((host, port), timeout=timeout_seconds)
        sock.settimeout(timeout_seconds)
        key = base64.b64encode(os.urandom(16)).decode()
        cookie_header = f"Cookie: {cookies}\r\n" if cookies else ""
        # Further handshake headers (an API key in Authorization), each one
        # line; the caller's own values, never a header the handshake owns.
        cookie_header += "".join(
            f"{name}: {value}\r\n" for name, value in (headers or {}).items()
        )
        sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"{cookie_header}\r\n"
            ).encode()
        )
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed during the handshake")
            response += chunk
        head, rest = response.split(b"\r\n\r\n", 1)
        status = int(head.split(b"\r\n", 1)[0].split(b" ")[1])
        accept = base64.b64encode(
            hashlib.sha1(key.encode() + _WS_MAGIC, usedforsecurity=False).digest()
        )
        if status == 101 and accept not in head:
            raise ConnectionError("server answered 101 without the key's accept")
        client = cls(sock=sock, status_code=status, connected=status == 101)
        client._buffer = rest
        if status != 101:
            sock.close()
        return client

    def _frame(self, opcode: int, payload: bytes) -> bytes:
        mask = os.urandom(4)
        frame = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", length))
        frame.extend(mask)
        frame.extend(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bytes(frame)

    def send_text(self, text: str) -> None:
        self.sock.sendall(self._frame(0x1, text.encode()))

    def send_json(self, data: JSONValue) -> None:
        self.send_text(json.dumps(data))

    def _read(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed")
            self._buffer += chunk
        result, self._buffer = self._buffer[:n], self._buffer[n:]
        return result

    def recv_json(self, timeout: float = 5.0) -> JSONValue | None:
        """The next JSON text frame; None on timeout or once the server closed."""
        if not self.connected:
            return None
        self.sock.settimeout(timeout)
        try:
            while True:
                header = self._read(2)
                opcode = header[0] & 0x0F
                length = header[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._read(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._read(8))[0]
                payload = self._read(length)
                if opcode == 0x1:
                    return json.loads(payload)
                if opcode == 0x8:
                    self.connected = False
                    self.close_code = (
                        struct.unpack("!H", payload[:2])[0]
                        if len(payload) >= 2
                        else 1005
                    )
                    return None
                if opcode == 0x9:
                    self.sock.sendall(self._frame(0xA, payload))
        except TimeoutError, ConnectionError:
            return None

    def recv_until(
        self, match: Callable[[JSONValue], bool], timeout: float = 5.0
    ) -> JSONValue | None:
        """The first JSON frame ``match`` accepts within ``timeout``, else None."""
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            frame = self.recv_json(timeout=left)
            if frame is None:
                return None
            if match(frame):
                return frame
        return None

    def close(self) -> None:
        if self.connected:
            with contextlib.suppress(OSError):
                self.sock.sendall(self._frame(0x8, struct.pack("!H", 1000)))
            self.connected = False
        with contextlib.suppress(OSError):
            self.sock.close()


type MultipartValue = str | bytes | tuple[str, bytes, str]


def build_multipart(
    fields: dict[str, MultipartValue | list[tuple[str, bytes, str]]],
) -> tuple[bytes, str]:
    """Build a multipart/form-data body.

    fields values can be:
    - str: plain text field
    - bytes: raw binary field
    - tuple (filename, content_bytes, content_type): file upload field
    - a list of such tuples: several files under one name, one part each and
      in order — what ``<input type=file multiple>`` sends

    Returns (body_bytes, content_type_header).
    """
    boundary = f"----HyperTestBoundary{os.getpid()}"
    parts: list[bytes] = []
    pairs: list[tuple[str, MultipartValue]] = []
    for name, sent in fields.items():
        if isinstance(sent, list):
            pairs.extend((name, one) for one in sent)
        else:
            pairs.append((name, sent))
    for name, value in pairs:
        if isinstance(value, tuple):
            filename, content, ct = value
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ct}\r\n\r\n".encode()
                + content
                + b"\r\n"
            )
        elif isinstance(value, bytes):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                + value
                + b"\r\n"
            )
        else:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode()
            )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    ct = f"multipart/form-data; boundary={boundary}"
    return body, ct


def sse_post(
    url: str,
    body: dict | str | bytes,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, list[str]]:
    """POST to an SSE endpoint and collect data lines via raw socket.

    Returns (status_code, list_of_data_lines).
    http.client can't read chunked SSE, so we use raw socket.
    """
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    send_headers = dict(headers or {})
    if isinstance(body, dict):
        send_body = json.dumps(body).encode()
        send_headers.setdefault("Content-Type", "application/json")
    elif isinstance(body, str):
        send_body = body.encode()
    else:
        send_body = body

    send_headers["Host"] = f"{host}:{port}"
    send_headers["Content-Length"] = str(len(send_body))
    send_headers["Connection"] = "close"
    send_headers["Accept"] = "text/event-stream"

    header_lines = "".join(f"{k}: {v}\r\n" for k, v in send_headers.items())
    request_bytes = f"POST {path} HTTP/1.1\r\n{header_lines}\r\n".encode() + send_body

    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    sock.sendall(request_bytes)

    # Read response
    buf = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            # Stop after seeing [DONE] or double-newline-separated end
            if b"[DONE]" in buf:
                break
    except TimeoutError:
        pass
    finally:
        sock.close()

    # Parse HTTP response
    raw = buf.decode("utf-8", errors="replace")
    if "\r\n\r\n" not in raw:
        return 0, []
    header_part, body_part = raw.split("\r\n\r\n", 1)
    status_line = header_part.split("\r\n")[0]
    status_code = int(status_line.split(" ")[1]) if " " in status_line else 0

    # Extract data: lines from SSE body (handle chunked transfer encoding)
    data_lines: list[str] = []
    for line in body_part.split("\n"):
        line = line.strip()
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())

    return status_code, data_lines


@dataclass(frozen=True, slots=True)
class PortHolder:
    """A process found listening on a reserved test port.

    ``cwd`` is the working directory the process was started in, which is how a
    server this checkout started is told from one another checkout started:
    :class:`AppRunner` always launches its children in the repository root, so
    a listener whose working directory is somewhere else belongs to someone
    else. ``cwd`` is empty when it could not be read (the process exited
    between the two ``lsof`` calls, or the directory is unreadable).
    """

    pid: int
    cwd: str
    command: str

    def describe(self) -> str:
        return f"pid {self.pid} (cwd {self.cwd or 'unknown'}) — {self.command}"

    def facts(self) -> ProcessFacts:
        """This observation, in the shape the signalling rule judges."""
        return ProcessFacts(pid=self.pid, cwd=self.cwd, command=self.command)


def _relisten(port: int, pid: int) -> ProcessFacts | None:
    """Read ``pid``'s identity again, right before it would be signalled."""
    for holder in _port_listeners(port):
        if holder.pid == pid:
            return holder.facts()
    return None


class PortHeldElsewhereError(RuntimeError):
    """A reserved test port is held by a server this checkout did not start.

    Taking the port anyway is what this refuses to do, because both runs then
    report on a server neither of them started: the process that was killed
    stops answering (its client sees a refused connection, and the requests
    already in flight see a reset), and once the port is rebound the other
    run's client is served by a process with a different signing secret, so
    every previously valid session cookie comes back unauthenticated.
    """


class ForeignServerError(RuntimeError):
    """The process answering on a launcher's port is not the child it started.

    A readiness poll that stops at "200 came back" cannot tell its own child
    from an orphan of an earlier run that still holds the port. The orphan
    answers first (it is already up), the launcher's own child dies on
    ``EADDRINUSE`` a moment later, and every request of the suite is then
    served by a process whose database was dropped when its run ended — the
    connection-free routes pass and the database routes hang until the client
    times out, which reads as a load problem in whatever build happened to be
    under test. The launcher therefore requires ``/_ready`` to name the pid
    that answered and refuses any pid but its child's.
    """


def verify_ready_body(body: str, expected_pid: int) -> int:
    """Return the pid named by a ``/_ready`` body, or raise if it is not ours.

    A body that names no pid is refused too: a server that stopped announcing
    its identity would otherwise re-open exactly the window this closes.
    """
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise ForeignServerError(
            f"/_ready answered with a body that is not JSON ({body[:120]!r}); "
            f"only this framework's own readiness probe names its pid"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("pid"), int):
        raise ForeignServerError(
            f"/_ready answered without naming its pid ({body[:120]!r}); the "
            f"process on the port cannot be proved to be the one this run started"
        )
    answering_pid = payload["pid"]
    if answering_pid != expected_pid:
        raise ForeignServerError(
            f"/_ready is answered by pid {answering_pid}, not the pid "
            f"{expected_pid} this run started — an orphaned server from an "
            f"earlier run holds the port. Nothing was signalled; stop that "
            f"process (or give this run its own band with "
            f"HYPER_TEST_PORT_OFFSET=<n>) and start again."
        )
    return answering_pid


def _port_listeners(port: int) -> list[PortHolder]:
    """Every process LISTENING on ``port``, with its working directory.

    Deliberately not ``lsof -ti :<port>``, which also matches every process
    merely *connected* to that port — the load generator, and the test process
    itself. Killing by that set takes down the very run doing the killing.
    """
    try:
        found = subprocess.run(
            ["lsof", "-t", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired, OSError:
        return []
    holders: list[PortHolder] = []
    for raw in dict.fromkeys(found.stdout.split()):
        if not ascii_digits(raw):
            continue
        pid = int(raw)
        try:
            cwd_out = subprocess.run(
                ["lsof", "-a", "-p", raw, "-d", "cwd", "-Fn"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            cmd_out = subprocess.run(
                ["ps", "-o", "command=", "-p", raw],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except subprocess.TimeoutExpired, OSError:
            holders.append(PortHolder(pid=pid, cwd="", command=""))
            continue
        cwd = ""
        for line in cwd_out.stdout.splitlines():
            if line.startswith("n"):
                cwd = line[1:].strip()
                break
        holders.append(
            PortHolder(pid=pid, cwd=cwd, command=cmd_out.stdout.strip()[:200])
        )
    return holders


def _is_own_checkout(cwd: str) -> bool:
    """Whether ``cwd`` is inside the repository this harness lives in."""
    if not cwd:
        return False
    try:
        return (
            Path(cwd).resolve() == _REPO_ROOT
            or _REPO_ROOT in Path(cwd).resolve().parents
        )
    except OSError:
        return False


def reclaim_port(port: int) -> None:
    """Reclaim ``port`` from a stale server this checkout left behind.

    Only listeners are candidates, and only listeners started from this
    repository root. A listener from another checkout is reported, never
    killed: several worktrees share one machine, their reserved ports are the
    same numbers, and silently replacing one run's server with another's
    turned both runs' measurements into statements about the wrong process.

    Public because it is the ONE way anything in this repository takes a port
    it intends to serve on — the benchmark harnesses reach for it too, and the
    hand-rolled ``lsof -ti`` + SIGKILL each of them grew is exactly the pair of
    failure modes this replaced.
    """
    foreign: list[PortHolder] = []
    unprovable: list[str] = []
    for holder in _port_listeners(port):
        if not _is_own_checkout(holder.cwd):
            foreign.append(holder)
            continue
        # The pid came from a scan that finished milliseconds ago and is about
        # to be signalled with SIGKILL, which is the one window in this harness
        # where a number can come to mean a different process before it is
        # used. Read the pid again and refuse unless it is still the same
        # process; a database server or a binary from outside this checkout is
        # refused whatever else it looks like.
        outcome = kill_reclaimed_listener(
            holder.facts(), _relisten(port, holder.pid), repo_root=_REPO_ROOT
        )
        if outcome.refused_kind in ("identity_changed", "not_ours"):
            unprovable.append(outcome.refused_because)
    if unprovable:
        raise PortHeldElsewhereError(
            f"port {port} is held by a process this run could not prove it "
            f"started: {'; '.join(unprovable)}. Nothing was signalled. Give "
            f"this run its own port band with HYPER_TEST_PORT_OFFSET=<n>."
        )
    if foreign:
        held = "; ".join(h.describe() for h in foreign)
        raise PortHeldElsewhereError(
            f"port {port} is held by a server this checkout did not start: {held}. "
            f"This run would have killed it and taken the port, leaving both runs "
            f"reporting on the wrong process. Run the checkouts' suites one at a "
            f"time, or give this one its own port band with "
            f"HYPER_TEST_PORT_OFFSET=<n>."
        )


def test_port_offset() -> int:
    """How far every reserved test port is shifted for this process.

    The lever that lets two checkouts run their suites at once: each names a
    different offset and their servers stop colliding. ``HYPER_TEST_PORT_OFFSET``
    when set; otherwise zero for the main checkout and a per-worktree band for
    a linked git worktree (see ``_worktree_default_offset``).
    """
    # env-boundary: suite-local harness knob, not a framework configuration read.
    raw = os.environ.get("HYPER_TEST_PORT_OFFSET", "").strip()
    if not raw:
        return _worktree_default_offset()
    if not ascii_digits(raw):
        raise ValueError(
            f"HYPER_TEST_PORT_OFFSET must be a non-negative integer, got {raw!r}"
        )
    offset = int(raw)
    if offset > _MAX_PORT_OFFSET:
        raise ValueError(
            f"HYPER_TEST_PORT_OFFSET={offset} would push reserved ports past the "
            f"16-bit port range; the maximum is {_MAX_PORT_OFFSET}"
        )
    return offset


@dataclass(frozen=True, slots=True)
class PortBand:
    """The port offset a whole run uses, and why.

    ``source`` is ``explicit`` (``HYPER_TEST_PORT_OFFSET`` was set), ``default``
    (this checkout's own band was clear) or ``moved`` (a process this checkout
    did not start held a port in its band, so the first clear band was taken).
    ``blocked`` names each band passed over and the listener or the run that
    held it. ``lease_fd`` is the open descriptor whose flock holds a chosen band
    for this process (``-1``: an explicit offset, which is not leased — a
    nested runner inherits its parent's band and the parent holds it).
    """

    offset: int
    source: str
    blocked: tuple[str, ...]
    lease_fd: int = field(default=-1, compare=False)


def bands_root() -> Path:
    """The band lease directory: :data:`BANDS_DIR_ENV` if set, else the host's."""
    # env-boundary: a test's private lease directory, set before it chooses.
    raw = os.environ.get(BANDS_DIR_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_BANDS_ROOT


def try_band_lease(offset: int) -> int | str:
    """Take band ``offset`` for this process: the descriptor holding its lease,
    or — when another run holds it — that run's note (its pid and since when)."""
    root = bands_root()
    root.mkdir(parents=True, exist_ok=True)
    # Non-inheritable (PEP 446): a server a test starts never holds the band
    # past the runner that leased it.
    fd = os.open(root / f"{offset}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        note = os.pread(fd, 200, 0).decode("utf-8", "replace").strip()
        os.close(fd)
        return note or "a run that left no note"
    os.ftruncate(fd, 0)
    os.pwrite(
        fd,
        f"pid={os.getpid()} since={time.strftime('%Y-%m-%dT%H:%M:%S')}\n".encode(),
        0,
    )
    return fd


def _listening_ports() -> frozenset[int]:
    """Every TCP port something on this host listens on, from one ``lsof``."""
    try:
        found = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired, OSError:
        return frozenset()
    ports: set[int] = set()
    for line in found.stdout.splitlines():
        # `n127.0.0.1:18200`, `n*:18200`, `n[::1]:18200`
        if line.startswith("n") and ":" in line:
            tail = line.rsplit(":", 1)[1]
            if ascii_digits(tail):
                ports.add(int(tail))
    return frozenset(ports)


def _port_band_candidates() -> tuple[int, ...]:
    """This checkout's own band first, then every other band in order."""
    own = _worktree_default_offset()
    others = tuple(
        _WORKTREE_BAND_WIDTH * band
        for band in range(_WORKTREE_BANDS + 1)
        if _WORKTREE_BAND_WIDTH * band != own
    )
    return (own, *others)


def reserved_port_bases(helper: Path) -> tuple[int, ...]:
    """The unshifted reserved ports, read from ``_TEST_PORT_BASES`` in
    ``helper`` (a suite's ``e2e_helper.py``) without importing it: the runner
    decides the band before any child imports anything, and the table is a
    literal by construction. Empty when the file has no such table."""
    tree = ast.parse(helper.read_text(encoding="utf-8"))
    for node in tree.body:
        target = (
            node.target
            if isinstance(node, ast.AnnAssign)
            else node.targets[0]
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            else None
        )
        if (
            isinstance(target, ast.Name)
            and target.id == "_TEST_PORT_BASES"
            and isinstance(node.value, ast.Dict)
        ):
            return tuple(
                value.value
                for value in node.value.values
                if isinstance(value, ast.Constant) and isinstance(value.value, int)
            )
    return ()


def choose_port_band(bases: tuple[int, ...]) -> PortBand:
    """The offset under which every reserved port is free of foreign servers.

    Run once by the outermost runner, which exports the answer as
    ``HYPER_TEST_PORT_OFFSET`` so every file and nested runner uses the same
    band. A port held by a server this checkout started is not a reason to
    move — :func:`reclaim_port` takes it back — but one held by anything else
    is: the run would otherwise fail file by file with
    :class:`PortHeldElsewhereError` (another project's ClickHouse holds four
    of the default band's ports on the development host). A band another
    live run has leased (:func:`try_band_lease`) is stepped over too, and the
    chosen band stays leased by this process until it exits. An explicit
    ``HYPER_TEST_PORT_OFFSET`` is used as given and not leased.
    """
    # env-boundary: suite-local harness knob, not a framework configuration read.
    if os.environ.get("HYPER_TEST_PORT_OFFSET", "").strip():
        return PortBand(offset=test_port_offset(), source="explicit", blocked=())
    listening = _listening_ports()
    candidates = _port_band_candidates()
    blocked: list[str] = []
    for offset in candidates:
        lease = try_band_lease(offset)
        if isinstance(lease, str):
            blocked.append(f"offset {offset}: leased by another run ({lease})")
            continue
        held = ""
        for base in bases:
            port = base + offset
            if port not in listening:
                continue
            foreign = [h for h in _port_listeners(port) if not _is_own_checkout(h.cwd)]
            if foreign:
                held = f"offset {offset}: port {port} held by {foreign[0].describe()}"
                break
        if not held:
            source = "default" if offset == candidates[0] else "moved"
            return PortBand(
                offset=offset,
                source=source,
                blocked=tuple(blocked),
                lease_fd=lease,
            )
        os.close(lease)
        blocked.append(held)
    raise PortHeldElsewhereError(
        "every test port band is leased by another run or has a port held by a "
        "process this checkout did not start: " + "; ".join(blocked)
    )


def wait_for_port_free(port: int, deadline_s: float = 30.0) -> bool:
    """Wait until ``port`` can be bound again, or the deadline elapses.

    A file that runs two servers in sequence on its one reserved port has to
    wait for the first to let go: a TIME_WAIT listener or a subprocess still
    winding down holds it for a moment, and longer under load. Binding a probe
    socket tests the condition the next server actually depends on, which is
    why this converges instead of sleeping a guessed duration.
    """
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            time.sleep(0.1)
        finally:
            probe.close()
    return False


def _stream_pipe(pipe, label: str, lines: list[str]) -> None:
    """Read lines from a pipe in a background thread, print and collect."""
    for raw in pipe:
        line = raw.decode("utf-8", errors="replace").rstrip("\n")
        lines.append(line)
        print(f"[{label}] {line}", file=sys.stderr, flush=True)


#: A server boot's floor: the fixed ceiling every e2e server had before it was
#: derived. A derived ceiling is never shorter.
SERVER_BOOT_FLOOR_S = 60.0
#: The share of the file's runner budget one server boot may take.
SERVER_BOOT_BUDGET_SHARE = 0.5


def server_boot_ceiling() -> float:
    """How long an e2e server's boot may take: half the file's runner budget
    (``file_budget_seconds``, which the runner scales on a slow CI host),
    never under :data:`SERVER_BOOT_FLOOR_S`. A fixed 60 s ran out while a
    marketplace router was still booting on a loaded 4-core runner, beside
    two others."""
    return max(SERVER_BOOT_FLOOR_S, file_budget_seconds() * SERVER_BOOT_BUDGET_SHARE)


@dataclass
class AppRunner:
    """Start and manage a HyperDjango app subprocess for e2e testing.

    Args:
        module_app: "services.rest_api.app:app" format (module:attribute)
        host: bind address
        port: bind port
        timeout: seconds to wait for the server to accept connections
        app_source: an inline program that builds its app and calls
            ``app.run(host=..., port=...)`` itself — the shape of a test that
            keeps its fixture app in a string. Exactly one of ``module_app``
            and ``app_source`` is given.
        follows_clock: the server's wall clock moves with a
            ``shifted_wall_clock(runner)`` block in the test process (the
            runner is a ``testkit.clock.ClockFollower``): a pipe pair to the
            child, which applies each offset before answering it.

    Readiness is proved in three steps, and a launcher may not stop early:
    TCP accepts, ``readiness_path`` answers 200, and ``/_ready`` names the
    pid of the child this runner started. The third step is what makes the
    first two mean anything — see :class:`ForeignServerError`.
    """

    module_app: str = ""
    host: str = "127.0.0.1"
    port: int = 18080
    #: How long the boot may take to accept and answer readiness: derived
    #: from the file's runner budget (:func:`server_boot_ceiling`), never a
    #: guess. A server that exits is reported at once; this only separates a
    #: slow boot from a hung one.
    timeout_seconds: float = field(default_factory=server_boot_ceiling)
    readiness_path: str = "/_ready"  # HTTP path to poll for app readiness
    env: dict[str, str] = field(default_factory=dict)  # Extra env vars for subprocess
    app_source: str = ""
    follows_clock: bool = False
    # The test's ends of the follower pipes (-1 while there is no child), and
    # the offset the child was last told: a restarted child starts on it.
    _clock_commands: int = field(default=-1, init=False, repr=False)
    _clock_acks: int = field(default=-1, init=False, repr=False)
    _clock_offset_ns: int = field(default=0, init=False, repr=False)
    _proc: subprocess.Popen | None = field(default=None, init=False, repr=False)
    _stdout_lines: list[str] = field(default_factory=list, init=False, repr=False)
    _stderr_lines: list[str] = field(default_factory=list, init=False, repr=False)
    # The threads copying the child's stdout/stderr. Joined once the child
    # has exited (stop, wait_exit): a reader still printing a line when the
    # test process finalizes can be parked by the runtime holding the stderr
    # buffer's lock, and the final flush of stderr then waits on it forever.
    _readers: list[threading.Thread] = field(
        default_factory=list, init=False, repr=False
    )

    def url(self, path: str = "") -> str:
        return f"http://{self.host}:{self.port}{path}"

    @property
    def pid(self) -> int:
        """The child's pid, for a test that signals the server itself.

        A shutdown test sends SIGTERM/SIGINT to the process it started and
        judges the exit; it launches through this runner so that "the process
        it started" is proved rather than assumed.
        """
        if self._proc is None:
            raise RuntimeError("AppRunner has no running child")
        return self._proc.pid

    def send_signal(self, sig: int) -> None:
        """Signal the server itself (not its group) while it is the child this
        runner started and has not reaped (``Popen.send_signal`` sends nothing
        after a reap): a shutdown or kill test's one way to reach it."""
        if self._proc is None:
            raise RuntimeError("AppRunner has no running child")
        self._proc.send_signal(sig)

    def wait_exit(self, timeout: float) -> int:
        """Block until the child exits; return its exit code.

        Negative values are the signal number that killed it, as ``Popen``
        reports them. ``TimeoutError`` if it is still running at ``timeout``.
        """
        if self._proc is None:
            raise RuntimeError("AppRunner has no running child")
        try:
            code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"server pid {self._proc.pid} still running after {timeout}s"
            ) from exc
        self._join_readers()
        return code

    def _join_readers(self) -> None:
        """Wait for the output readers of an exited child: they end at its
        pipes' EOF, so every line it wrote is in ``captured_output`` and no
        reader is mid-print when the test process exits. A reader still
        running at the bound means a process the child started holds its
        pipe open — said, not waited on."""
        for reader in self._readers:
            reader.join(READER_JOIN_S)
            if reader.is_alive():
                print(
                    f"[AppRunner] {reader.name} still open {READER_JOIN_S:g}s after "
                    f"the server on port {self.port} exited: a process it started "
                    "holds its output pipe",
                    file=sys.stderr,
                    flush=True,
                )
        self._readers = []

    @property
    def captured_output(self) -> str:
        """Everything the child has written to stdout and stderr so far."""
        return "".join(self._stdout_lines) + "".join(self._stderr_lines)

    def start(self) -> None:
        """Start the server subprocess and wait for it to accept connections."""
        # Kill any stale process on our port from prior runs
        reclaim_port(self.port)

        if bool(self.module_app) == bool(self.app_source):
            raise ValueError(
                "AppRunner takes exactly one of module_app='pkg.mod:app' or "
                "app_source=<inline program that calls app.run(...)>"
            )
        if self.app_source:
            script = self.app_source
        else:
            module, attr = self.module_app.split(":")
            script = (
                f"import {module}; "
                f"app = {module}.{attr}; "
                f"app.run(host='{self.host}', port={self.port})"
            )
        # The harness clones its own process environment to seed the spawned
        # app server's environment, then overlays HYPER_DEBUG and caller vars.
        # env-boundary: subprocess-env propagation, not a framework config read.
        proc_env = os.environ.copy()
        proc_env.setdefault("HYPER_DEBUG", "1")  # E2E tests run in debug mode
        # Bounded capacity for test servers. The server self-scales workers
        # (and its DB pool) to the machine's usable cores; on a big box the
        # parallel suite then runs DOZENS of e2e servers, each sized as if it
        # owned all cores — observed on a 256-core machine as thousands of
        # worker threads + hundreds of DB connections per app, with servers
        # randomly failing startup (49 files, nondeterministic set, all green
        # once capped). An e2e test exercises behavior, not capacity, so cap
        # the budget; capacity/scaling tests override via self.env.
        proc_env.setdefault("HYPER_CPU_BUDGET", "8")
        # The server must connect to the SAME database the test process itself
        # resolved. Inheriting the environment is not enough: a test that names
        # its database in Python — `HyperApp(database=...)`, which writes the
        # constructor bridge conf.py resolves ahead of every env var — would
        # otherwise leave the child to resolve something else entirely (an
        # ambient DATABASE_URL, or nothing). Passing the test process's own
        # resolved URL as HYPER_DATABASE_URL, the highest-precedence env
        # locator, makes both sides agree by construction; a companion service
        # the test launches inherits it the same way. An explicit entry in
        # `self.env` still wins — a test that deliberately points its server at
        # another database says so below.
        proc_env.update(self.env)  # Caller can override
        caller_named_db = any(
            locator in self.env
            for locator in ("HYPER_DATABASE_URL", "DATABASE_URL", "PGDATABASE")
        )
        if caller_named_db:
            # HYPER_DATABASE_URL outranks every other locator, so an inherited
            # one would quietly beat the DATABASE_URL/PGDATABASE the caller
            # just named. Clear it unless the caller set it itself.
            if "HYPER_DATABASE_URL" not in self.env:
                proc_env.pop("HYPER_DATABASE_URL", None)
        else:
            resolved_db = resolve_database_url()
            if resolved_db:
                proc_env["HYPER_DATABASE_URL"] = resolved_db
                proc_env["DATABASE_URL"] = resolved_db
        child_fds: tuple[int, ...] = ()
        if self.follows_clock:
            # The follower runs first in the child, before the app is
            # imported, so nothing the app does at import reads another clock.
            child_commands, self._clock_commands = os.pipe()
            self._clock_acks, child_acks = os.pipe()
            child_fds = (child_commands, child_acks)
            script = (
                "from hyperdjango.testkit.clock import follow_clock_pipe\n"
                f"follow_clock_pipe({child_commands}, {child_acks}, "
                f"{self._clock_offset_ns})\n{script}"
            )
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(Path(__file__).resolve().parent.parent.parent),
                env=proc_env,
                start_new_session=True,  # Own process group for clean killpg
                pass_fds=child_fds,
            )
        finally:
            for fd in child_fds:
                os.close(fd)
        _active_runners.append(self)

        # Stream stdout/stderr in background threads
        # Empty contexts: the pipe readers carry nothing of the test that
        # launched the server.
        # Read now, not when the readers start: a restart replaces both.
        stdout, stdout_lines = self._proc.stdout, self._stdout_lines
        stderr, stderr_lines = self._proc.stderr, self._stderr_lines
        t_out = platform_thread(
            lambda: _stream_pipe(stdout, "stdout", stdout_lines),
            name="apprunner-stdout",
        )
        t_err = platform_thread(
            lambda: _stream_pipe(stderr, "stderr", stderr_lines),
            name="apprunner-stderr",
        )
        t_out.start()
        t_err.start()
        self._readers = [t_out, t_err]

        # Phase 1: Wait for TCP accept
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                # Include BOTH streams: the native server reports its startup
                # failure through the framework logger ("Zig server failed"),
                # which lands on STDOUT — a stderr-only message reads as an
                # unexplained exit ("stderr:" empty) for exactly the failures
                # this error exists to explain.
                raise RuntimeError(
                    f"Server process exited with code {self._proc.returncode}\n"
                    f"stdout: {''.join(self._stdout_lines[-20:])}\n"
                    f"stderr: {''.join(self._stderr_lines[-20:])}"
                )
            try:
                with socket.create_connection((self.host, self.port), timeout=0.5):
                    break  # TCP is up
            except ConnectionRefusedError, OSError:
                time.sleep(0.05)
        else:
            raise TimeoutError(
                f"Server did not accept TCP within {self.timeout_seconds}s\n"
                f"stderr: {''.join(self._stderr_lines[-20:])}"
            )

        # Phase 2: Wait for HTTP readiness (app fully initialized,
        # on_startup hooks completed, routes registered)
        readiness_path = self.readiness_path
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"Server died during startup\n"
                    f"stderr: {''.join(self._stderr_lines[-20:])}"
                )
            try:
                r = http_get(f"http://{self.host}:{self.port}{readiness_path}")
                if r.status == 200:
                    break  # App is ready (/_ready returns 200 after all routes registered)
            # blind-except: during readiness polling any connect/HTTP error means
            # the server is still starting; retry until the deadline below.
            except Exception:
                pass
            time.sleep(0.05)
        else:
            raise TimeoutError(
                f"Server not ready (HTTP {readiness_path}) within {self.timeout_seconds}s\n"
                f"stderr: {''.join(self._stderr_lines[-20:])}"
            )

        # Phase 3: the process that answered is the one this runner started.
        # A 200 from the port proves only that some server is up there; the
        # framework's own /_ready names its pid, and only the child's pid is
        # accepted. On a mismatch the child is taken down (it is about to die
        # on EADDRINUSE anyway, or it is a second listener we must not leave
        # behind) and the impostor is NOT signalled — reclaim_port is the one
        # place a port is taken, and it already refused or reclaimed what it
        # could prove. Retrying here would only ask the impostor again.
        ready = http_get(f"http://{self.host}:{self.port}/_ready")
        try:
            verify_ready_body(ready.body, self._proc.pid)
        except ForeignServerError:
            self.stop()
            raise

    def stop(self) -> None:
        """Gracefully stop the server: SIGTERM → wait → SIGKILL fallback.

        The group is signalled only while this runner still OWNS the child —
        an unreaped pid cannot have been reused, and a reaped one is just a
        number that may since have become another session leader's group id.
        :func:`stop_owned_group` holds that rule for every child the harness
        starts.
        """
        if self in _active_runners:
            _active_runners.remove(self)
        if self._proc is not None:
            stop_owned_group(self._proc, grace_s=5.0, kill_wait_s=3.0)
            self._join_readers()
            self._proc = None
        self._close_clock_pipes()

    def _close_clock_pipes(self) -> None:
        """Close the test's ends of the follower pipes (the child's thread
        reads end of file and ends)."""
        for fd in (self._clock_commands, self._clock_acks):
            if fd >= 0:
                os.close(fd)
        self._clock_commands = self._clock_acks = -1

    def follow_clock(self, offset_ns: int) -> None:
        """Put the server's wall clock on native offset ``offset_ns`` and
        return once the server has applied it (``testkit.clock.ClockFollower``;
        a ``shifted_wall_clock(runner)`` block calls this on every move).

        Waits at most ``timeout_seconds`` for the answer; a server that exits
        or never answers is an error naming it, never a clock left unmoved."""
        if not self.follows_clock:
            raise RuntimeError(
                f"the server on port {self.port} was not started with "
                "follows_clock=True: its clock cannot be moved"
            )
        self._clock_offset_ns = offset_ns
        if self._proc is None:
            # Not running: the next start begins on this offset.
            return
        os.write(self._clock_commands, offset_frame(offset_ns))
        acks = self._clock_acks
        deadline = time.monotonic() + self.timeout_seconds

        def read(n: int) -> bytes:
            left = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([acks], [], [], left)
            if not ready:
                raise TimeoutError(
                    f"the server on port {self.port} did not apply clock offset "
                    f"{offset_ns} ns within {self.timeout_seconds}s"
                )
            return os.read(acks, n)

        if read_frame(read) != offset_frame(offset_ns):
            raise RuntimeError(
                f"the server on port {self.port} stopped following the clock "
                f"(it exited or answered another offset); output: "
                f"{self.captured_output[-2000:]}"
            )

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *args):
        self.stop()


def http_get(url: str, headers: dict[str, str] | None = None) -> E2EResponse:
    """Simple HTTP GET that returns an E2EResponse."""
    return _http_request("GET", url, headers=headers)


def http_post(
    url: str,
    body: str | bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
) -> E2EResponse:
    """Simple HTTP POST that returns an E2EResponse."""
    return _http_request(
        "POST", url, body=body, headers=headers, content_type=content_type
    )


def http_put(
    url: str,
    body: str | bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
) -> E2EResponse:
    """Simple HTTP PUT that returns an E2EResponse."""
    return _http_request(
        "PUT", url, body=body, headers=headers, content_type=content_type
    )


def http_patch(
    url: str,
    body: str | bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
) -> E2EResponse:
    """Simple HTTP PATCH that returns an E2EResponse."""
    return _http_request(
        "PATCH", url, body=body, headers=headers, content_type=content_type
    )


def http_delete(url: str, headers: dict[str, str] | None = None) -> E2EResponse:
    """Simple HTTP DELETE that returns an E2EResponse."""
    return _http_request("DELETE", url, headers=headers)


#: How long an e2e request waits on the server before the harness gives up.
#:
#: A hang guard, not an assertion: it has to outlast the longest deadline the
#: platform applies to a request itself, so that a slow request ends in the
#: platform's own answer (its 504, its fallback, its success) rather than the
#: harness's. The longest such bound a bundled service sets is the marketplace
#: gateway's first-byte timeout (``MARKETPLACE_GATEWAY_FIRST_BYTE_TIMEOUT_MS``,
#: 60 s by default), and a peered chat passes through it at every hop. The
#: guard was 10 s; a chat through two peer routers that takes 17-480 ms on a
#: quiet host outlasted it in a full suite while a PostgreSQL checkpoint spent
#: 161 s syncing the suite's test databases and every commit waited behind it
#: — the server would have answered, the harness had already failed the
#: file. A server that never answers is still stopped by the runner's per-file
#: budget.
E2E_HTTP_TIMEOUT_S = 90


def _http_request(
    method: str,
    url: str,
    body: str | bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
) -> E2EResponse:
    """Low-level HTTP request using http.client (no external deps)."""
    parsed = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(
        parsed.hostname, parsed.port, timeout=E2E_HTTP_TIMEOUT_S
    )

    send_headers = dict(headers or {})
    send_body = None

    if body is not None:
        if isinstance(body, dict):
            send_body = json.dumps(body).encode()
        elif isinstance(body, str):
            send_body = body.encode()
        else:
            send_body = body
        # HTTP header names are case-insensitive, so a caller passing
        # "content-type: application/x-www-form-urlencoded" must not ALSO get a
        # defaulted "Content-Type: application/json" — the server would then
        # parse a form body as JSON. Match the caller's spelling, whatever its
        # case, instead of defaulting on an exact key.
        if not any(k.lower() == "content-type" for k in send_headers):
            send_headers["Content-Type"] = content_type

    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    # Retry transient connection errors under parallel-suite pressure. The
    # full suite competes for the OS ephemeral-port range and accept queues, so
    # a client connect can transiently fail with EADDRNOTAVAIL ("Can't assign
    # requested address", errno 49), ECONNREFUSED, or a reset. These clear as
    # ports/queue slots recycle, so retry against a wall-clock DEADLINE with
    # capped backoff (mirroring the native pg driver's self-healing connect)
    # rather than a couple of sub-second attempts.
    last_err = None
    deadline = time.monotonic() + 10.0
    failures = 0
    while True:
        try:
            conn.request(method, path, body=send_body, headers=send_headers)
            resp = conn.getresponse()
            resp_body = resp.read().decode("utf-8", errors="replace")
            raw_headers = resp.getheaders()
            resp_headers = {k.lower(): v for k, v in raw_headers}
            set_cookies = [v for k, v in raw_headers if k.lower() == "set-cookie"]
            conn.close()
            break
        except TimeoutError:
            # The request was sent and the server did not answer within the
            # guard: it may have been processed. Sending it again would repeat
            # a POST's side effects, so a timeout ends the call; the retries
            # below are for a connection that never carried the request.
            conn.close()
            raise
        except (
            ConnectionResetError,
            ConnectionRefusedError,
            BrokenPipeError,
            OSError,
        ) as e:
            last_err = e
            conn.close()
            if time.monotonic() >= deadline:
                raise
            failures += 1
            time.sleep(exponential(failures, first=0.05, cap=0.5))
            conn = http.client.HTTPConnection(
                parsed.hostname, parsed.port, timeout=E2E_HTTP_TIMEOUT_S
            )

    return E2EResponse(
        status=resp.status,
        headers=resp_headers,
        body=resp_body,
        set_cookies=set_cookies,
        method=method,
        url=url,
    )
