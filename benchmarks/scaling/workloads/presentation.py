"""Dates and durations rendered for a person: relative times, date filters.

A page that lists anything with a timestamp renders each one through a
presentation helper — ``naturaltime`` ("5 minutes ago") and ``naturalday``
from ``humanize``, the ``date``/``datetime`` template filters in ``formats``
(Django format characters) — once per rendered VALUE, so a list page asks
them dozens of times per request.

Two standard-library calls sat under them and did not scale.
``timedelta.total_seconds()`` divides by a constant it fetches from the
datetime module's state per call (17-30 % of the machine's control at 8 and 24
threads, measured alone); ``strftime`` — directly, or as ``format(dt, spec)``
— builds a time tuple, finds ``time.strftime`` through the import system and
runs libc ``strftime`` per call (~3 % of control at width). Both are replaced
on these paths: ``hyperdjango.timedeltas.delta_seconds`` for the first,
``hyperdjango.timeformat.strftime_text`` (the native ``time_ops`` formatter)
for the second.

``timedelta_delta_seconds`` is the replacement on its own and
``timedelta_total_seconds_stdlib`` the call it replaced, kept as a reference
row so the decision is re-read on every sweep. The other rows are the platform
paths: every thread renders its own values, as a request does.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.formats import format_date, format_datetime
from hyperdjango.humanize import naturalday, naturaltime
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.versioning import release_stamp_display

_HUMANIZE = ("hyperdjango/humanize.py",)
_FORMATS = ("hyperdjango/formats.py",)
_TIMEFORMAT = ("hyperdjango/timeformat.py",)
_TIMEDELTAS = ("hyperdjango/timedeltas.py",)
_VERSIONING = ("hyperdjango/versioning.py",)

#: One process's version string: an ordinary str every /version request reads,
#: like the one ``AppVersion`` resolves (not the interned literal).
_RELEASE_STAMP = own_str("20260725143940411")


def _own_delta(index: int) -> timedelta:
    """A timedelta this thread built, negative days and microseconds included."""
    return timedelta(days=-(index + 1), seconds=4_321 + index, microseconds=987_654)


def make_delta_seconds(index: int) -> Callable[[int], None]:
    delta = _own_delta(index)
    seconds = delta_seconds

    def work(_i: int) -> None:
        seconds(delta)

    return work


def make_total_seconds_stdlib(index: int) -> Callable[[int], None]:
    delta = _own_delta(index)

    def work(_i: int) -> None:
        delta.total_seconds()

    return work


def make_naturaltime(index: int) -> Callable[[int], None]:
    """Three hours ago, in a zone of this thread's own: the relative-time path."""
    zone = timezone(timedelta(hours=1 + index % 10))
    value = datetime.now(zone) - timedelta(hours=3, seconds=index)
    render = naturaltime

    def work(_i: int) -> None:
        render(value)

    return work


def make_naturalday(index: int) -> Callable[[int], None]:
    """A date ten days back: past today/yesterday/tomorrow, to the month form."""
    today = date.today()
    value = date(today.year, today.month, today.day) - timedelta(days=10 + index % 3)
    render = naturalday

    def work(_i: int) -> None:
        render(value)

    return work


def make_date_filter(index: int) -> Callable[[int], None]:
    """``{{ value|date:"D, j M Y H:i O" }}`` on an aware datetime."""
    zone = timezone(timedelta(hours=-5, minutes=-(index % 2) * 30))
    value = datetime(2026, 9, 25, 14, 30, 5, 123_456 + index, tzinfo=zone)
    spec = own_str("D, j M Y H:i O")
    render = format_date

    def work(_i: int) -> None:
        render(value, spec)

    return work


def make_rfc2822(index: int) -> Callable[[int], None]:
    """``{{ value|datetime:"r" }}`` — the RFC 2822 character, offset included."""
    zone = timezone(timedelta(hours=5, minutes=30))
    value = datetime(2026, 9, 25, 14, 30, 5, index, tzinfo=zone)
    spec = own_str("r")
    render = format_datetime

    def work(_i: int) -> None:
        render(value, spec)

    return work


def make_date_filter_utc(index: int) -> Callable[[int], None]:
    """``{{ value|date }}`` with the default DATE_FORMAT, on a UTC datetime."""
    value = datetime(2026, 9, 25, 14, 30, 5, index, tzinfo=UTC)
    render = format_date

    def work(_i: int) -> None:
        render(value)

    return work


def make_release_stamp_display(index: int) -> Callable[[int], None]:
    """The ``released_at`` text ``GET /version`` writes for the release stamp.

    The stamp is the process's one version string, so every thread renders the
    same shared object, as every ``/version`` request does.
    """
    render = release_stamp_display
    stamp = _RELEASE_STAMP

    def work(_i: int) -> None:
        render(stamp)

    return work


@register
def _timedelta_delta_seconds() -> ScalingWorkload:
    return ScalingWorkload(
        name="timedelta_delta_seconds",
        area="presentation",
        make_work=make_delta_seconds,
        description="delta_seconds(td): a timedelta's seconds from its fields",
        covers=_TIMEDELTAS,
    )


@register
def _timedelta_total_seconds_stdlib() -> ScalingWorkload:
    return ScalingWorkload(
        name="timedelta_total_seconds_stdlib",
        area="presentation",
        make_work=make_total_seconds_stdlib,
        description="timedelta.total_seconds() — the stdlib call delta_seconds replaced",
        covers=_TIMEDELTAS,
        reference=(
            "the standard-library call the request paths moved off; kept so the "
            "reason for delta_seconds is re-measured every sweep"
        ),
    )


@register
def _humanize_naturaltime() -> ScalingWorkload:
    return ScalingWorkload(
        name="humanize_naturaltime",
        area="presentation",
        make_work=make_naturaltime,
        description="humanize.naturaltime on a datetime three hours back",
        covers=_HUMANIZE,
    )


@register
def _humanize_naturalday() -> ScalingWorkload:
    return ScalingWorkload(
        name="humanize_naturalday",
        area="presentation",
        make_work=make_naturalday,
        description="humanize.naturalday on a date ten days back ('Sep 15, 2026')",
        covers=_HUMANIZE + _TIMEFORMAT,
    )


@register
def _formats_date_filter() -> ScalingWorkload:
    return ScalingWorkload(
        name="formats_date_filter",
        area="presentation",
        make_work=make_date_filter,
        description='formats.format_date(dt, "D, j M Y H:i O") on an aware datetime',
        covers=_FORMATS + _TIMEFORMAT,
    )


@register
def _formats_date_filter_default() -> ScalingWorkload:
    return ScalingWorkload(
        name="formats_date_filter_default",
        area="presentation",
        make_work=make_date_filter_utc,
        description="formats.format_date(dt) with the DATE_FORMAT setting",
        covers=_FORMATS,
    )


@register
def _formats_rfc2822() -> ScalingWorkload:
    return ScalingWorkload(
        name="formats_rfc2822",
        area="presentation",
        make_work=make_rfc2822,
        description='formats.format_datetime(dt, "r") on a +05:30 datetime',
        covers=_FORMATS,
    )


@register
def _versioning_release_stamp_display() -> ScalingWorkload:
    return ScalingWorkload(
        name="versioning_release_stamp_display",
        area="presentation",
        make_work=make_release_stamp_display,
        description="versioning.release_stamp_display: /version's released_at text",
        covers=_VERSIONING,
    )
