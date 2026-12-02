"""Credit: how much an organization may owe, and what it has committed (CR1).

An organization's EXPOSURE in a currency is what it owes on its receivable
— every customer-receivable line of the usage, reservation and settlement
journals, less every payment the credit journal records — plus the credit
its open authorization holds commit. The operator sets a LIMIT on it per
currency (:class:`~services.marketplace.models.CreditLine`, an interval
ledger: every limit it ever had kept, with who set it and why). An
organization with no line in force in a currency is not credit-managed
there: nothing checks its sales, and an authorization is refused
(:class:`CreditNotManaged`) — a FIRM bid needs a line.

**Authorization holds.** :func:`authorize` commits ``amount`` of the
organization's credit to one thing that may yet cost it (``ref``: a FIRM
bid, a purchase in progress), in the caller's transaction, under the
organization's credit lock (``locked_key(CREDIT_NS, org, currency)`` — the
one every authorization and payment of that organization takes, so two
authorizations never both fit in the last of the limit): refused
(:class:`CreditExceeded`, 409) when exposure plus the hold would pass the
limit. The hold is an interval (:class:`~services.marketplace.models.CreditHold`)
and balanced lines in the credit journal (posting ``hold:<id>``: debit the
customer's ``customer_authorization``, credit ``authorization_clearing``).
:func:`release` ends it — ``consumed`` when the thing cost (its charge was
posted on its own journal, where the exposure now counts it) — with the
reversing lines on the same posting.

**One lock order.** A path that takes a deployment's capacity lock and an
organization's credit lock takes them in this order, and the credit lock
LAST and once: the book's instrument lock, then every capacity lock it needs
(ascending deployment), then the credit lock. A purchase that makes several
reservations (a FIRM fill) reserves with the check deferred
(``reserve(..., check_credit=False)``) and checks once after every capacity
lock (:func:`require_within_limit`, consuming the bid's hold under the same
lock — the hold and the bill it becomes are never counted together).

**What is checked.** Authorizations and reservations. A request's usage is
not checked at accept (it accrues on the receivable as it is rated): an
organization whose usage takes it past its limit is refused its next
authorization or reservation, and the doctor names it
(``marketplace.credit_over_limit``).

**Payments.** :func:`record_payment` records money received from a
customer (a :class:`~services.marketplace.models.Payment` with its unique
reference, and posting ``payment:<reference>``: debit ``platform_cash``,
credit its receivable) — the same reference and terms again is a no-op,
other terms 409; :func:`reverse_payment` reverses one (a chargeback, a
mistake), once.

Every write is balanced at COMMIT by the database (``balanced_by``) and
append-only; this module is the only writer of the credit tables.

Usage:
    async with db.transaction():
        hold = await authorize(org_id, "USD", Decimal("120.00"), "bid:bid_1", db)
        ...
        await release("bid:bid_1", db, consumed=True, reason="filled")
"""

import sys
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.currency import UnknownCurrencyError, currency_of
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.locks import locked_key
from hyperdjango.pricing import LEDGER_DIGITS, LEDGER_SCALE, quantity
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.models import (
    CreditEntry,
    CreditHold,
    CreditKind,
    CreditLine,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    Payment,
    ReceivableBalance,
    ReservationEntry,
)

_THIS = sys.modules[__name__]
"""This module, as the one writer of the credit tables."""

CREDIT_NS = "mkt_credit"
"""The lock namespace of one organization's credit in one currency."""

PERM_MANAGE_CREDIT = "credit.manage"
"""How much an organization may owe and the payments it made: the
operator's, a platform permission (held by the superuser, by no
organization role)."""

MAX_REF = 100
"""The longest reference a hold or a payment is named by."""

