"""Issues: a dispute about a sale, opened by any party, moved by one decider per move.

An issue names its **subject** — one request, one batch job, or one line of a
closed statement — and the two parties of that subject: the customer that
bought and the provider that sold (:func:`resolve_subject`). Who opened it is
the **opener**; the other party is the **counterparty**; the platform's
operator decides it. Its states are an interval ledger
(:class:`~services.marketplace.models.IssueStateInterval`, one state at a time held
by the database), and every move between two states has exactly ONE decider
(:data:`TRANSITIONS`)::

    open ──counterparty──▶ answered
    open ──timer (respond_by passed)──▶ escalated
    open | answered | escalated ──operator──▶ accepted | rejected
    open | answered | escalated ──opener──▶ withdrawn

``accepted``, ``rejected`` and ``withdrawn`` are final. A move is made under
the subject's lock (the request row, the lock every settlement verb takes,
when the subject is a request) and the issue's row lock, reading the state in
force under them: two decisions at once serialize, the second reads the first
one's state and is refused by name (:class:`IssueClosed`, 409, when the issue
is already final; :class:`IssueMoveRefused`, 403, when the actor is not the
move's decider). What an acceptance DOES to the money — an adjustment re-rated,
a credit posted — is the caller's (:mod:`services.marketplace.reports`), in the
same transaction as the move.

**Opening.** A customer opens ``usage_dispute`` / ``quality`` on its request,
``batch_sla`` on its job, ``statement_error`` on a line of its invoice; a
provider ``usage_dispute`` on a request it sold and ``statement_error`` on a
line of its settlement (its late usage reports open ``late_report`` issues by
themselves); the operator any kind. An organization that is not a party of
the subject is told the subject does not exist (404) — the one disclosure
rule: an organization sees its own sales, statements and issues only. A party
may open an issue until the subject's **dispute window** closes: the close of
the settlement period after the one the subject was first stated in
(:func:`services.marketplace.periods.window_closed`); after it
:class:`DisputeWindowClosed` (409). A provider's late usage report is its
claim and is held to it too (the report is refused); the platform's own
issues (unratable usage, declaration mismatches) are not.

**The SLA timer.** A party-opened issue with a counterparty carries
``respond_by`` (opened + :data:`RESPONSE_SLA` for its kind), frozen at open;
the finalize tick moves every issue still ``open`` past it to ``escalated``
(:func:`escalate_overdue`) — the decider of that move is the timer, nobody
else may make it.

**Telling the parties.** Every state an issue enters is announced to both
parties' organizations through the platform's webhooks
(``issue.<state>``, event id ``{issue uid}.{state}`` — the outbox's
idempotency key, so a move is announced once), in the transaction that made
the move: it goes out exactly when the move commits.

Usage:
    issue = await open_party_issue(SubjectRef(IssueSubject.REQUEST, uid),
                                   actor=Actor(org_id, user_id),
                                   kind=IssueKind.USAGE_DISPUTE, detail="…",
                                   amount_claimed=None, db=db)
    view = await answer_issue(issue.uid, Actor(provider_org_id, uid2), "…", db=db)
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.digits import ascii_digits
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Exists, Min, OuterRef, Q
from hyperdjango.ledger import insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.native import token_hex
from hyperdjango.pricing import quantity
from hyperdjango.query import QuerySet
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import emit
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    BatchJob,
    BatchJobItem,
    InferenceRequest,
    IssueDecider,
    IssueKind,
    IssueParty,
    IssueState,
    IssueStateInterval,
    IssueSubject,
    LedgerEntry,
    Provider,
    RequestSnapshot,
    Statement,
    StatementLine,
    StatementView,
    UsageIssue,
)
from services.marketplace.notifications import ISSUE_EVENT_PREFIX, org_owner
from services.marketplace.observability import ISSUES
from services.marketplace.periods import window_closed
from services.marketplace.traffic import locked_request

ISSUE_UID_PREFIX = "iss_"

MAX_DETAIL = 500
"""The longest statement of an issue, a note or an answer."""

TRANSITIONS: frozendict[tuple[IssueState, IssueState], IssueDecider] = frozendict(
    {
        (IssueState.OPEN, IssueState.ANSWERED): IssueDecider.COUNTERPARTY,
        (IssueState.OPEN, IssueState.ESCALATED): IssueDecider.TIMER,
        (IssueState.OPEN, IssueState.ACCEPTED): IssueDecider.OPERATOR,
        (IssueState.ANSWERED, IssueState.ACCEPTED): IssueDecider.OPERATOR,
        (IssueState.ESCALATED, IssueState.ACCEPTED): IssueDecider.OPERATOR,
        (IssueState.OPEN, IssueState.REJECTED): IssueDecider.OPERATOR,
        (IssueState.ANSWERED, IssueState.REJECTED): IssueDecider.OPERATOR,
        (IssueState.ESCALATED, IssueState.REJECTED): IssueDecider.OPERATOR,
        (IssueState.OPEN, IssueState.WITHDRAWN): IssueDecider.OPENER,
        (IssueState.ANSWERED, IssueState.WITHDRAWN): IssueDecider.OPENER,
        (IssueState.ESCALATED, IssueState.WITHDRAWN): IssueDecider.OPENER,
    }
)
"""Every move an issue may make, and the ONE party that decides it."""

FINAL: frozenset[IssueState] = frozenset(
    {IssueState.ACCEPTED, IssueState.REJECTED, IssueState.WITHDRAWN}
)
"""States no move leaves."""

UNSETTLED: tuple[IssueState, ...] = (
    IssueState.OPEN,
    IssueState.ANSWERED,
    IssueState.ESCALATED,
)
"""States of an issue still waiting for a decision."""

PARTY_KINDS: frozendict[IssueParty, dict[IssueKind, IssueSubject]] = frozendict(
    {
        IssueParty.CUSTOMER: {
            IssueKind.USAGE_DISPUTE: IssueSubject.REQUEST,
            IssueKind.QUALITY: IssueSubject.REQUEST,
            IssueKind.BATCH_SLA: IssueSubject.JOB,
            IssueKind.STATEMENT_ERROR: IssueSubject.STATEMENT_LINE,
        },
        IssueParty.PROVIDER: {
            IssueKind.USAGE_DISPUTE: IssueSubject.REQUEST,
            IssueKind.STATEMENT_ERROR: IssueSubject.STATEMENT_LINE,
        },
        IssueParty.PLATFORM: {
            IssueKind.USAGE_DISPUTE: IssueSubject.REQUEST,
            IssueKind.QUALITY: IssueSubject.REQUEST,
            IssueKind.BATCH_SLA: IssueSubject.JOB,
            IssueKind.STATEMENT_ERROR: IssueSubject.STATEMENT_LINE,
        },
    }
)
"""What each party may open by hand, and on which subject. The service's own
kinds (late report, unratable, declaration mismatch) are opened only by the
verbs that find them."""

RESPONSE_SLA: frozendict[IssueKind, timedelta] = frozendict(
    {
        IssueKind.USAGE_DISPUTE: timedelta(days=3),
        IssueKind.QUALITY: timedelta(days=3),
        IssueKind.BATCH_SLA: timedelta(days=3),
        IssueKind.STATEMENT_ERROR: timedelta(days=5),
    }
)
"""How long the counterparty has to answer a party-opened issue before the
timer escalates it to the operator."""


# ── Refusals ─────────────────────────────────────────────────────────────────


class IssueRefused(ValueError):
    """An issue that cannot be opened as stated (a kind its opener may not
    open, or not on that subject; a claim that is not an amount)."""


class IssueClosed(ValueError):
    """An issue that is no longer open cannot be decided again."""


class IssueMoveRefused(PermissionError):
    """The actor is not the one party that decides this move."""


class DisputeWindowClosed(ValueError):
    """The subject's dispute window has closed: the period after the one it
    was stated in is closed, and what it stated is settled."""


register_exception_status(IssueRefused, 400, safe_detail=True)
register_exception_status(IssueClosed, 409, safe_detail=True)
register_exception_status(IssueMoveRefused, 403, safe_detail=True)
register_exception_status(DisputeWindowClosed, 409, safe_detail=True)


# ── Subjects and actors ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SubjectRef:
    """A subject as a caller names it: a request's or a job's uid, a
    statement line's id."""

    subject: IssueSubject
    key: str


