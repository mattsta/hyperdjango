"""Settlement: the period close, dual statements, the dispute reserve, issue credits.

**One set of lines, every party's statement.** A period's lines are every
line posted in it (``period_start``, decided under the period's lock when the
line was written — :mod:`services.marketplace.periods`) in three journals:
requests' ratings (:class:`~services.marketplace.models.LedgerEntry`),
reservations' bills (:class:`~services.marketplace.models.ReservationEntry`)
and settlement postings (:class:`~services.marketplace.models.SettlementEntry`:
reserve holds and releases, issue credits). Each line names the sale's two
parties and what it is (``role``), so the close states the period by GROUP BY
over the same lines, three ways:

* a **customer's invoice** — its receivable: per metric, the ``list`` amount,
  the ``discount_platform`` / ``discount_provider`` lines that took promotions
  and funded terms off it, ``bid_cap`` (what a capped bid let it off) and
  ``issue_credit``;
* a **provider's settlement** — its payable: ``payable`` per metric (list
  less the take), ``discount_provider`` and ``bid_cap`` (what it funded),
  ``reserve_held`` /
  ``reserve_released`` / ``reserve_applied``, ``issue_credit``; and memo lines
  (``list``, ``take``, ``discount_platform``, ``reserve_balance``) that
  explain without adding;
* the **platform's book** — ``take``, ``promo_expense``, ``issue_credit``.

Every line of every journal balances within its group, so the period balances,
and the close proves it before it commits: the customers' invoices plus the
platform's promotion expense equal the providers' settlements plus their
reserves plus the platform's revenue, exactly — the sum over the parties is
zero. Lines posted for a request, a reservation or an issue subject that an
earlier period already stated are marked ``adjustment`` and shown apart.

**Immutable once closed.** The close writes a
:class:`~services.marketplace.models.SettlementPeriod` row, one
:class:`~services.marketplace.models.Statement` per party and view, and their
:class:`~services.marketplace.models.StatementLine` rows — append-only at the
database. A line written after the close is posted in a later period (the
period lock), so a correction to a closed period — an accepted issue's
re-rating, a credit — is an adjustment on a later statement, never an edit.
:func:`reconcile` recomputes a closed period from its lines and compares it
with what was issued; the service's doctor check runs it for every closed
period.

**The dispute reserve.** A contract's ``reserve_bps`` holds that share of
what the provider is owed under it in a period (its payable and the discounts
it funds, net, when positive) in ``dispute_reserve`` at the period's close —
a posting that debits the payable and credits the reserve. The period's
dispute window stays open until the NEXT period closes (a party may open an
issue on what it stated until then); the reserve is released at the first
close after that at which no issue about the period is still undecided
(:func:`services.marketplace.issues.unsettled_on`). Released by postings,
never by an edit: first the part that COVERS the provider's corrections to
the period's sales posted since (``reserve_applied`` — its payable already
carries those corrections as debits), then the rest (``reserve_release``).

**Credits.** An accepted issue may credit the party that opened it
(:func:`post_issue_credit`): the customer's receivable (funded by the
provider's payable or the platform's revenue) or a provider's payable
(funded by the platform), posted in the open period under the credit's own
balanced posting.

Usage:
    closed = await close_period("USD", date(2026, 9, 1), by=admin_id, db=db)
    findings = await reconcile(closed.period, db)   # [] when it reconciles
"""

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import QueryCanceled
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Count, Min, Sum
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.native import token_hex
from hyperdjango.pricing import pricing_context, quantity, quantize_for_ledger, total
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import emit
from hyperdjango.write_authority import authority_objects
from services.marketplace.contracts import BPS_PER_WHOLE
from services.marketplace.issues import stated_period, unsettled_on
from services.marketplace.market import MarketNotFound, quantity_unit
from services.marketplace.models import (
    Contract,
    FundedBy,
    IssueParty,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
    ReservationEntry,
    SettlementEntry,
    SettlementKind,
    SettlementPeriod,
    Statement,
    StatementCategory,
    StatementLine,
    StatementSource,
    StatementView,
    UsageIssue,
)
from services.marketplace.notifications import STATEMENT_ISSUED, org_owner
from services.marketplace.observability import (
    ISSUE_CREDITS,
    PERIOD_CLOSES,
    RESERVE_POSTINGS,
    STATEMENTS,
    CloseResult,
)
from services.marketplace.periods import (
    CLOSE_STATEMENT_TIMEOUT,
    PERIOD_LOCK,
    close_statement_timeout,
    following,
    is_closed,
    last_closed,
    period_end,
    period_label,
    period_of,
    posting_period,
)

_THIS = sys.modules[__name__]
"""This module, as the settlement tables' write authority."""

_ZERO = Decimal(0)
_BPS = Decimal(BPS_PER_WHOLE)

STATEMENT_UID_PREFIX = "stm_"


# ── Refusals ─────────────────────────────────────────────────────────────────


class CloseRefused(ValueError):
    """A period that cannot be closed now: not ended, already closed, or an
    earlier period of the book still open."""


class CreditRefused(ValueError):
    """An issue credit that cannot be posted as stated."""


class Unreconciled(RuntimeError):
    """A close whose statements would not reconcile — raised inside the
    close's transaction, so nothing commits. ``findings`` names each thing
    that does not add up."""

    def __init__(self, message: str, findings: Sequence[str] = ()) -> None:
        RuntimeError.__init__(self, message)
        self.findings = tuple(findings)


register_exception_status(CloseRefused, 409, safe_detail=True)
register_exception_status(CreditRefused, 400, safe_detail=True)
# The operator's verb over books that do not add up: a conflict with the
# ledger as it stands, named line by line — never a bare 500.
register_exception_status(Unreconciled, 409, safe_detail=True)


def _sub(a: Decimal, b: Decimal) -> Decimal:
    return pricing_context().subtract(a, b)


def _neg(a: Decimal) -> Decimal:
    return pricing_context().minus(a)


def _amount(raw: JSONValue) -> Decimal:
    """A summed amount as the database returned it, exactly."""
    return _ZERO if raw is None else Decimal(str(raw))


# ── Issue credits ────────────────────────────────────────────────────────────


def credit_posting(issue_uid: str) -> str:
    """The posting an accepted issue's credit is written under."""
    return f"credit:{issue_uid}"


