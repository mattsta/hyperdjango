"""The service and integration setup pages (plan row D7).

    GET  /services             → The organization's services and teams, with
                                 the forms that create a service, create a
                                 team and put a member on one (the catalog
                                 API's routes, ``catalog_api``: an owner's or
                                 an admin's; anyone else is answered 403)
    GET  /services/{id}        → One service's setup: the URL of every ingest
                                 source, its integration keys (prefix, state,
                                 last use, last refusal), minting a key (shown
                                 once), a test event, and the events it last
                                 received
    POST /services/{id}/test   → Record a test trigger through the intake

A key's verification status is what the platform recorded about it: whether
its source has ever sent (``last_used_at``) and whether ingest refused what
it sent last (``last_refused_at`` / ``last_refusal``, row C33). The URLs are
built on the deployment's ``public_url``, else on the address this page was
asked at.

The test event is a real trigger (``events.record_event``, with no key, by
the person who pressed the button): it opens an incident and pages by the
service's policy, exactly as a monitor's would — that is what it tests.
"""

from collections.abc import Callable

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.escalation_api import WRITER_ROLES
from services.hyperpager.events import EventPayload, record_event
from services.hyperpager.integration_api import ServiceNotFound, key_json
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.events import (
    EventAction,
    IntegrationKey,
    PagerEvent,
    Severity,
)
from services.hyperpager.models.teams import Team, TeamMember
from services.hyperpager.paging import PUBLIC_URL

SERVICES_MAX = 200
TEAMS_MAX = 200
KEYS_MAX = 100
EVENTS_SHOWN = 20
"""The newest events a setup page lists."""
TEST_SOURCE = "hyperpager-test"
_SERVICE_ID_MAX = row_id_ceiling(PagerService)

#: Every ingest source a service's key sends to, with what it is for.
SOURCES: tuple[tuple[str, str], ...] = (
    ("/v2/enqueue", "PagerDuty Events v2 (routing_key in the body)"),
    (
        "/v2/alertmanager",
        "Prometheus Alertmanager webhook (the key as the Basic password)",
    ),
    ("/v2/webhook", "Any JSON webhook through the key's mapping (X-Routing-Key)"),
    ("/v2/sns", "Amazon SNS / CloudWatch alarms (the key as the Basic password)"),
    ("/v2/heartbeats/{name}/ping", "A heartbeat's check-in"),
)


def _base(request) -> str:
    if PUBLIC_URL:
        return PUBLIC_URL
    scheme = "https" if request.is_secure else "http"
    return f"{scheme}://{request.host}"


async def _service(service_id: int) -> PagerService:
    service = None
    if 1 <= service_id <= _SERVICE_ID_MAX:
        service = (
            await PagerService.objects.using(get_db()).filter(id=service_id).first()
        )
    if service is None:
        raise ServiceNotFound(f"no service {service_id}")
    return service


def _event_json(event: PagerEvent) -> JSONObject:
    return {
        "id": event.id,
        "action": event.action.value,
        "summary": event.summary,
        "source": event.source,
        "received_at": format_datetime(event.received_at),
        "alert_id": event.alert_id,
    }


def install_service_pages(app: HyperApp, render: Callable[..., Response]) -> None:
    """Register the service pages; ``render(request, template, ctx)`` is the
    service's page renderer."""
    members = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )
    writers = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
    )

    @app.get("/services")
    @guard(*members)
    async def services_page(request):
        """The organization's services."""
        db = get_db()
        listed = (
            await PagerService.objects.using(db)
            .order_by("name")
            .limit(SERVICES_MAX)
            .all()
        )
        policies = {
            p.id: p.name
            for p in await EscalationPolicy.objects.using(db).only("id", "name").all()
        }
        teams = await Team.objects.using(db).order_by("name").limit(TEAMS_MAX).all()
        members: dict[int, int] = {}
        for row in (
            await TeamMember.objects.using(db)
            .filter(team_id__in=[t.id for t in teams])
            .only("team_id")
            .all()
        ):
            members[row.team_id] = members.get(row.team_id, 0) + 1
        team_names = {t.id: t.name for t in teams}
        return render(
            request,
            "services.html",
            {
                "services": [
                    {
                        "id": s.id,
                        "name": s.name,
                        "team": team_names.get(s.team_id, "")
                        if s.team_id is not None
                        else "",
                        "policy": policies.get(s.escalation_policy_id, "")
                        if s.escalation_policy_id is not None
                        else "",
                    }
                    for s in listed
                ],
                "teams": [
                    {"id": t.id, "name": t.name, "members": members.get(t.id, 0)}
                    for t in teams
                ],
            },
        )

    @app.get("/services/{service_id:int}")
    @guard(*members)
    async def service_page(request, service_id: int):
        """One service's integration setup."""
        db = get_db()
        service = await _service(service_id)
        keys = (
            await IntegrationKey.objects.using(db)
            .filter(service_id=service.id)
            .order_by("-id")
            .limit(KEYS_MAX)
            .all()
        )
        events = (
            await PagerEvent.objects.using(db)
            .filter(service_id=service.id)
            .order_by("-id")
            .limit(EVENTS_SHOWN)
            .all()
        )
        base = _base(request)
        return render(
            request,
            "service_setup.html",
            {
                "service": {"id": service.id, "name": service.name},
                "sources": [
                    {"url": f"{base}{path}", "what": what} for path, what in SOURCES
                ],
                "keys": [key_json(k) for k in keys],
                "events": [_event_json(e) for e in events],
            },
        )

    @app.post("/services/{service_id:int}/test")
    @guard(*writers)
    async def service_test(request, service_id: int):
        """A test trigger, recorded through the intake as a monitor's would be."""
        service = await _service(service_id)
        by = actor_of(request)
        now = utc_now()
        event = await record_event(
            None,
            EventAction.TRIGGER,
            dedup_key=f"{TEST_SOURCE}-{int(now.timestamp() * 1000)}",
            payload=EventPayload(
                summary=f"Test event for {service.name}",
                source=TEST_SOURCE,
                severity=Severity.INFO,
            ),
            actor=by,
            service_id=service.id,
            db=get_db(),
        )
        return Response.json(_event_json(event), status=201)


__all__ = ["SOURCES", "install_service_pages"]
