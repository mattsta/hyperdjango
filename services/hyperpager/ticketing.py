"""Opening a HyperTicket ticket for an incident (row C14, decision D2).

An organization configures its helpdesk (:class:`TicketIntegration`): the
helpdesk's address, an organization key the helpdesk minted with
``hyperticket.tickets.write``, the ticket type, and optionally an urgency
whose incidents open a ticket when they trigger. Then:

* :func:`open_ticket` (a person, ``POST /api/incidents/{id}/ticket``) and
  the auto-open sink (an incident triggered at ``auto_urgency``) place ONE
  outbound call per incident (kind :data:`KIND`, keyed by the incident): a
  ``POST {base}/api/tickets`` naming the incident as the helpdesk's
  ``external_ref`` (``hyperpager:<org>:incident:<id>``) — so a retry, a
  second click or a second trigger is the same ticket, at both ends;
* the key goes in each attempt's ``Authorization`` header
  (``headers_for``), never in the call row, and is never answered;
* the back-link: the ticket's description names the incident, and its
  ``external_url`` is the incident's address here when the deployment has a
  public one;
* the helpdesk's answer (201 opened, 200 the one already opened) is
  recorded as the incident's :class:`IncidentTicket` (``on_settled``), with
  an ``incident.ticket_opened`` activity event; the incident and the call
  carry the record of any refusal.

The pager never waits on the helpdesk: a helpdesk that is down is a call
retried, never a page delayed (D2).
"""

import sys
from dataclasses import dataclass
from urllib.parse import urlsplit

from hyperdjango.audit import EntityRef, record_activity
from hyperdjango.boundedmap import ThreadBoundedMap
from hyperdjango.conf import SettingDefinition, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.native import fast_json_loads, json_dumps_bind
from hyperdjango.orgs import Organization, require_org_id
from hyperdjango.outcalls import (
    URL_MAX,
    CallKind,
    CallState,
    OutboundCall,
    calls_for,
    check_target,
    install_outcalls,
    place_call,
    register_call_kind,
)
from hyperdjango.webhooks import TargetPolicy
from hyperdjango.write_authority import authority_objects
from services.hyperpager.bus import Sink, Subject, Transition, register_sink
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.decide import service_view
from services.hyperpager.models.incidents import Incident, Urgency
from services.hyperpager.models.ticketing import (
    TICKET_NUMBER_MAX,
    TICKET_TYPE_MAX,
    IncidentTicket,
    TicketIntegration,
)
from services.hyperpager.paging import PUBLIC_URL

ALLOW_HTTP = "PAGER_TICKET_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "PAGER_TICKET_ALLOWED_PRIVATE_NETWORKS"

register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: the helpdesk may be a plain-http URL",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses the "
        "helpdesk may be on (a helpdesk on loopback)",
    )
)

TICKETS_PATH = "/api/tickets"
RESPONSE_BYTES = 4096
TITLE_MAX = 300
"""The helpdesk's title bound."""
KEY_MAX = 512

_THIS = sys.modules[__name__]
_integrations = authority_objects(TicketIntegration, _THIS)
_links = authority_objects(IncidentTicket, _THIS)


def target_policy() -> TargetPolicy:
    """Where the helpdesk may be: public https, and the networks the
    deployment's development settings let through."""
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


class TicketingRefused(ValueError):
    """A configuration or an open that cannot be as stated (400)."""


class TicketingNotConfigured(LookupError):
    """The organization has no helpdesk configured (404)."""


class TicketAnswerUnreadable(ValueError):
    """The helpdesk accepted the ticket but its answer names no ticket."""


class TicketingGone(LookupError):
    """The integration a call was placed under was removed before it went."""


register_exception_status(TicketingRefused, 400, safe_detail=True)
register_exception_status(TicketingNotConfigured, 404, safe_detail=True)


# ── The configuration ────────────────────────────────────────────────────────


