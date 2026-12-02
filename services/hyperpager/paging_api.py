"""HTTP surface of how a person is paged (plan row B7): their own settings.

    GET  /api/me/contacts                     → My contact methods
    POST /api/me/contacts                     → Add one (201; unverified)
    POST /api/me/contacts/{id}/verify         → Send it a code (202)
    POST /api/me/contacts/{id}/confirm        → Type the code back (200 verified, 400 not)
    GET  /api/me/page-rules                   → My rules, by urgency
    PUT  /api/me/page-rules                   → Replace them
    GET  /api/me/quiet-hours                  → My quiet hours
    PUT  /api/me/quiet-hours                  → Replace them (no spans: none)

Everything here is the caller's own: a contact method of another account is
the 404 a missing one is. Rules and quiet hours are per organization (the one
the request acts in); contact methods are the account's.
"""

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.exceptions import register_exception_status
from hyperdjango.guard import Require, guard
from hyperdjango.messaging import (
    ADDRESS_MAX,
    CHANNEL_MAX,
    LABEL_MAX,
    ContactMethod,
    add_contact,
    confirm_verification,
    start_verification,
)
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.windows import MINUTES_PER_WEEK
from services.hyperpager.models.incidents import Urgency
from services.hyperpager.models.paging import (
    MAX_QUIET_SPANS,
    MAX_RULES_PER_URGENCY,
    RULE_DELAY_MAX_MINUTES,
)
from services.hyperpager.models.schedules import ZONE_KEY_MAX
from services.hyperpager.paging import (
    RuleSpec,
    quiet_hours_of,
    rules_for,
    set_quiet_hours,
    set_rules,
)

_CONTACT_ID_MAX = row_id_ceiling(ContactMethod)


class ContactIn(BaseModel):
    channel: str = VField(min_length=1, max_length=CHANNEL_MAX)
    address: str = VField(min_length=1, max_length=ADDRESS_MAX)
    label: str = VField(default="", max_length=LABEL_MAX)


class CodeIn(BaseModel):
    code: str = VField(min_length=1, max_length=16)


class RuleIn(BaseModel):
    contact_method_id: int = VField(ge=1, le=_CONTACT_ID_MAX)
    delay_minutes: int = VField(default=0, ge=0, le=RULE_DELAY_MAX_MINUTES)


class RulesIn(BaseModel):
    """Each urgency's rules; an urgency left out keeps its rules."""

    high: list[RuleIn] | None = VField(default=None, max_length=MAX_RULES_PER_URGENCY)
    low: list[RuleIn] | None = VField(default=None, max_length=MAX_RULES_PER_URGENCY)


class SpanIn(BaseModel):
    start_minute: int = VField(ge=0, le=MINUTES_PER_WEEK - 1)
    end_minute: int = VField(ge=0, le=MINUTES_PER_WEEK - 1)


class QuietIn(BaseModel):
    zone: str = VField(min_length=1, max_length=ZONE_KEY_MAX)
    spans: list[SpanIn] = VField(default_factory=list, max_length=MAX_QUIET_SPANS)


class ContactNotFound(LookupError):
    """No contact method of the caller's with that id (404)."""


register_exception_status(ContactNotFound, 404, safe_detail=True)


def contact_json(contact: ContactMethod) -> JSONObject:
    return {
        "id": contact.id,
        "channel": contact.channel,
        "address": contact.address,
        "label": contact.label,
        "verified": contact.verified,
        "verified_at": None
        if contact.verified_at is None
        else format_datetime(contact.verified_at),
    }


async def _mine(user_id: int, contact_id: int) -> ContactMethod:
    if not 1 <= contact_id <= _CONTACT_ID_MAX:
        raise ContactNotFound(f"no contact method {contact_id}")
    found = (
        await ContactMethod.objects.using(get_db())
        .filter(id=contact_id, user_id=user_id)
        .first()
    )
    if found is None:
        raise ContactNotFound(f"no contact method {contact_id}")
    return found


async def _rules_json(user_id: int) -> JSONObject:
    db = get_db()
    body: JSONObject = {}
    for urgency in Urgency:
        rules = await rules_for(user_id, urgency, db)
        body[urgency.value] = [
            {"contact_method_id": r.contact_method_id, "delay_minutes": r.delay_minutes}
            for r in rules
        ]
    return body


def install_paging_routes(app: HyperApp) -> None:
    """Register the caller's own paging settings on ``app``."""
    # The person's own settings: a signed-in person only. A key acts inside
    # one organization for its scopes; none of them is "rewrite how its
    # creator is paged", and an organization-held key has no person at all.
    member = (Require.org_member(), Require.session())

    @app.get("/api/me/contacts")
    @guard(*member)
    async def my_contacts(request):
        rows = (
            await ContactMethod.objects.using(get_db())
            .filter(user_id=request.user.id)
            .order_by("id")
            .all()
        )
        return Response.json({"results": [contact_json(c) for c in rows]})

    @app.post("/api/me/contacts")
    @guard(*member)
    async def add_my_contact(request, body: ContactIn):
        contact = await add_contact(
            request.user.id, body.channel, body.address, label=body.label, db=get_db()
        )
        return Response.json(contact_json(contact), status=201)

    @app.post("/api/me/contacts/{contact_id:int}/verify")
    @guard(*member)
    async def verify_my_contact(request, contact_id: int):
        contact = await _mine(request.user.id, contact_id)
        await start_verification(contact.id, db=get_db())
        return Response.json({"id": contact.id, "sent": True}, status=202)

    @app.post("/api/me/contacts/{contact_id:int}/confirm")
    @guard(*member)
    async def confirm_my_contact(request, contact_id: int, body: CodeIn):
        contact = await _mine(request.user.id, contact_id)
        if not await confirm_verification(contact.id, body.code, db=get_db()):
            return Response.error(
                400, "that code is not this contact method's live code"
            )
        verified = (
            await ContactMethod.objects.using(get_db()).filter(id=contact.id).first()
        )
        assert verified is not None
        return Response.json(contact_json(verified))

    @app.get("/api/me/page-rules")
    @guard(*member)
    async def my_rules(request):
        return Response.json(await _rules_json(request.user.id))

    @app.put("/api/me/page-rules")
    @guard(*member)
    async def put_my_rules(request, body: RulesIn):
        for urgency, given in ((Urgency.HIGH, body.high), (Urgency.LOW, body.low)):
            if given is None:
                continue
            await set_rules(
                request.user.id,
                urgency,
                tuple(RuleSpec(r.contact_method_id, r.delay_minutes) for r in given),
                db=get_db(),
            )
        return Response.json(await _rules_json(request.user.id))

    @app.get("/api/me/quiet-hours")
    @guard(*member)
    async def my_quiet_hours(request):
        found = await quiet_hours_of(request.user.id, get_db())
        body: JSONValue = (
            {"zone": None, "spans": []}
            if found is None
            else {
                "zone": found[0],
                "spans": [{"start_minute": a, "end_minute": b} for a, b in found[1]],
            }
        )
        return Response.json(body)

    @app.put("/api/me/quiet-hours")
    @guard(*member)
    async def put_my_quiet_hours(request, body: QuietIn):
        await set_quiet_hours(
            request.user.id,
            body.zone,
            tuple((s.start_minute, s.end_minute) for s in body.spans),
            db=get_db(),
        )
        return await my_quiet_hours(request)


__all__ = ["install_paging_routes"]
