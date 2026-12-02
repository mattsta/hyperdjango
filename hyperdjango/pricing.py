"""Pricing and rating authority — the one place a quantity becomes an amount.

This module is deliberately unbound. It knows nothing about organizations,
subscriptions, entitlements, tenants or users; it knows meters, dimensions,
quantities, prices and charges. Anything that needs a number in a currency
binds to this module instead of growing its own price columns and its own
multiplication. The dependency direction is one-way: pricing may read metering
dataclasses, and nothing that owns accounts or entitlements may import pricing.

No minor units, ever
--------------------
There is no "cents" anywhere here, and no integer money. Modern prices are
decimals of arbitrary scale: 0.30 per million input tokens is 0.0000003 per
token, a nanodollar is 1e-9 and a picodollar 1e-12. Every amount is an exact
:class:`decimal.Decimal`, computed in :data:`PRICING_CONTEXT` (50 significant
digits) and stored in a ``NUMERIC``-backed
:class:`hyperdjango.fields.MoneyField`. Nothing rounds until a human reads it:
:func:`round_for_display` is the ONLY rounding function in the module, it is
named for what it is, and it is never called on the path that computes or
stores a charge.

Exact until storage, quantized once at the ledger boundary
----------------------------------------------------------
An exact amount and a ``NUMERIC`` column are not the same thing. A unit price
that does not terminate — 1.00 per 3 units, a price per 6 hours — computes to
50 significant digits, and the ledger's columns hold :data:`LEDGER_SCALE`
decimal places. One place decides what happens about that:
:func:`quantize_for_ledger`, half-even at the column's own scale, applied by
:meth:`ChargeRecord.from_charge` to every numeric column of the row it builds.
Everything upstream of that boundary stays exact and the :class:`Charge` keeps
every digit it was rated with, so the exact value is still there to be read;
only what goes into the ledger is quantized, and only to the resolution the
ledger declares. This is not display rounding: :func:`round_for_display`
remains the only function that turns an amount into what a human reads, and it
is still never on the path that computes or stores a charge.

Why there is no ``Money`` class
-------------------------------
An amount is fully described by an exact ``Decimal`` and an ISO currency code,
and both already travel together on every structure that carries one
(:class:`Charge`, :class:`ChargeRecord`, a rate card that is priced in one
currency). The code is not free text: :mod:`hyperdjango.currency` is its
authority — a rate card, a recurring instrument and a ledger row refuse a
code it does not know, by name, and a display rounding takes the currency's
minor units from it. A ``Money`` value type would add a wrapper to unwrap at every ORM
boundary, every serializer, every template filter, and would invite operator
overloads that silently mix currencies. Mixing currencies is prevented where it
can actually be checked — at the rating call, which takes one ``currency`` and
refuses to combine charges across cards — so the value type would buy nothing
and duplicate ``Decimal``. Amounts stay ``Decimal`` + ``str``.

Any unit
--------
A price may be per any unit of a registered dimension (:mod:`hyperdjango.units`):
bind an entry to a metric (:mod:`hyperdjango.metrics_catalog`) with
``RateCardEntry(..., metric=)`` and the metric's canonical quantity — seconds,
tokens, characters, bytes — is converted exactly into the price's unit ("0.36
per hour" rates 5400 s as 0.54), and the price's
:class:`~hyperdjango.units.Granularity` (per started second, per 1K characters
rounded up, a minimum per use) is applied first. An entry bound to no metric
prices the quantity in the price's own unit, as it always has.

Usage::

    from decimal import Decimal
    from hyperdjango.pricing import Price, RateCard, RateCardEntry, rate

    card = RateCard([
        RateCardEntry("llm", "input_tokens", Price.per_million(Decimal("0.30"), "tokens")),
        RateCardEntry("llm", "output_tokens", Price.per_million(Decimal("1.50"), "tokens")),
    ])
    charges = rate(usage_report, card, currency="USD")
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from fractions import Fraction
from typing import TYPE_CHECKING

from hyperdjango.clock import utc_now
from hyperdjango.constraints import Exclude
from hyperdjango.currency import Currency, currency_of
from hyperdjango.database import get_db
from hyperdjango.enums import Enum
from hyperdjango.expressions import Q
from hyperdjango.fields import CurrencyField, MoneyField, create_field
from hyperdjango.immortal import object_setattr, pin_class, pin_constants
from hyperdjango.metering import AggregateResult, UsageReport
from hyperdjango.metrics_catalog import metric_of
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.ranges import TsTzRange
from hyperdjango.threadstate import thread_slot
from hyperdjango.units import (
    UNITS,
    BoundGranularity,
    Granularity,
    GranularityScope,
    IncompatibleUnits,
    InexactQuantity,
    decimal_of_fraction,
    unit_of,
)

if TYPE_CHECKING:
    from hyperdjango.metering import UsageReport

__all__ = [
    "LEDGER_DIGITS",
    "LEDGER_SCALE",
    "PRICING_CONTEXT",
    "PRICING_PRECISION",
    "Charge",
    "ChargeKind",
    "ChargeRecord",
    "CostLine",
    "CostSummary",
    "Price",
    "PriceList",
    "RateCard",
    "RateCardEntry",
    "Tier",
    "TierMode",
    "ensure_pricing_tables",
    "pricing_context",
    "quantity",
    "quantize_for_ledger",
    "rate",
    "round_for_display",
    "summarize_cost",
    "total",
]


# ── Arithmetic context ────────────────────────────────────────────────────
#
# Division is the only operation in this module that can be inexact: a unit
# price is amount / per, and 1/3 has no finite decimal form. 50 significant
# digits keeps every realistic unit price exact (a per-million price of a
# two-decimal amount needs 8) and bounds the rest to a precision no downstream
# NUMERIC(38, 18) column can observe. Multiplication and addition are exact at
# this precision for any quantity and price a product can express.
PRICING_PRECISION = 50
PRICING_CONTEXT = Context(prec=PRICING_PRECISION, rounding=ROUND_HALF_EVEN)

_ZERO = Decimal(0)
_ONE = Decimal(1)
# This thread's copy of PRICING_CONTEXT (pricing_context).
_CONTEXT_SLOT = thread_slot("pricing.context")


def pricing_context() -> Context:
    """This thread's own copy of :data:`PRICING_CONTEXT`: the context every
    amount in this module (and in :mod:`hyperdjango.accrual`) is computed in.

    Same precision, rounding and traps as :data:`PRICING_CONTEXT`, so every
    result is identical. It is a COPY because an operation that rounds — a
    division that does not terminate, a display rounding that drops digits —
    raises the context's ``Inexact`` and ``Rounded`` flags, which is a write to
    the context object, and on the one shared context every pricing thread
    would write the same object (the accrual conversion measured 7 % of the
    machine's control at eight threads on the shared context, 155 % on an
    owned copy). Nothing in the platform reads those flags; a caller that
    wants them runs its own ``localcontext``.
    """
    context = _tls_get(_CONTEXT_SLOT)
    if context is None:
        context = PRICING_CONTEXT.copy()
        _tls_set(_CONTEXT_SLOT, context)
    return context


# ── Ledger storage contract ───────────────────────────────────────────────
#
# What the charge ledger's NUMERIC columns hold, declared once: every numeric
# column of ``ChargeRecord`` is NUMERIC(LEDGER_DIGITS, LEDGER_SCALE), and every
# value written through ``from_charge`` is quantized to exactly that scale. The
# two constants and the columns cannot drift apart because the columns are
# declared from them.
#
# 18 places is a sub-attodollar; the amounts that lose anything to it are rates
# finer than 1e-18 per unit, which this ledger cannot represent at all.
LEDGER_DIGITS = 38
LEDGER_SCALE = 18
_LEDGER_EXPONENT = Decimal(1).scaleb(-LEDGER_SCALE)
# The display quanta 1, 0.1, ... 1E-18, built once: a quantum built per call
# reads the thread's ambient decimal context (Decimal.scaleb takes one).
_QUANTA: tuple[Decimal, ...] = tuple(
    Decimal((0, (1,), -places)) for places in range(LEDGER_SCALE + 1)
)


def _quantum(places: int) -> Decimal:
    """``1E-places``, the exponent :meth:`Decimal.quantize` rounds to."""
    if places < len(_QUANTA):
        return _QUANTA[places]
    return Decimal((0, (1,), -places))


def _to_decimal(value: object, what: str) -> Decimal:
    """Coerce to an exact, finite Decimal or raise ``ValueError``.

    ``float`` goes through ``str`` so a metered count of ``1234567.0`` becomes
    ``Decimal("1234567")`` and never the binary-float expansion.
    """
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"{what} is not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{what} must be finite, got {d}")
    return d


# ── Price ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Price:
    """A rate: ``amount`` currency units per ``per`` units of ``unit``.

    The pair is kept as written rather than pre-divided, so a rate card reads
    the way the product's pricing page reads ("0.30 per 1M tokens") and the
    unit price is derived exactly on demand.

    ``unit`` is a unit code of :mod:`hyperdjango.units` (``"s"``, ``"h"``,
    ``"tokens"``, ``"K_characters"``, ``"GiB"`` …) when the price's entry is
    bound to a metric — the entry then converts the metric's canonical
    quantity into it exactly. On an entry bound to no metric it may also be a
    plain label (``"seats"``): the quantity is then taken to be in the price's
    own unit and nothing is converted.

    ``granularity`` is how the measured quantity becomes a billable one before
    it is priced (:class:`hyperdjango.units.Granularity`): per started
    second, per 1K characters rounded up, a minimum per use.
    """

    amount: Decimal
    per: Decimal = _ONE
    unit: str = ""
    granularity: Granularity | None = None

    def __post_init__(self) -> None:
        amount = _to_decimal(self.amount, "Price.amount")
        per = _to_decimal(self.per, "Price.per")
        if per <= 0:
            raise ValueError(f"Price.per must be positive, got {per}")
        if self.granularity is not None and not isinstance(
            self.granularity, Granularity
        ):
            raise TypeError(
                f"Price.granularity must be a Granularity, got "
                f"{type(self.granularity).__name__}"
            )
        # dynamic-attr: Price is a frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own fields to exact Decimals
        object.__setattr__(self, "amount", amount)
        # dynamic-attr: Price is a frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own fields to exact Decimals
        object.__setattr__(self, "per", per)

    @property
    def unit_price(self) -> Decimal:
        """Price of exactly one unit, computed in :data:`PRICING_CONTEXT`."""
        return pricing_context().divide(self.amount, self.per)

    def amount_for(self, quantity: Decimal) -> Decimal:
        """Cost of ``quantity`` units of this price's own unit. Exact; never
        rounded. The granularity, if any, is applied first.

        Computed as ``amount * quantity / per`` rather than
        ``unit_price * quantity`` so that a price whose unit price does not
        terminate (1.00 per 3 units) still bills a whole multiple of the
        denominator exactly.

        A granularity written in another unit than the price's (1 s steps on
        a per-hour price) is converted into the price's unit, and refused by
        name when that has no exact decimal form; rate such a price through a
        metric-bound :class:`RateCardEntry`, which works in canonical units.
        """
        q = _to_decimal(quantity, "quantity")
        if self.granularity is not None:
            own = UNITS.get(self.unit) if self.unit else None
            q = self.granularity.bind(own, own).apply(q)
        context = pricing_context()
        return context.divide(context.multiply(self.amount, q), self.per)

    @classmethod
    def per_unit(cls, amount: Decimal, unit: str = "") -> Price:
        """``amount`` per single unit."""
        return cls(amount=_to_decimal(amount, "amount"), per=_ONE, unit=unit)

    @classmethod
    def per_thousand(cls, amount: Decimal, unit: str = "") -> Price:
        """``amount`` per 1,000 units."""
        return cls(amount=_to_decimal(amount, "amount"), per=Decimal(1_000), unit=unit)

    @classmethod
    def per_million(cls, amount: Decimal, unit: str = "") -> Price:
        """``amount`` per 1,000,000 units — the token-pricing shape."""
        return cls(
            amount=_to_decimal(amount, "amount"), per=Decimal(1_000_000), unit=unit
        )


# ── Tiers ─────────────────────────────────────────────────────────────────


class TierMode(Enum):
    """How a tiered rate card prices a quantity that spans several bands.

    ``GRADUATED`` — each band is priced at its own rate and the bill is the sum
    (the "tax bracket" shape). 1,500 units against bands [1,000 @ 0.10,
    rest @ 0.05] costs 1000*0.10 + 500*0.05.

    ``VOLUME`` — the whole quantity is priced at the rate of the band the total
    lands in. The same 1,500 units cost 1500*0.05.
    """

    GRADUATED = "graduated"
    VOLUME = "volume"


@dataclass(frozen=True, slots=True)
class Tier:
    """One band of a tiered price.

    ``up_to`` is the INCLUSIVE upper bound of the band in units; ``None`` means
    the band is unbounded and must be last.
    """

    up_to: Decimal | None
    price: Price

    def __post_init__(self) -> None:
        if self.up_to is not None:
            bound = _to_decimal(self.up_to, "Tier.up_to")
            if bound <= 0:
                raise ValueError(f"Tier.up_to must be positive, got {bound}")
            # dynamic-attr: Tier is a frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own bound to an exact Decimal
            object.__setattr__(self, "up_to", bound)


# ── Rate cards ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RateCardEntry:
    """A price (flat or tiered) for one ``(meter, dimension)`` over a window.

    Exactly one of ``price`` or ``tiers`` is set. ``effective_from`` /
    ``effective_until`` are timezone-aware UTC datetimes; ``effective_from`` is
    inclusive and ``effective_until`` exclusive, so consecutive entries can
    share a boundary instant without overlapping.

    ``metric`` binds the entry to a registered metric
    (:mod:`hyperdjango.metrics_catalog`): the quantity rated is then that
    metric's CANONICAL quantity (seconds, bytes, tokens …), and the price may
    be written in any unit of the metric's dimension — "0.36 per hour" rates
    a report of 5400 s as 0.54 exactly. Tier bounds are written in the price's
    unit, like the prices. Every tier of one entry shares one unit and one
    granularity. An unknown metric, an unknown unit or a unit of another
    dimension is refused here, by name, when the card is built.

    Without ``metric`` the quantity is taken to be in the price's own unit,
    whatever that unit's name, and only the price's granularity (if any)
    applies.
    """

    meter: str
    dimension: str
    price: Price | None = None
    tiers: tuple[Tier, ...] = ()
    mode: TierMode = TierMode.GRADUATED
    effective_from: datetime | None = None
    effective_until: datetime | None = None
    metric: str = ""
    # How a rated quantity is billed, resolved once from the metric, the
    # price's unit and its granularity: the unit the quantity is in ("" for a
    # label price), the canonical units per ONE price unit (None when it is 1),
    # the granularity in the quantity's units, and each band's upper bound and
    # `per` expressed in the quantity's units.
    _unit: str = field(init=False, repr=False, compare=False)
    _scale: Decimal | None = field(init=False, repr=False, compare=False)
    _grain: BoundGranularity | None = field(init=False, repr=False, compare=False)
    _bounds: tuple[Decimal | None, ...] = field(init=False, repr=False, compare=False)
    _pers: tuple[Decimal, ...] = field(init=False, repr=False, compare=False)

    @classmethod
    def for_metric(
        cls,
        meter: str,
        metric: str,
        price: Price | None = None,
        **options: TierMode | tuple[Tier, ...] | datetime | None,
    ) -> RateCardEntry:
        """An entry for the meter dimension that records ``metric``: the
        dimension is named by the metric's code (see
        :meth:`hyperdjango.metrics_catalog.MetricAdapter.dimension_spec`)."""
        return cls(meter, metric, price, metric=metric, **options)

    def __post_init__(self) -> None:
        self._validate_shape()
        self._resolve_billing()

    def _resolve_billing(self) -> None:
        """Resolve the metric, the unit and the granularity into the plan
        :func:`rate` reads: see the private fields above."""
        prices = (
            (self.price,)
            if self.price is not None
            else tuple(tier.price for tier in self.tiers)
        )
        granularities = {price.granularity for price in prices}
        if len(granularities) > 1:
            raise ValueError(
                f"RateCardEntry({self.meter}, {self.dimension}): every tier of one "
                f"entry must carry the same granularity"
            )
        granularity = prices[0].granularity
        declared_units = {price.unit for price in prices}
        if self.metric and len(declared_units) > 1:
            raise ValueError(
                f"RateCardEntry({self.meter}, {self.dimension}): every tier of one "
                f"entry must be priced in the same unit, got {sorted(declared_units)}"
            )
        bounds: tuple[Decimal | None, ...] = tuple(t.up_to for t in self.tiers)
        pers = tuple(price.per for price in prices)
        unit = ""
        scale: Decimal | None = None
        grain: BoundGranularity | None = None
        if self.metric:
            adapter = metric_of(self.metric)
            canonical = unit_of(adapter.canonical_unit)
            price_unit = unit_of(prices[0].unit) if prices[0].unit else canonical
            if price_unit.dimension != adapter.dimension:
                raise IncompatibleUnits(
                    f"RateCardEntry({self.meter}, {self.dimension}): metric "
                    f"{self.metric!r} measures {adapter.dimension}, and the price "
                    f"is per {price_unit.code!r} ({price_unit.dimension})"
                )
            unit = canonical.code
            if price_unit.factor != 1:
                scale = price_unit.base_per_unit
                factor = price_unit.factor
                pers = tuple(
                    decimal_of_fraction(Fraction(per) * factor, "Price.per")
                    for per in pers
                )
                bounds = tuple(
                    None
                    if bound is None
                    else decimal_of_fraction(Fraction(bound) * factor, "Tier.up_to")
                    for bound in bounds
                )
            if granularity is not None:
                grain = granularity.bind(canonical, price_unit)
        elif granularity is not None:
            own = UNITS.get(prices[0].unit) if prices[0].unit else None
            grain = granularity.bind(own, own)
        # dynamic-attr: frozen dataclass — __post_init__ sets its own resolved plan
        object.__setattr__(self, "_unit", unit)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_scale", scale)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_grain", grain)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_bounds", bounds)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(self, "_pers", pers)

    def _validate_shape(self) -> None:
        if (self.price is None) == (not self.tiers):
            raise ValueError(
                f"RateCardEntry({self.meter}, {self.dimension}) needs exactly "
                f"one of price or tiers"
            )
        if self.tiers:
            tiers = tuple(self.tiers)
            bound = _ZERO
            for i, tier in enumerate(tiers):
                if tier.up_to is None:
                    if i != len(tiers) - 1:
                        raise ValueError("an unbounded tier must be the last tier")
                    continue
                if tier.up_to <= bound:
                    raise ValueError(
                        f"tier bounds must strictly increase: {tier.up_to} after {bound}"
                    )
                bound = tier.up_to
            # dynamic-attr: RateCardEntry is a frozen dataclass — object.__setattr__ is the only way __post_init__ can freeze its own tiers into a tuple
            object.__setattr__(self, "tiers", tiers)
        for name in ("effective_from", "effective_until"):
            value = (
                self.effective_from
                if name == "effective_from"
                else self.effective_until
            )
            if value is not None and value.tzinfo is None:
                raise ValueError(f"RateCardEntry.{name} must be timezone-aware (UTC)")
        if (
            self.effective_from is not None
            and self.effective_until is not None
            and self.effective_until <= self.effective_from
        ):
            raise ValueError("effective_until must be after effective_from")

    def covers(self, at: datetime) -> bool:
        """Whether this entry is in force at ``at`` (UTC)."""
        if self.effective_from is not None and at < self.effective_from:
            return False
        return not (self.effective_until is not None and at >= self.effective_until)

    def billable(self, quantity: Decimal) -> Decimal:
        """The quantity this entry bills for a measured ``quantity``: the
        granularity applied, exactly, in the quantity's own units."""
        q = _to_decimal(quantity, "quantity")
        if self._grain is None:
            return q
        return self._grain.apply(q)

    def amount_for(self, quantity: Decimal) -> Decimal:
        """Exact cost of a measured ``quantity`` under this entry's price or
        tiers, after its granularity.

        ``quantity`` is in the metric's canonical unit for a metric-bound
        entry, and in the price's own unit otherwise.
        """
        return self._amount(self.billable(quantity))

    def _amount(self, q: Decimal) -> Decimal:
        """Exact cost of an already-billable quantity (the quantity's units)."""
        context = pricing_context()
        if self.price is not None:
            return context.divide(context.multiply(self.price.amount, q), self._pers[0])
        if self.mode is TierMode.VOLUME:
            band = self._band_index(q)
            return context.divide(
                context.multiply(self.tiers[band].price.amount, q), self._pers[band]
            )
        # Every step in the pricing context, the band widths too: a bound or a
        # quantity may carry more digits than the thread's default 28, and a
        # width taken with `-` rounded there billed a band short (or long).
        total = _ZERO
        lower = _ZERO
        for index, tier in enumerate(self.tiers):
            if q <= lower:
                break
            bound = self._bounds[index]
            upper = q if bound is None else min(bound, q)
            width = context.subtract(upper, lower)
            total = context.add(
                total,
                context.divide(
                    context.multiply(tier.price.amount, width), self._pers[index]
                ),
            )
            lower = upper
        if lower < q:
            # Bounded tiers that do not reach the quantity: the last band's rate
            # carries the remainder rather than billing it at zero.
            width = context.subtract(q, lower)
            total = context.add(
                total,
                context.divide(
                    context.multiply(self.tiers[-1].price.amount, width),
                    self._pers[-1],
                ),
            )
        return total

    def unit_price_at(self, quantity: Decimal) -> Decimal:
        """The rate applied at ``quantity`` — the flat unit price, or the unit
        price of the band ``quantity`` lands in — per ONE unit of the rated
        quantity (the canonical unit for a metric-bound entry)."""
        if self.price is not None:
            return pricing_context().divide(self.price.amount, self._pers[0])
        band = self._band_index(_to_decimal(quantity, "quantity"))
        return pricing_context().divide(self.tiers[band].price.amount, self._pers[band])

    def _band_index(self, quantity: Decimal) -> int:
        for index, bound in enumerate(self._bounds):
            if bound is None or quantity <= bound:
                return index
        return len(self._bounds) - 1

    def _band_for(self, quantity: Decimal) -> Tier:
        return self.tiers[self._band_index(quantity)]


