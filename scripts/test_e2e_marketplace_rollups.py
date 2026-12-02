#!/usr/bin/env python3
# hyper-test: e2e
"""The analytics rollup job end to end: attempt facts and ledger lines
folded into rollup cells, and the prices read from their sums.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``, with ``MARKETPLACE_ANALYTICS_MAX_CELLS=2`` so the cap is
reached). Initech sends requests on acme's DeepSeek R1 (uncached input
0.55, cached 0.14, content and reasoning 2.19 per million) and Llama from
two registered apps and none; the router reports streamed and unstreamed
attempts, a failed first attempt and its fallback; the rater prices every
request, and acme's own report re-rates one (a reversal bundle and new
lines). Before the job runs here, this process (which never ran it) reads
each source's lag from the job's watermarks, as every serving process does
(``read_analytics_lag``), and its gauge says what is waiting. Then the job
runs in this process until caught up, and:

  - **counts reconcile to the facts**: every grain and bucket holds every
    attempt exactly once; failures count (and their class), shape no
    latency; streamed and unstreamed attempts are separate cells, money
    cells (``streamed`` unknown) apart from both;
  - **hour == Σ minutes, day == Σ hours**: every hour row of every cell
    equals the merge of its minute rows, every day row the merge of its
    hours — measure for measure, sketch bytes for sketch bytes;
  - **money reconciles to the journal, per currency**: the charged amount
    over the cells of each grain equals the customer receivable's net over
    every ledger line (the re-rating's reversals included), metric by
    metric, and the billed quantities too; rated requests are the requests
    rated;
  - **idempotent and restartable**: a second run folds nothing and changes
    nothing; the rollups and watermarks dropped and rebuilt one row per
    transaction are the same rows;
  - **the cap**: no organization keeps more than two cells in a finest
    bucket of a customer grain; the rest is its ``other`` cell, and the
    totals do not move;
  - **prices at read** (PA1-5): the effective price per metric over the
    customers' merged cells is the ledger's net amount over its net quantity
    per million, exactly; the average request cost is the net receivable
    over the rated requests;
  - **one bucket per request**: attempts are bucketed at their request's
    ``priced_at``, as its ledger lines are: per minute and per hour of the
    series, a bucket counts the requests priced in it and the rated
    requests priced in it, and holds money exactly where a rated request
    is priced, every bucket with requests priced above zero. A rated request
    the router reported no attempt for (the seed's, and one accepted here
    with the clock moved 30 minutes ahead, so every run has one) is money
    in its own bucket and no request — the check holds wherever the wall
    clock's minute and hour boundaries fall;
  - **retention**: minute rows go past 48 hours while hour and day rows
    stay; the attempt facts' window is the database's clock — a sweep told
    it is 36 days later deletes none of them (the append-only trigger lets
    a row go only past its window) — the rollups untouched;
  - **a late commit** (the watermark's hole rule, through the service's own
    persister and job): an attempt row inserted by a transaction held open
    stops the fold at its id — a later committed row is not folded past it,
    the watermark waits; once it commits the next run folds both, once, and
    passes nothing; held past the grace, the id is given up and counted as
    skipped, the row after it folded, and ``analytics_gaps`` warns; a
    rolled-back write's hole is settled within one run and passed as burned
    (proven empty), no skip counted.

Peak RSS: about 500 MB (this process, the setup subprocess and the native
server; a few dozen requests).

Usage:
    uv run hyper-test e2e_marketplace_rollups
"""

import asyncio
import os
import sys
import threading
import time as time_mod
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    caught_up,
    disable_server_rollup,
    mint_key,
    sign_in,
    wait_timings,
    with_db,
)
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.ledger import LedgerEntry as BufferEntry  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.pricing import PRICING_CONTEXT  # noqa: E402
from hyperdjango.retention import expire  # noqa: E402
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
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import arr, field  # noqa: E402
from hyperdjango.watermarks import Watermark  # noqa: E402
from services.marketplace.accept import RequestOrder, accept_request  # noqa: E402
from services.marketplace.analytics import (  # noqa: E402
    AttemptFields,
    attempt_fact,
    attempt_report,
    persist_timings,
)
from services.marketplace.analytics_checks import analytics_gaps  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    GRAIN_BUCKETS,
    AttemptTiming,
    Grain,
    InferenceRequest,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    PerfRollup,
    Rating,
    RequestSnapshot,
    RollupBucket,
    buckets_of,
)
from services.marketplace.observability import ANALYTICS_BACKLOG  # noqa: E402
from services.marketplace.price_metrics import (  # noqa: E402
    all_in_per_million,
    average_request_cost,
    effective_price,
    per_display_unit,
)
from services.marketplace.rollups import (  # noqa: E402
    CUSTOMER_GRAINS,
    DECISION_WATERMARK,
    LEDGER_WATERMARK,
    ROLLUP_LOCK,
    TIMING_WATERMARK,
    AnalyticsSource,
    Measures,
    RollupConfig,
    RollupRun,
    SourceLag,
    bucket_start,
    read_analytics_lag,
    run_rollup,
    source_lags,
)

