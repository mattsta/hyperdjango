#!/usr/bin/env python3
# hyper-test: e2e
"""Marketplace analytics capture, end to end: client applications and the
router's attempt timings.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``):

  - **client applications** — initech registers three apps (a slug, a name,
    an https origin); a duplicate slug, a malformed slug or origin, an origin
    another app has are refused by name; a member without
    ``clientapp.manage`` is refused 403; another organization's apps and keys
    are the 404 of ones that do not exist, and it lists none of them;
  - **resolution at accept, frozen on the snapshot** — the key's binding
    beats an ``X-Client-App`` header, which beats the Referer's origin
    (``HTTP-Referer`` or ``Referer``), else unattributed; an unregistered
    name, another scheme, a lookalike host, credentials, an over-long or
    non-ASCII header and a title alone attribute nothing and never fail the
    accept; a renamed or retired app, and an ended binding, never reach a
    request already accepted;
  - **the cap** — umbrella registers 64 apps; the 65th is refused 409 by
    name;
  - **disclosure** — a provider's statement names no application of its
    customers;
  - **timings** — a trailer's timing block becomes one AttemptTiming row,
    written by the background flush (never on the request), with the
    request's frozen dimensions (its app included), the report's tokens and
    the inter-token histogram; contradictions (a first token after the last,
    a route after dispatch, a ``request_duration`` that is not the block's
    ``e2e_us``) and malformed blocks are refused 400 by name BEFORE any usage
    is taken; failed fallbacks go to ``POST …/attempts`` (the router's only),
    idempotent by request and attempt;
  - **a failed flush loses nothing** — a writer whose first flush fails
    re-buffers the row and the next flush writes it, once;
  - **drops are recorded** — rows a writer's bound drops are recorded
    (``WriterDrop``) once a flush succeeds, and ``marketplace.timing_writer_
    drops`` reads them from the database: PASS before, WARN with the count
    after — never a SKIP.

Peak RSS from the run JSON: about 460 MB (this process, the setup subprocess
and the native server; every body is under 5 KB, the cap tour 65 small
registrations).

Usage:
    uv run hyper-test e2e_marketplace_analytics
"""

import asyncio
import base64
import os
import sys
import time as time_mod
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    detail,
    is_unified,
    mint,
    sign_in,
)
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.batchwriter import DroppedRows  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.ledger import LedgerEntry  # noqa: E402
from hyperdjango.sketch import LATENCY_US, ExpHistogram  # noqa: E402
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
    objs,
)
from services.marketplace.analytics import (  # noqa: E402
    TIMINGS_LEDGER,
    AttemptFact,
    AttemptFields,
    attempt_report,
    persist_timing_drops,
    persist_timings,
    record_attempt,
    timing_writer,
)
from services.marketplace.analytics_checks import timing_writer_drops  # noqa: E402
from services.marketplace.client_apps import MAX_CLIENT_APPS_PER_ORG  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    AttemptOutcome,
    AttemptTiming,
    ClientApp,
    ErrorClass,
    InferenceRequest,
    RequestSnapshot,
    WriterDrop,
)

PORT = TEST_PORTS["marketplace_analytics"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"

# timing-window: the longest the attempt writer's background flush (every
# 0.25 s) may take to land a buffered row; each wait ends as soon as it is
# there.
FLUSH_WAIT_SECONDS = 30.0


# ── Helpers ──────────────────────────────────────────────────────────────────


def _accept(base: str, key: str, headers: dict[str, str] | None = None) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests",
        {"model": LLAMA, "tokens_in": 800, "max_tokens_out": 200},
        headers={**bearer(key), **(headers or {})},
    )


def _app_of(base: str, key: str, headers: dict[str, str]) -> tuple[str | None, str]:
    """The client app an accept with ``headers`` was attributed to, and its
    request id — refused accepts answer ``("refused", "")``. The accept's
    ``client_app`` is REQUIRED (``null``: unattributed): a response without
    it raises here, never reads as the ``None`` an unattributed case
    expects."""
    r = _accept(base, key, headers)
    if r.status != 201:
        return "refused", ""
    body = r.expect(201)
    return nullable(body, "client_app", str), field(body, "id", str)


def _view(base: str, key: str, uid: str) -> JSONObject:
    """The customer's view of one request (200)."""
    return Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)


def _snapshot_app(base: str, key: str, uid: str) -> str | None:
    """The app frozen on the request's snapshot: required, ``null`` when
    unattributed."""
    return nullable(_view(base, key, uid), "snapshot.client_app", str)


