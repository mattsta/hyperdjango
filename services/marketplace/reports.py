"""Settlement: provider reports, the report deadline, finality, and issues.

A request's usage has a settlement clock (the architecture's fourth clock):
the stream trailer is PROVISIONAL, the provider's own report is the better
number, and a deadline frozen at accept (``RequestSnapshot.report_due_at`` =
accept + the frozen contract's ``report_deadline``) says how long the
provider has to send it. This module is the one writer of
``UsageRecord.finality`` (a column-scoped write authority) and of issues.

* :func:`ingest_provider_report` — a provider's report for a request sold on
  one of ITS listings (another provider's request is a 404, as one that does
  not exist), idempotent by the
  provider's generation id. Before the deadline, while the request's usage is
  not yet final, the report is FINAL at once: every other live record of the
  request is superseded, the final usage is metered for the organization's
  usage page, and the rater is enqueued in the same transaction — it reverses
  the trailer's lines and writes the report's (one reversal bundle, one
  rating; the report wins) — and a pending request is completed by it. After
  the deadline, once the usage is final, or for a batch item whose window
  closed with no usage (it expired, billed nothing), it re-rates nothing: the
  report is kept DISPUTED and an issue is opened, so a customer's lines never
  move under an invoice without a decision.

* :func:`finalize_due_usage` — the scheduled job: every request whose deadline
  has passed and whose usage is still provisional gets its best record made
  FINAL (the others superseded) and its usage metered. Finality does not change
  a price, so nothing is re-rated: the rating of that record is already
  written or already enqueued by its ingest.

* :func:`accept_issue` / :func:`reject_issue` — the operator's verbs. An
  acceptance writes an ``adjustment`` usage record carrying the disputed
  report's numbers (final; it outranks every report), supersedes what it
  corrects and enqueues the rater, which reverses the request's lines and
  writes the adjustment's. A rejection supersedes the disputed report. Either
  way the issue's state moves on its interval ledger, with who and why.

Every verb locks the request row first (``FOR UPDATE``), the lock the rater
takes too, so a report, the finalize job, an issue decision and a rating of
one request never interleave.

The organization's usage page counts usage once, when it becomes final
(idempotency key ``{request uid}:final``), on the account recorded as the
request's first :class:`~services.marketplace.models.MeteredUsage` row. An
accepted issue corrects the money on the ledger (the rater) and the usage in
the same decision: a signed correction of that final event
(``MeterEngine.correct``, key ``{issue uid}:meter``) by the difference
between the adjustment's counts and what was metered — lowered or raised,
exactly once (:func:`meter_or_correct`).

Usage:
    taken = await ingest_provider_report(provider, report, enqueue_rating=rate,
                                         engine=engine, db=db)
    run = await finalize_due_usage(engine=engine, db=db)
    state = await accept_issue(issue_uid, by=admin_id, note="agreed",
                               enqueue_rating=rate, db=db)
"""

import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Exists, OuterRef, Q
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.metering import (
    CorrectsEvent,
    MeterEngine,
    MeterInactiveError,
    MeterValue,
    member_account,
    org_account,
)
from hyperdjango.metrics_catalog import MeasuredBy, metric_of, normalise_usage
from hyperdjango.pricing import PRICING_CONTEXT, quantity
from hyperdjango.query import QuerySet
from hyperdjango.types import JSONValue
from hyperdjango.units import UnitError
from hyperdjango.write_authority import authority_objects
from services.marketplace.issues import (
    Actor,
    IssueClosed,
    IssueView,
    LockedIssue,
    check_move,
    issue_views,
    lock_issue,
    move,
    open_issue,
    refuse_closed_window,
    request_subject,
)
from services.marketplace.market import (
    USAGE_METER,
    MarketNotFound,
    load_card,
    unresolved_prices,
)
from services.marketplace.models import (
    QUANTITY_MAX,
    FundedBy,
    InferenceRequest,
    IssueKind,
    IssueParty,
    IssueState,
    MeteredUsage,
    MetricDirection,
    MetricKind,
    MetricMapping,
    MetricRemap,
    Provider,
    Rating,
    RemapOutcome,
    RequestSnapshot,
    UnmappedMetric,
    UnmappedReason,
    UsageFinality,
    UsageIssue,
    UsageMetric,
    UsageRecord,
    UsageSource,
)
from services.marketplace.observability import (
    FINALIZED,
    PROVIDER_REPORTS,
    REMAPS,
    USAGE_METERED,
    BacklogReading,
    FinalizeResult,
    MeteredAccount,
    record_backlog,
    record_rating_backlog,
)
from services.marketplace.policy import (
    Reporter,
    canonical_usage,
    load_metrics,
    metric_adapter,
    report_catalog,
    resolve_report,
)
from services.marketplace.rating import (
    SOURCE_RANK,
    RatingOutcome,
    RatingRefused,
    UnbalancedLedger,
    current_usage,
    rate_request,
    release_hold,
    usage_quantities,
)
from services.marketplace.settlement import post_issue_credit
from services.marketplace.traffic import (
    UsageConflict,
    complete_request,
    item_closed,
    locked_request,
    request_closed,
    taken_before,
    timed_out,
    usage_instant,
    write_usage_rows,
)

MAX_GENERATION_ID = 150
"""The longest generation id a provider may name its report by."""

FINALIZE_BATCH = 500
"""How many due records the finalize job reads at a time."""

FINALIZE_BUDGET = timedelta(seconds=45)
"""How long one run of the finalize job keeps reading batches. The job runs
every minute, so a run that ends inside its minute leaves the next tick to
start clean; a backlog larger than a run drains over consecutive runs, and the
backlog gauges show it."""

_THIS = sys.modules[__name__]

_LIVE: frozenset[UsageFinality] = frozenset(
    {UsageFinality.PROVISIONAL, UsageFinality.FINAL}
)
"""Finalities a later, better record replaces."""

_BILLABLE_SOURCES: tuple[UsageSource, ...] = tuple(SOURCE_RANK)


# ── Refusals ─────────────────────────────────────────────────────────────────


class ReportRefused(ValueError):
    """A provider report (or an operator's corrected usage) that cannot be
    taken as stated."""


class IssueNotAcceptable(ValueError):
    """An issue whose kind has nothing to accept as asked (an unratable
    request has no usage its frozen terms can price; a job or a statement
    line has no usage to re-rate); it is decided by rejecting it, or accepted
    with a credit."""


register_exception_status(ReportRefused, 400, safe_detail=True)
register_exception_status(IssueNotAcceptable, 409, safe_detail=True)


# ── Records ──────────────────────────────────────────────────────────────────


def _records() -> QuerySet:
    """``UsageRecord`` written as its finality's authority."""
    return authority_objects(UsageRecord, _THIS)


async def _set_finality(
    record_ids: Sequence[int], finality: UsageFinality, db: Database
) -> None:
    if record_ids:
        await (
            _records()
            .using(db)
            .filter(id__in=sorted(record_ids))
            .update(finality=finality)
        )


