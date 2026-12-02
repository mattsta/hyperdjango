"""What of the market's traffic may be shown to someone it is not about.

The one authority for every number the analytics disclose to an audience
other than the traffic's owner: the anonymous viewer of the public
leaderboard (:mod:`services.marketplace.analytics_public`) and a customer
reading "the market" beside its own numbers
(:mod:`services.marketplace.analytics_customer`). The owner's own views —
an organization's own traffic, a provider's own listings, the operator —
print exact numbers and never come here.

**k-anonymity** (:class:`KAnonymity`). A cell's numbers are shown only
when its traffic comes from at least ``k`` distinct customer
organizations (:data:`PUBLIC_K`, default 5) and holds at least
``min_requests`` requests (:data:`PUBLIC_MIN_REQUESTS`, default 100) over
its window; otherwise the answer is ``{"published": false, "reason":
"insufficient traffic"}`` and nothing else. The distinct organizations
come from the cells' saturated organization sets
(:data:`~services.marketplace.models.ORGS_SATURATE`, which bounds the
setting). For a customer's market side the threshold is measured on the
OTHER customers (:meth:`KAnonymity.publishes_others`): the market less the
reader, so "market − yours" never describes fewer than ``k`` others.

A threshold on each cell alone is not enough: two answers that pass it can
be subtracted to describe what did not. Three rules close that:

1. **Complementary suppression** (:func:`disclose_family`). A parent row
   (a provider of a model) and its children (the provider's deployments)
   are published together. The parent is built from the children that are
   published, plus the suppressed ones only when the suppressed ones
   TOGETHER pass the threshold — so parent minus the published children is
   either nothing or a remainder of at least ``k`` organizations, never the
   one small deployment the threshold hid.
2. **No exact counts.** A disclosed count is a decade band
   (:func:`count_band`: ``{"at_least": 100, "below": 1000}``), a disclosed
   rate is rounded to :data:`DISCLOSED_RATE_PLACES` places, and a
   percentile's own count is a band. Bands, not exact counts, because
   complementary suppression covers only the parent/child pairs one surface
   prints; the customer's reads group the same cells many ways (by
   provider, by provider and deployment, by mode, by streamed), and any
   two of them could otherwise be subtracted. The difference of two bands
   is an interval a decade wide — never a number — and a rate at three
   places over a band of counts leaves hundreds of (errors, requests)
   pairs that fit it. Percentiles are sketch quantiles, which do not
   subtract at all. Chosen over suppressing every parent with a
   suppressed child, which hides a provider whenever one deployment is
   small — a leaderboard would lose most of its rows.
3. **Only completed time.** A disclosed window ends at the last completed
   hour (:func:`~services.marketplace.analytics_read.trailing_window`,
   ``complete=True``) or day (``complete_days``), so repeating a request
   within the hour gives the same answer — the minutes between two answers
   cannot be recovered by subtracting them.

A threshold change reaches every answer at once: the public cache is keyed
by the thresholds in force (:meth:`KAnonymity.cache_token`), so an answer
built under the old ``k`` is never served under the new one.
"""

from collections.abc import Collection, Hashable, Mapping
from dataclasses import dataclass
from fractions import Fraction

from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.pricing import round_for_display
from hyperdjango.sketch import ExpHistogram
from hyperdjango.types import JSONValue
from services.marketplace.analytics_read import latency_json, quantiles_json
from services.marketplace.models import ORGS_SATURATE
from services.marketplace.rollups import Measures

PUBLIC_K = "MARKETPLACE_PUBLIC_K"
"""The setting: the fewest distinct customer organizations a disclosed cell
holds."""

PUBLIC_MIN_REQUESTS = "MARKETPLACE_PUBLIC_MIN_REQUESTS"
"""The setting: the fewest requests a disclosed cell holds over its
window."""

register_setting(
    SettingDefinition(
        name=PUBLIC_K,
        type=int,
        default=5,
        min_value=1,
        max_value=ORGS_SATURATE,
        description="distinct customer organizations a public leaderboard cell "
        "(or a customer's market side) needs before its numbers are shown "
        "(k-anonymity)",
    )
)
register_setting(
    SettingDefinition(
        name=PUBLIC_MIN_REQUESTS,
        type=int,
        default=100,
        min_value=1,
        max_value=1_000_000_000,
        description="requests a public leaderboard cell (or a customer's market "
        "side) needs over its window before its numbers are shown",
    )
)

