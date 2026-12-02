#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's operating verbs and screens, end to end.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). What an operator and a provider do to what is already on
sale, each through the verb and — where the screen exists — the portal:

  - **an access rule ended**: globex ends the allow rule that made its
    priority mistral offer private to umbrella — from then initech is sold
    the offer too, umbrella still is; ending it again is 400, another
    provider's rule is the 404 of one that does not exist, an end in the past
    is 400; a deny rule added and ended through the portal's form lets the
    customer it denied buy again;
  - **a quota grant ended**: the operator puts a plan of zeros in force for
    initech's realtime pool (its accept is refused 429), ends the grant
    (the next accept is 201, the grant leaves ``/api/quotas`` and reads back
    with who ended it and why); ending it again is 400, an unknown grant 404,
    a customer ending one 403;
  - **listing review**: acme's new draft (an offer published on it) cannot
    be put on sale by acme (400, from draft or from review); submitted with
    a note it is on the operator's queue (provider, model, offers, note),
    routes nothing, is rejected with a reason (a rejection without one, a
    decision that is neither, an unknown listing, a customer reading the
    queue, a provider deciding its own are refused), withdrawn, resubmitted
    and approved — at once routed; acme pauses and resumes it itself. (The
    portal's review page and the provider's page are driven in
    ``e2e_marketplace_portal``.)
  - **the provider's contract screen** (read-only): with a scheduled listing
    take and a customer rider signed by the operator, globex reads the
    platform default, its own take, its mistral listing's 550 now and the
    500 scheduled, umbrella's rider (named by slug, its funded share), and
    what each listing sells under now; acme never reads globex's terms; a
    customer is 403; the portal page shows every version and no form;
  - **declared quantities on batch items**: on a batch offer of acme's that
    prices images, an item declaring 2 images is quoted 0.02 for them (and
    its tokens) and frozen with them as declared, an item declaring none is
    quoted its tokens only; an unknown code, an output meter and a quantity
    the item's own fields declare are each refused 400;
  - **a router-reported cancel**: under a one-in-flight grant, umbrella's
    request with an estimate held is cancelled by the router (a customer 403,
    an unknown request 404, an attempt that is not the cancelled one 400
    and nothing cancelled): cancelled and finished, the attempt buffered as
    cancelled / client_cancel, the hold released, nothing billed, the place
    in flight freed (the next accept is 201); a replay is a duplicate; a new
    estimate is 409 while the one taken before still replays; the trailer
    of the part that ran is taken and billed its measured 1,000 in and 120
    out (not the 500 declared), the state staying cancelled; a request that
    succeeded and a batch item are 409;
  - **ranked by what the customer pays**: flex offers of acme (1.00 per
    million in) and globex (0.90) — the quote lists globex first, each net
    its list, and accept under ``sort: price`` routes to globex; once acme funds −20 % on its
    offer the quote lists acme first (net 0.80, list still 1.00) and accept
    routes to acme with the promotion frozen;
  - **dated window exceptions**: on a weekday three days ahead, acme's llama
    noon is priced by the peak card; the peak window closed alone is 400
    naming the offer, off-peak extra hours inside the peak's are 400, a date
    that has begun is 400, another provider's window 404, a closed date with
    spans 400; the pair set together (peak closed, off-peak 00:00–24:00) is
    201 and that noon is priced by the off-peak card while the next
    weekday's is still peak; a second one on the date is 409; the provider
    reads them; a new offer on the same pair still publishes; ending
    off-peak alone is 400, the pair ended together restores the peak card;
    the portal's forms set and end a pair on another date and the quote
    follows each;
  - **a reservation cancelled**: umbrella's 2 seats × 10 h (billed 10.00)
    cancelled at once — another organization's is 404; its term ends now
    with the reason kept, one credit line gives back the unused share after
    the first hour, and it is billed that hour — exactly 1.00;
    the two seats are back in the inventory; again is 409; every free seat
    can be reserved at once.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_operations
"""

import os
import sys
import time as time_mod
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    detail,
    is_unified,
    mint_key,
    portal_browser,
    portal_form,
    sign_in,
)
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    has,
    nullable,
    obj,
    objs,
    strs,
)
from services.marketplace.window_days import local_date_of  # noqa: E402

PORT = TEST_PORTS["marketplace_operations"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
NEW_YORK = "America/New_York"

# timing-window: the longest the durable rating queue may take to pick up a
# rating task and write its rows; the wait ends as soon as they are there.
QUEUE_WAIT_SECONDS = 30.0


# ── Helpers ──────────────────────────────────────────────────────────────────


def _landed(r: E2EResponse, path: str) -> bool:
    return r.status == 303 and r.headers.get("location") == path


def _accept(base: str, key: str, body: dict) -> E2EResponse:
    return Session(base).post("/api/v1/requests", body, headers=bearer(key))


def _card(name: str, tin: str, tout: str, window_id: int | None = None) -> dict:
    """A card pricing input and output tokens per million."""
    return {
        "name": name,
        "currency": "USD",
        "window_id": window_id,
        "prices": [
            {"metric": "tokens_in", "amount": tin, "per": 1, "unit": "M_tokens"},
            {"metric": "tokens_out", "amount": tout, "per": 1, "unit": "M_tokens"},
        ],
    }


def _priority_mistral() -> dict:
    return {
        "model": MISTRAL,
        "mode": "realtime",
        "tier": "priority",
        "tokens_in": 100,
        "max_tokens_out": 10,
    }


def _by_id(items: list[JSONObject], row_id: int, what: str) -> JSONObject:
    """The one item of ``items`` whose ``id`` is ``row_id``; a check that it
    is listed exactly once (an empty object when it is not, whose every read
    then fails naming the field)."""
    found = [x for x in items if field(x, "id", int) == row_id]
    check(f"{what} lists {row_id} once", len(found) == 1, str(items)[:300])
    return found[0] if found else {}


@dataclass
class World:
    """Who acts in this file, signed in once."""

    base: str
    admin: Session
    gil: Session
    pat: Session
    cara: Session
    uma: Session
    cara_key: str
    uma_key: str
    initech_id: int
    umbrella_id: int


def _world(base: str) -> World:
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    gil = sign_in(base, "gil")
    pat = sign_in(base, "pat")
    cara = sign_in(base, "cara")
    uma = sign_in(base, "uma")
    return World(
        base=base,
        admin=admin,
        gil=gil,
        pat=pat,
        cara=cara,
        uma=uma,
        cara_key=mint_key(cara, "initech", "operations"),
        uma_key=mint_key(uma, "umbrella", "operations"),
        initech_id=field(cara.get("/api/me").expect(200), "org_id", int),
        umbrella_id=field(uma.get("/api/me").expect(200), "org_id", int),
    )


def _provider(s: Session) -> JSONObject:
    """The acting provider as ``GET /api/provider`` answers it."""
    return s.get("/api/provider").expect(200)


def _provider_offer(s: Session, model_id: int, mode: str, tier: str) -> JSONObject:
    """The acting provider's one open offer of ``model_id`` in ``mode`` ×
    ``tier``, as ``GET /api/provider`` answers it."""
    provider = _provider(s)
    listings = {
        field(x, "id", int): field(x, "model_id", int)
        for x in objs(provider, "listings")
    }
    found = [
        o
        for o in objs(provider, "offers")
        if field(o, "open", bool)
        and field(o, "mode", str) == mode
        and field(o, "tier", str) == tier
        and listings[field(o, "listing_id", int)] == model_id
    ]
    check(
        f"the provider has one open {mode} × {tier} offer of model {model_id}",
        len(found) == 1,
        str(found)[:300],
    )
    return found[0] if found else {}


def _model_id(s: Session, slug: str) -> int:
    models = s.get("/api/listings?model=" + urllib.parse.quote(slug)).expect(200)
    return field(models, "results.0.model_id", int)


def _listing_of(s: Session, model_id: int) -> int:
    """The id of the acting provider's first listing of ``model_id``."""
    ids = [
        field(x, "id", int)
        for x in objs(_provider(s), "listings")
        if field(x, "model_id", int) == model_id
    ]
    check(f"the provider lists model {model_id}", ids != [], str(ids))
    return ids[0] if ids else 0


