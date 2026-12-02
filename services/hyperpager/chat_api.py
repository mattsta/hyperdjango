"""HTTP surface of chat channels (plan row C13).

    GET    /api/services/{id}/chat-channels     → The service's channels
    POST   /api/services/{id}/chat-channels     → Register one (201)
    PUT    /api/chat-channels/{id}              → Change its URL, moves, on/off
    DELETE /api/chat-channels/{id}              → Remove it (its recorded posts stay)
    GET    /api/incidents/{id}/chat-posts       → An incident's posts, their answers and attempts

    GET    /chat/{org}/incidents/{id}/{action}  → What the message's button will do
    POST   /chat/{org}/incidents/{id}/{action}  → Do it, as the person signed in

A channel's verbs are an owner's or an admin's (a key needs
``pager.chat.write``, or ``.read`` to list) and reach only the acting
organization's services, channels and incidents (another's is the 404 a
missing one is). Registering and changing a channel need the plan's
``automation`` (``entitlements``; the 403 names the plan) — reading and
removing do not. A channel's URL is its credential: it is never answered —
its host is.

A message's button (``ack``, ``resolve``) opens a page that needs a session:
a person not signed in is sent to sign in and back; signed in, an active
member of the organization confirms, and the incident moves as them
(``Actor(user, session)``). Anyone else meets the 404 an unknown incident
is. The link carries no credential: a channel is shared.
"""

from urllib.parse import quote

from hyperdjango.app import HyperApp
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import Organization, org_context
from hyperdjango.orgs.roster import active_members
from hyperdjango.outcalls import URL_MAX, OutboundCall
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager import chat
from services.hyperpager.calls_json import outcall_json
from services.hyperpager.chat import ACTIONS, CHAT_TYPES, ChatNotFound
from services.hyperpager.entitlements import AUTOMATION
from services.hyperpager.incidents import (
    IncidentNotFound,
    IncidentRefused,
    acknowledge,
    resolve,
)
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.chat import CHAT_NAME_MAX, ChatChannel, ChatKind
from services.hyperpager.models.incidents import Incident

SCOPE_CHAT_READ = "pager.chat.read"
SCOPE_CHAT_WRITE = "pager.chat.write"
ADMIN_ROLES = ("owner", "admin")
LOGIN_PATH = "/login"
ORG_SLUG_MAX = 100

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_CHANNEL_ID_MAX = row_id_ceiling(ChatChannel)
_INCIDENT_ID_MAX = row_id_ceiling(Incident)
_DONE = frozendict({"ack": "acknowledged", "resolve": "resolved"})


class ChannelIn(BaseModel):
    name: str = VField(min_length=1, max_length=CHAT_NAME_MAX)
    kind: ChatKind
    url: str = VField(min_length=1, max_length=URL_MAX)
    event_types: list[str] = VField(min_length=1, max_length=len(CHAT_TYPES))


class ChannelChange(BaseModel):
    url: str | None = VField(default=None, min_length=1, max_length=URL_MAX)
    event_types: list[str] | None = VField(
        default=None, min_length=1, max_length=len(CHAT_TYPES)
    )
    enabled: bool | None = None


def channel_json(channel: ChatChannel) -> JSONObject:
    """A channel as answered: its host, never its URL."""
    return {
        "id": channel.id,
        "service_id": channel.service_id,
        "name": channel.name,
        "kind": channel.kind.value,
        "host": channel.host,
        "event_types": list(channel.event_types),
        "enabled": channel.enabled,
    }


async def post_json(call: OutboundCall) -> JSONObject:
    return {**await outcall_json(call, get_db()), "channel_id": call.source_id}


def _bounded(found: int, ceiling: int, what: str) -> int:
    if not 1 <= found <= ceiling:
        raise ChatNotFound(f"no {what} {found}")
    return found


