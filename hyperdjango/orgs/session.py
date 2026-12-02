"""Session materialization of organization membership.

Membership is resolved ONCE, at login, into the session dict, so the request
path answers "which organizations, which is active, what may this user do
inside it" with set lookups and no database work. That is what makes the
organization resolver and the organization guards free per request.

Five keys are written, all reserved against application writes through the
``request.session`` bridge (see ``auth.sessions._RESERVED_SESSION_KEYS``):

``orgs``
    One entry per ACTIVE membership in an active organization, in the JSON form
    of :class:`~hyperdjango.auth.user.MembershipEntry` — which is the shape
    every reader gets back, ``roles`` included. ``roles`` holds the roles
    granted inside THAT organization plus the user's global roles, since a
    global grant holds in every organization; a per-request claim on a
    non-active membership therefore gets exact role checks without a session
    rewrite, and gets the same answer the active organization would give. The
    list is capped at ``ORG_SESSION_MAX_MEMBERSHIPS`` entries, the active one
    always among them.
``orgs_total``
    How many active memberships the user actually has. Equal to ``len(orgs)``
    unless the cap truncated the list, which is the one thing the list itself
    can no longer say.
``active_org_id``
    The organization the session acts in by default, or None.
``org_roles``
    Role names in the active organization, global roles included (this is the
    set ``Require.org_role`` consults for the active organization).
``org_permissions``
    Permission codenames effective in the active organization, stored in the
    same dual qualified (``"model.codename"``) and bare (``"codename"``) forms
    the core session uses for ``permissions``.

Changing the active organization is a session REBUILD
(:func:`switch_active_org`), never an in-place mutation: ``org_roles`` and
``org_permissions`` are only meaningful alongside the ``active_org_id`` they
were computed under, so the two can never be updated independently.

Usage:
    from hyperdjango.orgs.session import install_session_enrichment, switch_active_org

    install_session_enrichment(policy)          # at application startup
    session = await switch_active_org(user.id, db, org_id=7, username=user.username)
    auth.login(response, session, request)
"""

import contextvars
from dataclasses import replace

from hyperdjango.auth.permissions import PermissionChecker, permission_forms
from hyperdjango.auth.sessions import (
    build_session_data,
    register_session_enricher,
    unregister_session_enricher,
)
from hyperdjango.auth.user import MembershipEntry
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.expressions import Q
from hyperdjango.immortal import immortal
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.lifecycle import in_service_sql
from hyperdjango.orgs.models import (
    ORG_BLOB_COLUMNS,
    ORG_SLUG_MAX_LENGTH,
    Membership,
    MembershipState,
    Organization,
)
from hyperdjango.orgs.policy import OrgPolicy, OrgPolicyError
from hyperdjango.orgs.roles import org_role_set
from hyperdjango.tenantref import TenantKey

# The organization blobs a membership read never needs, as the joined columns
# the membership queries defer.
_DEFERRED_ORG_COLUMNS: tuple[str, ...] = tuple(
    f"org_id__{column}" for column in ORG_BLOB_COLUMNS
)

# The policy the enricher runs under. Set by install_session_enrichment; read
# from settings on first use otherwise, so the enricher is usable standalone.
_policy: OrgPolicy | None = None

# The organization switch_active_org is forcing active for the session it is
# rebuilding. A contextvar rather than an argument because the rebuild goes
# through build_session_data, whose enricher signature is fixed and must stay
# free of any organization concept.
# PINNED: the enricher loads this module-level name on every session it
# builds, which is every login and every re-materialization after an
# authorization change, and an unpinned name costs a reference count every
# serving thread contends for. The variable lives for the process.
_forced_active_org: contextvars.ContextVar[int | None] = immortal(
    contextvars.ContextVar("hyper_forced_active_org", default=None)
)


def _active_policy() -> OrgPolicy:
    """The installed policy, or the settings-derived one."""
    global _policy
    if _policy is None:
        _policy = OrgPolicy.from_settings()
    return _policy


def install_session_enrichment(policy: OrgPolicy) -> None:
    """Register organization materialization on every login under ``policy``.

    Idempotent: installing twice (two applications in one process, a test that
    re-installs) registers one enricher and keeps the latest policy.
    """
    global _policy
    _policy = policy
    register_session_enricher(enrich_session_with_orgs)


