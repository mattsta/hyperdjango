#!/usr/bin/env python3
# hyper-test: e2e
"""Marketplace prices in any unit, end to end: every metric an ordinary price.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). A card is a uniform list of per-metric prices, each in any
registered unit of the metric's dimension with a billing granularity
(``hyperdjango.units``, ``hyperdjango.metrics_catalog``); no metric is
special, tokens included. The seed's cards, rated exactly:

  - **characters per 1K, rounded up** (acme's kokoro-82m text-to-speech):
    0.015 per 1K characters, each request's characters rounded UP to a whole
    thousand — a declared 1,001 quotes 2K = 0.03; the router's 1,001
    characters rate 0.03, the line stating 2,000 characters billed;
  - **audio per minute, billed per started second** (the same card): 0.006
    per minute of generated audio — a trailer's 2,500 ms (the unit named in
    the report) bills 3 s = 0.0003 (0.0001 per second);
  - **request time, router-measured, per GPU-second** (globex's
    llama-3.1-405b): 0.0012 per second of the router's measured wall time,
    in started 100 ms steps with a 1 s minimum — 1,234 ms bills 1.3 s =
    0.00156, 420 ms bills the minimum 1 s = 0.0012; the provider's report of
    ``request_duration`` is refused 400 by name (the router measures it,
    never a provider), and so is its report of characters (router-measured);
  - **content and reasoning output at different prices, cached input
    discounted** (globex's deepseek-r1, priority tier): 0.50 in, 0.10 cached
    in, 2.00 content out, 1.00 reasoning per million; a quote prices the
    declared 3,000 most output tokens at the dearest part (content, 0.006) —
    the bound — and a trailer stating ``tokens_out`` 3,000 of which 2,000
    reasoning (content derived 1,000) and 14,000 in of which 4,000 cached
    (the uncached 10,000 derived) rates exactly
    0.0094; a trailer stating ``tokens_out`` without its parts is refused
    400, naming the parts the card prices;
  - **refused at publish, by name**: a card pricing ``tokens_out`` beside
    ``reasoning_tokens`` (double billing: tokens_out IS content plus
    reasoning), a unit of another dimension (input tokens per second), and a
    granularity in a unit of another dimension; a card published with a
    granularity reads back with it;
  - the catalog describes each quantity from its platform adapter
    (``request_duration``: duration, canonical ``s``, reported in ``ms``,
    measured by the router);
  - every request's ledger balances at the end.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_units
"""

import asyncio
import os
import sys
import time as time_mod
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import bearer, detail, is_unified, mint_key, sign_in  # noqa: E402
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

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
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
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)
from services.marketplace.models import LedgerEntry  # noqa: E402

PORT = TEST_PORTS["marketplace_units"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

SPEECH = "hexgrad/kokoro-82m"
HEAVY = "meta-llama/llama-3.1-405b"
REASONER = "deepseek/deepseek-r1"
LLAMA = "meta-llama/llama-3.1-70b"

# timing-window: the longest the durable rating queue may take to pick up a
# rating task and write its rows; each wait ends as soon as they are there.
QUEUE_WAIT_SECONDS = 30.0


# ── Helpers ──────────────────────────────────────────────────────────────────


def _on_sale(provider: Session, listing_id: int) -> bool:
    """Put a provider's draft listing on sale the only way there is: the
    provider submits it for review and the operator approves it."""
    submitted = provider.post(
        f"/api/provider/listings/{listing_id}/state", {"state": "in_review"}
    )
    operator = Session(provider.base_url)
    operator.get("/health")
    operator.post("/api/auth/login", {"username": "admin", "password": ADMIN_PASSWORD})
    approved = operator.post(
        f"/api/listings/{listing_id}/review", {"decision": "approve"}
    )
    return submitted.status == 200 and approved.status == 200


def _amounts(body: JSONObject) -> dict[str, Decimal]:
    """An accepted request's quoted lines as exact decimals (their scale is
    the stored price's, not the one the test writes)."""
    quoted = obj(body, "quoted")
    return {code: Decimal(field(quoted, code, str)) for code in quoted}


def _accept(
    base: str,
    key: str,
    model: str,
    *,
    tokens_in: int = 0,
    max_out: int = 0,
    tier: str = "standard",
    quantities: dict[str, int] | None = None,
) -> JSONObject:
    r = Session(base).post(
        "/api/v1/requests",
        {
            "model": model,
            "tier": tier,
            "tokens_in": tokens_in,
            "max_tokens_out": max_out,
            "quantities": quantities or {},
        },
        headers=bearer(key),
    )
    return r.expect(201)


def _uid(accepted: JSONObject) -> str:
    return field(accepted, "id", str)


def _trailer(
    router: Session,
    uid: str,
    metrics: dict[str, int],
    units: dict[str, str] | None = None,
) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": metrics,
            "units": units or {},
            "facts": {"finish_reason": "stop"},
        },
    )


