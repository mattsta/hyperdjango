#!/usr/bin/env python3
# hyper-test: e2e
"""Route explain, the fallback verb and the declaration re-check end to end
(PA2-5, PA2-6).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``, telemetry on). Then, over HTTP:

  - **explain agrees with accept**: six accepts of acme's and globex's
    standard Llama under the default (seeded, inverse-square) sort, each
    with ``X-Route-Explain: 1``: the 201 carries the route — candidates in
    order, the chosen offer first and flagged, the sort and its seed —
    and ``POST /api/v1/route/explain`` with the same body and that seed
    answers the same order, as does the request's recorded decision
    (``GET /api/v1/requests/{uid}/route``); without a seed explain shows the
    quote's price order; a seed that is not exactly 16 lowercase hex digits
    (a sign, a ``0x``, a capital) is a 400; a member without
    ``inference.accept`` (initech's analyst) may not explain (403);
  - **explaining a refusal**: "EU processing only" explains as
    ``refused_policy`` with the 409 an accept would answer, the fields
    responsible, each excluded offer by stage and reason with the attribute
    codes it failed on, and the policy field's source;
  - **disclosure**: globex's private Mistral (priority, umbrella only) is a
    candidate for umbrella and, for initech, nothing at all — no candidate,
    no exclusion, no count of any kind, the provider never named; under a
    policy excluding it, umbrella reads the offer, the stage and the reason
    (and its accept's 409 carries them), while initech's explain and 409
    read exactly as they did without the policy — nothing that moves with
    another customer's private deals;
  - **a past route does not change**: the recorded explain of a request
    reads the same after the organization's policy changes, and after acme
    makes one of its candidates private to another customer (disclosed by
    the rules in force when it was decided); another organization reads a
    404;
  - **fallback**: after a failed attempt the router's
    ``POST /api/v1/requests/{uid}/fallback`` — asked AT ONCE, before the
    background writer could have written any route decision (the route is
    frozen on the snapshot in the accept's transaction) — makes a NEW
    request on the next frozen candidate (201, linked both ways), closes the failed one
    ``failed`` / ``fallback`` with its estimate's hold released; asking
    again answers the same request (200, ``duplicate``); the new request has
    nothing left to fall back to (409); ``allow_fallbacks: false`` and a
    cancelled request are 409s, an unknown request a 404, a customer a 403;
    under a one-in-flight quota the fallback moves the place (201) and the
    next accept is the 429;
  - **the declaration re-check at rating**: acme promises a 2,000-token
    context; a request whose trailer measures 2,500 opens a
    ``declaration_mismatch`` issue naming the promise; the frozen promise's
    limit is read from the database once per process (a second rating's
    re-check issues no query);
  - **a refused decision row is a recorded drop**: a decision whose row the
    model refuses is left out of the batch and recorded as a
    ``WriterDrop`` under the decision writer's ledger (what
    ``marketplace.route_decision_drops`` reads), the rest of the batch
    written;
  - **metrics**: route decisions by outcome, exclusions by stage and reason,
    fallbacks by result and the perf board's age are exported.

Peak RSS: about 480 MB (this process, the setup subprocess and the native
server; a few dozen requests).

Usage:
    uv run hyper-test e2e_marketplace_route_explain
"""

import asyncio
import os
import sys
import time as time_mod
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


from _marketplace_e2e import is_unified, sign_in, with_db  # noqa: E402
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
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.ledger import LedgerEntry  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    E2EContractError,
    JSONObject,
    excerpt_of,
    field,
    has,
    nullable,
    obj,
    objs,
    strs,
)
from hyperdjango.where import BindValue  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    RouteDecision,
    RouteOutcome,
    WriterDrop,
)
from services.marketplace.perf_board import STALE_AFTER  # noqa: E402
from services.marketplace.rating import frozen_context_limit  # noqa: E402
from services.marketplace.route_decisions import (  # noqa: E402
    DECISIONS_LEDGER,
    DecisionFact,
    persist_decisions,
)

