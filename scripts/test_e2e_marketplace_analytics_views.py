#!/usr/bin/env python3
# hyper-test: e2e
"""The analytics surfaces end to end: what each audience reads from the
rollups.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). Initech (two keys, an app ``checkout`` and unattributed
traffic) and Umbrella (its own key) send requests on acme's DeepSeek R1 and
Llama; one Initech request falls back after a failed attempt; the rater
prices every request; the rollup job runs in this process until caught up.
Then:

  - **customer (PA1-6)**: ``/api/v1/analytics/usage`` answers the
    organization's own groups only — per model and provider, per app (the
    unattributed group apart), per key — and its money reconciles to the
    organization's receivable lines exactly; groups are per currency; the
    pages walked by their cursors are the whole listing; a group_by, bucket,
    window or limit the read cannot take is a 400 with the unified body;
    ``/performance`` shows the organization's own latency beside the
    market's for the listings it used (no market side for an app group, no
    own side for a deployment group) — the market side WITHHELD here, since
    one other customer shares the listing and market − yours would describe
    it; a cursor that does not decode is a 400; ``/requests/{uid}`` lists a request's
    attempts (another organization's request is a 404); ``/export`` is CSV;
    ``/portal/analytics`` renders; the analyst (``analytics.view`` only)
    reads, a provider's reporter is refused 403, and each organization sees
    only its own traffic.
  - **public (PA1-7)**, with ``MARKETPLACE_PUBLIC_K=2`` and
    ``MARKETPLACE_PUBLIC_MIN_REQUESTS=3``: ``/api/public/models`` answers an
    anonymous caller, with no cookie, an ETag (a repeat with
    ``If-None-Match`` is a 304) and ``Cache-Control: public`` for at most
    the rest of the minute; the hour in progress is never published, so
    acme's DeepSeek shows prices only now, and the same page built in this
    process for tomorrow publishes its latency and uptime with counts as
    decade bands (two customers, four requests), acme's Llama (one
    customer) shows its prices only, marked insufficient traffic; a cursor
    that does not decode is a 400; globex's private Mistral priority offer never
    appears; no organization is named anywhere; the disclosure text is
    there; ``/api/public/models/{slug}/providers`` answers per deployment;
    a page past the catalog's end has no cursor.
  - **provider and operator (PA1-8)**: a provider reads its own listings
    only — latency with counts, rates, sales per currency, customers as a
    count — and its rank per model among the providers of it (acme 1 of 2
    on DeepSeek beside a slower globex, which reads 2 of 2), no peer or
    customer named; the operator reads the lag of both sources, refusals by
    error class, attribution quality per organization (worst first) and
    each provider's claimed time to first token beside the measured one.
  - **metrics and doctor (PA1-9)**: the rollup job, run here with telemetry
    on, lands each succeeded attempt in the GenAI time-to-first-token
    histogram once and counts the rows it wrote per grain; the doctor's
    analytics checks run against this database (lag and gaps pass when
    caught up, attribution quality names umbrella, k and cardinality pass).

Peak RSS: about 500 MB (this process, the setup subprocess and the native
server; a few dozen requests).

Usage:
    uv run hyper-test e2e_marketplace_analytics_views
"""

import asyncio
import os
import sys
import time as time_mod
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    caught_up,
    detail,
    disable_server_rollup,
    is_unified,
    mint,
    sign_in,
    wait_timings,
    with_db,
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
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import PRICING_CONTEXT  # noqa: E402
from hyperdjango.telemetry.metrics import (  # noqa: E402
    collect_prometheus_text,
    disable,
    enable,
    is_enabled,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    E2EContractError,
    JSONObject,
    arr,
    excerpt_of,
    field,
    has,
    nullable,
    obj,
    objs,
    optional,
)
from services.marketplace.analytics_checks import ANALYTICS_CHECKS  # noqa: E402
from services.marketplace.analytics_disclosure import KAnonymity  # noqa: E402
from services.marketplace.analytics_public import models_page  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
)
from services.marketplace.rollups import RollupConfig, run_rollup  # noqa: E402