def _report(
    base: str, key: str, uid: str, generation: str, metrics: dict[str, int]
) -> E2EResponse:
    return Session(base).post(
        "/api/provider/reports",
        {"request_id": uid, "generation_id": generation, "metrics": metrics},
        headers=bearer(key),
    )


def _view(base: str, key: str, uid: str) -> JSONObject:
    return Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)


def _wait_rated(base: str, key: str, uid: str) -> JSONObject:
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    view = _view(base, key, uid)
    while not arr(view, "ratings") and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _view(base, key, uid)
    check(
        f"request {uid[:12]}… is rated",
        len(arr(view, "ratings")) == 1,
        str(view)[:400],
    )
    return view


def _lines(view: JSONObject) -> dict[str, tuple[Decimal, Decimal, Decimal]]:
    """The customer's receivable lines by metric: (billed quantity in the
    metric's canonical unit, unit price per canonical unit, amount)."""
    return {
        field(x, "metric_code", str): (
            Decimal(field(x, "quantity", str)),
            Decimal(field(x, "unit_price", str)),
            Decimal(field(x, "amount", str)),
        )
        for x in objs(view, "ledger")
        if nullable(x, "reverses", int) is None and field(x, "side", str) == "debit"
    }


# ── Characters and audio ─────────────────────────────────────────────────────


def speech_tour(base: str, key: str, router: Session, acme_key: str) -> None:
    print("\n── characters per 1K rounded up, audio per minute per started second ──")
    accepted = _accept(base, key, SPEECH, quantities={"characters_in": 1_001})
    check(
        "a declared 1,001 characters is quoted as 2K (rounded UP to a whole "
        "thousand) = 0.03 exactly",
        _amounts(accepted)
        == {"characters_in": Decimal("0.03"), "total": Decimal("0.03")},
        str(obj(accepted, "quoted")),
    )
    uid = _uid(accepted)
    r = _trailer(
        router,
        uid,
        {"characters_in": 1_001, "audio_out_duration": 2_500},
        {"audio_out_duration": "ms"},
    )
    check("the router's trailer is taken (201)", r.status == 201, r.body[:300])
    view = _wait_rated(base, key, uid)
    lines = _lines(view)
    check(
        "1,001 characters bill 2,000 (2K) at 0.000015 each = 0.03; 2,500 ms of "
        "audio bill 3 started seconds at 0.0001 (0.006 / min) = 0.0003 — "
        "net 0.0303 exactly",
        lines.get("characters_in")
        == (Decimal(2000), Decimal("0.000015"), Decimal("0.03"))
        and lines.get("audio_out_duration")
        == (Decimal(3), Decimal("0.0001"), Decimal("0.0003"))
        and Decimal(field(view, "net", str)) == Decimal("0.0303"),
        f"{lines} {field(view, 'net', str)}",
    )
    check(
        "the usage record states the canonical quantities: 1,001 characters "
        "and 2.5 s of audio (as measured, before the granularity)",
        obj(view, "usage.0.metrics")
        == {"characters_in": "1001", "audio_out_duration": "2.5"},
        str(arr(view, "usage")),
    )
    r = _report(base, acme_key, uid, "acme-speech-1", {"characters_in": 1_001})
    check(
        "acme's report of characters is refused 400 by name: the router "
        "measures characters, never a provider",
        is_unified(r, 400) and "characters_in" in detail(r) and "router" in detail(r),
        f"{r.status} {r.body[:300]}",
    )


# ── Request time ─────────────────────────────────────────────────────────────


