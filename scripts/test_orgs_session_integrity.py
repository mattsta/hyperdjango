"""What a session carries: a superuser stays one, a rebuild keeps what it held.

Three defects in how the organizations layer writes and rewrites a session, all
against a real database because all three are about what actually lands in it.

The superuser decision. The enricher decided it with
``isinstance(groups, list) and "superuser" in groups``, while the core writes
the same decision as ``"superuser" in groups``. ``build_session_data`` accepts
a caller-supplied ``groups=`` container and passes it through untouched — the
documented path for an application with its own user table — so a tuple or a
frozenset made a real superuser silently not one. The consequence is not an
error: the enricher took the non-superuser branch and materialized a
RESTRICTED ``org_permissions`` set into the session, which the request path
then trusts for the session's whole life with no database read. This asserts
the materialized permission set is the superuser's (empty, because the group
bypasses) for every container the groups can arrive in.

The membership cap. Every active membership was materialized into every
session and travelled with it — into the store row, and into the cookie when
the store is cookie-backed. A user in thousands of organizations made every one
of their sessions proportional to a number the deployment does not control.
``ORG_SESSION_MAX_MEMBERSHIPS`` caps it, the active organization is always kept
whatever its position, and ``orgs_total`` records how many there really are.
This asserts the cap holds, the active organization survives it, and — the
point of a cap that must not hide a membership — that switching into an
organization the capped list omits still resolves it from the database and
comes back with that organization active and its roles correct.

The rebuild. ``_refresh_session`` rebuilt from ``(id, username)`` only, so
every other key the session held — an application's own identity fields, a role
label, a cart, a flash message — was silently dropped on create-organization,
accept-invitation and switch. This asserts an application key set before a
rebuild is still there after it, while the authorization state it recomputes is
current.

Reverting the superuser expression fails the superuser checks; removing the cap
fails the cap checks; rebuilding from ``(id, username)`` alone fails the
carry-forward checks.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import (
    build_session_data,
    carry_forward_session,
)
from hyperdjango.auth.user import (
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.conf import DEFAULTS
from hyperdjango.database import Database, set_db
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.session import (
    install_session_enrichment,
    switch_active_org,
    uninstall_session_enrichment,
)
from hyperdjango.request import Request
from hyperdjango.tenancy import TenantRef, TenantResolutionError
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

MULTI = OrgPolicy(membership=MembershipMode.MULTI)

# Enough memberships to exceed the cap the test sets, and to make the
# "switch into one the cap dropped" case reachable at a known id.
MEMBERSHIP_COUNT = 12
CAP = 4


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def join(user: User, org: Organization, *, default: bool = False) -> Membership:
    # authority-write: the fixture needs one active membership row per
    # organization; the service path adds role grants, seats and epoch bumps
    # that would obscure what these checks are about.
    return await Membership.objects.create(
        user_id=user.id,
        org_id=org.id,
        is_default=default,
        state=MembershipState.ACTIVE,
    )


def _claim(user: SessionUser, claimed: str) -> Request:
    """An authenticated request naming ``claimed`` in the selection header."""
    request = Request(method="GET", path="/work", headers={"x-org-id": claimed})
    request.user = user
    request.api_principal = None
    return request


def _refusal(resolver, request: Request) -> TenantResolutionError | None:
    """The refusal the session-only resolver answers with, or None."""
    try:
        resolver(request)
    except TenantResolutionError as exc:
        return exc
    return None


async def _lookup(
    resolver, request: Request
) -> TenantRef | TenantResolutionError | None:
    """What the middleware's resolver answers: a tenant, or the refusal.

    The refusal is RETURNED rather than raised so a regression reports itself
    as a failed check naming what it expected, instead of a traceback.
    """
    try:
        return await resolver.resolve_or_lookup(request)
    except TenantResolutionError as exc:
        return exc


async def test_a_superuser_is_one_in_every_container(
    db: Database, user: User, org: Organization
) -> None:
    """The container `groups` arrives in must not decide the bypass."""
    shapes: dict[str, object] = {
        "list": ["superuser"],
        "tuple": ("superuser",),
        "set": {"superuser"},
        "frozenset": frozenset({"superuser"}),
    }
    for shape, groups in shapes.items():
        session = await build_session_data(
            user.id, db, groups=groups, id=user.id, username=user.username
        )
        check(
            f"the session is materialized inside the organization ({shape})",
            session["active_org_id"] == org.id,
            str(session["active_org_id"]),
        )
        check(
            f"a superuser's organization permissions are the bypass, not a "
            f"restricted set ({shape})",
            session["org_permissions"] == [],
            str(session["org_permissions"]),
        )
        check(
            f"and the session reads back as a superuser ({shape})",
            SessionUser(session).is_superuser,
            str(sorted(SessionUser(session).groups)),
        )

    # The control: the SAME user without the superuser group DOES get a
    # materialized permission set, so the assertions above are about the
    # bypass and not about an empty database.
    plain = await build_session_data(
        user.id, db, groups=["member"], id=user.id, username=user.username
    )
    check(
        "a non-superuser in the same organization gets a materialized set",
        plain["org_permissions"] != [],
        str(plain["org_permissions"]),
    )


async def test_the_membership_list_is_bounded(
    db: Database, user: User, orgs: list[Organization]
) -> None:
    """A session carries the cap, the active organization, and the true count."""
    DEFAULTS["ORG_SESSION_MAX_MEMBERSHIPS"] = CAP
    try:
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        entries = session["orgs"]
        check(
            f"the session carries at most {CAP} memberships, not {MEMBERSHIP_COUNT}",
            len(entries) == CAP,
            f"{len(entries)} entries",
        )
        check(
            "and says how many there really are",
            session["orgs_total"] == MEMBERSHIP_COUNT,
            str(session["orgs_total"]),
        )
        active = session["active_org_id"]
        check(
            "the active organization is the default membership",
            active == orgs[-1].id,
            f"active={active} default={orgs[-1].id}",
        )
        check(
            "and it is present in the capped list, though it sorts last of all",
            any(e["id"] == active for e in entries),
            str([e["id"] for e in entries]),
        )
        user_view = SessionUser(session)
        check(
            "the typed view agrees with the capped list",
            tuple(e.id for e in user_view.orgs) == tuple(e["id"] for e in entries),
        )

        # The membership the cap dropped. It is still a membership: switching
        # reads it from the database and rebuilds the session around it.
        carried_ids = {e["id"] for e in entries}
        omitted = next((org for org in orgs if org.id not in carried_ids), None)
        check(
            "the cap left at least one membership out of the session",
            omitted is not None,
            str(sorted(carried_ids)),
        )
        if omitted is None:
            return
        switched = await switch_active_org(
            user.id, db, omitted.id, id=user.id, username=user.username
        )
        check(
            "switching into a membership the cap omitted still resolves it",
            switched["active_org_id"] == omitted.id,
            str(switched["active_org_id"]),
        )
        check(
            "and the rebuilt session carries that organization",
            any(e["id"] == omitted.id for e in switched["orgs"]),
            str([e["id"] for e in switched["orgs"]]),
        )
        check(
            "with the roles held inside it",
            "auditor" in SessionUser(switched).org_roles,
            str(sorted(SessionUser(switched).org_roles)),
        )
        check(
            "and it is still capped",
            len(switched["orgs"]) == CAP and switched["orgs_total"] == MEMBERSHIP_COUNT,
            f"{len(switched['orgs'])} of {switched['orgs_total']}",
        )
    finally:
        DEFAULTS["ORG_SESSION_MAX_MEMBERSHIPS"] = 50

    uncapped = await build_session_data(user.id, db, id=user.id, username=user.username)
    check(
        "under the shipped default every membership is carried",
        len(uncapped["orgs"]) == MEMBERSHIP_COUNT,
        f"{len(uncapped['orgs'])} entries",
    )


async def test_a_claim_beyond_the_cap_reaches_its_organization(
    db: Database, user: User, orgs: list[Organization]
) -> None:
    """The cap must bound the session, not the caller's memberships."""
    DEFAULTS["ORG_SESSION_MAX_MEMBERSHIPS"] = CAP
    try:
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        caller = SessionUser(session)
        carried = {entry.id for entry in caller.orgs}
        omitted = next(org for org in orgs if org.id not in carried)
        held = next(org for org in orgs if org.id in carried)

        resolver = make_org_resolver(MULTI)
        request = _claim(caller, omitted.slug)

        check(
            "the session alone cannot answer for a membership the cap dropped",
            _refusal(resolver, request) is not None,
            "the session-only resolver accepted it",
        )
        ref = await _lookup(resolver, _claim(caller, omitted.slug))
        check(
            "but the middleware's resolver reaches it",
            isinstance(ref, TenantRef) and ref.tenant_id == omitted.id,
            repr(ref),
        )
        by_id = await _lookup(resolver, _claim(caller, str(omitted.id)))
        check(
            "by its id as well as its slug",
            isinstance(by_id, TenantRef) and by_id.tenant_id == omitted.id,
            repr(by_id),
        )

        # The half that matters more: falling through to the database must not
        # turn "not a member" into "member".
        stranger = await make_user("session_integrity_stranger")
        # authority-write: a fixture organization; this file tests session integrity, not how one is created
        elsewhere = await Organization.objects.create(
            slug="org-elsewhere", name="Elsewhere"
        )
        await join(stranger, elsewhere)
        denied = await _lookup(resolver, _claim(caller, elsewhere.slug))
        check(
            "an organization the caller is not in is still refused",
            isinstance(denied, TenantResolutionError),
            repr(denied),
        )
        missing = await _lookup(resolver, _claim(caller, "org-no-such"))
        check(
            "and so is one that does not exist",
            isinstance(missing, TenantResolutionError),
            repr(missing),
        )

        # And the read stays off every request that does not need it.
        statements: list[str] = []

        def record(execute, sql, params):
            statements.append(sql)
            return execute(sql, params)

        with db.execute_wrapper(record):
            await _lookup(resolver, _claim(caller, held.slug))
        check(
            "a claim the session can answer reads nothing",
            statements == [],
            f"{len(statements)} statement(s)",
        )

        statements.clear()
        with db.execute_wrapper(record):
            await _lookup(resolver, _claim(caller, omitted.slug))
        check(
            "and one it cannot costs exactly one read",
            len(statements) == 1,
            f"{len(statements)} statement(s)",
        )
    finally:
        DEFAULTS["ORG_SESSION_MAX_MEMBERSHIPS"] = 50

    # Under the shipped default nothing is omitted, so nothing falls through.
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    uncapped = SessionUser(session)
    statements = []

    def record_uncapped(execute, sql, params):
        statements.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(record_uncapped):
        refused = await _lookup(
            make_org_resolver(MULTI), _claim(uncapped, "org-no-such")
        )
    check(
        "an uncapped session refuses an unknown claim from the session alone",
        isinstance(refused, TenantResolutionError) and statements == [],
        f"{refused!r} statements={len(statements)}",
    )


