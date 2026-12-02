"""An organization that changes plan mid-period is billed each plan's exact share.

A plan's recurring price is an ``accrual.Instrument`` in a price list (a
``Schedule`` whose instruments are named by plan), and what an organization
held and when is its ``ACTIVE`` subscription periods, read as plain
``Holding`` values by ``orgs.plans.billable_holdings``. The recurring close
(``billing.close_recurring``) rates every plan's share of every window it
bills: the price accrued over exactly the part of the window the plan held.
Proration is therefore not a special path — a window held throughout bills the
plan price on the nose, a change inside it bills each plan its share, and a
change after the window was billed is an ``ADJUSTMENT`` line, never an edit of
the posted one (the database refuses UPDATE on the ledger anyway).

What this proves, against a real database, with every expected amount computed
independently by ``accrual.Schedule.forecast`` over the holdings (rate times
seconds, not the close's own share arithmetic):

- a window with no change bills exactly the plan price — a 31-day March, a
  30-day April and a 29-day leap February alike;
- a mid-month upgrade and a mid-month downgrade bill each plan its share, and
  the plan lines of the window sum to the forecast of the holdings;
- two changes inside one window bill the plan held twice ONE line with both
  stretches on it;
- a change exactly on a window boundary bills the old plan up to it and the
  new plan from it, with no zero-length and no zero-amount line either side;
- a window billed in advance, then changed: the posted line is untouched (an
  UPDATE is refused and changes nothing), the old plan gets an ADJUSTMENT
  credit, the new plan its PERIOD line, and a re-close writes nothing;
- a share that returns to a total it held before gets its own adjustment
  rather than colliding with the earlier one's key;
- a plan price with the ledger's full width (37 significant digits) bills,
  and states its unit price, digit for digit; a re-close writes nothing and a
  later change adjusts each plan to exactly its stored share — no step rounds
  to the default 28-digit context;
- a trial bills nothing and the paid period from its conversion;
- a leap February's prorated lines are its non-terminating shares, stored at
  the ledger's scale exactly as the forecast quantizes;
- a plan priced on a zoned tiling (a New York month with the spring-forward
  hour in it) prorates by the window's real length, not by civil days;
- with the real verbs (``create_org``, ``set_plan``) and the platform clock
  moved rather than waited on: the change re-bills the current window, and the
  next window, reached by advancing the clock past the boundary, bills exactly
  the new plan's price;
- two closes of one account at once, on real concurrent transactions: a sweep
  that read the old plan holds the account's lock while the plan change
  commits, the change's own close queues behind it (seen in ``pg_locks``, not
  timed), and the month ends up billing what the account truly held — the
  close reads its holdings under its lock, so the one that runs second rates
  what the first one's commit left;
- a new price (a version effective from a boundary) does not re-rate a window
  sold at the old one, and a March change closed after it shipped prorates
  March at March's price; a new tiling is a new version on a shared boundary,
  and a version bound inside a window, or two versions in force at once, is
  refused at declaration;
- a recurring close is announced to the engine's ``MeterHook.on_period_close``
  after it commits and only when it wrote, counted by outcome and by line
  kind, and logged at INFO only when it wrote (DEBUG when all was in place);
- a plan change whose bill fails (a receiver of ``subscription_changed`` that
  raises) stands, and the failure is counted in
  ``hyperdjango_org_subscription_receiver_failures_total``;
- overlapping holdings and a naive range are refused by name.

Peak RSS: 166 MB measured (one pool of eight connections, two racer threads,
a few dozen ledger rows).

Run: uv run hyper-test orgs_plan_proration

# hyper-test: db_isolated
"""

import asyncio
import contextlib
import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

from _lock_race import PAUSE_DEADLINE_SECONDS, run_threads, wait_for_lock_waiter

