"""The organization roster — who is in an organization, as a client shows it.

One implementation of three reads every application with organizations needs
and used to re-derive from the layer's private helpers:

- :func:`roster` — a keyset page of members with their identity (username,
  email, display name), state, join time and the roles THIS organization
  conferred, filterable by state and role and searchable by a username or
  email prefix.
- :func:`member_roles` — the roles the organization conferred on a set of
  members, for any page an application builds itself.
- :func:`role_holders` — the ACTIVE members holding one role.

Every read is a fixed number of statements, whatever the organization's size:
the page (filters, search and keyset in SQL), the page's accounts, and the
page's role grants (two statements, the organization's own and the site-wide
ones subtracted from them). Nothing here loads the roster to filter it.

The routes serve :func:`roster` as ``GET /orgs/{slug}/members``; the service
exposes all three as ``OrgService.roster`` / ``.member_roles`` /
``.role_holders``; an application with no service instance at hand (a module
of helpers) calls them here with a database handle.

Usage:
    from hyperdjango.orgs.roster import role_holders, roster

    page = await roster(db, org_id, role="admin", search="al", limit=20)
    for entry in page.items:
        print(entry.username, entry.roles)
    following = await roster(db, org_id, role="admin", cursor=page.next_cursor)
    agents = await role_holders(db, org_id, "agent")
"""

from dataclasses import dataclass
from datetime import datetime

from hyperdjango.auth.user import Group, User, UserGroup
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Exists, OuterRef, Q
from hyperdjango.keyset import KeysetPage, check_cursor, keyset_page
from hyperdjango.orgs.models import ORG_EMAIL_MAX_LENGTH, Membership, MembershipState
from hyperdjango.orgs.roles import display_role, org_role, role_group_name
from hyperdjango.tenantref import TenantKind

#: Most members one roster page returns.
ROSTER_MAX_PAGE = 1000
ROSTER_DEFAULT_PAGE = 50

#: A roster's keyset order: the organization's members by user id, named as
#: the unique ``(org_id, user_id)`` index orders them, so the order is total
#: without a tiebreaker and a page is one range of that index.
ROSTER_ORDER: tuple[str, ...] = ("org_id", "user_id")

#: The longest role name a filter may carry: a group name holds the
#: ``org:`` namespace and a catalog name, and nothing longer names a role.
_ROLE_NAME_MAX_LENGTH = 150


class RosterQueryError(ValueError):
    """A roster filter the layer cannot answer, naming the parameter.

    ``field`` is the query parameter at fault, so a route can put it in its
    ``errors`` map. 400: it is the caller's input that is wrong.
    """

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(f"{field_name}: {message}")
        self.field = field_name
        self.message = message


register_exception_status(RosterQueryError, 400, safe_detail=True)


@dataclass(slots=True, frozen=True)
class RosterEntry:
    """One member of an organization, as a roster shows them.

    ``roles`` are the roles THIS organization conferred, by catalog name — a
    site-wide grant is not the organization's to show. ``email`` is empty when
    the caller asked for a roster without addresses.
    """

    user_id: int
    username: str
    email: str
    display_name: str
    state: MembershipState
    is_default: bool
    joined_at: datetime | None
    roles: tuple[str, ...]


def org_listing_scope(org_id: int) -> str:
    """What every listing of one organization (its roster, invitations, keys,
    audit trail) binds its cursors to, so a cursor from one organization's
    listing never seeks into another's (:func:`hyperdjango.keyset.keyset_page`'s
    ``scope``)."""
    return f"organization:{org_id}"


def _empty_page() -> KeysetPage[RosterEntry]:
    return KeysetPage(
        items=[],
        next_cursor=None,
        prev_cursor=None,
        has_next=False,
        has_previous=False,
    )


