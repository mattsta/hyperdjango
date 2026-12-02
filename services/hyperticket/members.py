"""Who the caller is inside this helpdesk — one reading, used everywhere.

An agent and a portal customer are both the same thing to the platform: a
:class:`~hyperdjango.auth.user.User` with an active
:class:`~hyperdjango.orgs.Membership` in an organization and a set of roles
granted inside it. What separates them is a role name — ``agent`` versus
``customer`` — and nothing else.

:class:`Member` is that reading, assembled once per request from state the
session already carries:

- the account and the roles come from the session, materialized at login by the
  organizations layer, so no query is needed to know who this is or what they
  may do;
- the organization comes from the tenant context the membership-verified
  resolver established, so it is never a value the client chose;
- only the helpdesk's own display fields (:class:`MemberProfile`) cost a query,
  and only on the pages that show them.

The tenant re-checks the handlers used to repeat — "is this agent really in
this tenant" — are gone with the table that made them necessary: the resolver
will not scope a request to an organization the caller does not belong to, so
by the time a handler runs there is nothing left to re-verify.

Usage:
    from services.hyperticket.members import require_agent, staff_roster

    agent = await require_agent(request)      # Member, or a guard denial
    roster = await staff_roster(org_id)
"""

from dataclasses import dataclass

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.profiles import profile_for
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.orgs import current_org, roles_in

# "Which roles does this caller hold in that organization" is a question about
# how the platform materializes a session, and the platform answers it: the
# active organization's roles are already a frozenset and any other membership
# reads its own entry. This service had a byte-for-byte copy of that answer,
# which is one place for the rule to be corrected and two places for it to be
# wrong.
from hyperdjango.orgs import role_holders as org_role_holders
from hyperdjango.orgs.roles import register_org_role, roles_in_org
from hyperdjango.orgs.service import ensure_org_roles

from .models import (
    AGENT_ROLE,
    CUSTOMER_ROLE,
    STAFF_ROLES,
    AgentRole,
    MemberProfile,
    role_of,
)

# The roles a ticketing product adds to the organization layer's own
# ``owner``/``admin``/``member``/``billing``, declared to its role catalog with
# the rank that decides who may confer them: an admin (50) appoints team leads
# and agents, a team lead (40) appoints agents, and nobody below an admin can
# make a member an admin. Declared at import so the catalog holds them before
# any organization is written.
ORG_ROLE_RANKS: frozendict[str, int] = frozendict(
    {"team_lead": 40, AGENT_ROLE: 30, CUSTOMER_ROLE: 10}
)
for _name, _rank in ORG_ROLE_RANKS.items():
    register_org_role(_name, rank=_rank)


async def ensure_role_templates(db=None) -> None:
    """Create the role templates this helpdesk grants inside organizations.

    The organizations layer seeds its own ``owner``/``admin``/``member``/
    ``billing`` templates; these are the ones a ticketing product adds —
    ``team_lead``, ``agent``, ``customer`` — registered with the layer's role
    catalog above. They are GLOBAL groups for the same reason the framework's
    are: a role template is shared, and a grant carries the organization id, so
    one template serves every organization and an ``agent`` in Acme is not an
    ``agent`` in Globex. The catalog marks them organization roles, so a grant
    of one is honored only inside an organization.

    Idempotent; run from startup and from the seed.
    """
    await ensure_org_roles(db if db is not None else get_db())


@dataclass(slots=True, frozen=True)
class Member:
    """One person acting inside one organization.

    Attributes:
        id: The member's user id — the identity every ``*_user_id`` column and
            every ticket assignment points at.
        tenant_id: The organization this membership is in, and the scope every
            query in the request already runs under.
        email: The account's address.
        display_name: What the helpdesk shows, falling back to the address.
        roles: Every role held inside this organization.
        role: The most senior helpdesk role, or None for a portal customer.
        max_concurrent_tickets: The routing ceiling for an agent.
        is_verified: Whether a portal customer confirmed their address.
    """

    id: int
    tenant_id: int
    email: str
    display_name: str
    roles: frozenset[str]
    role: AgentRole | None
    max_concurrent_tickets: int = 25
    is_verified: bool = False

    @property
    def is_agent(self) -> bool:
        """True when this member is staff rather than a portal customer."""
        return AGENT_ROLE in self.roles

    @property
    def is_customer(self) -> bool:
        """True when this member reaches the portal."""
        return CUSTOMER_ROLE in self.roles

    def has_role(self, role: str) -> bool:
        """O(1) role check inside this organization."""
        return role in self.roles


