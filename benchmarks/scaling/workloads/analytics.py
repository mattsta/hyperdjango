"""Analytics — recording into and folding exponential-bucket histograms.

A router records every measured duration into the histogram of its cell
(``ExpHistogram.add``), once per delta on the request path; the rollup job
folds minute histograms into hours and days (``ExpHistogram.merge``).

``sketch_add``    one latency into this thread's ``LATENCY_US`` histogram,
                  cycling through 64 values spread over ~120 buckets
``sketch_merge``  one minute histogram (1000 latencies) into this thread's
                  running hour
``mkt_client_app_resolve``
                  the marketplace's per-accept attribution: one shelf lookup
                  of an organization's pinned app table (a
                  :class:`~hyperdjango.buildonce.BuildOnceCache` every thread
                  reads, as accept does) and ``resolve_client_app`` over a
                  cycle of a bound key, an ``X-Client-App`` slug, a Referer
                  and nothing
``timing_ingest_append``
                  the marketplace usage report's timing work: validate the
                  router's timing block (``attempt_report``), record the
                  attempt (``attempt_fact``) and append it to the process's
                  one background-only ``BatchWriter`` every thread shares

Every thread owns its histograms and its values; what they share is what the
platform shares — the pinned spec constant and its boundary table, read on
every ``add``, which is the part these rows exist to watch. The app table is
the one shared value in its row: production hands every request thread the
same pinned table, so the row measures exactly that read. The attempt writer
is the one shared value in its row for the same reason.
"""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal

from benchmarks.scaling.registry import ScalingWorkload, register
from hyperdjango.buildonce import BuildOnceCache, BuildOnceShelf
from hyperdjango.ledger import LedgerEntry
from hyperdjango.query_cache import NO_DATABASE
from hyperdjango.sketch import LATENCY_US, ExpHistogram
from services.marketplace.analytics import (
    AttemptFact,
    AttemptFields,
    attempt_fact,
    attempt_report,
    timing_writer,
)
from services.marketplace.client_app_attribution import AppTable, resolve_client_app
from services.marketplace.models import RequestSnapshot

_COVERS = ("hyperdjango/sketch.py",)
_APP_COVERS = (
    "services/marketplace/client_app_attribution.py",
    "hyperdjango/buildonce.py",
)


def _latencies(index: int, n: int) -> tuple[int, ...]:
    """``n`` latencies in µs from 50 µs to ~2 s, different per thread."""
    return tuple(50 + ((index * 7919 + i * 104729) % 2_000_000) for i in range(n))


def make_sketch_add(index: int) -> Callable[[int], None]:
    histogram = ExpHistogram(LATENCY_US)
    values = _latencies(index, 64)
    position = [0]

    def work(_i: int) -> None:
        p = position[0]
        histogram.add(values[p])
        position[0] = (p + 1) & 63

    return work


def make_sketch_merge(index: int) -> Callable[[int], None]:
    minute = ExpHistogram(LATENCY_US)
    for v in _latencies(index, 1000):
        minute.add(v)
    hour = minute.copy()

    def work(_i: int) -> None:
        hour.merge(minute)

    return work


_ORG = 7
_GENERATION = 1
_APP_TABLES: BuildOnceShelf[tuple[int, int], AppTable] = BuildOnceCache[
    tuple[int, int], AppTable
]("bench.client_apps", 1).shelf(NO_DATABASE)
_APP_TABLES.put(
    (_ORG, _GENERATION),
    AppTable(
        org_id=_ORG,
        by_slug={f"app-{n}": 100 + n for n in range(16)},
        by_origin={f"https://app{n}.example.com": 100 + n for n in range(16)},
        by_key={200 + n: 100 + n for n in range(8)},
        slugs={100 + n: f"app-{n}" for n in range(16)},
    ),
)


def make_mkt_client_app_resolve(index: int) -> Callable[[int], None]:
    """This thread's own request shapes — each string built here, so no
    thread shares a header object with another — cycled over the four
    attribution sources."""
    n = index % 8
    shapes: tuple[tuple[int | None, str, str], ...] = (
        (200 + n, f"app-{n + 8}", ""),
        (None, f"app-{n}", ""),
        (300 + n, "", f"https://app{n}.example.com/cart?item={index}"),
        (300 + n, "", ""),
    )
    key = (_ORG, _GENERATION)
    shelf = _APP_TABLES
    resolve = resolve_client_app
    position = [0]

    def work(_i: int) -> None:
        p = position[0]
        key_id, header, referer = shapes[p]
        table = shelf.get(key)
        if table is None:
            raise RuntimeError("the shared app table was not stored")
        resolve(table, key_id, header, referer)
        position[0] = (p + 1) & 3

    return work


