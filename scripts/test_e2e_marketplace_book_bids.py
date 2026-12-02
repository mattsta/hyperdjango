#!/usr/bin/env python3
# hyper-test: e2e
"""Resting bids over HTTP, end to end on the native server (OB2).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``) — whose startup starts the book job, woken by ``LISTEN``:

  - **refusals by name** — a per-unit cap off the instrument's grid, a FIRM
    bid, seats on a RATE book: each the unified 400 naming it; a member
    without the buying permission (ana, the analyst) is 403; an anonymous
    read 401;
  - **a RATE bid** — cara bids 16 per million output tokens on globex's
    mistral realtime/standard book: 201, ``open``, one event of its own and
    no book-wide seq or priority shown; bea's bid after it; the job
    (woken by the bid's commit) judges both crossing globex's offer (15);
    the organization's L3 (``/api/v1/book/{id}/mine``) lists them in time
    priority ranked among themselves, ``/api/v1/book/bids`` and the portal
    page list them;
  - **a CAPACITY bid** — one seat of the reserved mistral deployment for an
    hour at up to 0.60 a seat-hour (the card: 0.50): crossing;
  - **disclosure** — umbrella reading initech's bid is 404; the public book
    carries its bid side as banded depth only, never a bid id;
  - **cancel** — DELETE is answered ``cancelled`` once the event committed;
    again, 409;
  - **a FIRM bid** — with no credit line the unified 409; the operator sets
    initech a limit, the bid rests with 0.60 held against it, the job fills
    it (``filled``, one seat, the reservation it bought among initech's own,
    nothing held any more); cancelling it is 409;
  - **the operator** — a member reading the operator's books is 403; the
    operator halts the capacity book (its list names the halt, a new bid is
    409 ``book_halted``), resumes it (again: 409), reads initech's open bid
    and cancels it (``operator:<id>``, its reason), suspends initech from
    bids (a new bid 403 ``book_suspended``), lifts it (a bid opens), and the
    book replays to its snapshot.
  - **HyperAdmin** — the book's, credit's and spot's models are listed; the
    instrument list's bulk form carries the CSRF token; its halt action
    calls the verb (the halt's reason the admin's), resume undoes it, and a
    ledger refuses the built-in delete (405); on a bid's row its
    cancel-every-bid, suspend and re-fold actions call the operator's verbs
    for the bid's organization;
  - **the portal** — its navigation names Bids, Watches and Credit; a bid
    placed and cancelled through the forms is the API's; a refused form lands
    back naming the field; a watch placed and ended through the forms is the
    API's; the credit page states the limit the API does, reads any currency
    (an unknown code 400, as the API) and a bid amended through the form's
    ``replaces`` is the API's amend.

Peak RSS from the run JSON: about 500 MB (this process, the setup subprocess
and the native server).

Usage:
    uv run hyper-test e2e_marketplace_book_bids
"""

import os
import re
import sys
import urllib.parse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    books_ready,
    is_unified,
    portal_browser,
    portal_form,
    sign_in,
)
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

from hyperdjango.admin import BUILTIN_DELETE_ACTION  # noqa: E402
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
    ints,
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)

