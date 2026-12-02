"""Maintenance windows: a span in which a service's events page nobody (row C11).

A planned deploy, a migration, a known outage: its alerts are real but
nobody should be woken for them. A :class:`MaintenanceWindow` is
``[starts_at, ends_at)`` on one service:

* an event of the service received inside it (after the routing rules
  decided which service it is on) is SUPPRESSED — recorded and folded into
  its alert, which keeps the source's truth, but it opens and moves no
  incident — and it names the window that held it
  (``PagerEvent.maintenance_window_id``); an event of a severity in the
  window's ``pass_severities`` pages as ever;
* the rules see ``service.in_maintenance`` at every stage, so an
  organization can do more while a window holds (route, lower the urgency,
  suppress more);
* the window's END re-evaluates what it held: every alert one of its
  events opened that is still open and has no incident is triggered again
  through the intake (kind :data:`END_KIND`, a deadline in the platform
  ledger, ``seq`` the window's generation, schedules one
  :data:`RELEASE_KIND` deadline per held alert, each fired in a transaction
  of its own so the intake takes its locks in their order) — the source is
  still firing after the work was done, so now it pages. An alert that
  resolved during the window opens nothing; an intake the window is holding
  as it ends is waited for, and one after it is not held;
* ending a window early, or extending it, moves its end deadline (raising
  its generation); a window not yet started that is ended is over before it
  began.

Every write raises the organization's configuration generation
(``config_watch``): decisions read a service's windows from the held
service view, never with a query per event.
"""

import sys
from collections.abc import Sequence
from datetime import datetime, timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import (
    DeadlineKind,
    Due,
    cancel,
    register_deadline_kind,
    schedule,
)
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Exists, OuterRef
from hyperdjango.locks import locked_key
from hyperdjango.orgs import require_org_id
from hyperdjango.write_authority import authority_objects
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.events import EventPayload, record_event
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import (
    Alert,
    AlertState,
    EventAction,
    PagerEvent,
    Severity,
)
from services.hyperpager.models.maintenance import REASON_MAX, MaintenanceWindow

END_KIND = "pager.maintenance_end"
RELEASE_KIND = "pager.maintenance_release"
"""One held alert's release, in a transaction of its own (row C23)."""
SUBJECT = "maintenance_window"
WINDOW_MAX = timedelta(days=30)
"""The longest a window may be."""
OPEN_PER_SERVICE_MAX = 32
"""Windows a service may have not yet over (a service view holds 64)."""
RELEASE_BATCH = 500
"""Alerts one end re-evaluates per fire (more: it fires again at once)."""

_THIS = sys.modules[__name__]
_writes = authority_objects(MaintenanceWindow, _THIS)
_SEVERITIES = frozenset(s.value for s in Severity)


class MaintenanceRefused(ValueError):
    """A window that cannot be saved as stated (400)."""


class MaintenanceNotFound(LookupError):
    """No such window in the acting organization (404)."""


register_exception_status(MaintenanceRefused, 400, safe_detail=True)
register_exception_status(MaintenanceNotFound, 404, safe_detail=True)


def _subject(window_id: int) -> EntityRef:
    return EntityRef(SUBJECT, window_id)


def _checked_span(starts_at: datetime, ends_at: datetime, now: datetime) -> None:
    if ends_at <= starts_at:
        raise MaintenanceRefused("a window ends after it starts")
    if ends_at <= now:
        raise MaintenanceRefused("a window ends in the future")
    if ends_at - starts_at > WINDOW_MAX:
        raise MaintenanceRefused(f"a window is at most {WINDOW_MAX.days} days long")


async def _locked(window_id: int, db: Database) -> MaintenanceWindow:
    await locked_key(db, MaintenanceWindow._meta.table, window_id)
    found = await MaintenanceWindow.objects.using(db).filter(id=window_id).first()
    if found is None:
        raise MaintenanceNotFound(f"no maintenance window {window_id}")
    return found


async def get(window_id: int, db: Database) -> MaintenanceWindow:
    found = await MaintenanceWindow.objects.using(db).filter(id=window_id).first()
    if found is None:
        raise MaintenanceNotFound(f"no maintenance window {window_id}")
    return found


async def create(
    service_id: int,
    *,
    ends_at: datetime,
    starts_at: datetime | None = None,
    reason: str = "",
    pass_severities: Sequence[str] = (),
    by: int | None = None,
    at: datetime | None = None,
    db: Database,
) -> MaintenanceWindow:
    """A window on one of the organization's services, from ``starts_at``
    (now when not given) to ``ends_at``."""
    org_id = require_org_id()
    now = at if at is not None else utc_now()
    start = now if starts_at is None else starts_at
    _checked_span(start, ends_at, now)
    if len(reason) > REASON_MAX:
        raise MaintenanceRefused(f"a reason is at most {REASON_MAX} characters")
    passing = sorted(set(pass_severities))
    unknown = [s for s in passing if s not in _SEVERITIES]
    if unknown:
        raise MaintenanceRefused(
            f"pass_severities are of {', '.join(sorted(_SEVERITIES))}, not "
            + ", ".join(unknown)
        )
    async with db.transaction():
        if not await PagerService.objects.using(db).filter(id=service_id).exists():
            raise MaintenanceNotFound(f"no service {service_id}")
        await locked_key(db, MaintenanceWindow._meta.table, "service", service_id)
        open_now = (
            await MaintenanceWindow.objects.using(db)
            .filter(service_id=service_id, ends_at__gt=now)
            .count()
        )
        if open_now >= OPEN_PER_SERVICE_MAX:
            raise MaintenanceRefused(
                f"a service has at most {OPEN_PER_SERVICE_MAX} windows not yet over"
            )
        window = MaintenanceWindow(
            service_id=service_id,
            starts_at=start,
            ends_at=ends_at,
            reason=reason,
            pass_severities=passing,
            created_by=by,
        )
        await window.save(db=db)
        await schedule(END_KIND, _subject(window.id), ends_at, seq=1, db=db)
        await CONFIG_WATCH.raise_in(db, org_id)
    return window