PORT = TEST_PORTS["marketplace_analytics_views"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

REASONER = "deepseek/deepseek-r1"
LLAMA = "meta-llama/llama-3.1-70b"

# timing-window: the longest the rating queue and the attempt writer's
# background flush may take to land their rows; each wait ends as soon as
# they are there.
QUEUE_WAIT_SECONDS = 30.0

# timing-window: the longest the rollup takes to catch up; each wait ends as
# soon as it has.
CATCH_UP_SECONDS = 60.0

CONFIG = RollupConfig(grace=timedelta(seconds=10))


# ── Helpers ──────────────────────────────────────────────────────────────────


def _items(r: E2EResponse) -> list[JSONObject]:
    """A listing's rows: a 200 whose body holds a ``results`` list of objects."""
    return objs(r.expect(200), "results")


STREAMED = {
    "outcome": "succeeded",
    "streamed": True,
    "queue_us": 5_000,
    "route_us": 1_200,
    "ttfb_us": 80_000,
    "ttft_us": 120_000,
    "ttft_content_us": 150_000,
    "e2e_us": 900_000,
    "client_e2e_us": 910_000,
}
FAILED = {
    "attempt_no": 1,
    "outcome": "failed",
    "error_class": "upstream_5xx",
    "upstream_status": 503,
    "queue_us": 4_000,
    "route_us": 1_000,
    "ttfb_us": 30_000,
    "client_e2e_us": 40_000,
}


@dataclass
class Sent:
    uid: str
    org: str
    attempts: int


@dataclass
class World:
    base: str
    cara: Session
    uma: Session
    ana: Session
    rex: Session
    pat: Session
    gil: Session
    router: Session
    admin: Session
    initech_key: str
    initech_key_id: int
    umbrella_key: str
    sent: list[Sent] = dataclass_field(default_factory=list)


def _send(
    w: World,
    key: str,
    org: str,
    model: str,
    app: str | None,
    *,
    fallback: bool = False,
    claimed_ttft_us: int | None = None,
    provider: str = "acme",
    tier: str = "standard",
    e2e_us: int = 900_000,
) -> None:
    r = Session(w.base).post(
        "/api/v1/requests",
        {
            "model": model,
            "tier": tier,
            "tokens_in": 1_000,
            "max_tokens_out": 200,
            "allow_providers": [provider],
        },
        headers=bearer(key, app),
    )
    uid = field(r.expect(201), "id", str)
    check(
        f"{org}: a {model} request from {app or 'no app'} is accepted",
        uid != "",
        f"{r.status} {r.body[:200]}",
    )
    attempts = 1
    if fallback:
        r = w.router.post(f"/api/v1/requests/{uid}/attempts", FAILED)
        check("its failed first attempt is taken (202)", r.status == 202, r.body)
        attempts = 2
    metrics = (
        {
            "tokens_in": 1_000,
            "cached_tokens_in": 200,
            "content_tokens_out": 100,
            "reasoning_tokens": 50,
        }
        if model == REASONER
        else {"tokens_in": 1_000, "tokens_out": 150}
    )
    block: dict[str, int | str | bool] = {
        **STREAMED,
        "attempt_no": attempts,
        "e2e_us": e2e_us,
        "client_e2e_us": e2e_us + 10_000,
    }
    if claimed_ttft_us is not None:
        block["provider_claimed_ttft_us"] = claimed_ttft_us
    r = w.router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": metrics,
            "facts": {"finish_reason": "stop"},
            "attempt": block,
        },
    )
    check("its trailer and timing block are taken (201)", r.status == 201, r.body)
    w.sent.append(Sent(uid, org, attempts))


def traffic(w: World) -> None:
    print("\n── traffic: two customers, an app and none, a fallback ──")
    _send(w, w.initech_key, "initech", REASONER, "checkout", claimed_ttft_us=60_000)
    _send(w, w.initech_key, "initech", REASONER, None, fallback=True)
    _send(w, w.initech_key, "initech", LLAMA, "checkout")
    _send(w, w.umbrella_key, "umbrella", REASONER, None, claimed_ttft_us=60_000)
    _send(w, w.umbrella_key, "umbrella", REASONER, None)
    # A slower peer: globex serves DeepSeek in the priority tier, 1.5 s end
    # to end, and claims a first token faster than it gives one.
    _send(
        w,
        w.umbrella_key,
        "umbrella",
        REASONER,
        None,
        provider="globex",
        tier="priority",
        e2e_us=1_500_000,
        claimed_ttft_us=20_000,
    )


def _ratings(w: World, s: Sent) -> int:
    key = w.initech_key if s.org == "initech" else w.umbrella_key
    r = Session(w.base).get(f"/api/v1/requests/{s.uid}", headers=bearer(key))
    return len(arr(r.expect(200), "ratings"))


def _wait_rated(w: World) -> bool:
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    while time_mod.monotonic() < deadline:
        if all(_ratings(w, s) >= 1 for s in w.sent):
            return True
        time_mod.sleep(0.1)
    return all(_ratings(w, s) >= 1 for s in w.sent)