async def current_member(request) -> Member | None:
    """The caller as a member of the request's organization, or None.

    None means "this request is not an authenticated member of an
    organization": not signed in, or signed in with no organization resolved.
    Which roles that member holds is the caller's next question, not this
    function's — both portals go through here so there is one assembly.
    """
    user = request.user
    if user is None or not user.is_authenticated:
        return None
    org = current_org()
    if org is None:
        return None
    user_id = user.id
    if user_id is None:
        return None

    roles = roles_in(user, org.tenant_id)
    if not roles:
        return None

    # Read once per request: the guard, the handler and the helpers it calls
    # all ask for the same row.
    profile = await profile_for(request, MemberProfile)
    return Member(
        id=user_id,
        tenant_id=org.tenant_id,
        email=user.email,
        display_name=shown_name(profile, user.email),
        roles=roles,
        role=role_of(roles),
        max_concurrent_tickets=25
        if profile is None
        else profile.max_concurrent_tickets,
        is_verified=False if profile is None else profile.is_verified,
    )


def shown_name(profile: MemberProfile | None, fallback: str) -> str:
    """A member's shown name: their profile's, else their address."""
    if profile is not None and profile.display_name:
        return profile.display_name
    return fallback


# ── Rosters ──────────────────────────────────────────────────────────────────


async def role_holders(org_id: int, role: str, db=None) -> set[int]:
    """User ids holding ``role`` inside ``org_id``, restricted to active members.

    A role grant on a suspended membership grants nothing, which is the same
    rule the organizations layer applies to ownership. The organizations layer
    answers it (``hyperdjango.orgs.role_holders``) in two statements whatever
    the headcount, and counts an organization-owned role of the same name, so
    the roster, the seat count and the routing candidates all agree with the
    layer's own seat accounting.
    """
    conn = db if db is not None else get_db()
    return await org_role_holders(conn, org_id, role)


async def agent_count(org_id: int, db=None) -> int:
    """How many agent seats the organization currently occupies.

    The number the plan's agent seats are checked against. Portal customers are
    members too and are deliberately not counted: a helpdesk pays for the staff
    it employs, not for the people it serves.
    """
    return len(await role_holders(org_id, AGENT_ROLE, db=db))


async def staff_roster(org_id: int, db=None) -> list[Member]:
    """Every active agent in the organization, with profile and roles.

    Three queries regardless of headcount: the role grants, the accounts, the
    profiles.
    """
    conn = db if db is not None else get_db()
    user_ids = await role_holders(org_id, AGENT_ROLE, db=conn)
    return await members_by_id(org_id, user_ids, db=conn)


async def members_by_id(org_id: int, user_ids: set[int], db=None) -> list[Member]:
    """Load a set of members of one organization, ordered by user id.

    Ids that are not members of ``org_id`` are dropped rather than rendered as
    a blank row — the caller is asking for members, and a stale assignment
    pointing at somebody who left is not one.
    """
    if not user_ids:
        return []
    conn = db if db is not None else get_db()
    ordered = sorted(user_ids)
    users = await User.objects.using(conn).filter(id__in=ordered).all()
    profiles = await MemberProfile.objects.filter(user_id__in=ordered).all()
    by_user = {p.user_id: p for p in profiles}
    checker = PermissionChecker(conn)

    members: list[Member] = []
    for user in sorted(users, key=lambda u: u.id):
        roles = await roles_in_org(checker, user.id, org_id)
        profile = by_user.get(user.id)
        members.append(
            Member(
                id=user.id,
                tenant_id=org_id,
                email=user.email,
                display_name=shown_name(profile, user.email),
                roles=roles,
                role=role_of(roles),
                max_concurrent_tickets=(
                    25 if profile is None else profile.max_concurrent_tickets
                ),
                is_verified=False if profile is None else profile.is_verified,
            )
        )
    return members


async def member_named(org_id: int, display_name: str, db=None) -> Member | None:
    """One member of the organization by the name the helpdesk shows.

    What an ``@mention`` resolves against.
    """
    profile = await MemberProfile.objects.filter(display_name=display_name).first()
    if profile is None:
        return None
    found = await members_by_id(org_id, {profile.user_id}, db=db)
    return found[0] if found else None


async def customers_of(org_id: int, db=None) -> list[Member]:
    """Every portal customer of the organization."""
    conn = db if db is not None else get_db()
    user_ids = await role_holders(org_id, CUSTOMER_ROLE, db=conn)
    return await members_by_id(org_id, user_ids, db=conn)


async def is_staff_member(org_id: int, user_id: int, db=None) -> bool:
    """Whether ``user_id`` holds any staff role inside ``org_id``."""
    conn = db if db is not None else get_db()
    checker = PermissionChecker(conn)
    names = await roles_in_org(checker, user_id, org_id)
    return bool(names.intersection(STAFF_ROLES))
