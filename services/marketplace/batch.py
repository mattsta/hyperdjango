"""Batch jobs: a settlement envelope for many requests, never a workflow engine.

A customer submits a batch against a batch-mode offer — a SECOND offer of a
listing, in a batch fulfillment mode (``latency_class = async`` with a
``default_sla``), with its own rate card (half the realtime price, say). There
is no discount flag anywhere: what a batch item costs is what its offer's card
says, and the rater prices it exactly as it prices any request.

* :func:`submit_batch` — the accept pipeline's stages 0–7 run once per item
  over one read of the market at one instant
  (:func:`~services.marketplace.accept.screen_orders` — the SAME stages accept
  runs, not a copy): the customer's routing policy (the organization's, the
  attributed app's, the key's and the batch's own ``provider`` object) on the
  index rows, every item quoted by the one matcher over what it leaves, the
  caller's providers and the policy's price caps on each item's own price.
  An item left nothing is refused exactly as an accept would be (403 access,
  409 policy / price / nothing on sale). Then the ONE offer every item may be
  sold under is chosen (the cheapest in total among the offers each item may
  be routed to; none common is a 409 — the items are submitted as separate
  jobs); the policy's ranking preferences (``sort``, ``order``, performance
  demotion) order a single request's candidates and do not choose a job's
  offer. Then one transaction: the contract in force (refused as an accept
  refuses it), each item's place in the batch quota pool
  (:mod:`services.marketplace.quotas` — batch items never spend the realtime
  pool), the job, and per item a request and its frozen snapshot, exactly as
  :func:`~services.marketplace.traffic.accept_request` freezes one. The
  item's window is the job's: ``due_by`` = submission + the mode's
  ``default_sla``, and its report deadline runs from there. Every item
  leaves one route decision (:mod:`services.marketplace.route_decisions`,
  the accept's trail recorded through the same one path, keyed by the
  item's request uid): ``routed`` on the job's offer; refused, the item's
  own refusal when the pipeline left it nothing, else the job's
  (``batch_refused`` when another item's refusal or no common offer sank
  it) — so the decision counters, the operator's refusals and the
  ``demand`` grain count batch traffic as they count accepts.

* An item COMPLETES the way any request does: the router's trailer
  (:func:`~services.marketplace.traffic.ingest_usage`) or the provider's own
  report, each rated on the item's frozen card.

* :func:`expire_due_items` — the scheduled job (the finalize tick): every item
  still pending at its ``due_by`` is expired under its request's lock — no
  usage, so no ledger line and nothing billed; an open hold is released. The
  router's usage and the expiry take the same lock, so an item is completed
  or expired, never both: usage that arrives first completes it, and usage
  after the expiry (or after ``due_by``) is refused
  (:class:`~services.marketplace.traffic.BatchItemExpired`).

A job's state is DERIVED from its items' request states every time it is
read (:func:`~services.marketplace.notifications.job_state`):
``in_progress`` while any item is pending, ``completed`` when every item
completed, ``completed_partial`` when some did and the rest expired,
``failed`` when none completed. Nothing stores it, so nothing can let it
drift. The transaction that settles a job's last pending item announces the
settlement to the organization's webhook endpoints
(:func:`~services.marketplace.notifications.announce_if_settled`), once per
job; a caller without an endpoint polls ``GET /api/v1/batches/{id}``.

Usage:
    view = await submit_batch(order, org_id=org_id, user_id=uid, key_id=kid, db=db)
    run = await expire_due_items(db=db)
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.logging import logger
from hyperdjango.native import token_hex
from hyperdjango.pricing import quantity, total
from hyperdjango.query import QuerySet
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.accept import (
    DecisionTrail,
    Refusal,
    RequestOrder,
    Screened,
    SpotAskMoved,
    SpotRecheck,
    frozen_policy,
    nothing_routable,
    screen_orders,
    spot_refusal,
    trail_for,
)
from services.marketplace.candidates import Candidate, Ranked
from services.marketplace.client_app_attribution import (
    app_table,
    count_attribution,
    resolve_client_app,
)
from services.marketplace.contracts import NoContract
from services.marketplace.market import (
    MarketNotFound,
    QuoteLine,
    catalog_model,
    fulfillment_mode,
    service_tier,
)
from services.marketplace.models import (
    PENDING_STATES,
    BatchJob,
    BatchJobItem,
    InferenceRequest,
    LatencyClass,
    LedgerAccount,
    LedgerEntry,
    Provider,
    RequestSnapshot,
    RequestState,
    RouteOutcome,
    UsageRecord,
)
from services.marketplace.notifications import (
    ItemState,
    JobState,
    announce_if_settled,
    item_state,
    job_state,
)
from services.marketplace.observability import (
    BATCH_ITEMS,
    BATCH_JOBS,
    BacklogReading,
    BatchItemOutcome,
    BatchJobResult,
    record_batch_backlog,
)
from services.marketplace.perf_board import Circuit
from services.marketplace.policy import (
    check_declared,
    check_quantities_in,
    load_metrics,
)
from services.marketplace.promotions import promotions_for_sale
from services.marketplace.quotas import QuotaExhausted, Sale, admit, pool_of
from services.marketplace.rating import account_net, current_usage, release_hold
from services.marketplace.routing import ProviderPolicyBody, RoutingPolicyRefused
from services.marketplace.spot_ask import fresh_states
from services.marketplace.traffic import (
    SaleTerms,
    UnratableSale,
    complete_request,
    contract_for_sale,
    frozen_snapshot,
    locked_request,
    new_request_uid,
)

MAX_BATCH_ITEMS = 1000
"""The most items one job carries — a larger batch is several jobs."""

MAX_CUSTOM_ID = 64
"""The longest ``custom_id`` a caller may name an item by."""

JOB_UID_PREFIX = "batch_"

EXPIRY_BATCH = 500
"""How many overdue items the expiry job reads at a time."""

EXPIRY_BUDGET = timedelta(seconds=10)
"""How long one expiry run keeps reading. It runs on the finalize tick, before
the finalize job's own budget, and both fit inside the minute."""