async def _catch_up(db: Database) -> bool:
    deadline = time_mod.monotonic() + CATCH_UP_SECONDS
    while True:
        await run_rollup(db, CONFIG)
        if await caught_up(db):
            return True
        if time_mod.monotonic() > deadline:
            return False
        await asyncio.sleep(0.5)


def fold(w: World) -> None:
    print("\n── rated, timed and folded ──")
    check("every request is rated", _wait_rated(w))
    attempts = sum(s.attempts for s in w.sent)
    check(
        "every attempt's fact row landed",
        wait_timings(DB_URL, attempts, QUEUE_WAIT_SECONDS) == attempts,
    )
    was = is_enabled()
    enable()
    try:
        before = collect_prometheus_text().decode()
        check("the rollup job catches up", asyncio.run(with_db(DB_URL, _catch_up)))
        after = collect_prometheus_text().decode()
    finally:
        if not was:
            disable()

    def moved(name: str, *labels: str) -> float:
        return _series(after, name, *labels) - _series(before, name, *labels)

    succeeded = len(w.sent)
    check(
        "PA1-9: the job's folds land in the GenAI time-to-first-token "
        f"histogram once per succeeded attempt ({succeeded}, sync, streamed)",
        moved(
            "hyperdjango_marketplace_attempt_ttft_seconds_count",
            'mode_class="sync"',
            'streamed="true"',
        )
        == succeeded,
    )
    check(
        "... and the rollup rows it wrote, per grain",
        all(
            moved(
                "hyperdjango_marketplace_analytics_rollup_cells_total",
                f'grain="{grain}"',
            )
            > 0
            for grain in ("market", "customer", "customer_key")
        ),
    )


def _series(text: str, name: str, *labels: str) -> float:
    """The value of the first sample of ``name`` carrying every one of
    ``labels`` (in any order); 0 when none."""
    for line in text.splitlines():
        head, _, value = line.rpartition(" ")
        if head.startswith(name + "{") and all(label in head for label in labels):
            return float(value)
    return 0.0


async def _receivable(org_slug: str, db: Database) -> Decimal:
    org = await Organization.objects.using(db).filter(slug=org_slug).first()
    total = Decimal(0)
    if org is None:
        return total
    for line in (
        await LedgerEntry.objects.using(db)
        .filter(account=LedgerAccount.CUSTOMER_RECEIVABLE, customer_org_id=org.id)
        .all()
    ):
        amount = (
            line.amount if line.side is LedgerSide.DEBIT else line.amount.copy_negate()
        )
        total = PRICING_CONTEXT.add(total, amount)
    return total


# ── PA1-6: the customer ──────────────────────────────────────────────────────