@dataclass(frozen=True, slots=True)
class Subject:
    """A subject as the database states it: the rows it is, its two parties
    (either may be none: a statement line names one), the currency a credit
    on it is posted in and the period it was first stated in."""

    subject: IssueSubject
    request_id: int | None
    job_id: int | None
    statement_line_id: int | None
    customer_org_id: int | None
    provider_id: int | None
    provider_org_id: int | None
    listing_id: int | None
    contract_id: int | None
    currency: str
    period: date | None
    label: str

    def side_of(self, org_id: int) -> IssueParty | None:
        """Which party of this subject ``org_id`` is — none when it is not
        one."""
        if org_id == self.customer_org_id:
            return IssueParty.CUSTOMER
        if org_id == self.provider_org_id:
            return IssueParty.PROVIDER
        return None


@dataclass(frozen=True, slots=True)
class Actor:
    """Who asks for a move: an organization's member (``org_id``), the
    platform's operator (``org_id`` None) or the answer deadline's timer."""

    org_id: int | None
    user_id: int | None
    timer: bool = False


TIMER = Actor(None, None, timer=True)
"""The SLA timer, as an actor."""


async def _first_period(request_ids: Sequence[int], db: Database) -> date | None:
    if not request_ids:
        return None
    rows = (
        await LedgerEntry.objects.using(db)
        .filter(request_id__in=list(request_ids))
        .aggregate(first=Min("period_start"))
    )
    first = rows["first"]
    return first if isinstance(first, date) else None


