"""Period close — the one thing that turns recorded usage into stored charges.

Three authorities meet here and nowhere else. :mod:`hyperdjango.metering` owns
what was used, :mod:`hyperdjango.pricing` owns what it costs, and
:class:`~hyperdjango.pricing.ChargeRecord` is the ledger it is written to.
Without this module the ledger has no writer: ``rate()`` produces
:class:`~hyperdjango.pricing.Charge` values that nothing persists, and a table
that looks like an audit trail and never receives a row is worse than no table.

Why a module of its own rather than a method on the organizations service:
pricing's dependency direction is one-way — pricing may read metering, and
nothing that owns accounts or entitlements may import pricing, which
``tests/test_no_org_authority_drift.py`` enforces for the organizations package
specifically. A close therefore cannot live in that package's plan module or on
its write authority. It does not need to: an account id is built by core
metering (``org_account(org.id)``), so this module binds metering to pricing and
knows nothing about organizations. An organization-shaped close is
``close_period(engine, org_account(org.id), card, ...)``.

What is billed is what the rate card prices. The card's entries are the list of
``(meter, dimension)`` pairs to rate, so a meter nobody priced is free rather
than an error, and adding a meter never breaks a close for an account whose
card predates it. A dimension with no usage in the window produces no line at
all: a zero-amount row says nothing, and leaving it out keeps "is there a
charge for this" an answerable question.

A close reads a window only when the window is final:

- **Settled.** The window must end at least one metering flush interval plus
  ``METERING_SETTLE_GRACE_SECONDS`` in the past, and this process's meter buffer is
  flushed before the read (:meth:`MeterEngine.flush_before_read`). A close of
  a window that may still have usage in flight is refused rather than billed
  short — a short bill was permanent, because a re-close found the idempotency
  key and wrote nothing.
- **Whole buckets.** The bounds must be bucket boundaries of the ``period`` the
  usage is summed from; an unaligned window silently dropped a partial month
  and included a whole later one.
- **One instant, one window.** Bounds are normalized to UTC before anything
  else, so the same instant written in two offsets is the same window and the
  same key. A window that overlaps an already-billed, different window for the
  same account and priced dimension is refused: both would bill the overlap.
  The table holds it too: an exclusion constraint on ``PERIOD`` lines refuses
  two overlapping windows of one account and dimension from any writer.
- **Once across the tree.** A rollup close bills an account's whole subtree
  and marks its lines ``covers_subtree``. A member's close of a window its
  organization's rollup already billed is refused, and so is a rollup of a
  window one of its members was billed for on its own — either would bill the
  member's usage twice. Closing one account's window once with and once
  without ``rollup`` is refused for the same reason.

Closing twice writes nothing twice. Every line carries an idempotency key
derived from the account, the meter, the dimension and the UTC bounds, and the
insert is ``ON CONFLICT DO NOTHING RETURNING`` against the ledger's unique
index, under a per-(account tree, meter, dimension) transaction lock that also
serializes the overlap check — so concurrent closes of one window leave one
set of lines, and the loser reports them as already present rather than
raising. Usage that arrived for a window after it was closed is billed on the
next close of that window as an ADJUSTMENT line: the difference between what
the usage now rates to and what the window's lines already say, keyed by the
new total, so it too is written once. A metering correction
(:meth:`~hyperdjango.metering.MeterEngine.correct`) reaches a closed window the
same way: the re-close finds the corrected total and writes the difference —
negative for a lowering, bringing a window corrected to nothing to zero — and
never edits a posted line. A close summing buckets finer than a window
correction's grain cannot see it, and is refused rather than billed short.

Recurring prices close the same way (:func:`close_recurring`). A plan's price is
an :class:`~hyperdjango.accrual.Instrument` in a price list (an
:class:`~hyperdjango.accrual.Schedule` whose instrument names are plan names),
and what an account held and when arrives as
:class:`~hyperdjango.intervals.Holding` values, read by the close itself under
the account's lock from a :data:`~hyperdjango.intervals.HoldingsSource` — for
an organization, its ``ACTIVE`` subscription periods (the organizations
layer's ``billable_holdings_source``).
Each plan's share of each of its billing windows is its price accrued over
exactly the part it held, so proration is not a special path: a window held
throughout bills the plan price on the nose, a mid-window change bills each
plan its share, and a change after the window was billed is an ``ADJUSTMENT``
line, never an edit of the posted one.

Usage:
    from hyperdjango.billing import close_period
    from hyperdjango.metering import org_account
    from hyperdjango.pricing import ensure_pricing_tables

    await ensure_pricing_tables()
    close = await close_period(
        engine,
        org_account(org.id),
        card,
        period_start=start,
        period_end=end,
    )
    print(close.total(), close.written, close.skipped)
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise

from hyperdjango.accrual import Instrument, Schedule, Window, fraction_to_decimal
from hyperdjango.conf import METERING_BUCKETS
from hyperdjango.database import Database, get_db
from hyperdjango.immortal import immortal
from hyperdjango.intervals import Holding, HoldingsSource
from hyperdjango.keybuilder import injective_join
from hyperdjango.ledger import insert_new_rows
from hyperdjango.locks import advisory_key_sql
from hyperdjango.logging import logger
from hyperdjango.metering import (
    AccountLineage,
    MeterEngine,
    WindowNotSettledError,
    is_bucket_aligned,
    utc_instant,
)
from hyperdjango.pricing import (
    Charge,
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    pricing_context,
    quantize_for_ledger,
    rate,
    total,
)
from hyperdjango.telemetry import metrics as _tel_metrics

#: A close's transaction-scoped lock on a key text, in the session's schema
#: (see hyperdjango.locks: one account tree's closes serialise, another
#: schema's do not).
_KEY_LOCK_SQL = f"SELECT pg_advisory_xact_lock({advisory_key_sql('$1')})"

__all__ = [
    "RECURRING_METER",
    "BillingWindowError",
    "PeriodClose",
    "ReservedMeterError",
    "adjustment_idempotency_key",
    "bind_price_list",
    "bound_price_list",
    "charge_idempotency_key",
    "close_period",
    "close_recurring",
    "recurring_charge",
    "recurring_close_lock_key",
    "recurring_extent",
    "recurring_windows",
    "usage_close_lock_key",
]

# ── Telemetry ─────────────────────────────────────────────────────────────
# Both label sets are closed enums spelled here, so neither can be grown by an
# account, a plan or a request. Which account failed is in the log line; the
# counters say how many closes, of which kind, ended how.

_closes_total = _tel_metrics.CounterVec(
    "hyperdjango_billing_closes_total",
    "Period closes by kind (usage | recurring) and outcome: 'wrote' (at least "
    "one ledger row written), 'unchanged' (every line already in place), "
    "'refused' (a BillingWindowError, ReservedMeterError or an unsettled "
    "window — the close was asked for something it will not bill) or 'error' "
    "(anything else raised; the transaction rolled back). A rise in refused or "
    "error is accounts going unbilled",
    label_names=("kind", "result"),
)

_lines_total = _tel_metrics.CounterVec(
    "hyperdjango_billing_lines_total",
    "Charge-ledger rows written by period closes, by close kind (usage | "
    "recurring) and line kind (period | adjustment). Adjustments spiking is "
    "late usage or re-rated plan windows arriving in bulk",
    label_names=("kind", "line"),
)

_USAGE = "usage"
_RECURRING = "recurring"
_CLOSE_LABELS: frozendict[tuple[str, str], tuple[str, str]] = immortal(
    frozendict(
        {
            (kind, result): immortal((kind, result))
            for kind in (_USAGE, _RECURRING)
            for result in ("wrote", "unchanged", "refused", "error")
        }
    )
)
_LINE_LABELS: frozendict[tuple[str, ChargeKind], tuple[str, str]] = immortal(
    frozendict(
        {
            (kind, line): immortal((kind, line.value))
            for kind in (_USAGE, _RECURRING)
            for line in ChargeKind
        }
    )
)


def _count_close(kind: str, result: str) -> None:
    _closes_total.inc_tuple(_CLOSE_LABELS[(kind, result)])


def _count_written(kind: str, close: PeriodClose) -> None:
    """Count a committed close: its outcome, then each row it wrote."""
    _count_close(kind, "wrote" if close.records else "unchanged")
    for record in close.records:
        _lines_total.inc_tuple(_LINE_LABELS[(kind, record.kind)])


def _log_close(what: str, close: PeriodClose) -> None:
    """One line per close: info when it wrote, debug when it found it all in
    place — a daily sweep that re-closes every account's open window writes
    nothing on most days, and the counters carry that volume."""
    emit = logger.info if close.records else logger.debug
    emit(
        "{what} close for {account}: {written} charge(s) written "
        "({adjustments} adjustment), {skipped} already present, "
        "total {amount} {currency}",
        what=what,
        account=close.account_id,
        written=close.written,
        adjustments=close.adjustments,
        skipped=close.skipped,
        amount=close.total(),
        currency=close.currency,
    )


#: The meter every recurring (plan) charge line is written under; the line's
#: dimension is the plan's name. Reserved: a usage meter of this name would
#: share an idempotency key space and an exclusion constraint with the plan
#: lines, so a rate card must not price usage under it.
RECURRING_METER = "subscription"

#: What one unit of a recurring line is: one whole billing window, so a line's
#: quantity is the share of its window the plan held.
_RECURRING_UNIT = "window"

_NO_TIME = Fraction(0)


class BillingWindowError(ValueError):
    """A window a close refuses: empty, naive, unaligned, or overlapping a
    different window already billed."""


class ReservedMeterError(ValueError):
    """A rate card that prices usage under :data:`RECURRING_METER`, the meter the
    recurring (plan) lines are written under: its usage lines would share the
    plan lines' idempotency keys and exclusion constraint."""


