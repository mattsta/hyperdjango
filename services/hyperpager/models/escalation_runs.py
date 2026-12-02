"""Escalation runs and the pages they send (plan row B6, I5, I7).

An ``EscalationRun`` is one incident's walk through its service's escalation
policy: it starts when the incident is triggered, pages level 1, and every
level's timeout is a deadline (``hyperdjango.deadlines``) that pages the next
level, round after round, until it is acknowledged or resolved — or, its
rounds exhausted, it pages the fallback and ends EXHAUSTED (I5: never
silently stuck). The run carries the policy as it was when it started
(``plan``), so a run is explained by its own row whatever the policy became.

A ``Page`` is one person paged at one step: who, through which target, at
which instant. Delivering it (channels, contact rules) is rows B7/B8's.

One writer, :mod:`services.hyperpager.escalation_runs`.
"""

from datetime import datetime
from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from hyperdjango.types import JSONValue
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.incidents import Incident

RUNS_WRITER = "services.hyperpager.escalation_runs"
"""The one module that writes escalation runs and pages."""

PAGE_VIA_MAX = 16


class RunState(Enum):
    RUNNING = "running"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"
    EXHAUSTED = "exhausted"
    """Every round paged, then the fallback: nothing more will page."""


class EscalationRun(TenantMixin, TimestampMixin, Model):
    """One incident's run through its policy."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_escalation_runs"
        write_authority = RUNS_WRITER
        indexes = [
            # The running runs (the gauge, the doctor's reading) — never the
            # finished history.
            Index(
                fields=("id",),
                where=f"state = '{RunState.RUNNING.value}'",
                name="idx_hp_escalation_runs_running",
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE", unique=True)
    policy_id: int | None = Field(
        default=None, foreign_key=EscalationPolicy, on_delete="SET NULL", index=True
    )
    policy_version: int = Field(ge=1, big=True)
    plan: dict[str, JSONValue] = Field(default_factory=dict)
    """The policy as the run started with it: ``repeat_count``, ``levels``
    (each ``timeout_minutes`` and ``targets``) and ``fallback``."""
    state: RunState = Field(default=RunState.RUNNING)
    step: int = Field(default=1, ge=1, big=True)
    """The number of the last step paged — the seq of its deadline."""
    level: int = Field(default=1, ge=0)
    """The level the last step paged (0: the fallback)."""
    round: int = Field(default=0, ge=0)
    started_at: datetime = Field()
    ended_at: datetime | None = Field(default=None)


class Page(TenantMixin, TimestampMixin, Model):
    """One person paged at one step of a run."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_pages"
        write_authority = RUNS_WRITER
        unique_together = [("run_id", "step", "user_id")]
        # The doctor's I10 reading: the hour's intake-written pages (row C38).
        indexes = [
            Index(
                fields=("at",),
                name="idx_hp_pages_intake_at",
                where="intake_us IS NOT NULL",
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    run_id: int = Field(foreign_key=EscalationRun, on_delete="CASCADE")
    incident_id: int = Field(foreign_key=Incident, on_delete="CASCADE", index=True)
    step: int = Field(ge=1, big=True)
    level: int = Field(ge=0)
    round: int = Field(ge=0)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    via: str = Field(max_length=PAGE_VIA_MAX)
    """The target kind that reached them: schedule, user or team."""
    target_id: int = Field()
    at: datetime = Field()
    intake_us: int | None = Field(default=None, ge=0, big=True)
    """For a page an event intake wrote: how long that intake had run when
    its first page was written, in microseconds on its own clock (I10, row
    C38); None for a page a later step wrote."""
    decision: dict[str, JSONValue] = Field(default_factory=dict)
    """What the page-stage routing rules decided for this person (plan D23,
    F6): the versions in force, the delivery and the quiet mode, and the rule
    that decided each."""
