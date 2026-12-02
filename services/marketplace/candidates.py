"""The candidate pipeline: which live offers a request may be routed to, in order.

Accept (:mod:`services.marketplace.accept`) and the quote read one
:class:`~services.marketplace.market.MarketView`, resolve the customer's
routing policy once (:func:`~services.marketplace.routing.routing_policy_for`)
and run it through these stages, each dropping an offer with ONE bounded
reason (:class:`~services.marketplace.routing.ExclusionReason`) or keeping it:

    stage 1  mask         the deployment's attribute mask against the policy
    stage 2  provider     only / ignore / pin, and order when fallbacks are off
    stage 3  context      the deployment's context limit against the request
    stage 4  offer rule   the provider's predicates (no_applicable_offer)
    stage 5  access       the provider's access rules (denied_by_rule, …)
    stage 6  currency     the card in force is in the buyer's currency
    stage 7  price        the bids: max_price per canonical unit and per
                          request (the worst case, or the output tokens it
                          pays for), and a capped bid's terms
    stage 8  reservation  a reserved mode keeps only held offers
    stage 9  performance  the preferred thresholds — DEMOTED, never dropped
    stage 10 health       the deployment's circuit — DEMOTED, never dropped
    stage 11 sort         :func:`rank`

Stages 1–3 (:func:`screen`) are integer operations on the index rows and run
first, so the predicates, access rules and cards of stages 4–6 are evaluated
only for the offers the policy leaves (the quote over the narrowed view,
:func:`~services.marketplace.market.quote_in_view`, whose ``dropped`` and
``refused`` are mapped here by :func:`quote_exclusions`). Stage 7 is
:func:`price_screen`; stage 8 is accept's (it reads the reservations).

**Sort** (:func:`rank`), over the survivors, from the perf board
(:mod:`services.marketplace.perf_board`) and the lines' prices — the net the
customer would pay (:mod:`services.marketplace.ranking`, the one price
ranking):

    level     0 healthy and meeting the thresholds, 1 below a preferred
              threshold (stage 9), 2 circuit open — or half-open and not this
              request's probe (stage 10)
    order     the providers the policy's ``order`` names, in that order, first
    default   (no ``sort``) weighted random without replacement, weight
              1 / price² (OpenRouter's inverse square), drawn from the
              request's seed (:func:`seed_of` — sha256 of its uid), so explain
              reproduces it; with no seed (a quote) the price order
    price     price, offer id
    latency   time to first token p50 (unknown last), price, offer id
    throughput
              throughput p50 (higher first, unknown last), price, offer id
    balanced  w_p · pct(price) + w_l · pct(ttft) + w_t · pct(1/tps), each the
              rank percentile among the candidates (unknown = worst), the
              policy's weights or 0.5 / 0.25 / 0.25; then price, offer id

A stale board makes every performance key unknown: latency and throughput
sort by price, nothing is demoted for performance and no circuit is open.

Usage:
    kept, excluded = screen(view.rows, view.masks, compiled, needed)
    quote = quote_in_view(replace(view, rows=tuple(kept)), ...)
    excluded += quote_exclusions(quote, rows_by_offer)
    lines, priced_out = price_screen(lines, compiled, bids)
    route = rank(lines, compiled, perf_front(), seed_of(uid), org_id)
"""

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from time import monotonic
from typing import Protocol

from hyperdjango.enums import Enum
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.native import sha256_bytes
from hyperdjango.units import unit_of
from services.marketplace.attribute_bits import (
    CERT_PREFIX,
    DECLARED,
    PARAM_PREFIX,
    AttributeRegistry,
)
from services.marketplace.market import Quote, QuoteDrop, QuoteLine, disclosed_to
from services.marketplace.models import ROUTE_EXCLUDED_KEEP, PriceParty
from services.marketplace.perf_board import (
    HALF_OPEN_ONE_IN,
    PERF_BOARD_STALE,
    Circuit,
    PerfFront,
    PerfSummary,
)
from services.marketplace.policy import AccessReason, CompiledRule
from services.marketplace.routing import (
    BalancedWeights,
    CompiledRoutingPolicy,
    EffectivePolicy,
    ExclusionReason,
    PercentileBound,
    SortBy,
)

DEFAULT_WEIGHTS = BalancedWeights(0.5, 0.25, 0.25)
"""The balanced sort's weights when the policy states none."""

ROUTE_TOP_K = 8
"""How many ranked offer ids a route decision keeps."""

