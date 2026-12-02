"""The one-time links a page's message carries (plan row B9).

    GET  /l/{token}   → What the link will do (nothing is spent: a mail
                        scanner fetching the link changes nothing)
    POST /l/{token}   → Do it: acknowledge or resolve the incident, as the
                        person the link was sent to

The page is made to be read and tapped on a phone (row D5): the incident's
title, urgency, service, alert count and state, and one full-width button.
No session is needed: the link is the credential
(``hyperdjango.onetime``). The POST is the page's own form, so it carries
the page's CSRF token. The action is taken in the link's organization by
``Actor(link.user_id, ActorVia.LINK)``, and only while that person is still
an active member of it.

| Answer | When |
| --- | --- |
| 404 | A forged or unknown link. |
| 410 | An expired or used link; a replay is also recorded as a security event. |
| 409 | An incident already past what the link would do. |
"""

from hyperdjango.app import HyperApp
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.database import get_db
from hyperdjango.onetime import Link, LinkRefusal, LinkRefused, consume, peek
from hyperdjango.orgs import org_context
from hyperdjango.orgs.roster import active_members
from hyperdjango.security import SecurityEvent, arecord_security_event
from services.hyperpager.incidents import IncidentRefused, acknowledge, resolve
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.incidents import Incident
from services.hyperpager.paging import LINK_PURPOSE

_LABELS: frozendict[str, tuple[str, str]] = frozendict(
    {"ack": ("Acknowledge", "acknowledged"), "resolve": ("Resolve", "resolved")}
)
_STATUS: frozendict[LinkRefusal, int] = frozendict(
    {
        LinkRefusal.FORGED: 404,
        LinkRefusal.UNKNOWN: 404,
        LinkRefusal.EXPIRED: 410,
        LinkRefusal.USED: 410,
    }
)


class _NoLongerMember(Exception):
    """The person a link was minted for is no longer an active member."""


def _org_of(link: Link) -> int | None:
    """The organization ``link`` was minted in; None for a link minted in no
    tenant or in a tenant of another kind, whose id is not an organization's."""
    tenant = link.tenant
    if tenant is None or not tenant.is_organization:
        return None
    return tenant.tenant_id


def install_link_routes(app: HyperApp) -> None:
    """Register the one-time link page on ``app``."""

    def page(
        request,
        status: int,
        heading: str,
        message: str,
        confirm: str = "",
        facts: tuple[str, ...] = (),
    ):
        return app.render(
            "link.html",
            {
                "heading": heading,
                "message": message,
                "confirm": confirm,
                "facts": facts,
            },
            status,
            request=request,
        )

    async def facts_of(incident: Incident, tenant_id: int) -> tuple[str, ...]:
        """What a person deciding on a phone needs: how urgent, which service,
        how many alerts, where it stands."""
        with org_context(tenant_id):
            service = (
                await PagerService.objects.using(get_db())
                .filter(id=incident.service_id)
                .first()
            )
        return (
            f"{incident.urgency.value} urgency",
            service.name if service is not None else "",
            f"{incident.alert_count} alert(s)",
            incident.state.value,
        )

    async def refused(request, exc: LinkRefused):
        if exc.reason in (LinkRefusal.USED, LinkRefusal.FORGED):
            await arecord_security_event(
                SecurityEvent.INVALID_TOKEN,
                request,
                detail=f"one-time link {exc.reason.value}",
            )
        return page(request, _STATUS[exc.reason], "This link does nothing", str(exc))

    async def incident_of(link: Link) -> Incident | None:
        org_id = _org_of(link)
        if org_id is None:
            return None
        with org_context(org_id):
            return (
                await Incident.objects.using(get_db())
                .filter(id=link.subject.id)
                .first()
            )

    @app.get("/l/{token}")
    async def link_page(request, token: str):
        """What the link will do; nothing is spent."""
        try:
            link = await peek(LINK_PURPOSE, token, db=get_db())
        except LinkRefused as exc:
            return await refused(request, exc)
        incident = await incident_of(link)
        if incident is None:
            return page(request, 404, "This link does nothing", "no such incident")
        verb, _done = _LABELS[link.action]
        org_id = _org_of(link)
        assert org_id is not None  # incident_of found it in one
        return page(
            request,
            200,
            f"{verb} incident #{incident.id}",
            incident.title,
            confirm=verb,
            facts=await facts_of(incident, org_id),
        )

    @app.post("/l/{token}")
    async def link_act(request, token: str):
        """Spend the link and do what it says."""
        db = get_db()
        # The spend and the action are ONE transaction: an action that is
        # refused or fails rolls the spend back, so the link still works
        # for the retry — it is used only by what it did.
        try:
            async with db.transaction():
                link = await consume(LINK_PURPOSE, token, db=db)
                org_id = _org_of(link)
                if org_id is None or not await active_members(
                    db, org_id, [link.user_id]
                ):
                    raise _NoLongerMember
                done = _LABELS[link.action][1]
                by = Actor(link.user_id, ActorVia.LINK)
                with org_context(org_id):
                    if link.action == "ack":
                        moved = await acknowledge(link.subject.id, by=by, db=db)
                    else:
                        moved = await resolve(link.subject.id, by=by, db=db)
        except LinkRefused as exc:
            return await refused(request, exc)
        except _NoLongerMember:
            return page(
                request, 403, "This link does nothing", "you are no longer a member"
            )
        except IncidentRefused as exc:
            return page(request, 409, "This link does nothing now", str(exc))
        return page(request, 200, f"Incident #{moved.id} {done}", moved.title)


__all__ = ["install_link_routes"]
