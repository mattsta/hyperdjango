# hyper-test: db_isolated
"""`hyper doctor` knows the organizational layer exists.

What was wrong
--------------
The doctor had thirty-odd checks in seven categories and ``grep -rn org
hyperdjango/doctor/`` returned nothing. A deployment could be running the
organizational layer and be half-broken in ways a catalog query answers in
milliseconds, and the doctor reported all green:

* the partial UNIQUE index carrying "one default membership per user" absent —
  ``ensure_org_tables`` does not retry a failed index creation, so the table
  exists, every write succeeds, and a user quietly acquires two default
  organizations;
* the role templates never seeded, so every membership write fails at
  ``_role_group``;
* an organization with no active owner: nobody can transfer it, change its plan
  or take it out of service, because both of those demand the owner ROLE;
* a subscription naming a plan the code no longer declares, which entitles
  nothing and releases nothing on the next ``set_plan``;
* more active members than seats, because the seat gate only refuses the NEXT
  join;
* ``ORG_API_KEY_CACHE_TTL_SECONDS`` set high enough that a key revoked during an
  incident keeps authenticating on every other worker for that long;
* ``ORG_*`` settings that do not build a policy at all, which is a process that
  will not start.

What this proves
----------------
Each verdict is produced against a database and a settings state this test
constructs, and then the OPPOSITE state is constructed and the verdict changes.
A check that returned a constant would fail half of these:

* the ``orgs`` category is registered AND runs under ``run_doctor``;
* a database with no organization tables SKIPs with that reason, so the doctor
  stays quiet on an application that never installed the layer;
* a prepared database passes every database-backed check;
* the introspection pass names the same verdicts, in the same order, whether
  it read the rows or skipped — ``deletions`` and ``aliases`` included;
* dropping ``idx_membership_default`` FAILs ``tables`` and names the index;
* dropping a table FAILs ``tables`` and names it and ``hyper setup``;
* deleting the role templates FAILs ``role_templates``; revoking one
  permission from one of them WARNs;
* an organization with no owner WARNs ``owners``, and deleting it clears it;
* seats below the active member count WARNs ``seats``, while ``seats = 0``
  stays a PASS because zero is unlimited;
* a subscription on an undeclared plan FAILs ``plans``, a plan whose metered
  cap names an undeclared meter FAILs it too, and no bound registry SKIPs;
* a REJECT cap with enforcement off FAILs ``quota_enforcement``;
* a long TTL WARNs ``api_key_ttl`` and 0 PASSes it;
* ``personal_org`` with invite-only signup FAILs ``policy``, and so does a
  settings combination that builds no policy at all.

Run: uv run hyper-test orgs_doctor
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from unittest.mock import patch

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import Group, User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.database import Database, set_db
from hyperdjango.doctor import run_doctor
from hyperdjango.doctor._checks_orgs import (
    SCHEMA_CHECKS,
    check_api_key_ttl,
    check_org_policy,
    check_org_schema,
    check_quota_enforcement,
)
from hyperdjango.doctor._registry import (
    CheckStatus,
    DoctorContext,
    get_all_categories,
    get_checks,
)
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import plans as plans_module
from hyperdjango.orgs.metering import HTTP_REQUESTS_METER, ensure_org_meters
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
    bind_plan_registry,
    bound_plan_registry,
    set_plan,
)
from hyperdjango.orgs.roles import role_group_name
from hyperdjango.orgs.service import (
    ORG_ROLE_PERMISSIONS,
    OWNER_ROLE,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.write_authority import authority_objects

DB_URL = isolated_database_url()

DEFAULT_INDEX = "idx_membership_default"

# The checks are SYNCHRONOUS and open their own connection inside
# ``asyncio.run`` — which is exactly what `hyper doctor` does, and what a test
# holding an event loop open around them cannot let happen. So every database
# step here is its own short-lived loop, and the checks are called from plain
# synchronous code between them.


def _with_db[T](step: Callable[[Database], Awaitable[T]]) -> T:
    async def _run() -> T:
        db = Database(DB_URL, max_size=4)
        await db.connect()
        set_db(db)
        try:
            return await step(db)
        finally:
            await db.disconnect()

    return asyncio.run(_run())


def _ctx() -> DoctorContext:
    return DoctorContext(database_url=DB_URL)


def _results() -> dict[str, tuple[CheckStatus, str]]:
    """Every schema-derived verdict, by check name."""
    return {
        result.name: (
            result.status,
            f"{result.message} | {result.detail} | {result.hint}",
        )
        for result in check_org_schema(_ctx())
    }


# ── Fixture steps ────────────────────────────────────────────────────────


async def _reset_schema(db: Database) -> None:
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)


async def _build_deployment(db: Database) -> int:
    """A correct installation: tables, roles, meters, two members, a plan."""
    await ensure_org_tables(db)
    roles = await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()
    await ensure_org_meters(engine)

    owner = await User.objects.using(db).create(
        username="doctor-owner", email="owner@example.test", password_hash="x"
    )
    member = await User.objects.using(db).create(
        username="doctor-member", email="member@example.test", password_hash="x"
    )
    # authority-write: a fixture organization; this file tests the doctor, not how one is created
    org = await Organization.objects.using(db).create(
        slug="acme", name="Acme", owner_user_id=owner.id
    )
    checker = PermissionChecker(db)
    for user, role in ((owner, OWNER_ROLE), (member, "member")):
        # authority-write: the fixture the doctor READS has to exist before any
        # membership workflow can be exercised against it, and the service's
        # own create path needs an actor who is already a member
        await Membership.objects.using(db).create(
            user_id=user.id,
            org_id=org.id,
            state=MembershipState.ACTIVE,
            is_default=True,
        )
        await checker.grant_role(user.id, roles[role], tenant=TenantKey.org(org.id))

    await set_plan(org.id, "pro", _registry(), engine=engine, db=db)
    return org.id


_REGISTRY: PlanRegistry | None = None


def _registry() -> PlanRegistry:
    """The application's plans — one plan, one metered cap on a real meter."""
    global _REGISTRY
    if _REGISTRY is None:
        registry = PlanRegistry()
        registry.register(
            Plan(
                name="pro",
                seats=50,
                entitlements=frozenset({"reports"}),
                limits=(
                    Limit(
                        feature="calls",
                        value=1000,
                        meter=HTTP_REQUESTS_METER,
                        dimension="requests",
                        enforcement=Enforcement.WARN,
                    ),
                ),
            ),
            default=True,
        )
        _REGISTRY = registry
    return _REGISTRY


