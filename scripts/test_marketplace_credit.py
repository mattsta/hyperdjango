"""Credit: an organization's limit, its exposure, authorization holds and payments (CR1c).

Against one database the runner provisions and ``hyper setup`` seeds, in
this process (no server):

  - **not managed** — an organization with no credit line in a currency has
    no limit, and an authorization against it is refused
    (``CreditNotManaged``);
  - **exposure** — a reservation's bill is on the organization's
    receivable, so its exposure grows by exactly the bill; a payment
    recorded lowers it by exactly the payment, and the same payment
    reference again writes nothing;
  - **payments are recorded once** — the same reference on other terms
    (another amount, another organization) is ``PaymentConflict``; a
    reversal puts the receivable back up by it, once;
  - **holds** — within the limit an authorization holds (exposure grows by
    it); one that would pass the limit is ``CreditExceeded`` and holds
    nothing; asked again with the same terms, the same hold; with other
    terms, refused;
  - **the race for the last of the limit** — with the organization's credit
    lock held until both are seen waiting on it, two authorizations that
    each fit alone but not together end one held and one exceeded;
  - **ending holds** — a release and a consumption each give the credit
    back and post the reversing lines (the customer's authorization nets to
    zero); releasing again is ``HoldNotFound``;
  - **a reference is held once** — a released reference is ``HoldRefUsed``;
    an amount finer than the ledger holds is refused by name;
  - **a fill consumes its hold** — at the exact limit, a reservation whose
    credit check was deferred passes the one check that consumes the hold it
    was authorized under; the same fill without consuming counts both and is
    refused;
  - **the credit lock last** — a reservation with its check deferred takes
    exactly one lock fewer;
  - **a purchase past the limit** — a reservation whose bill would take the
    organization past its limit is ``CreditExceeded`` and nothing is bought;
    a limit lowered under the exposure is named by the doctor's read;
  - **the line's history** — a new limit ends the one in force and opens
    the next; ending the line ends credit management, every limit kept.

Run:  uv run hyper-test marketplace_credit

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then small pools in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_race import Writer, start_behind  # noqa: E402
from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.where import BindValue  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.credit import (  # noqa: E402
    CREDIT_NS,
    CreditExceeded,
    CreditNotManaged,
    CreditRefused,
    Exposure,
    HoldNotFound,
    HoldRefUsed,
    PaymentConflict,
    authorize,
    credit_history,
    exposure,
    hold_findings,
    over_limit,
    record_payment,
    release,
    require_within_limit,
    reverse_payment,
    set_credit_limit,
)
from services.marketplace.models import (  # noqa: E402
    CreditEntry,
    CreditHold,
    CreditLine,
    FulfillmentMode,
    LedgerAccount,
    LedgerSide,
    Offer,
    Reservation,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

MISTRAL = "mistralai/mistral-large"
USD = "USD"

LOCK_WAIT_SECONDS = 30.0
"""How long the race waits for both authorizations to show behind the
holder — a bound on a harness defect only (the lock manager proves it)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP,
            seed=SEED,
            drop=True,
            env={**os.environ, "HYPER_DATABASE_URL": DB_URL},
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _now(db: Database):
    return await db.query_val("SELECT clock_timestamp()")


async def _exposure(db: Database, org_id: int) -> Exposure:
    return await exposure(org_id, USD, await _now(db), db)


async def _hold(db: Database, org_id: int, amount: Decimal, ref: str) -> CreditHold:
    async with db.transaction():
        return await authorize(org_id, USD, amount, ref, db)


