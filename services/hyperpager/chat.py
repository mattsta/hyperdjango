"""Chat channels: a service's incidents post to Slack or Teams (row C13).

An operator registers, per service, a :class:`ChatChannel` — an incoming
webhook URL, its kind (``slack`` / ``teams``) and the incident moves it
posts on (:data:`CHAT_TYPES`). Every such move on the bus is, for each
enabled channel naming its type, one platform outbound call
(``hyperdjango.outcalls``, kind :data:`KIND`):

* placed in the transition's transaction, keyed by (channel, transition):
  a re-published move is not a second post;
* its body the message in the channel's own shape — Slack ``text`` plus
  Block Kit ``blocks`` (text escaped as Slack asks: ``&``, ``<``, ``>``),
  Teams an Adaptive Card attachment (markdown characters escaped) — saying
  what moved, the incident, its service, urgency and alert count;
* with link buttons — Acknowledge and Resolve while the incident allows
  them — to ``{public_url}/chat/{org}/incidents/{id}/{action}`` when the
  deployment has a public address: a page that acts signed in, as the
  person who opened it, after they confirm (``chat_api``). A channel is
  shared, so the link is no credential;
* the URL is the channel's credential: stored encrypted, dialled through
  the kind's ``target_for`` at every attempt, never answered, and the call
  row keeps only its host;
* the targets are https and public unless the deployment's own pair of
  development settings opens them (``PAGER_CHAT_ALLOW_HTTP``,
  ``PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS``) — checked when a channel is
  saved, and again at every send; a 2xx is a post, a 5xx/408/429 retried,
  any other answer (Slack's ``invalid_payload``, ``channel_is_archived``) is
  dead with the answer recorded.
"""

import html
import re
import sys
from collections.abc import Callable
from urllib.parse import urlsplit

from hyperdjango.audit import EntityRef
from hyperdjango.conf import SettingDefinition, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.native import json_dumps_bind
from hyperdjango.orgs import Organization, require_org_id
from hyperdjango.outcalls import (
    CallKind,
    OutboundCall,
    calls_for,
    check_target,
    install_outcalls,
    place_call,
    register_call_kind,
)
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.webhooks import EVENT_ID_HEADER, TargetPolicy
from hyperdjango.write_authority import authority_objects
from services.hyperpager.bus import Sink, Subject, Transition, register_sink
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.decide import service_view
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.chat import CHAT_NAME_MAX, ChatChannel, ChatKind
from services.hyperpager.models.incidents import Incident, IncidentState
from services.hyperpager.paging import PUBLIC_URL

ALLOW_HTTP = "PAGER_CHAT_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS"

register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: a chat channel may post to a plain-http URL",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses a chat "
        "channel may post to (a receiver on loopback)",
    )
)

CHAT_TYPES: frozenset[str] = frozenset(
    {
        "pager.incident.triggered",
        "pager.incident.acknowledged",
        "pager.incident.resolved",
    }
)
"""The incident moves a channel can post on."""

CHANNELS_PER_SERVICE_MAX = 8
RESPONSE_BYTES = 2048
"""How much of a channel's answer is kept (Slack answers ``ok`` or an error
word)."""
TITLE_BUDGET = 2000
"""The most characters an incident's title takes in a message AS ESCAPED
(escaping can grow it fivefold — ``&`` is ``&amp;``): with the headline,
facts and service name, a Slack section stays under its 3000."""
ACTIONS = frozendict({"ack": "Acknowledge", "resolve": "Resolve"})
"""The verbs a message links to, by the path word."""

_HEADLINES = frozendict(
    {
        "triggered": "Triggered",
        "acknowledged": "Acknowledged",
        "resolved": "Resolved",
    }
)
# What Adaptive Card markdown makes a link, emphasis or code of: escaped
# (CommonMark backslash escapes), so a summary a source sent cannot become a
# link in the channel. Nothing else is touched (a host name reads as sent).
_CARD_MARKDOWN = immortal(re.compile(r"([\\`*_\[\]()~])"))

_writes = authority_objects(ChatChannel, sys.modules[__name__])


def target_policy() -> TargetPolicy:
    """The URLs a chat channel may post to: public https, and the networks
    the deployment's development settings let through."""
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


class ChatRefused(ValueError):
    """A channel that cannot be saved as stated (400)."""


class ChatNotFound(LookupError):
    """No such channel in the acting organization (404)."""


class ChatGone(LookupError):
    """The channel a post was placed for was deleted before it was sent."""


register_exception_status(ChatRefused, 400, safe_detail=True)
register_exception_status(ChatNotFound, 404, safe_detail=True)


# ── The configuration ────────────────────────────────────────────────────────


def _checked_types(event_types: list[str]) -> list[str]:
    chosen = sorted(set(event_types))
    unknown = [t for t in chosen if t not in CHAT_TYPES]
    if not chosen or unknown:
        raise ChatRefused(
            "a channel posts on one or more of "
            + ", ".join(sorted(CHAT_TYPES))
            + (f" (not {', '.join(unknown)})" if unknown else "")
        )
    return chosen