# ── An access rule ended ─────────────────────────────────────────────────────


def access_close_tour(w: World) -> None:
    print("\n── an access rule ended: the private offer opens ──")
    mistral_id = _model_id(w.gil, MISTRAL)
    offer = _provider_offer(w.gil, mistral_id, "realtime", "priority")
    rules = objs(offer, "access")
    check(
        "globex's provider view lists the priority offer's allow rule in force",
        len(rules) == 1 and field(rules[0], "effect", str) == "allow",
        str(offer)[:400],
    )
    rule_id = field(rules[0], "id", int) if rules else 0
    offer_id = field(offer, "id", int)
    r = _accept(w.base, w.cara_key, _priority_mistral())
    check(
        "before: initech, outside the allow list, is sold nothing (409)",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    r = w.pat.post(f"/api/provider/offers/{offer_id}/access/{rule_id}/close", {})
    check(
        "another provider ending globex's rule is the 404 of a rule that does "
        "not exist",
        is_unified(r, 404),
        f"{r.status} {r.body[:200]}",
    )
    r = w.gil.post(
        f"/api/provider/offers/{offer_id}/access/{rule_id}/close",
        {"at": "2020-01-01T00:00:00+00:00"},
    )
    check("an end in the past is refused 400", is_unified(r, 400), r.body[:200])
    r = w.gil.post(
        f"/api/provider/offers/{offer_id}/access/{rule_id}/close",
        {"reason": "open to every customer"},
    )
    ended = r.expect(200)
    check(
        "globex ends the rule now: 200, the rule reads back ended with its reason",
        field(ended, "id", int) == rule_id
        and nullable(ended, "valid_until", str) is not None
        and nullable(ended, "ended_at", str) is not None
        and field(ended, "reason", str) == "open to every customer",
        f"{r.status} {r.body[:300]}",
    )
    r = w.gil.post(f"/api/provider/offers/{offer_id}/access/{rule_id}/close", {})
    check(
        "ending it again is 400: it is not in force", is_unified(r, 400), r.body[:200]
    )
    check(
        "the provider view no longer lists it",
        arr(_provider_offer(w.gil, mistral_id, "realtime", "priority"), "access") == [],
        "",
    )
    r = _accept(w.base, w.cara_key, _priority_mistral())
    check(
        "after: initech is sold the offer (201), globex's",
        field(r.expect(201), "offer_id", int) == offer_id,
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(w.base, w.uma_key, _priority_mistral())
    check("umbrella is still sold it (201)", r.status == 201, r.body[:200])

    # A deny rule, added and ended through the portal's forms.
    r = w.gil.post(
        "/api/provider/predicates",
        {"code": "ops-deny-initech", "customer_allow": [w.initech_id]},
    )
    predicate_id = field(r.expect(201), "id", int)
    browser = portal_browser(w.base, "gil")
    browser.get("/portal/provider/offers")
    r = portal_form(
        browser,
        f"/portal/provider/offers/{offer_id}/access",
        {"predicate_id": str(predicate_id), "effect": "deny"},
    )
    check(
        "the portal's form adds a deny rule for initech",
        _landed(r, "/portal/provider/offers"),
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(w.base, w.cara_key, _priority_mistral())
    check(
        "initech is refused by the deny rule",
        r.status in (403, 409) and is_unified(r, r.status),
        f"{r.status} {r.body[:200]}",
    )
    denies = [
        field(x, "id", int)
        for x in objs(
            _provider_offer(w.gil, mistral_id, "realtime", "priority"), "access"
        )
        if field(x, "effect", str) == "deny"
    ]
    check("the provider view lists the deny rule", len(denies) == 1, str(denies))
    deny_id = denies[0] if denies else 0
    page = browser.get("/portal/provider/offers").body
    check(
        "the offers page lists the deny rule with an End rule form",
        f'id="rule-{deny_id}"' in page and f"/access/{deny_id}/close" in page,
        "",
    )
    r = portal_form(
        browser,
        f"/portal/provider/offers/{offer_id}/access/{deny_id}/close",
        {"reason": "lifted"},
    )
    check(
        "the portal's End rule form ends it and lands back on the offers page",
        _landed(r, "/portal/provider/offers")
        and "Access rule ended" in browser.get("/portal/provider/offers").body,
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(w.base, w.cara_key, _priority_mistral())
    check("initech is sold the offer again (201)", r.status == 201, r.body[:200])


# ── A quota grant ended ──────────────────────────────────────────────────────


def grant_end_tour(w: World) -> None:
    print("\n── a quota grant ended ──")
    r = w.admin.post("/api/quota-plans", {"name": "ops-zero", "max_in_flight": 0})
    check("the operator makes a plan of zeros", r.status == 201, r.body[:200])
    r = w.admin.post(
        "/api/quotas",
        {"org_id": w.initech_id, "plan": "ops-zero", "mode": "realtime"},
    )
    grant_id = field(r.expect(201), "id", int)
    check("it is put in force for initech's realtime pool", grant_id > 0, r.body)
    llama = {"model": LLAMA, "tokens_in": 100, "max_tokens_out": 10}
    r = _accept(w.base, w.cara_key, llama)
    check("initech's accept is refused 429", is_unified(r, 429), r.body[:200])
    r = w.cara.post(f"/api/quotas/{grant_id}/end", {})
    check("a customer cannot end its grant (403)", is_unified(r, 403), r.body[:200])
    r = w.admin.post("/api/quotas/999999999/end", {})
    check("an unknown grant is 404", is_unified(r, 404), r.body[:200])
    r = w.admin.post(f"/api/quotas/{grant_id}/end", {"reason": "customer upgraded"})
    ended = r.expect(200)
    check(
        "the operator ends it now: 200, with who ended it and why",
        field(ended, "id", int) == grant_id
        and nullable(ended, "valid_until", str) is not None
        and nullable(ended, "ended_at", str) is not None
        and field(ended, "reason", str) == "customer upgraded",
        f"{r.status} {r.body[:300]}",
    )
    r = w.admin.post(f"/api/quotas/{grant_id}/end", {})
    check("ending it again is 400", is_unified(r, 400), r.body[:200])
    grants = objs(w.cara.get("/api/quotas").expect(200), "grants")
    check(
        "initech's quotas no longer list the grant",
        all(field(g, "id", int) != grant_id for g in grants),
        str(grants)[:300],
    )
    r = _accept(w.base, w.cara_key, llama)
    check("initech's next accept is 201", r.status == 201, r.body[:200])


# ── Listing review ───────────────────────────────────────────────────────────


def _state(s: Session, listing_id: int, state: str, reason: str = "") -> E2EResponse:
    return s.post(
        f"/api/provider/listings/{listing_id}/state",
        {"state": state, "reason": reason},
    )


def _review(
    s: Session, listing_id: int, decision: str, reason: str = ""
) -> E2EResponse:
    return s.post(
        f"/api/listings/{listing_id}/review", {"decision": decision, "reason": reason}
    )


def _queue(s: Session) -> list[JSONObject]:
    return objs(s.get("/api/listings/review").expect(200), "listings")


def review_tour(w: World) -> None:
    print("\n── listing review: draft → in_review → active ──")
    r = w.pat.post(
        "/api/provider/listings",
        {"model": MISTRAL, "display_name": "Mistral (review)", "provider_ref": "rv"},
    )
    listing_id = field(r.expect(201), "id", int)
    r = w.pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing_id,
            "mode": "realtime",
            "tier": "flex",
            "cards": [_card("standard", "0.10", "0.20")],
        },
    )
    check("acme publishes an offer on its draft", r.status == 201, r.body[:300])
    flex = {"model": MISTRAL, "tier": "flex", "tokens_in": 10, "max_tokens_out": 10}
    r = _state(w.pat, listing_id, "active")
    check(
        "a provider cannot put its own draft on sale (400, naming the review)",
        is_unified(r, 400) and "review" in detail(r),
        r.body[:200],
    )
    r = _review(w.admin, listing_id, "approve")
    check(
        "the operator cannot approve a draft never submitted (400)", is_unified(r, 400)
    )
    r = _state(w.pat, listing_id, "in_review", "ready for sale")
    check(
        "acme submits it: in_review",
        field(r.expect(200), "state", str) == "in_review",
        r.body[:200],
    )
    r = _state(w.pat, listing_id, "active")
    check("in review, the provider still cannot activate it (400)", is_unified(r, 400))
    check(
        "a listing in review routes nothing",
        _accept(w.base, w.cara_key, flex).status == 409,
    )
    entry = _by_id(_queue(w.admin), listing_id, "the operator's queue")
    check(
        "the operator's queue lists it with its provider, model, offers and note",
        field(entry, "provider", str) == "acme"
        and field(entry, "model", str) == MISTRAL
        and field(entry, "offers", int) == 1
        and field(entry, "review.action", str) == "submitted"
        and field(entry, "review.reason", str) == "ready for sale",
        str(entry),
    )
    r = w.cara.get("/api/listings/review")
    check("a customer does not read the queue (403)", is_unified(r, 403))
    r = _review(w.pat, listing_id, "approve")
    check("a provider cannot approve its own listing (403)", is_unified(r, 403))
    r = _review(w.admin, listing_id, "reject")
    check("a rejection without a reason is 400", is_unified(r, 400))
    r = _review(w.admin, listing_id, "maybe")
    check("a decision that is neither is 400", is_unified(r, 400))
    r = _review(w.admin, 999_999_999, "approve")
    check("an unknown listing is 404", is_unified(r, 404))
    r = _review(w.admin, listing_id, "reject", "prices look wrong")
    check(
        "the operator rejects it with a reason: back to draft",
        field(r.expect(200), "state", str) == "draft",
        r.body[:200],
    )
    shown = _by_id(
        objs(_provider(w.pat), "listings"), listing_id, "the provider's listings"
    )
    check(
        "the provider reads the rejection and its reason, and may resubmit",
        field(shown, "review.action", str) == "rejected"
        and field(shown, "review.reason", str) == "prices look wrong"
        and "in_review" in strs(shown, "moves"),
        str(shown),
    )
    _state(w.pat, listing_id, "in_review")
    r = _state(w.pat, listing_id, "draft", "one more change")
    check(
        "the provider withdraws a submission: back to draft, off the queue",
        r.status == 200
        and listing_id not in {field(x, "id", int) for x in _queue(w.admin)},
        r.body[:200],
    )
    _state(w.pat, listing_id, "in_review")
    r = _review(w.admin, listing_id, "approve")
    check(
        "resubmitted and approved: active",
        field(r.expect(200), "state", str) == "active",
        r.body[:200],
    )
    r = _accept(w.base, w.cara_key, flex)
    check(
        "approved, its offer is routed at once (201 on acme's listing)",
        field(r.expect(201), "listing_id", int) == listing_id,
        f"{r.status} {r.body[:200]}",
    )
    r = _review(w.admin, listing_id, "approve")
    check("approving it again is 400 (not in review)", is_unified(r, 400))
    check(
        "the provider pauses and resumes it itself",
        _state(w.pat, listing_id, "paused").status == 200
        and _state(w.pat, listing_id, "active").status == 200,
    )
    r = _state(w.pat, listing_id, "in_review")
    check("an active listing is not resubmitted (400)", is_unified(r, 400))


# ── The provider's contract screen ───────────────────────────────────────────


def contract_tour(w: World) -> None:
    print("\n── the provider reads the terms it settles under ──")
    mistral = _listing_of(w.gil, _model_id(w.gil, MISTRAL))
    llama = _listing_of(w.gil, _model_id(w.gil, LLAMA))
    later = (utc_now() + timedelta(days=30)).isoformat()
    r = w.admin.post(
        "/api/contracts",
        {
            "kind": "listing",
            "take_bps": 500,
            "listing_id": mistral,
            "valid_from": later,
        },
    )
    scheduled = field(r.expect(201), "id", int)
    check(
        "the operator signs globex's mistral a new take from next month",
        scheduled > 0,
    )
    r = w.admin.post(
        "/api/contracts",
        {
            "kind": "customer_rider",
            "take_bps": 800,
            "listing_id": llama,
            "customer_org_id": w.umbrella_id,
            "provider_funding_bps": 250,
        },
    )
    rider = field(r.expect(201), "id", int)
    check("and a rider for umbrella on globex's llama", rider > 0, r.body[:200])

    terms = w.gil.get("/api/provider/contracts").expect(200)
    contracts = objs(terms, "contracts")
    kinds = sorted(field(c, "kind", str) for c in contracts)
    governing = {
        field(x, "id", int): nullable(x, "contract_id", int)
        for x in objs(terms, "listings")
    }

    def contract(contract_id: int | None) -> JSONObject:
        """The contract ``contract_id`` as listed (an empty object when it is
        not, whose every read then fails naming the field)."""
        found = [c for c in contracts if field(c, "id", int) == contract_id]
        return found[0] if found else {}

    mistral_now = contract(governing[mistral])
    check(
        "globex reads the platform default, its own take, its mistral listing's "
        "550 now and the scheduled 500, and umbrella's rider on its llama",
        kinds.count("platform_default") == 1
        and kinds.count("provider") == 1
        and field(mistral_now, "take_bps", int) == 550
        and field(contract(scheduled), "in_force", bool) is False
        and field(contract(scheduled), "take_bps", int) == 500
        and nullable(contract(rider), "customer", str) == "umbrella"
        and field(contract(rider), "provider_funding_bps", int) == 250,
        str(terms)[:600],
    )
    check(
        "an ordinary sale on its llama is made under its provider take (800)",
        field(contract(governing[llama]), "take_bps", int) == 800
        and field(contract(governing[llama]), "kind", str) == "provider",
        str(governing),
    )
    acme = objs(w.pat.get("/api/provider/contracts").expect(200), "contracts")
    check(
        "acme never reads globex's terms",
        acme != []
        and all(field(c, "id", int) not in (scheduled, rider) for c in acme)
        and all(field(c, "take_bps", int) != 550 for c in acme),
        str(acme)[:300],
    )
    r = w.cara.get("/api/provider/contracts")
    check("a customer has no provider terms (403)", is_unified(r, 403))
    page = portal_browser(w.base, "gil").get("/portal/provider/contract")
    check(
        "the contract page shows each version and what each listing sells under",
        page.status == 200
        and f'id="contract-{scheduled}"' in page.body
        and f'id="contract-{rider}"' in page.body
        and f'id="listing-terms-{mistral}"' in page.body
        and "scheduled" in page.body
        and "<form" not in page.body.split('id="listing-terms-')[1],
        f"{page.status}",
    )


# ── Declared quantities on batch items ───────────────────────────────────────


def _on_sale(w: World, model: str, ref: str) -> int:
    """A new listing of acme's, submitted and approved; its id."""
    r = w.pat.post(
        "/api/provider/listings",
        {"model": model, "display_name": ref, "provider_ref": ref},
    )
    listing_id = field(r.expect(201), "id", int)
    _state(w.pat, listing_id, "in_review")
    r = _review(w.admin, listing_id, "approve")
    check(f"acme's {ref} listing goes on sale", r.status == 200, r.body[:200])
    return listing_id


def batch_quantities_tour(w: World) -> None:
    print("\n── declared quantities on batch items ──")
    listing_id = _on_sale(w, LLAMA, "vision-batch")
    card = _card("vision", "0.50", "1.00")
    card["prices"].append({"metric": "images_in", "amount": "0.01", "per": 1})
    r = w.pat.post(
        "/api/provider/offers",
        {"listing_id": listing_id, "mode": "batch", "tier": "flex", "cards": [card]},
    )
    check("acme publishes a batch offer pricing images", r.status == 201, r.body[:300])

    def submit(items: list[dict]) -> E2EResponse:
        return Session(w.base).post(
            "/api/v1/batches",
            {"model": LLAMA, "mode": "batch", "tier": "flex", "items": items},
            headers=bearer(w.cara_key),
        )

    r = submit(
        [
            {"custom_id": "a", "tokens_in": 1_000, "quantities": {"images_in": 2}},
            {"custom_id": "b", "tokens_in": 1_000},
        ]
    )
    items = {field(x, "custom_id", str): x for x in objs(r.expect(201), "items")}
    a, b = items["a"], items["b"]
    check(
        "a batch item's declared images are quoted on the card (2 × 0.01) and "
        "frozen as declared; an item declaring none is quoted on its tokens",
        field(a, "declared.images_in", int) == 2
        and Decimal(field(a, "quoted.images_in", str)) == Decimal("0.02")
        and Decimal(field(a, "quoted.total", str))
        == Decimal("0.0005") + Decimal("0.02")
        and not has(b, "quoted.images_in")
        and Decimal(field(b, "quoted.total", str)) == Decimal("0.0005"),
        f"{r.status} {r.body[:500]}",
    )
    r = submit([{"custom_id": "x", "tokens_in": 1, "quantities": {"no_such": 1}}])
    check("an unknown declared code is refused 400", is_unified(r, 400), r.body[:200])
    r = submit(
        [{"custom_id": "x", "tokens_in": 1, "quantities": {"audio_out_duration": 3}}]
    )
    check(
        "an output meter declared on an item is refused 400, naming it",
        is_unified(r, 400) and "audio_out_duration" in detail(r),
        r.body[:200],
    )
    r = submit([{"custom_id": "x", "tokens_in": 1, "quantities": {"tokens_in": 3}}])
    check(
        "a quantity the item's own fields declare is refused 400",
        is_unified(r, 400),
        r.body[:200],
    )


# ── A router-reported cancel ─────────────────────────────────────────────────


def _usage(router: Session, uid: str, source: str, tin: int, tout: int) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": source,
            "metrics": {"tokens_in": tin, "tokens_out": tout},
            "facts": {"finish_reason": "stop"},
        },
    )


