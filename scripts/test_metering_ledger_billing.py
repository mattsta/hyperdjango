# hyper-test: db_isolated
"""A period close bills a settled window once, whole, and completely.

What was wrong, each with its consequence:

- ``close_period`` read the aggregates without flushing the meter buffer and
  without asking whether the window could still receive usage. Usage still
  buffered was left off the bill, and a re-close found the idempotency key and
  wrote nothing, so the short bill was permanent.
- The idempotency key spelled the bounds with ``isoformat()``: the same
  instant in two UTC offsets was two keys, so one window closed twice with
  differently-offset bounds was billed twice. Overlapping windows were both
  billed.
- A window that was not whole buckets of the period summed from was accepted:
  it dropped part of one month and included a whole later one.
- The pre-read-then-bulk_create insert let the loser of two concurrent closes
  raise a unique violation instead of reporting the line as already present.

What this proves, against a real database:

- usage recorded into a window but still in the buffer is on the bill: the
  close flushes before it reads;
- a window that ends too recently is refused with ``WindowNotSettledError``
  and nothing is written;
- the same window with its bounds in another offset is one key and one set of
  lines;
- a window overlapping a billed window is refused and writes nothing; an
  unaligned window is refused;
- usage that arrives for a closed window is billed on the next close as one
  adjustment line for the difference, and only once;
- two closes racing on one window leave one line per dimension, and both
  report the same bill without raising.

Run: uv run hyper-test metering_ledger_billing
"""

import asyncio
import threading
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from hyperdjango.billing import (
    BillingWindowError,
    PeriodClose,
    charge_idempotency_key,
    close_period,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine, WindowNotSettledError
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
METER = "ledger_billing"
TOKENS = "tokens"

CARD = RateCard(
    entries=(RateCardEntry(METER, TOKENS, price=Price(amount=Decimal(2))),),
    currency="USD",
)


def _month(ts: datetime, delta: int) -> datetime:
    index = ts.year * 12 + (ts.month - 1) + delta
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)


_NOW = datetime.now(UTC)
# Settled: the month before last ends at least four weeks ago.
START = _month(_NOW, -2)
END = _month(_NOW, -1)
USED_AT = START + timedelta(days=5)


async def _lines(account: str) -> list[ChargeRecord]:
    return await ChargeRecord.objects.filter(account_id=account).all()


def _engine(db: Database) -> MeterEngine:
    # The flusher's first tick is a minute away: only the close flushes.
    with override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0):
        return MeterEngine(db)


async def test_buffered_usage_is_billed(engine: MeterEngine) -> None:
    account = "acct:buffered"
    await engine.record_buffered(METER, account, {TOKENS: 7}, recorded_at=USED_AT)
    check("the usage is still buffered", engine.buffer_depth() == 1)
    close = await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    check(
        "the close flushed and billed it",
        close.total() == Decimal(14) and close.written == 1,
        f"total={close.total()} written={close.written}",
    )
    check("the buffer is empty", engine.buffer_depth() == 0)


async def test_unsettled_window_is_refused(engine: MeterEngine) -> None:
    account = "acct:recent"
    await engine.record(METER, account, {TOKENS: 3})
    refused = None
    try:
        await close_period(
            engine,
            account,
            CARD,
            period_start=_month(_NOW, 0),
            period_end=_month(_NOW, 1),
            rollup=False,
        )
    except WindowNotSettledError as exc:
        refused = str(exc)
    check("the current month cannot be closed yet", refused is not None, str(refused))
    check("and nothing was written", await _lines(account) == [])


async def test_one_instant_is_one_window(engine: MeterEngine) -> None:
    account = "acct:offset"
    await engine.record(METER, account, {TOKENS: 5}, recorded_at=USED_AT)
    first = await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    plus5 = timezone(timedelta(hours=5))
    check(
        "two spellings of one instant are one key",
        charge_idempotency_key(account, METER, TOKENS, START, END)
        == charge_idempotency_key(
            account, METER, TOKENS, START.astimezone(plus5), END.astimezone(plus5)
        ),
    )
    again = await close_period(
        engine,
        account,
        CARD,
        period_start=START.astimezone(plus5),
        period_end=END.astimezone(plus5),
        rollup=False,
    )
    lines = await _lines(account)
    check("the first close wrote the line", first.written == 1)
    check(
        "the same window in another offset writes nothing",
        again.written == 0 and again.skipped == 1,
        f"written={again.written} skipped={again.skipped}",
    )
    check("one line in the ledger", len(lines) == 1, f"{len(lines)} lines")


