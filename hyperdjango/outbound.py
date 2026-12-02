"""Bounded outbound HTTP through the SSRF-pinned connect.

Every call this platform makes to a URL someone else wrote — a webhook, a
deployment the gateway dispatches to, a peer router's identity document or
feed — goes through :func:`hyperdjango.webhooks.resolve_target` (every
address the name answers judged against a :class:`TargetPolicy`) and
:func:`hyperdjango.webhooks.connect_pinned` (the judged address dialled,
TLS verified against the name). This module is the request/response layer
over them for callers that want a whole answer:

* :func:`request` — one HTTP/1.1 request (``Connection: close``), the whole
  exchange under one deadline, the answer's head read by the platform's one
  bounded head reader and its body by :func:`body_pieces`, at most
  ``max_bytes``; every failure an :class:`OutboundFailed` naming its kind
  (refused target, unresolved, connect, TLS, timeout, malformed answer,
  too large);
* :func:`body_pieces` — the one bounded HTTP/1 body reader (chunked, sized,
  or to the close), shared with the gateway's streaming relay: each read
  goes through the caller's ``read`` (its deadline and its error mapping),
  and a body past ``limit`` or broken framing is :class:`BodyBroken`.

Header names and values are checked before anything is sent (no CR, LF or
NUL — a header cannot smuggle another request).
"""

import asyncio
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from hyperdjango.enums import Enum
from hyperdjango.telemetry.carry import with_traceparent
from hyperdjango.webhooks import (
    MalformedResponse,
    Resolver,
    ResponseHead,
    TargetPolicy,
    WebhookTargetRefused,
    WebhookTargetUnresolved,
    connect_pinned,
    read_response_head,
    resolve_target,
)

__all__ = [
    "BodyBroken",
    "OutboundFailed",
    "OutboundFailure",
    "OutboundResponse",
    "body_pieces",
    "request",
]

CHUNK_SIZE_DIGITS = 16
"""The longest chunk-size line a body may carry (hex digits)."""

READ_SIZE = 65536
"""The most one read of a sized or close-delimited body asks for."""

LINE_LIMIT = 64 * 1024
"""The longest line (status, header, chunk size) the reader buffers."""

_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "HEAD"})


class BodyBroken(Exception):
    """A response body that broke its framing, or ran past its limit
    (``too_large``)."""

    def __init__(self, detail: str, *, too_large: bool = False) -> None:
        super().__init__(detail)
        self.too_large = too_large


class OutboundFailure(Enum):
    """Why an outbound request produced no answer."""

    REFUSED = "refused"
    UNRESOLVED = "unresolved"
    CONNECT = "connect"
    TLS = "tls"
    TIMEOUT = "timeout"
    MALFORMED = "malformed"
    TOO_LARGE = "too_large"


class OutboundFailed(Exception):
    """An outbound request that produced no whole answer — ``kind`` says why."""

    def __init__(self, kind: OutboundFailure, detail: str) -> None:
        super().__init__(f"{kind.value}: {detail}")
        self.kind = kind


@dataclass(frozen=True, slots=True)
class OutboundResponse:
    """A whole answer: its status, its body, the address it came from."""

    status: int
    body: bytes
    address: str


type Read = Callable[[Awaitable[bytes]], Awaitable[bytes]]
"""How a body read is awaited: the caller's deadline and error mapping."""


async def body_pieces(
    reader: asyncio.StreamReader, head: ResponseHead, limit: int, read: Read
) -> AsyncIterator[bytes]:
    """The body's bytes as they arrive — chunked, sized or to the close — at
    most ``limit`` in all (:class:`BodyBroken` past it, or on broken
    framing). Every read is awaited through ``read``."""
    seen = 0
    if head.chunked:
        while True:
            line = await read(reader.readuntil(b"\r\n"))
            size_text = line.split(b";", 1)[0].strip()
            if not size_text or len(size_text) > CHUNK_SIZE_DIGITS:
                raise BodyBroken("a chunk has no size")
            try:
                size = int(size_text, 16)
            except ValueError:
                raise BodyBroken("a chunk size is not hex") from None
            if size == 0:
                return
            seen += size
            if seen > limit:
                raise BodyBroken(
                    f"the answer is longer than {limit} bytes", too_large=True
                )
            data = await read(reader.readexactly(size + 2))
            if data[-2:] != b"\r\n":
                raise BodyBroken("a chunk does not end its line")
            yield data[:-2]
    length = head.content_length
    if length is not None and length > limit:
        raise BodyBroken(f"the answer is longer than {limit} bytes", too_large=True)
    while length is None or seen < length:
        want = READ_SIZE if length is None else min(READ_SIZE, length - seen)
        data = await read(reader.read(want))
        if not data:
            if length is not None:
                raise BodyBroken("the connection closed mid-answer")
            return
        seen += len(data)
        if seen > limit:
            raise BodyBroken(f"the answer is longer than {limit} bytes", too_large=True)
        yield data