def heavy_tour(base: str, key: str, router: Session, globex_key: str) -> None:
    print("\n── request time per GPU-second, router-measured ──")
    uid = _uid(_accept(base, key, HEAVY, tokens_in=2_000, max_out=500))
    r = _trailer(router, uid, {"request_duration": 1_234})
    check("the router reports 1,234 ms of wall time (201)", r.status == 201, r.body)
    lines = _lines(_wait_rated(base, key, uid))
    check(
        "1,234 ms bill 1.3 s (started 100 ms steps) at 0.0012 per second = "
        "0.00156 exactly — the card prices nothing else",
        lines
        == {
            "request_duration": (Decimal("1.3"), Decimal("0.0012"), Decimal("0.00156"))
        },
        str(lines),
    )
    short = _uid(_accept(base, key, HEAVY, tokens_in=10, max_out=10))
    _trailer(router, short, {"request_duration": 420})
    lines = _lines(_wait_rated(base, key, short))
    check(
        "420 ms round up to 0.5 s and bill the 1 s minimum = 0.0012",
        lines
        == {"request_duration": (Decimal(1), Decimal("0.0012"), Decimal("0.0012"))},
        str(lines),
    )
    r = _report(base, globex_key, uid, "globex-heavy-1", {"request_duration": 5})
    check(
        "globex's report of request_duration is refused 400 by name: a "
        "provider may not report a metric the router measures",
        is_unified(r, 400)
        and "request_duration" in detail(r)
        and "router" in detail(r),
        f"{r.status} {r.body[:300]}",
    )


# ── Content and reasoning ────────────────────────────────────────────────────


def split_output_tour(base: str, key: str, router: Session) -> None:
    print("\n── content and reasoning at two prices, cached input discounted ──")
    accepted = _accept(
        base, key, REASONER, tokens_in=10_000, max_out=3_000, tier="priority"
    )
    check(
        "the quote prices 10,000 in (0.005) and the most output, 3,000, at the "
        "dearest part the card prices (content, 2.00) — 0.006 — the bound: "
        "0.011 in all, the input line authorized",
        _amounts(accepted)
        == {"uncached_tokens_in": Decimal("0.005"), "total": Decimal("0.005")}
        and field(accepted, "provider", str) == "globex",
        str(accepted)[:400],
    )
    quote = (
        Session(base).post(
            "/api/quote",
            {
                "model": REASONER,
                "tier": "priority",
                "tokens_in": 10_000,
                "tokens_out": 3_000,
            },
            headers=bearer(key),
        )
    ).expect(200)
    line = obj(quote, "lines.0")
    cost = {
        field(c, "dimension", str): Decimal(field(c, "amount", str))
        for c in objs(line, "cost.lines")
    }
    check(
        "the quote line: 0.005 input + 0.006 for the 3,000 most output tokens "
        "priced as content = 0.011",
        cost
        == {
            "uncached_tokens_in": Decimal("0.005"),
            "content_tokens_out": Decimal("0.006"),
        }
        and Decimal(field(line, "cost.amount", str)) == Decimal("0.011"),
        str(obj(line, "cost")),
    )
    uid = _uid(accepted)
    r = _trailer(
        router,
        uid,
        {
            "tokens_in": 14_000,
            "cached_tokens_in": 4_000,
            "tokens_out": 3_000,
            "reasoning_tokens": 2_000,
        },
    )
    check("the trailer is taken (201)", r.status == 201, r.body[:300])
    view = _wait_rated(base, key, uid)
    lines = {code: amount for code, (_, _, amount) in _lines(view).items()}
    check(
        "3,000 output tokens of which 2,000 reasoning: content derived 1,000 "
        "at 2.00 (0.002) and reasoning at 1.00 (0.002); 14,000 in of which "
        "4,000 cached: the 10,000 uncached at 0.50 "
        "(0.005), 4,000 cached at 0.10 (0.0004) — net 0.0094 exactly",
        lines
        == {
            "uncached_tokens_in": Decimal("0.005"),
            "cached_tokens_in": Decimal("0.0004"),
            "content_tokens_out": Decimal("0.002"),
            "reasoning_tokens": Decimal("0.002"),
        }
        and Decimal(field(view, "net", str)) == Decimal("0.0094")
        and arr(view, "unpriced") == [],
        f"{lines} {view}"[:600],
    )
    bare = _uid(
        _accept(base, key, REASONER, tokens_in=100, max_out=100, tier="priority")
    )
    r = _trailer(router, bare, {"tokens_in": 100, "tokens_out": 100})
    check(
        "a trailer stating tokens_out without its parts, to a card that prices "
        "content and reasoning apart, is refused 400 naming what it leaves "
        "unknown",
        is_unified(r, 400)
        and "content_tokens_out" in detail(r)
        and "reasoning_tokens" in detail(r)
        and "tokens_out" in detail(r),
        f"{r.status} {r.body[:300]}",
    )


# ── Publishing ───────────────────────────────────────────────────────────────


def _tokens(metric: str, amount: str) -> dict[str, str | int]:
    return {"metric": metric, "amount": amount, "per": 1, "unit": "M_tokens"}


