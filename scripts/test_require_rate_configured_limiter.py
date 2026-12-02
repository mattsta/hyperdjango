"""Per-action rate limits count in the configured limiter, one budget per account.

# hyper-test: db_isolated

What was wrong. HyperNews limited sixteen actions (votes, submissions,
comments, reports, awards, pins, ...) through a module-global
``InMemoryRateLimitBackend`` it built for itself. Its counts lived in the
process that served the request, so a site running N server processes
admitted N times every limit, whatever limiter the deployment configured —
and the doctor, which reports process-local rate limiters, never saw this
one, because it was never installed as the process's authority. The key was
built from whatever id the handler had at hand: the submit route counted by
member id and the forum submit route by user id, so one account had two
submit budgets, and member 7 and user 7 (two different people) shared one.

What the platform does now. ``RATE_LIMIT_BACKEND`` ("memory" or "database")
configures the process's one action limiter, ``ratelimit.rate_limiter()``,
installed as its rate-limit authority. ``Require.rate(action, limit,
window=)`` is a guard requirement that counts the caller's use of
``action`` in it — keyed by the signed-in account (else the client address)
through ``action_key`` — and refuses with 429 and ``Retry-After``.

What this proves, against a live database with ``RATE_LIMIT_BACKEND`` set to
"database": the configured limiter is the database backend; a requirement
admits exactly ``limit`` uses and refuses the next with a 429 denial carrying
the reset as ``Retry-After``; the refusal still holds after the process's
limiter is rebuilt from settings (another process, reading the same rows),
which an in-process count cannot do; two requirements naming the same action
spend one budget; another account, and an anonymous caller keyed by address,
have their own; and an empty action or a limit or window below one is refused
at declaration.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require
from hyperdjango.guard.types import DenyReason, GuardContext, GuardDenial
from hyperdjango.models import create_table_for_model
from hyperdjango.ratelimit import (
    DatabaseRateLimitBackend,
    RateLimitCounter,
    rate_limiter,
    set_rate_limiter,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()


@dataclass(frozen=True, slots=True)
class _Caller:
    id: int | None
    username: str
    is_authenticated: bool


@dataclass(frozen=True, slots=True)
class _Request:
    user: _Caller | None
    client_ip: str


ADA = _Request(_Caller(7, "ada", True), "10.0.0.1")
GRACE = _Request(_Caller(8, "grace", True), "10.0.0.1")
ANON_A = _Request(None, "10.0.0.2")
ANON_B = _Request(None, "10.0.0.3")


async def _decide(requirement, request: _Request) -> GuardDenial | None:
    return await requirement.evaluate_fn(request, GuardContext())


async def _limits() -> None:
    check(
        "the configured limiter counts in the database",
        isinstance(rate_limiter(), DatabaseRateLimitBackend),
        type(rate_limiter()).__name__,
    )
    submit = Require.rate("submit", 3, window_seconds=60)
    forum_submit = Require.rate("submit", 3, window_seconds=60)
    first = [await _decide(submit, ADA) for _ in range(2)]
    first.append(await _decide(forum_submit, ADA))
    check(
        "the limit's uses are admitted, across routes naming the action",
        first == [None, None, None],
        repr(first),
    )
    refused = await _decide(submit, ADA)
    check(
        "the next use is refused as rate limited",
        refused is not None
        and refused.reason is DenyReason.RATE_LIMITED
        and refused.effective_status == 429,
        repr(refused),
    )
    check(
        "with the reset as Retry-After",
        refused is not None and refused.retry_after == 60,
        repr(refused),
    )

    set_rate_limiter(None)
    again = await _decide(forum_submit, ADA)
    check(
        "a limiter rebuilt from settings (another process) still refuses",
        again is not None and again.reason is DenyReason.RATE_LIMITED,
        repr(again),
    )
    check(
        "another account has its own budget",
        await _decide(submit, GRACE) is None,
    )
    tag = Require.rate("tag", 1, window_seconds=60)
    anon = [await _decide(tag, ANON_A), await _decide(tag, ANON_A)]
    check(
        "an anonymous caller is counted by its address",
        anon[0] is None and anon[1] is not None,
        repr(anon),
    )
    check(
        "another address has its own budget",
        await _decide(tag, ANON_B) is None,
    )


def _declarations() -> None:
    for args, label in (
        (("", 3, 60), "an empty action"),
        (("x", 0, 60), "a limit below one"),
        (("x", 3, 0), "a window below one"),
    ):
        action, limit, window = args
        try:
            Require.rate(action, limit, window_seconds=window)
            refused = False
        except ValueError:
            refused = True
        check(f"{label} is refused at declaration", refused)


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(RateLimitCounter, db=db, drop=True)
        with override_setting("RATE_LIMIT_BACKEND", "database"):
            set_rate_limiter(None)
            try:
                await _limits()
            finally:
                set_rate_limiter(None)
    finally:
        await db.disconnect()


def main() -> bool:
    _declarations()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