PORT = TEST_PORTS["marketplace_rollups"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

REASONER = "deepseek/deepseek-r1"
LLAMA = "meta-llama/llama-3.1-70b"
MAX_CELLS = 2

# timing-window: the longest the rating queue and the attempt writer's
# background flush may take to land their rows; each wait ends as soon as
# they are there.
QUEUE_WAIT_SECONDS = 30.0

# timing-window: the longest the rollup takes to catch up (a hole in a
# source's ids is passed once every transaction that could hold it has
# ended, or after the grace below); each wait ends as soon as it has.
CATCH_UP_SECONDS = 60.0

CONFIG = RollupConfig(max_cells=MAX_CELLS, grace=timedelta(seconds=10))


# ── Helpers ──────────────────────────────────────────────────────────────────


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
UNSTREAMED = {
    "outcome": "succeeded",
    "streamed": False,
    "queue_us": 4_000,
    "route_us": 1_000,
    "ttfb_us": 300_000,
    "e2e_us": 700_000,
    "client_e2e_us": 710_000,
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
    """One request of the traffic: its uid, and how many attempts it had."""

    uid: str
    attempts: int
    reasoned: bool = False


def traffic(base: str, key: str, router: Session) -> list[Sent]:
    print("\n── traffic: two apps and none, streamed and not, a failed attempt ──")
    sent: list[Sent] = []
    plan = (
        (REASONER, "checkout", STREAMED, False),
        (REASONER, "checkout", UNSTREAMED, False),
        (REASONER, "mobile", STREAMED, True),
        (REASONER, None, STREAMED, False),
        (LLAMA, "mobile", UNSTREAMED, False),
        (LLAMA, None, STREAMED, False),
    )
    for model, app, block, fallback in plan:
        r = Session(base).post(
            "/api/v1/requests",
            {
                "model": model,
                "tokens_in": 1_000,
                "max_tokens_out": 200,
                "allow_providers": ["acme"],
            },
            headers=bearer(key, app),
        )
        uid = field(r.expect(201), "id", str)
        check(
            f"a {model} request from {app or 'no app'} is accepted",
            uid != "",
            f"{r.status} {r.body[:200]}",
        )
        attempts = 1
        if fallback:
            r = router.post(f"/api/v1/requests/{uid}/attempts", FAILED)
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
        r = router.post(
            f"/api/v1/requests/{uid}/usage",
            {
                "source": "stream_trailer",
                "metrics": metrics,
                "facts": {"finish_reason": "stop"},
                "attempt": {**block, "attempt_no": attempts},
            },
        )
        check("its trailer and timing block are taken (201)", r.status == 201, r.body)
        sent.append(Sent(uid, attempts, model == REASONER))
    return sent


MONEY_ONLY_AHEAD = timedelta(minutes=30)
"""How far ahead of the traffic the money-only request is priced: past any
minute the traffic reaches, and inside every retention window the tours
sweep (minute rows go at 48 hours; the sweep is told 49)."""


async def _accept_ahead(db: Database) -> str:
    """Accept one initech Llama request in this process with the clock moved
    :data:`MONEY_ONLY_AHEAD`: its snapshot's ``priced_at`` — the instant its
    attempts and its money are bucketed at — is in a minute no request of
    the traffic can reach."""
    initech = await Organization.objects.using(db).filter(slug="initech").first()
    with shifted_wall_clock() as clock:
        clock.advance(MONEY_ONLY_AHEAD)
        accepted = await accept_request(
            RequestOrder(LLAMA, "realtime", "standard", 1_000, 200, ("acme",)),
            org_id=initech.id,
            user_id=None,
            key_id=None,
            db=db,
        )
    return accepted.request.uid


def money_only(router: Session) -> str:
    """A rated request the router reported no attempt for — as the seed's
    own request is: its money is in the rollups at its ``priced_at``, and no
    request or attempt is. Placed deterministically in another minute, so the
    tours see a bucket holding money and no requests on every run, not only
    on a run whose traffic crossed the seed's minute."""
    print("\n── a rated request with no attempt, priced in another minute ──")
    uid = asyncio.run(with_db(DB_URL, _accept_ahead))
    r = router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": 150},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        "a trailer without a timing block is taken (201): money, no attempt",
        r.status == 201,
        r.body,
    )
    return uid


def _ratings(base: str, key: str, uid: str) -> int:
    r = Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key))
    return len(arr(r.expect(200), "ratings"))


