"""Pricing — windowed accrual and weekly windows, the per-request time paths.

A quote that prices by time of week asks :class:`~hyperdjango.windows.WindowedChoice`
which window an instant falls in (``pick``) once per offer, and a router or
forecaster asks when that answer next changes (``next_change``). A recurring
price reads the billing window containing an instant
(``Tiling.window_containing``) and what has accrued in it
(``Instrument.accrued_in`` → ``fraction_to_decimal``).

``windows_contains``          09:00-17:00 weekdays, New York: one instant
``windows_pick``              peak / off-peak partition of the week: one instant
``windows_next_change``       from Friday 17:01 ET: the weekend's next flip (Mon 09:00)
``accrual_window_containing`` the New York calendar month containing an instant
``accrual_accrued``           a month's accrual at an instant, as a Decimal
``accrual_fraction``          the ``Fraction(int, int)`` step inside that accrual, alone
``windows_pick_shared``       ``windows_pick`` on ONE choice every thread reads,
                              held by a :class:`~hyperdjango.buildonce.BuildOnceCache`
``pricing_rate``              rate two token dimensions against a per-million card
``pricing_summarize_cost``    present two rated charges: total, display, lines
``pricing_cost``              ``PriceList.cost`` of two token quantities
``pricing_cost_shared``       ``pricing_cost`` on ONE price list every thread reads,
                              held by a :class:`~hyperdjango.buildonce.BuildOnceCache`
``pricing_rate_units``        rate a metric-bound card: audio per hour billed per
                              started second, reasoning tokens per M
``units_normalise``           normalise a raw usage report: a derived part and ms

Every thread builds its own windows, choices and instruments, and its own
instant. That is the marketplace's shape today — it builds the windows of an
offer per request — and a window is tenant-authored configuration, so pinning
a shared one is its owner's decision, not the platform's. What IS shared is
what the platform shares: the resolved zone objects and the zone's offset
transition table, which is the part these rows exist to watch.

The two ``_shared`` rows are the other shape: the marketplace quote keeps
every offer's built cards — its ``WindowedChoice`` and its ``PriceList`` s —
in a :class:`~hyperdjango.buildonce.BuildOnceCache` and hands that one object
to every request thread. What such a row adds over its per-thread sibling is
exactly the cost of reading a value the process shares.
"""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction

from benchmarks.scaling.registry import ScalingWorkload, register
from hyperdjango.accrual import CalendarMonth, Instrument, fraction_to_decimal
from hyperdjango.buildonce import BuildOnceCache, BuildOnceShelf
from hyperdjango.civil import Weekday
from hyperdjango.metrics_catalog import normalise_usage
from hyperdjango.pricing import (
    Price,
    PriceList,
    RateCard,
    RateCardEntry,
    quantity,
    rate,
    summarize_cost,
)
from hyperdjango.query_cache import NO_DATABASE
from hyperdjango.units import Granularity
from hyperdjango.windows import WeeklySpan, WeeklyWindow, WindowChoice, WindowedChoice

_COVERS = (
    "hyperdjango/windows.py",
    "hyperdjango/accrual.py",
    "hyperdjango/civil.py",
)
_PRICING_COVERS = (
    "hyperdjango/pricing.py",
    "hyperdjango/currency.py",
    "hyperdjango/buildonce.py",
)
_NEW_YORK = "America/New_York"
_WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)


def _own_instant(index: int, base: datetime) -> datetime:
    """An instant this thread built: ``base`` plus a per-thread microsecond."""
    return base + timedelta(microseconds=index + 1)


def _peak() -> WeeklyWindow:
    return WeeklyWindow(
        "peak", _NEW_YORK, WeeklySpan.every(_WEEKDAYS, time(9), time(17))
    )


def _off_peak() -> WeeklyWindow:
    return WeeklyWindow(
        "off-peak",
        _NEW_YORK,
        WeeklySpan.every(_WEEKDAYS[:4], time(17), time(9))
        + (WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),),
    )


def make_windows_contains(index: int) -> Callable[[int], None]:
    window = _peak()
    at = _own_instant(index, datetime(2026, 3, 9, 20, 59, tzinfo=UTC))

    def work(_i: int) -> None:
        window.contains(at)

    return work


def make_windows_pick(index: int) -> Callable[[int], None]:
    choice = WindowedChoice(
        (WindowChoice(_peak(), "card-peak"), WindowChoice(_off_peak(), "card-off"))
    )
    at = _own_instant(index, datetime(2026, 3, 9, 21, 1, tzinfo=UTC))

    def work(_i: int) -> None:
        choice.pick(at)

    return work


def make_windows_next_change(index: int) -> Callable[[int], None]:
    window = _peak()
    # Friday 2026-03-06 17:01 EST: the next flip is Monday 09:00 EDT, across
    # the spring-forward transition of Sunday 2026-03-08.
    at = _own_instant(index, datetime(2026, 3, 6, 22, 1, tzinfo=UTC))

    def work(_i: int) -> None:
        window.next_change(at)

    return work