def customer_usage(w: World) -> None:
    print("\n── customer: usage ──")
    r = w.cara.get("/api/v1/analytics/usage?group_by=model,provider")
    items = _items(r)
    check("cara reads initech's usage (200)", r.status == 200, r.body[:300])
    initech_requests = len([s for s in w.sent if s.org == "initech"])
    check(
        f"initech's groups hold its {initech_requests} requests and no one else's",
        sum(i["usage"]["requests"] for i in items) == initech_requests,
        f"{[i['usage']['requests'] for i in items]}",
    )
    check(
        "each group is one currency and names its model and provider",
        all(
            nullable(i, "group.currency", str) == "USD"
            and nullable(i, "group.provider", str) == "acme"
            and nullable(i, "group.model", str) in (REASONER, LLAMA)
            for i in items
        ),
        f"{[i['group'] for i in items]}",
    )
    total = sum((Decimal(i["usage"]["amount"]) for i in items), Decimal(0))
    ledger = asyncio.run(with_db(DB_URL, lambda db: _receivable("initech", db)))
    check(
        f"the amounts reconcile to initech's receivable lines exactly ({ledger})",
        total == ledger and total > 0,
        f"{total} != {ledger}",
    )
    reasoner = [i for i in items if i["group"]["model"] == REASONER]
    check(
        "a group carries its prices from the price metrics (effective per "
        "million, blended, average request cost)",
        len(reasoner) == 1
        and nullable(reasoner[0], "prices.effective_per_unit.uncached_tokens_in", str)
        is not None
        and nullable(reasoner[0], "prices.blended_3_1.price", str) is not None
        and nullable(reasoner[0], "prices.average_request_cost", str) is not None,
        f"{reasoner[0]['prices'] if reasoner else None}",
    )
    check(
        "... and its rates beside them (the failed first attempt counted)",
        len(reasoner) == 1
        and reasoner[0]["rates"]["failed"] == 1
        and reasoner[0]["rates"]["errors_by_class"] == {"upstream_5xx": 1},
        f"{reasoner[0]['rates'] if reasoner else None}",
    )

    by_app = _items(w.cara.get("/api/v1/analytics/usage?group_by=app"))
    apps = {
        nullable(i, "group.app", str): field(i, "usage.requests", int) for i in by_app
    }
    check(
        "by app: checkout's two requests, and the unattributed one apart",
        apps == {"checkout": 2, None: 1},
        f"{apps}",
    )
    by_key = _items(w.cara.get("/api/v1/analytics/usage?group_by=key"))
    keys = {
        nullable(i, "group.key", int): field(i, "usage.requests", int) for i in by_key
    }
    check(
        "by key: the per-key grain names the key that sent the traffic (and "
        "the seed's request, sent signed in, under no key)",
        keys == {w.initech_key_id: 3, None: 0},
        f"{keys}",
    )

    umbrella = _items(w.uma.get("/api/v1/analytics/usage?group_by=model"))
    check(
        "umbrella sees its own three requests, never initech's",
        sum(i["usage"]["requests"] for i in umbrella) == 3,
        f"{umbrella}",
    )

    print("\n── customer: paging ──")
    full = _items(w.cara.get("/api/v1/analytics/usage?group_by=model,app&series=1"))
    walked: list[JSONObject] = []
    cursor = ""
    for _ in range(len(full) + 2):
        suffix = f"&cursor={cursor}" if cursor else ""
        page = w.cara.get(
            f"/api/v1/analytics/usage?group_by=model,app&series=1&limit=1{suffix}"
        ).expect(200)
        walked.extend(obj(i, "group") for i in objs(page, "results"))
        # The last page says so with a null cursor; a missing one is a
        # contract break, never read as "the last page".
        cursor = nullable(page, "next_cursor", str) or ""
        if not cursor:
            break
    check(
        f"one group per page, walked by the cursors, is the whole listing "
        f"({len(full)} groups, in order)",
        walked == [i["group"] for i in full] and len(full) >= 2,
        f"{walked} vs {[i['group'] for i in full]}",
    )

    print("\n── customer: refusals ──")
    for query, what in (
        ("group_by=deployment", "deployment"),
        ("bucket=minute", "bucket"),
        ("group_by=key,app", "key"),
        ("limit=0", "limit"),
        ("from=2026-01-01T00:00:00&bucket=hour", "offset"),
    ):
        r = w.cara.get(f"/api/v1/analytics/usage?{query}")
        check(
            f"usage?{query} is a 400 naming {what}, in the unified body",
            is_unified(r, 400) and what in detail(r),
            f"{r.status} {r.body[:200]}",
        )


def customer_performance(w: World) -> None:
    print("\n── customer: performance ──")
    r = w.cara.get(f"/api/v1/analytics/performance?model={REASONER}&window=24h")
    items = _items(r)
    check("cara reads performance (200)", r.status == 200, r.body[:300])
    acme = [i for i in items if nullable(i, "group.provider", str) == "acme"]
    check(
        "per provider: initech's own latency, exact",
        len(acme) == 1 and acme[0]["yours"]["latency"]["ttft_us"]["count"] == 2,
        f"{acme}",
    )
    check(
        "... beside a market side WITHHELD: umbrella is the only other customer "
        "on acme's DeepSeek, so market − yours would describe it (k = 2 is "
        "measured on the others)",
        len(acme) == 1
        and acme[0]["market"] == {"published": False, "reason": "insufficient traffic"},
        f"{acme[0]['market'] if acme else None}",
    )
    check(
        "... every percentile with its count and the rates beside it",
        len(acme) == 1
        and acme[0]["yours"]["latency"]["ttft_us"]["p50"] is not None
        and acme[0]["yours"]["rates"]["error_rate"] == "0.333333",
        f"{acme[0]['yours'] if acme else None}",
    )
    by_app = _items(w.cara.get("/api/v1/analytics/performance?group_by=app"))
    check(
        "an app group has no market side",
        by_app and all(i["market"] is None and i["yours"] is not None for i in by_app),
        f"{by_app}",
    )
    by_dep = _items(w.cara.get("/api/v1/analytics/performance?group_by=deployment"))
    check(
        "a deployment group has no side of the organization's own",
        by_dep and all(i["yours"] is None and i["market"] is not None for i in by_dep),
        f"{by_dep}",
    )
    r = w.cara.get("/api/v1/analytics/performance?group_by=app,deployment")
    check("app and deployment together are a 400", r.status == 400, r.body[:200])
    for garbage in ("garbage", "AAAA", "x" * 3000):
        r = w.cara.get(f"/api/v1/analytics/performance?cursor={garbage}")
        check(
            f"a cursor that does not decode ({garbage[:8]!r}) is a 400 with the "
            "unified body, never page one",
            is_unified(r, 400) and "cursor" in detail(r),
            f"{r.status} {r.body[:200]}",
        )
    r = w.cara.get("/api/v1/analytics/performance?window=30d")
    check("a window it does not keep is a 400", r.status == 400, r.body[:200])
    r = w.cara.get("/api/v1/analytics/performance?model=no/such-model")
    check("a model the catalog does not have is a 404", r.status == 404, r.body[:200])