def _wait_ratings(base: str, key: str, uid: str, count: int) -> bool:
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    while _ratings(base, key, uid) < count and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
    return _ratings(base, key, uid) >= count


def rating(base: str, key: str, acme_key: str, sent: list[Sent]) -> None:
    print("\n── every request rated; one re-rated by the provider's report ──")
    check(
        "every request is rated",
        all(_wait_ratings(base, key, s.uid, 1) for s in sent),
    )
    r = Session(base).post(
        "/api/provider/reports",
        {
            "request_id": sent[0].uid,
            "generation_id": "gen-rollup-1",
            "metrics": {
                "tokens_in": 1_000,
                "cached_tokens_in": 400,
                "content_tokens_out": 80,
                "reasoning_tokens": 20,
            },
        },
        headers=bearer(acme_key),
    )
    check(
        "acme reports other counts before the deadline", r.status in (200, 201), r.body
    )
    check(
        "... and the request is re-rated (a reversal bundle and new lines)",
        _wait_ratings(base, key, sent[0].uid, 2),
    )


async def _catch_up(config: RollupConfig) -> list[RollupRun]:
    async def run(db: Database) -> list[RollupRun]:
        runs: list[RollupRun] = []
        deadline = time_mod.monotonic() + CATCH_UP_SECONDS
        while True:
            runs.append(await run_rollup(db, config))
            if await caught_up(db) or time_mod.monotonic() > deadline:
                return runs
            await asyncio.sleep(0.5)

    return await with_db(DB_URL, run)


# ── Reading the rollups back ─────────────────────────────────────────────────

type Key = tuple[Grain, RollupBucket, datetime, str]


def merged(rows: Iterable[PerfRollup]) -> Measures:
    """The measures of ``rows`` merged (the row a group of cells or buckets
    would have), as the read path's group_rows merges them."""
    total = Measures()
    for row in rows:
        total.merge(Measures.of_row(row))
    return total


async def _rows(db: Database) -> list[PerfRollup]:
    return await PerfRollup.objects.using(db).order_by("id").all()


def _by_key(rows: list[PerfRollup]) -> dict[Key, PerfRollup]:
    return {(r.grain, r.bucket, r.bucket_start, r.cell): r for r in rows}


def _snapshot(rows: list[PerfRollup]) -> dict[Key, Measures]:
    return {key: Measures.of_row(row) for key, row in _by_key(rows).items()}


def _group(rows: list[PerfRollup], grain: Grain, bucket: RollupBucket) -> Measures:
    return merged(r for r in rows if r.grain is grain and r.bucket is bucket)


def _finer(
    rows: list[PerfRollup], coarse: RollupBucket, fine: RollupBucket
) -> list[str]:
    """Every ``coarse`` row whose measures (and sketch bytes) are not the
    merge of its ``fine`` rows."""
    wrong: list[str] = []
    for row in rows:
        if row.bucket is not coarse or fine not in buckets_of(row.grain):
            continue
        parts = [
            r
            for r in rows
            if (r.grain, r.bucket, r.cell) == (row.grain, fine, row.cell)
            and bucket_start(r.bucket_start, coarse) == row.bucket_start
        ]
        total = merged(parts)
        own = Measures.of_row(row)
        if total != own or total.h_e2e.encode() != own.h_e2e.encode():
            wrong.append(f"{row.grain.value} {row.bucket_start} {row.cell}")
    return wrong


@dataclass
class Journal:
    """The customer receivable's net over every ledger line, exactly."""

    net: dict[str, Decimal]
    by_metric: dict[str, Decimal]
    quantity: dict[str, Decimal]
    rated: int


async def _journal(db: Database) -> Journal:
    net: dict[str, Decimal] = {}
    by_metric: dict[str, Decimal] = {}
    quantity: dict[str, Decimal] = {}
    lines = (
        await LedgerEntry.objects.using(db)
        .filter(account=LedgerAccount.CUSTOMER_RECEIVABLE)
        .all()
    )
    for line in lines:
        amount = (
            line.amount if line.side is LedgerSide.DEBIT else line.amount.copy_negate()
        )
        units = (
            line.quantity
            if line.side is LedgerSide.DEBIT
            else line.quantity.copy_negate()
        )
        net[line.currency] = PRICING_CONTEXT.add(
            net.get(line.currency, Decimal(0)), amount
        )
        by_metric[line.metric_code] = PRICING_CONTEXT.add(
            by_metric.get(line.metric_code, Decimal(0)), amount
        )
        quantity[line.metric_code] = PRICING_CONTEXT.add(
            quantity.get(line.metric_code, Decimal(0)), units
        )
    rated = await Rating.objects.using(db).filter(replaces_id=None).count()
    return Journal(net, by_metric, quantity, rated)


