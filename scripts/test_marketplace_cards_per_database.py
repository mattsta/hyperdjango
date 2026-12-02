"""The marketplace's built objects belong to the database their rows came from.

The quote reads an offer's built cards (their price lists and windowed
choice), its windows and its predicates from ``BuildOnceCache`` maps by the
immutable row id. A process that reads two databases — ``using()``, a router,
a test with two isolated databases — would, keyed by id alone, build offer
N's cards from database A and hand them to a reader of offer N in database B.
``market.load_offer_cards``, ``market.built_windows`` and
``market.compiled_predicates`` read and store on the SHELF of the database
their rows were read through (``cache.on(db)``).

What this proves, against two databases the runner provisions and ``hyper
setup`` seeds alike (so the next offer, window and predicate get the same id
in both):

  * the same offer id, published in each database with different prices, is
    built from each database's own cards — a reader of the second database
    gets its 5.00 / 6.00, not the first's 1.00 / 2.00 — and read back each
    from its own shelf by identity;
  * the same window id with different zones, and the same predicate id with
    different codes, are built per database the same way;
  * the rows are read where they are cached: a lookup that names a database
    never answers from another's shelf.

Run:  uv run hyper-test marketplace_cards_per_database

Measured peak RSS: 397 MB in the run JSON (two ``hyper setup`` subprocesses
in turn, then two small pools in this process).
"""

# hyper-test: db_isolated
# hyper-test-databases: other

import asyncio
import os
import sys
from datetime import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.civil import Weekday  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.windows import WeeklySpan  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    CardSpec,
    MetricPrice,
    OfferCards,
    OfferSpec,
    built_windows,
    compiled_predicates,
    create_window,
    load_offer_cards,
    publish_offer,
)
from services.marketplace.models import Listing, Provider  # noqa: E402
from services.marketplace.policy import PredicateSpec, create_predicate  # noqa: E402

DB_URL = isolated_database_url()
OTHER_URL = isolated_database_url(alias="other")

APP = service_app("marketplace")
SEED = service_seed("marketplace")

MONDAY_HOURS = (WeeklySpan(Weekday.MONDAY, time(9), Weekday.MONDAY, time(17)),)


def _seed(url: str) -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": url}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _publish(db: Database, input_price: str, output_price: str) -> int:
    """One new offer of acme's llama listing, in the flex tier, priced as
    given; its id."""
    provider = await Provider.objects.using(db).filter(slug="acme").first()
    listing = (
        await Listing.objects.using(db)
        .filter(provider_id=provider.id)
        .order_by("id")
        .first()
    )
    offer = await publish_offer(
        provider,
        OfferSpec(
            listing_id=listing.id,
            mode="realtime",
            tier="flex",
            cards=(
                CardSpec(
                    "per-db",
                    "USD",
                    (
                        MetricPrice("tokens_in", Decimal(input_price), unit="M_tokens"),
                        MetricPrice(
                            "tokens_out", Decimal(output_price), unit="M_tokens"
                        ),
                    ),
                ),
            ),
        ),
        by=None,
        db=db,
    )
    return offer.id


async def _window_and_predicate(db: Database, zone: str, code: str) -> tuple[int, int]:
    provider = await Provider.objects.using(db).filter(slug="acme").first()
    window, _ = await create_window(provider, f"all-{code}", zone, MONDAY_HOURS, db=db)
    predicate = await create_predicate(
        PredicateSpec(code=code),
        owner_provider_id=provider.id,
        window_owner_id=provider.id,
        db=db,
    )
    return window.id, predicate.id


def _prices(cards: OfferCards) -> tuple[Decimal, ...]:
    return tuple(
        priced.row.amount
        for loaded in cards.cards
        for priced in loaded.rows
        if priced.row.party.value == "customer"
    )


async def run_checks() -> None:
    main = Database(DB_URL, max_size=4)
    other = Database(OTHER_URL, max_size=4)
    await main.connect()
    await other.connect()
    set_db(main)
    try:
        print("\n== the same offer id in two databases: two built offers ==")
        first = await _publish(main, "1.00", "2.00")
        second = await _publish(other, "5.00", "6.00")
        check("the next offer has the same id in both databases", first == second)
        from_main = (await load_offer_cards([first], main))[first]
        from_other = (await load_offer_cards([second], other))[second]
        check(
            "each reader gets its own database's cards: 1.00 / 2.00 from the "
            "first, 5.00 / 6.00 from the second",
            _prices(from_main) == (Decimal("1.00"), Decimal("2.00"))
            and _prices(from_other) == (Decimal("5.00"), Decimal("6.00")),
            f"{_prices(from_main)} {_prices(from_other)}",
        )
        again_main = (await load_offer_cards([first], main))[first]
        again_other = (await load_offer_cards([second], other))[second]
        check(
            "read back, each is its own shelf's built object, by identity",
            again_main is from_main and again_other is from_other,
        )

        print("\n== windows and predicates, per database ==")
        window_a, predicate_a = await _window_and_predicate(
            main, "America/New_York", "main-code"
        )
        window_b, predicate_b = await _window_and_predicate(
            other, "Europe/Berlin", "other-code"
        )
        check(
            "the next window and predicate have the same ids in both",
            window_a == window_b and predicate_a == predicate_b,
        )
        windows_a = await built_windows({window_a}, main)
        windows_b = await built_windows({window_b}, other)
        check(
            "the window is built from each database's own zone",
            windows_a[window_a].zone == "America/New_York"
            and windows_b[window_b].zone == "Europe/Berlin",
            f"{windows_a[window_a].zone} {windows_b[window_b].zone}",
        )
        compiled_a = await compiled_predicates({predicate_a}, main)
        compiled_b = await compiled_predicates({predicate_b}, other)
        check(
            "the predicate is compiled from each database's own row",
            compiled_a[predicate_a].code == "main-code"
            and compiled_b[predicate_b].code == "other-code",
            f"{compiled_a[predicate_a].code} {compiled_b[predicate_b].code}",
        )
    finally:
        await other.disconnect()
        await main.disconnect()


def main() -> bool:
    check("the first database is set up and seeded", _seed(DB_URL))
    check("the second database is set up and seeded", _seed(OTHER_URL))
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
