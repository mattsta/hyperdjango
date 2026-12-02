"""What this router advertises: export policies, signed ads, the feeds.

**Policies.** An :class:`~services.marketplace.models.ExportPolicy` says what
one feed carries — a peer's (``peer:<id>``, while the peer is active) or the
public one (:data:`~services.marketplace.models.PUBLIC_FEED`) — for a span
(:func:`set_export_policy`, :func:`end_export_policy`; an interval ledger,
every change audited).

**Ads.** One per offer lineage and currency (the offer's ledger key — its
listing, mode, tier and predicate — and the card's currency, hashed into the
``ad_id``) and feed: the model,
mode and tier, the currency, every customer price of the card in force and
the spot ask laid over it (the quote rule: :func:`~services.marketplace.
market.offer_price_in_view`) — exactly what this router bills the peer's
organization for a request forwarded to that offer (so a peer's payable
for it equals our receivable from it, request by request) — the
deployment's promises (training use, retention, jurisdiction, regions,
certifications, parameters, context and output limits, each with its
attestation), the hops granted and the scope mark — ``peer_only`` for a
private offer whatever the policy says, so a re-export of it is refused as a
route leak by every router downstream. An ad states exactly what this
router bills for a request forwarded to that offer, conditions included:

* the card's customer override rows under PLATFORM predicates (no owner,
  listing, model, mode, tier, window, customer list or offer attribute
  condition) travel in ``overrides`` with the predicate's definition — code,
  phase, attributes, input-token bounds, priority — which the importer maps
  onto its own predicate of that code only when the definition is the same;
* an offer priced by time-of-week cards states the card in force now and
  expires no later than the card's next change (the next window flip or
  local midnight): the next ad states the next card.

An offer sold under a predicate other than ``any``, or whose card overrides
a price under a provider's own predicate, is left out ``conditional`` (its
price depends on what no ad can state). Signed by this router's
current key (:mod:`hyperdjango.jws`, compact, ``typ: irx-ad+jws``) over its
RFC 8785 form, numbered by one origin-wide sequence and expiring after the
policy's ``ad_ttl_hours``.

**The run.** :func:`run_exports` builds, for every feed in force, the ads
its policy selects — the policy's ``offer_filter`` compiled as the feed's
organization's request would be (:func:`~services.marketplace.routing.
routing_policy_for`) and screened over each view's rows, private offers
only on a bilateral feed that asks for them, imported offers only when the
policy re-exports. An offer in a mode that sells reserved capacity is never
advertised (a reservation is held at the origin; an ad carries usage
prices), nor one whose deployment has declared no promises (an ad states
where prompts are processed — the region a peer places its deployment in);
each is counted as left out by its reason — and, under the feed's lock, appends to the feed's
gapless ledger (:class:`~services.marketplace.models.IrxFeedEntry`) an
``upsert`` for each ad new, changed (its digest) or within
a quarter of its TTL of expiring, and a signed ``withdraw`` for each ad
the feed no longer carries. A run that finds nothing to say writes
nothing. No host or no valid key: nothing is exported (counted).

**Two clocks**, as the order book has. What an ad STATES is the market's,
on the platform's clock: the offers, cards, spot and promises are written on
``utc_now()`` and judged there (as a quote judges them), and the ad's
``issued_at`` and ``expires_at`` — and the refresh judged on them — are
platform instants too, so an ad ends exactly at its card's next change, an
instant of the same clock. The signing keys are the database's
(:mod:`hyperdjango.jws` judges a key's window at ``clock_timestamp()``): the
keyring is loaded, and each ad signed, at the database's clock.
"""

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from hyperdjango.audit import Actor, ActorVia, EntityRef, record_activity
from hyperdjango.canonical import content_digest, jcs
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.jws import SigningKeyring, load_keyring
from hyperdjango.locks import locked_key
from hyperdjango.native import sha256_hex, sha256_hex_truncated
from hyperdjango.pricing import quantize_for_ledger
from hyperdjango.sequences import next_value
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.attribute_bits import (
    RETENTION_ORDER,
    TRAINING_ORDER,
    union_mask,
)
from services.marketplace.book_inputs import BOOK_INPUTS, EVERY_MODEL
from services.marketplace.book_read import BOOK_WATCH
from services.marketplace.candidates import screen
from services.marketplace.federation.identity import HOST, PURPOSE, router_id_of
from services.marketplace.market import (
    USAGE_METER,
    MarketView,
    QuoteDrop,
    market_view,
    offer_price_in_view,
)
from services.marketplace.models import (
    IRX_MAX_HOPS,
    PUBLIC_FEED,
    CatalogModel,
    DeploymentPolicy,
    ExportPolicy,
    ExportScope,
    FeedEventKind,
    FulfillmentMode,
    ImportedAd,
    ImportState,
    Instrument,
    IrxAd,
    IrxExportPosition,
    IrxFeedEntry,
    OfferIndex,
    PeerRouter,
    PeerState,
    PeerTier,
    Predicate,
    PriceParty,
    PromptRetention,
    Provider,
    ProviderKind,
    RateCard,
    Region,
    ServiceTier,
    TrainingUse,
)
from services.marketplace.policy import ANY, CompiledPredicate
from services.marketplace.routing import (
    RoutingPolicyRefused,
    parse_policy,
    routing_policy_for,
)

