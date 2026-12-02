"""Where a batch job stands, and telling the customer when it settles.

**Derived state.** A job's state is read from its items' request states
every time (:func:`job_state`): ``in_progress`` while any item is pending,
``completed`` when every item completed, ``completed_partial`` when some did
and the rest expired, ``failed`` when none completed. Nothing stores it, so
nothing can let it drift.

**The completion callback.** The moment a job's last pending item settles —
completed by usage (:func:`~services.marketplace.traffic.complete_request`)
or expired at its window's end (:mod:`services.marketplace.batch`) — the
customer organization's webhook endpoints are told, through the platform's
outbox (:func:`hyperdjango.webhooks.emit`), INSIDE the transaction that
settled the item: the event goes out exactly when that settlement commits,
and never for a settlement rolled back. One event per job, whatever its
outcome: ``batch.completed``, ``batch.completed_partial`` or
``batch.failed``, under the event id ``{job uid}.settled`` (the outbox's
idempotency key — a second emit of it writes nothing).

Two items of one job settling at once would each read the other as still
pending and neither announce. So the settling transaction locks the JOB row
(``FOR UPDATE``) after its own item's state is written and before it reads
the items: the second settler waits for the first to commit, then reads its
item settled — exactly one of them sees the job done, and it announces.
Lock order is always request, then job.

The endpoints are the organization's own (owner ``EntityRef("org", id)``),
managed through the platform's webhook verbs on the marketplace's routes.

Usage:
    state = job_state([item_state(r.state) for r in requests])
    announced = await announce_if_settled(request, db=db)
"""

from collections.abc import Sequence

from hyperdjango.audit import EntityRef
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.logging import logger
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import WebhookEventType, emit, register_event_type
from services.marketplace.models import (
    PENDING_STATES,
    BatchJob,
    BatchJobItem,
    InferenceRequest,
    RequestState,
)
from services.marketplace.observability import WEBHOOK_EVENTS

# ── State, derived ──────────────────────────────────────────────────────────


class ItemState(Enum):
    """Where one item stands, read from its request's state."""

    PENDING = "pending"
    COMPLETED = "completed"
    EXPIRED = "expired"


class JobState(Enum):
    """Where a job stands, derived from its items (:func:`job_state`)."""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    COMPLETED_PARTIAL = "completed_partial"
    FAILED = "failed"


def item_state(state: RequestState) -> ItemState:
    """An item's state from its request's state: pending while queued or
    running, completed once its usage arrived, expired at its window's end
    with none (a request that failed is not completed either)."""
    if state in PENDING_STATES:
        return ItemState.PENDING
    if state is RequestState.SUCCEEDED:
        return ItemState.COMPLETED
    return ItemState.EXPIRED


def job_state(states: Sequence[ItemState]) -> JobState:
    """A job's state from its items': in progress while any is pending;
    completed when all completed; completed partial when some did; failed
    when none did."""
    if any(state is ItemState.PENDING for state in states):
        return JobState.IN_PROGRESS
    completed = sum(1 for state in states if state is ItemState.COMPLETED)
    if completed == len(states):
        return JobState.COMPLETED
    return JobState.COMPLETED_PARTIAL if completed else JobState.FAILED


# ── The events ───────────────────────────────────────────────────────────────

BATCH_COMPLETED = "batch.completed"
BATCH_COMPLETED_PARTIAL = "batch.completed_partial"
BATCH_FAILED = "batch.failed"

EVENT_OF: frozendict[JobState, str] = frozendict(
    {
        JobState.COMPLETED: BATCH_COMPLETED,
        JobState.COMPLETED_PARTIAL: BATCH_COMPLETED_PARTIAL,
        JobState.FAILED: BATCH_FAILED,
    }
)
"""The event a settled job is announced as."""

ISSUE_EVENT_PREFIX = "issue."
"""An issue's events are ``issue.<state>``: one per state it enters
(:mod:`services.marketplace.issues`), sent to both parties of its subject."""

ISSUE_EVENTS: tuple[WebhookEventType, ...] = (
    WebhookEventType("issue.open", "An issue was opened on one of your sales"),
    WebhookEventType("issue.answered", "The other party answered an issue"),
    WebhookEventType(
        "issue.escalated", "An issue's answer deadline passed with no answer"
    ),
    WebhookEventType("issue.accepted", "The operator accepted an issue"),
    WebhookEventType("issue.rejected", "The operator rejected an issue"),
    WebhookEventType("issue.withdrawn", "An issue was withdrawn by its opener"),
)

STATEMENT_ISSUED = "statement.issued"

SPOT_TICK_REFUSED = "spot.tick_refused"
"""To a provider: a tick its schedule or formula called for was not posted
(:mod:`services.marketplace.spot_jobs`)."""

