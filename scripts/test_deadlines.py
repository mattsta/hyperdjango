#!/usr/bin/env python3
"""The deadline ledger: each deadline fires once, by a bound instant (I6).

``hyperdjango.deadlines`` claims a due row with ``FOR UPDATE SKIP LOCKED``
and fires it in the transaction its claim holds — the kind's handler in a
savepoint, the row marked fired before COMMIT. This proves, over a real
database and real processes:

* scheduling: one row per ``(kind, subject, seq)`` however often it is
  scheduled (the second call answers False); an unregistered kind and a
  naive instant are refused; inside a transaction the row appears at COMMIT
  and is gone on ROLLBACK;
* the clock is the caller's: nothing fires before its ``due_at`` by the
  ``at`` given, everything due by it fires, oldest first, and the report's
  lag is how long the oldest had been due;
* a handler that raises has its own writes rolled back, the attempt
  recorded, the row due again after the kind's backoff (its first_due_at
  unmoved, both told to the handler), and FAILED with the
  error once its attempts are spent; cancel stops a pending row; a row runs
  inside the tenant it was scheduled under; a kind this process has not
  registered is never claimed;
* a cancel while a row is being fired answers at once instead of waiting on
  the fire's lock, and the fire completes;
* reschedule: with none pending it schedules; each move is the same row
  (its seq, due and first due instant moved, no cancelled row); a row being
  fired is skipped, never waited on, and the next scheduled beside it;
* a sweeper whose every sweep fails reports not running once its sweeps have
  failed past ``stale_after`` (its readiness check is not green over a dead
  sweep);
* two sweeper processes over one table fire each of 60 deadlines exactly
  once, and both take part;
* a sweeper killed (SIGKILL) while a handler runs — its effect written but
  not committed — leaves no effect and no spent attempt; another process
  fires the row, once.

Measured peak RSS: 441 MB for the test process and its two sweepers.

# hyper-test: db_isolated
"""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, set_db
from hyperdjango.deadlines import (
    Deadline,
    DeadlineKind,
    DeadlineState,
    DeadlineSweeper,
    Due,
    UnknownDeadlineKind,
    cancel,
    delete_tenant_deadlines,
    register_deadline_kind,
    reschedule,
    run_due,
    schedule,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as ModelField
from hyperdjango.models import Model, create_table_for_model
from hyperdjango.orgs import org_context
from hyperdjango.tenancy import get_tenant, tenant_context
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import HeldClock

DB_URL = isolated_database_url()
WAIT_SECONDS = 60.0
LOGS = Path(__file__).resolve().parent.parent / "logs"
MARKER = LOGS / "test_deadlines_victim_inside"
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SHARED_COUNT = 60
#: One marker file per sweeper process that has fired a ``test.shared``
#: deadline (see :func:`shared`).
SHARED_MARKERS = LOGS / "test_deadlines_shared"
VICTIM_ID = 999


class DeadlineHit(TimestampMixin, Model):
    """One effect of one firing, by the process that fired it."""

    class Meta:
        table = "test_deadline_hits"

    id: int = ModelField(primary_key=True, auto=True)
    deadline_id: int = ModelField()
    pid: int = ModelField()
    tenant_id: int | None = ModelField(default=None)


# ── Kinds, registered identically in the test process and every sweeper ──


async def record(due: Due, db: Database) -> None:
    tenant = get_tenant()
    await DeadlineHit(
        deadline_id=due.id,
        pid=os.getpid(),
        tenant_id=None if tenant is None else tenant.tenant_id,
    ).save(db=db)


async def shared(due: Due, db: Database) -> None:
    """The two-process kind: the first fire in each process waits, inside its
    claim, until the OTHER process has fired one.

    The claim holds this batch's rows locked while the handler runs, so the
    other process can fire only by skipping them, which is the property the
    test proves. It does not depend on which process started first or how
    fast either drains. The rendezvous is a marker file per process, not a
    hit row: the hit commits with the claim, and two first fires each waiting
    to see the other's uncommitted row would wait forever.
    """
    await DeadlineHit(deadline_id=due.id, pid=os.getpid()).save(db=db)
    mine = SHARED_MARKERS / str(os.getpid())
    if mine.exists():
        return
    mine.touch()
    limit = time.monotonic() + WAIT_SECONDS
    while not any(path.name != mine.name for path in SHARED_MARKERS.iterdir()):
        if time.monotonic() > limit:
            raise RuntimeError(
                "the other sweeper never fired while this one held its batch"
            )
        await asyncio.sleep(0.05)


BROKEN_TOLD: list[tuple[datetime, datetime]] = []
"""Each broken attempt's (due_at, first_due_at), as its handler was told."""


async def broken(due: Due, db: Database) -> None:
    BROKEN_TOLD.append((due.due_at, due.first_due_at))
    await DeadlineHit(deadline_id=due.id, pid=os.getpid()).save(db=db)
    raise RuntimeError(f"broken {due.subject.id}")


async def victim(due: Due, db: Database) -> None:
    """Writes its effect, then hangs in a process told to (``--hang``)."""
    await DeadlineHit(deadline_id=due.id, pid=os.getpid()).save(db=db)
    if os.environ.get("DEADLINE_TEST_HANG") == "1":
        MARKER.write_text(str(os.getpid()))
        await asyncio.sleep(300)


GATE_ENTERED = asyncio.Event()
GATE_RELEASE = asyncio.Event()


async def gated(due: Due, db: Database) -> None:
    """Holds its fire open until the test releases it."""
    GATE_ENTERED.set()
    await GATE_RELEASE.wait()
    await DeadlineHit(deadline_id=due.id, pid=os.getpid()).save(db=db)


def register_kinds() -> None:
    register_deadline_kind(DeadlineKind("test.gated", gated))
    register_deadline_kind(DeadlineKind("test.record", record))
    register_deadline_kind(DeadlineKind("test.shared", shared))
    register_deadline_kind(
        DeadlineKind(
            "test.broken", broken, max_attempts=3, retry_delay=timedelta(seconds=10)
        )
    )
    register_deadline_kind(DeadlineKind("test.victim", victim))


# ── Sweeper process ─────────────────────────────────────────────────────────


def worker_main() -> None:
    db = Database(DB_URL, max_size=8)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(db.connect())
    set_db(db)
    register_kinds()
    DeadlineSweeper(db, interval_seconds=0.05, batch=5).start()
    print("READY", flush=True)
    time.sleep(300)


# ── Test process ────────────────────────────────────────────────────────────

LOOP = asyncio.new_event_loop()


def run[T](coro) -> T:
    return LOOP.run_until_complete(coro)


def spawn(tag: str, *, hang: bool) -> subprocess.Popen[bytes]:
    LOGS.mkdir(exist_ok=True)
    out = (LOGS / f"test_deadlines_{tag}.log").open("wb")
    env = dict(os.environ)
    env["DEADLINE_TEST_HANG"] = "1" if hang else "0"
    return subprocess.Popen(
        [sys.executable, __file__, "--worker"],
        stdout=out,
        stderr=subprocess.STDOUT,
        env=env,
    )


def wait_until(pred, what: str, *procs: subprocess.Popen[bytes]) -> bool:
    """Poll ``pred`` (a callable) until true; a hang guard, not a bound. A
    sweeper process that exits ends the wait at once (its log names why)."""
    limit = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < limit:
        if pred():
            return True
        dead = [p.pid for p in procs if p.poll() is not None]
        if dead:
            check(f"waited for: {what}", False, f"sweeper {dead} exited")
            return False
        time.sleep(0.05)
    check(f"waited for: {what}", False, "never happened")
    return False


def stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


async def _row(kind: str, subject_id: int, seq: int = 0) -> Deadline:
    found = await Deadline.objects.filter(
        kind=kind, subject_id=subject_id, seq=seq
    ).first()
    assert found is not None, (kind, subject_id, seq)
    return found


async def _hits(deadline_id: int) -> list[DeadlineHit]:
    return await DeadlineHit.objects.filter(deadline_id=deadline_id).all()


async def _count_elsewhere(subject_id: int) -> int:
    """Count from a connection of its own (a fresh handle, no transaction)."""
    other = Database(DB_URL, max_size=1)
    await other.connect()
    try:
        return int(
            await other.query_val(
                "SELECT count(*) FROM hyper_deadlines WHERE subject_id = $1",
                subject_id,
            )
        )
    finally:
        await other.disconnect()


async def test_scheduling(db: Database) -> None:
    print("\n── Scheduling ──")
    subject = EntityRef("thing", 1)
    first = await schedule("test.record", subject, T0, db=db)
    second = await schedule("test.record", subject, T0 + timedelta(hours=1), db=db)
    row = await _row("test.record", 1)
    check(
        "one row per (kind, subject, seq): the second call is False, the row unchanged",
        first and not second and row.due_at == T0,
        repr(row),
    )
    try:
        await schedule("test.nope", subject, T0, db=db)
    except UnknownDeadlineKind:
        unknown = True
    else:
        unknown = False
    try:
        await schedule(
            "test.record", EntityRef("thing", 2), T0.replace(tzinfo=None), db=db
        )
    except ValueError:
        naive = True
    else:
        naive = False
    check("an unregistered kind and a naive instant are refused", unknown and naive)
    async with db.transaction():
        await schedule("test.record", EntityRef("thing", 3), T0, db=db)
        inside = await Deadline.objects.filter(subject_id=3).exists()
        seen_outside = await asyncio.create_task(_count_elsewhere(3))
    committed = await Deadline.objects.filter(subject_id=3).exists()
    try:
        async with db.transaction():
            await schedule("test.record", EntityRef("thing", 4), T0, db=db)
            raise LookupError("roll back")
    except LookupError:
        pass
    rolled = not await Deadline.objects.filter(subject_id=4).exists()
    check(
        "inside a transaction: visible to it, invisible outside until COMMIT, gone on ROLLBACK",
        inside and seen_outside == 0 and committed and rolled,
        f"{inside} {seen_outside} {committed} {rolled}",
    )


async def test_firing(db: Database) -> None:
    print("\n── Firing by the caller's clock ──")
    late = await run_due(at=T0 - timedelta(seconds=1), db=db)
    check("nothing fires before its due_at", late.handled == 0, repr(late))
    report = await run_due(at=T0 + timedelta(minutes=5), db=db)
    rows = [await _row("test.record", n) for n in (1, 3)]
    hits = [await _hits(r.id) for r in rows]
    check(
        "everything due by `at` fires, once, at that instant",
        report.fired == 2
        and all(r.state is DeadlineState.FIRED and r.attempts == 1 for r in rows)
        and all(r.fired_at == T0 + timedelta(minutes=5) for r in rows)
        and [len(h) for h in hits] == [1, 1],
        repr(rows),
    )
    check(
        "…and the lag is how long the oldest had been due",
        report.lag == timedelta(minutes=5),
    )
    again = await run_due(at=T0 + timedelta(days=1), db=db)
    check("a fired row does not fire again", again.fired == 0, repr(again))


async def test_failures(db: Database) -> None:
    print("\n── A handler that raises ──")
    subject = EntityRef("thing", 20)
    await schedule("test.broken", subject, T0, db=db)
    first = await run_due(at=T0, db=db)
    row = await _row("test.broken", 20)
    check(
        "its writes roll back, the attempt is recorded, the row due again after backoff",
        first.retried == 1
        and row.state is DeadlineState.QUEUED
        and row.attempts == 1
        and row.due_at == T0 + timedelta(seconds=10)
        and "broken 20" in row.last_error
        and await _hits(row.id) == [],
        repr(row),
    )
    await run_due(at=T0 + timedelta(seconds=10), db=db)
    second = await _row("test.broken", 20)
    check(
        "the backoff doubles",
        second.attempts == 2 and second.due_at == T0 + timedelta(seconds=30),
        repr(second),
    )
    check(
        "a retry moves due_at, never first_due_at; each attempt's handler is told both",
        second.first_due_at == T0
        and BROKEN_TOLD[-2:] == [(T0, T0), (T0 + timedelta(seconds=10), T0)],
        repr((second.first_due_at, BROKEN_TOLD)),
    )
    last = await run_due(at=T0 + timedelta(seconds=30), db=db)
    failed = await _row("test.broken", 20)
    check(
        "attempts spent: DEAD_LETTERED with the error, never dropped",
        last.dead_lettered == 1
        and failed.state is DeadlineState.DEAD_LETTERED
        and failed.attempts == 3
        and "RuntimeError" in failed.last_error,
        repr(failed),
    )
    stopped = EntityRef("thing", 21)
    await schedule("test.record", stopped, T0, seq=0, db=db)
    await schedule("test.record", stopped, T0, seq=1, db=db)
    gone = await cancel("test.record", stopped, seq=1, db=db)
    rest = await cancel("test.record", stopped, db=db)
    fired = await run_due(at=T0 + timedelta(days=2), db=db)
    check(
        "cancel stops pending rows (one seq, then the rest); none fires",
        gone == 1
        and rest == 1
        and fired.fired == 0
        and (await _row("test.record", 21, 1)).state is DeadlineState.CANCELLED,
    )
    with org_context(4242):
        await schedule("test.record", EntityRef("thing", 22), T0, db=db)
    await run_due(at=T0 + timedelta(days=2), db=db)
    hits = await _hits((await _row("test.record", 22)).id)
    check(
        "a row runs inside the tenant it was scheduled under",
        [h.tenant_id for h in hits] == [4242],
        repr(hits),
    )
    stored = await db.query_one(
        "SELECT tenant_kind, tenant_id, tenant_hierarchy, tenant_slug "
        "FROM hyper_deadlines WHERE id = $1",
        (await _row("test.record", 22)).id,
    )
    check(
        "the tenant is stored as its columns (kind, id, hierarchy, slug)",
        (stored["tenant_kind"], stored["tenant_id"]) == ("org", 4242)
        and list(stored["tenant_hierarchy"]) == []
        and stored["tenant_slug"] == "",
        repr(stored),
    )
    # One id, two id spaces: an organization's purge takes its own rows and
    # leaves a plain tenant's that happens to share the number.
    with org_context(4343) as org:
        await schedule(
            "test.record", EntityRef("thing", 24), T0 + timedelta(days=1), db=db
        )
    with tenant_context(4343):
        await schedule(
            "test.record", EntityRef("thing", 25), T0 + timedelta(days=1), db=db
        )
    purged = await delete_tenant_deadlines(org, db=db)
    left = await db.query_val(
        "SELECT count(*) FROM hyper_deadlines WHERE subject_id = ANY($1)", [24, 25]
    )
    check(
        "a tenant's purge matches kind and id: the organization's row goes, "
        "the plain tenant's with the same id stays",
        purged == 1 and left == 1,
        f"purged {purged}, left {left}",
    )
    await db.execute(
        "INSERT INTO hyper_deadlines (kind, subject_type, subject_id, seq, due_at, "
        "first_due_at, state, attempts, last_error, created_at, updated_at) VALUES "
        "('other.app', 'thing', 23, 0, $1, $1, 'queued', 0, '', $1, $1)",
        T0,
    )
    await run_due(at=T0 + timedelta(days=2), db=db)
    check(
        "a kind this process has not registered is never claimed",
        (await _row("other.app", 23)).state is DeadlineState.QUEUED,
    )


async def test_cancel_never_waits(db: Database) -> None:
    print("\n── Cancel never waits on a firing ──")
    subject = EntityRef("gated", 1)
    await schedule("test.gated", subject, T0, db=db)
    firing = asyncio.create_task(run_due(at=T0, db=db))
    await GATE_ENTERED.wait()
    # The fire holds the row; a cancel from another thread (its own
    # connection, as a request or another process would be) must answer
    # without waiting for it. On this thread it would share the fire's
    # connection — the platform gives each thread one.
    cancelled = await asyncio.to_thread(
        lambda: asyncio.run(cancel("test.gated", subject, db=db))
    )
    still_firing = not firing.done()
    GATE_RELEASE.set()
    report = await firing
    row = await _row("test.gated", 1)
    check(
        "a cancel during the fire answers at once (0: the row is not pending to it)",
        cancelled == 0 and still_firing,
        f"{cancelled} {still_firing}",
    )
    check(
        "…and the fire completes: the handler decides, once",
        report.fired == 1
        and row.state is DeadlineState.FIRED
        and len(await _hits(row.id)) == 1,
        repr(row),
    )


async def test_reschedule(db: Database) -> None:
    print("\n── Reschedule moves the pending row in place ──")
    subject = EntityRef("rearmed", 50)
    await reschedule("test.record", subject, T0, seq=1, db=db)
    fresh = await Deadline.objects.filter(subject_id=50).all()
    await reschedule("test.record", subject, T0 + timedelta(hours=1), seq=2, db=db)
    await reschedule("test.record", subject, T0 + timedelta(hours=2), seq=3, db=db)
    moved = await Deadline.objects.filter(subject_id=50).all()
    check(
        "none pending: scheduled; then each move is the same row, its seq, due "
        "and first due instant moved — no cancelled row left behind",
        [(d.seq, d.due_at) for d in fresh] == [(1, T0)]
        and [(d.id, d.seq, d.state, d.due_at, d.first_due_at) for d in moved]
        == [
            (
                fresh[0].id,
                3,
                DeadlineState.QUEUED,
                T0 + timedelta(hours=2),
                T0 + timedelta(hours=2),
            )
        ],
        repr(moved),
    )
    gated = EntityRef("gated", 51)
    await schedule("test.gated", gated, T0, seq=1, db=db)
    GATE_ENTERED.clear()
    GATE_RELEASE.clear()
    firing = asyncio.create_task(run_due(at=T0, db=db))
    await GATE_ENTERED.wait()
    await asyncio.to_thread(
        lambda: asyncio.run(
            reschedule("test.gated", gated, T0 + timedelta(hours=1), seq=2, db=db)
        )
    )
    still_firing = not firing.done()
    GATE_RELEASE.set()
    await firing
    rows = await Deadline.objects.filter(subject_id=51).order_by("seq").all()
    check(
        "a row being fired is skipped, never waited on: the fire completes and "
        "the next deadline is scheduled beside it",
        still_firing
        and [(d.seq, d.state) for d in rows]
        == [(1, DeadlineState.FIRED), (2, DeadlineState.QUEUED)],
        repr([(d.seq, d.state) for d in rows]),
    )
    # Nothing of this test is left pending for the sweeps that follow.
    await cancel("test.record", subject, db=db)
    await cancel("test.gated", gated, db=db)


async def test_failing_sweeps(db: Database) -> None:
    print("\n── A sweeper whose every sweep fails is not running ──")
    # A schema with no deadline table: every sweep raises.
    broken = Database(DB_URL, search_path="no_such_schema_for_deadlines", max_size=2)
    await broken.connect()
    clock = HeldClock()
    sweeper = DeadlineSweeper(
        broken, interval_seconds=0.05, stale_seconds=0.3, clock=clock
    )
    sweeper.start()
    try:
        # Held: readiness follows sweeps, never this host's speed between
        # start() and the read. No sweep against the broken schema succeeds,
        # so once stale_after() has passed on the held clock it is not running.
        started = sweeper.is_running()
        # Past the window, not onto it: 100.0 + 0.3 - 100.0 is 0.2999...
        clock.advance(2 * sweeper.stale_after())
        stopped_reporting = not sweeper.is_running()
    finally:
        sweeper.stop()
        await broken.disconnect()
    check(
        "true from the start; false once its sweeps have failed past stale_after",
        started and stopped_reporting,
        f"started={started} stopped_reporting={stopped_reporting} "
        f"stale_after={sweeper.stale_after()}",
    )


def test_two_processes(db: Database) -> None:
    print("\n── Two sweeper processes, one table ──")
    base = utc_now() - timedelta(seconds=1)
    shutil.rmtree(SHARED_MARKERS, ignore_errors=True)
    SHARED_MARKERS.mkdir(parents=True)
    for n in range(SHARED_COUNT):
        run(schedule("test.shared", EntityRef("shared", n), base, db=db))
    a = spawn("a", hang=False)
    b = spawn("b", hang=False)
    try:

        async def settled() -> bool:
            return (
                await Deadline.objects.filter(
                    subject_type="shared", state=DeadlineState.FIRED
                ).count()
                == SHARED_COUNT
            )

        wait_until(lambda: run(settled()), f"all {SHARED_COUNT} fired", a, b)
    finally:
        stop(a)
        stop(b)
    rows = run(
        db.query(
            "SELECT d.subject_id, count(h.id) AS n FROM hyper_deadlines d "
            "LEFT JOIN test_deadline_hits h ON h.deadline_id = d.id "
            "WHERE d.subject_type = 'shared' GROUP BY d.subject_id"
        )
    )
    check(
        f"each of {SHARED_COUNT} deadlines fired exactly once",
        len(rows) == SHARED_COUNT and all(r["n"] == 1 for r in rows),
        repr([r for r in rows if r["n"] != 1]),
    )
    pids = run(
        db.query(
            "SELECT DISTINCT h.pid FROM test_deadline_hits h JOIN hyper_deadlines d "
            "ON d.id = h.deadline_id WHERE d.subject_type = 'shared'"
        )
    )
    check(
        "both processes fired some: each fired past the batch the other held locked",
        {r["pid"] for r in pids} == {a.pid, b.pid},
        repr(pids),
    )


def test_killed_mid_fire(db: Database) -> None:
    print("\n── A sweeper killed mid-fire ──")
    MARKER.unlink(missing_ok=True)
    run(
        schedule(
            "test.victim",
            EntityRef("victim", VICTIM_ID),
            utc_now() - timedelta(seconds=1),
            db=db,
        )
    )
    a = spawn("killed", hang=True)
    b: subprocess.Popen[bytes] | None = None
    try:
        if not wait_until(MARKER.exists, "the victim's handler is running in A", a):
            return
        a.kill()
        a.wait()
        b = spawn("survivor", hang=False)

        async def fired() -> bool:
            row = await _row("test.victim", VICTIM_ID)
            return row.state is DeadlineState.FIRED

        assert b is not None
        wait_until(lambda: run(fired()), "the victim fired in B", b)
    finally:
        stop(a)
        if b is not None:
            stop(b)
    row = run(_row("test.victim", VICTIM_ID))
    hits = run(_hits(row.id))
    check(
        "the killed fire left nothing: one effect, by the survivor, one attempt",
        [h.pid for h in hits] == [b.pid if b is not None else -1] and row.attempts == 1,
        repr((row, hits)),
    )
    MARKER.unlink(missing_ok=True)


def main() -> bool:
    db = Database(DB_URL, max_size=8)
    run(db.connect())
    set_db(db)
    register_kinds()
    run(create_table_for_model(Deadline, db=db, drop=True))
    run(create_table_for_model(DeadlineHit, db=db, drop=True))
    run(test_scheduling(db))
    run(test_firing(db))
    run(test_failures(db))
    run(test_cancel_never_waits(db))
    run(test_reschedule(db))
    run(test_failing_sweeps(db))
    test_two_processes(db)
    test_killed_mid_fire(db)
    return finish()


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker_main()
    else:
        run_main(main)
