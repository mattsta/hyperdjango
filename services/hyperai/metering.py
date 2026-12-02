"""What HyperAI meters and what it charges: one token meter and its prices.

The meter is the platform's :class:`~hyperdjango.token_metering.TokenMeter` —
completions served, input and output tokens (priced apart), and their sum, the
one number a plan's token allowance caps. The prices are a
:class:`~hyperdjango.pricing.PriceList` of per-million ``Decimal`` rates.
Nothing here stores money, and no column anywhere in this service does either:
usage lives in the meter, the price lives in code, and a cost is computed from
the two whenever someone asks, exact until a screen rounds it.

The meter is declared by an idempotent routine, ``LLM.ensure(engine)``, that
the server's startup and the seed both run: a metered plan limit cannot be
projected onto a meter that does not exist yet.

Usage:
    from services.hyperai.metering import LLM, PRICES

    await LLM.ensure(engine)
    await engine.record(LLM.name, account, LLM.event(tokens_in, tokens_out))
    payload = PRICES.cost(LLM.quantities(tokens_in, tokens_out)).to_json()
"""

from decimal import Decimal

from hyperdjango.pricing import PriceList
from hyperdjango.token_metering import TokenMeter

LLM = TokenMeter("llm_usage", "Language-model usage, per organization account")
"""The meter every completion is recorded against."""

PRICES = PriceList(
    LLM.rate_card(
        input_per_million=Decimal("0.30"),
        output_per_million=Decimal("1.50"),
        currency="USD",
    ),
)
"""0.30 per million input tokens, 1.50 per million output — output costs more
than input — in USD, which has two decimal places."""


__all__ = ["LLM", "PRICES"]