async def _provider_org(provider_id: int, db: Database) -> int:
    provider = await Provider.objects.using(db).filter(id=provider_id).first()
    if provider is None:
        raise MarketNotFound(f"provider {provider_id} does not exist")
    return provider.org_id


async def request_subject(
    request: InferenceRequest, snapshot: RequestSnapshot, db: Database
) -> Subject:
    """A request as an issue's subject: its parties are the snapshot's."""
    return Subject(
        IssueSubject.REQUEST,
        request.id,
        None,
        None,
        snapshot.org_id,
        snapshot.provider_id,
        snapshot.provider_org_id,
        snapshot.listing_id,
        snapshot.contract_id,
        snapshot.currency,
        await _first_period([request.id], db),
        request.uid,
    )


async def refuse_closed_window(subject: Subject, db: Database) -> None:
    """:class:`DisputeWindowClosed` (409) when ``subject``'s dispute window
    has closed (module docstring)."""
    if subject.period is not None and await window_closed(
        subject.currency, subject.period, db
    ):
        raise DisputeWindowClosed(
            f"{subject.subject.value} {subject.label} was stated in the "
            f"{subject.period.isoformat()[:7]} period, whose dispute window "
            "closed with the next period's close"
        )


def absent(ref: SubjectRef) -> MarketNotFound:
    """THE answer for a subject that does not exist — and for one that exists
    but is not the asker's (the one disclosure rule): one text, built in one
    place, so a subject another organization owns reads exactly like one
    nobody does (statement line ids are sequential)."""
    return MarketNotFound(f"{ref.subject.value} {ref.key[:40]} does not exist")


async def resolve_subject(ref: SubjectRef, db: Database) -> Subject:
    """What ``ref`` names, with its parties — :class:`MarketNotFound` (404)
    when it names nothing."""
    match ref.subject:
        case IssueSubject.REQUEST:
            request = (
                await InferenceRequest.objects.using(db).filter(uid=ref.key).first()
            )
            snapshot = (
                None
                if request is None
                else await RequestSnapshot.objects.using(db)
                .filter(request_id=request.id)
                .first()
            )
            if request is None or snapshot is None:
                raise absent(ref)
            return await request_subject(request, snapshot, db)
        case IssueSubject.JOB:
            job = await BatchJob.objects.using(db).filter(uid=ref.key).first()
            if job is None:
                raise absent(ref)
            items = (
                await BatchJobItem.objects.using(db)
                .filter(job_id=job.id)
                .values_list("request_id", flat=True)
                .all()
            )
            return Subject(
                IssueSubject.JOB,
                None,
                job.id,
                None,
                job.org_id,
                job.provider_id,
                await _provider_org(job.provider_id, db),
                job.listing_id,
                None,
                job.currency,
                await _first_period(list(items), db),
                job.uid,
            )
        case IssueSubject.STATEMENT_LINE:
            line_id = int(ref.key) if ascii_digits(ref.key) and len(ref.key) < 12 else 0
            line = await StatementLine.objects.using(db).filter(id=line_id).first()
            statement = (
                None
                if line is None
                else await Statement.objects.using(db)
                .filter(id=line.statement_id)
                .first()
            )
            if line is None or statement is None or statement.party_org_id is None:
                raise absent(ref)
            customer: int | None = None
            provider: Provider | None = None
            if statement.view is StatementView.CUSTOMER_INVOICE:
                customer = statement.party_org_id
            else:
                provider = (
                    await Provider.objects.using(db)
                    .filter(org_id=statement.party_org_id)
                    .first()
                )
            return Subject(
                IssueSubject.STATEMENT_LINE,
                None,
                None,
                line.id,
                customer,
                None if provider is None else provider.id,
                None if provider is None else provider.org_id,
                None,
                None,
                statement.currency,
                statement.period_start,
                f"{statement.uid}#{line.id}",
            )