JOBS_LISTED = 50
"""How many of an organization's jobs the list returns, newest first."""

_THIS = sys.modules[__name__]
"""This module, as the writer of jobs, their items, and a batch item's
expiry."""

_PENDING: tuple[RequestState, ...] = tuple(
    sorted(PENDING_STATES, key=lambda state: state.value)
)


# ── Refusals ─────────────────────────────────────────────────────────────────


class BatchRefused(ValueError):
    """A batch that cannot be submitted as stated."""


class NoCommonOffer(LookupError):
    """Every item has an offer it may be sold under, but no one offer serves
    them all — a job is one offer's; its items are submitted as separate
    jobs."""


register_exception_status(BatchRefused, 400, safe_detail=True)
register_exception_status(NoCommonOffer, 409, safe_detail=True)


# ── Submission ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BatchItemSpec:
    """One item as the caller submits it: its own id for it and the input it
    declares — its tokens and, as an accept does, any declared input
    quantities beyond them (``images_in``, ``characters_in`` …, each in its
    metric's reporting unit): quoted when the card sells them, frozen on the
    item's snapshot as declared."""

    custom_id: str
    tokens_in: int
    max_tokens_out: int = 0
    quantities: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BatchOrder:
    """A batch as the caller asks for it: a catalog model in a batch mode and
    a tier, its items, the input facts every item declares, the providers it
    will take (empty = any) and the currency it is billed in."""

    model: str
    mode: str
    tier: str
    items: tuple[BatchItemSpec, ...]
    allow_providers: tuple[str, ...] = ()
    attributes: dict[str, str] = field(default_factory=dict)
    currency: str = "USD"
    # The call's ``X-Client-App`` header and Referer, as sent: every item is
    # attributed to the application they (or the key's binding) resolve to.
    client_app: str = ""
    referer: str = ""
    # The batch's own routing policy (OpenRouter's ``provider`` object and the
    # marketplace's fields), folded onto the organization's, app's and key's —
    # narrowing only — and the parameters every item's body uses.
    provider: ProviderPolicyBody | None = None
    used_parameters: tuple[str, ...] = ()
    # The submitting principal's organization roles: their spend ceilings
    # bind every item's bid, as an accept's.
    roles: frozenset[str] = frozenset()