def _view(w: World, key: str, uid: str) -> JSONObject:
    return (
        Session(w.base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)
    )


def _cancelled_attempt() -> dict:
    return {
        "attempt_no": 1,
        "outcome": "cancelled",
        "error_class": "client_cancel",
        "queue_us": 900,
        "route_us": 400,
        "streamed": True,
        "ttfb_us": 20_000,
        "client_cancelled": True,
    }


def cancel_tour(w: World) -> None:
    print("\n── a router-reported cancel ──")
    rudy = sign_in(w.base, "rudy")
    r = w.admin.post("/api/quota-plans", {"name": "ops-one", "max_in_flight": 1})
    check("the operator makes a one-in-flight plan", r.status == 201, r.body[:200])
    globex_llama = _listing_of(w.gil, _model_id(w.gil, LLAMA))
    r = w.admin.post(
        "/api/quotas",
        {
            "org_id": w.umbrella_id,
            "plan": "ops-one",
            "mode": "realtime",
            "listing_id": globex_llama,
        },
    )
    grant = field(r.expect(201), "id", int)
    check(
        "it is in force for umbrella's sales on globex's llama listing",
        grant > 0,
        r.body,
    )
    llama = {
        "model": LLAMA,
        "tokens_in": 1_000,
        "max_tokens_out": 500,
        "allow_providers": ["globex"],
    }
    first = _accept(w.base, w.uma_key, llama)
    uid = field(first.expect(201), "id", str)
    check("umbrella's first request is accepted", uid != "", first.body)
    r = _usage(rudy, uid, "router_estimate", 1_000, 500)
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    view = _view(w, w.uma_key, uid)
    while objs(view, "holds") == [] and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _view(w, w.uma_key, uid)
    check(
        "the router's estimate is taken and held",
        r.status == 201
        and [field(h, "open", bool) for h in objs(view, "holds")] == [True],
        f"{r.status} {str(view)[:300]}",
    )
    r = _accept(w.base, w.uma_key, llama)
    check("a second is refused 429: one in flight", is_unified(r, 429), r.body[:200])

    r = w.cara.post(f"/api/v1/requests/{uid}/cancel", {})
    check("a customer does not report a cancel (403)", is_unified(r, 403))
    r = rudy.post("/api/v1/requests/req_nope/cancel", {})
    check("an unknown request is 404", is_unified(r, 404), r.body[:200])
    r = rudy.post(
        f"/api/v1/requests/{uid}/cancel",
        {"attempt": {**_cancelled_attempt(), "outcome": "failed"}},
    )
    check(
        "a cancel whose attempt is not the cancelled one is refused 400, and "
        "nothing is cancelled",
        is_unified(r, 400)
        and field(_view(w, w.uma_key, uid), "state", str) == "running",
        r.body[:200],
    )
    r = rudy.post(f"/api/v1/requests/{uid}/cancel", {"attempt": _cancelled_attempt()})
    body = r.expect(200)
    attempt = obj(body, "attempt")
    check(
        "the router cancels it: 200, cancelled and finished, the attempt's "
        "timing buffered as cancelled / client_cancel",
        field(body, "state", str) == "cancelled"
        and nullable(body, "finished_at", str) is not None
        and field(body, "duplicate", bool) is False
        and field(attempt, "outcome", str) == "cancelled"
        and field(attempt, "error_class", str) == "client_cancel",
        f"{r.status} {r.body[:400]}",
    )
    view = _view(w, w.uma_key, uid)
    check(
        "its hold is released and nothing is billed",
        field(view, "state", str) == "cancelled"
        and [
            (field(h, "open", bool), field(h, "reason", str))
            for h in objs(view, "holds")
        ]
        == [(False, "cancelled")]
        and arr(view, "ledger") == [],
        str(view)[:500],
    )
    r = _accept(w.base, w.uma_key, llama)
    second = field(r.expect(201), "id", str)
    check(
        "its place in flight is freed: the next accept is 201",
        second != "",
        r.body[:200],
    )
    r = rudy.post(f"/api/v1/requests/{uid}/cancel", {"attempt": _cancelled_attempt()})
    replay = r.expect(200)
    check(
        "a replay answers 200 duplicate, the attempt not buffered again",
        field(replay, "duplicate", bool) is True and not has(replay, "attempt"),
        r.body[:200],
    )
    r = _usage(rudy, uid, "router_estimate", 2_000, 10)
    check(
        "a new estimate for a cancelled request is refused 409 (it reserves for "
        "a call in flight)",
        is_unified(r, 409),
        r.body[:200],
    )
    r = _usage(rudy, uid, "router_estimate", 1_000, 500)
    check(
        "the estimate taken before the cancel still replays (200 duplicate)",
        field(r.expect(200), "duplicate", bool) is True,
        r.body[:200],
    )
    r = _usage(rudy, uid, "stream_trailer", 1_000, 120)
    check("the trailer of the part that ran is taken (201)", r.status == 201, r.body)
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    view = _view(w, w.uma_key, uid)
    while arr(view, "ratings") == [] and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _view(w, w.uma_key, uid)
    billed = {
        field(x, "metric_code", str): (
            Decimal(field(x, "quantity", str)),
            Decimal(field(x, "amount", str)),
        )
        for x in objs(view, "ledger")
        if field(x, "side", str) == "debit" and nullable(x, "reverses", int) is None
    }
    net = Decimal(field(view, "net", str))
    check(
        "it is billed what was measured — 1,000 in and 120 out, not the 500 "
        "it declared — its net the sum of those lines, and it stays cancelled",
        field(view, "state", str) == "cancelled"
        and "tokens_in" in billed
        and "tokens_out" in billed
        and billed["tokens_in"][0] == 1_000
        and billed["tokens_out"][0] == 120
        and net == sum((amount for _, amount in billed.values()), Decimal(0))
        and net > 0,
        str(view)[:600],
    )
    r = _usage(rudy, second, "stream_trailer", 1_000, 100)
    r = rudy.post(f"/api/v1/requests/{second}/cancel", {})
    check(
        "a request that already succeeded is not cancelled (409)",
        is_unified(r, 409),
        r.body[:200],
    )
    r = Session(w.base).post(
        "/api/v1/batches",
        {
            "model": MISTRAL,
            "mode": "batch",
            "items": [{"custom_id": "c", "tokens_in": 10}],
        },
        headers=bearer(w.cara_key),
    )
    item = field(r.expect(201), "items.0.request_id", str)
    r = rudy.post(f"/api/v1/requests/{item}/cancel", {})
    check("a batch item is not the router's to cancel (409)", is_unified(r, 409))
    w.admin.post(f"/api/quotas/{grant}/end", {"reason": "tour done"})