_THIS = sys.modules[__name__]

AD_TYPE = "irx-ad+jws"
WITHDRAW_TYPE = "irx-withdraw+jws"
HOP_TYPE = "irx-hop+jws"
"""The ``typ`` of a transit's hop around the token it received
(:mod:`.chain`)."""
REFRESH_FRACTION = 4
"""An ad with less than 1/4 of its TTL left is issued again (a new seq, the
same ad_id) — at least 15 minutes ahead for the shortest TTL."""
REASON_MAX = 200

IRX_EXPORT_ENTRIES = CounterVec(
    "hyperdjango_marketplace_irx_export_entries_total",
    "Feed entries the export wrote, by kind (upsert, withdraw)",
    ["kind"],
)
IRX_EXPORT_LEFT_OUT = CounterVec(
    "hyperdjango_marketplace_irx_export_left_out_total",
    "Live offers an export run left out of a feed, by why (filtered: the "
    "policy's filter or the feed organization's own policy; private; transit; "
    "unpriced: the quote rule prices it at nothing now)",
    ["reason"],
)
IRX_EXPORT_SKIPPED = CounterVec(
    "hyperdjango_marketplace_irx_export_skipped_total",
    "Export runs that wrote nothing because this router cannot sign, by reason "
    "(no_host, no_key)",
    ["reason"],
)


class ExportRefused(ValueError):
    """An export policy that cannot be set as stated (400)."""


register_exception_status(ExportRefused, 400, safe_detail=True)


def peer_feed(peer_id: int) -> str:
    return f"peer:{peer_id}"


# ── Policies ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ExportSpec:
    """An export policy as the operator states it."""

    offer_filter: dict[str, JSONValue]
    max_hops: int = 2
    spot: bool = True
    export_scope: ExportScope = ExportScope.PEER_ONLY
    include_transit: bool = False
    include_private: bool = False
    ad_ttl_hours: int = 6
    transit_downgrade: dict[str, JSONValue] = field(default_factory=dict)
    """What this router does with a request it proxies (a transit): its
    training use, prompt retention (``kind`` or ``bounded:<days>``) and
    processing regions — stated on each hop where it weakens the ad."""


async def set_export_policy(
    peer_id: int | None,
    spec: ExportSpec,
    reason: str,
    *,
    by: int | None,
    db: Database,
) -> ExportPolicy:
    """What ``peer_id``'s feed (``None``: the public one) carries from now:
    the policy in force ends and this one begins, audited."""
    why = reason.strip()[:REASON_MAX]
    if not why:
        raise ExportRefused("an export policy states its reason")
    try:
        if spec.offer_filter:
            parse_policy(spec.offer_filter)
    except RoutingPolicyRefused as exc:
        raise ExportRefused(f"offer_filter: {exc}") from None
    if not 1 <= spec.max_hops <= IRX_MAX_HOPS:
        raise ExportRefused(f"max_hops is 1 to {IRX_MAX_HOPS}")
    if not 1 <= spec.ad_ttl_hours <= 24:
        raise ExportRefused("ad_ttl_hours is 1 to 24")
    _check_downgrade(spec.transit_downgrade)
    feed = PUBLIC_FEED if peer_id is None else peer_feed(peer_id)
    if peer_id is not None:
        peer = await PeerRouter.objects.using(db).filter(id=peer_id).first()
        if peer is None:
            raise ExportRefused(f"peer {peer_id} does not exist")
        if spec.include_private and peer.tier is not PeerTier.BILATERAL:
            raise ExportRefused("private offers go only to a bilateral peer")
    elif spec.include_private:
        raise ExportRefused("the public feed never carries private offers")
    async with db.transaction():
        # The hand-off at the ledger's held_now -- the platform's clock every
        # reader (feeds_in_force) judges the feeds by, never before the
        # feed's latest recorded write.
        policy = await ExportPolicy.replace(
            {"feed": feed},
            valid_until=None,
            by=by,
            reason=why,
            db=db,
            peer_id=peer_id,
            offer_filter=dict(spec.offer_filter),
            include_transit=spec.include_transit,
            include_private=spec.include_private,
            max_hops=spec.max_hops,
            spot=spec.spot,
            export_scope=spec.export_scope,
            ad_ttl_hours=spec.ad_ttl_hours,
            transit_downgrade=dict(spec.transit_downgrade),
            set_by=by,
            set_reason=why,
        )
        await record_activity(
            "irx.export_policy",
            EntityRef("irx_feed", policy.id),
            actor=None if by is None else Actor(id=by, via=ActorVia.SESSION),
            detail={"feed": feed, "reason": why},
        )
    return policy