@dataclass
class Placement:
    """Where each request belongs: the ``priced_at`` of every request the
    router reported attempts for (the traffic), and of every rated request
    (the traffic, the money-only request and the seed's)."""

    requests: list[datetime]
    rated: list[datetime]
    ahead: datetime
    """The money-only request's."""


def _placement(
    sent: list[Sent], ahead: str
) -> Callable[[Database], Awaitable[Placement]]:
    async def read(db: Database) -> Placement:
        money_only = await InferenceRequest.objects.using(db).filter(uid=ahead).first()
        ids = [
            row["id"]
            for row in await InferenceRequest.objects.using(db)
            .filter(uid__in=[s.uid for s in sent])
            .values("id")
            .all()
        ]
        rated_ids = [
            row["request_id"]
            for row in await Rating.objects.using(db)
            .filter(replaces_id=None)
            .values("request_id")
            .all()
        ]
        priced = {
            snap.request_id: snap.priced_at
            for snap in await RequestSnapshot.objects.using(db)
            .filter(request_id__in=[*ids, *rated_ids])
            .all()
        }
        return Placement(
            [priced[i] for i in ids],
            [priced[i] for i in rated_ids],
            priced[money_only.id],
        )

    return read


def _per_bucket(instants: list[datetime], bucket: RollupBucket) -> dict[datetime, int]:
    counts: dict[datetime, int] = {}
    for at in instants:
        start = bucket_start(at, bucket)
        counts[start] = counts.get(start, 0) + 1
    return counts


def _nonzero(amounts: dict[str, Decimal]) -> dict[str, Decimal]:
    return {k: v for k, v in amounts.items() if v != 0}


# ── Tours ────────────────────────────────────────────────────────────────────


def _lag_gauge(text: str, source: AnalyticsSource) -> float | None:
    prefix = (
        f'hyperdjango_marketplace_analytics_lag_seconds{{source="{source.value}"}} '
    )
    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return None


LAG_SENTINEL = datetime(2000, 1, 1, tzinfo=UTC)
"""A reading no watermark can give: what the tour starts this process with."""
LAG_SENTINEL_AGE = 86_400.0
"""A gauge at least this old would be the sentinel's age, not a watermark's."""


def _read_from_watermark(reading: datetime | None, oldest: datetime | None) -> bool:
    """The reading came from the watermarks: it is not the sentinel, and it is
    the oldest unfolded row now or one the job has folded since (a tick of
    the server's may land between the two reads)."""
    if reading == LAG_SENTINEL:
        return False
    if reading == oldest:
        return True
    return reading is not None and (oldest is None or reading < oldest)


def lag_reading_tour() -> None:
    print("\n── the lag, read by a process that never ran the job (A3-20) ──")
    # This process has run no rollup; its readings start as a sentinel no
    # watermark can give, so what follows can only have been read from them.
    for reading in ANALYTICS_BACKLOG.values():
        reading.oldest_due_at = LAG_SENTINEL
    was = is_enabled()
    enable()
    try:
        asyncio.run(with_db(DB_URL, read_analytics_lag))
        text = collect_prometheus_text().decode()
    finally:
        if not was:
            disable()
    lags = asyncio.run(with_db(DB_URL, source_lags))
    readings = {s: ANALYTICS_BACKLOG[s].oldest_due_at for s in AnalyticsSource}
    check(
        "a process that never ran the job reads each source's lag from the "
        "job's watermarks (the oldest unfolded row, never the sentinel it "
        "started with), and exports it as its gauge (the row's age, whole "
        "seconds; 0 only when nothing is unfolded)",
        all(
            _read_from_watermark(readings[lag.source], lag.oldest_unfolded)
            and (gauge := _lag_gauge(text, lag.source)) is not None
            and gauge < LAG_SENTINEL_AGE
            and (readings[lag.source] is not None or gauge == 0)
            for lag in lags
        ),
        f"{readings} {[(lag.source.value, lag.oldest_unfolded) for lag in lags]} "
        f"{[_lag_gauge(text, s) for s in AnalyticsSource]}",
    )


