"""The spot ask overlay and the ask-in-force rule, pure.

``market.build_spot_selection`` lays one tick's amounts over the rows a card
chose for a sale; ``spot_ask.SpotState.ask_at`` / ``unsold_at`` say which tick
(if any) a sale at an instant is priced at, and what a stale offer does.
Everything here is a function of frozen values — no database.

  - no ask: ``LoadedCard.select`` answers the very selection it always did
    (money unchanged for every offer with no spot policy);
  - Hypothesis over cards (per 1, per thousand, per million; with and
    without granularity; with provider rows) and asks at ledger scale: the
    overlay changes AMOUNTS only — every row keeps its id, unit, ``per``,
    granularity, party and predicate, the price lists keep the card's
    currency — and a declaration costs, to the last digit, what the same
    card published at the tick's amounts costs;
  - an input-phase override applies on top of the ask; an output-phase one
    is capped at it (a filtered completion at zero stays zero; an override
    dearer than the ask per canonical unit gives way to the ask);
  - the per-thread overlay cache answers one selection per card, tick and
    chosen rows, and a different tick is a different selection;
  - Hypothesis over tick sequences and instants: the state's ask equals the
    rule over the ticks ("the highest seq taken effect by t, unless it has
    expired"), and a tick posted under another policy is never the ask;
  - ``ask_at`` / ``unsold_at``: a stale offer under ``base`` → the
    card, under ``unroutable`` → not sold; an ended policy → the card;
    the rule the quote path applies per offer;
  - a snapshot's frozen prices read back exactly (``0.00100`` stays
    ``0.00100``), and the spread rule (I6) names a missing or inverted
    provider price.

Run: uv run hyper-test marketplace_spot_unit
"""

# hyper-test: unit

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.units import Rounding
from services.marketplace.market import (
    USAGE_METER,
    LoadedCard,
    PriceSelection,
    build_spot_selection,
    declared_usage,
    loaded_card,
    spot_selection,
    usage_rows,
)
from services.marketplace.models import (
    OnStale,
    Predicate,
    PredicatePhase,
    PriceParty,
    RateCard,
    RateCardPrice,
    RequestSnapshot,
)
from services.marketplace.policy import (
    CompiledPredicate,
    RequestFacts,
    compile_predicate,
)
from services.marketplace.spot_ask import (
    SpotAsk,
    SpotPrices,
    SpotState,
    SpotTerms,
    snapshot_prices,
    spot_spread_shortfalls,
)

CUSTOMER, PROVIDER = PriceParty.CUSTOMER, PriceParty.PROVIDER
AT = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)
ANYTHING = compile_predicate(
    Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
)
LONG = compile_predicate(
    Predicate(id=2, code="long", phase=PredicatePhase.INPUT, tokens_in_from=100_000),
    None,
)
FILTERED = compile_predicate(
    Predicate(
        id=3,
        code="content-filter",
        phase=PredicatePhase.OUTPUT,
        attributes={"finish_reason": ["content_filter"]},
    ),
    None,
)
PREDICATES: dict[int, CompiledPredicate] = {1: ANYTHING, 2: LONG, 3: FILTERED}
CARD = RateCard(id=501, offer_id=601, name="c", currency="EUR", window_id=None)


def _row(
    row_id: int,
    party: PriceParty,
    dimension: str,
    amount: str,
    per: Decimal,
    unit: str,
    predicate_id: int = 1,
    increment: Decimal | None = None,
) -> RateCardPrice:
    return RateCardPrice(
        id=row_id,
        rate_card_id=CARD.id,
        meter=USAGE_METER,
        dimension=dimension,
        amount=Decimal(amount),
        per=per,
        unit=unit,
        party=party,
        predicate_id=predicate_id,
        increment=increment,
        increment_unit="" if increment is None else unit,
        minimum=Decimal(0),
        rounding=Rounding.UP,
    )


def _facts(tokens_in: int, settled: bool = False, finish: str = "stop") -> RequestFacts:
    return RequestFacts(
        AT, 7, 1, 1, 1, tokens_in, {"finish_reason": finish} if settled else {}, settled
    )


def _prices(tick_id: int, **amounts: str) -> SpotPrices:
    return SpotPrices(
        tick_id,
        tick_id,
        AT,
        tuple((m, Decimal(a)) for m, a in sorted(amounts.items())),
    )