# ── Checks ───────────────────────────────────────────────────────────────


def test_category_is_registered_and_runs() -> None:
    check(
        "the orgs category is registered",
        "orgs" in get_all_categories(),
        repr(get_all_categories()),
    )
    check(
        "it has checks",
        len(get_checks("orgs")) >= 4,
        f"{len(get_checks('orgs'))} registered",
    )
    report = run_doctor(skip_db=True, output_format="json", category_filter="orgs")
    names = {
        result.name
        for summary in report.categories
        if summary.name == "orgs"
        for result in summary.checks
    }
    for expected in (
        "tables",
        "role_templates",
        "orphaned",
        "grants",
        "seats",
        "plans",
        "quota_enforcement",
        "api_key_ttl",
        "policy",
    ):
        check(
            f"{expected} produced a result under run_doctor",
            expected in names,
            str(sorted(names)),
        )


def test_uninstalled_database_skips() -> None:
    results = _results()
    check(
        "a database with no organization tables SKIPs every schema check",
        all(status is CheckStatus.SKIP for status, _ in results.values()),
        str({k: v[0] for k, v in results.items()}),
    )
    check(
        "and says why",
        "No organization tables" in results["tables"][1],
        results["tables"][1],
    )


def test_every_verdict_is_named_on_every_path() -> None:
    """The introspection pass reports one verdict per name in SCHEMA_CHECKS,
    whether it read the rows or could not.

    The names a SKIP path reports come from SCHEMA_CHECKS; the names a full
    read reports come from the result builders. When the ``deletions`` and
    ``aliases`` verdicts were added only to the builders, a database without
    the layer (or with a table missing) reported neither, so a JSON consumer
    keyed on check names saw them vanish instead of SKIP.
    """
    read = [result.name for result in check_org_schema(_ctx())]
    skipped = [result.name for result in check_org_schema(DoctorContext(skip_db=True))]
    check(
        "a full read reports exactly SCHEMA_CHECKS, in order",
        read == list(SCHEMA_CHECKS),
        f"{read} vs {list(SCHEMA_CHECKS)}",
    )
    check(
        "a skipped read reports the same names as SKIPs",
        skipped == read,
        f"{skipped} vs {read}",
    )