PORT = TEST_PORTS["marketplace_route_explain"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
EXPLAIN_HEADER = {"X-Route-Explain": "1"}

# timing-window: the longest the background decision writer (flushing every
# 0.25 s) may take to write a decision; the wait ends as soon as it is read.
ROUTE_WAIT_SECONDS = 10.0

# timing-window: the longest the durable rating queue may take to pick up a
# task; the wait ends as soon as what it writes is read.
RATING_WAIT_SECONDS = 30.0

# timing-window: the longest the telemetry drain thread may take to publish a
# counter; the wait ends at the first scrape that shows it.
METRICS_WAIT_SECONDS = 10.0


def _llama(**more: str | int | JSONObject | list[str]) -> JSONObject:
    body: JSONObject = {"model": LLAMA, "tokens_in": 1000, "max_tokens_out": 100}
    body.update(more)
    return body


def _offers(route: JSONObject) -> list[int]:
    """A route's candidates' offer ids, in order."""
    return [field(c, "offer_id", int) for c in objs(route, "candidates")]


def _wait(what: str, read: Callable[[], E2EResponse]) -> E2EResponse:
    """``read()`` until it answers 200 or :data:`ROUTE_WAIT_SECONDS` pass."""
    deadline = time_mod.monotonic() + ROUTE_WAIT_SECONDS
    r = read()
    while r.status != 200 and time_mod.monotonic() < deadline:
        time_mod.sleep(0.05)
        r = read()
    if r.status != 200:
        raise E2EContractError(what, "200", str(r.status), r.body[:200])
    return r


def _route(s: Session, uid: str) -> JSONObject:
    """Request ``uid``'s recorded route, once the writer has written it."""
    return _wait(
        f"GET /api/v1/requests/{uid}/route",
        lambda: s.get(f"/api/v1/requests/{uid}/route"),
    ).expect(200)


# ── Explain agrees with accept ───────────────────────────────────────────────


def agreement(cara: Session) -> str:
    print("\n── explain agrees with accept ──")
    first_uid = ""
    for n in range(6):
        r = cara.post("/api/v1/requests", _llama(), headers=EXPLAIN_HEADER)
        body = r.expect(201)
        uid = field(body, "id", str)
        first_uid = first_uid or uid
        route = obj(body, "route")
        seed = field(route, "sort.seed", str)
        order = _offers(route)
        chosen = field(body, "offer_id", int)
        check(
            f"accept {n}: X-Route-Explain carries the route, the chosen offer "
            "first and flagged, the default sort and its seed",
            len(order) == 2
            and order[0] == chosen
            and nullable(route, "chosen_offer_id", int) == chosen
            and field(route, "candidates.0.chosen", bool)
            and not field(route, "candidates.1.chosen", bool)
            and field(route, "sort.by", str) == "default"
            and field(route, "outcome", str) == "routed"
            and len(seed) == 16,
            excerpt_of(route),
        )
        explained = cara.post("/api/v1/route/explain", _llama(seed=seed)).expect(200)
        check(
            f"accept {n}: explain with its seed answers the same order",
            _offers(explained) == order
            and field(explained, "sort.seed", str) == seed
            and nullable(explained, "chosen_offer_id", int) is None,
            f"{_offers(explained)} vs {order}",
        )
        past = _route(cara, uid)
        check(
            f"accept {n}: …and so does its recorded decision",
            _offers(past) == order
            and field(past, "sort.seed", str) == seed
            and nullable(past, "chosen_offer_id", int) == chosen
            and field(past, "outcome", str) == "routed",
            excerpt_of(past),
        )
    quote = cara.post(
        "/api/quote", {"model": LLAMA, "tokens_in": 1000, "tokens_out": 100}
    ).expect(200)
    unseeded = cara.post("/api/v1/route/explain", _llama()).expect(200)
    check(
        "without a seed explain shows the quote's price order",
        _offers(unseeded) == [field(x, "offer_id", int) for x in objs(quote, "lines")]
        and nullable(unseeded, "sort.seed", str) is None,
        excerpt_of(unseeded),
    )
    for bad in (
        "zzzzzzzzzzzzzzzz",
        "-123456789abcdef",
        "0x3456789abcdef0",
        "ABCDEF0123456789",
    ):
        r = cara.post("/api/v1/route/explain", _llama(seed=bad))
        check(f"seed {bad!r} is a 400", is_unified(r, 400), r.body[:200])
    return first_uid


def guarded(ana: Session) -> None:
    print("\n── explain is guarded as accept is ──")
    r = ana.post("/api/v1/route/explain", _llama())
    check(
        "a member without inference.accept (the analyst) may not explain (403)",
        is_unified(r, 403) and not has(r.object(), "policy"),
        r.body[:200],
    )


def refusal(cara: Session) -> None:
    print("\n── explaining a refusal ──")
    r = cara.post(
        "/api/v1/route/explain", _llama(provider={"regions": {"allow": ["eu"]}})
    )
    data = r.expect(200)
    excluded = objs(data, "excluded")
    check(
        "EU processing only explains as the 409 an accept would answer, "
        "naming the field",
        field(data, "outcome", str) == "refused_policy"
        and field(data, "refusal.status", int) == 409
        and strs(data, "refusal.errors.no_offer_matches_policy") == ["regions"]
        and objs(data, "candidates") == []
        and field(data, "policy.sources.regions", str) == "request",
        r.body[:500],
    )
    check(
        "each excluded offer by provider, stage and reason, with the codes it "
        "failed on; none undisclosed",
        len(excluded) == 2
        and {field(e, "provider", str) for e in excluded} == {"acme", "globex"}
        and all(field(e, "stage", str) == "mask" for e in excluded)
        and all(strs(e, "detail") for e in excluded)
        and not has(data, "excluded_undisclosed"),
        excerpt_of(excluded),
    )


# ── Disclosure ───────────────────────────────────────────────────────────────


def _private(**more: JSONObject) -> JSONObject:
    body: JSONObject = {
        "model": MISTRAL,
        "tier": "priority",
        "tokens_in": 100,
        "max_tokens_out": 10,
    }
    body.update(more)
    return body


def disclosure(cara: Session, uma: Session) -> None:
    print("\n── disclosure ──")
    mine = uma.post("/api/v1/route/explain", _private()).expect(200)
    private_id = field(mine, "candidates.0.offer_id", int)
    check(
        "globex's private Mistral is umbrella's candidate",
        field(mine, "candidates.0.provider", str) == "globex"
        and field(mine, "outcome", str) == "routed",
        excerpt_of(mine),
    )
    r = cara.post("/api/v1/route/explain", _private())
    theirs = r.expect(200)
    check(
        "for initech it is nothing: no candidate, no exclusion, no count, the "
        "provider never named",
        objs(theirs, "candidates") == []
        and objs(theirs, "excluded") == []
        and not has(theirs, "excluded_undisclosed")
        and field(theirs, "outcome", str) == "no_offer"
        and "globex" not in r.body,
        r.body[:400],
    )
    plain_refusal = cara.post("/api/v1/requests", _private())
    check(
        "…and its accept is the 409 of nothing on sale, naming nothing",
        is_unified(plain_refusal, 409)
        and not has(plain_refusal.object(), "errors")
        and "globex" not in plain_refusal.body,
        plain_refusal.body[:400],
    )
    deny = {"data_collection": "deny"}
    mine = uma.post("/api/v1/route/explain", _private(provider=deny)).expect(200)
    check(
        "under a policy excluding it, umbrella reads the offer, stage and reason",
        [
            (
                field(e, "offer_id", int),
                field(e, "provider", str),
                field(e, "stage", str),
                field(e, "reason", str),
            )
            for e in objs(mine, "excluded")
        ]
        == [(private_id, "globex", "mask", "attributes_unknown")]
        and not has(mine, "excluded_undisclosed")
        and field(mine, "outcome", str) == "refused_policy",
        excerpt_of(mine),
    )
    r = uma.post("/api/v1/requests", _private(provider=deny))
    check(
        "…and its accept's 409 carries them",
        is_unified(r, 409)
        and strs(r.object(), "errors.excluded_offers")
        == [f"{private_id}:mask:attributes_unknown"]
        and set(obj(r.object(), "errors"))
        == {"no_offer_matches_policy", "excluded", "excluded_offers"},
        r.body[:400],
    )
    r = cara.post("/api/v1/route/explain", _private(provider=deny))
    denied = r.expect(200)
    check(
        "initech, under a policy that would exclude it, reads exactly what it "
        "read without one — candidates, exclusions, outcome",
        (
            objs(denied, "candidates"),
            objs(denied, "excluded"),
            field(denied, "outcome", str),
        )
        == (
            objs(theirs, "candidates"),
            objs(theirs, "excluded"),
            field(theirs, "outcome", str),
        )
        and not has(denied, "excluded_undisclosed")
        and "globex" not in r.body,
        r.body[:400],
    )
    r = cara.post("/api/v1/requests", _private(provider=deny))
    check(
        "…and its accept's 409 is the same body it was without the policy",
        is_unified(r, 409)
        and not has(r.object(), "errors")
        and r.object() == plain_refusal.object()
        and "globex" not in r.body,
        r.body[:400],
    )


def past(cara: Session, uma: Session, uid: str) -> None:
    print("\n── a past route does not change ──")
    before = _route(cara, uid)
    r = cara.put("/api/v1/routing-policy", {"policy": {"data_collection": "deny"}})
    check("initech narrows its policy (201)", r.status == 201, r.body[:200])
    after = _route(cara, uid)
    check(
        "the recorded explain of an earlier request reads the same",
        after == before,
        f"{excerpt_of(before)} vs {excerpt_of(after)}",
    )
    r = cara.delete("/api/v1/routing-policy")
    check("…and clears it again", r.status == 200, r.body[:200])
    r = uma.get(f"/api/v1/requests/{uid}/route")
    check("another organization reads a 404", is_unified(r, 404), r.body[:200])


def past_rules(pat: Session, cara: Session, uma: Session) -> None:
    """A past route disclosed by the rules in force when it was decided: an
    allow rule acme adds afterwards (its Llama offer becomes umbrella's
    alone) hides that offer from initech's NEW routes, never from the route
    already decided."""
    print("\n── a past route under a rule added since ──")
    body = cara.post(
        "/api/v1/requests", _llama(provider={"sort": "price"}), headers=EXPLAIN_HEADER
    ).expect(201)
    uid = field(body, "id", str)
    route = obj(body, "route")
    by_provider = {
        field(c, "provider", str): field(c, "offer_id", int)
        for c in objs(route, "candidates")
    }
    acme_offer = by_provider.get("acme", 0)
    before = _route(cara, uid)
    check(
        "initech's route names acme's Llama offer",
        acme_offer in _offers(before),
        excerpt_of(before),
    )
    umbrella_id = field(uma.get("/api/me").expect(200), "org_id", int)
    predicate = field(
        pat.post(
            "/api/provider/predicates",
            {"code": "explain-umbrella-only", "customer_allow": [umbrella_id]},
        ).expect(201),
        "id",
        int,
    )
    rule = field(
        pat.post(
            f"/api/provider/offers/{acme_offer}/access",
            {"predicate_id": predicate, "effect": "allow"},
        ).expect(201),
        "id",
        int,
    )
    try:
        now = cara.post("/api/v1/route/explain", _llama(provider={"sort": "price"}))
        check(
            "a new explain no longer names acme's offer (it is umbrella's now)",
            acme_offer not in _offers(now.expect(200)),
            now.body[:300],
        )
        after = _route(cara, uid)
        check(
            "the decided route still names it: disclosed by the rules of when "
            "it was decided",
            after == before,
            f"{excerpt_of(before)} vs {excerpt_of(after)}",
        )
    finally:
        r = pat.post(f"/api/provider/offers/{acme_offer}/access/{rule}/close", {})
        check("acme ends the rule again", r.status == 200, r.body[:200])


# ── Fallback ─────────────────────────────────────────────────────────────────


def _hold_open(cara: Session, uid: str) -> bool | None:
    """Whether request ``uid``'s estimate hold is open (None: no hold yet)."""
    holds = objs(cara.get(f"/api/v1/requests/{uid}").expect(200), "holds")
    return None if not holds else field(holds[0], "open", bool)


def _wait_hold(cara: Session, uid: str) -> bool | None:
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
    held = _hold_open(cara, uid)
    while held is None and time_mod.monotonic() < deadline:
        time_mod.sleep(0.05)
        held = _hold_open(cara, uid)
    return held


def fallbacks(cara: Session, rudy: Session) -> None:
    print("\n── fallback ──")
    by_price = {"sort": "price"}
    body = cara.post(
        "/api/v1/requests", _llama(provider=by_price), headers=EXPLAIN_HEADER
    ).expect(201)
    uid = field(body, "id", str)
    order = _offers(obj(body, "route"))
    check("the route has two candidates", len(order) == 2, str(order))
    r = rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "router_estimate",
            "metrics": {"tokens_in": 1000, "tokens_out": 100},
        },
    )
    check("the router's estimate is taken (201)", r.status == 201, r.body[:200])
    check("…and held", _wait_hold(cara, uid) is True)
    r = cara.post(f"/api/v1/requests/{uid}/fallback", {})
    check("a customer may not fall back (403)", is_unified(r, 403), r.body[:200])
    r = rudy.post(f"/api/v1/requests/{uid}/fallback", {})
    fell = r.expect(201)
    child = field(fell, "id", str)
    check(
        "the router falls back: a new request on the next frozen candidate",
        field(fell, "parent", str) == uid
        and child != uid
        and field(fell, "offer_id", int) == order[1]
        and field(fell, "state", str) == "running"
        and field(fell, "parent_state", str) == "failed"
        and not field(fell, "duplicate", bool),
        r.body[:400],
    )
    r = rudy.post(f"/api/v1/requests/{uid}/fallback", {})
    again = r.expect(200)
    check(
        "asking again answers the same request (200, duplicate)",
        field(again, "id", str) == child and field(again, "duplicate", bool),
        r.body[:300],
    )
    parent = cara.get(f"/api/v1/requests/{uid}").expect(200)
    check(
        "the failed request is closed failed / fallback, its hold released",
        field(parent, "state", str) == "failed"
        and field(parent, "error_code", str) == "fallback"
        and _hold_open(cara, uid) is False,
        excerpt_of(parent),
    )
    route = _route(cara, child)
    check(
        "the new request records its route: the remaining candidate, linked "
        "back to the request it fell back from",
        nullable(route, "fallback_of", str) == uid and _offers(route) == [order[1]],
        excerpt_of(route),
    )
    check(
        "…and the failed one's route links forward",
        nullable(_route(cara, uid), "fell_back_to", str) == child,
    )
    r = rudy.post(f"/api/v1/requests/{child}/fallback", {})
    check(
        "the new request has nothing left to fall back to (409)",
        is_unified(r, 409),
        r.body[:200],
    )
    strict = {"sort": "price", "allow_fallbacks": False}
    uid2 = field(
        cara.post("/api/v1/requests", _llama(provider=strict)).expect(201), "id", str
    )
    r = rudy.post(f"/api/v1/requests/{uid2}/fallback", {})
    check(
        "allow_fallbacks: false is a 409 and the request stays in flight",
        is_unified(r, 409)
        and field(cara.get(f"/api/v1/requests/{uid2}").expect(200), "state", str)
        == "running",
        r.body[:200],
    )
    uid3 = field(
        cara.post("/api/v1/requests", _llama(provider=by_price)).expect(201), "id", str
    )
    r = rudy.post(f"/api/v1/requests/{uid3}/cancel", {})
    check("the router cancels another", r.status == 200, r.body[:200])
    r = rudy.post(f"/api/v1/requests/{uid3}/fallback", {})
    check("a cancelled request does not fall back (409)", is_unified(r, 409), r.body)
    r = rudy.post("/api/v1/requests/req_nope/fallback", {})
    check("an unknown request is a 404", is_unified(r, 404), r.body[:200])


