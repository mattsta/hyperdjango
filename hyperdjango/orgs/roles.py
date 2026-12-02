"""The organization role catalog — which roles exist inside an organization.

A role inside an organization is not just a group name. It has a RANK, and the
rank is what decides who may confer it: an actor may grant, revoke or invite
only roles at or below the highest rank they hold in that organization, and may
act on another member only when that member's rank does not exceed theirs. The
``owner`` role holds the top rank alone, so only an owner confers ownership (or
:meth:`~hyperdjango.orgs.service.OrgService.transfer_ownership` hands it over).

The catalog is also the organization's VOCABULARY. Only a role in it may be
granted inside an organization: the four seeded templates below plus any role
an application registers with :func:`register_org_role`. Any other group — a
platform role such as ``staff`` or ``superuser``, or an application's global
role that was never declared for organizations — is refused by name, so an
organization administrator cannot hand out site-wide groups scoped to their
organization.

The catalog is code; the database carries its projection.
:func:`~hyperdjango.orgs.service.ensure_org_roles` creates one global group per
catalog role and writes the role's rank into ``Group.org_rank``. A group whose
``org_rank`` is set is an ORGANIZATION role: it is granted inside an
organization only, and a grant of it with no organization scope grants nothing
(the permission checker leaves such grants out of every scope it resolves).

An organization role has a group identity of its own. The ``admin`` template is
stored as the group ``org:admin`` (:func:`role_group_name`), never as ``admin``,
so a deployment's own site-wide ``admin`` group — the platform's convention for
a site administrator, ``Require.role("admin")`` — is a different row that
installing organizations leaves exactly as it was. Clients never see the
namespace: routes, sessions (``org_roles``), ``Require.org_role("admin")``, the
CLI and the admin all speak the catalog name (:func:`role_of_group` maps a
group back). And inside an organization a catalog name means the organization
role only: a site-wide platform group that happens to share the name does not
answer ``Require.org_role`` for it (:func:`org_role_set`).

An organization may also own roles of its own — a group created in its scope
(``TenantKey.org(org_id)``: the organization kind and its id), an ``org_rank`` and a :func:`role_group_name` — which take
precedence over the template of the same name inside that organization.

Usage:
    from hyperdjango.orgs.roles import register_org_role

    register_org_role("agent", rank=30)
    register_org_role("team_lead", rank=40, permissions=("ticket.assign",))
    await ensure_org_roles(db)   # creates the groups and writes their ranks
"""

from collections.abc import Iterable
from dataclasses import dataclass

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import ORG_ROLE_GROUP_PREFIX
from hyperdjango.extensions import Registry
from hyperdjango.tenantref import TenantKey

OWNER_ROLE = "owner"
"""The role that owns an organization. Its holder count may never reach zero."""

ADMIN_ROLE = "admin"
MEMBER_ROLE = "member"
BILLING_ROLE = "billing"

OWNER_RANK = 100
"""The top rank, held by ``owner`` alone."""

ADMIN_RANK = 50
BILLING_RANK = 20
MEMBER_RANK = 10

PERM_ORG_CREATE = "organization.create"
PERM_ORG_VIEW = "organization.view"
PERM_ORG_CHANGE = "organization.change"
PERM_ORG_DELETE = "organization.delete"
PERM_MEMBER_ADD = "membership.add"
PERM_MEMBER_REMOVE = "membership.remove"
PERM_MEMBER_CHANGE_ROLES = "membership.change_roles"
PERM_SUBSCRIPTION_VIEW = "subscription.view"
PERM_SUBSCRIPTION_CHANGE = "subscription.change"
PERM_SUBSCRIPTION_ADMIN = "subscription.admin"
PERM_APIKEY_CREATE = "apikey.create"
PERM_APIKEY_MANAGE = "apikey.manage"
PERM_ORG_OPERATE = "organization.operate"
PERM_ORG_AUDIT = "organization.audit"

ORG_PERMISSIONS: frozendict[str, str] = frozendict(
    {
        PERM_ORG_CREATE: "Can create organizations",
        PERM_ORG_VIEW: "Can view the organization",
        PERM_ORG_CHANGE: "Can change the organization",
        PERM_ORG_DELETE: "Can delete the organization",
        PERM_MEMBER_ADD: "Can add members",
        PERM_MEMBER_REMOVE: "Can remove members",
        PERM_MEMBER_CHANGE_ROLES: "Can change member roles",
        PERM_SUBSCRIPTION_VIEW: "Can read the subscription and its bill",
        PERM_SUBSCRIPTION_CHANGE: "Can choose a self-serve plan",
        PERM_SUBSCRIPTION_ADMIN: (
            "Can set seats, subscription status and non-self-serve plans "
            "(operator and billing adapter only)"
        ),
        PERM_APIKEY_CREATE: "Can create API keys, and revoke the ones they created",
        PERM_APIKEY_MANAGE: "Can revoke any API key of the organization",
        PERM_ORG_AUDIT: "Can read the organization's audit trail",
        PERM_ORG_OPERATE: (
            "Can operate every organization: add a member without their "
            "acceptance, repair ownership, purge finished invitations and keys "
            "(operator and provisioning systems only)"
        ),
    }
)
"""Every permission the organization layer defines, as ``model.codename``."""