async def end_export_policy(
    peer_id: int | None, reason: str, *, by: int | None, db: Database
) -> ExportPolicy | None:
    """End the feed's policy now (its ads are withdrawn at the next run)."""
    feed = PUBLIC_FEED if peer_id is None else peer_feed(peer_id)
    why = reason.strip()[:REASON_MAX] or "ended"
    async with db.transaction():
        ended = await ExportPolicy.close({"feed": feed}, by=by, reason=why, db=db)
        if ended is not None:
            await record_activity(
                "irx.export_end",
                EntityRef("irx_feed", ended.id),
                actor=None if by is None else Actor(id=by, via=ActorVia.SESSION),
                detail={"feed": feed, "reason": why},
            )
    return ended


@dataclass(frozen=True, slots=True)
class Feed:
    """One feed in force: its name, its policy, and whose view it sells from
    (the peer's organization; the public feed: no organization's)."""

    name: str
    policy: ExportPolicy
    peer: PeerRouter | None

    @property
    def org_id(self) -> int:
        return 0 if self.peer is None else self.peer.org_id


async def feeds_in_force(at: datetime, db: Database) -> list[Feed]:
    """Every feed with a policy in force at ``at`` whose peer is active --
    a platform instant: the policies are an interval ledger written at its
    ``held_now()``."""
    policies = await ExportPolicy.objects.using(db).current(at).order_by("feed").all()
    peers = {
        p.id: p
        for p in await PeerRouter.objects.using(db)
        .filter(id__in=sorted({p.peer_id for p in policies if p.peer_id is not None}))
        .all()
    }
    found: list[Feed] = []
    for policy in policies:
        if policy.peer_id is None:
            found.append(Feed(policy.feed, policy, None))
            continue
        peer = peers.get(policy.peer_id)
        if peer is not None and peer.state is PeerState.ACTIVE:
            found.append(Feed(policy.feed, policy, peer))
    return found


# ── Ads ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AdBody:
    """What one ad says, before it is numbered, dated and signed."""

    ad_id: str
    offer_id: int
    body: dict[str, JSONValue]
    model_id: int = 0
    inner: str = ""
    """A transit's ad: the token received, which the hop wraps."""
    ends_by: datetime | None = None
    """The latest the ad may live: a transit's inner ad's end, or the next
    change of a windowed offer's card in force — on the platform's clock,
    the one an ad's ``issued_at``/``expires_at`` are stamped on."""

    @property
    def digest(self) -> str:
        return content_digest(self.body)


def _stated(amount: Decimal) -> str:
    """``amount`` as an ad states it: the card's price, exact (a card holds
    it at the ledger's scale)."""
    return str(quantize_for_ledger(amount))


def lineage_id(
    router_id: str, row: OfferIndex, offer_listing: int, currency: str
) -> str:
    key = f"{offer_listing}:{row.mode_id}:{row.tier_id}:{row.predicate_id}:{currency}"
    return f"{router_id}/ad/{sha256_hex_truncated(key.encode(), 24)}"


def transportable(predicate: CompiledPredicate) -> bool:
    """Whether an override under ``predicate`` can travel in an ad: a
    platform predicate that names nothing of this router's own — no owner,
    listing, model, mode, tier, window, customer list or offer attribute —
    so another router can hold the same one."""
    return (
        predicate.owner_provider_id is None
        and predicate.listing_id is None
        and predicate.model_id is None
        and predicate.mode_id is None
        and predicate.tier_id is None
        and predicate.window_id is None
        and not predicate.customer_allow
        and not predicate.customer_deny
        and predicate.offer_require == 0
        and predicate.offer_forbid == 0
    )


def predicate_doc(predicate: CompiledPredicate) -> dict[str, JSONValue]:
    """A transportable predicate's definition as an ad states it."""
    return {
        "code": predicate.code,
        "phase": predicate.phase.value,
        "attributes": {code: sorted(values) for code, values in predicate.attributes},
        "tokens_in_from": predicate.tokens_in_from,
        "tokens_in_until": predicate.tokens_in_until,
        "priority": predicate.priority,
    }


def _certifications(policy: DeploymentPolicy) -> dict[str, JSONValue]:
    certs = sorted(policy.certifications)
    found: dict[str, JSONValue] = {
        "v": certs,
        "att": {c: policy.attestation.get(f"cert:{c}", "self") for c in certs},
    }
    evidence = {
        c: policy.evidence[f"cert:{c}"]
        for c in certs
        if policy.attestation.get(f"cert:{c}", "self") != "self"
        and f"cert:{c}" in policy.evidence
    }
    if evidence and policy.attested_until is not None:
        found["evidence"] = evidence
        found["until"] = policy.attested_until.isoformat()
    return found