CREDIT_AUTHORIZATIONS = CounterVec(
    "hyperdjango_marketplace_credit_authorizations_total",
    "Authorization holds asked for, by result (held, exceeded, not_managed)",
    ["result"],
)
CREDIT_HOLDS_ENDED = CounterVec(
    "hyperdjango_marketplace_credit_holds_ended_total",
    "Authorization holds ended, by how (released, consumed)",
    ["how"],
)
CREDIT_CHECKS = CounterVec(
    "hyperdjango_marketplace_credit_checks_total",
    "Charges checked against a credit limit (a reservation, a fill), by "
    "result (within, exceeded, not_managed)",
    ["result"],
)
CREDIT_PAYMENTS = CounterVec(
    "hyperdjango_marketplace_credit_payments_total",
    "Customer payments recorded, by result (recorded, duplicate, conflict, reversed)",
    ["result"],
)


class CreditRefused(ValueError):
    """A credit verb that cannot be done as stated (400)."""


def credit_currency(raw: str) -> str:
    """A credit read's ``currency`` as the currency authority names it —
    a code it does not know refused by name (400), never read as a line
    that is not there."""
    try:
        return currency_of(raw.strip() or "USD").code
    except UnknownCurrencyError as exc:
        raise CreditRefused(f"currency: {exc}") from None


class CreditNotManaged(LookupError):
    """The organization has no credit line in force in the currency: nothing
    can be authorized against it (409)."""


class CreditExceeded(ValueError):
    """The authorization would take the organization's exposure past its
    limit (409)."""


class PaymentConflict(ValueError):
    """A payment reference recorded on other terms, or a payment reversed
    already (409)."""


class PaymentNotFound(LookupError):
    """No payment is named by the reference (404)."""


class HoldRefUsed(ValueError):
    """A hold was already taken under this reference — a thing's credit is
    authorized once; a retry after it ended would orphan a hold (409)."""


class HoldNotFound(LookupError):
    """No open authorization hold is named by the reference (404)."""


register_exception_status(CreditRefused, 400, safe_detail=True)
register_exception_status(CreditNotManaged, 409, safe_detail=True)
register_exception_status(CreditExceeded, 409, safe_detail=True)
register_exception_status(HoldNotFound, 404, safe_detail=True)
register_exception_status(HoldRefUsed, 409, safe_detail=True)
register_exception_status(PaymentConflict, 409, safe_detail=True)
register_exception_status(PaymentNotFound, 404, safe_detail=True)


@dataclass(frozen=True, slots=True)
class Exposure:
    """One organization's credit in one currency at one instant: what it
    owes on its receivable (less its payments), what its open holds commit,
    the limit in force (``None``: not credit-managed) and what is left."""

    org_id: int
    currency: str
    receivable: Decimal
    held: Decimal
    limit: Decimal | None

    @property
    def total(self) -> Decimal:
        return self.receivable + self.held

    @property
    def available(self) -> Decimal | None:
        return None if self.limit is None else self.limit - self.total


_RECEIVABLE_SQL = (
    f"SELECT coalesce(sum(balance), 0) FROM {ReceivableBalance._meta.table} "
    "WHERE org_id = $1 AND currency = $2"
)
"""An organization's receivable in one currency: its balance's shards
summed — the four journals' lines as their triggers keep them
(:class:`~services.marketplace.models.ReceivableBalance`), a few rows
however long its history."""


_PURCHASED_SQL = (
    "SELECT DISTINCT party_org_id FROM ("
    + " UNION ALL ".join(
        f"SELECT party_org_id FROM {table} "
        "WHERE account = $2 AND party_org_id = ANY($1::bigint[])"
        for table in (LedgerEntry._meta.table, ReservationEntry._meta.table)
    )
    + ") purchasers"
)


async def market_standing(
    org_ids: Collection[int], at: datetime, db: Database
) -> frozenset[int]:
    """The organizations of ``org_ids`` that stand in the market: a credit
    line in force (the operator vouched for them), or a purchase on their
    receivable (they paid for something) — what an organization minted for
    free has neither of. One read of each."""
    if not org_ids:
        return frozenset()
    wanted = sorted(set(org_ids))
    vouched = await (
        CreditLine.objects.using(db)
        .filter(org_id__in=wanted)
        .current(at)
        .values_list("org_id", flat=True)
        .all()
    )
    purchased = await db.query(
        _PURCHASED_SQL, wanted, LedgerAccount.CUSTOMER_RECEIVABLE.value
    )
    return frozenset({*vouched, *(int(row["party_org_id"]) for row in purchased)})