MILLION = Decimal(1_000_000)
TOKENS_CARD = loaded_card(
    CARD,
    [
        _row(11, CUSTOMER, "tokens_in", "0.70", MILLION, "tokens"),
        _row(12, CUSTOMER, "tokens_out", "0.95", MILLION, "tokens"),
        _row(13, PROVIDER, "tokens_in", "0.60", MILLION, "tokens"),
        _row(14, PROVIDER, "tokens_out", "0.80", MILLION, "tokens"),
        _row(15, CUSTOMER, "tokens_in", "0.50", MILLION, "tokens", predicate_id=2),
        _row(16, CUSTOMER, "tokens_out", "0", MILLION, "tokens", predicate_id=3),
        _row(17, CUSTOMER, "tokens_out", "2.00", MILLION, "tokens", predicate_id=2),
    ],
    None,
    PREDICATES,
)


def _signature(row: RateCardPrice) -> tuple[int, str, str, Decimal, str, int, str]:
    """Everything of a row but its amount."""
    return (
        row.id,
        row.party.value,
        row.dimension,
        row.per,
        row.unit,
        row.predicate_id,
        f"{row.increment}/{row.increment_unit}/{row.minimum}/{row.rounding.value}",
    )


def _cost(selection: PriceSelection, tokens_in: int, tokens_out: int) -> Decimal:
    declared = declared_usage(tokens_in, tokens_out, {})
    return selection.customer.cost(
        selection.declared_rows(declared, usage_rows(declared))
    ).amount


# ── No ask ───────────────────────────────────────────────────────────────────


def no_ask() -> None:
    print("\n== no ask: the card, untouched ==")
    plain = TOKENS_CARD.select(_facts(1_000), 11, 0)
    same = TOKENS_CARD.select(_facts(1_000), 11, 0, None)
    check(
        "select with no ask answers the card's own base selection, the same object",
        plain is TOKENS_CARD.base and same is TOKENS_CARD.base,
    )
    check(
        "and prices 1M in + 1M out at the card: 1.65 exactly",
        _cost(plain, 1_000_000, 1_000_000) == Decimal("1.65"),
    )


# ── The overlay moves amounts only ───────────────────────────────────────────

_PER_UNIT = st.sampled_from(
    [
        (Decimal(1), "tokens"),
        (Decimal(1000), "tokens"),
        (MILLION, "tokens"),
        (Decimal(1), "M_tokens"),
    ]
)
_AMOUNT = st.decimals(
    min_value=Decimal(0),
    max_value=Decimal(50),
    places=6,
    allow_nan=False,
    allow_infinity=False,
)


@st.composite
def _cards(draw: st.DrawFn) -> LoadedCard:
    rows: list[RateCardPrice] = []
    for index, metric in enumerate(("tokens_in", "tokens_out")):
        per, unit = draw(_PER_UNIT)
        grain = draw(st.sampled_from([None, Decimal(100)]))
        rows.append(
            _row(
                21 + index,
                CUSTOMER,
                metric,
                str(draw(_AMOUNT)),
                per,
                unit,
                increment=None if unit == "M_tokens" else grain,
            )
        )
        rows.append(_row(31 + index, PROVIDER, metric, str(draw(_AMOUNT)), per, unit))
    return loaded_card(CARD, rows, None, PREDICATES)


@given(card=_cards(), ask_in=_AMOUNT, ask_out=_AMOUNT, provider_in=_AMOUNT)
@settings(max_examples=150, deadline=None, database=None)
def overlay_amounts_only(
    card: LoadedCard, ask_in: Decimal, ask_out: Decimal, provider_in: Decimal
) -> None:
    spot = SpotPrices(
        9,
        9,
        AT,
        (("tokens_in", ask_in), ("tokens_out", ask_out)),
        (("tokens_in", provider_in),),
    )
    chosen = card.select(_facts(1_000), 11, 0)
    laid = build_spot_selection(card, chosen, spot)
    before = {(r.party, r.dimension): r for r in chosen.rows}
    after = {(r.party, r.dimension): r for r in laid.rows}
    same_shape = sorted(map(_signature, chosen.rows)) == sorted(
        map(_signature, laid.rows)
    )
    amounts = (
        after[(CUSTOMER, "tokens_in")].amount == ask_in
        and after[(CUSTOMER, "tokens_out")].amount == ask_out
        and after[(PROVIDER, "tokens_in")].amount == provider_in
        and after[(PROVIDER, "tokens_out")].amount
        == before[(PROVIDER, "tokens_out")].amount
    )
    currency = laid.customer.card.currency == card.card.currency and (
        laid.provider is not None and laid.provider.card.currency == card.card.currency
    )
    # The same card published at the tick's amounts costs the same, exactly.
    republished = loaded_card(
        CARD,
        [
            after.get((row.party, row.dimension), row)
            for row in (p.row for p in card.rows)
        ],
        None,
        PREDICATES,
    )
    tokens = (123_457, 98_765)
    cost = _cost(laid, *tokens) == _cost(republished.base, *tokens)
    if not (same_shape and amounts and currency and cost):
        check(
            "the overlay changes amounts only and costs what the card at the ask costs",
            False,
            f"shape {same_shape} amounts {amounts} currency {currency} cost {cost}",
        )