@dataclass(frozen=True, slots=True)
class RateCard:
    """An immutable set of :class:`RateCardEntry`, priced in one currency.

    ``currency`` is an ISO 4217 code the currency authority knows
    (:func:`~hyperdjango.currency.currency_of`); any other is refused by name
    at construction.

    Lookups pick the entry in force at the given instant; when several cover it,
    the one with the latest ``effective_from`` wins, so a newer price simply
    shadows an open-ended older one.
    """

    entries: tuple[RateCardEntry, ...] | Iterable[RateCardEntry] = ()
    currency: str = "USD"
    # Each (meter, dimension)'s entries in declaration order, keyed meter then
    # dimension, and whether any entry is effective-dated: a lookup reads its
    # candidates rather than scanning the card, and an undated card needs no
    # clock at all.
    _by_meter: dict[str, dict[str, tuple[RateCardEntry, ...]]] = field(
        init=False, repr=False, compare=False
    )
    _dated: bool = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # The card's currency is one the currency authority knows, held as the
        # authority's own (pinned) code string.
        # dynamic-attr: RateCard is a frozen dataclass — object.__setattr__ is the only way __post_init__ can normalize its own currency
        object.__setattr__(self, "currency", currency_of(self.currency).code)
        entries = tuple(self.entries)
        by_meter: dict[str, dict[str, list[RateCardEntry]]] = {}
        for entry in entries:
            by_meter.setdefault(entry.meter, {}).setdefault(entry.dimension, []).append(
                entry
            )
        # dynamic-attr: RateCard is a frozen dataclass — object.__setattr__ is the only way __post_init__ can freeze its own entries into a tuple
        object.__setattr__(self, "entries", entries)
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(
            self,
            "_by_meter",
            {
                meter: {
                    dimension: tuple(found) for dimension, found in dimensions.items()
                }
                for meter, dimensions in by_meter.items()
            },
        )
        # dynamic-attr: frozen dataclass — see above
        object.__setattr__(
            self,
            "_dated",
            any(
                entry.effective_from is not None or entry.effective_until is not None
                for entry in entries
            ),
        )

    def entry_for(
        self, meter: str, dimension: str, at: datetime | None = None
    ) -> RateCardEntry | None:
        """The entry in force for ``(meter, dimension)`` at ``at`` (now when
        ``None``), or None."""
        if at is not None and at.tzinfo is None:
            raise ValueError("`at` must be timezone-aware (UTC)")
        dimensions = self._by_meter.get(meter)
        candidates = None if dimensions is None else dimensions.get(dimension)
        if candidates is None:
            return None
        if not self._dated:
            # Every entry is in force at every instant, and of several the
            # first declared wins (none has an effective_from to beat it).
            return candidates[0]
        when = at if at is not None else utc_now()
        best: RateCardEntry | None = None
        for entry in candidates:
            if not entry.covers(when):
                continue
            if best is None:
                best = entry
                continue
            if entry.effective_from is None:
                continue
            if (
                best.effective_from is None
                or entry.effective_from > best.effective_from
            ):
                best = entry
        return best

    def price_for(
        self, meter: str, dimension: str, at: datetime | None = None
    ) -> Price | None:
        """The flat :class:`Price` in force, or ``None``.

        A tiered entry has no single price; use :meth:`entry_for` and
        :meth:`RateCardEntry.amount_for` for those.
        """
        entry = self.entry_for(meter, dimension, at)
        if entry is None:
            return None
        return entry.price

    def amount_for(
        self,
        meter: str,
        dimension: str,
        quantity: Decimal,
        at: datetime | None = None,
    ) -> Decimal | None:
        """Exact cost of ``quantity``, flat or tiered, or ``None`` when unpriced."""
        entry = self.entry_for(meter, dimension, at)
        if entry is None:
            return None
        return entry.amount_for(quantity)