def _item_order(order: BatchOrder, item: BatchItemSpec) -> RequestOrder:
    """One item as the accept pipeline reads an ask: the batch's model, mode,
    tier, providers, attributes, currency and policy, the item's input."""
    return RequestOrder(
        model=order.model,
        mode=order.mode,
        tier=order.tier,
        tokens_in=item.tokens_in,
        max_tokens_out=item.max_tokens_out,
        allow_providers=order.allow_providers,
        attributes=order.attributes,
        currency=order.currency,
        quantities=dict(item.quantities),
        client_app=order.client_app,
        referer=order.referer,
        provider=order.provider,
        used_parameters=order.used_parameters,
        roles=order.roles,
    )


def new_job_uid() -> str:
    """An opaque job id: 128 random bits, never a row number."""
    return JOB_UID_PREFIX + token_hex(16)


def _check_items(items: Sequence[BatchItemSpec]) -> None:
    if not 0 < len(items) <= MAX_BATCH_ITEMS:
        raise BatchRefused(f"a batch carries 1 to {MAX_BATCH_ITEMS} items")
    seen: set[str] = set()
    for item in items:
        if not 0 < len(item.custom_id) <= MAX_CUSTOM_ID:
            raise BatchRefused(
                f"an item's custom_id is 1 to {MAX_CUSTOM_ID} characters"
            )
        if item.custom_id in seen:
            raise BatchRefused(f"custom_id {item.custom_id!r} names two items")
        seen.add(item.custom_id)


def _common_offer(
    per_item: Sequence[Sequence[QuoteLine]],
) -> list[QuoteLine] | None:
    """The line of each item on the one offer every item may be sold under,
    the cheapest in total for the customer — the items' nets, what they pay
    after the sale's discounts (:mod:`services.marketplace.ranking`) — ties to
    the lower offer id; ``None`` when no offer is in every item's lines."""
    common = set.intersection(
        *({line.offer_id for line in lines} for lines in per_item)
    )
    if not common:
        return None
    by_offer = [{line.offer_id: line for line in lines} for lines in per_item]

    def cost(offer_id: int) -> tuple[Decimal, int]:
        return (total(lines[offer_id].price for lines in by_offer), offer_id)

    chosen = min(common, key=cost)
    return [lines[chosen] for lines in by_offer]


def _counted(result: BatchJobResult) -> None:
    BATCH_JOBS.inc_tuple((result.value,))


BATCH_SORT = "batch"
"""A batch item's decision's sort: the job's one offer first (the cheapest
in total among those every item may be routed to), then the item's other
routable offers in net-price order — the policy's ranking preferences order a
single request's candidates, never a job's offer."""


def _batch_route(chosen: QuoteLine, found: Screened, seed: int) -> Ranked:
    """An item's candidates as its decision records them (:data:`BATCH_SORT`)."""
    ordered = [chosen, *(li for li in found.lines if li.offer_id != chosen.offer_id)]
    return Ranked(
        [Candidate(line, 0, Circuit.CLOSED, None, None) for line in ordered],
        BATCH_SORT,
        seed,
        False,
    )


async def _record_all(trails: Sequence[DecisionTrail], outcome: RouteOutcome) -> None:
    """Record every item's decision with the job's one ``outcome`` — a
    refusal of the whole job, which sold no item."""
    for trail in trails:
        await trail.record(outcome)


