"""Watermarks: an append-only table folded once per row, in id order, restartably.

# hyper-test: db_isolated

Proves, against the pure planner (:func:`hyperdjango.watermarks.plan_advance`):
  - a contiguous read folds every row and moves the watermark to the last;
  - a hole stops the fold at the row before it and records it (the watermark
    it was seen at, the highest id visible, the database's clock);
  - the hole's horizon is taken only ``settle`` after it was seen, and it is
    passed only once every transaction below that horizon has ended — then
    every hole under the recorded highest id at once, BURNED (proven empty);
  - ``grace`` passes a hole whatever holds it — SKIPPED (given up), apart
    from burned; a hole proven empty is burned however long it waited;
  - a blocked step says how soon another could pass it (``retry_in``:
    ``settle`` after a new hole, at once after the horizon is taken, never
    while a transaction below the horizon runs);
  - a hole above the recorded highest id is a new hole, waited for anew;
  - a Hypothesis property: whatever ids commit and whatever never do, folding
    to the end folds every committed id exactly once, in order, every hole
    burned and none skipped, ``folded + burned == last_id``.

And against a live database:
  - a step folds the rows after the watermark and records the move with the
    fold's own writes; a step whose transaction rolls back moves nothing, and
    the next folds the same rows (exactly once);
  - one writer: while one transaction holds the watermark another step gets
    ``None`` instead of waiting or folding the same rows;
  - an insert held open in another transaction holds the fold at its hole
    (under the horizon rule too), and is folded after it commits;
  - a rolled-back insert's hole settles within one run by following
    ``retry_in``: passed as burned, nothing skipped or stamped;
  - a hole passed after ``grace`` is skipped and stamped (``skipped_at``),
    and ``folded + burned + skipped == last_id``;
  - a row the fold says it could not use is counted on the watermark
    (``unfoldable``, ``unfoldable_at``); more than the batch is refused;
  - ``oldest_unfolded`` is the lag: the first unfolded row's creation, none
    when caught up; a step outside a transaction is refused by name.

Peak RSS: about 150 MB (the platform imported, a few dozen rows).
"""

import asyncio
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.watermarks import (
    PendingGap,
    Watermark,
    WatermarkBatch,
    WatermarkOutsideTransactionError,
    WatermarkState,
    XidSnapshot,
    commit_batch,
    next_batch,
    oldest_unfolded,
    plan_advance,
    read_snapshot,
)

DB_URL = isolated_database_url()

T0 = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)
SETTLE = timedelta(seconds=1)
GRACE = timedelta(minutes=2)
SETTLE_STEPS = 300
"""The most extra steps a proven hole waits for the server's other
transactions to end (0.1 s apart)."""


class WmFact(TimestampMixin, Model):
    class Meta:
        table = "wm_facts"

    id: int = Field(primary_key=True, auto=True, big=True)
    note: str = Field(default="", max_length=20)


def _snap(seconds: float, xmin: int = 100, xmax: int = 200) -> XidSnapshot:
    return XidSnapshot(xmin, xmax, T0 + timedelta(seconds=seconds))


# ── The planner ──────────────────────────────────────────────────────────────