# ── Charges ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class Charge:
    """One priced line: a quantity of one dimension over one period.

    ``amount`` is exact and unrounded — the value to store. Rounding for a bill
    or a screen happens at the edge, via :func:`round_for_display`.

    ``quantity`` is the BILLED quantity — after the price's granularity — in
    ``unit``: the metric's canonical unit for a metric-bound entry (``"s"``,
    ``"tokens"``), ``""`` when the entry prices a quantity in the price's own
    unit. ``measured`` is the quantity before the granularity (``None`` when
    the price has none, so it equals ``quantity``). ``scale`` is how many
    ``unit`` s one unit of the price is (3600 for a per-hour price rated in
    seconds; ``None`` for 1), so :attr:`unit_price` is per ``unit`` and
    ``quantity * unit_price`` is ``amount``.

    Built per rated dimension of every cost a request asks for, so the
    constructor is written rather than generated: a generated frozen
    constructor reads ``object.__setattr__`` from a closure cell every
    constructing thread shares (``tests/test_hot_dataclass_shape.py``).
    """

    meter: str
    dimension: str
    account_id: str
    quantity: Decimal
    price: Price
    amount: Decimal
    period_start: datetime | None
    period_end: datetime | None
    currency: str
    unit: str
    measured: Decimal | None
    scale: Decimal | None

    def __init__(
        self,
        meter: str,
        dimension: str,
        account_id: str,
        quantity: Decimal,
        price: Price,
        amount: Decimal,
        period_start: datetime | None,
        period_end: datetime | None,
        currency: str,
        unit: str = "",
        measured: Decimal | None = None,
        scale: Decimal | None = None,
    ) -> None:
        object_setattr(self, "meter", meter)
        object_setattr(self, "dimension", dimension)
        object_setattr(self, "account_id", account_id)
        object_setattr(self, "quantity", quantity)
        object_setattr(self, "price", price)
        object_setattr(self, "amount", amount)
        object_setattr(self, "period_start", period_start)
        object_setattr(self, "period_end", period_end)
        object_setattr(self, "currency", currency)
        object_setattr(self, "unit", unit)
        object_setattr(self, "measured", measured)
        object_setattr(self, "scale", scale)

    @property
    def unit_price(self) -> Decimal:
        """The rate this line was billed at, per one ``unit`` of ``quantity``."""
        if self.scale is None:
            return self.price.unit_price
        context = pricing_context()
        return context.divide(
            self.price.amount, context.multiply(self.price.per, self.scale)
        )