async def _role_group_ids(db, org_id: int, role: str) -> list[int]:
    """Every group that IS ``role`` inside ``org_id``: the global template and
    an organization-owned role of the same name. A grant of either is holding
    the role there."""
    rows = (
        await Group.objects.using(db)
        .filter(name=role_group_name(role), org_rank__isnull=False)
        .filter(
            Q(tenant_id=None) | Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id)
        )
        .values_list("id", flat=True)
        .all()
    )
    return list(rows)


async def _require_role(db, org_id: int, role: str) -> list[int]:
    """The groups for ``role``, refusing a name no organization role carries."""
    if not role or len(role) > _ROLE_NAME_MAX_LENGTH:
        raise RosterQueryError(
            "role", f"a role name is 1 to {_ROLE_NAME_MAX_LENGTH} characters."
        )
    ids = await _role_group_ids(db, org_id, role)
    if not ids and org_role(role) is None:
        raise RosterQueryError("role", f"{role!r} is not an organization role.")
    return ids


def _search_term(search: str) -> str:
    """A search prefix, bounded, or a refusal naming the parameter."""
    term = search.strip()
    if len(term) > ORG_EMAIL_MAX_LENGTH:
        raise RosterQueryError(
            "q", f"a search prefix is at most {ORG_EMAIL_MAX_LENGTH} characters."
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in term):
        raise RosterQueryError("q", "a search prefix holds no control characters.")
    return term


async def member_roles(db, org_id: int, user_ids: list[int]) -> dict[int, list[str]]:
    """The roles ``org_id`` conferred on each of ``user_ids``, by catalog name.

    TWO statements however many ids: the grants carried by the organization's
    tenant id, and the members' site-wide grants, which are subtracted — by
    GROUP, not by name: an organization's ``admin`` role and a site's own
    ``admin`` group are different groups, and a site-wide grant of an
    organization role grants nothing, so it subtracts nothing. A member the
    organization conferred no role on is absent from the result.
    """
    if not user_ids:
        return {}
    grants = (
        await UserGroup.objects.using(db)
        .select_related("group_id")
        .filter(
            tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id, user_id__in=user_ids
        )
        .all()
    )
    site_wide = (
        await UserGroup.objects.using(db)
        .select_related("group_id")
        .filter(tenant_id=None, user_id__in=user_ids)
        .all()
    )
    global_groups: dict[int, set[int]] = {}
    for row in site_wide:
        if row.group_id is not None and row.group_id.org_rank is None:
            global_groups.setdefault(row.user_id, set()).add(row.group_id.id)
    scoped: dict[int, set[str]] = {}
    for row in grants:
        if row.group_id is None:
            continue
        names = scoped.setdefault(row.user_id, set())
        if row.group_id.id not in global_groups.get(row.user_id, ()):
            names.add(display_role(row.group_id.name))
    return {user_id: sorted(names) for user_id, names in scoped.items()}


async def role_holders(db, org_id: int, role: str) -> set[int]:
    """User ids of the ACTIVE members of ``org_id`` holding ``role`` there.

    A role grant on a suspended membership grants nothing — the rule the
    layer applies to ownership — so it is not counted. Two statements: the
    role's groups, and the active memberships with a grant of one of them.
    Bounded by the number of holders, which is what the caller asked for; use
    it for a role, not as a roster (that is :func:`roster`).
    """
    group_ids = await _require_role(db, org_id, role)
    if not group_ids:
        return set()
    rows = (
        await _holding(
            Membership.objects.using(db).filter(
                org_id=org_id, state=MembershipState.ACTIVE
            ),
            org_id,
            group_ids,
        )
        .values_list("user_id", flat=True)
        .all()
    )
    return set(rows)


