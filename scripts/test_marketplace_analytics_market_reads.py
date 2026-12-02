"""The analytics' whole-market reads against a real database: what they
disclose, and that they answer at a market size the old reads refused.

The seeded marketplace (``hyper setup --drop --seed``), with rollup rows
written straight through the rollups' write authority — the reads are what
is under test, not the fold. Hour rows are written as the rollup writes
them, and each day's row is their merge (:class:`Book`), so a read of day
buckets and a read of hour buckets must agree. ``now`` is pinned ten
minutes into the next hour so every window below is exact.

Proves:
  - **spatial complement, on the real pages**: acme's DeepSeek listing has a
    busy deployment A (6 customers) and a one-customer deployment B. The
    models page's acme row equals the providers page's deployment-A row
    exactly, so "models row − providers rows" describes nothing, and B's
    latency is in no published percentile;
  - **temporal complement**: 4 000 requests folded into the hour in progress
    do not move the public answer — two answers a minute apart are equal,
    so the minute's traffic cannot be subtracted out; an hour later they
    are in it;
  - **the customer's market side**: an organization sharing a listing with
    ONE competitor reads "insufficient traffic" for the market (market −
    yours would be the competitor) while its own side stays exact; with six
    other customers it reads bands and rounded rates;
  - **one attribution authority**: the operator's view over 7 days and the
    doctor's attribution reading give the same numbers, the window's exact
    167 completed hours read as whole days plus the ragged hours;
  - **scale**: a week of hour cells for the public listings is more than
    50 000 rows — the size the old reads refused with a 400 no anonymous
    caller could narrow. The models page, a model's providers page, the
    provider's page with its ranks and the operator's view all answer, and
    the provider's and operator's totals are the hour rows' exact sums.

# hyper-test: db_isolated
# hyper-test-concurrency: exclusive

Peak RSS: 425 MB measured (the setup subprocess; this process holds one hour's
batch of rows and the day aggregates — a few thousand rows — at a time).
"""

import asyncio
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.sketch import LATENCY_US, TPS_MILLI, ExpHistogram  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.types import JSONValue  # noqa: E402
from hyperdjango.write_authority import authority_objects  # noqa: E402
from services.marketplace import rollups  # noqa: E402
from services.marketplace.analytics_customer import (  # noqa: E402
    PerformanceQuery,
    performance_page,
)
from services.marketplace.analytics_disclosure import WITHHELD, KAnonymity  # noqa: E402
from services.marketplace.analytics_internal import (  # noqa: E402
    internal_view,
    org_attribution,
)
from services.marketplace.analytics_provider import (  # noqa: E402
    ProviderQuery,
    provider_page,
)
from services.marketplace.analytics_public import (  # noqa: E402
    PUBLIC_PAGE_MAX,
    model_providers,
    models_page,
    public_offers,
)
from services.marketplace.analytics_read import (  # noqa: E402
    GroupDim,
    trailing_span,
    trailing_window,
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    Grain,
    OfferIndex,
    PerfRollup,
    Provider,
    RollupBucket,
)
from services.marketplace.rollups import Measures, bucket_start  # noqa: E402

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

REASONER = "deepseek/deepseek-r1"
K = KAnonymity(k=5, min_requests=100)
OLD_MAX_READ_ROWS = 50_000
FAKE_DEPLOYMENT = 9_000_001
HOUR = timedelta(hours=1)
WRITE_CHUNK = 500


@dataclass(frozen=True, slots=True)
class Offer:
    """A public offer's dimensions, as a rollup cell carries them."""

    model_id: int
    listing_id: int
    provider_id: int
    deployment_id: int | None
    mode_id: int
    tier_id: int

    @classmethod
    def of(cls, row: OfferIndex) -> Offer:
        return cls(
            row.model_id,
            row.listing_id,
            row.provider_id,
            row.deployment_id,
            row.mode_id,
            row.tier_id,
        )


@dataclass(frozen=True, slots=True)
class Cell:
    """Where a test row's traffic is: its grain, cell text and dimensions."""

    grain: Grain
    name: str
    offer: Offer
    deployment_id: int | None = None
    org_id: int | None = None
    client_app_id: int | None = None
    tier_id: int | None = None