OPERATOR_PERMISSIONS: frozenset[str] = frozenset(
    {PERM_SUBSCRIPTION_ADMIN, PERM_ORG_OPERATE}
)
"""Permissions no organization role carries. They are held site-wide by an
operator or by a billing adapter's account, because what they change — seats,
payment status, a negotiated plan — is the vendor's decision about the
customer, not the customer's own."""

ORG_ROLE_PERMISSIONS: frozendict[str, tuple[str, ...]] = frozendict(
    {
        OWNER_ROLE: tuple(p for p in ORG_PERMISSIONS if p not in OPERATOR_PERMISSIONS),
        ADMIN_ROLE: (
            PERM_ORG_VIEW,
            PERM_ORG_CHANGE,
            PERM_MEMBER_ADD,
            PERM_MEMBER_REMOVE,
            PERM_MEMBER_CHANGE_ROLES,
            PERM_APIKEY_CREATE,
            PERM_APIKEY_MANAGE,
            PERM_ORG_AUDIT,
        ),
        # A member's API key acts as that member and is revoked with their
        # membership, so minting one is an ordinary member capability — held by
        # default, and removable from the role by an application that wants key
        # creation reserved for admins.
        MEMBER_ROLE: (PERM_ORG_VIEW, PERM_APIKEY_CREATE),
        BILLING_ROLE: (PERM_ORG_VIEW, PERM_SUBSCRIPTION_VIEW, PERM_SUBSCRIPTION_CHANGE),
    }
)
"""The seeded role templates and the permissions each carries. An application
extends them through the existing group hierarchy (``set_group_parent``) rather
than editing this table."""

ORG_ROLE_RANKS: frozendict[str, int] = frozendict(
    {
        OWNER_ROLE: OWNER_RANK,
        ADMIN_ROLE: ADMIN_RANK,
        BILLING_ROLE: BILLING_RANK,
        MEMBER_ROLE: MEMBER_RANK,
    }
)
"""The seeded templates' ranks."""


@dataclass(slots=True, frozen=True)
class OrgRole:
    """One role an organization may grant.

    Attributes:
        name: The group name the role is granted as.
        rank: Who may confer it. Positive; only ``owner`` holds
            :data:`OWNER_RANK`, so every other role ranks strictly below it.
        permissions: ``model.codename`` permissions the role's group carries,
            seeded by :func:`~hyperdjango.orgs.service.ensure_org_roles`.
    """

    name: str
    rank: int
    permissions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("OrgRole.name must be a non-empty role name")
        if self.name.startswith(ORG_ROLE_GROUP_PREFIX):
            raise ValueError(
                f"OrgRole({self.name!r}): a role is named by its catalog name; "
                f"{ORG_ROLE_GROUP_PREFIX!r} is the namespace its group is stored "
                f"under, added by role_group_name()."
            )
        if self.rank <= 0:
            raise ValueError(
                f"OrgRole({self.name!r}).rank must be positive, got {self.rank!r}"
            )
        if self.name != OWNER_ROLE and self.rank >= OWNER_RANK:
            raise ValueError(
                f"OrgRole({self.name!r}).rank {self.rank} reaches the owner's rank "
                f"({OWNER_RANK}); only {OWNER_ROLE!r} holds it, so that only an "
                f"owner can confer ownership. Rank it below {OWNER_RANK}."
            )
        bad = sorted(p for p in self.permissions if p in OPERATOR_PERMISSIONS)
        if bad:
            raise ValueError(
                f"OrgRole({self.name!r}) carries {bad}, which no organization "
                f"role may hold: they are the operator's, granted site-wide."
            )


_CATALOG: Registry[str, OrgRole] = Registry(
    subject="organization role", call="register_org_role"
)
_CATALOG.seed(
    {
        name: OrgRole(name=name, rank=ORG_ROLE_RANKS[name], permissions=permissions)
        for name, permissions in ORG_ROLE_PERMISSIONS.items()
    }
)