def _itl() -> tuple[str, ExpHistogram]:
    histogram = ExpHistogram(LATENCY_US)
    for gap in (9_000, 11_000, 12_500, 30_000):
        histogram.add(gap)
    return base64.b64encode(histogram.encode()).decode("ascii"), histogram


BLOCK = {
    "attempt_no": 1,
    "outcome": "succeeded",
    "streamed": True,
    "queue_us": 5_000,
    "route_us": 1_200,
    "ttfb_us": 80_000,
    "ttft_us": 120_000,
    "ttft_content_us": 150_000,
    "e2e_us": 900_000,
    "client_e2e_us": 910_000,
    "provider_claimed_ttft_us": 100_000,
}


def _trailer(
    router: Session, uid: str, attempt: dict | None, metrics: dict | None = None
) -> E2EResponse:
    body: dict = {
        "source": "stream_trailer",
        "metrics": metrics or {"tokens_in": 800, "tokens_out": 150},
        "facts": {"finish_reason": "stop"},
    }
    if attempt is not None:
        body["attempt"] = attempt
    return router.post(f"/api/v1/requests/{uid}/usage", body)


async def _rows(uid: str) -> list[AttemptTiming]:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        return (
            await AttemptTiming.objects.using(db)
            .filter(idempotency_key__startswith=f"{uid}:")
            .order_by("attempt_no")
            .all()
        )
    finally:
        await db.disconnect()


def _wait_rows(uid: str, count: int) -> list[AttemptTiming]:
    deadline = time_mod.monotonic() + FLUSH_WAIT_SECONDS
    rows = asyncio.run(_rows(uid))
    while len(rows) < count and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        rows = asyncio.run(_rows(uid))
    return rows


async def _app_id(slug: str) -> int:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        app = await ClientApp.objects.using(db).filter(slug=slug).first()
        return 0 if app is None else app.id
    finally:
        await db.disconnect()


# ── Client applications ──────────────────────────────────────────────────────


def apps_tour(cara: Session, uma: Session, pat: Session, uma_key_id: int) -> None:
    print("\n── client applications: register, refuse, disclose ──")
    for slug, origin in (
        ("checkout", "https://shop.example.com"),
        ("mobile", "https://m.example.com:8443/"),
        ("batch-jobs", ""),
    ):
        r = cara.post(
            "/api/v1/apps",
            {"slug": slug, "display_name": slug.title(), "origin": origin},
        )
        check(
            f"initech registers {slug} (201), its origin stored canonical",
            field(r.expect(201), "slug", str) == slug
            and nullable(r.expect(201), "origin", str) == origin.rstrip("/"),
            f"{r.status} {r.body[:200]}",
        )
    refusals = (
        ("a slug it registered before", {"slug": "checkout"}, 409, "already"),
        ("a malformed slug", {"slug": "Bad_Slug"}, 400, "slug"),
        (
            "an http origin",
            {"slug": "a1", "origin": "http://x.example.com"},
            400,
            "https",
        ),
        (
            "an origin with a path",
            {"slug": "a2", "origin": "https://x.example.com/p"},
            400,
            "path",
        ),
        (
            "an origin another app has",
            {"slug": "a3", "origin": "https://shop.example.com"},
            409,
            "checkout",
        ),
    )
    for what, body, status, needle in refusals:
        r = cara.post("/api/v1/apps", {"display_name": "X", **body})
        check(
            f"registering {what} is refused {status} by name",
            is_unified(r, status) and needle in detail(r),
            f"{r.status} {r.body[:200]}",
        )
    r = pat.post("/api/v1/apps", {"slug": "acme-app", "display_name": "A"})
    check(
        "a member without clientapp.manage (acme's publisher) is refused 403",
        r.status == 403,
        f"{r.status} {r.body[:200]}",
    )
    listed = objs(cara.get("/api/v1/apps").expect(200), "apps")
    check(
        "initech lists its three apps, oldest first",
        [field(a, "slug", str) for a in listed] == ["checkout", "mobile", "batch-jobs"],
        str(listed)[:300],
    )
    check(
        "umbrella lists none of initech's",
        arr(uma.get("/api/v1/apps").expect(200), "apps") == [],
    )
    for verb, path, body in (
        ("rename", "/api/v1/apps/checkout/rename", {"display_name": "Mine"}),
        ("retire", "/api/v1/apps/checkout/retire", {}),
        ("bind a key to", "/api/v1/apps/checkout/keys", {"key": uma_key_id}),
    ):
        r = uma.post(path, body)
        check(
            f"umbrella may not {verb} initech's app: the 404 of one that does not exist",
            is_unified(r, 404),
            f"{r.status} {r.body[:200]}",
        )
    r = cara.post("/api/v1/apps/mobile/keys", {"key": uma_key_id})
    check(
        "initech may not bind umbrella's key: the 404 of a key that does not exist",
        is_unified(r, 404),
        f"{r.status} {r.body[:200]}",
    )