def planner() -> None:
    print("\n── the planner ──")
    a = plan_advance(WatermarkState(4), [5, 6, 7], _snap(0))
    check(
        "a contiguous read folds every row, no hole, nothing to retry",
        (a.take, a.state, a.burned, a.skipped, a.retry_in)
        == (3, WatermarkState(7), 0, 0, None),
        repr(a),
    )
    a = plan_advance(WatermarkState(4), [5, 6, 9, 10], _snap(0))
    check(
        "a hole stops the fold before it and is recorded as seen; another "
        "step could take its horizon `settle` from now",
        a.take == 2
        and a.state.last_id == 6
        and a.state.gap == PendingGap(after=6, below=10, seen_at=T0)
        and (a.burned, a.skipped) == (0, 0)
        and a.retry_in == SETTLE,
        repr(a),
    )
    held = a.state
    a = plan_advance(held, [9, 10], _snap(0.25))
    check(
        "before settle the horizon is not taken, the hole holds, and the "
        "retry is the rest of the settle",
        a.take == 0
        and a.state.gap == held.gap
        and a.retry_in == timedelta(seconds=0.75),
        repr(a),
    )
    a = plan_advance(held, [9, 10], _snap(1.5, xmax=300))
    check(
        "at settle the horizon is taken (the first unassigned transaction id), "
        "the hole still holds, and another step may pass it at once",
        a.take == 0
        and a.state.gap is not None
        and a.state.gap.horizon == 300
        and a.state.last_id == 6
        and a.retry_in == timedelta(0),
        repr(a),
    )
    armed = a.state
    a = plan_advance(armed, [9, 10], _snap(3, xmin=299, xmax=400))
    check(
        "while a transaction below the horizon runs the hole holds, and only "
        "its end can move it (no retry within the run)",
        a.take == 0 and a.state == armed and a.retry_in is None,
        repr(a),
    )
    a = plan_advance(armed, [9, 10, 11], _snap(4, xmin=300, xmax=400))
    check(
        "once every transaction below it has ended the hole is passed as "
        "PROVEN empty: its ids burned, none skipped, the rows after it folded",
        (a.take, a.state, a.burned, a.skipped) == (3, WatermarkState(11), 2, 0),
        repr(a),
    )
    a = plan_advance(
        armed, [9, 10], _snap(GRACE.total_seconds() + 5, xmin=300, xmax=900)
    )
    check(
        "a hole proven empty is burned however long it was waited on (proof "
        "wins over the grace)",
        (a.take, a.burned, a.skipped) == (2, 2, 0),
        repr(a),
    )
    many = WatermarkState(6, PendingGap(after=6, below=20, seen_at=T0, horizon=150))
    a = plan_advance(many, [8, 12, 13, 20, 25], _snap(5, xmin=150))
    check(
        "every hole under the recorded highest id passes at once; one above "
        "it is a new hole, seen now, retried after settle",
        a.take == 4
        and a.burned == 1 + 3 + 6
        and a.skipped == 0
        and a.state.last_id == 20
        and a.state.gap
        == PendingGap(after=20, below=25, seen_at=T0 + timedelta(seconds=5))
        and a.retry_in == SETTLE,
        repr(a),
    )
    a = plan_advance(armed, [9], _snap(GRACE.total_seconds(), xmin=1))
    check(
        "grace passes a hole whatever holds it — GIVEN UP, counted as skipped, "
        "not burned",
        (a.take, a.state.last_id, a.burned, a.skipped) == (1, 9, 0, 2),
        repr(a),
    )
    try:
        plan_advance(WatermarkState(4), [4], _snap(0))
        refused = False
    except ValueError:
        refused = True
    check("an id at or below the watermark is refused by name", refused)


@settings(max_examples=60, deadline=None)
@given(
    st.lists(st.integers(1, 60), min_size=1, max_size=40, unique=True),
    st.lists(st.integers(1, 60), max_size=20, unique=True),
    st.integers(1, 7),
)
def _property(present: list[int], missing: list[int], limit: int) -> None:
    committed = sorted(set(present) - set(missing))
    state = WatermarkState(0)
    folded: list[int] = []
    burned = skipped = 0
    clock = 0.0
    xid = 1000
    for _ in range(400):
        ids = [i for i in committed if i > state.last_id][:limit]
        if not ids:
            break
        clock += 1.5
        xid += 10
        # Every transaction that was running has ended by each step.
        advance = plan_advance(state, ids, _snap(clock, xmin=xid, xmax=xid))
        folded.extend(ids[: advance.take])
        burned += advance.burned
        skipped += advance.skipped
        state = advance.state
    assert folded == committed, (folded, committed)
    assert state.last_id == (committed[-1] if committed else 0)
    assert skipped == 0, skipped
    assert len(folded) + burned == state.last_id


def property_tour() -> None:
    print("\n── the property: every committed id once, in order ──")
    try:
        _property()
        ok, detail = True, ""
    except AssertionError as exc:
        ok, detail = False, str(exc)[:400]
    check(
        "folding to the end folds every committed id exactly once, in order; "
        "every hole proven and burned, none given up; folded + burned == last_id",
        ok,
        detail,
    )


# ── Live ─────────────────────────────────────────────────────────────────────


class _Abort(Exception):
    pass


async def _step(
    db: Database,
    *,
    limit: int = 100,
    grace: timedelta = GRACE,
    settle: timedelta = SETTLE,
) -> list[int] | None:
    async with db.transaction():
        batch = await next_batch(
            "wm.facts", WmFact, db=db, limit=limit, grace=grace, settle=settle
        )
        if batch is None:
            return None
        await commit_batch(batch, db)
        return [row.id for row in batch.rows]


