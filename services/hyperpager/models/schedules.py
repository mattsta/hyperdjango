"""Schedules — who is on call, as a definition the instant is resolved against.

A schedule is layers stacked by position (a higher position wins where two
layers both have someone on call) with overrides on top. Who is on call at an
instant is a pure function of these rows and the zone rules (plan D5): nothing
here stores "the current on-call person".

Every boundary is a wall time in a named zone resolved "at or after" (D16):
a layer's turns end at its ``LayerHandoff`` minutes of each local day, every
``boundaries_per_turn`` of them (D17); its ``LayerRestriction`` spans say
when in the local week the layer applies at all. Overrides are UTC instants
(D18).

Layers are VERSIONED: a ``ScheduleLayer`` row is one definition of the layer
at one position, in force for ``[valid_from, valid_until)`` — an interval
ledger keyed by ``(schedule_id, position)``, so the database holds exactly one
definition per position at every instant. Editing a layer replaces the row at
an instant; the past keeps the definition it was resolved with, so "who was on
call last Tuesday" never changes after an edit. A version's members, handoffs
and restrictions belong to that version and are written with it.

Every table here is written only by :mod:`services.hyperpager.schedules`,
which also bumps ``Schedule.version`` with every change — the token the
on-call cache keys on (row A5).
"""

from datetime import date
from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from hyperdjango.windows import MINUTES_PER_DAY, MINUTES_PER_WEEK, WINDOW_MAX_SPANS
from services.hyperpager.models.teams import Team

SCHEDULES_WRITER = "services.hyperpager.schedules"
"""The one module that writes every table below (plan §5.1)."""

SCHEDULE_NAME_MAX = 100
SCHEDULE_DESCRIPTION_MAX = 2000
ZONE_KEY_MAX = 64
"""IANA zone keys are well under this; ``civil.zone_info`` decides validity."""

MAX_LAYERS = 16
"""Layer positions per schedule, ``0 .. MAX_LAYERS - 1``."""

MAX_LAYER_MEMBERS = 200
"""Turns in one rotation before it repeats."""

MAX_HANDOFFS_PER_DAY = 24
"""Handoff wall times per local day (hourly shifts at most)."""

MAX_BOUNDARIES_PER_TURN = 366 * MAX_HANDOFFS_PER_DAY
"""A turn spans at most a year of the densest handoff pattern."""

MAX_RESTRICTIONS = WINDOW_MAX_SPANS
"""Restriction spans per layer version — the weekly window's own bound."""

COVERAGE_DAYS_MAX = 366
"""The longest coverage requirement — one horizon the checker lays out whole."""


class Schedule(TenantMixin, TimestampMixin, Model):
    """A named on-call schedule of one organization."""

    class Meta:
        table = "hp_schedules"
        unique_together = [("tenant_id", "name")]
        write_authority = SCHEDULES_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(min_length=1, max_length=SCHEDULE_NAME_MAX)
    description: str = Field(default="", max_length=SCHEDULE_DESCRIPTION_MAX)
    zone: str = Field(min_length=1, max_length=ZONE_KEY_MAX)
    """The zone the schedule is shown in; each layer resolves in its own."""
    team_id: int | None = Field(
        default=None, foreign_key=Team, on_delete="SET NULL", index=True
    )
    version: int = Field(default=1, ge=1, big=True)
    """Raised with every write to the schedule, its layers or its overrides."""
    coverage_days: int = Field(default=0, ge=0, le=COVERAGE_DAYS_MAX)
    """How many days ahead every instant must have somebody on call: 0 is a
    draft (no requirement); once published, every write that would leave a
    gap inside the window is refused (row A4)."""


class ScheduleLayer(TenantMixin, IntervalLedgerMixin, TimestampMixin, Model):
    """One version of the rotation at one position of a schedule."""

    class Meta:
        table = "hp_schedule_layers"
        write_authority = SCHEDULES_WRITER

    class LedgerConfig:
        key = ("schedule_id", "position")

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    schedule_id: int = Field(foreign_key=Schedule, on_delete="CASCADE", index=True)
    position: int = Field(ge=0, le=MAX_LAYERS - 1)
    name: str = Field(default="", max_length=SCHEDULE_NAME_MAX)
    zone: str = Field(min_length=1, max_length=ZONE_KEY_MAX)
    start_date: date = Field()
    """The local date (in ``zone``) whose ``start_index``-th handoff begins turn 0."""
    start_index: int = Field(default=0, ge=0, le=MAX_HANDOFFS_PER_DAY - 1)
    boundaries_per_turn: int = Field(default=1, ge=1, le=MAX_BOUNDARIES_PER_TURN)


class LayerMember(TenantMixin, TimestampMixin, Model):
    """The account taking turn ``position`` of a layer version's rotation."""

    class Meta:
        table = "hp_layer_members"
        unique_together = [("layer_id", "position")]
        write_authority = SCHEDULES_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    layer_id: int = Field(foreign_key=ScheduleLayer, on_delete="CASCADE")
    position: int = Field(ge=0, le=MAX_LAYER_MEMBERS - 1)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)


class LayerHandoff(TenantMixin, TimestampMixin, Model):
    """A minute of each local day at which a layer version's turns may end."""

    class Meta:
        table = "hp_layer_handoffs"
        unique_together = [("layer_id", "minute_of_day")]
        write_authority = SCHEDULES_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    layer_id: int = Field(foreign_key=ScheduleLayer, on_delete="CASCADE")
    minute_of_day: int = Field(ge=0, le=MINUTES_PER_DAY - 1)


class LayerRestriction(TenantMixin, TimestampMixin, Model):
    """One ``[start_minute, end_minute)`` span of the local week the layer
    version applies in; a layer with none applies at every instant. Minutes
    count from Monday 00:00; an end at or before the start wraps the week."""

    class Meta:
        table = "hp_layer_restrictions"
        write_authority = SCHEDULES_WRITER

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    layer_id: int = Field(foreign_key=ScheduleLayer, on_delete="CASCADE", index=True)
    start_minute: int = Field(ge=0, le=MINUTES_PER_WEEK - 1)
    end_minute: int = Field(ge=0, le=MINUTES_PER_WEEK - 1)


class Override(TenantMixin, IntervalLedgerMixin, TimestampMixin, Model):
    """Somebody covering a schedule for ``[valid_from, valid_until)``.

    Keyed by the schedule alone, so two overrides of one schedule never share
    an instant: there is no precedence rule to get wrong, and taking over part
    of an override is an explicit split by the writer (row A6).
    """

    class Meta:
        table = "hp_overrides"
        write_authority = SCHEDULES_WRITER

    class LedgerConfig:
        key = ("schedule_id",)

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    schedule_id: int = Field(foreign_key=Schedule, on_delete="CASCADE", index=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    created_by: int | None = Field(default=None)