def _check_downgrade(downgrade: dict[str, JSONValue]) -> None:
    """A transit downgrade as the operator states it, or ExportRefused."""
    for name, value in downgrade.items():
        if name == "training_use":
            try:
                TrainingUse(value if isinstance(value, str) else "")
            except ValueError:
                raise ExportRefused(
                    "transit_downgrade.training_use: a training use"
                ) from None
        elif name == "prompt_retention":
            text = value if isinstance(value, str) else ""
            kind, _, days = text.partition(":")
            try:
                PromptRetention(kind)
            except ValueError:
                raise ExportRefused("transit_downgrade.prompt_retention") from None
            if days and not (
                days.isascii() and days.isdigit() and 0 < int(days) <= 3650
            ):
                raise ExportRefused(
                    "transit_downgrade.prompt_retention days: 1 to 3650"
                )
        elif name == "processing_regions":
            if not isinstance(value, list) or not all(
                isinstance(r, str) and 0 < len(r) <= 64 for r in value
            ):
                raise ExportRefused(
                    "transit_downgrade.processing_regions: region codes"
                )
        else:
            raise ExportRefused(
                f"transit_downgrade: {name[:40]!r} is not a claim a hop states"
            )


def _weakening(
    downgrade: dict[str, JSONValue],
    promise: DeploymentPolicy | None,
    regions: dict[int, str],
) -> dict[str, JSONValue]:
    """Of this router's transit ``downgrade``, what weakens ``promise`` (the
    imported deployment's) — a hop never states what would be an upgrade."""
    if promise is None or not downgrade:
        return {}
    found: dict[str, JSONValue] = {}
    use = downgrade.get("training_use")
    if isinstance(use, str) and TRAINING_ORDER.index(
        TrainingUse(use)
    ) > TRAINING_ORDER.index(promise.training_use):
        found["training_use"] = use
    retention = downgrade.get("prompt_retention")
    if isinstance(retention, str):
        kind, _, days = retention.partition(":")
        ours = (RETENTION_ORDER.index(PromptRetention(kind)), int(days) if days else 0)
        theirs = (
            RETENTION_ORDER.index(promise.prompt_retention),
            promise.retention_days or 0,
        )
        if ours > theirs:
            found["prompt_retention"] = retention
    added = downgrade.get("processing_regions")
    if isinstance(added, list):
        held = {regions.get(r) for r in promise.processing_region_ids}
        extra = [r for r in added if isinstance(r, str) and r not in held]
        if extra:
            found["processing_regions"] = extra
    return found


def transit_body(
    held: ImportedAd,
    router_id: str,
    policy: ExportPolicy,
    feed: Feed,
    promise: DeploymentPolicy | None = None,
    regions: dict[int, str] | None = None,
) -> AdBody | str:
    """The hop this router adds to an ad it imported, for ``feed`` — or why
    it may not re-export it (``scope``, ``hop_limit``, ``loop``). The hop
    leaves one edge fewer than the one it received, never more than the
    policy's ``max_hops``, states the policy's ``transit_downgrade`` where
    it weakens the imported deployment's ``promise``, and states as its
    markup the one the import's card was built with (``held.markup_bps``) —
    the card charges the peer's price times it, which is what it bills the
    next router, so hop and bill never disagree."""
    scope = held.export_scope
    if scope is ExportScope.PEER_ONLY or (
        scope is ExportScope.PEER_AND_CUSTOMERS and feed.peer is None
    ):
        return "scope"
    remaining = min(policy.max_hops, held.edges_left - 1)
    if remaining < 1:
        return "hop_limit"
    if feed.peer is not None and feed.peer.router_id in held.path:
        return "loop"
    return AdBody(
        held.ad_id,
        held.offer_id or 0,
        {
            "router": router_id,
            "received_from": held.path[-1],
            "markup_bps": held.markup_bps,
            "attributes_downgrade": _weakening(
                policy.transit_downgrade, promise, regions or {}
            ),
            "max_hops_remaining": remaining,
            "offer_ref": f"o_{held.offer_id}",
            "inner_digest": sha256_hex(held.jws.encode()),
        },
        model_id=held.model_id or 0,
        inner=held.jws,
        ends_by=held.expires_at,
    )