def new_issue_uid() -> str:
    """An opaque issue id: 128 random bits, never a row number."""
    return ISSUE_UID_PREFIX + token_hex(16)


# ── Opening ──────────────────────────────────────────────────────────────────


async def open_issue(
    subject: Subject,
    *,
    opened_by: IssueParty,
    kind: IssueKind,
    detail: str,
    db: Database,
    user_id: int | None = None,
    usage_record_id: int | None = None,
    amount_claimed: Decimal | None = None,
) -> UsageIssue:
    """Open an issue about ``subject`` in the caller's transaction, or answer
    the one already open about ``usage_record_id`` (one issue per usage
    record, the table's unique key — a verb run again opens nothing new).

    Its first state (``open``, the opener's) is on the ledger and announced
    to both parties with it. The caller has checked who may open it
    (:func:`open_party_issue` for a party; the service's own verbs for their
    kinds)."""
    counterparty = (
        subject.provider_org_id
        if opened_by is IssueParty.CUSTOMER
        else subject.customer_org_id
        if opened_by is IssueParty.PROVIDER
        else None
    )
    sla = RESPONSE_SLA.get(kind)
    respond_by = None if sla is None or counterparty is None else utc_now() + sla
    row = UsageIssue(
        uid=new_issue_uid(),
        subject=subject.subject,
        request_id=subject.request_id,
        usage_record_id=usage_record_id,
        job_id=subject.job_id,
        statement_line_id=subject.statement_line_id,
        customer_org_id=subject.customer_org_id,
        provider_id=subject.provider_id,
        provider_org_id=subject.provider_org_id,
        listing_id=subject.listing_id,
        contract_id=subject.contract_id,
        currency=subject.currency,
        subject_period=subject.period,
        opened_by=opened_by,
        opened_by_user=user_id,
        kind=kind,
        detail=detail[:MAX_DETAIL],
        amount_claimed=amount_claimed,
        respond_by=respond_by,
    )
    written = await insert_new_rows(
        UsageIssue,
        [row],
        conflict=("usage_record_id",) if usage_record_id is not None else ("uid",),
        db=db,
    )
    if not written:
        existing = (
            await UsageIssue.objects.using(db)
            .filter(usage_record_id=usage_record_id)
            .first()
        )
        if existing is None:
            raise MarketNotFound(
                f"the issue on usage {usage_record_id} could not be read"
            )
        if existing.kind is not kind:
            # One issue per usage record (the table's key): a second finding
            # of another kind about the same record joins the one already
            # open for the operator — never silently: it is logged with what
            # it found, beside the issue that holds the record.
            logger.warning(
                "marketplace: usage record {record} already holds issue {issue} "
                "({held}); the {kind} finding about it is recorded here, not as "
                "an issue of its own: {detail}",
                record=usage_record_id,
                issue=existing.uid,
                held=existing.kind.value,
                kind=kind.value,
                detail=detail[:200],
            )
        return existing
    issue = written[0]
    ISSUES.inc_tuple((kind.value, IssueState.OPEN.value))
    logger.info(
        "marketplace: issue {issue} opened ({kind}, by the {by}) on {subject} "
        "{label}: {detail}",
        issue=issue.uid,
        kind=kind.value,
        by=opened_by.value,
        subject=subject.subject.value,
        label=subject.label,
        detail=detail[:200],
    )
    await IssueStateInterval.open(
        {"issue_id": issue.id},
        valid_until=None,
        db=db,
        state=IssueState.OPEN,
        decider=IssueDecider.OPENER,
        set_by=user_id,
        note=detail[:MAX_DETAIL],
    )
    await _announce(issue, IssueState.OPEN, subject.label, db)
    return issue