def charge_idempotency_key(
    account_id: str,
    meter: str,
    dimension: str,
    period_start: datetime,
    period_end: datetime,
) -> str:
    """The key that makes one charge line unique to one account and period.

    Length-prefixed rather than hand-joined because ``meter`` and ``dimension``
    are application-chosen names: a colon in one of them would otherwise let
    two different lines claim the same key, and a key collision on this table
    silently drops a charge — the ledger would look complete and be short a
    line.

    The bounds are spelled as UTC instants: ``2026-03-01T00:00:00+00:00`` and
    ``2026-03-01T05:00:00+05:00`` are one instant, and two spellings of one
    window must be one key, or the window is billed twice.
    """
    return injective_join(
        (
            "charge",
            account_id,
            meter,
            dimension,
            utc_instant(period_start, "period_start").isoformat(),
            utc_instant(period_end, "period_end").isoformat(),
        )
    )


def adjustment_idempotency_key(
    base_key: str, billed_quantity: Decimal, sequence: int
) -> str:
    """The key of the adjustment line that brings a window to ``billed_quantity``.

    Keyed by the total the window is being brought to and by ``sequence``:
    how many lines the window already had when the adjustment was decided,
    under the close's lock. A re-close that finds the same total finds its
    own line in place and computes nothing to adjust, so an adjustment is
    written once however many closes see it.

    The total alone is not unique. A usage window's total goes down as well
    as up — a metering correction (``MeterEngine.correct``) lowers it, late
    usage raises it again — and a recurring line's share of a window can
    shrink and grow back; a total the window held before, reached again by a
    later change, gets its own key instead of colliding with the old line and
    being silently skipped.
    """
    return injective_join(("adjustment", base_key, str(billed_quantity), str(sequence)))


