"""The ASGI WebSocket with its transport replaced by a recorder.

A test that checks WebSocket authentication or a handler reads the handshake
through the REAL accessors: ``query()`` / ``query_params`` (the one query
parser, which refuses bytes that are not UTF-8 by name), ``cookies``, ``headers``,
``path_params``. Only the transport is recorded instead of sent. A hand-rolled
double built from ``query_string`` alone parsed the query a second way and broke
the moment the platform started reading ``ws.query``. This class cannot drift
from the platform, because it is the platform's class.
"""

from __future__ import annotations

import json

from hyperdjango.websocket import WebSocket

type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)


class RecordingWebSocket(WebSocket):
    """``WebSocket`` over a synthetic ASGI scope, with accept/close/send recorded."""

    def __init__(
        self,
        query_string: str = "",
        headers: dict[str, str] | None = None,
        path: str = "/ws",
        path_params: dict[str, str | int | float | bool] | None = None,
    ) -> None:
        raw_headers = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ]
        super().__init__(
            {
                "path": path,
                "headers": raw_headers,
                # surrogatepass: a test may hand a lone surrogate to prove the
                # parser refuses it, not have the double refuse it first.
                "query_string": query_string.encode("utf-8", "surrogatepass"),
                "path_params": path_params or {},
                "subprotocols": [],
                "extensions": {},
            },
            None,
            None,
        )
        self.close_code: int = 0
        self.close_reason: str = ""
        self.sent_messages: list[JsonValue] = []

    @property
    def accepted(self) -> bool:
        return self._accepted

    @property
    def closed(self) -> bool:
        return self._closed

    async def accept(self, subprotocol: str | None = None) -> None:
        self._accepted = True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self._closed = True
        self.close_code = code
        self.close_reason = reason

    async def send_json(self, data: JsonValue) -> None:
        self.sent_messages.append(data)

    async def send_text(self, data: str) -> None:
        self.sent_messages.append(json.loads(data))

    async def receive_text(self) -> str:
        return ""