def test_prepared_database_passes() -> None:
    results = _results()
    for name in ("tables", "role_templates", "orphaned", "grants", "seats", "plans"):
        check(
            f"{name} passes on a prepared deployment",
            results[name][0] is CheckStatus.PASS,
            f"{results[name][0]} — {results[name][1]}",
        )


def test_missing_default_index_fails() -> None:
    _with_db(lambda db: db.execute(f"DROP INDEX IF EXISTS {DEFAULT_INDEX}"))
    status, text = _results()["tables"]
    check(
        "a missing default-membership index FAILs the tables check",
        status is CheckStatus.FAIL,
        f"{status} — {text}",
    )
    check("the failure names the index", DEFAULT_INDEX in text, text)
    check("and says what breaks without it", "default membership" in text, text)
    _with_db(ensure_org_tables)
    check(
        "recreating it passes again",
        _results()["tables"][0] is CheckStatus.PASS,
        str(_results()["tables"]),
    )


def test_missing_table_fails() -> None:
    table = SubscriptionPeriod._meta.table
    _with_db(lambda db: db.execute(f"DROP TABLE IF EXISTS {table} CASCADE"))
    status, text = _results()["tables"]
    check(
        "a missing organization table FAILs",
        status is CheckStatus.FAIL,
        f"{status} — {text}",
    )
    check(
        "the failure names the table and the command that creates it",
        table in text and "hyper setup" in text,
        text,
    )
    _with_db(ensure_org_tables)


async def _delete_role_templates(db: Database) -> int:
    return (
        # authority-write: the half-installed state under test — role templates
        # gone — is one the organization service never leaves behind
        await authority_objects(Group, OrgService)
        .using(db)
        .filter(
            name__in=[role_group_name(role) for role in ORG_ROLE_PERMISSIONS],
            tenant_id__isnull=True,
        )
        .delete()
    )


def test_missing_role_templates_fail() -> None:
    removed = _with_db(_delete_role_templates)
    check("the role templates were removed", removed >= 1, str(removed))
    status, text = _results()["role_templates"]
    check(
        "missing role templates FAIL", status is CheckStatus.FAIL, f"{status} — {text}"
    )
    check(
        "the failure names a missing role and the call that seeds it",
        OWNER_ROLE in text and "ensure_org_roles" in text,
        text,
    )
    _with_db(ensure_org_roles)
    check(
        "re-seeding them passes again",
        _results()["role_templates"][0] is CheckStatus.PASS,
        str(_results()["role_templates"]),
    )

    # And the half re-seeding does NOT put back. A role grant is a row naming
    # the template group, and that foreign key cascades, so deleting the
    # templates took every member's role in every organization with them. The
    # groups exist again, the memberships were never touched, and the doctor
    # said green: the members can be seen, the roles cannot, and each half
    # looks correct on its own.
    status, text = _results()["grants"]
    check(
        "re-seeding the templates does not put back the grants they cascaded",
        status is CheckStatus.FAIL,
        f"{status} — {text}",
    )
    check(
        "and the failure names the organization and the member left roleless",
        "acme" in text and "no role" in text,
        text,
    )
    _with_db(_regrant_roles)
    check(
        "re-granting the roles clears it",
        _results()["grants"][0] is CheckStatus.PASS,
        str(_results()["grants"]),
    )

    # The seed itself is upsert-by-name, so running it over a healthy database
    # leaves every grant where it was — which is what makes re-seeding safe and
    # the cascade above somebody else's deletion.
    before = _with_db(_count_grants)
    _with_db(ensure_org_roles)
    after = _with_db(_count_grants)
    check(
        "re-seeding a healthy database keeps every grant",
        before == after and before > 0,
        f"{before} before, {after} after",
    )
    check(
        "and the grants check still passes",
        _results()["grants"][0] is CheckStatus.PASS,
        str(_results()["grants"]),
    )


