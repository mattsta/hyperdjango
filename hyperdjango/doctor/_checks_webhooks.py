"""Doctor checks: are outbound webhooks reaching their receivers?

A webhook that stops arriving is noticed by the receiving side, days later, as
"we never heard about that invoice". The sending side knows at once — every
failed attempt is a row — but only if someone reads it. These checks read it:

* ``dead_letters`` — deliveries that used every attempt and stopped. WARN with
  the count and a sample; each one is an event a receiver never got, and
  ``hyper webhooks dead-letters retry <id>|--all`` (or
  ``hyperdjango.webhooks.WebhookDeadLetters``) sends it again once the
  receiver is fixed.
* ``failing_endpoints`` — active endpoints whose last
  ``WEBHOOK_FAILING_ENDPOINT_THRESHOLD`` attempts all failed: a receiver that
  is down or rejecting everything, still being retried.
* ``stuck_deliveries`` — deliveries nothing is attempting: ``sending`` more
  than two sweep intervals past their lease, or waiting that long past their
  attempt time plus a lease. The queue's idle workers sweep them back
  (``install_webhooks``); a count here means those workers are not running.
* ``target_policy`` — the development settings that loosen target checks
  (``WEBHOOK_ALLOW_HTTP``, ``WEBHOOK_ALLOWED_PRIVATE_NETWORKS``) left on with
  DEBUG off. FAIL: an owner could register an internal address.

A database without the webhook tables is an application that does not use
them: the database checks report SKIP with that reason. Each question is one
``count(*)`` plus a bounded sample read only when the count is not zero.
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
from hyperdjango.webhooks import (
    WebhookDelivery,
    WebhookEndpoint,
    delivery_lease_seconds,
)

CATEGORY = "webhooks"

#: Rows named in a finding's detail; the count says how many there are.
_MAX_LISTED = 5

_ENDPOINTS = WebhookEndpoint._meta.table
_DELIVERIES = WebhookDelivery._meta.table


@dataclass(frozen=True, slots=True)
class _Finding:
    count: int = 0
    sample: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Facts:
    error: str = ""
    installed: bool = False
    dead: _Finding = _Finding()
    failing: _Finding = _Finding()
    stuck: _Finding = _Finding()


async def _stuck(db: Database) -> _Finding:
    """Deliveries nothing is attempting: ``sending`` past its lease, or
    waiting well past its attempt time, by more than two sweep intervals —
    long enough that the idle workers' sweep should have recovered them."""
    sweep = float(get_setting("WEBHOOK_SWEEP_INTERVAL_SECONDS"))
    lapsed_for = 2.0 * sweep
    overdue_for = delivery_lease_seconds() + 2.0 * sweep
    # Each instant judged on the clock it was written on: a lease on the
    # database's (the claim stamps lease_until from now()), an attempt time on
    # the platform's ($3, utc_now() -- what run_due and the sweep compare
    # next_attempt_at with).
    body = (
        f"FROM {_DELIVERIES} d WHERE "  # noqa: S608 — table from the model
        "(d.state = 'sending' AND d.lease_until < now() - make_interval(secs => $1)) "
        "OR (d.state IN ('queued', 'retrying') "
        "AND d.next_attempt_at < $3::timestamptz - make_interval(secs => $2))"
    )
    now = utc_now()
    count = int(
        await db.query_val(f"SELECT count(*) {body}", lapsed_for, overdue_for, now) or 0
    )
    if not count:
        return _Finding()
    rows = await db.query(
        f"SELECT d.id, d.state, d.attempts, d.lease_until, d.next_attempt_at {body} "
        "ORDER BY d.id LIMIT $4",
        lapsed_for,
        overdue_for,
        now,
        _MAX_LISTED,
    )
    return _Finding(
        count=count,
        sample=tuple(
            f"delivery {r['id']} {r['state']} after {r['attempts']} attempt(s) "
            f"(lease until {r['lease_until']}, due {r['next_attempt_at']})"
            for r in rows
        ),
    )


async def _read(db: Database, threshold: int) -> _Facts:
    present = await db.query_val(
        "SELECT to_regclass($1) IS NOT NULL AND to_regclass($2) IS NOT NULL",
        _ENDPOINTS,
        _DELIVERIES,
    )
    if not present:
        return _Facts(error="No webhook tables in this database")
    dead_body = f"FROM {_DELIVERIES} d WHERE d.state = 'dead_lettered'"  # noqa: S608 — table from the model
    dead_count = int(await db.query_val(f"SELECT count(*) {dead_body}") or 0)
    dead = _Finding()
    if dead_count:
        rows = await db.query(
            f"SELECT d.id, d.endpoint_id, d.event_type, d.last_error {dead_body} "
            "ORDER BY d.finished_at DESC NULLS LAST, d.id DESC LIMIT $1",
            _MAX_LISTED,
        )
        dead = _Finding(
            count=dead_count,
            sample=tuple(
                f"delivery {r['id']} ({r['event_type']}) to endpoint "
                f"{r['endpoint_id']}: {str(r['last_error'])[:80]}"
                for r in rows
            ),
        )
    failing_body = (
        f"FROM {_ENDPOINTS} e WHERE e.is_active AND e.consecutive_failures >= $1"  # noqa: S608 — table from the model
    )
    failing_count = int(
        await db.query_val(f"SELECT count(*) {failing_body}", threshold) or 0
    )
    failing = _Finding()
    if failing_count:
        rows = await db.query(
            f"SELECT e.id, e.owner_type, e.owner_id, e.consecutive_failures "
            f"{failing_body} ORDER BY e.consecutive_failures DESC, e.id LIMIT $2",
            threshold,
            _MAX_LISTED,
        )
        failing = _Finding(
            count=failing_count,
            sample=tuple(
                f"endpoint {r['id']} of {r['owner_type']} {r['owner_id']}: "
                f"{r['consecutive_failures']} failures in a row"
                for r in rows
            ),
        )
    return _Facts(installed=True, dead=dead, failing=failing, stuck=await _stuck(db))