# ── Rating ────────────────────────────────────────────────────────────────

_Triple = tuple[str, str, object]


def _report_rows(
    source: object,
) -> tuple[list[_Triple], str, datetime | None, datetime | None]:
    """Normalize a report / result / triples into ``(meter, dimension, quantity)``."""
    # A UsageReport carries meter, account and period; duck-typing is avoided in
    # favor of the real dataclasses.
    if isinstance(source, UsageReport):
        rows: list[_Triple] = [
            (source.meter_name, name, agg.exact_sum)
            for name, agg in source.dimensions.items()
        ]
        return rows, source.account_id, source.start, source.end
    if isinstance(source, AggregateResult):
        raise ValueError(
            "a bare AggregateResult has no meter or account; pass the UsageReport "
            "it came from, or (meter, dimension, quantity) triples"
        )
    return [(str(m), str(d), q) for m, d, q in source], "", None, None


def rate(
    source: UsageReport | Sequence[_Triple],
    card: RateCard,
    *,
    currency: str,
    account_id: str = "",
    at: datetime | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
) -> list[Charge]:
    """Turn usage into :class:`Charge` lines with exact, unrounded amounts.

    ``source`` is a :class:`hyperdjango.metering.UsageReport` (its meter,
    account and period are used) or an iterable of
    ``(meter, dimension, quantity)`` triples. Dimensions the card does not
    price are skipped: an unpriced meter is free, not an error, so adding a
    meter never breaks billing for an account whose card predates it.

    ``currency`` must match the card's currency — one rating call never mixes
    currencies.

    A metric-bound entry (``RateCardEntry(..., metric=)``) rates the row's
    quantity as the metric's canonical quantity, converted exactly into the
    price's unit, and refuses a ``float`` quantity by name. A price's
    granularity is applied to EACH ROW's quantity: rate one request's usage
    and it is per request. A :class:`~hyperdjango.metering.UsageReport` is a
    period aggregate, so rating one against a granularity of scope ``USE``
    ("per started second of each request") is refused, naming the entry —
    rounding a month's sum is not what that price says.
    """
    if currency != card.currency:
        raise ValueError(
            f"currency {currency!r} does not match rate card currency {card.currency!r}"
        )
    rows, report_account, start, end = _report_rows(source)
    return _rate_rows(
        rows,
        card,
        currency=currency,
        account=account_id or report_account,
        at=at,
        period_start=period_start if period_start is not None else start,
        period_end=period_end if period_end is not None else end,
        aggregate=isinstance(source, UsageReport),
    )