def fold_tour(sent: list[Sent], ahead: str) -> dict[Key, Measures]:
    print("\n── the job folds to the end ──")
    attempts = sum(s.attempts for s in sent)
    check(
        "every attempt's fact row landed",
        wait_timings(DB_URL, attempts, QUEUE_WAIT_SECONDS) == attempts,
    )
    # Whatever folded before this point (the seed's lifespan may have, with
    # the service's settings) is dropped: the fold under test starts from
    # nothing with CONFIG, the same as the rebuild it is compared with.
    asyncio.run(with_db(DB_URL, _reset))
    runs = asyncio.run(_catch_up(CONFIG))
    check(
        "the job catches up with both sources",
        asyncio.run(with_db(DB_URL, caught_up)),
        repr(runs[-1]),
    )
    check(
        "... and caught up, the lag is none",
        runs[-1].timing.oldest_unfolded is None
        and runs[-1].ledger.oldest_unfolded is None,
        repr(runs[-1]),
    )
    rows = asyncio.run(with_db(DB_URL, _rows))
    journal = asyncio.run(with_db(DB_URL, _journal))
    placement = asyncio.run(with_db(DB_URL, _placement(sent, ahead)))

    print("\n── counts reconcile to the facts ──")
    for grain, buckets in GRAIN_BUCKETS.items():
        for bucket in buckets:
            m = _group(rows, grain, bucket)
            check(
                f"{grain.value}/{bucket.value}: {attempts} attempts, "
                f"{len(sent)} requests, one failure (upstream_5xx)",
                (m.attempts, m.requests, m.failed, m.succeeded)
                == (attempts, len(sent), 1, len(sent))
                and m.errors_by_class == {"upstream_5xx": 1},
                f"{m.attempts} {m.requests} {m.failed} {m.errors_by_class}",
            )
    market = [r for r in rows if r.grain is Grain.MARKET]
    streams = {r.streamed for r in market}
    check(
        "streamed, unstreamed and money cells (streamed unknown) are apart",
        streams == {True, False, None},
        f"{streams}",
    )
    minute = _group(rows, Grain.MARKET, RollupBucket.MINUTE)
    unstreamed = merged(
        r for r in market if r.bucket is RollupBucket.MINUTE and r.streamed is False
    )
    check(
        "every succeeded attempt shapes the end-to-end sketch; no failure does; "
        "no unstreamed attempt has a first-token time",
        minute.h_e2e.count == len(sent)
        and minute.h_client_e2e.count == len(sent)
        and unstreamed.h_ttft.count == 0
        and unstreamed.h_e2e.count == 2,
        f"{minute.h_e2e.count} {unstreamed.h_ttft.count} {unstreamed.h_e2e.count}",
    )

    reasoned = sum(1 for s in sent if s.reasoned)
    check(
        f"output keeps its parts: {reasoned} reasoning request(s) split 100 "
        "content + 50 reasoning; the rest reported tokens_out alone (150, no "
        "split)",
        reasoned > 0
        and minute.out_gen == 150 * len(sent)
        and (minute.content_out, minute.reasoning) == (100 * reasoned, 50 * reasoned),
        f"{minute.out_gen} {minute.content_out} {minute.reasoning}",
    )

    print("\n── hour == Σ minutes, day == Σ hours ──")
    check(
        "every hour row is the merge of its minutes, sketch bytes included",
        _finer(rows, RollupBucket.HOUR, RollupBucket.MINUTE) == [],
    )
    check(
        "every day row is the merge of its hours",
        _finer(rows, RollupBucket.DAY, RollupBucket.HOUR) == [],
    )

    print("\n── money reconciles to the journal ──")
    for grain, buckets in GRAIN_BUCKETS.items():
        m = _group(rows, grain, buckets[-1])
        check(
            f"{grain.value}: the charged amount is the receivable's net "
            f"({journal.net.get('USD')}), metric by metric, quantities too",
            {"USD": m.amount_customer} == journal.net
            and _nonzero(m.amount_by_dim) == _nonzero(journal.by_metric)
            and _nonzero(m.qty_by_dim) == _nonzero(journal.quantity)
            and m.rated_requests == journal.rated,
            f"{m.amount_customer} {m.amount_by_dim} {journal.by_metric} "
            f"{m.rated_requests}/{journal.rated}",
        )

    print("\n── a request's tokens and money in one bucket (A3-4) ──")
    check(
        "the money-only request is priced in a minute no request of the traffic is in",
        bucket_start(placement.ahead, RollupBucket.MINUTE)
        not in _per_bucket(placement.requests, RollupBucket.MINUTE),
        f"{placement.ahead} vs {placement.requests}",
    )
    for grain, bucket in (
        (Grain.MARKET, RollupBucket.MINUTE),
        (Grain.CUSTOMER, RollupBucket.HOUR),
    ):
        series: dict[datetime, Measures] = {}
        for row in rows:
            if row.grain is grain and row.bucket is bucket:
                series.setdefault(row.bucket_start, Measures()).merge(
                    Measures.of_row(row)
                )
        requests = {s: m.requests for s, m in series.items() if m.requests}
        rated = {s: m.rated_requests for s, m in series.items() if m.rated_requests}
        with_money = {s for s, m in series.items() if m.amount_customer}
        expected_rated = _per_bucket(placement.rated, bucket)
        check(
            f"{grain.value}, per {bucket.value} of the series: each bucket holds "
            "the requests whose priced_at is in it, and the rated requests "
            "(and money) of exactly those priced in it — attempts and money of "
            "one request in one bucket, a request with money and no attempt "
            "(the seed's, the money-only one) a bucket of money alone — and "
            "every bucket holding requests prices above zero",
            bool(series)
            and requests == _per_bucket(placement.requests, bucket)
            and rated == expected_rated
            and with_money == set(expected_rated)
            and all(
                (price := all_in_per_million(series[start])) is not None and price > 0
                for start in requests
            ),
            "; ".join(
                f"{start.isoformat()}: {m.requests} requests, "
                f"{m.rated_requests} rated, "
                f"{m.amount_customer} charged, all-in {all_in_per_million(m)}"
                for start, m in sorted(series.items())
            )
            + f" | expected requests {_per_bucket(placement.requests, bucket)} "
            f"rated {expected_rated}",
        )

    print("\n── the cap ──")
    per_bucket: dict[tuple[Grain, datetime, int | None], list[PerfRollup]] = {}
    for row in rows:
        if (
            row.grain not in CUSTOMER_GRAINS
            or row.bucket is not buckets_of(row.grain)[0]
        ):
            continue
        per_bucket.setdefault((row.grain, row.bucket_start, row.org_id), []).append(row)
    check(
        f"no organization keeps more than {MAX_CELLS} cells in a finest bucket "
        "of a customer grain; the rest is its other cell",
        all(
            len([r for r in group if not r.collapsed]) <= MAX_CELLS
            for group in per_bucket.values()
        )
        and any(r.collapsed for r in rows),
        f"{[(k[0].value, len(v)) for k, v in per_bucket.items()]}",
    )
    return _snapshot(rows)


