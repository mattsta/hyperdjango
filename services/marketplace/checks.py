"""The marketplace's ``hyper doctor`` checks — what an operator reads before a deploy.

Registered on the service's application (``app.doctor_check``) and run by
``uv run hyper doctor --app services.marketplace.app:app`` beside the
platform's checks (``--category marketplace`` for these alone). Each reads the
run's database (``ctx.database_url``) on a connection of its own:

``marketplace.ledger_balance``   FAIL when any ``(request, currency)`` group of
                                 the ledger — or ``(reservation, currency)``
                                 group of a reservation's bill — does not
                                 balance: the database refuses such a COMMIT,
                                 so one here was written with the triggers off
                                 (a restore, a replica session) and every
                                 statement over it is wrong.
``marketplace.credit_over_limit`` WARN naming every credit-managed
                                 organization whose exposure (receivable less
                                 payments, plus open authorization holds) is
                                 past its limit — its authorizations and
                                 credit-checked purchases are refused.
``marketplace.credit_holds``     FAIL when the open authorization holds of an
                                 organization and currency differ from the
                                 ``customer_authorization`` balance of the
                                 credit journal, or when a hold is open with
                                 no credit line in force.
``marketplace.credit_receivable_drift`` FAIL naming every organization and
                                 currency whose kept receivable balance
                                 (``ReceivableBalance``, what every credit
                                 check reads) differs from its lines on the
                                 four journals — the triggers keep them equal,
                                 so a finding was written around them (a
                                 restored dump, triggers off); reconcile with
                                 ``hyperdjango.balances.reconcile_balances``.
``marketplace.quota_pressure``   WARN when a limit of a grant in force is at
                                 :data:`~services.marketplace.quotas.NEAR_EXHAUSTION`
                                 of what it allows or past it — its
                                 organization is about to be refused 429;
                                 FAIL when a grant's day count (its minute
                                 counts) disagrees with the snapshots it
                                 counts.
``marketplace.capacity_inventory`` FAIL when a seat is held by two
                                 reservations at one instant, by a reservation
                                 of another deployment, or a reservation holds
                                 other than the seats it bought — the database
                                 and the reservation verb make each impossible,
                                 so a finding means both were written around.
``marketplace.finalize_backlog`` WARN when billable usage has been past its
                                 report deadline and still provisional for
                                 longer than :data:`FINALIZE_GRACE` — the
                                 finalize job, which runs every minute, is not
                                 running or not keeping up.
``marketplace.open_issues``      WARN when an unratable request waits for the
                                 operator (its usage is billed nothing until the
                                 issue is decided), an issue was escalated (its
                                 counterparty did not answer in time) or any
                                 issue has been undecided longer than
                                 :data:`ISSUE_STALE`, or an issue is still
                                 ``open`` more than :data:`FINALIZE_GRACE`
                                 past its answer deadline — the SLA timer is
                                 not running — or an estimate's hold is still
                                 open on a finished request with nothing left
                                 to decide.
``marketplace.rating_backlog``   WARN when billable usage has waited unrated
                                 longer than :data:`FINALIZE_GRACE` — the
                                 rating queue is stopped or behind ingest.
``marketplace.settlement_reconciliation`` FAIL when one of the
                                 :data:`RECONCILED_PERIODS` most recent closed
                                 settlement periods' lines, recomputed, no
                                 longer give the statements its close issued,
                                 or its parties do not sum to zero.
``marketplace.settlement_close_due`` WARN when a period with lines — or the
                                 next period to close, an empty month
                                 included — ended more than
                                 :data:`CLOSE_GRACE` ago and is not closed;
                                 FAIL naming the first period that cannot
                                 close (its books do not reconcile) and why —
                                 every later period waits for it.
``marketplace.remap_backlog``    WARN when a quarantined code was mapped into
                                 the catalog more than :data:`FINALIZE_GRACE`
                                 ago and some request that carried it has not
                                 been decided (re-rated or recorded) — the
                                 mapping's re-rating task is stopped or dead.
``marketplace.listings_in_review`` names every listing waiting on the
                                 operator's review with how long since it was
                                 submitted; WARN once one has waited past
                                 :data:`REVIEW_STALE` — it sells nothing until
                                 it is decided.
``marketplace.stuck_batches``    WARN when a batch item has stayed pending past
                                 its window's end for longer than
                                 :data:`FINALIZE_GRACE` — the expiry job (on the
                                 same tick) is not running or not keeping up,
                                 and its job never finishes.

The built-object caches are not checked here: their fill lives in the serving
process, which exports it, and the platform's ``perf/buildonce`` reads a
running server's ``hyperdjango_buildonce_overflowed`` for every named cache,
the marketplace's included.

Checks are synchronous (the doctor's contract); each drives the async ORM with
``asyncio.run`` on its own :class:`~hyperdjango.database.Database`.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.balances import balance_drift
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from hyperdjango.doctor.database_read import read_database
from hyperdjango.journal import unbalanced_groups
from hyperdjango.timedeltas import DeltaStyle, delta_seconds, naturaldelta
from services.marketplace.batch import batch_backlog
from services.marketplace.capacity import inventory_findings
from services.marketplace.credit import hold_findings, over_limit
from services.marketplace.issues import UNSETTLED
from services.marketplace.market import latest_reviews
from services.marketplace.models import (
    CreditEntry,
    IssueKind,
    IssueState,
    IssueStateInterval,
    LedgerEntry,
    Listing,
    ListingState,
    ReceivableBalance,
    ReservationEntry,
    SettlementEntry,
    UsageIssue,
)
from services.marketplace.periods import period_end
from services.marketplace.quotas import (
    NEAR_EXHAUSTION,
    counted_drift,
    grant_views,
    near_exhaustion,
)
from services.marketplace.rating import stale_holds
from services.marketplace.reports import (
    finalize_backlog,
    rating_backlog,
    remap_backlog,
)
from services.marketplace.settlement import (
    closed_periods,
    next_closes,
    periods_due,
    reconcile,
)

DOCTOR_CATEGORY = "marketplace"

FINALIZE_GRACE = timedelta(minutes=10)
"""How long usage may sit past its deadline before the backlog is a finding.
The finalize job runs every minute with a 45-second budget, so anything due
longer than a few runs means the job is stopped or cannot keep up."""

ISSUE_STALE = timedelta(days=3)
"""How long an issue may stay open before it is a finding: a customer's
statement for the request waits on the decision."""

UNBALANCED_SHOWN = 10
"""How many unbalanced groups a finding names (the rest are counted)."""

PRESSURE_SHOWN = 10
"""How many near-exhausted limits a finding names."""

RECONCILED_PERIODS = 24
"""How many of the most recent closed periods the reconciliation reads (two
years of months, one book). A closed period's lines are append-only and a new
line is posted in an open period only, so an older one changes only by a
write around the verbs — which also shows on the ledger checks; every period
is reconciled on demand at ``GET /api/settlement/periods/{period}/{currency}``."""

REVIEW_STALE = timedelta(days=2)
"""How long a listing may wait on the operator's review before that is a
finding: a provider cannot sell it until it is decided."""

REVIEWS_SHOWN = 10
"""How many waiting listings a finding names (the rest are counted)."""

REVIEWS_READ = 200
"""How many of the longest-waiting listings the check reads (the queue is
counted whole)."""

CLOSE_GRACE = timedelta(days=5)
"""How long after a settlement period ends it may stay unclosed before that
is a finding: time for late provider reports and the month's review, not for
forgetting to invoice."""


def check_result(
    name: str,
    status: CheckStatus,
    message: str,
    *,
    detail: str = "",
    hint: str = "",
    metric_value: str = "",
) -> CheckResult:
    """One finding of the service's category — every marketplace check,
    here and in :mod:`services.marketplace.analytics_checks`, builds its
    result through this."""
    return CheckResult(
        name=name,
        category=DOCTOR_CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
        metric_value=metric_value,
    )


def on_database(
    ctx: DoctorContext,
    name: str,
    read: Callable[[Database], Awaitable[CheckResult]],
) -> list[CheckResult]:
    """Run ``read`` on a connection of its own to the run's database; SKIP
    when the run has none (``--no-db``) or it cannot be reached — the
    platform's :func:`~hyperdjango.doctor.database_read.read_database`, in the service's
    category."""
    return read_database(ctx, DOCTOR_CATEGORY, name, read)


async def _ledger_balance(db: Database) -> CheckResult:
    requests = await unbalanced_groups(LedgerEntry, db, limit=UNBALANCED_SHOWN + 1)
    reservations = await unbalanced_groups(
        ReservationEntry, db, limit=UNBALANCED_SHOWN + 1
    )
    postings = await unbalanced_groups(SettlementEntry, db, limit=UNBALANCED_SHOWN + 1)
    credit = await unbalanced_groups(CreditEntry, db, limit=UNBALANCED_SHOWN + 1)
    if not requests and not reservations and not postings and not credit:
        return check_result(
            "ledger_balance",
            CheckStatus.PASS,
            "every request's, reservation's, settlement posting's and credit "
            "posting's ledger lines balance, per currency",
        )
    found = (
        [f"request {g['request_id']} {g['currency']}: net {g['net']}" for g in requests]
        + [
            f"reservation {g['reservation_id']} {g['currency']}: net {g['net']}"
            for g in reservations
        ]
        + [f"posting {g['posting']} {g['currency']}: net {g['net']}" for g in postings]
        + [
            f"credit posting {g['posting']} {g['currency']}: net {g['net']}"
            for g in credit
        ]
    )
    shown = found[:UNBALANCED_SHOWN]
    more = "" if len(found) <= UNBALANCED_SHOWN else " (and more)"
    return check_result(
        "ledger_balance",
        CheckStatus.FAIL,
        f"{len(shown)} ledger group(s) do not balance{more}",
        detail="; ".join(shown),
        hint="The database refuses an unbalanced COMMIT, so these were written "
        "with its triggers off (a restore, a replica session): settle each "
        "request with a correcting rating before any statement over it is read.",
        metric_value=str(len(found)),
    )


async def _finalize_backlog(db: Database) -> CheckResult:
    now = utc_now()
    reading = await finalize_backlog(now, db)
    oldest: datetime | None = reading.oldest_due_at
    if reading.due == 0 or oldest is None:
        return check_result(
            "finalize_backlog",
            CheckStatus.PASS,
            "no usage is past its report deadline and still provisional",
            metric_value="0",
        )
    waited = now - oldest
    if waited <= FINALIZE_GRACE:
        return check_result(
            "finalize_backlog",
            CheckStatus.PASS,
            f"{reading.due} usage record(s) just came due; the finalize job "
            "settles them on its next run",
            metric_value=str(reading.due),
        )
    return check_result(
        "finalize_backlog",
        CheckStatus.WARN,
        f"{reading.due} usage record(s) past their report deadline and still "
        f"provisional; the oldest came due {int(waited.total_seconds())} s ago",
        hint="The finalize job (marketplace.finalize_sweep, every minute) is "
        "stopped or cannot keep up: check the task scheduler and the "
        "hyperdjango_marketplace_finalize_total{result=failed} counter.",
        metric_value=str(reading.due),
    )


async def _open_issues(db: Database) -> CheckResult:
    unsettled = {
        row["issue_id"]: IssueState(row["state"])
        for row in await IssueStateInterval.objects.using(db)
        .filter(valid_until__isnull=True, state__in=list(UNSETTLED))
        .values("issue_id", "state")
        .all()
    }
    open_ids = sorted(unsettled)
    issues = (
        await UsageIssue.objects.using(db).filter(id__in=open_ids).all()
        if open_ids
        else []
    )
    now = utc_now()
    holds = await stale_holds(now, FINALIZE_GRACE, db)
    held = (
        [
            f"{len(holds)} estimate hold(s) still open on finished requests with "
            "nothing left to decide — each is held against its customer's credit"
        ]
        if holds
        else []
    )
    if not issues:
        if held:
            return check_result(
                "open_issues",
                CheckStatus.WARN,
                "no usage issue is open; " + held[0],
                detail=", ".join(str(r) for r in holds[:UNBALANCED_SHOWN]),
                hint="A request's hold closes at its first rating, at its "
                "timeout or expiry, or when its unratable issue is rejected; one "
                "left open was written around those verbs.",
                metric_value=str(len(holds)),
            )
        return check_result(
            "open_issues", CheckStatus.PASS, "no usage issue is open", metric_value="0"
        )
    unratable = [i for i in issues if i.kind is IssueKind.UNRATABLE]
    stale = [i for i in issues if now - i.created_at > ISSUE_STALE]
    escalated = [i for i in issues if unsettled[i.id] is IssueState.ESCALATED]
    # Still open well past the answer deadline: the timer (every minute) has
    # not moved it, so the timer is stopped or cannot reach it.
    unescalated = [
        i
        for i in issues
        if unsettled[i.id] is IssueState.OPEN
        and i.respond_by is not None
        and now - i.respond_by > FINALIZE_GRACE
    ]
    counts = ", ".join(
        f"{kind.value} {sum(1 for i in issues if i.kind is kind)}"
        for kind in IssueKind
        if any(i.kind is kind for i in issues)
    )
    if not unratable and not stale and not escalated and not unescalated and not held:
        return check_result(
            "open_issues",
            CheckStatus.PASS,
            f"{len(issues)} open issue(s) ({counts}), none unratable, none "
            f"escalated and none older than {ISSUE_STALE.days} days",
            metric_value=str(len(issues)),
        )
    findings = list(held)
    if unratable:
        findings.append(
            f"{len(unratable)} unratable request(s) billed nothing until decided"
        )
    if escalated:
        findings.append(
            f"{len(escalated)} escalated: no answer by the counterparty's deadline"
        )
    if stale:
        findings.append(f"{len(stale)} open longer than {ISSUE_STALE.days} days")
    if unescalated:
        findings.append(
            f"{len(unescalated)} still open more than "
            f"{naturaldelta(delta_seconds(FINALIZE_GRACE), style=DeltaStyle.EXACT)} past the answer "
            "deadline — the SLA timer is not escalating them"
        )
    return check_result(
        "open_issues",
        CheckStatus.WARN,
        f"{len(issues)} open issue(s) ({counts}): " + "; ".join(findings),
        detail=", ".join(
            i.uid
            for i in [*unescalated, *unratable, *escalated, *stale][:UNBALANCED_SHOWN]
        ),
        hint="Decide them at GET /api/issues (accept re-rates a late report; "
        "reject writes an unratable request's usage off). An issue open past "
        "its deadline means the SLA timer (on marketplace.finalize_usage, every "
        "minute) is stopped: check the task scheduler.",
        metric_value=str(len(issues)),
    )


async def _stuck_batches(db: Database) -> CheckResult:
    now = utc_now()
    reading = await batch_backlog(now, db)
    oldest: datetime | None = reading.oldest_due_at
    if reading.due == 0 or oldest is None:
        return check_result(
            "stuck_batches",
            CheckStatus.PASS,
            "no batch item is pending past its window",
            metric_value="0",
        )
    waited = now - oldest
    if waited <= FINALIZE_GRACE:
        return check_result(
            "stuck_batches",
            CheckStatus.PASS,
            f"{reading.due} batch item(s) just reached their window's end; the "
            "expiry job settles them on its next run",
            metric_value=str(reading.due),
        )
    return check_result(
        "stuck_batches",
        CheckStatus.WARN,
        f"{reading.due} batch item(s) still pending past their window; the "
        f"oldest window ended {int(waited.total_seconds())} s ago",
        hint="The expiry job (on marketplace.finalize_usage, every minute) is "
        "stopped or cannot keep up: their jobs stay in_progress and hold places "
        "in the batch quota pool until it runs. Check the task scheduler and "
        "hyperdjango_marketplace_batch_overdue.",
        metric_value=str(reading.due),
    )


async def _quota_pressure(db: Database) -> CheckResult:
    now = utc_now()
    views = await grant_views(now, db)
    drift = await counted_drift(views, now, db)
    if drift:
        return check_result(
            "quota_pressure",
            CheckStatus.FAIL,
            f"{len(drift)} grant(s) whose day count disagrees with the sales it counts",
            detail="; ".join(drift[:PRESSURE_SHOWN]),
            hint="A day count is written only by admissions under the pool's "
            "counting lock and by the grant verb, so a disagreement was written "
            "around them (a snapshot inserted by hand, a restore): make the "
            "grant again (POST /api/quotas) to recount the day from the "
            "snapshots.",
            metric_value=str(len(drift)),
        )
    near = near_exhaustion(views)
    if not near:
        return check_result(
            "quota_pressure",
            CheckStatus.PASS,
            f"no limit of the {len(views)} grant(s) in force is at "
            f"{int(NEAR_EXHAUSTION * 100)} % or more of what it allows",
            metric_value="0",
        )
    shown = near[:PRESSURE_SHOWN]
    more = "" if len(near) <= PRESSURE_SHOWN else " (and more)"
    return check_result(
        "quota_pressure",
        CheckStatus.WARN,
        f"{len(near)} quota limit(s) at {int(NEAR_EXHAUSTION * 100)} % or more of "
        f"what they allow{more}",
        detail="; ".join(
            f"org {view.grant.org_id} {view.to_json()['scope']} {view.pool.code} "
            f"(plan {view.plan.name}): {reading.limit.value} {reading.used} of "
            f"{reading.allowed}"
            for view, reading in shown
        ),
        hint="The organizations named will be refused 429 at these limits: raise "
        "the plan the grant names (POST /api/quotas with another plan) or tell "
        "the customer; hyperdjango_marketplace_quota_refusals_total shows the "
        "refusals already made.",
        metric_value=str(len(near)),
    )


async def _capacity_inventory(db: Database) -> CheckResult:
    findings = await inventory_findings(utc_now(), db)
    if not findings:
        return check_result(
            "capacity_inventory",
            CheckStatus.PASS,
            "no deployment has more seats reserved at any instant than it "
            "declared; every reservation holds exactly the seats it bought",
            metric_value="0",
        )
    return check_result(
        "capacity_inventory",
        CheckStatus.FAIL,
        f"{len(findings)} breach(es) of the capacity inventory",
        detail="; ".join(f.what for f in findings[:UNBALANCED_SHOWN]),
        hint="The database holds each seat to one reservation at an instant and "
        "the reservation verb holds the rest under the deployment's lock, so "
        "this was written around both (a restore with its constraints off, a "
        "hand session): settle the reservations named before selling more.",
        metric_value=str(len(findings)),
    )


def ledger_balance(ctx: DoctorContext) -> list[CheckResult]:
    """Every ``(request, currency)`` group of the ledger balances, and every
    ``(reservation, currency)`` group of the reservations' bills."""
    return on_database(ctx, "ledger_balance", _ledger_balance)