SPOT_PRICE_MOVED = "spot.price_moved"
"""To a customer: an ask of a model it subscribed to moved past its
threshold (:mod:`services.marketplace.spot_notify`)."""

SPOT_EVENTS: tuple[WebhookEventType, ...] = (
    WebhookEventType(
        SPOT_TICK_REFUSED,
        "A spot tick your schedule or formula called for was not posted "
        "(refused, or its demand index was stale)",
    ),
    WebhookEventType(
        SPOT_PRICE_MOVED,
        "A spot ask of a model you subscribed to moved past your threshold",
    ),
)

BOOK_OWN_ORDER = "book.own_order"
"""To a customer: one of its resting bids moved — opened, crossed (or
crossed at a better price), no longer crossing, suspended, resumed or
cancelled. A state snapshot, not a delta: apply iff its ``book_seq`` is
past the last one applied (:mod:`services.marketplace.book`)."""

BOOK_WATCH = "book.watch"
"""To an organization: one of its market watches fired — the best ask it
watches crossed its line or moved by its basis points. A state snapshot,
not a delta: apply iff its ``book_seq`` is past the last one applied
(:mod:`services.marketplace.book_watch`)."""

BOOK_EVENTS: tuple[WebhookEventType, ...] = (
    WebhookEventType(
        BOOK_OWN_ORDER,
        "One of your resting bids in the order book moved: opened, crossed, "
        "no longer crossing, suspended, resumed or cancelled",
    ),
    WebhookEventType(
        BOOK_WATCH,
        "One of your market watches fired: the best ask it watches crossed "
        "its line or moved by its basis points",
    ),
)

MARKETPLACE_EVENTS: tuple[WebhookEventType, ...] = (
    WebhookEventType(BATCH_COMPLETED, "Every item of a batch job completed"),
    WebhookEventType(
        BATCH_COMPLETED_PARTIAL,
        "A batch job settled: some items completed, the rest expired unbilled",
    ),
    WebhookEventType(
        BATCH_FAILED, "A batch job settled with no item completed: none is billed"
    ),
    *ISSUE_EVENTS,
    WebhookEventType(
        STATEMENT_ISSUED,
        "A settlement period closed: your invoice or settlement statement for it",
    ),
    *SPOT_EVENTS,
    *BOOK_EVENTS,
)
"""The event types a customer's endpoint may subscribe to."""

for _event in MARKETPLACE_EVENTS:
    register_event_type(_event)


def org_owner(org_id: int) -> EntityRef:
    """The webhook owner an organization's endpoints are registered under."""
    return EntityRef("org", org_id)


def settled_event_id(job_uid: str) -> str:
    """The one event id a job's settlement is announced under."""
    return f"{job_uid}.settled"


async def announce_if_settled(
    request: InferenceRequest, *, db: Database
) -> JobState | None:
    """If ``request`` is a batch item whose job has no item left pending,
    announce the job's settlement to its organization's endpoints — in the
    caller's transaction, which just moved ``request`` out of pending under
    its lock. Returns the state announced, ``None`` when the request is not
    a batch item or its job is still in progress (module docstring for the
    job lock that makes exactly one settler announce)."""
    if request.due_by is None:
        return None
    item = await BatchJobItem.objects.using(db).filter(request_id=request.id).first()
    if item is None:
        return None
    job = (
        await BatchJob.objects.using(db)
        .filter(id=item.job_id)
        .select_for_update()
        .first()
    )
    if job is None:
        return None
    request_ids = (
        await BatchJobItem.objects.using(db)
        .filter(job_id=job.id)
        .values_list("request_id", flat=True)
        .all()
    )
    request_states = (
        await InferenceRequest.objects.using(db)
        .filter(id__in=list(request_ids))
        .values_list("state", flat=True)
        .all()
    )
    states = [item_state(RequestState(value)) for value in request_states]
    settled = job_state(states)
    if settled is JobState.IN_PROGRESS:
        return None
    counts: dict[str, JSONValue] = {
        kind.value: sum(1 for s in states if s is kind) for kind in ItemState
    }
    emitted = await emit(
        org_owner(job.org_id),
        EVENT_OF[settled],
        {
            "job_id": job.uid,
            "state": settled.value,
            "item_count": job.item_count,
            "counts": counts,
            "submitted_at": job.submitted_at.isoformat(),
            "due_by": job.due_by.isoformat(),
            "currency": job.currency,
        },
        event_id=settled_event_id(job.uid),
        db=db,
    )
    WEBHOOK_EVENTS.inc_tuple((settled.value,))
    logger.info(
        "marketplace: batch {job} settled {state}; announced to {count} endpoint(s)",
        job=job.uid,
        state=settled.value,
        count=len(emitted.deliveries),
    )
    return settled