MICROS = 1_000_000
MILLI = 1_000


class Stage(Enum):
    """Where in the pipeline an offer was dropped."""

    MASK = "mask"
    PROVIDER = "provider"
    CONTEXT = "context"
    OFFER_RULE = "offer_rule"
    ACCESS = "access"
    CURRENCY = "currency"
    PRICE = "price"
    RESERVATION = "reservation"


POLICY_STAGES: frozenset[Stage] = frozenset(
    {Stage.MASK, Stage.PROVIDER, Stage.CONTEXT, Stage.PRICE}
)
"""The stages the CUSTOMER's policy decides (the others are the provider's
rules, the market's state or the buyer's currency)."""


class IndexRow(Protocol):
    """What stages 1–3 read of an offer's index row."""

    @property
    def offer_id(self) -> int: ...
    @property
    def listing_id(self) -> int: ...
    @property
    def provider_id(self) -> int: ...
    @property
    def deployment_id(self) -> int | None: ...
    @property
    def context_limit(self) -> int | None: ...


@dataclass(slots=True, init=False, eq=False)
class Exclusion:
    """One live offer not routed to: which, at which stage, why — and, for a
    bid's exclusion (stage 7), which cap (``request`` or a metric code;
    empty otherwise) and what the request would have cost there (``worst``:
    the line's worst case — the net at the declared input and most output —
    what "unfilled demand" sums). Built per excluded offer of a request, so
    the constructor is written."""

    offer_id: int
    listing_id: int
    provider_id: int
    stage: Stage
    reason: ExclusionReason
    cap: str
    worst: Decimal | None

    def __init__(
        self,
        offer_id: int,
        listing_id: int,
        provider_id: int,
        stage: Stage,
        reason: ExclusionReason,
        cap: str = "",
        worst: Decimal | None = None,
    ) -> None:
        self.offer_id = offer_id
        self.listing_id = listing_id
        self.provider_id = provider_id
        self.stage = stage
        self.reason = reason
        self.cap = cap
        self.worst = worst


def screen[R: "IndexRow"](
    rows: Sequence[R],
    masks: Mapping[int, int],
    compiled: CompiledRoutingPolicy,
    needed: int,
) -> tuple[list[R], list[Exclusion]]:
    """Stages 1–3 over ``rows`` (each offer's deployment mask in ``masks``,
    by offer id; ``needed`` the declared input plus the most output): the rows
    kept, in order, and one exclusion per row dropped. Integer operations
    only."""
    kept: list[R] = []
    excluded: list[Exclusion] = []
    mask_exclusion = compiled.mask_exclusion
    provider_exclusion = compiled.provider_exclusion
    context_exclusion = compiled.context_exclusion
    for row in rows:
        offer_id = row.offer_id
        reason = mask_exclusion(masks[offer_id])
        stage = Stage.MASK
        if reason is None:
            reason = provider_exclusion(row.provider_id, offer_id, row.deployment_id)
            stage = Stage.PROVIDER
        if reason is None:
            reason = context_exclusion(row.context_limit, needed)
            stage = Stage.CONTEXT
        if reason is None:
            kept.append(row)
        else:
            excluded.append(
                Exclusion(offer_id, row.listing_id, row.provider_id, stage, reason)
            )
    return kept, excluded


_DROP_REASONS: Mapping[QuoteDrop, tuple[Stage, ExclusionReason]] = frozendict(
    immortal(
        {
            QuoteDrop.INAPPLICABLE: (
                Stage.OFFER_RULE,
                ExclusionReason.NO_APPLICABLE_OFFER,
            ),
            QuoteDrop.NO_CARD: (Stage.OFFER_RULE, ExclusionReason.NO_APPLICABLE_OFFER),
            QuoteDrop.CURRENCY: (Stage.CURRENCY, ExclusionReason.CURRENCY),
            QuoteDrop.SPOT_STALE: (Stage.OFFER_RULE, ExclusionReason.SPOT_STALE),
        }
    )
)

_ACCESS_REASONS: Mapping[AccessReason, ExclusionReason] = frozendict(
    immortal(
        {
            AccessReason.DENIED_BY_RULE: ExclusionReason.DENIED_BY_RULE,
            AccessReason.NOT_ALLOWLISTED: ExclusionReason.NOT_ALLOWLISTED,
        }
    )
)