@dataclass(slots=True)
class PeriodClose:
    """What one close produced.

    Attributes:
        account_id: The account the period was closed for.
        period_start: Inclusive start of the billed window, UTC.
        period_end: Exclusive end of the billed window, UTC.
        currency: The rate card's currency; every amount is in it.
        charges: The exact, unrounded :class:`~hyperdjango.pricing.Charge`
            lines the usage rated to — including ones already in the ledger, so
            a re-run reports the same bill it reported the first time.
        records: The rows this call WROTE, period and adjustment lines alike.
            Empty on a re-run that found nothing new.
        skipped: How many lines were already in the ledger, unchanged.
    """

    account_id: str
    period_start: datetime
    period_end: datetime
    currency: str
    charges: list[Charge] = field(default_factory=list)
    records: list[ChargeRecord] = field(default_factory=list)
    skipped: int = 0

    @property
    def written(self) -> int:
        """How many ledger rows this call wrote."""
        return len(self.records)

    @property
    def adjustments(self) -> int:
        """How many of those rows were adjustments for late usage."""
        return sum(1 for r in self.records if r.kind is ChargeKind.ADJUSTMENT)

    def total(self) -> Decimal:
        """The exact sum of every rated line, under the pricing context."""
        return total(self.charges)


async def close_period(
    engine: MeterEngine,
    account_id: str,
    card: RateCard,
    *,
    period_start: datetime,
    period_end: datetime,
    period: str = "monthly",
    rollup: bool = True,
    db: Database | None = None,
) -> PeriodClose:
    """Rate an account's usage for a window and write it to the charge ledger.

    Args:
        engine: The meter engine holding the usage.
        account_id: What to bill. ``org_account(org.id)`` for an organization,
            ``member_account(...)`` to bill one member separately.
        card: The prices. Its entries decide which ``(meter, dimension)`` pairs
            are rated at all.
        period_start: Inclusive start of the window, timezone-aware.
        period_end: Exclusive end, timezone-aware.
        period: Which aggregate bucket the usage is summed from; both bounds
            must be boundaries of it.
        rollup: True sums the account's whole subtree, so an organization's
            close includes every member's usage — the reason member accounts
            are parented to it. False bills the account's own rows only.
        db: Database for the ledger write; the engine's own when None.

    This is the period close ``MeterHook.on_period_close`` announces: when the
    close wrote at least one ledger row, every hook registered on ``engine``
    receives the returned :class:`PeriodClose` after the write commits.

    Returns:
        The :class:`PeriodClose`, whose ``charges`` are the full bill and whose
        ``records`` are only the rows this call added.

    Raises:
        BillingWindowError: The window is empty, inverted, naive, not whole
            buckets of ``period``, or overlaps a different billed window.
        ReservedMeterError: The card prices usage under :data:`RECURRING_METER`.
        WindowNotSettledError: The window ends too recently for its usage to
            be known complete.

    Every close is counted in ``hyperdjango_billing_closes_total{kind="usage"}``
    by outcome, and every row it wrote in ``hyperdjango_billing_lines_total``.
    """
    try:
        close = await _close_usage(
            engine,
            account_id,
            card,
            period_start=period_start,
            period_end=period_end,
            period=period,
            rollup=rollup,
            db=db,
        )
    except BillingWindowError, ReservedMeterError, WindowNotSettledError:
        _count_close(_USAGE, "refused")
        raise
    # blind-except: counted as an errored close and re-raised unchanged; the
    # caller sees exactly what the close raised
    except Exception:
        _count_close(_USAGE, "error")
        raise
    _count_written(_USAGE, close)
    if close.charges:
        _log_close("period", close)
    return close


