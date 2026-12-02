#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's provider and customer portal end to end (step 10).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). The portal is server-rendered pages over the same verbs the
JSON API answers with; these checks drive it the way a browser does — the
platform's sign-in form, pages, forms carrying the CSRF token, redirects with
a flash message — and compare what a page shows with what the API says:

  - **every role has its pages**: pat (owner, publisher, reporter), pia
    (publisher only), rex (reporter only), cara (owner, buyer), bea (buyer
    only) each sign in through the form and land on the portal; a publisher
    reads the listings, offers, promotions and payable pages, a reporter and a
    buyer are refused them (403); only an organization owner or admin reads
    the webhooks page; an anonymous browser is sent to sign in;
  - **disclosure**: another organization's request, batch, issue and
    statement are the 404 of one that does not exist — the API's own answer;
  - **CSRF**: a form posted without the token is refused (403) and writes
    nothing;
  - **publish through the portal**: pia creates a listing, activates it, adds
    a deployment, publishes an offer on it and closes it — every step a form
    posting to the same verb — and the API sees each (the offer routable to a
    customer while on sale, gone once closed); a refused form (a price that
    is not a number) lands back with the verb's own 400 detail as a flash;
  - **issues by the decider rules**: cara opens a usage dispute on a request
    globex sold; rex (globex's reporter, the counterparty) is offered only
    "answer" and answers; cara (the opener) is offered only "withdraw" and
    withdraws; the history is the API's;
  - **quote**: the quote page prices the same lines as ``POST /api/quote``,
    and htmx gets the lines alone (``Vary: HX-Request``);
  - **webhooks**: cara registers an endpoint through the portal (its secret
    shown once), pauses it and removes it;
  - **statements**: with the platform's wall clock moved past the month (in
    this process), the period is closed; the statements page of a customer and
    of a provider shows, per period and currency, the totals
    ``GET /api/statements`` states, and each statement's page its total.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_portal
"""

import asyncio
import os
import re
import sys
import time as time_mod
import urllib.parse
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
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
    http_post,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    nullable,
    objs,
    strs,
)
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    LedgerEntry,
    RequestSnapshot,
)
from services.marketplace.periods import period_end, period_of  # noqa: E402
from services.marketplace.reports import finalize_due_usage  # noqa: E402
from services.marketplace.settlement import close_period  # noqa: E402

PORT = TEST_PORTS["marketplace_portal"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The close this file runs in process announces each statement through the
# webhook outbox; its delivery jobs go on a queue of this file's that is
# never started (the checks read the statements, not a receiver).
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.portal_e2e"))

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
USD = "USD"
LOOPBACK_NETWORK = "127.0.0.1/32"
HOOK_URL = f"http://127.0.0.1:{TEST_PORTS['marketplace_portal_hook']}/portal"
ONE_SECOND = timedelta(seconds=1)

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating; the wait ends as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

_STATEMENT_TOTAL = re.compile(r'data-statement="([^"]+)">([^<]+)<')
_DETAIL_TOTAL = re.compile(r'id="statement-total">([^<]+)<')


# ── Helpers ──────────────────────────────────────────────────────────────────


def _flash(s: Session, path: str) -> str:
    """The page ``path`` a redirect landed on."""
    return s.get(path).body


def _landed(r: E2EResponse, path: str) -> bool:
    return r.status == 303 and r.headers.get("location") == path


def _listing_state(s: Session, listing_id: int) -> str:
    """One of the acting provider's listings' state, as the API reads it."""
    return field(_listing(s, listing_id), "state", str)


def _listings(s: Session) -> list[JSONObject]:
    """The acting provider's listings, as the API reads them."""
    return objs(s.get("/api/provider").expect(200), "listings")


def _listing(s: Session, listing_id: int) -> JSONObject:
    """One of the acting provider's listings; it must be listed."""
    found = [x for x in _listings(s) if field(x, "id", int) == listing_id]
    check(f"listing {listing_id} is the API's", len(found) == 1, f"{len(found)}")
    return found[0]


def _offers(s: Session) -> list[JSONObject]:
    """The acting provider's offers, as the API reads them."""
    return objs(s.get("/api/provider").expect(200), "offers")