def _attributes(
    policy: DeploymentPolicy, regions: dict[int, str]
) -> dict[str, JSONValue]:
    lapse = None if policy.attested_until is None else policy.attested_until
    attested = lapse is not None

    def claim(name: str, value: JSONValue) -> dict[str, JSONValue]:
        level = policy.attestation.get(name, "self")
        found: dict[str, JSONValue] = {"v": value, "att": level}
        if attested and level != "self" and name in policy.evidence:
            found["evidence"] = policy.evidence[name]
            found["until"] = lapse.isoformat()
        return found

    retention: JSONValue = policy.prompt_retention.value
    if policy.retention_days is not None:
        retention = f"{policy.prompt_retention.value}:{policy.retention_days}"
    found: dict[str, JSONValue] = {
        "training_use": claim("training_use", policy.training_use.value),
        "prompt_retention": claim("prompt_retention", retention),
        "operator_jurisdiction": claim(
            "operator_jurisdiction", policy.operator_jurisdiction
        ),
        "moderation": claim("moderation", policy.moderation.value),
        "processing_regions": claim(
            "processing_regions",
            sorted(regions[r] for r in policy.processing_region_ids if r in regions),
        ),
        "certifications": _certifications(policy),
        "supported_parameters": {"v": sorted(policy.supported_parameters)},
    }
    if policy.context_limit is not None:
        found["context_limit"] = {"v": policy.context_limit}
    if policy.max_output is not None:
        found["max_output"] = {"v": policy.max_output}
    return found


def ad_body(
    *,
    router_id: str,
    row: OfferIndex,
    view: MarketView,
    policy: ExportPolicy,
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
    attributes: dict[str, JSONValue],
    any_predicate_id: int,
) -> AdBody | str:
    """The ad ``policy`` makes of ``row`` (module docstring), or why it makes
    none: ``unpriced`` (the quote rule prices it at nothing now) or
    ``conditional`` (its price depends on the request or the hour)."""
    priced = offer_price_in_view(view, row.offer_id)
    if isinstance(priced, QuoteDrop):
        return "unpriced"
    if row.predicate_id != any_predicate_id:
        return "conditional"
    overrides: list[tuple[str, str, dict[str, JSONValue]]] = []
    for override in priced.card.overrides:
        stated = override.row
        if stated.party is not PriceParty.CUSTOMER or stated.meter != USAGE_METER:
            continue
        if not transportable(override.predicate):
            return "conditional"
        overrides.append(
            (
                override.predicate.code,
                stated.dimension,
                {
                    "metric": stated.dimension,
                    "amount": _stated(stated.amount),
                    "per": str(stated.per),
                    "predicate": predicate_doc(override.predicate),
                },
            )
        )
    prices: list[JSONValue] = []
    for price in priced.card.list_selection(None).rows:
        if price.party is not PriceParty.CUSTOMER or price.meter != USAGE_METER:
            continue
        prices.append(
            {
                "metric": price.dimension,
                "amount": _stated(price.amount),
                "per": str(price.per),
                "unit": price.unit,
            }
        )
    if not prices:
        return "unpriced"
    private = bool(view.rules.get(row.offer_id))
    body: dict[str, JSONValue] = {
        "irx": "1.0",
        "ad_id": lineage_id(router_id, row, row.listing_id, view.currency),
        "origin": router_id,
        "offer_ref": f"o_{row.offer_id}",
        "model": {"canonical": model.slug},
        "mode": mode.code,
        "tier": tier.code,
        "currency": view.currency,
        "prices": prices,
        "attributes": attributes,
        "max_hops": policy.max_hops,
        "export_scope": ExportScope.PEER_ONLY.value
        if private
        else policy.export_scope.value,
    }
    if overrides:
        body["overrides"] = [doc for _code, _metric, doc in sorted(overrides)]
    if policy.spot and priced.ask is not None:
        ask = priced.ask
        body["spot"] = {
            "tick_seq": ask.prices.seq,
            "effective_at": ask.prices.effective_at.isoformat(),
            "expires_at": ask.expires_at.isoformat(),
            "prices": {metric: _stated(amount) for metric, amount in ask.prices.prices},
        }
    cards = view.cards.get(row.offer_id)
    return AdBody(
        str(body["ad_id"]),
        row.offer_id,
        body,
        ends_by=None if cards is None else cards.next_change(view.at, view.dated),
    )


