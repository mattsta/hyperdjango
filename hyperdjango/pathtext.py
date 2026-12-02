"""A request path as text, or no path at all.

A path whose octets, percent-decoded, are not UTF-8 names no route. Every
dispatch path answers it with the unified 404 before any lookup. Otherwise a
handler would read the same bytes one way under the native server (invalid
bytes escaped to lone surrogates) and another under an ASGI server (replaced
with U+FFFD). The native server decides it in ``zig/src/path_param.zig``
(``decodedIsText``); this module is the same rule for the ASGI entry points
and the TestClient.

A ``+`` in a path is a literal plus (only a query string reads it as a space),
and a ``%`` not followed by two hex digits stands for itself — the native
decoder's reading.
"""

from hyperdjango.native import url_decode_bytes

type Scope = dict[str, str | bytes | int | list[tuple[bytes, bytes]] | None]


def decode_path(raw: bytes) -> str | None:
    """``raw`` (a path as the octets on the wire) percent-decoded and read as
    UTF-8; ``None`` when those octets are not UTF-8 text."""
    try:
        return url_decode_bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None


def scope_path(scope: Scope) -> str | None:
    """The path of an ASGI connection, judged by the rule above.

    ``raw_path`` (the octets as received) is the authority when the server
    provides it. ``path`` has already been decoded by the server, which may
    have replaced invalid bytes (so the decision cannot be recovered from it),
    so it is only the fallback. A ``path`` holding a lone surrogate — a server
    that escaped the invalid bytes — is refused."""
    raw = scope.get("raw_path")
    if isinstance(raw, bytes):
        return decode_path(raw)
    path = scope.get("path", "/")
    if not isinstance(path, str):
        return None
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return path
