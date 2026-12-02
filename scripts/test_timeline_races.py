"""One status per entity and category at a time, however the writers interleave.

What was wrong: ``TimelineManager.add_event`` serialised writers with
``SELECT … WHERE ended_at IS NULL FOR UPDATE`` — which locks the rows that
exist. For an entity with no status yet (or only an expired one) it locked
nothing, so two concurrent first ``add_event`` calls both read "no current
status" and both inserted: two active statuses at once, and the next
``end_status`` ended one of them, returned True, and left the other active —
a ban the API could not lift. ``end_status`` read the current event with no
lock at all, so an ``add_event`` committed between its read and its write was
invisible to it. The escalation engine counted trigger events and applied the
consequence with no lock either, so two warnings committed together, each
seeing the threshold reached, applied the consequence twice. Nothing in the
schema said two events of one (entity, category) could not overlap, so every
path that bypassed the manager could write overlapping rows too.

The fix: every writer of one (entity, category) — ``add_event``,
``end_status``, and the escalation evaluation for the consequence's category —
takes ``locked_key(TIMELINE_LOCK_NAMESPACE, entity_type, entity_id, category)``
before it reads, and stamps with the database clock that lock returns; the
table carries ``EXCLUDE USING gist (entity_type WITH =, entity_id WITH =,
category WITH =, tstzrange(started_at, LEAST(ended_at, expires_at)) WITH &&)``
so the database refuses an overlap from any writer; an end never precedes its
event's start. The public timeline API is unchanged.

What this proves, with real concurrent transactions: each race pauses one
writer inside its read — holding the key — and waits until the other writer
is QUEUED on that same advisory lock (read from ``pg_locks`` by the key's
hash); a missing lock shows as the other writer finishing instead, and the
"waited" check fails. Two first ``add_event`` calls leave one active event and
a hand-off at one instant, and the following ``end_status`` leaves none (the
un-liftable ban). An ``end_status`` racing an ``add_event`` is ordered either
way round: the ended row keeps the end its writer gave it, exactly one row
carries the appeal, and at most one status is active. Two concurrent trigger
events at the threshold apply the consequence once. Eight unpaused writers of
one key leave one active event and no overlapping pair. The database refuses
a second active row written past the manager, accepts an expiry recorded in the
past, and the repair refuses to add the constraint over overlapping rows,
naming them.

The collector is off during the racing sections (``scripts/_lock_race.py``): a
thread queued on the lock inside the driver keeps its thread state attached,
and a stop-the-world collection on the paused thread would wait for it.

Peak RSS from the run JSON: 91 MB (the interpreter, the native module and a few
short-lived racer threads; the file writes a few dozen rows).

Run: uv run hyper-test timeline_races
"""

# hyper-test: db_isolated

import asyncio
import threading
from datetime import UTC, datetime, timedelta

from _lock_race import run_threads, wait_for_lock_waiter

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.locks import advisory_key_text
from hyperdjango.migrations import RepairRefusal, SchemaRepairer, SchemaRepairRefused
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    EVENT_SPAN,
    TIMELINE_LOCK_NAMESPACE,
    EscalationEngine,
    EscalationRule,
    StatusEvent,
    TimelineManager,
    register_timeline_entity,
    set_timeline,
)

DB_URL = isolated_database_url()
RACERS = 8

# The categories and statuses the races below write, declared as every
# timeline entity type must be before its events are written.
register_timeline_entity(
    "user",
    {
        "mod": ["banned", "muted", "warned", *(f"s{i}" for i in range(RACERS))],
        "other": ["muted", "warned"],
        "restriction": ["muted"],
    },
)


def key_text(entity_id: int, category: str) -> str:
    return advisory_key_text(TIMELINE_LOCK_NAMESPACE, "user", entity_id, category)


class PausingTimeline(TimelineManager):
    """Pauses the first read of ``category`` — inside the writer's transaction,
    holding the key — until another writer queues on that key or finishes."""

    def __init__(
        self, db: Database, category: str, entity_id: int, other_done: threading.Event
    ) -> None:
        self.db = db
        self.category = category
        self.entity_id = entity_id
        self.other_done = other_done
        self.paused = threading.Event()
        self.saw_waiter: bool | None = None
        self._claimed = threading.Lock()

    async def _current_status_unlocked(
        self, entity_type, entity_id, category, at=None, db=None
    ):
        record = await super()._current_status_unlocked(
            entity_type, entity_id, category, at=at, db=db
        )
        if category == self.category and self._claimed.acquire(blocking=False):
            self.paused.set()
            self.saw_waiter = await wait_for_lock_waiter(
                self.db, key_text(self.entity_id, category), self.other_done
            )
        return record