async def submit_batch(
    order: BatchOrder,
    *,
    org_id: int,
    user_id: int | None,
    key_id: int | None,
    db: Database,
) -> JobView:
    """Submit ``order``: every item sold on the one offer that serves them all
    and frozen, in one transaction (see the module docstring).

    Refused as :class:`BatchRefused` (400) for a mode that is not a batch
    mode or items that are not 1 to :data:`MAX_BATCH_ITEMS` with distinct ids;
    as the accept refuses a request (409 no offer, 403 access with reason
    codes, 409 ``no_offer_matches_policy`` naming the routing-policy fields
    responsible — the price caps among them — and 403/409 for a policy that
    widens or cannot be met) for an item the pipeline leaves nothing;
    :class:`NoCommonOffer` (409) when no one
    offer serves every item; and
    :class:`~services.marketplace.quotas.QuotaExhausted` (429) when a quota
    grant covering the sale in the batch pool has no room for every item.
    """
    _check_items(order.items)
    await check_declared(order.attributes, db)
    # One read of the catalog for every item's declared quantities.
    catalog = await load_metrics(
        {code for item in order.items for code in item.quantities}, db
    )
    for item in order.items:
        check_quantities_in(catalog, item.quantities)
    model = await catalog_model(order.model, db)
    mode = await fulfillment_mode(order.mode, db)
    tier = await service_tier(order.tier, db)
    if mode.latency_class is not LatencyClass.ASYNC or mode.default_sla is None:
        raise BatchRefused(
            f"mode {mode.code} is not a batch mode: a batch is submitted in an "
            "async mode with a window (default_sla)"
        )
    pool = await pool_of(mode, db)
    at = utc_now()
    attribution = resolve_client_app(
        await app_table(org_id, db), key_id, order.client_app, order.referer
    )
    # The accept pipeline's stages 0–7, once per item over one view: the
    # routing policy the job is under (the organization's, the attributed
    # app's, the key's and the batch's own ``provider`` object), its
    # index-row stages over each item's context need, the quote netted of
    # the discounts each sale would carry (one read for all), the caller's
    # providers and the policy's price caps on each item's own price.
    asks = [_item_order(order, item) for item in order.items]
    # Every item leaves one route decision, as an accept does (the same
    # trail, recorded through the same one path): its uid is the item's
    # request's — a refused job's names no request — so a retried flush
    # writes it once.
    uids = [new_request_uid() for _ in order.items]
    trails = [
        trail_for(
            uid,
            at,
            ask,
            org_id=org_id,
            key_id=key_id,
            app_id=attribution.app_id,
            model=model,
            mode=mode,
            tier=tier,
        )
        for uid, ask in zip(uids, asks, strict=True)
    ]
    try:
        screened = await screen_orders(
            asks,
            model,
            mode,
            tier,
            at,
            org_id=org_id,
            app_id=attribution.app_id,
            key_id=key_id,
            db=db,
        )
    except RoutingPolicyRefused:
        await _record_all(trails, RouteOutcome.REFUSED_POLICY)
        raise
    for trail, found in zip(trails, screened, strict=True):
        compiled = found.resolved.compiled
        trail.policy_key = compiled.generation_key
        trail.excluded = found.excluded
        trail.bids(compiled)
    buyer = screened[0].buyer
    what = f"{model.slug} {mode.code}/{tier.code} in {order.currency}"
    # Each item the pipeline left nothing is refused on its own reasons; the
    # job is refused on the first of them, and every other item's decision
    # is ``batch_refused``.
    refusals: list[Refusal | None] = [
        None
        if found.lines
        else await nothing_routable(
            found, f"{what} (item {item.custom_id})", org_id, db
        )
        for item, found in zip(order.items, screened, strict=True)
    ]
    refused = next((r for r in refusals if r is not None), None)
    if refused is not None:
        for trail, refusal in zip(trails, refusals, strict=True):
            await trail.record(
                RouteOutcome.BATCH_REFUSED if refusal is None else refusal.outcome
            )
        _counted(BatchJobResult(refused.result.value))
        raise refused.error
    lines = _common_offer([list(found.lines) for found in screened])
    if lines is None:
        await _record_all(trails, RouteOutcome.BATCH_REFUSED)
        _counted(BatchJobResult.NO_COMMON_OFFER)
        raise NoCommonOffer(
            f"no one offer{buyer.who} on sale for {what} serves every item of the "
            "batch; submit the items the offers differ on as a separate batch"
        )
    for trail, line, found in zip(trails, lines, screened, strict=True):
        trail.route = _batch_route(line, found, trail.seed)
    first = lines[0]
    provider = buyer.providers[first.provider_id]
    due_by = at + mode.default_sla

    async with db.transaction():
        # Every item priced at the ask in force now on the one offer (the
        # tables now, never the board the quote read).
        fresh = await fresh_states([first.offer_id], db)
        try:
            lines = [
                SpotRecheck(found, ask).judge(line, fresh)
                for line, ask, found in zip(lines, asks, screened, strict=True)
            ]
        except SpotAskMoved as exc:
            _counted(
                BatchJobResult.REFUSED_PRICE
                if exc.priced_out
                else BatchJobResult.NO_OFFER
            )
            await _record_all(trails, spot_refusal(exc)[0])
            raise
        first = lines[0]
        try:
            contract = await contract_for_sale(first, org_id, at, what, db)
        except NoContract:
            _counted(BatchJobResult.NO_CONTRACT)
            await _record_all(trails, RouteOutcome.NO_CONTRACT)
            raise
        except UnratableSale:
            _counted(BatchJobResult.UNRATABLE)
            await _record_all(trails, RouteOutcome.UNRATABLE)
            raise
        try:
            await admit(
                Sale(org_id, key_id, pool, first.listing_id, first.offer_id),
                requests=len(order.items),
                tokens=sum(
                    item.tokens_in + item.max_tokens_out for item in order.items
                ),
                at=at,
                db=db,
            )
        except QuotaExhausted:
            _counted(BatchJobResult.QUOTA_EXHAUSTED)
            await _record_all(trails, RouteOutcome.QUOTA)
            raise
        job = BatchJob(
            uid=new_job_uid(),
            org_id=org_id,
            key_id=key_id,
            user_id=user_id,
            model_id=model.id,
            mode_id=mode.id,
            tier_id=tier.id,
            listing_id=first.listing_id,
            offer_id=first.offer_id,
            provider_id=first.provider_id,
            rate_card_id=first.card.card.id,
            currency=first.card.card.currency,
            item_count=len(order.items),
            submitted_at=at,
            due_by=due_by,
        )
        await job.save(db=db)
        requests = [
            InferenceRequest(
                uid=uid,
                org_id=org_id,
                pool_mode_id=pool.id,
                key_id=key_id,
                listing_id=first.listing_id,
                offer_id=first.offer_id,
                state=RequestState.QUEUED,
                due_by=due_by,
            )
            for uid in uids
        ]
        await authority_objects(InferenceRequest, _THIS).using(db).bulk_create(requests)
        terms = SaleTerms(
            org_id,
            user_id,
            key_id,
            model.id,
            mode.id,
            tier.id,
            provider.org_id,
            contract,
            at,
            order.attributes,
            # Every item is sold on the one offer at one instant: the same
            # promotions are frozen on each.
            await promotions_for_sale(
                offer_id=first.offer_id,
                listing_id=first.listing_id,
                customer_org_id=org_id,
                at=at,
                db=db,
            ),
            attribution.app_id,
        )
        report_due_at = due_by + contract.report_deadline
        # Each item's snapshot freezes the policy the job was routed under
        # (the batch's own provider object and its parameters), as an
        # accept's does; its route_candidates stay empty — a batch item never
        # falls back (the fallback verb refuses it) — with its bid lowered to
        # the one in force (every source's caps), which it is rated under.
        snapshots: list[RequestSnapshot] = []
        for request, line, item, ask, found in zip(
            requests, lines, order.items, asks, screened, strict=True
        ):
            policy = found.resolved.compiled
            snapshot = frozen_snapshot(
                request,
                terms,
                line,
                tokens_in=item.tokens_in,
                max_tokens_out=item.max_tokens_out,
                report_due_at=report_due_at,
                quantities=item.quantities,
                bid_request=policy.max_request,
                bid_cap=policy.bid_cap,
            )
            snapshot.request_policy = frozen_policy(ask, policy)
            snapshot.used_parameters = list(order.used_parameters)
            snapshots.append(snapshot)
        await RequestSnapshot.objects.using(db).bulk_create(snapshots)
        await (
            authority_objects(BatchJobItem, _THIS)
            .using(db)
            .bulk_create(
                [
                    BatchJobItem(
                        job_id=job.id, custom_id=item.custom_id, request_id=request.id
                    )
                    for request, item in zip(requests, order.items, strict=True)
                ]
            )
        )
    _counted(BatchJobResult.SUBMITTED)
    count_attribution(attribution)
    for trail, request in zip(trails, requests, strict=True):
        await trail.record(
            RouteOutcome.ROUTED, request_id=request.id, chosen_offer_id=first.offer_id
        )
    logger.info(
        "marketplace: batch {job} submitted by organization {org}: {items} items "
        "on offer {offer} ({provider}), due by {due}",
        job=job.uid,
        org=org_id,
        items=len(order.items),
        offer=first.offer_id,
        provider=provider.slug,
        due=due_by.isoformat(),
    )
    return (await job_views([job], db))[0]


