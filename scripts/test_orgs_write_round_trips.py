#!/usr/bin/env python3
"""What an organization write costs the database, counted at the driver.

Every organization mutation runs inside the organization's row lock, so each
round trip it spends is time every other writer to that organization waits.
Creating one organization cost 40 of them — 24 statements and 16 transaction
control statements — for what is one organization row, one membership, one
role grant, two meter accounts, one subscription period and two audit rows.
The rest was fixed overhead, stacked by helpers each of which was correct on
its own:

- the role an organization grants was resolved with two lookups, the
  organization's own role and then the global template, on every grant, rank
  check and owner count;
- each meter account was a locking read and an insert, each in a savepoint —
  six round trips an account;
- the subscription period took the ledger key's lock three times (``set_plan``,
  then ``replace``, then the ``open`` inside it), each nested call in its own
  savepoint;
- the slug check loaded the whole organization row, settings blob included,
  then asked the alias ledger in a second statement.

Now the role is one ranked lookup, a meter account is one
``INSERT ... ON CONFLICT`` statement, the period is opened under the lock the
binding already holds (``IntervalLedgerMixin.replace_held``), and the slug check
is one ``EXISTS`` statement. The owner role grant is one INSERT that leaves an
existing grant alone, not a read and then an insert. Creating an organization
costs 22 round trips: one of them is the period ledger's latest boundary,
read under the key's lock (``IntervalLedgerMixin.held_now``), so a host whose
clock is behind binds a plan after the key's latest write rather than being
refused.

What this proves:

- ``create_org`` costs exactly ``CREATE_ORG_ROUND_TRIPS`` round trips (one
  BEGIN/COMMIT and one savepoint, the plan binding's), and everything it owes
  is still there afterwards: the organization, the owner's active default
  membership, the owner role grant, both meter accounts (the member's parented
  to the organization's), the subscription period on the default plan, and
  both audit rows;
- a role lookup is ONE statement and resolves what the two lookups did: the
  organization's own role over the template, the template where the
  organization owns none, and a refusal for a name no organization role
  carries;
- a meter account provisioning is one statement that keeps a name it is not
  given and brings a deactivated account back;
- a plan change on an existing organization costs ``SET_PLAN_ROUND_TRIPS``
  (it cost 16) and leaves one unbroken chain of periods;
- ``replace_held`` outside a transaction is refused, since no lock can still be
  held there;
- the one-statement slug check answers as the two-statement one did, for a
  canonical slug, a live alias, the organization's own slug and alias, and a
  free slug.

A regression that re-adds a lookup, a lock or a savepoint raises a count and
fails here.

# hyper-test: db_isolated
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import hyperdjango.database as dbmod
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    Group,
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.locks import LockOutsideTransactionError
from hyperdjango.metering import AccountType, MeterAccount, MeterEngine
from hyperdjango.orgs.metering import (
    deactivate_org_accounts,
    member_account,
    org_account,
    provision_org_account,
)
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache, set_plan
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import ADMIN_RANK, OWNER_ROLE, role_group_name
from hyperdjango.orgs.service import (
    OrgPolicyError,
    OrgService,
    ensure_org_roles,
    slug_held_elsewhere,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)

#: What creating an organization costs: 18 statements and BEGIN, one
#: SAVEPOINT/RELEASE pair (the plan binding, which is its own transaction when
#: called alone), and COMMIT. It was 40.
CREATE_ORG_ROUND_TRIPS = 22

#: What moving an existing organization to another plan costs, called alone:
#: BEGIN, the key lock, the key's latest boundary (``held_now``), the period
#: holding then, the period to close, its conditional close (a savepoint pair
#: of its own), the overlap check, the new period, COMMIT. It was 16: the lock
#: twice more and two more savepoints.
SET_PLAN_ROUND_TRIPS = 11

_CONTROL = re.compile(r"^\s*(BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)", re.IGNORECASE)


@dataclass(slots=True)
class RoundTrips:
    """Every statement one call sends, and every transaction control statement.

    Statements are seen through the platform's own ``execute_wrapper``;
    transaction control never passes through it (the transaction issues it on
    the native handle directly), so it is seen at that native call.
    """

    on: bool = False
    statements: list[str] = field(default_factory=list)
    control: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.statements) + len(self.control)

    def describe(self) -> str:
        lines = [sql[:120] for sql in self.statements]
        return f"{len(self.statements)} statements + {self.control}: {lines}"


REC = RoundTrips()
_native_execute = dbmod._db_execute


def _counting_execute(handle, sql, params):
    if REC.on and _CONTROL.match(sql):
        REC.control.append(sql)
    return _native_execute(handle, sql, params)


def _record(execute, sql, params):
    if REC.on:
        REC.statements.append(" ".join(sql.split()))
    return execute(sql, params)


async def measure[T](db: Database, call: Callable[[], Awaitable[T]]) -> T:
    REC.statements.clear()
    REC.control.clear()
    REC.on = True
    try:
        with db.execute_wrapper(_record):
            return await call()
    finally:
        REC.on = False


async def _user(name: str) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def _create_costs(db: Database, service: OrgService) -> None:
    print("\n── creating an organization ──")
    # Warm the prepared-statement and plan caches so the count is steady state.
    await service.create_org(await _user("rt-warm"), "rt-warm")
    owner = await _user("rt-owner")
    org = await measure(db, lambda: service.create_org(owner, "rt-org"))
    check(
        f"create_org costs {CREATE_ORG_ROUND_TRIPS} round trips",
        REC.total == CREATE_ORG_ROUND_TRIPS,
        REC.describe(),
    )
    check(
        "in one transaction with one savepoint",
        REC.control == ["BEGIN", "SAVEPOINT sp_2", "RELEASE SAVEPOINT sp_2", "COMMIT"],
        str(REC.control),
    )

    membership = await Membership.objects.filter(
        user_id=owner.id, org_id=org.id
    ).first()
    check(
        "the owner is an active member, and it is their default",
        membership is not None
        and membership.state is MembershipState.ACTIVE
        and membership.is_default,
        str(membership),
    )
    grants = (
        await UserGroup.objects.select_related("group_id")
        .filter(user_id=owner.id, tenant_id=org.id)
        .all()
    )
    check(
        "the owner holds the owner role inside the organization",
        [row.group_id.name for row in grants] == [role_group_name(OWNER_ROLE)],
        str([row.group_id.name for row in grants]),
    )
    accounts = {
        row.account_id: row
        for row in await MeterAccount.objects.filter(tenant_id=org.id).all()
    }
    org_row = accounts.get(org_account(org.id))
    member_row = accounts.get(member_account(owner.id, org.id))
    check(
        "the organization's meter account carries its name",
        org_row is not None
        and org_row.account_type is AccountType.ORG
        and org_row.display_name == "rt-org"
        and org_row.is_active,
        str(org_row),
    )
    check(
        "and the owner's is parented to it",
        member_row is not None
        and member_row.parent_account_id == org_account(org.id)
        and member_row.is_active,
        str(member_row),
    )
    periods = await SubscriptionPeriod.objects.filter(org_id=org.id).current().all()
    check(
        "one subscription period holds, on the default plan",
        [period.plan for period in periods] == ["team"],
        str(periods),
    )
    audit = sorted(
        row.verb for row in await ActivityEvent.objects.filter(tenant_id=org.id).all()
    )
    check(
        "and both audit rows are written: the creation and the grant",
        audit == ["create_org", "grant_role"],
        str(audit),
    )


async def _role_lookups(db: Database, service: OrgService) -> None:
    print("\n── resolving a role ──")
    owner = await _user("rt-roles")
    own = await service.create_org(owner, "rt-roles-own")
    plain = await service.create_org(owner, "rt-roles-plain")
    checker = PermissionChecker(db)
    template = await Group.objects.filter(
        name=role_group_name("admin"), tenant_id=None
    ).first()
    owned = await checker.create_group(
        role_group_name("admin"), tenant=TenantKey.org(own.id), org_rank=ADMIN_RANK
    )

    found = await measure(db, lambda: service._role_group(checker, "admin", own.id))
    check("a role lookup is one statement", REC.total == 1, REC.describe())
    check(
        "and an organization's own role wins over the template",
        found.id == owned.id and found.tenant_id == own.id,
        f"found={found.id} owned={owned.id}",
    )
    found = await measure(db, lambda: service._role_group(checker, "admin", plain.id))
    check(
        "an organization that owns none gets the template, in one statement",
        REC.total == 1 and template is not None and found.id == template.id,
        f"{REC.describe()} found={found.id}",
    )
    found = await service._role_group(checker, "admin")
    check(
        "with no organization the template answers",
        template is not None and found.id == template.id,
        str(found.id),
    )
    try:
        await service._role_group(checker, "no-such-role", own.id)
        refused = ""
    except OrgPolicyError as exc:
        refused = str(exc)
    check(
        "a name no organization role carries is refused by name",
        "'no-such-role' is not an organization role" in refused,
        refused,
    )


async def _meter_accounts(db: Database) -> None:
    print("\n── provisioning a meter account ──")
    await provision_org_account(990001, display_name="Named", db=db)
    account = await measure(db, lambda: provision_org_account(990001, db=db))
    check(
        "a provisioning is one statement",
        REC.total == 1 and REC.statements[0].startswith("INSERT"),
        REC.describe(),
    )
    check(
        "which keeps the name it was not given",
        account.display_name == "Named",
        str(account),
    )
    await deactivate_org_accounts(990001, db=db)
    account = await provision_org_account(990001, display_name="Renamed", db=db)
    stored = await MeterAccount.objects.filter(account_id=org_account(990001)).first()
    check(
        "and brings a deactivated account back, under the name it is given",
        stored is not None
        and stored.is_active
        and stored.display_name == "Renamed"
        and account.id == stored.id,
        str(stored),
    )


async def _plan_change(
    db: Database, service: OrgService, registry: PlanRegistry
) -> None:
    print("\n── changing plan ──")
    owner = await _user("rt-plan")
    org = await service.create_org(owner, "rt-plan")
    await set_plan(org.id, "pro", registry, engine=service.engine, db=db)
    period = await measure(
        db, lambda: set_plan(org.id, "team", registry, engine=service.engine, db=db)
    )
    check(
        f"a plan change costs {SET_PLAN_ROUND_TRIPS} round trips",
        REC.total == SET_PLAN_ROUND_TRIPS,
        REC.describe() + str(REC.control),
    )
    history = (
        await SubscriptionPeriod.objects.filter(org_id=org.id)
        .order_by("valid_from", "id")
        .all()
    )
    chained = all(
        earlier.valid_until == later.valid_from
        for earlier, later in zip(history, history[1:])
    )
    check(
        "and the periods are one unbroken chain ending in the new plan",
        [p.plan for p in history] == ["team", "pro", "team"]
        and chained
        and history[-1].id == period.id
        and history[-1].valid_until is None,
        str([(p.plan, p.valid_from, p.valid_until) for p in history]),
    )
    try:
        await SubscriptionPeriod.replace_held(
            {"org_id": org.id}, now=period.valid_from, valid_until=None, db=db
        )
        refused = False
    except LockOutsideTransactionError:
        refused = True
    check("replace_held outside a transaction is refused", refused)


async def _slug_checks(db: Database, service: OrgService) -> None:
    print("\n── is a slug held ──")
    owner = await _user("rt-slug")
    org = await service.create_org(owner, "rt-slug-old")
    await service.rename(owner, org, slug="rt-slug-new")
    other = await service.create_org(owner, "rt-slug-other")
    answers = {
        "canonical, asked by anyone": await slug_held_elsewhere(
            db, "rt-slug-new", None
        ),
        "canonical, asked by another": await slug_held_elsewhere(
            db, "rt-slug-new", other.id
        ),
        "live alias, asked by another": await slug_held_elsewhere(
            db, "rt-slug-old", other.id
        ),
    }
    check(
        "a canonical slug and a live alias are held against everyone else",
        all(answers.values()),
        str(answers),
    )
    own = {
        "own canonical": await slug_held_elsewhere(db, "rt-slug-new", org.id),
        "own alias": await slug_held_elsewhere(db, "rt-slug-old", org.id),
        "free": await slug_held_elsewhere(db, "rt-slug-free", None),
    }
    check(
        "and not against the organization holding them; a free slug is free",
        not any(own.values()),
        str(own),
    )
    await measure(db, lambda: slug_held_elsewhere(db, "rt-slug-old", None))
    check("the question is one statement", REC.total == 1, REC.describe())


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    dbmod._db_execute = _counting_execute
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        invalidate_plan_cache()
        registry = PlanRegistry()
        registry.register(Plan(name="team", seats=0, entitlements=frozenset()))
        registry.register(Plan(name="pro", seats=0, entitlements=frozenset()))
        service = OrgService(db, POLICY, registry=registry, engine=engine)

        await _create_costs(db, service)
        await _role_lookups(db, service)
        await _meter_accounts(db)
        await _plan_change(db, service, registry)
        await _slug_checks(db, service)
    finally:
        dbmod._db_execute = _native_execute
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
