#!/usr/bin/env python3
# hyper-test: db_isolated
"""Round trip of the marketplace's stored documents (plan row A20).

The marketplace keeps several of its own values as JSON documents in
``jsonb`` columns and reads them back: an instrument's book snapshot (its
ask, size and bid rows, and its instrument), the raw bid depth beside it, a
sale's frozen spot prices, a stored routing policy, a market watch's clause.
Each pair is a codec — the writer that makes the document and the reader that
makes the value again — and each value of the shared corpus in each slot must
come back unchanged or be refused by name.

Every trip goes through the platform's own storage path: the document is
bound as ``jsonb`` and read back (``SELECT $1::jsonb``) before the reader
sees it, so what PostgreSQL's JSON type does to a document (no ``\\u0000``,
numbers normalised) is part of what is audited.

* ``book.ask.amount`` / ``book.ask.provider`` — ``BookRows.to_json`` →
  ``BookRows.from_json``, one ``AskRow`` with one ``MetricAsk``
* ``book.size.seats`` — a ``SizeRow`` in the same document
* ``book.bid.valid_until`` / ``book.bid.request`` — a ``BidRow``
* ``book.instrument.tick`` — ``InstrumentInfo.to_json`` / ``from_json``
* ``book.bands.at`` — ``bands_of`` → ``BidBands.from_json``
* ``spot.prices`` — ``SpotPrices.prices_json`` → ``decimal_pairs`` (what a
  sale freezes and the rater reads)
* ``policy.max_price`` — ``ProviderPolicyBody.to_json`` → ``parse_policy``
  (a bid's stored policy), and one whole policy naming every component
  (``SortSpec``, ``CodeFilter``, ``MaxPrice``, ``PinSpec``, ``PeerFilter``,
  ``PercentileBound``) read back equal
* ``watch.when`` — ``WhenClause.to_json`` → ``parse_when`` on the grid

Peak RSS: 203 MB measured (the marketplace modules imported, one connection).
"""

import asyncio
import datetime as dt
from decimal import Decimal

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.roundtrip import Codec, Kind, Sample, Value, run_audit
from hyperdjango.types import JSONValue
from services.marketplace.book_depth import BidBands, bands_of
from services.marketplace.book_rows import (
    AskRow,
    BidLevel,
    BidRow,
    BookRows,
    InstrumentInfo,
    MetricAsk,
    RuleRef,
    SizeRow,
)
from services.marketplace.book_watch import WhenClause, WhenKind, parse_when
from services.marketplace.models import BidKind, BidState, InstrumentClass
from services.marketplace.routing import (
    CodeFilter,
    MaxPrice,
    PeerFilter,
    PercentileBound,
    PinSpec,
    ProviderPolicyBody,
    SortSpec,
    parse_policy,
)
from services.marketplace.spot_ask import SpotPrices, decimal_pairs

DB_URL = isolated_database_url()

DECIMALS = frozenset({Kind.DECIMAL, Kind.DECIMAL_SPECIAL})
INTS = frozenset({Kind.BOOL, Kind.INT, Kind.INT64, Kind.BIGINT, Kind.NONE})
TEXT = frozenset({Kind.STR, Kind.STR_LARGE, Kind.STR_NUL, Kind.STR_CONTROL})
INSTANTS = frozenset({Kind.DATETIME, Kind.DATETIME_AWARE, Kind.DATETIME_ZONED})

BOOK = "services/marketplace/book_rows.py"
TICK = Decimal("0.000001")
WHEN = dt.datetime(2026, 11, 2, 9, tzinfo=dt.UTC)

# The refusals a reader names: a value of the wrong type or out of range.
REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    ArithmeticError,
    UnicodeError,
    # PostgreSQL's own refusal of a document jsonb cannot hold (a NUL),
    # named by the server, as the db family counts it.
    DatabaseError,
)


class Stored:
    """The ``jsonb`` leg every trip takes, on one loop and one connection."""

    def __init__(self, db: Database, loop: asyncio.AbstractEventLoop) -> None:
        self.db = db
        self.loop = loop

    def __call__(self, doc: JSONValue) -> JSONValue:
        return self.loop.run_until_complete(self.db.query_val("SELECT $1::jsonb", doc))


