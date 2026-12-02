"""A datetime, date or time query parameter goes on the wire as str() writes it.

# hyper-test: db_isolated

Run: uv run hyper-test db_bind_datetime_text

What changed
------------
The driver sends every parameter as text. A datetime, date or time reached
the generic ``str()`` fallback, and for an aware datetime ``str()`` asks the
tzinfo for its offset by a name built per call — a lookup that queued every
request thread on one reference-count merge lock (a StatusTimeline "now" bound
on HyperNews /forums: 4,938 of a run's 7,358 lock waits). The driver now
writes the text itself (``time_ops.isoformatNative``, with ``str()``'s space
separator) for an exact datetime, date or time whose tzinfo it can read, and
keeps ``str()`` for anything else.

What this proves
----------------
* For every shape — naive, UTC, fixed offsets east and west and with seconds,
  a zero and a non-zero microsecond, a year before 1000, a date, a time with
  and without an offset — ``SELECT $1::text`` answers exactly ``str(value)``:
  the bytes on the wire did not change.
* A ``ZoneInfo`` datetime (not a fixed offset: still ``str()``) and a datetime
  subclass answer ``str(value)`` too.
* An aware datetime read back through ``::timestamptz`` is equal to the value
  bound, so the server parsed what it always parsed.

Peak RSS: under 120 MB — one pool of two connections, a few dozen values.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from zoneinfo import ZoneInfo

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

UTC = dt.UTC
EAST = dt.timezone(dt.timedelta(hours=5, minutes=30))
WEST = dt.timezone(dt.timedelta(hours=-7))
SECONDS = dt.timezone(dt.timedelta(hours=1, seconds=15))


class _SubDatetime(dt.datetime):
    """A subclass: its isoformat may be its own, so the driver asks str()."""


#: (name, value) — every shape the native writer takes, and two it leaves to str().
VALUES: tuple[tuple[str, dt.datetime | dt.date | dt.time], ...] = (
    ("naive, no fraction", dt.datetime(2026, 10, 10, 21, 4, 5)),
    ("naive, fraction", dt.datetime(2026, 10, 10, 21, 4, 5, 123456)),
    ("utc, no fraction", dt.datetime(2026, 10, 10, 21, 4, 5, tzinfo=UTC)),
    ("utc, fraction", dt.datetime(2026, 10, 10, 21, 4, 5, 7, tzinfo=UTC)),
    ("east offset", dt.datetime(2026, 1, 2, 3, 4, 5, 600000, tzinfo=EAST)),
    ("west offset", dt.datetime(1999, 12, 31, 23, 59, 59, tzinfo=WEST)),
    ("offset with seconds", dt.datetime(2026, 6, 1, 12, 0, tzinfo=SECONDS)),
    ("year before 1000", dt.datetime(999, 3, 4, 5, 6, 7, tzinfo=UTC)),
    ("date", dt.date(2026, 10, 10)),
    ("time", dt.time(21, 4, 5, 250)),
    ("time with offset", dt.time(21, 4, 5, tzinfo=EAST)),
    (
        "zoneinfo (str path)",
        dt.datetime(2026, 3, 8, 1, 30, tzinfo=ZoneInfo("America/New_York")),
    ),
    ("subclass (str path)", _SubDatetime(2026, 10, 10, 1, 2, 3, tzinfo=UTC)),
)


async def run(db: Database) -> None:
    for name, value in VALUES:
        text = await db.query_val("SELECT $1::text", value)
        check(
            f"{name}: bound as str() writes it",
            text == str(value),
            f"{text!r} != {str(value)!r}",
        )
    for name, value in VALUES:
        if not isinstance(value, dt.datetime) or value.tzinfo is None:
            continue
        back = await db.query_val("SELECT $1::timestamptz", value)
        check(
            f"{name}: the server read the same instant",
            back == value,
            f"{back!r} != {value!r}",
        )


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    try:
        loop.run_until_complete(run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