async def _move_end(window: MaintenanceWindow, ends_at: datetime, db: Database) -> None:
    generation = window.generation + 1
    await cancel(END_KIND, _subject(window.id), db=db)
    await schedule(END_KIND, _subject(window.id), ends_at, seq=generation, db=db)
    await (
        _writes.using(db)
        .filter(id=window.id)
        .update(ends_at=ends_at, generation=generation)
    )


async def end(
    window_id: int, *, at: datetime | None = None, db: Database
) -> MaintenanceWindow:
    """End a window now (one not yet started is over before it began); its
    end re-evaluates what it held."""
    org_id = require_org_id()
    now = at if at is not None else utc_now()
    async with db.transaction():
        window = await _locked(window_id, db)
        if window.ends_at > now:
            await _move_end(window, max(now, window.starts_at), db)
            await CONFIG_WATCH.raise_in(db, org_id)
    return await get(window_id, db)


async def extend(
    window_id: int, *, ends_at: datetime, at: datetime | None = None, db: Database
) -> MaintenanceWindow:
    """Move a window's end (a window already over is not reopened)."""
    org_id = require_org_id()
    now = at if at is not None else utc_now()
    async with db.transaction():
        window = await _locked(window_id, db)
        if window.ends_at <= now:
            raise MaintenanceRefused("the window is over; open a new one")
        _checked_span(window.starts_at, ends_at, now)
        await _move_end(window, ends_at, db)
        await CONFIG_WATCH.raise_in(db, org_id)
    return await get(window_id, db)


async def windows_of(
    service_id: int, *, since: datetime | None = None, db: Database
) -> list[MaintenanceWindow]:
    """The service's windows ending after ``since`` (default: the last 7
    days), soonest first."""
    after = since if since is not None else utc_now() - timedelta(days=7)
    return (
        await MaintenanceWindow.objects.using(db)
        .filter(service_id=service_id, ends_at__gt=after)
        .order_by("starts_at", "id")
        .limit(OPEN_PER_SERVICE_MAX * 4)
        .all()
    )


async def _held_open(window: MaintenanceWindow, db: Database) -> list[Alert]:
    """Alerts one of the window's events opened, still open, with no
    incident."""
    return (
        await Alert.objects.using(db)
        .filter(
            Exists(
                PagerEvent.objects.filter(
                    id=OuterRef("opened_by_event_id"),
                    maintenance_window_id=window.id,
                )
            ),
            service_id=window.service_id,
            state__in=[AlertState.TRIGGERED, AlertState.ACKNOWLEDGED],
            incident_id__isnull=True,
        )
        .order_by("id")
        .limit(RELEASE_BATCH + 1)
        .all()
    )


async def _on_end(due: Due, db: Database) -> None:
    """The window ended — unless a later change of its end superseded this:
    a release of each alert it held still open, each due now and fired in a
    transaction of its own (:func:`_on_release`). Under the window's lock
    taken EXCLUSIVELY: every intake the window is holding holds it shared to
    its commit (``events._window_holds``), so this reads them all, and an
    intake after it reads the window released (rows C23, C24)."""
    await locked_key(db, MaintenanceWindow._meta.table, due.subject.id)
    window = await MaintenanceWindow.objects.using(db).filter(id=due.subject.id).first()
    if window is None or due.seq != window.generation:
        return
    held = await _held_open(window, db)
    for alert in held[:RELEASE_BATCH]:
        await schedule(
            RELEASE_KIND, EntityRef("alert", alert.id), due.at, seq=window.id, db=db
        )
    if len(held) > RELEASE_BATCH:
        # More than one fire's worth: the rest at once, as a new generation.
        await _move_end(window, due.at, db)
        return
    await _writes.using(db).filter(id=window.id).update(released_at=due.at)


async def _on_release(due: Due, db: Database) -> None:
    """One alert a window held: triggered again through the intake when it is
    still open with no incident — the source is still firing after the
    work. Alone in its transaction, so the intake takes its locks in their
    order and nothing else's."""
    alert = await Alert.objects.using(db).filter(id=due.subject.id).first()
    if (
        alert is None
        or alert.incident_id is not None
        or alert.state is AlertState.RESOLVED
    ):
        return
    await record_event(
        None,
        EventAction.TRIGGER,
        dedup_key=alert.dedup_key,
        payload=EventPayload(
            summary=alert.summary or alert.dedup_key,
            source=alert.source or "maintenance",
            severity=alert.severity or Severity.ERROR,
            custom_details={"released_by_maintenance_window": due.seq},
        ),
        at=due.at,
        service_id=alert.service_id,
        db=db,
    )


register_deadline_kind(DeadlineKind(END_KIND, _on_end))
register_deadline_kind(DeadlineKind(RELEASE_KIND, _on_release))

__all__ = [
    "END_KIND",
    "OPEN_PER_SERVICE_MAX",
    "WINDOW_MAX",
    "MaintenanceNotFound",
    "MaintenanceRefused",
    "create",
    "end",
    "extend",
    "get",
    "windows_of",
]