async def _gather(database_url: str, threshold: int) -> _Facts:
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await _read(db, threshold)
    finally:
        await db.disconnect()


def _facts(ctx: DoctorContext) -> _Facts:
    if ctx.skip_db or not ctx.database_url:
        return _Facts(
            error="Database checks skipped" if ctx.skip_db else "No DATABASE_URL set"
        )
    threshold = int(get_setting("WEBHOOK_FAILING_ENDPOINT_THRESHOLD"))
    try:
        return asyncio.run(_gather(ctx.database_url, threshold))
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


@doctor_check(CATEGORY, "deliveries", order=10)
def check_webhook_deliveries(ctx: DoctorContext) -> list[CheckResult]:
    """Dead letters and continuously failing endpoints, from one connection."""
    facts = _facts(ctx)
    if not facts.installed:
        reason = facts.error or "No webhook tables in this database"
        return [
            _result("dead_letters", CheckStatus.SKIP, reason),
            _result("failing_endpoints", CheckStatus.SKIP, reason),
            _result("stuck_deliveries", CheckStatus.SKIP, reason),
        ]
    results: list[CheckResult] = []
    if facts.dead.count:
        results.append(
            _result(
                "dead_letters",
                CheckStatus.WARN,
                f"{facts.dead.count} webhook deliveries are dead letters — their "
                "receivers never got them",
                detail="; ".join(facts.dead.sample),
                hint="Fix the receiver, then: hyper webhooks dead-letters retry "
                "<id>|--all (or hyperdjango.webhooks.WebhookDeadLetters(db).retry)",
                count=facts.dead.count,
            )
        )
    else:
        results.append(
            _result(
                "dead_letters",
                CheckStatus.PASS,
                "No dead-lettered webhook deliveries",
                count=0,
            )
        )
    threshold = int(get_setting("WEBHOOK_FAILING_ENDPOINT_THRESHOLD"))
    if facts.failing.count:
        results.append(
            _result(
                "failing_endpoints",
                CheckStatus.WARN,
                f"{facts.failing.count} active webhook endpoint(s) failed their "
                f"last {threshold}+ attempts",
                detail="; ".join(facts.failing.sample),
                hint="The receiver is down or rejecting every request; ask its "
                "owner, or switch the endpoint off (set_endpoint_active)",
                count=facts.failing.count,
            )
        )
    else:
        results.append(
            _result(
                "failing_endpoints",
                CheckStatus.PASS,
                "No active webhook endpoint is failing continuously",
                count=0,
            )
        )
    if facts.stuck.count:
        results.append(
            _result(
                "stuck_deliveries",
                CheckStatus.WARN,
                f"{facts.stuck.count} webhook deliveries are stuck — claimed past "
                "their lease, or waiting well past their attempt time, and not "
                "recovered",
                detail="; ".join(facts.stuck.sample),
                hint="The webhook queue's workers are not running (install_webhooks "
                "registers the recovery sweep on them): start them, or run "
                "hyperdjango.webhooks.sweep_stuck()",
                count=facts.stuck.count,
            )
        )
    else:
        results.append(
            _result(
                "stuck_deliveries",
                CheckStatus.PASS,
                "No webhook delivery is stuck",
                count=0,
            )
        )
    return results


@doctor_check(CATEGORY, "target_policy", order=20)
def check_webhook_target_policy(ctx: DoctorContext) -> list[CheckResult]:
    """The development-only target settings are off outside DEBUG."""
    loosened: list[str] = []
    if get_setting("WEBHOOK_ALLOW_HTTP"):
        loosened.append("WEBHOOK_ALLOW_HTTP is on (plain-http targets accepted)")
    networks = get_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS")
    if networks:
        loosened.append(
            "WEBHOOK_ALLOWED_PRIVATE_NETWORKS lets through " + ", ".join(networks)
        )
    if not loosened:
        return [
            _result(
                "target_policy",
                CheckStatus.PASS,
                "Webhook targets must be https and public",
            )
        ]
    if get_setting("DEBUG"):
        return [
            _result(
                "target_policy",
                CheckStatus.WARN,
                "Webhook target checks are loosened for development",
                detail="; ".join(loosened),
                hint="Fine with DEBUG on; unset both before production",
            )
        ]
    return [
        _result(
            "target_policy",
            CheckStatus.FAIL,
            "Webhook target checks are loosened with DEBUG off — an owner can "
            "register an internal or unencrypted target",
            detail="; ".join(loosened),
            hint="Unset WEBHOOK_ALLOW_HTTP and WEBHOOK_ALLOWED_PRIVATE_NETWORKS",
        )
    ]
