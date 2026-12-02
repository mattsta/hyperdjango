# hyper-test: db_isolated
"""A quota decides about the event being recorded, not the one before it.

``check_quota`` took no amount. It answered "is this account already over its
cap", and the caller then recorded whatever size of event it liked — so a
single 1000-unit event against a limit of 5 was allowed, and the cap was
noticed only by the NEXT caller, one event and 995 units too late. Anything
metered by size rather than by count — tokens, bytes, minutes, rows — had a
limit that could be overshot arbitrarily far by one request.

The middleware had the same hole from the other side: it checked before the
handler and recorded after it, with nothing saying how much this request would
record.

What this proves, against a real database and a real quota:

- an event that fits is allowed and one that would cross the cap is refused,
  at the same starting usage — the ONLY difference is the amount;
- the default amount of 1.0 keeps a per-request counter behaving exactly as it
  did, including at the boundary where usage equals the limit minus one;
- ``remaining`` still reports the headroom as it is now, so a caller reporting
  a balance to a client is unaffected;
- an organization-level cap binds a member's large event the same way;
- ``MeteringMiddleware`` carries the amount it will record into the check.

Reverting the amount parameter fails the first, fourth and fifth of those.

Run: uv run hyper-test metering_quota_amount
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    MeteringMiddleware,
    member_account,
    org_account,
)
from hyperdjango.orgs.metering import (
    provision_member_account,
    provision_org_account,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "quota_amount_meter"
DIM = "tokens"
ORG_ID = 9001
MEMBER_ID = 4001
ORG = org_account(ORG_ID)
MEMBER = member_account(MEMBER_ID, ORG_ID)


async def test_one_large_event_cannot_cross_the_cap(engine: MeterEngine) -> None:
    """The defect, exactly: 1000 units against a limit of 5."""
    await engine.set_quota(ORG, METER, DIM, "monthly", 5.0, action="reject")

    decision = await engine.check_quota(ORG, METER, DIM, "monthly", amount=1000.0)
    check(
        "an event far larger than the whole cap is refused before it is recorded",
        not decision.allowed,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    check(
        "the cap it was measured against is reported",
        decision.limit_value == 5.0,
        str(decision.limit_value),
    )

    decision = await engine.check_quota(ORG, METER, DIM, "monthly", amount=5.0)
    check(
        "an event that exactly fills the cap is allowed",
        decision.allowed,
        f"allowed={decision.allowed}",
    )
    decision = await engine.check_quota(ORG, METER, DIM, "monthly", amount=6.0)
    check(
        "one unit more is not",
        not decision.allowed,
        f"allowed={decision.allowed}",
    )


async def test_the_default_amount_is_one_request(engine: MeterEngine) -> None:
    """A per-request counter must behave exactly as it did at the boundary."""
    await engine.record(METER, ORG, {DIM: 4.0})

    decision = await engine.check_quota(ORG, METER, DIM, "monthly")
    check(
        "at 4 of 5 used, one more request fits",
        decision.allowed,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    check(
        "remaining still reports the headroom as it is now",
        decision.remaining == 1.0,
        str(decision.remaining),
    )

    await engine.record(METER, ORG, {DIM: 1.0})
    decision = await engine.check_quota(ORG, METER, DIM, "monthly")
    check(
        "at the cap the next request is refused",
        not decision.allowed and decision.remaining == 0.0,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )


async def test_a_members_large_event_binds_against_the_organization(
    engine: MeterEngine,
) -> None:
    """A quota binds a subtree, and the amount is part of that decision too."""
    decision = await engine.check_quota(MEMBER, METER, DIM, "monthly", amount=1.0)
    check(
        "the member is already over the organization's spent cap",
        not decision.allowed,
        f"allowed={decision.allowed}",
    )

    await engine.set_quota(ORG, METER, DIM, "monthly", 1000.0, action="reject")
    decision = await engine.check_quota(MEMBER, METER, DIM, "monthly", amount=10.0)
    check(
        "with room again a small event from the member is allowed",
        decision.allowed,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )
    decision = await engine.check_quota(MEMBER, METER, DIM, "monthly", amount=10_000.0)
    check(
        "a member event larger than the organization's remaining room is refused",
        not decision.allowed,
        f"allowed={decision.allowed} remaining={decision.remaining}",
    )


def test_the_middleware_carries_its_amount(engine: MeterEngine) -> None:
    """The check is made against what this request will record."""
    default = MeteringMiddleware(engine=engine)
    check(
        "a per-request counter checks one unit of 'requests'",
        default.quota_amount == 1.0 and default.quota_dimension == "requests",
        f"{default.quota_amount} {default.quota_dimension}",
    )
    sized = MeteringMiddleware(engine=engine, quota_dimension=DIM, quota_amount=250.0)
    check(
        "an application metering by size declares both",
        sized.quota_amount == 250.0 and sized.quota_dimension == DIM,
        f"{sized.quota_amount} {sized.quota_dimension}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await engine.ensure_tables()
        await engine.define_meter(
            METER, [DimensionSpec(DIM, "counter", "tokens", "sum")]
        )
        await provision_org_account(ORG_ID, display_name="Quota Amount Org", db=db)
        await provision_member_account(MEMBER_ID, ORG_ID, db=db)

        print("\n── the amount is part of the decision ──")
        await test_one_large_event_cannot_cross_the_cap(engine)
        await test_the_default_amount_is_one_request(engine)
        await test_a_members_large_event_binds_against_the_organization(engine)

        print("\n── the middleware ──")
        test_the_middleware_carries_its_amount(engine)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
