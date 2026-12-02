"""Escalation policies — who an incident pages, in what order (plan row B4).

An ``EscalationPolicy`` is an ordered list of levels: level 1's targets are
paged first, and when nobody acknowledges within its ``timeout_minutes`` the
next level is (row B6); after the last level the policy starts again from
level 1 ``repeat_count`` more times, and once those are exhausted its
FALLBACK is paged (claim I5: an incident never ends silently stuck). The
fallback is stored as the level at position 0; the levels proper are 1..n.

A level's targets are each one of: a schedule (whoever is on call there at
the instant), a user (an account of the organization), a team (its members).
Whether a target reaches a person is decided when it is read — membership is
the platform's and changes under the policy — never from a list stored here
(``services.hyperpager.reachability``).

One writer, :mod:`services.hyperpager.escalation`, replaces a policy's whole
definition in one transaction, raising ``version``, after the reachability
checker found every level reaching somebody over the next days.
"""

from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.constraints import Check
from hyperdjango.enums import Enum
from hyperdjango.expressions import Q
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.models.teams import Team

ESCALATION_WRITER = "services.hyperpager.escalation"
"""The one module that writes escalation policies, their levels and targets."""

POLICY_NAME_MAX = 100
POLICY_DESCRIPTION_MAX = 2000
MAX_LEVELS = 10
MAX_TARGETS_PER_LEVEL = 10
LEVEL_TIMEOUT_MAX_MINUTES = 24 * 60
REPEAT_COUNT_MAX = 9
FALLBACK_POSITION = 0
"""The position the fallback level is stored at; the levels proper are 1..n."""


class TargetKind(Enum):
    """What a level target names."""

    SCHEDULE = "schedule"
    USER = "user"
    TEAM = "team"


class EscalationPolicy(TenantMixin, TimestampMixin, Model):
    """One organization's escalation policy."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_escalation_policies"
        write_authority = ESCALATION_WRITER
        unique_together = [("tenant_id", "name")]

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(min_length=1, max_length=POLICY_NAME_MAX)
    description: str = Field(default="", max_length=POLICY_DESCRIPTION_MAX)
    repeat_count: int = Field(default=0, ge=0, le=REPEAT_COUNT_MAX)
    version: int = Field(default=1, ge=1, big=True)
    """Raised by every write: what a running escalation (row B6) compares
    against the definition it started with."""


class EscalationLevel(TenantMixin, TimestampMixin, Model):
    """One level of a policy (position 0: its fallback)."""

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_escalation_levels"
        write_authority = ESCALATION_WRITER
        unique_together = [("policy_id", "position")]
        constraints = [
            # A level proper waits before the next; the fallback is last.
            Check(
                "hp_escalation_levels_timeout",
                Q(position=FALLBACK_POSITION, timeout_minutes=0)
                | Q(position__gte=1, timeout_minutes__gte=1),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    policy_id: int = Field(foreign_key=EscalationPolicy, on_delete="CASCADE")
    position: int = Field(ge=FALLBACK_POSITION, le=MAX_LEVELS)
    timeout_minutes: int = Field(default=0, ge=0, le=LEVEL_TIMEOUT_MAX_MINUTES)


class EscalationTarget(TenantMixin, TimestampMixin, Model):
    """One target of one level: exactly the column its kind names is set.

    A schedule or team a policy pages cannot be deleted out from under it
    (RESTRICT); an account that is deleted leaves the levels it was on
    (CASCADE), and the reachability check reports what that leaves behind.
    """

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    class Meta:
        table = "hp_escalation_targets"
        write_authority = ESCALATION_WRITER
        constraints = [
            Check(
                "hp_escalation_targets_one_kind",
                Q(
                    kind=TargetKind.SCHEDULE.value,
                    schedule_id__isnull=False,
                    user_id__isnull=True,
                    team_id__isnull=True,
                )
                | Q(
                    kind=TargetKind.USER.value,
                    schedule_id__isnull=True,
                    user_id__isnull=False,
                    team_id__isnull=True,
                )
                | Q(
                    kind=TargetKind.TEAM.value,
                    schedule_id__isnull=True,
                    user_id__isnull=True,
                    team_id__isnull=False,
                ),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    level_id: int = Field(foreign_key=EscalationLevel, on_delete="CASCADE", index=True)
    kind: TargetKind = Field()
    schedule_id: int | None = Field(
        default=None, foreign_key=Schedule, on_delete="RESTRICT", index=True
    )
    user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="CASCADE", index=True
    )
    team_id: int | None = Field(
        default=None, foreign_key=Team, on_delete="RESTRICT", index=True
    )
