"""What a request acts as inside an organization.

A request carries exactly one :class:`OrgPrincipal` when it was authenticated
by an organization-owned API key: the organization the key belongs to, the user
who created it, the scopes the key grants and the roles that user holds in that
organization. The organization resolver and the guard requirements read it
instead of re-deriving the caller's organization from a client-supplied header,
which is what makes an API-key request fail closed the same way a session
request does.

It is also the request's IDENTITY. ``OrgAPIKeyAuth`` assigns it to
``request.user`` as well as to ``request.api_principal``, so the principal
exposes the whole platform principal surface — ``id``, ``username``,
``is_authenticated``, ``groups``, ``in_group``, ``has_perm``, ``org_id``,
``org_roles`` — that ``User``, ``SessionUser`` and ``AnonymousUser`` expose.
Without that, one key-authenticated request got four different answers to "who
is this": the guard admitted it, the REST permission classes refused it as
anonymous, and the readers that attribute work to somebody had to re-derive an
identity from the header themselves. There is one principal now, and every
reader reads it.

What the surface deliberately answers NO to is as much of the contract as what
it answers yes to. A key holds no platform-global RBAC groups and no global
permissions, so ``in_group`` and ``has_perm`` are False and ``is_staff`` and
``is_superuser`` are False: a key whose creating member is an "admin" inside one
organization must not pass a platform admin gate. Its authority is bounded by
``org_roles`` and ``scopes``, inside ``org_id``, and by nothing else.

It is a frozen, slotted dataclass so it can be built once per request, shared
across the middleware chain without defensive copying, and never mutated by a
handler into a claim nobody verified.

``via`` records how the principal was established — ``PrincipalVia.API_KEY``
for a member's key presented on the request, ``PrincipalVia.SERVICE`` for an
organization-owned key no member holds, ``PrincipalVia.SESSION`` for one
materialized from the session — so an audit trail and a scope gate can tell a
machine caller from a human one without inspecting the request again. Every
other principal type answers ``via`` too, which is what lets a reader ask
``request.user.via`` and never look at ``request.api_principal``.

Usage:
    from hyperdjango.orgs import OrgPrincipal

    principal = request.api_principal
    if principal is not None and "write" in principal.scopes:
        ...
"""

import re
from dataclasses import dataclass, field

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import MembershipEntry, PrincipalVia, SessionUser, User
from hyperdjango.guard.principals import register_principal_type
from hyperdjango.identity import has_scope
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.orgs.roles import OPERATOR_PERMISSIONS