async def _price_check(db: Database) -> tuple[bool, str]:
    m = merged(
        await PerfRollup.objects.using(db)
        .filter(grain=Grain.CUSTOMER, bucket=RollupBucket.DAY, currency="USD")
        .all()
    )
    journal = await _journal(db)
    wrong: list[str] = []
    for code, amount in _nonzero(journal.by_metric).items():
        units = journal.quantity[code]
        expected = Fraction(amount) / Fraction(units) * per_display_unit(code)
        if effective_price(m, code) != expected:
            wrong.append(f"{code}: {effective_price(m, code)} != {expected}")
    if average_request_cost(m) != Fraction(journal.net["USD"]) / journal.rated:
        wrong.append(f"average {average_request_cost(m)}")
    return not wrong, "; ".join(wrong)


def prices_tour() -> None:
    print("\n── prices at read (PA1-5) ──")
    ok, detail = asyncio.run(with_db(DB_URL, _price_check))
    check(
        "the effective price per metric over the customers' merged USD cells "
        "is the ledger's net amount over net quantity per million, exactly; "
        "the average request cost the net receivable over the rated requests",
        ok,
        detail,
    )


async def _reset(db: Database) -> None:
    async with db.transaction():
        await locked_key(db, ROLLUP_LOCK)
        await db.execute("DELETE FROM mkt_perf_rollups")
        await db.execute(
            "DELETE FROM hyper_watermarks WHERE name = ANY($1)",
            [TIMING_WATERMARK, LEDGER_WATERMARK, DECISION_WATERMARK],
        )


def rerun_tour(before: dict[Key, Measures]) -> None:
    print("\n── idempotent and restartable ──")
    again = asyncio.run(_catch_up(CONFIG))
    check(
        "a second run folds nothing",
        again[0].timing.folded == 0 and again[0].ledger.folded == 0,
        repr(again[0]),
    )
    check(
        "... and changes no row",
        _snapshot(asyncio.run(with_db(DB_URL, _rows))) == before,
    )
    asyncio.run(with_db(DB_URL, _reset))
    asyncio.run(
        _catch_up(RollupConfig(batch=1, max_cells=MAX_CELLS, grace=CONFIG.grace))
    )
    check(
        "rollups and watermarks dropped and rebuilt one source row per "
        "transaction are the same rows",
        _snapshot(asyncio.run(with_db(DB_URL, _rows))) == before,
    )


async def _expire(db: Database) -> tuple[int, int, int, int, int]:
    now = utc_now()
    before = await PerfRollup.objects.using(db).count()
    minutes = (
        await PerfRollup.objects.using(db).filter(bucket=RollupBucket.MINUTE).count()
    )
    gone = await expire(PerfRollup, now=now + timedelta(hours=49), db=db)
    facts = await expire(AttemptTiming, now=now + timedelta(days=36), db=db)
    left = await PerfRollup.objects.using(db).count()
    kept = await AttemptTiming.objects.using(db).count()
    return minutes, gone, facts, before - left, kept


