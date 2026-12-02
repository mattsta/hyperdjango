"""Teams — the sub-organization grouping inside one helpdesk.

A :class:`Team` is a queue or a department: a grouping *below* the
organization, which is why it stays HyperTicket's own model rather than
becoming a second membership authority. Who belongs to an organization at all,
and with what rights, is answered by ``hyperdjango.orgs``; a team says which of
those members work a particular queue.

Both junction tables key on the member's user id, the same identity the
organization membership uses, so a team can never reference somebody the
organization does not know.

Usage:
    from services.hyperticket.models import Team, TeamMembership

    await TeamMembership.objects.create(team_id=team.id, user_id=user.id)
"""

from hyperdjango.auth.user import User
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.tenancy import TenantMixin


class Team(TenantMixin, TimestampMixin, Model):
    """Department or queue that groups an organization's agents."""

    class Meta:
        table = "ht_teams"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    slug: str = Field()
    description: str = Field(default="")
    lead_user_id: int = Field(default=0)  # member user id (0 = no lead)
    is_active: bool = Field(default=True)


class TeamMembership(TenantMixin, TimestampMixin, Model):
    """A member's place in a team. One member may work several queues."""

    class Meta:
        table = "ht_team_memberships"
        indexes = [
            Index(fields=("tenant_id", "team_id", "user_id"), unique=True),
        ]

    id: int = Field(primary_key=True, auto=True)
    team_id: int = Field(foreign_key=Team)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    is_primary: bool = Field(default=False)  # the member's home queue


class AgentSkill(TenantMixin, TimestampMixin, Model):
    """A member's proficiency on a skill tag, for skill-based routing."""

    class Meta:
        table = "ht_agent_skills"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    skill_tag: str = Field()  # matches Tag.name for routing
    proficiency: int = Field(default=3)  # 1-5 scale
