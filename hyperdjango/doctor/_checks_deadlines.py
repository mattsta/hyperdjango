"""Doctor checks: is the deadline ledger firing (``hyperdjango.deadlines``)?

* ``dead_letters`` — deadlines whose handler raised on every attempt its kind
  allows (state DEAD_LETTERED): the action they stood for never happened. WARN with
  the count and a sample. Retention deletes them ``KEEP_SETTLED`` (7 days)
  after they were dead-lettered; ``hyper deadlines dead-letters retry`` re-arms them.
* ``lag`` — how far behind the sweep is: the oldest queued deadline that is
  due. WARN past ``DEADLINE_LAG_WARN_SECONDS``: no ``DeadlineSweeper`` is
  running against this database, or it cannot keep up.

Every kind is covered, not only one application's (HyperPager's own
``pager/deadlines`` check reads its ``pager.`` kinds). A database without the
table is an application that schedules no deadlines: both checks SKIP.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.deadlines import Deadline
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)

CATEGORY = "deadlines"
_TABLE = Deadline._meta.table
#: Rows named in a finding's detail; the count says how many there are.
_MAX_LISTED = 5


@dataclass(frozen=True, slots=True)
class _Facts:
    error: str = ""
    dead_lettered: int = 0
    sample: tuple[str, ...] = ()
    queued_due: int = 0
    lag_seconds: float = 0.0
    oldest: str = ""


# The table is named from the model; every value is bound. "Due" is judged on
# the PLATFORM's clock ($1, utc_now()), the clock run_due fires by and every
# due_at is written on -- never the database's now(), which a host skewed from
# it (or a test that moved the platform's clock) does not share.
_DEAD_LETTERED = f"FROM {_TABLE} WHERE state = 'dead_lettered'"  # noqa: S608
_DUE = f"FROM {_TABLE} WHERE state = 'queued' AND due_at <= $1::timestamptz"  # noqa: S608


async def _read(db: Database) -> _Facts:
    present = await db.query_val("SELECT to_regclass($1) IS NOT NULL", _TABLE)
    if not present:
        return _Facts(error="No deadline table in this database")
    dead_lettered = int(await db.query_val(f"SELECT count(*) {_DEAD_LETTERED}") or 0)
    rows = (
        await db.query(
            f"SELECT id, kind, subject_type, subject_id, seq, attempts, last_error "
            f"{_DEAD_LETTERED} ORDER BY updated_at DESC, id DESC LIMIT $1",
            _MAX_LISTED,
        )
        if dead_lettered
        else []
    )
    due = await db.query_one(
        f"SELECT count(*) AS n, extract(epoch FROM $1::timestamptz - min(due_at)) AS lag, "
        f"(array_agg(kind ORDER BY due_at, id))[1] AS oldest {_DUE}",
        utc_now(),
    )
    return _Facts(
        dead_lettered=dead_lettered,
        sample=tuple(
            f"deadline {r['id']} {r['kind']} {r['subject_type']}:{r['subject_id']} "
            f"seq {r['seq']} after {r['attempts']} attempt(s): "
            f"{str(r['last_error'])[:80]}"
            for r in rows
        ),
        queued_due=int(due["n"] or 0) if due is not None else 0,
        lag_seconds=float(due["lag"] or 0.0) if due is not None else 0.0,
        oldest=str(due["oldest"] or "") if due is not None else "",
    )


async def _gather(database_url: str) -> _Facts:
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await _read(db)
    finally:
        await db.disconnect()


def _facts(ctx: DoctorContext) -> _Facts:
    if ctx.skip_db or not ctx.database_url:
        return _Facts(
            error="Database checks skipped" if ctx.skip_db else "No DATABASE_URL set"
        )
    try:
        return asyncio.run(_gather(ctx.database_url))
    # blind-except: a database the doctor cannot read reports SKIP with the reason; the database category already reports connectivity itself.
    except Exception as e:
        return _Facts(error=f"{type(e).__name__}: {e}")


def _skip(name: str, facts: _Facts) -> CheckResult:
    return CheckResult(
        name=name, category=CATEGORY, status=CheckStatus.SKIP, message=facts.error
    )


@doctor_check(CATEGORY, "dead_letters", order=10)
def check_dead_letters(ctx: DoctorContext) -> list[CheckResult]:
    """Deadlines whose handler failed on every attempt its kind allows
    (DEAD_LETTERED), of every kind: the action each stood for never happened. WARN
    with the count and the newest few; retry them with ``hyper deadlines
    dead-letters retry`` once the cause is fixed (retention deletes them 7
    days after they were dead-lettered)."""
    facts = _facts(ctx)
    if facts.error:
        return [_skip("dead_letters", facts)]
    if not facts.dead_lettered:
        return [
            CheckResult(
                name="dead_letters",
                category=CATEGORY,
                status=CheckStatus.PASS,
                message="No deadline is dead-lettered",
            )
        ]
    return [
        CheckResult(
            name="dead_letters",
            category=CATEGORY,
            status=CheckStatus.WARN,
            message=f"{facts.dead_lettered} deadline(s) dead-lettered: their handlers never ran to completion",
            detail="; ".join(facts.sample),
            hint="Fix what the handler raised (its last_error), then re-arm them: "
            "`hyper deadlines dead-letters list`, `hyper deadlines dead-letters "
            "retry ID…|--kind K|--all`",
            metric_value=str(facts.dead_lettered),
        )
    ]


@doctor_check(CATEGORY, "lag", order=20)
def check_lag(ctx: DoctorContext) -> list[CheckResult]:
    """How far behind the deadline sweep is: the age of the oldest queued
    deadline that is due. WARN past ``DEADLINE_LAG_WARN_SECONDS``: no
    ``DeadlineSweeper`` runs against this database, or it cannot keep up --
    every due action (an escalation step, a timeout) is late by that much."""
    facts = _facts(ctx)
    if facts.error:
        return [_skip("lag", facts)]
    bound = float(get_setting("DEADLINE_LAG_WARN_SECONDS"))
    shown = f"{facts.lag_seconds:.0f}s"
    if facts.queued_due and facts.lag_seconds > bound:
        return [
            CheckResult(
                name="lag",
                category=CATEGORY,
                status=CheckStatus.WARN,
                message=f"{facts.queued_due} due deadline(s) not fired; the oldest "
                f"({facts.oldest}) is {shown} late",
                hint="Is a DeadlineSweeper running against this database (an "
                "application's readiness reports `deadline_sweeper`)? A sweeper "
                f"that cannot keep up fires late too. Threshold: "
                f"DEADLINE_LAG_WARN_SECONDS={bound:g}",
                metric_value=shown,
            )
        ]
    return [
        CheckResult(
            name="lag",
            category=CATEGORY,
            status=CheckStatus.PASS,
            message=(
                f"{facts.queued_due} due deadline(s), the oldest {shown} late"
                if facts.queued_due
                else "No due deadline is waiting"
            ),
            metric_value=shown,
        )
    ]