def _index_ids(s: Session, query: str) -> list[int]:
    """The ids of the offers a customer's offer index lists."""
    index = s.get(f"/api/offers?{query}").expect(200)
    return [field(o, "id", int) for o in objs(index, "offers")]


def _accept(base: str, key: str, model: str, provider: str) -> str:
    r = Session(base).post(
        "/api/v1/requests",
        {
            "model": model,
            "tokens_in": 10_000,
            "max_tokens_out": 2_000,
            "allow_providers": [provider],
        },
        headers=bearer(key),
    )
    uid = field(r.expect(201), "id", str)
    check(f"a request on {provider}'s {model} is accepted", uid != "", r.body[:200])
    return uid


def _trailer(router: Session, uid: str) -> None:
    r = router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 10_000, "tokens_out": 2_800},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        f"the router's trailer for {uid[:12]}… is taken", r.status == 201, r.body[:200]
    )


def _request_view(base: str, key: str, uid: str) -> JSONObject:
    return Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)


def _wait_rated(base: str, key: str, uid: str) -> JSONObject:
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
    view = _request_view(base, key, uid)
    while arr(view, "ratings") == [] and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _request_view(base, key, uid)
    check(f"request {uid[:12]}… is rated", arr(view, "ratings") != [], str(view)[:300])
    return view


@dataclass(slots=True)
class World:
    """What the tours share."""

    base: str
    admin: Session
    rudy: Session
    people: dict[str, Session] = dataclass_field(default_factory=dict)
    keys: dict[str, str] = dataclass_field(default_factory=dict)
    uids: dict[str, str] = dataclass_field(default_factory=dict)
    batch: str = ""
    issue: str = ""


# ── Roles ────────────────────────────────────────────────────────────────────

PUBLISHER_PAGES = (
    "/portal/provider",
    "/portal/provider/offers",
    "/portal/provider/promotions",
    "/portal/provider/usage",
    "/portal/provider/contract",
)
MEMBER_PAGES = (
    "/portal/",
    "/portal/quote",
    "/portal/requests",
    "/portal/batches",
    "/portal/account",
    "/portal/quotas",
    "/portal/issues",
    "/portal/statements",
)


def roles_tour(w: World) -> None:
    print("\n── every role has its pages ──")
    anon = Session(w.base)
    r = anon.get("/portal/")
    check(
        "an anonymous browser is sent to sign in",
        r.status in (302, 303) and r.headers.get("location", "").startswith("/login"),
        f"{r.status} {r.headers.get('location')}",
    )
    r = anon.get("/")
    check(
        "the root sends a browser to the portal",
        r.headers.get("location") == "/portal/",
        str(r.headers),
    )
    expected = {
        # who: (roles on the home page, publisher pages open, webhooks open)
        "pat": ("owner, publisher, reporter", True, True),
        "pia": ("publisher", True, False),
        "rex": ("reporter", False, False),
        "cara": ("billing_admin, buyer, owner", False, True),
        "bea": ("buyer", False, False),
    }
    for who, (roles, publishes, admins) in expected.items():
        s = portal_browser(w.base, who)
        w.people[who] = s
        home = s.get("/portal/")
        check(
            f"{who}'s portal names the roles it acts with ({roles})",
            home.status == 200 and f"roles: {roles}." in home.body,
            f"{home.status} {home.body[:400]}",
        )
        for path in MEMBER_PAGES:
            r = s.get(path)
            check(
                f"{who} reads {path} (200)",
                r.status == 200,
                f"{r.status} {r.body[:200]}",
            )
        for path in PUBLISHER_PAGES:
            r = s.get(path)
            want = 200 if publishes else 403
            check(
                f"{who} → {path} is {want}",
                r.status == want,
                f"{r.status} {r.body[:200]}",
            )
        r = s.get("/portal/webhooks")
        want = 200 if admins else 403
        check(f"{who} → /portal/webhooks is {want}", r.status == want, f"{r.status}")
        nav_publishes = 'href="/portal/provider/offers"' in home.body
        check(
            f"{who}'s navigation offers the publisher's pages only to a publisher",
            nav_publishes == publishes,
            "",
        )
    rex_home = w.people["rex"].get("/portal/").body
    check(
        "a reporter's home says how its organization reports usage",
        "POST /api/provider/reports" in rex_home,
        rex_home[:300],
    )