async def open_party_issue(
    ref: SubjectRef,
    *,
    actor: Actor,
    kind: IssueKind,
    detail: str,
    amount_claimed: Decimal | None,
    db: Database,
) -> UsageIssue:
    """A party (or the operator, ``actor.org_id`` None) opens an issue on
    ``ref``. Refused as the subject not existing (404) when the actor's
    organization is not a party of it, :class:`IssueRefused` (400) for a kind
    it may not open or not on this subject, :class:`DisputeWindowClosed`
    (409) once the subject's window has closed (a party only)."""
    subject = await resolve_subject(ref, db)
    if actor.org_id is None:
        opened_by = IssueParty.PLATFORM
    else:
        side = subject.side_of(actor.org_id)
        if side is None:
            raise absent(ref)
        opened_by = side
    allowed = PARTY_KINDS[opened_by]
    if allowed.get(kind) is not ref.subject:
        what = ", ".join(
            f"{k.value} on a {s.value}"
            for k, s in sorted(allowed.items(), key=lambda pair: pair[0].value)
        )
        raise IssueRefused(f"the {opened_by.value} opens {what}")
    if amount_claimed is not None and amount_claimed < 0:
        raise IssueRefused("amount_claimed is a credit asked for: zero or more")
    if not detail.strip():
        raise IssueRefused("an issue says what is wrong (detail)")
    async with db.transaction():
        if subject.request_id is not None:
            await locked_request(subject.request_id, db)
        if opened_by is not IssueParty.PLATFORM:
            await refuse_closed_window(subject, db)
        return await open_issue(
            subject,
            opened_by=opened_by,
            kind=kind,
            detail=detail,
            db=db,
            user_id=actor.user_id,
            amount_claimed=amount_claimed,
        )


# ── Moving ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LockedIssue:
    """An issue under its locks, with the state in force read under them."""

    issue: UsageIssue
    current: IssueStateInterval
    request: InferenceRequest | None


async def lock_issue(uid: str, db: Database) -> LockedIssue:
    """In the caller's transaction: the subject's lock (the request row, the
    lock every settlement verb of a request takes), then the issue row, then
    the state in force. :class:`MarketNotFound` for no such issue."""
    found = await UsageIssue.objects.using(db).filter(uid=uid[:40]).first()
    if found is None:
        raise MarketNotFound(f"issue {uid[:40]} does not exist")
    request = (
        None if found.request_id is None else await locked_request(found.request_id, db)
    )
    issue = (
        await UsageIssue.objects.using(db)
        .filter(id=found.id)
        .select_for_update()
        .first()
    )
    current = (
        await IssueStateInterval.objects.using(db)
        .filter(issue_id=found.id, valid_until__isnull=True)
        .first()
    )
    if issue is None or current is None:
        raise MarketNotFound(f"issue {uid[:40]} does not exist")
    return LockedIssue(issue, current, request)


def decider_of(issue: UsageIssue, actor: Actor) -> IssueDecider | None:
    """Which party ``actor`` is to ``issue``: its opener, its counterparty,
    the operator or the timer — none when it is no party of it. The operator
    is also the opener of an issue the platform opened."""
    if actor.timer:
        return IssueDecider.TIMER
    if actor.org_id is None:
        return IssueDecider.OPERATOR
    opener = (
        issue.customer_org_id
        if issue.opened_by is IssueParty.CUSTOMER
        else issue.provider_org_id
        if issue.opened_by is IssueParty.PROVIDER
        else None
    )
    if actor.org_id == opener:
        return IssueDecider.OPENER
    if actor.org_id in (issue.customer_org_id, issue.provider_org_id):
        return IssueDecider.COUNTERPARTY
    return None


def acts_as(issue: UsageIssue, actor: Actor) -> frozenset[IssueDecider]:
    """Every decider ``actor`` is for ``issue`` — its party, and for the
    operator on an issue the platform opened, the opener too."""
    decider = decider_of(issue, actor)
    if decider is None:
        return frozenset()
    if decider is IssueDecider.OPERATOR and issue.opened_by is IssueParty.PLATFORM:
        return frozenset({decider, IssueDecider.OPENER})
    return frozenset({decider})


def moves_for(view: IssueView, actor: Actor) -> tuple[IssueState, ...]:
    """The moves ``actor`` may make on the issue as it stands — exactly what
    :func:`check_move` would let through (the transitions out of the state in
    force whose decider the actor is), in the order :data:`TRANSITIONS`
    states them. What a page offers is decided here, and the verb still
    decides again under the issue's lock."""
    now = view.state
    deciders = acts_as(view.issue, actor)
    return tuple(
        to
        for (was, to), needed in TRANSITIONS.items()
        if was is now and needed in deciders
    )


def check_move(locked: LockedIssue, to: IssueState, actor: Actor) -> IssueDecider:
    """The decider ``actor`` is for moving ``locked`` to ``to``, or the
    refusal: :class:`IssueClosed` (409) from a final state,
    :class:`IssueMoveRefused` (403) when the move exists but is another
    party's, or does not exist from the state in force."""
    now = locked.current.state
    if now in FINAL:
        raise IssueClosed(f"issue {locked.issue.uid} is {now.value}, not open")
    needed = TRANSITIONS.get((now, to))
    if needed is None:
        raise IssueMoveRefused(
            f"issue {locked.issue.uid} is {now.value}: it does not move to "
            f"{to.value} from there"
        )
    if needed not in acts_as(locked.issue, actor):
        raise IssueMoveRefused(
            f"moving issue {locked.issue.uid} from {now.value} to {to.value} "
            f"is its {needed.value}'s decision"
        )
    return needed