from hyperdjango.accrual import (
    CalendarMonth,
    FixedDays,
    Instrument,
    Schedule,
    Window,
    fraction_to_decimal,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.billing import (
    RECURRING_METER,
    BillingWindowError,
    PeriodClose,
    ReservedMeterError,
    _closes_total,
    _lines_total,
    close_period,
    close_recurring,
    recurring_close_lock_key,
    recurring_extent,
)
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.intervals import Holding, HoldingsSource
from hyperdjango.logging import logger
from hyperdjango.metering import MeterEngine, MeterHook, org_account
from hyperdjango.orgs.models import (
    Organization,
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Plan,
    PlanRegistry,
    _subscription_receiver_failures_total,
    billable_holdings,
    billable_holdings_source,
    invalidate_plan_cache,
    subscription_changed,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.pricing import (
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
    quantize_for_ledger,
    total,
)
from hyperdjango.telemetry.metrics import enable
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock

DB_URL = isolated_database_url()

POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)

FREE = "free"
BASIC = "basic"
PRO = "pro"

PLANS = PlanRegistry()
PLANS.register(Plan(name=FREE, seats=0, entitlements=frozenset()), default=True)
PLANS.register(Plan(name=BASIC, seats=0, entitlements=frozenset()))
PLANS.register(Plan(name=PRO, seats=0, entitlements=frozenset({"sso"})))

# 31 and 62 make a 31-day month's day shares whole numbers, so most of the
# checks below are exact to the cent by construction; the leap February and
# the zoned month are the non-terminating cases.
PRICES = Schedule(
    "USD",
    (
        Instrument(FREE, Decimal("0.00"), CalendarMonth()),
        Instrument(BASIC, Decimal("31.00"), CalendarMonth()),
        Instrument(PRO, Decimal("62.00"), CalendarMonth()),
    ),
)

NEW_YORK = "America/New_York"
ZONED_PRICES = Schedule(
    "USD",
    (
        Instrument(BASIC, Decimal("31.00"), CalendarMonth(zone=NEW_YORK)),
        Instrument(PRO, Decimal("62.00"), CalendarMonth(zone=NEW_YORK)),
    ),
)


def utc(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


MAR = Window(utc(2026, 3, 1), utc(2026, 4, 1))
APR = Window(utc(2026, 4, 1), utc(2026, 5, 1))
FEB_LEAP = Window(utc(2028, 2, 1), utc(2028, 3, 1))


# ── Helpers ───────────────────────────────────────────────────────────────


async def plan_lines(account_id: str) -> list[ChargeRecord]:
    return (
        await ChargeRecord.objects.filter(account_id=account_id, meter=RECURRING_METER)
        .order_by("dimension", "period_start", "id")
        .all()
    )


def billed(lines: list[ChargeRecord], plan: str, window: Window) -> Decimal:
    """The sum of a plan's lines for one window: PERIOD plus every ADJUSTMENT,
    exact at the ledger's 38 digits (``pricing.total``, not ``sum``)."""
    return total(
        line.amount
        for line in lines
        if line.dimension == plan
        and line.period_start == window.start
        and line.period_end == window.end
    )


def forecast(
    prices: Schedule, plan: str, holdings: tuple[Holding, ...], window: Window
) -> Fraction:
    """What ``plan`` owes for ``window``: its accrual forecast over each holding.

    The independent path: ``Schedule.forecast`` integrates the plan's rate
    (amount / window length) over each stretch, rate times seconds. A plan is
    an expense, so the forecast is negative and the bill its negation.
    """
    instrument = next(i for i in prices.instruments if i.name == plan)
    one = Schedule(prices.currency, (instrument,))
    owed = Fraction(0)
    for holding in holdings:
        if holding.label != plan:
            continue
        lo = max(holding.start, window.start)
        hi = window.end if holding.end is None else min(holding.end, window.end)
        if hi > lo:
            owed -= one.forecast(lo, hi).total
    return owed


def stored(amount: Fraction) -> Decimal:
    """An exact amount as the ledger stores it."""
    return quantize_for_ledger(fraction_to_decimal(amount))


async def new_org(service: OrgService, owner: User, slug: str) -> Organization:
    """An organization with no subscription period: the test writes its history."""
    return await service.create_org(owner, slug, slug.title())


async def open_period(
    org_id: int,
    plan: str,
    start: datetime,
    end: datetime | None,
    state: SubscriptionState = SubscriptionState.ACTIVE,
) -> None:
    # authority-write: a billing test states the organization's plan history at
    # fixed past instants; the plan verbs stamp "now" and cannot write a March.
    await SubscriptionPeriod.open(
        {"org_id": org_id},
        valid_from=start,
        valid_until=end,
        plan=plan,
        state=state,
        seats=0,
    )


async def change_at(
    org_id: int,
    plan: str,
    at: datetime,
    state: SubscriptionState = SubscriptionState.ACTIVE,
) -> None:
    # authority-write: the plan change at a fixed past instant, through the
    # ledger's own replace (close at `at`, open from it) — see open_period.
    await SubscriptionPeriod.replace(
        {"org_id": org_id},
        at=at,
        valid_until=None,
        plan=plan,
        state=state,
        seats=0,
    )


async def close_org(
    org_id: int,
    period_start: datetime,
    period_end: datetime | None = None,
    prices: Schedule = PRICES,
):
    """The recurring close for an organization, the way a service runs it, and
    the holdings the close rated (read back after it, for the checks)."""
    close = await close_recurring(
        org_account(org_id),
        billable_holdings_source(org_id),
        prices,
        period_start=period_start,
        period_end=period_end,
    )
    extent = recurring_extent(prices, period_start, period_end)
    holdings = await billable_holdings(org_id, start=extent.start, end=extent.end)
    return close, holdings


def given(*holdings: Holding) -> HoldingsSource:
    """A holdings source that answers ``holdings`` whatever it is asked."""

    async def read(start: datetime, end: datetime, db: Database) -> tuple[Holding, ...]:
        return holdings

    return read


# ── A window with no change ───────────────────────────────────────────────


async def test_unchanged_windows_bill_the_plan_price(service, owner) -> None:
    print("\n── a window with no change bills exactly the plan price ──")
    org = await new_org(service, owner, "steady")
    await open_period(org.id, BASIC, utc(2026, 2, 10), None)
    await close_org(org.id, MAR.start, APR.end)
    lines = await plan_lines(org_account(org.id))
    check(
        "March (31 days) and April (30 days) each bill the price, once",
        [(line.period_start, line.amount) for line in lines]
        == [(MAR.start, Decimal(31)), (APR.start, Decimal(31))],
        [(line.period_start, line.amount) for line in lines],
    )
    check(
        "each line is a whole window: quantity 1 at the plan price, PERIOD",
        all(
            line.quantity == 1
            and line.unit_price == Decimal(31)
            and line.kind is ChargeKind.PERIOD
            for line in lines
        ),
        [(line.quantity, line.unit_price, line.kind) for line in lines],
    )

    leap = await new_org(service, owner, "leap-steady")
    await open_period(leap.id, PRO, utc(2027, 12, 1), None)
    await close_org(leap.id, FEB_LEAP.start)
    lines = await plan_lines(org_account(leap.id))
    check(
        "a 29-day leap February bills the price exactly too",
        [(line.period_start, line.amount) for line in lines]
        == [(FEB_LEAP.start, Decimal(62))],
        [(line.period_start, line.amount) for line in lines],
    )

    free = await new_org(service, owner, "free-rider")
    await open_period(free.id, FREE, utc(2026, 1, 1), None)
    close, _ = await close_org(free.id, MAR.start)
    check(
        "a plan priced at zero writes no line",
        close.written == 0 and await plan_lines(org_account(free.id)) == [],
        close.written,
    )


# ── Changes inside a window ───────────────────────────────────────────────


async def test_mid_month_upgrade(service, owner) -> None:
    print("\n── a mid-month upgrade bills each plan its share ──")
    org = await new_org(service, owner, "upgrader")
    await open_period(org.id, BASIC, utc(2026, 2, 10), None)
    await change_at(org.id, PRO, utc(2026, 3, 16))
    close, holdings = await close_org(org.id, MAR.start)
    lines = await plan_lines(org_account(org.id))
    check(
        "the old plan bills the 15 days it held: 31 x 15/31",
        billed(lines, BASIC, MAR) == Decimal(15),
        billed(lines, BASIC, MAR),
    )
    check(
        "the new plan bills the 16 days it held: 62 x 16/31",
        billed(lines, PRO, MAR) == Decimal(32),
        billed(lines, PRO, MAR),
    )
    check(
        "each equals the accrual forecast over the holdings",
        billed(lines, BASIC, MAR) == stored(forecast(PRICES, BASIC, holdings, MAR))
        and billed(lines, PRO, MAR) == stored(forecast(PRICES, PRO, holdings, MAR)),
    )
    check(
        "two PERIOD lines, one per plan, each on the whole window",
        len(lines) == 2
        and all(
            line.kind is ChargeKind.PERIOD
            and (line.period_start, line.period_end) == (MAR.start, MAR.end)
            for line in lines
        ),
        [(line.dimension, line.kind, line.period_start) for line in lines],
    )
    check(
        "a line's quantity is the share of the window its plan held",
        {line.dimension: line.quantity for line in lines}
        == {
            BASIC: quantize_for_ledger(fraction_to_decimal(Fraction(15, 31))),
            PRO: quantize_for_ledger(fraction_to_decimal(Fraction(16, 31))),
        },
        {line.dimension: line.quantity for line in lines},
    )
    check(
        "the close reports the same bill it wrote",
        close.total() == Decimal(47) and close.written == 2,
        (close.total(), close.written),
    )
    again, _ = await close_org(org.id, MAR.start)
    check(
        "closing the window again writes nothing",
        again.written == 0 and again.skipped == 2,
        (again.written, again.skipped),
    )


async def test_mid_month_downgrade(service, owner) -> None:
    print("\n── a mid-month downgrade ──")
    org = await new_org(service, owner, "downgrader")
    await open_period(org.id, PRO, utc(2026, 1, 5), None)
    await change_at(org.id, BASIC, utc(2026, 3, 11))
    _, holdings = await close_org(org.id, MAR.start)
    lines = await plan_lines(org_account(org.id))
    check(
        "the richer plan bills its 10 days (20) and the cheaper its 21 (21)",
        (billed(lines, PRO, MAR), billed(lines, BASIC, MAR))
        == (Decimal(20), Decimal(21)),
        (billed(lines, PRO, MAR), billed(lines, BASIC, MAR)),
    )
    check(
        "the window's plan lines sum to the forecast of the holdings",
        sum((line.amount for line in lines), Decimal(0))
        == stored(forecast(PRICES, PRO, holdings, MAR))
        + stored(forecast(PRICES, BASIC, holdings, MAR)),
    )


async def test_two_changes_in_one_window(service, owner) -> None:
    print("\n── two changes inside one window ──")
    org = await new_org(service, owner, "flipflop")
    await open_period(org.id, BASIC, utc(2026, 2, 1), None)
    await change_at(org.id, PRO, utc(2026, 3, 6))
    await change_at(org.id, BASIC, utc(2026, 3, 21))
    _, holdings = await close_org(org.id, MAR.start)
    lines = await plan_lines(org_account(org.id))
    basic_lines = [line for line in lines if line.dimension == BASIC]
    check(
        "the plan held twice is one line with both stretches on it (5 + 11 days)",
        len(basic_lines) == 1 and basic_lines[0].amount == Decimal(16),
        [(line.amount, line.kind) for line in basic_lines],
    )
    check(
        "the plan held between them bills its 15 days",
        billed(lines, PRO, MAR) == Decimal(30),
        billed(lines, PRO, MAR),
    )
    check(
        "both equal the forecast",
        billed(lines, BASIC, MAR) == stored(forecast(PRICES, BASIC, holdings, MAR))
        and billed(lines, PRO, MAR) == stored(forecast(PRICES, PRO, holdings, MAR)),
    )


async def test_change_on_a_boundary(service, owner) -> None:
    print("\n── a change exactly on a window boundary ──")
    org = await new_org(service, owner, "on-the-dot")
    await open_period(org.id, BASIC, utc(2026, 2, 1), None)
    await change_at(org.id, PRO, APR.start)
    await close_org(org.id, MAR.start, APR.end)
    lines = await plan_lines(org_account(org.id))
    check(
        "March bills the old plan in full, April the new plan in full, nothing else",
        [(line.dimension, line.period_start, line.amount) for line in lines]
        == [(BASIC, MAR.start, Decimal(31)), (PRO, APR.start, Decimal(62))],
        [(line.dimension, line.period_start, line.amount) for line in lines],
    )
    check(
        "no zero-length and no zero-amount line",
        all(line.period_end > line.period_start and line.amount for line in lines),
    )


# ── A change after the window was billed ──────────────────────────────────


async def test_change_after_the_window_closed(db: Database, service, owner) -> None:
    print("\n── a change after the window was billed is an adjustment ──")
    org = await new_org(service, owner, "late-change")
    account = org_account(org.id)
    await open_period(org.id, BASIC, utc(2026, 2, 10), None)
    first, _ = await close_org(org.id, MAR.start)
    posted = first.records[0]
    check(
        "billed in advance on the open holding: the whole price",
        first.written == 1 and posted.amount == Decimal(31),
        (first.written, posted.amount),
    )

    await change_at(org.id, PRO, utc(2026, 3, 16))
    second, holdings = await close_org(org.id, MAR.start)
    lines = await plan_lines(account)
    adjustment = [line for line in lines if line.kind is ChargeKind.ADJUSTMENT]
    check(
        "the old plan gets an ADJUSTMENT credit for the 16 days it no longer held",
        len(adjustment) == 1
        and adjustment[0].dimension == BASIC
        and adjustment[0].amount == Decimal(-16)
        and adjustment[0].period_start == MAR.start,
        [(line.dimension, line.amount) for line in adjustment],
    )
    check(
        "the new plan gets its PERIOD line for the 16 days it held",
        [
            (line.kind, line.amount)
            for line in lines
            if line.dimension == PRO and line.period_start == MAR.start
        ]
        == [(ChargeKind.PERIOD, Decimal(32))],
    )
    check(
        "the window now bills each plan exactly its forecast",
        billed(lines, BASIC, MAR) == stored(forecast(PRICES, BASIC, holdings, MAR))
        and billed(lines, PRO, MAR) == stored(forecast(PRICES, PRO, holdings, MAR)),
        (billed(lines, BASIC, MAR), billed(lines, PRO, MAR)),
    )
    check("the re-close wrote those two lines", second.written == 2, second.written)

    reread = await ChargeRecord.objects.filter(id=posted.id).first()
    check(
        "the posted line is untouched",
        reread is not None
        and reread.amount == Decimal(31)
        and reread.kind is ChargeKind.PERIOD
        and reread.quantity == 1,
    )
    with contextlib.suppress(DatabaseError):
        await db.execute(
            "UPDATE hyper_charges SET amount = $1 WHERE id = $2",
            Decimal(15),
            posted.id,
        )
    after = await db.query_val(
        "SELECT amount FROM hyper_charges WHERE id = $1", posted.id
    )
    check(
        "the database refuses to rewrite it: an UPDATE changes nothing",
        after == Decimal(31),
        repr(after),
    )
    third, _ = await close_org(org.id, MAR.start)
    check("a third close writes nothing", third.written == 0, third.written)


async def test_a_share_returning_to_an_earlier_total(owner) -> None:
    print("\n── a share that returns to a total it held before ──")
    account = "proration-sequence"
    held_whole = (Holding(BASIC, utc(2026, 2, 1), None),)
    split = (
        Holding(BASIC, utc(2026, 2, 1), utc(2026, 3, 16)),
        Holding(PRO, utc(2026, 3, 16), None),
    )
    for holdings in (held_whole, split, held_whole, split):
        await close_recurring(account, given(*holdings), PRICES, period_start=MAR.start)
    lines = await plan_lines(account)
    check(
        "every correction is its own line, none dropped by a key collision",
        [(line.dimension, line.kind, line.amount) for line in lines]
        == [
            (BASIC, ChargeKind.PERIOD, Decimal(31)),
            (BASIC, ChargeKind.ADJUSTMENT, Decimal(-16)),
            (BASIC, ChargeKind.ADJUSTMENT, Decimal(16)),
            (BASIC, ChargeKind.ADJUSTMENT, Decimal(-16)),
            (PRO, ChargeKind.PERIOD, Decimal(32)),
            (PRO, ChargeKind.ADJUSTMENT, Decimal(-32)),
            (PRO, ChargeKind.ADJUSTMENT, Decimal(32)),
        ],
        [(line.dimension, line.kind, line.amount) for line in lines],
    )
    check(
        "and the window bills the split exactly",
        (billed(lines, BASIC, MAR), billed(lines, PRO, MAR))
        == (Decimal(15), Decimal(32)),
    )


# A plan price at the ledger's full width: 19 integer digits and 18 places,
# 37 significant digits — more than the 28 a thread's default context keeps.
WIDE_PRICE = Decimal("1234567890123456789.123456789012345678")
WIDE_PRICES = Schedule(
    "USD",
    (
        Instrument(BASIC, WIDE_PRICE, CalendarMonth()),
        Instrument(PRO, WIDE_PRICE, CalendarMonth()),
    ),
)


async def test_a_ledger_wide_price(owner) -> None:
    print("\n── a plan price with every digit the ledger holds ──")
    account = "proration-wide"
    whole = (Holding(BASIC, utc(2026, 2, 1), None),)
    await close_recurring(account, given(*whole), WIDE_PRICES, period_start=MAR.start)
    lines = await plan_lines(account)
    check(
        "a window held throughout bills the 37-digit price digit for digit, "
        "at that unit price",
        [(line.kind, line.quantity, line.unit_price, line.amount) for line in lines]
        == [(ChargeKind.PERIOD, Decimal(1), WIDE_PRICE, WIDE_PRICE)],
        [(line.kind, line.quantity, line.unit_price, line.amount) for line in lines],
    )
    again = await close_recurring(
        account, given(*whole), WIDE_PRICES, period_start=MAR.start
    )
    check(
        "a re-close of the unchanged window writes nothing",
        not again.records and len(await plan_lines(account)) == 1,
        [(r.kind, r.amount) for r in again.records],
    )
    split = (
        Holding(BASIC, utc(2026, 2, 1), utc(2026, 3, 16)),
        Holding(PRO, utc(2026, 3, 16), None),
    )
    await close_recurring(account, given(*split), WIDE_PRICES, period_start=MAR.start)
    lines = await plan_lines(account)
    check(
        "a change after the close adjusts each plan to exactly its stored share",
        billed(lines, BASIC, MAR) == stored(forecast(WIDE_PRICES, BASIC, split, MAR))
        and billed(lines, PRO, MAR) == stored(forecast(WIDE_PRICES, PRO, split, MAR)),
        [(line.dimension, line.kind, line.amount) for line in lines],
    )


# ── Trials, leap years, zones ─────────────────────────────────────────────


async def test_trial_then_paid(service, owner) -> None:
    print("\n── a trial bills nothing; the paid period bills from conversion ──")
    org = await new_org(service, owner, "trialist")
    await open_period(
        org.id,
        PRO,
        utc(2026, 3, 1),
        utc(2026, 3, 15),
        state=SubscriptionState.TRIALING,
    )
    await change_at(org.id, PRO, utc(2026, 3, 15))
    _, holdings = await close_org(org.id, MAR.start)
    lines = await plan_lines(org_account(org.id))
    check(
        "only the ACTIVE period is a holding",
        holdings == (Holding(PRO, utc(2026, 3, 15), None),),
        holdings,
    )
    check(
        "March bills the 17 paid days: 62 x 17/31",
        [(line.dimension, line.amount) for line in lines] == [(PRO, Decimal(34))],
        [(line.dimension, line.amount) for line in lines],
    )


async def test_leap_february(service, owner) -> None:
    print("\n── a leap February, prorated ──")
    org = await new_org(service, owner, "leap-change")
    await open_period(org.id, BASIC, utc(2028, 1, 1), None)
    await change_at(org.id, PRO, utc(2028, 2, 15))
    _, holdings = await close_org(org.id, FEB_LEAP.start)
    lines = await plan_lines(org_account(org.id))
    basic = forecast(PRICES, BASIC, holdings, FEB_LEAP)
    pro = forecast(PRICES, PRO, holdings, FEB_LEAP)
    check(
        "the shares are 14/29 and 15/29 of the month, exactly",
        basic == Fraction(31 * 14, 29) and pro == Fraction(62 * 15, 29),
        (basic, pro),
    )
    check(
        "each line is its non-terminating share at the ledger's scale",
        billed(lines, BASIC, FEB_LEAP) == stored(basic)
        and billed(lines, PRO, FEB_LEAP) == stored(pro),
        (billed(lines, BASIC, FEB_LEAP), stored(basic)),
    )
    check(
        "and within one ledger unit of the exact share",
        abs(Fraction(billed(lines, BASIC, FEB_LEAP)) - basic) <= Fraction(1, 10**18),
    )


async def test_zoned_tiling(service, owner) -> None:
    print("\n── a plan billed on a New York month ──")
    zone = ZoneInfo(NEW_YORK)
    march = Window(datetime(2026, 3, 1, tzinfo=zone), datetime(2026, 4, 1, tzinfo=zone))
    change = datetime(2026, 3, 16, tzinfo=zone)
    org = await new_org(service, owner, "new-york")
    await open_period(org.id, BASIC, utc(2026, 2, 1), None)
    await change_at(org.id, PRO, change)
    _, holdings = await close_org(org.id, change, prices=ZONED_PRICES)
    lines = await plan_lines(org_account(org.id))
    check(
        "the lines are on the New York month, 31 days less the skipped hour",
        {(line.period_start, line.period_end) for line in lines}
        == {(march.start, march.end)}
        and march.length_seconds == 31 * 86_400 - 3_600,
        {(line.period_start, line.period_end) for line in lines},
    )
    basic = forecast(ZONED_PRICES, BASIC, holdings, march)
    held = Fraction(15 * 86_400 - 3_600, 31 * 86_400 - 3_600)
    check(
        "the old plan's share is by the window's real seconds, not 15/31 of it",
        basic == 31 * held and held != Fraction(15, 31),
        basic,
    )
    check(
        "each line equals the forecast",
        billed(lines, BASIC, march) == stored(basic)
        and billed(lines, PRO, march)
        == stored(forecast(ZONED_PRICES, PRO, holdings, march)),
    )


# ── The real verbs, with the clock moved ─────────────────────────────────


async def test_live_plan_change(db: Database, owner) -> None:
    print("\n── create_org, set_plan, and the next month by moving the clock ──")
    service = OrgService(db, POLICY, registry=PLANS)
    with shifted_wall_clock() as clock:
        org = await service.create_org(owner, "live", "Live", plan=BASIC)
        account = org_account(org.id)
        # The window the binding opened in, by the instant the ledger stamped
        # (the database's clock), so a run at a month's last instant still
        # closes the window the period starts in.
        (opened,) = await billable_holdings(org.id, start=None, end=None)
        window = CalendarMonth().window_containing(opened.start)
        await close_org(org.id, window.start)
        await service.set_plan(owner, org, PRO)
        close, holdings = await close_org(org.id, window.start)
        lines = await plan_lines(account)
        check(
            "the change re-bills the current window: a credit and a new line",
            sorted((line.dimension, line.kind) for line in close.records)
            == [(BASIC, ChargeKind.ADJUSTMENT), (PRO, ChargeKind.PERIOD)],
            [(line.dimension, line.kind) for line in close.records],
        )
        check(
            "each plan bills exactly its forecast over the recorded periods",
            billed(lines, BASIC, window)
            == stored(forecast(PRICES, BASIC, holdings, window))
            and billed(lines, PRO, window)
            == stored(forecast(PRICES, PRO, holdings, window)),
            (billed(lines, BASIC, window), billed(lines, PRO, window)),
        )

        clock.advance_past(window.end)
        following = CalendarMonth().window_containing(clock.now())
        await close_org(org.id, following.start)
        lines = await plan_lines(account)
        check(
            "the next window, with no change, bills exactly the new plan's price",
            [
                (line.dimension, line.amount, line.kind)
                for line in lines
                if line.period_start == following.start
            ]
            == [(PRO, Decimal(62), ChargeKind.PERIOD)],
            [(line.dimension, line.period_start, line.amount) for line in lines],
        )


# ── Two closes at once: the holdings are read under the close's lock ──────


async def test_stale_sweep_cannot_undo_a_change(service, owner) -> None:
    print("\n── a sweep that read the old plan cannot write it over a change ──")
    org = await new_org(service, owner, "racer")
    account = org_account(org.id)
    await open_period(org.id, BASIC, utc(2026, 2, 1), None)
    await close_org(org.id, MAR.start)
    key = recurring_close_lock_key(account)
    sweep_read = threading.Event()
    change_done = threading.Event()
    read_before_change: list[tuple[Holding, ...]] = []
    change_queued: list[bool] = []
    source = billable_holdings_source(org.id)

    async def sweep_source(
        start: datetime, end: datetime, conn: Database
    ) -> tuple[Holding, ...]:
        # The sweep reads the plan as it stands before the change commits,
        # then holds on until the change's own close has queued behind it —
        # or, had the read been taken outside the lock, until that close had
        # already billed the change: the order in which the stale write won.
        held = await source(start, end, conn)
        read_before_change.append(held)
        sweep_read.set()
        change_queued.append(await wait_for_lock_waiter(conn, key, change_done))
        return held

    async def sweep() -> PeriodClose:
        return await close_recurring(
            account, sweep_source, PRICES, period_start=MAR.start
        )

    async def change() -> PeriodClose:
        try:
            sweep_read.wait(PAUSE_DEADLINE_SECONDS)
            await change_at(org.id, PRO, utc(2026, 3, 16))
            return await close_recurring(
                account,
                billable_holdings_source(org.id),
                PRICES,
                period_start=MAR.start,
            )
        finally:
            change_done.set()

    swept, changed = run_threads([sweep, change])
    check(
        "both closes completed",
        isinstance(swept, PeriodClose) and isinstance(changed, PeriodClose),
        f"{swept!r} {changed!r}",
    )
    check(
        "the sweep read the plan before the change",
        read_before_change == [(Holding(BASIC, utc(2026, 2, 1), None),)],
        read_before_change,
    )
    check(
        "the change's close queued behind the sweep's lock instead of racing it",
        change_queued == [True],
        change_queued,
    )
    lines = await plan_lines(account)
    check(
        "the month bills what the account truly held: 15 days of the old plan, "
        "16 of the new",
        (billed(lines, BASIC, MAR), billed(lines, PRO, MAR))
        == (Decimal(15), Decimal(32)),
        [(line.dimension, line.kind, line.amount) for line in lines],
    )
    again, _ = await close_org(org.id, MAR.start)
    check("a later close finds it all in place", again.written == 0, again.written)


# ── Recurring prices change over time ─────────────────────────────────────

REPRICED = Schedule(
    "USD",
    (
        Instrument(FREE, Decimal("0.00"), CalendarMonth()),
        Instrument(BASIC, Decimal("31.00"), CalendarMonth(), effective_until=APR.start),
        Instrument(BASIC, Decimal("40.00"), CalendarMonth(), effective_from=APR.start),
        Instrument(PRO, Decimal("62.00"), CalendarMonth()),
    ),
)

# From April BASIC bills per week on a phase anchored at the 1st, so the old
# monthly tiling ends and the weekly one starts on the same instant.
RETILED = Schedule(
    "USD",
    (
        Instrument(BASIC, Decimal("31.00"), CalendarMonth(), effective_until=APR.start),
        Instrument(
            BASIC,
            Decimal("7.00"),
            FixedDays(days=7, epoch=date(2026, 4, 1)),
            effective_from=APR.start,
        ),
    ),
)


async def test_a_new_price_leaves_sold_windows_alone(service, owner) -> None:
    print("\n── a new price does not re-rate a window sold at the old one ──")
    org = await new_org(service, owner, "repriced")
    account = org_account(org.id)
    await open_period(org.id, BASIC, utc(2026, 2, 10), None)
    await close_org(org.id, MAR.start)

    again, _ = await close_org(org.id, MAR.start, prices=REPRICED)
    check(
        "re-closing March under the new list writes nothing: March was sold at 31",
        again.written == 0 and again.skipped == 1,
        (again.written, again.skipped),
    )
    await close_org(org.id, APR.start, prices=REPRICED)
    lines = await plan_lines(account)
    check(
        "April, the first window of the new version, bills the new price",
        (billed(lines, BASIC, MAR), billed(lines, BASIC, APR))
        == (Decimal(31), Decimal(40)),
        [(line.period_start, line.amount) for line in lines],
    )

    late = await new_org(service, owner, "repriced-late")
    await open_period(late.id, BASIC, utc(2026, 2, 10), None)
    await change_at(late.id, PRO, utc(2026, 3, 16))
    await close_org(late.id, MAR.start, prices=REPRICED)
    lines = await plan_lines(org_account(late.id))
    check(
        "a March change closed after the new price shipped prorates March at "
        "March's price: 31 x 15/31",
        billed(lines, BASIC, MAR) == Decimal(15),
        billed(lines, BASIC, MAR),
    )


async def test_a_new_tiling_starts_on_a_boundary(service, owner) -> None:
    print("\n── a change of tiling is a new version on a shared boundary ──")
    org = await new_org(service, owner, "retiled")
    account = org_account(org.id)
    await open_period(org.id, BASIC, utc(2026, 2, 1), None)
    await close_org(org.id, MAR.start)
    close, _ = await close_org(org.id, MAR.start, utc(2026, 4, 15), prices=RETILED)
    lines = await plan_lines(account)
    check(
        "March stays one month line; April bills by the week",
        [(line.period_start, line.period_end, line.amount) for line in lines]
        == [
            (MAR.start, MAR.end, Decimal(31)),
            (utc(2026, 4, 1), utc(2026, 4, 8), Decimal(7)),
            (utc(2026, 4, 8), utc(2026, 4, 15), Decimal(7)),
        ],
        [(line.period_start, line.period_end, line.amount) for line in lines],
    )
    check("the re-close found March in place", close.skipped == 1, close.skipped)

    undated = Schedule(
        "USD",
        (
            Instrument(
                BASIC, Decimal("7.00"), FixedDays(days=7, epoch=date(2026, 3, 4))
            ),
        ),
    )
    refused = None
    try:
        await close_org(org.id, utc(2026, 3, 20), prices=undated)
    except BillingWindowError as exc:
        refused = str(exc)
    check(
        "re-tiling a billed month in place is refused by name, naming both windows",
        refused is not None and "overlaps the billed window" in refused,
        refused,
    )


def test_price_versions_are_declared_on_boundaries() -> None:
    print("\n── a price version that cannot be honoured is refused at declaration ──")
    inside = None
    try:
        Instrument(BASIC, Decimal(31), CalendarMonth(), effective_from=utc(2026, 3, 15))
    except ValueError as exc:
        inside = str(exc)
    check(
        "a price taking effect inside a window is refused, naming the window",
        inside is not None
        and "window boundary" in inside
        and MAR.start.isoformat() in inside,
        inside,
    )
    rezoned = None
    try:
        Instrument(
            BASIC,
            Decimal(31),
            CalendarMonth(zone=NEW_YORK),
            effective_from=APR.start,
        )
    except ValueError as exc:
        rezoned = str(exc)
    check(
        "a New York month starting at UTC midnight is refused: not its boundary",
        rezoned is not None and "window boundary" in rezoned,
        rezoned,
    )
    overlap = None
    try:
        Schedule(
            "USD",
            (
                Instrument(BASIC, Decimal(31), CalendarMonth()),
                Instrument(
                    BASIC, Decimal(40), CalendarMonth(), effective_from=APR.start
                ),
            ),
        )
    except ValueError as exc:
        overlap = str(exc)
    check(
        "two versions of one price in force at once are refused",
        overlap is not None and "in force at once" in overlap,
        overlap,
    )
    state = REPRICED.at(utc(2026, 4, 10))
    check(
        "a schedule reads the version in force at the instant",
        state.instrument(BASIC).posted == Decimal(-40),
        state.instrument(BASIC).posted,
    )
    posted = REPRICED.posted_total(MAR.start, utc(2026, 6, 1)).total
    check(
        "posted totals count each window at its own version's price",
        posted == -(Decimal(31) + Decimal(40) * 2 + Decimal(62) * 3),
        posted,
    )


# ── Announced, counted, logged ────────────────────────────────────────────


@dataclass
class HeardCloses(MeterHook):
    """A meter hook that keeps every period close it is told about."""

    closes: list[PeriodClose] = field(default_factory=list)

    async def on_period_close(self, close: PeriodClose) -> None:
        self.closes.append(close)


async def test_closes_are_announced_counted_and_logged(
    db: Database, service, owner
) -> None:
    print("\n── a recurring close is announced to hooks, counted and logged ──")
    enable()
    engine = MeterEngine(db)
    heard = HeardCloses()
    engine.register_hook(heard)
    messages: list[tuple[str, str]] = []

    def sink(record, message) -> None:
        if "recurring close for" in str(message):
            messages.append((record["level"].name, str(message)))

    handler = logger.add(sink, level="DEBUG", enqueue=False)
    try:
        org = await new_org(service, owner, "announced")
        account = org_account(org.id)
        await open_period(org.id, BASIC, utc(2026, 2, 1), None)
        wrote = _closes_total.value(("recurring", "wrote")) or 0
        unchanged = _closes_total.value(("recurring", "unchanged")) or 0
        refused = _closes_total.value(("recurring", "refused")) or 0
        periods = _lines_total.value(("recurring", "period")) or 0

        first = await close_recurring(
            account,
            billable_holdings_source(org.id),
            PRICES,
            period_start=MAR.start,
            engine=engine,
        )
        check(
            "the engine's hooks hear the recurring close once it commits",
            heard.closes == [first] and first.written == 1,
            heard.closes,
        )
        second = await close_recurring(
            account,
            billable_holdings_source(org.id),
            PRICES,
            period_start=MAR.start,
            engine=engine,
        )
        check(
            "a close that wrote nothing announces nothing",
            second.written == 0 and heard.closes == [first],
            len(heard.closes),
        )
        with contextlib.suppress(BillingWindowError):
            await close_recurring(
                account, given(), PRICES, period_start=datetime(2026, 3, 1)
            )
        counted = (
            (_closes_total.value(("recurring", "wrote")) or 0) - wrote,
            (_closes_total.value(("recurring", "unchanged")) or 0) - unchanged,
            (_closes_total.value(("recurring", "refused")) or 0) - refused,
        )
        check("closes are counted by outcome", counted == (1, 1, 1), counted)
        check(
            "the line written is counted by kind",
            (_lines_total.value(("recurring", "period")) or 0) - periods == 1,
        )
        logger.complete()
        check(
            "a close that wrote logs at INFO, one that found it all in place at DEBUG",
            [level for level, _ in messages] == ["INFO", "DEBUG"],
            messages,
        )
    finally:
        logger.remove(handler)


async def test_a_failing_bill_on_a_plan_change_is_surfaced(db: Database, owner) -> None:
    print("\n── a plan change whose bill fails stands, and the failure is counted ──")
    enable()
    service = OrgService(db, POLICY, registry=PLANS)
    org = await service.create_org(owner, "unbillable", "Unbillable", plan=BASIC)
    uid = "test.proration.failing-bill"

    async def refuse_the_bill(sender: int, **kwargs) -> None:
        raise BillingWindowError(f"organization {sender}: a close that refuses")

    subscription_changed.connect(refuse_the_bill, dispatch_uid=uid)
    before = _subscription_receiver_failures_total.value() or 0
    try:
        await service.set_plan(owner, org, PRO)
    finally:
        subscription_changed.disconnect(dispatch_uid=uid)
    check(
        "the receiver's failure is counted",
        (_subscription_receiver_failures_total.value() or 0) - before == 1,
    )
    held = await billable_holdings(org.id, start=None, end=None)
    check(
        "the change itself stands: it committed before the receiver ran",
        [(h.label, h.end is None) for h in held] == [(BASIC, False), (PRO, True)],
        held,
    )


# ── Refusals ──────────────────────────────────────────────────────────────


async def test_refusals() -> None:
    print("\n── refusals ──")
    overlapping = (
        Holding(BASIC, utc(2026, 3, 1), utc(2026, 3, 20)),
        Holding(PRO, utc(2026, 3, 10), None),
    )
    refused = None
    try:
        await close_recurring(
            "proration-refusal", given(*overlapping), PRICES, period_start=MAR.start
        )
    except BillingWindowError as exc:
        refused = str(exc)
    check(
        "overlapping holdings are refused, naming both",
        refused is not None and BASIC in refused and PRO in refused,
        refused,
    )
    naive = None
    try:
        await close_recurring(
            "proration-refusal", given(), PRICES, period_start=datetime(2026, 3, 1)
        )
    except BillingWindowError as exc:
        naive = str(exc)
    check("a naive range is refused", naive is not None, naive)
    inverted = None
    try:
        await close_recurring(
            "proration-refusal",
            given(),
            PRICES,
            period_start=APR.start,
            period_end=MAR.start,
        )
    except BillingWindowError as exc:
        inverted = str(exc)
    check("an inverted range is refused", inverted is not None, inverted)
    usage_card = RateCard(
        (
            RateCardEntry(
                meter=RECURRING_METER, dimension="seats", price=Price(Decimal(1))
            ),
        )
    )
    reserved = None
    try:
        await close_period(
            MeterEngine(get_db()),
            "proration-refusal",
            usage_card,
            period_start=MAR.start,
            period_end=APR.start,
        )
    except ReservedMeterError as exc:
        reserved = str(exc)
    check(
        "a usage close refuses a card priced under the reserved plan meter",
        reserved is not None and RECURRING_METER in reserved and "seats" in reserved,
        reserved,
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.execute("DROP TABLE IF EXISTS hyper_charges CASCADE")
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        await ensure_pricing_tables(db)
        await MeterEngine(db).ensure_tables()
        invalidate_plan_cache()
        owner = await User.objects.create(
            username="owner", email="owner@x.test", password_hash="x"
        )
        # No plan registry: the organizations it creates have no period, and
        # each test writes the history it bills.
        service = OrgService(db, POLICY)

        await test_unchanged_windows_bill_the_plan_price(service, owner)
        await test_mid_month_upgrade(service, owner)
        await test_mid_month_downgrade(service, owner)
        await test_two_changes_in_one_window(service, owner)
        await test_change_on_a_boundary(service, owner)
        await test_change_after_the_window_closed(db, service, owner)
        await test_a_share_returning_to_an_earlier_total(owner)
        await test_a_ledger_wide_price(owner)
        await test_trial_then_paid(service, owner)
        await test_leap_february(service, owner)
        await test_zoned_tiling(service, owner)
        await test_live_plan_change(db, owner)
        await test_stale_sweep_cannot_undo_a_change(service, owner)
        await test_a_new_price_leaves_sold_windows_alone(service, owner)
        await test_a_new_tiling_starts_on_a_boundary(service, owner)
        test_price_versions_are_declared_on_boundaries()
        await test_closes_are_announced_counted_and_logged(db, service, owner)
        await test_a_failing_bill_on_a_plan_change_is_surfaced(db, owner)
        await test_refusals()
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