def _checked(currency: str, ref: str | None = None) -> None:
    if len(currency) != 3 or not currency.isascii() or not currency.isupper():
        raise CreditRefused(f"currency {currency!r}: an ISO 4217 code")
    if ref is not None:
        _checked_ref(ref)


def ledger_amount(value: Decimal, name: str) -> Decimal:
    """``value`` as the ledger holds it (``LEDGER_SCALE`` places), refused
    by name when it has more places than that, is too large, or is not
    finite — so a value written is the value read back, and a retry
    compares equal."""
    if not value.is_finite():
        raise CreditRefused(f"{name}: a finite amount")
    held = value.quantize(Decimal(1).scaleb(-LEDGER_SCALE))
    if held != value:
        raise CreditRefused(f"{name}: at most {LEDGER_SCALE} decimal places")
    if held.adjusted() >= LEDGER_DIGITS - LEDGER_SCALE:
        raise CreditRefused(f"{name}: too large for the ledger")
    return held


def _checked_ref(ref: str) -> None:
    if not 0 < len(ref) <= MAX_REF:
        raise CreditRefused(f"a reference is 1 to {MAX_REF} characters")


async def credit_line(
    org_id: int, currency: str, at: datetime, db: Database
) -> CreditLine | None:
    """``org_id``'s credit line in force at ``at`` in ``currency``."""
    return (
        await CreditLine.objects.using(db)
        .filter(org_id=org_id, currency=currency)
        .current(at)
        .first()
    )


async def exposure(
    org_id: int,
    currency: str,
    at: datetime,
    db: Database,
    *,
    line: CreditLine | None = None,
) -> Exposure:
    """``org_id``'s exposure in ``currency`` at ``at`` (module docstring);
    ``line`` the credit line in force when the caller read it already."""
    _checked(currency)
    receivable = await db.query_val(_RECEIVABLE_SQL, org_id, currency)
    holds = (
        await CreditHold.objects.using(db)
        .filter(org_id=org_id, currency=currency)
        .current(at)
        .values_list("amount", flat=True)
        .all()
    )
    if line is None:
        line = await credit_line(org_id, currency, at, db)
    return Exposure(
        org_id,
        currency,
        Decimal(receivable),
        sum(holds, Decimal(0)),
        None if line is None else line.limit,
    )


async def require_within_limit(
    org_id: int,
    currency: str,
    db: Database,
    *,
    what: str,
    consuming: str | None = None,
) -> Exposure | None:
    """In ``db``'s transaction, after it wrote a charge (a reservation's
    bill, every bill of a fill): take ``org_id``'s credit lock in
    ``currency`` — the LAST lock (module docstring), held to COMMIT, so every
    authorization after it reads the charge — consume the hold ``consuming``
    names when there is one (the charge replaces it: never counted twice),
    and refuse the transaction (:class:`CreditExceeded`, 409) when the
    exposure now passes the limit. ``None`` when the organization is not
    credit-managed there (nothing summed); else the exposure read."""
    _checked(currency)
    at = await locked_key(db, CREDIT_NS, org_id, currency)
    if consuming is not None:
        await _end_hold(consuming, at, db, consumed=True, by=None, reason=what)
    line = await credit_line(org_id, currency, at, db)
    if line is None:
        CREDIT_CHECKS.inc_tuple(("not_managed",))
        return None
    now = await exposure(org_id, currency, at, db, line=line)
    if now.total > line.limit:
        CREDIT_CHECKS.inc_tuple(("exceeded",))
        raise CreditExceeded(
            f"{what}: organization {org_id} would owe {now.total} {currency} "
            f"of its {line.limit} credit"
        )
    CREDIT_CHECKS.inc_tuple(("within",))
    return now