INSUFFICIENT = "insufficient traffic"

DISCLOSED_RATE_PLACES = 3
"""The decimal places a disclosed rate is shown to (0.1 %)."""

WITHHELD: frozendict[str, JSONValue] = frozendict(
    {"published": False, "reason": INSUFFICIENT}
)


@dataclass(frozen=True, slots=True)
class PercentileAudience:
    """Who may be shown one deployment's percentiles on the router's perf
    board (:meth:`KAnonymity.percentile_audience`): when ``anyone``, every
    organization but those in ``except_orgs``; otherwise no one."""

    anyone: bool
    except_orgs: frozenset[int]

    def to(self, org_id: int) -> bool:
        """Whether ``org_id`` may be shown them."""
        return self.anyone and org_id not in self.except_orgs


NOBODY = immortal(PercentileAudience(False, immortal(frozenset())))
"""Percentiles shown to no organization."""

EVERYONE = immortal(PercentileAudience(True, NOBODY.except_orgs))
"""Percentiles shown to every organization."""


@dataclass(frozen=True, slots=True)
class KAnonymity:
    """When a cell's numbers may be shown to someone it is not about."""

    k: int
    min_requests: int

    @classmethod
    def from_settings(cls) -> KAnonymity:
        return cls(int(get_setting(PUBLIC_K)), int(get_setting(PUBLIC_MIN_REQUESTS)))

    def cache_token(self) -> tuple[int, int]:
        """What a cached disclosed answer is keyed by, so an answer built
        under other thresholds is never served under these."""
        return (self.k, self.min_requests)

    def publishes(self, m: Measures) -> bool:
        """At least ``k`` distinct customer organizations and
        ``min_requests`` requests."""
        return len(m.orgs) >= self.k and m.requests >= self.min_requests

    def publishes_demand(self, orgs: Collection[int], decisions: int) -> bool:
        """Whether a model's demand side (its route decisions' bids, fill
        rate and unfilled demand — the ``demand`` grain) may be shown: at
        least ``k`` distinct customer organizations and ``min_requests``
        decisions behind it. Shown as percentiles, rates and bands only."""
        return len(orgs) >= self.k and decisions >= self.min_requests

    def publishes_others(
        self, market: Measures, own_requests: int, org_id: int
    ) -> bool:
        """Whether ``market`` may be shown beside ``org_id``'s own numbers:
        the OTHER organizations in it are at least ``k`` and their requests
        (the market's less ``own_requests``, the most the reader can have
        put in it) at least ``min_requests``."""
        others = len(set(market.orgs) - {org_id})
        return others >= self.k and market.requests - own_requests >= self.min_requests

    def percentile_audience(
        self, orgs: Collection[int], requests: int
    ) -> PercentileAudience:
        """To whom a deployment's percentiles on the router's perf board (its
        traffic: ``orgs`` and ``requests`` over the board's window) may be
        shown, decided once per board build for every reader: the OTHER
        organizations must be at least ``k`` (exact: the reader is taken
        out) and the whole window's requests at least ``min_requests`` (the
        board keeps no per-organization split). So: more than ``k``
        organizations — anyone; exactly ``k`` — anyone outside them; fewer,
        or under the floor — no one. Sound for percentiles alone, which do
        not subtract (rule 2 above): no count and no rate of the board is
        ever shown.

        The router RANKS by what this allows as well as explain prints it:
        a reader the percentiles are withheld from is routed as if the
        deployment were unmeasured (never demoted by a threshold, sorted as
        unknown by latency or throughput) — else its thresholds, its sort
        and the order explain shows would bisect the number withheld."""
        if requests < self.min_requests or len(orgs) < self.k:
            return NOBODY
        if len(orgs) > self.k:
            return EVERYONE
        return PercentileAudience(True, frozenset(orgs))

    def publishes_capacity(
        self, providers: Collection[int], viewer_provider_id: int | None
    ) -> bool:
        """Whether a book level's capacity (the seats free for a term, of the
        deployments listed at it) may be shown to someone who does not own
        it: the providers there OTHER than the viewer's own are at least
        ``k`` — the viewer's own seats never count toward the ``k`` that
        hides a competitor's. Shown as a decade band only
        (:func:`count_band`) of the others' seats: a band is the same for
        every capacity within its decade, so two snapshots subtracted give
        an interval a decade wide, never one provider's seats."""
        return len(set(providers) - {viewer_provider_id}) >= self.k

    def book_band(
        self,
        quantities: Mapping[int, int],
        viewer_org_id: int | None,
        counted: Collection[int],
    ) -> dict[str, JSONValue] | None:
        """The one rule for every bid view but the bids' owners' and the
        operator's: one price band of an instrument's bid depth
        (``quantities``: each organization's quantity resting there at the
        cadence point) as ``viewer_org_id`` (``None``: the public) may be
        shown it — ``None`` (not even listed: a band withheld but named
        would say a bid rests there) unless the organizations there OTHER
        than the viewer are at least ``k``, and then only their quantity as
        a decade band (:func:`count_band`). The viewer's own bids never
        count toward the ``k`` that hides the others', and never appear in
        what it is shown (a provider never sees its own demand; a customer
        reads its own orders exactly elsewhere). A band is the same for
        every quantity within its decade, so one organization's bid added,
        moved or cancelled within a decade changes nothing a viewer sees:
        two cadence points subtracted give an interval a decade wide, never
        one organization's quantity.

        Only the organizations in ``counted`` count toward ``k`` — those
        standing in the market (a credit line in force, or a purchase on their
        receivable) whose bid there rested a full cadence interval: ``k − 1``
        organizations minted for free, each resting a free indicative bid in
        every band, never make a band publish to their viewer and so learn
        where another organization bids. The remaining bound: ``k − 1``
        colluding organizations that each hold standing."""
        if sum(1 for org in counted if org != viewer_org_id) < self.k:
            return None
        others = [q for org, q in quantities.items() if org != viewer_org_id]
        return {"quantity": count_band(sum(others))}

    def publishes_percentiles_to(
        self, orgs: Collection[int], requests: int, org_id: int
    ) -> bool:
        """Whether ``org_id`` may be shown the percentiles of a deployment
        whose board traffic is ``orgs`` and ``requests``
        (:meth:`percentile_audience`)."""
        return self.percentile_audience(orgs, requests).to(org_id)

    def disclosure(self) -> str:
        """What the anonymous viewer is told about the numbers it sees."""
        return (
            "Latency, throughput and uptime are measured by the marketplace's "
            "router on real traffic and published for a provider only when its "
            f"cells over the window hold at least {self.k} distinct customer "
            f"organizations and {self.min_requests} requests; otherwise only "
            "its list prices are shown. Windows end at the last completed hour "
            "(performance) or day (uptime); counts are shown in decade bands "
            f"and rates to {DISCLOSED_RATE_PLACES} decimal places. Prices are "
            "the list prices of publicly offered cards in force now; offers "
            "sold to named customers are never shown. No customer, application "
            "or key is identified."
        )