async def _raises[E: Exception](kind: type[E], call) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def run_checks() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
        reserved = (
            await FulfillmentMode.objects.using(db).filter(code="reserved").first()
        )
        offer = (
            await Offer.objects.using(db)
            .filter(mode_id=reserved.id, deployment_id__isnull=False)
            .first()
        )
        check(
            "the seed's organization and globex's reserved offer are there",
            None not in (umbrella, offer),
        )
        org = umbrella.id

        print("\n== not managed ==")
        start = await _exposure(db, org)
        refused = await _raises(
            CreditNotManaged, _hold(db, org, Decimal("1.00"), "t:unmanaged")
        )
        check(
            "no credit line: no limit, and an authorization is refused",
            start.limit is None and refused is not None,
            f"{start} {refused!r}",
        )

        print("\n== exposure ==")
        # A limit twenty above what umbrella owes now: every step below is
        # stated against it.
        base = start.total
        await set_credit_limit(org, USD, base + 20, by=None, reason="t", db=db)
        bought = await reserve(
            ReservationOrder(MISTRAL, "standard", offer.id, 1, 10),
            org_id=org,
            user_id=None,
            db=db,
        )
        bill = sum(
            (
                e.amount if e.side is LedgerSide.DEBIT else -e.amount
                for e in bought.lines
                if e.account is LedgerAccount.CUSTOMER_RECEIVABLE
            ),
            Decimal(0),
        )
        after_bill = await _exposure(db, org)
        check(
            "a reservation's bill is on the receivable: exposure grows by it",
            bill > 0 and after_bill.total == base + bill,
            f"bill {bill} {after_bill}",
        )

        print("\n== holds ==")
        room = base + 20 - after_bill.total
        first = await _hold(db, org, room / 2, "t:first")
        held = await _exposure(db, org)
        check(
            "within the limit a hold is taken: exposure grows by it",
            held.held == room / 2 and held.total == after_bill.total + room / 2,
            repr(held),
        )
        again = await _hold(db, org, room / 2, "t:first")
        check("the same ref and terms again: the same hold", again.id == first.id)
        other = await _raises(CreditRefused, _hold(db, org, room, "t:first"))
        check("the same ref on other terms: refused", other is not None)
        over = await _raises(CreditExceeded, _hold(db, org, room, "t:over"))
        check(
            "a hold that would pass the limit is refused, and holds nothing",
            over is not None
            and await CreditHold.objects.using(db).filter(ref="t:over").count() == 0,
            repr(over),
        )

        print("\n== payments ==")
        paid = await record_payment(org, USD, bill, "wire-1", by=None, db=db)
        after_pay = await _exposure(db, org)
        again_paid = await record_payment(org, USD, bill, "wire-1", by=None, db=db)
        check(
            "a payment lowers the receivable by exactly its amount; the same "
            "reference again writes nothing",
            paid
            and not again_paid
            and after_pay.receivable == after_bill.receivable - bill
            and await CreditEntry.objects.using(db)
            .filter(posting="payment:wire-1")
            .count()
            == 2,
            f"{after_pay}",
        )

        other_amount = await _raises(
            PaymentConflict,
            record_payment(org, USD, bill + 1, "wire-1", by=None, db=db),
        )
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        other_org = await _raises(
            PaymentConflict,
            record_payment(initech.id, USD, bill, "wire-1", by=None, db=db),
        )
        check(
            "the same reference on other terms — another amount, another "
            "organization — is PaymentConflict: a payment is recorded once, "
            "as it was",
            other_amount is not None and other_org is not None,
            f"{other_amount!r} {other_org!r}",
        )
        await record_payment(org, USD, Decimal("3.00"), "wire-2", by=None, db=db)
        before_reversal = await _exposure(db, org)
        reversed_payment = await reverse_payment(
            "wire-2", by=None, reason="chargeback", db=db
        )
        after_reversal = await _exposure(db, org)
        twice_reversed = await _raises(
            PaymentConflict,
            reverse_payment("wire-2", by=None, reason="again", db=db),
        )
        check(
            "a reversed payment puts the receivable back up by it, stamped "
            "with why; reversing it again is PaymentConflict",
            after_reversal.receivable == before_reversal.receivable + Decimal("3.00")
            and reversed_payment.reversed_at is not None
            and reversed_payment.reversal_reason == "chargeback"
            and twice_reversed is not None,
            f"{before_reversal} {after_reversal}",
        )

        print("\n== the race for the last of the limit ==")
        # What is left, split so that each hold fits alone and not both.
        left = (await _exposure(db, org)).available
        if left is None:
            check("umbrella is credit-managed", False)
            return
        each = (left * 3 / 4).quantize(Decimal("0.01"))
        locker = Database(DB_URL, max_size=2)
        await locker.connect()
        try:
            async with locker.transaction():
                holder = await locker.query_val("SELECT pg_backend_pid()")
                await locked_key(locker, CREDIT_NS, org, USD)
                writers = [
                    Writer(lambda r=ref: _hold(db, org, each, r), db, ref)
                    for ref in ("t:race-a", "t:race-b")
                ]
                overlap = await start_behind(
                    locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
                )
            for writer in writers:
                await writer.joined()
        finally:
            await locker.disconnect()
        outcomes = sorted(
            "held" if w.error is None else type(w.error).__name__ for w in writers
        )
        check(
            "two authorizations wait on the organization's credit lock at "
            "once, then one holds and the other is CreditExceeded",
            overlap.overlapped and outcomes == ["CreditExceeded", "held"],
            f"{overlap.diagnosis} {outcomes}",
        )

        print("\n== ending holds ==")
        winner = next(w for w in writers if w.error is None)
        await _released(db, "t:first", consumed=False)
        await _released(db, winner.name, consumed=True)
        ended = await _exposure(db, org)
        net = sum(
            (
                e.amount if e.side is LedgerSide.DEBIT else -e.amount
                for e in await CreditEntry.objects.using(db)
                .filter(account=LedgerAccount.CUSTOMER_AUTHORIZATION, party_org_id=org)
                .all()
            ),
            Decimal(0),
        )
        check(
            "released and consumed, both holds give their credit back and "
            "the customer's authorization nets to zero",
            ended.held == 0 and net == 0,
            f"{ended} net {net}",
        )
        twice = await _raises(HoldNotFound, _released(db, "t:first", consumed=False))
        check("releasing again: HoldNotFound", twice is not None)

        again_ref = await _raises(
            HoldRefUsed, _hold(db, org, Decimal("1.00"), "t:first")
        )
        check(
            "a reference whose hold ended cannot be held again (HoldRefUsed)",
            again_ref is not None,
        )
        too_fine = await _raises(
            CreditRefused, _hold(db, org, Decimal("1E-19"), "t:fine")
        )
        check(
            "an amount finer than the ledger holds is refused by name",
            too_fine is not None and "decimal places" in str(too_fine),
            repr(too_fine),
        )

        print("\n== a fill consumes its hold ==")
        price = bill / 10
        before_fill = (await _exposure(db, org)).total
        await set_credit_limit(
            org, USD, before_fill + price, by=None, reason="t", db=db
        )
        await _hold(db, org, price, "t:fill")
        async with db.transaction():
            filled = await reserve(
                ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
                org_id=org,
                user_id=None,
                db=db,
                check_credit=False,
            )
            await require_within_limit(org, USD, db, what="fill", consuming="t:fill")
        after_fill = await _exposure(db, org)
        check(
            "a fill at the exact limit passes: its bill replaces the hold it "
            "was authorized under (consumed under the one credit lock), never "
            "both counted",
            after_fill.total == before_fill + price
            and await CreditHold.objects.using(db)
            .filter(ref="t:fill", valid_until__isnull=True)
            .count()
            == 0,
            repr(after_fill),
        )
        await set_credit_limit(
            org, USD, after_fill.total + price, by=None, reason="t", db=db
        )
        await _hold(db, org, price, "t:fill-2")

        async def unconsumed() -> None:
            async with db.transaction():
                await reserve(
                    ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
                    org_id=org,
                    user_id=None,
                    db=db,
                    check_credit=False,
                )
                await require_within_limit(org, USD, db, what="fill")

        double = await _raises(CreditExceeded, unconsumed())
        check(
            "…the same fill checked without consuming its hold counts both, and "
            "is refused",
            double is not None,
            repr(double),
        )
        await _released(db, "t:fill-2", consumed=False)
        await cancel_reservation(
            filled.reservation.uid, org_id=org, by=None, reason="t", db=db
        )

        print("\n== the credit lock is taken last, and only when asked ==")
        await set_credit_limit(org, USD, None, by=None, reason="t", db=db)
        locks: list[int] = []
        for check_credit in (True, False):
            sent: list[str] = []

            def seen[T](
                execute: Callable[[str, Sequence[BindValue]], T],
                sql: str,
                params: Sequence[BindValue],
            ) -> T:
                sent.append(sql)
                return execute(sql, params)

            with db.execute_wrapper(seen):
                probe = await reserve(
                    ReservationOrder(MISTRAL, "standard", offer.id, 1, 1),
                    org_id=org,
                    user_id=None,
                    db=db,
                    check_credit=check_credit,
                )
            locks.append(sum("pg_advisory_xact_lock" in sql for sql in sent))
            await cancel_reservation(
                probe.reservation.uid, org_id=org, by=None, reason="t", db=db
            )
        check(
            "a reservation with its credit check deferred takes exactly one "
            "lock fewer (the credit lock): a fill takes it once, after every "
            "capacity lock",
            locks[0] == locks[1] + 1,
            repr(locks),
        )
        await set_credit_limit(
            org, USD, (await _exposure(db, org)).total + 20, by=None, reason="t", db=db
        )

        print("\n== a purchase past the limit ==")
        total = (await _exposure(db, org)).total
        await set_credit_limit(org, USD, total + bill / 2, by=None, reason="t", db=db)
        before = await Reservation.objects.using(db).filter(org_id=org).count()
        refused_buy = await _raises(
            CreditExceeded,
            reserve(
                ReservationOrder(MISTRAL, "standard", offer.id, 1, 10),
                org_id=org,
                user_id=None,
                db=db,
            ),
        )
        check(
            "a reservation whose bill would take the organization past its "
            "limit is CreditExceeded, and nothing is bought",
            refused_buy is not None
            and await Reservation.objects.using(db).filter(org_id=org).count() == before
            and (await _exposure(db, org)).total == total,
            repr(refused_buy),
        )
        # Exposure raised by a hold, then the limit lowered to half of it.
        await _hold(db, org, Decimal("2.00"), "t:doctor")
        raised = (await _exposure(db, org)).total
        await set_credit_limit(org, USD, raised / 2, by=None, reason="t", db=db)
        over = await over_limit(db)
        check(
            "a limit lowered under the exposure: the doctor names the "
            "organization past it",
            [(e.org_id, e.currency) for e in over] == [(org, USD)],
            repr(over),
        )

        print("\n== the line's history ==")
        await set_credit_limit(org, USD, None, by=None, reason="t", db=db)
        lines = await CreditLine.objects.using(db).filter(org_id=org).all()
        final = await _exposure(db, org)
        check(
            "ending the line ends credit management; every limit it had is kept",
            final.limit is None
            # base+20, the fill's exact limit and the next, 20 over, half a
            # bill over, half the raised exposure: six limits, each ended.
            and len(lines) == 6
            and all(line.valid_until is not None for line in lines),
            repr(lines),
        )

        print("\n== the doctor's hold reconciliation ==")
        orphaned = await hold_findings(db)
        check(
            "a hold left open when its line ended: the doctor names it (held "
            "with no credit line in force), and holds and journal agree",
            orphaned
            == [
                f"org {org} USD: {h.amount} held with no credit line in force"
                for h in await CreditHold.objects.using(db)
                .filter(org_id=org, ref="t:doctor")
                .all()
            ],
            repr(orphaned),
        )
        await _released(db, "t:doctor", consumed=False)
        check(
            "released, nothing is found",
            await hold_findings(db) == [],
            repr(await hold_findings(db)),
        )
        await set_credit_limit(org, USD, Decimal(1000), by=None, reason="t", db=db)
        unjournaled = await _unjournaled_hold_findings(db, org)
        check(
            "a hold with no journal lines: the doctor names the organization "
            "whose open holds and customer_authorization balance differ",
            len(unjournaled) == 1
            and unjournaled[0].startswith(f"org {org} USD: holds 1")
            and "vs journal 0" in unjournaled[0],
            repr(unjournaled),
        )

        print("\n== the operator's history ==")
        history = await credit_history(org, db)
        body = history.to_json()
        check(
            "the history reads every limit (newest first, the one in force "
            "open), every hold with its end, and serializes",
            len(history.lines) == 7
            and history.lines[0].valid_until is None
            and history.lines[0].limit == Decimal(1000)
            and all(h.valid_until is not None for h in history.holds)
            and any(h.ref == "t:doctor" for h in history.holds)
            and len(body["lines"]) == 7
            and len(body["holds"]) == len(history.holds),
            repr(body)[:600],
        )
    finally:
        await db.disconnect()


class _RolledBack(Exception):
    """Raised to roll a probe transaction back."""


async def _unjournaled_hold_findings(db: Database, org_id: int) -> list[str]:
    """The doctor's findings with a hold opened past the journal (the
    triggers-off write the check exists for), then rolled back."""
    found: list[str] = []
    try:
        async with db.transaction():
            await CreditHold.open(
                {"ref": "t:unjournaled"},
                valid_from=await _now(db),
                valid_until=None,
                db=db,
                org_id=org_id,
                currency=USD,
                amount=Decimal("1.00"),
            )
            found = await hold_findings(db)
            raise _RolledBack
    except _RolledBack:
        pass
    return found


async def _released(db: Database, ref: str, *, consumed: bool) -> CreditHold:
    async with db.transaction():
        return await release(ref, db, consumed=consumed, reason="t")


def main() -> bool:
    check("the database is set up and seeded", _seed())
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