# ── Routing on what the customer pays ────────────────────────────────────────


def _publish_flex(s: Session, model: str, tin: str, tout: str) -> int:
    """The acting provider's first listing of ``model`` gets a realtime flex
    offer at ``tin`` / ``tout`` per million; its id."""
    model_id = _model_id(s, model)
    active = [
        field(x, "id", int)
        for x in objs(_provider(s), "listings")
        if field(x, "model_id", int) == model_id and field(x, "state", str) == "active"
    ]
    check(f"the provider has an active listing of {model}", active != [], "")
    r = s.post(
        "/api/provider/offers",
        {
            "listing_id": active[0] if active else 0,
            "mode": "realtime",
            "tier": "flex",
            "cards": [_card("flex", tin, tout)],
        },
    )
    offer_id = field(r.expect(201), "id", int)
    check(f"a flex offer at {tin} / {tout} is published", offer_id > 0, r.body)
    return offer_id


def discounted_routing_tour(w: World) -> None:
    print("\n── routing and quotes ranked by what the customer pays ──")
    acme_offer = _publish_flex(w.pat, LLAMA, "1.00", "2.00")
    globex_offer = _publish_flex(w.gil, LLAMA, "0.90", "1.80")
    order = {
        "model": LLAMA,
        "tier": "flex",
        "tokens_in": 1_000_000,
        "max_tokens_out": 0,
        # Ranked by price: the default sort is the inverse-square draw.
        "provider": {"sort": "price"},
    }
    quote_body = {
        "model": LLAMA,
        "tier": "flex",
        "tokens_in": 1_000_000,
        "tokens_out": 0,
    }

    def lines() -> list[tuple[int, Decimal, Decimal]]:
        body = w.cara.post("/api/quote", quote_body).expect(200)
        return [
            (
                field(x, "offer_id", int),
                Decimal(field(x, "cost.amount", str)),
                Decimal(field(x, "net", str)),
            )
            for x in objs(body, "lines")
        ]

    check(
        "before any promotion: globex's cheaper list is first, each net its list",
        lines()
        == [
            (globex_offer, Decimal("0.9"), Decimal("0.9")),
            (acme_offer, Decimal(1), Decimal(1)),
        ],
        str(lines()),
    )
    r = _accept(w.base, w.cara_key, order)
    check(
        "and accept routes to globex",
        field(r.expect(201), "offer_id", int) == globex_offer,
        r.body[:200],
    )
    r = w.pat.post(
        "/api/provider/promotions",
        {
            "code": "flex-launch",
            "kind": "percent",
            "percent_bps": 2000,
            "offer_id": acme_offer,
        },
    )
    check("acme funds −20 % on its flex offer", r.status == 201, r.body[:300])
    check(
        "the quote now ranks acme first: its net 0.80 beneath globex's 0.90, "
        "its list still 1.00",
        lines()
        == [
            (acme_offer, Decimal(1), Decimal("0.8")),
            (globex_offer, Decimal("0.9"), Decimal("0.9")),
        ],
        str(lines()),
    )
    r = _accept(w.base, w.cara_key, order)
    accepted = r.expect(201)
    check(
        "and accept routes to acme's promoted offer, the promotion frozen on it",
        field(accepted, "offer_id", int) == acme_offer
        and len(arr(accepted, "promotions")) == 1,
        r.body[:300],
    )