async def configure(
    *,
    base_url: str,
    api_key: str,
    ticket_type: str = "incident",
    auto_urgency: Urgency | None = None,
    enabled: bool = True,
    db: Database,
) -> TicketIntegration:
    """The organization's helpdesk, saved (replacing the one before)."""
    require_org_id()
    base = base_url.rstrip("/")
    if urlsplit(base).path:
        raise TicketingRefused("the helpdesk's address is its origin (no path)")
    if not 1 <= len(api_key) <= KEY_MAX:
        raise TicketingRefused(f"a helpdesk key is 1 to {KEY_MAX} characters")
    if not 1 <= len(ticket_type) <= TICKET_TYPE_MAX:
        raise TicketingRefused(f"a ticket type is 1 to {TICKET_TYPE_MAX} characters")
    # The platform's target check: a generic 400 that says nothing about
    # what a name resolved to.
    await check_target(KIND.name, base + TICKETS_PATH)
    async with db.transaction():
        await _integrations.using(db).delete()
        integration = TicketIntegration(
            base_url=base,
            api_key=api_key,
            ticket_type=ticket_type,
            auto_urgency=auto_urgency,
            enabled=enabled,
        )
        await integration.save(db=db)
        # Configuration: the sink holds it per generation (_auto_view).
        await CONFIG_WATCH.raise_in(db, require_org_id())
    return integration


async def integration_of(db: Database) -> TicketIntegration | None:
    return await TicketIntegration.objects.using(db).first()


async def remove(db: Database) -> bool:
    """Forget the organization's helpdesk (opened tickets stay linked)."""
    org_id = require_org_id()
    async with db.transaction():
        removed = bool(await _integrations.using(db).delete())
        await CONFIG_WATCH.raise_in(db, org_id)
    return removed


@dataclass(frozen=True, slots=True)
class _HeldAuto:
    generation: int
    integration: TicketIntegration | None


pin_class(_HeldAuto)
AUTO_PER_THREAD = 1024
"""Organizations' helpdesk configurations one thread holds (the one held
longest gives way past it)."""
_AUTO = ThreadBoundedMap[tuple[str, int], _HeldAuto](
    "hyperpager.ticketing_auto", AUTO_PER_THREAD
)


async def _auto_view(db: Database) -> TicketIntegration | None:
    """The organization's helpdesk configuration as the sink reads it —
    every column but the key (nothing decrypted per transition; the key is
    read at each send) — held per thread at the configuration generation
    (configure and remove raise it)."""
    tenant_id = require_org_id()
    generation = await CONFIG_WATCH.current(db, tenant_id)
    held = _AUTO.mine()
    key = (database_tag(db), tenant_id)
    found = held.get(key)
    if found is not None and found.generation == generation:
        return found.integration
    integration = await (
        TicketIntegration.objects.using(db)
        .only("id", "base_url", "ticket_type", "auto_urgency", "enabled")
        .first()
    )
    held[key] = _HeldAuto(generation, integration)
    return integration


async def ticket_of(incident_id: int, db: Database) -> IncidentTicket | None:
    return (
        await IncidentTicket.objects.using(db).filter(incident_id=incident_id).first()
    )


async def calls_of(incident_id: int, db: Database) -> list[OutboundCall]:
    return await calls_for(EntityRef("incident", incident_id), kind=KIND.name, db=db)


# ── Opening ──────────────────────────────────────────────────────────────────


def external_ref(org_slug: str, incident_id: int) -> str:
    """What the helpdesk calls this incident: one ticket per reference."""
    return f"hyperpager:{org_slug}:incident:{incident_id}"


def _body(
    incident: Incident, org_slug: str, service_name: str, ticket_type: str
) -> bytes:
    title = f"[#{incident.id}] {incident.title or 'incident'}"
    return json_dumps_bind(
        {
            "title": title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1] + "…",
            "description": (
                f"HyperPager incident #{incident.id} on {service_name}, "
                f"{incident.urgency.value} urgency."
            ),
            "external_ref": external_ref(org_slug, incident.id),
            "external_url": f"{PUBLIC_URL}/api/incidents/{incident.id}"
            if PUBLIC_URL
            else "",
            "ticket_type": ticket_type,
        }
    )


async def _place(
    incident: Incident, integration: TicketIntegration, db: Database
) -> OutboundCall:
    org = (
        await Organization.objects.using(db)
        .filter(id=require_org_id())
        .only("id", "slug")
        .first()
    )
    view = await service_view(incident.service_id, db)
    assert org is not None and view is not None  # the acting org; the FK
    # One live call per incident; a call that died (the helpdesk down past
    # the retry budget, a refusal, a reconfiguration) leaves the next open
    # free to try again under a key of its own (row C30). The helpdesk's
    # external_ref keeps it one ticket at its end.
    dead = (
        await OutboundCall.objects.using(db)
        .filter(
            kind=KIND.name,
            owner_type="incident",
            owner_id=incident.id,
            state=CallState.DEAD_LETTERED,
        )
        .count()
    )
    return await place_call(
        KIND.name,
        EntityRef("incident", incident.id),
        integration.base_url + TICKETS_PATH,
        idempotency_key=f"{KIND.name}.{incident.id}.{dead}",
        headers=[
            ("Content-Type", "application/json"),
            ("User-Agent", "hyperpager-ticketing/1"),
        ],
        body=_body(incident, org.slug, view.service.name, integration.ticket_type),
        source_id=integration.id,
        db=db,
    )