def resolution_tour(
    base: str, cara: Session, k1: str, k1_id: int, k2: str, k2_id: int
) -> None:
    print("\n── resolution at accept: binding > header > Referer > none ──")
    r = cara.post("/api/v1/apps/batch-jobs/keys", {"key": k2_id})
    check("k2 is bound to batch-jobs (201)", r.status == 201, r.body[:200])
    cases: tuple[tuple[str, str, dict[str, str], str | None], ...] = (
        ("nothing said", k1, {}, None),
        ("X-Client-App: checkout", k1, {"X-Client-App": "checkout"}, "checkout"),
        ("an unregistered X-Client-App", k1, {"X-Client-App": "nope"}, None),
        (
            "a Referer from the checkout origin",
            k1,
            {"Referer": "https://shop.example.com/cart?x=1"},
            "checkout",
        ),
        (
            "an HTTP-Referer from the mobile origin",
            k1,
            {"HTTP-Referer": "https://m.example.com:8443/x"},
            "mobile",
        ),
        (
            "the default port spelled out",
            k1,
            {"Referer": "https://shop.example.com:443/"},
            "checkout",
        ),
        (
            "a header and a Referer: the header wins",
            k1,
            {"X-Client-App": "mobile", "Referer": "https://shop.example.com/"},
            "mobile",
        ),
        ("an http Referer", k1, {"Referer": "http://shop.example.com/"}, None),
        (
            "a lookalike host",
            k1,
            {"Referer": "https://shop.example.com.evil.net/"},
            None,
        ),
        (
            "credentials in the Referer",
            k1,
            {"Referer": "https://evil@shop.example.com/"},
            None,
        ),
        (
            "an over-long Referer",
            k1,
            {"Referer": "https://shop.example.com/" + "a" * 3000},
            None,
        ),
        ("an over-long header", k1, {"X-Client-App": "checkout" * 500}, None),
        (
            "a title alone",
            k1,
            {"X-Title": "checkout", "X-OpenRouter-Title": "checkout"},
            None,
        ),
        (
            "a bound key with another app's header: the binding wins",
            k2,
            {"X-Client-App": "checkout"},
            "batch-jobs",
        ),
    )
    uids: dict[str, str] = {}
    for what, key, headers, expected in cases:
        app, uid = _app_of(base, key, headers)
        uids[what] = uid
        check(
            f"{what}: {expected or 'unattributed'}",
            app == expected,
            f"got {app!r}",
        )
    first = uids["X-Client-App: checkout"]
    check(
        "the request view shows the app frozen on the snapshot",
        _snapshot_app(base, k1, first) == "checkout",
    )
    r = cara.post("/api/v1/apps/checkout/rename", {"display_name": "Checkout v2"})
    check(
        "checkout is renamed; its slug is not",
        field(r.expect(200), "slug", str) == "checkout",
        r.body[:200],
    )
    r = cara.post("/api/v1/apps/checkout/retire", {})
    check(
        "checkout is retired",
        field(r.expect(200), "state", str) == "retired",
        r.body[:200],
    )
    check(
        "a request accepted before the retirement keeps its app",
        _snapshot_app(base, k1, first) == "checkout",
    )
    app, _ = _app_of(base, k1, {"X-Client-App": "checkout"})
    check("a retired app attributes no new request", app is None, f"got {app!r}")
    r = cara.post("/api/v1/apps/checkout/keys", {"key": k1_id})
    check(
        "a key bound to a retired app is refused 409 by name",
        is_unified(r, 409) and "retired" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = cara.post("/api/v1/apps", {"slug": "checkout", "display_name": "Again"})
    check(
        "a retired slug stays the organization's: registering it again is 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    bound_uid = uids["a bound key with another app's header: the binding wins"]
    r = cara.post("/api/v1/apps/unbind", {"key": k2_id})
    check("k2's binding ends", field(r.expect(200), "ended", bool), r.body[:200])
    app, _ = _app_of(base, k2, {"X-Client-App": "mobile"})
    check(
        "an unbound key is attributed by its header again",
        app == "mobile",
        f"got {app!r}",
    )
    check(
        "the request the binding attributed keeps its app",
        _snapshot_app(base, k2, bound_uid) == "batch-jobs",
    )
    listed = {
        field(a, "slug", str): a
        for a in objs(cara.get("/api/v1/apps").expect(200), "apps")
    }
    check(
        "the listing shows checkout retired and no key bound to batch-jobs",
        field(listed["checkout"], "state", str) == "retired"
        and arr(listed["batch-jobs"], "keys") == [],
        str(listed)[:300],
    )


def cap_tour(uma: Session) -> None:
    print("\n── at most 64 applications per organization ──")
    statuses = [
        uma.post(
            "/api/v1/apps", {"slug": f"app-{n}", "display_name": f"App {n}"}
        ).status
        for n in range(MAX_CLIENT_APPS_PER_ORG)
    ]
    check(
        f"umbrella registers {MAX_CLIENT_APPS_PER_ORG} apps",
        statuses == [201] * MAX_CLIENT_APPS_PER_ORG,
        str(sorted(set(statuses))),
    )
    r = uma.post("/api/v1/apps", {"slug": "one-too-many", "display_name": "No"})
    check(
        "the 65th is refused 409, naming the cap",
        is_unified(r, 409) and str(MAX_CLIENT_APPS_PER_ORG) in detail(r),
        f"{r.status} {r.body[:200]}",
    )


def disclosure_tour(pat: Session, gil: Session) -> None:
    print("\n── a provider is never told its customers' applications ──")
    for who, s in (("acme", pat), ("globex", gil)):
        text = s.get("/api/provider/statement").body
        check(
            f"{who}'s statement names no client application",
            "client_app" not in text
            and not any(slug in text for slug in ("checkout", "mobile", "batch-jobs")),
            text[:200],
        )


# ── Timings ──────────────────────────────────────────────────────────────────


def timing_tour(base: str, router: Session, k1: str) -> None:
    print("\n── a trailer's timing block becomes the attempt's row ──")
    itl, histogram = _itl()
    _, uid = _app_of(base, k1, {"X-Client-App": "mobile"})
    r = _trailer(
        router,
        uid,
        {**BLOCK, "itl": itl},
        {"tokens_in": 800, "tokens_out": 150, "request_duration": 900},
    )
    check(
        "the trailer with its timing block is taken (201) and the attempt acknowledged",
        field(r.expect(201), "attempt.attempt_no", int) == 1,
        f"{r.status} {r.body[:300]}",
    )
    rows = _wait_rows(uid, 1)
    row = rows[0] if rows else None
    mobile = asyncio.run(_app_id("mobile"))
    check(
        "the background flush writes one row with the router's timings, the "
        "report's tokens, the request's app and the inter-token histogram",
        row is not None
        and row.idempotency_key == f"{uid}:1"
        and row.outcome is AttemptOutcome.SUCCEEDED
        and row.error_class is ErrorClass.NONE
        and row.client_app_id == mobile
        and (row.queue_us, row.route_us, row.ttfb_us, row.ttft_us)
        == (5_000, 1_200, 80_000, 120_000)
        and (row.ttft_content_us, row.e2e_us, row.client_e2e_us)
        == (150_000, 900_000, 910_000)
        and (row.input_total, row.out_gen, row.cache_read, row.cache_write)
        == (800, 150, None, None)
        and row.provider_claimed_ttft_us == 100_000
        and row.itl == histogram,
        str(row)[:500] if row is not None else "no row",
    )
    r = _trailer(
        router,
        uid,
        {**BLOCK, "itl": itl},
        {"tokens_in": 800, "tokens_out": 150, "request_duration": 900},
    )
    check("a replay of the trailer is a duplicate (200)", r.status == 200, r.body[:200])
    check("and buffers no second row", len(_wait_rows(uid, 1)) == 1)

    print("\n── contradictions and malformed blocks are refused before usage ──")
    refusals = (
        (
            "a first token after the last",
            {"ttft_us": 950_000, "ttft_content_us": 960_000},
            None,
            "ttft_us",
        ),
        ("a route after the dispatch", {"route_us": 6_000}, None, "route_us"),
        ("a first byte after the first token", {"ttfb_us": 130_000}, None, "ttfb_us"),
        (
            "a request_duration that is not e2e_us",
            {},
            {"tokens_in": 800, "tokens_out": 150, "request_duration": 500},
            "request_duration",
        ),
        ("an unknown outcome", {"outcome": "bogus"}, None, "outcome"),
        ("a timing past an hour", {"e2e_us": 3_600_000_001}, None, "e2e_us"),
        ("an itl that is no histogram", {"itl": "!!!"}, None, "itl"),
    )
    for what, over, metrics, needle in refusals:
        _, fresh = _app_of(base, k1, {})
        r = _trailer(router, fresh, {**BLOCK, **over}, metrics)
        usage = arr(_view(base, k1, fresh), "usage")
        check(
            f"{what}: refused 400 by name, and no usage taken",
            is_unified(r, 400) and needle in r.body and usage == [],
            f"{r.status} {r.body[:240]} usage={usage}",
        )
    _, fresh = _app_of(base, k1, {})
    r = router.post(
        f"/api/v1/requests/{fresh}/usage",
        {"source": "router_estimate", "metrics": {"tokens_in": 800}, "attempt": BLOCK},
    )
    check(
        "an estimate carries no timing: refused 400 by name",
        is_unified(r, 400) and "estimate" in detail(r),
        f"{r.status} {r.body[:200]}",
    )

    print("\n── attempts that produced no usage ──")
    _, failed_uid = _app_of(base, k1, {})
    failure = {
        "attempt_no": 1,
        "outcome": "failed",
        "error_class": "upstream_5xx",
        "upstream_status": 503,
        "queue_us": 4_000,
        "route_us": 1_000,
        "ttfb_us": 30_000,
        "client_e2e_us": 40_000,
    }
    timeout = {
        "attempt_no": 2,
        "outcome": "timed_out",
        "error_class": "timeout_first_byte",
        "queue_us": 45_000,
        "route_us": 1_000,
        "client_e2e_us": 30_045_000,
    }
    first = router.post(f"/api/v1/requests/{failed_uid}/attempts", failure)
    second = router.post(f"/api/v1/requests/{failed_uid}/attempts", timeout)
    replay = router.post(f"/api/v1/requests/{failed_uid}/attempts", failure)
    check(
        "a failed attempt, its timed-out fallback and a replay are each taken (202)",
        [first.status, second.status, replay.status] == [202, 202, 202],
        f"{first.status} {second.status} {replay.status} {first.body[:200]}",
    )
    rows = _wait_rows(failed_uid, 2)
    check(
        "two rows land — the replay is the same attempt — each its outcome and "
        "class, no tokens",
        [(x.attempt_no, x.outcome, x.error_class, x.input_total) for x in rows]
        == [
            (1, AttemptOutcome.FAILED, ErrorClass.UPSTREAM_5XX, None),
            (2, AttemptOutcome.TIMED_OUT, ErrorClass.TIMEOUT_FIRST_BYTE, None),
        ]
        and rows[0].upstream_status == 503,
        str([(x.attempt_no, x.outcome, x.error_class) for x in rows]),
    )
    r = router.post(
        f"/api/v1/requests/{failed_uid}/attempts", {**BLOCK, "attempt_no": 3}
    )
    check(
        "a succeeded attempt is reported with its usage, not here: 400 by name",
        is_unified(r, 400) and "usage" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = router.post("/api/v1/requests/req_nope/attempts", failure)
    check(
        "an attempt of a request that does not exist is 404",
        is_unified(r, 404),
        f"{r.status}",
    )
    r = Session(base).post(
        f"/api/v1/requests/{failed_uid}/attempts",
        failure,
        headers={"Authorization": f"Bearer {k1}"},
    )
    check(
        "a customer's key may not report attempts (403)", r.status == 403, f"{r.status}"
    )


# ── The buffered writer survives a failed flush ──────────────────────────────


async def _flush_survives(uid: str) -> tuple[int, int, int, list[str]]:
    """Record one attempt through a writer whose first flush fails; flush
    until it lands. (calls, pending after, rows for the key, keys)."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    calls = [0]

    async def flaky(entries: list[LedgerEntry[AttemptFact]]) -> None:
        calls[0] += 1
        if calls[0] == 1:
            raise ConnectionError("the database is away for this flush")
        await persist_timings(entries, db)

    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        snapshot = (
            None
            if request is None
            else await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        if snapshot is None:
            return (0, -1, 0, [])
        writer = timing_writer(persist=flaky)
        report = attempt_report(
            AttemptFields(
                attempt_no=7,
                outcome="failed",
                error_class="connect",
                queue_us=2_000,
                route_us=900,
                client_e2e_us=3_000,
            )
        )
        await record_attempt(uid, snapshot, report, {}, writer=writer)
        await writer.flush_pending()
        # The same attempt again: the idempotency key makes it a no-op.
        await record_attempt(uid, snapshot, report, {}, writer=writer)
        await writer.flush_pending()
        rows = (
            await AttemptTiming.objects.using(db)
            .filter(idempotency_key=f"{uid}:7")
            .all()
        )
        return (
            calls[0],
            writer.pending_count(),
            len(rows),
            [r.idempotency_key for r in rows],
        )
    finally:
        await db.disconnect()


def flush_tour(base: str, k1: str) -> None:
    print("\n── a failed flush loses nothing, a retried one duplicates nothing ──")
    _, uid = _app_of(base, k1, {})
    calls, pending, count, keys = asyncio.run(_flush_survives(uid))
    check(
        "the first flush fails and re-buffers the row; the next writes it; the "
        "same attempt recorded again writes nothing more",
        calls >= 3 and pending == 0 and count == 1 and keys == [f"{uid}:7"],
        f"calls {calls} pending {pending} rows {count} {keys}",
    )


async def _drops_recorded(uid: str) -> tuple[int, int, int]:
    """Record five attempts through a writer bounded at two rows and flush
    it. (rows written, drop records, rows they count)."""
    db = Database(DB_URL, max_size=2)
    await db.connect()

    async def persist(entries: list[LedgerEntry[AttemptFact]]) -> None:
        await persist_timings(entries, db)

    async def persist_drops(report: DroppedRows) -> None:
        await persist_timing_drops(report, db)

    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        snapshot = (
            None
            if request is None
            else await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        if snapshot is None:
            return (0, 0, 0)
        writer = timing_writer(persist, persist_drops, max_pending=2)
        for attempt_no in range(10, 15):
            report = attempt_report(
                AttemptFields(
                    attempt_no=attempt_no,
                    outcome="failed",
                    error_class="connect",
                    queue_us=2_000,
                    route_us=900,
                    client_e2e_us=3_000,
                )
            )
            await record_attempt(uid, snapshot, report, {}, writer=writer)
        await writer.flush_pending()
        written = (
            await AttemptTiming.objects.using(db)
            .filter(idempotency_key__startswith=f"{uid}:1")
            .count()
        )
        drops = await WriterDrop.objects.using(db).filter(ledger=TIMINGS_LEDGER).all()
    finally:
        await db.disconnect()
    return (written, len(drops), sum(d.rows for d in drops))


def drops_tour(base: str, k1: str) -> None:
    print("\n── rows dropped at the bound are recorded, and the doctor reads them ──")
    before = timing_writer_drops(DoctorContext(database_url=DB_URL))
    check(
        "no process has recorded a drop: timing_writer_drops passes (never skips)",
        before[0].status is CheckStatus.PASS,
        f"{before}",
    )
    _, uid = _app_of(base, k1, {})
    written, records, rows = asyncio.run(_drops_recorded(uid))
    found = timing_writer_drops(DoctorContext(database_url=DB_URL))
    check(
        "a writer bounded at two keeps the newest two and records the three it "
        "dropped once its flush succeeded",
        written == 2 and records == 1 and rows == 3,
        f"written {written} records {records} rows {rows}",
    )
    check(
        "the doctor warns with the rows every process dropped in the last day",
        len(found) == 1
        and found[0].status is CheckStatus.WARN
        and found[0].metric_value == "3",
        f"{found}",
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — client applications and attempt timings")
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
        uma = sign_in(base, "uma")
        pat = sign_in(base, "pat")
        gil = sign_in(base, "gil")
        router = sign_in(base, "rudy")
        free = mint(cara, "initech", "analytics-free")
        bound = mint(cara, "initech", "analytics-bound")
        uma_key_id = mint(uma, "umbrella", "analytics-umbrella").id
        k1, k1_id = free.raw, free.id
        k2, k2_id = bound.raw, bound.id
        apps_tour(cara, uma, pat, uma_key_id)
        resolution_tour(base, cara, k1, k1_id, k2, k2_id)
        cap_tour(uma)
        disclosure_tour(pat, gil)
        timing_tour(base, router, k1)
        flush_tour(base, k1)
        drops_tour(base, k1)
    return finish()


if __name__ == "__main__":
    run_main(main)
