"""Heartbeat monitors: a job that stops checking in is an incident (row C10).

A cron job, a backup, a queue consumer: what matters is that it RUNS, and
its failure is silence — no monitor sees a job that never started. A
:class:`Heartbeat` names one such job on a service: it is expected to ping
(``POST /v2/heartbeats/{name}/ping`` with the service's integration key) at
least every ``interval_seconds``, ``grace_seconds`` allowed on top.

* the heartbeat has ONE queued miss deadline (platform
  ``hyperdjango.deadlines``, kind :data:`MISS_KIND`, ``seq`` its
  ``generation``) due an interval and a grace after its last ping — after
  its creation, before the first: a job that never starts is missed too;
* every reschedule — a ping, an unpause, an interval change — happens under
  the heartbeat's lock: the queued deadline is cancelled and the next one
  scheduled with the generation raised, in one transaction;
* the deadline firing is the miss: under the same lock, unless a reschedule
  superseded it (its ``seq`` is not the heartbeat's generation) or the
  heartbeat is paused, the heartbeat is ``down`` and its alert
  ``heartbeat.<id>`` is triggered through the intake like any event —
  routed, decided, escalated, published (an event of the service itself,
  no integration key);
* the next ping recovers it: ``up``, and the same intake resolves the alert
  (the incident resolves by its service's rule);
* a paused heartbeat has no deadline and misses nothing until it pings or
  is unpaused.

Times are the platform clock (``at=`` in-process, D21), so a test drives a
miss with ``deadlines.run_due(at=…)`` and never sleeps.
"""

import sys
from datetime import datetime, timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    cancel,
    register_deadline_kind,
    reschedule,
    schedule,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.locks import locked_key
from hyperdjango.orgs import require_org_id
from hyperdjango.write_authority import authority_objects
from services.hyperpager.events import EventPayload, record_event
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import (
    Alert,
    AlertState,
    EventAction,
    Severity,
)
from services.hyperpager.models.heartbeats import (
    GRACE_MAX_SECONDS,
    HEARTBEAT_NAME_MAX,
    INTERVAL_MAX_SECONDS,
    INTERVAL_MIN_SECONDS,
    Heartbeat,
    HeartbeatState,
)

MISS_KIND = "pager.heartbeat_miss"
SUBJECT = "heartbeat"
HEARTBEATS_PER_SERVICE_MAX = 64

_THIS = sys.modules[__name__]
_writes = authority_objects(Heartbeat, _THIS)


class HeartbeatRefused(ValueError):
    """A heartbeat that cannot be saved as stated (400)."""


class HeartbeatNotFound(LookupError):
    """No such heartbeat in the acting organization (404)."""


register_exception_status(HeartbeatRefused, 400, safe_detail=True)
register_exception_status(HeartbeatNotFound, 404, safe_detail=True)


def dedup_key_of(heartbeat: Heartbeat) -> str:
    """The alert a heartbeat's misses trigger and its pings resolve."""
    return f"heartbeat.{heartbeat.id}"


def _subject(heartbeat_id: int) -> EntityRef:
    return EntityRef(SUBJECT, heartbeat_id)


def _checked(interval_seconds: int, grace_seconds: int) -> None:
    if not INTERVAL_MIN_SECONDS <= interval_seconds <= INTERVAL_MAX_SECONDS:
        raise HeartbeatRefused(
            f"an interval is {INTERVAL_MIN_SECONDS} to {INTERVAL_MAX_SECONDS} seconds"
        )
    if not 0 <= grace_seconds <= GRACE_MAX_SECONDS:
        raise HeartbeatRefused(f"a grace is 0 to {GRACE_MAX_SECONDS} seconds")


def _due(heartbeat: Heartbeat, since: datetime) -> datetime:
    return since + timedelta(
        seconds=heartbeat.interval_seconds + heartbeat.grace_seconds
    )


async def _reschedule(
    heartbeat: Heartbeat, since: datetime, db: Database
) -> tuple[int, datetime]:
    """Move the pending miss to the next one, due from ``since`` (in place —
    a ping leaves no cancelled row); the new generation and its instant. The
    heartbeat's lock is held."""
    generation = heartbeat.generation + 1
    due = _due(heartbeat, since)
    await reschedule(MISS_KIND, _subject(heartbeat.id), due, seq=generation, db=db)
    return generation, due