@dataclass(slots=True, frozen=True, init=False)
class OrgPrincipal:
    """The organization identity a request acts as.

    Attributes:
        org_id: The organization the caller acts inside — the tenant id.
        user_id: The creating user for an API key; None for a key that belongs
            to the organization itself rather than to any member.
        scopes: Parsed scope names granted by the key (see
            ``hyperdjango.identity.parse_scopes``). ``{"*"}`` grants everything.
        via: How the principal was established: ``SESSION``, ``API_KEY`` (a
            member's key) or ``SERVICE`` (an organization-owned key).
        org_roles: The creating user's role names inside ``org_id``. Empty when
            the key has no creating user or the user holds no role there.
        org_slug: The organization's URL-safe name, when the credential
            resolution loaded it. Empty otherwise — a membership is addressed
            by ``org_id`` here, and the slug is a label.
        org_name: The organization's display name, on the same terms.
        org_permissions: The permissions the acting member holds inside
            ``org_id`` right now (both ``model.codename`` and bare forms). For a
            key, its creator's: a key never exceeds the member it acts as.
            Empty for a key the organization owns without a service role,
            which therefore passes no permission check; a service account's
            role's permissions for one with a role.
        key_id: The API key that established the principal; None for a
            session.
        key_table: The table of the key ``key_id`` names — the organization
            key's, or a resource key's (:mod:`hyperdjango.orgs.resource_keys`),
            whose ids are their own; empty for a session.

    One is built for every key-authenticated request and every
    ``current_principal`` call, so the constructor is written out: the
    generated one of a frozen dataclass reached ``object.__setattr__``
    through a closure cell once per field, and a shared cell does not
    parallelise.
    """

    org_id: int
    user_id: int | None
    scopes: frozenset[str]
    via: PrincipalVia
    org_roles: frozenset[str] = frozenset()
    org_slug: str = ""
    org_name: str = ""
    org_permissions: frozenset[str] = frozenset()
    key_id: int | None = None
    key_table: str = ""
    #: The one-entry membership tuple :attr:`orgs` answers, built on its first
    #: read and kept. Not a field of the principal's identity: excluded from
    #: comparison, hashing and the repr.
    _orgs: tuple[MembershipEntry, ...] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def __init__(
        self,
        org_id: int,
        user_id: int | None,
        scopes: frozenset[str],
        via: PrincipalVia,
        org_roles: frozenset[str] = frozenset(),
        org_slug: str = "",
        org_name: str = "",
        org_permissions: frozenset[str] = frozenset(),
        key_id: int | None = None,
        key_table: str = "",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "org_id", org_id)
        object_setattr(self, "user_id", user_id)
        object_setattr(self, "scopes", scopes)
        object_setattr(self, "via", via)
        object_setattr(self, "org_roles", org_roles)
        object_setattr(self, "org_slug", org_slug)
        object_setattr(self, "org_name", org_name)
        object_setattr(self, "org_permissions", org_permissions)
        object_setattr(self, "key_id", key_id)
        object_setattr(self, "key_table", key_table)
        object_setattr(self, "_orgs", None)

    # ── The platform principal surface ───────────────────────────────────
    #
    # Mirrors ``User``/``SessionUser``/``AnonymousUser`` so that assigning a
    # principal to ``request.user`` needs no reader to branch on type. Every
    # member below is derived from the five fields above — the principal is
    # its own authority and looks nothing up.

    @property
    def id(self) -> int | None:
        """The creating member's id, or None for a key owned by the org."""
        return self.user_id

    @property
    def pk(self) -> int | None:
        return self.user_id

    @property
    def username(self) -> str:
        """A stable, bounded label for logs and per-caller keys.

        It names how the caller authenticated and inside which organization,
        never any part of the credential, so it is safe in a log line and safe
        as a rate-limit key component.
        """
        if self.user_id is None:
            return f"{self.via}:org{self.org_id}"
        return f"{self.via}:org{self.org_id}:user{self.user_id}"

    @property
    def email(self) -> str:
        return ""

    @property
    def first_name(self) -> str:
        return ""

    @property
    def last_name(self) -> str:
        return ""

    @property
    def full_name(self) -> str:
        return ""

    @property
    def last_login(self) -> None:
        return None

    @property
    def is_active(self) -> bool:
        """True by construction: an inactive key or organization is refused at
        authentication and never becomes a principal."""
        return True

    @property
    def is_authenticated(self) -> bool:
        """True by construction. A principal exists only for a credential the
        authentication layer accepted, so a reader that admits this request and
        a reader that refuses it as anonymous cannot both be right."""
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    @property
    def is_staff(self) -> bool:
        """False: an organization role is not a platform group."""
        return False

    @property
    def is_superuser(self) -> bool:
        """False: an organization role is not a platform group."""
        return False

    @property
    def groups(self) -> frozenset[str]:
        """Empty: a key grants membership of no platform-global RBAC group."""
        return frozenset()

    @property
    def permissions(self) -> frozenset[str]:
        """Empty: a key grants no platform-global permission."""
        return frozenset()

    @property
    def orgs(self) -> tuple[MembershipEntry, ...]:
        """The one membership this principal acts under.

        A principal acts inside exactly one organization, so the tuple holds
        exactly one entry, and it is the same :class:`MembershipEntry` every
        other principal answers with. It used to be a raw dict of ``id`` and
        ``roles``, which is the session's WIRE form rather than the shape a
        reader is handed: every walker of a user's organizations reads
        ``entry.id`` and ``entry.roles``, so the one that reached a key
        principal — the admin's organization switcher, which calls
        ``to_session()`` on each — raised an attribute error on a dict instead
        of rendering the caller's own organization.

        ``default`` is True because this membership is the only one there is:
        the principal cannot act anywhere else, so it is trivially the one it
        defaults into.

        Built on the first read and kept, so every read answers the same tuple
        — the shape ``SessionUser.orgs`` has. Building it in the constructor
        would charge every request for an answer almost none of them ask for.
        Two threads racing on the first read of one principal would each build
        an equal tuple and store one; a principal belongs to one request.
        """
        orgs = self._orgs
        if orgs is None:
            orgs = (
                MembershipEntry(
                    id=self.org_id,
                    slug=self.org_slug,
                    name=self.org_name,
                    default=True,
                    roles=self.org_roles,
                ),
            )
            object_setattr(self, "_orgs", orgs)
        return orgs

    def org_entry(self, org_id: int) -> MembershipEntry | None:
        """The one membership, when ``org_id`` is the organization it acts in.

        The same question ``SessionUser.org_entry`` answers, for the principal
        standing as a request's identity: a key belongs to exactly one
        organization and is a member of no other.
        """
        if org_id == self.org_id:
            return self.orgs[0]
        return None

    def in_group(self, group_name: str) -> bool:
        """False: see :attr:`groups`."""
        return False

    def in_org_role(self, role: str) -> bool:
        """Whether the principal holds ``role`` inside its organization."""
        return role in self.org_roles

    def has_org_perm(self, perm: str) -> bool:
        """Whether the principal may exercise ``perm`` inside its organization.

        Both halves must agree: the acting member holds ``perm`` there
        (:attr:`org_permissions`), and the scopes grant it — the wildcard, or
        the permission named as a scope. A key's scopes narrow its creator's
        authority; they never widen it. This is the rule
        ``Require.org_permission`` applies to a principal.
        """
        return perm in self.org_permissions and has_scope(self.scopes, perm)

    def has_perm(self, perm: str) -> bool:
        """False: see :attr:`permissions`."""
        return False

    def has_perms(self, perm_list: list[str]) -> bool:
        return all(self.has_perm(p) for p in perm_list)

    def get(self, key: str, default: object = None) -> object:
        """Dict-like read for non-standard session keys, as the user types
        expose. A principal carries no session, so there is nothing to find."""
        return default

    def __str__(self) -> str:
        return self.username