async def post_issue_credit(
    issue: UsageIssue, amount: Decimal, funded_by: FundedBy, *, db: Database
) -> list[SettlementEntry]:
    """Credit ``amount`` to the party that opened ``issue`` (the customer when
    the platform opened it), funded by ``funded_by``, in the open period —
    in the caller's transaction, which holds the issue's locks and moves it
    to ``accepted``. Balanced at COMMIT (``balanced_by``).

    Refused as :class:`CreditRefused` (400): an amount that is not positive
    or does not fit the ledger's scale, a provider funding its own credit, a
    provider-funded credit on a subject with no provider."""
    context = pricing_context()
    if not amount.is_finite() or amount <= 0:
        raise CreditRefused("a credit is a positive amount")
    try:
        exact = quantize_for_ledger(amount)
    except ValueError as exc:
        raise CreditRefused(str(exc)) from None
    if context.compare(exact, amount) != 0:
        raise CreditRefused(
            f"credit {amount} has more places than the ledger holds; state it "
            "at 18 places or fewer"
        )
    to_customer = issue.opened_by is not IssueParty.PROVIDER
    payee_org = issue.customer_org_id if to_customer else issue.provider_org_id
    if payee_org is None:
        raise CreditRefused(
            f"issue {issue.uid} names no {'customer' if to_customer else 'provider'} "
            "to credit"
        )
    if funded_by is FundedBy.PROVIDER and (
        not to_customer or issue.provider_org_id is None
    ):
        raise CreditRefused(
            "a provider funds a credit to its customer; the platform funds a "
            "credit to a provider"
        )
    period = await posting_period(issue.currency, db)
    stated = await stated_period(issue, db)
    adjustment = stated is not None and stated < period
    posting = credit_posting(issue.uid)

    def line(
        account: LedgerAccount, side: LedgerSide, party: int | None
    ) -> SettlementEntry:
        return SettlementEntry(
            posting=posting,
            kind=SettlementKind.ISSUE_CREDIT,
            currency=issue.currency,
            account=account,
            side=side,
            amount=exact,
            party_org_id=party,
            customer_org_id=issue.customer_org_id,
            provider_org_id=issue.provider_org_id,
            period_start=period,
            adjustment=adjustment,
            issue_id=issue.id,
        )

    entries = [
        line(
            LedgerAccount.CUSTOMER_RECEIVABLE
            if to_customer
            else LedgerAccount.PROVIDER_PAYABLE,
            LedgerSide.CREDIT,
            payee_org,
        ),
        line(LedgerAccount.PROVIDER_PAYABLE, LedgerSide.DEBIT, issue.provider_org_id)
        if funded_by is FundedBy.PROVIDER
        else line(LedgerAccount.PLATFORM_REVENUE, LedgerSide.DEBIT, None),
    ]
    await authority_objects(SettlementEntry, _THIS).using(db).bulk_create(entries)
    ISSUE_CREDITS.inc_tuple((funded_by.value,))
    logger.info(
        "marketplace: issue {issue} credits {amount} {currency} to the {payee}, "
        "funded by the {funder}, in the {period} period",
        issue=issue.uid,
        amount=str(quantity(exact)),
        currency=issue.currency,
        payee="customer" if to_customer else "provider",
        funder=funded_by.value,
        period=period_label(period),
    )
    return entries


# ── The books of a period ────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LineKey:
    """What one statement line is: its category, journal, metric and whether
    it adjusts an earlier period, and whether it is a memo."""

    category: StatementCategory
    source: StatementSource
    metric_code: str = ""
    adjustment: bool = False
    memo: bool = False


@dataclass(slots=True)
class PartyBook:
    """One party's statement, being summed: its lines by key (amount,
    quantity) and its counts."""

    view: StatementView
    party_org_id: int | None
    lines: dict[LineKey, tuple[Decimal, Decimal]] = field(default_factory=dict)
    requests: int = 0
    reservations: int = 0

    def add(self, key: LineKey, amount: Decimal, units: Decimal = _ZERO) -> None:
        was_amount, was_units = self.lines.get(key, (_ZERO, _ZERO))
        self.lines[key] = (total((was_amount, amount)), total((was_units, units)))

    @property
    def total(self) -> Decimal:
        """The party's net for the period: every line but the memos."""
        return total(a for key, (a, _u) in self.lines.items() if not key.memo)

    def reserve_balance(self) -> Decimal:
        """How much the party's reserve moved in the period (a memo)."""
        return total(
            a
            for key, (a, _u) in self.lines.items()
            if key.category is StatementCategory.RESERVE_BALANCE
        )

    def stated(self) -> list[tuple[LineKey, Decimal, Decimal]]:
        """Its lines with anything on them, in a stable order."""
        return sorted(
            ((key, a, u) for key, (a, u) in self.lines.items() if a != 0 or u != 0),
            key=lambda row: (
                row[0].memo,
                row[0].source.value,
                row[0].metric_code,
                row[0].adjustment,
                row[0].category.value,
            ),
        )


@dataclass(slots=True)
class Books:
    """A period's statements, computed from its lines, and its accounts
    summed straight from the same lines regardless of role — the second
    reading a reconciliation compares the first with."""

    currency: str
    period: date
    customers: dict[int, PartyBook] = field(default_factory=dict)
    providers: dict[int, PartyBook] = field(default_factory=dict)
    platform: PartyBook = field(
        default_factory=lambda: PartyBook(StatementView.PLATFORM_BOOK, None)
    )
    accounts: dict[LedgerAccount, Decimal] = field(default_factory=dict)
    lines: int = 0

    def customer(self, org_id: int) -> PartyBook:
        return self.customers.setdefault(
            org_id, PartyBook(StatementView.CUSTOMER_INVOICE, org_id)
        )

    def provider(self, org_id: int) -> PartyBook:
        return self.providers.setdefault(
            org_id, PartyBook(StatementView.PROVIDER_SETTLEMENT, org_id)
        )

    def all(self) -> list[PartyBook]:
        return [
            *(self.customers[k] for k in sorted(self.customers)),
            *(self.providers[k] for k in sorted(self.providers)),
            self.platform,
        ]

    def account(self, account: LedgerAccount) -> Decimal:
        return self.accounts.get(account, _ZERO)

    def imbalance(self) -> Decimal:
        """Σ customers − Σ providers (payable and reserve) − the platform's
        book: zero when the parties' statements account for every line."""
        receivable = total(b.total for b in self.customers.values())
        payable = total(b.total for b in self.providers.values())
        reserve = total(b.reserve_balance() for b in self.providers.values())
        return _sub(_sub(_sub(receivable, payable), reserve), self.platform.total)

    def findings(self) -> list[str]:
        """Everything that does not reconcile: the parties do not sum to zero,
        or a view's totals differ from its account summed straight."""
        found: list[str] = []
        imbalance = self.imbalance()
        if imbalance != 0:
            found.append(f"the parties' statements sum to {imbalance}, not 0")
        checks = (
            (
                "customers' invoices",
                total(b.total for b in self.customers.values()),
                self.account(LedgerAccount.CUSTOMER_RECEIVABLE),
            ),
            (
                "providers' settlements",
                total(b.total for b in self.providers.values()),
                self.account(LedgerAccount.PROVIDER_PAYABLE),
            ),
            (
                "providers' reserves",
                total(b.reserve_balance() for b in self.providers.values()),
                self.account(LedgerAccount.DISPUTE_RESERVE),
            ),
            (
                "the platform's book",
                self.platform.total,
                _sub(
                    self.account(LedgerAccount.PLATFORM_REVENUE),
                    self.account(LedgerAccount.PROMO_EXPENSE),
                ),
            ),
        )
        for what, stated, straight in checks:
            if stated != straight:
                found.append(
                    f"{what} total {stated} but the lines' account sums {straight}"
                )
        return found