def quote_exclusions(
    quote: Quote, rows_by_offer: Mapping[int, IndexRow]
) -> list[Exclusion]:
    """Stages 4–6: the offers a quote over the screened rows dropped
    (:class:`~services.marketplace.market.QuoteDrop`) and the ones access
    refused, each with its reason."""
    out: list[Exclusion] = []
    for offer_id, drop in quote.dropped:
        row = rows_by_offer[offer_id]
        stage, reason = _DROP_REASONS[drop]
        out.append(Exclusion(offer_id, row.listing_id, row.provider_id, stage, reason))
    for refusal in quote.refused:
        out.append(
            Exclusion(
                refusal.offer_id,
                refusal.listing_id,
                refusal.provider_id,
                Stage.ACCESS,
                _ACCESS_REASONS[refusal.verdict.reason],
            )
        )
    return out


SP_MIN_OUTPUT_TOKENS = 16
"""The fewest output tokens a budget-derived ``max_tokens`` may leave: a
per-request bid that pays for fewer on an offer does not buy a useful answer
there, and the offer is excluded (``above_max_price``)."""

REQUEST_CAP = "request"
"""The per-request cap's name, beside the metric codes of the per-unit ones
(what an exclusion and ``price_sources`` name)."""


class BidBook(Protocol):
    """What stage 7 needs of a request beyond the compiled caps: whether it
    stated its ``max_tokens_out`` (else the per-request bid derives one per
    line), a line's worst case at a number of output tokens (what the
    customer would pay — the declared input and that output, under the
    line's frozen selection and its discounts), the most output tokens a
    derived budget may reach on a line, and whether the terms a line would be
    sold under honour a capped bid."""

    @property
    def tokens_stated(self) -> bool: ...

    def worst_case(self, line: QuoteLine, tokens_out: int) -> Decimal: ...

    def most_tokens(self, line: QuoteLine) -> int: ...

    def honours_cap(self, line: QuoteLine) -> bool: ...


def above_unit_cap(line: QuoteLine, caps: Sequence[tuple[str, int, int]]) -> str | None:
    """Stage 7's per-unit bids for one line: the first metric whose
    customer price row (the frozen selection's — the spot ask where one is
    in force, or the locked one) is above its cap per canonical unit
    (``caps``: metric code and the cap as an integer ratio), or ``None``. A
    metric the line does not price constrains nothing. Exact, in integers:
    ``amount / (per × factor) > cap`` is compared cross-multiplied, so no
    rational is allocated per line."""
    for code, cap_n, cap_d in caps:
        row = line.selection.row(PriceParty.CUSTOMER, code)
        if row is None:
            continue
        amount_n, amount_d = row.amount.as_integer_ratio()
        per_n, per_d = row.per.as_integer_ratio()
        factor = unit_of(row.unit).factor
        if (
            amount_n * cap_d * per_d * factor.denominator
            > cap_n * per_n * factor.numerator * amount_d
        ):
            return code
    return None


def budget_tokens(line: QuoteLine, limit: Decimal, bids: BidBook) -> int | None:
    """The most output tokens per-request bid ``limit`` pays for on ``line``
    (§4.2): the largest ``t`` whose worst case is within the bid, up to
    :meth:`BidBook.most_tokens` — found by bisection, the worst case being
    non-decreasing in ``t`` (granularity rounds up, discounts never exceed
    the list). ``0``: the line prices no output (no bound to derive — its
    worst case is its input's, within the bid); ``None``: even
    :data:`SP_MIN_OUTPUT_TOKENS` (or the input alone) costs more than the
    bid — excluded."""
    floor = bids.worst_case(line, 0)
    if floor > limit:
        return None
    most = bids.most_tokens(line)
    top = bids.worst_case(line, most)
    if top == floor:
        return 0
    if top <= limit:
        return most
    low, high = 0, most  # worst_case(low) <= limit < worst_case(high)
    while high - low > 1:
        middle = (low + high) // 2
        if bids.worst_case(line, middle) <= limit:
            low = middle
        else:
            high = middle
    return low if low >= SP_MIN_OUTPUT_TOKENS else None