async def move(
    locked: LockedIssue,
    to: IssueState,
    decider: IssueDecider,
    *,
    actor: Actor,
    note: str,
    db: Database,
    adjustment_record_id: int | None = None,
) -> IssueStateInterval:
    """End the state in force and begin ``to`` at the same instant, in the
    caller's transaction (which holds the locks :func:`lock_issue` took and
    has run :func:`check_move`); count, log and announce it."""
    issue = locked.issue
    ISSUES.inc_tuple((issue.kind.value, to.value))
    logger.info(
        "marketplace: issue {issue} ({kind}) {was} → {to} by the {decider}",
        issue=issue.uid,
        kind=issue.kind.value,
        was=locked.current.state.value,
        to=to.value,
        decider=decider.value,
    )
    state = await IssueStateInterval.replace(
        {"issue_id": issue.id},
        valid_until=None,
        by=actor.user_id,
        reason=to.value,
        db=db,
        state=to,
        decider=decider,
        set_by=actor.user_id,
        note=note[:MAX_DETAIL],
        adjustment_record_id=adjustment_record_id,
    )
    await _announce(issue, to, await _label(issue, db), db)
    return state


async def decide_simple(
    uid: str, to: IssueState, *, actor: Actor, note: str, db: Database
) -> IssueView:
    """A move with no effect on the money — an answer, a withdrawal, the
    timer's escalation — in its own transaction."""
    async with db.transaction():
        locked = await lock_issue(uid, db)
        decider = check_move(locked, to, actor)
        await move(locked, to, decider, actor=actor, note=note, db=db)
        return (await issue_views([locked.issue], db))[0]


async def answer_issue(uid: str, actor: Actor, note: str, *, db: Database) -> IssueView:
    """The counterparty states its side: ``open`` → ``answered``."""
    if not note.strip():
        raise IssueRefused("an answer says something (note)")
    return await decide_simple(uid, IssueState.ANSWERED, actor=actor, note=note, db=db)


async def withdraw_issue(
    uid: str, actor: Actor, note: str, *, db: Database
) -> IssueView:
    """The opener takes it back: any unsettled state → ``withdrawn``."""
    return await decide_simple(uid, IssueState.WITHDRAWN, actor=actor, note=note, db=db)


@dataclass(frozen=True, slots=True)
class EscalationRun:
    """One run of the SLA timer: the issues it escalated and the ones it could
    not move (each by uid), and whether it stopped with more due (its budget
    ran out)."""

    at: datetime
    escalated: tuple[str, ...]
    failed: tuple[str, ...] = ()
    more: bool = False


ESCALATION_BATCH = 500
"""How many overdue open issues one page of the timer's run reads."""

ESCALATION_BUDGET = timedelta(seconds=10)
"""The longest one run of the timer keeps paging; the rest wait for the next
tick (the finalize job's, every minute)."""


def overdue_open(when: datetime, db: Database) -> QuerySet:
    """The issues still ``open`` whose answer deadline is at or before
    ``when`` — the timer's work, and nothing else.

    The deadline is frozen on the append-only issue row and stays there after
    the issue is answered, escalated or decided, so the read joins the state
    in force: a decided issue past its deadline is never read again. Reading
    every issue past its deadline and dropping the decided ones afterwards
    fills each page with the oldest decided issues once a page's worth of
    them exists, and no newer issue ever escalates."""
    return UsageIssue.objects.using(db).filter(
        Exists(
            IssueStateInterval.objects.filter(
                issue_id=OuterRef("id"),
                valid_until__isnull=True,
                state=IssueState.OPEN,
            )
        ),
        respond_by__lte=when,
    )