async def _credit_over_limit(db: Database) -> CheckResult:
    found = await over_limit(db)
    if found:
        return check_result(
            "credit_over_limit",
            CheckStatus.WARN,
            f"{len(found)} organization(s) owe more than their credit limit",
            detail="; ".join(
                f"org {e.org_id}: {e.total} {e.currency} of {e.limit}"
                for e in found[:10]
            ),
            hint="Its authorizations and credit-checked purchases are refused "
            "until a payment is recorded or the limit raised "
            "(POST /api/credit/{org_id}/payments, /limit).",
            metric_value=str(len(found)),
        )
    return check_result(
        "credit_over_limit",
        CheckStatus.PASS,
        "every credit-managed organization is within its limit",
        metric_value="0",
    )


async def _credit_holds(db: Database) -> CheckResult:
    found = await hold_findings(db)
    if found:
        return check_result(
            "credit_holds",
            CheckStatus.FAIL,
            f"{len(found)} credit hold finding(s)",
            detail="; ".join(found[:10]),
            hint="A hold and its journal lines are one write, and a hold is "
            "opened only under a credit line: a finding was written with the "
            "triggers off, or the line was ended under open holds — release "
            "them (credit.release) or restore the line.",
            metric_value=str(len(found)),
        )
    return check_result(
        "credit_holds",
        CheckStatus.PASS,
        "every open hold is in the credit journal and under a credit line",
        metric_value="0",
    )