def price_screen(
    lines: Sequence[QuoteLine],
    compiled: CompiledRoutingPolicy,
    bids: BidBook | None = None,
) -> tuple[list[QuoteLine], list[Exclusion]]:
    """Stage 7 over ``lines`` — the customer's bids: those within them, in
    order, and an exclusion per line not (with the cap that excluded it).

    * a per-unit bid: the line's customer price for the metric above it →
      ``above_max_price``;
    * a capped per-request bid (``enforcement = cap``): a line whose terms do
      not honour one → ``cap_not_honoured``;
    * a per-request bid: the worst case — the net for the declared input
      and ``max_tokens_out`` — above it → ``above_max_price``; a request
      that stated no ``max_tokens_out`` instead keeps the line with the most
      output tokens the bid pays for there (:func:`budget_tokens`, the line's
      ``budget_tokens_out``), excluded only when that is under
      :data:`SP_MIN_OUTPUT_TOKENS`.

    ``bids`` is ``None`` only where no per-request budget or cap applies (a
    quote of stated tokens with no capped bid); a line is then judged on its
    declared price alone."""
    limit = compiled.max_request
    if not compiled.max_unit and limit is None:
        return list(lines), []
    caps = [(code, *cap.as_integer_ratio()) for code, cap in compiled.max_unit]
    kept: list[QuoteLine] = []
    excluded: list[Exclusion] = []
    for line in lines:
        reason = ExclusionReason.ABOVE_MAX_PRICE
        cap = above_unit_cap(line, caps)
        if cap is None and limit is not None:
            if compiled.bid_cap and (bids is None or not bids.honours_cap(line)):
                reason, cap = ExclusionReason.CAP_NOT_HONOURED, REQUEST_CAP
            elif bids is not None and not bids.tokens_stated:
                tokens = budget_tokens(line, limit, bids)
                if tokens is None:
                    cap = REQUEST_CAP
                elif tokens:
                    line = replace(line, budget_tokens_out=tokens)
            elif line.price > limit:
                cap = REQUEST_CAP
        if cap is None:
            kept.append(line)
        else:
            excluded.append(
                Exclusion(
                    line.offer_id,
                    line.listing_id,
                    line.provider_id,
                    Stage.PRICE,
                    reason,
                    cap,
                    line.price,
                )
            )
    return kept, excluded


def unfilled_worst(excluded: Sequence[Exclusion]) -> Decimal | None:
    """The least a request refused on price would have cost: the lowest
    worst case among the offers its bid excluded ``above_max_price`` —
    ``None`` when none was."""
    worst = [
        e.worst
        for e in excluded
        if e.reason is ExclusionReason.ABOVE_MAX_PRICE and e.worst is not None
    ]
    return min(worst) if worst else None


# ── Stages 9–11 ──────────────────────────────────────────────────────────────


_MASK64 = (1 << 64) - 1


def _mix(x: int) -> int:
    """splitmix64 — the draw of one candidate from the request's seed: pure
    integer arithmetic, reproducible anywhere from the seed alone."""
    x = (x + 0x9E3779B97F4A7C15) & _MASK64
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & _MASK64
    return x ^ (x >> 31)


_PROBE_SALT = 0x5EED0FAC12C
"""Separates a candidate's half-open probe draw from its sort draw."""


def seed_of(uid: str) -> int:
    """A request's sort seed: the first 8 bytes of sha256 of its uid."""
    return int.from_bytes(sha256_bytes(uid.encode())[:8], "big")


def _below_thresholds(
    summary: PerfSummary,
    min_tps: PercentileBound | None,
    max_ttft: PercentileBound | None,
) -> bool:
    """Stage 9: a measured percentile on the wrong side of a preferred
    threshold (throughput in tokens per second, latency in seconds); an
    unmeasured one never demotes."""
    if min_tps is not None:
        for index, value in enumerate(
            (min_tps.p50, min_tps.p75, min_tps.p90, min_tps.p99)
        ):
            measured = summary.tps_milli[index]
            if value is not None and measured is not None and measured < value * MILLI:
                return True
    if max_ttft is not None:
        for index, value in enumerate(
            (max_ttft.p50, max_ttft.p75, max_ttft.p90, max_ttft.p99)
        ):
            measured = summary.ttft_us[index]
            if value is not None and measured is not None and measured > value * MICROS:
                return True
    return False


