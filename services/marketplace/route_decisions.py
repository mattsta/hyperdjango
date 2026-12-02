"""Route decisions: why each accept went where it went, written off the request path.

Accept (:mod:`services.marketplace.accept`) builds one :class:`DecisionFact`
per accept, routed or refused, and appends it to :data:`DECISIONS` — a
background-only :class:`~hyperdjango.batchwriter.BatchWriter` (the attempt
timings' shape, :mod:`services.marketplace.analytics`): the request pays an
append, never a database round trip, and never inside its transaction. The
periodic flush (every process flushes what it buffered) builds each
:class:`~services.marketplace.models.RouteDecision` row and writes the batch,
a row whose uid is already written (a retried flush) skipped.

Telemetry, never money and never routing: the chosen offer is on the
request's snapshot, which is what rating reads, and the route a fallback
needs is frozen there too (in the accept's transaction). The decision is what
explain, the operator's refusal counts and "unfilled demand" read — a
decision dropped at the writer's bound, or one whose row the model refuses,
costs an explanation, never a fallback. Both are recorded as
:class:`~services.marketplace.models.WriterDrop` rows under
:data:`DECISIONS_LEDGER` (the bound's by the writer, a refused row's by
:func:`persist_decisions`), which ``marketplace.route_decision_drops`` reads.

A decision is recorded for every accept, routed or refused, for every batch
item (:mod:`services.marketplace.batch`, routed or refused with its job), and
for every fallback that routed; a refused fallback admitted nothing and names no
request, so it leaves none (the router has the refusal's body, and
``hyperdjango_marketplace_route_fallbacks_total{result}`` counts it).

Every decision recorded is also counted, here and nowhere else:
``hyperdjango_marketplace_route_decisions_total{outcome}`` and
``hyperdjango_marketplace_route_exclusions_total{stage, reason}`` — both
label sets bounded enums (:class:`~services.marketplace.models.RouteOutcome`,
:class:`~services.marketplace.candidates.Stage`,
:class:`~services.marketplace.routing.ExclusionReason`), never an offer or an
organization. A dropped decision (the writer's bound) is still counted: the
counters are bumped before the append.

Usage:
    await record_decision(fact, by_stage)       # on the accept path
    DECISIONS.install(app)                      # once, on the app's lifecycle
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.batchwriter import BatchWriter, DroppedRows
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.ledger import LedgerEntry, insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.pricing import quantize_for_ledger
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.validator import ValidationErrors
from services.marketplace.analytics import persist_timing_drops
from services.marketplace.models import RouteDecision, RouteOutcome

ROUTE_DECISIONS = CounterVec(
    "hyperdjango_marketplace_route_decisions_total",
    "Route decisions (every accept and every batch item, routed or refused, "
    "and every routed fallback), by outcome.",
    ("outcome",),
)
ROUTE_EXCLUSIONS = CounterVec(
    "hyperdjango_marketplace_route_exclusions_total",
    "Live offers a route decision did not route to, by pipeline stage and reason code.",
    ("stage", "reason"),
)

DECISIONS_LEDGER = "marketplace.route_decisions"
"""The writer's name (its metrics and drop records carry it)."""

DECISION_MAX_PENDING = 100_000
DECISION_FLUSH_BATCH = 500
DECISION_FLUSH_INTERVAL = 0.25


@dataclass(slots=True, init=False, eq=False)
class DecisionFact:
    """One accept's routing, as accept decided it — what the request path
    buffers; the row is built by the flush (:func:`decision_row`). Built per
    accept, so the constructor is written."""

    uid: str
    request_id: int | None
    decided_at: datetime
    org_id: int
    key_id: int | None
    client_app_id: int | None
    model_id: int
    mode_id: int
    tier_id: int
    currency: str
    policy_key: str
    seed: int
    sort: str
    candidates: list[int]
    chosen_offer_id: int | None
    excluded: dict[str, int]
    excluded_offers: dict[str, str]
    demoted: int
    fallbacks: int
    board_stale: bool
    outcome: RouteOutcome
    request_policy: dict[str, JSONValue]
    used_parameters: list[str]
    bid_request: Decimal | None
    bid_unit: dict[str, str]
    unfilled_worst: Decimal | None

    def __init__(
        self,
        uid: str,
        request_id: int | None,
        decided_at: datetime,
        org_id: int,
        key_id: int | None,
        client_app_id: int | None,
        model_id: int,
        mode_id: int,
        tier_id: int,
        currency: str,
        policy_key: str,
        seed: int,
        sort: str,
        candidates: list[int],
        chosen_offer_id: int | None,
        excluded: dict[str, int],
        excluded_offers: dict[str, str],
        demoted: int,
        fallbacks: int,
        board_stale: bool,
        outcome: RouteOutcome,
        request_policy: dict[str, JSONValue],
        used_parameters: list[str],
        bid_request: Decimal | None = None,
        bid_unit: dict[str, str] | None = None,
        unfilled_worst: Decimal | None = None,
    ) -> None:
        self.uid = uid
        self.request_id = request_id
        self.decided_at = decided_at
        self.org_id = org_id
        self.key_id = key_id
        self.client_app_id = client_app_id
        self.model_id = model_id
        self.mode_id = mode_id
        self.tier_id = tier_id
        self.currency = currency
        self.policy_key = policy_key
        self.seed = seed
        self.sort = sort
        self.candidates = candidates
        self.chosen_offer_id = chosen_offer_id
        self.excluded = excluded
        self.excluded_offers = excluded_offers
        self.demoted = demoted
        self.fallbacks = fallbacks
        self.board_stale = board_stale
        self.outcome = outcome
        self.request_policy = request_policy
        self.used_parameters = used_parameters
        self.bid_request = bid_request
        self.bid_unit = {} if bid_unit is None else bid_unit
        self.unfilled_worst = unfilled_worst