async def active_members(db, org_id: int, user_ids: list[int]) -> set[int]:
    """Which of ``user_ids`` are ACTIVE members of ``org_id`` whose accounts
    are active.

    The membership question an application asks before it names a person in
    something the organization owns — a rotation, an escalation target, an
    assignee — or acts as one (a one-time link spent for its person): a
    suspended member grants nothing, an account that never joined is not the
    organization's to name, and a deactivated account (``User.is_active``
    False: it can no longer sign in, its sessions ended) is nobody to page or
    to act as, whatever its membership row still says. One statement whatever
    the number of ids, bounded at ``ROSTER_MAX_PAGE`` like a roster page.

    Raises:
        RosterQueryError: more than ``ROSTER_MAX_PAGE`` ids.
    """
    if len(user_ids) > ROSTER_MAX_PAGE:
        raise RosterQueryError(
            "user_ids", f"at most {ROSTER_MAX_PAGE} ids, got {len(user_ids)}."
        )
    if not user_ids:
        return set()
    rows = (
        await Membership.objects.using(db)
        .filter(
            Exists(User.objects.filter(id=OuterRef("user_id"), is_active=True)),
            org_id=org_id,
            state=MembershipState.ACTIVE,
            user_id__in=sorted(set(user_ids)),
        )
        .values_list("user_id", flat=True)
        .all()
    )
    return set(rows)


def _holding(qs, org_id: int, group_ids: list[int]):
    """``qs`` narrowed to members holding one of ``group_ids`` in ``org_id``."""
    return qs.filter(
        Exists(
            UserGroup.objects.filter(
                user_id=OuterRef("user_id"),
                tenant_kind=TenantKind.ORGANIZATION,
                tenant_id=org_id,
                group_id__in=list(group_ids),
            )
        )
    )


def _named(qs, term: str, with_email: bool):
    """``qs`` narrowed to members whose username — or, ``with_email``, whose
    address — starts with ``term``, case-insensitively and with its LIKE
    wildcards matched literally."""
    match = Q(username__istartswith=term)
    if with_email:
        match = match | Q(email__istartswith=term)
    return qs.filter(Exists(User.objects.filter(match, id=OuterRef("user_id"))))


async def seat_role_group_ids(db, org_id: int, seat_roles: frozenset[str]) -> list[int]:
    """Every group whose holders occupy a seat in ``org_id``: the templates and
    the organization-owned roles named in ``seat_roles``. One statement."""
    rows = (
        await Group.objects.using(db)
        .filter(
            name__in=sorted(role_group_name(role) for role in seat_roles),
            org_rank__isnull=False,
        )
        .filter(
            Q(tenant_id=None) | Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id)
        )
        .values_list("id", flat=True)
        .all()
    )
    return list(rows)


async def count_seat_holders(
    db,
    org_id: int,
    seat_roles: frozenset[str] | None,
    *,
    exclude_user_id: int | None = None,
) -> int:
    """How many seats ``org_id``'s active members occupy, counted in SQL.

    ``seat_roles`` None counts every active member; a set counts the active
    members holding one of those roles there. ``exclude_user_id`` leaves one
    member out — the one whose seat the caller is about to decide. One count
    statement (two with seat roles: their groups, then the count), whatever
    the organization's size.
    """
    active = Membership.objects.using(db).filter(
        org_id=org_id, state=MembershipState.ACTIVE
    )
    if exclude_user_id is not None:
        active = active.exclude(user_id=exclude_user_id)
    if seat_roles is not None:
        group_ids = await seat_role_group_ids(db, org_id, seat_roles)
        if not group_ids:
            return 0
        active = _holding(active, org_id, group_ids)
    return await active.count()


