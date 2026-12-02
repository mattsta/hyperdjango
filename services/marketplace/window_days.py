"""A window's dated exceptions, as stored and as the platform reads them.

A provider's window (:class:`~services.marketplace.models.PricingWindow`) is a
weekly pattern, append-only and built once per process by id. A dated
exception — closed on a holiday, open extra on a promotion night, replaced
hours — is a :class:`~services.marketplace.models.WindowDay` row: one local
date in the window's zone, set and ended only before that date begins
(:func:`~services.marketplace.market.set_window_days`). So the weekly pattern
stays cached, and an exception is read FRESH for the date an instant falls
on: every process sees the one in force, none keeps a stale copy, and an
instant that has passed reads the exception that held when it happened
(nothing about its date can change once it began).

This module is the stored shape and its reads — no verb:

* :func:`platform_exception` / :func:`stored_minutes` convert between a row
  and the platform's :class:`~hyperdjango.windows.WindowException`;
* :func:`local_date_of` is the date an instant falls on in a zone, and
  :func:`has_begun` whether a date has begun there;
* :func:`days_on` reads the exceptions in force of some windows on some
  dates in one query; :func:`with_day` builds a window with its exception.

Usage:
    rows = await days_on({window_id: local_date}, db)
    dated = with_day(window, platform_exception(rows[window_id]))
"""

from collections.abc import Mapping
from datetime import date, datetime, time

from hyperdjango.civil import utc_instant, zone_clock
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.windows import (
    MINUTES_PER_DAY,
    DaySpan,
    ExceptionKind,
    WeeklyWindow,
    WindowException,
)
from services.marketplace.models import DayKind, WindowDay

DAY_KINDS: Mapping[DayKind, ExceptionKind] = frozendict(
    immortal(
        {
            DayKind.CLOSED: ExceptionKind.CLOSED,
            DayKind.OPEN_EXTRA: ExceptionKind.OPEN_EXTRA,
            DayKind.REPLACE: ExceptionKind.REPLACE,
        }
    )
)
"""The stored kind as the platform's."""


def _clock(minute: int) -> time:
    """Minute ``minute`` of a date as a wall time; 1440 is the midnight that
    ends the date (the platform's ``end`` 00:00)."""
    minute %= MINUTES_PER_DAY
    return time(minute // 60, minute % 60)


def platform_exception(row: WindowDay) -> WindowException:
    """A stored exception as the platform's, its spans rebuilt from the
    stored minute pairs (the platform's construction proofs run again)."""
    pairs = row.minutes
    return WindowException(
        row.local_date,
        DAY_KINDS[row.kind],
        tuple(
            DaySpan(_clock(pairs[i]), _clock(pairs[i + 1]))
            for i in range(0, len(pairs), 2)
        ),
    )


def stored_minutes(exception: WindowException) -> list[int]:
    """The platform exception's spans as stored: start and end minute of
    each, flat (end 1440 for a span running to midnight)."""
    return [
        minute
        for span in exception.spans
        for minute in (span.start_minute, span.end_minute)
    ]


def local_date_of(zone: str, at: datetime) -> date:
    """The calendar date instant ``at`` falls on in ``zone``."""
    return zone_clock(zone).wall(utc_instant(at, "at")).date()


def has_begun(zone: str, local_date: date) -> bool:
    """Whether ``local_date`` has begun in ``zone`` (its midnight has passed
    on this service's clock)."""
    return local_date <= local_date_of(zone, utc_now())


def with_day(window: WeeklyWindow, exception: WindowException) -> WeeklyWindow:
    """``window``'s weekly pattern with ``exception`` on its date — built
    with every construction proof (an extra span sharing a minute with the
    weekly pattern is refused)."""
    return WeeklyWindow(window.name, window.zone, window.spans, (exception,))


async def days_on(
    dates: Mapping[int, date], db: Database | None = None
) -> dict[int, WindowDay]:
    """The exception in force now of each window on its date (``dates``:
    window id → local date), in one query; a window with none on its date is
    left out."""
    if not dates:
        return {}
    qs = WindowDay.objects.filter(
        window_id__in=sorted(dates), local_date__in=sorted(set(dates.values()))
    ).current()
    rows = await (qs if db is None else qs.using(db)).all()
    return {
        row.window_id: row for row in rows if dates[row.window_id] == row.local_date
    }