PORT = TEST_PORTS["marketplace_book_bids"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

MISTRAL = "mistralai/mistral-large"

# timing-window: the longest a bid may take to be judged over HTTP — the
# job's wake (LISTEN, a poll every second as the backstop) and the
# instrument's step; the wait ends as soon as the bid reads judged.
JUDGE_WAIT_SECONDS = 20.0

# timing-window: the longest the book job's cold start may take to create and
# compute the books the tour reads; the wait ends as soon as they answer.
BOOK_WAIT_SECONDS = 20.0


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


def _tour_books(listing: list[JSONObject]) -> list[int] | None:
    """The books the tour reads, once the job has created them all."""
    ids = [
        _instrument_or_none(listing, "realtime", "standard", "rate", 0),
        _instrument_or_none(listing, "reserved", "standard", "capacity", 1),
    ]
    return None if None in ids else [i for i in ids if i is not None]


def _until() -> str:
    return (datetime.now(UTC) + timedelta(days=1)).isoformat()


def _rate_bid(instrument: int, out_per_million: str) -> JSONObject:
    return {
        "instrument": instrument,
        "valid_until": _until(),
        "tokens_in": 1000,
        "max_tokens_out": 1000,
        "max_price": {
            "per_metric": {
                "tokens_out": {"amount": out_per_million, "unit": "M_tokens"}
            }
        },
    }


def _errors(r_body: JSONObject, name: str) -> bool:
    return name in obj(r_body, "errors")


def _csrf(html: str) -> str:
    """The CSRF token an admin page's forms carry."""
    found = re.search(r'name="_csrf_token" value="([^"]+)"', html)
    if found is None:
        raise AssertionError("the admin page carries no CSRF token")
    return found.group(1)


def _filled(s: Session, uid: str) -> bool:
    bid = s.get(f"/api/v1/book/bids/{uid}").expect(200)
    return field(bid, "state", str) == "filled"


def _judged(s: Session, uid: str) -> bool:
    bid = s.get(f"/api/v1/book/bids/{uid}").expect(200)
    return nullable(bid, "judged_at", str) is not None


def tour(base: str) -> None:
    listing = books_ready(base, _tour_books, BOOK_WAIT_SECONDS)
    rate = _instrument(listing, "realtime", "standard", "rate", 0)
    hour = _instrument(listing, "reserved", "standard", "capacity", 1)
    cara = sign_in(base, "cara")
    bea = sign_in(base, "bea")
    uma = sign_in(base, "uma")
    ana = sign_in(base, "ana")

    print("\n── refusals by name ──")
    off = _rate_bid(rate, "15.0000001")
    r = cara.post("/api/v1/book/bids", off)
    check(
        "a cap off the grid is the unified 400 naming off_grid",
        is_unified(r, 400) and _errors(r.object(), "off_grid"),
        f"{r.status} {r.body[:300]}",
    )
    r = cara.post("/api/v1/book/bids", {**_rate_bid(rate, "16"), "kind": "firm"})
    check(
        "a FIRM bid on a rate book is the unified 400 naming firm_on_rate",
        is_unified(r, 400) and _errors(r.object(), "firm_on_rate"),
        f"{r.status} {r.body[:300]}",
    )
    r = cara.post("/api/v1/book/bids", {**_rate_bid(rate, "16"), "seats": 1})
    check(
        "seats on a RATE book are the unified 400",
        is_unified(r, 400),
        f"{r.status} {r.body[:300]}",
    )
    r = ana.post("/api/v1/book/bids", _rate_bid(rate, "16"))
    check(
        "a member without the buying permission is 403",
        is_unified(r, 403),
        f"{r.status}",
    )
    r = Session(base).get("/api/v1/book/bids")
    check("an anonymous read of the bids is 401", is_unified(r, 401), f"{r.status}")

    print("\n── a RATE bid ──")
    first = cara.post("/api/v1/book/bids", _rate_bid(rate, "16")).expect(201)
    second = bea.post("/api/v1/book/bids", _rate_bid(rate, "16")).expect(201)
    a = field(first, "id", str)
    b = field(second, "id", str)
    check(
        "placed: open, one event of its own — no book-wide seq or priority is "
        "shown (it would count other organizations' bid events)",
        field(first, "state", str) == "open"
        and field(first, "events", int) == 1
        and not has(first, "priority")
        and not has(first, "last_seq"),
        str(first)[:300],
    )
    wait_until(
        lambda: _judged(cara, a) and _judged(cara, b),
        JUDGE_WAIT_SECONDS,
        desc="the job judges the bids",
    )
    judged = cara.get(f"/api/v1/book/bids/{a}").expect(200)
    check(
        "the job, woken by the bid's commit, judges it crossing globex's offer",
        field(judged, "crossing", bool) and bool(ints(judged, "cross_offers")),
        str(judged)[:400],
    )
    mine = objs(cara.get(f"/api/v1/book/{rate}/mine").expect(200), "bids")
    check(
        "L3: the organization's resting bids on the book, in time priority, "
        "ranked among themselves",
        [field(bid, "id", str) for bid in mine] == [a, b]
        and [field(bid, "rank", int) for bid in mine] == [1, 2],
        str(mine)[:300],
    )
    listed = objs(cara.get("/api/v1/book/bids").expect(200), "bids")
    check(
        "the organization's bids, newest first",
        [field(bid, "id", str) for bid in listed][:2] == [b, a],
    )
    page = cara.get("/portal/bids")
    check(
        "the portal page lists them",
        page.status == 200 and a in page.body and b in page.body,
        f"{page.status}",
    )

    print("\n── a CAPACITY bid ──")
    seat = cara.post(
        "/api/v1/book/bids",
        {
            "instrument": hour,
            "valid_until": _until(),
            "seats": 1,
            "seat_hour_limit": "0.6",
        },
    ).expect(201)
    c = field(seat, "id", str)
    wait_until(
        lambda: _judged(cara, c),
        JUDGE_WAIT_SECONDS,
        desc="the job judges the capacity bid",
    )
    judged = cara.get(f"/api/v1/book/bids/{c}").expect(200)
    check(
        "one seat for an hour at up to 0.60 crosses the reserved offer (0.50)",
        field(judged, "crossing", bool)
        and Decimal(field(judged, "best.price", str)) == Decimal("0.5"),
        str(judged)[:400],
    )

    print("\n── disclosure ──")
    r = uma.get(f"/api/v1/book/bids/{a}")
    check("another organization reading the bid is 404", is_unified(r, 404))
    public = http_get(f"{base}/api/public/book/{rate}")
    check(
        "the public book carries its bid side as banded depth, never a bid",
        public.status == 200 and '"bids"' in public.body and a not in public.body,
    )

    print("\n── cancel ──")
    gone = cara.delete(f"/api/v1/book/bids/{a}").expect(200)
    check(
        "DELETE answers the bid cancelled",
        field(gone, "state", str) == "cancelled"
        and field(gone, "actor", str).startswith("user:"),
        str(gone)[:300],
    )
    r = cara.delete(f"/api/v1/book/bids/{a}")
    check("again: 409", is_unified(r, 409), f"{r.status}")

    print("\n── a FIRM bid ──")
    firm = {
        "instrument": hour,
        "valid_until": _until(),
        "kind": "firm",
        "seats": 1,
        "seat_hour_limit": "0.6",
    }
    r = cara.post("/api/v1/book/bids", firm)
    check(
        "a FIRM bid of an organization with no credit line is the unified 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:300]}",
    )
    initech = field(cara.get("/api/me").expect(200), "org_id", int)
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    admin.post(
        f"/api/credit/{initech}/limit",
        {"currency": "USD", "limit": "100.00", "reason": "firm bids"},
    ).expect(200)
    placed = cara.post("/api/v1/book/bids", firm).expect(201)
    f = field(placed, "id", str)
    held = cara.get("/api/v1/credit").expect(200)
    check(
        "under a limit the FIRM bid rests, its seat-hour limit held against "
        "the organization's credit",
        Decimal(field(held, "held", str)) == Decimal("0.6"),
        str(held)[:300],
    )
    wait_until(
        lambda: _filled(cara, f),
        JUDGE_WAIT_SECONDS,
        desc="the job fills the FIRM bid",
    )
    got = cara.get(f"/api/v1/book/bids/{f}").expect(200)
    bought = strs(got, "reservations")
    mine = cara.get("/api/v1/reservations").expect(200)
    after = cara.get("/api/v1/credit").expect(200)
    check(
        "the job fills it: state filled, one seat, the reservation it bought "
        "among the organization's own, and the hold consumed (nothing held)",
        field(got, "state", str) == "filled"
        and field(got, "filled", int) == 1
        and len(bought) == 1
        and bought[0] in [field(r, "id", str) for r in objs(mine, "reservations")]
        and Decimal(field(after, "held", str)) == 0,
        str(got)[:400],
    )
    r = cara.delete(f"/api/v1/book/bids/{f}")
    check("a filled bid is no longer cancellable: 409", is_unified(r, 409))

    print("\n── the operator ──")
    r = cara.get("/api/operator/book/instruments")
    check("a member reading the operator's books is 403", is_unified(r, 403))
    admin.post(f"/api/operator/book/{hour}/halt", {"reason": "maintenance"}).expect(200)
    books = admin.get("/api/operator/book/instruments").expect(200)
    halted = [b for b in objs(books, "instruments") if field(b, "id", int) == hour]
    r = cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"})
    check(
        "halted: the operator's list names the halt and its reason, and a new "
        "bid is the unified 409 naming book_halted",
        len(halted) == 1
        and field(halted[0], "halted.reason", str) == "maintenance"
        and is_unified(r, 409)
        and _errors(r.object(), "book_halted"),
        f"{r.status} {r.body[:200]}",
    )
    admin.post(f"/api/operator/book/{hour}/resume", {"reason": "done"}).expect(200)
    r = admin.post(f"/api/operator/book/{hour}/resume", {"reason": "again"})
    check("resuming a book that is not halted is 409", is_unified(r, 409))
    open_one = field(
        cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"}).expect(201),
        "id",
        str,
    )
    seen = admin.get(f"/api/operator/book/bids?org={initech}&state=open").expect(200)
    gone = admin.post(
        f"/api/operator/book/bids/{open_one}/cancel", {"reason": "abusive"}
    ).expect(200)
    check(
        "the operator reads initech's open bid and cancels it: cancelled by "
        "operator:<id>, its reason kept",
        open_one in [field(b, "id", str) for b in objs(seen, "bids")]
        and field(gone, "state", str) == "cancelled"
        and field(gone, "actor", str).startswith("operator:")
        and field(gone, "reason", str) == "abusive",
        str(gone)[:300],
    )
    admin.post(
        f"/api/operator/book/orgs/{initech}/suspend",
        {"scope": "bids", "reason": "layering"},
    ).expect(200)
    r = cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"})
    check(
        "suspended from bids: a new bid is the unified 403 naming book_suspended",
        is_unified(r, 403) and _errors(r.object(), "book_suspended"),
        f"{r.status} {r.body[:200]}",
    )
    admin.post(
        f"/api/operator/book/orgs/{initech}/lift",
        {"scope": "bids", "reason": "reviewed"},
    ).expect(200)
    verified = admin.post(f"/api/operator/book/{hour}/verify").expect(200)
    print("\n── HyperAdmin ──")
    desk = Session(base)
    desk.post(
        "/admin/login/",
        f"username=admin&password={ADMIN_PASSWORD}",
        content_type="application/x-www-form-urlencoded",
    )
    pages = {
        slug: desk.get(f"/admin/{slug}/").status
        for slug in (
            "instrument",
            "restingbid",
            "bidstanding",
            "bookevent",
            "bookhalt",
            "booksuspension",
            "marketwatch",
            "creditline",
            "credithold",
            "creditentry",
            "payment",
            "spotpolicy",
            "spottick",
            "spotsubscription",
        )
    }
    check(
        "the book's, credit's and spot's models are in the admin",
        set(pages.values()) == {200},
        repr(pages),
    )
    # The list's table (and its form) comes from its partial.
    listing = desk.get("/admin/instrument/partial/")
    check(
        "the admin list's table carries its form's CSRF token",
        'name="_csrf_token"' in listing.body,
        f"{listing.status} {listing.body[:600]}",
    )
    token = _csrf(listing.body)
    r = desk.post(
        "/admin/instrument/",
        urllib.parse.urlencode(
            {"_csrf_token": token, "_action": "halt", "_selected": str(hour)}
        ),
        content_type="application/x-www-form-urlencoded",
    )
    books = admin.get("/api/operator/book/instruments").expect(200)
    halted = [b for b in objs(books, "instruments") if field(b, "id", int) == hour]
    check(
        "the admin's halt action calls the verb: the book is halted, the "
        "reason the admin's",
        r.status in (302, 303)
        and len(halted) == 1
        and field(halted[0], "halted.reason", str) == "from the admin: halt",
        f"{r.status} {halted}",
    )
    desk.post(
        "/admin/instrument/",
        urllib.parse.urlencode(
            {"_csrf_token": token, "_action": "resume", "_selected": str(hour)}
        ),
        content_type="application/x-www-form-urlencoded",
    )
    r = desk.post(
        f"/admin/bookhalt/",
        urllib.parse.urlencode(
            {"_csrf_token": token, "_action": BUILTIN_DELETE_ACTION, "_selected": "1"}
        ),
        content_type="application/x-www-form-urlencoded",
    )
    after = admin.get("/api/operator/book/instruments").expect(200)
    check(
        "resumed by the admin's action; a ledger is read-only there (a delete is 405)",
        all(
            nullable_obj(b, "halted") is None
            for b in objs(after, "instruments")
            if field(b, "id", int) == hour
        )
        and r.status == 405,
        f"{r.status}",
    )

    def admin_action(slug: str, action: str, row: int) -> int:
        page = desk.get(f"/admin/{slug}/partial/")
        return desk.post(
            f"/admin/{slug}/",
            urllib.parse.urlencode(
                {
                    "_csrf_token": _csrf(page.body),
                    "_action": action,
                    "_selected": str(row),
                }
            ),
            content_type="application/x-www-form-urlencoded",
        ).status

    def open_row() -> tuple[str, int]:
        uid = field(
            cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"}).expect(201),
            "id",
            str,
        )
        rows = objs(
            admin.get(f"/api/operator/book/bids?org={initech}&state=open").expect(200),
            "bids",
        )
        return uid, next(
            field(b, "row_id", int) for b in rows if field(b, "id", str) == uid
        )

    swept_uid, swept_row = open_row()
    swept = admin_action("restingbid", "cancel_org", swept_row)
    swept_bid = cara.get(f"/api/v1/book/bids/{swept_uid}").expect(200)
    check(
        "the admin's cancel-every-bid action on a bid's row cancels its "
        "organization's bids (the operator's verb)",
        swept in (302, 303) and field(swept_bid, "state", str) == "cancelled",
        f"{swept} {swept_bid}",
    )
    held_uid, held_row = open_row()
    suspended = admin_action("restingbid", "suspend_bids", held_row)
    refused_bid = cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"})
    held_bid = cara.get(f"/api/v1/book/bids/{held_uid}").expect(200)
    check(
        "the admin's suspend action suspends the bid's organization from "
        "bidding: its bid cancelled, a new one 403 book_suspended",
        suspended in (302, 303)
        and field(held_bid, "state", str) == "cancelled"
        and refused_bid.status == 403,
        f"{suspended} {held_bid} {refused_bid.status}",
    )
    admin.post(
        f"/api/operator/book/orgs/{initech}/lift",
        {"scope": "bids", "reason": "reviewed"},
    ).expect(200)
    refold_uid, refold_row = open_row()
    refolded = admin_action("restingbid", "refold", refold_row)
    check(
        "the admin's re-fold action runs (the organization's bids folded again "
        "at the next pass); the bid still rests",
        refolded in (302, 303)
        and field(cara.get(f"/api/v1/book/bids/{refold_uid}").expect(200), "state", str)
        == "open",
        f"{refolded}",
    )
    cara.delete(f"/api/v1/book/bids/{refold_uid}")

    check(
        "lifted, a bid opens again; the book replays to its snapshot",
        cara.post("/api/v1/book/bids", {**firm, "kind": "indicative"}).status == 201
        and field(verified, "equal", bool)
        and field(verified, "gapless", bool),
        str(verified),
    )

    print("\n── the portal ──")
    web = portal_browser(base, "cara")
    home = web.get("/portal/")
    check(
        "the portal's navigation names Bids, Watches and Credit",
        all(
            f'href="/portal/{page}"' in home.body
            for page in ("bids", "watches", "credit")
        ),
        f"{home.status}",
    )
    before = {
        field(b, "id", str)
        for b in objs(cara.get("/api/v1/book/bids").expect(200), "bids")
    }
    r = portal_form(
        web,
        "/portal/bids",
        {
            "instrument": str(hour),
            "kind": "indicative",
            "valid_hours": "2",
            "seats": "1",
            "seat_hour_limit": "0.4",
        },
    )
    placed_now = [
        b
        for b in objs(cara.get("/api/v1/book/bids").expect(200), "bids")
        if field(b, "id", str) not in before
    ]
    check(
        "a bid placed through the portal's form is the API's: one new "
        "indicative capacity bid of one seat at 0.4",
        r.status == 303
        and len(placed_now) == 1
        and field(placed_now[0], "kind", str) == "indicative"
        and field(placed_now[0], "seats", int) == 1
        and Decimal(field(placed_now[0], "seat_hour_limit", str)) == Decimal("0.4"),
        f"{r.status} {placed_now}",
    )
    uid = field(placed_now[0], "id", str) if placed_now else ""
    portal_form(web, f"/portal/bids/{uid}/cancel", {})
    check(
        "cancelled through the portal: the API reads it cancelled by its member",
        field(cara.get(f"/api/v1/book/bids/{uid}").expect(200), "state", str)
        == "cancelled",
    )
    r = portal_form(web, "/portal/bids", {"instrument": str(hour), "seats": "many"})
    page = web.get("/portal/bids").body
    check(
        "a refused form lands back on the page with the refusal named",
        r.status == 303 and "seats: a whole number" in page,
        f"{r.status}",
    )
    r = portal_form(
        web,
        "/portal/watches",
        {
            "instrument": str(hour),
            "metric": "seat_hours",
            "clause": "moved",
            "value": "100",
            "channel": "sse",
        },
    )
    watches = objs(cara.get("/api/v1/market-watches").expect(200), "watches")
    live = [w for w in watches if nullable(w, "ended_at", str) is None]
    check(
        "a watch placed through the portal is the API's (live, on the stream)",
        r.status == 303 and len(live) == 1 and field(live[0], "channel", str) == "sse",
        f"{r.status} {live}",
    )
    watch_uid = field(live[0], "uid", str) if live else ""
    portal_form(web, f"/portal/watches/{watch_uid}/end", {})
    check(
        "ended through the portal: the API reads it ended",
        nullable(
            cara.get(f"/api/v1/market-watches/{watch_uid}").expect(200), "ended_at", str
        )
        is not None,
    )
    credit_page = web.get("/portal/credit")
    check(
        "the credit page states the organization's limit, as GET /api/v1/credit does",
        credit_page.status == 200 and 'id="credit-limit">100' in credit_page.body,
        credit_page.body[:400],
    )
    euro = web.get("/portal/credit?currency=EUR")
    unknown = web.get("/portal/credit?currency=ZZZ")
    api_unknown = cara.get("/api/v1/credit?currency=ZZZ")
    check(
        "the credit page reads any currency, as the API does (none in EUR: "
        "not credit-managed); a code the currency authority does not know is "
        "400 on both",
        euro.status == 200
        and "not credit-managed in EUR" in euro.body
        and unknown.status == 400
        and api_unknown.status == 400,
        f"{euro.status} {unknown.status} {api_unknown.status}",
    )
    first = {
        "instrument": str(hour),
        "kind": "indicative",
        "valid_hours": "2",
        "seats": "1",
        "seat_hour_limit": "0.4",
    }
    before = {
        field(b, "id", str)
        for b in objs(cara.get("/api/v1/book/bids").expect(200), "bids")
    }
    portal_form(web, "/portal/bids", first)
    (amended_uid,) = [
        field(b, "id", str)
        for b in objs(cara.get("/api/v1/book/bids").expect(200), "bids")
        if field(b, "id", str) not in before
    ]
    r = portal_form(
        web,
        "/portal/bids",
        {**first, "seat_hour_limit": "0.45", "replaces": amended_uid},
    )
    after_amend = [
        b
        for b in objs(cara.get("/api/v1/book/bids").expect(200), "bids")
        if field(b, "id", str) not in before and field(b, "id", str) != amended_uid
    ]
    check(
        "a bid amended through the portal's form (its replaces) is the API's "
        "amend: the old bid cancelled, the new one resting at 0.45",
        r.status == 303
        and field(
            cara.get(f"/api/v1/book/bids/{amended_uid}").expect(200), "state", str
        )
        == "cancelled"
        and len(after_amend) == 1
        and Decimal(field(after_amend[0], "seat_hour_limit", str)) == Decimal("0.45"),
        f"{r.status} {after_amend}",
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — resting bids over HTTP")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