async def _locked(heartbeat_id: int, db: Database) -> Heartbeat:
    await locked_key(db, Heartbeat._meta.table, heartbeat_id)
    found = await Heartbeat.objects.using(db).filter(id=heartbeat_id).first()
    if found is None:
        raise HeartbeatNotFound(f"no heartbeat {heartbeat_id}")
    return found


async def get(heartbeat_id: int, db: Database) -> Heartbeat:
    found = await Heartbeat.objects.using(db).filter(id=heartbeat_id).first()
    if found is None:
        raise HeartbeatNotFound(f"no heartbeat {heartbeat_id}")
    return found


async def create(
    service_id: int,
    *,
    name: str,
    interval_seconds: int,
    grace_seconds: int = 0,
    severity: Severity = Severity.CRITICAL,
    at: datetime | None = None,
    db: Database,
) -> Heartbeat:
    """A heartbeat on one of the organization's services, due an interval
    and a grace from now."""
    require_org_id()
    if not 1 <= len(name) <= HEARTBEAT_NAME_MAX:
        raise HeartbeatRefused(f"a name is 1 to {HEARTBEAT_NAME_MAX} characters")
    _checked(interval_seconds, grace_seconds)
    now = at if at is not None else utc_now()
    async with db.transaction():
        service = await PagerService.objects.using(db).filter(id=service_id).first()
        if service is None:
            raise HeartbeatNotFound(f"no service {service_id}")
        await locked_key(db, Heartbeat._meta.table, "service", service_id)
        mine = Heartbeat.objects.using(db).filter(service_id=service_id)
        if await mine.count() >= HEARTBEATS_PER_SERVICE_MAX:
            raise HeartbeatRefused(
                f"a service has at most {HEARTBEATS_PER_SERVICE_MAX} heartbeats"
            )
        if await mine.filter(name=name).exists():
            raise HeartbeatRefused(f"the service has a heartbeat named {name!r}")
        heartbeat = Heartbeat(
            service_id=service_id,
            name=name,
            interval_seconds=interval_seconds,
            grace_seconds=grace_seconds,
            severity=severity,
            generation=1,
        )
        heartbeat.expected_by = _due(heartbeat, now)
        await heartbeat.save(db=db)
        await schedule(
            MISS_KIND, _subject(heartbeat.id), heartbeat.expected_by, seq=1, db=db
        )
    return heartbeat


async def update(
    heartbeat_id: int,
    *,
    interval_seconds: int | None = None,
    grace_seconds: int | None = None,
    severity: Severity | None = None,
    paused: bool | None = None,
    at: datetime | None = None,
    db: Database,
) -> Heartbeat:
    """Change a heartbeat's interval, grace or severity, or pause or unpause
    it; a new interval or an unpause is due from now."""
    require_org_id()
    now = at if at is not None else utc_now()
    async with db.transaction():
        heartbeat = await _locked(heartbeat_id, db)
        interval = (
            heartbeat.interval_seconds if interval_seconds is None else interval_seconds
        )
        grace = heartbeat.grace_seconds if grace_seconds is None else grace_seconds
        _checked(interval, grace)
        changes: dict[str, int | datetime | Severity | HeartbeatState | None] = {
            "interval_seconds": interval,
            "grace_seconds": grace,
        }
        if severity is not None:
            changes["severity"] = severity
        heartbeat.interval_seconds, heartbeat.grace_seconds = interval, grace
        if paused is True:
            await cancel(MISS_KIND, _subject(heartbeat.id), db=db)
            changes |= {"state": HeartbeatState.PAUSED, "expected_by": None}
        elif paused is False or (
            heartbeat.state is not HeartbeatState.PAUSED
            and (interval_seconds is not None or grace_seconds is not None)
        ):
            generation, due = await _reschedule(heartbeat, now, db)
            changes |= {"generation": generation, "expected_by": due}
            if heartbeat.state is HeartbeatState.PAUSED:
                # Unpaused: down again while its alert is open (it was paused
                # down, row C25) — the next ping resolves it.
                changes["state"] = (
                    HeartbeatState.DOWN
                    if await _alert_open(heartbeat, db)
                    else HeartbeatState.UP
                    if heartbeat.pings
                    else HeartbeatState.NEW
                )
        await _writes.using(db).filter(id=heartbeat.id).update(**changes)
    return await get(heartbeat_id, db)


