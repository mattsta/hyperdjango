"""The analytics readers' pure core: what may be asked, how rows group, how
groups page and how they read as JSON (services.marketplace.analytics_read,
services.marketplace.analytics_customer) — no database.

# hyper-test: unit

Proves:
  - ``group_by`` is a validated subset of the grain's dimensions, in a fixed
    order, each once; an unknown or foreign dimension is refused by name; a
    customer read grouped by key reads the per-key grain, day buckets, with
    ``model`` only;
  - a window is whole buckets aligned outward (the bucket holding ``to``
    included), ``from`` before ``to``, at most its bucket's span; offsets
    are required; the trailing windows are whole hours; ``limit`` is 1 to
    500; a currency is one the currency authority knows (XAU, a withdrawn
    BGN or ZZZ is refused by name);
  - grouping merges rows exactly (counts add, sketches merge) per dimension
    value, per currency (money never mixed), per bucket when asked; an
    organization's ``other`` cell is a group of its own; a stored sketch is
    merged, never copied or mutated; a read that needs no sketch or money
    merges none, and names the columns it loads; past MAX_GROUPS groups a
    read is refused by name;
  - windows read at the coarsest buckets: a disclosed trailing window ends
    at the last completed hour, completed days end where today starts, a
    7-day window reads its whole days as day buckets (30 rows per cell, not
    168), and a read is sliced into queries of at most SLICE_BUCKETS;
  - paging: the pages of a listing, walked by their cursors, are the
    listing — every group once, in order — whatever the page size (Hypothesis);
    a cursor minted for another read, tampered, or no cursor at all is a
    400 by name (never page one);
  - the JSON: a percentile carries its count; rates are exact decimal
    strings and ``None`` over no attempts; money is the exact stored decimal;
    prices are the price metrics rounded once.

Peak RSS: about 200 MB (the service's modules imported; every input a few
dozen small rows).
"""

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from hyperdjango.keyset import CURSOR_MAX_LENGTH, CursorRefused  # noqa: E402
from hyperdjango.sketch import LATENCY_US, ExpHistogram  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.analytics_customer import usage_query  # noqa: E402
from services.marketplace.analytics_read import (  # noqa: E402
    BUCKET_SIZE,
    GRAIN_DIMS,
    MAX_GROUPS,
    NEED_USAGE,
    PAGE_MAX,
    SLICE_BUCKETS,
    AnalyticsQueryRefused,
    GroupDim,
    GroupFolder,
    GroupKey,
    Need,
    Window,
    complete_days,
    covering,
    group_rows,
    ordered,
    page_groups,
    page_limit,
    parse_group_by,
    prices_json,
    quantiles_json,
    rates_json,
    ratio_text,
    slices,
    trailing_window,
    usage_json,
    usage_window,
)
from services.marketplace.models import Grain, PerfRollup, RollupBucket  # noqa: E402
from services.marketplace.rollups import Measures  # noqa: E402

NOW = datetime(2026, 9, 27, 14, 37, 12, tzinfo=UTC)


def _refused(fn, *args) -> str:
    try:
        fn(*args)
    except (AnalyticsQueryRefused, CursorRefused) as exc:
        return str(exc)
    return ""


def _row(
    *,
    model: int | None = 1,
    provider: int | None = 1,
    app: int | None = None,
    currency: str = "USD",
    start: datetime = NOW.replace(minute=0, second=0),
    requests: int = 1,
    amount: str = "0",
    collapsed: bool = False,
    e2e: tuple[int, ...] = (),
    orgs: list[int] | None = None,
) -> PerfRollup:
    h = None
    if e2e:
        h = ExpHistogram(LATENCY_US)
        for v in e2e:
            h.add(v)
    return PerfRollup(
        grain=Grain.CUSTOMER,
        bucket=RollupBucket.HOUR,
        bucket_start=start,
        cell="x",
        model_id=model,
        provider_id=provider,
        client_app_id=app,
        org_id=7,
        currency=currency,
        collapsed=collapsed,
        attempts=requests,
        requests=requests,
        succeeded=requests,
        amount_customer=Decimal(amount),
        h_e2e=h,
        orgs=[7] if orgs is None else orgs,
    )