async def meter_final_usage(
    snapshot: RequestSnapshot,
    uid: str,
    record: UsageRecord,
    engine: MeterEngine,
    db: Database,
) -> MeteredAccount:
    """Count ``record``'s usage on the organization's usage page, once; the
    account it was counted against.

    What is counted is every quantity the record states or implies
    (:func:`_metered`) on the usage meter (:data:`USAGE_METER`) — the one
    request, input and output tokens, reasoning tokens, seconds of audio,
    characters … each the metric's canonical quantity, the meter's dimension
    for each added the first time it is recorded. The account is the member
    who sent the request inside its organization (so the member split and the
    organization total both see it), or the organization itself; the event
    lands in the period the usage happened in. Idempotent by ``{uid}:final``:
    a request is counted once however many times its usage is made final.

    A member who has left the organization has a deactivated account that
    records nothing (the organization layer's rule: what was spent stays, and
    the account records no more). Usage that happened while they were a member
    is the organization's, so it is counted on the organization's account —
    the organization total is the same, only the member split loses it. When
    the organization's account is deactivated too (the organization is being
    deleted) the usage is counted nowhere: finality is the settlement clock's
    and the money is on the ledger either way, so the request still settles;
    the skip is counted and logged, never raised into the caller.

    The account it landed on and the quantities are recorded as the
    request's first :class:`~services.marketplace.models.MeteredUsage` row,
    so a later correction (:func:`meter_or_correct`) reaches the same event
    on the same account however the membership has moved since.
    """
    counts = await _metered(record, engine, db)
    accounts = [(org_account(snapshot.org_id), MeteredAccount.ORG)]
    if snapshot.user_id is not None:
        accounts.insert(
            0,
            (member_account(snapshot.user_id, snapshot.org_id), MeteredAccount.MEMBER),
        )
    key = final_event_key(uid)
    for account, metered in accounts:
        try:
            await engine.record(
                USAGE_METER,
                account,
                dict(counts),
                idempotency_key=key,
                recorded_at=record.occurred_at,
            )
        except MeterInactiveError as exc:
            if exc.subject == "meter":
                break
            continue
        await insert_new_rows(
            MeteredUsage,
            [
                MeteredUsage(
                    request_id=snapshot.request_id,
                    idempotency_key=key,
                    account_id=account,
                    metrics=_exact(counts),
                )
            ],
            conflict=("idempotency_key",),
            db=db,
        )
        USAGE_METERED.inc_tuple((metered.value,))
        return metered
    USAGE_METERED.inc_tuple((MeteredAccount.UNMETERED.value,))
    logger.warning(
        "marketplace: request {request}'s final usage is counted on no usage "
        "page: its organization's metering account is deactivated",
        request=uid,
    )
    return MeteredAccount.UNMETERED


def final_event_key(uid: str) -> str:
    """The idempotency key of request ``uid``'s final-usage meter event."""
    return f"{uid}:final"


def _exact(values: Mapping[str, Decimal]) -> dict[str, str]:
    """Quantities by metric code as their exact decimal strings."""
    return {code: str(quantity(value)) for code, value in values.items()}


async def _metered(
    record: UsageRecord, engine: MeterEngine, db: Database
) -> dict[str, Decimal]:
    """What of ``record``'s usage goes on the usage meter: every quantity it
    states or implies (the sums solved, the one request —
    :func:`~services.marketplace.rating.usage_quantities`), nonzero, that the
    customer may be shown (a catalog metric that is not the router's
    internal processing), each a dimension of the meter — added the first
    time the code is recorded (``MeterEngine.add_dimensions``: one statement
    then, none after), recording the metric's canonical quantity."""
    _, usage = await usage_quantities(record, db)
    wanted = {code: q for code, q in usage.items() if q > 0}
    if not wanted:
        return {}
    catalog = await load_metrics(set(wanted), db)
    shown = {
        code: q
        for code, q in sorted(wanted.items())
        if code in catalog and catalog[code].direction is not MetricDirection.INTERNAL
    }
    if shown:
        await engine.add_dimensions(
            USAGE_METER, [metric_of(code).dimension_spec() for code in shown]
        )
    return shown


async def meter_or_correct(
    snapshot: RequestSnapshot,
    uid: str,
    record: UsageRecord,
    *,
    key: str,
    reason: str,
    engine: MeterEngine,
    db: Database,
) -> None:
    """Make the usage page say ``record``'s quantities for request ``uid``.

    Not metered yet: meter it now (:func:`meter_final_usage`). Metered
    already — the request is being re-rated to ``record`` after its usage was
    final (an accepted issue): correct the final event by the difference
    between ``record``'s quantities and what the page was told (the sum of
    the request's :class:`~services.marketplace.models.MeteredUsage` rows),
    on the account the event landed on, in the caller's transaction
    (``MeterEngine.correct``, a signed correction — it may lower or raise).
    ``key`` names the correction (the issue it follows), so the same decision
    corrects once; only the metrics that differ are corrected. A request
    metered on no account (its organization's account was deactivated) is
    corrected nowhere. The money is the rater's; this moves usage only."""
    metered = (
        await MeteredUsage.objects.using(db)
        .filter(request_id=snapshot.request_id)
        .order_by("id")
        .all()
    )
    if not metered:
        await meter_final_usage(snapshot, uid, record, engine, db)
        return
    was: dict[str, Decimal] = {}
    for row in metered:
        for code, told in row.metrics.items():
            was[code] = PRICING_CONTEXT.add(was.get(code, Decimal(0)), Decimal(told))
    now = await _metered(record, engine, db)
    moved: dict[str, Decimal] = {
        code: PRICING_CONTEXT.subtract(
            now.get(code, Decimal(0)), was.get(code, Decimal(0))
        )
        for code in sorted({*now, *was})
        if now.get(code, Decimal(0)) != was.get(code, Decimal(0))
    }
    if not moved:
        return
    account = metered[0].account_id
    deltas: dict[str, MeterValue] = dict(moved)
    await engine.correct(
        USAGE_METER,
        account,
        CorrectsEvent(final_event_key(uid)),
        deltas,
        idempotency_key=key,
        reason=reason,
        db=db,
    )
    exact = _exact(moved)
    await insert_new_rows(
        MeteredUsage,
        [
            MeteredUsage(
                request_id=snapshot.request_id,
                idempotency_key=key,
                account_id=account,
                metrics=exact,
            )
        ],
        conflict=("idempotency_key",),
        db=db,
    )
    logger.info(
        "marketplace: request {request}'s metered usage corrected by {deltas} "
        "({reason})",
        request=uid,
        deltas=exact,
        reason=reason,
    )


async def _finalize_locked(
    request: InferenceRequest,
    snapshot: RequestSnapshot,
    records: Sequence[UsageRecord],
    engine: MeterEngine,
    db: Database,
) -> bool:
    """Make the request's best record final and supersede its other live ones
    (an estimate, a trailer a report replaced); meter it when it became
    final here. Disputed records are an open issue's and stay as they are.
    Whether this call made the request's usage final."""
    best = current_usage(records)
    if best is None:
        return False
    others = [
        r.id
        for r in records
        if r.id != best.id and r.finality is UsageFinality.PROVISIONAL
    ]
    await _set_finality(others, UsageFinality.SUPERSEDED, db)
    if best.finality is UsageFinality.FINAL:
        return False
    await _set_finality([best.id], UsageFinality.FINAL, db)
    best.finality = UsageFinality.FINAL
    await meter_final_usage(snapshot, request.uid, best, engine, db)
    return True


# ── Provider reports ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ProviderReport:
    """A provider's report of what one request used, from its own system.

    ``generation_id`` is the provider's id for this report — the report's
    idempotency key. ``metrics`` are quantities (each in its metric's
    reporting unit, or the unit ``units`` names for it) and ``facts`` output
    facts, by metric code, as the router's report carries them.
    """

    request_uid: str
    generation_id: str
    metrics: dict[str, int]
    facts: dict[str, str] = field(default_factory=dict)
    occurred_at: datetime | None = None
    units: dict[str, str] = field(default_factory=dict)