def decision_row(fact: DecisionFact) -> RouteDecision:
    """The row of one decision."""
    return RouteDecision(
        uid=fact.uid,
        request_id=fact.request_id,
        decided_at=fact.decided_at,
        org_id=fact.org_id,
        key_id=fact.key_id,
        client_app_id=fact.client_app_id,
        model_id=fact.model_id,
        mode_id=fact.mode_id,
        tier_id=fact.tier_id,
        currency=fact.currency,
        policy_key=fact.policy_key,
        seed=f"{fact.seed:016x}",
        sort=fact.sort,
        candidates=fact.candidates,
        chosen_offer_id=fact.chosen_offer_id,
        excluded=fact.excluded,
        excluded_offers=fact.excluded_offers,
        demoted=fact.demoted,
        fallbacks=fact.fallbacks,
        board_stale=fact.board_stale,
        outcome=fact.outcome,
        request_policy=fact.request_policy,
        used_parameters=fact.used_parameters,
        bid_request=None
        if fact.bid_request is None
        else quantize_for_ledger(fact.bid_request),
        bid_unit=fact.bid_unit,
        unfilled_worst=None
        if fact.unfilled_worst is None
        else quantize_for_ledger(fact.unfilled_worst),
    )


async def persist_decisions(
    entries: list[LedgerEntry[DecisionFact]], db: Database | None = None
) -> None:
    """Write one batch of decisions on ``db`` (the default database); a uid
    already written is skipped. A fact whose row the model refuses is logged
    by its uid and left out (a batch that can never be written would hold
    every later one behind it) — and recorded as dropped
    (:class:`~services.marketplace.models.WriterDrop`), so the doctor counts
    it with the writer's own drops."""
    rows: list[RouteDecision] = []
    refused_at: list[datetime] = []
    for entry in entries:
        try:
            rows.append(decision_row(entry.row))
        except ValidationErrors as exc:
            refused_at.append(utc_now())
            logger.error(
                "route decision {uid} was not written: its row is refused ({err})",
                uid=entry.row.uid,
                err=exc,
            )
    await insert_new_rows(RouteDecision, rows, conflict=("uid",), db=db)
    if refused_at:
        # After the rows: a retried flush re-inserts nothing (the uids are
        # written) and records the refused ones once — the record is the
        # last write, so a batch it failed on is retried whole.
        await persist_timing_drops(
            DroppedRows(
                DECISIONS_LEDGER, len(refused_at), refused_at[0], refused_at[-1]
            ),
            db,
        )


def decision_writer(
    persist: Callable[
        [list[LedgerEntry[DecisionFact]]], Awaitable[None]
    ] = persist_decisions,
    persist_drops: Callable[[DroppedRows], Awaitable[None]] = persist_timing_drops,
    *,
    max_pending: int = DECISION_MAX_PENDING,
) -> BatchWriter[DecisionFact]:
    """A background-only writer of route decisions (``persist`` and the bound
    replaceable for a test)."""
    return BatchWriter(
        persist,
        flush_batch=DECISION_FLUSH_BATCH,
        flush_interval_seconds=DECISION_FLUSH_INTERVAL,
        name=DECISIONS_LEDGER,
        max_pending=max_pending,
        inline_flush=False,
        persist_drops=persist_drops,
    )


DECISIONS: BatchWriter[DecisionFact] = decision_writer()
"""The process's writer of route decisions (installed on the app's
lifecycle)."""
DECISIONS.pin_process_lifetime()


async def record_decision(
    fact: DecisionFact,
    by_stage: Mapping[tuple[str, str], int],
    writer: BatchWriter[DecisionFact] = DECISIONS,
) -> None:
    """Count one decision — its outcome, and its exclusions by ``(stage,
    reason)`` (``by_stage``) — and buffer it: an append; the background
    flush writes it."""
    ROUTE_DECISIONS.inc_tuple((fact.outcome.value,))
    for labels, count in by_stage.items():
        ROUTE_EXCLUSIONS.inc_tuple(labels, count)
    await writer.record(fact)


pin_class(DecisionFact)
pin_class(RouteOutcome)
for _member in RouteOutcome:
    immortal(_member)
    immortal(_member.value)