def uninstall_session_enrichment() -> None:
    """Stop materializing organizations into new sessions.

    Sessions already built keep their organization keys — they are data in the
    session store, not a live view of this registration.
    """
    unregister_session_enricher(enrich_session_with_orgs)


#: The membership reads' in-service condition, in the same statement: an
#: organization a lifecycle event holds out of service is never materialized,
#: and asking for it costs no second round trip.
_ORG_IN_SERVICE = in_service_sql(f"{Membership._meta.table}.org_id", "{idx}")


async def _membership_entries(user_id: int, db: object) -> list[MembershipEntry]:
    """Active memberships of ``user_id``, joined to their organizations.

    Memberships in a deactivated organization are omitted: a suspended
    organization grants nothing, and omitting it here means every consumer —
    resolver, guards, switch — fails closed on it without repeating the check.

    The entries come back WITHOUT roles. Which organization is active is
    decided from these rows alone — a default membership, else the lowest id —
    and the scope the permission computation runs in is that decision, so the
    roles and the permissions are read afterwards, together, in one statement
    the caller fills the entries from. Reading the roles here instead would put
    a round trip between two facts that arrive from the same query.
    """
    # The organization's JSON blobs are never read here — an entry carries
    # id, slug, name and whether the organization is active — so they are not
    # fetched: a login used to pull every organization's settings (up to
    # ORG_SETTINGS_MAX_BYTES each) across the wire to discard them, and the
    # public metadata never rides a session at all.
    rows = (
        await Membership.objects.using(db)
        .select_related("org_id")
        .defer(*_DEFERRED_ORG_COLUMNS)
        .filter(user_id=user_id, state=MembershipState.ACTIVE)
        .where_raw(_ORG_IN_SERVICE, utc_now())
        .all()
    )
    entries: list[MembershipEntry] = []
    for m in rows:
        org = m.org_id
        if not isinstance(org, Organization):
            continue
        entries.append(
            MembershipEntry(
                id=org.id,
                slug=org.slug,
                name=org.name,
                default=bool(m.is_default),
            )
        )
    entries.sort(key=lambda e: e.id)
    return entries


def _with_roles(
    entries: list[MembershipEntry], roles_by_scope: dict[TenantKey | None, list[str]]
) -> list[MembershipEntry]:
    """Every entry carrying the roles granted inside it, global ones included.

    A GLOBAL role is merged into every entry, because a global grant is global:
    a site-wide "support" role holds inside each of the user's organizations,
    and an entry that omitted it answered ``Require.org_role("support")`` yes
    in whichever organization happened to be active and no in every other one —
    the same user, the same role, two answers depending on which membership the
    session last switched to. The other two producers of a role set already
    merge them (the active organization's ``org_roles``, and an API key's
    principal), so merging here is what makes one rule out of three — and all
    three merge through :func:`~hyperdjango.orgs.roles.org_role_set`, which
    also shows organization roles by their catalog name and keeps a global
    platform group from passing for an organization role of the same name.
    """
    site_wide = roles_by_scope.get(None, ())
    return [
        replace(
            entry,
            roles=org_role_set(
                roles_by_scope.get(TenantKey.org(entry.id), ()), site_wide
            ),
        )
        for entry in entries
    ]


async def lookup_membership(
    user_id: int, claim: str, db: object = None
) -> MembershipEntry | None:
    """The membership ``claim`` names, read from the database. One statement.

    The session's materialized membership list is capped
    (``ORG_SESSION_MAX_MEMBERSHIPS``), so a user in more organizations than the
    cap has memberships the session cannot answer for. This is how a request
    naming one of those reaches it: the same three conditions the materializer
    applies — an ACTIVE membership, of an ACTIVE organization, belonging to
    this user — asked of one organization instead of all of them.

    ``claim`` is a slug, or an organization id in decimal. Both forms are asked
    in the ONE statement, and a slug match wins over an id match for the same
    reason it does in the session: a slug that happens to be all digits must
    not be read as somebody else's organization id. At most two rows can come
    back, since slug and id are each unique.

    The entry carries no roles. Computing them is a second read, and the
    request that needs roles inside an organization is the request that should
    switch into it — which rebuilds the session with that organization active
    and its roles materialized. This answers the narrower question the tenant
    resolver asks: is the caller a member of the organization they named.
    """
    if len(claim) > ORG_CLAIM_MAX_LENGTH:
        # Longer than any slug and any id: it names nothing, and is refused
        # before it reaches int() (whose digit limit turns a 5000-digit claim
        # into an exception) or a bigint bind.
        return None
    qs = Membership.objects
    if db is not None:
        qs = qs.using(db)
    numeric = claim_as_org_id(claim)
    by_name = (
        Q(org_id__slug=claim)
        if numeric is None
        else Q(org_id__slug=claim) | Q(org_id=numeric)
    )
    rows = (
        await qs.select_related("org_id")
        .defer(*_DEFERRED_ORG_COLUMNS)
        .filter(by_name, user_id=user_id, state=MembershipState.ACTIVE)
        .where_raw(_ORG_IN_SERVICE, utc_now())
        .all()
    )
    fallback: MembershipEntry | None = None
    for m in rows:
        org = m.org_id
        if not isinstance(org, Organization):
            continue
        entry = MembershipEntry(
            id=org.id, slug=org.slug, name=org.name, default=bool(m.is_default)
        )
        if org.slug == claim:
            return entry
        fallback = entry
    return fallback