async def test_a_rebuild_keeps_what_the_application_stored(
    db: Database, user: User, orgs: list[Organization]
) -> None:
    """Rebuilding replaces what it recomputes and preserves everything else."""
    live = await build_session_data(user.id, db, id=user.id, username=user.username)
    live["cart_id"] = "cart-8812"
    live["locale"] = "fr-CA"
    live["role"] = "operator"

    extra = carry_forward_session(live)
    check(
        "the carried part holds the application's own keys",
        extra.get("cart_id") == "cart-8812"
        and extra.get("locale") == "fr-CA"
        and extra.get("role") == "operator",
        str(sorted(extra)),
    )
    for derived in ("groups", "permissions", "orgs", "active_org_id", "org_roles"):
        check(
            f"and does NOT carry {derived}, which the rebuild recomputes",
            derived not in extra,
        )

    rebuilt = await build_session_data(user.id, db, id=user.id, **extra)
    check(
        "an application key set before the rebuild survives it",
        rebuilt.get("cart_id") == "cart-8812" and rebuilt.get("locale") == "fr-CA",
        str(sorted(rebuilt)),
    )
    check(
        "so does the identity the caller put there",
        rebuilt.get("username") == user.username,
        str(rebuilt.get("username")),
    )
    check(
        "and the authorization state is current, not carried",
        rebuilt["active_org_id"] == orgs[-1].id
        and len(rebuilt["orgs"]) == MEMBERSHIP_COUNT,
        f"{rebuilt['active_org_id']} / {len(rebuilt['orgs'])}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)

        checker = PermissionChecker(db)
        await checker.create_default_permissions("project", "Project")

        user = await make_user("session_integrity")
        orgs: list[Organization] = []
        for index in range(MEMBERSHIP_COUNT):
            # authority-write: fixture organizations; this file tests session integrity, not how one is created
            org = await Organization.objects.create(
                slug=f"org-{index:02d}", name=f"Org {index:02d}"
            )
            # The LAST organization is the default membership, so it sorts
            # past the cap and the "active survives the cap" check is real.
            await join(user, org, default=index == MEMBERSHIP_COUNT - 1)
            await checker.create_group("auditor", tenant=TenantKey.org(org.id))
            await checker.grant_role(user.id, "auditor", tenant=TenantKey.org(org.id))
            await checker.grant_tenant_perm(
                user.id, "view_project", "project", TenantKey.org(org.id)
            )
            orgs.append(org)

        install_session_enrichment(MULTI)

        print("\n── A superuser is one in every container ──")
        await test_a_superuser_is_one_in_every_container(db, user, orgs[-1])

        print("\n── The membership list is bounded ──")
        await test_the_membership_list_is_bounded(db, user, orgs)

        print("\n── A claim beyond the cap reaches its organization ──")
        await test_a_claim_beyond_the_cap_reaches_its_organization(db, user, orgs)

        print("\n── A rebuild keeps what the application stored ──")
        await test_a_rebuild_keeps_what_the_application_stored(db, user, orgs)
    finally:
        uninstall_session_enrichment()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
