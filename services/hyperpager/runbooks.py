"""Runbook actions: a service's incidents call a URL on their moves (row C4).

An operator registers, per service, a :class:`RunbookAction` — a URL to call
when an incident of the service triggers, is acknowledged or is resolved
(:data:`RUNBOOK_TYPES`). Every such transition on the bus is, for each
enabled action that names its type, one platform outbound call
(``hyperdjango.outcalls``, kind :data:`KIND`):

* placed in the transition's transaction, keyed by (action, transition id):
  a re-published move is not a second call;
* its body the webhook envelope (``{"id", "type", "created_at", "data"}``,
  ``data`` the bus envelope with its origin chain), so a receiver checks it
  with the platform's ``WebhookVerifier`` and the action's secret: every
  attempt is signed when it is sent (``Hyper-Signature`` over that
  attempt's timestamp) and names the transition (``Hyper-Webhook-Id``);
* sent at least once, retried on 5xx, 408, 429 and transport failures, its
  answer and every attempt recorded (``GET /api/incidents/{id}/runbook-calls``);
* the targets are https and public unless the deployment's own pair of
  development settings opens them (``PAGER_RUNBOOK_ALLOW_HTTP``,
  ``PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS``) — checked when an action is
  saved, and again at every send;
* an action that ``may_resolve`` resolves the incident (cause
  ``remediated``) when its answer is a JSON object with ``"remediated":
  true`` — unless the incident resolves by a person only, or is resolved
  already: the answer is recorded either way.

An automation the call starts that sends an event back states the origin
chain (row C18) like any other.
"""

import sys
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.audit import Actor, ActorVia, EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.native import fast_json_loads, json_dumps_bind, token_urlsafe
from hyperdjango.orgs import require_org_id
from hyperdjango.outcalls import (
    CallKind,
    OutboundCall,
    calls_for,
    check_target,
    install_outcalls,
    place_call,
    register_call_kind,
)
from hyperdjango.webhooks import (
    ATTEMPT_HEADER,
    EVENT_ID_HEADER,
    EVENT_TYPE_HEADER,
    SIGNATURE_HEADER,
    TargetPolicy,
    signature_header,
)
from hyperdjango.write_authority import authority_objects
from services.hyperpager import incidents
from services.hyperpager.bus import Sink, Subject, Transition, register_sink
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.decide import service_view
from services.hyperpager.hooks import payload
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.runbooks import RUNBOOK_NAME_MAX, RunbookAction

ALLOW_HTTP = "PAGER_RUNBOOK_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS"

register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: a runbook action may call a plain-http URL",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses a runbook "
        "action may call (a script on loopback)",
    )
)

RUNBOOK_TYPES: frozenset[str] = frozenset(
    {
        "pager.incident.triggered",
        "pager.incident.acknowledged",
        "pager.incident.resolved",
    }
)
"""The incident moves an action can be called on."""

ACTIONS_PER_SERVICE_MAX = 16
SECRET_PREFIX = "rbsec_"
RESPONSE_BYTES = 8192
"""How much of an action's answer is kept (and read, for ``remediated``)."""

_writes = authority_objects(RunbookAction, sys.modules[__name__])


def target_policy() -> TargetPolicy:
    """The URLs a runbook action may call: public https, and the networks
    the deployment's development settings let through."""
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


class RunbookRefused(ValueError):
    """An action that cannot be saved as stated (400)."""


class RunbookNotFound(LookupError):
    """No such action in the acting organization (404)."""


register_exception_status(RunbookRefused, 400, safe_detail=True)
register_exception_status(RunbookNotFound, 404, safe_detail=True)


@dataclass(frozen=True, slots=True)
class CreatedAction:
    """A new action and its secret — the one time the secret is shown."""

    action: RunbookAction
    secret: str


# ── The configuration ────────────────────────────────────────────────────────