def register_org_role(
    name: str,
    *,
    rank: int,
    permissions: tuple[str, ...] = (),
    replace: bool = False,
) -> OrgRole:
    """Declare a role an organization may grant, at ``rank``.

    Duplicate policy is the platform's: the same role twice is a no-op, a
    different definition under a bound name raises unless ``replace=True``.
    ``owner`` can never be replaced — its rank is what makes ownership
    conferrable by owners alone.

    Run :func:`~hyperdjango.orgs.service.ensure_org_roles` afterwards (the
    installer does at startup): it creates the role's group and writes its rank,
    and a role whose group carries no rank is refused at grant time.

    Returns the registered :class:`OrgRole`.
    """
    if name == OWNER_ROLE:
        raise ValueError(
            f"{OWNER_ROLE!r} is the organization's owning role and cannot be "
            f"redefined; register a role of your own below rank {OWNER_RANK}."
        )
    role = OrgRole(name=name, rank=rank, permissions=tuple(permissions))
    return _CATALOG.register(name, role, replace=replace)


def org_role(name: str) -> OrgRole | None:
    """The catalog entry for ``name``, or None when it is not an organization role."""
    return _CATALOG.get(name)


def org_roles() -> tuple[OrgRole, ...]:
    """Every catalog role, in registration order (the templates first)."""
    return tuple(_CATALOG.snapshot().values())


def role_group_name(role: str) -> str:
    """The group name an organization role is stored under: ``admin`` →
    ``org:admin``. Distinct from every platform group by construction."""
    return ORG_ROLE_GROUP_PREFIX + role


def role_of_group(group_name: str) -> str | None:
    """The organization role a group name stores, or None for a platform group.

    The table's CHECK ties the namespace to ``org_rank``, so the name alone
    answers which kind of group it is.
    """
    if group_name.startswith(ORG_ROLE_GROUP_PREFIX):
        return group_name[len(ORG_ROLE_GROUP_PREFIX) :]
    return None


def display_role(group_name: str) -> str:
    """What a client is shown for a group granted inside an organization: the
    catalog name of an organization role, a platform group's own name."""
    role = role_of_group(group_name)
    return group_name if role is None else role


def org_role_set(org_scoped: Iterable[str], site_wide: Iterable[str]) -> frozenset[str]:
    """The role names a member holds inside one organization, as clients see them.

    ``org_scoped`` are the group names granted inside the organization and
    ``site_wide`` the ones the user holds globally, as the permission checker
    reports them. Organization roles appear by their catalog name. A global
    platform role holds in every organization (a site-wide ``support`` answers
    ``Require.org_role("support")`` wherever its holder is a member) — except
    under a catalog name: inside an organization ``admin`` means the
    organization's ``admin`` role, so a site administrator's own ``admin`` group
    never passes for it.
    """
    roles = {display_role(name) for name in org_scoped}
    roles.update(
        name
        for name in site_wide
        if role_of_group(name) is None and _CATALOG.get(name) is None
    )
    return frozenset(roles)


async def roles_in_org(
    checker: PermissionChecker, user_id: int, org_id: int
) -> frozenset[str]:
    """One user's role names inside one organization, read from the database —
    the same set a session materializes as ``org_roles`` for that organization."""
    by_scope = await checker.get_user_roles_by_tenant(user_id)
    return org_role_set(by_scope.get(TenantKey.org(org_id), ()), by_scope.get(None, ()))


__all__ = [
    "ADMIN_RANK",
    "ADMIN_ROLE",
    "BILLING_RANK",
    "BILLING_ROLE",
    "MEMBER_RANK",
    "MEMBER_ROLE",
    "OPERATOR_PERMISSIONS",
    "ORG_PERMISSIONS",
    "ORG_ROLE_PERMISSIONS",
    "ORG_ROLE_RANKS",
    "OWNER_RANK",
    "OWNER_ROLE",
    "PERM_APIKEY_CREATE",
    "PERM_APIKEY_MANAGE",
    "PERM_MEMBER_ADD",
    "PERM_MEMBER_CHANGE_ROLES",
    "PERM_MEMBER_REMOVE",
    "PERM_ORG_AUDIT",
    "PERM_ORG_CHANGE",
    "PERM_ORG_CREATE",
    "PERM_ORG_DELETE",
    "PERM_ORG_OPERATE",
    "PERM_ORG_VIEW",
    "PERM_SUBSCRIPTION_ADMIN",
    "PERM_SUBSCRIPTION_CHANGE",
    "PERM_SUBSCRIPTION_VIEW",
    "OrgRole",
    "display_role",
    "org_role",
    "org_role_set",
    "org_roles",
    "register_org_role",
    "role_group_name",
    "role_of_group",
    "roles_in_org",
]