@dataclass(slots=True, init=False, eq=False)
class Candidate:
    """A routable offer, ranked: its line, its demotion level (0 healthy
    and passing, 1 below a preferred threshold, 2 unhealthy), its circuit,
    the performance keys the sort read, and whether the deployment's
    percentiles are withheld from the requesting customer (then the keys
    are ``None`` and no threshold demoted it: it was ranked as unmeasured).
    Built per candidate of a request, so the constructor is written."""

    line: QuoteLine
    level: int
    health: Circuit
    ttft_p50_us: int | None
    tps_p50_milli: int | None
    withheld: bool

    def __init__(
        self,
        line: QuoteLine,
        level: int,
        health: Circuit,
        ttft_p50_us: int | None,
        tps_p50_milli: int | None,
        withheld: bool = False,
    ) -> None:
        self.line = line
        self.level = level
        self.health = health
        self.ttft_p50_us = ttft_p50_us
        self.tps_p50_milli = tps_p50_milli
        self.withheld = withheld

    @property
    def demoted(self) -> bool:
        return self.level > 0


@dataclass(slots=True, init=False, eq=False)
class Ranked:
    """The candidates in routing order, the sort that ordered them
    (``default`` when the policy states none), the seed it drew from
    (``None``: none — a quote) and whether the board was stale."""

    candidates: list[Candidate]
    sort: str
    seed: int | None
    stale: bool

    def __init__(
        self, candidates: list[Candidate], sort: str, seed: int | None, stale: bool
    ) -> None:
        self.candidates = candidates
        self.sort = sort
        self.seed = seed
        self.stale = stale

    @property
    def demoted(self) -> int:
        return sum(1 for c in self.candidates if c.level > 0)

    def top(self, k: int = ROUTE_TOP_K) -> list[int]:
        """The first ``k`` offer ids, in order."""
        return [c.line.offer_id for c in self.candidates[:k]]


def _percentile_ranks(values: Sequence[float | None]) -> list[float]:
    """Each value's rank percentile among the known values (ties share
    their mean rank; 0.0 best, 1.0 worst); an unknown value is 1.0."""
    known = sorted((v, i) for i, v in enumerate(values) if v is not None)
    out = [1.0] * len(values)
    n = len(known)
    if n <= 1:
        for _v, i in known:
            out[i] = 0.0
        return out
    start = 0
    while start < n:
        end = start
        while end + 1 < n and known[end + 1][0] == known[start][0]:
            end += 1
        pct = ((start + end) / 2) / (n - 1)
        for k in range(start, end + 1):
            out[known[k][1]] = pct
        start = end + 1
    return out


def rank(
    lines: Sequence[QuoteLine],
    compiled: CompiledRoutingPolicy,
    front: PerfFront,
    seed: int | None,
    org_id: int,
) -> Ranked:
    """Stages 9–11 over ``lines`` (every stage before has kept them), for
    customer ``org_id``: the candidates in routing order (module docstring).
    A deployment whose percentiles the disclosure authority withholds from
    ``org_id`` (:attr:`~services.marketplace.perf_board.PerfSummary.audience`)
    is ranked as unmeasured — no threshold demotes it, a latency or
    throughput sort reads it as unknown — so nothing the customer can vary
    (its thresholds, its sort) turns its route into a reading of them; its
    circuit still counts. Pure but for the perf board's staleness, read once
    on the monotonic clock."""
    stale = monotonic() >= front.stale_monotonic
    if stale:
        PERF_BOARD_STALE.inc()
    min_tps = compiled.demote_tps
    max_ttft = compiled.demote_ttft
    candidates: list[Candidate] = []
    for line in lines:
        summary = None if stale else front.summary(line.deployment_id)
        if summary is None:
            candidates.append(Candidate(line, 0, Circuit.CLOSED, None, None))
            continue
        circuit = summary.circuit
        level = 0
        if circuit is Circuit.OPEN:
            level = 2
        elif circuit is Circuit.HALF_OPEN:
            probe = seed is not None and (
                _mix(seed ^ line.offer_id ^ _PROBE_SALT) % HALF_OPEN_ONE_IN == 0
            )
            level = 0 if probe else 2
        if not summary.audience.to(org_id):
            candidates.append(Candidate(line, level, circuit, None, None, True))
            continue
        if level == 0 and _below_thresholds(summary, min_tps, max_ttft):
            level = 1
        candidates.append(
            Candidate(line, level, circuit, summary.ttft_p50_us, summary.tps_p50_milli)
        )
    order = {provider_id: i for i, provider_id in enumerate(compiled.order)}
    unordered = len(order)
    spec = compiled.sort
    by = None if spec is None else spec.by
    keyed: list[tuple[tuple[int, int, float, float, Decimal, int], Candidate]] = []
    if by is SortBy.BALANCED:
        weights = (
            spec.weights
            if spec is not None and spec.weights is not None
            else DEFAULT_WEIGHTS
        )
        p_price = _percentile_ranks([float(c.line.price) for c in candidates])
        p_ttft = _percentile_ranks(
            [
                None if c.ttft_p50_us is None else float(c.ttft_p50_us)
                for c in candidates
            ]
        )
        p_tps = _percentile_ranks(
            [None if not c.tps_p50_milli else 1.0 / c.tps_p50_milli for c in candidates]
        )
        for i, c in enumerate(candidates):
            score = (
                weights.price * p_price[i]
                + weights.latency * p_ttft[i]
                + weights.throughput * p_tps[i]
            )
            keyed.append(
                (
                    (
                        c.level,
                        order.get(c.line.provider_id, unordered),
                        score,
                        0.0,
                        c.line.price,
                        c.line.offer_id,
                    ),
                    c,
                )
            )
    else:
        for c in candidates:
            line = c.line
            if by is SortBy.LATENCY:
                first = 1.0 if c.ttft_p50_us is None else 0.0
                second = 0.0 if c.ttft_p50_us is None else float(c.ttft_p50_us)
            elif by is SortBy.THROUGHPUT:
                first = 1.0 if c.tps_p50_milli is None else 0.0
                second = 0.0 if c.tps_p50_milli is None else -float(c.tps_p50_milli)
            elif by is None and seed is not None:
                # Efraimidis–Spirakis: the smallest −ln(u) / w first, w = 1/price².
                u = (_mix(seed ^ line.offer_id) + 1) / 18446744073709551616.0
                price = float(line.price)
                first = 0.0
                second = -math.log(u) * price * price
            else:
                first = 0.0
                second = 0.0
            keyed.append(
                (
                    (
                        c.level,
                        order.get(line.provider_id, unordered),
                        first,
                        second,
                        line.price,
                        line.offer_id,
                    ),
                    c,
                )
            )
    keyed.sort(key=_first)
    label = "default" if by is None else by.value
    return Ranked([c for _key, c in keyed], label, seed, stale)