async def _batch_step(db: Database, *, settle: timedelta) -> WatermarkBatch[WmFact]:
    """One step, as a job settling within its run takes it: the batch
    committed and returned, then (blocked) waited ``retry_in`` if it says."""
    async with db.transaction():
        batch = await next_batch("wm.facts", WmFact, db=db, settle=settle)
        assert batch is not None
        await commit_batch(batch, db)
    if batch.retry_in is not None:
        await asyncio.sleep(batch.retry_in.total_seconds())
    return batch


async def _roll_back_one(db: Database) -> None:
    """Spend one id on an insert that rolls back: a hole no row can fill."""
    try:
        async with db.transaction():
            await _add(db, 1)
            raise _Abort
    except _Abort:
        pass


async def _watermark(db: Database) -> Watermark:
    watermark = await Watermark.objects.using(db).filter(name="wm.facts").first()
    assert watermark is not None
    return watermark


async def _add(db: Database, n: int) -> list[int]:
    ids = []
    for _ in range(n):
        row = WmFact(note="x")
        await row.save(db)
        ids.append(row.id)
    return ids


@dataclass(slots=True)
class _Holder:
    """A transaction held open on another thread (its own pinned connection)
    while the block runs: ``body`` runs inside it, its result lands in
    ``out``, and it commits when the block ends."""

    db: Database
    body: Callable[[Database], Awaitable[list[int]]]
    out: list[int] = field(default_factory=list)
    ready: threading.Event = field(default_factory=threading.Event)
    go: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task[None] | None = None

    def _thread(self) -> None:
        async def hold() -> None:
            try:
                async with self.db.transaction():
                    self.out.extend(await self.body(self.db))
                    self.ready.set()
                    self.go.wait()
            finally:
                self.ready.set()

        asyncio.run(hold())

    async def __aenter__(self) -> _Holder:
        self.task = asyncio.create_task(asyncio.to_thread(self._thread))
        await asyncio.to_thread(self.ready.wait)
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.go.set()
        if self.task is not None:
            await self.task


