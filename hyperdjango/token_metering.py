"""The language-model token meter, declared once for every service that sells tokens.

A service that meters completions needs the same four things every time: a
meter whose dimensions split input from output (they are priced apart), a
``tokens`` dimension that is their sum (a plan's allowance is one number over
both halves, and a quota caps one dimension, so the capped number has to be
recorded while the request is still in flight rather than summed afterwards),
the event one completion contributes, and a rate card that prices the two
halves per million. :class:`TokenMeter` is that shape; a service states its
meter name, its prices and any extra dimensions it records beside the tokens.

``tokens`` and ``requests`` are never priced: the first is the sum of the two
priced dimensions and would bill every token twice, the second is counted for
the dashboard, not sold.

Nothing here is special-cased: the four dimensions are the
:meth:`~hyperdjango.metrics_catalog.MetricAdapter.dimension_spec` of the
built-in ``requests``, ``tokens_in``, ``tokens_out`` and ``tokens`` metric
adapters (:mod:`hyperdjango.metrics_catalog`), and the rate card's two entries
are bound to the ``tokens_in`` and ``tokens_out`` metrics, so they rate like
any other metric-bound price (:mod:`hyperdjango.units`).

Usage::

    from decimal import Decimal
    from hyperdjango.token_metering import TokenMeter

    LLM = TokenMeter("llm_usage", "Language-model usage, per organization account")
    RATE_CARD = LLM.rate_card(
        input_per_million=Decimal("0.30"),
        output_per_million=Decimal("1.50"),
        currency="USD",
    )

    await LLM.ensure(engine)
    await engine.record(LLM.name, account_id, LLM.event(tokens_in, tokens_out))
    PRICES = PriceList(RATE_CARD)
    cost = PRICES.cost(LLM.quantities(tokens_in, tokens_out)).to_json()
"""

from dataclasses import dataclass
from decimal import Decimal

from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.metrics_catalog import metric_of
from hyperdjango.pricing import Price, RateCard, RateCardEntry, quantity

REQUESTS = "requests"
"""Completions served."""

TOKENS_IN = "tokens_in"
"""Input tokens — priced separately from output."""

TOKENS_OUT = "tokens_out"
"""Output tokens — priced separately from input."""

TOKENS_TOTAL = "tokens"
"""Input plus output: the dimension a plan's token allowance caps."""

TOKEN_DIMENSIONS: tuple[DimensionSpec, ...] = tuple(
    metric_of(code).dimension_spec()
    for code in (REQUESTS, TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL)
)
"""The dimensions every token meter records, in the order a report reads."""


@dataclass(frozen=True, slots=True)
class TokenMeter:
    """One service's token meter: its name, and what it records beside tokens.

    ``extra`` dimensions (a latency gauge, say) are declared after the token
    dimensions and must be given a value in every :meth:`event`.
    """

    name: str
    description: str = "Language-model usage, per account"
    extra: tuple[DimensionSpec, ...] = ()

    def __post_init__(self) -> None:
        taken = {spec.name for spec in TOKEN_DIMENSIONS}
        for spec in self.extra:
            if spec.name in taken:
                raise ValueError(
                    f"extra dimension {spec.name!r} is already a token dimension "
                    f"or named twice"
                )
            taken.add(spec.name)

    @property
    def dimensions(self) -> tuple[DimensionSpec, ...]:
        """Every dimension of the meter: the token ones, then the extras."""
        return TOKEN_DIMENSIONS + self.extra

    async def ensure(self, engine: MeterEngine) -> None:
        """Declare the meter. Idempotent: ``define_meter`` upserts the meter and
        each dimension by name, so the server's startup and a seed against the
        same database leave exactly one definition."""
        await engine.define_meter(
            self.name, list(self.dimensions), description=self.description
        )

    def event(
        self, tokens_in: int, tokens_out: int, **extra: float
    ) -> dict[str, float]:
        """The dimension values one completion contributes.

        The one place ``tokens`` is derived from its halves, so the capped
        dimension can never disagree with the priced ones. Every extra
        dimension must be given, and nothing else may be.
        """
        declared = {spec.name for spec in self.extra}
        if set(extra) != declared:
            raise ValueError(
                f"meter {self.name!r} records extra dimensions "
                f"{sorted(declared)}, got {sorted(extra)}"
            )
        values = {
            REQUESTS: 1.0,
            TOKENS_IN: float(tokens_in),
            TOKENS_OUT: float(tokens_out),
            TOKENS_TOTAL: float(tokens_in + tokens_out),
        }
        for name, value in extra.items():
            values[name] = float(value)
        return values

    def rate_card(
        self,
        *,
        input_per_million: Decimal,
        output_per_million: Decimal,
        currency: str,
    ) -> RateCard:
        """The price list: input and output tokens per million, exact."""
        return RateCard(
            entries=(
                RateCardEntry.for_metric(
                    self.name, TOKENS_IN, Price.per_million(input_per_million, "tokens")
                ),
                RateCardEntry.for_metric(
                    self.name,
                    TOKENS_OUT,
                    Price.per_million(output_per_million, "tokens"),
                ),
            ),
            currency=currency,
        )

    def quantities(
        self, tokens_in: float, tokens_out: float
    ) -> list[tuple[str, str, Decimal]]:
        """One span of usage as ``(meter, dimension, quantity)`` for a
        :class:`~hyperdjango.pricing.PriceList` to cost: the two priced
        halves, each as the exact quantity a receipt quotes."""
        return [
            (self.name, TOKENS_IN, quantity(tokens_in)),
            (self.name, TOKENS_OUT, quantity(tokens_out)),
        ]


__all__ = [
    "REQUESTS",
    "TOKENS_IN",
    "TOKENS_OUT",
    "TOKENS_TOTAL",
    "TOKEN_DIMENSIONS",
    "TokenMeter",
]