def retention_tour(attempts: int) -> None:
    print("\n── retention ──")
    minutes, gone, facts, removed, kept = asyncio.run(with_db(DB_URL, _expire))
    check(
        "past 48 hours the minute rows go and the hour and day rows stay",
        gone == minutes == removed and minutes > 0,
        f"minutes {minutes} gone {gone} removed {removed}",
    )
    check(
        "the attempt facts' window is the database's: a sweep told it is 36 "
        "days later deletes none of them (the append-only trigger lets a row "
        "go only past its 35 days by the database's clock, whoever asks)",
        facts == 0 and kept == attempts,
        f"deleted {facts} kept {kept} of {attempts}",
    )


# ── A late commit: a transaction holding an id open ─────────────────────────

# timing-window: the longest the holding thread waits to be told to end its
# transaction; each step ends as soon as the main thread signals.
HOLD_SECONDS = 60.0


def _late_fact(uid: str, attempt_no: int) -> Callable[[Database], Awaitable[None]]:
    """Write one failed attempt of request ``uid`` through the service's own
    persister (the attempt writer's flush), on the database given."""

    async def write(db: Database) -> None:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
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
        fact = attempt_fact(uid, snapshot, report, {})
        await persist_timings([BufferEntry(f"late-{uid}-{attempt_no}", fact)], db)

    return write


@dataclass
class Holder:
    """A thread holding one transaction open around one inserted fact."""

    inserted: threading.Event
    release: threading.Event
    rollback: bool
    thread: threading.Thread | None = None

    def start(self, write: Callable[[Database], Awaitable[None]]) -> None:
        async def run() -> None:
            db = Database(DB_URL, max_size=1)
            await db.connect()
            try:
                async with db.transaction():
                    await write(db)
                    self.inserted.set()
                    await asyncio.to_thread(self.release.wait, HOLD_SECONDS)
                    if self.rollback:
                        raise _RolledBack
            except _RolledBack:
                pass
            finally:
                await db.disconnect()

        self.thread = threading.Thread(target=lambda: asyncio.run(run()))
        self.thread.start()
        self.inserted.wait(HOLD_SECONDS)

    def end(self) -> None:
        self.release.set()
        if self.thread is not None:
            self.thread.join(HOLD_SECONDS)


class _RolledBack(Exception):
    """Raised inside the held transaction to roll it back."""


SETTLE_RUNS = 240
"""The most extra runs a proven hole waits for the server's other
transactions to end (0.5 s apart). The horizon is SERVER-wide: under a
full suite, other files' transactions on the shared PostgreSQL hold it
back for tens of seconds."""

SETTLE_CONFIG = RollupConfig(max_cells=MAX_CELLS, grace=timedelta(seconds=SETTLE_RUNS))
"""The burned phase's fold: a grace past the whole settle budget, so a hole
a rolled-back write left is either proven empty (burned) or still waited
on — never given up. With CONFIG's 10 s grace, a busy shared server held
the horizon past the grace and the fold gave the hole up as SKIPPED: the
right production answer to a hole it could not prove, and the wrong
subject for a check about the proof."""


async def _timing_watermark(db: Database) -> Watermark:
    watermark = await Watermark.objects.using(db).filter(name=TIMING_WATERMARK).first()
    assert watermark is not None
    return watermark


async def _timing_lag(db: Database) -> SourceLag:
    return next(
        lag for lag in await source_lags(db) if lag.source is AnalyticsSource.TIMING
    )


async def _late_attempts(db: Database) -> int:
    return merged(
        r
        for r in await PerfRollup.objects.using(db)
        .filter(grain=Grain.MARKET, bucket=RollupBucket.MINUTE)
        .all()
    ).attempts


def _fold_once(config: RollupConfig) -> RollupRun:
    return asyncio.run(with_db(DB_URL, lambda db: run_rollup(db, config)))