async def _count_grants(db: Database) -> int:
    """How many organization-scoped role grants this database holds."""
    return int(
        await db.query_val(
            "SELECT count(*) FROM hyper_user_groups WHERE tenant_id IS NOT NULL"
        )
        or 0
    )


async def _regrant_roles(db: Database) -> None:
    """Put back the role each active member held, as the write authority would."""
    roles = await ensure_org_roles(db)
    checker = PermissionChecker(db)
    rows = await db.query(
        "SELECT m.user_id, m.org_id, o.owner_user_id FROM hyper_memberships m "
        "JOIN hyper_organizations o ON o.id = m.org_id"
    )
    for row in rows:
        role = OWNER_ROLE if row["user_id"] == row["owner_user_id"] else "member"
        await checker.grant_role(
            row["user_id"], roles[role], tenant=TenantKey.org(row["org_id"])
        )


async def _revoke_one_owner_permission(db: Database) -> None:
    owner = (
        await Group.objects.using(db)
        .filter(name=role_group_name(OWNER_ROLE), tenant_id__isnull=True)
        .first()
    )
    await db.execute(
        "DELETE FROM hyper_group_permissions WHERE group_id = $1 AND permission_id IN "
        "(SELECT id FROM hyper_permissions WHERE codename = $2 AND model_name = $3)",
        owner.id,
        "add",
        "membership",
    )


def test_role_template_permission_gap_warns() -> None:
    _with_db(_revoke_one_owner_permission)
    status, text = _results()["role_templates"]
    check(
        "a role template below its declared permissions WARNs",
        status is CheckStatus.WARN,
        f"{status} — {text}",
    )
    check(
        "the warning names the role and the permission it lost",
        OWNER_ROLE in text and "membership.add" in text,
        text,
    )
    _with_db(ensure_org_roles)


async def _add_ownerless_org(db: Database) -> int:
    # authority-write: an ownerless organization is the finding under test, and the service never writes one
    org = await Organization.objects.using(db).create(slug="no-owner", name="No Owner")
    return org.id


def test_ownerless_org_warns() -> None:
    org_id = _with_db(_add_ownerless_org)
    status, text = _results()["owners"]
    check(
        "an organization with no active owner WARNs",
        status is CheckStatus.WARN,
        f"{status} — {text}",
    )
    check("the warning names the organization", "no-owner" in text, text)
    check(
        "and says what cannot be done to it",
        "transfer ownership" in text or "plan" in text,
        text,
    )
    _with_db(
        # authority-write: removes the planted ownerless organization, a row the
        # service would never have written to begin with
        lambda db: (
            authority_objects(Organization, OrgService)
            .using(db)
            .filter(id=org_id)
            .delete()
        )
    )
    check(
        "removing it clears the warning",
        _results()["owners"][0] is CheckStatus.PASS,
        str(_results()["owners"]),
    )


def _set_seats(org_id: int, seats: int) -> None:
    async def step(db: Database) -> None:
        await (
            # authority-write: the state under test is one the write authority would
            # never produce — a seat count below the members already inside it —
            # which is exactly why the doctor has to be able to find it
            authority_objects(SubscriptionPeriod, plans_module)
            .using(db)
            .filter(org_id=org_id, ended_at__isnull=True)
            .update(seats=seats)
        )

    _with_db(step)


def test_oversubscribed_seats_warn(org_id: int) -> None:
    _set_seats(org_id, 1)
    status, text = _results()["seats"]
    check(
        "more active members than seats WARNs",
        status is CheckStatus.WARN,
        f"{status} — {text}",
    )
    check(
        "the warning shows the arithmetic",
        "active members" in text and "seats" in text,
        text,
    )
    _set_seats(org_id, 50)
    check("raising the seats clears it", _results()["seats"][0] is CheckStatus.PASS)

    _set_seats(org_id, 0)
    check(
        "seats = 0 is unlimited, not a cap of nothing",
        _results()["seats"][0] is CheckStatus.PASS,
        str(_results()["seats"]),
    )

    # "Holds" is judged at one reading of the PLATFORM's clock, the clock
    # the layer's own reads (SubscriptionPeriod.current) judge periods at --
    # not the database's now(), which a moved clock does not move. A day
    # before the period began on that clock, no period holds, so none is over
    # its seats.
    _set_seats(org_id, 1)
    with shifted_wall_clock() as clock:
        clock.step_back(timedelta(days=1))
        earlier = _results()["seats"]
    check(
        "the doctor judges a period on the platform clock the layer reads it at",
        earlier[0] is CheckStatus.PASS and _results()["seats"][0] is CheckStatus.WARN,
        str(earlier),
    )
    _set_seats(org_id, 50)