async def rows_for(db: Database, entity_id: int, category: str) -> list[dict]:
    return await db.query(
        "SELECT id, status, started_at, ended_at, expires_at, ended_by, end_reason "
        "FROM hyper_status_events WHERE entity_type = 'user' AND entity_id = $1 "
        "AND category = $2 ORDER BY id",
        entity_id,
        category,
    )


async def overlapping_pairs(db: Database, entity_id: int) -> int:
    span = EVENT_SPAN.sql()
    return await db.query_val(
        f"SELECT count(*) FROM (SELECT id, category, {span} AS r FROM hyper_status_events "
        f"WHERE entity_type = 'user' AND entity_id = $1) a JOIN "
        f"(SELECT id, category, {span} AS r FROM hyper_status_events "
        f"WHERE entity_type = 'user' AND entity_id = $1) b "
        f"ON a.id < b.id AND a.category = b.category AND a.r && b.r",
        entity_id,
    )


def paused_pair(
    db: Database,
    entity_id: int,
    category: str,
    first,
    second,
) -> tuple[list[object], PausingTimeline]:
    """Run ``first`` with the pausing manager and ``second`` once it has
    paused; returns both outcomes and the manager."""
    second_done = threading.Event()
    pausing = PausingTimeline(db, category, entity_id, second_done)

    async def lane_first():
        return await first(pausing)

    async def lane_second():
        try:
            await asyncio.to_thread(pausing.paused.wait, 30)
            return await second(TimelineManager())
        finally:
            second_done.set()

    return run_threads([lane_first, lane_second]), pausing


async def test_first_adds(db: Database) -> None:
    out, pausing = paused_pair(
        db,
        1,
        "mod",
        lambda tl: tl.add_event("user", 1, "mod", "banned"),
        lambda tl: tl.add_event("user", 1, "mod", "muted"),
    )
    rows = await rows_for(db, 1, "mod")
    active = [r for r in rows if r["ended_at"] is None]
    check(
        "the second first-add_event queued on the key while the first held it",
        pausing.saw_waiter is True,
        f"saw_waiter={pausing.saw_waiter} out={out}",
    )
    check(
        "two concurrent first add_event calls leave one active event",
        len(rows) == 2 and len(active) == 1 and active[0]["status"] == "muted",
        f"rows={rows}",
    )
    check(
        "the first is handed off to the second at one instant",
        rows[0]["ended_at"] == rows[1]["started_at"],
        f"rows={rows}",
    )
    ended = await TimelineManager().end_status("user", 1, "mod", end_reason="lifted")
    left = await TimelineManager().active_statuses("user", 1)
    check(
        "one end_status then lifts the status: nothing stays active",
        ended is True and left == set(),
        f"ended={ended} left={left}",
    )


async def test_end_races_add(db: Database) -> None:
    # end_status reads first and holds the key; add_event must wait for it.
    await TimelineManager().add_event("user", 2, "mod", "banned")
    out, pausing = paused_pair(
        db,
        2,
        "mod",
        lambda tl: tl.end_status("user", 2, "mod", ended_by=7, end_reason="appeal"),
        lambda tl: tl.add_event("user", 2, "mod", "muted", actor_id=9),
    )
    rows = await rows_for(db, 2, "mod")
    check(
        "add_event queued behind the end_status that read first",
        pausing.saw_waiter is True,
        f"saw_waiter={pausing.saw_waiter} out={out}",
    )
    check(
        "end first: the ban ends by the appeal, the later mute stays active",
        out[0] is True
        and [r["status"] for r in rows] == ["banned", "muted"]
        and rows[0]["end_reason"] == "appeal"
        and rows[0]["ended_by"] == 7
        and rows[1]["ended_at"] is None,
        f"out={out} rows={rows}",
    )

    # add_event reads first and holds the key; end_status must wait for it.
    await TimelineManager().add_event("user", 3, "mod", "banned")
    out, pausing = paused_pair(
        db,
        3,
        "mod",
        lambda tl: tl.add_event("user", 3, "mod", "muted", actor_id=9),
        lambda tl: tl.end_status("user", 3, "mod", ended_by=7, end_reason="appeal"),
    )
    rows = await rows_for(db, 3, "mod")
    appealed = [r for r in rows if r["end_reason"] == "appeal"]
    check(
        "end_status queued behind the add_event that read first",
        pausing.saw_waiter is True,
        f"saw_waiter={pausing.saw_waiter} out={out}",
    )
    check(
        "add first: the ban keeps the end the add gave it, the appeal ends the mute",
        out[1] is True
        and [r["status"] for r in rows] == ["banned", "muted"]
        and rows[0]["end_reason"] == ""
        and rows[0]["ended_by"] == 9
        and len(appealed) == 1
        and appealed[0]["status"] == "muted"
        and all(r["ended_at"] is not None for r in rows),
        f"out={out} rows={rows}",
    )


