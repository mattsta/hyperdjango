"""Doctor checks: are outbound calls reaching their targets, safely?

* ``dead`` — calls that will not be sent again (refused for good, or their
  attempts spent). WARN with the count and a sample: each is a runbook that
  never ran, a message never posted.
* ``target_policy`` — a registered call kind whose target policy lets plain
  http or private networks through. WARN with DEBUG on, FAIL with it off: an
  operator could point the kind at an internal address.

A database without the table is an application that places no calls: the
``dead`` check reports SKIP with that reason.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.outcalls import OutboundCall, call_kinds
from hyperdjango.timedeltas import DeltaStyle, naturaldelta

CATEGORY = "outcalls"
_CALLS = OutboundCall._meta.table
#: Rows named in a finding's detail; the count says how many there are.
_MAX_LISTED = 5


@dataclass(frozen=True, slots=True)
class _Facts:
    error: str = ""
    installed: bool = False
    dead: int = 0
    sample: tuple[str, ...] = ()
    stuck: int = 0
    stuck_sample: tuple[str, ...] = ()


# Tables named from the model; every value is bound.
_DEAD = f"FROM {_CALLS} WHERE state = 'dead_lettered' AND settled_at >= $2::timestamptz - make_interval(secs => $1)"  # noqa: S608
_STUCK = f"FROM {_CALLS} WHERE state IN ('queued', 'sending') AND updated_at < $2::timestamptz - make_interval(secs => $1)"  # noqa: S608


async def _read(db: Database) -> _Facts:
    present = await db.query_val("SELECT to_regclass($1) IS NOT NULL", _CALLS)
    if not present:
        return _Facts(error="No outbound call table in this database")
    window = float(get_setting("OUTCALL_DEAD_LETTERS_WINDOW_SECONDS"))
    stuck_after = float(get_setting("OUTCALL_STUCK_SECONDS"))
    # Both columns are written on the platform clock (utc_now: the settle
    # and the managed updated_at stamp), so the windows are measured from it.
    now = utc_now()
    dead = int(await db.query_val(f"SELECT count(*) {_DEAD}", window, now) or 0)
    stuck = int(await db.query_val(f"SELECT count(*) {_STUCK}", stuck_after, now) or 0)
    dead_rows = (
        await db.query(
            f"SELECT id, kind, url, attempts, last_error {_DEAD} "
            "ORDER BY settled_at DESC, id DESC LIMIT $3",
            window,
            now,
            _MAX_LISTED,
        )
        if dead
        else []
    )
    stuck_rows = (
        await db.query(
            f"SELECT id, kind, state, attempts, updated_at {_STUCK} "
            "ORDER BY updated_at, id LIMIT $3",
            stuck_after,
            now,
            _MAX_LISTED,
        )
        if stuck
        else []
    )
    return _Facts(
        installed=True,
        dead=dead,
        sample=tuple(
            f"call {r['id']} ({r['kind']}) to {str(r['url'])[:60]} after "
            f"{r['attempts']} attempt(s): {str(r['last_error'])[:80]}"
            for r in dead_rows
        ),
        stuck=stuck,
        stuck_sample=tuple(
            f"call {r['id']} ({r['kind']}) {r['state']} since {r['updated_at']} "
            f"after {r['attempts']} attempt(s)"
            for r in stuck_rows
        ),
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


@doctor_check(CATEGORY, "calls", order=10)
def check_outcall_deliveries(ctx: DoctorContext) -> list[CheckResult]:
    """Dead-lettered outbound calls."""
    facts = _facts(ctx)
    if not facts.installed:
        return [
            _result(
                "dead_letters",
                CheckStatus.SKIP,
                facts.error or "No outbound call table in this database",
            )
        ]
    window = naturaldelta(
        float(get_setting("OUTCALL_DEAD_LETTERS_WINDOW_SECONDS")),
        style=DeltaStyle.EXACT,
    )
    stuck_after = naturaldelta(
        float(get_setting("OUTCALL_STUCK_SECONDS")), style=DeltaStyle.EXACT
    )
    results = [
        _result(
            "dead_letters",
            CheckStatus.WARN,
            f"{facts.dead} outbound call(s) dead-lettered in the last {window} — "
            "their targets never took them",
            detail="; ".join(facts.sample),
            hint="Each call's attempts (outcalls.attempts_of) say why; fix the "
            "target or its URL, then re-arm the call: hyper outcalls "
            "dead-letters retry <id> --send-queue <the application's queue> (a "
            "fresh attempt budget, recorded as outcall.retried)",
            count=facts.dead,
        )
        if facts.dead
        else _result(
            "dead_letters",
            CheckStatus.PASS,
            f"No outbound call dead-lettered in the last {window}",
            count=0,
        )
    ]
    results.append(
        _result(
            "stuck",
            CheckStatus.WARN,
            f"{facts.stuck} outbound call(s) queued or sending with no change "
            f"for over {stuck_after} — no worker is sending them",
            detail="; ".join(facts.stuck_sample),
            hint="Start the queue's workers (the queue the application passed "
            "to install_outcalls); a call whose send task was lost is sent "
            "again once its lease lapses",
            count=facts.stuck,
        )
        if facts.stuck
        else _result(
            "stuck",
            CheckStatus.PASS,
            f"No outbound call waiting unchanged for over {stuck_after}",
            count=0,
        )
    )
    return results


@doctor_check(CATEGORY, "target_policy", order=20)
def check_outcall_target_policy(ctx: DoctorContext) -> list[CheckResult]:
    """Every registered call kind sends to https and public targets outside
    DEBUG."""
    loosened: list[str] = []
    for kind in call_kinds():
        policy = kind.policy()
        if policy.allow_http:
            loosened.append(f"{kind.name}: plain-http targets accepted")
        if policy.allowed_networks:
            loosened.append(
                f"{kind.name}: lets through "
                + ", ".join(str(n) for n in policy.allowed_networks)
            )
    if not loosened:
        return [
            _result(
                "target_policy",
                CheckStatus.PASS,
                "Every outbound call kind sends to https and public targets only",
            )
        ]
    if get_setting("DEBUG"):
        return [
            _result(
                "target_policy",
                CheckStatus.WARN,
                "Outbound call targets are loosened for development",
                detail="; ".join(loosened),
                hint="Fine with DEBUG on; unset each kind's development settings "
                "before production",
            )
        ]
    return [
        _result(
            "target_policy",
            CheckStatus.FAIL,
            "Outbound call targets are loosened with DEBUG off — an operator can "
            "point a call at an internal or unencrypted target",
            detail="; ".join(loosened),
            hint="Unset each named kind's ALLOW_HTTP / ALLOWED_PRIVATE_NETWORKS "
            "settings",
        )
    ]