def _set_plan_name(org_id: int, name: str) -> None:
    async def step(db: Database) -> None:
        await (
            # authority-write: set_plan refuses a name the registry does not hold, so
            # the row naming a plan the code no longer declares — what a deleted plan
            # leaves behind — can only be written around it
            authority_objects(SubscriptionPeriod, plans_module)
            .using(db)
            .filter(org_id=org_id, ended_at__isnull=True)
            .update(plan=name)
        )

    _with_db(step)


def test_plans_check(org_id: int) -> None:
    _set_plan_name(org_id, "ghost")
    status, text = _results()["plans"]
    check(
        "a subscription on an undeclared plan FAILs",
        status is CheckStatus.FAIL,
        f"{status} — {text}",
    )
    check("the failure names the plan", "ghost" in text, text)
    _set_plan_name(org_id, "pro")

    # A plan whose metered cap names a meter nothing declared: set_plan would
    # raise on it, so the doctor should see it before set_plan does.
    phantom = PlanRegistry()
    phantom.register(
        Plan(
            name="pro",
            seats=50,
            entitlements=frozenset(),
            limits=(
                Limit(
                    feature="calls",
                    value=100,
                    meter="nowhere",
                    dimension="requests",
                    enforcement=Enforcement.WARN,
                ),
            ),
        ),
        default=True,
    )
    bind_plan_registry(phantom)
    try:
        status, text = _results()["plans"]
        check(
            "a metered cap naming an undeclared meter FAILs",
            status is CheckStatus.FAIL,
            f"{status} — {text}",
        )
        check("the failure names the meter", "nowhere" in text, text)
    finally:
        bind_plan_registry(_registry())

    check(
        "restoring the real registry passes again",
        _results()["plans"][0] is CheckStatus.PASS,
        str(_results()["plans"]),
    )


def test_plans_skips_without_a_registry() -> None:
    """The doctor never loads the application, so this is the common case."""
    bind_plan_registry(None)
    try:
        status, text = _results()["plans"]
        check(
            "with no bound registry the plans check SKIPs rather than guessing",
            status is CheckStatus.SKIP,
            f"{status} — {text}",
        )
        check(
            "and says how to make it answerable",
            "does not load the application" in text,
            text,
        )
    finally:
        bind_plan_registry(_registry())


def test_quota_enforcement() -> None:
    rejecting = PlanRegistry()
    rejecting.register(
        Plan(
            name="pro",
            seats=50,
            entitlements=frozenset(),
            limits=(
                Limit(
                    feature="calls",
                    value=100,
                    meter=HTTP_REQUESTS_METER,
                    dimension="requests",
                    enforcement=Enforcement.REJECT,
                ),
            ),
        ),
        default=True,
    )
    bind_plan_registry(rejecting)
    try:
        with patch.dict(DEFAULTS, {"ORG_ENFORCE_QUOTAS": False}, clear=False):
            clear_settings_cache()
            results = check_quota_enforcement(_ctx())
        clear_settings_cache()
        check(
            "a REJECT cap with enforcement off FAILs",
            results[0].status is CheckStatus.FAIL,
            f"{results[0].status} — {results[0].message}",
        )
        check(
            "the failure names the offending cap and both ways out",
            "pro.calls" in results[0].detail
            and "ORG_ENFORCE_QUOTAS" in results[0].hint,
            f"{results[0].detail} | {results[0].hint}",
        )

        with patch.dict(DEFAULTS, {"ORG_ENFORCE_QUOTAS": True}, clear=False):
            clear_settings_cache()
            results = check_quota_enforcement(_ctx())
        clear_settings_cache()
        check(
            "with enforcement on it passes",
            results[0].status is CheckStatus.PASS,
            results[0].message,
        )
    finally:
        bind_plan_registry(_registry())