_NORMAL: frozendict[LedgerAccount, LedgerSide] = frozendict(
    {
        LedgerAccount.CUSTOMER_RECEIVABLE: LedgerSide.DEBIT,
        LedgerAccount.PROVIDER_PAYABLE: LedgerSide.CREDIT,
        LedgerAccount.PLATFORM_REVENUE: LedgerSide.CREDIT,
        LedgerAccount.PROMO_EXPENSE: LedgerSide.DEBIT,
        LedgerAccount.DISPUTE_RESERVE: LedgerSide.CREDIT,
    }
)


def _on_normal_side(
    account: LedgerAccount, side: LedgerSide, amount: Decimal
) -> Decimal:
    """``amount`` as it moves ``account``'s balance on its normal side."""
    return amount if side is _NORMAL[account] else _neg(amount)


@dataclass(frozen=True, slots=True)
class _Row:
    """One grouped sum of a journal's lines."""

    source: StatementSource
    customer_org_id: int | None
    provider_org_id: int | None
    party_org_id: int | None
    account: LedgerAccount
    side: LedgerSide
    role: LineRole | None
    kind: SettlementKind | None
    metric_code: str
    adjustment: bool
    amount: Decimal
    units: Decimal
    count: int


async def _rated_rows(
    model: type[LedgerEntry] | type[ReservationEntry],
    source: StatementSource,
    currency: str,
    period: date,
    db: Database,
) -> list[_Row]:
    """A rated journal's lines of the period, summed by what a statement
    groups on — one GROUP BY in the database."""
    grouping = [
        "customer_org_id",
        "provider_org_id",
        "party_org_id",
        "account",
        "side",
        "role",
        "metric_code",
    ]
    if model is LedgerEntry:
        grouping.append("adjustment")
    rows = (
        await model.objects.using(db)
        .filter(period_start=period, currency=currency)
        .values(*grouping)
        .annotate(amount_sum=Sum("amount"), units_sum=Sum("quantity"), n=Count("id"))
        .all()
    )
    return [
        _Row(
            source,
            row["customer_org_id"],
            row["provider_org_id"],
            row["party_org_id"],
            LedgerAccount(row["account"]),
            LedgerSide(row["side"]),
            LineRole(row["role"]),
            None,
            row["metric_code"],
            bool(row["adjustment"]) if model is LedgerEntry else False,
            _amount(row["amount_sum"]),
            _amount(row["units_sum"]),
            int(row["n"]),
        )
        for row in rows
    ]


async def _settlement_rows(currency: str, period: date, db: Database) -> list[_Row]:
    rows = (
        await SettlementEntry.objects.using(db)
        .filter(period_start=period, currency=currency)
        .values(
            "customer_org_id",
            "provider_org_id",
            "party_org_id",
            "account",
            "side",
            "kind",
            "adjustment",
        )
        .annotate(amount_sum=Sum("amount"), n=Count("id"))
        .all()
    )
    return [
        _Row(
            StatementSource.SETTLEMENT,
            row["customer_org_id"],
            row["provider_org_id"],
            row["party_org_id"],
            LedgerAccount(row["account"]),
            LedgerSide(row["side"]),
            None,
            SettlementKind(row["kind"]),
            "",
            bool(row["adjustment"]),
            _amount(row["amount_sum"]),
            _ZERO,
            int(row["n"]),
        )
        for row in rows
    ]


def _debit_positive(row: _Row) -> Decimal:
    return row.amount if row.side is LedgerSide.DEBIT else _neg(row.amount)


def _units(row: _Row) -> Decimal:
    return row.units if row.side is LedgerSide.DEBIT else _neg(row.units)


