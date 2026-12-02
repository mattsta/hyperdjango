"""Normalized price metrics: what traffic actually cost, computed when read.

A rollup row stores exact SUMS only (:class:`~services.marketplace.rollups.Measures`):
the amount the customer was charged, per metric and in all, the list amount
before discounts, the billed quantity per metric, the rated requests, the
tokens and characters the attempts reported, the request-cost sketch. Every
price here is a RATIO of those sums, computed at read time on whatever
cells and buckets the reader merged (``analytics_read.group_rows``), so
regrouping stays exact — a stored ratio could not be merged.

**Money over billed quantities only.** Every price divides the ledger's
money by the ledger's OWN billed quantities (``qty_by_dim``: the quantity of
each charged line, reversals netted) — never by the tokens or characters
the attempts reported. Those are the router's telemetry: they count failed
attempts and retries, arrive before the rating (or without one), and would
make a price out of two sources that disagree. The attempts' tokens stay
for the usage and mix figures a reader shows beside the prices. A card never
prices a sum and one of its parts (``tokens_out`` beside
``reasoning_tokens``, :func:`services.marketplace.market.metric_parts`), so
summing the billed quantity of every code of one dimension counts each
billed unit once. Every value is an exact
:class:`~fractions.Fraction` in the cell's currency (a cell is one
currency; nothing here mixes two), ``None`` where the quantity it divides by
is zero — never 0, never infinity. :func:`as_decimal` rounds one for
display (``pricing.round_for_display``, half-even, once).

Per-unit prices are per the metric's DISPLAY unit — its dimension's
``display_unit`` in the platform units authority
(:func:`hyperdjango.units.display_unit_of`): per 1 000 000 for a token
metric, per 1 000 for a character metric, per canonical unit where the
dimension names none (a second, an image). The dimension comes from the
platform's metric catalog; nothing here keeps its own table of them.

    effective_price(m, d)   amount_by_dim[d] / qty_by_dim[d]      (paid, after
                            modifiers, before tax)
    list_price(m, d)        list_by_dim[d] / qty_by_dim[d]
    all_in_per_million(m)   amount_customer / billed tokens × 1e6
    blended(m, w)           Σ w_c · P_c / Σ w_c over the four token
                            components (uncached input, cache read, cache
                            write, output); THREE_TO_ONE = (3, 0, 0, 1) — the
                            public convention — or own_mix(m), the cell's own
                            billed token mix. A component with no traffic
                            takes the caller's fallback (a card's list price)
                            and is named in ``estimated``; with none the
                            blend is ``None``
    average_request_cost(m) amount_customer / rated_requests, and
                            request_cost_quantiles from the cost sketch
    size_normalized_price   amount_customer / (billed input + k · billed
                            output) × 1e6, k = list output / list input
                            price — per million input-equivalent tokens
    effective_input_price   Σ input-component amounts / billed input × 1e6
                            — what a million prompt tokens cost at this
                            cell's cache hit ratio
    cache_savings(m)        billed cache reads × (list input − list cache
                            read) per token — money the cache saved
    per_1k_characters(m)    amount_customer / billed characters × 1e3 —
                            ``None`` for traffic no card billed by the
                            character

Read-only: nothing here writes, and the money path (rating, settlement,
reports, periods, issues) never imports it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from hyperdjango.currency import currency_of
from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class
from hyperdjango.metrics_catalog import METRICS
from hyperdjango.pricing import round_for_display
from hyperdjango.units import display_unit_of
from services.marketplace.rollups import Measures

_MILLION = 1_000_000
_NANO = 1_000_000_000


class PriceComponent(Enum):
    """The four token components a blended price weighs, each the catalog
    metrics a card may price it by."""

    UNCACHED_INPUT = "uncached_input"
    CACHE_READ = "cache_read"
    CACHE_WRITE = "cache_write"
    OUTPUT = "output"


COMPONENT_CODES: frozendict[PriceComponent, tuple[str, ...]] = frozendict(
    {
        # A card that prices every input token alike prices tokens_in: its price
        # is the uncached price (nothing is priced apart).
        PriceComponent.UNCACHED_INPUT: ("uncached_tokens_in", "tokens_in"),
        PriceComponent.CACHE_READ: ("cached_tokens_in",),
        PriceComponent.CACHE_WRITE: ("cache_write_tokens_in",),
        PriceComponent.OUTPUT: ("tokens_out", "content_tokens_out", "reasoning_tokens"),
    }
)

_INPUT_COMPONENTS = (
    PriceComponent.UNCACHED_INPUT,
    PriceComponent.CACHE_READ,
    PriceComponent.CACHE_WRITE,
)


def per_display_unit(code: str) -> Fraction:
    """How many canonical units a displayed price of ``code`` is per: the
    factor of its dimension's display unit, the platform units authority's
    (:func:`~hyperdjango.units.display_unit_of` — a million tokens, a
    thousand characters, one second); one for a code the catalog does not
    hold."""
    adapter = METRICS.get(code)
    return Fraction(1) if adapter is None else display_unit_of(adapter.dimension).factor


def _ratio(
    numerator: Decimal | Fraction | int, denominator: Decimal | Fraction | int
) -> Fraction | None:
    if denominator == 0:
        return None
    return Fraction(numerator) / Fraction(denominator)


def _billed(m: Measures, codes: tuple[str, ...]) -> Fraction:
    """The billed quantity of ``codes`` in the cell (the ledger's own)."""
    return sum(
        (Fraction(m.qty_by_dim.get(code, Decimal(0))) for code in codes), Fraction(0)
    )


def billed_in_dimension(m: Measures, dimension: str) -> Fraction:
    """Every billed quantity of the catalog ``dimension`` (``tokens``,
    ``characters``) in the cell: each billed unit once, since no card prices
    a sum beside one of its parts."""
    total = Fraction(0)
    for code, quantity in m.qty_by_dim.items():
        adapter = METRICS.get(code)
        if adapter is not None and adapter.dimension == dimension:
            total += Fraction(quantity)
    return total


def billed_input(m: Measures) -> Fraction:
    """The billed prompt tokens: every input component's codes."""
    return sum((_billed(m, COMPONENT_CODES[c]) for c in _INPUT_COMPONENTS), Fraction(0))


def billed_output(m: Measures) -> Fraction:
    """The billed output tokens."""
    return _billed(m, COMPONENT_CODES[PriceComponent.OUTPUT])


def effective_price(m: Measures, code: str) -> Fraction | None:
    """What was paid per display unit of ``code``: its charged amount over
    its billed quantity."""
    ratio = _ratio(
        m.amount_by_dim.get(code, Decimal(0)), m.qty_by_dim.get(code, Decimal(0))
    )
    return None if ratio is None else ratio * per_display_unit(code)


def list_price(m: Measures, code: str) -> Fraction | None:
    """The list price per display unit of ``code``, before discounts."""
    ratio = _ratio(
        m.list_by_dim.get(code, Decimal(0)), m.qty_by_dim.get(code, Decimal(0))
    )
    return None if ratio is None else ratio * per_display_unit(code)


def _component(
    m: Measures, component: PriceComponent, amounts: Mapping[str, Decimal]
) -> Fraction | None:
    """A component's price per million tokens over ``amounts`` (charged or
    list): the sum over the codes a card priced it by."""
    amount = Fraction(0)
    quantity = Fraction(0)
    for code in COMPONENT_CODES[component]:
        amount += Fraction(amounts.get(code, Decimal(0)))
        quantity += Fraction(m.qty_by_dim.get(code, Decimal(0)))
    ratio = _ratio(amount, quantity) if quantity else None
    return None if ratio is None else ratio * _MILLION


def component_price(m: Measures, component: PriceComponent) -> Fraction | None:
    """What was paid per million tokens of ``component``."""
    return _component(m, component, m.amount_by_dim)


def component_list_price(m: Measures, component: PriceComponent) -> Fraction | None:
    """The list price per million tokens of ``component``."""
    return _component(m, component, m.list_by_dim)


def list_components(
    per_canonical: Mapping[str, Fraction],
) -> dict[PriceComponent, Fraction]:
    """A card's list prices (per CANONICAL unit — per token — by metric
    code) as the four token components per million: each the first of its
    codes the card prices (``tokens_out`` before the content tokens; an
    input price for every token is the uncached price). A component the card
    prices none of is absent. What :func:`blended` takes as ``fallback``,
    and with an empty cell, a card's own blended list price."""
    out: dict[PriceComponent, Fraction] = {}
    for component, codes in COMPONENT_CODES.items():
        for code in codes:
            price = per_canonical.get(code)
            if price is not None:
                out[component] = price * _MILLION
                break
    return out


@dataclass(frozen=True, slots=True)
class MixWeights:
    """The token mix a blended price weighs its components by."""

    uncached_input: Fraction
    cache_read: Fraction
    cache_write: Fraction
    output: Fraction

    def of(self, component: PriceComponent) -> Fraction:
        if component is PriceComponent.UNCACHED_INPUT:
            return self.uncached_input
        if component is PriceComponent.CACHE_READ:
            return self.cache_read
        if component is PriceComponent.CACHE_WRITE:
            return self.cache_write
        return self.output


THREE_TO_ONE = MixWeights(Fraction(3), Fraction(0), Fraction(0), Fraction(1))
"""Input to output 3:1, the mix public benchmarks display."""


def own_mix(m: Measures) -> MixWeights:
    """The cell's own token mix, as it was billed: each component's billed
    quantity (the same requests its money is from)."""
    return MixWeights(
        _billed(m, COMPONENT_CODES[PriceComponent.UNCACHED_INPUT]),
        _billed(m, COMPONENT_CODES[PriceComponent.CACHE_READ]),
        _billed(m, COMPONENT_CODES[PriceComponent.CACHE_WRITE]),
        _billed(m, COMPONENT_CODES[PriceComponent.OUTPUT]),
    )


@dataclass(frozen=True, slots=True)
class Blended:
    """A blended price per million tokens, and the components it had to take
    from the caller's fallback (no traffic of theirs in the cell)."""

    price: Fraction | None
    estimated: tuple[PriceComponent, ...] = ()


def blended(
    m: Measures,
    weights: MixWeights,
    fallback: Mapping[PriceComponent, Fraction] | None = None,
) -> Blended:
    """``Σ w_c · P_c / Σ w_c`` over the components with a weight; a
    component the cell has no price for takes ``fallback`` (flagged), and
    with none the blend is ``None``. No weight at all is ``None``."""
    total_weight = Fraction(0)
    weighted = Fraction(0)
    estimated: list[PriceComponent] = []
    for component in PriceComponent:
        weight = weights.of(component)
        if weight == 0:
            continue
        price = component_price(m, component)
        if price is None:
            price = None if fallback is None else fallback.get(component)
            if price is None:
                return Blended(None)
            estimated.append(component)
        total_weight += weight
        weighted += weight * price
    if total_weight == 0:
        return Blended(None)
    return Blended(weighted / total_weight, tuple(estimated))


def blended_list(
    components: Mapping[PriceComponent, Fraction], weights: MixWeights
) -> Fraction | None:
    """A card's own blended LIST price per million tokens: ``Σ w_c · L_c /
    Σ w_c`` over its list components (:func:`list_components`) — no traffic
    read, so none to allocate. ``None`` when a weighted component is not
    priced by the card, or nothing is weighted."""
    total_weight = Fraction(0)
    weighted = Fraction(0)
    for component in PriceComponent:
        weight = weights.of(component)
        if weight == 0:
            continue
        price = components.get(component)
        if price is None:
            return None
        total_weight += weight
        weighted += weight * price
    return None if total_weight == 0 else weighted / total_weight


def all_in_per_million(m: Measures) -> Fraction | None:
    """Everything charged per million billed tokens in and out —
    mix-dependent."""
    ratio = _ratio(m.amount_customer, billed_in_dimension(m, "tokens"))
    return None if ratio is None else ratio * _MILLION


def average_request_cost(m: Measures) -> Fraction | None:
    """The average charge of a rated request."""
    return _ratio(m.amount_customer, m.rated_requests)


@dataclass(frozen=True, slots=True)
class CostQuantiles:
    """The request-cost distribution (each request's first rating), in the
    currency, from the cost sketch (within its relative error bound), and
    how many requests it holds."""

    p50: Fraction | None
    p90: Fraction | None
    p95: Fraction | None
    p99: Fraction | None
    count: int


def request_cost_quantiles(m: Measures) -> CostQuantiles:
    """The cell's request-cost percentiles."""
    h = m.h_request_cost

    def at(q: Fraction) -> Fraction | None:
        nanos = h.quantile(q)
        return None if nanos is None else Fraction(nanos, _NANO)

    return CostQuantiles(
        at(Fraction(1, 2)),
        at(Fraction(9, 10)),
        at(Fraction(19, 20)),
        at(Fraction(99, 100)),
        h.count,
    )


def size_normalized_price(m: Measures) -> Fraction | None:
    """Charged per million INPUT-EQUIVALENT tokens: output weighed by ``k``
    = list output price / list uncached input price, so workloads of
    different mixes compare."""
    out = component_list_price(m, PriceComponent.OUTPUT)
    inp = component_list_price(m, PriceComponent.UNCACHED_INPUT)
    if out is None or inp is None or inp == 0:
        return None
    size = billed_input(m) + (out / inp) * billed_output(m)
    if size == 0:
        return None
    return Fraction(m.amount_customer) / size * _MILLION


def effective_input_price(m: Measures) -> Fraction | None:
    """Every input charge per million prompt tokens (cached ones included):
    what a million prompt tokens cost at this cell's cache hit ratio."""
    amount = Fraction(0)
    for component in _INPUT_COMPONENTS:
        for code in COMPONENT_CODES[component]:
            amount += Fraction(m.amount_by_dim.get(code, Decimal(0)))
    ratio = _ratio(amount, billed_input(m))
    return None if ratio is None else ratio * _MILLION


def cache_savings(m: Measures) -> Fraction | None:
    """Money the cache saved: the billed cache reads at the list input price
    less what they listed at."""
    listed_input = component_list_price(m, PriceComponent.UNCACHED_INPUT)
    reads = Fraction(0)
    listed_reads = Fraction(0)
    for code in COMPONENT_CODES[PriceComponent.CACHE_READ]:
        reads += Fraction(m.qty_by_dim.get(code, Decimal(0)))
        listed_reads += Fraction(m.list_by_dim.get(code, Decimal(0)))
    if listed_input is None or reads == 0:
        return None
    return reads * listed_input / _MILLION - listed_reads


def average_cache_price(m: Measures) -> Fraction | None:
    """What was paid per million cache-read tokens."""
    return component_price(m, PriceComponent.CACHE_READ)


def per_1k_characters(m: Measures) -> Fraction | None:
    """Everything charged per thousand billed characters in and out
    (``None`` when no card billed the cell's traffic by the character)."""
    ratio = _ratio(m.amount_customer, billed_in_dimension(m, "characters"))
    return None if ratio is None else ratio * 1_000


@dataclass(frozen=True, slots=True)
class PriceMetrics:
    """Every normalized price of one merged cell, exact."""

    currency: str
    effective: dict[str, Fraction]
    listed: dict[str, Fraction]
    all_in_per_million: Fraction | None
    blended_3_1: Blended
    blended_own_mix: Blended
    average_request_cost: Fraction | None
    request_cost: CostQuantiles
    size_normalized: Fraction | None
    effective_input: Fraction | None
    cache_savings: Fraction | None
    average_cache_price: Fraction | None
    per_1k_characters: Fraction | None


def price_metrics(
    m: Measures,
    currency: str,
    fallback: Mapping[PriceComponent, Fraction] | None = None,
) -> PriceMetrics:
    """Every price of :data:`m` in ``currency`` (the cells merged into it
    must all be ``currency``'s)."""
    effective: dict[str, Fraction] = {}
    listed: dict[str, Fraction] = {}
    for code in sorted(m.qty_by_dim):
        paid = effective_price(m, code)
        if paid is not None:
            effective[code] = paid
        price = list_price(m, code)
        if price is not None:
            listed[code] = price
    return PriceMetrics(
        currency,
        effective,
        listed,
        all_in_per_million(m),
        blended(m, THREE_TO_ONE, fallback),
        blended(m, own_mix(m), fallback),
        average_request_cost(m),
        request_cost_quantiles(m),
        size_normalized_price(m),
        effective_input_price(m),
        cache_savings(m),
        average_cache_price(m),
        per_1k_characters(m),
    )


def as_decimal(value: Fraction, currency: str, extra_places: int = 0) -> Decimal:
    """``value`` for display: to the currency's minor units plus
    ``extra_places`` (a price per million shows more), half-even, once."""
    places = currency_of(currency).minor_units + extra_places
    return round_for_display(value, places)


for _cls in (MixWeights, Blended, CostQuantiles, PriceMetrics):
    pin_class(_cls)