def overlay_property() -> None:
    print("\n== the overlay changes amounts only (Hypothesis) ==")
    overlay_amounts_only()
    check("150 cards × asks: amounts only, currency kept, cost exact", True)


def overrides() -> None:
    print("\n== overrides over an ask ==")
    spot = _prices(1, tokens_in="0.40", tokens_out="1.10")
    long = TOKENS_CARD.select(_facts(200_000), 11, 0, spot)
    check(
        "an input-phase override applies on top of the ask: a long prompt "
        "prices input at the override's 0.50 and output at its 2.00",
        long.row(CUSTOMER, "tokens_in").amount == Decimal("0.50")
        and long.row(CUSTOMER, "tokens_out").amount == Decimal("2.00"),
        f"{long.row(CUSTOMER, 'tokens_in').amount} "
        f"{long.row(CUSTOMER, 'tokens_out').amount}",
    )
    short = TOKENS_CARD.select(_facts(1_000), 11, 0, spot)
    check(
        "a short prompt is priced at the ask: 0.40 / 1.10",
        short.row(CUSTOMER, "tokens_in").amount == Decimal("0.40")
        and short.row(CUSTOMER, "tokens_out").amount == Decimal("1.10"),
    )
    filtered = TOKENS_CARD.select(_facts(1_000, True, "content_filter"), 11, 0, spot)
    check(
        "an output-phase override below the ask stands: a filtered completion costs 0",
        filtered.row(CUSTOMER, "tokens_out").amount == Decimal(0)
        and filtered.row(CUSTOMER, "tokens_out").id == 16,
    )
    dear = loaded_card(
        CARD,
        [
            _row(41, CUSTOMER, "tokens_out", "0.95", MILLION, "tokens"),
            _row(42, CUSTOMER, "tokens_out", "0.003", Decimal(1000), "tokens", 3),
        ],
        None,
        PREDICATES,
    )
    capped = dear.select(
        _facts(1_000, True, "content_filter"), 11, 0, _prices(2, tokens_out="1.10")
    )
    check(
        "an output-phase override dearer than the ask per token (3.00 per "
        "million, written per thousand) gives way to the ask: the base row at "
        "1.10 per million",
        capped.row(CUSTOMER, "tokens_out").id == 41
        and capped.row(CUSTOMER, "tokens_out").amount == Decimal("1.10"),
        str(capped.row(CUSTOMER, "tokens_out")),
    )


def cache() -> None:
    print("\n== the per-thread overlay cache ==")
    one = spot_selection(TOKENS_CARD, TOKENS_CARD.base, _prices(5, tokens_in="0.4"))
    again = spot_selection(TOKENS_CARD, TOKENS_CARD.base, _prices(5, tokens_in="0.4"))
    other = spot_selection(TOKENS_CARD, TOKENS_CARD.base, _prices(6, tokens_in="0.5"))
    check(
        "one selection per card, tick and chosen rows; another tick is another",
        one is again
        and other is not one
        and other.row(CUSTOMER, "tokens_in").amount == Decimal("0.5"),
    )


# ── Which tick is the ask ────────────────────────────────────────────────────

POLICY = SpotTerms(1, AT - timedelta(days=1), None, OnStale.BASE, "EUR")


def _ask(seq: int, offset_min: int, ttl_min: int, policy_id: int = 1) -> SpotAsk:
    effective = AT + timedelta(minutes=offset_min)
    return SpotAsk(
        SpotPrices(100 + seq, seq, effective, (("tokens_in", Decimal(seq)),)),
        policy_id,
        effective + timedelta(minutes=ttl_min),
        effective,
    )


def _rule(asks: list[SpotAsk], at: datetime) -> int | None:
    live = [a for a in asks if a.prices.effective_at <= at]
    if not live:
        return None
    top = max(live, key=lambda a: a.prices.seq)
    return None if at >= top.expires_at else top.prices.seq


@st.composite
def _histories(draw: st.DrawFn) -> tuple[SpotAsk, list[SpotAsk]]:
    """A current tick and the increases announced after it: each published a
    minute or more after the last, effective after a notice, so their
    effective instants never go backwards."""
    ttl = draw(st.integers(min_value=5, max_value=120))
    current = _ask(1, 0, ttl)
    pending: list[SpotAsk] = []
    published = 0
    effective = 0
    for seq in range(2, 2 + draw(st.integers(min_value=0, max_value=5))):
        published += draw(st.integers(min_value=1, max_value=10))
        effective = max(effective, published + draw(st.integers(1, 20)))
        pending.append(_ask(seq, effective, draw(st.integers(5, 120))))
    return current, pending