async def escalate_overdue(
    *,
    db: Database,
    at: datetime | None = None,
    batch: int = ESCALATION_BATCH,
    budget: timedelta = ESCALATION_BUDGET,
) -> EscalationRun:
    """Move every issue still ``open`` past its ``respond_by`` to
    ``escalated`` — the timer's move, each in its own transaction under the
    issue's locks (an answer that got there first wins, and this reads it).

    Reads only issues still open (:func:`overdue_open`), keyset-paged by
    ``(respond_by, id)`` a batch at a time until a batch comes back short or
    ``budget`` is spent — the rest wait for the next tick. One issue's
    failure is its own: logged, and the run goes on past it."""
    when = at if at is not None else utc_now()
    started = monotonic()
    escalated: list[str] = []
    failed: list[str] = []
    after: UsageIssue | None = None
    more = False
    while True:
        qs = overdue_open(when, db)
        if after is not None and after.respond_by is not None:
            qs = qs.filter(
                Q(respond_by__gt=after.respond_by)
                | Q(respond_by=after.respond_by, id__gt=after.id)
            )
        due = await qs.order_by("respond_by", "id").limit(batch).all()
        for issue in due:
            try:
                moved = await _escalate_one(issue, db)
            # blind-except: one issue's failure is its own (docstring)
            except Exception as exc:
                failed.append(issue.uid)
                logger.warning(
                    "marketplace: the SLA timer could not escalate issue {issue}: "
                    "{error!r}; it stays open and is tried on the next run",
                    issue=issue.uid,
                    error=exc,
                )
                continue
            if moved:
                escalated.append(issue.uid)
        if len(due) < batch:
            break
        after = due[-1]
        if monotonic() - started >= budget.total_seconds():
            more = True
            break
    if escalated:
        logger.info(
            "marketplace: {count} issue(s) escalated past their answer deadline",
            count=len(escalated),
        )
    return EscalationRun(when, tuple(escalated), tuple(failed), more)


async def _escalate_one(issue: UsageIssue, db: Database) -> bool:
    """Escalate one overdue issue in its own transaction; False when a move
    that got there first left it no longer open."""
    async with db.transaction():
        locked = await lock_issue(issue.uid, db)
        if locked.current.state is not IssueState.OPEN:
            return False
        deadline = "" if issue.respond_by is None else issue.respond_by.isoformat()
        await move(
            locked,
            IssueState.ESCALATED,
            IssueDecider.TIMER,
            actor=TIMER,
            note=f"no answer by {deadline}",
            db=db,
        )
    return True


# ── Announcing ───────────────────────────────────────────────────────────────


async def _label(issue: UsageIssue, db: Database) -> str:
    """How the parties know the subject: the request's or job's uid, the
    statement's uid and line."""
    if issue.request_id is not None:
        request = (
            await InferenceRequest.objects.using(db).filter(id=issue.request_id).first()
        )
        return "" if request is None else request.uid
    if issue.job_id is not None:
        job = await BatchJob.objects.using(db).filter(id=issue.job_id).first()
        return "" if job is None else job.uid
    line = (
        await StatementLine.objects.using(db).filter(id=issue.statement_line_id).first()
    )
    statement = (
        None
        if line is None
        else await Statement.objects.using(db).filter(id=line.statement_id).first()
    )
    return "" if statement is None or line is None else f"{statement.uid}#{line.id}"


async def _announce(
    issue: UsageIssue, state: IssueState, label: str, db: Database
) -> None:
    """``issue.<state>`` to both parties' endpoints, in the caller's
    transaction (module docstring). The body names the issue and its subject
    — never an organization id, so neither party learns the other's."""
    data: dict[str, JSONValue] = {
        "issue_id": issue.uid,
        "kind": issue.kind.value,
        "state": state.value,
        "subject": issue.subject.value,
        "subject_id": label,
        "opened_by": issue.opened_by.value,
        "amount_claimed": None
        if issue.amount_claimed is None
        else str(quantity(issue.amount_claimed)),
        "currency": issue.currency,
        "respond_by": None
        if issue.respond_by is None
        else issue.respond_by.isoformat(),
    }
    for org_id in dict.fromkeys((issue.customer_org_id, issue.provider_org_id)):
        if org_id is None:
            continue
        await emit(
            org_owner(org_id),
            ISSUE_EVENT_PREFIX + state.value,
            data,
            event_id=f"{issue.uid}.{state.value}",
            db=db,
        )