async def _checked_url(url: str) -> str:
    """The URL's host, once the platform's target check passes (refused
    with a generic 400 detail: it must not describe what a name resolved
    to)."""
    await check_target(KIND.name, url)
    host = urlsplit(url).hostname
    if not host:
        raise ChatRefused("a channel's URL names a host")
    return host


async def create_channel(
    service_id: int,
    *,
    name: str,
    kind: ChatKind,
    url: str,
    event_types: list[str],
    db: Database,
) -> ChatChannel:
    """Register a channel on one of the organization's services."""
    org_id = require_org_id()
    if not 1 <= len(name) <= CHAT_NAME_MAX:
        raise ChatRefused(f"a name is 1 to {CHAT_NAME_MAX} characters")
    types = _checked_types(event_types)
    host = await _checked_url(url)
    async with db.transaction():
        if not await PagerService.objects.using(db).filter(id=service_id).exists():
            raise ChatNotFound(f"no service {service_id}")
        channels = ChatChannel.objects.using(db).filter(service_id=service_id)
        if await channels.count() >= CHANNELS_PER_SERVICE_MAX:
            raise ChatRefused(
                f"a service has at most {CHANNELS_PER_SERVICE_MAX} chat channels"
            )
        if await channels.filter(name=name).exists():
            raise ChatRefused(f"the service has a channel named {name!r}")
        channel = ChatChannel(
            service_id=service_id,
            name=name,
            kind=kind,
            url=url,
            host=host,
            event_types=types,
        )
        await channel.save(db=db)
        await CONFIG_WATCH.raise_in(db, org_id)
    return channel


async def get_channel(channel_id: int, db: Database) -> ChatChannel:
    found = await ChatChannel.objects.using(db).filter(id=channel_id).first()
    if found is None:
        raise ChatNotFound(f"no chat channel {channel_id}")
    return found


async def update_channel(
    channel_id: int,
    *,
    url: str | None = None,
    event_types: list[str] | None = None,
    enabled: bool | None = None,
    db: Database,
) -> ChatChannel:
    """Change where a channel posts, on which moves, and whether it is on."""
    org_id = require_org_id()
    changes: dict[str, str | bool | list[str]] = {}
    if url is not None:
        changes["host"] = await _checked_url(url)
        changes["url"] = url
    if event_types is not None:
        changes["event_types"] = _checked_types(event_types)
    if enabled is not None:
        changes["enabled"] = enabled
    async with db.transaction():
        await get_channel(channel_id, db)
        if changes:
            await _writes.using(db).filter(id=channel_id).update(**changes)
            await CONFIG_WATCH.raise_in(db, org_id)
    return await get_channel(channel_id, db)


async def delete_channel(channel_id: int, db: Database) -> None:
    """Remove a channel (its recorded posts stay, as their incident's)."""
    org_id = require_org_id()
    async with db.transaction():
        await get_channel(channel_id, db)
        await _writes.using(db).filter(id=channel_id).delete()
        await CONFIG_WATCH.raise_in(db, org_id)


async def channels_for(service_id: int, db: Database) -> list[ChatChannel]:
    return (
        await ChatChannel.objects.using(db)
        .filter(service_id=service_id)
        .order_by("name")
        .all()
    )


async def calls_of(incident_id: int, db: Database) -> list[OutboundCall]:
    """The chat posts of one of the organization's incidents (the caller has
    checked the incident is the organization's), newest first."""
    return await calls_for(EntityRef("incident", incident_id), kind=KIND.name, db=db)


# ── The messages ─────────────────────────────────────────────────────────────


def links_for(incident: Incident, org_slug: str) -> list[tuple[str, str]]:
    """``(label, url)`` per verb the incident still allows, when the
    deployment has a public address (none otherwise)."""
    if not PUBLIC_URL:
        return []
    allowed = {
        IncidentState.TRIGGERED: ("ack", "resolve"),
        IncidentState.ACKNOWLEDGED: ("resolve",),
        IncidentState.RESOLVED: (),
    }[incident.state]
    return [
        (
            ACTIONS[action],
            f"{PUBLIC_URL}/chat/{org_slug}/incidents/{incident.id}/{action}",
        )
        for action in allowed
    ]


def _slack_escape(text: str) -> str:
    return html.escape(text, quote=False)


def _cut(text: str, escape: Callable[[str], str], budget: int) -> str:
    """``text`` escaped, at most ``budget`` characters: past it, cut between
    whole characters (an entity or escape is never split) and ended "…"."""
    whole = escape(text)
    if len(whole) <= budget:
        return whole
    out: list[str] = []
    used = 0
    for char in text:
        piece = escape(char)
        if used + len(piece) > budget - 1:
            break
        out.append(piece)
        used += len(piece)
    return "".join(out) + "…"


def _title(incident: Incident) -> str:
    return incident.title or f"incident #{incident.id}"


