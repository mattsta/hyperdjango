"""A plan binding rewrites the quota rows it projected, never an application's.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_quota_ownership

What was wrong
--------------
``set_plan`` projects each metered cap of the plan onto the organization's
meter account through ``MeterEngine.set_quota``, an upsert on (account,
dimension, period). An application that had set its own cap on the same
account, meter, dimension and period — a negotiated allowance, an abuse
clamp — shared that one row with the plan, and the next plan binding (an
upgrade, a downgrade, the default plan's cap written as what follows a period's
end) silently overwrote it. The quota boundary moves on a trial's conversion or
a cancellation reached the application's row too. Nothing recorded whose cap a
row was, so nothing could tell an application's decision from a plan's.

What this proves
----------------
A quota row records its owner. On a quota table from before the owner existed,
``MeterEngine.ensure_tables`` adds the column and an existing row reads as the
plan's — so the next binding rewrites it, as every binding did. An application's
``set_quota`` takes the row over: binding another plan leaves its cap exactly
as the application set it (and reports it as written=False), a trial's end
does not bound it, and the doctor's ``orgs/app_quotas`` check lists it. An
organization without an application row gets the plan's cap and the plan's
boundary. ``release_quota`` hands the row back, after which the next binding
rewrites it as the plan's.

The trials are opened for longer than any file may run (``HOLDS``) and ended by
``cancel_subscription`` once the checks that need them holding are done: a
trial that ran out on its own a literal second after it began raced every
awaited write between its start and those checks, and inside a busy suite the
second before a check is not a second the host promises. The far side of
those ends is reached by moving the platform's wall clock just past them
(``testkit.clock``), not by waiting for it.

Peak RSS: 155 MB (measured) — a few rows.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_orgs import check_app_quotas
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.metering import MeterEngine, MeterQuota, QuotaSource, org_account
from hyperdjango.orgs.metering import (
    HTTP_REQUESTS_METER,
    ensure_org_meters,
    provision_org_account,
)
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import (
    Limit,
    Plan,
    PlanRegistry,
    cancel_subscription,
    set_plan,
    start_trial,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)

FREE_CAP = 5
PRO_CAP = 1000
APP_CAP = 50

#: How long a trial is opened for: longer than the runner lets any file live,
#: so the checks that need it holding run while it holds. The test ends it.
HOLDS = timedelta(days=1)


def _requests(value: float) -> Limit:
    return Limit("requests", value, meter=HTTP_REQUESTS_METER, dimension="requests")


PLANS = PlanRegistry()
NOTHING: frozenset[str] = frozenset()
PLANS.register(
    Plan(name="free", seats=0, entitlements=NOTHING, limits=(_requests(FREE_CAP),)),
    default=True,
)
PLANS.register(
    Plan(name="pro", seats=0, entitlements=NOTHING, limits=(_requests(PRO_CAP),))
)


async def _cap(engine: MeterEngine, org_id: int) -> float:
    decision = await engine.check_quota(
        org_account(org_id), HTTP_REQUESTS_METER, "requests", "monthly"
    )
    return decision.limit_value


async def _row(db: Database, org_id: int) -> MeterQuota:
    rows = (
        await MeterQuota.objects.using(db).filter(account_id=org_account(org_id)).all()
    )
    assert len(rows) == 1, rows
    return rows[0]


def _doctor() -> tuple[CheckStatus, str]:
    (result,) = check_app_quotas(DoctorContext(database_url=DB_URL))
    return result.status, result.detail


async def test_legacy_row_is_the_plans(
    db: Database, engine: MeterEngine, org_id: int
) -> None:
    await set_plan(org_id, "free", PLANS, engine=engine)
    # A quota table from before the owner was recorded, holding that row.
    await db.execute("ALTER TABLE hyper_meter_quotas DROP COLUMN source")
    await engine.ensure_tables()
    row = await _row(db, org_id)
    check(
        "ensure_tables adds the owner, and the existing row reads as the plan's",
        row.source is QuotaSource.PLAN,
        repr(row),
    )
    await set_plan(org_id, "pro", PLANS, engine=engine)
    check(
        "so the next binding rewrites it, as every binding did",
        await _cap(engine, org_id) == PRO_CAP,
    )


async def test_application_row_outranks_the_plan(
    db: Database,
    engine: MeterEngine,
    org_id: int,
    other_id: int,
    clock: ShiftedClock,
) -> None:
    await set_plan(org_id, "free", PLANS, engine=engine)
    written = await engine.set_quota(
        org_account(org_id), HTTP_REQUESTS_METER, "requests", "monthly", APP_CAP
    )
    check("the application's set_quota writes", written)
    row = await _row(db, org_id)
    check(
        "and takes the row over",
        row.source is QuotaSource.APP and row.limit_value == APP_CAP,
        repr(row),
    )
    await set_plan(org_id, "pro", PLANS, engine=engine)
    check(
        "binding another plan leaves the application's cap as it was set",
        await _cap(engine, org_id) == APP_CAP,
    )
    projected = await engine.set_quota(
        org_account(org_id),
        HTTP_REQUESTS_METER,
        "requests",
        "monthly",
        PRO_CAP,
        source=QuotaSource.PLAN,
    )
    check("a plan projection onto it reports that it wrote nothing", not projected)

    await start_trial(org_id, "pro", PLANS, length=HOLDS, engine=engine)
    await start_trial(other_id, "pro", PLANS, length=HOLDS, engine=engine)
    row = await _row(db, org_id)
    check(
        "a trial's end does not bound the application's row",
        row.valid_until is None and row.source is QuotaSource.APP,
        repr(row),
    )
    other = await _row(db, other_id)
    check(
        "while an organization without one gets the plan's cap and boundary",
        other.source is QuotaSource.PLAN
        and other.valid_until is not None
        and await _cap(engine, other_id) == PRO_CAP,
        repr(other),
    )
    # Both trials end now; the checks below read the far side of both ends.
    ended = await cancel_subscription(org_id, reason="trial ended")
    other_ended = await cancel_subscription(other_id, reason="trial ended")
    check("both trials are ended", ended is not None and other_ended is not None)
    clock.advance_past(max(ended.valid_until, other_ended.valid_until))
    check(
        "past the trial's end the application's cap still holds",
        await _cap(engine, org_id) == APP_CAP,
    )
    check(
        "and the other organization falls to the default plan's",
        await _cap(engine, other_id) == FREE_CAP,
    )

    status, detail = await asyncio.to_thread(_doctor)
    check(
        "the doctor lists the application's quota on the organization",
        status is CheckStatus.WARN
        and org_account(org_id) in detail
        and org_account(other_id) not in detail,
        f"{status}: {detail}",
    )

    released = await engine.release_quota(
        org_account(org_id), HTTP_REQUESTS_METER, "requests", "monthly"
    )
    check("release_quota hands the row back", released)
    await set_plan(org_id, "pro", PLANS, engine=engine)
    row = await _row(db, org_id)
    check(
        "after which the next binding rewrites it as the plan's",
        row.source is QuotaSource.PLAN and await _cap(engine, org_id) == PRO_CAP,
        repr(row),
    )
    status, _ = await asyncio.to_thread(_doctor)
    check(
        "and the doctor has nothing to list", status is CheckStatus.PASS, repr(status)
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
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_meters(engine)
        await ensure_org_roles(db)
        service = OrgService(db, POLICY, registry=PLANS, engine=engine)
        owner = await User.objects.create(
            username="own_owner", email="own@example.test", password_hash="x"
        )
        orgs = []
        for slug in ("legacy", "clamped", "plain"):
            org = await service.create_org(owner, slug, slug.title())
            await provision_org_account(org.id, db=db)
            orgs.append(org.id)

        print("\n── a row from before the owner existed is the plan's ──")
        await test_legacy_row_is_the_plans(db, engine, orgs[0])
        print("\n── an application's row outranks every plan binding ──")
        with shifted_wall_clock() as clock:
            await test_application_row_outranks_the_plan(
                db, engine, orgs[1], orgs[2], clock
            )
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