async def _selected(
    feed: Feed,
    router_id: str,
    at: datetime,
    db: Database,
    left_out: dict[str, int],
    models: frozenset[int] | None,
) -> dict[str, AdBody]:
    """Every ad ``feed``'s policy selects at ``at`` among ``models``
    (``None``: every model), by ad id; each live offer left out counted in
    ``left_out`` by why. ``at`` is a platform instant: the market (offers,
    cards, spot, the deployments' promises) is written on the platform's
    clock and judged there, as a quote judges it."""
    live_rows = (
        OfferIndex.objects.using(db)
        .filter(valid_from__lte=at)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
    )
    if models is not None:
        live_rows = live_rows.filter(model_id__in=sorted(models))
    live = await live_rows.values("model_id", "mode_id", "tier_id").distinct().all()
    combos = sorted({(r["model_id"], r["mode_id"], r["tier_id"]) for r in live})
    if not combos:
        return {}
    models = {
        m.id: m
        for m in await CatalogModel.objects.using(db)
        .filter(id__in=sorted({c[0] for c in combos}))
        .all()
    }
    modes = {m.id: m for m in await FulfillmentMode.objects.using(db).all()}
    tiers = {t.id: t for t in await ServiceTier.objects.using(db).all()}
    currencies = sorted(
        set(
            await RateCard.objects.using(db)
            .values_list("currency", flat=True)
            .distinct()
            .all()
        )
    )
    regions = {r.id: r.code for r in await Region.objects.using(db).all()}
    policy = feed.policy
    request = parse_policy(policy.offer_filter) if policy.offer_filter else None
    any_predicate = await (
        Predicate.objects.using(db)
        .filter(owner_provider_id__isnull=True, code=ANY)
        .first()
    )
    any_predicate_id = 0 if any_predicate is None else any_predicate.id
    found: dict[str, AdBody] = {}
    for model_id, mode_id, tier_id in combos:
        if modes[mode_id].requires_reservation:
            left_out["reserved"] = left_out.get("reserved", 0) + 1
            continue
        for currency in currencies:
            view = await market_view(
                models[model_id],
                modes[mode_id],
                tiers[tier_id],
                at,
                customer_org_id=feed.org_id,
                currency=currency,
                db=db,
                fresh_spot=True,
            )
            if not view.rows:
                continue
            resolved = await routing_policy_for(
                feed.org_id,
                None,
                None,
                request,
                (),
                db,
                currency=currency,
                covering=union_mask(view.masks.values()),
            )
            kept, excluded = screen(view.rows, view.masks, resolved.compiled, 0)
            if excluded:
                left_out["filtered"] = left_out.get("filtered", 0) + len(excluded)
            providers = {
                p.id: p
                for p in await Provider.objects.using(db)
                .filter(id__in=sorted({r.provider_id for r in kept}))
                .all()
            }
            deployment_ids = sorted(
                {r.deployment_id for r in kept if r.deployment_id is not None}
            )
            promises = {
                d.deployment_id: d
                for d in await DeploymentPolicy.objects.using(db)
                .filter(deployment_id__in=deployment_ids)
                .current(at)
                .all()
            }
            for row in kept:
                provider = providers.get(row.provider_id)
                if provider is None:
                    continue
                if provider.kind is ProviderKind.PEER:
                    if not policy.include_transit:
                        left_out["transit"] = left_out.get("transit", 0) + 1
                        continue
                    imported = (
                        await ImportedAd.objects.using(db)
                        .filter(offer_id=row.offer_id, state=ImportState.ACTIVE)
                        .first()
                    )
                    if imported is None:
                        continue
                    hop = transit_body(
                        imported,
                        router_id,
                        policy,
                        feed,
                        None
                        if imported.deployment_id is None
                        else promises.get(imported.deployment_id),
                        regions,
                    )
                    if isinstance(hop, str):
                        left_out[hop] = left_out.get(hop, 0) + 1
                    else:
                        found[hop.ad_id] = hop
                    continue
                if view.rules.get(row.offer_id) and not policy.include_private:
                    left_out["private"] = left_out.get("private", 0) + 1
                    continue
                promise = (
                    None
                    if row.deployment_id is None
                    else promises.get(row.deployment_id)
                )
                if promise is None:
                    left_out["undeclared"] = left_out.get("undeclared", 0) + 1
                    continue
                ad = ad_body(
                    router_id=router_id,
                    row=row,
                    view=view,
                    policy=policy,
                    model=models[model_id],
                    mode=modes[mode_id],
                    tier=tiers[tier_id],
                    attributes=_attributes(promise, regions),
                    any_predicate_id=any_predicate_id,
                )
                if isinstance(ad, str):
                    left_out[ad] = left_out.get(ad, 0) + 1
                else:
                    found[ad.ad_id] = replace(ad, model_id=model_id)
    return found


# ── The run ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ExportRun:
    """What one run wrote: feeds read, upserts and withdrawals, the live
    offers it left out (by why) and the feeds it appended to (whose readers
    a wake may tell, :mod:`.wake`)."""

    feeds: int
    upserts: int
    withdrawals: int
    left_out: dict[str, int] = field(default_factory=dict)
    moved: tuple[str, ...] = ()