def publishing_tour(pat: Session) -> None:
    print("\n── refused at publish, by name ──")
    r = pat.post(
        "/api/provider/listings",
        {"model": LLAMA, "display_name": "Llama (units)", "provider_ref": "units"},
    )
    listing = field(r.expect(201), "id", int)
    check("acme's units listing goes on sale", _on_sale(pat, listing))
    offer = {"listing_id": listing, "mode": "realtime", "tier": "flex"}

    def publish(*prices: dict[str, str | int | dict[str, str]]) -> E2EResponse:
        return pat.post(
            "/api/provider/offers",
            {
                **offer,
                "cards": [{"name": "u", "currency": "USD", "prices": list(prices)}],
            },
        )

    r = publish(
        _tokens("tokens_in", "0.50"),
        _tokens("tokens_out", "2.00"),
        _tokens("reasoning_tokens", "1.00"),
    )
    check(
        "a card pricing tokens_out beside reasoning_tokens is refused 400 as "
        "double billing, naming both (tokens_out is content plus reasoning)",
        is_unified(r, 400)
        and "twice" in detail(r)
        and "tokens_out" in detail(r)
        and "reasoning_tokens" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    r = publish({"metric": "tokens_in", "amount": "0.01", "unit": "s"})
    check(
        "input tokens priced per second — a unit of another dimension — are "
        "refused 400 by name",
        is_unified(r, 400) and "tokens_in" in detail(r) and "duration" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    r = publish(
        {
            "metric": "audio_in_duration",
            "amount": "0.006",
            "unit": "min",
            "granularity": {"increment": "1", "unit": "tokens"},
        }
    )
    check(
        "a granularity in a unit of another dimension (audio in token steps) "
        "is refused 400",
        is_unified(r, 400),
        f"{r.status} {r.body[:300]}",
    )
    r = publish(
        {
            "metric": "audio_in_duration",
            "amount": "0.006",
            "unit": "min",
            "granularity": {"increment": "1", "unit": "s", "minimum": "10"},
        }
    )
    price = obj(r.expect(201), "cards.0.prices.0")
    check(
        "audio in at 0.006 per minute, per started second, at least 10 s a "
        "request, publishes (201) and reads back in its unit with its "
        "granularity",
        field(price, "dimension", str) == "audio_in_duration"
        and field(price, "unit", str) == "min"
        and nullable_obj(price, "granularity")
        == {
            "increment": "1",
            "unit": "s",
            "minimum": "10",
            "rounding": "up",
            "scope": "use",
        },
        f"{r.status} {r.body[:400]}",
    )


def catalog_tour(cara: Session) -> None:
    print("\n── the catalog describes each quantity ──")
    metrics = {
        field(m, "code", str): m
        for m in objs(cara.get("/api/metrics").expect(200), "metrics")
    }
    duration = obj(metrics["request_duration"], "metric")
    check(
        "request_duration is the platform's metric: duration, canonical s, "
        "reported in ms, measured by the router, priceable in any duration unit",
        field(duration, "dimension", str) == "duration"
        and field(duration, "canonical_unit", str) == "s"
        and field(duration, "reporting_unit", str) == "ms"
        and field(duration, "measured_by", str) == "router"
        and {"ms", "s", "min", "h"} <= set(strs(duration, "units")),
        str(duration),
    )
    tokens_out = obj(metrics["tokens_out"], "metric")
    check(
        "tokens_out is the sum of content_tokens_out and reasoning_tokens",
        strs(tokens_out, "parts") == ["content_tokens_out", "reasoning_tokens"],
        str(tokens_out),
    )


async def _balanced() -> list[str]:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        return [str(g) for g in await unbalanced_groups(LedgerEntry, db)]
    finally:
        await db.disconnect()


def main() -> bool:
    print("=" * 64)
    print("marketplace — prices in any unit")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        cara = sign_in(base, "cara")
        pat = sign_in(base, "pat")
        gil = sign_in(base, "gil")
        router = sign_in(base, "rudy")
        key = mint_key(cara, "initech", "units")
        acme_key = mint_key(pat, "acme-inference", "units-reports")
        globex_key = mint_key(gil, "globex-gpu", "units-reports")
        speech_tour(base, key, router, acme_key)
        heavy_tour(base, key, router, globex_key)
        split_output_tour(base, key, router)
        publishing_tour(pat)
        catalog_tour(cara)
    check("every request's lines balance at the end", asyncio.run(_balanced()) == [])
    return finish()


if __name__ == "__main__":
    run_main(main)