async def _org_id(slug: str, db: Database) -> int:
    org = await Organization.objects.using(db).filter(slug=slug).first()
    return 0 if org is None else org.id


def quota_fallback(admin: Session, uma: Session, rudy: Session) -> None:
    print("\n── fallback under a one-in-flight quota ──")
    umbrella = asyncio.run(with_db(DB_URL, lambda db: _org_id("umbrella", db)))
    r = admin.post("/api/quota-plans", {"name": "explain-one", "max_in_flight": 1})
    check("the operator makes a one-in-flight plan", r.status == 201, r.body[:200])
    r = admin.post(
        "/api/quotas", {"org_id": umbrella, "plan": "explain-one", "mode": "realtime"}
    )
    check("in force for umbrella's realtime sales", r.status == 201, r.body[:200])
    uid = field(
        uma.post("/api/v1/requests", _llama(provider={"sort": "price"})).expect(201),
        "id",
        str,
    )
    r = rudy.post(f"/api/v1/requests/{uid}/fallback", {})
    check(
        "the fallback moves umbrella's one place in flight (201)",
        r.status == 201,
        r.body[:300],
    )
    r = uma.post("/api/v1/requests", _llama())
    check(
        "…which the new request holds: the next accept is the 429",
        is_unified(r, 429),
        r.body[:300],
    )