async def _close_usage(
    engine: MeterEngine,
    account_id: str,
    card: RateCard,
    *,
    period_start: datetime,
    period_end: datetime,
    period: str,
    rollup: bool,
    db: Database | None,
) -> PeriodClose:
    """:func:`close_period`'s work; the caller counts and logs its outcome."""
    reserved = sorted(
        {entry.dimension for entry in card.entries if entry.meter == RECURRING_METER}
    )
    if reserved:
        raise ReservedMeterError(
            f"the rate card prices usage under the reserved meter "
            f"{RECURRING_METER!r} (dimensions: {', '.join(reserved)}); that meter "
            "carries the recurring plan lines, so usage must use another meter name"
        )
    try:
        start = utc_instant(period_start, "period_start")
        end = utc_instant(period_end, "period_end")
    except ValueError as exc:
        raise BillingWindowError(str(exc)) from exc
    if period not in METERING_BUCKETS:
        raise BillingWindowError(
            f"unknown period {period!r}; one of {', '.join(METERING_BUCKETS)}"
        )
    if end <= start:
        raise BillingWindowError(
            f"period_end {end.isoformat()} is not after period_start "
            f"{start.isoformat()}"
        )
    for bound, label in ((start, "period_start"), (end, "period_end")):
        if not is_bucket_aligned(bound, period):
            raise BillingWindowError(
                f"{label} {bound.isoformat()} is not the start of a {period} "
                f"bucket; a close bills whole {period} buckets"
            )

    await engine.flush_before_read(end)

    pairs = _priced_pairs(card, start)
    ledger_db = db if db is not None else engine.db
    # A metering correction on a coarser grain than ``period`` lands only in
    # the coarser buckets (it is about the window as a whole), so a sum of the
    # finer buckets cannot see it. Refused rather than billed without it.
    if period != METERING_BUCKETS[-1]:
        accounts = [account_id]
        if rollup:
            accounts.extend((await engine.account_lineage(account_id)).descendants)
        for meter in sorted({meter for meter, _ in pairs}):
            hidden = await engine.corrections_coarser_than(
                meter, accounts, period, start, end
            )
            if hidden:
                raise BillingWindowError(
                    f"{account_id} {meter}: {hidden} usage correction(s) of a "
                    f"grain coarser than {period} apply to "
                    f"{start.isoformat()}..{end.isoformat()}; a {period} close "
                    "cannot see them — close at the correction's grain"
                )
    # Where the account sits in its tree: a rollup close bills every
    # descendant's usage, so the ancestors' rollup lines and (for a rollup)
    # the descendants' own lines are what this close may not overlap.
    lineage = await engine.account_lineage(account_id)
    close = PeriodClose(
        account_id=account_id,
        period_start=start,
        period_end=end,
        currency=card.currency,
    )
    async with ledger_db.transaction():
        # Taken BEFORE the usage is read: every usage close in this account
        # tree — a scheduled close and the re-close a metering correction
        # triggers — reads the aggregates and writes its lines one after the
        # other. Read outside it, a close that read the total before a
        # correction could write after the correction's own re-close, and its
        # "adjustment" would put the corrected total back.
        await ledger_db.execute(
            _KEY_LOCK_SQL,
            usage_close_lock_key(lineage.root),
        )
        # The pairs this exact window already has lines for: one whose usage
        # a correction took to zero must still be closed, to bring its lines
        # to zero. Distinct (meter, dimension) pairs of one window: at most
        # one per priced pair the card has ever carried.
        billed = {
            (row["meter"], row["dimension"])
            for row in await ChargeRecord.objects.using(ledger_db)
            .filter(account_id=account_id, period_start=start, period_end=end)
            .values("meter", "dimension")
            .distinct()
            .all()
        }

        quantities: list[tuple[str, str, Decimal]] = []
        for meter, dimension in pairs:
            aggregate = (
                await engine.query_hierarchy(
                    meter, account_id, dimension, period, start, end
                )
                if rollup
                else await engine.query(
                    meter, account_id, dimension, period, start, end
                )
            )
            # A dimension nobody used produces no line. A zero-amount row is
            # not information — it is a line on a bill for something that did
            # not happen, and it would make "was this period closed"
            # unanswerable by looking at the ledger. The exception is a window
            # already billed whose usage corrections took back to zero: it is
            # closed at zero, and the close writes the ADJUSTMENT that brings
            # its lines there.
            if aggregate.exact_sum or (meter, dimension) in billed:
                quantities.append((meter, dimension, aggregate.exact_sum))

        rated = rate(
            quantities,
            card,
            currency=card.currency,
            account_id=account_id,
            at=start,
            period_start=start,
            period_end=end,
        )
        # The bill: what the window's usage rates to. A pair closed at zero
        # is not a charge; its lines are brought to zero below.
        close.charges = [charge for charge in rated if charge.quantity]
        for charge in sorted(rated, key=lambda c: (c.meter, c.dimension)):
            await _write_line(ledger_db, close, charge, lineage, rollup)
        # The engine's hooks hear of the close once the lines are committed —
        # after the caller's own COMMIT when the close ran inside one — and
        # only when this close wrote something: a re-run that found every line
        # in place closed nothing new.
        if close.records:
            await ledger_db.defer_effect(lambda: engine.announce_period_close(close))
    return close