def _first(
    pair: tuple[tuple[int, int, float, float, Decimal, int], Candidate],
) -> tuple[int, int, float, float, Decimal, int]:
    return pair[0]


# ── Why: counts and the policy fields responsible ────────────────────────────


def excluded_counts(excluded: Sequence[Exclusion]) -> dict[str, int]:
    """Exclusions counted by reason code, sorted — what a route decision
    stores."""
    counts: dict[str, int] = {}
    for e in excluded:
        code = e.reason.value
        counts[code] = counts.get(code, 0) + 1
    return dict(sorted(counts.items()))


def excluded_by_stage(excluded: Sequence[Exclusion]) -> dict[tuple[str, str], int]:
    """Exclusions counted by ``(stage, reason code)`` — the labels of the
    route exclusion counter (both bounded enums)."""
    counts: dict[tuple[str, str], int] = {}
    for e in excluded:
        labels = (e.stage.value, e.reason.value)
        counts[labels] = counts.get(labels, 0) + 1
    return counts


# ── What a customer may learn of an exclusion ────────────────────────────────


def disclose(
    excluded: Sequence[Exclusion],
    rules: Mapping[int, Sequence[CompiledRule]],
    customer_org_id: int,
    viewer_provider_id: int | None,
) -> tuple[Exclusion, ...]:
    """``excluded`` filtered by the one disclosure rule
    (:func:`~services.marketplace.market.disclosed_to`, over each offer's
    access rules in ``rules``), in pipeline order: an offer the customer may
    not know of is, for it, not on sale — never named, and never counted
    either (a count of them would measure other customers' private deals and
    tell this one nothing it can act on: such an offer refuses every request
    of its)."""
    return tuple(
        e
        for e in excluded
        if disclosed_to(
            rules.get(e.offer_id, ()),
            customer_org_id,
            e.provider_id,
            viewer_provider_id,
        )
    )


def refusal_summary(listed: Sequence[Exclusion]) -> dict[str, list[str]]:
    """The exclusion summary a refused accept's ``errors`` map carries:
    ``excluded_offers`` — each disclosed exclusion (``listed``, what
    :func:`disclose` kept) as ``offer:stage:reason``, the first
    :data:`~services.marketplace.models.ROUTE_EXCLUDED_KEEP`."""
    return {
        "excluded_offers": [
            f"{e.offer_id}:{e.stage.value}:{e.reason.value}"
            for e in listed[:ROUTE_EXCLUDED_KEEP]
        ],
    }


