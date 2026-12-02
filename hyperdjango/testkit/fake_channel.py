"""A fault-injecting message channel for tests (``hyperdjango.messaging``).

``FakeChannel`` is a :class:`~hyperdjango.messaging.ChannelAdapter` whose
answers a test scripts per address: each send to an address takes the next
mode of its script (``script("+1555", "retry", "retry", "ok")``), and an
address with no script left answers ``ok``. Modes:

* ``ok`` — SENT, with a provider id ``fake-<delivery>-<n>``;
* ``retry`` — RETRY (a 5xx, a throttle);
* ``permanent`` — PERMANENT (a number that does not exist);
* ``hang`` — never answers (the platform's timeout decides);
* ``raise`` — the adapter raises (a bug in a provider client).

Every request it was handed is kept in ``sent`` (sends run on the durable
queue's worker threads, so the record is locked).
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango.messaging import (
    INBOUND_MESSAGES_MAX,
    RECEIPTS_PER_CALLBACK_MAX,
    ChannelCapability,
    ChannelSetting,
    DeliveryReceipt,
    InboundMessage,
    InboundRefused,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
)
from hyperdjango.native._crypto import hmac_sha256_verify, signing_key
from hyperdjango.request import Request

MODES = frozenset({"ok", "retry", "permanent", "hang", "raise"})


@dataclass(slots=True, eq=False)
class FakeChannel:
    """A scripted channel; ``name`` is what contacts are added on."""

    name: str = "fake"
    provider: str = "fake"
    capabilities: frozenset[ChannelCapability] = frozenset(
        {
            ChannelCapability.SEND,
            ChannelCapability.RECEIPTS,
            ChannelCapability.VERIFICATION,
        }
    )
    settings: tuple[ChannelSetting, ...] = ()
    address_grammar: str = "any non-empty text without surrounding spaces"
    #: The secret a test's "provider" signs its inbound callbacks with
    #: (``X-Fake-Signature``: HMAC-SHA256 of the body, hex). Inbound is only
    #: accepted when INBOUND is among ``capabilities`` and this is set.
    inbound_secret: str = ""
    sent: list[MessageRequest] = field(default_factory=list)
    _scripts: dict[str, list[str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def checked_address(self, address: str) -> str:
        if not address or address != address.strip():
            raise ValueError(f"{address!r} is not an address")
        return address

    def script(self, address: str, *modes: str) -> None:
        """Answer the next sends to ``address`` with ``modes``, in order."""
        unknown = set(modes) - MODES
        if unknown:
            raise ValueError(f"unknown modes {sorted(unknown)}")
        with self._lock:
            self._scripts[address] = list(modes)

    async def parse_inbound(self, request: Request) -> tuple[InboundMessage, ...]:
        """A callback signed with ``inbound_secret``; its JSON body is
        ``{"messages": [{"address", "text", "id"?, "in_reply_to"?}]}`` --
        ``id`` the provider's own id for the message (none: "")."""
        body = request.body
        signature = request.headers.get("x-fake-signature", "")
        if not self.inbound_secret or not hmac_sha256_verify(
            signing_key(self.inbound_secret), body, signature
        ):
            raise InboundRefused("bad or missing X-Fake-Signature")
        try:
            payload = await request.json()
            items = payload["messages"]
            if len(items) > INBOUND_MESSAGES_MAX:
                raise InboundRefused(
                    f"a callback carries at most {INBOUND_MESSAGES_MAX} messages"
                )
            # bounded: INBOUND_MESSAGES_MAX — refused just above.
            return tuple(
                InboundMessage(
                    address=str(item["address"]),
                    text=str(item["text"]),
                    in_reply_to=str(item.get("in_reply_to", "")),
                    provider_message_id=str(item.get("id", "")),
                )
                for item in items
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InboundRefused(f"malformed callback: {exc}") from None

    async def parse_receipts(self, request: Request) -> tuple[DeliveryReceipt, ...]:
        """A delivery callback signed with ``inbound_secret`` like an inbound
        one; its JSON body is ``{"receipts": [{"id", "delivered"}]}`` --
        ``id`` the provider id a send answered (``fake-<delivery>-<n>``)."""
        body = request.body
        signature = request.headers.get("x-fake-signature", "")
        if not self.inbound_secret or not hmac_sha256_verify(
            signing_key(self.inbound_secret), body, signature
        ):
            raise InboundRefused("bad or missing X-Fake-Signature")
        try:
            payload = await request.json()
            items = payload["receipts"]
            if len(items) > RECEIPTS_PER_CALLBACK_MAX:
                raise InboundRefused(
                    f"a callback carries at most {RECEIPTS_PER_CALLBACK_MAX} receipts"
                )
            # bounded: RECEIPTS_PER_CALLBACK_MAX — refused just above.
            return tuple(
                DeliveryReceipt(
                    provider_message_id=str(item["id"]),
                    delivered=bool(item["delivered"]),
                )
                for item in items
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InboundRefused(f"malformed callback: {exc}") from None

    def sent_to(self, address: str) -> list[MessageRequest]:
        with self._lock:
            return [r for r in self.sent if r.address == address]

    async def send(self, request: MessageRequest) -> MessageOutcome:
        with self._lock:
            self.sent.append(request)
            script = self._scripts.get(request.address)
            mode = script.pop(0) if script else "ok"
            n = sum(1 for r in self.sent if r.delivery_id == request.delivery_id)
        if mode == "hang":
            await asyncio.Event().wait()
        if mode == "raise":
            raise ConnectionError(f"fake provider broke on {request.address}")
        if mode == "retry":
            return MessageOutcome(OutcomeKind.RETRY, detail="fake: try later")
        if mode == "permanent":
            return MessageOutcome(OutcomeKind.PERMANENT, detail="fake: no such address")
        return MessageOutcome(
            OutcomeKind.SENT, provider_message_id=f"fake-{request.delivery_id}-{n}"
        )


__all__ = ["MODES", "FakeChannel"]