async def live(db: Database) -> None:
    print("\n── live: exactly once, one writer, holes ──")
    ids = await _add(db, 5)
    check("a step folds the rows after the watermark", await _step(db) == ids)
    watermark = await _watermark(db)
    check(
        "... and records the move",
        watermark.last_id == ids[-1] and watermark.folded == 5,
        f"{watermark.last_id} {watermark.folded}",
    )
    check("a step with nothing new folds nothing", await _step(db) == [])
    check(
        "... caught up, the lag is none",
        await oldest_unfolded("wm.facts", WmFact, db) is None,
    )

    more = await _add(db, 3)
    lag = await oldest_unfolded("wm.facts", WmFact, db)
    first = await WmFact.objects.using(db).filter(id=more[0]).first()
    check(
        "the lag is the first unfolded row's creation",
        first is not None and lag == first.created_at,
        f"{lag}",
    )
    try:
        async with db.transaction():
            batch = await next_batch("wm.facts", WmFact, db=db)
            assert batch is not None
            await commit_batch(batch, db)
            raise _Abort
    except _Abort:
        pass
    check(
        "a step whose transaction rolls back moves nothing",
        (await _watermark(db)).last_id == ids[-1],
    )
    check("... and the next folds the same rows", await _step(db) == more)

    async def lock_watermark(on: Database) -> list[int]:
        batch = await next_batch("wm.facts", WmFact, db=on)
        return [] if batch is None else [-1]

    holder = _Holder(db, lock_watermark)
    async with holder:
        second = await _step(db)
    check(
        "while one transaction holds the watermark another step stands down",
        holder.out == [-1] and second is None,
        f"{holder.out} {second}",
    )

    print("\n── live: a held-open insert holds the fold ──")
    inserter = _Holder(db, lambda on: _add(on, 1))
    async with inserter:
        late = await _add(db, 1)
        blocked = await _step(db, settle=timedelta(0))
        armed = await _step(db, settle=timedelta(0))
        again = await _step(db, settle=timedelta(0))
        watermark = await _watermark(db)
    early = inserter.out
    check(
        "a row committed after an open insert's id is not folded past its hole, "
        "even once the horizon is taken (the open transaction is below it)",
        blocked == []
        and armed == []
        and again == []
        and watermark.gap_horizon is not None,
        f"{blocked} {armed} {again} horizon {watermark.gap_horizon}",
    )
    folded = await _step(db, settle=timedelta(0))
    check(
        "after it commits both are folded, in id order",
        folded == early + late and (await _watermark(db)).gap_after is None,
        f"{folded} {early + late}",
    )

    print("\n── live: a rolled-back insert settles within one run, burned ──")
    await _roll_back_one(db)
    after = await _add(db, 1)
    before = await _watermark(db)
    brief = timedelta(milliseconds=200)
    first = await _batch_step(db, settle=brief)
    horizon = await _batch_step(db, settle=brief)
    # The horizon clears when every transaction below it has ended — on the
    # whole server, other databases' included — so under a shared server the
    # pass may take a few more steps; each step is what a settling run takes.
    # timing-window: the most steps waited for the server's other transactions.
    settled = await _batch_step(db, settle=brief)
    for _ in range(SETTLE_STEPS):
        if not settled.blocked:
            break
        await asyncio.sleep(0.1)
        settled = await _batch_step(db, settle=brief)
    watermark = await _watermark(db)
    check(
        "a step blocked on a new hole says another may take its horizon "
        "`settle` from then",
        first.blocked and first.retry_in == brief and first.rows == [],
        repr(first.advance),
    )
    check(
        "... the step after the settle takes the horizon and may be retried at once",
        horizon.blocked
        and horizon.retry_in == timedelta(0)
        and watermark.gap_after is None,
        repr(horizon.advance),
    )
    check(
        "... and the next passes the hole as PROVEN empty (every transaction "
        "that could hold it ended): burned, not skipped, no given-up stamp, the "
        "row after it folded — one run, no tick lost",
        not settled.blocked
        and [row.id for row in settled.rows] == after
        and watermark.burned == before.burned + 1
        and watermark.skipped == before.skipped
        and watermark.skipped_at == before.skipped_at,
        f"{settled.advance} burned {watermark.burned} skipped {watermark.skipped}",
    )

    print("\n── live: a hole given up after grace ──")
    await _roll_back_one(db)
    after = await _add(db, 1)
    before = await _watermark(db)
    check("the hole holds within grace", await _step(db) == [])
    passed = await _step(db, grace=timedelta(0))
    watermark = await _watermark(db)
    check(
        "past grace (before its horizon proves it) the id is GIVEN UP: counted "
        "as skipped, not burned, stamped with when, and the row after it folded",
        passed == after
        and watermark.skipped == before.skipped + 1
        and watermark.burned == before.burned
        and watermark.skipped_at is not None
        and watermark.skipped_at != before.skipped_at,
        f"{passed} skipped {watermark.skipped} at {watermark.skipped_at}",
    )
    check(
        "folded + burned + skipped == last_id over the watermark's life",
        watermark.folded + watermark.burned + watermark.skipped == watermark.last_id,
        f"{watermark.folded} + {watermark.burned} + {watermark.skipped} vs {watermark.last_id}",
    )

    print("\n── live: a row the fold could not use is counted ──")
    odd = await _add(db, 2)
    async with db.transaction():
        batch = await next_batch("wm.facts", WmFact, db=db)
        assert batch is not None
        await commit_batch(batch, db, unfoldable=1)
    watermark = await _watermark(db)
    check(
        "the watermark moves past it, but counted and stamped: unfoldable 1",
        watermark.last_id == odd[-1]
        and watermark.unfoldable == 1
        and watermark.unfoldable_at is not None,
        f"{watermark.unfoldable} {watermark.unfoldable_at}",
    )
    try:
        async with db.transaction():
            batch = await next_batch("wm.facts", WmFact, db=db)
            assert batch is not None
            await commit_batch(batch, db, unfoldable=1)
        refused = False
    except ValueError:
        refused = True
    check("more unfoldable rows than the batch folded is refused by name", refused)

    snapshot = await read_snapshot(db)
    check(
        "the snapshot is the horizon: xmin <= xmax, the database's clock",
        snapshot.xmin <= snapshot.xmax and snapshot.at.tzinfo is not None,
        repr(snapshot),
    )
    try:
        await next_batch("wm.facts", WmFact, db=db)
        refused = False
    except WatermarkOutsideTransactionError:
        refused = True
    check("a step outside a transaction is refused by name", refused)


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(Watermark, db=db, drop=True)
        await create_table_for_model(WmFact, db=db, drop=True)
        await live(db)
    finally:
        await db.disconnect()


def main() -> bool:
    planner()
    property_tour()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