def _checked_types(event_types: list[str]) -> list[str]:
    chosen = sorted(set(event_types))
    unknown = [t for t in chosen if t not in RUNBOOK_TYPES]
    if not chosen or unknown:
        raise RunbookRefused(
            "an action is called on one or more of "
            + ", ".join(sorted(RUNBOOK_TYPES))
            + (f" (not {', '.join(unknown)})" if unknown else "")
        )
    return chosen


async def _checked_url(url: str) -> str:
    # The platform's target check: refused with a generic 400 detail (it must
    # not describe what an internal name resolved to).
    await check_target(KIND.name, url)
    return url


def _new_secret() -> str:
    return SECRET_PREFIX + token_urlsafe(32)


async def create_action(
    service_id: int,
    *,
    name: str,
    url: str,
    event_types: list[str],
    may_resolve: bool = False,
    db: Database,
) -> CreatedAction:
    """Register an action on one of the organization's services."""
    org_id = require_org_id()
    if not 1 <= len(name) <= RUNBOOK_NAME_MAX:
        raise RunbookRefused(f"a name is 1 to {RUNBOOK_NAME_MAX} characters")
    types = _checked_types(event_types)
    await _checked_url(url)
    async with db.transaction():
        service = await PagerService.objects.using(db).filter(id=service_id).first()
        if service is None:
            raise RunbookNotFound(f"no service {service_id}")
        count = (
            await RunbookAction.objects.using(db).filter(service_id=service_id).count()
        )
        if count >= ACTIONS_PER_SERVICE_MAX:
            raise RunbookRefused(
                f"a service has at most {ACTIONS_PER_SERVICE_MAX} runbook actions"
            )
        if (
            await RunbookAction.objects.using(db)
            .filter(service_id=service_id, name=name)
            .exists()
        ):
            raise RunbookRefused(f"the service has an action named {name!r}")
        secret = _new_secret()
        action = RunbookAction(
            service_id=service_id,
            name=name,
            url=url,
            event_types=types,
            may_resolve=may_resolve,
            secret=secret,
        )
        await action.save(db=db)
        await CONFIG_WATCH.raise_in(db, org_id)
    return CreatedAction(action, secret)


async def get_action(action_id: int, db: Database) -> RunbookAction:
    found = await RunbookAction.objects.using(db).filter(id=action_id).first()
    if found is None:
        raise RunbookNotFound(f"no runbook action {action_id}")
    return found


async def update_action(
    action_id: int,
    *,
    url: str | None = None,
    event_types: list[str] | None = None,
    enabled: bool | None = None,
    may_resolve: bool | None = None,
    db: Database,
) -> RunbookAction:
    """Change what an action calls, on which moves, whether it is on and
    whether it may resolve."""
    org_id = require_org_id()
    changes: dict[str, str | bool | list[str]] = {}
    if url is not None:
        changes["url"] = await _checked_url(url)
    if event_types is not None:
        changes["event_types"] = _checked_types(event_types)
    if enabled is not None:
        changes["enabled"] = enabled
    if may_resolve is not None:
        changes["may_resolve"] = may_resolve
    async with db.transaction():
        await get_action(action_id, db)
        if changes:
            await _writes.using(db).filter(id=action_id).update(**changes)
            await CONFIG_WATCH.raise_in(db, org_id)
    return await get_action(action_id, db)


async def rotate_secret(action_id: int, db: Database) -> str:
    """A new secret for the action; calls signed from now on use it."""
    await get_action(action_id, db)
    secret = _new_secret()
    await _writes.using(db).filter(id=action_id).update(secret=secret)
    return secret


async def delete_action(action_id: int, db: Database) -> None:
    """Remove an action (its recorded calls stay, as their incident's)."""
    org_id = require_org_id()
    async with db.transaction():
        await get_action(action_id, db)
        await _writes.using(db).filter(id=action_id).delete()
        await CONFIG_WATCH.raise_in(db, org_id)


async def actions_for(service_id: int, db: Database) -> list[RunbookAction]:
    return (
        await RunbookAction.objects.using(db)
        .filter(service_id=service_id)
        .order_by("name")
        .all()
    )