def _rated(books: Books, row: _Row) -> None:
    """One rated row onto the three views (module docstring)."""
    if row.customer_org_id is None or row.provider_org_id is None or row.role is None:
        return
    customer = books.customer(row.customer_org_id)
    provider = books.provider(row.provider_org_id)
    debit = _debit_positive(row)
    metric = row.metric_code
    adj = row.adjustment
    src = row.source
    match row.role:
        case LineRole.CHARGE:
            # The customer's charge is its list less the discounts, which are
            # added back on their own rows below.
            customer.add(
                LineKey(StatementCategory.LIST, src, metric, adj), debit, _units(row)
            )
            provider.add(
                LineKey(StatementCategory.LIST, src, metric, adj, memo=True), debit
            )
        case LineRole.DISCOUNT:
            by_provider = row.account is LedgerAccount.PROVIDER_PAYABLE
            category = (
                StatementCategory.DISCOUNT_PROVIDER
                if by_provider
                else StatementCategory.DISCOUNT_PLATFORM
            )
            customer.add(LineKey(StatementCategory.LIST, src, metric, adj), debit)
            customer.add(LineKey(category, src, metric, adj), _neg(debit))
            provider.add(
                LineKey(StatementCategory.LIST, src, metric, adj, memo=True), debit
            )
            if by_provider:
                provider.add(LineKey(category, src, metric, adj), _neg(debit))
            else:
                provider.add(LineKey(category, src, metric, adj, memo=True), debit)
                books.platform.add(
                    LineKey(StatementCategory.PROMO_EXPENSE, src, metric, adj),
                    _neg(debit),
                )
        case LineRole.BID_CAP:
            # What a capped bid let the customer off: part of the list, taken
            # off the customer's invoice and funded from the provider's payable
            # up to what the sale leaves it owed, any rest by the platform on
            # promo_expense (the rater writes the two apart).
            by_provider = row.account is LedgerAccount.PROVIDER_PAYABLE
            customer.add(LineKey(StatementCategory.LIST, src, metric, adj), debit)
            customer.add(
                LineKey(StatementCategory.BID_CAP, src, metric, adj), _neg(debit)
            )
            provider.add(
                LineKey(StatementCategory.LIST, src, metric, adj, memo=True), debit
            )
            if by_provider:
                provider.add(
                    LineKey(StatementCategory.BID_CAP, src, metric, adj), _neg(debit)
                )
            else:
                provider.add(
                    LineKey(StatementCategory.BID_CAP, src, metric, adj, memo=True),
                    debit,
                )
                books.platform.add(
                    LineKey(StatementCategory.PROMO_EXPENSE, src, metric, adj),
                    _neg(debit),
                )
        case LineRole.PAYABLE:
            provider.add(
                LineKey(StatementCategory.PAYABLE, src, metric, adj), _neg(debit)
            )
        case LineRole.REVENUE:
            provider.add(
                LineKey(StatementCategory.TAKE, src, metric, adj, memo=True),
                _neg(debit),
            )
            books.platform.add(
                LineKey(StatementCategory.TAKE, src, metric, adj), _neg(debit)
            )


_RESERVE_CATEGORY: frozendict[SettlementKind, StatementCategory] = frozendict(
    {
        SettlementKind.RESERVE_HOLD: StatementCategory.RESERVE_HELD,
        SettlementKind.RESERVE_RELEASE: StatementCategory.RESERVE_RELEASED,
        SettlementKind.RESERVE_APPLIED: StatementCategory.RESERVE_APPLIED,
        SettlementKind.ISSUE_CREDIT: StatementCategory.ISSUE_CREDIT,
    }
)


def _settled(books: Books, row: _Row) -> None:
    """One settlement row onto the views: the party it names, on its
    account."""
    if row.kind is None:
        return
    src = StatementSource.SETTLEMENT
    on_normal = _on_normal_side(row.account, row.side, row.amount)
    match row.account:
        case LedgerAccount.CUSTOMER_RECEIVABLE if row.party_org_id is not None:
            books.customer(row.party_org_id).add(
                LineKey(StatementCategory.ISSUE_CREDIT, src, "", row.adjustment),
                on_normal,
            )
        case LedgerAccount.PROVIDER_PAYABLE if row.party_org_id is not None:
            books.provider(row.party_org_id).add(
                LineKey(_RESERVE_CATEGORY[row.kind], src, "", row.adjustment),
                on_normal,
            )
        case LedgerAccount.DISPUTE_RESERVE if row.party_org_id is not None:
            books.provider(row.party_org_id).add(
                LineKey(StatementCategory.RESERVE_BALANCE, src, "", False, memo=True),
                on_normal,
            )
        case LedgerAccount.PLATFORM_REVENUE:
            books.platform.add(
                LineKey(StatementCategory.ISSUE_CREDIT, src, "", row.adjustment),
                on_normal,
            )
        case _:
            books.platform.add(
                LineKey(StatementCategory.PROMO_EXPENSE, src, "", row.adjustment),
                _neg(on_normal),
            )


async def compute_books(currency: str, period: date, db: Database) -> Books:
    """``currency``'s ``period`` stated from its lines: every party's
    statement, and every account summed straight (module docstring)."""
    books = Books(currency, period)
    rows = [
        *await _rated_rows(LedgerEntry, StatementSource.USAGE, currency, period, db),
        *await _rated_rows(
            ReservationEntry, StatementSource.RESERVATION, currency, period, db
        ),
        *await _settlement_rows(currency, period, db),
    ]
    sums: dict[LedgerAccount, list[Decimal]] = {}
    for row in rows:
        books.lines += row.count
        sums.setdefault(row.account, []).append(
            _on_normal_side(row.account, row.side, row.amount)
        )
        if row.source is StatementSource.SETTLEMENT:
            _settled(books, row)
        else:
            _rated(books, row)
    books.accounts = {account: total(values) for account, values in sums.items()}
    for provider in (False, True):
        parties = books.providers if provider else books.customers
        requests = await _counts(
            LedgerEntry, "request_id", currency, period, db, provider
        )
        reservations = await _counts(
            ReservationEntry, "reservation_id", currency, period, db, provider
        )
        for org_id, book in parties.items():
            book.requests = requests.get(org_id, 0)
            book.reservations = reservations.get(org_id, 0)
    return books


async def _counts(
    model: type[LedgerEntry] | type[ReservationEntry],
    column: str,
    currency: str,
    period: date,
    db: Database,
    provider: bool,
) -> dict[int, int]:
    """How many distinct requests (or reservations) each customer (or
    provider) has lines of in the period."""
    party = "provider_org_id" if provider else "customer_org_id"
    rows = (
        await model.objects.using(db)
        .filter(period_start=period, currency=currency)
        .values(party)
        .annotate(n=Count(column, distinct=True))
        .all()
    )
    return {int(row[party]): int(row["n"]) for row in rows}


# ── The reserve ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ReserveMove:
    """One reserve posting a close writes: a provider's hold under one
    contract, or the part of a held period's reserve applied or released."""

    kind: SettlementKind
    provider_org_id: int
    contract_id: int
    reserve_period: date
    amount: Decimal


async def _payable_by_contract(
    currency: str, period: date, db: Database
) -> dict[tuple[int, int], Decimal]:
    """What each provider is owed in the period under each contract: its
    payable lines (the payable and the discounts it funds) net, from the
    rated journals."""
    owed: dict[tuple[int, int], list[Decimal]] = {}
    for model in (LedgerEntry, ReservationEntry):
        rows = (
            await model.objects.using(db)
            .filter(
                period_start=period,
                currency=currency,
                account=LedgerAccount.PROVIDER_PAYABLE,
            )
            .values("party_org_id", "contract_id", "side")
            .annotate(amount_sum=Sum("amount"))
            .all()
        )
        for row in rows:
            amount = _amount(row["amount_sum"])
            owed.setdefault(
                (int(row["party_org_id"]), int(row["contract_id"])), []
            ).append(amount if row["side"] == LedgerSide.CREDIT.value else _neg(amount))
    return {key: total(values) for key, values in owed.items()}