class ReportOutcome(Enum):
    """What a provider report did: re-rated the request (``superseded``),
    opened an issue (``issue_opened``), or nothing (``duplicate``)."""

    SUPERSEDED = "superseded"
    ISSUE_OPENED = "issue_opened"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class ReportTaken:
    """A provider report as taken: its record, what it did, the issue it
    opened when it came too late, and the codes quarantined with it."""

    record: UsageRecord
    request: InferenceRequest
    outcome: ReportOutcome
    issue: UsageIssue | None = None
    unmapped: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "request_id": self.request.uid,
            "usage_record_id": self.record.id,
            "idempotency_key": self.record.idempotency_key,
            "finality": self.record.finality.value,
            "outcome": self.outcome.value,
            "issue_id": None if self.issue is None else self.issue.uid,
            "unmapped": list(self.unmapped),
            "duplicate": self.outcome is ReportOutcome.DUPLICATE,
        }


def report_key(provider_id: int, generation_id: str) -> str:
    """The idempotency key of a provider's report: its generation id,
    namespaced by the provider so two providers' ids never collide."""
    return f"provider:{provider_id}:{generation_id}"


async def ingest_provider_report(
    provider: Provider,
    report: ProviderReport,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    engine: MeterEngine,
    db: Database,
) -> ReportTaken:
    """Take ``provider``'s report of one of its requests (see the module
    docstring for what it does before and after the deadline).

    Refused as the 404 of a request that does not exist for a request sold on
    another provider's listing, :class:`ReportRefused` (400) for a missing or
    over-long generation id, an empty report, an internal meter or a metric
    the router or the platform measures (``request_duration``,
    ``characters_in`` — never the provider's to state), quantities the
    platform refuses (a unit of another dimension, parts above their total),
    and a sum stated without the parts the request's card prices; and — for a
    generation id already taken with different numbers — as
    :class:`~services.marketplace.traffic.UsageConflict` (409). The same
    report again is a duplicate and does nothing.
    """
    if not 0 < len(report.generation_id) <= MAX_GENERATION_ID:
        raise ReportRefused(
            f"a report names its generation id, 1 to {MAX_GENERATION_ID} characters"
        )
    if not report.metrics and not report.facts:
        raise ReportRefused("a usage report names at least one metric")
    catalog = await report_catalog({*report.metrics, *report.facts}, db)
    internal = sorted(
        code
        for code in (*report.metrics, *report.facts)
        if code in catalog.metrics
        and catalog.metrics[code].direction is MetricDirection.INTERNAL
    )
    if internal:
        raise ReportRefused(
            f"{', '.join(internal)} is observed by the router, never reported by "
            "a provider"
        )
    router_only = sorted(
        f"{code} (measured by the {measured.value})"
        for code in report.metrics
        if code in catalog.metrics
        and catalog.metrics[code].kind is MetricKind.QUANTITY
        and (measured := metric_adapter(catalog.metrics[code]).measured_by)
        in (MeasuredBy.ROUTER, MeasuredBy.PLATFORM)
    )
    if router_only:
        raise ReportRefused(
            f"{', '.join(router_only)}: a provider reports what it measures, "
            "never what the platform measures"
        )
    resolved = resolve_report(
        catalog.metrics,
        report.metrics,
        report.facts,
        Reporter.PROVIDER,
        catalog.aliases,
        report.units,
    )
    unmapped = tuple(resolved.unmapped_codes)
    found = (
        await InferenceRequest.objects.using(db).filter(uid=report.request_uid).first()
    )
    if found is None:
        raise MarketNotFound(f"request {report.request_uid} does not exist")
    snapshot = (
        await RequestSnapshot.objects.using(db).filter(request_id=found.id).first()
    )
    if snapshot is None:
        raise MarketNotFound(f"request {report.request_uid} was never accepted")
    if snapshot.provider_id != provider.id:
        # Another provider's sale is the 404 of a request that does not
        # exist: an organization sees its own sales only.
        raise MarketNotFound(f"request {report.request_uid} does not exist")
    unresolved = unresolved_prices(
        (await load_card(snapshot.rate_card_id, db)).priced, resolved.usage
    )
    if unresolved:
        raise ReportRefused("; ".join(unresolved))
    key = report_key(provider.id, report.generation_id)
    occurred = usage_instant(report.occurred_at, snapshot)

    async with db.transaction():
        request = await locked_request(found.id, db)
        records = await UsageRecord.objects.using(db).filter(request_id=found.id).all()
        replay = next((r for r in records if r.idempotency_key == key), None)
        if replay is not None:
            existing = await taken_before(
                key, report.metrics, report.units, report.facts, db
            )
            PROVIDER_REPORTS.inc_tuple((ReportOutcome.DUPLICATE.value,))
            return ReportTaken(
                existing, request, ReportOutcome.DUPLICATE, None, unmapped
            )
        now = utc_now()
        # A batch item whose window closed with no usage expired, and a
        # request past its answer deadline failed (each billed nothing): a
        # report of it is a claim against that, for the operator.
        late = (
            now >= snapshot.report_due_at
            or any(r.finality is UsageFinality.FINAL for r in records)
            or request_closed(request, now)
        )
        if late:
            # A late report is the provider's claim against what was settled:
            # past the dispute window of the period that stated the request,
            # it is refused (409), never an issue on a settled period.
            await refuse_closed_window(await request_subject(request, snapshot, db), db)
        written = await insert_new_rows(
            UsageRecord,
            [
                UsageRecord(
                    idempotency_key=key,
                    request_id=request.id,
                    offer_id=snapshot.offer_id,
                    source=UsageSource.PROVIDER_REPORT,
                    finality=UsageFinality.DISPUTED if late else UsageFinality.FINAL,
                    occurred_at=occurred,
                    report_due_at=snapshot.report_due_at,
                    facts=dict(resolved.facts),
                    reported=dict(report.metrics),
                    units=dict(report.units),
                )
            ],
            conflict=("idempotency_key",),
            db=db,
        )
        if not written:
            await _refuse_generation_reuse(key, request, report, db)
            existing = await taken_before(
                key, report.metrics, report.units, report.facts, db
            )
            PROVIDER_REPORTS.inc_tuple((ReportOutcome.DUPLICATE.value,))
            return ReportTaken(
                existing, request, ReportOutcome.DUPLICATE, None, unmapped
            )
        record = written[0]
        await write_usage_rows(record, resolved, db)
        if late:
            PROVIDER_REPORTS.inc_tuple((ReportOutcome.ISSUE_OPENED.value,))
            issue = await _open_issue(
                request,
                snapshot,
                record,
                IssueParty.PROVIDER,
                IssueKind.LATE_REPORT,
                f"provider report {report.generation_id} arrived after the "
                + (
                    "batch item's window closed with no usage (it expired)"
                    if item_closed(request, now)
                    else "request timed out unreported (it failed, billed nothing)"
                    if timed_out(request, now)
                    else "request's usage was final (due "
                    f"{snapshot.report_due_at.isoformat()})"
                ),
                db,
            )
            return ReportTaken(
                record, request, ReportOutcome.ISSUE_OPENED, issue, unmapped
            )
        PROVIDER_REPORTS.inc_tuple((ReportOutcome.SUPERSEDED.value,))
        await _set_finality(
            [r.id for r in records if r.finality in _LIVE],
            UsageFinality.SUPERSEDED,
            db,
        )
        await complete_request(request, db)
        await meter_or_correct(
            snapshot,
            request.uid,
            record,
            key=f"{key}:meter",
            reason=f"provider report {report.generation_id}",
            engine=engine,
            db=db,
        )
        await enqueue_rating(request.id)
        return ReportTaken(record, request, ReportOutcome.SUPERSEDED, None, unmapped)


