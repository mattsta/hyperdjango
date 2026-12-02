"""A trial ends on its date with no job; a plan binding announces only what commits.

What was wrong, two ways.

A trial never ended. ``Subscription`` was one row per organization and
``current_plan`` entitled any row whose ``status`` was ``ACTIVE`` or
``TRIALING`` (``plans.py`` ``_ENTITLED_STATUSES``, ``_SubSnapshot.entitled``):
nothing in the framework ever moved a row out of ``TRIALING``, so a trial whose
``current_period_end`` passed ninety days ago still granted the paid plan —
the period column was written and read by nobody.

A plan binding announced before it committed. ``plans.set_plan`` upserted the
row, projected the plan's metered caps through ``MeterEngine.set_quota`` — on
the ENGINE's own connection, outside the caller's transaction — then sent
``subscription_changed`` and dropped the plan cache, all while the caller's
transaction (``OrgService.create_org`` / ``set_plan``, ``db=tx``) was still
open. A binding that then rolled back had told every receiver about a plan the
organization never had and left that plan's quota on its meter account; and
the cache drop before COMMIT let a concurrent read re-cache the OLD row and
serve it for a full TTL after the new one committed.

The fix: the subscription is a ledger of ``SubscriptionPeriod`` rows
(``IntervalLedgerMixin``, key ``org_id``). What holds is the period containing
now; a trial is a period with its end on it; every write is ``replace`` or
``close`` under the organization's ledger lock. The plan cache's snapshot
carries the period's ``valid_until``: an entry is never served past it, and at
that instant it is rebuilt from the ledger. The quotas are written on the
caller's transaction (``MeterEngine.set_quota(db=)``), and the counters, the
signal and the cache drop are registered with ``db.on_commit``.

What this proves: a trial whose end is ninety days past entitles nothing
(built from rows, no job run); a trial read into the cache while it held stops
being served the instant it ends, with the cache still hot (five reads while
it holds issue no query, five after its end issue one — the rebuild); a snapshot is
entitled one microsecond before its end and not at it; a binding rolled back
inside an outer transaction sends no signal, leaves the period and the cache
as they were and leaves no quota even with the engine on its own pool; a
committed one is announced once, after COMMIT, and a read on another
connection before the commit cannot pin the old plan in the cache; two
concurrent bindings serialize on the ledger lock (the second waits while the
first holds it) and leave a chain with one period holding; eight racers leave
nine contiguous periods and one holding.

The cached trial is fourteen days long and its end is reached by moving the
platform's wall clock past it (``testkit.clock.shifted_wall_clock``). It was a
one-second trial the test waited out, and "while it holds" raced the test's own
round trips: on a loaded host the second ran out between the binding and the
reads that were meant to see it holding. Now the near side holds by
construction and the far side has ended by construction.

Peak RSS from the run JSON: 164 MB (two race rounds, ten lanes of two small pools each).

# hyper-test: db_isolated
"""

import asyncio
from datetime import timedelta

from _orgs_race import Gate, run_race
from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine, org_account
from hyperdjango.orgs.metering import HTTP_REQUESTS_METER, ensure_org_meters
from hyperdjango.orgs.models import (
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Limit,
    Plan,
    PlanRegistry,
    _SubSnapshot,
    current_plan,
    invalidate_plan_cache,
    set_plan,
    subscription_changed,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock

DB_URL = isolated_database_url()

#: How long the cached trial runs: a real trial's length. Its end is reached by
#: moving the platform's wall clock past it, never by waiting for it.
TRIAL = timedelta(days=14)
POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)
RACERS = 8

PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=3, entitlements=frozenset()), default=True)
PLANS.register(Plan(name="team", seats=10, entitlements=frozenset({"sso"})))
PLANS.register(Plan(name="pro", seats=20, entitlements=frozenset({"sso"})))
PLANS.register(
    Plan(
        name="metered",
        seats=10,
        entitlements=frozenset({"sso"}),
        limits=(Limit("requests", 7, meter=HTTP_REQUESTS_METER, dimension="requests"),),
    )
)


class Rollback(Exception):
    """Raised to roll an outer transaction back on purpose."""


async def chain(db: Database, org_id: int) -> list[SubscriptionPeriod]:
    return (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org_id)
        .order_by("valid_from", "id")
        .all()
    )