async def _holds(currency: str, period: date, db: Database) -> list[ReserveMove]:
    """The reserve each provider holds for the period: per contract with a
    ``reserve_bps``, that share of what it is owed under it, rounded once
    (half-even) at ledger scale; nothing where it is owed nothing."""
    owed = await _payable_by_contract(currency, period, db)
    ids = sorted({contract_id for _party, contract_id in owed})
    bps = {
        c.id: c.reserve_bps
        for c in (
            await Contract.objects.using(db).filter(id__in=ids).all() if ids else []
        )
    }
    context = pricing_context()
    moves: list[ReserveMove] = []
    for (party, contract_id), amount in sorted(owed.items()):
        share = bps.get(contract_id, 0)
        if share <= 0 or amount <= 0:
            continue
        held = quantize_for_ledger(
            context.multiply(amount, context.divide(Decimal(share), _BPS))
        )
        if held > 0:
            moves.append(
                ReserveMove(
                    SettlementKind.RESERVE_HOLD, party, contract_id, period, held
                )
            )
    return moves


async def _held_balances(
    currency: str, before: date, db: Database
) -> dict[tuple[int, date], dict[int, Decimal]]:
    """Every provider's reserve still held for a period before ``before``, by
    (provider, reserve period), per contract — the reserve account's credits
    less its debits."""
    rows = (
        await SettlementEntry.objects.using(db)
        .filter(
            currency=currency,
            account=LedgerAccount.DISPUTE_RESERVE,
            reserve_period__lt=before,
        )
        .values("party_org_id", "reserve_period", "contract_id", "side")
        .annotate(amount_sum=Sum("amount"))
        .all()
    )
    grouped: dict[tuple[int, date], dict[int, list[Decimal]]] = {}
    for row in rows:
        amount = _amount(row["amount_sum"])
        grouped.setdefault(
            (int(row["party_org_id"]), row["reserve_period"]), {}
        ).setdefault(int(row["contract_id"]), []).append(
            amount if row["side"] == LedgerSide.CREDIT.value else _neg(amount)
        )
    return {
        key: {c: total(v) for c, v in by_contract.items() if total(v) > 0}
        for key, by_contract in grouped.items()
        if any(total(v) > 0 for v in by_contract.values())
    }


async def _corrections(
    currency: str, provider_org_id: int, reserve_period: date, upto: date, db: Database
) -> Decimal:
    """How much the provider's payable moved, after ``reserve_period`` up to
    and including ``upto``, on what ``reserve_period`` stated: the payable
    lines of its requests re-rated since (adjustments of requests first
    stated in that period) and the credits it funded on issues about that
    period. Negative when the provider owes back."""
    later = (
        await LedgerEntry.objects.using(db)
        .filter(
            currency=currency,
            provider_org_id=provider_org_id,
            adjustment=True,
            period_start__gt=reserve_period,
            period_start__lte=upto,
        )
        .values_list("request_id", flat=True)
        .distinct()
        .all()
    )
    moved: list[Decimal] = []
    if later:
        firsts = (
            await LedgerEntry.objects.using(db)
            .filter(request_id__in=list(later))
            .values("request_id")
            .annotate(first=Min("period_start"))
            .all()
        )
        of_period = [
            row["request_id"] for row in firsts if row["first"] == reserve_period
        ]
        if of_period:
            rows = (
                await LedgerEntry.objects.using(db)
                .filter(
                    request_id__in=of_period,
                    account=LedgerAccount.PROVIDER_PAYABLE,
                    period_start__gt=reserve_period,
                    period_start__lte=upto,
                )
                .values("side")
                .annotate(amount_sum=Sum("amount"))
                .all()
            )
            for row in rows:
                amount = _amount(row["amount_sum"])
                moved.append(
                    amount if row["side"] == LedgerSide.CREDIT.value else _neg(amount)
                )
    # The credits funded in the window on issues about what reserve_period
    # stated — the period frozen on the issue, or (for one opened before its
    # request was rated) the period its request was first stated in since.
    credited = list(
        await SettlementEntry.objects.using(db)
        .filter(
            issue_id__isnull=False,
            account=LedgerAccount.PROVIDER_PAYABLE,
            party_org_id=provider_org_id,
            currency=currency,
            period_start__gt=reserve_period,
            period_start__lte=upto,
        )
        .values_list("issue_id", flat=True)
        .distinct()
        .all()
    )
    issue_ids = [
        issue.id
        for issue in (
            await UsageIssue.objects.using(db).filter(id__in=credited).all()
            if credited
            else []
        )
        if await stated_period(issue, db) == reserve_period
    ]
    if issue_ids:
        rows = (
            await SettlementEntry.objects.using(db)
            .filter(
                issue_id__in=issue_ids,
                account=LedgerAccount.PROVIDER_PAYABLE,
                party_org_id=provider_org_id,
                period_start__gt=reserve_period,
                period_start__lte=upto,
            )
            .values("side")
            .annotate(amount_sum=Sum("amount"))
            .all()
        )
        for row in rows:
            amount = _amount(row["amount_sum"])
            moved.append(
                amount if row["side"] == LedgerSide.CREDIT.value else _neg(amount)
            )
    return total(moved)


async def _releases(currency: str, period: date, db: Database) -> list[ReserveMove]:
    """The reserves this close releases: every earlier period's reserve still
    held whose dispute window has ended (the period after it is closed, or is
    the one closing now — periods close in order) and about which no issue
    is undecided. The part covering the provider's corrections since is
    ``applied``, the rest ``release``, allocated to contracts in id order."""
    moves: list[ReserveMove] = []
    context = pricing_context()
    for (party, held_period), by_contract in sorted(
        (await _held_balances(currency, period, db)).items()
    ):
        window_ends = following(held_period)
        if window_ends > period or (
            window_ends < period and not await is_closed(currency, window_ends, db)
        ):
            continue
        if await unsettled_on(party, currency, held_period, db):
            continue
        corrected = await _corrections(currency, party, held_period, period, db)
        to_apply = _neg(corrected) if corrected < 0 else _ZERO
        for contract_id in sorted(by_contract):
            held = by_contract[contract_id]
            applied = min(held, to_apply)
            to_apply = context.subtract(to_apply, applied)
            released = context.subtract(held, applied)
            if applied > 0:
                moves.append(
                    ReserveMove(
                        SettlementKind.RESERVE_APPLIED,
                        party,
                        contract_id,
                        held_period,
                        applied,
                    )
                )
            if released > 0:
                moves.append(
                    ReserveMove(
                        SettlementKind.RESERVE_RELEASE,
                        party,
                        contract_id,
                        held_period,
                        released,
                    )
                )
    return moves


