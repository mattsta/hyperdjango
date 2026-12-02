"""A schedule as an iCalendar (RFC 5545) — plan row A7.

Every on-call interval of a horizon is one VEVENT, its DTSTART and DTEND the
exact UTC instants :func:`services.hyperpager.oncall.materialize` laid out.
A local time a zone's transition skips or repeats never reaches the calendar,
so no reader can take a different instant from it than the resolver did
(R_time.md: RFC 5545 reads a nonexistent local DTSTART its own way).

An iCalendar DATE-TIME is whole seconds (RFC 5545 §3.3.5), so each bound is
written floored to its second — the start and the end of adjacent intervals
floor alike, so they stay adjacent; nothing finer than a second is claimed.

An event's UID names the schedule, the person, what put them on call and the
instant it starts, so a calendar that re-reads the export updates the events
it already has instead of adding copies. The export starts at the start of
the UTC day, so the first event of a fetch does not begin at a new instant
every time it is read.

Writing and reading go through the ``icalendar`` library; nothing here builds
iCalendar text by hand.
"""

from collections.abc import Iterable
from datetime import datetime

from icalendar import Calendar, Event

from services.hyperpager.models.schedules import Schedule
from services.hyperpager.oncall import Cover, CoverKind

PRODID = "-//HyperDjango//HyperPager//EN"
"""The calendar's product identifier (RFC 5545 §3.7.3)."""

CONTENT_TYPE = "text/calendar; charset=utf-8"


def to_second(instant: datetime) -> datetime:
    """``instant`` floored to its second — the finest an iCalendar DATE-TIME
    states."""
    return instant.replace(microsecond=0)


def event_uid(schedule_id: int, cover: Cover) -> str:
    """The stable UID of one on-call interval."""
    return (
        f"hyperpager-{schedule_id}-{cover.user_id}-{cover.kind.value}"
        f"{cover.position}-{int(cover.start.timestamp())}@hyperpager"
    )


def schedule_calendar(
    schedule: Schedule,
    covers: Iterable[Cover],
    names: dict[int, str],
    *,
    at: datetime,
) -> bytes:
    """``covers`` of ``schedule`` as an iCalendar document; ``names`` holds the
    people's usernames, ``at`` is the export's DTSTAMP."""
    events = [
        Event.new(
            uid=event_uid(schedule.id, cover),
            start=to_second(cover.start),
            end=to_second(cover.end),
            stamp=at,
            summary=f"{names.get(cover.user_id, f'user {cover.user_id}')} on call: "
            f"{schedule.name}",
            description=f"On call for {schedule.name} by "
            + (
                "an override"
                if cover.kind is CoverKind.OVERRIDE
                else f"the layer at position {cover.position}"
            ),
        )
        for cover in covers
    ]
    calendar = Calendar.new(
        name=schedule.name,
        prodid=PRODID,
        uid=f"hyperpager-schedule-{schedule.id}@hyperpager",
        subcomponents=events,
    )
    return calendar.to_ical()


__all__ = ["CONTENT_TYPE", "PRODID", "event_uid", "schedule_calendar", "to_second"]