async def open_holds(org_id: int, db: Database) -> list[CreditHold]:
    """``org_id``'s authorization holds in force now (the database's clock),
    oldest first."""
    return (
        await CreditHold.objects.using(db)
        .filter(org_id=org_id)
        .current(await db_now(db))
        .order_by("id")
        .all()
    )


async def db_now(db: Database) -> datetime:
    """The database's clock now — the one every credit interval is opened
    and closed on, so a read right after a write sees it."""
    return await db.query_val("SELECT clock_timestamp()")


HISTORY_ROWS = 100
"""The most rows of each kind one history read returns (newest first)."""


@dataclass(frozen=True, slots=True)
class CreditHistory:
    """An organization's credit as the operator audits it: every limit it
    had (newest first), its payments (reversed ones included) and its holds
    (ended ones included)."""

    lines: list[CreditLine]
    payments: list[Payment]
    holds: list[CreditHold]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "lines": [
                {
                    "currency": line.currency,
                    "limit": str(quantity(line.limit)),
                    "from": line.valid_from.isoformat(),
                    "until": None
                    if line.valid_until is None
                    else line.valid_until.isoformat(),
                    "set_by": line.set_by,
                    "set_reason": line.set_reason,
                    "ended_by": line.ended_by,
                    "end_reason": line.reason,
                }
                for line in self.lines
            ],
            "payments": [
                {
                    "reference": p.reference,
                    "currency": p.currency,
                    "amount": str(quantity(p.amount)),
                    "recorded_by": p.recorded_by,
                    "recorded_at": p.created_at.isoformat(),
                    "reversed_at": None
                    if p.reversed_at is None
                    else p.reversed_at.isoformat(),
                    "reversed_by": p.reversed_by,
                    "reversal_reason": p.reversal_reason,
                }
                for p in self.payments
            ],
            "holds": [hold_json(h) for h in self.holds],
        }


async def credit_history(org_id: int, db: Database) -> CreditHistory:
    """``org_id``'s credit history (:class:`CreditHistory`)."""
    return CreditHistory(
        await CreditLine.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(HISTORY_ROWS)
        .all(),
        await Payment.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(HISTORY_ROWS)
        .all(),
        await CreditHold.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(HISTORY_ROWS)
        .all(),
    )


_AUTHORIZED_SQL = (
    "SELECT party_org_id, currency, "
    "sum(CASE WHEN side = $1 THEN amount ELSE -amount END) AS net "
    f"FROM {CreditEntry._meta.table} WHERE account = $2 "
    "GROUP BY party_org_id, currency"
)


async def hold_findings(db: Database) -> list[str]:
    """What the holds and the credit journal disagree on, and holds no line
    stands behind — the doctor's ``credit_holds``: per organization and
    currency, the open holds' sum against the ``customer_authorization``
    balance the journal carries (one write each; they never differ unless
    one was written without the other), and open holds of an organization
    with no credit line in force there."""
    at = await db_now(db)
    held: dict[tuple[int, str], Decimal] = {}
    for hold in await CreditHold.objects.using(db).current(at).all():
        key = (hold.org_id, hold.currency)
        held[key] = held.get(key, Decimal(0)) + hold.amount
    journal = {
        (int(row["party_org_id"]), str(row["currency"])): Decimal(row["net"])
        for row in await db.query(
            _AUTHORIZED_SQL,
            LedgerSide.DEBIT.value,
            LedgerAccount.CUSTOMER_AUTHORIZATION.value,
        )
    }
    found: list[str] = []
    for key in sorted(held.keys() | journal.keys()):
        if held.get(key, Decimal(0)) != journal.get(key, Decimal(0)):
            found.append(
                f"org {key[0]} {key[1]}: holds {held.get(key, 0)} vs journal "
                f"{journal.get(key, 0)}"
            )
    managed = {
        (line.org_id, line.currency)
        for line in await CreditLine.objects.using(db).current(at).all()
    }
    found.extend(
        f"org {org} {currency}: {amount} held with no credit line in force"
        for (org, currency), amount in sorted(held.items())
        if (org, currency) not in managed
    )
    return found