def customer_requests(w: World) -> None:
    print("\n── customer: a request's attempts, the export, the page ──")
    fallback = next(s for s in w.sent if s.attempts == 2)
    r = w.cara.get(f"/api/v1/analytics/requests/{fallback.uid}")
    attempts = objs(r.expect(200), "attempts")
    check(
        "a request's attempts, as the router timed them",
        [a["attempt_no"] for a in attempts] == [1, 2]
        and attempts[0]["outcome"] == "failed"
        and attempts[1]["ttft_us"] == STREAMED["ttft_us"],
        r.body[:400],
    )
    other = next(s for s in w.sent if s.org == "umbrella")
    r = w.cara.get(f"/api/v1/analytics/requests/{other.uid}")
    check("another organization's request is a 404", r.status == 404, r.body[:200])

    r = w.cara.get("/api/v1/analytics/export?group_by=model,provider")
    lines = [line for line in r.body.splitlines() if line]
    check(
        "the export is CSV: a header and a row per group",
        r.status == 200
        and r.headers.get("content-type", "").startswith("text/csv")
        and lines[0].startswith("bucket_start,currency,other,model,provider")
        and len(lines) == 3,
        f"{r.status} {r.headers.get('content-type')} {lines}",
    )

    page = w.cara.get("/portal/analytics")
    check(
        "the portal page renders the organization's analytics and names the "
        "unattributed share",
        page.status == 200
        and "Unattributed traffic" in page.body
        and REASONER in page.body
        and 'href="/portal/analytics"' in page.body,
        f"{page.status} {page.body[:300]}",
    )


def customer_access(w: World) -> None:
    print("\n── customer: who reads ──")
    r = w.ana.get("/api/v1/analytics/usage")
    check(
        "the analyst (analytics.view, nothing else) reads initech's usage",
        r.status == 200 and sum(i["usage"]["requests"] for i in _items(r)) == 3,
        r.body[:200],
    )
    r = w.ana.post("/api/v1/apps", {"slug": "analysts-app", "display_name": "Analysts"})
    check("... and may not register an app (403)", r.status == 403, r.body[:200])
    r = w.rex.get("/api/v1/analytics/usage")
    check(
        "a provider's reporter (no analytics.view) is refused 403",
        r.status == 403,
        r.body[:200],
    )
    r = Session(w.base).get("/api/v1/analytics/usage")
    check("no one signed in is refused", r.status in (401, 403), r.body[:200])
    r = w.rex.get("/portal/analytics")
    check("... and so is its portal page (403)", r.status == 403, r.body[:200])
    r = Session(w.base).get("/api/v1/analytics/usage", headers=bearer(w.initech_key))
    check(
        "an organization key of a buyer reads it too",
        r.status == 200,
        r.body[:200],
    )


# ── PA1-7: the public leaderboard ────────────────────────────────────────────

MISTRAL = "mistralai/mistral-large"


def _one(rows: list[JSONObject], key: str, value: str) -> JSONObject:
    """The one row whose ``key`` is ``value``; none, or more than one, is a
    contract error naming the rows (never an empty row read as "absent")."""
    found = [row for row in rows if field(row, key, str) == value]
    if len(found) != 1:
        raise E2EContractError(
            f"[{key}={value}]", "exactly one row", f"{len(found)}", excerpt_of(rows)
        )
    return found[0]


def _model(items: list[JSONObject], slug: str) -> JSONObject:
    return _one(items, "model", slug)


def _provider(model: JSONObject, slug: str) -> JSONObject:
    return _one(objs(model, "providers"), "provider", slug)


