# hyper-test: db_isolated
"""A per-child usage breakdown reads its children in one bounded read.

What was wrong: ``MeterEngine.query_children`` listed a parent's direct child
accounts with a raw ``SELECT account_id ... WHERE parent_account_id = $1`` and
no limit, and ``member_usage_breakdown`` then read the departed members the
same way. The breakdown is what an organization dashboard renders, and a
parent's children are its members: one organization with a very large
membership decided how many rows — and how much memory — a single dashboard
request took.

What the test proves, with ``REQUEST_MAX_LIMIT`` set to 5:

- a parent with exactly the limit of children gets the whole breakdown, every
  child present and a child with no usage reading zero;
- one child past the limit is refused with ``ListingTooLargeError`` naming the
  parent — never a breakdown cut short that looks complete;
- ``member_usage_breakdown`` over an organization inside the limit still leaves
  out the departed members and keeps the active ones.

Run: uv run hyper-test metering_children_bounded
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine, member_account, org_account
from hyperdjango.orgs.metering import member_usage_breakdown
from hyperdjango.query import ListingTooLargeError
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

METER = "children_bounded"
LIMIT = 5
PARENT = "bounded-parent"
ORG_ID = 4400

_MONTH = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
START = (_MONTH - timedelta(days=1)).replace(day=1)
END = _MONTH
USED_AT = START + timedelta(days=1)


async def _child(db: Database, account_id: str, parent: str, active: bool) -> None:
    await db.execute(
        "INSERT INTO hyper_meter_accounts (account_id, parent_account_id, is_active) "
        "VALUES ($1, $2, $3)",
        account_id,
        parent,
        active,
    )


async def run_checks(db: Database, engine: MeterEngine) -> None:
    for n in range(LIMIT):
        await _child(db, f"child-{n}", PARENT, True)
    await engine.record(METER, "child-0", {"requests": 4}, recorded_at=USED_AT)

    with override_setting("REQUEST_MAX_LIMIT", LIMIT):
        full = await engine.query_children(
            METER, PARENT, "requests", "monthly", START, END
        )
    check(
        "a parent with the limit of children gets every child",
        sorted(full) == [f"child-{n}" for n in range(LIMIT)],
        repr(sorted(full)),
    )
    check(
        "with its usage, and zero for a child that used nothing",
        full["child-0"].exact_sum == 4 and full["child-1"].exact_sum == 0,
        repr(full),
    )

    await _child(db, f"child-{LIMIT}", PARENT, True)
    refused = ""
    with override_setting("REQUEST_MAX_LIMIT", LIMIT):
        try:
            await engine.query_children(
                METER, PARENT, "requests", "monthly", START, END
            )
        except ListingTooLargeError as exc:
            refused = str(exc)
    check(
        "one child past the limit is refused, naming the parent",
        PARENT in refused and str(LIMIT) in refused,
        refused or "answered",
    )

    org = org_account(ORG_ID)
    for user_id in (1, 2, 3):
        await _child(db, member_account(user_id, ORG_ID), org, True)
    for user_id in (8, 9):
        await _child(db, member_account(user_id, ORG_ID), org, False)
    await engine.record(
        METER, member_account(2, ORG_ID), {"requests": 7}, recorded_at=USED_AT
    )
    with override_setting("REQUEST_MAX_LIMIT", LIMIT):
        breakdown = await member_usage_breakdown(
            engine, ORG_ID, METER, "requests", "monthly", START, END
        )
    check(
        "the member breakdown keeps the active members and leaves out the departed",
        sorted(breakdown) == [1, 2, 3] and breakdown[2].exact_sum == 7,
        repr(breakdown),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await engine.ensure_tables()
        await engine.define_meter(
            METER, [DimensionSpec("requests", "counter", "requests", "sum")]
        )
        print("\n── query_children ──")
        await run_checks(db, engine)
    finally:
        engine.shutdown()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