def _rate_rows(
    rows: Iterable[_Triple],
    card: RateCard,
    *,
    currency: str,
    account: str,
    at: datetime | None,
    period_start: datetime | None,
    period_end: datetime | None,
    aggregate: bool,
) -> list[Charge]:
    """:func:`rate` over normalized rows; ``aggregate`` says they are a
    period's sums rather than one use's quantities. ``currency`` is the
    card's, checked by the caller."""
    # Only a card with effective dates asks the clock, and once per rating so
    # every row is priced at the same instant; an undated card prices every
    # row the same at any instant.
    when = at if at is not None else period_start
    if when is None and card._dated:  # noqa: SLF001 — same module
        when = utc_now()

    charges: list[Charge] = []
    for meter, dimension, raw_quantity in rows:
        entry = card.entry_for(meter, dimension, when)
        if entry is None:
            continue
        # An exact finite Decimal is used as it is; anything else is coerced,
        # and only then is the refusal's wording built.
        if isinstance(raw_quantity, Decimal) and raw_quantity.is_finite():
            quantity = raw_quantity
        elif entry.metric and isinstance(raw_quantity, float):
            raise InexactQuantity(
                f"quantity for {meter}.{dimension} is a float ({raw_quantity!r}); "
                f"metric {entry.metric!r} is rated from exact canonical quantities"
            )
        else:
            quantity = _to_decimal(raw_quantity, f"quantity for {meter}.{dimension}")
        grain = entry._grain  # noqa: SLF001 — same module
        if grain is None:
            billed = quantity
            measured = None
        else:
            if aggregate and grain.scope is GranularityScope.USE:
                raise ValueError(
                    f"{meter}.{dimension} is priced with a per-use granularity "
                    f"(every {grain.increment} {entry._unit or 'unit'}, rounded "  # noqa: SLF001 — same module
                    f"{grain.rounding.value}); a UsageReport is a period's "
                    f"aggregate and cannot be rounded per use — rate each use, or "
                    f"give the price a GranularityScope.PERIOD granularity"
                )
            billed = grain.apply(quantity)
            measured = quantity
        amount = entry._amount(billed)  # noqa: SLF001 — same module
        priced_at = (
            entry.price if entry.price is not None else entry._band_for(billed).price  # noqa: SLF001 — same module
        )
        charges.append(
            Charge(
                meter,
                dimension,
                account,
                billed,
                priced_at,
                amount,
                period_start,
                period_end,
                currency,
                entry._unit,  # noqa: SLF001 — same module
                measured,
                entry._scale,  # noqa: SLF001 — same module
            )
        )
    return charges


