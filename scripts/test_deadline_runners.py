#!/usr/bin/env python3
"""One runner per deadline kind: the sweeper and the jobs monitor share a ledger.

A process that runs a ``DeadlineSweeper`` beside a job queue's housekeeping
(HyperPager: one sweeper, three ``JobQueue``s on ``app.db``) has two loops over
one ``hyper_deadlines`` table. Each kind names its ONE runner
(``DeadlineKind.runner``) and ``run_due`` claims only the kinds of the runner it
is called for. This proves, over a real database:

* the engine's kinds (``jobs.sla``, ``jobs.run_timeout``,
  ``jobs.asset_freshness``) are declared to the monitor's runner and an
  application's kind to the sweeper's, by ``registered_kinds``;
* the monitor's cycle sweep (``sweep_run_deadlines``) fires only its runner's
  rows, leaving the application's queued; the sweeper's ``run_due`` fires only
  the application's;
* both loops sweeping at once, many times over, fire every row exactly once:
  one database effect per ``(kind, subject, seq)``, each by its own runner;
* a handler that raises on its first attempt and succeeds on the retry leaves
  one effect (the failed attempt's write rolled back with its savepoint);
* a kind that names no runner is refused at declaration.

Measured peak RSS: 190 MB.

# hyper-test: db_isolated
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.database import Database, set_db
from hyperdjango.deadlines import (
    SWEEPER_RUNNER,
    Deadline,
    DeadlineKind,
    DeadlineState,
    Due,
    register_deadline_kind,
    registered_kinds,
    run_due,
    schedule,
)
from hyperdjango.jobs.asset_store import FRESHNESS_KIND
from hyperdjango.jobs.db import DEADLINE_RUNNER
from hyperdjango.jobs.monitor import sweep_run_deadlines
from hyperdjango.jobs.run_policies import RUN_TIMEOUT_KIND, SLA_KIND
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as ModelField
from hyperdjango.models import Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
APP_KIND = "test.app"
ENGINE_KIND = "test.engine"
FLAKY_KIND = "test.flaky"
#: Rows per runner in the concurrent round: several batches each, so the two
#: loops overlap on the table for many claims.
ROWS = 60
#: Sweeps of each runner started at once in the concurrent round.
SWEEPS = 4


class RunnerHit(TimestampMixin, Model):
    """One effect of one firing, tagged with the kind that fired it."""

    class Meta:
        table = "test_deadline_runner_hits"

    id: int = ModelField(primary_key=True, auto=True)
    kind: str = ModelField()
    subject_id: int = ModelField()
    seq: int = ModelField()


async def record(due: Due, db: Database) -> None:
    await RunnerHit(kind=due.kind, subject_id=due.subject.id, seq=due.seq).save(db=db)


async def flaky(due: Due, db: Database) -> None:
    """Writes its effect, then fails its first attempt."""
    await RunnerHit(kind=due.kind, subject_id=due.subject.id, seq=due.seq).save(db=db)
    if due.attempts == 0:
        raise RuntimeError("first attempt fails")


LOOP = asyncio.new_event_loop()


def run[T](coro) -> T:
    return LOOP.run_until_complete(coro)


async def _hits(kind: str) -> list[RunnerHit]:
    return await RunnerHit.objects.filter(kind=kind).all()


async def _queued(kind: str) -> int:
    return await Deadline.objects.filter(kind=kind, state=DeadlineState.QUEUED).count()


async def test_declared_runners() -> None:
    sweeper = registered_kinds(SWEEPER_RUNNER)
    engine = registered_kinds(DEADLINE_RUNNER)
    check(
        "the engine's kinds are its monitor's runner's",
        {SLA_KIND, RUN_TIMEOUT_KIND, FRESHNESS_KIND, ENGINE_KIND} <= set(engine),
        repr(engine),
    )
    check(
        "an application's kind is the sweeper's, and no kind has two runners",
        APP_KIND in sweeper and not set(sweeper) & set(engine),
        repr((sweeper, engine)),
    )
    try:
        DeadlineKind("test.nobody", record, runner="")
        refused = False
    except ValueError:
        refused = True
    check("a kind that names no runner is refused", refused)


async def test_each_runner_fires_its_own(db: Database) -> None:
    for n in range(3):
        await schedule(APP_KIND, EntityRef("thing", n), T0, seq=0, db=db)
        await schedule(ENGINE_KIND, EntityRef("thing", n), T0, seq=0, db=db)
    handled = await sweep_run_deadlines(db)
    check(
        "the monitor's sweep fires only its runner's rows",
        handled == 3
        and len(await _hits(ENGINE_KIND)) == 3
        and not await _hits(APP_KIND)
        and await _queued(APP_KIND) == 3,
        repr(handled),
    )
    report = await run_due(db=db)
    check(
        "the sweeper's run_due fires only the application's rows",
        report.fired == 3
        and len(await _hits(APP_KIND)) == 3
        and len(await _hits(ENGINE_KIND)) == 3,
        repr(report),
    )


async def test_both_at_once(db: Database) -> None:
    for n in range(100, 100 + ROWS):
        await schedule(APP_KIND, EntityRef("thing", n), T0, seq=1, db=db)
        await schedule(ENGINE_KIND, EntityRef("thing", n), T0, seq=1, db=db)
    at = T0 + timedelta(minutes=1)

    async def drain_sweeper() -> int:
        fired = 0
        while (report := await run_due(at=at, limit=5, db=db)).handled:
            fired += report.fired
        return fired

    async def drain_monitor() -> int:
        fired = 0
        while (
            report := await run_due(at=at, limit=5, runner=DEADLINE_RUNNER, db=db)
        ).handled:
            fired += report.fired
        return fired

    fired = await asyncio.gather(
        *(drain_sweeper() for _ in range(SWEEPS)),
        *(drain_monitor() for _ in range(SWEEPS)),
    )
    sweeper_fired, monitor_fired = sum(fired[:SWEEPS]), sum(fired[SWEEPS:])
    for kind in (APP_KIND, ENGINE_KIND):
        keys = [(h.subject_id, h.seq) for h in await _hits(kind) if h.subject_id >= 100]
        check(
            f"{kind}: every row fired, each exactly once",
            len(keys) == ROWS and len(set(keys)) == ROWS and not await _queued(kind),
            f"{len(keys)} effects, {len(set(keys))} distinct",
        )
    check(
        "each runner fired exactly its own rows",
        sweeper_fired == ROWS and monitor_fired == ROWS,
        repr((sweeper_fired, monitor_fired)),
    )


async def test_retry_is_one_effect(db: Database) -> None:
    await schedule(FLAKY_KIND, EntityRef("thing", 7), T0, seq=0, db=db)
    first = await run_due(at=T0, db=db)
    second = await run_due(at=T0 + timedelta(hours=1), db=db)
    hits = await _hits(FLAKY_KIND)
    check(
        "a failed attempt then a fired retry leave one effect",
        first.retried == 1 and second.fired == 1 and len(hits) == 1,
        repr((first, second, len(hits))),
    )


def main() -> bool:
    db = Database(DB_URL, max_size=16)
    run(db.connect())
    set_db(db)
    register_deadline_kind(DeadlineKind(APP_KIND, record))
    register_deadline_kind(DeadlineKind(ENGINE_KIND, record, runner=DEADLINE_RUNNER))
    register_deadline_kind(
        DeadlineKind(FLAKY_KIND, flaky, retry_delay=timedelta(seconds=1))
    )
    run(create_table_for_model(Deadline, db=db, drop=True))
    run(create_table_for_model(RunnerHit, db=db, drop=True))
    run(test_declared_runners())
    run(test_each_runner_fires_its_own(db))
    run(test_both_at_once(db))
    run(test_retry_is_one_effect(db))
    return finish()


if __name__ == "__main__":
    run_main(main)