@given(history=_histories(), probe=st.integers(min_value=0, max_value=400))
@settings(max_examples=200, deadline=None, database=None)
def ask_is_the_rule(history: tuple[SpotAsk, list[SpotAsk]], probe: int) -> None:
    current, pending = history
    state = SpotState(1, AT, (POLICY,), current, tuple(pending))
    at = AT + timedelta(minutes=probe)
    got = state.ask_at(at)
    want = _rule([current, *pending], at)
    if (None if got is None else got.prices.seq) != want:
        check(
            "the state's ask is the rule's", False, f"at +{probe} got {got} want {want}"
        )


def ask_rule() -> None:
    print("\n== the ask in force is the rule over the ticks (Hypothesis) ==")
    ask_is_the_rule()
    check("200 histories × instants: the state's ask is the rule's", True)
    other = SpotState(1, AT, (POLICY,), _ask(1, 0, 60, policy_id=2), ())
    check(
        "a tick posted under another policy is never the ask",
        other.ask_at(AT + timedelta(minutes=1)) is None,
    )


def decisions() -> None:
    print("\n== what a sale is priced at ==")
    at = AT + timedelta(minutes=30)
    fresh = SpotState(1, AT, (POLICY,), _ask(1, 0, 60), ())
    expired = SpotState(1, AT, (POLICY,), _ask(1, 0, 10), ())
    unroutable = SpotState(
        1,
        AT,
        (SpotTerms(1, AT - timedelta(days=1), None, OnStale.UNROUTABLE, "EUR"),),
        _ask(1, 0, 10),
        (),
    )
    ended = SpotState(
        1,
        AT,
        (SpotTerms(1, AT - timedelta(days=1), AT, OnStale.UNROUTABLE, "EUR"),),
        _ask(1, 0, 60),
        (),
    )
    live = fresh.ask_at(at)
    check(
        "a tick in force: sold at it",
        live is not None and live.prices.seq == 1 and not fresh.unsold_at(at),
    )
    check(
        "an expired tick under base: no ask, sold at the card",
        expired.ask_at(at) is None and not expired.unsold_at(at),
    )
    check(
        "an expired tick under unroutable: not sold",
        unroutable.ask_at(at) is None and unroutable.unsold_at(at),
    )
    check(
        "a policy ended: no ask and sold at the card, whatever its tick said",
        ended.ask_at(at) is None and not ended.unsold_at(at),
    )


def frozen() -> None:
    print("\n== a snapshot's frozen prices ==")
    snapshot = RequestSnapshot(
        id=1,
        request_id=1,
        org_id=1,
        model_id=1,
        mode_id=1,
        tier_id=1,
        listing_id=1,
        offer_id=1,
        provider_id=1,
        provider_org_id=1,
        rate_card_id=1,
        contract_id=1,
        currency="EUR",
        priced_at=AT,
        report_due_at=AT,
        spot_tick_id=77,
        spot_seq=5,
        spot_effective_at=AT,
        spot_prices={"tokens_in": "0.00100", "tokens_out": "1.1"},
        spot_provider_prices={"tokens_in": "0.00090"},
    )
    prices = snapshot_prices(snapshot)
    check(
        "read back exactly, scale kept: 0.00100 stays 0.00100",
        prices is not None
        and prices.tick_id == 77
        and prices.customer("tokens_in") == Decimal("0.00100")
        and str(prices.customer("tokens_in")) == "0.00100"
        and prices.provider("tokens_in") == Decimal("0.00090")
        and prices.prices_json() == snapshot.spot_prices,
    )
    plain = RequestSnapshot(
        id=2,
        request_id=2,
        org_id=1,
        model_id=1,
        mode_id=1,
        tier_id=1,
        listing_id=1,
        offer_id=1,
        provider_id=1,
        provider_org_id=1,
        rate_card_id=1,
        contract_id=1,
        currency="EUR",
        priced_at=AT,
        report_due_at=AT,
    )
    check(
        "a snapshot sold at its card has no spot prices", snapshot_prices(plain) is None
    )
    check(
        "the spread rule names a missing provider price and an inverted one",
        len(spot_spread_shortfalls(prices)) == 1
        and "tokens_out" in spot_spread_shortfalls(prices)[0]
        and spot_spread_shortfalls(
            SpotPrices(
                1, 1, AT, (("tokens_in", Decimal(1)),), (("tokens_in", Decimal(2)),)
            )
        )
        != [],
    )


def main() -> bool:
    no_ask()
    overlay_property()
    overrides()
    cache()
    ask_rule()
    decisions()
    frozen()
    return finish()


if __name__ == "__main__":
    run_main(main)