def _reserve_entries(
    moves: Sequence[ReserveMove], currency: str, period: date, posting: str
) -> list[SettlementEntry]:
    """Each move as its two lines: a hold debits the payable and credits the
    reserve; an application or a release the other way round."""
    entries: list[SettlementEntry] = []
    for move in moves:
        holding = move.kind is SettlementKind.RESERVE_HOLD
        for account, side in (
            (
                LedgerAccount.PROVIDER_PAYABLE,
                LedgerSide.DEBIT if holding else LedgerSide.CREDIT,
            ),
            (
                LedgerAccount.DISPUTE_RESERVE,
                LedgerSide.CREDIT if holding else LedgerSide.DEBIT,
            ),
        ):
            entries.append(
                SettlementEntry(
                    posting=posting,
                    kind=move.kind,
                    currency=currency,
                    account=account,
                    side=side,
                    amount=move.amount,
                    party_org_id=move.provider_org_id,
                    customer_org_id=None,
                    provider_org_id=move.provider_org_id,
                    period_start=period,
                    adjustment=move.reserve_period < period,
                    contract_id=move.contract_id,
                    reserve_period=move.reserve_period,
                )
            )
    return entries


# ── The close ────────────────────────────────────────────────────────────────


def close_posting(currency: str, period: date) -> str:
    """The posting a close's reserve moves are written under."""
    return f"close:{currency}:{period_label(period)}"


@dataclass(frozen=True, slots=True)
class ClosedPeriod:
    """A close as it committed: the period row, its statements and the
    reserve moves it posted."""

    period: SettlementPeriod
    statements: tuple[Statement, ...]
    moves: tuple[ReserveMove, ...]


async def _earliest_open(currency: str, before: date, db: Database) -> date | None:
    """The earliest period before ``before`` that holds a line of
    ``currency``, if any."""
    found: list[date] = []
    for model in (LedgerEntry, ReservationEntry, SettlementEntry):
        first = (
            await model.objects.using(db)
            .filter(currency=currency, period_start__lt=before)
            .order_by("period_start")
            .values_list("period_start", flat=True)
            .first()
        )
        if isinstance(first, date):
            found.append(first)
    return min(found) if found else None


def new_statement_uid() -> str:
    return STATEMENT_UID_PREFIX + token_hex(12)


async def close_period(
    currency: str, period: date, *, by: int | None, db: Database
) -> ClosedPeriod:
    """Close ``currency``'s ``period`` (module docstring), in one
    transaction holding the book's lock exclusively: every writer that read
    the period open has committed, and every writer after reads it closed.

    Refused as :class:`CloseRefused` (409): a period that has not ended, one
    already closed, or one with an earlier period of the book still open
    (periods close in order; the first close is of the earliest period that
    has a line). :class:`Unreconciled` (409, its findings named) when the
    statements would not reconcile — nothing commits, and it is counted
    (``period_closes_total{result="unreconciled"}``) and logged at error.

    **The rule for a period that does not reconcile.** Periods close in
    order, so every later period of the book waits for it: a statement is
    never issued over books that do not add up, and a period is never
    skipped (its lines would be stated nowhere). It is not stuck for good:
    the findings name what is wrong, a correcting posting in the open
    period — or the lines written around the verbs repaired — lets the
    close commit, and the doctor's ``settlement_close_due`` names the
    first period that cannot close and why, with every period queued
    behind it.

    **The lock and the announcements.** The book's lock is held
    exclusively for the posting — the checks, the reserve moves, the
    books, the statements and their lines — and released at COMMIT; the
    statements are announced to their parties after it
    (:func:`announce_statements`, idempotent per statement and endpoint),
    so no rater waits on the webhook outbox. The previous close's
    announcements are made again first, so a close that committed and then
    failed to announce is announced by the next one.

    **The bound.** Every statement of the close's transaction — the wait
    for the book's key included — runs under
    ``MARKETPLACE_CLOSE_STATEMENT_TIMEOUT`` seconds
    (:func:`~services.marketplace.periods.close_statement_timeout`, a
    transaction-local ``statement_timeout``). Past it the statement is
    cancelled: :class:`~hyperdjango.db.pgzig_connection.QueryCanceled`
    (503), nothing commits, the writers waiting on the key are released,
    and it is counted (``result="timed_out"``) and logged at error."""
    label = period_label(period)
    previous = await last_closed(currency, db)
    if previous is not None:
        await announce_statements(previous, db)
    bound = close_statement_timeout()
    try:
        async with db.transaction(statement_timeout_seconds=bound):
            await locked_key(db, PERIOD_LOCK, currency)
            if period_end(period) > utc_now():
                raise CloseRefused(
                    f"the {label} {currency} period has not ended: it ends "
                    f"{period_end(period).isoformat()}"
                )
            if await is_closed(currency, period, db):
                raise CloseRefused(f"the {label} {currency} period is already closed")
            last = await last_closed(currency, db)
            if last is None:
                earliest = await _earliest_open(currency, period, db)
                if earliest is not None:
                    raise CloseRefused(
                        f"periods close in order: {period_label(earliest)} "
                        f"{currency} has lines and is not closed"
                    )
            elif last.period_end != period:
                raise CloseRefused(
                    f"periods close in order: the next {currency} period to close "
                    f"is {period_label(last.period_end)}"
                )
            closed = await _close_held(currency, period, by, db)
    except CloseRefused:
        PERIOD_CLOSES.inc_tuple((CloseResult.REFUSED.value,))
        raise
    except Unreconciled as exc:
        PERIOD_CLOSES.inc_tuple((CloseResult.UNRECONCILED.value,))
        logger.error(
            "marketplace: the {period} {currency} period cannot close — it does "
            "not reconcile, and every later period waits for it: {findings}",
            period=label,
            currency=currency,
            findings="; ".join(exc.findings) or str(exc),
        )
        raise
    except QueryCanceled:
        PERIOD_CLOSES.inc_tuple((CloseResult.TIMED_OUT.value,))
        logger.error(
            "marketplace: the {period} {currency} period close was cancelled — a "
            "statement ran past {bound}s ({setting}); nothing committed",
            period=label,
            currency=currency,
            bound=bound,
            setting=CLOSE_STATEMENT_TIMEOUT,
        )
        raise
    await announce_statements(closed.period, db)
    return closed