# ── Traffic the pages show ───────────────────────────────────────────────────


def traffic(w: World) -> None:
    print("\n── traffic: requests, a batch, ratings ──")
    w.keys["cara"] = mint_key(w.people["cara"], "initech", "portal")
    uma = sign_in(w.base, "uma")
    w.people["uma"] = uma
    w.keys["uma"] = mint_key(uma, "umbrella", "portal")
    w.uids["cara"] = _accept(w.base, w.keys["cara"], MISTRAL, "globex")
    w.uids["uma"] = _accept(w.base, w.keys["uma"], MISTRAL, "globex")
    for who in ("cara", "uma"):
        _trailer(w.rudy, w.uids[who])
        _wait_rated(w.base, w.keys[who], w.uids[who])
    r = Session(w.base).post(
        "/api/v1/batches",
        {
            "model": MISTRAL,
            "items": [{"custom_id": "a", "tokens_in": 100, "max_tokens_out": 10}],
        },
        headers=bearer(w.keys["uma"]),
    )
    w.batch = field(r.expect(201), "id", str)
    check("umbrella submits a batch (201)", w.batch != "", r.body[:200])


def customer_pages(w: World) -> None:
    print("\n── the customer's pages read the API's documents ──")
    cara = w.people["cara"]
    uid = w.uids["cara"]
    page = cara.get("/portal/requests").body
    check("the requests page lists the request", uid in page, page[:300])
    net = field(_request_view(w.base, w.keys["cara"], uid), "net", str)
    detail = cara.get(f"/portal/requests/{uid}").body
    check(
        "the request page shows the net the API states (0.072, the worked example)",
        f'id="net">{net}<' in detail and net == "0.072",
        f"{net} {detail[-600:]}",
    )
    account = cara.get("/portal/account").body
    check(
        "the receivable page lists the request with its net",
        uid in account and "0.072" in account,
        "",
    )
    uma_batches = w.people["uma"].get("/portal/batches").body
    check("umbrella's batches page lists its batch", w.batch in uma_batches, "")
    r = w.people["uma"].get(f"/portal/batches/{w.batch}")
    check(
        "umbrella reads its batch's page",
        r.status == 200 and "in_progress" in r.body,
        f"{r.status}",
    )
    quotas = cara.get("/portal/quotas")
    check(
        "the quotas page shows the pools",
        quotas.status == 200 and "realtime" in quotas.body,
        "",
    )

    print("\n── quote ──")
    q = f"/portal/quote?model={urllib.parse.quote(MISTRAL)}&tokens_in=10000&tokens_out=2800"
    page = cara.get(q)
    api = cara.post(
        "/api/quote", {"model": MISTRAL, "tokens_in": 10_000, "tokens_out": 2_800}
    ).expect(200)
    amounts = [field(line, "cost.amount", str) for line in objs(api, "lines")]
    check(
        "the quote page prices the lines POST /api/quote prices",
        page.status == 200
        and amounts != []
        and all(f"{a} USD" in page.body for a in amounts)
        and page.body.count('class="quote-line"') == len(amounts),
        f"{amounts} {page.body[-800:]}",
    )
    part = cara.get(q, headers={"HX-Request": "true"})
    check(
        "htmx gets the lines alone, varying on HX-Request",
        part.status == 200
        and "<html" not in part.body
        and 'class="quote-line"' in part.body
        and "hx-request" in part.headers.get("vary", "").lower(),
        f"{part.headers.get('vary')} {part.body[:200]}",
    )
    bad = cara.get("/portal/quote?model=no%2Fsuch")
    check(
        "a quote the verb refuses shows its refusal beside the form",
        bad.status == 200
        and 'class="flash error"' in bad.body
        and "in the catalog" in bad.body
        and 'class="quote-line"' not in bad.body,
        bad.body[-500:],
    )


def disclosure_tour(w: World) -> None:
    print("\n── disclosure: another organization's objects are 404 ──")
    cara = w.people["cara"]
    for path in (
        f"/portal/requests/{w.uids['uma']}",
        f"/portal/batches/{w.batch}",
    ):
        r = cara.get(path)
        check(
            f"initech → {path.split('/')[2]} of umbrella is 404",
            r.status == 404,
            f"{r.status}",
        )
    r = cara.get("/portal/requests/req_does_not_exist")
    check(
        "a request that does not exist is the same 404", r.status == 404, f"{r.status}"
    )