def asking() -> None:
    print("\n── what may be asked ──")
    customer = GRAIN_DIMS[Grain.CUSTOMER]
    check(
        "group_by keeps the enum's order, each once",
        parse_group_by("app,model,app", customer) == (GroupDim.MODEL, GroupDim.APP),
    )
    check(
        "an empty group_by is the default",
        parse_group_by("", customer, (GroupDim.MODEL,)) == (GroupDim.MODEL,),
    )
    detail = _refused(parse_group_by, "deployment", customer)
    check(
        "a dimension the grain does not key is refused by name",
        "deployment" in detail and "model" in detail,
        detail,
    )
    check(
        "an unknown dimension is refused by name",
        "org" in _refused(parse_group_by, "org", customer),
    )
    q = usage_query({"group_by": "key,model"}, NOW)
    check(
        "grouping by key reads the per-key grain at day buckets",
        q.grain is Grain.CUSTOMER_KEY and q.dims == (GroupDim.MODEL, GroupDim.KEY),
    )
    check(
        "... with nothing but the model beside it",
        "keys only" in _refused(usage_query, {"group_by": "key,app"}, NOW),
    )
    check(
        "... and never at hour buckets",
        "day buckets"
        in _refused(usage_query, {"group_by": "key", "bucket": "hour"}, NOW),
    )
    check(
        "a minute bucket is not a customer's",
        "bucket" in _refused(usage_query, {"bucket": "minute"}, NOW),
    )
    check(
        "a currency is one the currency authority knows",
        "currency" in _refused(usage_query, {"currency": "usd"}, NOW)
        and usage_query({"currency": "EUR"}, NOW).currency == "EUR",
    )
    for shaped in ("XAU", "BGN", "ZZZ"):
        detail = _refused(usage_query, {"currency": shaped}, NOW)
        check(
            f"{shaped} (three capital letters, not a currency this platform "
            "prices in) is refused by name, never a filter that matches nothing",
            shaped in detail and "ISO 4217" in detail,
            detail,
        )
    check(
        "a group_by past 200 characters is refused before it is split",
        "200" in _refused(usage_query, {"group_by": "model," * 50}, NOW),
    )
    check(
        "series is read by conf.parse_bool: yes and on are yes",
        usage_query({"series": "yes"}, NOW).series is True
        and usage_query({"series": "on"}, NOW).series is True
        and usage_query({"series": "1"}, NOW).series is True
        and usage_query({}, NOW).series is False,
    )
    check(
        "a series spelling it does not know is refused by name, never no",
        "series" in _refused(usage_query, {"series": "flase"}, NOW),
    )

    print("\n── windows ──")
    w = usage_window(
        "2026-09-20T10:15:00+00:00", "2026-09-21T09:05:00+00:00", RollupBucket.HOUR, NOW
    )
    check(
        "from/to are aligned outward to whole buckets, the bucket holding to included",
        w.start == datetime(2026, 9, 20, 10, tzinfo=UTC)
        and w.end == datetime(2026, 9, 21, 10, tzinfo=UTC),
        f"{w}",
    )
    d = usage_window("", "", RollupBucket.DAY, NOW)
    check(
        "the default day window is the thirty days to now, today included",
        d.end == datetime(2026, 9, 28, tzinfo=UTC)
        and d.start == datetime(2026, 8, 28, tzinfo=UTC),
        f"{d}",
    )
    check(
        "from must come before to",
        "before"
        in _refused(
            usage_window,
            "2026-09-21T00:00:00+00:00",
            "2026-09-20T00:00:00+00:00",
            RollupBucket.DAY,
            NOW,
        ),
    )
    check(
        "an instant with no offset is refused",
        "offset"
        in _refused(usage_window, "2026-09-20T00:00:00", "", RollupBucket.DAY, NOW),
    )
    check(
        "an hour window spans at most 31 days",
        "31"
        in _refused(
            usage_window, "2026-07-01T00:00:00+00:00", "", RollupBucket.HOUR, NOW
        ),
    )
    t = trailing_window("72h", NOW)
    check(
        "a trailing window is whole hours ending with the hour holding now",
        t.end == datetime(2026, 9, 27, 15, tzinfo=UTC)
        and t.end - t.start == timedelta(hours=72)
        and t.bucket is RollupBucket.HOUR,
    )
    check(
        "a trailing window is one of 24h, 72h, 7d",
        "24h" in _refused(trailing_window, "30d", NOW),
    )
    done = trailing_window("72h", NOW, complete=True)
    check(
        "a disclosed trailing window ends at the last COMPLETED hour",
        done.end == datetime(2026, 9, 27, 14, tzinfo=UTC)
        and done.end - done.start == timedelta(hours=72),
        f"{done}",
    )
    check(
        "... so every instant of the hour reads the same window",
        trailing_window("72h", NOW.replace(minute=0, second=0), complete=True)
        == trailing_window("72h", NOW.replace(minute=59, second=59), complete=True),
    )
    days = complete_days(7, NOW)
    check(
        "seven completed days end where today starts, at day buckets",
        days.end == datetime(2026, 9, 27, tzinfo=UTC)
        and days.start == datetime(2026, 9, 20, tzinfo=UTC)
        and days.bucket is RollupBucket.DAY,
        f"{days}",
    )
    parts = covering(trailing_window("7d", NOW))
    check(
        "a 7-day hour window is read as its whole days at day buckets and its "
        "ragged ends at hours",
        [(p.bucket, p.start, p.end) for p in parts]
        == [
            (
                RollupBucket.HOUR,
                datetime(2026, 9, 20, 15, tzinfo=UTC),
                datetime(2026, 9, 21, tzinfo=UTC),
            ),
            (
                RollupBucket.DAY,
                datetime(2026, 9, 21, tzinfo=UTC),
                datetime(2026, 9, 27, tzinfo=UTC),
            ),
            (
                RollupBucket.HOUR,
                datetime(2026, 9, 27, tzinfo=UTC),
                datetime(2026, 9, 27, 15, tzinfo=UTC),
            ),
        ],
        f"{parts}",
    )
    buckets = sum(int((p.end - p.start) / BUCKET_SIZE[p.bucket]) for p in parts)
    check(
        f"... {buckets} rows per cell where the hours were 168",
        buckets == 9 + 6 + 15,
    )
    short = trailing_window("24h", NOW)
    check(
        "a window holding no whole day is itself",
        covering(short) == (short,),
    )
    cut = slices(Window(days.start, days.end, RollupBucket.HOUR))
    check(
        "a read is cut into slices of at most SLICE_BUCKETS buckets that tile it",
        all(p.end - p.start <= BUCKET_SIZE[p.bucket] * SLICE_BUCKETS for p in cut)
        and cut[0].start == days.start
        and cut[-1].end == days.end
        and all(a.end == b.start for a, b in zip(cut, cut[1:], strict=False)),
    )
    check(
        "limit is 1 to 500",
        page_limit("") == 100
        and page_limit("500") == PAGE_MAX
        and "500" in _refused(page_limit, "501")
        and "500" in _refused(page_limit, "-1"),
    )