# ── Dated window exceptions ──────────────────────────────────────────────────


def _weekday_ahead(today: date, days_ahead: int) -> date:
    """The first Monday–Friday at least ``days_ahead`` days after ``today``."""
    day = today + timedelta(days=days_ahead)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _acme_card_at(w: World, day: date, hour: int) -> str:
    """The name of the card acme's llama realtime/standard offer quotes by at
    ``hour``:00 New York time on ``day``."""
    at = datetime.combine(day, time(hour), tzinfo=ZoneInfo(NEW_YORK))
    body = w.cara.post(
        "/api/quote",
        {
            "model": LLAMA,
            "tokens_in": 1_000,
            "tokens_out": 100,
            "at": at.isoformat(),
        },
    ).expect(200)
    names = [
        field(x, "card.name", str)
        for x in objs(body, "lines")
        if field(x, "provider", str) == "acme"
    ]
    return names[0] if names else ""


def _windows(s: Session) -> dict[str, JSONObject]:
    """The acting provider's windows by name."""
    return {field(x, "name", str): x for x in objs(_provider(s), "windows")}


def window_days_tour(w: World) -> None:
    print("\n── dated window exceptions: a holiday on the peak / off-peak pair ──")
    windows = _windows(w.pat)
    peak = field(windows["ny-peak"], "id", int)
    off = field(windows["ny-off-peak"], "id", int)
    check(
        "acme's two windows are listed with no dated exception yet",
        peak and off and arr(windows["ny-peak"], "days") == [],
        str(windows)[:300],
    )
    today = local_date_of(NEW_YORK, utc_now())
    holiday = _weekday_ahead(today, 3)
    after = _weekday_ahead(holiday, 1)
    check(
        "before: a weekday noon in New York is priced by the peak card",
        _acme_card_at(w, holiday, 12) == "peak",
    )

    def put(s: Session, day: date, *entries: dict) -> E2EResponse:
        return s.post(
            "/api/provider/window-days",
            {"local_date": day.isoformat(), "windows": list(entries)},
        )

    closed = {"window_id": peak, "kind": "closed", "spans": []}
    all_day = {
        "window_id": off,
        "kind": "replace",
        "spans": [{"start": "00:00", "end": "24:00"}],
    }
    r = put(w.pat, holiday, closed)
    check(
        "the peak window closed alone is refused 400, naming the offer it would "
        "leave unpriced",
        is_unified(r, 400) and "offer" in detail(r),
        r.body[:300],
    )
    r = put(
        w.pat,
        holiday,
        {
            "window_id": off,
            "kind": "open_extra",
            "spans": [{"start": "10:00", "end": "11:00"}],
        },
    )
    check(
        "extra hours on off-peak inside the peak's weekday hours are refused 400 "
        "(the two cards would overlap)",
        is_unified(r, 400),
        r.body[:300],
    )
    r = put(w.pat, today, closed, all_day)
    check("a date that has begun is refused 400", is_unified(r, 400), r.body[:200])
    r = put(w.gil, holiday, closed)
    check("another provider's window is 404", is_unified(r, 404), r.body[:200])
    r = put(
        w.pat,
        holiday,
        {
            "window_id": peak,
            "kind": "closed",
            "spans": [{"start": "09:00", "end": "10:00"}],
        },
    )
    check("a closed date with spans is refused 400", is_unified(r, 400), r.body[:200])
    r = put(w.pat, holiday, closed, all_day)
    days = objs(r.expect(201), "days")
    check(
        "the pair together: peak closed, off-peak open all day — 201",
        [(field(d, "window_id", int), field(d, "kind", str)) for d in days]
        == [(peak, "closed"), (off, "replace")]
        and objs(days[1], "spans") == [{"start": "00:00", "end": "24:00"}],
        r.body[:400],
    )
    check(
        "that noon is now priced by the off-peak card; the next weekday's noon "
        "still by the peak card",
        _acme_card_at(w, holiday, 12) == "off-peak"
        and _acme_card_at(w, after, 12) == "peak",
    )
    r = put(w.pat, holiday, closed)
    check("a second exception on the date is 409", is_unified(r, 409), r.body[:200])
    shown = _windows(w.pat)
    check(
        "the provider reads both exceptions to come",
        [field(d, "local_date", str) for d in objs(shown["ny-peak"], "days")]
        == [holiday.isoformat()]
        and [field(d, "kind", str) for d in objs(shown["ny-off-peak"], "days")]
        == ["replace"],
        str(shown)[:400],
    )
    listing = _on_sale(w, LLAMA, "windowed-again")
    r = w.pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing,
            "mode": "realtime",
            "tier": "standard",
            "cards": [
                _card("peak", "1.00", "2.00", peak),
                _card("off-peak", "0.50", "1.00", off),
            ],
        },
    )
    check(
        "a new offer on the same pair publishes: its cards still cover the "
        "holiday exactly once",
        r.status == 201,
        r.body[:300],
    )
    end = {"local_date": holiday.isoformat(), "reason": "holiday moved"}
    r = w.pat.post("/api/provider/window-days/end", {**end, "window_ids": [off]})
    check(
        "ending off-peak's alone is refused 400 (the closed peak would leave the "
        "day's peak hours unpriced)",
        is_unified(r, 400),
        r.body[:300],
    )
    r = w.pat.post("/api/provider/window-days/end", {**end, "window_ids": [peak, off]})
    ended = objs(r.expect(200), "days")
    check(
        "both ended together: 200, each with its end and reason",
        len(ended) == 2
        and all(
            nullable(d, "ended_at", str) is not None
            and field(d, "reason", str) == "holiday moved"
            for d in ended
        ),
        r.body[:300],
    )
    check(
        "the noon is priced by the peak card again",
        _acme_card_at(w, holiday, 12) == "peak",
    )
    r = w.pat.post("/api/provider/window-days/end", {**end, "window_ids": [peak]})
    check("ending one no longer there is 400", is_unified(r, 400), r.body[:200])

    # The portal's forms: the same pair set on another date, then ended.
    second = _weekday_ahead(holiday, 7)
    browser = portal_browser(w.base, "pat")
    browser.get("/portal/provider")
    r = portal_form(
        browser,
        "/portal/provider/window-days",
        {
            "local_date": second.isoformat(),
            "window_id": str(peak),
            "kind": "closed",
            "spans": "",
            "window_id_2": str(off),
            "kind_2": "replace",
            "spans_2": "00:00-24:00",
        },
    )
    page = browser.get("/portal/provider").body
    check(
        "the portal's form sets the pair; the page lists both",
        _landed(r, "/portal/provider")
        and f'id="day-{peak}-{second.isoformat()}"' in page
        and f'id="day-{off}-{second.isoformat()}"' in page,
        f"{r.status}",
    )
    check(
        "and the quote on that date follows it",
        _acme_card_at(w, second, 12) == "off-peak",
    )
    r = portal_form(
        browser,
        "/portal/provider/window-days/end",
        {
            "local_date": second.isoformat(),
            "window_id": str(peak),
            "window_id_2": str(off),
        },
    )
    page = browser.get("/portal/provider").body
    check(
        "the portal's End form ends the pair",
        _landed(r, "/portal/provider")
        and f'id="day-{peak}-{second.isoformat()}"' not in page
        and _acme_card_at(w, second, 12) == "peak",
        f"{r.status}",
    )


