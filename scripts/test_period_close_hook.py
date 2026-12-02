# hyper-test: db_isolated
"""``MeterHook.on_period_close`` is told of the period close that bills.

What was wrong: the hook was fired by ``MeterEngine.export_period`` — a read of
one account's usage that any report can take, of any window, any number of
times — with a ``PeriodExport`` of that read. Nothing about it was a close. The
real period close, ``billing.close_period``, which rates the window and writes
the charge ledger, told no hook at all. A consumer written to the documented
contract (invoice the customer, sync a provider on close) fired on every export
and never on the event it was written for.

What the test proves, through what a registered hook receives:

- ``export_period`` returns the window's usage and tells no hook anything;
- ``close_period`` that writes lines hands every hook the very ``PeriodClose``
  it returns, with the rows it wrote;
- a re-close that finds every line already in the ledger announces nothing;
- a close inside a caller's transaction that rolls back announces nothing —
  the ledger rows it would describe never existed;
- a close that bills late usage as an adjustment announces once, with only
  that adjustment in ``records``.

Run: uv run hyper-test period_close_hook
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.billing import PeriodClose, close_period
from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine, MeterHook
from hyperdjango.orgs.plans import add_month
from hyperdjango.pricing import (
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "period_close_hook"
DIM = "tokens"
ACCOUNT = "period-close-acct"

_NOW = datetime.now(UTC)
_THIS_MONTH = _NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
PERIOD_START = (_THIS_MONTH - timedelta(days=1)).replace(day=1)
PERIOD_START = (PERIOD_START - timedelta(days=1)).replace(day=1)
PERIOD_END = add_month(PERIOD_START)
USED_AT = PERIOD_START + timedelta(days=2)

CARD = RateCard(
    entries=(
        RateCardEntry(METER, DIM, price=Price.per_million(Decimal("1.00"), "tokens")),
    ),
    currency="USD",
)


class _Rollback(Exception):
    """Raised to roll a caller's transaction back."""


class _CloseSpy(MeterHook):
    def __init__(self) -> None:
        self.closes: list[PeriodClose] = []

    async def on_period_close(self, close: PeriodClose) -> None:
        self.closes.append(close)


async def _close(engine: MeterEngine, db: Database | None = None) -> PeriodClose:
    return await close_period(
        engine,
        ACCOUNT,
        CARD,
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        db=db,
    )


async def run_checks(ledger_db: Database, engine: MeterEngine, spy: _CloseSpy) -> None:
    await engine.record(METER, ACCOUNT, {DIM: 2_000_000}, recorded_at=USED_AT)

    export = await engine.export_period(METER, ACCOUNT, PERIOD_START, PERIOD_END)
    check(
        "export_period returns the window's usage",
        export.dimensions[DIM].exact_sum == 2_000_000,
        repr(export.dimensions),
    )
    check("and announces no period close", spy.closes == [], repr(spy.closes))

    first = await _close(engine)
    check("the close wrote its line", first.written == 1, str(first.written))
    check(
        "every hook received the close it returned",
        len(spy.closes) == 1 and spy.closes[0] is first,
        repr(spy.closes),
    )
    check(
        "with the ledger rows it wrote",
        len(spy.closes) == 1
        and [r.idempotency_key for r in spy.closes[0].records]
        == [r.idempotency_key for r in first.records],
    )

    again = await _close(engine)
    check("a re-close writes nothing", again.written == 0, str(again.written))
    check("and announces nothing", len(spy.closes) == 1, str(len(spy.closes)))

    await engine.record(METER, ACCOUNT, {DIM: 1_000_000}, recorded_at=USED_AT)
    # The caller's transaction is on the ledger's own database (close_period's
    # ``db``); the engine's is not in one, so the close can flush and read.
    try:
        async with ledger_db.transaction():
            rolled = await _close(engine, ledger_db)
            raise _Rollback
    except _Rollback:
        pass
    check("the rolled-back close had written a line", rolled.written == 1)
    stored = await ChargeRecord.objects.filter(account_id=ACCOUNT).count()
    check("which the rollback removed", stored == 1, f"{stored} row(s)")
    check(
        "a close rolled back with its caller announces nothing",
        len(spy.closes) == 1,
        str(len(spy.closes)),
    )

    late = await _close(engine)
    check(
        "late usage is billed as one adjustment",
        late.written == 1 and late.adjustments == 1,
        f"written={late.written} adjustments={late.adjustments}",
    )
    check(
        "and announced once, with only that adjustment",
        len(spy.closes) == 2
        and spy.closes[1] is late
        and [r.kind for r in spy.closes[1].records] == [ChargeKind.ADJUSTMENT],
        repr(spy.closes[1:]),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    ledger_db = Database(DB_URL, max_size=2)
    await ledger_db.connect()
    engine = MeterEngine(db)
    spy = _CloseSpy()
    engine.register_hook(spy)
    try:
        await engine.ensure_tables()
        await ensure_pricing_tables(db)
        await db.execute("DELETE FROM hyper_charges")
        await engine.define_meter(
            METER, [DimensionSpec(DIM, "counter", "tokens", "sum")]
        )
        print("\n── on_period_close ──")
        await run_checks(ledger_db, engine, spy)
    finally:
        engine.shutdown()
        await ledger_db.disconnect()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