async def _refuse_generation_reuse(
    key: str, request: InferenceRequest, report: ProviderReport, db: Database
) -> None:
    """Refuse a generation id the provider already reported for ANOTHER
    request (:class:`~services.marketplace.traffic.UsageConflict`, 409): the
    key names one report of one request, so the same id on a second request
    is a collision in the provider's system, never a duplicate of the first
    — answering it as one would drop this request's usage silently."""
    taken = await UsageRecord.objects.using(db).filter(idempotency_key=key).first()
    if taken is not None and taken.request_id != request.id:
        raise UsageConflict(
            f"generation id {report.generation_id!r} was already reported for "
            "another request; a generation id names one request's report"
        )


# ── The finalize job ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FinalizeRun:
    """One run of the finalize job: the instant it finalized at, the requests
    it made final and the ones it could not settle (by row id, in the order it
    reached them), and whether it stopped with more due (its time budget ran
    out with a full batch read)."""

    at: datetime
    settled: tuple[int, ...]
    failed: tuple[int, ...]
    more: bool

    @property
    def finalized(self) -> int:
        return len(self.settled)


async def finalize_due_usage(
    *,
    engine: MeterEngine,
    db: Database,
    at: datetime | None = None,
    batch: int = FINALIZE_BATCH,
    budget: timedelta = FINALIZE_BUDGET,
) -> FinalizeRun:
    """Make final the usage of every request whose report deadline is at or
    before ``at`` (now) and whose billable usage is still provisional.

    Reads the index range (``finality``, ``report_due_at``) a batch at a
    time, keyset-paged by ``(report_due_at, id)``, and keeps reading until a
    batch comes back short or ``budget`` is spent — so throughput is what the
    database can settle, not one batch a tick. Each request is settled in its
    own transaction under the request's lock: the best record final, the rest
    superseded, the final usage metered. The keyset moves past every record a
    batch read, so a request that fails is not read again in the same run.

    One request is one unit: a request that cannot be settled rolls back its
    own transaction, is counted (``finalize_total{result=failed}``) and logged,
    and the run goes on to the next — it stays provisional and is tried again
    on the next run, where it keeps the backlog's oldest-due gauge growing
    until someone looks. It never stops the requests behind it.
    """
    when = at if at is not None else utc_now()
    started = monotonic()
    settled: list[int] = []
    failed: list[int] = []
    seen: set[int] = set()
    after: UsageRecord | None = None
    more = False
    while True:
        due_qs = _due(when, db)
        if after is not None:
            due_qs = due_qs.filter(
                Q(report_due_at__gt=after.report_due_at)
                | Q(report_due_at=after.report_due_at, id__gt=after.id)
            )
        due = await due_qs.order_by("report_due_at", "id").limit(batch).all()
        await _settle_batch(due, seen, settled, failed, when, engine, db)
        if len(due) < batch:
            break
        after = due[-1]
        if monotonic() - started >= budget.total_seconds():
            more = True
            break
    await _record_backlog(when, db)
    return FinalizeRun(when, tuple(settled), tuple(failed), more)


async def _settle_batch(
    due: Sequence[UsageRecord],
    seen: set[int],
    settled: list[int],
    failed: list[int],
    when: datetime,
    engine: MeterEngine,
    db: Database,
) -> None:
    """Settle the requests of one batch not settled or tried earlier in the
    run, appending each to ``settled`` or ``failed``."""
    for request_id in dict.fromkeys(r.request_id for r in due):
        if request_id in seen:
            continue
        seen.add(request_id)
        try:
            made_final = await _settle(request_id, when, engine, db)
        # blind-except: one request's failure is its own (docstring)
        except Exception as exc:
            FINALIZED.inc_tuple((FinalizeResult.FAILED.value,))
            failed.append(request_id)
            logger.warning(
                "marketplace: the finalize job could not settle request {id}: "
                "{error!r}; it stays provisional and is tried on the next run",
                id=request_id,
                error=exc,
            )
            continue
        if made_final:
            FINALIZED.inc_tuple((FinalizeResult.SETTLED.value,))
            settled.append(request_id)


async def _settle(
    request_id: int, when: datetime, engine: MeterEngine, db: Database
) -> bool:
    """Settle one due request in its own transaction; whether its usage was
    made final here."""
    async with db.transaction():
        request = await locked_request(request_id, db)
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request_id)
            .first()
        )
        if snapshot is None or snapshot.report_due_at > when:
            return False
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request_id).all()
        )
        return await _finalize_locked(request, snapshot, records, engine, db)


def _due(when: datetime, db: Database) -> QuerySet:
    """Billable records past their deadline and still provisional."""
    return UsageRecord.objects.using(db).filter(
        finality=UsageFinality.PROVISIONAL,
        report_due_at__lte=when,
        source__in=list(_BILLABLE_SOURCES),
    )


async def finalize_backlog(when: datetime, db: Database) -> BacklogReading:
    """What is due at ``when`` and not yet settled: how many billable usage
    records are past their deadline and still provisional, and the oldest
    deadline among them — what the job leaves, and what the doctor reads."""
    left = _due(when, db)
    oldest = await left.order_by("report_due_at", "id").first()
    return BacklogReading(
        await left.count(), None if oldest is None else oldest.report_due_at
    )


async def _record_backlog(when: datetime, db: Database) -> None:
    """What is still due after a run, for the backlog gauges."""
    reading = await finalize_backlog(when, db)
    record_backlog(reading.due, reading.oldest_due_at)
    lag = await rating_backlog(db)
    record_rating_backlog(lag.due, lag.oldest_due_at)


def _unrated() -> QuerySet:
    """Billable usage the rater has not rated: a live record of a billable
    source (the request's usage, or one about to be replaced) with no rating
    of its own and no issue holding it (an unratable one waits for the
    operator, not the rater)."""
    return (
        UsageRecord.objects.filter(
            finality__in=sorted(_LIVE, key=lambda f: f.value),
            source__in=list(_BILLABLE_SOURCES),
        )
        .exclude(Exists(Rating.objects.filter(usage_record_id=OuterRef("id"))))
        .exclude(Exists(UsageIssue.objects.filter(usage_record_id=OuterRef("id"))))
    )


async def rating_backlog(db: Database) -> BacklogReading:
    """How far the rater is behind ingest: how many billable usage records
    have no rating yet, and when the oldest was taken — the rating queue's
    lag (a record rated within seconds is normal; one waiting minutes means
    the rating queue is stopped or cannot keep up)."""
    left = _unrated().using(db)
    oldest = await left.order_by("created_at", "id").first()
    return BacklogReading(
        await left.count(), None if oldest is None else oldest.created_at
    )


# ── The rater's permanent refusals ───────────────────────────────────────────