# ── A reservation cancelled, its unused term given back ──────────────────────


def reservation_cancel_tour(w: World) -> None:
    print("\n── a reservation cancelled: seats back, the unused term reversed ──")
    offers = objs(
        w.uma.get(f"/api/offers?model={MISTRAL}&mode=reserved&tier=standard").expect(
            200
        ),
        "offers",
    )
    check("umbrella is offered a reserved mistral", offers != [], "")
    offer = offers[0] if offers else {}
    order = {
        "model": MISTRAL,
        "offer_id": field(offer, "id", int),
        "seats": 2,
        "hours": 10,
    }
    r = Session(w.base).post("/api/v1/reservations", order, headers=bearer(w.uma_key))
    bought = r.expect(201)
    uid = field(bought, "id", str)
    check(
        "umbrella reserves 2 seats for 10 hours: billed 2 × 10 × 0.50 = 10.00",
        Decimal(field(bought, "billed", str)) == Decimal(10),
        r.body[:300],
    )
    capacity = (
        f"/api/provider/deployments/{field(offer, 'deployment_id', int)}/capacity"
    )
    before = w.gil.get(capacity).expect(200)
    r = Session(w.base).post(
        f"/api/v1/reservations/{uid}/cancel", {}, headers=bearer(w.cara_key)
    )
    check(
        "another organization's reservation is the 404 of one that does not exist",
        is_unified(r, 404),
        r.body[:200],
    )
    r = Session(w.base).post(
        f"/api/v1/reservations/{uid}/cancel",
        {"reason": "project paused"},
        headers=bearer(w.uma_key),
    )
    view = r.expect(200)
    ends = {
        name: datetime.fromisoformat(field(view, name, str))
        for name in ("valid_from", "valid_until")
    }
    billed = Decimal(field(view, "billed", str))
    credits = [x for x in objs(view, "lines") if field(x, "side", str) == "credit"]
    check(
        "cancelled now: its term ends now, the reason kept, and the unused share "
        "after its first hour given back on a credit line — the first hour is "
        "kept whatever happens: it is billed exactly a tenth of 10.00",
        nullable(view, "ended_at", str) is not None
        and field(view, "reason", str) == "project paused"
        and ends["valid_until"] > ends["valid_from"]
        and len(credits) == 1
        and billed == Decimal("1.00"),
        f"{r.status} billed={billed} {r.body[:400]}",
    )
    after = w.gil.get(capacity).expect(200)
    check(
        "its two seats are back in the deployment's inventory",
        field(after, "reserved", int) == field(before, "reserved", int) - 2
        and field(after, "free", int) == field(before, "free", int) + 2,
        f"{before} → {after}",
    )
    r = Session(w.base).post(
        f"/api/v1/reservations/{uid}/cancel", {}, headers=bearer(w.uma_key)
    )
    check("cancelling it again is 409", is_unified(r, 409), r.body[:200])
    r = Session(w.base).post(
        "/api/v1/reservations",
        {**order, "seats": field(after, "free", int)},
        headers=bearer(w.uma_key),
    )
    check(
        "every free seat can be reserved again at once (201)",
        r.status == 201,
        r.body[:300],
    )