async def announce_statements(period: SettlementPeriod, db: Database) -> int:
    """Announce every statement of a closed period to its party
    (``statement.issued``, event id ``{statement uid}.issued``) — the
    outbox's idempotency key, so a statement already announced to an
    endpoint gets nothing new and this may run any number of times. The
    number of new deliveries."""
    statements = (
        await Statement.objects.using(db)
        .filter(period_id=period.id, party_org_id__isnull=False)
        .order_by("id")
        .all()
    )
    delivered = 0
    for statement in statements:
        if statement.party_org_id is None:
            continue
        emitted = await emit(
            org_owner(statement.party_org_id),
            STATEMENT_ISSUED,
            {
                "statement_id": statement.uid,
                "view": statement.view.value,
                "period": period_label(statement.period_start),
                "currency": statement.currency,
                "total": str(quantity(statement.total)),
            },
            event_id=f"{statement.uid}.issued",
            db=db,
        )
        delivered += len(emitted.deliveries)
    return delivered


async def _close_held(
    currency: str, period: date, by: int | None, db: Database
) -> ClosedPeriod:
    posting = close_posting(currency, period)
    moves = [
        *await _releases(currency, period, db),
        *await _holds(currency, period, db),
    ]
    entries = _reserve_entries(moves, currency, period, posting)
    if entries:
        await authority_objects(SettlementEntry, _THIS).using(db).bulk_create(entries)
    for move in moves:
        RESERVE_POSTINGS.inc_tuple((move.kind.value,))
    books = await compute_books(currency, period, db)
    findings = books.findings()
    if findings:
        raise Unreconciled(
            f"the {period_label(period)} {currency} period does not reconcile: "
            + "; ".join(findings),
            findings,
        )
    row = SettlementPeriod(
        currency=currency,
        period_start=period,
        period_end=following(period),
        closed_at=utc_now(),
        closed_by=by,
        receivable=books.account(LedgerAccount.CUSTOMER_RECEIVABLE),
        payable=books.account(LedgerAccount.PROVIDER_PAYABLE),
        reserve=books.account(LedgerAccount.DISPUTE_RESERVE),
        revenue=books.account(LedgerAccount.PLATFORM_REVENUE),
        promo=books.account(LedgerAccount.PROMO_EXPENSE),
        lines=books.lines,
    )
    await authority_objects(SettlementPeriod, _THIS).using(db).bulk_create([row])
    stored = (
        await SettlementPeriod.objects.using(db)
        .filter(currency=currency, period_start=period)
        .first()
    )
    if stored is None:
        raise Unreconciled(f"the {period_label(period)} close could not be read back")
    statements = await _issue(stored, books, db)
    PERIOD_CLOSES.inc_tuple((CloseResult.CLOSED.value,))
    logger.info(
        "marketplace: closed the {period} {currency} period — {count} statement(s), "
        "{lines} line(s), {moves} reserve posting(s)",
        period=period_label(period),
        currency=currency,
        count=len(statements),
        lines=books.lines,
        moves=len(moves),
    )
    return ClosedPeriod(stored, tuple(statements), tuple(moves))


async def _issue(
    period: SettlementPeriod, books: Books, db: Database
) -> list[Statement]:
    """Write every party's statement and its lines (announced after the
    close commits, :func:`announce_statements`)."""
    headers = [
        Statement(
            uid=new_statement_uid(),
            period_id=period.id,
            currency=period.currency,
            period_start=period.period_start,
            view=book.view,
            party_org_id=book.party_org_id,
            total=book.total,
            requests=book.requests,
            reservations=book.reservations,
        )
        for book in books.all()
    ]
    await authority_objects(Statement, _THIS).using(db).bulk_create(headers)
    stored = (
        await Statement.objects.using(db)
        .filter(period_id=period.id)
        .order_by("id")
        .all()
    )
    by_party = {(s.view, s.party_org_id): s for s in stored}
    lines: list[StatementLine] = []
    for book in books.all():
        header = by_party[(book.view, book.party_org_id)]
        lines.extend(
            StatementLine(
                statement_id=header.id,
                category=key.category,
                source=key.source,
                metric_code=key.metric_code,
                adjustment=key.adjustment,
                memo=key.memo,
                quantity=quantize_for_ledger(units),
                amount=quantize_for_ledger(amount),
            )
            for key, amount, units in book.stated()
        )
    if lines:
        await authority_objects(StatementLine, _THIS).using(db).bulk_create(lines)
    for statement in stored:
        STATEMENTS.inc_tuple((statement.view.value,))
    return stored


# ── Reading, and reconciling what was issued ────────────────────────────────


@dataclass(frozen=True, slots=True)
class IssuedStatement:
    """A statement as issued: its header and lines."""

    statement: Statement
    lines: tuple[StatementLine, ...]

    def to_json(self) -> dict[str, JSONValue]:
        s = self.statement
        return {
            "id": s.uid,
            "view": s.view.value,
            "period": period_label(s.period_start),
            "currency": s.currency,
            "total": str(quantity(s.total)),
            "requests": s.requests,
            "reservations": s.reservations,
            "lines": [
                {
                    "id": line.id,
                    "category": line.category.value,
                    "source": line.source.value,
                    "metric": line.metric_code,
                    "adjustment": line.adjustment,
                    "memo": line.memo,
                    "quantity": str(quantity(line.quantity)),
                    # The metric's canonical unit the quantity is in.
                    "unit": quantity_unit(line.metric_code),
                    "amount": str(quantity(line.amount)),
                }
                for line in self.lines
            ],
        }


def statement_summary(s: Statement) -> dict[str, JSONValue]:
    """A statement's header, for a list."""
    return {
        "id": s.uid,
        "view": s.view.value,
        "period": period_label(s.period_start),
        "currency": s.currency,
        "total": str(quantity(s.total)),
        "requests": s.requests,
        "reservations": s.reservations,
    }


async def issued(statement: Statement, db: Database) -> IssuedStatement:
    lines = (
        await StatementLine.objects.using(db)
        .filter(statement_id=statement.id)
        .order_by("id")
        .all()
    )
    return IssuedStatement(statement, tuple(lines))