async def _credit_receivable_drift(db: Database) -> CheckResult:
    drift = await balance_drift(ReceivableBalance, db)
    if drift:
        return check_result(
            "credit_receivable_drift",
            CheckStatus.FAIL,
            f"{len(drift)} receivable balance(s) differ from their lines",
            detail="; ".join(
                f"org {d.key[0]} {d.key[1]}: kept {d.kept}, lines {d.summed}"
                for d in drift[:10]
            ),
            hint="The journals' triggers keep the balance equal to the lines, "
            "so it was written around them (a restored dump, triggers off): "
            "every credit check reads it — reconcile it "
            "(hyperdjango.balances.reconcile_balances(ReceivableBalance)).",
            metric_value=str(len(drift)),
        )
    return check_result(
        "credit_receivable_drift",
        CheckStatus.PASS,
        "every receivable balance equals its lines",
        metric_value="0",
    )


def credit_receivable_drift(ctx: DoctorContext) -> list[CheckResult]:
    """Every kept receivable balance equals the journals' lines."""
    return on_database(ctx, "credit_receivable_drift", _credit_receivable_drift)


def credit_holds(ctx: DoctorContext) -> list[CheckResult]:
    """Open holds agree with the credit journal and stand under a line."""
    return on_database(ctx, "credit_holds", _credit_holds)