def public(w: World) -> None:
    print("\n── public: the leaderboard ──")
    anon = Session(w.base)
    r = anon.get("/api/public/models")
    page = r.expect(200)
    items = objs(page, "results")
    check(
        "an anonymous caller reads the leaderboard (200), no cookie set",
        r.status == 200 and not r.set_cookies,
        f"{r.status} {r.set_cookies} {r.body[:200]}",
    )
    etag = r.headers.get("etag", "")
    control = r.headers.get("cache-control", "")
    max_age = control.removeprefix("public, max-age=")
    check(
        "... with an ETag and a public Cache-Control kept no longer than the "
        "rest of the minute the answer belongs to",
        bool(etag) and max_age.isdigit() and 0 <= int(max_age) <= 60,
        f"{r.headers}",
    )
    again = anon.get("/api/public/models", headers={"If-None-Match": etag})
    check(
        "a repeat holding the ETag is a 304 with no body",
        again.status == 304 and again.body == "",
        f"{again.status} {again.body[:100]}",
    )
    reasoner = _provider(_model(items, REASONER), "acme")
    check(
        "the hour in progress is never published: acme's DeepSeek traffic, all "
        "sent this hour, shows prices only for now (an answer that moved each "
        "minute could be subtracted from the next)",
        obj(reasoner, "performance")
        == {"published": False, "reason": "insufficient traffic"},
        f"{reasoner}",
    )
    # The same page as it will read tomorrow, built in this process against
    # this database: the hour is complete and today is a completed day.
    k = KAnonymity(2, 3)
    tomorrow = asyncio.run(
        with_db(
            DB_URL, lambda db: models_page("", 25, utc_now() + timedelta(days=1), k, db)
        )
    )
    tomorrow_items = objs(tomorrow, "results")
    ahead = _provider(_model(tomorrow_items, REASONER), "acme")
    check(
        "once completed, acme's DeepSeek (2 customers, 4 requests >= k=2, 3) "
        "publishes latency, rates and uptime — counts as decade bands",
        field(ahead, "performance.published", bool) is True
        and obj(ahead, "performance.ttft_us.count") == {"at_least": 1, "below": 10}
        and obj(ahead, "performance.requests") == {"at_least": 1, "below": 10}
        and field(ahead, "uptime.published", bool) is True,
        f"{ahead}",
    )
    check(
        "... its scatter point pairs its blended price with its speed",
        any(
            field(p, "provider", str) == "acme"
            and nullable(p, "blended_3_1", str) == "0.960000"
            for p in objs(_model(tomorrow_items, REASONER), "scatter")
        ),
        excerpt_of(_model(tomorrow_items, REASONER)),
    )
    llama_ahead = _provider(_model(tomorrow_items, LLAMA), "acme")
    check(
        "... while acme's Llama (one customer) stays insufficient traffic",
        obj(llama_ahead, "performance")
        == {"published": False, "reason": "insufficient traffic"},
        f"{llama_ahead}",
    )
    check(
        "... its list prices per display unit and its blended 3:1 list price "
        "((3 x 0.55 + 2.19) / 4 = 0.96 per million)",
        any(
            # An offer's list prices are keyed by the metrics it prices: an
            # offer that does not price uncached input has no such key.
            optional(o, "list_per_unit.uncached_tokens_in", str) == "0.550000"
            and nullable(o, "blended_3_1", str) == "0.960000"
            for o in objs(reasoner, "offers")
        ),
        excerpt_of(arr(reasoner, "offers")),
    )
    llama = _provider(_model(items, LLAMA), "acme")
    check(
        "acme's Llama (one customer) shows its prices only: insufficient traffic",
        obj(llama, "performance")
        == {"published": False, "reason": "insufficient traffic"}
        and obj(llama, "uptime")
        == {"published": False, "reason": "insufficient traffic"}
        and arr(llama, "offers") != [],
        f"{llama}",
    )
    mistral = _provider(_model(items, MISTRAL), "globex")
    tiers = {field(o, "tier", str) for o in objs(mistral, "offers")}
    check(
        "globex's Mistral is listed without its private priority offer",
        "priority" not in tiers and "standard" in tiers,
        f"{tiers}",
    )
    check(
        "no organization, application or key is named anywhere",
        all(name not in r.body for name in ("initech", "umbrella", "checkout")),
    )
    check(
        "the anonymous viewer is told the publication rule",
        "at least 2 distinct customer organizations and 3 requests"
        in field(page, "disclosure", str),
        field(page, "disclosure", str),
    )
    r = anon.get(f"/api/public/models/{REASONER}/providers")
    rows = objs(r.expect(200), "providers")
    check(
        "one model's providers, a row per provider and deployment",
        not r.set_cookies
        and any(
            field(p, "provider", str) == "acme" and has(p, "deployment") for p in rows
        ),
        f"{r.status} {r.body[:300]}",
    )
    r = anon.get("/api/public/models/no/such-model/providers")
    check("a model not in the catalog is a 404", r.status == 404, r.body[:200])
    r = anon.get(f"/api/public/models/{REASONER}")
    check("a path that names no public page is a 404", r.status == 404, r.body[:200])

    first = anon.get("/api/public/models?limit=2")
    cursor = field(first.expect(200), "next_cursor", str)
    second = anon.get(f"/api/public/models?limit=2&cursor={cursor}")
    slugs = [i["model"] for i in _items(first)] + [i["model"] for i in _items(second)]
    check(
        "the catalog pages by slug, each model once",
        slugs == sorted(set(slugs)) and len(slugs) == 4,
        f"{slugs}",
    )
    r = anon.get("/api/public/models?limit=26")
    check("a page past 25 models is a 400", r.status == 400, r.body[:200])
    r = anon.get("/api/public/models?cursor=garbage")
    check(
        "a cursor that does not decode is a 400 with the unified body — never "
        "page one, never a cache entry",
        is_unified(r, 400) and "cursor" in detail(r),
        f"{r.status} {r.body[:200]}",
    )