async def rate_or_hold(request_id: int, *, db: Database) -> RatingOutcome | None:
    """Run the rater; a refusal it will always answer the same becomes an
    issue for the operator instead of an error for the queue.

    :class:`~services.marketplace.rating.RatingRefused` and
    :class:`~services.marketplace.rating.UnbalancedLedger` are functions of the
    request's frozen card and contract and its usage — none of which a retry
    changes — so retrying them only dead-letters the task five times over and
    opens the rating queue's circuit for every customer. Here the rater's
    transaction has rolled back (nothing was written), the request's current
    usage gets an ``unratable`` issue (one per usage record: a run again, or a
    duplicate task, opens nothing new), the refusal is logged at error and
    counted, and the call returns normally. ``None`` when the rater refused.
    Anything else the rater raises (a lost connection, a lock timeout) is
    transient and propagates, so the queue retries it.

    A rating written on usage whose measured input tokens fall outside the
    band the frozen offer was chosen for, or whose measured context passed
    the context limit the deployment promised at accept
    (``RatingOutcome.mismatch``), stands —
    it priced what was measured — and a ``declaration_mismatch`` issue tells
    the operator the offer was bought on a declaration the request did not
    keep.
    """
    try:
        outcome = await rate_request(request_id, db=db)
    except (RatingRefused, UnbalancedLedger) as exc:
        refusal = exc
    else:
        if outcome.written and outcome.rating_id is not None and outcome.mismatch:
            await _report_mismatch(request_id, outcome.rating_id, outcome.mismatch, db)
        return outcome
    async with db.transaction():
        request = await locked_request(request_id, db)
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request_id)
            .first()
        )
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request_id).all()
        )
        usage = current_usage(records)
        logger.error(
            "marketplace: request {request} cannot be rated on its frozen terms "
            "and is held for the operator: {error}",
            request=request.uid,
            error=str(refusal),
        )
        if snapshot is not None and usage is not None:
            await _open_issue(
                request,
                snapshot,
                usage,
                IssueParty.PLATFORM,
                IssueKind.UNRATABLE,
                str(refusal),
                db,
            )
    return None


async def _report_mismatch(
    request_id: int, rating_id: int, detail: str, db: Database
) -> None:
    """Open the ``declaration_mismatch`` issue on the usage record the rating
    priced."""
    async with db.transaction():
        request = await locked_request(request_id, db)
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request_id)
            .first()
        )
        rating = await Rating.objects.using(db).filter(id=rating_id).first()
        usage = (
            None
            if rating is None
            else await UsageRecord.objects.using(db)
            .filter(id=rating.usage_record_id)
            .first()
        )
        if snapshot is not None and usage is not None:
            await _open_issue(
                request,
                snapshot,
                usage,
                IssueParty.PLATFORM,
                IssueKind.DECLARATION_MISMATCH,
                detail,
                db,
            )


# ── Issues ───────────────────────────────────────────────────────────────────


async def _open_issue(
    request: InferenceRequest,
    snapshot: RequestSnapshot,
    record: UsageRecord,
    opened_by: IssueParty,
    kind: IssueKind,
    detail: str,
    db: Database,
) -> UsageIssue:
    """Open an issue about ``record`` of ``request`` (the issues module's
    verb, with the request as its subject), or answer the one already open
    about it."""
    return await open_issue(
        await request_subject(request, snapshot, db),
        opened_by=opened_by,
        kind=kind,
        detail=detail,
        usage_record_id=record.id,
        db=db,
    )


CORRECTABLE: frozenset[IssueKind] = frozenset(
    {IssueKind.USAGE_DISPUTE, IssueKind.QUALITY}
)
"""The kinds of request issue an operator may accept with corrected usage
(``metrics``) — the request is re-rated to it."""


@dataclass(frozen=True, slots=True)
class Acceptance:
    """What an operator's acceptance does besides moving the issue: re-rate
    the request to corrected usage (``metrics``, billable catalog quantities
    by code, each in its metric's reporting unit or the unit ``units`` names
    for it), and/or post a credit (``credit``, funded by ``funded_by``). A
    late report's acceptance always re-rates to the disputed report."""

    metrics: dict[str, int] | None = None
    credit: Decimal | None = None
    funded_by: FundedBy = FundedBy.PLATFORM
    units: dict[str, str] = field(default_factory=dict)


NO_EFFECT = Acceptance()


async def accept_issue(
    issue_uid: str,
    *,
    by: int | None,
    note: str,
    enqueue_rating: Callable[[int], Awaitable[None]],
    engine: MeterEngine,
    db: Database,
    effect: Acceptance = NO_EFFECT,
) -> IssueView:
    """The operator accepts an unsettled issue (the one decider of that
    move), and what the acceptance does commits with it, under the issue's
    locks, in one transaction:

    * a **late report**: an ``adjustment`` usage record (final, key
      ``{issue uid}:adj:1``) with the disputed report's numbers and facts;
      every other live record of the request and the disputed report
      superseded; the usage page corrected (:func:`meter_or_correct`); the
      rater enqueued — it reverses the request's lines and writes the
      adjustment's, in the settlement period open when it runs (a closed
      period's statement is never edited);
    * a **usage dispute or quality issue** with ``effect.metrics``: the same,
      with the operator's corrected counts;
    * any issue with ``effect.credit``: a credit to the party that opened it
      (:func:`services.marketplace.settlement.post_issue_credit`);
    * a declaration mismatch is acknowledged (its lines already price what
      was measured); an unratable issue has nothing to accept
      (:class:`IssueNotAcceptable`, 409 — reject it to write the usage off).

    :class:`~services.marketplace.issues.IssueClosed` (409) when the issue is
    already final."""
    actor = Actor(None, by)
    async with db.transaction():
        locked = await lock_issue(issue_uid, db)
        decider = check_move(locked, IssueState.ACCEPTED, actor)
        issue = locked.issue
        if issue.kind is IssueKind.UNRATABLE:
            raise IssueNotAcceptable(
                f"issue {issue_uid}: the request's usage cannot be priced on its "
                "frozen terms, so there is nothing to re-rate it to; reject the "
                "issue to write the usage off"
            )
        adjustment_id: int | None = None
        if issue.kind is IssueKind.LATE_REPORT or effect.metrics is not None:
            adjustment_id = await _adjust(locked, effect, enqueue_rating, engine, db)
        if effect.credit is not None:
            await post_issue_credit(issue, effect.credit, effect.funded_by, db=db)
        await move(
            locked,
            IssueState.ACCEPTED,
            decider,
            actor=actor,
            note=note,
            db=db,
            adjustment_record_id=adjustment_id,
        )
        return (await issue_views([issue], db))[0]