async def org_statements(org_id: int, db: Database) -> list[Statement]:
    """The statements issued to ``org_id``, newest period first — its
    invoices and, for a provider, its settlements; nobody else's."""
    return (
        await Statement.objects.using(db)
        .filter(party_org_id=org_id)
        .order_by("-period_start", "id")
        .limit(STATEMENTS_PAGE)
        .all()
    )


STATEMENTS_PAGE = 120
"""The most statements one list answers (ten years of months)."""


async def org_statement(org_id: int | None, uid: str, db: Database) -> IssuedStatement:
    """One statement issued to ``org_id`` (``None``: the operator, any
    statement); any other is the 404 of one that does not exist."""
    found = await Statement.objects.using(db).filter(uid=uid[:40]).first()
    if found is None or (org_id is not None and found.party_org_id != org_id):
        raise MarketNotFound(f"statement {uid[:40]} does not exist")
    return await issued(found, db)


async def reconcile(period: SettlementPeriod, db: Database) -> list[str]:
    """Everything about a closed period that no longer matches what its
    close issued: its lines recomputed (:func:`compute_books`) against its
    statements, line for line, and the parties summing to zero. Empty when
    the period is as it was closed — a line posted into it after the close
    (only a writer around the period lock can) or an edited statement (only a
    session with the append-only trigger off can) is a finding."""
    books = await compute_books(period.currency, period.period_start, db)
    found = books.findings()
    stored = {
        (s.view, s.party_org_id): s
        for s in await Statement.objects.using(db).filter(period_id=period.id).all()
    }
    # Every issued line of the period in one read, by statement.
    lines_of: dict[int, list[StatementLine]] = {}
    if stored:
        for line in (
            await StatementLine.objects.using(db)
            .filter(statement_id__in=sorted(s.id for s in stored.values()))
            .all()
        ):
            lines_of.setdefault(line.statement_id, []).append(line)
    label = f"{period_label(period.period_start)} {period.currency}"
    for book in books.all():
        statement = stored.pop((book.view, book.party_org_id), None)
        who = f"{book.view.value} {book.party_org_id or 'platform'}"
        if statement is None:
            found.append(f"{label}: no {who} statement was issued")
            continue
        if statement.total != book.total:
            found.append(
                f"{label}: {who} states {statement.total}, its lines total {book.total}"
            )
        issued_lines = sorted(
            (
                line.category.value,
                line.source.value,
                line.metric_code,
                line.adjustment,
                line.memo,
                line.quantity,
                line.amount,
            )
            for line in lines_of.get(statement.id, [])
        )
        computed = sorted(
            (
                key.category.value,
                key.source.value,
                key.metric_code,
                key.adjustment,
                key.memo,
                quantize_for_ledger(units),
                quantize_for_ledger(amount),
            )
            for key, amount, units in book.stated()
        )
        if issued_lines != computed:
            found.append(f"{label}: {who}'s lines differ from its period's lines")
    for view, party in stored:
        found.append(
            f"{label}: a {view.value} statement for {party or 'platform'} has no lines "
            "in the period"
        )
    if period.lines != books.lines:
        found.append(
            f"{label}: closed over {period.lines} line(s), the period now holds "
            f"{books.lines}"
        )
    return found


async def periods_due(now: datetime, grace: timedelta, db: Database) -> list[str]:
    """The periods (``YYYY-MM CUR``) that hold lines, ended more than
    ``grace`` before ``now``, and are not closed — oldest first."""
    due: list[str] = []
    currencies: set[str] = set()
    for model in (LedgerEntry, ReservationEntry, SettlementEntry):
        currencies.update(
            await model.objects.using(db)
            .values_list("currency", flat=True)
            .distinct()
            .all()
        )
    for currency in sorted(currencies):
        last = await last_closed(currency, db)
        periods: set[date] = set()
        for model in (LedgerEntry, ReservationEntry, SettlementEntry):
            open_lines = model.objects.using(db).filter(currency=currency)
            if last is not None:
                open_lines = open_lines.filter(period_start__gte=last.period_end)
            periods.update(
                await open_lines.values_list("period_start", flat=True).distinct().all()
            )
        due.extend(
            f"{period_label(p)} {currency}"
            for p in sorted(periods)
            if period_end(p) + grace <= now
        )
    return due


@dataclass(frozen=True, slots=True)
class NextClose:
    """The one period of a book that can close next (periods close in order),
    and what would stop it: its books' findings, empty when it would
    reconcile."""

    currency: str
    period: date
    findings: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{period_label(self.period)} {self.currency}"


async def next_closes(now: datetime, db: Database) -> list[NextClose]:
    """For every book with lines, the next period to close — the one after
    the last closed, or the earliest with a line when none is — when it has
    ended by ``now``, with the findings its books would raise at the close
    (:meth:`Books.findings`). What the doctor names: an empty month in
    between is still the next to close, and a period that does not
    reconcile is the one every later close waits for."""
    currencies: set[str] = set()
    for model in (LedgerEntry, ReservationEntry, SettlementEntry):
        currencies.update(
            await model.objects.using(db)
            .values_list("currency", flat=True)
            .distinct()
            .all()
        )
    found: list[NextClose] = []
    for currency in sorted(currencies):
        last = await last_closed(currency, db)
        period = (
            last.period_end
            if last is not None
            else await _earliest_open(currency, following(period_of(now)), db)
        )
        if period is None or period_end(period) > now:
            continue
        books = await compute_books(currency, period, db)
        found.append(NextClose(currency, period, tuple(books.findings())))
    return found


async def closed_periods(db: Database, limit: int = 240) -> list[SettlementPeriod]:
    """The closed periods, newest first."""
    return (
        await SettlementPeriod.objects.using(db)
        .order_by("-period_start", "currency")
        .limit(limit)
        .all()
    )


def period_json(period: SettlementPeriod) -> dict[str, JSONValue]:
    return {
        "period": period_label(period.period_start),
        "currency": period.currency,
        "closed_at": period.closed_at.isoformat(),
        "closed_by": period.closed_by,
        "lines": period.lines,
        "accounts": {
            "customer_receivable": str(quantity(period.receivable)),
            "provider_payable": str(quantity(period.payable)),
            "dispute_reserve": str(quantity(period.reserve)),
            "platform_revenue": str(quantity(period.revenue)),
            "promo_expense": str(quantity(period.promo)),
        },
    }
