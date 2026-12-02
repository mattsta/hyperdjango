"""Who works in a helpdesk, and what the helpdesk knows about them.

Identity, credentials and membership are the framework's:
:class:`hyperdjango.auth.user.User` is the account,
:class:`hyperdjango.orgs.Membership` says which organizations it belongs to and
in what state, and RBAC role grants scoped to an organization say what it may do
there. HyperTicket declares no user table and no password column.

What is left is the helpdesk's own view of a member — the name shown on a
ticket, the avatar, how many tickets an agent may hold at once, whether a
portal customer confirmed their address. That is :class:`MemberProfile`: one
row per (organization, user), scoped by ``TenantMixin`` like every other row in
the product, so the same account contracted to two organizations carries a
different profile in each.

The role vocabulary lives here too. :data:`ROLE_TEMPLATES` maps each helpdesk
role to the set of role names a member holding it is granted inside an
organization, which is what makes ``Require.org_role("agent")`` pass for a
team lead and an admin without any precedence table: seniority is expressed by
granting the junior roles as well, so every check stays an O(1) set lookup
against the session.

Usage:
    from services.hyperticket.models import AgentRole, MemberProfile, ROLE_TEMPLATES

    await orgs.add_member(actor, org, user, roles=ROLE_TEMPLATES[AgentRole.AGENT])
    profile = await MemberProfile.objects.filter(user_id=user.id).first()
"""

from hyperdjango.auth.profiles import OrgProfileMixin
from hyperdjango.enums import Enum
from hyperdjango.models import Field, Index, Model
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.tenancy import TenantMixin
from hyperdjango.types import JSONValue


class AgentRole(Enum):
    """What an agent is inside one organization."""

    ADMIN = "admin"
    TEAM_LEAD = "team_lead"
    AGENT = "agent"


AGENT_ROLE = AgentRole.AGENT.value
"""Every member of staff holds this role; the portal customer does not."""

CUSTOMER_ROLE = "customer"
"""The role a portal customer holds: a member of the organization who may reach
the portal and nothing else."""

ROLE_TEMPLATES: frozendict[AgentRole, tuple[str, ...]] = frozendict(
    {
        AgentRole.ADMIN: ("admin", "team_lead", "agent"),
        AgentRole.TEAM_LEAD: ("team_lead", "agent"),
        AgentRole.AGENT: ("agent",),
    }
)
"""Helpdesk role → the organization roles a member holding it is granted.

Seniority is granted, not inferred: an admin literally holds ``agent``, so an
agent-level route admits them without consulting a precedence table.
"""

STAFF_ROLES: tuple[str, ...] = ("admin", "team_lead", "agent")
"""Every role that makes a member staff rather than a portal customer."""

ROLE_NAMES: tuple[str, ...] = (*STAFF_ROLES, CUSTOMER_ROLE)
"""Every role name this service grants, created as a role template at startup."""


def role_of(roles: frozenset[str] | set[str] | tuple[str, ...]) -> AgentRole | None:
    """The most senior helpdesk role in ``roles``, or None for a non-agent.

    One reading of a role set, so the display on a roster page and the decision
    on a route can never disagree about what somebody is.
    """
    for role in (AgentRole.ADMIN, AgentRole.TEAM_LEAD, AgentRole.AGENT):
        if role.value in roles:
            return role
    return None


class MemberProfile(TenantMixin, OrgProfileMixin, IDMixin, Model):
    """One member's working profile inside one organization.

    Carries no identity and no authorization: the account is
    :class:`~hyperdjango.auth.user.User`, membership is the framework's, and the
    roles are RBAC grants. Everything here is the helpdesk's own view of a
    person, which is why it is organization-scoped rather than global.

    ``IDMixin`` keeps the opaque public identifier the UI exposes, so a member
    id is never a guessable integer in a URL.
    """

    class Meta:
        table = "ht_member_profiles"
        indexes = [
            Index(fields=("tenant_id", "user_id"), unique=True),
        ]

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "9QkXvF3Rp7xhYZcW4jm8nGrTBqC2Ds6N"
        offset = 10000

    id: int = Field(primary_key=True, auto=True)
    display_name: str = Field(default="")
    avatar_url: str = Field(default="")
    # Agents only: the ceiling skill-based routing respects.
    max_concurrent_tickets: int = Field(default=25)
    # Portal customers only: whether the address on the account was confirmed.
    is_verified: bool = Field(default=False)
    # Custom per-member data.
    metadata: dict[str, JSONValue] = Field(default_factory=dict)
