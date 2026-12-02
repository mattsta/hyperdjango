"""A subscription period's metered caps end with the period, with no job.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_quota_follows_period

What was wrong
--------------
``set_plan`` projected a plan's metered caps onto the organization's meter
account as quota rows, and the rows said nothing about when they stopped
applying. The entitlement read already changed at a period's ``valid_until``
(a trial ends on its date: ``current_plan`` returns the default plan from that
instant), but the quota rows stayed as the last binding wrote them until some
later plan write — so an organization whose trial of a large plan had ended
kept the trial's quota for as long as nobody touched its subscription, while
everything else about it was already on the free tier. Metering enforced one
plan while the entitlement answered another.

What this proves
----------------
With a default plan capping requests at 5 and a trial plan capping them at
1000, a trial is enforced at 1000 while it holds and at 5 from the instant its
period ends — the cap changes because the clock passes the boundary the quota
row carries, not because anything rewrote the cap: the row still says 1000
with 5 next, nothing writes it between the two sides of the end, and the quota
check issues the same statements on both. ``current_plan`` changes at the same
instant. Converting the trial to an open-ended paid period takes the boundary
off the row (1000 holds with no end); cancelling brings it to the
cancellation (5 from then). A cap only the default plan declares is absent
(unlimited) while a plan without it holds, and binds from the period's end. An
older quota table gains the boundary columns from ``MeterEngine.ensure_tables``,
which now runs the additive repair.

Every period here ends only when the test ends it. A period that ended on its
own a literal second after it began raced every awaited write the test made
while it was supposed to hold: inside a busy suite the conversion's lock was
granted after the one-second trial had run out, no period held, and
``set_subscription_state`` refused with "organization 2 has no subscription
period holding" — a correct refusal of a request the test made too late. So a
period is opened for longer than any file may run (``HOLDS``), everything that
must happen while it holds happens, and then ``cancel_subscription`` ends it at
the instant the write takes its lock (the database's clock); the platform's
wall clock is then moved just past that end (``testkit.clock``) rather than
waited on, and the checks that follow read the far side of it. The refusal
itself is reproduced by converting a period after it was ended.

Peak RSS: 148 MB (measured) — a few rows.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine, MeterQuota, org_account
from hyperdjango.orgs.metering import (
    HTTP_REQUESTS_METER,
    ensure_org_meters,
    provision_org_account,
)
from hyperdjango.orgs.models import (
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Limit,
    Plan,
    PlanRegistry,
    cancel_subscription,
    current_plan,
    set_plan,
    set_subscription_state,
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

#: How long a trial is opened for: longer than the runner lets any file live,
#: so every check that needs the period holding runs while it holds, whatever
#: the host is doing. The test ends the period itself when it wants the far
#: side of the end.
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
# A plan with no requests cap at all: the default plan's cap is the only one.
PLANS.register(Plan(name="open", seats=0, entitlements=NOTHING))


async def _cap(engine: MeterEngine, org_id: int) -> float:
    """The requests cap metering enforces on the organization right now."""
    decision = await engine.check_quota(
        org_account(org_id), HTTP_REQUESTS_METER, "requests", "monthly"
    )
    return decision.limit_value


QuotaRow = dict[str, int | float | datetime | None]


async def _quota_rows(db: Database, org_id: int) -> list[QuotaRow]:
    """The organization's quota rows: the cap, its boundary, the cap after."""
    return (
        await MeterQuota.objects.using(db)
        .filter(account_id=org_account(org_id))
        .values("id", "valid_until", "limit_value", "next_limit_value")
        .all()
    )


async def test_trial_end(
    db: Database, engine: MeterEngine, org_id: int, clock: ShiftedClock
) -> None:
    await set_plan(org_id, "free", PLANS, engine=engine)
    check("on the default plan the cap is 5", await _cap(engine, org_id) == FREE_CAP)

    trial = await start_trial(org_id, "pro", PLANS, length=HOLDS, engine=engine)
    check(
        "while the trial holds, metering enforces its cap",
        await _cap(engine, org_id) == PRO_CAP,
    )
    rows_trial = await _quota_rows(db, org_id)
    check(
        "the quota row holds the trial's cap until the trial's end, the "
        "default's after",
        [
            (r["valid_until"], r["limit_value"], r["next_limit_value"])
            for r in rows_trial
        ]
        == [(trial.valid_until, float(PRO_CAP), float(FREE_CAP))],
        repr(rows_trial),
    )

    queries_during: list[str] = []
    queries_after: list[str] = []

    def during(execute, sql, params):
        queries_during.append(sql)
        return execute(sql, params)

    def after(execute, sql, params):
        queries_after.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(during):
        await _cap(engine, org_id)
    ended = await cancel_subscription(org_id, reason="trial ended")
    check("the trial's period is ended now", ended is not None)
    rows_before = await _quota_rows(db, org_id)
    check(
        "ending the period moved only the boundary: the row still holds the "
        "trial's cap, with the default's next",
        [
            (r["valid_until"], r["limit_value"], r["next_limit_value"])
            for r in rows_before
        ]
        == [(ended.valid_until, float(PRO_CAP), float(FREE_CAP))],
        repr(rows_before),
    )
    clock.advance_past(ended.valid_until)
    with db.execute_wrapper(after):
        cap_after = await _cap(engine, org_id)
    check(
        "the instant the trial ends, metering enforces the default plan's cap",
        cap_after == FREE_CAP,
        f"cap {cap_after}",
    )
    check(
        "and the entitlement read agrees",
        (await current_plan(org_id, PLANS)).name == "free",
    )
    rows_after = await _quota_rows(db, org_id)
    check(
        "no job wrote anything: the quota rows are unchanged",
        rows_after == rows_before,
        f"{rows_before!r} -> {rows_after!r}",
    )
    check(
        "the quota check issues the same statements on both sides of the end",
        queries_after == queries_during,
        f"{len(queries_during)} vs {len(queries_after)}",
    )