async def delete(heartbeat_id: int, db: Database) -> None:
    """Remove a heartbeat and its queued deadline (its alert stays, its
    source's)."""
    require_org_id()
    async with db.transaction():
        await _locked(heartbeat_id, db)
        await cancel(MISS_KIND, _subject(heartbeat_id), db=db)
        await _writes.using(db).filter(id=heartbeat_id).delete()


async def heartbeats_of(service_id: int, db: Database) -> list[Heartbeat]:
    return (
        await Heartbeat.objects.using(db)
        .filter(service_id=service_id)
        .order_by("name")
        .all()
    )


async def ping(
    service_id: int, name: str, *, at: datetime | None = None, db: Database
) -> Heartbeat:
    """The job named ``name`` on the service checked in: its next miss is an
    interval and a grace from now, and a heartbeat that was down is up —
    its alert resolved."""
    require_org_id()
    found = (
        await Heartbeat.objects.using(db)
        .filter(service_id=service_id, name=name)
        .first()
    )
    if found is None:
        raise HeartbeatNotFound(f"the service has no heartbeat {name!r}")
    now = at if at is not None else utc_now()
    async with db.transaction():
        heartbeat = await _locked(found.id, db)
        was = heartbeat.state
        generation, due = await _reschedule(heartbeat, now, db)
        await (
            _writes.using(db)
            .filter(id=heartbeat.id)
            .update(
                state=HeartbeatState.UP,
                pings=heartbeat.pings + 1,
                generation=generation,
                last_ping_at=now,
                expected_by=due,
            )
        )
        # Down, or paused down (row C25): the alert a miss triggered is open,
        # and a ping is the recovery that resolves it. An up heartbeat's ping
        # asks nothing.
        if was is not HeartbeatState.UP and await _alert_open(heartbeat, db):
            await record_event(
                None,
                EventAction.RESOLVE,
                dedup_key=dedup_key_of(heartbeat),
                payload=None,
                at=now,
                service_id=heartbeat.service_id,
                db=db,
            )
    return await get(found.id, db)


async def _alert_open(heartbeat: Heartbeat, db: Database) -> bool:
    """Whether the alert a miss of ``heartbeat`` triggered is still open."""
    return (
        await Alert.objects.using(db)
        .filter(
            service_id=heartbeat.service_id,
            dedup_key=dedup_key_of(heartbeat),
            state__in=[AlertState.TRIGGERED, AlertState.ACKNOWLEDGED],
        )
        .exists()
    )


def _missed_summary(heartbeat: Heartbeat) -> str:
    window = heartbeat.interval_seconds + heartbeat.grace_seconds
    since = (
        "since it was created"
        if heartbeat.last_ping_at is None
        else f"since {heartbeat.last_ping_at.isoformat()}"
    )
    return f"Heartbeat {heartbeat.name} missed: no ping in {window} s ({since})"


async def _on_miss(due: Due, db: Database) -> None:
    """The deadline fired: the heartbeat is down and its alert triggered,
    unless a reschedule superseded this deadline or it is paused."""
    await locked_key(db, Heartbeat._meta.table, due.subject.id)
    heartbeat = await Heartbeat.objects.using(db).filter(id=due.subject.id).first()
    if (
        heartbeat is None
        or heartbeat.state is HeartbeatState.PAUSED
        or due.seq != heartbeat.generation
    ):
        return
    await (
        _writes.using(db)
        .filter(id=heartbeat.id)
        .update(state=HeartbeatState.DOWN, expected_by=None)
    )
    await record_event(
        None,
        EventAction.TRIGGER,
        dedup_key=dedup_key_of(heartbeat),
        payload=EventPayload(
            summary=_missed_summary(heartbeat),
            source="heartbeat",
            severity=heartbeat.severity,
            component=heartbeat.name,
            event_class="heartbeat",
            custom_details={
                "heartbeat_id": heartbeat.id,
                "interval_seconds": heartbeat.interval_seconds,
                "grace_seconds": heartbeat.grace_seconds,
                "pings": heartbeat.pings,
            },
        ),
        at=due.at,
        service_id=heartbeat.service_id,
        db=db,
    )


register_deadline_kind(DeadlineKind(MISS_KIND, _on_miss))

__all__ = [
    "MISS_KIND",
    "HeartbeatNotFound",
    "HeartbeatRefused",
    "create",
    "dedup_key_of",
    "delete",
    "get",
    "heartbeats_of",
    "ping",
    "update",
]