def install_chat_routes(app: HyperApp) -> None:
    """Register the chat-channel routes and the buttons' page on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_CHAT_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_CHAT_WRITE))
    # Registering or changing a channel is the plan's `automation`; reading
    # and removing are not, nor is a button (a member moving an incident).
    automating = (*writers, Require.entitlement(AUTOMATION))

    @app.get("/api/services/{service_id:int}/chat-channels")
    @guard(*readers)
    async def api_channels(request, service_id: int):
        _bounded(service_id, _SERVICE_ID_MAX, "service")
        if (
            not await PagerService.objects.using(get_db())
            .filter(id=service_id)
            .exists()
        ):
            raise ChatNotFound(f"no service {service_id}")
        found = await chat.channels_for(service_id, get_db())
        return Response.json(
            {
                "event_types": sorted(CHAT_TYPES),
                "results": [channel_json(c) for c in found],
            }
        )

    @app.post("/api/services/{service_id:int}/chat-channels")
    @guard(*automating)
    async def api_channel_create(request, service_id: int, body: ChannelIn):
        """Register a channel; 400 for a URL the deployment will not post
        to or a move that is not an incident's."""
        created = await chat.create_channel(
            _bounded(service_id, _SERVICE_ID_MAX, "service"),
            name=body.name,
            kind=body.kind,
            url=body.url,
            event_types=body.event_types,
            db=get_db(),
        )
        return Response.json(channel_json(created), status=201)

    @app.put("/api/chat-channels/{channel_id:int}")
    @guard(*automating)
    async def api_channel_change(request, channel_id: int, body: ChannelChange):
        changed = await chat.update_channel(
            _bounded(channel_id, _CHANNEL_ID_MAX, "chat channel"),
            url=body.url,
            event_types=body.event_types,
            enabled=body.enabled,
            db=get_db(),
        )
        return Response.json(channel_json(changed))

    @app.delete("/api/chat-channels/{channel_id:int}")
    @guard(*writers)
    async def api_channel_delete(request, channel_id: int):
        await chat.delete_channel(
            _bounded(channel_id, _CHANNEL_ID_MAX, "chat channel"), get_db()
        )
        return Response.json({"id": channel_id, "deleted": True})

    @app.get("/api/incidents/{incident_id:int}/chat-posts")
    @guard(*readers)
    async def api_chat_posts(request, incident_id: int):
        if not 1 <= incident_id <= _INCIDENT_ID_MAX:
            raise IncidentNotFound(f"no incident {incident_id}")
        found = await Incident.objects.using(get_db()).filter(id=incident_id).first()
        if found is None:
            raise IncidentNotFound(f"no incident {incident_id}")
        calls = await chat.calls_of(found.id, get_db())
        return Response.json({"results": [await post_json(c) for c in calls]})

    _install_buttons(app)


def _install_buttons(app: HyperApp) -> None:
    def page(request, status: int, heading: str, message: str, confirm: str = ""):
        return app.render(
            "link.html",
            {"heading": heading, "message": message, "confirm": confirm},
            status,
            request=request,
        )

    def nothing(request):
        return page(request, 404, "This button does nothing", "no such incident")

    async def member_org(request, org_slug: str) -> int | None:
        """The organization the button names, when the person signed in is
        an active member of it."""
        if len(org_slug) > ORG_SLUG_MAX:
            return None
        org = await Organization.objects.using(get_db()).filter(slug=org_slug).first()
        if org is None or not await active_members(get_db(), org.id, [request.user.id]):
            return None
        return org.id

    def signed_in(request) -> bool:
        return request.user is not None and request.user.is_authenticated

    def to_login(request):
        return Response.redirect(
            f"{LOGIN_PATH}?next={quote(request.path, safe='/')}", status=303
        )

    @app.get("/chat/{org_slug}/incidents/{incident_id:int}/{action}")
    async def chat_button(request, org_slug: str, incident_id: int, action: str):
        """What the button will do — nothing moves until it is confirmed."""
        if not signed_in(request):
            return to_login(request)
        org_id = await member_org(request, org_slug)
        if (
            action not in ACTIONS
            or org_id is None
            or not 1 <= incident_id <= _INCIDENT_ID_MAX
        ):
            return nothing(request)
        with org_context(org_id):
            incident = (
                await Incident.objects.using(get_db()).filter(id=incident_id).first()
            )
        if incident is None:
            return nothing(request)
        verb = ACTIONS[action]
        return page(
            request,
            200,
            f"{verb} incident #{incident.id}",
            incident.title,
            confirm=verb,
        )

    @app.post("/chat/{org_slug}/incidents/{incident_id:int}/{action}")
    async def chat_button_act(request, org_slug: str, incident_id: int, action: str):
        """Do what the button says, as the person signed in."""
        if not signed_in(request):
            return to_login(request)
        org_id = await member_org(request, org_slug)
        if (
            action not in ACTIONS
            or org_id is None
            or not 1 <= incident_id <= _INCIDENT_ID_MAX
        ):
            return nothing(request)
        by = Actor(request.user.id, ActorVia.SESSION)
        try:
            with org_context(org_id):
                if action == "ack":
                    moved = await acknowledge(incident_id, by=by, db=get_db())
                else:
                    moved = await resolve(incident_id, by=by, db=get_db())
        except IncidentNotFound:
            return nothing(request)
        except IncidentRefused as exc:
            return page(request, 409, "This button does nothing now", str(exc))
        return page(request, 200, f"Incident #{moved.id} {_DONE[action]}", moved.title)


__all__ = [
    "SCOPE_CHAT_READ",
    "SCOPE_CHAT_WRITE",
    "channel_json",
    "install_chat_routes",
    "post_json",
]