def csrf_tour(w: World) -> None:
    print("\n── CSRF ──")
    pia = w.people["pia"]
    before = _listings(pia)
    cookies = "; ".join(f"{k}={v}" for k, v in pia.cookie_jar.items())
    r = http_post(
        f"{w.base}/portal/provider/listings",
        body=urllib.parse.urlencode({"model": LLAMA, "display_name": "forged"}),
        content_type="application/x-www-form-urlencoded",
        headers={"Cookie": cookies},
    )
    after = _listings(pia)
    check(
        "a form posted with the session cookie and no CSRF token is refused (403) "
        "and writes nothing",
        r.status == 403 and len(after) == len(before),
        f"{r.status} {len(before)}→{len(after)}",
    )
    r = portal_form(w.people["rex"], "/portal/provider/listings", {"model": LLAMA})
    check(
        "a reporter's publish form is refused by the guard (403)",
        r.status == 403,
        f"{r.status}",
    )


def publish_tour(w: World) -> None:
    print("\n── publish through the portal ──")
    pia = w.people["pia"]
    r = portal_form(
        pia,
        "/portal/provider/listings",
        {
            "model": LLAMA,
            "display_name": "Llama via portal",
            "provider_ref": "portal-1",
        },
    )
    check(
        "pia's listing form lands back on the listings page",
        _landed(r, "/portal/provider"),
        f"{r.status} {r.body[:200]}",
    )
    page = _flash(pia, "/portal/provider")
    check(
        "the page shows the flash and the new draft listing",
        "Listing created" in page and "Llama via portal" in page,
        "",
    )
    created = [
        x for x in _listings(pia) if field(x, "display_name", str) == "Llama via portal"
    ]
    check("the API lists it once", len(created) == 1, str(created))
    listing = created[0]
    lid = field(listing, "id", int)
    check(
        "the API lists it as a draft",
        field(listing, "state", str) == "draft",
        str(listing),
    )
    r = portal_form(
        pia,
        f"/portal/provider/listings/{lid}/deployments",
        {"region": "eu-north", "quantization": "fp8"},
    )
    check(
        "a deployment is added through the form",
        _landed(r, "/portal/provider"),
        f"{r.status}",
    )
    r = portal_form(pia, f"/portal/provider/listings/{lid}/state", {"state": "active"})
    page = _flash(pia, "/portal/provider")
    check(
        "a publisher cannot put its own draft on sale: the form lands back with "
        "the verb's 400 (the operator's review decides)",
        _landed(r, "/portal/provider") and "Refused (400)" in page,
        f"{r.status}",
    )
    r = portal_form(
        pia,
        f"/portal/provider/listings/{lid}/state",
        {"state": "in_review", "reason": "first llama"},
    )
    check(
        "the listing is submitted for review through the form",
        _landed(r, "/portal/provider") and _listing_state(pia, lid) == "in_review",
        f"{r.status}",
    )
    operator = portal_browser(w.base, "admin", ADMIN_PASSWORD)
    queue = operator.get("/portal/operator/reviews")
    check(
        "the operator's review page lists it, with the provider's note",
        queue.status == 200
        and f'id="review-listing-{lid}"' in queue.body
        and "first llama" in queue.body,
        f"{queue.status}",
    )
    r = portal_form(
        operator,
        f"/portal/operator/reviews/{lid}",
        {"decision": "reject", "reason": "name the quantization"},
    )
    check(
        "the operator rejects it with a reason: back to a draft",
        _landed(r, "/portal/operator/reviews") and _listing_state(pia, lid) == "draft",
        f"{r.status}",
    )
    page = _flash(pia, "/portal/provider")
    check(
        "the provider's page shows the rejection and its reason",
        f'id="review-{lid}"' in page and "name the quantization" in page,
        "",
    )
    r = portal_form(
        pia, f"/portal/provider/listings/{lid}/state", {"state": "in_review"}
    )
    r = portal_form(
        operator, f"/portal/operator/reviews/{lid}", {"decision": "approve"}
    )
    check(
        "resubmitted, the operator approves it through the review page",
        _landed(r, "/portal/operator/reviews"),
        f"{r.status}",
    )
    listing = _listing(pia, lid)
    check(
        "the API has it active with its deployment",
        field(listing, "state", str) == "active"
        and len(objs(listing, "deployments")) == 1,
        str(listing),
    )
    deployment = field(listing, "deployments.0.id", int)
    r = portal_form(
        pia, f"/portal/provider/deployments/{deployment}/capacity", {"seats": "3"}
    )
    capacity = pia.get(f"/api/provider/deployments/{deployment}/capacity").expect(200)
    check(
        "its capacity is declared through the form",
        _landed(r, "/portal/provider") and field(capacity, "seats", int) == 3,
        str(capacity),
    )

    offer_form = {
        "listing_id": str(lid),
        "mode": "realtime",
        "tier": "priority",
        "predicate_id": "",
        "deployment_id": str(deployment),
        "card_name": "portal",
        "currency": "USD",
        # Two metric prices of the form's four rows, input and output tokens
        # per million — ordinary metrics.
        "metric_1": "tokens_in",
        "amount_1": "not-a-price",
        "unit_1": "M_tokens",
        "metric_2": "tokens_out",
        "amount_2": "0.50",
        "unit_2": "M_tokens",
    }
    r = portal_form(pia, "/portal/provider/offers", offer_form)
    page = _flash(pia, "/portal/provider/offers")
    check(
        "a refused publish lands back with the verb's own 400 as a flash",
        _landed(r, "/portal/provider/offers") and "Refused (400)" in page,
        page[:600],
    )
    r = portal_form(pia, "/portal/provider/offers", {**offer_form, "amount_1": "0.25"})
    page = _flash(pia, "/portal/provider/offers")
    offers = [o for o in _offers(pia) if field(o, "listing_id", int) == lid]
    check(
        "the offer is published through the form and the API has it with its card",
        _landed(r, "/portal/provider/offers")
        and "Offer published" in page
        and len(offers) == 1
        and field(offers[0], "open", bool)
        and field(offers[0], "tier", str) == "priority"
        and {
            (field(p, "dimension", str), Decimal(field(p, "amount", str)))
            for p in objs(offers[0], "cards.0.prices")
        }
        == {("tokens_in", Decimal("0.25")), ("tokens_out", Decimal("0.50"))},
        str(offers)[:500],
    )
    offer_id = field(offers[0], "id", int)
    index_query = f"model={LLAMA}&mode=realtime&tier=priority"
    listed = _index_ids(w.people["cara"], index_query)
    check(
        "a customer's offer index has it at once",
        offer_id in listed,
        str(listed)[:300],
    )
    r = portal_form(
        pia, f"/portal/provider/offers/{offer_id}/close", {"reason": "portal test"}
    )
    offers = [o for o in _offers(pia) if field(o, "id", int) == offer_id]
    listed = _index_ids(w.people["cara"], index_query)
    check(
        "closing it through the form ends it (with its reason) and takes it out of the index",
        _landed(r, "/portal/provider/offers")
        and len(offers) == 1
        and not field(offers[0], "open", bool)
        and field(offers[0], "reason", str) == "portal test"
        and offer_id not in listed,
        str(offers)[:300],
    )
    r = portal_form(
        pia,
        "/portal/provider/promotions",
        {
            "code": "portal-10",
            "kind": "percent",
            "percent_bps": "1000",
            "listing_id": str(lid),
        },
    )
    promos = objs(pia.get("/api/provider/promotions").expect(200), "promotions")
    check(
        "a promotion is published through the form",
        _landed(r, "/portal/provider/promotions")
        and any(field(p, "code", str) == "portal-10" for p in promos),
        str(promos)[:300],
    )
    r = portal_form(pia, "/portal/provider/promotions/portal-10/end", {})
    promos = objs(pia.get("/api/provider/promotions").expect(200), "promotions")
    check(
        "and ended through the form",
        any(
            field(p, "code", str) == "portal-10"
            and nullable(p, "valid_until", str) is not None
            for p in promos
        ),
        str(promos)[:300],
    )


