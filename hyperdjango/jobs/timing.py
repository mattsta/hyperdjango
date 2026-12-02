"""A schedule's timing: a cron expression, or an interval counted from an anchor.

``jorb_schedule`` carries exactly one of the two (``jorb_schedule_one_timing``):

* **cron** -- ``cron`` evaluated in ``timezone`` by
  :mod:`hyperdjango.jobs.cron`: wall-clock calendar times. Five fields fire at
  minute grain; SECOND precision is a sixth field, croniter's seconds column
  at the END (``30 4 * * * 15`` is 04:30:15 every day), which that module
  already pins and walks -- the same one series for the next tick and for the
  missed ones, the same fall-back rule. Chosen over an ``at_second`` column
  beside a five-field expression because that would be two sources for one
  calendar, and every reader (the firing path, the backfill, the admin verbs,
  the CLI) would have to combine them identically; the six-field expression
  says the whole calendar in the one place cron is already evaluated.
* **interval** -- ``every_seconds`` and ``anchor``: real-time ticks
  ``anchor + k * every_seconds`` for every integer ``k``, any positive
  number of seconds (sub-second, 90 s, 7 h, two days). The ticks are a
  function of the ROW, so every process computes the same instants and a
  tick is fired once across all of them by the scheduler's row lock and its
  per-tick pending key. The default anchor is the Unix epoch: ``every_seconds=3600``
  ticks on the hour and ``every_seconds=86400`` at UTC midnight -- the instants the
  cron forms ``0 * * * *`` and ``0 0 * * *`` name -- and an explicit anchor
  sets the phase ("every 7 h from 02:00"). Time zones do not enter: an
  interval is real elapsed time, so the anchor is an instant and a daylight-
  saving change neither adds a tick nor removes one.

Interval arithmetic is in whole MICROSECONDS, timestamptz's own resolution:
the interval is rounded to it once (the same rounding in every process, from
the same stored double), and an interval under one microsecond is refused by
name -- it has no ticks a timestamptz can tell apart.

:class:`ScheduleTiming` is the one object every path asks: the next tick
strictly after an instant, and the ticks missed in a window (the newest
``keep`` and an EXACT count of the rest -- computed, not walked, for an
interval, so a sub-second schedule down for a day costs the same as an
hourly one).
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from hyperdjango.civil import zone_info

from .cron import (
    MissedRuns,
    missed_cron_runs,
    next_cron_run,
    previous_cron_run,
    validate_cron,
)

#: The instant an interval schedule's ticks are counted from when none is
#: declared: ``k * interval`` seconds since the Unix epoch, the fixed buckets
#: ``floor(now / interval)`` every process agrees on.
EPOCH_ANCHOR: Final = datetime(1970, 1, 1, tzinfo=UTC)

_MICROSECOND: Final = timedelta(microseconds=1)

#: What one firing of a schedule came to, as ``jorb_schedule_log.result``
#: records it: it ``fired`` (enqueued its job), ``failed`` (the enqueue
#: raised) or was ``skipped`` (a safety check said no, with a skip_reason).
#: A plain alias, not a ``type`` statement: the command parser reads the
#: ``Literal``'s choices off it, so ``schedules history --result`` refuses a
#: word no row can carry instead of silently listing nothing.
ScheduleResult = Literal["fired", "failed", "skipped"]


def interval_micros(seconds: float) -> int:
    """``seconds`` in whole microseconds, or ValueError naming why it is no
    interval: not a finite positive number (a bool is not one), or under a
    microsecond."""
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds <= 0
    ):
        raise ValueError(
            f"an interval is a positive number of seconds, got {seconds!r}"
        )
    micros = round(seconds * 1_000_000)
    if micros < 1:
        raise ValueError(
            f"an interval of {seconds!r}s is under a microsecond, finer than a "
            "timestamptz tick"
        )
    return micros


def check_anchor(anchor: datetime) -> datetime:
    """``anchor`` as a UTC instant; a naive datetime is refused (it names no
    instant, and every process must count from the same one)."""
    if anchor.tzinfo is None or anchor.utcoffset() is None:
        raise ValueError(
            f"an interval schedule's anchor is an aware datetime, got {anchor!r}"
        )
    return anchor.astimezone(UTC)


def seconds_text(seconds: float) -> str:
    """``seconds`` as an operator reads it: ``90``, ``0.5``, never ``9e+01``."""
    return str(int(seconds)) if float(seconds).is_integer() else repr(float(seconds))


@dataclass(frozen=True, slots=True)
class ScheduleTiming:
    """One schedule's timing, as its row stores it: ``cron`` and
    ``timezone``, or ``every_seconds`` and ``anchor`` (exactly one form --
    :meth:`of` refuses a row with both or neither, by name)."""

    cron: str | None
    timezone: str
    every_seconds: float | None
    anchor: datetime | None

    @classmethod
    def from_cron(cls, expr: str, timezone: str = "UTC") -> ScheduleTiming:
        """A cron timing, validated: a malformed expression or an unknown
        zone is a ValueError here, where it was entered."""
        validate_cron(expr)
        zone_info(timezone)
        return cls(expr, timezone, None, None)

    @classmethod
    def from_every(
        cls, seconds: float, anchor: datetime | None = None
    ) -> ScheduleTiming:
        """An interval timing, validated, counted from ``anchor`` (default
        :data:`EPOCH_ANCHOR`)."""
        interval_micros(seconds)
        start = EPOCH_ANCHOR if anchor is None else check_anchor(anchor)
        return cls(None, "UTC", float(seconds), start)

    @classmethod
    def of(
        cls,
        cron: str | None,
        timezone: str,
        every_seconds: float | None,
        anchor: datetime | None,
    ) -> ScheduleTiming:
        """The timing a row's four columns name, validated."""
        if every_seconds is None:
            if cron is None:
                raise ValueError("a schedule has a cron expression or an interval")
            return cls.from_cron(cron, timezone)
        if cron is not None:
            raise ValueError(
                "a schedule has a cron expression OR an interval, not both"
            )
        if anchor is None:
            raise ValueError("an interval schedule's ticks are counted from an anchor")
        if timezone != "UTC":
            raise ValueError(
                f"an interval schedule's ticks are instants (anchor + k * interval); "
                f"a timezone ({timezone!r}) says nothing about them -- leave it UTC "
                "and give the anchor the phase you mean"
            )
        return cls.from_every(every_seconds, anchor)

    @property
    def is_interval(self) -> bool:
        return self.every_seconds is not None

    def label(self) -> str:
        """What an operator reads: ``every 90s`` (``from <anchor>`` when it is
        not the epoch), or the cron expression (with its zone when not UTC)."""
        if self.every_seconds is not None:
            text = f"every {seconds_text(self.every_seconds)}s"
            if self.anchor is not None and self.anchor != EPOCH_ANCHOR:
                text += f" from {self.anchor.isoformat()}"
            return text
        text = str(self.cron)
        return text if self.timezone == "UTC" else f"{text} ({self.timezone})"

    def _interval(self) -> tuple[int, datetime]:
        if self.every_seconds is None or self.anchor is None:
            raise ValueError("not an interval timing")
        return interval_micros(self.every_seconds), self.anchor

    def next_after(self, after: datetime) -> datetime:
        """The first tick strictly after ``after`` (aware). Pass the DATABASE's
        clock on the firing path (``ScheduleManager.calculate_next_run_at`` says
        why)."""
        if self.cron is not None:
            return next_cron_run(self.cron, self.timezone, after=after)
        step, anchor = self._interval()
        k = (after - anchor) // _MICROSECOND // step + 1
        return anchor + timedelta(microseconds=k * step)

    def previous_before(self, before: datetime) -> datetime:
        """The last tick strictly before ``before`` (aware): where the data
        interval that the tick ``before`` closes starts. The same series
        :meth:`next_after` walks, backwards -- for any tick ``t``,
        ``next_after(previous_before(t)) == t``."""
        if self.cron is not None:
            return previous_cron_run(self.cron, self.timezone, before)
        step, anchor = self._interval()
        k = -((anchor - before) // _MICROSECOND // step) - 1
        return anchor + timedelta(microseconds=k * step)

    def next_at_or_after(self, instant: datetime) -> datetime:
        """The first tick at ``instant`` or after it (aware). The step back
        is taken on the instant (UTC): in a zone's wall clock it could land in
        a gap or the wrong pass of a repeated hour."""
        return self.next_after(instant.astimezone(UTC) - _MICROSECOND)

    def ticks(self, *, start: datetime, end: datetime) -> Iterator[datetime]:
        """Every tick in ``[start, end]``, ascending: the logical instants a
        backfill over that range creates runs for. Lazy, so a backfill walks
        the range one tick at a time."""
        tick = self.next_at_or_after(start)
        while tick <= end:
            yield tick
            tick = self.next_after(tick)

    def count_ticks(self, *, start: datetime, end: datetime) -> int:
        """How many ticks ``[start, end]`` holds (:meth:`missed`'s exact count,
        arithmetic for an interval)."""
        return self.missed(
            after=start.astimezone(UTC) - _MICROSECOND, until=end, keep=0
        ).dropped

    def missed(self, *, after: datetime, until: datetime, keep: int) -> MissedRuns:
        """The ticks in ``(after, until]``, newest ``keep``, and an exact count
        and window of the older ones (``cron.missed_cron_runs``'s contract).
        For an interval, arithmetic: the cost of ``keep``, not of the outage."""
        if self.cron is not None:
            return missed_cron_runs(
                self.cron, self.timezone, after=after, until=until, keep=keep
            )
        step, anchor = self._interval()
        first = (after - anchor) // _MICROSECOND // step + 1
        last = (until - anchor) // _MICROSECOND // step
        count = max(0, last - first + 1)
        kept_count = min(max(keep, 0), count)

        def tick(k: int) -> datetime:
            return anchor + timedelta(microseconds=k * step)

        kept = tuple(tick(k) for k in range(last - kept_count + 1, last + 1))
        dropped = count - kept_count
        window = None if dropped == 0 else (tick(first), tick(first + dropped - 1))
        return MissedRuns(kept=kept, dropped=dropped, dropped_window=window)


__all__ = [
    "EPOCH_ANCHOR",
    "ScheduleResult",
    "ScheduleTiming",
    "check_anchor",
    "interval_micros",
    "seconds_text",
]