# ── Reading ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class IssueView:
    """An issue, what it is about, and every state it has held, oldest
    first."""

    issue: UsageIssue
    subject_label: str
    states: tuple[IssueStateInterval, ...]
    period: date | None = None

    @property
    def state(self) -> IssueState:
        return self.states[-1].state

    @property
    def request_uid(self) -> str:
        return self.subject_label if self.issue.request_id is not None else ""

    def to_json(self, *, operator: bool = False) -> dict[str, JSONValue]:
        """The issue as a party reads it — or, for the operator, with who set
        each state (``set_by``, an account id). A party is never shown the
        counterparty's account ids (the one disclosure rule)."""
        return {
            "id": self.issue.uid,
            "subject": self.issue.subject.value,
            "subject_id": self.subject_label,
            "request_id": self.request_uid or None,
            "kind": self.issue.kind.value,
            "opened_by": self.issue.opened_by.value,
            "usage_record_id": self.issue.usage_record_id,
            "detail": self.issue.detail,
            "currency": self.issue.currency,
            "period": None if self.period is None else self.period.isoformat()[:7],
            "amount_claimed": None
            if self.issue.amount_claimed is None
            else str(quantity(self.issue.amount_claimed)),
            "respond_by": None
            if self.issue.respond_by is None
            else self.issue.respond_by.isoformat(),
            "state": self.state.value,
            "history": [
                {
                    "state": s.state.value,
                    "decider": s.decider.value,
                    "from": s.valid_from.isoformat(),
                    "until": None
                    if s.valid_until is None
                    else s.valid_until.isoformat(),
                    "note": s.note,
                    "adjustment_record_id": s.adjustment_record_id,
                    **({"set_by": s.set_by} if operator else {}),
                }
                for s in self.states
            ],
        }


async def issue_views(issues: Sequence[UsageIssue], db: Database) -> list[IssueView]:
    """``issues`` with their state histories and subject labels, in order."""
    if not issues:
        return []
    ids = [i.id for i in issues]
    states = (
        await IssueStateInterval.objects.using(db)
        .filter(issue_id__in=ids)
        .order_by("valid_from", "id")
        .all()
    )
    by_issue: dict[int, list[IssueStateInterval]] = {}
    for state in states:
        by_issue.setdefault(state.issue_id, []).append(state)
    return [
        IssueView(
            i,
            await _label(i, db),
            tuple(by_issue.get(i.id, ())),
            await stated_period(i, db),
        )
        for i in issues
    ]


ORG_ISSUES_PAGE = 200
"""The most issues one organization's list answers, newest first."""


async def org_issues(org_id: int, db: Database) -> list[IssueView]:
    """The issues whose subject ``org_id`` is a party of — as the customer or
    as the provider — newest first. Nobody else's."""
    rows = (
        await UsageIssue.objects.using(db)
        .filter(Q(customer_org_id=org_id) | Q(provider_org_id=org_id))
        .order_by("-id")
        .limit(ORG_ISSUES_PAGE)
        .all()
    )
    return await issue_views(rows, db)


async def org_issue(org_id: int, uid: str, db: Database) -> IssueView:
    """One issue ``org_id`` is a party of; any other is a 404, the answer for
    one that does not exist."""
    issue = await UsageIssue.objects.using(db).filter(uid=uid[:40]).first()
    if issue is None or org_id not in (issue.customer_org_id, issue.provider_org_id):
        raise MarketNotFound(f"issue {uid[:40]} does not exist")
    return (await issue_views([issue], db))[0]


async def unsettled_on(
    provider_org_id: int, currency: str, period: date, db: Database
) -> int:
    """How many issues about what ``period`` stated for ``provider_org_id``
    are still waiting for a decision — its reserve for the period is held
    while any is.

    An issue opened before its subject was rated has no period frozen on it
    (nothing was stated yet); its period is the one its subject's lines were
    first posted in since (:func:`stated_period`), read here — so an open
    dispute about a request holds the reserve of the period the request is
    stated in, whenever it was opened."""
    undecided = await (
        UsageIssue.objects.using(db)
        .filter(
            Exists(
                IssueStateInterval.objects.filter(
                    issue_id=OuterRef("id"),
                    valid_until__isnull=True,
                    state__in=list(UNSETTLED),
                )
            ),
            Q(subject_period=period) | Q(subject_period__isnull=True),
            provider_org_id=provider_org_id,
            currency=currency,
        )
        .all()
    )
    return sum([await stated_period(issue, db) == period for issue in undecided])


async def stated_period(issue: UsageIssue, db: Database) -> date | None:
    """The settlement period ``issue``'s subject was first stated in: the one
    frozen on it at open, or — when its subject had no line yet then (a
    request or a job not rated) — the one its first line was posted in
    since. ``None`` while it still has none."""
    if issue.subject_period is not None:
        return issue.subject_period
    if issue.request_id is not None:
        return await _first_period([issue.request_id], db)
    if issue.job_id is not None:
        items = (
            await BatchJobItem.objects.using(db)
            .filter(job_id=issue.job_id)
            .values_list("request_id", flat=True)
            .all()
        )
        return await _first_period(list(items), db)
    return None