# ── Reading jobs ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ItemView:
    """One item as its job shows it: the caller's id, the request, where it
    stands, its quoted input and what it has been billed (the net of its lines
    on the customer's receivable — zero for an expired item)."""

    custom_id: str
    request_uid: str
    state: ItemState
    quoted: Mapping[str, str]
    billed: Decimal
    declared: Mapping[str, int] = field(default_factory=dict)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "custom_id": self.custom_id,
            "request_id": self.request_uid,
            "state": self.state.value,
            "declared": dict(self.declared),
            "quoted": dict(self.quoted),
            "billed": str(quantity(self.billed)),
        }


@dataclass(frozen=True, slots=True)
class JobView:
    """A job, its items in submission order, and its derived state."""

    job: BatchJob
    provider_slug: str
    items: tuple[ItemView, ...]

    @property
    def state(self) -> JobState:
        return job_state([item.state for item in self.items])

    def count(self, state: ItemState) -> int:
        return sum(1 for item in self.items if item.state is state)

    @property
    def billed(self) -> Decimal:
        return total(item.billed for item in self.items)

    def to_json(self) -> dict[str, JSONValue]:
        job = self.job
        return {
            "id": job.uid,
            "state": self.state.value,
            "provider": self.provider_slug,
            "offer_id": job.offer_id,
            "listing_id": job.listing_id,
            "rate_card_id": job.rate_card_id,
            "currency": job.currency,
            "submitted_at": job.submitted_at.isoformat(),
            "due_by": job.due_by.isoformat(),
            "item_count": job.item_count,
            "counts": {state.value: self.count(state) for state in ItemState},
            "billed": str(quantity(self.billed)),
            "items": [item.to_json() for item in self.items],
        }