# ── PA1-8: the provider and the operator ─────────────────────────────────────


def provider(w: World) -> None:
    print("\n── provider: its own listings ──")
    r = w.pat.get("/api/provider/analytics?group_by=model")
    body = r.expect(200)
    items = objs(body, "results")
    check("acme's publisher reads its analytics (200)", r.status == 200, r.body[:300])
    models = {field(i, "group.model", str): i for i in items}
    check(
        "only acme's own listings: DeepSeek and Llama",
        set(models) == {REASONER, LLAMA},
        f"{set(models)}",
    )
    reasoner = models[REASONER]
    llama = models[LLAMA]
    share = nullable(reasoner, "usage.reasoning_share", str)
    check(
        "the usage keeps output's parts: DeepSeek's split into content and "
        "reasoning (a third reasoning), Llama's output never split",
        field(reasoner, "usage.reasoning_tokens", int) > 0
        and field(reasoner, "usage.content_output_tokens", int)
        == 2 * field(reasoner, "usage.reasoning_tokens", int)
        and share is not None
        and Decimal("0.33") < Decimal(share) < Decimal("0.34")
        and field(llama, "usage.reasoning_tokens", int) == 0
        and nullable(llama, "usage.reasoning_share", str) is None,
        f"{obj(reasoner, 'usage')} {obj(llama, 'usage')}",
    )
    check(
        "DeepSeek's customers are counted (2), never named; its latency with "
        "its count, its sales per currency",
        obj(reasoner, "customers") == {"count": 2, "at_least": False}
        and field(reasoner, "latency.e2e_us.count", int) == 4
        and field(reasoner, "group.currency", str) == "USD"
        and Decimal(field(reasoner, "usage.amount", str)) > 0,
        f"{reasoner}",
    )
    check(
        "no organization, application or key appears anywhere in its answer",
        all(
            name not in r.body
            for name in ("initech", "umbrella", "checkout", "org_id", "key_id")
        ),
    )
    rank = _one(objs(body, "ranks"), "model", REASONER)
    llama_rank = _one(objs(body, "ranks"), "model", LLAMA)
    check(
        "acme is the faster of DeepSeek's two providers (1 of 2), the only "
        "one on Llama (1 of 1); the peer is never named",
        field(rank, "position", int) == 1
        and field(rank, "of", int) == 2
        and field(llama_rank, "of", int) == 1
        and "globex" not in r.body,
        f"{rank} {llama_rank}",
    )
    r = w.gil.get("/api/provider/analytics?group_by=model")
    body = r.expect(200)
    rank = _one(objs(body, "ranks"), "model", REASONER)
    check(
        "globex sees only its own listing, and stands 2 of 2 on DeepSeek",
        {field(i, "group.model", str) for i in objs(body, "results")} == {REASONER}
        and field(rank, "position", int) == 2
        and "acme" not in r.body,
        r.body[:400],
    )
    r = w.pat.get("/api/provider/analytics?group_by=provider")
    check("group_by provider is refused (it is always its own)", r.status == 400)
    r = w.cara.get("/api/provider/analytics")
    check("a customer without the publisher role is refused 403", r.status == 403)
    page = w.pat.get("/portal/provider/analytics")
    check(
        "the provider's page renders its ranks and groups",
        page.status == 200 and "1 of 2" in page.body and REASONER in page.body,
        f"{page.status} {page.body[:300]}",
    )