async def holding_count(db: Database, org_id: int) -> int:
    return (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org_id)
        .current()
        .count()
    )


def contiguous(periods: list[SubscriptionPeriod]) -> bool:
    return all(
        older.valid_until == newer.valid_from
        for older, newer in zip(periods[:-1], periods[1:], strict=True)
    )


async def quota_for(db: Database, org_id: int) -> list[dict]:
    return await db.query(
        "SELECT limit_value FROM hyper_meter_quotas WHERE account_id = $1",
        org_account(org_id),
    )


async def test_trials_end_on_their_date(
    db: Database, service: OrgService, owner
) -> None:
    print("\n── A trial ends on its date, with no job ──")
    # Created with no plan registry, so it has no period yet: the one it gets
    # is the trial below, and nothing else can answer for it.
    org = await OrgService(db, POLICY).create_org(owner, "lapsed", "Lapsed")
    # authority-write: a trial that ended ninety days ago is written as the
    # row it would have left; no verb writes a period in the past.
    await SubscriptionPeriod.open(
        {"org_id": org.id},
        valid_from=utc_now() - timedelta(days=104),
        valid_until=utc_now() - timedelta(days=90),
        plan="team",
        state=SubscriptionState.TRIALING,
        seats=10,
        db=db,
    )
    invalidate_plan_cache(org.id)
    check(
        "a trial that ended ninety days ago entitles nothing",
        (await current_plan(org.id, PLANS, db=db)).name == "free",
    )
    check(
        "and no period holds for it",
        await holding_count(db, org.id) == 0,
    )

    end = utc_now() + timedelta(days=14)
    snapshot = _SubSnapshot(
        plan="team",
        state=SubscriptionState.TRIALING,
        seats=10,
        exists=True,
        valid_until=end,
    )
    check(
        "a trial snapshot is entitled a microsecond before its end",
        snapshot.entitled_at(end - timedelta(microseconds=1)),
    )
    check(
        "and not at the end itself, with no read",
        not snapshot.entitled_at(end),
    )

    short = await service.create_org(owner, "short", "Short")
    operator = await User.objects.create(
        username="trialop", email="trialop@x.test", password_hash="x", is_superuser=True
    )
    with shifted_wall_clock() as clock:
        trial = await service.start_trial(operator, short, "team", length=TRIAL)
        check(
            "while the trial holds, its plan applies (and is now cached)",
            (await current_plan(short.id, PLANS)).name == "team",
        )
        queries: list[str] = []

        def counted(execute, sql, params):
            queries.append(sql)
            return execute(sql, params)

        with db.execute_wrapper(counted):
            held = [(await current_plan(short.id, PLANS)).name for _ in range(5)]
        check(
            "while it holds, the entitlement read is a cache hit — no query",
            held == ["team"] * 5 and queries == [],
            (held, queries),
        )
        clock.advance_past(trial.valid_until)
        queries.clear()
        with db.execute_wrapper(counted):
            after = [(await current_plan(short.id, PLANS)).name for _ in range(5)]
    check(
        "the instant it ends, the cached plan stops being served — no job ran",
        after == ["free"] * 5,
        after,
    )
    check(
        "at the boundary one read rebuilds the entry, then hits again",
        len(queries) == 1,
        queries,
    )