async def over_limit(db: Database) -> list[Exposure]:
    """Every credit-managed organization whose exposure is past its limit
    now (the limit was lowered under it, or a charge not checked at the
    time) — what the doctor names."""
    at = await db_now(db)
    lines = await CreditLine.objects.using(db).current(at).order_by("id").all()
    found: list[Exposure] = []
    for line in lines:
        now = await exposure(line.org_id, line.currency, at, db)
        if now.limit is not None and now.total > now.limit:
            found.append(now)
    return found


def exposure_json(now: Exposure) -> dict[str, JSONValue]:
    """An exposure as the API states it: every amount exact, at the scale
    a receipt quotes (:func:`~hyperdjango.pricing.quantity`)."""
    return {
        "org_id": now.org_id,
        "currency": now.currency,
        "receivable": str(quantity(now.receivable)),
        "held": str(quantity(now.held)),
        "limit": None if now.limit is None else str(quantity(now.limit)),
        "available": None if now.available is None else str(quantity(now.available)),
    }


def hold_json(hold: CreditHold) -> dict[str, JSONValue]:
    return {
        "ref": hold.ref,
        "currency": hold.currency,
        "amount": str(quantity(hold.amount)),
        "since": hold.valid_from.isoformat(),
        "ended_at": None if hold.valid_until is None else hold.valid_until.isoformat(),
    }


async def set_credit_limit(
    org_id: int,
    currency: str,
    limit: Decimal | None,
    *,
    by: int | None,
    reason: str,
    db: Database,
) -> CreditLine | None:
    """Set ``org_id``'s credit limit in ``currency`` from now (the
    operator's verb): the line in force ends and ``limit`` opens the next —
    ``None`` ends credit management there. The new line, or ``None``."""
    _checked(currency)
    if limit is not None:
        limit = ledger_amount(limit, "limit")
        if limit < 0:
            raise CreditRefused("a credit limit is not negative")
    async with db.transaction():
        at = await locked_key(db, CREDIT_NS, org_id, currency)
        await CreditLine.close(
            {"org_id": org_id, "currency": currency},
            at=at,
            by=by,
            reason=reason[:200],
            db=db,
        )
        if limit is None:
            return None
        return await CreditLine.open(
            {"org_id": org_id, "currency": currency},
            valid_from=at,
            valid_until=None,
            db=db,
            limit=limit,
            set_by=by,
            set_reason=reason[:200],
        )


async def authorize(
    org_id: int, currency: str, amount: Decimal, ref: str, db: Database
) -> CreditHold:
    """Commit ``amount`` of ``org_id``'s credit in ``currency`` to ``ref``,
    in ``db``'s transaction (module docstring). Asked again while the hold
    of ``ref`` is open with the same terms, that hold; with other terms,
    refused (400); after it ended, :class:`HoldRefUsed` (409 — a thing is
    authorized once). :class:`CreditNotManaged` (409) with no line in
    force; :class:`CreditExceeded` (409) past the limit."""
    _checked(currency, ref)
    amount = ledger_amount(amount, "amount")
    if amount <= 0:
        raise CreditRefused("an authorization holds a positive amount")
    at = await locked_key(db, CREDIT_NS, org_id, currency)
    previous = (
        await CreditHold.objects.using(db).filter(ref=ref).order_by("-id").first()
    )
    if previous is not None:
        if previous.valid_until is not None:
            raise HoldRefUsed(f"hold {ref} was taken already, and has ended")
        if (previous.org_id, previous.currency, previous.amount) == (
            org_id,
            currency,
            amount,
        ):
            return previous
        raise CreditRefused(f"hold {ref} is open on other terms")
    line = await credit_line(org_id, currency, at, db)
    if line is None:
        CREDIT_AUTHORIZATIONS.inc_tuple(("not_managed",))
        raise CreditNotManaged(
            f"organization {org_id} has no credit line in {currency}"
        )
    now = await exposure(org_id, currency, at, db, line=line)
    if now.total + amount > line.limit:
        CREDIT_AUTHORIZATIONS.inc_tuple(("exceeded",))
        raise CreditExceeded(
            f"organization {org_id}: {now.total} {currency} committed of "
            f"{line.limit}; {amount} more does not fit"
        )
    hold = await CreditHold.open(
        {"ref": ref},
        valid_from=at,
        valid_until=None,
        db=db,
        org_id=org_id,
        currency=currency,
        amount=amount,
    )
    await _post_hold(hold, CreditKind.HOLD, None, db)
    CREDIT_AUTHORIZATIONS.inc_tuple(("held",))
    return hold


