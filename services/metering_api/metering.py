"""What this API meters and what it charges: one token meter and its prices.

The meter is the platform's :class:`~hyperdjango.token_metering.TokenMeter` —
requests, input and output tokens, and their sum, the dimension a plan's
allowance caps — plus the one thing this API records beside them, a latency
gauge. The prices are a :class:`~hyperdjango.pricing.PriceList` of per-million
``Decimal`` rates. There is no price column, no cents column and no stored
amount anywhere in this service: usage lives in the meter, the price lives
here, and a cost is what the price list makes of the two when it is read.

Usage:
    from services.metering_api.metering import LLM, PRICES

    await LLM.ensure(engine)
    await engine.record(LLM.name, account_id, LLM.event(10, 20, duration_ms=120))
    cost = PRICES.cost(LLM.quantities(10, 20)).to_json()
"""

from decimal import Decimal

from hyperdjango.metering import DimensionSpec
from hyperdjango.pricing import PriceList
from hyperdjango.token_metering import TokenMeter

DURATION_MS = "duration_ms"
"""How long a completion took. A gauge: an average latency is the useful
figure, and summing milliseconds would be meaningless."""

LLM = TokenMeter(
    "llm_usage",
    "LLM API usage, per organization account",
    extra=(DimensionSpec(DURATION_MS, "gauge", "ms", "avg"),),
)
"""The meter every completion is recorded against."""

PRICES = PriceList(
    LLM.rate_card(
        input_per_million=Decimal("0.20"),
        output_per_million=Decimal("0.80"),
        currency="USD",
    ),
)
"""0.20 per million input tokens, 0.80 per million output, in USD."""


__all__ = ["DURATION_MS", "LLM", "PRICES"]