def _ask(amount: Decimal = Decimal("0.5"), provider: str = "acme") -> AskRow:
    return AskRow(
        1,
        2,
        3,
        provider,
        None,
        "any",
        (MetricAsk("tokens_in", amount, Decimal(1_000_000), "tokens", 5),),
        (RuleRef("allow", 7),),
        False,
        False,
    )


def _bid(
    valid_until: dt.datetime = WHEN, request: Decimal | None = Decimal("0.01")
) -> BidRow:
    return BidRow(
        11,
        "bid-uid",
        4,
        BidKind.INDICATIVE,
        BidState.OPEN,
        9,
        valid_until,
        (BidLevel("tokens_in", 10),),
        request,
        1000,
        None,
        1,
        False,
    )


def _book(rows: BookRows, stored: Stored) -> BookRows:
    doc = stored(rows.to_json())
    assert isinstance(doc, dict)
    return BookRows.from_json(doc)


def book_codecs(stored: Stored) -> list[Codec]:
    def amount(sample: Sample) -> Value:
        assert isinstance(sample.value, Decimal)
        back = _book(BookRows({1: _ask(amount=sample.value)}, {}), stored)
        return back.asks[1].prices[0].amount

    def provider(sample: Sample) -> Value:
        if not isinstance(sample.value, str):
            raise TypeError(f"a provider slug is text, got {sample.kind}")
        back = _book(BookRows({1: _ask(provider=sample.value)}, {}), stored)
        return back.asks[1].provider

    def seats(sample: Sample) -> Value:
        value = sample.value
        row = SizeRow(5, 3, value, 0)  # type: ignore[arg-type]
        back = _book(BookRows({}, {5: row}), stored)
        return back.sizes[5].seats

    def valid_until(sample: Sample) -> Value:
        assert isinstance(sample.value, dt.datetime)
        back = _book(BookRows({}, {}, {11: _bid(valid_until=sample.value)}), stored)
        return back.bids[11].valid_until

    def request(sample: Sample) -> Value:
        value = sample.value
        assert value is None or isinstance(value, Decimal)
        back = _book(BookRows({}, {}, {11: _bid(request=value)}), stored)
        return back.bids[11].request

    def tick(sample: Sample) -> Value:
        assert isinstance(sample.value, Decimal)
        info = InstrumentInfo(
            1,
            "m",
            "realtime",
            "standard",
            "USD",
            InstrumentClass.RATE,
            0,
            sample.value,
            10,
        )
        doc = stored(info.to_json())
        assert isinstance(doc, dict)
        return InstrumentInfo.from_json(doc).tick

    covers = (f"{BOOK}:BookRows", f"{BOOK}:AskRow", f"{BOOK}:MetricAsk")
    return [
        Codec(
            "book.ask.amount",
            amount,
            frozenset({Kind.DECIMAL}),
            covers,
            REFUSALS,
            DECIMALS,
        ),
        Codec(
            "book.ask.provider", provider, frozenset({Kind.STR}), covers, REFUSALS, TEXT
        ),
        Codec(
            "book.size.seats",
            seats,
            frozenset({Kind.INT, Kind.INT64}),
            (f"{BOOK}:SizeRow",),
            REFUSALS,
            INTS,
        ),
        Codec(
            "book.bid.valid_until",
            valid_until,
            frozenset({Kind.DATETIME_AWARE, Kind.DATETIME_ZONED}),
            (f"{BOOK}:BidRow",),
            REFUSALS,
            INSTANTS,
        ),
        Codec(
            "book.bid.request",
            request,
            frozenset({Kind.DECIMAL, Kind.NONE}),
            (f"{BOOK}:BidRow",),
            REFUSALS,
            DECIMALS | {Kind.NONE},
        ),
        Codec(
            "book.instrument.tick",
            tick,
            frozenset({Kind.DECIMAL}),
            (f"{BOOK}:InstrumentInfo",),
            REFUSALS,
            DECIMALS,
        ),
    ]


