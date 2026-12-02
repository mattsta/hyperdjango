"""An organization's exposure read against a long receivable history (A9-13).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server): initech's receivable is given ``LINES`` lines (payments
on the credit journal, each posting balanced), then its exposure is read:

  - **exact** — the exposure's receivable equals the four journals' receivable
    lines summed directly, before and after the history, and the kept balance
    has no drift;
  - **bounded** — the exposure's receivable read is one statement over the
    kept balance (``mkt_receivable_balances``), never the journals;
  - **the measure** — the read's median time with the seed's history and with
    ``LINES`` more is printed (the before/after of a change to the exposure
    read is read here; nothing is asserted on a clock).

Run:  uv run hyper-test marketplace_credit_exposure_scale

Measured peak RSS: about 500 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import statistics
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

# The service's app installs what the credit journal writes through.
import services.marketplace.app  # noqa: E402, F401
from hyperdjango.balances import balance_drift  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.where import BindValue  # noqa: E402
from services.marketplace.credit import exposure  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    CreditEntry,
    CreditKind,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    ReceivableBalance,
    ReservationEntry,
    SettlementEntry,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

USD = "USD"
LINES = 100_000
"""Receivable lines added to initech's history (one per payment posting)."""
READS = 25
"""Exposure reads per measure (the median is printed)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _direct(db: Database, org_id: int) -> Decimal:
    """The receivable summed straight off the four journals."""
    total = Decimal(0)
    for model in (LedgerEntry, ReservationEntry, SettlementEntry, CreditEntry):
        rows = await db.query(
            f"SELECT side, amount FROM {model._meta.table} "
            "WHERE account = $1 AND party_org_id = $2 AND currency = $3",
            LedgerAccount.CUSTOMER_RECEIVABLE.value,
            org_id,
            USD,
        )
        for row in rows:
            amount = Decimal(row["amount"])
            total += amount if row["side"] == LedgerSide.DEBIT.value else -amount
    return total


async def _median_read(db: Database, org_id: int) -> float:
    at = await _now(db)
    times: list[float] = []
    for _ in range(READS):
        start = perf_counter()
        await exposure(org_id, USD, at, db)
        times.append(perf_counter() - start)
    return statistics.median(times)


async def _history(db: Database, org_id: int) -> None:
    """``LINES`` payments of 0.01 to initech's receivable, each posting a
    balanced pair (debit platform_cash, credit the receivable) — one
    statement, the journal's balance checked at COMMIT."""
    async with db.transaction():
        await db.execute(
            f"INSERT INTO {CreditEntry._meta.table} (posting, kind, currency, "
            "account, side, amount, party_org_id, created_at, updated_at) "
            "SELECT 'payment:scale-' || n, $1, $2, a.account, a.side, 0.01, "
            "a.party, clock_timestamp(), clock_timestamp() "
            "FROM generate_series(1, $3) AS n, (VALUES "
            "($4, $5, NULL::bigint), ($6, $7, $8::bigint)) AS a(account, side, party)",
            CreditKind.PAYMENT.value,
            USD,
            LINES,
            LedgerAccount.PLATFORM_CASH.value,
            LedgerSide.DEBIT.value,
            LedgerAccount.CUSTOMER_RECEIVABLE.value,
            LedgerSide.CREDIT.value,
            org_id,
        )
    await db.execute(f"ANALYZE {CreditEntry._meta.table}")


async def run_checks(db: Database) -> None:
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    at = await _now(db)
    before = await exposure(initech.id, USD, at, db)
    check(
        "the exposure's receivable is the four journals' receivable lines, "
        "summed exactly (the seed's history)",
        before.receivable == await _direct(db, initech.id),
        f"{before.receivable}",
    )
    seeded = await _median_read(db, initech.id)
    await _history(db, initech.id)
    after = await exposure(initech.id, USD, await _now(db), db)
    check(
        f"with {LINES} more receivable lines the exposure is still their exact "
        "sum (each 0.01 paid lowers it)",
        after.receivable == await _direct(db, initech.id)
        and after.receivable == before.receivable - Decimal("0.01") * LINES,
        f"{after.receivable}",
    )
    grown = await _median_read(db, initech.id)
    sent: list[str] = []

    def observe[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        sent.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(observe):
        await exposure(initech.id, USD, await _now(db), db)
    journals = [
        m._meta.table
        for m in (LedgerEntry, ReservationEntry, SettlementEntry, CreditEntry)
    ]
    check(
        "the exposure reads the kept balance in one statement and never a "
        "journal; the balance has no drift",
        sum(ReceivableBalance._meta.table in sql for sql in sent) == 1
        and not any(table in sql for sql in sent for table in journals)
        and await balance_drift(ReceivableBalance, db) == [],
        repr(sent),
    )
    print(
        f"  measure: exposure read median {seeded * 1e3:.2f} ms with the seed's "
        f"history, {grown * 1e3:.2f} ms with {LINES} more lines"
    )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run_checks(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