def grouping() -> None:
    print("\n── grouping ──")
    rows = [
        _row(model=1, amount="1.25", e2e=(1000, 2000)),
        _row(
            model=1,
            amount="0.75",
            e2e=(3000,),
            start=NOW.replace(minute=0) - timedelta(hours=1),
        ),
        _row(model=1, currency="EUR", amount="9"),
        _row(model=2, amount="2"),
        _row(model=None, provider=None, collapsed=True, amount="5"),
    ]
    groups = group_rows(rows, (GroupDim.MODEL,))
    usd = groups[GroupKey(None, "USD", False, (1,))]
    check(
        "rows of one value and currency merge exactly: counts add, sketches "
        "merge, money adds",
        usd.requests == 2
        and usd.h_e2e.count == 3
        and usd.amount_customer == Decimal("2.00"),
        f"{usd.requests} {usd.h_e2e.count} {usd.amount_customer}",
    )
    check(
        "another currency is another group (money never mixed)",
        groups[GroupKey(None, "EUR", False, (1,))].amount_customer == Decimal(9),
    )
    check(
        "the organization's other cell is a group of its own",
        GroupKey(None, "USD", True, (None,)) in groups and len(groups) == 4,
        f"{list(groups)}",
    )
    stored = rows[0].h_e2e
    check(
        "a stored sketch is merged, never mutated or copied per row",
        stored is not None and stored.count == 2 and usd.h_e2e is not stored,
    )
    orgs = group_rows(
        [_row(model=1, orgs=[5, 1]), _row(model=1, orgs=[3, 1])], (GroupDim.MODEL,)
    )[GroupKey(None, "USD", False, (1,))]
    check(
        "organizations merge as a sorted distinct set",
        orgs.orgs == [1, 3, 5],
        f"{orgs.orgs}",
    )
    counts_only = group_rows(rows, (GroupDim.MODEL,), need=Need())[
        GroupKey(None, "USD", False, (1,))
    ]
    check(
        "a read that needs no sketch and no money merges neither",
        counts_only.requests == 2
        and counts_only.h_e2e.count == 0
        and counts_only.amount_customer == 0,
    )
    check(
        "a surface names the columns it loads: usage never loads a latency sketch",
        "h_e2e" not in NEED_USAGE.columns((GroupDim.MODEL,))
        and "amount_by_dim" in NEED_USAGE.columns((GroupDim.MODEL,))
        and "model_id" in NEED_USAGE.columns((GroupDim.MODEL,))
        and "h_request_cost" in NEED_USAGE.columns(()),
    )
    folder = GroupFolder((GroupDim.MODEL,), Need())
    capped = ""
    try:
        for n in range(MAX_GROUPS + 1):
            folder.add(_row(model=n))
    except AnalyticsQueryRefused as exc:
        capped = str(exc)
    check(
        f"past {MAX_GROUPS} groups a read is refused by name, never truncated",
        str(MAX_GROUPS) in capped and len(folder.groups) == MAX_GROUPS,
        capped,
    )
    series = group_rows(rows, (GroupDim.MODEL,), by_bucket=True)
    check(
        "by bucket, each hour is its own group",
        len([k for k in series if k.values == (1,) and k.currency == "USD"]) == 2,
    )
    merged = group_rows(rows, (GroupDim.MODEL,), by_currency=False)
    check(
        "a latency-only read merges currencies",
        GroupKey(None, None, False, (1,)) in merged
        and merged[GroupKey(None, None, False, (1,))].requests == 3,
    )
    listed = [k for k, _ in ordered(groups)]
    check(
        "groups list by currency, the other flag, then dimension (None first)",
        [(k.currency, k.other, k.values) for k in listed]
        == [
            ("EUR", False, (1,)),
            ("USD", False, (1,)),
            ("USD", False, (2,)),
            ("USD", True, (None,)),
        ],
        f"{listed}",
    )