def credit_over_limit(ctx: DoctorContext) -> list[CheckResult]:
    """No credit-managed organization owes more than its limit."""
    return on_database(ctx, "credit_over_limit", _credit_over_limit)


def quota_pressure(ctx: DoctorContext) -> list[CheckResult]:
    """No grant in force is at or near one of its limits."""
    return on_database(ctx, "quota_pressure", _quota_pressure)


def capacity_inventory(ctx: DoctorContext) -> list[CheckResult]:
    """Reservations never hold more seats of a deployment than it declared."""
    return on_database(ctx, "capacity_inventory", _capacity_inventory)


def finalize_backlog_check(ctx: DoctorContext) -> list[CheckResult]:
    """Usage past its report deadline is settled within the grace."""
    return on_database(ctx, "finalize_backlog", _finalize_backlog)


async def _rating_backlog(db: Database) -> CheckResult:
    now = utc_now()
    reading = await rating_backlog(db)
    oldest: datetime | None = reading.oldest_due_at
    if reading.due == 0 or oldest is None or now - oldest <= FINALIZE_GRACE:
        return check_result(
            "rating_backlog",
            CheckStatus.PASS,
            f"the rater is keeping up: {reading.due} billable usage record(s) "
            "waiting, none longer than the grace",
            metric_value=str(reading.due),
        )
    return check_result(
        "rating_backlog",
        CheckStatus.WARN,
        f"{reading.due} billable usage record(s) not rated; the oldest was "
        f"taken {int((now - oldest).total_seconds())} s ago",
        hint="Ratings run on the job queue marketplace.rating (RateRequest "
        "jobs): check /ready's marketplace.rating and its dead letters (`hyper "
        "jobs jobs list --queue marketplace.rating --state crashed`); "
        "hyperdjango_marketplace_rating_oldest_wait_seconds shows the lag.",
        metric_value=str(reading.due),
    )