async def release(
    ref: str,
    db: Database,
    *,
    consumed: bool,
    by: int | None = None,
    reason: str = "",
) -> CreditHold:
    """End the open authorization hold ``ref`` (module docstring), in
    ``db``'s transaction: ``consumed`` when the thing cost. 404 when no
    hold of ``ref`` is open."""
    _checked_ref(ref)
    found = await CreditHold.objects.using(db).filter(ref=ref).order_by("-id").first()
    if found is None or found.valid_until is not None:
        raise HoldNotFound(f"no open hold {ref}")
    at = await locked_key(db, CREDIT_NS, found.org_id, found.currency)
    return await _end_hold(ref, at, db, consumed=consumed, by=by, reason=reason)


async def _end_hold(
    ref: str,
    at: datetime,
    db: Database,
    *,
    consumed: bool,
    by: int | None,
    reason: str,
) -> CreditHold:
    """Close the hold ``ref`` at ``at`` (its organization's credit lock held)
    and post its reversal. 404 when none of ``ref`` is open then."""
    ended = await CreditHold.close(
        {"ref": ref}, at=at, by=by, reason=reason[:200], db=db
    )
    if ended is None:
        raise HoldNotFound(f"no open hold {ref}")
    kind = CreditKind.HOLD_CONSUMED if consumed else CreditKind.HOLD_RELEASE
    await _post_hold(ended, kind, by, db)
    CREDIT_HOLDS_ENDED.inc_tuple(("consumed" if consumed else "released",))
    return ended


async def _post_hold(
    hold: CreditHold, kind: CreditKind, by: int | None, db: Database
) -> None:
    """A hold's two lines (its opening), or their reversal (its end)."""
    opening = kind is CreditKind.HOLD
    customer_side = LedgerSide.DEBIT if opening else LedgerSide.CREDIT
    platform_side = LedgerSide.CREDIT if opening else LedgerSide.DEBIT
    posting = f"hold:{hold.id}"
    await (
        authority_objects(CreditEntry, _THIS)
        .using(db)
        .bulk_create(
            [
                CreditEntry(
                    posting=posting,
                    kind=kind,
                    currency=hold.currency,
                    account=LedgerAccount.CUSTOMER_AUTHORIZATION,
                    side=customer_side,
                    amount=hold.amount,
                    party_org_id=hold.org_id,
                    by=by,
                ),
                CreditEntry(
                    posting=posting,
                    kind=kind,
                    currency=hold.currency,
                    account=LedgerAccount.AUTHORIZATION_CLEARING,
                    side=platform_side,
                    amount=hold.amount,
                    party_org_id=None,
                    by=by,
                ),
            ]
        )
    )