async def job_views(jobs: Sequence[BatchJob], db: Database) -> list[JobView]:
    """``jobs`` with their items, each item's state and bill — five reads for
    any number of jobs."""
    if not jobs:
        return []
    items = (
        await BatchJobItem.objects.using(db)
        .filter(job_id__in=[j.id for j in jobs])
        .order_by("id")
        .all()
    )
    request_ids = [item.request_id for item in items]
    requests = (
        {
            r.id: r
            for r in await InferenceRequest.objects.using(db)
            .filter(id__in=request_ids)
            .all()
        }
        if request_ids
        else {}
    )
    snapshots = (
        {
            s.request_id: s
            for s in await RequestSnapshot.objects.using(db)
            .filter(request_id__in=request_ids)
            .all()
        }
        if request_ids
        else {}
    )
    lines: dict[int, list[LedgerEntry]] = {}
    if request_ids:
        for entry in (
            await LedgerEntry.objects.using(db)
            .filter(
                request_id__in=request_ids,
                account=LedgerAccount.CUSTOMER_RECEIVABLE,
            )
            .all()
        ):
            lines.setdefault(entry.request_id, []).append(entry)
    providers = {
        p.id: p.slug
        for p in await Provider.objects.using(db)
        .filter(id__in=sorted({j.provider_id for j in jobs}))
        .all()
    }
    by_job: dict[int, list[ItemView]] = {}
    for item in items:
        request = requests[item.request_id]
        snapshot = snapshots.get(item.request_id)
        by_job.setdefault(item.job_id, []).append(
            ItemView(
                item.custom_id,
                request.uid,
                item_state(request.state),
                {} if snapshot is None else snapshot.quoted,
                account_net(
                    lines.get(item.request_id, []), LedgerAccount.CUSTOMER_RECEIVABLE
                ),
                {} if snapshot is None else snapshot.declared,
            )
        )
    return [
        JobView(job, providers.get(job.provider_id, ""), tuple(by_job.get(job.id, ())))
        for job in jobs
    ]


async def org_job(org_id: int, uid: str, db: Database) -> JobView:
    """Job ``uid`` of organization ``org_id`` — another organization's job is
    answered exactly as one that does not exist (404)."""
    job = await BatchJob.objects.using(db).filter(uid=uid, org_id=org_id).first()
    if job is None:
        raise MarketNotFound(f"batch {uid} does not exist")
    return (await job_views([job], db))[0]


async def org_jobs(
    org_id: int, db: Database, limit: int = JOBS_LISTED
) -> list[JobView]:
    """Organization ``org_id``'s latest jobs, newest first."""
    jobs = (
        await BatchJob.objects.using(db)
        .filter(org_id=org_id)
        .order_by("-id")
        .limit(limit)
        .all()
    )
    return await job_views(jobs, db)