async def open_ticket(incident_id: int, *, db: Database) -> OutboundCall:
    """Open (once) the helpdesk ticket for one of the organization's
    incidents: the call that does — the one placed before, when one was."""
    async with db.transaction():
        integration = await integration_of(db)
        if integration is None or not integration.enabled:
            raise TicketingNotConfigured("the organization has no helpdesk configured")
        incident = await Incident.objects.using(db).filter(id=incident_id).first()
        if incident is None:
            raise TicketingNotConfigured(f"no incident {incident_id}")
        return await _place(incident, integration, db)


async def _auto(transition: Transition, db: Database) -> None:
    """An incident triggered at the helpdesk's ``auto_urgency`` opens a ticket."""
    if transition.kind != "triggered":
        return
    integration = await _auto_view(db)
    if (
        integration is None
        or not integration.enabled
        or integration.auto_urgency is None
    ):
        return
    if transition.data.get("urgency") != integration.auto_urgency.value:
        return
    incident = await Incident.objects.using(db).filter(id=transition.subject_id).first()
    if incident is not None:
        await _place(incident, integration, db)


async def _authorize(call: OutboundCall, n: int, db: Database) -> list[tuple[str, str]]:
    """The helpdesk key, read at each attempt (never stored with the call)."""
    integration = await integration_of(db)
    if integration is None or integration.id != call.source_id:
        raise TicketingGone(f"call {call.id}: its helpdesk configuration was replaced")
    return [("Authorization", f"Bearer {integration.api_key}")]


async def _settled(call: OutboundCall, db: Database) -> None:
    """The helpdesk's answer, recorded as the incident's ticket. A refusal is
    the call's own record (dead, with its answer); a success this cannot read
    raises :class:`TicketAnswerUnreadable` — kept on the call as its
    ``settle_error``, logged and counted by the platform (row C35) — never a
    success that silently links nothing."""
    status = call.response_status
    if status is None or not 200 <= status <= 299:
        return
    try:
        answer = fast_json_loads(call.response_body)
    except ValueError:
        answer = None
    ticket_id = answer.get("id") if isinstance(answer, dict) else None
    if status not in (200, 201) or not isinstance(ticket_id, int) or ticket_id < 1:
        raise TicketAnswerUnreadable(
            f"the helpdesk answered {status} without a ticket id the pager reads "
            '(an integer "id", with "ticket_number" and "url"); no link recorded'
        )
    assert isinstance(answer, dict)
    number = answer.get("ticket_number")
    path = answer.get("url")
    integration = await integration_of(db)
    base = "" if integration is None else integration.base_url
    link = IncidentTicket(
        incident_id=call.owner_id,
        ticket_id=ticket_id,
        ticket_number=number[:TICKET_NUMBER_MAX] if isinstance(number, str) else "",
        ticket_url=f"{base}{path}"
        if isinstance(path, str)
        and path.startswith("/")
        and len(base) + len(path) <= URL_MAX
        else "",
    )
    made = await _links.using(db).bulk_create(
        [link], ignore_conflicts=True, unique_fields=("incident_id",)
    )
    if made:
        await record_activity(
            "incident.ticket_opened",
            EntityRef("incident", call.owner_id),
            detail={"ticket_id": ticket_id, "ticket_number": link.ticket_number},
        )


KIND = register_call_kind(
    CallKind(
        "pager.ticket",
        "A helpdesk ticket opened for an incident",
        target_policy,
        response_bytes=RESPONSE_BYTES,
        timeout_seconds=10.0,
        headers_for=_authorize,
        on_settled=_settled,
    )
)


def install(queue: JobQueue) -> None:
    """Open tickets on ``queue``: placed by people and by the auto-open sink."""
    install_outcalls(queue)
    register_sink(Sink("ticketing", _auto, subjects=frozenset({Subject.INCIDENT})))


__all__ = [
    "ALLOWED_PRIVATE_NETWORKS",
    "ALLOW_HTTP",
    "KIND",
    "TicketingNotConfigured",
    "TicketingRefused",
    "calls_of",
    "configure",
    "external_ref",
    "install",
    "integration_of",
    "open_ticket",
    "remove",
    "ticket_of",
]
