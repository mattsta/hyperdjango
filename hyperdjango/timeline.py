"""
Status timeline — time-series event tracking for entity statuses.

Replaces boolean flags (is_banned, is_muted, is_staff, is_active) with a
temporal event model. Every status change is recorded as an event with:
- Start/end times (supports auto-expiry and indefinite statuses)
- Actor attribution (who made the change and why)
- Full queryable history (audit trail, reporting, compliance)

Activeness is query-derived: the latest event per (entity, category) where
``ended_at IS NULL AND (expires_at IS NULL OR expires_at > now)``, "now" the
platform clock (``hyperdjango.clock.utc_now``) every ``expires_at`` is written
on -- bound into the query, never the database's ``now()``.
No denormalized ``is_active``/``is_current`` flags — the database indexes
and query patterns enforce correctness without stale state.

Usage:
    from hyperdjango.timeline import TimelineManager, get_timeline

    tl = get_timeline()

    # Record a ban with 30-day auto-expiry
    await tl.add_event("user", 42, "moderation", "banned",
        reason="Repeated spam", actor_id=1,
        expires_in=timedelta(days=30))

    # Check current status
    status = await tl.current_status("user", 42, "moderation")
    # → StatusRecord(status="banned", since=..., expires_at=..., reason="...")

    # End early (appeal approved)
    await tl.end_status("user", 42, "moderation",
        ended_by=1, end_reason="Appeal approved")

Model mixin:
    from hyperdjango.timeline import StatusTimelineMixin

    class User(StatusTimelineMixin, TimestampMixin, Model):
        class TimelineConfig:
            entity_type = "user"
            categories = {
                "moderation": ["banned", "muted", "warned"],
                "access": ["staff", "moderator", "verified"],
            }

    await user.set_status("moderation", "banned", reason="spam", actor_id=1)
    is_banned = await user.has_status("moderation", "banned")
    history = await user.get_status_history("moderation")
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar

from hyperdjango.clock import utc_now
from hyperdjango.constraints import Exclude
from hyperdjango.database import get_db
from hyperdjango.expressions import Exists, OuterRef, Q
from hyperdjango.keyset import keyset_batches
from hyperdjango.limits import bounded_int, max_limit
from hyperdjango.locks import locked_key
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_loads
from hyperdjango.ranges import TsTzRange
from hyperdjango.signals import Signal

#: The instants a status event holds: from its start until it is ended or
#: expires, whichever is first; open while neither is set.
EVENT_SPAN = TsTzRange("started_at", ("ended_at", "expires_at"))

#: The ``locked_key`` namespace every write to one (entity, category) takes:
#: ``locked_key(db, TIMELINE_LOCK_NAMESPACE, entity_type, entity_id, category)``.
TIMELINE_LOCK_NAMESPACE = "hyperdjango.timeline"

#: entity type -> category -> the statuses it allows, as the models declare
#: them (``StatusTimelineMixin.TimelineConfig``) or
#: :func:`register_timeline_entity` does. The manager — the table's writer —
#: refuses a category or status an entity type's declaration does not name.
#: Written at class creation and registration, read on writes only.
_TIMELINE_REGISTRY: dict[str, dict[str, frozenset[str]]] = {}

#: The longest window any registered escalation rule counts trigger events
#: over. An escalation counts every trigger event that STARTED inside its
#: window, ended or not, so :meth:`TimelineManager.cleanup` keeps every event
#: that started this recently: deleting one would let a count that should have
#: reached its threshold fall short. Only ever grows; written when a rule is
#: added, read by the cleanup sweep.
_escalation_horizon: list[timedelta] = [timedelta(0)]


def escalation_horizon() -> timedelta:
    """The longest window any registered escalation rule counts over."""
    return _escalation_horizon[0]


def register_timeline_entity(
    entity_type: str, categories: dict[str, list[str] | tuple[str, ...]]
) -> None:
    """Declare the categories and statuses ``entity_type`` may carry.

    A model using :class:`StatusTimelineMixin` declares its own through
    ``TimelineConfig``; this is the same declaration for an entity with no such
    model. Declaring an entity type twice is refused unless the declarations
    are the same — two writers disagreeing about what a ban is would make the
    registry answer for whichever loaded last.
    """
    declared = {
        category: frozenset(statuses) for category, statuses in categories.items()
    }
    existing = _TIMELINE_REGISTRY.get(entity_type)
    if existing is not None and existing != declared:
        raise TypeError(
            f"timeline entity type {entity_type!r} is already declared with "
            f"{ {k: sorted(v) for k, v in existing.items()} }; a second, different "
            f"declaration is refused"
        )
    _TIMELINE_REGISTRY[entity_type] = declared


def validate_timeline_write(
    entity_type: str, category: str, status: str | None
) -> None:
    """Refuse a category/status the entity type's declaration does not allow.

    The registry is the authority on what an entity type may carry, so an
    entity type nothing declared is refused too: its events would be rows no
    declaration describes — a misspelt type writing a ban nobody reads, or a
    category the reading side never asks about.
    """
    declared = _TIMELINE_REGISTRY.get(entity_type)
    if declared is None:
        raise ValueError(
            f"Timeline entity type {entity_type!r} is not declared. Declare its "
            f"categories and statuses with a StatusTimelineMixin TimelineConfig "
            f"or register_timeline_entity({entity_type!r}, {{...}}) before "
            f"writing its events. Declared: {sorted(_TIMELINE_REGISTRY)}"
        )
    allowed = declared.get(category)
    if allowed is None:
        raise ValueError(
            f"Invalid category {category!r} for timeline entity {entity_type!r}. "
            f"Valid: {sorted(declared)}"
        )
    if status is not None and status not in allowed:
        raise ValueError(
            f"Invalid status {status!r} for category {category!r} of timeline "
            f"entity {entity_type!r}. Valid: {sorted(allowed)}"
        )


#: Longest entity type, category or status name an event row holds.
TIMELINE_NAME_MAX_LENGTH = 64
#: Longest reason (or end reason) an event row holds.
TIMELINE_REASON_MAX_LENGTH = 10_000


# ── Signal ─────────────────────────────────────────────────────────────────

status_changed = Signal(name="status_changed")

# ── Result Dataclass ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StatusRecord:
    """Immutable snapshot of a status event for API consumers."""

    status: str
    category: str
    since: datetime
    expires_at: datetime | None
    ended_at: datetime | None
    #: When the action this status leads to falls due (an organization's
    #: purge after its deletion grace); the status stays in force past it.
    due_at: datetime | None
    reason: str
    end_reason: str
    actor_id: int | None
    ended_by: int | None
    detail: dict[str, str | int | float | bool | None]
    event_id: int
    entity_type: str
    entity_id: int


# ── StatusEvent Model ──────────────────────────────────────────────────────


class StatusEvent(TimestampMixin, Model):
    """A single status event in an entity's timeline.

    Each row represents one status period: from ``started_at`` until
    ``ended_at`` (or ``expires_at``, or indefinite if both are None).

    Activeness is determined by query — no ``is_active`` flags:
    - Active: ``ended_at IS NULL AND (expires_at IS NULL OR expires_at > now)``
    - Ended: ``ended_at IS NOT NULL``
    - Expired: ``expires_at IS NOT NULL AND expires_at <= now AND ended_at IS NULL``

    Table is NOT UNLOGGED by default — status events (bans, role changes)
    are critical data that must survive PostgreSQL crashes. Set
    ``unlogged = True`` in a subclass Meta if you want fast writes for
    non-critical statuses (analytics, temp flags).
    """

    class Meta:
        table = "hyper_status_events"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "status-events"
        # Written by the timeline manager, which validates the category and
        # status against the declared registry and closes the previous
        # interval.
        # (An installed organization layer adds itself as a writer:
        # hyperdjango.write_authority.extend_write_authority.)
        write_authority = "hyperdjango.timeline.TimelineManager"
        # The compound and partial indexes the no-flags design rests on. They
        # are declared here, with the table, because that is the only place
        # ``hyper setup`` reads: an index expressed anywhere else is an
        # invariant a database built the documented way does not have. The
        # names are the ones the indexes have always carried — an index name is
        # schema-global, so renaming one creates a second index beside the
        # first rather than replacing it.
        indexes = [
            # Current status lookup: the latest event per entity and category.
            Index(
                fields=("entity_type", "entity_id", "category", "-started_at"),
                name="idx_stev_current",
            ),
            # Active status scan: entities holding a given non-ended status.
            # This is the one on the guard path — every active-status check
            # reads it.
            Index(
                fields=("entity_type", "status", "-started_at"),
                where="ended_at IS NULL",
                name="idx_stev_active",
            ),
            # Expiry sweep: events whose expiry has come round.
            Index(
                fields=("expires_at",),
                where="ended_at IS NULL AND expires_at IS NOT NULL",
                name="idx_stev_expires",
            ),
            # Follow-up sweep: statuses in force whose action has fallen due
            # (the organizations layer's due deletions).
            Index(
                fields=("entity_type", "status", "due_at"),
                where="ended_at IS NULL AND due_at IS NOT NULL",
                name="idx_stev_due",
            ),
            # Tenant-scoped history. The predicate keeps the index off every
            # single-tenant row, which is all of them in a deployment that
            # never sets a tenant.
            Index(
                fields=("tenant_id", "entity_type", "entity_id", "-started_at"),
                where="tenant_id > 0",
                name="idx_stev_tenant",
            ),
        ]
        # One status per (entity, category) at any instant, held by the
        # database for every writer. An event covers [started_at, the earlier
        # of ended_at and expires_at); an expiry already past when it was
        # recorded makes it empty rather than invalid (see TsTzRange). A
        # replacement ends the old event at t and starts the new one at t —
        # a hand-off, not an overlap.
        constraints = [
            Exclude(
                "hyper_status_events_no_overlap",
                expressions=[
                    ("entity_type", "="),
                    ("entity_id", "="),
                    ("category", "="),
                    (EVENT_SPAN, "&&"),
                ],
            )
        ]

    id: int = Field(primary_key=True, auto=True)

    # What entity this applies to (polymorphic). The three names are the
    # declared vocabulary of a TimelineConfig / register_timeline_entity —
    # identifiers, never prose — so each is bounded where it is declared.
    entity_type: str = Field(
        index=True, min_length=1, max_length=TIMELINE_NAME_MAX_LENGTH
    )
    entity_id: int = Field(index=True)

    # Status categorization
    category: str = Field(min_length=1, max_length=TIMELINE_NAME_MAX_LENGTH)
    status: str = Field(min_length=1, max_length=TIMELINE_NAME_MAX_LENGTH)

    # Time range (proper datetime — native PostgreSQL TIMESTAMPTZ)
    started_at: datetime | None = Field(default=None)
    expires_at: datetime | None = Field(default=None)
    ended_at: datetime | None = Field(default=None)
    # When the action this status leads to falls due -- unlike expires_at,
    # the status stays in force past it, until whoever acts on it ends it.
    due_at: datetime | None = Field(default=None)

    # Attribution
    actor_id: int | None = Field(default=None)
    ended_by: int | None = Field(default=None)

    # Context
    reason: str = Field(default="", max_length=TIMELINE_REASON_MAX_LENGTH)
    end_reason: str = Field(default="", max_length=TIMELINE_REASON_MAX_LENGTH)
    detail: dict[str, str | int | float | bool | None] = Field(default_factory=dict)

    # The tenant the ENTITY belongs to (0: none), copied from the entity's own
    # tenant column (TimelineConfig.tenant_field, else its model's row-scope
    # column) or named by the caller for the entity — never the request's
    # active tenant. Its id space is therefore the entity's: one entity_type
    # is one model, whose tenant column holds one kind's ids (the
    # organizations layer's statuses name organization ids), and every read
    # that filters on it (holders) also names the entity_type. No kind
    # column: the entity_type already says which id space the id is in.
    tenant_id: int = Field(default=0, index=True)


# ── Helpers ────────────────────────────────────────────────────────────────


def active_status(entity_type: str, status: str, entity: str = "id") -> Exists:
    """A correlated condition: the outer row's entity has ``status`` now.

    For ``filter()`` / ``exclude()`` of the entity's own model —
    ``Forum.objects.exclude(active_status("forum", "hidden"))`` lists the
    forums not hidden right now — with the timeline's one reading of
    "active": not ended, and not past its expiry. ``entity`` is the outer
    column holding the entity id (the model's key by default).
    """
    return Exists(
        StatusEvent.objects.filter(
            Q(expires_at=None) | Q(expires_at__gt=utc_now()),
            entity_type=entity_type,
            entity_id=OuterRef(entity),
            status=status,
            ended_at=None,
        )
    )


def _event_to_record(event: StatusEvent) -> StatusRecord:
    """Convert a StatusEvent model instance to a frozen StatusRecord."""
    started = event.started_at
    if started is None:
        raise ValueError(
            f"StatusEvent {event.id} has NULL started_at — data corruption"
        )

    return StatusRecord(
        status=event.status,
        category=event.category,
        since=started,
        expires_at=event.expires_at,
        ended_at=event.ended_at,
        due_at=event.due_at,
        reason=event.reason,
        end_reason=event.end_reason,
        actor_id=event.actor_id,
        ended_by=event.ended_by,
        detail=event.detail if isinstance(event.detail, dict) else {},
        event_id=event.id,
        entity_type=event.entity_type,
        entity_id=event.entity_id,
    )


# ── TimelineManager ────────────────────────────────────────────────────────


@dataclass
class TimelineManager:
    """Central manager for status timeline operations.

    All queries use the ORM where possible, raw SQL for performance-critical
    bulk operations. Activeness is determined by querying the latest event
    per (entity, category) and checking ended_at/expires_at — no stale flags.
    """

    async def add_event(
        self,
        entity_type: str,
        entity_id: int,
        category: str,
        status: str,
        *,
        reason: str = "",
        actor_id: int | None = None,
        expires_at: datetime | None = None,
        expires_in: timedelta | None = None,
        due_at: datetime | None = None,
        detail: dict[str, str | int | float | bool | None] | None = None,
        tenant_id: int = 0,
        db=None,
        _escalation_depth: int = 0,
    ) -> StatusEvent:
        """Record a new status event.

        Ends any currently active status in the same (entity, category)
        before inserting the new event, in one transaction that holds the
        (entity, category) key lock from before the read to COMMIT — so of
        two concurrent calls for an entity with no status yet, the second
        sees the first's event and replaces it rather than inserting beside
        it. "Now" is :meth:`_held_now`, read under that lock: the platform
        clock (``utc_now()``) -- the clock ``expires_at`` and activeness are
        judged on, so an event's start, its expiry and the reads that decide
        it is active all agree under a moved clock -- never before the key's
        latest recorded instant, so a host whose clock is behind records up to
        its skew later instead of overlapping the faster host's event. The
        hand-off ends the old event and starts the new one at that one instant.

        ``db`` is the database to write on — pass a write authority's open
        transaction and the event commits or rolls back with the change it
        records. :data:`status_changed` is announced after the OUTERMOST
        commit on ``db`` (``Signal.send_after_commit``), so an event written inside a
        larger transaction is never announced for a write that then rolls
        back; with no transaction open, that is the moment this call's own
        transaction commits, before it returns.
        """
        validate_timeline_write(entity_type, category, status)
        db = db if db is not None else get_db()

        # Capture old status for signal (before transaction modifies state)
        old_status_name: str | None = None

        async with db.transaction():
            await locked_key(
                db, TIMELINE_LOCK_NAMESPACE, entity_type, entity_id, category
            )
            now = await self._held_now(db, entity_type, entity_id, category)
            effective_expires: datetime | None = expires_at
            if effective_expires is None and expires_in is not None:
                effective_expires = now + expires_in

            # End current active status in this category (if any)
            current = await self._current_status_unlocked(
                entity_type, entity_id, category, at=now, db=db
            )
            if current is not None:
                old_status_name = current.status
                # The replaced event ends at now and the new one starts there:
                # a hand-off, never an overlap, because now is not before the
                # replaced event's start (it is one of the key's boundaries).
                await self._end_event_raw(
                    db, current.event_id, ended_by=actor_id, at=now
                )

            # Insert new event
            event = StatusEvent(
                entity_type=entity_type,
                entity_id=entity_id,
                category=category,
                status=status,
                started_at=now,
                expires_at=effective_expires,
                due_at=due_at,
                actor_id=actor_id,
                reason=reason,
                detail=detail or {},
                tenant_id=tenant_id,
            )
            await event.save(db=db)

            # Announced AFTER the outermost commit on ``db`` — the event's own
            # ``post_save`` waits for the same COMMIT. A failing receiver must
            # not abort the committed change, so dispatch is robust and a
            # receiver failure is logged loudly.
            await status_changed.send_after_commit(
                StatusEvent,
                db=db,
                entity_type=entity_type,
                entity_id=entity_id,
                category=category,
                old_status=old_status_name,
                new_status=status,
                actor_id=actor_id,
                reason=reason,
                _escalation_depth=_escalation_depth,
            )

        return event

    async def end_status(
        self,
        entity_type: str,
        entity_id: int,
        category: str,
        *,
        ended_by: int | None = None,
        end_reason: str = "",
        db=None,
    ) -> bool:
        """End the current active status in a category.

        Sets ended_at=now on the active event. Returns True if an active
        status was found and ended, False if no active status.

        Takes the same (entity, category) key lock as ``add_event`` before it
        reads, so an end and an add for one key are ordered: the end ends the
        status that is current when it runs, and an add after it starts a new
        one.

        ``db`` and the announcement follow :meth:`add_event`: written on the
        given database, announced after its outermost commit.
        """
        validate_timeline_write(entity_type, category, None)
        db = db if db is not None else get_db()
        old_status_name: str | None = None

        async with db.transaction():
            await locked_key(
                db, TIMELINE_LOCK_NAMESPACE, entity_type, entity_id, category
            )
            now = await self._held_now(db, entity_type, entity_id, category)
            current = await self._current_status_unlocked(
                entity_type, entity_id, category, at=now, db=db
            )
            if current is None:
                return False

            old_status_name = current.status
            # The end is conditional on the event still being open. A writer
            # that bypassed the key lock (a raw UPDATE, expire_overdue) may have
            # ended it between the read above and this write; then nothing
            # matches, and reporting True — and re-ending the row over its real
            # end — would claim a change that did not happen.
            if not await self._end_event_raw(
                db, current.event_id, ended_by=ended_by, end_reason=end_reason, at=now
            ):
                return False

            await status_changed.send_after_commit(
                StatusEvent,
                db=db,
                entity_type=entity_type,
                entity_id=entity_id,
                category=category,
                old_status=old_status_name,
                new_status=None,
                actor_id=ended_by,
                reason=end_reason,
            )

        return True

    async def current_status(
        self,
        entity_type: str,
        entity_id: int,
        category: str,
        db=None,
    ) -> StatusRecord | None:
        """Get the current active status for an entity+category.

        Queries the latest event where ended_at IS NULL, then checks
        expires_at inline. Does NOT lazily expire — let expire_overdue()
        handle that in a background task. This keeps current_status as
        a single read-only query with no side effects.
        """
        return await self._current_status_unlocked(
            entity_type, entity_id, category, db=db
        )

    async def _current_status_unlocked(
        self,
        entity_type: str,
        entity_id: int,
        category: str,
        at: datetime | None = None,
        db=None,
    ) -> StatusRecord | None:
        """Internal: get current status without acquiring locks.

        Pushes both ended_at AND expires_at checks into SQL so only truly
        active events are returned. Hits idx_stev_current index.

        ``id DESC`` breaks a ``started_at`` tie the same way ``get_history``
        does: when two active events share a timestamp tick, "current" is the
        one written last, not an arbitrary pick.

        ``at`` is the instant asked about — a writer passes the instant it is
        about to stamp, so "is the old status still holding" and "where does
        the new one start" are answered on one clock; readers ask about now.
        """
        db = db if db is not None else get_db()
        now = at if at is not None else utc_now()
        row = await db.query_one(
            "SELECT * FROM hyper_status_events "
            "WHERE entity_type = $1 AND entity_id = $2 AND category = $3 "
            "AND ended_at IS NULL AND (expires_at IS NULL OR expires_at > $4) "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            entity_type,
            entity_id,
            category,
            now,
        )
        if row is None:
            return None
        event = StatusEvent.from_record(row)
        return _event_to_record(event)

    async def is_active(
        self,
        entity_type: str,
        entity_id: int,
        status: str,
        db=None,
        *,
        category: str | None = None,
    ) -> bool:
        """Check if entity has a specific active (not ended, not expired) status.

        Single indexed query — hits idx_stev_active partial index.
        Returns True/False with no Python-side expiry checking.

        A status name is unique only within its category: two categories may
        both declare ``"active"``. With ``category`` the answer is about that
        category's status alone; without it, about the name in any category.
        """
        db = db if db is not None else get_db()
        now = utc_now()
        if category is None:
            row = await db.query_one(
                "SELECT 1 FROM hyper_status_events "
                "WHERE entity_type = $1 AND entity_id = $2 AND status = $3 "
                "AND ended_at IS NULL AND (expires_at IS NULL OR expires_at > $4) "
                "LIMIT 1",
                entity_type,
                entity_id,
                status,
                now,
            )
        else:
            row = await db.query_one(
                "SELECT 1 FROM hyper_status_events "
                "WHERE entity_type = $1 AND entity_id = $2 AND status = $3 "
                "AND category = $5 "
                "AND ended_at IS NULL AND (expires_at IS NULL OR expires_at > $4) "
                "LIMIT 1",
                entity_type,
                entity_id,
                status,
                now,
                category,
            )
        return row is not None

    async def active_statuses(
        self,
        entity_type: str,
        entity_id: int,
        db=None,
    ) -> set[str]:
        """Get ALL active status names for an entity in ONE query.

        Returns a set of status strings (e.g., {"banned", "staff"}).
        Use this for guard chains that check multiple statuses — 1 query
        instead of N queries for N checks.

        Pushes expires_at check into SQL and SELECTs only the status column
        for minimal data transfer and zero Python-side filtering.
        """
        db = db if db is not None else get_db()
        now = utc_now()
        rows = await db.query(
            "SELECT DISTINCT status FROM hyper_status_events "
            "WHERE entity_type = $1 AND entity_id = $2 "
            "AND ended_at IS NULL AND (expires_at IS NULL OR expires_at > $3)",
            entity_type,
            entity_id,
            now,
        )
        return {row["status"] for row in rows}

    async def get_history(
        self,
        entity_type: str,
        entity_id: int,
        category: str | None = None,
        *,
        limit: int = 100,
        db=None,
    ) -> list[StatusRecord]:
        """Get full status history for an entity, newest first.

        Ordering is TOTAL: ``started_at DESC, id DESC``. Two events recorded in
        the same timestamp tick — an escalation that ends one status and starts
        the next, a scripted bulk action — are ordered by insertion, so the
        newest is genuinely the last one written. Without the ``id`` tiebreaker
        their relative order was whatever the plan happened to produce, which
        made "newest first" a coin flip for exactly the sequences a history view
        exists to explain (and forced callers to space writes apart in time to
        get a stable answer).
        """
        db = db if db is not None else get_db()

        # Use raw SQL with LIMIT to avoid loading all rows into memory
        if category is not None:
            rows = await db.query(
                "SELECT * FROM hyper_status_events "
                "WHERE entity_type = $1 AND entity_id = $2 AND category = $3 "
                "ORDER BY started_at DESC, id DESC LIMIT $4",
                entity_type,
                entity_id,
                category,
                limit,
            )
        else:
            rows = await db.query(
                "SELECT * FROM hyper_status_events "
                "WHERE entity_type = $1 AND entity_id = $2 "
                "ORDER BY started_at DESC, id DESC LIMIT $3",
                entity_type,
                entity_id,
                limit,
            )

        return [_row_to_record(row) for row in rows]

    async def holders(
        self,
        entity_type: str,
        status: str,
        *,
        tenant_id: int | None = None,
        batch: int | None = None,
    ) -> AsyncIterator[int]:
        """Every entity id holding ``status`` now, ascending, each once.

        Walked by keyset (:func:`hyperdjango.keyset.keyset_batches`) over the
        events in force, in ``(entity_id, id)`` order, ``batch`` events a
        statement (default and ceiling ``REQUEST_MAX_LIMIT``): a population
        of banned users grows with the deployment, and reading all of it in
        one list made the caller's memory its size. An entity holding the
        status through two events is yielded once — its events are adjacent
        in that order, across a batch boundary too.
        """
        size = bounded_int(
            max_limit() if batch is None else batch,
            name="batch",
            lo=1,
            hi=max_limit(),
        )
        events = StatusEvent.objects.filter(
            entity_type=entity_type, status=status, ended_at__isnull=True
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=utc_now()))
        if tenant_id is not None:
            events = events.filter(tenant_id=tenant_id)
        last: int | None = None
        async for rows in keyset_batches(
            events.values("entity_id", "id"), ordering=("entity_id", "id"), size=size
        ):
            for row in rows:
                entity_id = int(row["entity_id"])
                if entity_id != last:
                    last = entity_id
                    yield entity_id

    async def expire_overdue(self, ids: list[int] | None = None) -> int:
        """Optional: mark expired events with ended_at for cleaner admin views.

        NOT required for correctness — all read methods (current_status,
        is_active, holders) already check expires_at inline and
        return None/False for expired events. This method is purely for
        housekeeping: setting ended_at on past-due events so admin UIs
        and history queries show them as explicitly ended rather than
        relying on expires_at comparison.

        ``ids`` limits the sweep to those events (an operator's selection);
        ``None`` sweeps the table.

        Returns exact count of newly marked events.
        """
        now = utc_now()
        db = get_db()
        scope, params = _id_scope(ids, [now, now])
        return await db.execute(
            "UPDATE hyper_status_events "
            "SET ended_at = $1, end_reason = 'expired' "
            "WHERE ended_at IS NULL AND expires_at IS NOT NULL AND expires_at < $2"
            f"{scope}",
            *params,
        )

    async def cleanup(self, days: int = 90, ids: list[int] | None = None) -> int:
        """Delete ended events older than N days.

        An event an escalation rule still counts is kept whatever ``days``
        says: a rule counts every trigger event that started inside its
        window, ended or not, so an event that started within the longest
        registered window (:func:`escalation_horizon`) stays until it has
        aged out of it. ``cleanup(0)`` therefore never undoes an escalation
        count in progress.

        ``ids`` limits the deletion to those events (an operator's
        selection); ``None`` sweeps the table. One DELETE; returns how many
        rows went.
        """
        now = utc_now()
        cutoff = now - timedelta(days=days)
        counted_from = now - escalation_horizon()
        db = get_db()
        scope, params = _id_scope(ids, [cutoff, counted_from])
        return await db.execute(
            "DELETE FROM hyper_status_events "
            "WHERE ended_at IS NOT NULL AND ended_at < $1 "
            f"AND started_at < $2{scope}",
            *params,
        )

    async def _held_now(
        self, db, entity_type: str, entity_id: int, category: str
    ) -> datetime:
        """The instant a locked write to (entity, category) records as "now".

        ``max(utc_now(), the key's latest boundary)``: the latest
        ``started_at`` or ``ended_at`` any event of the key carries -- every
        one of them an instant a write recorded (no writer schedules a start;
        ``expires_at``, set in advance, is not a boundary). Read in ``db``'s
        transaction once it holds the key's lock, so the instants of one
        key's writes follow the order the lock gave them: with several app
        hosts, a host whose clock is behind stamps up to its skew later rather
        than before an event a faster host just started or ended -- which the
        exclusion constraint would refuse. One read over the key's
        ``idx_stev_current`` prefix.
        """
        now = utc_now()
        boundary = await db.query_val(
            "SELECT GREATEST(MAX(started_at), MAX(ended_at)) "
            "FROM hyper_status_events "
            "WHERE entity_type = $1 AND entity_id = $2 AND category = $3",
            entity_type,
            entity_id,
            category,
        )
        return boundary if boundary is not None and boundary > now else now

    async def _end_event_raw(
        self,
        db,
        event_id: int,
        *,
        ended_by: int | None = None,
        end_reason: str = "",
        at: datetime,
    ) -> int:
        """End an event that is still open at ``at``; returns 1 if it was, else 0.

        ``AND ended_at IS NULL`` makes the end a transition: an event that
        something else already ended keeps its own ``ended_at``/``ended_by``/
        ``end_reason``. The end never precedes the event's own start
        (``GREATEST``): an event ended "before" it began would be an interval
        running backwards.
        """
        parts = ["ended_at = GREATEST($1::timestamptz, started_at)"]
        params: list[datetime | int | str] = [at]
        idx = 2

        if ended_by is not None:
            parts.append(f"ended_by = ${idx}")
            params.append(ended_by)
            idx += 1
        if end_reason:
            parts.append(f"end_reason = ${idx}")
            params.append(end_reason)
            idx += 1

        params.append(event_id)
        return await db.execute(
            f"UPDATE hyper_status_events SET {', '.join(parts)} "
            f"WHERE id = ${idx} AND ended_at IS NULL",
            *params,
        )


def _id_scope(
    ids: list[int] | None, params: list[datetime]
) -> tuple[str, list[datetime | list[int]]]:
    """The ``AND id = ANY($n)`` a housekeeping sweep adds when it is scoped to
    a selection, with ``params`` widened by the id array."""
    if ids is None:
        return "", list(params)
    return f" AND id = ANY(${len(params) + 1}::bigint[])", [*params, list(ids)]


def _row_to_record(row: dict) -> StatusRecord:
    """Convert a raw DB row dict to a StatusRecord."""
    detail_raw = row.get("detail")
    if isinstance(detail_raw, dict):
        detail = detail_raw
    elif isinstance(detail_raw, str) and detail_raw:
        parsed = fast_json_loads(detail_raw)
        detail = parsed if isinstance(parsed, dict) else {}
    else:
        detail = {}

    return StatusRecord(
        status=row["status"],
        category=row["category"],
        since=row["started_at"],
        expires_at=row.get("expires_at"),
        ended_at=row.get("ended_at"),
        due_at=row.get("due_at"),
        reason=row.get("reason", ""),
        end_reason=row.get("end_reason", ""),
        actor_id=row.get("actor_id"),
        ended_by=row.get("ended_by"),
        detail=detail,
        event_id=row["id"],
        entity_type=row["entity_type"],
        entity_id=row["entity_id"],
    )


# ── Model Mixin ────────────────────────────────────────────────────────────


class StatusTimelineMixin(Model):
    """Model mixin providing ergonomic per-instance status timeline methods.

    Subclasses define a ``TimelineConfig`` inner class with categories
    and allowed statuses per category. The mixin validates inputs at
    call time and delegates to the global TimelineManager.

    Usage:
        class User(StatusTimelineMixin, TimestampMixin, Model):
            class TimelineConfig:
                entity_type = "user"
                categories = {
                    "moderation": ["banned", "muted", "warned"],
                    "access": ["staff", "moderator", "verified"],
                    "tier": ["free", "pro", "enterprise"],
                }

            id: int = Field(primary_key=True, auto=True)
            username: str = Field(unique=True)
    """

    class Meta:
        abstract = True

    _timeline_entity_type: ClassVar[str]
    _timeline_categories: ClassVar[dict[str, list[str]]]
    #: The column naming the tenant an entity's events belong to:
    #: ``TimelineConfig.tenant_field`` when declared, else the model's
    #: row-scope column (``TenantMixin``'s ``tenant_id``), else none (0).
    _timeline_tenant_field: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)

        config = cls.__dict__.get("TimelineConfig")
        if config is None:
            if "_timeline_entity_type" in cls.__dict__ or any(
                "_timeline_entity_type" in b.__dict__ for b in cls.__mro__[1:]
            ):
                return
            return

        config_dict = config.__dict__
        entity_type = config_dict.get("entity_type", "")
        if not entity_type:
            entity_type = cls.__name__.lower()

        categories = config_dict.get("categories")
        if not categories:
            raise ValueError(
                f"{cls.__name__}.TimelineConfig.categories is required — "
                f"provide a dict mapping category names to lists of valid statuses"
            )

        # Validate structure: categories must be dict[str, list[str]]
        for cat_name, statuses in categories.items():
            if not isinstance(statuses, (list, tuple)):
                raise TypeError(
                    f"{cls.__name__}.TimelineConfig.categories[{cat_name!r}] "
                    f"must be a list of status strings, got {type(statuses).__name__}"
                )
            if not statuses:
                raise ValueError(
                    f"{cls.__name__}.TimelineConfig.categories[{cat_name!r}] "
                    f"is empty — provide at least one valid status"
                )

        cls._timeline_entity_type = entity_type
        cls._timeline_categories = dict(categories)
        cls._timeline_tenant_field = (
            config_dict.get("tenant_field") or cls._row_scope_column
        )
        # The manager writes every event and checks it against this.
        register_timeline_entity(entity_type, categories)

    def _validate_category_status(
        self, category: str, status: str | None = None
    ) -> None:
        """Validate category and optional status against TimelineConfig."""
        if category not in self._timeline_categories:
            raise ValueError(
                f"Invalid category {category!r} for {type(self).__name__}. "
                f"Valid: {list(self._timeline_categories.keys())}"
            )
        if status is not None and status not in self._timeline_categories[category]:
            raise ValueError(
                f"Invalid status {status!r} for category {category!r}. "
                f"Valid: {self._timeline_categories[category]}"
            )

    async def set_status(
        self,
        category: str,
        status: str,
        *,
        reason: str = "",
        actor_id: int | None = None,
        expires_at: datetime | None = None,
        expires_in: timedelta | None = None,
        due_at: datetime | None = None,
        detail: dict[str, str | int | float | bool | None] | None = None,
        tenant_id: int | None = None,
        db=None,
    ) -> StatusEvent:
        """Set a status in the given category. Ends any current status first.

        The event is recorded in this entity's tenant — the column
        ``TimelineConfig.tenant_field`` names, or the model's row-scope column
        — unless ``tenant_id`` names one; an entity with neither records 0.

        ``db`` writes the event on a caller's open transaction, so it commits
        or rolls back with the change it records and is announced after that
        transaction commits (see :meth:`TimelineManager.add_event`).
        """
        self._validate_category_status(category, status)
        if tenant_id is None:
            tenant_id = self._timeline_tenant()
        tl = get_timeline()
        return await tl.add_event(
            self._timeline_entity_type,
            self.id,
            category,
            status,
            reason=reason,
            actor_id=actor_id,
            expires_at=expires_at,
            expires_in=expires_in,
            due_at=due_at,
            detail=detail,
            tenant_id=tenant_id,
            db=db,
        )

    def _timeline_tenant(self) -> int:
        """The tenant this entity's events are recorded in (0: none)."""
        name = self._timeline_tenant_field
        if name is None:
            return 0
        # dynamic-attr: the tenant column is named by the model's declaration
        # (TimelineConfig.tenant_field or its row-scope column), not known here
        value = object.__getattribute__(self, name)
        return 0 if value is None else int(value)

    async def clear_status(
        self,
        category: str,
        *,
        reason: str = "",
        actor_id: int | None = None,
        db=None,
    ) -> bool:
        """End the current status in a category. Returns True if ended."""
        self._validate_category_status(category)
        tl = get_timeline()
        return await tl.end_status(
            self._timeline_entity_type,
            self.id,
            category,
            ended_by=actor_id,
            end_reason=reason,
            db=db,
        )

    async def has_status(self, category: str, status: str, *, db=None) -> bool:
        """Check if this entity has a specific active status.

        Uses is_active() directly — single query, no full record fetch.
        """
        self._validate_category_status(category, status)
        tl = get_timeline()
        return await tl.is_active(
            self._timeline_entity_type, self.id, status, db=db, category=category
        )

    async def get_status(self, category: str, *, db=None) -> StatusRecord | None:
        """Get the current active status in a category."""
        self._validate_category_status(category)
        tl = get_timeline()
        return await tl.current_status(
            self._timeline_entity_type, self.id, category, db=db
        )

    async def active_statuses(self, *, db=None) -> set[str]:
        """Get all active status names for this entity in one query.

        Returns a set of status strings (e.g., {"banned", "staff"}).
        Use instead of multiple has_status() calls — 1 query instead of N.
        """
        tl = get_timeline()
        return await tl.active_statuses(self._timeline_entity_type, self.id, db=db)

    async def get_status_history(
        self, category: str | None = None, *, limit: int = 100, db=None
    ) -> list[StatusRecord]:
        """Get status history for this entity, newest first."""
        if category is not None:
            self._validate_category_status(category)
        tl = get_timeline()
        return await tl.get_history(
            self._timeline_entity_type, self.id, category, limit=limit, db=db
        )


# ── Global Singleton ───────────────────────────────────────────────────────

_timeline: TimelineManager | None = None


def get_timeline() -> TimelineManager:
    """Get or auto-create the global TimelineManager."""
    global _timeline
    if _timeline is None:
        _timeline = TimelineManager()
    return _timeline


def set_timeline(manager: TimelineManager) -> None:
    """Set the global TimelineManager (for testing or custom configuration)."""
    global _timeline
    _timeline = manager


# ── Escalation Rules ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class EscalationRule:
    """If an entity accumulates N events matching a trigger in a time window,
    automatically apply a consequence status.

    Example: 3 "warned" events in 30 days → auto-apply "muted" for 7 days.

        EscalationRule(
            trigger_status="warned",
            threshold=3,
            window=timedelta(days=30),
            consequence_category="moderation",
            consequence_status="muted",
            consequence_expires_in=timedelta(days=7),
            consequence_reason="Auto-escalation: 3 warnings in 30 days",
        )
    """

    trigger_status: str  # Status that triggers counting (e.g., "warned")
    threshold: int  # Number of trigger events needed
    window: timedelta  # Time window to count within
    consequence_category: str  # Category to set consequence in
    consequence_status: str  # Status to auto-apply
    consequence_expires_in: timedelta | None = None  # Auto-expire consequence
    consequence_reason: str = ""  # Reason for the auto-escalation


class EscalationEngine:
    """Evaluates escalation rules when status events are recorded.

    Register rules per entity_type, then connect to the status_changed
    signal. When a matching trigger event fires, the engine counts
    recent events in the window and applies consequences if thresholds
    are met.

    Usage:
        from hyperdjango.timeline import EscalationEngine, EscalationRule

        escalation = EscalationEngine()
        escalation.add_rule("user", EscalationRule(
            trigger_status="warned",
            threshold=3,
            window=timedelta(days=30),
            consequence_category="moderation",
            consequence_status="muted",
            consequence_expires_in=timedelta(days=7),
            consequence_reason="Auto-escalation: 3 warnings in 30 days",
        ))
        escalation.connect()  # Hooks into status_changed signal
    """

    # Maximum depth for cascading escalations (e.g., warn→mute→ban stops here)
    MAX_DEPTH: int = 5

    def __init__(self) -> None:
        self._rules: dict[str, list[EscalationRule]] = {}  # entity_type → rules
        self._connected: bool = False

    def add_rule(self, entity_type: str, rule: EscalationRule) -> None:
        """Register an escalation rule for an entity type.

        Duplicate policy: per-engine, an ordered list per entity type that
        STACKs — every rule is evaluated, so adding the same rule twice
        evaluates it twice and can escalate twice.

        A rule whose consequence names a category or status the entity type's
        declaration lacks is refused here, when it is registered, rather than
        each time it fires and the manager refuses the event it writes.
        """
        validate_timeline_write(
            entity_type, rule.consequence_category, rule.consequence_status
        )
        # setdefault is a single atomic op: two concurrent callers for the same
        # entity_type share ONE list instead of racing check-then-create (which
        # would let one caller's fresh [] clobber the other's — a lost rule).
        self._rules.setdefault(entity_type, []).append(rule)
        # The history this rule counts must outlive a cleanup sweep.
        if rule.window > _escalation_horizon[0]:
            _escalation_horizon[0] = rule.window

    _DISPATCH_UID = "escalation_engine"

    def connect(self) -> None:
        """Connect to status_changed signal for automatic evaluation. Idempotent."""
        if self._connected:
            return
        status_changed.connect(self._on_status_changed, dispatch_uid=self._DISPATCH_UID)
        self._connected = True

    def disconnect(self) -> None:
        """Disconnect from signal."""
        status_changed.disconnect(dispatch_uid=self._DISPATCH_UID)
        self._connected = False

    async def _on_status_changed(self, sender, **kwargs) -> None:
        """Signal handler: check escalation rules when a status is set."""
        entity_type = kwargs.get("entity_type", "")
        entity_id = kwargs.get("entity_id", 0)
        new_status = kwargs.get("new_status")

        if new_status is None:
            # Status was cleared, not set — no escalation
            return

        # Recursion guard: cascading escalations (warn→mute→ban) are capped
        depth = kwargs.get("_escalation_depth", 0)
        if depth >= self.MAX_DEPTH:
            return

        rules = self._rules.get(entity_type, [])
        if not rules:
            return

        # Pre-load active statuses to avoid N+1 (one query for all rule checks)
        tl = get_timeline()
        active = await tl.active_statuses(entity_type, entity_id)

        for rule in rules:
            if rule.trigger_status != new_status:
                continue
            # Skip if consequence already active (don't double-apply)
            if rule.consequence_status in active:
                continue
            await self._evaluate_rule(entity_type, entity_id, rule, depth)

    async def _evaluate_rule(
        self,
        entity_type: str,
        entity_id: int,
        rule: EscalationRule,
        depth: int = 0,
    ) -> None:
        """Count trigger events started in the window and apply the consequence
        if the threshold is met.

        Every trigger event started in the window counts, ended or not: a
        warning replaced by the next warning was still given. The decision
        runs under the consequence category's key lock — the lock
        ``add_event`` takes for that category — and re-reads whether the
        consequence already holds there, so two trigger events committed at
        once, each seeing the threshold reached, apply the consequence once:
        the second evaluation waits for the first to commit and then finds it.
        """
        tl = get_timeline()
        db = get_db()

        async with db.transaction():
            await locked_key(
                db,
                TIMELINE_LOCK_NAMESPACE,
                entity_type,
                entity_id,
                rule.consequence_category,
            )
            now = await tl._held_now(
                db, entity_type, entity_id, rule.consequence_category
            )
            holding = await tl._current_status_unlocked(
                entity_type, entity_id, rule.consequence_category, at=now, db=db
            )
            if holding is not None and holding.status == rule.consequence_status:
                return
            count = (
                await StatusEvent.objects.using(db)
                .filter(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    status=rule.trigger_status,
                    started_at__gte=now - rule.window,
                )
                .count()
            )
            if count < rule.threshold:
                return
            await tl.add_event(
                entity_type,
                entity_id,
                rule.consequence_category,
                rule.consequence_status,
                reason=rule.consequence_reason
                or (
                    f"Auto-escalation: {count} {rule.trigger_status} "
                    f"events in {rule.window.days} days"
                ),
                expires_in=rule.consequence_expires_in,
                db=db,
                _escalation_depth=depth + 1,
            )


# ── Exports ────────────────────────────────────────────────────────────────

__all__ = [
    "StatusEvent",
    "active_status",
    "StatusRecord",
    "TimelineManager",
    "StatusTimelineMixin",
    "status_changed",
    "get_timeline",
    "set_timeline",
    "EscalationRule",
    "EscalationEngine",
    "escalation_horizon",
    "EVENT_SPAN",
    "TIMELINE_LOCK_NAMESPACE",
]