def issues_tour(w: World) -> None:
    print("\n── issues by the decider rules ──")
    cara, rex = w.people["cara"], w.people["rex"]
    r = portal_form(
        cara,
        "/portal/issues",
        {
            "subject": "request",
            "id": w.uids["cara"],
            "kind": "usage_dispute",
            "detail": "the completion looks long",
        },
    )
    issues = objs(cara.get("/api/v1/issues").expect(200), "issues")
    mine = [i for i in issues if nullable(i, "request_id", str) == w.uids["cara"]]
    check("the API lists cara's dispute once", len(mine) == 1, str(issues)[:300])
    w.issue = field(mine[0], "id", str)
    check(
        "cara opens a usage dispute through the form",
        _landed(r, "/portal/issues") and field(mine[0], "state", str) == "open",
        str(mine)[:300],
    )
    rex_page = rex.get("/portal/issues").body
    block = rex_page[rex_page.find(f'id="issue-{w.issue}"') :]
    block = block[
        : block.find('class="card issue"', 10)
        if 'class="card issue"' in block[10:]
        else len(block)
    ]
    check(
        "rex (globex's reporter, the counterparty) is offered answer, never withdraw",
        f"/portal/issues/{w.issue}/answer" in block
        and f"/portal/issues/{w.issue}/withdraw" not in block,
        block[:500],
    )
    cara_page = cara.get(f"/portal/issues/{w.issue}").body
    check(
        "cara (the opener) is offered withdraw, never answer",
        f"/portal/issues/{w.issue}/withdraw" in cara_page
        and f"/portal/issues/{w.issue}/answer" not in cara_page,
        "",
    )
    r = portal_form(
        cara, f"/portal/issues/{w.issue}/answer", {"note": "answering my own"}
    )
    page = _flash(cara, "/portal/issues")
    check(
        "the opener's answer is refused by the verb (403, as a flash)",
        _landed(r, "/portal/issues") and "Refused (403)" in page,
        page[:500],
    )
    r = portal_form(
        rex,
        f"/portal/issues/{w.issue}/answer",
        {"note": "the trailer matches our logs"},
    )
    check("rex answers through the form", _landed(r, "/portal/issues"), f"{r.status}")
    r = portal_form(cara, f"/portal/issues/{w.issue}/withdraw", {"note": "fine"})
    view = cara.get(f"/api/v1/issues/{w.issue}").expect(200)
    check(
        "cara withdraws; the API's history is open → answered → withdrawn",
        _landed(r, "/portal/issues")
        and [field(h, "state", str) for h in objs(view, "history")]
        == ["open", "answered", "withdrawn"],
        str(view)[:400],
    )
    detail = cara.get(f"/portal/issues/{w.issue}").body
    check(
        "the issue page shows no move once it is final",
        "/withdraw" not in detail and "/answer" not in detail,
        "",
    )
    r = w.people["uma"].get(f"/portal/issues/{w.issue}")
    check("umbrella → initech's issue is 404", r.status == 404, f"{r.status}")
    r = portal_form(
        w.people["bea"], f"/portal/issues/{w.issue}/withdraw", {"note": "x"}
    )
    page = _flash(w.people["bea"], "/portal/issues")
    check(
        "a buyer of the opener's organization may not reopen a final issue (409 flash)",
        "Refused (409)" in page,
        page[:400],
    )


