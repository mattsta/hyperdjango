"""Teams — the groups of responders an organization pages as one.

A team is an organization's own grouping of its members (Platform, Payments,
Database). Membership of a TEAM is HyperPager's; membership of the
ORGANIZATION is the platform's, and a team can only name accounts that are
active members of the organization it belongs to (the writer checks it with
``OrgService.active_members``).
"""

from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin

CATALOG_WRITER = "services.hyperpager.catalog"
"""The one module that writes services, teams and team members."""

TEAM_NAME_MAX = 100
TEAM_DESCRIPTION_MAX = 2000


class TeamRole(Enum):
    """What a person is to a team: a responder, or the one who runs it."""

    MEMBER = "member"
    MANAGER = "manager"


class Team(TenantMixin, TimestampMixin, Model):
    """A named group of an organization's responders."""

    class Meta:
        table = "hp_teams"
        write_authority = CATALOG_WRITER
        unique_together = [("tenant_id", "name")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(min_length=1, max_length=TEAM_NAME_MAX)
    description: str = Field(default="", max_length=TEAM_DESCRIPTION_MAX)


class TeamMember(TenantMixin, TimestampMixin, Model):
    """One account's place on one team."""

    class Meta:
        table = "hp_team_members"
        write_authority = CATALOG_WRITER
        unique_together = [("team_id", "user_id")]

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    team_id: int = Field(foreign_key=Team, on_delete="CASCADE")
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    role: TeamRole = Field(default=TeamRole.MEMBER)