def make_accrual_window_containing(index: int) -> Callable[[int], None]:
    tiling = CalendarMonth(zone=_NEW_YORK)
    at = _own_instant(index, datetime(2026, 3, 14, 12, tzinfo=UTC))

    def work(_i: int) -> None:
        tiling.window_containing(at)

    return work


def make_accrual_accrued(index: int) -> Callable[[int], None]:
    rent = Instrument("rent", Decimal("2000.00"), CalendarMonth(zone=_NEW_YORK))
    at = _own_instant(index, datetime(2026, 3, 14, 12, tzinfo=UTC))
    window = rent.tiling.window_containing(at)
    to_decimal = fraction_to_decimal

    def work(_i: int) -> None:
        to_decimal(rent.accrued_in(window, at))

    return work


_METER = "llm"
_IN = "tokens_in"
_OUT = "tokens_out"


def _card() -> RateCard:
    """The marketplace's card shape: two token dimensions priced per million."""
    return RateCard(
        entries=(
            RateCardEntry(_METER, _IN, Price.per_million(Decimal("0.30"), "tokens")),
            RateCardEntry(_METER, _OUT, Price.per_million(Decimal("1.50"), "tokens")),
        ),
        currency="USD",
    )


def _usage(index: int) -> list[tuple[str, str, Decimal]]:
    """This thread's own two quantities, as a quote passes them."""
    return [
        (_METER, _IN, quantity(1_000 + index)),
        (_METER, _OUT, quantity(500 + index)),
    ]


def _choice() -> WindowedChoice[str]:
    return WindowedChoice(
        (WindowChoice(_peak(), "card-peak"), WindowChoice(_off_peak(), "card-off"))
    )


# One built value of each kind, stored the way the marketplace stores its
# offers' built cards: in a BuildOnceCache, one object for every thread. Built
# from no database, so kept on the shelf of the source that names none.
_SHARED_PRICES: BuildOnceShelf[int, PriceList] = BuildOnceCache(
    "bench.prices", 1
).shelf(NO_DATABASE)
_SHARED_PRICES.put(1, PriceList(_card()))
_SHARED_CHOICES: BuildOnceShelf[int, WindowedChoice[str]] = BuildOnceCache(
    "bench.choices", 1
).shelf(NO_DATABASE)
_SHARED_CHOICES.put(1, _choice())


def make_windows_pick_shared(index: int) -> Callable[[int], None]:
    choice = _SHARED_CHOICES.get(1)
    if choice is None:
        raise RuntimeError("the shared choice was not stored")
    at = _own_instant(index, datetime(2026, 3, 9, 21, 1, tzinfo=UTC))

    def work(_i: int) -> None:
        choice.pick(at)

    return work


def make_pricing_rate(index: int) -> Callable[[int], None]:
    card = _card()
    usage = _usage(index)
    rate_ = rate

    def work(_i: int) -> None:
        rate_(usage, card, currency="USD")

    return work


def make_pricing_summarize_cost(index: int) -> Callable[[int], None]:
    charges = rate(_usage(index), _card(), currency="USD")
    summarize = summarize_cost

    def work(_i: int) -> None:
        summarize(charges, currency="USD")

    return work


def make_pricing_cost(index: int) -> Callable[[int], None]:
    prices = PriceList(_card())
    usage = _usage(index)

    def work(_i: int) -> None:
        prices.cost(usage)

    return work


def make_pricing_cost_shared(index: int) -> Callable[[int], None]:
    prices = _SHARED_PRICES.get(1)
    if prices is None:
        raise RuntimeError("the shared price list was not stored")
    usage = _usage(index)

    def work(_i: int) -> None:
        prices.cost(usage)

    return work


@register
def _windows_contains() -> ScalingWorkload:
    return ScalingWorkload(
        name="windows_contains",
        area="pricing",
        make_work=make_windows_contains,
        description="WeeklyWindow.contains: 09:00-17:00 weekdays New York, one instant",
        covers=_COVERS,
    )


@register
def _windows_pick() -> ScalingWorkload:
    return ScalingWorkload(
        name="windows_pick",
        area="pricing",
        make_work=make_windows_pick,
        description="WindowedChoice.pick over a peak / off-peak week, one instant",
        covers=_COVERS,
    )


@register
def _windows_next_change() -> ScalingWorkload:
    return ScalingWorkload(
        name="windows_next_change",
        area="pricing",
        make_work=make_windows_next_change,
        description="WeeklyWindow.next_change from Fri 17:01 ET across a DST weekend",
        covers=_COVERS,
    )


