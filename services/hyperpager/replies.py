"""Acknowledge and resolve from the page itself, by replying (plan row H2).

A page reaches a person through a channel; a channel that takes INBOUND
messages (a text-message provider, a chat bot) lets them answer it. The
platform's inbound contract (``hyperdjango.messaging``) verifies the
provider's callback, finds the person's VERIFIED contact method and the page
message the reply answers, and hands it here. This module decides what the
reply means:

| Reply (first word, any case) | Does |
| --- | --- |
| ``ack``, ``a``, ``1``, ``acknowledge`` | acknowledge the incident |
| ``resolve``, ``r``, ``2``, ``resolved`` | resolve it |
| anything else | nothing (``ignored``) |

The action is taken as ``Actor(person, ActorVia.CHANNEL)`` in the page's
organization, only by the person that page was sent to and only while they
are still an active member of it — the same rules the one-time links follow
(``links_api``). An incident already past what the reply asks is
``refused``, and the reply changes nothing.
"""

import re

from hyperdjango.app import HyperApp
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.messaging import InboundReply, mount_inbound_routes, on_inbound
from hyperdjango.orgs import org_context
from hyperdjango.orgs.roster import active_members
from services.hyperpager.incidents import IncidentRefused, acknowledge, resolve
from services.hyperpager.models.escalation_runs import Page

#: A reply's leading word: letters and digits, whatever follows.
_FIRST_WORD = immortal(re.compile(r"[A-Za-z0-9]+"))

#: The purpose page messages are sent under (``paging._send``).
PAGE_MESSAGE_PURPOSE = "pager.page"

_VERBS: frozendict[str, str] = frozendict(
    {
        "ack": "ack",
        "a": "ack",
        "1": "ack",
        "acknowledge": "ack",
        "resolve": "resolve",
        "r": "resolve",
        "2": "resolve",
        "resolved": "resolve",
    }
)


def reply_verb(text: str) -> str | None:
    """What a reply asks: ``ack``, ``resolve``, or None — read from its
    leading word, so ``ACK, looking`` and ``1.`` count."""
    first = _FIRST_WORD.match(text.strip())
    return _VERBS.get(first.group(0).lower()) if first else None


def _page_id(idempotency_key: str) -> int | None:
    """The page a page message was sent for: its key is ``page:<id>:…``."""
    parts = idempotency_key.split(":")
    if (
        len(parts) < 2
        or parts[0] != "page"
        or not parts[1].isascii()
        or not parts[1].isdigit()
    ):
        return None
    return int(parts[1])


async def page_reply(reply: InboundReply, db: Database) -> str:
    """The inbound handler for page messages."""
    verb = reply_verb(reply.text)
    if verb is None:
        return "ignored"
    delivery = reply.delivery
    page_id = _page_id(delivery.idempotency_key) if delivery is not None else None
    if page_id is None:
        return "unhandled"
    page = await Page.objects.using(db).unscoped().filter(id=page_id).first()
    if page is None or page.user_id != reply.contact.user_id or page.tenant_id is None:
        return "refused"
    if not await active_members(db, page.tenant_id, [page.user_id]):
        return "refused"
    by = Actor(page.user_id, ActorVia.CHANNEL)
    try:
        with org_context(page.tenant_id):
            if verb == "ack":
                await acknowledge(page.incident_id, by=by, db=db)
            else:
                await resolve(page.incident_id, by=by, db=db)
    except IncidentRefused:
        return "refused"
    return verb


def install_reply_handling(app: HyperApp) -> str:
    """Take page replies on ``app``: the handler for page messages and the
    platform's inbound callback route. Returns that route's prefix, which
    the application exempts from CSRF (the provider's signature is the
    callback's only credential)."""
    on_inbound(PAGE_MESSAGE_PURPOSE, page_reply)
    return mount_inbound_routes(app)