async def calls_of(incident_id: int, db: Database) -> list[OutboundCall]:
    """The runbook calls of one of the organization's incidents (the caller
    has checked the incident is the organization's), newest first."""
    return await calls_for(EntityRef("incident", incident_id), kind=KIND.name, db=db)


# ── The calls ────────────────────────────────────────────────────────────────


def body_of(transition: Transition, at: datetime) -> bytes:
    """The webhook envelope of a transition — what an action is sent."""
    return json_dumps_bind(
        {
            "id": transition.event_id,
            "type": transition.event_type,
            "created_at": at.isoformat(),
            "data": payload(transition),
        }
    )


async def _deliver(transition: Transition, db: Database) -> None:
    view = await service_view(transition.service_id, db)
    if view is None:
        return
    wanted = [a for a in view.runbooks if transition.event_type in a.event_types]
    if not wanted:
        return
    body = body_of(transition, utc_now())
    for action in wanted:
        await place_call(
            KIND.name,
            EntityRef("incident", transition.subject_id),
            action.url,
            idempotency_key=f"{KIND.name}.{action.id}.{transition.event_id}",
            headers=[
                ("Content-Type", "application/json"),
                ("User-Agent", "hyperpager-runbook/1"),
                (EVENT_ID_HEADER, transition.event_id),
                (EVENT_TYPE_HEADER, transition.event_type),
            ],
            body=body,
            source_id=action.id,
            db=db,
        )


class RunbookGone(LookupError):
    """The action a call was placed from was deleted before it was sent."""


async def _sign(call: OutboundCall, n: int, db: Database) -> list[tuple[str, str]]:
    """Each attempt's signature, over its own timestamp."""
    if call.source_id is None:
        raise RunbookGone(f"call {call.id} names no runbook action")
    action = await RunbookAction.objects.using(db).filter(id=call.source_id).first()
    if action is None:
        raise RunbookGone(f"runbook action {call.source_id} was deleted")
    stamp = int(utc_now().timestamp())
    return [
        (SIGNATURE_HEADER, signature_header((action.secret,), stamp, call.body)),
        (ATTEMPT_HEADER, str(n)),
    ]


def remediated_in(answer: bytes) -> bool:
    """Whether an action's answer reports the incident remediated: a JSON
    object whose ``remediated`` is ``true`` (anything else is not)."""
    try:
        parsed = fast_json_loads(answer)
    except ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get("remediated") is True


REMEDIATION_ACTOR = Actor(None, ActorVia.SERVICE)


async def _settled(call: OutboundCall, db: Database) -> None:
    if call.response_status is None or not 200 <= call.response_status <= 299:
        return
    if call.source_id is None or not remediated_in(call.response_body):
        return
    action = await RunbookAction.objects.using(db).filter(id=call.source_id).first()
    if action is None or not action.may_resolve:
        return
    await incidents.remediated(call.owner_id, by=REMEDIATION_ACTOR, db=db)


KIND = register_call_kind(
    CallKind(
        "pager.runbook",
        "A runbook action called on an incident's move",
        target_policy,
        response_bytes=RESPONSE_BYTES,
        timeout_seconds=10.0,
        headers_for=_sign,
        on_settled=_settled,
    )
)


def install(queue: JobQueue) -> None:
    """Send runbook calls on ``queue``, from every incident transition."""
    install_outcalls(queue)
    register_sink(Sink("runbooks", _deliver, subjects=frozenset({Subject.INCIDENT})))


pin_class(CreatedAction)

__all__ = [
    "ALLOWED_PRIVATE_NETWORKS",
    "ALLOW_HTTP",
    "KIND",
    "RUNBOOK_TYPES",
    "CreatedAction",
    "RunbookNotFound",
    "RunbookRefused",
    "actions_for",
    "body_of",
    "calls_of",
    "create_action",
    "delete_action",
    "get_action",
    "install",
    "remediated_in",
    "rotate_secret",
    "update_action",
]