async def test_escalation_once(db: Database) -> None:
    engine = EscalationEngine()
    engine.add_rule(
        "user",
        EscalationRule(
            trigger_status="warned",
            threshold=3,
            window=timedelta(days=30),
            consequence_category="restriction",
            consequence_status="muted",
            consequence_expires_in=timedelta(days=7),
        ),
    )
    plain = TimelineManager()
    set_timeline(plain)
    await plain.add_event("user", 4, "mod", "warned")
    await plain.add_event("user", 4, "mod", "warned")

    second_done = threading.Event()
    pausing = PausingTimeline(db, "restriction", 4, second_done)
    set_timeline(pausing)
    engine.connect()
    try:

        async def warn_first():
            return await plain.add_event("user", 4, "mod", "warned")

        async def warn_second():
            try:
                await asyncio.to_thread(pausing.paused.wait, 30)
                return await plain.add_event("user", 4, "mod", "warned")
            finally:
                second_done.set()

        out = run_threads([warn_first, warn_second])
    finally:
        engine.disconnect()
        set_timeline(plain)
    mutes = await rows_for(db, 4, "restriction")
    check(
        "the second escalation queued on the consequence key while the first decided",
        pausing.saw_waiter is True,
        f"saw_waiter={pausing.saw_waiter} out={out}",
    )
    check(
        "two trigger events at the threshold apply the consequence once",
        len(mutes) == 1 and mutes[0]["status"] == "muted",
        f"mutes={mutes}",
    )


async def test_unpaused_racers(db: Database) -> None:
    def adder(i: int):
        async def run():
            return await TimelineManager().add_event("user", 5, "mod", f"s{i}")

        return run

    out = run_threads([adder(i) for i in range(RACERS)])
    rows = await rows_for(db, 5, "mod")
    active = [r for r in rows if r["ended_at"] is None]
    check(
        f"{RACERS} concurrent add_event calls: all recorded, one active, no overlap",
        len(rows) == RACERS
        and len(active) == 1
        and await overlapping_pairs(db, 5) == 0
        and all(isinstance(o, StatusEvent) for o in out),
        f"rows={len(rows)} active={active} out={out}",
    )


async def test_database_backstop(db: Database) -> None:
    now = datetime.now(UTC)
    await TimelineManager().add_event("user", 6, "mod", "banned")
    refused: BaseException | None = None
    try:
        await StatusEvent(
            entity_type="user",
            entity_id=6,
            category="mod",
            status="muted",
            started_at=now,
        ).save()
    except IntegrityError as exc:
        refused = exc
    check(
        "a second active event written past the manager is refused by the database",
        refused is not None and refused.sqlstate == "23P01",
        repr(refused),
    )
    past = await TimelineManager().add_event(
        "user", 6, "other", "muted", expires_at=now - timedelta(days=1)
    )
    later = await TimelineManager().add_event("user", 6, "other", "warned")
    check(
        "an expiry recorded in the past is an empty interval, not an error or an overlap",
        past.id is not None and later.id is not None,
        f"past={past.id} later={later.id}",
    )

    await create_table_for_model(StatusEvent, db=db, drop=True)
    await db.execute(
        'ALTER TABLE hyper_status_events DROP CONSTRAINT "hyper_status_events_no_overlap"'
    )
    a = StatusEvent(
        entity_type="user", entity_id=7, category="mod", status="banned", started_at=now
    )
    await a.save()
    b = StatusEvent(
        entity_type="user", entity_id=7, category="mod", status="muted", started_at=now
    )
    await b.save()
    # The repair checks the declared constraint against the rows already there
    # before it adds it, and refuses by name — the constraint, the count and
    # the offending pair — rather than letting the ALTER fail mid-repair.
    refusals: tuple[RepairRefusal, ...] = ()
    try:
        await SchemaRepairer.repair(db, StatusEvent)
    except SchemaRepairRefused as exc:
        refusals = exc.refusals
    check(
        "the forward repair refuses the constraint over overlapping existing rows, naming them",
        len(refusals) == 1
        and refusals[0].subject == "hyper_status_events_no_overlap"
        and refusals[0].rows == 1
        and f"({a.id}) and ({b.id})" in refusals[0].examples,
        repr(refusals),
    )
    still_absent = await db.query_val(
        "SELECT count(*) FROM pg_constraint "
        "WHERE conrelid = to_regclass('hyper_status_events') "
        "AND conname = 'hyper_status_events_no_overlap'"
    )
    check(
        "and the refused constraint is not added",
        still_absent == 0,
        f"count={still_absent}",
    )


async def run() -> bool:
    db = Database(DB_URL, max_size=RACERS + 24)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(StatusEvent, db=db, drop=True)
        await test_first_adds(db)
        await test_end_races_add(db)
        await test_escalation_once(db)
        await test_unpaused_racers(db)
        await test_database_backstop(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS hyper_status_events CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