def rating_backlog_check(ctx: DoctorContext) -> list[CheckResult]:
    """The rater keeps up with ingest: no billable usage waits long unrated."""
    return on_database(ctx, "rating_backlog", _rating_backlog)


def open_issues(ctx: DoctorContext) -> list[CheckResult]:
    """No unratable request waits, and no issue has been open too long."""
    return on_database(ctx, "open_issues", _open_issues)


def stuck_batches(ctx: DoctorContext) -> list[CheckResult]:
    """No batch item stays pending long past its window's end."""
    return on_database(ctx, "stuck_batches", _stuck_batches)


@dataclass(frozen=True, slots=True)
class WaitingReview:
    """One listing waiting on the operator's review, and how long since it
    was submitted."""

    listing_id: int
    name: str
    waited: timedelta


def evaluate_reviews(waiting: list[WaitingReview], total: int) -> CheckResult:
    """The review queue's verdict: every listing named with its age, oldest
    first (up to :data:`REVIEWS_SHOWN`); WARN once one has waited past
    :data:`REVIEW_STALE`."""
    if total == 0:
        return check_result(
            "listings_in_review",
            CheckStatus.PASS,
            "no listing is waiting on review",
            metric_value="0",
        )
    detail = "; ".join(
        f"listing {w.listing_id} ({w.name}): {naturaldelta(delta_seconds(w.waited))}"
        for w in waiting[:REVIEWS_SHOWN]
    ) + (f"; and {total - REVIEWS_SHOWN} more" if total > REVIEWS_SHOWN else "")
    oldest = waiting[0].waited if waiting else timedelta(0)
    if oldest > REVIEW_STALE:
        stale = sum(1 for w in waiting if w.waited > REVIEW_STALE)
        return check_result(
            "listings_in_review",
            CheckStatus.WARN,
            f"{total} listing(s) wait on review; {stale} for longer than "
            f"{naturaldelta(delta_seconds(REVIEW_STALE), style=DeltaStyle.EXACT)} (the oldest {naturaldelta(delta_seconds(oldest))})",
            detail=detail,
            hint="A provider's listing sells nothing until the operator "
            "approves or rejects it: /portal/operator/reviews (listing.review).",
            metric_value=str(total),
        )
    return check_result(
        "listings_in_review",
        CheckStatus.PASS,
        f"{total} listing(s) wait on review, none longer than "
        f"{naturaldelta(delta_seconds(REVIEW_STALE), style=DeltaStyle.EXACT)} (the oldest {naturaldelta(delta_seconds(oldest))})",
        detail=detail,
        metric_value=str(total),
    )