#: The longest organization claim that can name anything: a slug is at most
#: ``ORG_SLUG_MAX_LENGTH`` characters and an id at most 19 digits, so a claim
#: longer than the slug bound names no organization at all.
ORG_CLAIM_MAX_LENGTH = ORG_SLUG_MAX_LENGTH


def claim_as_org_id(claim: str) -> int | None:
    """An organization claim read as an id, or None when it is not one.

    ASCII digits only (``str.isdigit`` alone admits ``'²'`` and other forms
    ``int()`` refuses), and within the range the organization table's key holds — a
    larger number is no organization's id, and asking the database about it
    is an "out of range" bind error rather than a miss.
    """
    if not (claim.isascii() and claim.isdigit()) or len(claim) > _MAX_ID_DIGITS:
        return None
    value = int(claim)
    return value if 0 < value <= _ORG_ID_MAX else None


_ORG_ID_MAX = row_id_ceiling(Organization)
_MAX_ID_DIGITS = len(str(_ORG_ID_MAX))


def _pick_active(entries: list[MembershipEntry], policy: OrgPolicy) -> int | None:
    """Choose the session's active organization.

    The user's default membership wins. Otherwise the lowest organization id
    gives a stable, non-arbitrary choice that does not change between logins —
    and under ``SINGLE``, where the policy admits exactly one membership, that
    is trivially the only one.
    """
    if not entries:
        return None
    for entry in entries:
        if entry.default:
            return entry.id
    return entries[0].id


def _bounded(
    entries: list[MembershipEntry], active: int | None, limit: int | None
) -> list[MembershipEntry]:
    """At most ``limit`` entries, the active one always among them.

    Every membership is materialized into every session and travels with it —
    into a database row, and into the cookie when the store is cookie-backed.
    A user who belongs to thousands of organizations would put thousands of
    entries in each, which a 4 KB cookie cannot hold at all and which makes
    every session read of a database store proportional to a number the
    deployment does not control.

    The cap is therefore on the session, not on the membership: the active
    organization is kept whatever its position, and the remainder fills the
    budget in the same lowest-id order the full set is sorted in, so the
    bounded set is stable between logins. A membership outside it is still a
    membership — ``POST /orgs/{slug}/switch`` reads it from the database and
    rebuilds the session with it active, which is what keeps the cap from
    hiding one.

    ``limit`` None means no cap.
    """
    if limit is None or len(entries) <= limit:
        return entries
    kept: list[MembershipEntry] = []
    carried: MembershipEntry | None = None
    for entry in entries:
        if entry.id == active:
            carried = entry
        elif len(kept) < (limit if active is None else limit - 1):
            kept.append(entry)
    if carried is not None:
        kept.append(carried)
        kept.sort(key=lambda e: e.id)
    return kept


def _dual_forms(qualified: set[str]) -> list[str]:
    """Both the ``model.codename`` and bare ``codename`` forms, sorted.

    Identical to what ``build_session_data`` caches for global permissions, so
    an organization permission is matched by exactly the same rules as a global
    one — a bare codename matches any model granting it, a qualified one scopes
    to its model. :func:`~hyperdjango.auth.permissions.permission_forms` is the
    rule.
    """
    return permission_forms(qualified)