def usage_close_lock_key(tree_root: str) -> str:
    """The advisory-lock name one account tree's usage closes serialize on.

    Taken by :func:`close_period` before it reads the usage it bills, so two
    closes of one tree — a scheduled close and the re-close a metering
    correction triggers — read and write one after the other, and the later
    one always rates the total the earlier one's commit left (the usage
    sibling of :func:`recurring_close_lock_key`).
    """
    return injective_join(("usage-close", tree_root))


async def _write_line(
    ledger_db,
    close: PeriodClose,
    charge: Charge,
    lineage: AccountLineage,
    rollup: bool,
    *,
    recurring: bool = False,
) -> None:
    """Bring the ledger's lines for one (account, meter, dimension, window) to
    what ``charge`` says. Caller holds the transaction. The window is the
    charge's own ``[period_start, period_end)``.

    A window with nothing to bill and no line yet writes nothing — a zero line
    says nothing — while one that has lines is brought to zero by an
    adjustment. For a usage line that is a quantity of zero (every unit a
    metering correction took back); ``recurring`` is a plan line
    (:func:`close_recurring`), and there it is a share of zero, the plan not
    held there. Adjustments carry their sequence
    (:func:`adjustment_idempotency_key`), because a window's total can return
    to one it held before.

    The advisory lock is per (account tree, meter, dimension) and lasts to
    COMMIT, so the overlap checks, the read of the window's existing lines and
    the insert are one decision: no concurrent close anywhere in the same
    account tree — an organization's rollup and one of its members closed on
    its own — can bill an overlapping window, or the same late usage, between
    them. Locks are taken in (meter, dimension) order, so two closes cannot
    deadlock.

    Usage is billed once across the tree. A rollup close's lines carry
    ``covers_subtree``: every descendant's usage in the window is on them. So a
    close is refused when an ancestor's rollup line already covers the window,
    and a rollup close is refused when a descendant's window is already billed
    on its own — either order would bill the member twice.
    """
    start, end = charge.period_start, charge.period_end
    if start is None or end is None:
        raise BillingWindowError(
            f"{close.account_id} {charge.meter}/{charge.dimension}: a charge "
            "with no window bills no period"
        )
    await ledger_db.execute(
        _KEY_LOCK_SQL,
        injective_join(("charge-close", lineage.root, charge.meter, charge.dimension)),
    )
    window = ChargeRecord.objects.using(ledger_db).filter(
        meter=charge.meter,
        dimension=charge.dimension,
        period_start__lt=end,
        period_end__gt=start,
    )
    lines = await window.filter(account_id=close.account_id).all()
    overlapping = [
        line for line in lines if line.period_start != start or line.period_end != end
    ]
    if overlapping:
        other = overlapping[0]
        raise BillingWindowError(
            f"{close.account_id} {charge.meter}/{charge.dimension}: window "
            f"{start.isoformat()}..{end.isoformat()} overlaps the billed window "
            f"{other.period_start.isoformat()}..{other.period_end.isoformat()}; "
            "the overlap would be billed twice"
        )
    if any(line.covers_subtree is not rollup for line in lines):
        raise BillingWindowError(
            f"{close.account_id} {charge.meter}/{charge.dimension}: window "
            f"{start.isoformat()}..{end.isoformat()} was billed with "
            f"rollup={not rollup}; closing it again with rollup={rollup} would "
            "bill a different set of accounts for the same window"
        )
    covering: list[ChargeRecord] = []
    if lineage.ancestors:
        covering = await window.filter(
            account_id__in=list(lineage.ancestors), covers_subtree=True
        ).all()
    if rollup and lineage.descendants and not covering:
        covering = await window.filter(account_id__in=list(lineage.descendants)).all()
    if covering:
        other = covering[0]
        through = ", a rollup of its subtree" if other.covers_subtree else ""
        raise BillingWindowError(
            f"{close.account_id} {charge.meter}/{charge.dimension}: window "
            f"{start.isoformat()}..{end.isoformat()} is already billed through "
            f"{other.account_id} ({other.period_start.isoformat()}.."
            f"{other.period_end.isoformat()}{through}); billing it here too "
            "would bill that usage twice"
        )

    base_key = charge_idempotency_key(
        close.account_id, charge.meter, charge.dimension, start, end
    )
    quantity = quantize_for_ledger(charge.quantity)
    amount = quantize_for_ledger(charge.amount)
    if not lines:
        if (not amount) if recurring else (not quantity):
            return
        row = ChargeRecord.from_charge(
            charge, idempotency_key=base_key, covers_subtree=rollup
        )
    else:
        # What the window's lines already bill, and the difference, in the
        # pricing context: every line is NUMERIC(LEDGER_DIGITS, LEDGER_SCALE),
        # up to 38 significant digits, and the thread's default context (28)
        # rounded a lone 38-digit line, so a re-close of an unchanged window
        # saw a difference that was only its own rounding and wrote an
        # ADJUSTMENT of it. At PRICING_PRECISION (50) a sum of ledger lines and
        # its difference with one more ledger value are exact.
        billed_quantity = total(line.quantity for line in lines)
        billed_amount = total(line.amount for line in lines)
        if billed_quantity == quantity and billed_amount == amount:
            close.skipped += 1
            return
        context = pricing_context()
        row = ChargeRecord(
            account_id=close.account_id,
            meter=charge.meter,
            dimension=charge.dimension,
            quantity=context.subtract(quantity, billed_quantity),
            unit_price=quantize_for_ledger(charge.unit_price),
            amount=context.subtract(amount, billed_amount),
            currency=charge.currency,
            period_start=start,
            period_end=end,
            idempotency_key=adjustment_idempotency_key(base_key, quantity, len(lines)),
            kind=ChargeKind.ADJUSTMENT,
            covers_subtree=rollup,
        )
    inserted = await insert_new_rows(
        ChargeRecord, [row], conflict=("idempotency_key",), db=ledger_db
    )
    if inserted:
        close.records.extend(inserted)
    else:
        close.skipped += 1