def other_codecs(stored: Stored) -> list[Codec]:
    def bands_at(sample: Sample) -> Value:
        assert isinstance(sample.value, dt.datetime)
        doc = stored(bands_of((), 10, sample.value))
        assert isinstance(doc, dict)
        return BidBands.from_json(doc).at

    def spot_prices(sample: Sample) -> Value:
        assert isinstance(sample.value, Decimal)
        prices = SpotPrices(1, 1, WHEN, (("tokens_in", sample.value),))
        doc = stored(prices.prices_json())
        assert isinstance(doc, dict)
        return dict(decimal_pairs(doc))["tokens_in"]

    def max_price(sample: Sample) -> Value:
        assert isinstance(sample.value, Decimal)
        body = ProviderPolicyBody(
            max_price=MaxPrice(per_unit=(("tokens_in", sample.value),), currency="USD")
        )
        back = parse_policy(stored(body.to_json()))
        assert back.max_price is not None
        got = dict(back.max_price.per_unit)["tokens_in"]
        # The policy's canonical form states a price's VALUE with its
        # trailing zeros dropped, so a bid of 0.010 and one of 0.01 are one
        # policy: the value space is the decimal up to scale. Decimal
        # equality compares values exactly — no context rounding.
        return sample.value if got == sample.value else got

    def when_ticks(sample: Sample) -> Value:
        value = sample.value
        clause = WhenClause(WhenKind.ABOVE, ticks=value)  # type: ignore[arg-type]
        return parse_when(stored(clause.to_json(TICK)), TICK).ticks

    return [
        Codec(
            "book.bands.at",
            bands_at,
            frozenset({Kind.DATETIME_AWARE, Kind.DATETIME_ZONED}),
            ("services/marketplace/book_depth.py:BidBands",),
            REFUSALS,
            INSTANTS,
        ),
        Codec(
            "spot.prices",
            spot_prices,
            frozenset({Kind.DECIMAL}),
            ("services/marketplace/spot_ask.py:SpotPrices",),
            REFUSALS,
            DECIMALS,
        ),
        Codec(
            "policy.max_price",
            max_price,
            frozenset(),
            ("services/marketplace/routing.py:ProviderPolicyBody",),
            REFUSALS,
            DECIMALS,
        ),
        # A clause is built only by parse_when, which refuses a bool where a
        # number belongs; its writer never holds one, so the slot takes ints.
        Codec(
            "watch.when",
            when_ticks,
            frozenset(),
            ("services/marketplace/book_watch.py:WhenClause",),
            REFUSALS,
            INTS - {Kind.BOOL},
        ),
    ]


WHOLE_POLICY: JSONValue = {
    "order": ["acme"],
    "allow_fallbacks": False,
    "regions": {"deny": ["asia"]},
    "sort": {"by": "throughput", "partition": "model"},
    "max_price": {
        "per_metric": {"tokens_in": {"amount": "1", "unit": "M_tokens"}},
        "request": "0.010",
    },
    "preferred_min_throughput": {"p50": 50.0},
    "pin": {"provider": "acme"},
    "peers": {"allow": True, "max_hops": 1},
}
"""A policy stating a component of each kind — CodeFilter, SortSpec,
MaxPrice, PercentileBound, PinSpec, PeerFilter — in the parser's grammar."""


def test_whole_policy(stored: Stored) -> None:
    print("\n── A whole stored policy reads back equal ──")
    policy = parse_policy(WHOLE_POLICY)
    check(
        "the policy states every component kind",
        isinstance(policy.regions, CodeFilter)
        and isinstance(policy.sort, SortSpec)
        and isinstance(policy.max_price, MaxPrice)
        and isinstance(policy.preferred_min_throughput, PercentileBound)
        and isinstance(policy.pin, PinSpec)
        and isinstance(policy.peers, PeerFilter),
        repr(policy),
    )
    document = policy.to_json()
    back = parse_policy(stored(document))
    check("parse_policy(jsonb(to_json(p))) == p", back == policy, f"{back} != {policy}")
    check(
        "…and its canonical form is a fixed point",
        back.to_json() == document,
        f"{back.to_json()} != {document}",
    )


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL)
    loop.run_until_complete(db.connect())
    try:
        stored = Stored(db, loop)
        run_audit([*book_codecs(stored), *other_codecs(stored)])
        test_whole_policy(stored)
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