def internal(w: World) -> None:
    print("\n── operator: the analytics' own health ──")
    r = w.admin.get("/api/internal/analytics?window=24h")
    doc = r.expect(200)
    check("the operator reads the internal view (200)", r.status == 200, r.body[:300])
    lag = {field(x, "source", str): x for x in objs(doc, "lag")}
    check(
        "every source (attempts, ledger lines, route decisions) is caught up: "
        "no lag, no hole passed, none waited on",
        set(lag) == {"timing", "ledger", "decisions"}
        and all(
            x["lag_seconds"] == 0 and x["skipped"] == 0 and not x["waiting_on_gap"]
            for x in lag.values()
        ),
        f"{lag}",
    )
    check(
        "refusals by error class over the window (the one 5xx)",
        obj(doc, "refusals.errors_by_class") == {"upstream_5xx": 1},
        excerpt_of(obj(doc, "refusals")),
    )
    attribution = objs(doc, "attribution")
    check(
        "attribution quality per organization, worst first: umbrella named no "
        "app for any request, initech for one of three",
        [a["unattributed_share"] for a in attribution] == ["1.000000", "0.333333"],
        f"{attribution}",
    )
    claims = {field(c, "provider", str): c for c in objs(doc, "ttft_claims")}
    check(
        "claimed vs measured time to first token per provider that claimed "
        "(acme claimed 60 ms, measured 120 ms: 0.5; globex 20 ms of 120: 1/6)",
        set(claims) == {"acme", "globex"}
        and claims["acme"]["claimed_over_measured"] == "0.500000"
        and claims["acme"]["claimed_ttft_us"]["count"] == 2
        and claims["globex"]["claimed_over_measured"] == "0.166667",
        f"{claims}",
    )
    r = w.cara.get("/api/internal/analytics")
    check("an organization member is refused 403", r.status == 403, r.body[:200])


# ── PA1-9: the doctor ────────────────────────────────────────────────────────


def doctor(w: World) -> None:
    print("\n── doctor: the analytics checks on this database ──")
    ctx = DoctorContext(database_url=DB_URL)
    results = {name: check_fn(ctx)[0] for name, check_fn in ANALYTICS_CHECKS}
    check(
        "timing_writer_drops reads the recorded drops: none here, a pass",
        results["timing_writer_drops"].status is CheckStatus.PASS,
        f"{results['timing_writer_drops']}",
    )
    check(
        "caught up: analytics_lag and analytics_gaps pass",
        results["analytics_lag"].status is CheckStatus.PASS
        and results["analytics_gaps"].status is CheckStatus.PASS,
        f"{results['analytics_lag']} {results['analytics_gaps']}",
    )
    attribution = results["attribution_quality"]
    check(
        "attribution_quality names the one organization over half unattributed "
        "(umbrella, 3 of 3)",
        attribution.status is CheckStatus.PASS
        and attribution.metric_value == "1"
        and "3 of 3" in attribution.detail,
        f"{attribution}",
    )
    check(
        "public_k_config passes at the default k",
        results["public_k_config"].status is CheckStatus.PASS,
    )
    check(
        "rollup_cardinality passes (a few dozen rows an hour)",
        results["rollup_cardinality"].status is CheckStatus.PASS,
        f"{results['rollup_cardinality']}",
    )
    names = {name for name, _ in ANALYTICS_CHECKS}
    check(
        "the seven analytics checks the application registers are declared",
        names
        == {
            "analytics_lag",
            "analytics_gaps",
            "timing_writer_drops",
            "attribution_quality",
            "public_k_config",
            "rollup_cardinality",
            "synthetic_probes",
        },
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — the analytics surfaces")
    print("=" * 64)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_PUBLIC_K": "2",
        "HYPER_MARKETPLACE_PUBLIC_MIN_REQUESTS": "3",
    }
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
        uma = sign_in(base, "uma")
        r = cara.post("/api/v1/apps", {"slug": "checkout", "display_name": "Checkout"})
        check("initech registers checkout", r.status == 201, r.body[:200])
        initech = mint(cara, "initech", "analytics")
        umbrella = mint(uma, "umbrella", "analytics")
        w = World(
            base,
            cara,
            uma,
            sign_in(base, "ana"),
            sign_in(base, "rex"),
            sign_in(base, "pat"),
            sign_in(base, "gil"),
            sign_in(base, "rudy"),
            sign_in(base, "admin", ADMIN_PASSWORD),
            initech.raw,
            initech.id,
            umbrella.raw,
        )
        # this file folds and measures the rollup itself
        disable_server_rollup(DB_URL)
        traffic(w)
        fold(w)
        customer_usage(w)
        customer_performance(w)
        customer_requests(w)
        customer_access(w)
        public(w)
        provider(w)
        internal(w)
        doctor(w)
    return finish()


if __name__ == "__main__":
    run_main(main)