# ── The expiry job ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ExpiryRun:
    """One run of the expiry job: the instant it expired at, the items it
    expired and the ones it found already completed (by request row id), the
    ones it could not settle, and whether it stopped with more due."""

    at: datetime
    expired: tuple[int, ...]
    completed: tuple[int, ...]
    failed: tuple[int, ...]
    more: bool


def _overdue(when: datetime, db: Database) -> QuerySet:
    """Batch items still pending at or past their window's end."""
    return InferenceRequest.objects.using(db).filter(
        state__in=list(_PENDING), due_by__lte=when
    )


async def expire_due_items(
    *,
    db: Database,
    at: datetime | None = None,
    batch: int = EXPIRY_BATCH,
    budget: timedelta = EXPIRY_BUDGET,
) -> ExpiryRun:
    """Expire every batch item still pending at or before ``at`` (now).

    Reads the index range (state, ``due_by``) a batch at a time, keyset-paged
    by ``(due_by, id)``, until a batch comes back short or ``budget`` is
    spent. Each item is decided in its own transaction under its request's
    lock (the lock usage ingest takes): still pending with no billable usage
    → ``expired``, finished now, its open hold released, nothing billed;
    billable usage already there (an issue the operator accepted) →
    completed. One item's failure is its own: logged, and the run goes on.
    """
    when = at if at is not None else utc_now()
    started = monotonic()
    expired: list[int] = []
    completed: list[int] = []
    failed: list[int] = []
    after: InferenceRequest | None = None
    more = False
    while True:
        qs = _overdue(when, db)
        if after is not None and after.due_by is not None:
            qs = qs.filter(
                Q(due_by__gt=after.due_by) | Q(due_by=after.due_by, id__gt=after.id)
            )
        due = await qs.order_by("due_by", "id").limit(batch).all()
        for request in due:
            try:
                outcome = await _expire(request.id, when, db)
            # blind-except: one item's failure is its own (docstring)
            except Exception as exc:
                failed.append(request.id)
                BATCH_ITEMS.inc_tuple((BatchItemOutcome.FAILED.value,))
                logger.warning(
                    "marketplace: the expiry job could not settle batch item "
                    "{id}: {error!r}; it stays pending and is tried on the next run",
                    id=request.id,
                    error=exc,
                )
                continue
            if outcome is ItemState.EXPIRED:
                expired.append(request.id)
            elif outcome is ItemState.COMPLETED:
                completed.append(request.id)
        if len(due) < batch:
            break
        after = due[-1]
        if monotonic() - started >= budget.total_seconds():
            more = True
            break
    reading = await batch_backlog(when, db)
    record_batch_backlog(reading.due, reading.oldest_due_at)
    if expired:
        logger.info(
            "marketplace: {count} batch item(s) expired at their window's end, "
            "billed nothing",
            count=len(expired),
        )
    return ExpiryRun(when, tuple(expired), tuple(completed), tuple(failed), more)


async def _expire(request_id: int, when: datetime, db: Database) -> ItemState | None:
    """Decide one overdue item in its own transaction; what it became here
    (``None`` when another verb decided it first)."""
    async with db.transaction():
        request = await locked_request(request_id, db)
        if (
            request.state not in PENDING_STATES
            or request.due_by is None
            or request.due_by > when
        ):
            return None
        records = (
            await UsageRecord.objects.using(db).filter(request_id=request_id).all()
        )
        if current_usage(records) is not None:
            await complete_request(request, db)
            return ItemState.COMPLETED
        BATCH_ITEMS.inc_tuple((BatchItemOutcome.EXPIRED.value,))
        await (
            authority_objects(InferenceRequest, _THIS)
            .using(db)
            .filter(id=request.id)
            .update(state=RequestState.EXPIRED, finished_at=when)
        )
        await release_hold(request.id, reason="expired", db=db)
        await announce_if_settled(request, db=db)
        return ItemState.EXPIRED


async def batch_backlog(when: datetime, db: Database) -> BacklogReading:
    """How many batch items are past their window at ``when`` and still
    pending, and the oldest window end among them — what the expiry job
    leaves, and what the doctor reads."""
    left = _overdue(when, db)
    oldest = await left.order_by("due_by", "id").first()
    return BacklogReading(await left.count(), None if oldest is None else oldest.due_by)