async def test_boundary_moves(
    db: Database, engine: MeterEngine, org_id: int, clock: ShiftedClock
) -> None:
    await start_trial(org_id, "pro", PLANS, length=HOLDS, engine=engine)
    await set_subscription_state(org_id, SubscriptionState.ACTIVE, valid_until=None)
    rows = await _quota_rows(db, org_id)
    check(
        "a trial converted to an open paid period takes the end off its cap",
        [(r["valid_until"], r["limit_value"]) for r in rows]
        == [(None, float(PRO_CAP))],
        repr(rows),
    )
    check(
        "and keeps its cap",
        await _cap(engine, org_id) == PRO_CAP,
    )
    check(
        "and the entitlement read agrees",
        (await current_plan(org_id, PLANS)).name == "pro",
    )
    closed = await cancel_subscription(org_id, reason="customer canceled")
    check("the cancellation closes the period", closed is not None)
    clock.advance_past(closed.valid_until)
    check(
        "from the cancellation, metering enforces the default plan's cap",
        await _cap(engine, org_id) == FREE_CAP,
    )
    check(
        "and the entitlement read agrees",
        (await current_plan(org_id, PLANS)).name == "free",
    )
    refused = ""
    try:
        await set_subscription_state(org_id, SubscriptionState.ACTIVE)
    except LookupError as exc:
        refused = str(exc)
    check(
        "a conversion that lands after the period ended finds none holding "
        "and is refused",
        f"organization {org_id} has no subscription period holding" in refused,
        refused,
    )


async def test_default_only_cap(
    engine: MeterEngine, org_id: int, clock: ShiftedClock
) -> None:
    await set_plan(org_id, "free", PLANS, engine=engine)
    await set_plan(
        org_id,
        "open",
        PLANS,
        engine=engine,
        state=SubscriptionState.TRIALING,
        valid_until=utc_now() + HOLDS,
    )
    check(
        "a plan without the cap leaves the requests unlimited while it holds",
        await _cap(engine, org_id) == float("inf"),
    )
    ended = await cancel_subscription(org_id, reason="trial ended")
    check("the open plan's period is ended now", ended is not None)
    clock.advance_past(ended.valid_until)
    check(
        "the default plan's cap binds from the period's end",
        await _cap(engine, org_id) == FREE_CAP,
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
        # A quota table from before the boundary pair existed.
        await db.execute(
            "ALTER TABLE hyper_meter_quotas DROP CONSTRAINT hyper_mq_next_pair, "
            "DROP CONSTRAINT hyper_mq_boundary_has_next, DROP COLUMN valid_until, "
            "DROP COLUMN next_limit_value, DROP COLUMN next_action"
        )
        await engine.ensure_tables()
        present = await db.query_val(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'hyper_meter_quotas' "
            "AND column_name IN ('valid_until', 'next_limit_value', 'next_action')"
        )
        check(
            "an older quota table gains the boundary columns from ensure_tables",
            present == 3,
            repr(present),
        )
        await ensure_org_meters(engine)
        await ensure_org_roles(db)
        service = OrgService(db, POLICY, registry=PLANS, engine=engine)
        owner = await User.objects.create(
            username="quota_owner", email="qo@example.test", password_hash="x"
        )

        with shifted_wall_clock() as clock:
            print("\n── a trial's cap ends with the trial ──")
            first = await service.create_org(owner, "trialing", "Trialing")
            await provision_org_account(first.id, db=db)
            await test_trial_end(db, engine, first.id, clock)

            print("\n── converting and cancelling move the boundary ──")
            second = await service.create_org(owner, "converting", "Converting")
            await provision_org_account(second.id, db=db)
            await test_boundary_moves(db, engine, second.id, clock)

            print("\n── a cap only the default plan declares ──")
            third = await service.create_org(owner, "opening", "Opening")
            await provision_org_account(third.id, db=db)
            await test_default_only_cap(engine, third.id, clock)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