def _priced_pairs(card: RateCard, at: datetime) -> list[tuple[str, str]]:
    """The ``(meter, dimension)`` pairs the card prices at ``at``, deduplicated.

    A card may carry several entries for one pair — a price that superseded an
    older one — and the usage behind that pair is one quantity, so it is read
    once and rated once; ``RateCard.entry_for`` picks which entry applies.
    """
    pairs: list[tuple[str, str]] = []
    for entry in card.entries:
        pair = (entry.meter, entry.dimension)
        if pair not in pairs and card.entry_for(entry.meter, entry.dimension, at):
            pairs.append(pair)
    return pairs


# ── Recurring prices ──────────────────────────────────────────────────────


def recurring_windows(
    prices: Schedule,
    period_start: datetime,
    period_end: datetime | None = None,
) -> tuple[tuple[Instrument, Window], ...]:
    """Every (plan instrument, billing window) a recurring close of the range bills.

    Each instrument's windows are its own tiling's, inside its effective span:
    those overlapping ``[period_start, period_end)``, or, with no
    ``period_end``, the one window containing ``period_start`` of the version
    in force there. A window is billed whole, even where it reaches past the
    range — a line is one plan for one window, and closing a range that cuts a
    window re-closes that window, which is idempotent. A window belongs to one
    version (its bounds are boundaries of that version's tiling), so it is
    rated at the price that was in force for it however late it is re-closed.
    """
    try:
        start = utc_instant(period_start, "period_start")
        end = None if period_end is None else utc_instant(period_end, "period_end")
    except ValueError as exc:
        raise BillingWindowError(str(exc)) from exc
    if end is not None and end <= start:
        raise BillingWindowError(
            f"period_end {end.isoformat()} is not after period_start "
            f"{start.isoformat()}"
        )
    pairs: list[tuple[Instrument, Window]] = []
    for instrument in prices.instruments:
        if end is None:
            window = instrument.window_at(start)
            if window is not None:
                pairs.append((instrument, window))
        else:
            pairs.extend(
                (instrument, window) for window in instrument.windows(start, end)
            )
    return tuple(pairs)


def recurring_extent(
    prices: Schedule,
    period_start: datetime,
    period_end: datetime | None = None,
) -> Window | None:
    """The span every window :func:`recurring_windows` bills lies within.

    The range a :func:`close_recurring` of the same arguments asks its
    holdings source for: a window is billed whole, so the holdings must cover
    the whole window, not just the range asked for. None when no price in the
    list is in force anywhere in the range.
    """
    return _extent(recurring_windows(prices, period_start, period_end))


def _extent(pairs: tuple[tuple[Instrument, Window], ...]) -> Window | None:
    if not pairs:
        return None
    return Window(
        min(window.start for _, window in pairs),
        max(window.end for _, window in pairs),
    )


def _covering(holdings: Iterable[Holding]) -> tuple[Holding, ...]:
    """The holdings that cover an instant, oldest first; overlapping ones refused.

    One subscription holds at a time — the interval ledger's exclusion
    constraint says so for the rows these come from. Two holdings that share
    an instant would bill that instant twice, so a list that has them is
    refused, naming both, rather than billed.
    """
    ordered = sorted(
        (h for h in holdings if h.end is None or h.end > h.start),
        key=lambda h: h.start,
    )
    for earlier, later in pairwise(ordered):
        if earlier.end is None or earlier.end > later.start:
            raise BillingWindowError(
                f"holdings {earlier.label!r} from {earlier.start.isoformat()} and "
                f"{later.label!r} from {later.start.isoformat()} overlap: the "
                "overlap would be billed twice"
            )
    return tuple(ordered)