async def _listings_in_review(db: Database) -> CheckResult:
    now = utc_now()
    queue = Listing.objects.using(db).filter(state=ListingState.IN_REVIEW)
    total = await queue.count()
    listings = await queue.order_by("updated_at", "id").limit(REVIEWS_READ).all()
    reviews = await latest_reviews([listing.id for listing in listings], db)
    waiting = sorted(
        (
            WaitingReview(
                listing.id,
                listing.display_name,
                now
                - (
                    reviews[listing.id].created_at
                    if listing.id in reviews
                    else listing.updated_at
                ),
            )
            for listing in listings
        ),
        key=lambda w: -w.waited,
    )
    return evaluate_reviews(waiting, total)


def listings_in_review(ctx: DoctorContext) -> list[CheckResult]:
    """The listings waiting on the operator's review, each with its age."""
    return on_database(ctx, "listings_in_review", _listings_in_review)


async def _settlement_reconciliation(db: Database) -> CheckResult:
    periods = await closed_periods(db, limit=RECONCILED_PERIODS)
    found: list[str] = []
    for period in periods:
        found.extend(await reconcile(period, db))
    if not found:
        return check_result(
            "settlement_reconciliation",
            CheckStatus.PASS,
            f"each of the {len(periods)} most recent closed settlement period(s) "
            "still reconciles: its statements are its lines, and its parties sum "
            "to 0",
            metric_value="0",
        )
    shown = found[:UNBALANCED_SHOWN]
    return check_result(
        "settlement_reconciliation",
        CheckStatus.FAIL,
        f"{len(found)} finding(s) in closed settlement periods",
        detail="; ".join(shown),
        hint="A closed period's lines and statements are append-only and new "
        "lines are posted in open periods only, so a finding here was written "
        "around the verbs (a session with the triggers off, a line inserted by "
        "hand): the statements issued for that period no longer describe it.",
        metric_value=str(len(found)),
    )