def _endpoints(s: Session) -> list[JSONObject]:
    """The acting organization's webhook endpoints, as the API reads them."""
    return objs(s.get("/api/webhooks").expect(200), "endpoints")


def webhooks_tour(w: World) -> None:
    print("\n── webhooks ──")
    cara = w.people["cara"]
    r = portal_form(
        cara,
        "/portal/webhooks",
        {"url": HOOK_URL, "description": "portal", "event_types": ["batch.completed"]},
    )
    secret = re.search(r'id="secret">([^<]+)<', r.body)
    ours = [e for e in _endpoints(cara) if field(e, "url", str) == HOOK_URL]
    check(
        "an endpoint registered through the portal shows its secret once and is the API's",
        r.status == 200
        and secret is not None
        and len(ours) == 1
        and strs(ours[0], "event_types") == ["batch.completed"],
        f"{r.status} {r.body[-500:]}",
    )
    hook_id = field(ours[0], "id", int)
    check(
        "the page showing the secret — and every portal page — is never stored "
        "by a cache (Cache-Control: no-store)",
        "no-store" in r.headers.get("cache-control", "")
        and "no-store" in cara.get("/portal/").headers.get("cache-control", ""),
        f"{r.headers.get('cache-control')!r}",
    )
    r = portal_form(cara, f"/portal/webhooks/{hook_id}/active", {"active": "false"})
    paused = [e for e in _endpoints(cara) if field(e, "id", int) == hook_id]
    check(
        "it is paused through the form",
        _landed(r, "/portal/webhooks")
        and len(paused) == 1
        and field(paused[0], "active", bool) is False,
        str(paused),
    )
    r = portal_form(cara, f"/portal/webhooks/{hook_id}/delete", {})
    left = [e for e in _endpoints(cara) if field(e, "id", int) == hook_id]
    check(
        "and removed through the form",
        _landed(r, "/portal/webhooks") and left == [],
        str(left),
    )