@register
def _accrual_window_containing() -> ScalingWorkload:
    return ScalingWorkload(
        name="accrual_window_containing",
        area="pricing",
        make_work=make_accrual_window_containing,
        description="CalendarMonth(New York).window_containing, one instant",
        covers=_COVERS,
    )


@register
def _accrual_accrued() -> ScalingWorkload:
    return ScalingWorkload(
        name="accrual_accrued",
        area="pricing",
        make_work=make_accrual_accrued,
        description="Instrument.accrued_in + fraction_to_decimal on a month window",
        covers=_COVERS,
    )


@register
def _windows_pick_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="windows_pick_shared",
        area="pricing",
        make_work=make_windows_pick_shared,
        description="WindowedChoice.pick on one BuildOnceCache'd choice all threads read",
        covers=(*_COVERS, "hyperdjango/buildonce.py"),
    )


@register
def _pricing_rate() -> ScalingWorkload:
    return ScalingWorkload(
        name="pricing_rate",
        area="pricing",
        make_work=make_pricing_rate,
        description="rate: two token dimensions against a per-million card",
        covers=_PRICING_COVERS,
    )


@register
def _pricing_summarize_cost() -> ScalingWorkload:
    return ScalingWorkload(
        name="pricing_summarize_cost",
        area="pricing",
        make_work=make_pricing_summarize_cost,
        description="summarize_cost: total, display rounding and lines of two charges",
        covers=_PRICING_COVERS,
    )


@register
def _pricing_cost() -> ScalingWorkload:
    return ScalingWorkload(
        name="pricing_cost",
        area="pricing",
        make_work=make_pricing_cost,
        description="PriceList.cost of two token quantities, this thread's list",
        covers=_PRICING_COVERS,
    )


@register
def _pricing_cost_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="pricing_cost_shared",
        area="pricing",
        make_work=make_pricing_cost_shared,
        description="PriceList.cost on one BuildOnceCache'd list all threads read",
        covers=_PRICING_COVERS,
    )


_UNIT_COVERS = (
    "hyperdjango/pricing.py",
    "hyperdjango/units.py",
    "hyperdjango/metrics_catalog.py",
)


def _unit_card() -> RateCard:
    """A card in units: audio per hour billed per started second (1 s minimum)
    from canonical seconds, and reasoning tokens per million, metric-bound."""
    return RateCard(
        entries=(
            RateCardEntry.for_metric(
                _METER,
                "audio_out_duration",
                Price(
                    Decimal("0.36"),
                    unit="h",
                    granularity=Granularity(Decimal(1), "s", minimum=Decimal(1)),
                ),
            ),
            RateCardEntry.for_metric(
                _METER, "reasoning_tokens", Price(Decimal("4.00"), unit="M_tokens")
            ),
        ),
        currency="USD",
    )


def make_pricing_rate_units(index: int) -> Callable[[int], None]:
    card = _unit_card()
    usage = [
        (_METER, "audio_out_duration", Decimal(f"12.{index + 1}")),
        (_METER, "reasoning_tokens", quantity(900 + index)),
    ]
    rate_ = rate

    def work(_i: int) -> None:
        rate_(usage, card, currency="USD")

    return work


def make_units_normalise(index: int) -> Callable[[int], None]:
    report = {
        "tokens_out": 1_200 + index,
        "reasoning_tokens": 900,
        "audio_out_duration": 2_500 + index,
    }
    units = {"audio_out_duration": "ms"}
    normalise = normalise_usage

    def work(_i: int) -> None:
        normalise(report, units=units)

    return work


@register
def _pricing_rate_units() -> ScalingWorkload:
    return ScalingWorkload(
        name="pricing_rate_units",
        area="pricing",
        make_work=make_pricing_rate_units,
        description=(
            "rate: audio per hour with a per-started-second granularity plus "
            "reasoning tokens per M, metric-bound"
        ),
        covers=_UNIT_COVERS,
    )


@register
def _units_normalise() -> ScalingWorkload:
    return ScalingWorkload(
        name="units_normalise",
        area="pricing",
        make_work=make_units_normalise,
        description=(
            "normalise_usage: tokens_out + reasoning (content derived) and audio in ms"
        ),
        covers=_UNIT_COVERS,
    )


def make_accrual_fraction(index: int) -> Callable[[int], None]:
    # The one stdlib step accrued_in takes: an exact rational built from two
    # ints (amount's integer ratio times elapsed microseconds, over the
    # window's length), this thread's own ints.
    numerator = 200_000 * (1_000_000_000 + index)
    denominator = 100 * 2_678_400_000_000
    build = Fraction

    def work(_i: int) -> None:
        build(numerator, denominator)

    return work


@register
def _accrual_fraction() -> ScalingWorkload:
    return ScalingWorkload(
        name="accrual_fraction",
        area="pricing",
        make_work=make_accrual_fraction,
        description="Fraction(int, int): the exact-rational step inside accrued_in",
        covers=("hyperdjango/accrual.py",),
    )