async def _settlement_close_due(db: Database) -> CheckResult:
    now = utc_now()
    nexts = await next_closes(now, db)
    blocked = [n for n in nexts if n.findings]
    if blocked:
        first = blocked[0]
        return check_result(
            "settlement_close_due",
            CheckStatus.FAIL,
            f"{len(blocked)} book(s) cannot close their next period: "
            + ", ".join(n.label for n in blocked)
            + " — it does not reconcile, and every later period waits for it",
            detail=f"{first.label}: " + "; ".join(first.findings[:UNBALANCED_SHOWN]),
            hint="Periods close in order and never over books that do not add "
            "up: post the correction in the open period (or repair the lines "
            "written around the verbs), then close it; "
            "hyperdjango_marketplace_period_closes_total{result=unreconciled} "
            "counts the refused attempts.",
            metric_value=str(len(blocked)),
        )
    due = await periods_due(now, CLOSE_GRACE, db)
    # The next period of each book, when it is past the grace: an empty month
    # between the last close and the months with lines is the next to close
    # too, and nothing after it closes first.
    late = [n.label for n in nexts if period_end(n.period) + CLOSE_GRACE <= now]
    due = list(dict.fromkeys([*late, *due]))
    if not due:
        return check_result(
            "settlement_close_due",
            CheckStatus.PASS,
            f"no settlement period with lines ended more than "
            f"{CLOSE_GRACE.days} days ago unclosed",
            metric_value="0",
        )
    return check_result(
        "settlement_close_due",
        CheckStatus.WARN,
        f"{len(due)} settlement period(s) ended more than {CLOSE_GRACE.days} "
        "days ago and are not closed"
        + (f"; next to close: {', '.join(late)}" if late else ""),
        detail=", ".join(due[:UNBALANCED_SHOWN]),
        hint="Close them in order (POST /api/settlement/close): customers are "
        "not invoiced, providers not settled and reserves not released until "
        "then.",
        metric_value=str(len(due)),
    )