# ── Numbers as disclosed ─────────────────────────────────────────────────────


def count_band(n: int) -> dict[str, JSONValue]:
    """``n`` as the decade it falls in: ``at_least`` ≤ n < ``below``
    (``{0, 1}`` for none)."""
    if n <= 0:
        return {"at_least": 0, "below": 1}
    low = 10 ** (len(str(n)) - 1)
    return {"at_least": low, "below": low * 10}


def disclosed_rate(numerator: int, denominator: int) -> str | None:
    """``numerator / denominator`` to :data:`DISCLOSED_RATE_PLACES` places,
    rounded once; ``None`` over nothing."""
    if denominator == 0:
        return None
    return str(
        round_for_display(Fraction(numerator, denominator), DISCLOSED_RATE_PLACES)
    )


def disclosed_quantiles(h: ExpHistogram) -> dict[str, JSONValue]:
    """A sketch's percentiles with its count as a band."""
    out = quantiles_json(h)
    out["count"] = count_band(h.count)
    return out


def disclosed_rates(m: Measures) -> dict[str, JSONValue]:
    """A group's volume as bands and its rates, rounded for disclosure —
    never an exact count."""
    return {
        "attempts": count_band(m.attempts),
        "requests": count_band(m.requests),
        "error_rate": disclosed_rate(m.failed + m.timed_out, m.attempts),
        "timeout_rate": disclosed_rate(m.timed_out, m.attempts),
        "cancel_rate": disclosed_rate(m.cancelled, m.attempts),
        "error_rate_by_class": {
            code: disclosed_rate(n, m.attempts)
            for code, n in sorted(m.errors_by_class.items())
        },
    }