def test_api_key_ttl() -> None:
    with patch.dict(DEFAULTS, {"ORG_API_KEY_CACHE_TTL_SECONDS": 300}, clear=False):
        clear_settings_cache()
        results = check_api_key_ttl(_ctx())
    clear_settings_cache()
    check(
        "a long cache TTL WARNs",
        results[0].status is CheckStatus.WARN,
        f"{results[0].status} — {results[0].message}",
    )
    check(
        "the warning explains the cross-process revocation window",
        "revocation window" in results[0].message
        and "worker process" in results[0].detail,
        f"{results[0].message} | {results[0].detail}",
    )

    with patch.dict(DEFAULTS, {"ORG_API_KEY_CACHE_TTL_SECONDS": 0}, clear=False):
        clear_settings_cache()
        results = check_api_key_ttl(_ctx())
    clear_settings_cache()
    check(
        "0 — caching off — passes and says revocation is immediate",
        results[0].status is CheckStatus.PASS and "immediate" in results[0].message,
        f"{results[0].status} — {results[0].message}",
    )

    with patch.dict(DEFAULTS, {"ORG_API_KEY_CACHE_TTL_SECONDS": 5}, clear=False):
        clear_settings_cache()
        results = check_api_key_ttl(_ctx())
    clear_settings_cache()
    check(
        "the default passes", results[0].status is CheckStatus.PASS, results[0].message
    )


def test_policy_check() -> None:
    with patch.dict(
        DEFAULTS, {"ORG_PERSONAL": True, "ORG_SIGNUP": "invite"}, clear=False
    ):
        clear_settings_cache()
        results = check_org_policy(_ctx())
    clear_settings_cache()
    check(
        "personal organizations under invite-only signup FAIL",
        results[0].status is CheckStatus.FAIL,
        f"{results[0].status} — {results[0].message}",
    )
    check(
        "the failure names both settings",
        "ORG_PERSONAL" in results[0].message and "ORG_SIGNUP" in results[0].message,
        results[0].message,
    )

    with patch.dict(DEFAULTS, {"ORG_HEADER": "X-Org-Id"}, clear=False):
        clear_settings_cache()
        results = check_org_policy(_ctx())
    clear_settings_cache()
    check(
        "settings that do not build a policy at all FAIL",
        results[0].status is CheckStatus.FAIL
        and "do not build a policy" in results[0].message,
        f"{results[0].status} — {results[0].message}",
    )

    with patch.dict(DEFAULTS, {"ORG_REQUIRE": False}, clear=False):
        clear_settings_cache()
        results = check_org_policy(_ctx())
    clear_settings_cache()
    check(
        "ORG_REQUIRE off WARNs — it is the fail-open shape",
        results[0].status is CheckStatus.WARN,
        f"{results[0].status} — {results[0].message}",
    )

    clear_settings_cache()
    results = check_org_policy(_ctx())
    check(
        "the defaults build a fail-closed policy and pass",
        results[0].status is CheckStatus.PASS,
        f"{results[0].status} — {results[0].message}",
    )


def main() -> bool:
    previous = bound_plan_registry()
    try:
        _with_db(_reset_schema)

        print("\n── the category is registered and runs ──")
        test_category_is_registered_and_runs()

        print("\n── a database with no organizations stays quiet ──")
        test_uninstalled_database_skips()

        bind_plan_registry(_registry())
        org_id = _with_db(_build_deployment)

        print("\n── a prepared deployment passes ──")
        test_prepared_database_passes()
        test_every_verdict_is_named_on_every_path()

        print("\n── and each defect produces its own verdict ──")
        # Ordered by how much of the fixture each one destroys. Deleting the
        # global role groups cascades away every role GRANT that referenced
        # them, and dropping the subscription table takes the subscription row
        # with it — so the checks that need an owned, subscribed organization
        # run first and the two demolitions run last.
        test_missing_default_index_fails()
        test_ownerless_org_warns()
        test_oversubscribed_seats_warn(org_id)
        test_plans_check(org_id)
        test_plans_skips_without_a_registry()
        test_role_template_permission_gap_warns()
        test_missing_role_templates_fail()
        test_missing_table_fails()

        print("\n── settings-only checks ──")
        test_quota_enforcement()
        test_api_key_ttl()
        test_policy_check()
    finally:
        bind_plan_registry(previous)
    return finish()


if __name__ == "__main__":
    run_main(main)