def total(items: Iterable[Charge | Decimal]) -> Decimal:
    """Sum charge amounts (or bare amounts) exactly, under :data:`PRICING_CONTEXT`.

    The ONLY correct way to add amounts from this module. Python's ``+`` on
    ``Decimal`` runs in the thread's *default* context, which carries 28
    significant digits: a per-token charge summed with a per-million charge
    can exceed that and lose its trailing digits silently — the exact loss the
    module exists to prevent. This helper adds under the 50-digit pricing
    context so the sum of two ratings equals the rating of their sum.

    A ``Charge`` contributes its ``amount``; a ``Decimal`` contributes itself.
    An empty input totals to ``Decimal(0)``.

    Charges in two different currencies are REFUSED, naming both, because there
    is no exchange rate in this module and a number that is part euros and part
    dollars is not a total of anything. :func:`rate` makes the same refusal at
    the other end of the pipeline — one rating call never mixes currencies — and
    this is that rule at the point where lines from separate rating calls meet.
    A caller holding charges in several currencies owns the grouping and totals
    each group::

        for code in {charge.currency for charge in charges}:
            due[code] = total([c for c in charges if c.currency == code])

    A bare ``Decimal`` carries no currency and is summed into whatever the
    ``Charge`` items declare; passing amounts stripped of their currency is how
    a caller says it has already checked.
    """
    context = pricing_context()
    running = _ZERO
    currency = ""
    for item in items:
        if isinstance(item, Charge):
            if currency and item.currency != currency:
                raise ValueError(
                    f"cannot total charges in different currencies: "
                    f"{currency!r} and {item.currency!r}"
                )
            currency = item.currency
            value = item.amount
        else:
            value = _to_decimal(item, "amount")
        running = context.add(running, value)
    return running


def _round_fraction_half_even(value: Fraction, places: int) -> Decimal:
    """``value`` to ``places`` decimal places, half-even, in integers: the
    quotient of ``numerator · 10^places`` by the denominator (floored, so a
    negative value rounds the same way), moved up when the remainder is past
    half, or exactly half and the quotient odd. Exact: no digit is lost
    before the one rounding."""
    scaled, remainder = divmod(value.numerator * 10**places, value.denominator)
    twice = 2 * remainder
    if twice > value.denominator or (twice == value.denominator and scaled % 2):
        scaled += 1
    # From text, never through a context: every digit of the integer is kept.
    return Decimal(f"{scaled}E-{places}")


def round_for_display(amount: Decimal | Fraction, places: Currency | int) -> Decimal:
    """Round ``amount`` for presentation: to a currency's minor units, or to
    a stated number of places.

    ``amount`` may be an exact :class:`~fractions.Fraction` — a price or a
    rate computed as a ratio of exact sums (a unit price over billed
    quantities, errors over attempts). It is rounded from the ratio itself,
    in integers: dividing it in a decimal context first would round once at
    the context's precision and again here, and a ratio within 10^-50 of a
    display tie would then round the wrong way.

    THE ONLY rounding function in this module, and the only place a money value
    loses digits. Call it when rendering an invoice line, a dashboard figure or
    a payment-processor request — never before storing a charge, and never
    between two arithmetic steps (rounding twice compounds the error).

    Uses ROUND_HALF_EVEN (banker's rounding): it is unbiased over many lines,
    so a long invoice's rounded total does not drift upward the way
    ROUND_HALF_UP makes it.

    ``places`` is a :class:`~hyperdjango.currency.Currency` for an amount in
    that currency: it rounds to the currency's own minor units from the
    currency authority — 2 for USD/EUR, 0 for JPY, 3 for KWD — so a caller
    that knows the currency never states a number of places, and nothing
    assumes a currency has two. An ``int`` is a number of places, for a figure
    that is not an amount in a currency (a rate per day shown to four places).

    Every finite amount rounds, with no upper bound. ``Decimal.quantize``
    refuses when the *result* would carry more significant digits than the
    context allows, and it reads the thread's default context, which carries 28
    — so under the thread default a modest 1e26 invoice total threw
    ``InvalidOperation`` instead of rounding, and under this module's own
    50-digit context a total near 1e48 still would. Neither bound describes
    anything real: the quantized value is exactly representable, it is only the
    context that declines to write it down. The precision is therefore taken
    from the value itself — the digits it already has — and floored at
    :data:`PRICING_PRECISION` so the common case reuses
    :data:`PRICING_CONTEXT` and allocates nothing.
    """
    if isinstance(places, Currency):
        minor_units = places.minor_units
    elif isinstance(places, bool) or not isinstance(places, int):
        raise TypeError(
            "round_for_display places must be a Currency or an int, got "
            f"{type(places).__name__} {places!r}"
        )
    elif places < 0:
        raise ValueError(f"places must be non-negative, got {places}")
    else:
        minor_units = places
    if isinstance(amount, Fraction):
        return _round_fraction_half_even(amount, minor_units)
    d = _to_decimal(amount, "amount")
    # adjusted() is the exponent of the leading digit, so this is the digit
    # count of the quantized result: integer digits plus the minor units.
    needed = d.adjusted() + 1 + minor_units
    context = (
        pricing_context()
        if needed <= PRICING_PRECISION
        else Context(prec=needed, rounding=ROUND_HALF_EVEN)
    )
    return context.quantize(d, _quantum(minor_units))


# ── Presentation ──────────────────────────────────────────────────────────


