"""A status event written inside a caller's transaction lives and dies with it.

What was wrong: ``TimelineManager.add_event`` and ``end_status`` always wrote
on ``get_db()`` and sent ``status_changed`` the moment their OWN
``db.transaction()`` block exited (timeline.py, after the ``async with``). A
write authority recording a status as part of a larger change — suspending an
organization, deactivating a member — opens its own transaction first, so the
timeline's block was a SAVEPOINT inside it: the "commit" the signal followed
was a savepoint release. When the authority's transaction then rolled back,
the event row went with it, but ``status_changed`` had already told every
receiver (the escalation engine, cache droppers) about a status that never
existed. And a write authority holding a transaction on a database other than
``get_db()`` could not put the event in it at all.

The fix: every timeline read and write takes ``db`` (default ``get_db()``),
and the announcement is registered with ``db.on_commit`` — it runs after the
OUTERMOST commit on that database, and is discarded with a rollback.

What this proves: an event written inside an outer transaction that rolls back
leaves no row and no announcement; one written inside an outer transaction
that commits is announced exactly once, after the commit, never while the
outer transaction is open; an ``end_status`` behaves the same; the mixin
methods pass ``db`` through; a call with no transaction open still announces
before it returns.

Peak RSS from the run JSON: 66 MB (a handful of rows).

Run: uv run hyper-test timeline_write_in_caller
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    StatusEvent,
    StatusTimelineMixin,
    TimelineManager,
    status_changed,
)

DB_URL = isolated_database_url()


class Rollback(Exception):
    """Raised to roll an outer transaction back on purpose."""


class Widget(StatusTimelineMixin, TimestampMixin, Model):
    class Meta:
        table = "tl_caller_tx_widgets"

    class TimelineConfig:
        entity_type = "widget"
        categories = {"state": ["held", "released"]}

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


async def rows(db: Database, entity_id: int) -> list[dict]:
    return await db.query(
        "SELECT status, ended_at FROM hyper_status_events "
        "WHERE entity_type = 'widget' AND entity_id = $1 ORDER BY id",
        entity_id,
    )


async def run() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    heard: list[tuple[int, str | None, bool]] = []

    async def receiver(sender, **kwargs) -> None:
        heard.append((kwargs["entity_id"], kwargs["new_status"], db.in_transaction()))

    status_changed.connect(receiver, dispatch_uid="tl_caller_tx_probe")
    tl = TimelineManager()
    try:
        await create_table_for_model(StatusEvent, db=db, drop=True)
        await create_table_for_model(Widget, db=db, drop=True)

        # 1. Rolled-back outer transaction: no row, no announcement.
        heard.clear()
        try:
            async with db.transaction() as tx:
                await tl.add_event("widget", 1, "state", "held", db=tx)
                check(
                    "nothing is announced while the outer transaction is open",
                    heard == [],
                    heard,
                )
                raise Rollback
        except Rollback:
            pass
        check(
            "an event written in a rolled-back transaction leaves no row",
            await rows(db, 1) == [],
            await rows(db, 1),
        )
        check(
            "and was never announced",
            heard == [],
            heard,
        )

        # 2. Committed outer transaction: announced once, after COMMIT.
        heard.clear()
        async with db.transaction() as tx:
            await tl.add_event("widget", 2, "state", "held", db=tx)
            check("still nothing announced before COMMIT", heard == [], heard)
        check(
            "announced exactly once, after the outer commit, outside any transaction",
            heard == [(2, "held", False)],
            heard,
        )
        check(
            "the committed event is on the table",
            [r["status"] for r in await rows(db, 2)] == ["held"],
            await rows(db, 2),
        )

        # 3. end_status inside a rolled-back transaction keeps the event open.
        heard.clear()
        try:
            async with db.transaction() as tx:
                ended = await tl.end_status("widget", 2, "state", db=tx)
                check("end_status reports the end inside the tx", ended is True)
                raise Rollback
        except Rollback:
            pass
        check(
            "a rolled-back end leaves the event open and unannounced",
            [r["ended_at"] for r in await rows(db, 2)] == [None] and heard == [],
            (await rows(db, 2), heard),
        )

        # 4. Mixin passes db through, and announces after the commit.
        widget = Widget(name="w")
        await widget.save(db=db)
        heard.clear()
        async with db.transaction() as tx:
            await widget.set_status("state", "held", reason="probe", db=tx)
            check(
                "has_status reads the transaction's own uncommitted event",
                await widget.has_status("state", "held", db=tx),
            )
            check("mixin write not announced before COMMIT", heard == [], heard)
        check(
            "mixin write announced once after COMMIT",
            heard == [(widget.id, "held", False)],
            heard,
        )
        async with db.transaction() as tx:
            await widget.clear_status("state", db=tx)
        history = await widget.get_status_history("state", db=db)
        check(
            "the history read on the given db shows the ended event",
            len(history) == 1 and history[0].ended_at is not None,
            history,
        )

        # 5. No transaction open: announced before the call returns.
        heard.clear()
        await tl.add_event("widget", 3, "state", "released")
        check(
            "a standalone add_event announces before it returns",
            heard == [(3, "released", False)],
            heard,
        )
    finally:
        status_changed.disconnect(dispatch_uid="tl_caller_tx_probe")
        await db.execute("DROP TABLE IF EXISTS tl_caller_tx_widgets CASCADE")
        await db.execute("DROP TABLE IF EXISTS hyper_status_events CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
