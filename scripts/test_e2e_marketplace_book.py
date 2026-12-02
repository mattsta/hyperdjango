#!/usr/bin/env python3
# hyper-test: e2e
"""The order book's ask side over HTTP, end to end on the native server (OB1).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``) — whose startup starts the book job, woken by ``LISTEN`` on
the book's inputs channel:

  - **the instruments** — ``/api/public/book`` lists the RATE books (globex's
    mistral realtime/standard among them) and one CAPACITY book per term of
    the reserved mistral offer;
  - **a public book** — globex's mistral input ask is ``3`` per ``1000000``
    ``tokens`` = 3 000 000 ticks of 1e-12 (``best`` names its level); the
    answer carries an ETag and a second read with it is a 304;
  - **disclosure** — globex's PRIVATE mistral priority offer is not in the
    public book nor in initech's (``/api/v1/book``), and is in umbrella's
    (the allow rule's customer); the reserved deployment's seats are
    withheld from the public (one provider, fewer than k) and are globex's
    own exactly (``/api/provider/book``: ``own_size`` 4);
  - **a reservation reaches the book** — initech reserves 2 seats for an
    hour over HTTP; globex's view of the 1 h book shows 2 free once the job,
    woken by the reservation's commit, has stepped it;
  - **a market watch stream** — initech places an ``sse`` watch (ask moved,
    globex only) and opens its stream (an anonymous stream is 401): 200,
    ``text/event-stream``, a ``hello``; a ``HEAD`` of it answers the same
    and opens nothing;
  - **a paused listing leaves the book** — globex pauses its mistral
    listing; its offer leaves the public realtime/standard book — and the
    watch's ``book.watch`` notice arrives on the open stream through the
    whole live chain (the step's COMMIT, its NOTIFY, the server's LISTEN,
    the stream's wake), its best none — the open stream never superseded by
    the ``HEAD``; stream opens count against the member's own rate (the
    server runs with a budget of 2): a reconnect loop is 429, and the
    organization's watch verbs still answer;
  - **the operator** — ``/api/internal/book/{id}`` shows every number and
    the operator's replay (``POST /api/operator/book/{id}/verify``) equals
    the snapshot; a
    customer reading it is 403, an unknown instrument 404, an anonymous
    member read 401.

Peak RSS from the run JSON: about 500 MB (this process, the setup subprocess
and the native server).

Usage:
    uv run hyper-test e2e_marketplace_book
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import books_ready, is_unified, sign_in, with_db  # noqa: E402
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    http_get,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.native import fast_json_loads  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    has,
    obj,
    objs,
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    FulfillmentMode,
    Listing,
    Offer,
    Provider,
    ServiceTier,
)

PORT = TEST_PORTS["marketplace_book"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

MISTRAL = "mistralai/mistral-large"

# timing-window: the longest a write may take to reach a book read over HTTP
# — the job's wake (LISTEN, a poll every second as the backstop), the
# instrument's recompute and the reader's recheck; the wait ends as soon as
# the book shows it.
BOOK_WAIT_SECONDS = 20.0

STREAM_OPENS_PER_MINUTE = 2
"""The server's per-member stream-open budget here, so the reconnect loop
meets its 429 within a few opens."""


async def _ids(db: Database) -> dict[str, int]:
    model = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=globex.id)
        .first()
    )
    found: dict[str, int] = {"listing": listing.id}
    for mode, tier in (
        ("realtime", "standard"),
        ("realtime", "priority"),
        ("reserved", "standard"),
    ):
        fmode = await FulfillmentMode.objects.using(db).filter(code=mode).first()
        ftier = await ServiceTier.objects.using(db).filter(code=tier).first()
        offer = (
            await Offer.objects.using(db)
            .filter(listing_id=listing.id, mode_id=fmode.id, tier_id=ftier.id)
            .first()
        )
        found[f"{mode}/{tier}"] = offer.id
    return found


def _offers(book: JSONObject) -> set[int]:
    return {
        field(offer, "offer_id", int)
        for levels in obj(book, "levels").values()
        if isinstance(levels, list)
        for level in levels
        if isinstance(level, dict)
        for offer in objs(level, "offers")
    }


def _instrument_or_none(
    listing: list[JSONObject], mode: str, tier: str, kind: str, term: int
) -> int | None:
    for row in listing:
        if (
            field(row, "model", str) == MISTRAL
            and field(row, "mode", str) == mode
            and field(row, "tier", str) == tier
            and field(row, "class", str) == kind
            and field(row, "term_hours", int) == term
        ):
            return field(row, "id", int)
    return None


def _instrument(
    listing: list[JSONObject], mode: str, tier: str, kind: str, term: int
) -> int:
    found = _instrument_or_none(listing, mode, tier, kind, term)
    if found is None:
        raise AssertionError(f"no {MISTRAL} {mode}/{tier} {kind} {term} instrument")
    return found


TOUR_BOOKS = (
    ("realtime", "standard", "rate", 0),
    ("realtime", "priority", "rate", 0),
    ("reserved", "standard", "capacity", 1),
    ("reserved", "standard", "capacity", 24),
    ("reserved", "standard", "capacity", 168),
)
"""Every book the tour reads — waited for before it starts."""


def _tour_books(listing: list[JSONObject]) -> list[int] | None:
    ids = [_instrument_or_none(listing, *book) for book in TOUR_BOOKS]
    return None if None in ids else [i for i in ids if i is not None]


def _level(book: JSONObject, metric: str) -> JSONObject:
    return objs(obj(book, "levels"), metric)[0]


def tour(base: str, ids: dict[str, int]) -> None:
    listing = books_ready(base, _tour_books, BOOK_WAIT_SECONDS)
    rate = _instrument(listing, "realtime", "standard", "rate", 0)
    private_book = _instrument(listing, "realtime", "priority", "rate", 0)
    hour = _instrument(listing, "reserved", "standard", "capacity", 1)
    check(
        "a CAPACITY book per term of the reserved offer",
        sorted(
            field(row, "term_hours", int)
            for row in listing
            if field(row, "class", str) == "capacity"
        )
        == [1, 24, 168],
    )

    print("\n── a public book ──")
    r = http_get(f"{base}/api/public/book/{rate}")
    book = r.expect(200)
    standard = ids["realtime/standard"]
    mine = [
        offer
        for level in objs(obj(book, "levels"), "tokens_in")
        for offer in objs(level, "offers")
        if field(offer, "offer_id", int) == standard
    ]
    check(
        "globex's mistral input ask: 3 per 1000000 tokens, exactly",
        len(mine) == 1
        and field(mine[0], "amount", str).rstrip("0").rstrip(".") == "3"
        and field(mine[0], "per", str).split(".")[0] == "1000000"
        and field(mine[0], "unit", str) == "tokens",
        str(mine)[:300],
    )
    level = next(
        level
        for level in objs(obj(book, "levels"), "tokens_in")
        if standard in {field(o, "offer_id", int) for o in objs(level, "offers")}
    )
    check("…3 000 000 ticks of 1e-12", field(level, "ticks", int) == 3_000_000)
    etag = r.headers.get("etag", "")
    again = http_get(f"{base}/api/public/book/{rate}", {"If-None-Match": etag})
    check("read again with its ETag: 304", bool(etag) and again.status == 304)

    print("\n── disclosure ──")
    private = ids["realtime/priority"]
    public = http_get(f"{base}/api/public/book/{private_book}").expect(200)
    check("the public never sees the private offer", private not in _offers(public))
    cara = sign_in(base, "cara")
    uma = sign_in(base, "uma")
    gil = sign_in(base, "gil")
    check(
        "initech never sees it",
        private not in _offers(cara.get(f"/api/v1/book/{private_book}").expect(200)),
    )
    check(
        "umbrella (the allow rule's customer) sees it",
        private in _offers(uma.get(f"/api/v1/book/{private_book}").expect(200)),
    )
    seats = _level(http_get(f"{base}/api/public/book/{hour}").expect(200), "seat_hours")
    check(
        "the public is not shown one provider's seats",
        field(seats, "size.published", bool) is False and "own_size" not in seats,
    )
    own = _level(gil.get(f"/api/provider/book/{hour}").expect(200), "seat_hours")
    check("globex sees its own seats exactly", field(own, "own_size", int) == 4)

    print("\n── a reservation reaches the book ──")
    cara.post(
        "/api/v1/reservations",
        {
            "model": MISTRAL,
            "tier": "standard",
            "offer_id": ids["reserved/standard"],
            "seats": 2,
            "hours": 1,
        },
    ).expect(201)

    def reserved() -> bool:
        level = _level(gil.get(f"/api/provider/book/{hour}").expect(200), "seat_hours")
        return field(level, "own_size", int) == 2

    wait_until(reserved, BOOK_WAIT_SECONDS, desc="the reservation reaches the book")
    check("globex's 1 h book shows 2 free", reserved())

    print("\n── a market watch stream ──")
    placed = cara.post(
        "/api/v1/market-watches",
        {
            "instrument": rate,
            "metric": "tokens_in",
            "when": {"ask_moved": {"bps": 1}},
            "what": {"only": ["globex"]},
            "channel": "sse",
            "min_interval_seconds": 1,
        },
    ).expect(201)
    uid = field(placed, "uid", str)
    anonymous = http_get(f"{base}/api/v1/market-watches/stream")
    check(
        "an anonymous stream is 401", is_unified(anonymous, 401), f"{anonymous.status}"
    )
    stream = cara.sse("/api/v1/market-watches/stream")
    wait_until(
        lambda: stream.first("hello") is not None,
        BOOK_WAIT_SECONDS,
        desc="the stream says hello",
    )
    check(
        "initech's stream opens: 200, text/event-stream, a hello",
        stream.status == 200
        and stream.headers.get("content-type", "").startswith("text/event-stream"),
        f"{stream.status} {stream.headers}",
    )
    head = cara.head("/api/v1/market-watches/stream")
    check(
        "HEAD answers as a GET would (200, text/event-stream) and opens nothing",
        head.status == 200
        and head.headers.get("content-type", "").startswith("text/event-stream"),
        f"{head.status} {head.headers}",
    )

    print("\n── a paused listing leaves the book ──")
    gil.post(
        f"/api/provider/listings/{ids['listing']}/state", {"state": "paused"}
    ).expect(200)

    def gone() -> bool:
        book = http_get(f"{base}/api/public/book/{rate}").expect(200)
        return standard not in _offers(book)

    wait_until(gone, BOOK_WAIT_SECONDS, desc="the paused listing leaves the book")
    check("the paused listing's offer is gone from the public book", gone())
    wait_until(
        lambda: stream.first("book.watch") is not None,
        BOOK_WAIT_SECONDS,
        desc="the stream carries the watch's notice",
    )
    notice = stream.first("book.watch")
    superseded = stream.first("superseded")
    stream.close()
    check(
        "…so the organization's open stream was not superseded by it",
        superseded is None,
        repr(superseded),
    )
    data = fast_json_loads(notice.data) if notice is not None else None
    check(
        "the watch's notice arrives on the stream (committed, LISTENed, woken): "
        "globex's ask went away, so its best is none",
        isinstance(data, dict)
        and data.get("watch") == uid
        and data.get("best") is None
        and notice is not None
        and notice.id.isdigit(),
        repr(notice),
    )

    # A member's stream opens have a budget of their own,
    # STREAM_OPENS_PER_MINUTE a minute (a fixed window): within 2 × budget +
    # 1 opens one is refused — whichever window they fall in.
    statuses: list[int] = []
    for _ in range(2 * STREAM_OPENS_PER_MINUTE + 1):
        opened = cara.sse("/api/v1/market-watches/stream")
        statuses.append(opened.status)
        opened.close()
        if opened.status == 429:
            break
    check(
        "stream opens count against the member's own rate: a reconnect loop "
        "is refused 429",
        429 in statuses,
        repr(statuses),
    )
    ended = cara.delete(f"/api/v1/market-watches/{uid}")
    check(
        "…and spends nothing of the organization's watch verbs: ending the "
        "watch still answers",
        ended.status == 200,
        f"{ended.status}",
    )

    print("\n── the operator ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    exact = admin.get(f"/api/internal/book/{hour}").expect(200)
    replayed = admin.post(f"/api/operator/book/{hour}/verify").expect(200)
    check(
        "the operator reads the book exactly, and its replay (the audited "
        "verb) equals its snapshot",
        has(exact, "levels")
        and field(replayed, "equal", bool)
        and field(replayed, "gapless", bool),
        str(replayed),
    )
    r = cara.get(f"/api/internal/book/{hour}")
    check("a customer reading it is 403", is_unified(r, 403), f"{r.status}")
    r = http_get(f"{base}/api/public/book/2000000000")
    check("an unknown instrument is 404", is_unified(r, 404), f"{r.status}")
    r = Session(base).get(f"/api/v1/book/{rate}")
    check("an anonymous member read is 401", is_unified(r, 401), f"{r.status}")


def main() -> bool:
    print("=" * 64)
    print("marketplace — the order book over HTTP")
    print("=" * 64)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_BOOK_STREAM_OPENS_PER_MINUTE": str(STREAM_OPENS_PER_MINUTE),
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    ids = asyncio.run(with_db(DB_URL, _ids))
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url(), ids)
    return finish()


if __name__ == "__main__":
    run_main(main)