def late_commit_tour(sent: list[Sent]) -> None:
    print("\n── a late commit: the fold waits for a held id, then folds it once ──")
    uid = sent[0].uid
    asyncio.run(_catch_up(CONFIG))
    before = asyncio.run(with_db(DB_URL, _late_attempts))
    lag = asyncio.run(with_db(DB_URL, _timing_lag))
    holder = Holder(threading.Event(), threading.Event(), rollback=False)
    holder.start(_late_fact(uid, 14))
    asyncio.run(with_db(DB_URL, _late_fact(uid, 15)))
    _fold_once(CONFIG)
    waiting = asyncio.run(with_db(DB_URL, _timing_lag))
    check(
        "an attempt row inserted by a transaction still open holds the fold: a "
        "later committed row is not folded past the hole, the watermark waits on it",
        waiting.waiting_on_gap
        and waiting.last_id == lag.last_id
        and waiting.skipped == lag.skipped
        and asyncio.run(with_db(DB_URL, _late_attempts)) == before,
        f"{lag} → {waiting}",
    )
    holder.end()
    _fold_once(CONFIG)
    after = asyncio.run(with_db(DB_URL, _timing_lag))
    check(
        "the transaction commits: the next run folds both rows, once, and "
        "passes nothing as a hole",
        not after.waiting_on_gap
        and after.last_id >= lag.last_id + 2
        and after.skipped == lag.skipped
        and after.folded == lag.folded + 2
        and asyncio.run(with_db(DB_URL, _late_attempts)) == before + 2,
        f"{lag} → {after}",
    )

    print("\n── past the grace, the hole is passed and counted ──")
    brief = RollupConfig(max_cells=MAX_CELLS, grace=timedelta(0))
    held_back = Holder(threading.Event(), threading.Event(), rollback=True)
    held_back.start(_late_fact(uid, 16))
    asyncio.run(with_db(DB_URL, _late_fact(uid, 13)))
    _fold_once(brief)
    _fold_once(brief)
    passed = asyncio.run(with_db(DB_URL, _timing_lag))
    held_back.end()
    gaps = analytics_gaps(DoctorContext(database_url=DB_URL))[0]
    check(
        "a transaction held past the grace: its id is passed as a hole and "
        "counted, the committed row after it folded, and the doctor's "
        "analytics_gaps warns",
        not passed.waiting_on_gap
        and passed.skipped == after.skipped + 1
        and passed.folded == after.folded + 1
        and gaps.status is CheckStatus.WARN,
        f"{after} → {passed} {gaps}",
    )

    print("\n── a rolled-back write settles within one run, burned ──")
    burnt = Holder(threading.Event(), threading.Event(), rollback=True)
    burnt.start(_late_fact(uid, 11))
    burnt.end()
    asyncio.run(with_db(DB_URL, _late_fact(uid, 12)))
    _fold_once(SETTLE_CONFIG)
    watermark = asyncio.run(with_db(DB_URL, _timing_watermark))
    check(
        "one run does not stop at the hole a rolled-back write left: it waits "
        "the settle within its budget and takes the horizon (or passes it)",
        watermark.gap_after is None or watermark.gap_horizon is not None,
        f"gap after {watermark.gap_after} horizon {watermark.gap_horizon}",
    )
    # The horizon clears when every transaction below it has ended — on the
    # whole server, other databases' included — so a shared server may hold
    # the pass for a later run.
    # timing-window: the most runs waited for the server's other transactions.
    for _ in range(SETTLE_RUNS):
        if not asyncio.run(with_db(DB_URL, _timing_lag)).waiting_on_gap:
            break
        time_mod.sleep(0.5)
        _fold_once(SETTLE_CONFIG)
    settled = asyncio.run(with_db(DB_URL, _timing_lag))
    check(
        "... and the hole is passed as PROVEN empty: burned, not given up — "
        "no skip counted, the doctor's give-up window untouched — the row "
        "after it folded",
        not settled.waiting_on_gap
        and settled.burned == passed.burned + 1
        and settled.skipped == passed.skipped
        and settled.skipped_at == passed.skipped_at
        and settled.folded == passed.folded + 1,
        f"{passed} → {settled}",
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — the analytics rollup job and prices at read")
    print("=" * 64)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_ANALYTICS_MAX_CELLS": str(MAX_CELLS),
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    disable_server_rollup(DB_URL)
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        cara = sign_in(base, "cara")
        pat = sign_in(base, "pat")
        router = sign_in(base, "rudy")
        for slug in ("checkout", "mobile"):
            r = cara.post("/api/v1/apps", {"slug": slug, "display_name": slug})
            check(f"initech registers {slug}", r.status == 201, r.body[:200])
        key = mint_key(cara, "initech", "rollups")
        acme_key = mint_key(pat, "acme-inference", "rollup-reports")
        sent = traffic(base, key, router)
        ahead = money_only(router)
        check(
            "... and it is rated",
            _wait_ratings(base, key, ahead, 1),
        )
        rating(base, key, acme_key, sent)
        lag_reading_tour()
        before = fold_tour(sent, ahead)
        prices_tour()
        rerun_tour(before)
        retention_tour(sum(s.attempts for s in sent))
        late_commit_tour(sent)
    return finish()


if __name__ == "__main__":
    run_main(main)
