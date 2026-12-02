"""A HAVING expands only the aggregates it names.

What was wrong. PostgreSQL refuses an output alias in HAVING, so the query
compiler substitutes each aggregate annotation's SQL for its alias. It did so
for EVERY aggregate annotation of the queryset, and refused any whose
expression binds a parameter. A grouped query selecting
``Coalesce(Sum("weight", filter=...), 0.0)`` beside ``filter(total__gte=3)``
therefore raised ``NotImplementedError`` — though its HAVING names only
``total`` — and hypernews' domain-authority listing answered 500.

What this proves, against a live table: that query now runs and returns the
grouped rows the HAVING keeps, with the coalesced sum; and a HAVING that does
name an aggregate binding a parameter is still refused by name.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Coalesce, Count, Q, Sum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class HvEvent(TimestampMixin, Model):
    class Meta:
        table = "hv_events"

    id: int = Field(primary_key=True, auto=True)
    domain: str = Field(default="")
    value: int = Field(default=1)
    weight: float = Field(default=1.0)


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(HvEvent, db=db, drop=True)
        for domain, value, weight in (
            ("a.example", 1, 2.0),
            ("a.example", 1, 1.5),
            ("a.example", -1, 9.0),
            ("b.example", -1, 1.0),
            ("b.example", -1, 1.0),
            ("b.example", -1, 1.0),
            ("c.example", 1, 1.0),
        ):
            await HvEvent(domain=domain, value=value, weight=weight).save()

        grouped = (
            HvEvent.objects.values("domain")
            .annotate(
                total=Count("id"),
                weighted_ups=Coalesce(Sum("weight", filter=Q(value__gt=0)), 0.0),
            )
            .filter(total__gte=3)
            .order_by("domain")
        )
        rows = await grouped.all()
        check(
            "the HAVING keeps the domains with three votes, each with its sum",
            [(r["domain"], r["total"], float(r["weighted_ups"])) for r in rows]
            == [("a.example", 3, 3.5), ("b.example", 3, 0.0)],
            rows,
        )

        refused = ""
        try:
            await (
                HvEvent.objects.values("domain")
                .annotate(ups=Coalesce(Sum("weight"), 0.0))
                .filter(ups__gte=1.0)
                .all()
            )
        except NotImplementedError as exc:
            refused = str(exc)
        check(
            "a HAVING naming an aggregate that binds a parameter is refused by name",
            "'ups'" in refused,
            refused,
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