async def _adjust(
    locked: LockedIssue,
    effect: Acceptance,
    enqueue_rating: Callable[[int], Awaitable[None]],
    engine: MeterEngine,
    db: Database,
) -> int:
    """Make an adjustment usage record the request's final usage (see
    :func:`accept_issue`): the disputed report's numbers for a late report,
    the operator's for a correctable issue. Returns its id."""
    issue, request = locked.issue, locked.request
    if request is None:
        raise IssueNotAcceptable(
            f"issue {issue.uid} is about a {issue.subject.value}: only a "
            "request's usage is re-rated"
        )
    snapshot = (
        await RequestSnapshot.objects.using(db).filter(request_id=request.id).first()
    )
    if snapshot is None:
        raise MarketNotFound(f"issue {issue.uid}: its request was never accepted")
    records = await UsageRecord.objects.using(db).filter(request_id=request.id).all()
    if issue.kind is IssueKind.LATE_REPORT:
        disputed = next((r for r in records if r.id == issue.usage_record_id), None)
        if disputed is None:
            raise MarketNotFound(f"issue {issue.uid}: its usage record is gone")
        rows = (
            await UsageMetric.objects.using(db)
            .filter(usage_record_id=disputed.id)
            .all()
        )
        counts = {m.metric_code: m.quantity for m in rows}
        sent_as = {m.metric_code: m.reported_as for m in rows if m.reported_as}
        occurred, facts = disputed.occurred_at, dict(disputed.facts)
        superseded = {disputed.id}
        quarantined_on: int | None = disputed.id
    else:
        if issue.kind not in CORRECTABLE or effect.metrics is None:
            raise IssueNotAcceptable(
                f"issue {issue.uid} ({issue.kind.value}) is not accepted with "
                "corrected usage; accept it with a credit, or as it is"
            )
        counts = await _corrected_counts(effect.metrics, effect.units, db)
        card = await load_card(snapshot.rate_card_id, db)
        unresolved = unresolved_prices(card.priced, canonical_usage(counts))
        if unresolved:
            raise ReportRefused(f"corrected usage: {'; '.join(unresolved)}")
        sent_as = {}
        billed = current_usage(records)
        occurred = snapshot.priced_at if billed is None else billed.occurred_at
        facts = {} if billed is None else dict(billed.facts)
        superseded = set()
        # The operator corrects the quantities; the codes the billed usage
        # held in quarantine are not the operator's to drop (a quarantined
        # quantity is never lost) and go with the adjustment.
        quarantined_on = None if billed is None else billed.id
    carried = await _resolve_quarantine(
        quarantined_on, counts, snapshot.rate_card_id, db
    )
    for code, (metric, n) in carried.mapped.items():
        counts[metric] = n
        sent_as[metric] = code
    written = await insert_new_rows(
        UsageRecord,
        [
            UsageRecord(
                idempotency_key=f"{issue.uid}:adj:1",
                request_id=request.id,
                offer_id=snapshot.offer_id,
                source=UsageSource.ADJUSTMENT,
                finality=UsageFinality.FINAL,
                occurred_at=occurred,
                report_due_at=snapshot.report_due_at,
                facts=facts,
            )
        ],
        conflict=("idempotency_key",),
        db=db,
    )
    if not written:
        raise IssueClosed(f"issue {issue.uid} was already adjusted")
    adjustment = written[0]
    if counts:
        await UsageMetric.objects.using(db).bulk_create(
            [
                UsageMetric(
                    usage_record_id=adjustment.id,
                    metric_code=code,
                    quantity=n,
                    reported_as=sent_as.get(code, ""),
                )
                for code, n in sorted(counts.items())
            ]
        )
    # The adjustment IS the request's usage from now on: what its source held
    # in quarantine goes with it — a code mapped since as a metric its card
    # prices (above), the rest still quarantined, so a later mapping finds it
    # on the request's billable usage.
    await _write_quarantine(carried.held, adjustment, db)
    await _record_mapped(carried, request.id, adjustment, db)
    await _set_finality(
        [
            r.id
            for r in records
            if r.id != adjustment.id and (r.finality in _LIVE or r.id in superseded)
        ],
        UsageFinality.SUPERSEDED,
        db,
    )
    # The usage page follows the decision: corrected to the adjustment's
    # quantities (or, for usage never metered, counted now) in this
    # transaction — the money follows through the rater.
    await meter_or_correct(
        snapshot,
        request.uid,
        adjustment,
        key=f"{issue.uid}:meter",
        reason=f"issue {issue.uid} accepted",
        engine=engine,
        db=db,
    )
    # A batch item still pending past its window completes by the operator's
    # decision (an expired one stays expired, and is billed what the operator
    # accepted).
    await complete_request(request, db)
    await enqueue_rating(request.id)
    return adjustment.id


async def _corrected_counts(
    metrics: Mapping[str, int], units: Mapping[str, str], db: Database
) -> dict[str, Decimal]:
    """The operator's corrected usage as the canonical quantities of what it
    states: billable quantities of the metric catalog a customer is billed
    for (not the router's internal processing, not a sum derived from
    others), each 0 to :data:`QUANTITY_MAX` in its metric's reporting unit
    or the unit ``units`` names, normalised by the platform (sums checked) —
    refused by name otherwise. Zeros are left out."""
    catalog = await load_metrics(set(metrics), db)
    unknown = sorted(
        code
        for code in metrics
        if code not in catalog
        or catalog[code].kind is not MetricKind.QUANTITY
        or not catalog[code].billable
        or catalog[code].direction is MetricDirection.INTERNAL
        or metric_adapter(catalog[code]).measured_by
        in (MeasuredBy.DERIVED, MeasuredBy.PLATFORM)
    )
    if unknown:
        raise ReportRefused(
            "corrected usage names the billable catalog quantities a report "
            f"states; not {', '.join(unknown)}"
        )
    if any(not 0 <= n <= QUANTITY_MAX for n in metrics.values()):
        raise ReportRefused(f"a corrected count is 0 to {QUANTITY_MAX}")
    stray = sorted(set(units) - set(metrics))
    if stray:
        raise ReportRefused(
            f"a unit is named for {', '.join(stray)}, which the corrected usage "
            "does not state"
        )
    stated = {code: n for code, n in metrics.items() if n > 0}
    try:
        usage = normalise_usage(
            stated, units={c: u for c, u in units.items() if c in stated}
        )
    except UnitError as exc:
        raise ReportRefused(f"corrected usage: {exc}") from None
    return {
        code: q for code, q in usage.quantities.items() if code not in usage.derived
    }


async def reject_issue(
    issue_uid: str, *, by: int | None, note: str, db: Database
) -> IssueView:
    """The operator rejects an unsettled issue: the request's lines stay as
    they are. A late report's issue supersedes the disputed report; an
    unratable one writes the usage off — it stays the request's usage (final
    at its deadline, on the usage page), is never billed, and the hold its
    estimate opened is released.
    :class:`~services.marketplace.issues.IssueClosed` (409) when the issue is
    already final."""
    actor = Actor(None, by)
    async with db.transaction():
        locked = await lock_issue(issue_uid, db)
        decider = check_move(locked, IssueState.REJECTED, actor)
        issue = locked.issue
        if issue.kind is IssueKind.LATE_REPORT and issue.usage_record_id is not None:
            await _set_finality([issue.usage_record_id], UsageFinality.SUPERSEDED, db)
        if issue.kind is IssueKind.UNRATABLE and issue.request_id is not None:
            # Written off: nothing will ever be billed for it, so what its
            # estimate held against the customer is released now — an open
            # hold is what credit checks read.
            await release_hold(issue.request_id, reason="written off", db=db)
        await move(locked, IssueState.REJECTED, decider, actor=actor, note=note, db=db)
        return (await issue_views([issue], db))[0]


# ── A quarantined code mapped: re-rating on the frozen card ──────────────────


REMAP_BATCH = 200
"""How many requests one run of the re-rating reads at a time."""

REMAP_BUDGET = timedelta(seconds=45)
"""How long one run keeps reading batches before it hands the rest to the
next run (a continuation task naming where it stopped)."""


@dataclass(frozen=True, slots=True)
class RemapRun:
    """One run of :func:`remap_requests`: what it decided for each request
    it reached (by row id, in order), the ones it could not decide (tried
    again by the next run), and — when its budget ran out with more to read —
    the request id the next run starts after (``None`` when it read them all)."""

    mapping_id: int
    decided: tuple[tuple[int, RemapOutcome], ...]
    failed: tuple[int, ...]
    after: int | None