def quantity(value: Decimal | float | int) -> Decimal:
    """A metered quantity as the exact Decimal a receipt quotes.

    A count reaches pricing in whatever scale its source kept: a single event
    reports ``1000``, a month's aggregate arrives as ``1000.0`` from a float or
    ``1000.000000000000000000`` from a ``NUMERIC`` column. They are one number,
    and a receipt and a monthly report must quote it one way — so an integral
    value is rendered as the integer it is, and any other value keeps its exact
    digits with no trailing zeros. The value never changes, only its scale, so
    an amount rated from the result equals one rated from the input.
    """
    exact = _to_decimal(value, "quantity")
    integral = exact.to_integral_value()
    if exact == integral:
        return integral
    return exact.normalize(pricing_context())


@dataclass(frozen=True, slots=True, init=False)
class CostLine:
    """One priced dimension of a :class:`CostSummary`, every figure exact.
    Built per line of every cost a request asks for, so the constructor is
    written (see :class:`Charge`)."""

    dimension: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal

    def __init__(
        self, dimension: str, quantity: Decimal, unit_price: Decimal, amount: Decimal
    ) -> None:
        object_setattr(self, "dimension", dimension)
        object_setattr(self, "quantity", quantity)
        object_setattr(self, "unit_price", unit_price)
        object_setattr(self, "amount", amount)

    def to_json(self) -> dict[str, str]:
        """Every figure as its exact decimal string: a client that parses one
        back into a ``Decimal`` gets the number the server computed."""
        return {
            "dimension": self.dimension,
            "quantity": str(self.quantity),
            "unit_price": str(self.unit_price),
            "amount": str(self.amount),
        }


@dataclass(frozen=True, slots=True)
class CostSummary:
    """What some usage costs, as it is reported: exact first, rounded second.

    ``amount`` is the exact, unrounded total — 0.20 per million tokens is
    0.0000002 per token, which no minor-unit integer can hold — and
    ``display`` is the same total through :func:`round_for_display`, once, for
    a screen. The per-line amounts are exact for the same reason.

    One per cost a request asks for, so the constructor is written (see
    :class:`Charge`).
    """

    currency: str
    amount: Decimal
    display: Decimal
    lines: tuple[CostLine, ...]

    def __init__(
        self,
        currency: str,
        amount: Decimal,
        display: Decimal,
        lines: tuple[CostLine, ...],
    ) -> None:
        object_setattr(self, "currency", currency)
        object_setattr(self, "amount", amount)
        object_setattr(self, "display", display)
        object_setattr(self, "lines", lines)

    def to_json(self) -> dict[str, str | list[dict[str, str]]]:
        return {
            "currency": self.currency,
            "amount": str(self.amount),
            "display": str(self.display),
            "lines": [line.to_json() for line in self.lines],
        }


def summarize_cost(charges: Sequence[Charge], *, currency: str) -> CostSummary:
    """Present rated charges: their exact total, its display rounding, and a
    line per charge.

    ``currency`` is an ISO 4217 code the currency authority knows
    (:func:`~hyperdjango.currency.currency_of`, refused by name otherwise);
    the display total is rounded to its minor units. A charge in another
    currency is refused, naming both.
    """
    unit = currency_of(currency)
    for charge in charges:
        if charge.currency != currency:
            raise ValueError(
                f"a {charge.currency!r} charge cannot be summarized in {currency!r}"
            )
    grand = total(charges)
    return CostSummary(
        currency=currency,
        amount=grand,
        display=round_for_display(grand, unit),
        lines=tuple(
            CostLine(
                dimension=charge.dimension,
                quantity=quantity(charge.quantity),
                unit_price=charge.unit_price,
                amount=charge.amount,
            )
            for charge in charges
        ),
    )


@dataclass(frozen=True, slots=True)
class PriceList:
    """A rate card, ready to quote: what a service costs usage against.

    How the card's currency is shown comes from the currency authority (its
    :attr:`currency`'s minor units), never from the caller.
    """

    card: RateCard

    @property
    def currency(self) -> Currency:
        """The card's currency, from the currency authority."""
        return currency_of(self.card.currency)

    def cost(self, usage: UsageReport | Sequence[_Triple]) -> CostSummary:
        """What ``usage`` costs under this card, presented.

        ``usage`` is a metering :class:`~hyperdjango.metering.UsageReport` —
        each dimension priced from its exact database sum — or
        ``(meter, dimension, quantity)`` triples. Every quantity goes through
        :func:`quantity` first, so a report read from a ``NUMERIC`` column and
        a receipt computed from an ``int`` quote the same line the same way.
        Unpriced dimensions cost nothing and are left out.
        """
        if isinstance(usage, UsageReport):
            triples: list[_Triple] = [
                (usage.meter_name, name, quantity(agg.exact_sum))
                for name, agg in usage.dimensions.items()
            ]
            charges = _rate_rows(
                triples,
                self.card,
                currency=self.card.currency,
                account=usage.account_id,
                at=None,
                period_start=usage.start,
                period_end=usage.end,
                aggregate=True,
            )
        else:
            charges = _rate_rows(
                [(meter, dim, quantity(value)) for meter, dim, value in usage],
                self.card,
                currency=self.card.currency,
                account="",
                at=None,
                period_start=None,
                period_end=None,
                aggregate=False,
            )
        return summarize_cost(charges, currency=self.card.currency)


def quantize_for_ledger(amount: Decimal) -> Decimal:
    """Bring an exact amount to the scale the charge ledger's columns hold.

    THE storage-boundary policy, in one place: half-even
    (:data:`decimal.ROUND_HALF_EVEN`, the same unbiased mode
    :func:`round_for_display` uses) at :data:`LEDGER_SCALE` decimal places,
    which is the scale every numeric column of :class:`ChargeRecord` declares.
    :meth:`ChargeRecord.from_charge` applies it to ``quantity``, ``unit_price``
    and ``amount`` alike, so one row's three numbers are all at one scale and a
    rating whose unit price does not terminate can be stored at all — before
    this existed, a price of 1.00 per 3 units produced a 50-digit amount that
    the ledger's own columns refused, and the pricing authority could not
    persist its own output.

    What it costs is stated rather than hidden: below 1e-18 per unit there is
    no ledger column to hold the value, so a rate that fine quantizes toward
    zero. The :class:`Charge` it came from still carries every digit.

    An amount too large for the columns' integer digits is refused here, naming
    the bound, rather than surfacing later as a ``NUMERIC`` overflow from
    PostgreSQL or an ``InvalidOperation`` from the quantize itself.
    """
    d = _to_decimal(amount, "amount")
    integer_digits = LEDGER_DIGITS - LEDGER_SCALE
    if d.adjusted() >= integer_digits:
        raise ValueError(
            f"amount {d} exceeds the charge ledger's {integer_digits} integer "
            f"digits (NUMERIC({LEDGER_DIGITS}, {LEDGER_SCALE}))"
        )
    return pricing_context().quantize(d, _LEDGER_EXPONENT)