@dataclass(slots=True, frozen=True, init=False)
class ServiceActor:
    """A service account acting on the write authority: an organization-owned
    API key and the organization role it was minted to act as.

    The actor :class:`~hyperdjango.orgs.service.OrgService` authorizes when a
    route is called with such a key. Its authority is bounded twice and never
    unbounded: the role's permissions in its one organization
    (``permissions``, what the key middleware resolved), and — at the route —
    the key's scopes. It is nobody: no user id, no membership, never a
    superuser or an operator, never an owner, and it mints no keys and defines
    no roles; the audit trail names it by ``username``.
    """

    org_id: int
    key_id: int
    role: str
    permissions: frozenset[str]
    key_name: str = ""

    def __init__(
        self,
        org_id: int,
        key_id: int,
        role: str,
        permissions: frozenset[str],
        key_name: str = "",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: one
        is built per request a service key makes to the write authority."""
        object_setattr(self, "org_id", org_id)
        object_setattr(self, "key_id", key_id)
        object_setattr(self, "role", role)
        object_setattr(self, "permissions", permissions)
        object_setattr(self, "key_name", key_name)

    @property
    def id(self) -> None:
        """No user: a service account is not a person."""
        return None

    @property
    def username(self) -> str:
        """The label the audit trail records it by."""
        return f"service:org{self.org_id}:key{self.key_id}"

    @property
    def display_name(self) -> str:
        """How an invitee is shown who sent their invitation."""
        return self.key_name or self.username

    @property
    def is_superuser(self) -> bool:
        return False

    @classmethod
    def from_principal(cls, principal: OrgPrincipal) -> ServiceActor | None:
        """The service actor a key principal is, or None when it is not one
        (a member's key, or an organization key minted without a role)."""
        if principal.user_id is not None or principal.key_id is None:
            return None
        if not principal.org_roles:
            return None
        (role,) = tuple(principal.org_roles)
        return cls(
            org_id=principal.org_id,
            key_id=principal.key_id,
            role=role,
            permissions=principal.org_permissions,
        )


#: A system actor's name: a short lowercase label, so ``system:<name>`` in the
#: audit trail is readable and bounded.
_SYSTEM_NAME = immortal(re.compile(r"[a-z][a-z0-9_.-]{0,62}\Z"))


@dataclass(slots=True, frozen=True)
class SystemActor:
    """A part of the platform acting on the write authority in its own name.

    A billing adapter moving a subscription after a payment webhook, the
    operator's command line, a provisioning job, the purge of organizations
    whose deletion grace has run out: none of them is a person, and none
    should have to borrow one's account to be authorized — a borrowed account
    makes the audit trail name somebody who did nothing, and ends the
    integration the day that person leaves.

    Its authority is exactly ``permissions``, and only OPERATOR permissions
    (:data:`~hyperdjango.orgs.roles.OPERATOR_PERMISSIONS`) may be given: a
    system actor acts over organizations, never inside one as a member, so an
    organization permission would mean nothing and is refused at construction.
    ``organization.operate`` is the platform operator's authority and carries
    what a site superuser may do to an organization (administer it, take it out
    of service, move its ownership); ``subscription.admin`` is the billing
    adapter's. The audit trail records it as ``system:<name>``.

    It is built by code the deployment runs — never from a request — so it
    carries no credential.
    """

    name: str
    permissions: frozenset[str]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _SYSTEM_NAME.match(self.name):
            raise ValueError(
                f"SystemActor name must be 1-63 lowercase letters, digits, '_', "
                f"'.' or '-', starting with a letter; got {self.name!r}"
            )
        if not isinstance(self.permissions, frozenset) or not self.permissions:
            raise ValueError(
                f"SystemActor({self.name!r}).permissions must be a non-empty "
                f"frozenset of operator permissions"
            )
        foreign = sorted(p for p in self.permissions if p not in OPERATOR_PERMISSIONS)
        if foreign:
            raise ValueError(
                f"SystemActor({self.name!r}) may hold only operator permissions "
                f"{sorted(OPERATOR_PERMISSIONS)}; {foreign} are not"
            )

    @property
    def id(self) -> None:
        """No user: a system actor is not a person."""
        return None

    @property
    def username(self) -> str:
        """The label the audit trail records it by."""
        return f"system:{self.name}"

    @property
    def display_name(self) -> str:
        """How an invitee is shown who sent their invitation."""
        return self.username

    @property
    def is_superuser(self) -> bool:
        return False

    def holds(self, perm: str) -> bool:
        """Whether this actor was given the operator permission ``perm``."""
        return perm in self.permissions


def roles_in(user, org_id: int) -> frozenset[str]:
    """The caller's roles inside ``org_id``.

    The active organization's roles are already materialized as a frozenset.
    For any other membership the roles come from that membership's own entry,
    which is what makes a per-request organization claim role-correct without a
    session rewrite. Both carry the user's global roles as well as the
    organization's own, so the same role answers the same way whichever
    membership the request names.

    The entry is found by id in the index the session decoded once, so the
    cost does not grow with the number of memberships.

    Both sides are frozensets the session decoded once, so the answer does not
    depend on which container the session store round-tripped the roles
    through: a store that hands back a tuple where JSON hands back a list
    grants the same roles rather than none of them.
    """
    if user.org_id == org_id:
        return user.org_roles
    entry = user.org_entry(org_id)
    return frozenset() if entry is None else entry.roles


#: How a principal established itself, as the actor of an activity event.
_ACTOR_VIA: frozendict[PrincipalVia, ActorVia] = frozendict(
    {
        PrincipalVia.SESSION: ActorVia.SESSION,
        PrincipalVia.API_KEY: ActorVia.API_KEY,
        PrincipalVia.SERVICE: ActorVia.SERVICE,
        PrincipalVia.ANONYMOUS: ActorVia.SYSTEM,
    }
)

#: Every shape the organization service is handed an actor in.
type OrgActor = User | SessionUser | OrgPrincipal | ServiceActor | SystemActor | int


def audit_actor(actor: OrgActor | None) -> Actor | None:
    """``actor`` as the activity trail records it (``hyperdjango.audit``).

    A system actor is nobody acting as the platform (``via=system``), a
    service account nobody acting as its organization's key
    (``via=service``), each under its label (``system:billing``,
    ``service:org7:key3``); a person is their account, established as their
    principal says (``via``) — an account loaded by id, or given as one, is
    the account a session loads. None (no actor named) stays None.
    """
    match actor:
        case None:
            return None
        case SystemActor():
            return Actor(id=None, via=ActorVia.SYSTEM, username=actor.username)
        case ServiceActor():
            return Actor(id=None, via=ActorVia.SERVICE, username=actor.username)
        case int():
            return Actor(id=actor, via=ActorVia.SESSION)
        case OrgPrincipal() if actor.user_id is None:
            return Actor(id=None, via=ActorVia.SERVICE, username=actor.username)
        case OrgPrincipal():
            # The member who minted the key; the trail snapshots their name.
            return Actor(id=actor.user_id, via=_ACTOR_VIA[actor.via])
        case _:
            return Actor(
                id=actor.id, via=_ACTOR_VIA[actor.via], username=actor.username
            )


# Declared to the guard so a chain handed a key principal evaluates it instead
# of refusing a type it does not recognise. Registration happens at import,
# which is necessarily before a request can carry one: only this package builds
# them, and it cannot do so without importing this module.
register_principal_type(OrgPrincipal, "an organization API-key principal")

# Built on the request path (a principal per key request and per
# current_principal call, a service actor per service-key write) and
# type-tested by the guard's principal check; the principal's properties are
# reached by name on every guard evaluation.
for _principal_class in (OrgPrincipal, ServiceActor):
    pin_class(_principal_class)

del _principal_class


__all__ = [
    "OrgActor",
    "OrgPrincipal",
    "ServiceActor",
    "SystemActor",
    "audit_actor",
    "roles_in",
]