async def test_binding_announces_only_what_commits(
    db: Database, engine_db: Database, owner
) -> None:
    print("\n── A binding announces, and caps, only what commits ──")
    service = OrgService(db, POLICY, registry=PLANS)
    engine = MeterEngine(engine_db)
    org = await service.create_org(owner, "atomic", "Atomic")
    heard: list[tuple[int, bool]] = []

    async def receiver(sender, **kwargs) -> None:
        heard.append((sender, db.in_transaction()))

    subscription_changed.connect(receiver, dispatch_uid="orgslc_probe")
    try:
        check(
            "the default plan applies and is cached",
            (await current_plan(org.id, PLANS)).name == "free",
        )
        before = await chain(db, org.id)
        try:
            async with db.transaction() as tx:
                await set_plan(org.id, "metered", PLANS, engine=engine, db=tx)
                check("nothing is announced before COMMIT", heard == [], heard)
                raise Rollback
        except Rollback:
            pass
        check(
            "a rolled-back binding sends no signal",
            heard == [],
            heard,
        )
        check(
            "leaves the periods exactly as they were",
            [p.id for p in await chain(db, org.id)] == [p.id for p in before],
        )
        check(
            "and leaves no quota — even with the engine on its own pool",
            await quota_for(db, org.id) == [],
            await quota_for(db, org.id),
        )
        check(
            "the plan served is still the default",
            (await current_plan(org.id, PLANS)).name == "free",
        )

        other = Database(DB_URL, max_size=2)
        await other.connect()
        try:
            async with db.transaction() as tx:
                await set_plan(org.id, "metered", PLANS, engine=engine, db=tx)
                # A read on another connection before COMMIT sees the old row.
                check(
                    "before COMMIT another connection still reads the old plan",
                    (await current_plan(org.id, PLANS, db=other)).name == "free",
                )
            check(
                "after COMMIT the new plan is served at once, not after a TTL",
                (await current_plan(org.id, PLANS, db=other)).name == "metered",
            )
        finally:
            await other.disconnect()
        check(
            "the committed binding was announced once, after COMMIT",
            heard == [(org.id, False)],
            heard,
        )
        check(
            "and its quota was written with it",
            [row["limit_value"] for row in await quota_for(db, org.id)] == [7.0],
            await quota_for(db, org.id),
        )
    finally:
        subscription_changed.disconnect(dispatch_uid="orgslc_probe")


async def test_concurrent_bindings_serialize(db: Database, owner) -> None:
    print("\n── Concurrent bindings have one writer at a time ──")
    service = OrgService(db, POLICY, registry=PLANS)
    org = await service.create_org(owner, "raced", "Raced")
    org_id = org.id

    async def first(lane_db: Database, gate: Gate) -> bool:
        async with lane_db.transaction() as tx:
            await set_plan(org_id, "team", PLANS, engine=None, db=tx)
            await gate("bound")
            # The other lane must still be waiting: it cannot have finished
            # a binding of the same organization while this one holds the lock.
            return not gate.race.lanes["second"].done.is_set()

    async def second(lane_db: Database, gate: Gate) -> SubscriptionPeriod:
        while not gate.race.lanes["first"].passed.is_set():
            await asyncio.sleep(0.005)
        return await set_plan(org_id, "pro", PLANS, engine=None, db=lane_db)

    outcomes = run_race(
        DB_URL,
        {"first": (frozenset({"bound"}), first), "second": (frozenset(), second)},
    )
    check(
        "both bindings succeed",
        outcomes["first"].error is None and outcomes["second"].error is None,
        f"{outcomes['first'].error!r} {outcomes['second'].error!r}",
    )
    check(
        "the second waited on the ledger lock while the first held it",
        outcomes["first"].value is True,
    )
    periods = await chain(db, org_id)
    check(
        "the history is one unbroken chain ending in the later binding",
        contiguous(periods) and periods[-1].plan == "pro",
        [(p.plan, p.valid_from, p.valid_until) for p in periods],
    )
    check("exactly one period holds", await holding_count(db, org_id) == 1)

    many = await service.create_org(owner, "many", "Many")
    plans = ["team", "pro"]

    def racer(index: int):
        async def job(lane_db: Database, gate: Gate) -> SubscriptionPeriod:
            return await set_plan(
                many.id, plans[index % 2], PLANS, engine=None, db=lane_db
            )

        return job

    outcomes = run_race(
        DB_URL, {f"r{i}": (frozenset(), racer(i)) for i in range(RACERS)}
    )
    check(
        "eight concurrent bindings all succeed",
        all(outcome.error is None for outcome in outcomes.values()),
        [repr(o.error) for o in outcomes.values() if o.error is not None],
    )
    periods = await chain(db, many.id)
    check(
        "and leave nine contiguous periods with one holding",
        len(periods) == RACERS + 1
        and contiguous(periods)
        and await holding_count(db, many.id) == 1,
        [(p.plan, p.valid_from, p.valid_until) for p in periods],
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine_db = Database(DB_URL, max_size=2)
    await engine_db.connect()
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_meters(engine)
        invalidate_plan_cache()
        owner = await User.objects.create(
            username="owner", email="owner@x.test", password_hash="x"
        )
        service = OrgService(db, POLICY, registry=PLANS, engine=engine)
        await test_trials_end_on_their_date(db, service, owner)
        await test_binding_announces_only_what_commits(db, engine_db, owner)
        await test_concurrent_bindings_serialize(db, owner)
    finally:
        await engine_db.disconnect()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