async def roster(
    db,
    org_id: int,
    *,
    state: MembershipState | None = None,
    role: str | None = None,
    search: str | None = None,
    cursor: str | None = None,
    limit: int = ROSTER_DEFAULT_PAGE,
    with_email: bool = True,
) -> KeysetPage[RosterEntry]:
    """One keyset page of ``org_id``'s members, ordered by user id.

    Args:
        state: Only members in this state.
        role: Only members the organization conferred this role on.
        search: A prefix of the member's username — or of their email when
            ``with_email`` — matched case-insensitively.
        cursor: The ``next_cursor`` of the previous page (None: the first).
            Bound to this organization (:func:`org_listing_scope`): another
            organization's cursor, or one that does not verify, is refused.
        limit: Rows per page, ``1..ROSTER_MAX_PAGE``.
        with_email: Include addresses, and let ``search`` match them. A caller
            showing the roster to somebody who may not see members' addresses
            passes False, so neither the entries nor the search reveal one.

    Raises:
        RosterQueryError: ``limit`` out of range, ``role`` naming no
            organization role, or a ``search`` prefix that is too long or
            holds a control character.
        CursorRefused: ``cursor`` present but not this roster's (a 400) —
            on every path, an empty one included.
    """
    if isinstance(limit, bool) or not 1 <= limit <= ROSTER_MAX_PAGE:
        raise RosterQueryError(
            "limit", f"must be between 1 and {ROSTER_MAX_PAGE}, got {limit!r}."
        )
    qs = Membership.objects.using(db).filter(org_id=org_id)
    if state is not None:
        qs = qs.filter(state=state)
    if role is not None:
        group_ids = await _require_role(db, org_id, role)
        if not group_ids:
            # Nobody holds the role, so the page is empty without a read —
            # but the cursor is still this listing's or the 400: a bad cursor
            # is refused whatever the filter matches.
            check_cursor(
                qs,
                ordering=ROSTER_ORDER,
                cursor=cursor,
                scope=org_listing_scope(org_id),
            )
            return _empty_page()
        qs = _holding(qs, org_id, group_ids)
    if search:
        term = _search_term(search)
        if term:
            qs = _named(qs, term, with_email)
    # bounded: keyset_page reads at most limit + 1 rows, limit <= ROSTER_MAX_PAGE
    page = await keyset_page(
        qs,
        ordering=ROSTER_ORDER,
        cursor=cursor,
        limit=limit,
        scope=org_listing_scope(org_id),
    )
    rows = page.items
    if not rows:
        return _empty_page()

    # bounded: one id per row of the page just read, at most ROSTER_MAX_PAGE
    ids = [row.user_id for row in rows]
    accounts = {
        row["id"]: row
        for row in await User.objects.using(db)
        .filter(id__in=ids)
        .values("id", "username", "email", "first_name", "last_name")
        .all()
    }
    roles = await member_roles(db, org_id, ids)
    entries: list[RosterEntry] = []
    for row in rows:
        account = accounts.get(row.user_id)
        username = "" if account is None else str(account["username"])
        full = (
            ""
            if account is None
            else f"{account['first_name']} {account['last_name']}".strip()
        )
        entries.append(
            RosterEntry(
                user_id=row.user_id,
                username=username,
                email="" if account is None or not with_email else account["email"],
                display_name=full or username,
                state=row.state,
                is_default=row.is_default,
                joined_at=row.joined_at,
                roles=tuple(roles.get(row.user_id, ())),
            )
        )
    return KeysetPage(
        items=entries,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_next=page.has_next,
        has_previous=page.has_previous,
    )


async def holds_role(db, org_id: int, user_id: int, role: str) -> bool:
    """Whether ``user_id`` is an ACTIVE member of ``org_id`` holding ``role``
    there — the one-member form of :func:`role_holders`. Two statements:
    the role's groups, and an ``EXISTS`` over that member's grants."""
    group_ids = await _require_role(db, org_id, role)
    if not group_ids:
        return False
    return await _holding(
        Membership.objects.using(db).filter(
            org_id=org_id, user_id=user_id, state=MembershipState.ACTIVE
        ),
        org_id,
        group_ids,
    ).exists()


__all__ = [
    "ROSTER_DEFAULT_PAGE",
    "ROSTER_MAX_PAGE",
    "ROSTER_ORDER",
    "RosterEntry",
    "holds_role",
    "RosterQueryError",
    "count_seat_holders",
    "member_roles",
    "role_holders",
    "roster",
    "org_listing_scope",
    "seat_role_group_ids",
]