# ── Persistence ───────────────────────────────────────────────────────────


class ChargeKind(Enum):
    """What a ledger line is.

    ``PERIOD``: the charge a period close computed for a window. ``ADJUSTMENT``:
    a correction to it — usage that arrived for the window after it was
    closed, or a metering correction (``MeterEngine.correct``) that raised or
    lowered it, billed as the difference between what the usage now rates to
    and what the window's lines already say (negative for a lowering). The ledger is append-only, so a
    window's bill is the sum of its PERIOD line and every ADJUSTMENT after it.
    """

    PERIOD = "period"
    ADJUSTMENT = "adjustment"


class ChargeRecord(TimestampMixin, Model):
    """A stored charge line — the ledger services bind to for cost display.

    Every numeric column is ``NUMERIC(LEDGER_DIGITS, LEDGER_SCALE)``: ``amount``
    through the ``NUMERIC``-backed :class:`hyperdjango.fields.MoneyField`,
    ``quantity`` and ``unit_price`` through plain ``Decimal`` columns of the
    same precision, all three declared from the same two constants as the
    quantization that writes them. The row's ``currency`` column is
    authoritative for the amount; the field's own currency exists only so the
    field can validate and represent a value.

    ``amount`` allows negatives: a ledger records credits, refunds and
    adjustments as negative lines rather than as a parallel table with its own
    sign convention.

    The ledger is append-only at the database tier, which is what makes that
    correction discipline true rather than merely intended: ``Meta.append_only``
    puts a trigger on the table that refuses UPDATE and DELETE, from the ORM,
    from a stray ``.update()``, and from a hand SQL session alike. A charge that
    was wrong is corrected by a new line, and the history of what was billed
    cannot be rewritten afterwards. ``created_at`` and ``updated_at`` come from
    :class:`~hyperdjango.mixins.TimestampMixin` like every other model's, so a
    bulk-created row is stamped by the same code path as a saved one; on a table
    that never updates, the two columns stay equal for the life of the row.
    """

    class Meta:
        table = "hyper_charges"
        # Charge lines are written by the billing period close only.
        write_authority = "hyperdjango.billing"
        append_only = True
        indexes = [
            Index(fields=("account_id", "-period_start")),
            Index(fields=("meter", "dimension", "-period_start")),
            Index(fields=("idempotency_key",), unique=True),
        ]
        # One account's PERIOD lines for one priced dimension never overlap in
        # time: two of them would bill the overlap twice. The close refuses an
        # overlapping window before it writes; this holds it for every writer.
        # Adjustment lines share their window's span by design, and a line with
        # no window (a credit, a one-off charge) bills no period; both are
        # outside the rule.
        constraints = [
            Exclude(
                "hyper_charges_one_period",
                expressions=[
                    ("account_id", "="),
                    ("meter", "="),
                    ("dimension", "="),
                    (TsTzRange("period_start", "period_end"), "&&"),
                ],
                condition=Q(
                    kind="period",
                    period_start__isnull=False,
                    period_end__isnull=False,
                ),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    account_id: str = Field(index=True)
    meter: str = Field()
    dimension: str = Field()
    quantity: Decimal = Field(
        default=_ZERO, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    unit_price: Decimal = Field(
        default=_ZERO, max_digits=LEDGER_DIGITS, decimal_places=LEDGER_SCALE
    )
    amount: Decimal = create_field(
        MoneyField(
            max_digits=LEDGER_DIGITS,
            decimal_places=LEDGER_SCALE,
            allow_negative=True,
        ),
        default=_ZERO,
    )
    # Every write names a currency the currency authority knows.
    currency: str = create_field(CurrencyField(), default="USD")
    period_start: datetime | None = Field(default=None)
    period_end: datetime | None = Field(default=None)
    idempotency_key: str | None = Field(default=None)
    kind: ChargeKind = Field(default=ChargeKind.PERIOD)
    # True when the line bills the account's whole subtree (a rollup close):
    # every descendant's usage in the window is on it, so no descendant's own
    # close may bill that window again, and this account's close may not be
    # a rollup while a descendant's window is billed on its own.
    covers_subtree: bool = Field(default=False)

    @classmethod
    def from_charge(
        cls,
        charge: Charge,
        *,
        idempotency_key: str | None = None,
        covers_subtree: bool = False,
    ) -> ChargeRecord:
        """Build an unsaved row from a :class:`Charge`, at the ledger's scale.

        This is the boundary where an exact amount becomes a stored one, so it
        is where :func:`quantize_for_ledger` applies — to all three numeric
        columns, so the row is internally consistent. The ``charge`` keeps its
        exact values; a caller that needs more resolution than the ledger holds
        keeps the :class:`Charge`.
        """
        return cls(
            account_id=charge.account_id,
            meter=charge.meter,
            dimension=charge.dimension,
            quantity=quantize_for_ledger(charge.quantity),
            unit_price=quantize_for_ledger(charge.unit_price),
            amount=quantize_for_ledger(charge.amount),
            currency=charge.currency,
            period_start=charge.period_start,
            period_end=charge.period_end,
            idempotency_key=idempotency_key,
            covers_subtree=covers_subtree,
        )


async def ensure_pricing_tables(db=None) -> None:
    """Create the charge ledger table and its indexes. Safe to call repeatedly.

    A ledger created before the table gained a column or its exclusion
    constraint is brought forward additively by the same repair ``hyper
    setup`` runs; adding the constraint over rows that already overlap is
    refused, naming them, rather than silently skipped.
    """
    await provision_tables(db if db is not None else get_db(), [ChargeRecord])


# Every cost builds Charges, CostLines and a CostSummary and reads a price
# list's Prices, entries and card, from every request thread: pinned with their
# MROs and descriptors (hyperdjango.immortal.pin_class).
for _priced in (
    Price,
    Tier,
    TierMode,
    RateCardEntry,
    RateCard,
    Charge,
    CostLine,
    CostSummary,
    PriceList,
):
    pin_class(_priced)
# The constants a cost reads per call. PRICING_CONTEXT is only ever copied
# (pricing_context), but it is pinned all the same: it is read by name by
# every caller that wants its precision, and until this module pinned it the
# only pin it had came from importing hyperdjango.accrual — a process that
# priced without accrual (the marketplace) read it as an ordinary object.
pin_constants(
    globals(), ("PRICING_CONTEXT", "_ZERO", "_ONE", "_LEDGER_EXPONENT", "_QUANTA")
)