async def remap_requests(
    mapping_id: int,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    engine: MeterEngine,
    db: Database,
    after: int = 0,
    batch: int = REMAP_BATCH,
    budget: timedelta = REMAP_BUDGET,
) -> RemapRun:
    """Re-rate every request whose usage carried the code ``mapping_id``
    maps, in quarantine as a quantity (the mapping's job).

    The requests are read from the quarantine by the code, keyset-paged by
    request id after ``after``, until a batch comes back short or ``budget``
    is spent. Each is decided ONCE in its own transaction under its lock
    (:func:`remap_request`, a :class:`~services.marketplace.models.MetricRemap`
    row per request), so a run again — a retried task, a continuation that
    overlaps — decides nothing twice. One request's failure is its own: it
    is logged, left undecided, and the next run tries it again."""
    mapping = await MetricMapping.objects.using(db).filter(id=mapping_id).first()
    if mapping is None:
        raise MarketNotFound(f"metric mapping {mapping_id} does not exist")
    started = monotonic()
    decided: list[tuple[int, RemapOutcome]] = []
    failed: list[int] = []
    cursor = after
    while True:
        ids = list(
            await UnmappedMetric.objects.using(db)
            .filter(
                metric_code=mapping.code,
                reason=UnmappedReason.UNKNOWN,
                quantity__isnull=False,
                request_id__gt=cursor,
            )
            .values_list("request_id", flat=True)
            .distinct()
            .order_by("request_id")
            .limit(batch)
            .all()
        )
        for request_id in ids:
            try:
                outcome = await remap_request(
                    mapping,
                    request_id,
                    enqueue_rating=enqueue_rating,
                    engine=engine,
                    db=db,
                )
            # blind-except: one request's failure is its own (docstring)
            except Exception as exc:
                failed.append(request_id)
                logger.warning(
                    "marketplace: mapping {code} could not re-rate request {id}: "
                    "{error!r}; it is tried again by the next run",
                    code=mapping.code,
                    id=request_id,
                    error=exc,
                )
                continue
            if outcome is not None:
                decided.append((request_id, outcome))
        if len(ids) < batch:
            return RemapRun(mapping.id, tuple(decided), tuple(failed), None)
        cursor = ids[-1]
        if monotonic() - started >= budget.total_seconds():
            return RemapRun(mapping.id, tuple(decided), tuple(failed), cursor)


async def remap_request(
    mapping: MetricMapping,
    request_id: int,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    engine: MeterEngine,
    db: Database,
) -> RemapOutcome | None:
    """Decide what ``mapping`` does to one request, once, under its lock;
    ``None`` when it was decided before.

    Against the request's billable usage (:func:`~services.marketplace.rating.current_usage`)
    and its FROZEN card, never a card in force today:

    * the usage does not carry the code in quarantine (a later report
      replaced the record that did, or there is no billable usage) —
      ``not_billed``: nothing changes;
    * the usage states the metric itself — ``duplicate``: the mapped
      quantity would count one meter twice, nothing changes;
    * the frozen card does not sell the metric — ``unpriced``: the mapping is
      recorded for the request and nothing changes (it was sold on a card
      that did not sell the metric; a card is never re-read as another, and
      a card cannot have priced a code the catalog did not know when it was
      published — so a code mapped by DEFINING it never re-rates a request);
    * otherwise — ``rerated``: an ``adjustment`` usage record (key
      ``map:{mapping}:{record}``) carrying the usage's metrics plus the
      mapped quantity (remembered as sent under the code), its facts, and
      whatever else the usage held in quarantine, replaces it — final when
      the usage was final, else provisional (the settlement clock goes on:
      a provider report before the deadline still supersedes it, the
      finalize job makes it final and meters it). The rater re-rates the
      request on its frozen card and contract: one reversal bundle,
      balanced, posted in the settlement period open now — an adjustment of
      a closed period's statement, never an edit of it. Usage already final
      is corrected on the usage page in this transaction
      (:func:`meter_or_correct`, key ``map:{mapping}:{request}:meter``).
    """
    async with db.transaction():
        request = await locked_request(request_id, db)
        if (
            await MetricRemap.objects.using(db)
            .filter(mapping_id=mapping.id, request_id=request.id)
            .first()
            is not None
        ):
            return None
        held_rows = (
            await UnmappedMetric.objects.using(db)
            .filter(
                request_id=request.id,
                metric_code=mapping.code,
                reason=UnmappedReason.UNKNOWN,
                quantity__isnull=False,
            )
            .order_by("-id")
            .all()
        )
        if not held_rows:
            return None
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request.id).all()
        )
        usage = current_usage(records)
        held = (
            None
            if usage is None
            else next((r for r in held_rows if r.usage_record_id == usage.id), None)
        )
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        adjustment_id: int | None = None
        if usage is None or held is None or held.quantity is None or snapshot is None:
            outcome = RemapOutcome.NOT_BILLED
            carrier = held_rows[0].usage_record_id
        else:
            carrier = usage.id
            stated, _ = await usage_quantities(usage, db)
            mapped = await _mapped_quantity(held, mapping.metric_code, stated, db)
            if mapping.metric_code in stated:
                outcome = RemapOutcome.DUPLICATE
            elif (
                mapping.metric_code
                not in (await load_card(snapshot.rate_card_id, db)).priced
            ):
                outcome = RemapOutcome.UNPRICED
            elif mapped is None:
                outcome = RemapOutcome.REFUSED
            else:
                outcome = RemapOutcome.RERATED
                adjustment_id = await _remap_adjustment(
                    mapping, request, snapshot, usage, mapped, engine, db
                )
                await enqueue_rating(request.id)
        REMAPS.inc_tuple((outcome.value,))
        await insert_new_rows(
            MetricRemap,
            [
                MetricRemap(
                    mapping_id=mapping.id,
                    request_id=request.id,
                    outcome=outcome,
                    usage_record_id=carrier,
                    adjustment_record_id=adjustment_id,
                )
            ],
            conflict=("mapping_id", "request_id"),
            db=db,
        )
        return outcome


async def _remap_adjustment(
    mapping: MetricMapping,
    request: InferenceRequest,
    snapshot: RequestSnapshot,
    usage: UsageRecord,
    mapped: Decimal,
    engine: MeterEngine,
    db: Database,
) -> int:
    """Write the adjustment that replaces ``usage`` with the mapped quantity
    (canonical, :func:`_mapped_quantity`) added (see :func:`remap_request`);
    its id."""
    written = await insert_new_rows(
        UsageRecord,
        [
            UsageRecord(
                idempotency_key=f"map:{mapping.id}:{usage.id}",
                request_id=request.id,
                offer_id=snapshot.offer_id,
                source=UsageSource.ADJUSTMENT,
                finality=usage.finality,
                occurred_at=usage.occurred_at,
                report_due_at=snapshot.report_due_at,
                facts=dict(usage.facts),
            )
        ],
        conflict=("idempotency_key",),
        db=db,
    )
    if not written:
        raise IssueClosed(
            f"mapping {mapping.code} already adjusted usage {usage.id} of request "
            f"{request.uid}"
        )
    adjustment = written[0]
    rows = await UsageMetric.objects.using(db).filter(usage_record_id=usage.id).all()
    await UsageMetric.objects.using(db).bulk_create(
        [
            UsageMetric(
                usage_record_id=adjustment.id,
                metric_code=row.metric_code,
                quantity=row.quantity,
                reported_as=row.reported_as,
            )
            for row in sorted(rows, key=lambda r: r.metric_code)
        ]
        + [
            UsageMetric(
                usage_record_id=adjustment.id,
                metric_code=mapping.metric_code,
                quantity=mapped,
                reported_as=mapping.code,
            )
        ]
    )
    await _carry_quarantine(usage.id, adjustment, frozenset({mapping.code}), db)
    await _set_finality([usage.id], UsageFinality.SUPERSEDED, db)
    if usage.finality is UsageFinality.FINAL:
        await meter_or_correct(
            snapshot,
            request.uid,
            adjustment,
            key=f"map:{mapping.id}:{request.uid}:meter",
            reason=f"metric {mapping.code} mapped to {mapping.metric_code}",
            engine=engine,
            db=db,
        )
    return adjustment.id