def performance_json(m: Measures, k: KAnonymity, window: str) -> dict[str, JSONValue]:
    """The public performance block of one row over ``window`` — or, below
    the threshold, the reason and nothing else."""
    if not k.publishes(m):
        return dict(WITHHELD)
    return {
        "published": True,
        "window": window,
        "ttft_us": disclosed_quantiles(m.h_ttft),
        "e2e_us": disclosed_quantiles(m.h_e2e),
        "output_tps_milli": disclosed_quantiles(m.h_tps),
        "requests": count_band(m.requests),
        "error_rate": disclosed_rate(m.failed + m.timed_out, m.attempts),
        "timeout_rate": disclosed_rate(m.timed_out, m.attempts),
    }


def probe_json(m: Measures, window: str) -> dict[str, JSONValue]:
    """The public block of the platform's synthetic probes of one row over
    ``window``: their own numbers, never mixed with organic traffic, and
    published whatever their count (k-anonymity protects customers; probes
    are the platform's own requests)."""
    if not m.requests:
        return {"published": False, "reason": "no probes"}
    return {
        "published": True,
        "window": window,
        "ttft_us": disclosed_quantiles(m.h_ttft),
        "e2e_us": disclosed_quantiles(m.h_e2e),
        "output_tps_milli": disclosed_quantiles(m.h_tps),
        "requests": m.requests,
        "error_rate": disclosed_rate(m.failed + m.timed_out, m.attempts),
    }


def uptime_json(m: Measures, k: KAnonymity, window: str) -> dict[str, JSONValue]:
    """The public uptime block of one row over ``window`` (1 − error rate)."""
    if not k.publishes(m):
        return dict(WITHHELD)
    return {
        "published": True,
        "window": window,
        "uptime": disclosed_rate(m.attempts - m.failed - m.timed_out, m.attempts),
    }


def market_side_json(
    market: Measures, own_requests: int, org_id: int, k: KAnonymity
) -> dict[str, JSONValue]:
    """The market's latency and rates as a customer may read them beside
    its own: withheld unless the others pass the threshold, and then only
    as disclosed (bands, rounded rates, percentiles)."""
    if not k.publishes_others(market, own_requests, org_id):
        return dict(WITHHELD)
    return {
        "published": True,
        "latency": latency_json(market, disclosed_quantiles),
        "rates": disclosed_rates(market),
    }


# ── Complementary suppression ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Family[K: Hashable]:
    """A parent row and its children as they may be published together:
    the children that pass the threshold, and the parent's measures — the
    published children merged, with the suppressed remainder only when that
    remainder itself passes."""

    published: frozenset[K]
    parent: Measures


pin_class(Family)


def disclose_family[K: "Hashable"](
    children: Mapping[K, Measures], k: KAnonymity
) -> Family[K]:
    """``children`` of one parent, published so that no subtraction of the
    parent and its published children describes a suppressed child: the
    parent is the merge of the published children, plus the suppressed ones
    only when they together pass ``k`` (then the difference describes at
    least ``k`` organizations)."""
    published = frozenset(key for key, m in children.items() if k.publishes(m))
    parent = Measures()
    rest = Measures()
    for key, m in children.items():
        (parent if key in published else rest).merge(m)
    if k.publishes(rest):
        parent.merge(rest)
    return Family(published, parent)


for _cls in (KAnonymity, Family, PercentileAudience):
    pin_class(_cls)
