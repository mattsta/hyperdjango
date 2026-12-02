"""Quotes ranked by what the customer would pay: the list less its discounts.

A quote prices each live offer at its card's LIST (:func:`~services.marketplace.
market.quote_in_view`). What the customer pays is the list less the discounts
the sale would carry — its contract's funded terms and the promotions in
scope at that instant (:mod:`services.marketplace.promotions`, the stacking
rule). Routing on the list would let a promoted offer lose to a costlier one,
so accept, a batch's choice of its one offer and the quote a customer reads
all rank by the NET.

:func:`discount_book` reads, once for every line of any number of quotes,
what can discount them: the contract each (provider, listing) sale would be
made under and the promotions in scope for each offer. :func:`ranked` is pure:
each line's net is the rater's own arithmetic over the declared rows — per
priced metric the list amount at ledger scale less
:func:`~services.marketplace.promotions.discounts_for` — and the lines are
ordered by net, then list, then offer id. The net is what the declaration
would cost; the rater prices what the usage measured, on the same terms.

Usage:
    book = await discount_book(quote.lines, customer_org_id=org, at=at, db=db)
    quote = ranked(quote, book)
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from hyperdjango.database import Database
from hyperdjango.pricing import PRICING_CONTEXT, quantize_for_ledger, total
from services.marketplace.contracts import contracts_for_sales
from services.marketplace.market import Quote, QuoteLine
from services.marketplace.models import Contract
from services.marketplace.policy import RequestFacts
from services.marketplace.promotions import (
    NO_DISCOUNTS,
    CompiledModifier,
    DiscountTerms,
    ListLine,
    compiled_modifiers,
    discounts_for,
    promotions_for_sales,
)


@dataclass(frozen=True, slots=True)
class DiscountBook:
    """What may discount each line of a quote: the contract each
    ``(provider_id, listing_id)`` sale would be made under and the compiled
    promotions in scope for each offer."""

    contracts: Mapping[tuple[int, int], Contract]
    promotions: Mapping[int, tuple[CompiledModifier, ...]]

    def terms(self, line: QuoteLine, facts: RequestFacts | None) -> DiscountTerms:
        """The :class:`~services.marketplace.promotions.DiscountTerms` a sale
        on ``line`` would carry; none when no contract holds for it (such a
        sale is refused at accept — it is ranked at its list)."""
        contract = self.contracts.get((line.provider_id, line.listing_id))
        if contract is None:
            return NO_DISCOUNTS
        return DiscountTerms(
            contract.provider_funding_bps,
            contract.platform_funding_bps,
            self.promotions.get(line.offer_id, ()),
            facts,
            line.listing_id,
            line.attr_mask,
        )


async def discount_book(
    lines: Iterable[QuoteLine], *, customer_org_id: int, at: datetime, db: Database
) -> DiscountBook:
    """The :class:`DiscountBook` for ``lines`` sold to ``customer_org_id`` at
    ``at``: three reads for any number of lines (contracts, promotions in
    scope, their terms)."""
    held = list(lines)
    if not held:
        return DiscountBook({}, {})
    contracts = await contracts_for_sales(
        sorted({(line.provider_id, line.listing_id) for line in held}),
        customer_org_id=customer_org_id,
        at=at,
        db=db,
    )
    in_scope = await promotions_for_sales(
        sorted({(line.offer_id, line.listing_id) for line in held}),
        customer_org_id=customer_org_id,
        at=at,
        db=db,
    )
    compiled = {
        modifier.id: modifier
        for modifier in await compiled_modifiers(
            sorted({m for ids in in_scope.values() for m in ids}), db
        )
    }
    return DiscountBook(
        contracts,
        {
            offer_id: tuple(compiled[m] for m in ids)
            for offer_id, ids in in_scope.items()
        },
    )


def line_net(line: QuoteLine, terms: DiscountTerms) -> Decimal:
    """What the customer would pay for ``line``'s declared usage under
    ``terms`` — per priced metric its list at ledger scale less its discounts
    (the rater's arithmetic, :func:`~services.marketplace.rating.split_usage`).
    Pure, exact (the pricing context)."""
    nets: list[Decimal] = []
    for cost in line.cost.lines:
        if cost.quantity == 0:
            continue
        listed = quantize_for_ledger(cost.amount)
        found = discounts_for(ListLine(cost.dimension, cost.quantity, listed), terms)
        nets.append(
            PRICING_CONTEXT.subtract(listed, total(d.amount for d in found))
            if found
            else listed
        )
    return total(nets)


def ranked(quote: Quote, book: DiscountBook) -> Quote:
    """``quote`` with every line's net and its lines ordered by it — the
    cheapest for the customer first (then the lower list, then the lower
    offer id). Pure."""
    netted = [
        (line_net(line, book.terms(line, quote.facts)), line) for line in quote.lines
    ]
    netted.sort(key=lambda pair: (pair[0], pair[1].cost.amount, pair[1].offer_id))
    return Quote(
        tuple(replace(line, net=net) for net, line in netted),
        quote.refused,
        quote.facts,
        quote.dropped,
    )