def _by_label(holdings: tuple[Holding, ...]) -> dict[str, tuple[Holding, ...]]:
    """Holdings grouped by label (the plan they hold), each group in the
    order given — oldest first, as :func:`_covering` returns them."""
    grouped: dict[str, list[Holding]] = {}
    for holding in holdings:
        grouped.setdefault(holding.label, []).append(holding)
    return {label: tuple(group) for label, group in grouped.items()}


def recurring_charge(
    account_id: str,
    instrument: Instrument,
    window: Window,
    holdings: Iterable[Holding],
) -> Charge:
    """What ``instrument`` bills for ``window``, exactly, given what held in it.

    The plan's recurring price accrues over its window at ``amount / length``
    (:meth:`~hyperdjango.accrual.Instrument.accrued_in`), so each stretch of
    the window a holding labelled with the instrument's name covers bills its
    exact share, and a window held throughout bills the posted amount on the
    nose. The charge's ``quantity`` is the share of the window held (one unit
    is one whole window), its price the plan's amount per window, and its
    ``amount`` the sum of the stretches' accruals — an exact rational converted
    by :func:`~hyperdjango.accrual.fraction_to_decimal`, quantized only where
    the ledger stores it.

    A plan is an expense to the account that holds it, so an
    :attr:`~hyperdjango.accrual.Polarity.EXPENSE` instrument (the default)
    bills a positive line; an ``INCOME`` one bills a credit.

    ``holdings`` may hold other plans' holdings too; only those labelled with
    the instrument's name are rated. A close hands each plan only its own
    (grouped once per close), so rating every plan's windows reads each
    holding once rather than once per plan and window.
    """
    held = _NO_TIME
    accrued = _NO_TIME
    for holding in holdings:
        if holding.label != instrument.name:
            continue
        lo = max(holding.start, window.start)
        hi = window.end if holding.end is None else min(holding.end, window.end)
        if hi <= lo:
            continue
        held += window.elapsed_seconds(hi) - window.elapsed_seconds(lo)
        accrued += instrument.accrued_in(window, hi) - instrument.accrued_in(window, lo)
    return Charge(
        meter=RECURRING_METER,
        dimension=instrument.name,
        account_id=account_id,
        quantity=fraction_to_decimal(held / window.length_seconds),
        price=Price(
            amount=instrument.signed_amount.copy_negate(), unit=_RECURRING_UNIT
        ),
        amount=fraction_to_decimal(-accrued),
        period_start=window.start,
        period_end=window.end,
        currency=instrument.currency,
    )


def recurring_close_lock_key(account_id: str) -> str:
    """The advisory-lock name one account's recurring closes serialize on.

    One lock per account, covering every plan: the close takes it before it
    reads what the account held, so two closes of one account — a scheduled
    sweep and the close a plan change triggers — read and write one after the
    other, and the later one always rates the holdings the earlier one's
    commit left.
    """
    return injective_join(("recurring-close", account_id))