def unmet_bits(mask: int, compiled: CompiledRoutingPolicy) -> int:
    """The attribute bits a deployment whose mask is ``mask`` fails the
    policy on: the required ones it lacks, the forbidden ones it has, and
    every bit of each one-of group it has none of."""
    bits = (compiled.require_all & ~mask) | (mask & compiled.forbid_any)
    for group in compiled.one_of:
        if not mask & group:
            bits |= group
    return bits


def exclusion_detail(
    e: Exclusion,
    masks: Mapping[int, int],
    compiled: CompiledRoutingPolicy,
    registry: AttributeRegistry,
) -> list[str]:
    """The attribute codes (the public registry's) an attribute-stage
    exclusion is about; for a bid's exclusion (stage 7) the cap and the
    source holding it — ``max_price.<cap>:<source>`` (``org``, ``app``,
    ``key``, ``request``, or a spend ceiling ``ceiling:role:<name>`` …);
    empty for every other stage."""
    if e.stage is Stage.PRICE:
        return [f"max_price.{e.cap}:{compiled.price_source(e.cap)}"]
    if e.stage is not Stage.MASK:
        return []
    return registry.codes_of(unmet_bits(masks.get(e.offer_id, 0), compiled))


ATTRIBUTE_FIELDS: frozenset[str] = frozenset(
    {
        "zdr",
        "data_collection",
        "quantizations",
        "min_quantization",
        "regions",
        "jurisdictions",
        "require_certifications",
        "min_attestation",
        "require_parameters",
    }
)
"""The policy fields that compile to attribute bits."""

_CODE_FIELDS: tuple[tuple[str, str], ...] = (
    ("training_use:", "data_collection"),
    ("retention<=", "zdr"),
    ("quant>=", "min_quantization"),
    ("quant:", "quantizations"),
    ("region:", "regions"),
    ("country:", "regions"),
    ("continent:", "regions"),
    ("group:", "regions"),
    ("jurisdiction:", "jurisdictions"),
    (CERT_PREFIX, "require_certifications"),
    ("attested>=", "min_attestation"),
    (PARAM_PREFIX, "require_parameters"),
)

_REASON_FIELDS: Mapping[ExclusionReason, str] = frozendict(
    immortal(
        {
            ExclusionReason.PROVIDER_NOT_ALLOWED: "only",
            ExclusionReason.PROVIDER_IGNORED: "ignore",
            ExclusionReason.PIN_MISMATCH: "pin",
            ExclusionReason.NOT_IN_ORDER: "order",
            ExclusionReason.CONTEXT_TOO_SMALL: "max_context_needed",
            ExclusionReason.ABOVE_MAX_PRICE: "max_price",
            ExclusionReason.CAP_NOT_HONOURED: "max_price",
        }
    )
)


def code_field(code: str) -> str | None:
    """The policy field an attribute code is required or forbidden by."""
    for prefix, name in _CODE_FIELDS:
        if code.startswith(prefix):
            return name
    return None


def responsible_fields(
    excluded: Collection[Exclusion],
    masks: Mapping[int, int],
    compiled: CompiledRoutingPolicy,
    effective: EffectivePolicy,
    registry: AttributeRegistry,
) -> list[str]:
    """The policy fields that excluded ``excluded`` (policy-stage exclusions
    only): an attribute exclusion names the fields its missing, forbidden or
    unmet one-of bits come from — a deployment that declared nothing names
    every attribute field the policy states — and every other reason its one
    field. Sorted."""
    stated = {name for name, _scope in effective.sources} & ATTRIBUTE_FIELDS
    fields: set[str] = set()
    for e in excluded:
        if e.stage not in POLICY_STAGES:
            continue
        named = _REASON_FIELDS.get(e.reason)
        if named is not None:
            fields.add(named)
            continue
        if e.reason is ExclusionReason.ATTRIBUTES_UNKNOWN:
            fields |= stated
            continue
        bits = unmet_bits(masks.get(e.offer_id, 0), compiled)
        for code in registry.codes_of(bits):
            if code == DECLARED:
                fields |= stated
                continue
            name = code_field(code)
            if name is not None:
                fields.add(name)
    return sorted(fields)


for _cls in (Exclusion, Candidate, Ranked):
    pin_class(_cls)
# Stage is a platform enum: its class and members are pinned as it is
# created (hyperdjango.enums).