@settings(max_examples=40, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(("USD", "EUR")),
            st.one_of(st.none(), st.integers(1, 40)),
            st.one_of(st.none(), st.integers(1, 6)),
        ),
        min_size=0,
        max_size=40,
        unique=True,
    ),
    st.integers(1, 7),
)
def _walk(keys: list[tuple[str, int | None, int | None]], size: int) -> None:
    groups = {
        GroupKey(None, currency, False, (model, app)): Measures(requests=1)
        for currency, model, app in keys
    }
    seen: list[GroupKey] = []
    cursor = ""
    for _ in range(len(groups) + 2):
        page = page_groups(groups, scope="unit:walk", cursor=cursor, limit=size)
        seen.extend(k for k, _ in page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert seen == [k for k, _ in ordered(groups)], (seen, keys, size)


def paging() -> None:
    print("\n── paging ──")
    try:
        _walk()
        walked = True
        detail = ""
    except AssertionError as exc:
        walked = False
        detail = str(exc)[:400]
    check(
        "walked by their cursors, the pages are the listing — every group "
        "once, in order — at any page size",
        walked,
        detail,
    )
    groups = {GroupKey(None, "USD", False, (n,)): Measures() for n in range(1, 6)}
    first = page_groups(groups, scope="unit:a", cursor="", limit=2)
    cursor = first.next_cursor or ""

    def page(scope: str, raw: str) -> None:
        page_groups(groups, scope=scope, cursor=raw, limit=2)

    detail = _refused(page, "unit:b", cursor)
    check(
        "a cursor minted for another read is refused by name, never page one",
        "cursor signature" in detail and "start the listing again" in detail,
        detail,
    )
    tampered = cursor[:-3] + "AAA"
    check(
        "a tampered cursor is refused, never page one",
        "cursor" in _refused(page, "unit:a", tampered),
    )
    for garbage in ("x", "%%%", "A" * 40):
        check(
            f"text that is no cursor ({garbage[:8]!r}) is refused",
            "cursor" in _refused(page, "unit:a", garbage),
        )
    check(
        "a cursor past its bound is refused before it is decoded",
        "too_long" in _refused(page, "unit:a", "A" * (CURSOR_MAX_LENGTH + 1)),
    )
    second = page_groups(groups, scope="unit:a", cursor=cursor, limit=2)
    check(
        "the cursor of its own read still pages on",
        [k.values for k, _ in second.items] == [(3,), (4,)],
    )


def as_json() -> None:
    print("\n── as JSON ──")
    h = ExpHistogram(LATENCY_US)
    for v in (100, 200, 300, 400):
        h.add(v)
    q = quantiles_json(h)
    check(
        "a percentile carries its count",
        q["count"] == 4 and set(q) == {"p50", "p90", "p95", "p99", "count"},
    )
    empty = quantiles_json(ExpHistogram(LATENCY_US))
    check(
        "an empty sketch's percentiles are None",
        empty["p50"] is None and empty["count"] == 0,
    )
    m = Measures(attempts=3, failed=1, timed_out=1, cancelled=0)
    rates = rates_json(m)
    check(
        "rates are exact decimal strings (errors count timeouts)",
        rates["error_rate"] == "0.666667" and rates["timeout_rate"] == "0.333333",
        f"{rates}",
    )
    check("no attempts, no rate", rates_json(Measures())["error_rate"] is None)
    check("ratio_text of nothing is None", ratio_text(0, 0) is None)
    money = Measures(
        amount_customer=Decimal("0.00123456789"),
        amount_by_dim={"tokens_out": Decimal("0.00123456789")},
        qty_by_dim={"tokens_out": Decimal(1000)},
        list_by_dim={"tokens_out": Decimal("0.00123456789")},
        out_gen=1000,
        rated_requests=1,
    )
    usage = usage_json(money)
    check(
        "money reads as the exact stored decimal",
        usage["amount"] == "0.00123456789",
        f"{usage['amount']}",
    )
    prices = prices_json(money, "USD")
    check(
        "a per-million price is rounded once for display (minor units + 4)",
        prices["effective_per_unit"] == {"tokens_out": "1.234568"},
        f"{prices['effective_per_unit']}",
    )
    check(
        "a price over nothing is None, never 0",
        prices["per_1k_characters"] is None,
    )


def main() -> bool:
    asking()
    grouping()
    paging()
    as_json()
    return finish()


if __name__ == "__main__":
    run_main(main)