def settlement_reconciliation(ctx: DoctorContext) -> list[CheckResult]:
    """Every closed settlement period's statements still match its lines, and
    its parties sum to zero."""
    return on_database(ctx, "settlement_reconciliation", _settlement_reconciliation)


async def _remap_backlog(db: Database) -> CheckResult:
    now = utc_now()
    stale = [b for b in await remap_backlog(db) if now - b.mapped_at > FINALIZE_GRACE]
    if not stale:
        return check_result(
            "remap_backlog",
            CheckStatus.PASS,
            "every mapped metric code has reached every request that carried it",
            metric_value="0",
        )
    return check_result(
        "remap_backlog",
        CheckStatus.WARN,
        f"{len(stale)} mapped code(s) still wait to re-rate the requests that "
        "carried them",
        detail="; ".join(f"{b.code}: {b.waiting} request(s)" for b in stale),
        hint="A mapping's re-rating runs on the job queue marketplace.rating "
        "(RemapMetric jobs): check /ready's marketplace.rating and its dead letters; "
        "a redelivered job decides only the requests still waiting.",
        metric_value=str(sum(b.waiting for b in stale)),
    )


def remap_backlog_check(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "remap_backlog", _remap_backlog)


def settlement_close_due(ctx: DoctorContext) -> list[CheckResult]:
    """No settlement period with lines stays unclosed long after it ended."""
    return on_database(ctx, "settlement_close_due", _settlement_close_due)
