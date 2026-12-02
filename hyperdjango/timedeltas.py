"""Durations: a timedelta's length, and a duration as text, both ways.

Three things live here and nowhere else:

* :func:`delta_seconds` — a timedelta's length in seconds, without
  ``timedelta.total_seconds()``. ``total_seconds`` converts the value to a
  microsecond count and divides it by a constant it fetches from the datetime
  module's state, which it finds per call — shared objects every thread that
  asks reaches. Measured on its own it ran at 30 % of the machine's control at
  8 threads and 17 % at 24; a request path that asks it (a relative time in a
  template, a quota's retry hint, an API key's touch throttle, a log line's
  elapsed field) inherits that ceiling. This reads the three normalised fields
  — plain getters — and divides the whole microsecond count once: the exact
  int/int true division ``total_seconds`` makes, so the float is identical,
  not merely close. The scales are literals, not module globals, so the call
  reads nothing but its argument.
* :func:`parse_duration` — a duration a person wrote (``"30 days"``,
  ``"10 mins"``, ``"hour"``, ``"daily"``) as a ``timedelta``, from the ONE unit
  table (:data:`DURATION_UNITS`). An unknown unit is refused by name: a typo
  never becomes a duration nobody wrote. Log rotation and retention, REST
  throttle rates and the pager's rule language read their units here.
* :func:`naturaldelta` — seconds as short operator text, in one of three
  :class:`DeltaStyle` s, so the job CLI, the job admin API, the doctor and the
  services print the same span the same way (a week is ``7.0d`` everywhere,
  never ``168.0h`` in one place and ``7.0d`` in another). ``humanize`` serves
  it as a template filter.

A leaf: it imports nothing from the platform but ``hyperdjango.enums`` and
``hyperdjango.immortal_compat`` (themselves leaves), so the logging package and
every request-path module share the one
definition, and it imports before the native extension exists.
"""

import re
from datetime import timedelta

from hyperdjango.enums import StrEnum
from hyperdjango.immortal_compat import immortal

__all__ = [
    "DURATION_UNITS",
    "NAMED_DURATIONS",
    "DeltaStyle",
    "delta_seconds",
    "naturaldelta",
    "parse_duration",
]


def delta_seconds(delta: timedelta) -> float:
    """``delta.total_seconds()``, the same float, without the method."""
    return (
        delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
    ) / 1_000_000


# ── Parsing ───────────────────────────────────────────────────────────────

#: Every unit word a written duration may use, in seconds. A month is 30 days
#: and a year 365: a retention or a rate period, not a calendar step (calendar
#: months are ``hyperdjango.civil.add_months``'s).
DURATION_UNITS: frozendict[str, int] = frozendict(
    {
        "s": 1,
        "sec": 1,
        "secs": 1,
        "second": 1,
        "seconds": 1,
        "m": 60,
        "min": 60,
        "mins": 60,
        "minute": 60,
        "minutes": 60,
        "h": 3_600,
        "hr": 3_600,
        "hrs": 3_600,
        "hour": 3_600,
        "hours": 3_600,
        "d": 86_400,
        "day": 86_400,
        "days": 86_400,
        "w": 604_800,
        "week": 604_800,
        "weeks": 604_800,
        "month": 2_592_000,
        "months": 2_592_000,
        "y": 31_536_000,
        "year": 31_536_000,
        "years": 31_536_000,
    }
)

#: The adverbs a duration may be named by: one of its unit.
NAMED_DURATIONS: frozendict[str, int] = frozendict(
    {
        "hourly": 3_600,
        "daily": 86_400,
        "weekly": 604_800,
        "monthly": 2_592_000,
    }
)

#: The longest count a written duration may carry: twelve digits is longer
#: than any timedelta in seconds (999_999_999 days), so the count is bounded
#: before it is converted.
DURATION_COUNT_DIGITS_MAX = 12

# Anchored with \Z, never $: a trailing newline is not part of a duration.
_DURATION_RE = immortal(
    re.compile(rf"(\d{{1,{DURATION_COUNT_DIGITS_MAX}}})?\s*([a-z]+)\Z")
)


def parse_duration(text: str) -> timedelta:
    """The duration ``text`` names: ``"<count> <unit>"`` (``"30 days"``,
    ``"10mins"``), a bare unit (``"hour"`` is one hour) or a named one
    (``"daily"``). Case and surrounding space are ignored.

    Raises:
        TypeError: ``text`` is not a str.
        ValueError: ``text`` is no duration — an unknown unit is named, with
            the units there are.
    """
    if not isinstance(text, str):
        raise TypeError(f"a duration is written as a str, got {type(text).__name__}")
    spoken = text.strip().lower()
    named = NAMED_DURATIONS.get(spoken)
    if named is not None:
        return timedelta(seconds=named)
    match = _DURATION_RE.match(spoken)
    if match is None:
        raise ValueError(
            f"{text!r} is not a duration: write a count and a unit "
            f"('30 days', '10 mins', 'hour') or one of {sorted(NAMED_DURATIONS)}"
        )
    count_text, unit = match.groups()
    seconds = DURATION_UNITS.get(unit)
    if seconds is None:
        raise ValueError(
            f"{text!r}: unknown duration unit {unit!r}; the units are "
            f"{sorted(DURATION_UNITS)}"
        )
    count = 1 if count_text is None else int(count_text)
    try:
        return timedelta(seconds=count * seconds)
    except OverflowError:
        raise ValueError(f"{text!r} is longer than any duration") from None


# ── Formatting ────────────────────────────────────────────────────────────


class DeltaStyle(StrEnum):
    """How :func:`naturaldelta` writes a span."""

    #: A measured span, coarsest unit that still reads honestly: ``3.2s``,
    #: ``45s``, ``12.5m``, ``3.0h``, ``7.0d`` (the job CLI and admin API).
    COMPACT = "compact"
    #: A configured window, in the largest whole unit it is: ``1 day``,
    #: ``6 hours``, ``10 minutes``, ``90 seconds`` (doctor and check text).
    EXACT = "exact"
    #: A sub-second measurement: ``850ns``, ``12.4μs``, ``3.1ms``, ``1.25s``
    #: (profiles, render timings).
    PRECISE = "precise"


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def naturaldelta(seconds: float, *, style: DeltaStyle = DeltaStyle.COMPACT) -> str:
    """``seconds`` (a span; its sign is dropped) as short operator text."""
    span = abs(float(seconds))
    if style is DeltaStyle.COMPACT:
        if span < 10:
            return f"{span:.1f}s"
        if span < 120:
            return f"{span:.0f}s"
        if span < 7_200:
            return f"{span / 60:.1f}m"
        if span < 172_800:
            return f"{span / 3_600:.1f}h"
        return f"{span / 86_400:.1f}d"
    if style is DeltaStyle.EXACT:
        if span.is_integer():
            whole = int(span)
            for size, unit in ((86_400, "day"), (3_600, "hour"), (60, "minute")):
                if whole >= size and whole % size == 0:
                    return _plural(whole // size, unit)
            return _plural(whole, "second")
        return f"{span:g} seconds"
    nanoseconds = round(span * 1_000_000_000)
    if nanoseconds < 1_000:
        return f"{nanoseconds}ns"
    if nanoseconds < 1_000_000:
        return f"{nanoseconds / 1_000:.1f}μs"
    if nanoseconds < 1_000_000_000:
        return f"{nanoseconds / 1_000_000:.1f}ms"
    return f"{nanoseconds / 1_000_000_000:.2f}s"