async def _write_feed(
    feed: Feed,
    wanted: dict[str, AdBody],
    ring: SigningKeyring,
    router_id: str,
    db: Database,
    models: frozenset[int] | None,
) -> tuple[int, int]:
    """``wanted`` written to ``feed``'s ledger (module docstring); only ads
    of ``models`` (``None``: every model) that ``wanted`` lacks are
    withdrawn — a run that recomputed some models leaves the rest alone."""
    upserts = withdrawals = 0
    async with db.transaction():
        await locked_key(db, "irx_feed", feed.name)
        # The ad states the market's instants (the platform's clock, the one
        # its card's next change is on); the key signs at the database's, the
        # clock a signing key's window is judged on (module docstring).
        signed_at = await db.query_val("SELECT clock_timestamp()")
        now = utc_now()
        held = {
            ad.ad_id: ad
            for ad in await IrxAd.objects.using(db).filter(feed=feed.name).all()
        }
        ads = authority_objects(IrxAd, _THIS).using(db)
        entries: list[IrxFeedEntry] = []
        ttl = timedelta(hours=feed.policy.ad_ttl_hours)
        for ad_id in sorted(wanted):
            ad = wanted[ad_id]
            known = held.get(ad_id)
            expires = now + ttl
            if ad.ends_by is not None:
                expires = min(expires, ad.ends_by)
            if (
                known is not None
                and not known.withdrawn
                and known.digest == ad.digest
                and (
                    known.expires_at - now > ttl / REFRESH_FRACTION
                    or known.expires_at >= expires
                )
            ):
                continue
            if expires <= now:
                continue
            seq = await next_value("irx_feed", feed.name, db=db)
            stamp = {
                "seq": await next_value("irx_origin", router_id, db=db),
                "issued_at": now.isoformat(),
                "expires_at": expires.isoformat(),
            }
            if ad.inner:
                hop = {k: v for k, v in ad.body.items() if k != "inner_digest"}
                envelope = {"irx": "1.0", "hop": {**hop, **stamp}, "inner": ad.inner}
                token = ring.sign(
                    jcs(envelope), at=signed_at, headers={"typ": HOP_TYPE}
                )
            else:
                payload = {**ad.body, **stamp}
                token = ring.sign(jcs(payload), at=signed_at, headers={"typ": AD_TYPE})
            entries.append(
                IrxFeedEntry(
                    feed=feed.name,
                    seq=seq,
                    kind=FeedEventKind.UPSERT,
                    ad_id=ad_id,
                    jws=token,
                )
            )
            values = {
                "offer_id": ad.offer_id,
                "model_id": ad.model_id,
                "digest": ad.digest,
                "seq": seq,
                "jws": token,
                "expires_at": expires,
                "withdrawn": False,
            }
            if known is None:
                await ads.bulk_create([IrxAd(feed=feed.name, ad_id=ad_id, **values)])
            else:
                await ads.filter(id=known.id).update(**values)
            upserts += 1
        for ad_id in sorted(held):
            known = held[ad_id]
            if ad_id in wanted or known.withdrawn:
                continue
            if models is not None and known.model_id not in models:
                continue
            seq = await next_value("irx_feed", feed.name, db=db)
            notice = {
                "irx": "1.0",
                "ad_id": ad_id,
                "origin": router_id,
                "withdrawn_at": now.isoformat(),
                "seq": await next_value("irx_origin", router_id, db=db),
            }
            token = ring.sign(jcs(notice), at=signed_at, headers={"typ": WITHDRAW_TYPE})
            entries.append(
                IrxFeedEntry(
                    feed=feed.name,
                    seq=seq,
                    kind=FeedEventKind.WITHDRAW,
                    ad_id=ad_id,
                    jws=token,
                )
            )
            await ads.filter(id=known.id).update(seq=seq, withdrawn=True, jws=token)
            withdrawals += 1
        if entries:
            await authority_objects(IrxFeedEntry, _THIS).using(db).bulk_create(entries)
    IRX_EXPORT_ENTRIES.inc_tuple(("upsert",), upserts)
    IRX_EXPORT_ENTRIES.inc_tuple(("withdraw",), withdrawals)
    return upserts, withdrawals


async def _position(name: str, db: Database) -> int | None:
    row = await IrxExportPosition.objects.using(db).filter(name=name).first()
    return None if row is None else row.seen


async def _advance(name: str, seen: int, db: Database) -> None:
    """Move position ``name`` to ``seen`` (a policy position may move to any id:
    a newer policy has a larger id)."""
    async with db.transaction():
        await locked_key(db, "irx_export_position", name)
        rows = authority_objects(IrxExportPosition, _THIS).using(db)
        held = await IrxExportPosition.objects.using(db).filter(name=name).first()
        if held is None:
            await rows.bulk_create([IrxExportPosition(name=name, seen=seen)])
        elif seen > held.seen:
            await rows.filter(name=name).update(seen=seen)


async def _moved_models(db: Database) -> tuple[frozenset[int] | None, int, int]:
    """The models whose ads may have changed since the last run — their book
    inputs raised by a writer, or their book re-rendered by the job (a card
    window, a tick's expiry: a change no writer made) — or ``None`` (every
    model: a first run, or a write reaching every model); and the two
    counters read."""
    inputs_seen = await _position("inputs", db)
    watch_seen = await _position("watch", db)
    inputs = await BOOK_INPUTS.changed_since(
        db, -1 if inputs_seen is None else inputs_seen
    )
    watch = await BOOK_WATCH.changed_since(db, -1 if watch_seen is None else watch_seen)
    if inputs_seen is None or watch_seen is None or EVERY_MODEL in inputs.values:
        return None, inputs.seen, watch.seen
    models = set(inputs.values)
    if watch.values:
        models |= set(
            await Instrument.objects.using(db)
            .filter(id__in=sorted(watch.values))
            .values_list("model_id", flat=True)
            .all()
        )
    return frozenset(models), inputs.seen, watch.seen