def _measures(orgs: list[int], requests: int, value_us: int) -> Measures:
    e2e = ExpHistogram(LATENCY_US)
    ttft = ExpHistogram(LATENCY_US)
    tps = ExpHistogram(TPS_MILLI)
    if requests:
        e2e.add(value_us, requests)
        ttft.add(value_us // 4, requests)
        tps.add(40_000, requests)
    return Measures(
        attempts=requests,
        requests=requests,
        succeeded=requests,
        orgs=sorted(orgs),
        h_e2e=e2e,
        h_ttft=ttft,
        h_tps=tps,
    )


def _row(cell: Cell, bucket: RollupBucket, start: datetime, m: Measures) -> PerfRollup:
    market = cell.grain is Grain.MARKET
    row = PerfRollup(
        grain=cell.grain,
        bucket=bucket,
        bucket_start=start,
        cell=cell.name,
        model_id=cell.offer.model_id,
        listing_id=cell.offer.listing_id,
        provider_id=cell.offer.provider_id,
        deployment_id=cell.deployment_id if market else None,
        mode_id=cell.offer.mode_id,
        tier_id=(cell.offer.tier_id if cell.tier_id is None else cell.tier_id)
        if market
        else None,
        org_id=cell.org_id,
        client_app_id=cell.client_app_id,
        currency="USD",
    )
    m.apply_to(row)
    return row


@dataclass(slots=True)
class Book:
    """The rows written so far: hour rows go straight to the table; each
    day's row is the merge of its hours, written by :meth:`publish_days` —
    as the rollup keeps an hour equal to the merge of its minutes."""

    days: dict[tuple[Cell, datetime], Measures] = field(default_factory=dict)

    async def hours(
        self, entries: list[tuple[Cell, datetime, Measures]], db: Database
    ) -> None:
        rows = [_row(c, RollupBucket.HOUR, at, m) for c, at, m in entries]
        for i in range(0, len(rows), WRITE_CHUNK):
            await (
                authority_objects(PerfRollup, rollups)
                .using(db)
                .bulk_create(rows[i : i + WRITE_CHUNK])
            )
        for c, at, m in entries:
            key = (c, bucket_start(at, RollupBucket.DAY))
            total = self.days.get(key)
            if total is None:
                total = self.days[key] = Measures()
            total.merge(m)

    async def publish_days(self, db: Database) -> None:
        await (
            authority_objects(PerfRollup, rollups)
            .using(db)
            .filter(bucket=RollupBucket.DAY)
            .delete()
        )
        rows = [_row(c, RollupBucket.DAY, day, m) for (c, day), m in self.days.items()]
        for i in range(0, len(rows), WRITE_CHUNK):
            await (
                authority_objects(PerfRollup, rollups)
                .using(db)
                .bulk_create(rows[i : i + WRITE_CHUNK])
            )

    async def clear(self, db: Database, grain: Grain | None = None) -> None:
        qs = authority_objects(PerfRollup, rollups).using(db).filter(id__gte=0)
        if grain is not None:
            qs = qs.filter(grain=grain)
        await qs.delete()
        for key in [k for k in self.days if grain is None or k[0].grain is grain]:
            del self.days[key]


def _provider(doc: dict[str, JSONValue], model: str, slug: str) -> dict[str, JSONValue]:
    for item in doc["results"]:
        if item["model"] == model:
            for row in item["providers"]:
                if row["provider"] == slug:
                    return row
    return {}


async def _acme_reasoner(db: Database, at: datetime) -> Offer:
    reasoner = await CatalogModel.objects.using(db).filter(slug=REASONER).first()
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    offers = [
        o
        for o in await public_offers([reasoner.id], at, db)
        if o.provider_id == acme.id
    ]
    return Offer.of(offers[0])


# ── Disclosure ───────────────────────────────────────────────────────────────


async def disclosure(db: Database, book: Book, base: datetime) -> None:
    print("\n── the spatial complement, on the real pages ──")
    t1 = base + timedelta(minutes=10)
    offer = await _acme_reasoner(db, t1)
    a = Cell(Grain.MARKET, "spatial|A", offer, deployment_id=offer.deployment_id)
    b = Cell(Grain.MARKET, "spatial|B", offer, deployment_id=FAKE_DEPLOYMENT)
    entries = []
    for h in range(2, 12):
        entries.append((a, base - h * HOUR, _measures([1, 2, 3, 4, 5, 6], 50, 900_000)))
        entries.append((b, base - h * HOUR, _measures([99], 3, 9_000_000)))
    await book.hours(entries, db)
    await book.publish_days(db)
    models = await models_page("", PUBLIC_PAGE_MAX, t1, K, db)
    providers = await model_providers(REASONER, t1, K, db)
    row = _provider(models, REASONER, "acme")
    published = [
        r
        for r in providers["providers"]
        if r["provider"] == "acme" and r["performance"]["published"] is True
    ]
    check(
        "acme's models-page row is published",
        row.get("performance", {}).get("published") is True,
        f"{row}",
    )
    check(
        "... and equals deployment A's providers-page row exactly: models row "
        "− providers rows describes nothing (B's one customer is not recovered)",
        len(published) == 1 and published[0]["performance"] == row["performance"],
        f"{row.get('performance')} vs {published}",
    )
    check(
        "... B's 9 s latency is in no published percentile",
        row["performance"]["e2e_us"]["p99"] < 2_000_000,
        f"{row['performance']['e2e_us']}",
    )
    check(
        "... and A's 500 requests show as a band, never a count",
        row["performance"]["requests"] == {"at_least": 100, "below": 1000},
    )

    print("\n── the temporal complement ──")
    before = await models_page("", PUBLIC_PAGE_MAX, t1, K, db)
    await book.hours(
        [(a, base, _measures([1, 2, 3, 4, 5, 6, 7], 4_000, 5_000_000))], db
    )
    await book.publish_days(db)
    after = await models_page("", PUBLIC_PAGE_MAX, t1 + timedelta(minutes=1), K, db)
    check(
        "4 000 requests folded into the hour in progress: the answer a minute "
        "later is the same, so the two cannot be subtracted",
        before == after,
    )
    later = await models_page("", PUBLIC_PAGE_MAX, t1 + HOUR, K, db)
    check(
        "an hour later they are in it (the window moved by an hour)",
        _provider(later, REASONER, "acme")["performance"]["requests"]
        == {"at_least": 1000, "below": 10000},
        f"{_provider(later, REASONER, 'acme').get('performance')}",
    )
    await book.clear(db)

    print("\n── the customer's market side ──")
    me, rival = 7001, 7002
    own = Cell(Grain.CUSTOMER, "me", offer, org_id=me)
    await book.hours(
        [(own, base - h * HOUR, _measures([me], 40, 800_000)) for h in range(2, 6)],
        db,
    )
    q = PerformanceQuery(trailing_window("24h", t1), (GroupDim.PROVIDER,), None)
    shared = Cell(Grain.MARKET, "market", offer, deployment_id=offer.deployment_id)
    await book.hours(
        [
            (shared, base - h * HOUR, _measures([me, rival], 400, 900_000))
            for h in range(2, 6)
        ],
        db,
    )
    await book.publish_days(db)
    page = await performance_page(me, q, "", 100, KAnonymity(2, 3), db)
    item = page["results"][0]
    check(
        "one competitor on my listing: the market side is withheld even at "
        "k = 2 (market − yours would be the competitor)",
        item["market"] == WITHHELD,
        f"{item['market']}",
    )
    check(
        "... while my own side stays exact",
        item["yours"]["rates"]["requests"] == 160,
        f"{item['yours']['rates']}",
    )
    await book.clear(db, Grain.MARKET)
    await book.hours(
        [
            (
                shared,
                base - h * HOUR,
                _measures([me, *range(8000, 8006)], 400, 900_000),
            )
            for h in range(2, 6)
        ],
        db,
    )
    await book.publish_days(db)
    market = (await performance_page(me, q, "", 100, K, db))["results"][0]["market"]
    check(
        "six other customers: the market side is shown, as bands and rounded "
        "rates — market − yours is an interval, never the others' count",
        market["published"] is True
        and market["rates"]["requests"] == {"at_least": 1000, "below": 10000}
        and market["rates"]["error_rate"] == "0.000"
        and market["latency"]["e2e_us"]["count"] == {"at_least": 1000, "below": 10000},
        f"{market}",
    )
    await book.clear(db)


# ── Attribution ──────────────────────────────────────────────────────────────


async def attribution(db: Database, book: Book, base: datetime) -> None:
    print("\n── one attribution authority ──")
    t1 = base + timedelta(minutes=10)
    offer = await _acme_reasoner(db, t1)
    entries = []
    for org_id, per_hour in ((501, 0), (502, 3)):
        none = Cell(Grain.CUSTOMER, f"attr|{org_id}|none", offer, org_id=org_id)
        app = Cell(
            Grain.CUSTOMER, f"attr|{org_id}|app", offer, org_id=org_id, client_app_id=77
        )
        for h in range(1, 7 * 24 + 7):
            at = base - h * HOUR
            entries.append((none, at, _measures([org_id], 1, 800_000)))
            entries.append((app, at, _measures([org_id], per_hour, 800_000)))
    await book.hours(entries, db)
    await book.publish_days(db)
    view = await internal_view("7d", 100, t1, db)
    doctor = await org_attribution(trailing_span(timedelta(days=7), t1), db)
    check(
        "the operator's view and the doctor read one number per organization",
        [(a["org_id"], a["requests"], a["unattributed"]) for a in view["attribution"]]
        == [(a.org_id, a.requests, a.unattributed) for a in doctor],
        f"{view['attribution']} vs {doctor}",
    )
    check(
        "... the window's 167 completed hours exactly (days between, hours at "
        "the ends), worst share first",
        [(a.org_id, a.requests, a.unattributed) for a in doctor]
        == [(501, 167, 167), (502, 167 * 4, 167)],
        f"{doctor}",
    )
    await book.clear(db)


# ── Scale ────────────────────────────────────────────────────────────────────


async def scale(db: Database, book: Book, base: datetime) -> None:
    print("\n── a market the old reads refused ──")
    t1 = base + timedelta(minutes=10)
    model_ids = [m.id for m in await CatalogModel.objects.using(db).all()]
    listings = {
        o.listing_id: Offer.of(o) for o in await public_offers(model_ids, t1, db)
    }
    per_listing = -(-(OLD_MAX_READ_ROWS + 1) // (len(listings) * 167))
    cells = [
        Cell(
            Grain.MARKET,
            f"scale|{listing_id}|{c}",
            offer,
            deployment_id=offer.deployment_id,
            tier_id=10_000 + c,
        )
        for listing_id, offer in listings.items()
        for c in range(per_listing)
    ]
    orgs = [1, 2, 3, 4, 5, 6]
    for h in range(1, 169):
        await book.hours(
            [(c, base - h * HOUR, _measures(orgs, 2, 900_000)) for c in cells], db
        )
    await book.publish_days(db)
    week = trailing_window("7d", t1)
    in_week = (
        await PerfRollup.objects.using(db)
        .filter(
            grain=Grain.MARKET,
            bucket=RollupBucket.HOUR,
            bucket_start__gte=week.start,
            bucket_start__lt=week.end,
        )
        .count()
    )
    check(
        f"a week of hour cells for the public listings is {in_week} rows — past "
        f"the {OLD_MAX_READ_ROWS} the old reads refused (400)",
        in_week > OLD_MAX_READ_ROWS,
        f"{in_week}",
    )
    doc = await models_page("", PUBLIC_PAGE_MAX, t1, K, db)
    acme = _provider(doc, REASONER, "acme")
    check(
        "the models page answers, acme's DeepSeek published",
        acme.get("performance", {}).get("published") is True
        and acme.get("uptime", {}).get("published") is True
        and acme["uptime"]["uptime"] == "1.000",
        f"{acme}",
    )
    check(
        "a model's providers page answers",
        bool((await model_providers(REASONER, t1, K, db))["providers"]),
    )
    acme_provider = await Provider.objects.using(db).filter(slug="acme").first()
    page = await provider_page(
        acme_provider.id,
        ProviderQuery(week, (GroupDim.MODEL,)),
        "",
        100,
        t1,
        db,
    )
    acme_cells = sum(1 for c in cells if c.offer.provider_id == acme_provider.id)
    # The 7-day window ends with the hour in progress: 167 hours with rows.
    per_cell = 167 * 2
    total = sum(item["rates"]["requests"] for item in page["results"])
    check(
        "the provider's page answers with the hour rows' exact sums, read as "
        "days between and hours at the ends",
        total == acme_cells * per_cell,
        f"{total} vs {acme_cells * per_cell}",
    )
    check(
        "... and ranks acme among the public providers of its models",
        bool(page["ranks"]) and all(r["of"] >= 1 for r in page["ranks"]),
        f"{page['ranks']}",
    )
    view = await internal_view("7d", 100, t1, db)
    check(
        "the operator's view answers over the whole market, exact",
        view["refusals"]["attempts"] == len(cells) * per_cell,
        f"{view['refusals']} vs {len(cells) * per_cell}",
    )
    await book.clear(db)


async def run_checks() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    book = Book()
    try:
        # The next hour: the seeded offers went on sale before it, so every
        # instant read below (ten minutes into it, and later) sees them live.
        base = utc_now().replace(minute=0, second=0, microsecond=0) + HOUR
        await book.clear(db)
        await disclosure(db, book, base)
        await attribution(db, book, base)
        await scale(db, book, base)
    finally:
        await db.disconnect()


def main() -> bool:
    print("=" * 64)
    print("marketplace analytics — whole-market reads, disclosure and scale")
    print("=" * 64)
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    asyncio.run(run_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