async def enrich_session_with_orgs(
    user_id: int, db: object, session: dict[str, object]
) -> None:
    """Materialize membership, the active organization, and its authorization.

    Registered as a session enricher, so it runs at the end of
    ``build_session_data`` with groups and permissions already resolved. An
    error propagates and aborts the login: a half-materialized membership set
    is authorization state the whole session would then be trusted against.
    """
    policy = _active_policy()
    if db is None:
        # No RBAC/ORM backend to consult. A session with no membership is the
        # well-defined "no organization" state the resolver already handles
        # (require_org then denies); it is not a partial one.
        session["orgs"] = []
        session["orgs_total"] = 0
        session["active_org_id"] = None
        session["org_roles"] = []
        session["org_permissions"] = []
        return

    checker = PermissionChecker(db)
    entries = await _membership_entries(user_id, db)

    forced = _forced_active_org.get()
    if forced is not None:
        active = forced if any(e.id == forced for e in entries) else None
    else:
        # The active organization is chosen from the FULL set, before the cap
        # is applied, so a default membership past the cap is still the one the
        # session acts in — and is then kept by the cap for that reason.
        active = _pick_active(entries, policy)

    # build_session_data resolves groups before any enricher runs, so this is
    # the session's own typed membership set — read as a set, exactly as the
    # core writes the same decision, not narrowed to one container type. A
    # superuser is skipped exactly as in build_session_data: the group bypasses
    # every permission check, so computing the set would be work with no reader.
    is_superuser = "superuser" in session["groups"]
    scope = None if is_superuser or active is None else TenantKey.org(active)
    # One statement for the rest of it: every role in every scope, plus the
    # effective permissions inside the active organization. The two used to be
    # three round trips — the role read, then the direct and group halves of
    # the permission computation — for facts the database can produce together.
    scoped = await checker.roles_and_scoped_permissions(user_id, permissions_in=scope)
    entries = _with_roles(entries, scoped.roles_by_scope)

    # The active membership's OWN roles — that organization's grants plus the
    # user's global ones — read from the entry already built, before the cap
    # reorders anything. This is the same set get_user_group_names(user_id,
    # tenant=TenantKey.org(active)) returns.
    active_roles: frozenset[str] = frozenset()
    for entry in entries:
        if entry.id == active:
            active_roles = entry.roles
            break

    total = len(entries)
    entries = _bounded(entries, active, get_setting("ORG_SESSION_MAX_MEMBERSHIPS"))

    session["orgs"] = [entry.to_session() for entry in entries]
    # How many memberships there ARE, which the capped list can no longer say.
    # A consumer that offers a switcher needs to know its list is partial.
    session["orgs_total"] = total
    session["active_org_id"] = active

    org_roles: list[str] = []
    org_permissions: list[str] = []
    if active is not None:
        org_roles = sorted(active_roles)
        org_permissions = _dual_forms(set(scoped.permissions))

    session["org_roles"] = org_roles
    session["org_permissions"] = org_permissions


async def switch_active_org(
    user_id: int, db: object, org_id: int, **extra: object
) -> dict[str, object]:
    """Rebuild a session with ``org_id`` as the active organization.

    Returns a NEW session dict for ``auth.login``; nothing is mutated in place,
    so the active organization and the roles and permissions materialized under
    it can never disagree.

    Args:
        user_id: The user switching.
        org_id: The organization to make active. Must be an active membership
            of ``user_id`` in an active organization.
        **extra: Additional session fields, passed through to
            ``build_session_data`` (id, username, ...).

    Raises:
        OrgPolicyError: Switching is disabled by the policy, or the user is not
            an active member of ``org_id``.
    """
    policy = _active_policy()
    if not policy.allow_switch:
        raise OrgPolicyError(
            "Organization switching is disabled by policy (allow_switch=False)."
        )

    token = _forced_active_org.set(org_id)
    try:
        session = await build_session_data(user_id, db, **extra)
    finally:
        _forced_active_org.reset(token)

    if session.get("active_org_id") != org_id:
        # The forced organization did not survive materialization, which means
        # it is not an active membership of this user (or its organization is
        # deactivated). Refuse rather than hand back a session silently active
        # somewhere else.
        raise OrgPolicyError(
            f"User {user_id} is not an active member of organization {org_id}."
        )
    return session


__all__ = [
    "ORG_CLAIM_MAX_LENGTH",
    "MembershipEntry",
    "claim_as_org_id",
    "enrich_session_with_orgs",
    "install_session_enrichment",
    "lookup_membership",
    "switch_active_org",
    "uninstall_session_enrichment",
]