# ── The declaration re-check at rating ──────────────────────────────────────


def _wait_issue(admin: Session, uid: str) -> JSONObject:
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS

    def found() -> JSONObject | None:
        rows = objs(admin.get("/api/issues").expect(200), "issues")
        return next((i for i in rows if nullable(i, "request_id", str) == uid), None)

    issue = found()
    while issue is None and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        issue = found()
    if issue is None:
        raise E2EContractError(
            f"issues[request_id={uid}]", "object", "missing", "GET /api/issues"
        )
    return issue


def declaration(pat: Session, cara: Session, rudy: Session, admin: Session) -> None:
    print("\n── the declaration re-check at rating ──")
    body = cara.post(
        "/api/v1/requests", _llama(allow_providers=["acme"], provider={"sort": "price"})
    ).expect(201)
    deployment = field(body, "deployment_id", int)
    r = pat.put(
        f"/api/provider/deployments/{deployment}/policy",
        {
            "training_use": "never",
            "prompt_retention": "none",
            "operator_jurisdiction": "US",
            "processing_regions": ["us-east"],
            "moderation": "provider",
            "certifications": ["soc2"],
            "supported_parameters": ["tools"],
            "context_limit": 2000,
        },
    )
    promised = field(r.expect(201), "id", int)
    body = cara.post(
        "/api/v1/requests", _llama(allow_providers=["acme"], provider={"sort": "price"})
    ).expect(201)
    uid = field(body, "id", str)
    check(
        "a request of 1,100 declared tokens is routed under the 2,000-token promise",
        nullable(body, "deployment_policy_id", int) == promised,
        excerpt_of(body),
    )
    r = rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1000, "tokens_out": 1500},
        },
    )
    check("its trailer measures 2,500 (201)", r.status == 201, r.body[:200])
    issue = _wait_issue(admin, uid)
    check(
        "the rater opens a declaration_mismatch issue naming the promise",
        field(issue, "kind", str) == "declaration_mismatch"
        and "measured 2500 tokens of context" in field(issue, "detail", str)
        and "promised at most 2000" in field(issue, "detail", str),
        excerpt_of(issue),
    )
    first, again, queries = asyncio.run(
        with_db(DB_URL, lambda db: _limit_twice(promised, db))
    )
    check(
        "the frozen promise's limit is read once per process: the second "
        "re-check issues no query",
        first == 2000 and again == 2000 and queries == [1, 0],
        f"{first} {again} {queries}",
    )