async def run_exports(db: Database, *, full: bool = False) -> ExportRun:
    """One export pass (module docstring): per feed in force, the models
    that moved since the last run and those of its ads nearing expiry — or
    every model when ``full``, on the feed's first run, or when its policy
    changed. Feeds no longer in force withdraw what they carry."""
    host = str(get_setting(HOST))
    if not host:
        IRX_EXPORT_SKIPPED.inc_tuple(("no_host",))
        return ExportRun(0, 0, 0)
    # Two clocks (module docstring): the signing keys' (the database's) and
    # the market's (the platform's — the offers, cards and promises an ad
    # states and the ads' own expiry, judged where a quote judges them).
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    market_at = utc_now()
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError:
        IRX_EXPORT_SKIPPED.inc_tuple(("no_key",))
        return ExportRun(0, 0, 0)
    router_id = router_id_of(host)
    moved, inputs_seen, watch_seen = await _moved_models(db)
    feeds = await feeds_in_force(market_at, db)
    live = {f.name for f in feeds}
    upserts = withdrawals = 0
    left_out: dict[str, int] = {}
    moved_feeds: list[str] = []
    for feed in feeds:
        policy_seen = await _position(f"policy:{feed.name}", db)
        models: frozenset[int] | None
        if full or moved is None or policy_seen != feed.policy.id:
            models = None
        else:
            ttl = timedelta(hours=feed.policy.ad_ttl_hours)
            expiring = set(
                await IrxAd.objects.using(db)
                .filter(
                    feed=feed.name,
                    withdrawn=False,
                    expires_at__lte=market_at + ttl / REFRESH_FRACTION,
                )
                .values_list("model_id", flat=True)
                .all()
            )
            models = moved | frozenset(expiring)
            if not models:
                continue
        wanted = await _selected(feed, router_id, market_at, db, left_out, models)
        made, gone = await _write_feed(feed, wanted, ring, router_id, db, models)
        upserts += made
        withdrawals += gone
        if made or gone:
            moved_feeds.append(feed.name)
        await _advance(f"policy:{feed.name}", feed.policy.id, db)
    # A feed no longer in force withdraws what it still carries.
    stale = sorted(
        set(
            await IrxAd.objects.using(db)
            .filter(withdrawn=False)
            .values_list("feed", flat=True)
            .distinct()
            .all()
        )
        - live
    )
    for name in stale:
        policy = (
            await ExportPolicy.objects.using(db)
            .filter(feed=name)
            .order_by("-id")
            .first()
        )
        if policy is None:
            continue
        _made, gone = await _write_feed(
            Feed(name, policy, None), {}, ring, router_id, db, None
        )
        withdrawals += gone
        if gone:
            moved_feeds.append(name)
    await _advance("inputs", inputs_seen, db)
    await _advance("watch", watch_seen, db)
    for reason, count in left_out.items():
        IRX_EXPORT_LEFT_OUT.inc_tuple((reason,), count)
    return ExportRun(len(feeds), upserts, withdrawals, left_out, tuple(moved_feeds))


# ── Reads ────────────────────────────────────────────────────────────────────


FEED_PAGE = 500
"""The most entries one feed read answers."""


async def feed_entries(
    feed: str, after: int, limit: int, db: Database
) -> list[IrxFeedEntry]:
    """``feed``'s entries past ``after``, in seq order, at most ``limit``."""
    return (
        await IrxFeedEntry.objects.using(db)
        .filter(feed=feed, seq__gt=after)
        .order_by("seq")
        .limit(min(max(limit, 1), FEED_PAGE))
        .all()
    )


async def feed_head(feed: str, db: Database) -> int:
    """``feed``'s last seq (0 when it has carried nothing)."""
    head = await (
        IrxFeedEntry.objects.using(db)
        .filter(feed=feed)
        .order_by("-seq")
        .values_list("seq", flat=True)
        .first()
    )
    return 0 if head is None else int(head)


async def feed_snapshot(
    feed: str, after: int, limit: int, db: Database
) -> Sequence[IrxAd]:
    """The ads ``feed`` carries now, keyset-paged by row id."""
    return (
        await IrxAd.objects.using(db)
        .filter(feed=feed, withdrawn=False, id__gt=after)
        .order_by("id")
        .limit(min(max(limit, 1), FEED_PAGE))
        .all()
    )