REMAP_BACKLOG_SHOWN = 1000
"""How many waiting requests one mapping's backlog counts (past it, the
count says "at least")."""


@dataclass(frozen=True, slots=True)
class RemapBacklog:
    """A mapping whose re-rating has not reached every request that carries
    its code in quarantine: the mapping, when it was made, and how many
    requests wait (at most :data:`REMAP_BACKLOG_SHOWN` + 1 counted)."""

    code: str
    mapped_at: datetime
    waiting: int


async def remap_backlog(db: Database) -> list[RemapBacklog]:
    """Every mapping with requests still undecided — each request carrying
    its code in quarantine (as an unknown quantity) with no
    :class:`~services.marketplace.models.MetricRemap` row for it. What the
    doctor reads: the re-rating runs on the rating queue, so a mapping that
    waits long is a stopped queue or a task in its dead letters."""
    found: list[RemapBacklog] = []
    for mapping in await MetricMapping.objects.using(db).order_by("id").all():
        waiting = len(
            await UnmappedMetric.objects.using(db)
            .filter(
                metric_code=mapping.code,
                reason=UnmappedReason.UNKNOWN,
                quantity__isnull=False,
            )
            .exclude(
                Exists(
                    MetricRemap.objects.filter(
                        mapping_id=mapping.id, request_id=OuterRef("request_id")
                    )
                )
            )
            .values_list("request_id", flat=True)
            .distinct()
            .limit(REMAP_BACKLOG_SHOWN + 1)
            .all()
        )
        if waiting:
            found.append(RemapBacklog(mapping.code, mapping.created_at, waiting))
    return found


async def _carry_quarantine(
    source_id: int, target: UsageRecord, except_codes: frozenset[str], db: Database
) -> None:
    """Copy what record ``source_id`` held in quarantine onto ``target`` —
    the record that replaces it as the request's usage — but ``except_codes``
    (the code a mapping has just recorded as a metric)."""
    held = (
        await UnmappedMetric.objects.using(db)
        .filter(usage_record_id=source_id)
        .order_by("id")
        .all()
    )
    await _write_quarantine(
        [row for row in held if row.metric_code not in except_codes], target, db
    )


async def _write_quarantine(
    held: Sequence[UnmappedMetric], target: UsageRecord, db: Database
) -> None:
    """``held`` quarantined again on ``target``, the record that now carries
    them."""
    if held:
        await UnmappedMetric.objects.using(db).bulk_create(
            [
                UnmappedMetric(
                    usage_record_id=target.id,
                    request_id=target.request_id,
                    metric_code=row.metric_code,
                    quantity=row.quantity,
                    unit=row.unit,
                    value=row.value,
                    reason=row.reason,
                )
                for row in held
            ]
        )


async def _mapped_quantity(
    held: UnmappedMetric,
    metric: str,
    stated: Mapping[str, Decimal],
    db: Database,
) -> Decimal | None:
    """A quarantined quantity, as it was sent (in the unit named for it,
    else the metric's reporting unit), read as the canonical quantity of
    ``metric`` — or ``None`` when it is not one of that metric (a unit of
    another dimension, a fraction of a counted unit, past its bound) or,
    beside the quantities ``stated``, breaks a sum the platform relates (a
    part above the total the usage states)."""
    if held.quantity is None:
        return None
    definition = (await load_metrics({metric}, db)).get(metric)
    if definition is None:
        return None
    try:
        mapped = metric_adapter(definition).normalise(held.quantity, held.unit)
        canonical_usage({**stated, metric: mapped}, requests=False)
    except UnitError:
        return None
    return mapped


@dataclass(frozen=True, slots=True)
class CarriedQuarantine:
    """What a record's quarantine becomes on the adjustment that replaces it:
    each code mapped since into a metric the request's frozen card prices,
    as that metric (code → (metric, canonical quantity), with the mapping),
    and every other row still quarantined."""

    mapped: dict[str, tuple[str, Decimal]]
    mappings: dict[str, MetricMapping]
    held: list[UnmappedMetric]


async def _resolve_quarantine(
    source_id: int | None,
    counts: Mapping[str, Decimal],
    rate_card_id: int,
    db: Database,
) -> CarriedQuarantine:
    """Resolve what record ``source_id`` held in quarantine through the
    mappings made since, for an adjustment carrying ``counts`` (canonical):
    a quantity code mapped onto a metric the frozen card prices, that
    ``counts`` does not state already and that reads as that metric
    (:func:`_mapped_quantity`), is billed as that metric — the same decision
    a mapping's re-rating makes (:func:`remap_request`: ``rerated``); one the
    card does not price, one ``counts`` states already, one that does not
    read as the metric, a fact and a code nobody mapped stay quarantined. A
    mapping decided once for the request while this record was not its usage
    (``not_billed``, a late report disputed) is thereby decided again when
    the record becomes its usage — a quarantined quantity is never
    dropped."""
    if source_id is None:
        return CarriedQuarantine({}, {}, [])
    held = (
        await UnmappedMetric.objects.using(db)
        .filter(usage_record_id=source_id)
        .order_by("id")
        .all()
    )
    quantities = {
        row.metric_code
        for row in held
        if row.reason is UnmappedReason.UNKNOWN and row.quantity is not None
    }
    mappings = (
        {
            m.code: m
            for m in await MetricMapping.objects.using(db)
            .filter(code__in=sorted(quantities))
            .all()
        }
        if quantities
        else {}
    )
    priced = (await load_card(rate_card_id, db)).priced if mappings else frozenset()
    mapped: dict[str, tuple[str, Decimal]] = {}
    kept: list[UnmappedMetric] = []
    for row in held:
        mapping = mappings.get(row.metric_code)
        read: Decimal | None = None
        if (
            mapping is not None
            and row.quantity is not None
            and row.reason is UnmappedReason.UNKNOWN
            and mapping.metric_code in priced
            and mapping.metric_code not in counts
            and all(metric != mapping.metric_code for metric, _ in mapped.values())
        ):
            so_far = dict(counts) | {metric: q for metric, q in mapped.values()}
            read = await _mapped_quantity(row, mapping.metric_code, so_far, db)
        if mapping is not None and read is not None:
            mapped[row.metric_code] = (mapping.metric_code, read)
        else:
            kept.append(row)
    return CarriedQuarantine(mapped, mappings, kept)


async def _record_mapped(
    carried: CarriedQuarantine,
    request_id: int,
    adjustment: UsageRecord,
    db: Database,
) -> None:
    """A mapping the adjustment billed is that mapping's decision for the
    request (``rerated``, carried by the adjustment), unless one was made
    before — then the earlier row stays as what it decided then, and the
    adjustment's metric says what it is billed now."""
    rows = [
        MetricRemap(
            mapping_id=carried.mappings[code].id,
            request_id=request_id,
            outcome=RemapOutcome.RERATED,
            usage_record_id=adjustment.id,
            adjustment_record_id=adjustment.id,
        )
        for code in sorted(carried.mapped)
    ]
    if rows:
        written = await insert_new_rows(
            MetricRemap, rows, conflict=("mapping_id", "request_id"), db=db
        )
        for _ in written:
            REMAPS.inc_tuple((RemapOutcome.RERATED.value,))
