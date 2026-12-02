"""A naive datetime is refused by every ORM write to a TIMESTAMPTZ column.

# hyper-test: db_isolated

Run: uv run hyper-test orm_naive_datetime

What was wrong
--------------
The ORM maps a ``datetime`` field to ``timestamptz``, which stores an instant.
A naive datetime names none: the session read it as UTC, stored that instant,
and handed back an AWARE datetime — a different value from the one written,
and in any other session zone a different instant — with nothing to say so.

What this proves
----------------
``save()`` (insert and update), ``bulk_create``, ``QuerySet.update`` and
``bulk_update`` each refuse a naive datetime for a timestamptz column with a
ValueError naming the model and the column, and store nothing. An aware
datetime is stored and read back as the same instant. A column declared
``Field(db_type="TIMESTAMP")`` holds wall-clock times and takes a naive one.

Peak RSS: under 80 MB — a handful of rows.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

NAIVE = dt.datetime(2024, 5, 1, 12, 30)
AWARE = dt.datetime(2024, 5, 1, 12, 30, tzinfo=dt.timezone(dt.timedelta(hours=2)))


class Event(TimestampMixin, Model):
    class Meta:
        table = "naive_dt_events"

    id: int = Field(primary_key=True, auto=True)
    at: dt.datetime | None = Field(default=None)
    wall: dt.datetime | None = Field(default=None, db_type="TIMESTAMP")


async def _refused(label: str, action: Callable[[], Awaitable[object]]) -> None:
    try:
        await action()
    except ValueError as exc:
        check(
            f"{label} — refused, naming the column",
            "Event.at" in str(exc) and "naive" in str(exc),
            str(exc),
        )
        return
    check(label, False, "the naive datetime was accepted")


async def run(db: Database) -> None:
    await create_table_for_model(Event, db=db, drop=True)
    check(
        "the timestamptz columns are the datetime ones, not the TIMESTAMP one",
        Event._meta.timestamptz_columns
        == frozenset({"at", "created_at", "updated_at"}),
        repr(Event._meta.timestamptz_columns),
    )

    await _refused("save() insert", lambda: Event(at=NAIVE).save())
    await _refused("bulk_create", lambda: Event.objects.bulk_create([Event(at=NAIVE)]))
    check("nothing was stored", await Event.objects.count() == 0)

    row = Event(at=AWARE, wall=NAIVE)
    await row.save()
    back = await Event.objects.get(id=row.id)
    check(
        "an aware datetime reads back as the same instant",
        back.at == AWARE,
        repr(back.at),
    )
    check(
        "a TIMESTAMP column keeps a naive wall-clock time",
        back.wall == NAIVE and back.wall.tzinfo is None,
        repr(back.wall),
    )

    back.at = NAIVE
    await _refused("save() update", lambda: back.save())
    await _refused(
        "QuerySet.update", lambda: Event.objects.filter(id=row.id).update(at=NAIVE)
    )
    back.at = NAIVE
    await _refused("bulk_update", lambda: Event.objects.bulk_update([back], ["at"]))
    again = await Event.objects.get(id=row.id)
    check("the stored instant is unchanged", again.at == AWARE, repr(again.at))


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