async def close_recurring(
    account_id: str,
    holdings: HoldingsSource,
    prices: Schedule,
    *,
    period_start: datetime,
    period_end: datetime | None = None,
    engine: MeterEngine | None = None,
    db: Database | None = None,
) -> PeriodClose:
    """Bill an account's recurring plan prices for a range, prorated exactly.

    ``prices`` is the price list: one :class:`~hyperdjango.accrual.Instrument`
    per plan version, named by the plan, each with its amount per window, its
    currency, the tiling its windows follow and the span it is in force.
    ``holdings`` is where what the account held comes from — a
    :data:`~hyperdjango.intervals.HoldingsSource`; for an organization, the
    organizations layer's ``billable_holdings_source(org_id)``. A plan the
    price list does not name is free, as a meter the rate card does not price
    is (``hyper doctor`` lists registered plans the bound price list does not
    price: :func:`bind_price_list`).

    The holdings are read INSIDE the close, after it holds the account's
    :func:`recurring_close_lock_key` lock, on the close's own connection. A
    close handed holdings read before its lock could be overtaken: a daily
    sweep that read the old plan, then waited while a plan change committed
    and its own close billed the change, would write the old plan back over
    it. Read under the lock, whichever close runs second rates what the first
    one's commit left. (The close's transaction must be READ COMMITTED, the
    platform default, so its read after the lock sees that commit.)

    Every (plan, window) :func:`recurring_windows` names is rated by
    :func:`recurring_charge` and brought to that amount in the ledger, one
    line per plan per window under :data:`RECURRING_METER`:

    - a window the plan held throughout bills the plan's price exactly;
    - a plan change inside a window bills each plan the share it held — the
      old plan's line and the new plan's are both on the window, and each is
      that plan's price accrued over exactly the part it held;
    - a window closed before the change (billed in advance, on the holding as
      it then stood) is brought to its new share by an ``ADJUSTMENT`` line: a
      credit for the part of the old plan no longer held, a ``PERIOD`` line for
      the new plan's first line in the window. A posted line is never edited —
      the ledger refuses UPDATE at the database;
    - a plan whose share of a window is zero and which has no line there
      writes nothing: a change exactly on a boundary bills the old plan up to
      it and the new plan from it, with no zero-length line on either side;
    - a window is rated at the version of its plan's price in force for it, so
      a new price (a new version effective from a later boundary) never
      re-rates a window sold at the old one.

    Closing twice writes nothing twice: the first line of a (plan, window) is
    keyed by the account, plan and window, and each adjustment by the total it
    brings the window to and the lines it found. The whole close is one
    transaction.

    When ``engine`` is given, its hooks hear the close
    (``MeterHook.on_period_close``) after it commits and only when it wrote a
    row — the same announcement a usage close makes, so one hook sees every
    line either kind of close adds to the ledger.

    Returns:
        The :class:`PeriodClose`: ``charges`` are every non-zero (plan, window)
        share of the bill, ``records`` the rows this call wrote, and the
        bounds the span of the windows billed.

    Raises:
        BillingWindowError: The range is naive or inverted, two holdings
            overlap, or a window overlaps a differently-bounded window already
            billed for its plan (a tiling changed without a new version).
        ValueError: ``prices`` names no plan at all. A close of nothing has
            no window to report — its bounds would be one instant, a period
            that is not one — so the empty price list, which is a
            configuration mistake, is refused rather than answered.

    Every close is counted in
    ``hyperdjango_billing_closes_total{kind="recurring"}`` by outcome, and
    every row it wrote in ``hyperdjango_billing_lines_total``.
    """
    if not prices.instruments:
        _count_close(_RECURRING, "refused")
        raise ValueError(
            f"close_recurring for {account_id!r}: the price list names no plan, "
            "so there is nothing to bill and no window to report"
        )
    try:
        close = await _close_recurring(
            account_id,
            holdings,
            prices,
            period_start=period_start,
            period_end=period_end,
            engine=engine,
            db=db,
        )
    except BillingWindowError:
        _count_close(_RECURRING, "refused")
        raise
    # blind-except: counted as an errored close and re-raised unchanged; the
    # caller sees exactly what the close raised
    except Exception:
        _count_close(_RECURRING, "error")
        raise
    _count_written(_RECURRING, close)
    _log_close("recurring", close)
    return close


async def _close_recurring(
    account_id: str,
    holdings: HoldingsSource,
    prices: Schedule,
    *,
    period_start: datetime,
    period_end: datetime | None,
    engine: MeterEngine | None,
    db: Database | None,
) -> PeriodClose:
    """:func:`close_recurring`'s work; the caller counts and logs its outcome."""
    pairs = recurring_windows(prices, period_start, period_end)
    extent = _extent(pairs)
    start = utc_instant(period_start, "period_start")
    close = PeriodClose(
        account_id=account_id,
        period_start=start if extent is None else extent.start,
        period_end=start if extent is None else extent.end,
        currency=prices.currency,
    )
    if extent is None:
        return close

    # A plan line is the account's own: nothing rolls a subscription up a
    # tree, so the lineage is the account alone.
    lineage = AccountLineage(account_id=account_id, ancestors=(), descendants=())
    ledger_db = db if db is not None else get_db()
    async with ledger_db.transaction():
        await ledger_db.execute(
            _KEY_LOCK_SQL,
            recurring_close_lock_key(account_id),
        )
        held_by = _by_label(
            _covering(await holdings(extent.start, extent.end, ledger_db))
        )
        # Each (plan, window) is rated against its own plan's holdings only:
        # the close reads every holding once, not once per plan and window.
        charges = [
            recurring_charge(
                account_id, instrument, window, held_by.get(instrument.name, ())
            )
            for instrument, window in pairs
        ]
        close.charges = [charge for charge in charges if charge.amount]
        for charge in sorted(
            charges, key=lambda c: (c.dimension, c.period_start, c.period_end)
        ):
            await _write_line(
                ledger_db, close, charge, lineage, rollup=False, recurring=True
            )
        if close.records and engine is not None:
            await ledger_db.defer_effect(lambda: engine.announce_period_close(close))
    return close


# ── The bound price list ──────────────────────────────────────────────────

_BOUND_PRICES: Schedule | None = None


def bind_price_list(prices: Schedule) -> None:
    """Declare ``prices`` as the application's recurring price list.

    Billing does not need it — every close is handed its price list — but the
    doctor does: ``hyper doctor``'s ``billing`` checks compare it with the
    bound plan registry, and a registered plan the list does not price is
    billed as free without a word from any close.
    """
    global _BOUND_PRICES
    _BOUND_PRICES = immortal(prices)


def bound_price_list() -> Schedule | None:
    """The price list :func:`bind_price_list` declared, or None."""
    return _BOUND_PRICES