async def record_payment(
    org_id: int,
    currency: str,
    amount: Decimal,
    reference: str,
    *,
    by: int | None,
    db: Database,
) -> bool:
    """Record ``amount`` received from ``org_id`` in ``currency`` (the
    operator's verb, named by the payment's own ``reference``): its
    receivable falls by it. Idempotent by the reference — the same
    reference with the same terms again writes nothing (``False``); with
    other terms (another organization, currency or amount) it is
    :class:`PaymentConflict` (409): a payment is recorded once, as it
    was."""
    _checked(currency, reference)
    amount = ledger_amount(amount, "amount")
    if amount <= 0:
        raise CreditRefused("a payment is a positive amount")
    terms = (org_id, currency, amount)
    async with db.transaction():
        # This organization's payments are recorded one at a time; another
        # organization naming the same reference at once meets the unique
        # reference (its row is not this one's terms).
        await locked_key(db, CREDIT_NS, org_id, currency)
        held = await Payment.objects.using(db).filter(reference=reference).first()
        if held is None:
            await (
                authority_objects(Payment, _THIS)
                .using(db)
                .bulk_create(
                    [
                        Payment(
                            reference=reference,
                            org_id=org_id,
                            currency=currency,
                            amount=amount,
                            recorded_by=by,
                        )
                    ],
                    ignore_conflicts=True,
                )
            )
            written = (
                await Payment.objects.using(db).filter(reference=reference).first()
            )
            if (
                written is not None
                and (
                    written.org_id,
                    written.currency,
                    written.amount,
                )
                == terms
            ):
                await _post_payment(written, CreditKind.PAYMENT, by, db)
                CREDIT_PAYMENTS.inc_tuple(("recorded",))
                return True
            held = written
        if held is not None and (held.org_id, held.currency, held.amount) == terms:
            CREDIT_PAYMENTS.inc_tuple(("duplicate",))
            return False
        CREDIT_PAYMENTS.inc_tuple(("conflict",))
        raise PaymentConflict(f"payment {reference} was recorded on other terms")


async def reverse_payment(
    reference: str, *, by: int | None, reason: str, db: Database
) -> Payment:
    """Reverse the payment ``reference`` (the operator's verb: a chargeback,
    a payment recorded by mistake): the opposite lines on its posting, its
    organization's receivable back up by it, the payment stamped with who
    and why. 404 for no such payment; 409 for one reversed already."""
    _checked_ref(reference)
    found = await Payment.objects.using(db).filter(reference=reference).first()
    if found is None:
        raise PaymentNotFound(f"no payment {reference}")
    async with db.transaction():
        at = await locked_key(db, CREDIT_NS, found.org_id, found.currency)
        payments = authority_objects(Payment, _THIS).using(db)
        changed = await payments.filter(id=found.id, reversed_at__isnull=True).update(
            reversed_at=at,
            reversed_by=by,
            reversal_reason=reason[:200],
            returning=["id"],
        )
        if not changed:
            raise PaymentConflict(f"payment {reference} was reversed already")
        await _post_payment(found, CreditKind.PAYMENT_REVERSAL, by, db)
    CREDIT_PAYMENTS.inc_tuple(("reversed",))
    reversed_payment = await Payment.objects.using(db).filter(id=found.id).first()
    if reversed_payment is None:
        raise PaymentNotFound(f"no payment {reference}")
    return reversed_payment


async def _post_payment(
    payment: Payment, kind: CreditKind, by: int | None, db: Database
) -> None:
    """A payment's two lines (received), or their reversal."""
    received = kind is CreditKind.PAYMENT
    await (
        authority_objects(CreditEntry, _THIS)
        .using(db)
        .bulk_create(
            [
                CreditEntry(
                    posting=f"payment:{payment.reference}",
                    kind=kind,
                    currency=payment.currency,
                    account=LedgerAccount.PLATFORM_CASH,
                    side=LedgerSide.DEBIT if received else LedgerSide.CREDIT,
                    amount=payment.amount,
                    party_org_id=None,
                    by=by,
                ),
                CreditEntry(
                    posting=f"payment:{payment.reference}",
                    kind=kind,
                    currency=payment.currency,
                    account=LedgerAccount.CUSTOMER_RECEIVABLE,
                    side=LedgerSide.CREDIT if received else LedgerSide.DEBIT,
                    amount=payment.amount,
                    party_org_id=payment.org_id,
                    by=by,
                ),
            ]
        )
    )