async def _limit_twice(
    policy_id: int, db: Database
) -> tuple[int | None, int | None, list[int]]:
    counts: list[int] = []
    seen: list[str] = []

    def count[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        seen.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(count):
        first = await frozen_context_limit(policy_id, db)
        counts.append(len(seen))
        again = await frozen_context_limit(policy_id, db)
        counts.append(len(seen) - counts[0])
    return first, again, counts


# ── A refused decision row ───────────────────────────────────────────────────


def _fact(uid: str, policy_key: str) -> DecisionFact:
    return DecisionFact(
        uid,
        None,
        utc_now(),
        1,
        None,
        None,
        1,
        1,
        1,
        "USD",
        policy_key,
        7,
        "price",
        [],
        None,
        {},
        {},
        0,
        0,
        False,
        RouteOutcome.NO_OFFER,
        {},
        [],
    )


async def _persist_refused(db: Database) -> tuple[int, int, int]:
    before = await WriterDrop.objects.using(db).filter(ledger=DECISIONS_LEDGER).count()
    entries = [
        LedgerEntry("refused", _fact("req_refused_row", "k" * 500)),
        LedgerEntry("kept", _fact("req_kept_row", "key")),
    ]
    await persist_decisions(entries, db)
    drops = await WriterDrop.objects.using(db).filter(ledger=DECISIONS_LEDGER).all()
    kept = (
        await RouteDecision.objects.using(db)
        .filter(uid__in=["req_refused_row", "req_kept_row"])
        .count()
    )
    return before, sum(d.rows for d in drops), kept


def refused_rows() -> None:
    print("\n── a refused decision row is a recorded drop ──")
    before, dropped, kept = asyncio.run(with_db(DB_URL, _persist_refused))
    check(
        "the refused row is recorded as a drop under the decision ledger; the "
        "rest of the batch is written",
        before == 0 and dropped == 1 and kept == 1,
        f"before={before} dropped={dropped} kept={kept}",
    )


# ── Metrics ──────────────────────────────────────────────────────────────────


def _series(text: str, name: str, labels: dict[str, str]) -> float | None:
    """One sample of a Prometheus exposition by name and exact label set."""
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        head, _, value = line.rpartition(" ")
        rest = head[len(name) :]
        found: dict[str, str] = {}
        if rest.startswith("{") and rest.endswith("}"):
            for pair in rest[1:-1].split(","):
                key, _, raw = pair.partition("=")
                found[key] = raw.strip('"')
        elif rest:
            continue
        if found == labels:
            return float(value)
    return None


def metrics(admin: Session) -> None:
    print("\n── metrics ──")
    wanted = (
        ("hyperdjango_marketplace_route_decisions_total", {"outcome": "routed"}),
        ("hyperdjango_marketplace_route_decisions_total", {"outcome": "no_offer"}),
        (
            "hyperdjango_marketplace_route_exclusions_total",
            {"stage": "mask", "reason": "attributes_unknown"},
        ),
        ("hyperdjango_marketplace_route_fallbacks_total", {"result": "routed"}),
        ("hyperdjango_marketplace_route_fallbacks_total", {"result": "duplicate"}),
        ("hyperdjango_marketplace_route_fallbacks_total", {"result": "not_allowed"}),
        ("hyperdjango_marketplace_perf_board_age_seconds", {}),
        ("hyperdjango_marketplace_circuits_open", {}),
    )
    deadline = time_mod.monotonic() + METRICS_WAIT_SECONDS
    text = admin.get("/metrics").body
    while not _metrics_settled(text, wanted) and time_mod.monotonic() < deadline:
        time_mod.sleep(0.05)
        text = admin.get("/metrics").body
    for name, labels in wanted:
        got = _series(text, name, labels)
        check(f"{name}{labels} is exported", got is not None, str(got))
    routed = _series(text, wanted[3][0], wanted[3][1])
    age = _series(text, wanted[6][0], wanted[6][1])
    opened = _series(text, wanted[7][0], wanted[7][1])
    check(
        "two fallbacks routed, the perf board fresh, no circuit open",
        _metrics_settled(text, wanted),
        f"fallbacks routed={routed} board age={age} circuits open={opened}",
    )


def _metrics_settled(text: str, wanted: tuple[tuple[str, dict[str, str]], ...]) -> bool:
    """Every wanted series exported, two fallbacks routed, the board built and
    within its stale bound, no circuit open.

    Each sample is compared as the number it is: an age of 0 is a board built
    in the last second — the freshest there is — and never reads as absent
    (a gauge of -1 is the one "never built")."""
    if any(_series(text, name, labels) is None for name, labels in wanted):
        return False
    routed = _series(text, wanted[3][0], wanted[3][1])
    age = _series(text, wanted[6][0], wanted[6][1])
    opened = _series(text, wanted[7][0], wanted[7][1])
    return (
        routed is not None
        and routed >= 2
        and age is not None
        and 0 <= age < STALE_AFTER
        and opened == 0
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — route explain, fallback, declaration re-check")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    server_env = {
        **env,
        "HYPER_TELEMETRY_ENABLED": "1",
        "HYPER_TELEMETRY_DRAIN_INTERVAL_SECONDS": "0.05",
        # The scrape is 503 past STALE_INTERVALS drain intervals (default 5:
        # 0.25 s here, a busy runner's pause); 1000 is 50 s, as for hypermanager.
        "HYPER_TELEMETRY_DRAIN_STALE_INTERVALS": "1000",
    }
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        pat = sign_in(base, "pat")
        cara = sign_in(base, "cara")
        uma = sign_in(base, "uma")
        rudy = sign_in(base, "rudy")
        uid = agreement(cara)
        guarded(sign_in(base, "ana"))
        refusal(cara)
        disclosure(cara, uma)
        past(cara, uma, uid)
        past_rules(pat, cara, uma)
        fallbacks(cara, rudy)
        quota_fallback(admin, uma, rudy)
        declaration(pat, cara, rudy, admin)
        refused_rows()
        metrics(admin)
    return finish()


if __name__ == "__main__":
    run_main(main)