# ── main ─────────────────────────────────────────────────────────────────────


def _reserved_offer(w: World) -> int:
    """Umbrella's reserved mistral offer's id, as the catalog offers it."""
    offers = objs(
        w.uma.get(f"/api/offers?model={MISTRAL}&mode=reserved&tier=standard").expect(
            200
        ),
        "offers",
    )
    if not offers:
        raise AssertionError("umbrella is offered no reserved mistral")
    return field(offers[0], "id", int)


def credit_tour(w: World) -> None:
    print("\n── credit: a limit, a payment, a purchase past it ──")
    limit_path = f"/api/credit/{w.umbrella_id}/limit"
    mine = w.uma.get("/api/v1/credit").expect(200)
    check(
        "a member reads its organization's credit: not credit-managed yet "
        "(no limit), what it owes on its receivable",
        nullable(mine, "limit", str) is None
        and Decimal(field(mine, "receivable", str)) >= 0,
        repr(mine),
    )
    r = w.uma.post(limit_path, {"limit": "1000.00"})
    check(
        "a member setting its own credit limit is 403 (the operator's verb)",
        is_unified(r, 403),
        f"{r.status}",
    )
    set_to = w.admin.post(
        limit_path, {"currency": "USD", "limit": "50.00", "reason": "net 30"}
    ).expect(200)
    check(
        "the operator sets a limit: the exposure against it",
        Decimal(field(set_to, "limit", str)) == Decimal("50.00")
        and Decimal(field(set_to, "available", str))
        == Decimal("50.00")
        - Decimal(field(set_to, "receivable", str))
        - Decimal(field(set_to, "held", str)),
        repr(set_to),
    )
    payments = f"/api/credit/{w.umbrella_id}/payments"
    paid = w.admin.post(payments, {"amount": "1.00", "reference": "wire-ops-1"})
    again = w.admin.post(payments, {"amount": "1.00", "reference": "wire-ops-1"})
    check(
        "a payment is recorded (201) and lowers the receivable by it; the same "
        "reference again is 200 and changes nothing",
        paid.status == 201
        and again.status == 200
        and Decimal(field(paid.object(), "receivable", str))
        == Decimal(field(set_to, "receivable", str)) - Decimal("1.00")
        and field(again.object(), "receivable", str)
        == field(paid.object(), "receivable", str),
        f"{paid.status} {again.status} {paid.body[:200]}",
    )
    reverse = "/api/credit/payments/wire-ops-1/reverse"
    reversed_once = w.admin.post(reverse, {"reason": "chargeback"})
    reversed_twice = w.admin.post(reverse, {"reason": "again"})
    check(
        "a payment reversed (a chargeback) puts the receivable back up by it; "
        "reversing it again is 409",
        reversed_once.status == 200
        and field(reversed_once.object(), "receivable", str)
        == field(set_to, "receivable", str)
        and is_unified(reversed_twice, 409),
        f"{reversed_once.status} {reversed_twice.status} {reversed_once.body[:200]}",
    )
    w.admin.post(limit_path, {"limit": "0.00", "reason": "on hold"}).expect(200)
    order = {"model": MISTRAL, "offer_id": _reserved_offer(w), "seats": 1, "hours": 1}
    r = Session(w.base).post("/api/v1/reservations", order, headers=bearer(w.uma_key))
    check(
        "past its limit a reservation is 409 — nothing bought",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    ended = w.admin.post(limit_path, {"limit": None, "reason": "managed"}).expect(200)
    check(
        "ending the line ends credit management",
        nullable(ended, "limit", str) is None,
        repr(ended),
    )
    history_path = f"/api/credit/{w.umbrella_id}/history"
    r = w.uma.get(history_path)
    check(
        "a member reading the operator's credit history is 403",
        is_unified(r, 403),
        f"{r.status}",
    )
    history = w.admin.get(history_path).expect(200)
    lines = objs(history, "lines")
    paid_rows = objs(history, "payments")
    check(
        "the operator's history: every limit it had, newest first, each with "
        "its reason and end; the payment with its reversal",
        [
            (field(line, "set_reason", str), field(line, "end_reason", str))
            for line in lines
        ]
        == [("on hold", "managed"), ("net 30", "on hold")]
        and all(nullable(line, "until", str) is not None for line in lines)
        and len(paid_rows) == 1
        and field(paid_rows[0], "reference", str) == "wire-ops-1"
        and nullable(paid_rows[0], "reversal_reason", str) == "chargeback",
        repr(history)[:600],
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — operating verbs and screens")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        w = _world(runner.url())
        access_close_tour(w)
        grant_end_tour(w)
        review_tour(w)
        contract_tour(w)
        batch_quantities_tour(w)
        cancel_tour(w)
        discounted_routing_tour(w)
        window_days_tour(w)
        reservation_cancel_tour(w)
        credit_tour(w)
    return finish()


if __name__ == "__main__":
    run_main(main)