# ── Statements ───────────────────────────────────────────────────────────────


async def _close_the_month() -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        last = (
            await RequestSnapshot.objects.using(db).order_by("-report_due_at").first()
        )
        period = period_of(utc_now())
        target: datetime = max(period_end(period), last.report_due_at) + ONE_SECOND
        with shifted_wall_clock() as clock:
            clock.advance_past(target)
            await finalize_due_usage(engine=MeterEngine(db), db=db)
            await close_period(USD, period, by=None, db=db)
    finally:
        await db.disconnect()


def _statements(s: Session) -> list[JSONObject]:
    """The acting organization's statements, as the API lists them."""
    return objs(s.get("/api/statements").expect(200), "statements")


def statements_tour(w: World) -> None:
    print("\n── statements: the page and the API agree ──")
    asyncio.run(_close_the_month())
    gil = portal_browser(w.base, "gil")
    for who, s in (("uma", w.people["uma"]), ("cara", w.people["cara"]), ("gil", gil)):
        api = _statements(s)
        page = s.get("/portal/statements").body
        shown = dict(_STATEMENT_TOTAL.findall(page))
        check(
            f"{who}'s statements page shows, per period and currency, every total "
            "GET /api/statements states",
            api != []
            and shown == {field(st, "id", str): field(st, "total", str) for st in api}
            and all(
                f'id="period-{field(st, "period", str)}-{field(st, "currency", str)}"'
                in page
                for st in api
            ),
            f"{shown} {api}",
        )
        for st in api:
            sid = field(st, "id", str)
            detail = s.get(f"/portal/statements/{sid}")
            total = field(s.get(f"/api/statements/{sid}").expect(200), "total", str)
            found = _DETAIL_TOTAL.search(detail.body)
            check(
                f"{who}'s statement {sid} page total is the API's ({total})",
                detail.status == 200 and found is not None and found.group(1) == total,
                f"{detail.status}",
            )
    views = {field(st, "view", str) for st in _statements(gil)}
    check(
        "globex's page shows its provider settlement",
        views == {"provider_settlement"},
        str(views),
    )
    uma_statement = field(
        w.people["uma"].get("/api/statements").expect(200), "statements.0.id", str
    )
    r = w.people["cara"].get(f"/portal/statements/{uma_statement}")
    check("initech → umbrella's statement is 404", r.status == 404, f"{r.status}")


async def _balanced() -> list:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        return await unbalanced_groups(LedgerEntry, db=db)
    finally:
        await db.disconnect()


def main() -> bool:
    print("=" * 64)
    print("marketplace — the provider and customer portal")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    server_env = {
        **env,
        # The endpoint the portal registers is on loopback; nothing listens.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
    }
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        rudy = sign_in(base, "rudy")
        w = World(base=base, admin=admin, rudy=rudy)
        roles_tour(w)
        traffic(w)
        customer_pages(w)
        disclosure_tour(w)
        csrf_tour(w)
        publish_tour(w)
        issues_tour(w)
        webhooks_tour(w)
        statements_tour(w)
    check("every request's lines balance at the end", asyncio.run(_balanced()) == [])
    return finish()


if __name__ == "__main__":
    run_main(main)
