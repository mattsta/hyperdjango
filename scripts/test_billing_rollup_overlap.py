# hyper-test: db_isolated
"""A member's usage is billed once, whether its organization rolls it up or not.

What was wrong
--------------
``close_period(rollup=True)`` bills an account's whole subtree — an
organization's close includes every member's usage — and a member account can
also be closed on its own (``member_account(...)``). The overlap check and the
advisory lock were per account, so an organization's rollup and a member's own
close of the same window were two unrelated decisions: both wrote their lines
and the member's usage was billed twice, in either order. Nothing at the table
held the per-account rule either — "one account's period lines never overlap"
lived only in the close's read-then-write.

What this proves, against a real database
-----------------------------------------
  * a member closed on its own first makes its organization's rollup of that
    window a refusal, and nothing is written for the organization;
  * an organization's rollup first makes a member's own close of that window a
    refusal;
  * one account's window closed once without and once with ``rollup`` is
    refused;
  * separate, non-overlapping arrangements still bill: a non-rollup
    organization close beside its members' own closes;
  * the ledger's exclusion constraint refuses two overlapping PERIOD lines of
    one account and dimension from any writer, and admits an adjustment line
    over the same span and a line with no window;
  * ``ensure_pricing_tables`` brings a ledger created before the constraint
    and the ``covers_subtree`` column forward.

Run: uv run hyper-test billing_rollup_overlap
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.billing import BillingWindowError, close_period
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.ledger import insert_new_rows
from hyperdjango.metering import DimensionSpec, MeterAccount, MeterEngine
from hyperdjango.pricing import (
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
METER = "rollup_overlap"
TOKENS = "tokens"
CARD = RateCard(
    entries=(RateCardEntry(METER, TOKENS, price=Price(amount=Decimal(1))),),
    currency="USD",
)


def _month(ts: datetime, delta: int) -> datetime:
    index = ts.year * 12 + (ts.month - 1) + delta
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)


_NOW = datetime.now(UTC)
W1 = (_month(_NOW, -2), _month(_NOW, -1))
W2 = (_month(_NOW, -3), _month(_NOW, -2))


async def lines(account: str) -> list[ChargeRecord]:
    return await ChargeRecord.objects.filter(account_id=account).all()


async def refused(coro) -> str:
    try:
        await coro
    except BillingWindowError as exc:
        return str(exc)
    return ""


async def close(engine: MeterEngine, account: str, window, rollup: bool):
    return await close_period(
        engine,
        account,
        CARD,
        period_start=window[0],
        period_end=window[1],
        rollup=rollup,
    )


async def provision(engine: MeterEngine, tree: str) -> tuple[str, str, str]:
    org, m1, m2 = f"{tree}:org", f"{tree}:m1", f"{tree}:m2"
    await MeterAccount(account_id=org).save()
    await MeterAccount(account_id=m1, parent_account_id=org).save()
    await MeterAccount(account_id=m2, parent_account_id=org).save()
    for window in (W1, W2):
        used = window[0] + timedelta(days=3)
        await engine.record(METER, org, {TOKENS: 1}, recorded_at=used)
        await engine.record(METER, m1, {TOKENS: 10}, recorded_at=used)
        await engine.record(METER, m2, {TOKENS: 100}, recorded_at=used)
    return org, m1, m2


async def test_member_first(engine: MeterEngine) -> None:
    print("\n── a member closed on its own, then its organization's rollup ──")
    org, m1, _ = await provision(engine, "a")
    own = await close(engine, m1, W1, rollup=False)
    check("the member's own close bills its usage", own.total() == Decimal(10))
    why = await refused(close(engine, org, W1, rollup=True))
    check(
        "the organization's rollup of that window is refused, naming the member",
        m1 in why,
        why,
    )
    check("and nothing was written for the organization", await lines(org) == [])


async def test_rollup_first(engine: MeterEngine) -> None:
    print("\n── an organization's rollup, then a member's own close ──")
    org, m1, m2 = await provision(engine, "b")
    rolled = await close(engine, org, W1, rollup=True)
    check(
        "the rollup bills the whole subtree once, marked as covering it",
        rolled.total() == Decimal(111)
        and all(r.covers_subtree for r in await lines(org)),
        f"{rolled.total()}",
    )
    for member in (m1, m2):
        why = await refused(close(engine, member, W1, rollup=False))
        check(
            f"{member}'s own close of the rolled-up window is refused",
            org in why and await lines(member) == [],
            why,
        )


async def test_mode_is_fixed_per_window(engine: MeterEngine) -> None:
    print("\n── one account's window, once without and once with rollup ──")
    org, m1, m2 = await provision(engine, "c")
    plain = await close(engine, org, W2, rollup=False)
    check("a non-rollup close bills the organization's own usage", plain.total() == 1)
    why = await refused(close(engine, org, W2, rollup=True))
    check("closing it again as a rollup is refused", "rollup" in why, why)
    both = [await close(engine, m, W2, rollup=False) for m in (m1, m2)]
    check(
        "beside a non-rollup organization close, members bill their own usage",
        [c.total() for c in both] == [Decimal(10), Decimal(100)],
    )
    again = await close(engine, org, W2, rollup=False)
    check("a re-close of the same window writes nothing", again.written == 0)


async def test_exclusion_constraint() -> None:
    print("\n── the table holds one account's periods apart ──")
    start, end = W1

    def line(key: str, kind: ChargeKind, lo: datetime, hi: datetime) -> ChargeRecord:
        return ChargeRecord(
            account_id="raw:acct",
            meter=METER,
            dimension=TOKENS,
            quantity=Decimal(1),
            unit_price=Decimal(1),
            amount=Decimal(1),
            currency="USD",
            period_start=lo,
            period_end=hi,
            idempotency_key=key,
            kind=kind,
        )

    await insert_new_rows(
        ChargeRecord,
        [line("raw-1", ChargeKind.PERIOD, start, end)],
        conflict=("idempotency_key",),
    )
    blocked = False
    try:
        await insert_new_rows(
            ChargeRecord,
            [line("raw-2", ChargeKind.PERIOD, start + timedelta(days=10), end)],
            conflict=("idempotency_key",),
        )
    except IntegrityError:
        blocked = True
    check("an overlapping PERIOD line is refused by the table", blocked)
    adjusted = await insert_new_rows(
        ChargeRecord,
        [line("raw-3", ChargeKind.ADJUSTMENT, start, end)],
        conflict=("idempotency_key",),
    )
    check("an adjustment over the same span is admitted", len(adjusted) == 1)
    undated = line("raw-4", ChargeKind.PERIOD, start, end)
    undated.period_start = None
    undated.period_end = None
    credit = await insert_new_rows(
        ChargeRecord, [undated], conflict=("idempotency_key",)
    )
    check(
        "a line with no window (a credit) bills no period and is admitted",
        len(credit) == 1,
    )


async def test_repair(db: Database) -> None:
    print("\n── an older ledger is brought forward ──")
    await db.execute(
        "ALTER TABLE hyper_charges DROP CONSTRAINT hyper_charges_one_period"
    )
    await db.execute("ALTER TABLE hyper_charges DROP COLUMN covers_subtree")
    await ensure_pricing_tables(db)
    constraint = await db.query_val(
        "SELECT count(*) FROM pg_constraint "
        "WHERE conrelid = to_regclass('hyper_charges') "
        "AND conname = 'hyper_charges_one_period' AND contype = 'x'"
    )
    column = await db.query_val(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'hyper_charges' "
        "AND column_name = 'covers_subtree'"
    )
    check(
        "ensure_pricing_tables restores the exclusion constraint and the column",
        constraint == 1 and column == 1,
        f"{constraint} {column}",
    )


async def run_all() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
        with override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0):
            engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_pricing_tables(db)
        await engine.define_meter(
            METER, [DimensionSpec(TOKENS, "counter", "tokens", "sum")]
        )
        await test_member_first(engine)
        await test_rollup_first(engine)
        await test_mode_is_fixed_per_window(engine)
        await test_exclusion_constraint()
        await test_repair(db)
        engine.shutdown()
    finally:
        await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_all())
    return finish()


if __name__ == "__main__":
    run_main(main)
