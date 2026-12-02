"""Doctor checks: are change records reaching the hub?

A subscriber that stops hearing about changes notices late, if at all — it
simply reads stale state. The producer knows at once: every record not yet
posted is a row of ``hyper_changefeed_records``. These checks read it:

* ``dead_letters`` — records the hub refused for good (a bad token, a subject
  outside the producer's grant). WARN with the count and a sample; fix the
  grant, then ``hyper changefeed dead-letters retry --all``
  (``hyperdjango.changefeed.ChangeFeedDeadLetters``).
* ``backlog`` — the oldest queued record has waited longer than
  ``CHANGEFEED_BACKLOG_WARN_SECONDS``: the hub is down or answering 5xx, or
  no queue worker is draining (the queue given to ``install_changefeed`` was
  never started). WARN with its age and last error.

A database without the table is an application that does not publish: both
checks report SKIP with that reason. Each question is one bounded query.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.changefeed import ChangeRecord
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)

CATEGORY = "changefeed"
_RECORDS = ChangeRecord._meta.table
#: Rows named in a finding's detail; the count says how many there are.
_MAX_LISTED = 5


@dataclass(frozen=True, slots=True)
class _Facts:
    error: str = ""
    installed: bool = False
    dead_lettered: int = 0
    dead_lettered_sample: tuple[str, ...] = ()
    backlog: int = 0
    oldest_age_seconds: float = 0.0
    oldest_error: str = ""


async def _read(db: Database, warn_after: float) -> _Facts:
    present = await db.query_val("SELECT to_regclass($1) IS NOT NULL", _RECORDS)
    if not present:
        return _Facts(error="No change feed table in this database")
    dead_lettered = int(
        await db.query_val(
            f"SELECT count(*) FROM {_RECORDS} WHERE state = 'dead_lettered'"  # noqa: S608 — table from the model
        )
        or 0
    )
    sample: tuple[str, ...] = ()
    if dead_lettered:
        rows = await db.query(
            f"SELECT id, subject, kind, last_error FROM {_RECORDS} "  # noqa: S608 — table from the model
            "WHERE state = 'dead_lettered' ORDER BY id LIMIT $1",
            _MAX_LISTED,
        )
        sample = tuple(
            f"record {r['id']} {r['subject']} {r['kind']}: {str(r['last_error'])[:80]}"
            for r in rows
        )
    stalled = await db.query(
        f"SELECT count(*) OVER () AS stalled, "  # noqa: S608 — table from the model
        "extract(epoch FROM $2::timestamptz - created_at) AS age, last_error "
        f"FROM {_RECORDS} WHERE state = 'queued' "
        "AND created_at < $2::timestamptz - make_interval(secs => $1) "
        "ORDER BY id LIMIT 1",
        warn_after,
        # created_at is stamped by save() on the platform clock: measure the
        # backlog's age from it, never the database's now().
        utc_now(),
    )
    if not stalled:
        return _Facts(
            installed=True, dead_lettered=dead_lettered, dead_lettered_sample=sample
        )
    head = stalled[0]
    return _Facts(
        installed=True,
        dead_lettered=dead_lettered,
        dead_lettered_sample=sample,
        backlog=int(head["stalled"]),
        oldest_age_seconds=float(head["age"]),
        oldest_error=str(head["last_error"]),
    )


async def _gather(database_url: str, warn_after: float) -> _Facts:
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await _read(db, warn_after)
    finally:
        await db.disconnect()


def _facts(ctx: DoctorContext) -> _Facts:
    if ctx.skip_db or not ctx.database_url:
        return _Facts(
            error="Database checks skipped" if ctx.skip_db else "No DATABASE_URL set"
        )
    warn_after = float(get_setting("CHANGEFEED_BACKLOG_WARN_SECONDS"))
    try:
        return asyncio.run(_gather(ctx.database_url, warn_after))
    # blind-except: a database the doctor cannot read reports SKIP with the reason; the database category already reports connectivity itself.
    except Exception as e:
        return _Facts(error=f"{type(e).__name__}: {e}")


def _result(
    name: str,
    status: CheckStatus,
    message: str,
    *,
    detail: str = "",
    hint: str = "",
    count: int | None = None,
) -> CheckResult:
    return CheckResult(
        name=name,
        category=CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
        metric_value="" if count is None else str(count),
    )


@doctor_check(CATEGORY, "records", order=10)
def check_changefeed_records(ctx: DoctorContext) -> list[CheckResult]:
    """Dead-lettered records and a stalled backlog, from one connection."""
    facts = _facts(ctx)
    if not facts.installed:
        reason = facts.error or "No change feed table in this database"
        return [
            _result("dead_letters", CheckStatus.SKIP, reason),
            _result("backlog", CheckStatus.SKIP, reason),
        ]
    results: list[CheckResult] = []
    if facts.dead_lettered:
        results.append(
            _result(
                "dead_letters",
                CheckStatus.WARN,
                f"{facts.dead_lettered} change record(s) were refused by the hub and "
                "are dead-lettered — their subscribers never heard of those changes",
                detail="; ".join(facts.dead_lettered_sample),
                hint="Fix the producer's hub grant or token, then: hyper "
                "changefeed dead-letters retry --all (or "
                "hyperdjango.changefeed.ChangeFeedDeadLetters(db).retry)",
                count=facts.dead_lettered,
            )
        )
    else:
        results.append(
            _result(
                "dead_letters",
                CheckStatus.PASS,
                "No dead-lettered change records",
                count=0,
            )
        )
    if facts.backlog:
        results.append(
            _result(
                "backlog",
                CheckStatus.WARN,
                f"{facts.backlog} change record(s) waiting more than "
                f"{get_setting('CHANGEFEED_BACKLOG_WARN_SECONDS')} s; the oldest "
                f"for {facts.oldest_age_seconds:.0f} s",
                detail=facts.oldest_error[:200],
                hint="The hub is unreachable or failing (see the error), or the "
                "queue given to install_changefeed is not running",
                count=facts.backlog,
            )
        )
    else:
        results.append(
            _result(
                "backlog", CheckStatus.PASS, "The change feed is keeping up", count=0
            )
        )
    return results