def checked_header(name: str, value: str) -> str:
    """``name: value`` as one header line's text — refused (``ValueError``)
    when either is not ASCII or carries CR, LF or NUL, or the name is not a
    token: the one check every hand-built request head goes through."""
    for text in (name, value):
        if any(c in text for c in "\r\n\x00") or not text.isascii():
            raise ValueError(f"header {name[:40]!r}: ASCII with no CR, LF or NUL")
    if not name or ":" in name or " " in name:
        raise ValueError(f"header name {name[:40]!r} is not a token")
    return f"{name}: {value}"


async def _read(awaitable: Awaitable[bytes]) -> bytes:
    try:
        return await awaitable
    except asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError:
        raise BodyBroken("the connection broke mid-answer") from None


async def request(
    method: str,
    url: str,
    *,
    policy: TargetPolicy,
    max_bytes: int,
    timeout_seconds: float,
    body: bytes = b"",
    headers: Sequence[tuple[str, str]] = (),
    resolver: Resolver | None = None,
) -> OutboundResponse:
    """One request to ``url`` and its whole answer (module docstring)."""
    if method not in _METHODS:
        raise ValueError(f"method {method!r} is not one of {sorted(_METHODS)}")
    lines = [checked_header(name, value) for name, value in with_traceparent(headers)]
    try:
        async with asyncio.timeout(timeout_seconds):
            target = await resolve_target(url, policy=policy, resolver=resolver)
            pinned = await connect_pinned(target, limit=LINE_LIMIT)
            try:
                head = [
                    f"{method} {target.request_target} HTTP/1.1",
                    f"Host: {target.host_header}",
                    *lines,
                    f"Content-Length: {len(body)}",
                    "Connection: close",
                ]
                pinned.writer.write(
                    ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body
                )
                await pinned.writer.drain()
                answer = await read_response_head(pinned.reader)
                received = bytearray()
                async for piece in body_pieces(pinned.reader, answer, max_bytes, _read):
                    received += piece
                return OutboundResponse(answer.status, bytes(received), pinned.address)
            finally:
                pinned.writer.close()
    # Unresolved first: it SUBCLASSES Refused (a name that does not resolve
    # is refused at registration), so the other order reported every DNS
    # failure as a permanent refusal and UNRESOLVED was unreachable.
    except WebhookTargetUnresolved as exc:
        raise OutboundFailed(OutboundFailure.UNRESOLVED, str(exc)) from None
    except WebhookTargetRefused as exc:
        raise OutboundFailed(OutboundFailure.REFUSED, str(exc)) from None
    except TimeoutError:
        # The host only: a URL may be its own credential (a chat webhook's
        # path is its secret), and this text is stored, logged and answered.
        raise OutboundFailed(
            OutboundFailure.TIMEOUT,
            f"no whole answer from {urlsplit(url).hostname or 'the target'} "
            f"in {timeout_seconds} s",
        ) from None
    except ssl.SSLError as exc:
        raise OutboundFailed(OutboundFailure.TLS, str(exc)) from None
    except BodyBroken as exc:
        kind = OutboundFailure.TOO_LARGE if exc.too_large else OutboundFailure.MALFORMED
        raise OutboundFailed(kind, str(exc)) from None
    except MalformedResponse as exc:
        raise OutboundFailed(OutboundFailure.MALFORMED, str(exc)) from None
    except OSError as exc:
        raise OutboundFailed(
            OutboundFailure.CONNECT, str(exc.strerror or exc)
        ) from None
