"""The platform's own expiring tables are swept by the one retention sweeper.

# hyper-test: db_isolated

What was wrong. The platform's tables of expiring rows each carried their own
``cleanup()`` — ``SecurityLog.cleanup(days=)``, ``DatabaseSessionStore.cleanup()``,
the rate-limit and idempotency backends' own ``DELETE … WHERE expires_at``.
None of them was ever scheduled by the platform: the security log and the
session table grew for as long as the application ran unless the application
wrote a job for each, and each such job deleted a whole backlog in one
statement. ``Meta.retention`` and the one sweeper existed for service tables,
but ``Retention`` could not even state "a row ends at its ``expires_at``" —
a zero window was refused — so a session, a counter row or an idempotency key
had no way to declare its lifetime.

What the platform does now. ``Retention.at_expiry("expires_at")`` states that
a row ends at a moment it carries; a zero window on a creation timestamp is
still refused. ``hyper_security_log`` keeps an event ``SECURITY_LOG_RETENTION_DAYS``
past its timestamp, read at every pass; ``hyper_sessions``,
``hyper_rate_limits``, ``hyper_idempotency_keys`` and ``hyper_cache`` expire
at their ``expires_at``. ``retention.expire(model)`` is one table's pass,
now; the stores' remaining purge verbs run it. A declared table this database
does not have is passed over by the sweep without a warning.

What this proves, against a live database: one sweep deletes exactly the
security events older than the configured window and keeps the rest, and a
changed setting is honoured at the next pass; an expired session goes, a live
one and one with no expiry stay; the rate-limit backend's cleanup removes only
expired counter rows; the retention declarations are the ones stated above;
``Retention(keep=0)`` is refused and ``Retention.at_expiry`` accepts zero but
not a negative grace; ``expire`` of a model with no declaration is refused by
name; a sweep over a registered table this database lacks reports nothing
for it and raises nothing.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.db_sessions import HyperSession
from hyperdjango.auth.user import User
from hyperdjango.database import Database, set_db
from hyperdjango.idempotency.database import IdempotencyRecord
from hyperdjango.models import create_table_for_model
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.ratelimit import DatabaseRateLimitBackend, RateLimitCounter
from hyperdjango.retention import Retention, expire, retained_models, sweep_retention
from hyperdjango.security import SecurityEvent, SecurityLog, SecurityLogEntry
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()


def _ago(**delta: int) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def _declarations() -> None:
    declared = retained_models()
    security_rules = declared.get("hyper_security_log", ())
    security = security_rules[0] if len(security_rules) == 1 else None
    check(
        "the security log keeps events past their timestamp",
        security is not None
        and security.field == "timestamp"
        and not security.expiry
        and callable(security.keep),
        repr(security),
    )
    for table in (
        "hyper_sessions",
        "hyper_rate_limits",
        "hyper_idempotency_keys",
        "hyper_cache",
    ):
        rules = declared.get(table, ())
        rule = rules[0] if len(rules) == 1 else None
        check(
            f"{table} expires at its expires_at",
            rule is not None
            and rule.expiry
            and rule.field == "expires_at"
            and rule.keep == timedelta(0),
            repr(rule),
        )

    try:
        Retention(keep=timedelta(0))
        refused = False
    except ValueError:
        refused = True
    check("a zero window on a creation timestamp is refused", refused)
    check(
        "an expiry declaration accepts a zero grace",
        Retention.at_expiry("expires_at").keep == timedelta(0),
    )
    try:
        Retention.at_expiry("expires_at", grace=timedelta(seconds=-1))
        refused = False
    except ValueError:
        refused = True
    check("a negative grace is refused", refused)


async def _security_log(db: Database) -> None:
    log = SecurityLog(db)
    for user_id in (1, 2, 3):
        await log.log(SecurityEvent.LOGIN_FAILED, user_id=user_id)
    await db.execute(
        "UPDATE hyper_security_log SET timestamp = $1 WHERE user_id = 1", _ago(days=100)
    )
    await db.execute(
        "UPDATE hyper_security_log SET timestamp = $1 WHERE user_id = 2", _ago(days=40)
    )
    first = await sweep_retention(db=db)
    left = sorted(e["user_id"] for e in await log.get_recent())
    check(
        "the default 90-day window deletes only the 100-day-old event",
        first.deleted.get("hyper_security_log") == 1 and left == [2, 3],
        f"{first.deleted} left={left}",
    )
    with override_setting("SECURITY_LOG_RETENTION_DAYS", 30):
        second = await sweep_retention(db=db)
    left = sorted(e["user_id"] for e in await log.get_recent())
    check(
        "a changed window is read at the next pass",
        second.deleted.get("hyper_security_log") == 1 and left == [3],
        f"{second.deleted} left={left}",
    )


async def _sessions(db: Database) -> None:
    await HyperSession(session_id="expired", expires_at=_ago(seconds=5)).save()
    await HyperSession(
        session_id="live", expires_at=datetime.now(UTC) + timedelta(hours=1)
    ).save()
    await HyperSession(session_id="forever", expires_at=None).save()
    removed = await expire(HyperSession, db=db)
    kept = sorted(s.session_id for s in await HyperSession.objects.all())
    check(
        "an expired session goes; a live one and one with no expiry stay",
        removed == 1 and kept == ["forever", "live"],
        f"removed={removed} kept={kept}",
    )


async def _rate_limits(db: Database) -> None:
    await db.execute(
        "INSERT INTO hyper_rate_limits (key, window_start, count, expires_at) "
        "VALUES ('gone', $1, 1, $2), ('kept', $1, 1, $3)",
        _ago(minutes=10),
        _ago(minutes=5),
        datetime.now(UTC) + timedelta(minutes=5),
    )
    await DatabaseRateLimitBackend(db).cleanup()
    keys = sorted(r.key for r in await RateLimitCounter.objects.all())
    check(
        "the limiter's cleanup removes only expired rows", keys == ["kept"], f"{keys}"
    )


async def _refusals(db: Database) -> None:
    try:
        await expire(User, db=db)
        refused = ""
    except TypeError as err:
        refused = str(err)
    check(
        "expire of a model with no declaration is refused by name",
        "User" in refused and "Meta.retention" in refused,
        refused,
    )
    await db.execute("DROP TABLE IF EXISTS hyper_idempotency_keys")
    result = await sweep_retention(db=db)
    check(
        "a registered table this database lacks is passed over",
        "hyper_idempotency_keys" not in result.deleted
        and "hyper_idempotency_keys" not in result.unfinished,
        repr(result),
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        for model in (
            SecurityLogEntry,
            HyperSession,
            RateLimitCounter,
            IdempotencyRecord,
            DatabaseCacheEntry,
        ):
            await create_table_for_model(model, db=db, drop=True)
        _declarations()
        await _security_log(db)
        await _sessions(db)
        await _rate_limits(db)
        await _refusals(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