def slack_message(
    transition: Transition,
    incident: Incident,
    service_name: str,
    links: list[tuple[str, str]],
) -> JSONObject:
    """A Slack incoming-webhook message: ``text`` (the notification line)
    and Block Kit ``blocks`` — the headline, the facts, the link buttons."""
    headline = _HEADLINES.get(transition.kind, transition.kind.capitalize())
    title = _cut(_title(incident), _slack_escape, TITLE_BUDGET)
    service = _slack_escape(service_name)
    facts = (
        f"#{incident.id} · {service} · {incident.urgency.value} urgency · "
        f"{incident.alert_count} alert{'s' if incident.alert_count != 1 else ''}"
    )
    blocks: list[JSONValue] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{headline}:* {title}\n{facts}"},
        }
    ]
    if links:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": label},
                        "url": url,
                        "action_id": f"hyperpager-{label.lower()}",
                    }
                    for label, url in links
                ],
            }
        )
    return {"text": f"{headline}: {title} ({service})", "blocks": blocks}


def _card_text(text: str) -> str:
    return _CARD_MARKDOWN.sub(r"\\\1", text)


def teams_message(
    transition: Transition,
    incident: Incident,
    service_name: str,
    links: list[tuple[str, str]],
) -> JSONObject:
    """A Teams Workflows message: one Adaptive Card attachment — the
    headline, a fact set, ``Action.OpenUrl`` buttons."""
    headline = _HEADLINES.get(transition.kind, transition.kind.capitalize())
    card: JSONObject = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
            {
                "type": "TextBlock",
                "text": f"{headline}: {_cut(_title(incident), _card_text, TITLE_BUDGET)}",
                "weight": "Bolder",
                "wrap": True,
            },
            {
                "type": "FactSet",
                "facts": [
                    {"title": "Incident", "value": f"#{incident.id}"},
                    {"title": "Service", "value": _card_text(service_name)},
                    {"title": "Urgency", "value": incident.urgency.value},
                    {"title": "Alerts", "value": str(incident.alert_count)},
                ],
            },
        ],
        "actions": [
            {"type": "Action.OpenUrl", "title": label, "url": url}
            for label, url in links
        ],
    }
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": card,
            }
        ],
    }


def message_of(
    kind: ChatKind,
    transition: Transition,
    incident: Incident,
    service_name: str,
    links: list[tuple[str, str]],
) -> bytes:
    """The body a channel of ``kind`` is posted."""
    match kind:
        case ChatKind.SLACK:
            message = slack_message(transition, incident, service_name, links)
        case ChatKind.TEAMS:
            message = teams_message(transition, incident, service_name, links)
    return json_dumps_bind(message)


# ── The posts ────────────────────────────────────────────────────────────────


async def _deliver(transition: Transition, db: Database) -> None:
    view = await service_view(transition.service_id, db)
    if view is None:
        return
    wanted = [c for c in view.chats if transition.event_type in c.event_types]
    if not wanted:
        return
    incident = await Incident.objects.using(db).filter(id=transition.subject_id).first()
    org = (
        await Organization.objects.using(db)
        .filter(id=transition.org_id)
        .only("id", "slug")
        .first()
    )
    if incident is None or org is None:
        return
    links = links_for(incident, org.slug)
    for channel in wanted:
        await place_call(
            KIND.name,
            EntityRef("incident", incident.id),
            f"https://{channel.host}/",
            idempotency_key=f"{KIND.name}.{channel.id}.{transition.event_id}",
            headers=[
                ("Content-Type", "application/json"),
                ("User-Agent", "hyperpager-chat/1"),
                (EVENT_ID_HEADER, transition.event_id),
            ],
            body=message_of(
                channel.kind, transition, incident, view.service.name, links
            ),
            source_id=channel.id,
            db=db,
        )


async def _target(call: OutboundCall, db: Database) -> str:
    """The channel's URL, read at each attempt (it is its credential)."""
    if call.source_id is None:
        raise ChatGone(f"call {call.id} names no chat channel")
    channel = await ChatChannel.objects.using(db).filter(id=call.source_id).first()
    if channel is None:
        raise ChatGone(f"chat channel {call.source_id} was deleted")
    return channel.url


KIND = register_call_kind(
    CallKind(
        "pager.chat",
        "A chat channel posted on an incident's move",
        target_policy,
        response_bytes=RESPONSE_BYTES,
        timeout_seconds=10.0,
        target_for=_target,
    )
)


def install(queue: JobQueue) -> None:
    """Post chat messages on ``queue``, from every incident transition."""
    install_outcalls(queue)
    register_sink(Sink("chat", _deliver, subjects=frozenset({Subject.INCIDENT})))


__all__ = [
    "ACTIONS",
    "ALLOWED_PRIVATE_NETWORKS",
    "ALLOW_HTTP",
    "CHAT_TYPES",
    "KIND",
    "ChatNotFound",
    "ChatRefused",
    "calls_of",
    "channels_for",
    "create_channel",
    "delete_channel",
    "get_channel",
    "install",
    "links_for",
    "message_of",
    "slack_message",
    "teams_message",
    "update_channel",
]
