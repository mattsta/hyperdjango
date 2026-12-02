"""A message channel whose provider is an HTTP endpoint the test runs.

:class:`~hyperdjango.testkit.fake_channel.FakeChannel` lives in the test's own
process, and a server the test started as a subprocess never sees it: that
server sends through the channels ITS process installed. ``RelayChannel`` is
the same idea across the process boundary. Each send is one HTTP ``POST`` of
the message, as JSON, to ``<HTTP_RELAY_CHANNEL_URL>/<address>`` -- a
:class:`~hyperdjango.testkit.webhook_receiver.Receiver` the test runs -- and
the receiver's answer is the provider's: 2xx is SENT, 4xx PERMANENT, anything
else RETRY. A receiver that holds the request (``Answer(hold=True)``) is a
provider that never answers: the platform's send timeout decides, or the
process sending it dies with the request in flight.

A server installs it the way a deployment installs a provider: as a
``hyperdjango.channels`` entry point of an installed distribution.
:func:`write_plugin_site` writes one -- a module that registers the channel
and a ``.dist-info`` declaring the entry point -- into a directory the test
puts on the server's ``PYTHONPATH``. A test process that sends messages
itself registers :class:`RelayChannel` directly.

Every POST carries ``X-Relay-Pid``, the sending process's pid, so a test that
must stop the process with a message in flight knows which of its servers
that is. The JSON body carries the delivery id and its idempotency key: a
receiver deduplicates on the key, as a real provider does.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from hyperdjango.immortal import immortal
from hyperdjango.messaging import (
    CHANNEL_ENTRY_POINT_GROUP,
    ChannelCapability,
    ChannelSetting,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
)
from hyperdjango.native import fast_json_dumps

#: The channel name a contact method is added on.
RELAY_CHANNEL: Final = "relay"
#: The setting naming the receiver's base URL (``HYPER_HTTP_RELAY_CHANNEL_URL``).
URL_SETTING: Final = "HTTP_RELAY_CHANNEL_URL"
#: The module :func:`write_plugin_site` writes; its import registers the channel.
PLUGIN_MODULE: Final = "hd_relay_channel_plugin"
#: The longest answer read back: the receiver's status line, headers and body.
ANSWER_MAX_BYTES: Final = 64 * 1024

#: One URL path segment: what an address may be.
_ADDRESS = immortal(re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z"))
#: ``HTTP/1.1 200 OK``: the status code of an answer's first line.
_STATUS_LINE = immortal(re.compile(rb"HTTP/1\.[01] (\d{3})"))


@dataclass(frozen=True, slots=True)
class RelayChannel:
    """Messages as POSTs to a test's receiver (see the module docstring)."""

    name: str = RELAY_CHANNEL
    provider: str = "relay"
    capabilities: frozenset[ChannelCapability] = frozenset(
        {ChannelCapability.SEND, ChannelCapability.VERIFICATION}
    )
    settings: tuple[ChannelSetting, ...] = (
        ChannelSetting(
            URL_SETTING, "the test receiver's base URL, http://127.0.0.1:<port>"
        ),
    )
    address_grammar: str = (
        "lower-case letters, digits and hyphens, at most 63: one URL path segment"
    )

    def checked_address(self, address: str) -> str:
        if not _ADDRESS.match(address):
            raise ValueError(f"{address!r} is not a relay address")
        return address

    async def send(self, request: MessageRequest) -> MessageOutcome:
        base = self.settings[0].value()
        target = urlsplit(base)
        if target.scheme != "http" or target.hostname is None or target.port is None:
            return MessageOutcome(
                OutcomeKind.PERMANENT,
                detail=f"{URL_SETTING} is not an http://host:port URL: {base!r}",
            )
        body = fast_json_dumps(
            {
                "delivery_id": request.delivery_id,
                "idempotency_key": request.idempotency_key,
                "channel": request.channel,
                "address": request.address,
                "subject": request.subject,
                "body": request.body,
            }
        )
        path = f"{target.path.rstrip('/')}/{request.address}"
        head = (
            f"POST {path} HTTP/1.1\r\nHost: {target.hostname}:{target.port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            f"X-Relay-Pid: {os.getpid()}\r\nConnection: close\r\n\r\n"
        ).encode()
        # The whole exchange is bounded by the platform's send timeout
        # (messaging wraps every adapter's send in it); the read is bounded by
        # ANSWER_MAX_BYTES, so a receiver that streams forever is refused.
        reader, writer = await asyncio.open_connection(target.hostname, target.port)
        try:
            writer.write(head + body)
            await writer.drain()
            answer = await reader.read(ANSWER_MAX_BYTES)
        finally:
            writer.close()
        matched = _STATUS_LINE.match(answer)
        if matched is None:
            return MessageOutcome(
                OutcomeKind.RETRY, detail=f"no HTTP answer: {answer[:80]!r}"
            )
        status = int(matched.group(1))
        if 200 <= status < 300:
            return MessageOutcome(
                OutcomeKind.SENT, provider_message_id=f"relay-{request.delivery_id}"
            )
        if 400 <= status < 500:
            return MessageOutcome(OutcomeKind.PERMANENT, detail=f"receiver: {status}")
        return MessageOutcome(OutcomeKind.RETRY, detail=f"receiver: {status}")


_PLUGIN_SOURCE: Final = f'''"""The relay message channel, installed as a plugin.

Written by hyperdjango.testkit.http_channel.write_plugin_site: importing it
(the {RELAY_CHANNEL!r} entry point of the hyperdjango.channels group) registers
the channel.
"""

from hyperdjango.messaging import register_channel
from hyperdjango.testkit.http_channel import RelayChannel

register_channel(RelayChannel())
'''


def write_plugin_site(site: Path) -> Path:
    """Write the relay channel as an installed plugin distribution into
    ``site`` (created): the module and a ``.dist-info`` declaring its
    ``hyperdjango.channels`` entry point. Put ``site`` on a server's
    ``PYTHONPATH`` and the server installs the channel on its first lookup.
    Returns ``site``."""
    site.mkdir(parents=True, exist_ok=True)
    (site / f"{PLUGIN_MODULE}.py").write_text(_PLUGIN_SOURCE)
    info = site / f"{PLUGIN_MODULE}-1.0.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {PLUGIN_MODULE}\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        f"[{CHANNEL_ENTRY_POINT_GROUP}]\n{RELAY_CHANNEL} = {PLUGIN_MODULE}\n"
    )
    return site


__all__ = [
    "ANSWER_MAX_BYTES",
    "PLUGIN_MODULE",
    "RELAY_CHANNEL",
    "URL_SETTING",
    "RelayChannel",
    "write_plugin_site",
]