async def test_overlap_and_unaligned_are_refused(engine: MeterEngine) -> None:
    account = "acct:overlap"
    await engine.record(METER, account, {TOKENS: 4}, recorded_at=USED_AT)
    await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    overlap = None
    try:
        await close_period(
            engine,
            account,
            CARD,
            period_start=START + timedelta(days=3),
            period_end=START + timedelta(days=10),
            period="daily",
            rollup=False,
        )
    except BillingWindowError as exc:
        overlap = str(exc)
    check(
        "a window overlapping a billed one is refused",
        overlap is not None and "overlaps" in overlap,
        str(overlap),
    )
    unaligned = None
    try:
        await close_period(
            engine,
            account,
            CARD,
            period_start=START + timedelta(days=3),
            period_end=END,
            rollup=False,
        )
    except BillingWindowError as exc:
        unaligned = str(exc)
    check(
        "a window that is not whole months is refused",
        unaligned is not None and "monthly" in unaligned,
        str(unaligned),
    )
    check("only the first close's line exists", len(await _lines(account)) == 1)


async def test_late_usage_is_an_adjustment(engine: MeterEngine) -> None:
    account = "acct:late"
    await engine.record(METER, account, {TOKENS: 10}, recorded_at=USED_AT)
    await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    await engine.record(METER, account, {TOKENS: 3}, recorded_at=USED_AT)
    second = await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    third = await close_period(
        engine, account, CARD, period_start=START, period_end=END, rollup=False
    )
    lines = await _lines(account)
    adjustments = [line for line in lines if line.kind is ChargeKind.ADJUSTMENT]
    check(
        "the late usage is billed as one adjustment line",
        second.adjustments == 1 and len(adjustments) == 1,
        f"adjustments={len(adjustments)}",
    )
    check(
        "for the difference",
        len(adjustments) == 1
        and adjustments[0].quantity == Decimal(3)
        and adjustments[0].amount == Decimal(6),
        str([(a.quantity, a.amount) for a in adjustments]),
    )
    check(
        "the window's lines sum to all its usage",
        sum((line.quantity for line in lines), Decimal(0)) == Decimal(13)
        and sum((line.amount for line in lines), Decimal(0)) == Decimal(26),
        str([(line.kind, line.quantity) for line in lines]),
    )
    check(
        "a further close writes nothing",
        third.written == 0 and len(await _lines(account)) == 2,
        f"written={third.written}",
    )


async def test_concurrent_closes_bill_once(db: Database) -> None:
    account = "acct:race"
    engine = _engine(db)
    await engine.record(METER, account, {TOKENS: 8}, recorded_at=USED_AT)
    results: list[PeriodClose | BaseException | None] = [None, None]
    barrier = threading.Barrier(2)
    # Built here, not in the workers: _engine() overrides a setting, which
    # sets and then removes a process-wide environment variable, and a second
    # thread snapshotting the environment meanwhile (dict(os.environ) in the
    # settings loader) finds the key listed and then gone — a KeyError that
    # fails the close before it races anything.
    engines = [_engine(db), _engine(db)]

    def worker(i: int) -> None:
        async def go() -> PeriodClose:
            barrier.wait(timeout=30)
            return await close_period(
                engines[i],
                account,
                CARD,
                period_start=START,
                period_end=END,
                rollup=False,
            )

        try:
            results[i] = asyncio.run(go())
        except BaseException as exc:  # noqa: BLE001 - recorded and asserted
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    closes = [r for r in results if isinstance(r, PeriodClose)]
    check("neither close raised", len(closes) == 2, str(results))
    check(
        "exactly one wrote the line, the other found it",
        sorted((c.written, c.skipped) for c in closes) == [(0, 1), (1, 0)],
        str([(c.written, c.skipped) for c in closes]),
    )
    check(
        "both report the same bill",
        all(c.total() == Decimal(16) for c in closes),
        str([c.total() for c in closes]),
    )
    check("one line in the ledger", len(await _lines(account)) == 1)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
        engine = _engine(db)
        await engine.ensure_tables()
        await ensure_pricing_tables(db)
        await engine.define_meter(
            METER, [DimensionSpec(TOKENS, "counter", "tokens", "sum")]
        )
        print("\n── a close reads a settled, flushed window ──")
        await test_buffered_usage_is_billed(engine)
        await test_unsettled_window_is_refused(engine)
        print("\n── one window, billed once ──")
        await test_one_instant_is_one_window(engine)
        await test_overlap_and_unaligned_are_refused(engine)
        await test_late_usage_is_an_adjustment(engine)
        await test_concurrent_closes_bill_once(db)
        engine.shutdown()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