@register
def _mkt_client_app_resolve() -> ScalingWorkload:
    return ScalingWorkload(
        name="mkt_client_app_resolve",
        area="analytics",
        make_work=make_mkt_client_app_resolve,
        description=(
            "marketplace accept attribution: the org's pinned app table from "
            "its shelf, then resolve a binding / header / Referer / nothing"
        ),
        covers=_APP_COVERS,
    )


@register
def _sketch_add() -> ScalingWorkload:
    return ScalingWorkload(
        name="sketch_add",
        area="analytics",
        make_work=make_sketch_add,
        description="ExpHistogram.add of one latency into this thread's LATENCY_US histogram",
        covers=_COVERS,
    )


@register
def _sketch_merge() -> ScalingWorkload:
    return ScalingWorkload(
        name="sketch_merge",
        area="analytics",
        make_work=make_sketch_merge,
        description="ExpHistogram.merge of a 1000-latency minute into this thread's hour",
        covers=_COVERS,
    )


# ── timing_ingest_append ─────────────────────────────────────────────────────

_TIMING_COVERS = (
    "services/marketplace/analytics.py",
    "hyperdjango/batchwriter.py",
    "hyperdjango/ledger.py",
)

_DRAIN_EVERY = 256
"""Appends between one thread's drains of the shared writer, through the
periodic flush's own verb (``flush_background``, which never waits on a
recording thread). Every thread drains: a million appends a second is far
past what one flusher persists, and one thread draining (and freeing) every
other thread's rows would measure that thread, not the append — while the
buffer's bound keeps the append off the drop-oldest path."""


async def _discard(entries: list[LedgerEntry[AttemptFact]]) -> None:
    """The flush (row build and database write), replaced: the row measures
    the request path (validate, record, append), never the flush."""


_TIMINGS = timing_writer(_discard)
"""One writer every thread appends to, as every request thread appends to
the process's one ``services.marketplace.analytics.TIMINGS``."""
_TIMINGS.pin_process_lifetime()

_LOOPS: dict[int, asyncio.AbstractEventLoop] = {}
"""One event loop per thread index, for its periodic drain."""


def _snapshot(index: int) -> RequestSnapshot:
    """This thread's request, as accept froze it."""
    at = datetime(2026, 9, 27, tzinfo=UTC)
    return RequestSnapshot(
        request_id=1_000 + index,
        org_id=7,
        key_id=200 + index,
        model_id=1,
        mode_id=1,
        tier_id=1,
        listing_id=3,
        offer_id=5,
        deployment_id=None,
        provider_id=2,
        provider_org_id=9,
        rate_card_id=11,
        contract_id=13,
        currency="USD",
        priced_at=at,
        report_due_at=at,
        client_app_id=100 + (index % 16),
    )


def make_timing_ingest_append(index: int) -> Callable[[int], None]:
    """This thread's snapshot, timing block and usage; the shared writer.
    One call is the usage report's timing work: validate the block
    (``attempt_report``), record the attempt (``attempt_fact``) and append
    it (``BatchWriter.record`` — background-only, so it never suspends); the
    flush builds its row off the request path."""
    loop = _LOOPS.get(index)
    if loop is None:
        loop = _LOOPS[index] = asyncio.new_event_loop()
    snapshot = _snapshot(index)
    fields = AttemptFields(
        attempt_no=1,
        outcome="succeeded",
        queue_us=5_000 + index,
        route_us=1_200,
        streamed=True,
        ttfb_us=80_000,
        ttft_us=120_000,
        ttft_content_us=150_000,
        e2e_us=900_000,
        client_e2e_us=910_000,
    )
    usage = {"tokens_in": Decimal(1000 + index), "tokens_out": Decimal(150)}
    uid = f"req_bench_{index}"
    writer = _TIMINGS
    report_of = attempt_report
    fact_of = attempt_fact
    count = [0]

    def work(_i: int) -> None:
        pending = writer.record(fact_of(uid, snapshot, report_of(fields), usage))
        with suppress(StopIteration):  # the append completes on its first step
            pending.send(None)
        n = count[0] + 1
        count[0] = n
        if n % _DRAIN_EVERY == 0:
            loop.run_until_complete(writer.flush_background())

    return work


@register
def _timing_ingest_append() -> ScalingWorkload:
    return ScalingWorkload(
        name="timing_ingest_append",
        area="analytics",
        make_work=make_timing_ingest_append,
        description=(
            "marketplace usage report's timing block: attempt_report, "
            "attempt_fact, append to the shared background-only BatchWriter"
        ),
        covers=_TIMING_COVERS,
    )
