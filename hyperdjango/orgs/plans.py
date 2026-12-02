"""Plans, subscriptions, entitlements and rate tiers.

A :class:`Plan` is declared in code, never in a table: it is an immutable
description of what an organization may do — feature flags (entitlements),
numeric caps (:class:`Limit`) and a rate-limit tier name. The mutable part is
the organization's ledger of :class:`~hyperdjango.orgs.models.SubscriptionPeriod`
rows: each binds it to one plan name, with seats and a state, for
``[valid_from, valid_until)``, and what the organization acts under is the
period holding now — a trial is a period that ends on its date.

Nothing here stores, computes or assumes a price. What a seat or an overage
*costs* is a pricing concern and lives in ``hyperdjango.pricing``, which binds
to metering reports; the dependency direction is pricing → metering, never
organizations → pricing, so this module must never import it.

Two kinds of cap, one authority each:

- **Metered** limits (``meter`` and ``dimension`` set) are projected onto the
  organization's meter account by :func:`set_plan` through
  ``MeterEngine.set_quota``. Metering then enforces them on every recorded
  event, hierarchically — a member's usage counts against the organization's
  quota. This module never re-implements a usage counter.
- **Non-metered** limits (a row count, a seat count, anything the application
  already knows the current value of) are checked by :func:`check_limit`,
  which the caller feeds the current value.

Caching: plan lookups go through a per-process TTL snapshot of the period
holding when it was read. :data:`subscription_changed` drops the entry in the
process that made the change, after it commits; every OTHER process picks the
change up when the entry expires, so ``_PLAN_CACHE_TTL_SECONDS`` is the
worst-case propagation delay across a fleet for a WRITE. A period's own end is
not a write and has no delay: the snapshot carries ``valid_until``, so every
process stops serving a trial at the instant it ends. The snapshot map is capped at ``_PLAN_CACHE_MAX_ENTRIES``
organizations, so a process that serves an unbounded number of organizations
bounds its memory instead of holding one entry for every organization it has
ever seen. Anything that must be exact on the very next request (a quota) is
enforced by metering against the database, not from this cache.

Usage:
    from hyperdjango.orgs.plans import Limit, Plan, PlanRegistry, set_plan

    plans = PlanRegistry()
    plans.register(
        Plan(
            name="free",
            seats=3,
            entitlements=frozenset({"api"}),
            limits=(Limit("api_calls", 1000, meter="api", dimension="calls"),),
            rate_tier="free",
        ),
        default=True,
    )
    await set_plan(org.id, "free", plans, engine=engine)
"""

import calendar
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import EllipsisType

from hyperdjango._hyperdjango_native import _time_realtime_ns
from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.conf import METERING_BUCKETS
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.intervals import Holding, HoldingsSource
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.metering import (
    MeterEngine,
    QuotaSource,
    move_quota_boundary,
    org_account,
)
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.orgs.models import SubscriptionPeriod, SubscriptionState
from hyperdjango.ratelimit import RateLimit
from hyperdjango.signals import Signal, log_robust_responses
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import request_org_id
from hyperdjango.threadstate import thread_slot
from hyperdjango.ttlcache import TTLCache

_plan_changes_total = _tel_metrics.CounterVec(
    "hyperdjango_org_plan_changes_total",
    "Subscriptions bound to a plan, by the plan they moved to. Plan names come "
    "from the registry, which is code, so the label set is bounded by the "
    "application's own declarations and cannot be grown by a request",
    label_names=("plan",),
)

_subscription_states_total = _tel_metrics.CounterVec(
    "hyperdjango_org_subscription_states_total",
    "Subscription periods opened by the state they hold, and cancellations "
    "(state='canceled'), counted after the write commits. A dunning wave or a "
    "cancellation spike is otherwise invisible until it surfaces as "
    "organizations quietly falling back to the default plan",
    label_names=("state",),
)

_subscription_receiver_failures_total = _tel_metrics.Counter(
    "hyperdjango_org_subscription_receiver_failures_total",
    "subscription_changed receivers that raised after a subscription write "
    "committed — a plan change a billing close refused, or any other derived "
    "effect that did not happen. Each is also logged at error with its "
    "traceback; the change itself stands",
)

# Worst-case delay before a plan change made in one process is observed by
# another (see the module docstring).
_PLAN_CACHE_TTL_SECONDS = 30.0

# Ceiling on how many organizations' snapshots the process keeps. The cache is
# consulted by the rate-limit tier resolver on every request, so without a cap
# it holds one entry per organization the process has EVER served and grows
# without bound in a size the operator cannot see or set. A snapshot is four
# small fields; 25,000 of them is a few megabytes, far more than any single
# process has distinct active organizations within a 30-second window, and the
# cap only ever costs a rebuild for the organization evicted from the tail of
# that distribution. Eviction keeps the organizations traffic actually touches.
_PLAN_CACHE_MAX_ENTRIES = 25_000

# A metered cap of "unlimited" is projected as an infinite quota rather than by
# deleting the quota row: an upsert through set_quota is the only quota write
# interface, and a row that says "infinity" is unambiguous, survives a downgrade
# (it is simply overwritten with the new finite value) and leaves no stale cap
# behind when a plan stops declaring a limit at all.
UNLIMITED = -1.0


class Enforcement(Enum):
    """What happens when a limit is reached."""

    REJECT = "reject"
    """Deny the request once the cap is reached."""

    WARN = "warn"
    """Allow, but surface the breach (logs, quota signals)."""

    THROTTLE = "throttle"
    """Allow, and apply the throttled rate tier."""

    SOFT = "soft"
    """Record only; never signal. For analytics caps nobody enforces."""


# Enforcement → the action stored on the projected meter quota. Metering knows
# three actions (:class:`~hyperdjango.metering.QuotaAction`); SOFT has no
# metering equivalent, so it projects as "warn" — metering's warn is already
# the non-blocking action, and the difference between SOFT and WARN (whether a
# breach is worth telling anyone about) is a concern of the application reading
# the decision, not of the row that records the cap.
_QUOTA_ACTIONS = frozendict(
    {
        Enforcement.REJECT: "reject",
        Enforcement.WARN: "warn",
        Enforcement.THROTTLE: "throttle",
        Enforcement.SOFT: "warn",
    }
)


@dataclass(slots=True, frozen=True)
class Limit:
    """One numeric cap inside a plan.

    Attributes:
        feature: The capped thing — ``"seats"``, ``"tickets_per_month"``,
            ``"storage_bytes"``. Unique within a plan.
        value: ``-1`` unlimited, ``0`` disabled, ``> 0`` the cap.
        enforcement: What happens at the cap.
        overage: True when exceeding the cap is allowed and metered. What the
            overage costs is a pricing concern, never a field here.
        meter: When set (with ``dimension``), the cap is projected onto the
            organization's meter account and enforced by metering.
        dimension: The meter dimension the cap applies to.
        period: The quota window — one of the metering bucket sizes.
    """

    feature: str
    value: float
    enforcement: Enforcement = Enforcement.REJECT
    overage: bool = False
    meter: str = ""
    dimension: str = ""
    period: str = "monthly"

    def __post_init__(self) -> None:
        if not self.feature:
            raise ValueError("Limit.feature must be a non-empty name")
        if self.value < UNLIMITED:
            raise ValueError(
                f"Limit({self.feature!r}).value must be -1 (unlimited), "
                f"0 (disabled) or a positive cap, got {self.value!r}"
            )
        # A half-declared projection would silently degrade to an unenforced
        # cap: metering addresses a quota by (meter, dimension) and cannot
        # store one without both.
        if bool(self.meter) != bool(self.dimension):
            raise ValueError(
                f"Limit({self.feature!r}) is metered only when both meter and "
                f"dimension are set, got meter={self.meter!r} "
                f"dimension={self.dimension!r}"
            )
        if self.period not in METERING_BUCKETS:
            raise ValueError(
                f"Limit({self.feature!r}).period must be one of "
                f"{sorted(METERING_BUCKETS)}, got {self.period!r}"
            )

    @property
    def is_metered(self) -> bool:
        """True when this cap is enforced by metering rather than by the caller."""
        return bool(self.meter)

    @property
    def quota_action(self) -> str:
        """The metering quota action this limit's enforcement projects as."""
        return _QUOTA_ACTIONS[self.enforcement]


@dataclass(slots=True, frozen=True)
class Plan:
    """A code-declared plan: entitlements, caps and a rate tier.

    Attributes:
        name: The plan name a ``SubscriptionPeriod`` stores.
        seats: Maximum active members; ``0`` is unlimited.
        entitlements: Feature flags for ``Require.entitlement``.
        limits: Numeric caps; metered ones become metering quotas.
        rate_tier: Key into a tiered rate limiter's ``tiers`` map. Empty means
            the plan does not set a tier and the limiter's own resolution wins.
        rate_limit: The request budget the plan's ``rate_tier`` grants, so a
            limiter built with ``TieredRateLimitMiddleware.from_plans`` reads
            the numbers from the plan instead of a second table. Needs a
            ``rate_tier`` to name the bucket it fills.
        self_serve: Whether an organization may choose this plan for itself
            (``OrgService.set_plan`` on ``subscription.change``, the mounted
            ``PUT /orgs/{slug}/plan``). False reserves it for the operator or
            the billing adapter (``subscription.admin``) — an enterprise plan
            sold by contract is not a button every tenant can press.
        seat_roles: The roles that occupy a seat. ``None`` — the default —
            means every active member does. A set means only active members
            holding at least one of these roles inside the organization do, so
            a helpdesk pays for the agents it employs and not for the
            customers it serves: a member holding none of them joins, is
            re-roled and is reactivated without a seat, and granting one of
            them to a member who held none takes a seat then.
    """

    name: str
    seats: int
    entitlements: frozenset[str]
    limits: tuple[Limit, ...] = ()
    rate_tier: str = ""
    self_serve: bool = True
    seat_roles: frozenset[str] | None = None
    rate_limit: RateLimit | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Plan.name must be a non-empty name")
        if self.rate_limit is not None:
            if not isinstance(self.rate_limit, RateLimit):
                raise ValueError(
                    f"Plan({self.name!r}).rate_limit must be a RateLimit, got "
                    f"{self.rate_limit!r}"
                )
            if not self.rate_tier:
                raise ValueError(
                    f"Plan({self.name!r}) declares a rate_limit with no "
                    f"rate_tier: the tier names the bucket the budget fills"
                )
        if self.seat_roles is not None:
            if not isinstance(self.seat_roles, frozenset) or not self.seat_roles:
                raise ValueError(
                    f"Plan({self.name!r}).seat_roles must be None (every member "
                    f"takes a seat) or a non-empty frozenset of role names, got "
                    f"{self.seat_roles!r}"
                )
            for role in self.seat_roles:
                if not isinstance(role, str) or not role:
                    raise ValueError(
                        f"Plan({self.name!r}).seat_roles holds {role!r}, which "
                        f"is not a role name"
                    )
        if self.seats < 0:
            raise ValueError(
                f"Plan({self.name!r}).seats must be 0 (unlimited) or positive, "
                f"got {self.seats!r}"
            )
        features = [limit.feature for limit in self.limits]
        if len(set(features)) != len(features):
            raise ValueError(
                f"Plan({self.name!r}) declares the same limit feature twice: "
                f"{sorted({f for f in features if features.count(f) > 1})}"
            )

    def limit_for(self, feature: str) -> Limit | None:
        """The cap declared for ``feature``, or None when the plan declares none."""
        for limit in self.limits:
            if limit.feature == feature:
                return limit
        return None

    def has(self, entitlement: str) -> bool:
        """True when the plan grants ``entitlement``."""
        return entitlement in self.entitlements

    @property
    def metered_limits(self) -> tuple[Limit, ...]:
        """The caps that project onto metering quotas."""
        return tuple(limit for limit in self.limits if limit.is_metered)


def _pin_plan(plan: Plan) -> None:
    """Pin a declared plan and what an entitlement check reads off it."""
    immortal(plan.name)
    for entitlement in plan.entitlements:
        immortal(entitlement)
    immortal(plan.entitlements)
    immortal(plan)


def _new_plan_table() -> Registry[str, Plan]:
    """One plan table, carrying the platform's duplicate policy."""
    return Registry(subject="plan", call="PlanRegistry.register")


@dataclass(slots=True)
class PlanRegistry:
    """The plans an application declares, by name.

    The registry is the only place a plan name is resolved, so an unknown name
    — a typo in code, or a stale ``SubscriptionPeriod.plan`` left behind by a plan
    that was renamed — fails loudly at the point of use instead of silently
    granting whatever the default happens to be.

    The table underneath is the platform's shared registration primitive, so
    what a second registration under a bound plan name does is the same thing
    it does everywhere else: see :meth:`register`.
    """

    _plans: Registry[str, Plan] = field(default_factory=_new_plan_table)
    _default: str = ""

    def register(
        self, plan: Plan, *, default: bool = False, replace: bool = False
    ) -> None:
        """Add ``plan``. The first plan registered becomes the default unless a
        later one claims it with ``default=True``.

        Duplicate policy is the platform's one policy: registering the SAME
        plan under a name it already holds is a no-op, so a module imported
        twice and an idempotent installer cost nothing; registering a
        DIFFERENT plan under that name raises, naming both, because a plan
        name is what a live ``SubscriptionPeriod`` holds and rebinding it
        silently changes what every organization on that plan is entitled to
        and capped at. ``replace=True`` is how a caller says it meant to
        redefine the plan.

        A registered plan is pinned, with its name and its entitlements: a plan
        is declared in code and lives for the process, and the entitlement
        check reads it on every request that declares one. A registration that
        changes what a name resolves to also empties every thread's cached
        plan answers, so none keeps handing out the plan it replaced.
        """
        _pin_plan(plan)
        self._plans.register(plan.name, plan, replace=replace)
        if default or not self._default:
            self._default = plan.name
        _drop_fronts(None)

    def get(self, name: str) -> Plan:
        """The plan called ``name``.

        Raises:
            LookupError: when no such plan is registered, naming what is.
        """
        plan = self._plans.get(name)
        if plan is None:
            known = ", ".join(sorted(self._plans)) or "<none registered>"
            raise LookupError(f"unknown plan {name!r}; registered plans: {known}")
        return plan

    @property
    def default(self) -> str:
        """The name of the plan an organization falls back to."""
        return self._default

    @property
    def default_plan(self) -> Plan:
        """The plan an organization with no entitled subscription gets."""
        return self.get(self._default)

    def rate_limits(self) -> dict[str, RateLimit]:
        """Each rate tier the plans name, with the budget the plans grant it.

        Every plan that names a ``rate_tier`` must declare its ``rate_limit``,
        and plans sharing a tier must grant it the same budget: a tier with no
        numbers, or two sets of numbers, would leave the limiter to guess, and
        a guess is either a limit nobody declared or none at all.

        Raises:
            ValueError: naming the plan whose tier has no budget, or the plans
                that disagree about one.
        """
        limits: dict[str, RateLimit] = {}
        granted_by: dict[str, str] = {}
        for plan in self:
            if not plan.rate_tier:
                continue
            if plan.rate_limit is None:
                raise ValueError(
                    f"plan {plan.name!r} names rate tier {plan.rate_tier!r} but "
                    f"declares no rate_limit for it"
                )
            held = limits.get(plan.rate_tier)
            if held is not None and held != plan.rate_limit:
                raise ValueError(
                    f"plans {granted_by[plan.rate_tier]!r} and {plan.name!r} "
                    f"grant rate tier {plan.rate_tier!r} different budgets: "
                    f"{held} and {plan.rate_limit}"
                )
            limits[plan.rate_tier] = plan.rate_limit
            granted_by.setdefault(plan.rate_tier, plan.name)
        return limits

    def default_rate_tier(self) -> str:
        """The default plan's rate tier: what an organization with no
        entitled subscription, or a request outside any organization, is
        limited by.

        Raises:
            ValueError: the default plan names no tier, so there is nothing
                to fall back to.
        """
        plan = self.default_plan
        if not plan.rate_tier:
            raise ValueError(
                f"the default plan {plan.name!r} names no rate_tier, so a "
                f"request outside a planned organization has no limit to fall "
                f"back to"
            )
        return plan.rate_tier

    def rate_tier_resolver(self) -> Callable[[object], Awaitable[str | None]]:
        """A tier resolver over these plans (:func:`make_plan_tier_resolver`)."""
        return make_plan_tier_resolver(self)

    def __contains__(self, name: object) -> bool:
        return name in self._plans

    def __iter__(self) -> Iterator[Plan]:
        return iter(self._plans.snapshot().values())

    def plans_granting(self, feature: str) -> tuple[str, ...]:
        """The names of the plans whose entitlements include ``feature``, in
        name order: what an organization refused that feature can move to."""
        return tuple(sorted(plan.name for plan in self if feature in plan.entitlements))

    def __len__(self) -> int:
        return len(self._plans)


# ── The process's plan authority ──────────────────────────────────────────
#
# A guard requirement is built at import time, on a route decorator, and
# evaluated on every request; the registry it must consult is the
# application's, which is known only once the application is configured. So
# the binding is a process-level one, written by whoever builds the write
# authority — ``OrgService(registry=...)``, which is what
# ``install_organizations(plans=...)`` constructs — and read by
# ``Require.entitlement`` and ``Require.seat_available``.
#
# One process serves one application's plans in every deployment this layer
# ships; a process that genuinely serves two passes ``registry=`` to the
# requirement itself, which is exact and never consults this binding.

_BOUND_REGISTRY: PlanRegistry | None = None


def bind_plan_registry(registry: PlanRegistry) -> None:
    """Make ``registry`` the plan authority the plan guards read.

    Called for you by :class:`~hyperdjango.orgs.service.OrgService` whenever it
    is built with a registry, which is every installed application. Call it
    directly only when plans are used without that service.

    The registry is pinned: it is the process's plan authority, and every
    ``Require.entitlement`` declared without ``registry=`` reads this binding
    on every request.
    """
    global _BOUND_REGISTRY
    _BOUND_REGISTRY = immortal(registry)


def bound_plan_registry() -> PlanRegistry | None:
    """The registry the plan guards read, or None when none is bound."""
    return _BOUND_REGISTRY


# ── Subscription periods ─────────────────────────────────────────────────

# Fired after every subscription write commits, with the organization id as the
# sender. Receivers: (org_id, *, plan, subscription). ``subscription`` is the
# SubscriptionPeriod the write left holding (for a cancellation, the period it
# closed); ``plan`` is the Plan just bound, or None on a state move or a
# cancellation, where no plan was bound and a receiver that needs one reads
# current_plan. The name and the payload are the contract, not the module it is
# defined in: a receiver imports it from ``hyperdjango.orgs``.
subscription_changed = Signal("subscription_changed")

# Subscription states in which a holding period entitles its organization to
# the plan it names. PAST_DUE, and no period at all, fall back to the default
# plan, so losing a subscription degrades to the free tier instead of to an
# error.
_ENTITLED_STATES = frozenset({SubscriptionState.ACTIVE, SubscriptionState.TRIALING})


@dataclass(slots=True, frozen=True, init=False)
class _SubSnapshot:
    """The cached part of the period that held when it was read.

    Registry-independent on purpose: the cache stands in for the database read,
    never for the plan resolution, so two applications with different registries
    cannot poison each other's lookups.

    ``valid_until`` is the instant the period stops holding. It rides the
    snapshot so the cache cannot outlive it: a trial read ten seconds before it
    ends is not served as entitled one second after — :meth:`entitled_at`
    compares the instant, and :func:`_snapshot` rebuilds an entry whose period
    has run out instead of serving it for the rest of its TTL.
    """

    plan: str = ""
    state: SubscriptionState | None = None
    seats: int = 0
    exists: bool = False
    valid_until: datetime | None = None

    def __init__(
        self,
        plan: str = "",
        state: SubscriptionState | None = None,
        seats: int = 0,
        exists: bool = False,
        valid_until: datetime | None = None,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: the
        generated one of a frozen class reads a closure cell per field, and
        one is built on every plan-cache miss."""
        object_setattr(self, "plan", plan)
        object_setattr(self, "state", state)
        object_setattr(self, "seats", seats)
        object_setattr(self, "exists", exists)
        object_setattr(self, "valid_until", valid_until)

    def holds_at(self, moment: datetime) -> bool:
        """Whether the period this snapshot read still holds at ``moment``."""
        return self.exists and (self.valid_until is None or moment < self.valid_until)

    def entitled_at(self, moment: datetime) -> bool:
        """Whether the organization acts under this period's plan at ``moment``."""
        return self.holds_at(moment) and self.state in _ENTITLED_STATES

    @property
    def entitled(self) -> bool:
        """Whether the organization acts under this period's plan now."""
        return self.entitled_at(utc_now())


#: The clock every plan-cache expiry is read from — the shared map's and every
#: thread's front — so the two can be compared. Pinned: the front reads it on
#: every hit.
_MONOTONIC: Callable[[], float] = immortal(time.monotonic)

_PLAN_CACHE: TTLCache[int, _SubSnapshot] = TTLCache(
    _PLAN_CACHE_TTL_SECONDS, max_entries=_PLAN_CACHE_MAX_ENTRIES, clock=_MONOTONIC
)


# ── The per-thread front ─────────────────────────────────────────────────────
#
# An entitlement check asks the plan cache on every request that declares one,
# and the shared map answered it at a sixth of the machine's control across
# twenty-four threads: a coroutine through ``TTLCache.get`` per call, a shared
# entry and snapshot every thread took a reference on, a datetime built to
# compare the period's end, and a registry lookup for the plan the snapshot
# names. In front of the map each thread keeps its own answer for an
# organization it has served — the Plan (declared in code, pinned at
# registration), the registry it was resolved under, the shared entry's expiry
# and the period's end in epoch nanoseconds — in a dictionary reached through a
# native thread slot. A hit reads nothing another thread reads.
#
# What the front may never do is answer differently from the map, so:
#
# - its expiry is the shared entry's, read BEFORE the snapshot, so a copy never
#   outlives what it copied;
# - the period's end is re-checked on every hit against the same real-time
#   clock ``utc_now`` reads, so a trial stops being served at the instant it
#   ends exactly as the map stops serving it, and the miss that follows goes to
#   ``_snapshot``, which rebuilds the entry (one read, at the boundary);
# - every drop of the map — :func:`invalidate_plan_cache`, the boundary
#   rebuild, a plan re-registered — empties the matching front entry of every
#   thread, and bumps a generation a fill compares under the same lock before
#   it stores, so an answer read before a drop is never stored after it.

_PLAN_FRONT_SLOT: int = thread_slot("orgs.plans.front")

#: Organizations one thread's front holds. Past it the oldest answer is dropped
#: and the next request for it reads through the shared map, the cost every
#: request paid before the front existed.
_PLAN_FRONT_MAX_ENTRIES = 1024

#: A period with no end, in the front's epoch-nanosecond field.
_NO_END = -1


@dataclass(slots=True, init=False)
class _PlanFront:
    """One organization's plan as a thread's front holds it.

    ``registry`` is the registry ``plan`` was resolved under: a check asking
    through another one reads through the map instead. ``expiry`` is the shared
    entry's expiry on :data:`_MONOTONIC`; ``ends_ns`` is the period's end in
    epoch nanoseconds, :data:`_NO_END` when it has none.
    """

    registry: PlanRegistry
    plan: Plan
    expiry: float
    ends_ns: int

    def __init__(
        self, registry: PlanRegistry, plan: Plan, expiry: float, ends_ns: int
    ) -> None:
        self.registry = registry
        self.plan = plan
        self.expiry = expiry
        self.ends_ns = ends_ns


@dataclass(slots=True, init=False)
class _FrontLedger:
    """Every thread's front, and what orders a store against a drop.

    ``fronts`` holds one dictionary per thread that has filled one (threads
    live for the serve, so it is bounded by the thread count); ``generation``
    is bumped by every drop, under ``lock``.
    """

    lock: threading.Lock
    generation: int
    fronts: list[BoundedMap[int, _PlanFront]]

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.generation = 0
        self.fronts = []


_FRONTS = immortal(_FrontLedger())


def _epoch_ns(moment: datetime) -> int:
    """``moment`` in epoch nanoseconds, exactly (no float on the way).

    ``utc_now() < moment`` holds exactly when ``_time_realtime_ns() <`` this:
    ``utc_now`` is the same clock truncated to the microsecond, and this is a
    whole number of microseconds.
    """
    return (
        calendar.timegm(moment.utctimetuple()) * 1_000_000_000
        + moment.microsecond * 1_000
    )


def _drop_fronts(org_id: int | None) -> None:
    """Empty every thread's front answer for ``org_id`` (every answer, when None),
    and refuse any fill already in flight."""
    ledger = _FRONTS
    with ledger.lock:
        ledger.generation += 1
        for front in ledger.fronts:
            if org_id is None:
                front.clear()
            else:
                front.pop(org_id, None)


def _invalidate(org_id: int | None) -> None:
    """Drop ``org_id``'s snapshot (every one, when None) from the map, then
    from every thread's front — in that order, so a fill that starts after the
    drop finds the map already empty."""
    _PLAN_CACHE.invalidate(org_id)
    _drop_fronts(org_id)


def cached_plan(org_id: int, registry: PlanRegistry) -> Plan | None:
    """The plan ``org_id`` acts under, if the cache can say so without a read.

    Synchronous: the calling thread's own front, else the shared map through
    :meth:`TTLCache.peek`. None when neither holds a live answer — nothing
    cached, or a period that has run out — and the caller then awaits
    :func:`current_plan`, which reads through, rebuilds and answers.
    """
    front = _tls_get(_PLAN_FRONT_SLOT)
    if front is not None:
        entry = front.get(org_id)
        if entry is not None:
            if (
                entry.registry is registry
                and entry.expiry > _MONOTONIC()
                and (entry.ends_ns == _NO_END or _time_realtime_ns() < entry.ends_ns)
            ):
                return entry.plan
            front.pop(org_id, None)
    return _fill_front(org_id, registry)


def _fill_front(org_id: int, registry: PlanRegistry) -> Plan | None:
    """Answer from the shared map and keep the answer in this thread's front."""
    ledger = _FRONTS
    generation = ledger.generation
    # Expiry first: if the entry is replaced between these two reads, the copy
    # carries the OLDER expiry, never a newer one than what it copied.
    expiry = _PLAN_CACHE.expiry_of(org_id)
    snapshot = _PLAN_CACHE.peek(org_id)
    if snapshot is None:
        return None
    ends_ns = (
        _NO_END if snapshot.valid_until is None else _epoch_ns(snapshot.valid_until)
    )
    if ends_ns != _NO_END and _time_realtime_ns() >= ends_ns:
        # The period has run out: _snapshot rebuilds the entry.
        return None
    plan = (
        registry.get(snapshot.plan)
        if snapshot.exists and snapshot.state in _ENTITLED_STATES
        else registry.default_plan
    )
    front = _tls_get(_PLAN_FRONT_SLOT)
    if front is None:
        # Holds itself to _PLAN_FRONT_MAX_ENTRIES, oldest out first.
        front = BoundedMap(_PLAN_FRONT_MAX_ENTRIES)
        _tls_set(_PLAN_FRONT_SLOT, front)
        with ledger.lock:
            ledger.fronts.append(front)
    with ledger.lock:
        if ledger.generation != generation:
            return plan
        # The key is this thread's own int: the request's may be shared.
        front[org_id + 0] = _PlanFront(registry, plan, expiry, ends_ns)
    return plan


def invalidate_plan_cache(org_id: int | None = None, **kwargs) -> None:
    """Drop the cached subscription snapshot for ``org_id`` (all, when None).

    Connected to :data:`subscription_changed`, and called by every write here
    after it commits. Only this process is affected; other processes converge
    within the cache TTL — except across a period's own end, which every
    process observes at the instant itself (the snapshot carries it). Every
    thread's front answer for the organization goes with it.
    """
    _invalidate(org_id)


subscription_changed.connect(invalidate_plan_cache, dispatch_uid="orgs.plan_cache")


def _periods(db=None):
    """The SubscriptionPeriod queryset, bound to ``db`` when one is given."""
    return (
        SubscriptionPeriod.objects
        if db is None
        else SubscriptionPeriod.objects.using(db)
    )


async def current_subscription(
    org_id: int, db=None, *, at: datetime | None = None
) -> SubscriptionPeriod | None:
    """The period holding for ``org_id`` at ``at`` (now), or None when none does.

    None is an answer, not an error: an organization whose trial ended, whose
    subscription was canceled, or that was never bound to a plan has no period
    holding, and acts under the registry's default plan. A binding asks at
    the ledger's held instant (``SubscriptionPeriod.held_now``), the one its
    hand-off happens at.
    """
    return await _periods(db).filter(org_id=org_id).current(at).first()


async def subscription_history(
    org_id: int, db=None, *, limit: int = 100
) -> list[SubscriptionPeriod]:
    """The organization's periods, newest first — what a charge run rates
    usage between, and what an operator reads to answer "what were they on"."""
    return await _periods(db).filter(org_id=org_id).history().limit(limit).all()


async def billable_holdings(
    org_id: int,
    *,
    start: datetime | None,
    end: datetime | None,
    db=None,
) -> tuple[Holding, ...]:
    """The organization's ``ACTIVE`` periods over ``[start, end)``, oldest first.

    What a recurring charge is rated between, as plain :class:`Holding` values
    labelled by plan name, so the billing close
    (:func:`hyperdjango.billing.close_recurring`) rates them without this
    package importing pricing or billing naming an organization.

    Only ``ACTIVE`` periods bill. A ``TRIALING`` period is the trial the
    organization has not paid for, and a ``PAST_DUE`` one is dunning, during
    which it acts under the default plan; a recovery is a new ``ACTIVE``
    period and bills from its own start. ``None`` for either bound leaves that
    side open. A zero-length period (replaced at the instant it opened) covers
    no instant and is not returned.
    """
    rows = await (
        _periods(db)
        .filter(org_id=org_id, state=SubscriptionState.ACTIVE)
        .overlapping(start, end)
        .order_by("valid_from")
        .all()
    )
    return tuple(Holding(row.plan, row.valid_from, row.valid_until) for row in rows)


def billable_holdings_source(org_id: int) -> HoldingsSource:
    """:func:`billable_holdings` of ``org_id`` as a source a close reads itself.

    The recurring close (:func:`hyperdjango.billing.close_recurring`) calls it
    with the span it bills and its own connection, after it holds the
    account's lock — so the periods it rates are the ones on the ledger at
    that moment, not a read made before another close (a plan change's) got
    in first.
    """

    async def read(start: datetime, end: datetime, db: Database) -> tuple[Holding, ...]:
        return await billable_holdings(org_id, start=start, end=end, db=db)

    return read


async def _snapshot(org_id: int, db=None) -> _SubSnapshot:
    """The organization's cached subscription snapshot, reading through on a miss.

    An entry whose period has run out is not served: the period's end is on
    the snapshot, so at that instant the entry is rebuilt from the ledger —
    one read, at the boundary, in each process — and what holds next (a
    successor period, or none) is what the cache then carries. Every other
    call is the cache hit it always was.
    """

    async def build() -> _SubSnapshot:
        row = await current_subscription(org_id, db)
        if row is None:
            return _SubSnapshot()
        return _SubSnapshot(
            plan=row.plan,
            state=row.state,
            seats=row.seats,
            exists=True,
            valid_until=row.valid_until,
        )

    snapshot = await _PLAN_CACHE.get(org_id, build)
    if snapshot.valid_until is not None and not snapshot.holds_at(utc_now()):
        _invalidate(org_id)
        snapshot = await _PLAN_CACHE.get(org_id, build)
    return snapshot


async def current_plan(org_id: int, registry: PlanRegistry, db=None) -> Plan:
    """The plan ``org_id`` currently acts under.

    The plan its holding period names while that period is ``ACTIVE`` or
    ``TRIALING``; the registry's default plan when no period holds (a trial
    that ended, a cancellation, never bound) or the one holding is
    ``PAST_DUE``. Losing a subscription degrades to the default plan, never to
    a hard failure.

    A repeat question is answered by :func:`cached_plan` without awaiting
    anything; only a miss, or a period that has run out, reads through.
    """
    plan = cached_plan(org_id, registry)
    if plan is not None:
        return plan
    snapshot = await _snapshot(org_id, db=db)
    if not snapshot.entitled:
        return registry.default_plan
    return registry.get(snapshot.plan)


def _announce(db, org_id: int, plan: Plan | None, period: SubscriptionPeriod) -> None:
    """Announce a subscription write after the transaction it ran in commits.

    Registered with ``db.on_commit``, so a write that rolls back announces
    nothing: no ``subscription_changed`` for an organization that never had
    the plan, no counter bumped for it, and no cache entry dropped while the
    old row is still what every other connection reads — a drop made before
    COMMIT is refilled from the unchanged row by the next request and then
    served for a whole TTL.
    """

    async def announce() -> None:
        if plan is not None:
            _plan_changes_total.inc_tuple((plan.name,))
        _subscription_states_total.inc_tuple((_state_label(period),))
        responses = await subscription_changed.send_robust(
            org_id, plan=plan, subscription=period
        )
        # A receiver that raised (a billing close refused or failed) cannot
        # undo the change — it already committed, and the change is the
        # entitlement authority; what the receiver derives from it (a bill) is
        # the receiver's to reconcile. So its failure is counted and logged at
        # error with the traceback, never swallowed and never raised here.
        failed = sum(1 for _, response in responses if isinstance(response, Exception))
        if failed:
            _subscription_receiver_failures_total.inc(failed)
        log_robust_responses(responses, subscription_changed.name)
        # The signal's receivers are isolated by send_robust, so the cache
        # drop is done here too: a third-party receiver must never be able to
        # leave this process serving the plan the organization just left.
        invalidate_plan_cache(org_id)

    db.on_commit(announce)


def _state_label(period: SubscriptionPeriod) -> str:
    """The counter label for a write: the state moved to, or ``canceled``."""
    return "canceled" if period.ended_at is not None else period.state.value


async def set_plan(
    org_id: int,
    plan_name: str,
    registry: PlanRegistry,
    *,
    engine: MeterEngine | None,
    seats: int | None = None,
    state: SubscriptionState | None = None,
    valid_until: datetime | None | EllipsisType = ...,
    by: int | None = None,
    reason: str = "",
    external_ref: str | None = None,
    db=None,
) -> SubscriptionPeriod:
    """Bind ``org_id`` to ``plan_name`` from now: a new period, and the plan's caps.

    The period holding now (if any) is closed at this instant and the next one
    opened from it (``SubscriptionPeriod.replace``, under the organization's
    ledger lock), so the history reads as one unbroken chain and two concurrent
    bindings are ordered, never overlapping. ``by`` and ``reason`` are recorded
    on the period that ends.

    What carries over. The STATE is not a plan's to change: the new period
    keeps the state of the one it replaces (``ACTIVE`` when there was none) —
    a plan change out of ``PAST_DUE`` stays past due, and a trial switched to
    another plan is still the same trial. So is its END: switching plans
    inside a trial does not extend it. ``state`` and ``valid_until`` are the
    operator's and the billing adapter's to set (``OrgService`` asks
    ``subscription.admin`` for them); given, they replace what carried over.
    ``valid_until=None`` is a period that holds until it is replaced or
    closed. A ``TRIALING`` period with no end is refused: a trial ends.

    Then one metering quota per metered :class:`Limit` is written onto the
    organization's meter account, where it binds the whole member subtree, and
    the caps the previous plan declared and this one does not are released
    (projected as unlimited). Each quota holds until the new period's end and
    names the registry default plan's cap for afterwards, so a period that
    runs out (a trial ending) moves metering onto the default plan's caps at
    that instant, as it moves :func:`current_plan` — no job, no extra read on
    a quota check. A cap the application set itself on the organization's
    account for the same meter, dimension and period is the application's
    (``QuotaSource.APP``): the binding leaves it exactly as it is, logs that it
    did, and the doctor lists it. The quotas are written on ``db`` — the same
    transaction as the period — so a binding that rolls back leaves no quota
    behind. ``engine`` may be None only for a plan with no metered limits; a
    metered limit naming an undefined meter fails the same way: define the
    meters first (:func:`hyperdjango.orgs.metering.ensure_org_meters`).

    :data:`subscription_changed` fires, and the plan cache is dropped, after
    the transaction commits.
    """
    plan = registry.get(plan_name)
    seat_count = plan.seats if seats is None else seats
    if seat_count < 0:
        raise ValueError(f"seats must be 0 (unlimited) or positive, got {seats!r}")
    db = db if db is not None else SubscriptionPeriod.objects._get_db(for_write=True)
    async with db.transaction():
        await locked_key(db, SubscriptionPeriod._meta.table, org_id)
        # The ledger's held instant: what is replaced is read at the same
        # instant the hand-off happens.
        now = await SubscriptionPeriod.held_now({"org_id": org_id}, db=db)
        previous = await current_subscription(org_id, db, at=now)
        new_state = state
        if new_state is None:
            new_state = (
                previous.state if previous is not None else SubscriptionState.ACTIVE
            )
        end = valid_until
        if end is ...:
            end = previous.valid_until if previous is not None else None
        _refuse_endless_trial(new_state, end)
        # The ledger key's lock is the one taken above, so the hand-off runs
        # under it rather than taking it twice more.
        period = await SubscriptionPeriod.replace_held(
            {"org_id": org_id},
            now=now,
            valid_until=end,
            by=by,
            reason=reason,
            db=db,
            plan=plan.name,
            state=new_state,
            seats=seat_count,
            external_ref=(
                external_ref
                if external_ref is not None
                else previous.external_ref
                if previous is not None
                else ""
            ),
        )
        # A period naming a plan the registry no longer declares releases
        # nothing: nothing can say what it used to cap.
        outgoing = (
            registry.get(previous.plan)
            if previous is not None and previous.plan in registry
            else None
        )
        await _project_quotas(
            org_id, plan, outgoing, registry.default_plan, end, engine, db
        )
        _announce(db, org_id, plan, period)
    return period


async def set_subscription_state(
    org_id: int,
    state: SubscriptionState,
    *,
    valid_until: datetime | None | EllipsisType = ...,
    external_ref: str | None = None,
    by: int | None = None,
    reason: str = "",
    db=None,
) -> SubscriptionPeriod:
    """Move an organization's subscription to ``state`` from now. The lifecycle writer.

    The seam a payment adapter binds to: a trial starting, a payment failing
    into dunning, a recovery back to ``ACTIVE``. The period holding now is
    closed at this instant and the next opened with the same plan and seats in
    the new state; ``valid_until`` gives the new period its end (default: the
    end the replaced period had), and a ``TRIALING`` period must have one. What
    the provider calls the subscription goes in ``external_ref``, which the
    framework stores and never interprets. A cancellation is not a state:
    :func:`cancel_subscription` closes the period.

    The metered caps are NOT re-projected: a de-entitling state leaves the
    caps where they are and :func:`current_plan` stops returning the plan, so
    usage is still counted and the organization simply acts under the default
    plan — dropping the caps would hand a delinquent account unlimited usage.
    What moves is their boundary: the caps give way to the default plan's at
    the new period's end, the instant no period holds any more.

    Announced after the transaction commits.

    Raises:
        LookupError: no period holds now — bind a plan with :func:`set_plan`.
    """
    if not isinstance(state, SubscriptionState):
        raise TypeError(
            f"state must be a SubscriptionState, got {type(state).__name__}; "
            f"the states are {', '.join(s.name for s in SubscriptionState)} "
            f"(a cancellation is cancel_subscription)"
        )
    db = db if db is not None else SubscriptionPeriod.objects._get_db(for_write=True)
    async with db.transaction():
        await locked_key(db, SubscriptionPeriod._meta.table, org_id)
        now = await SubscriptionPeriod.held_now({"org_id": org_id}, db=db)
        previous = await current_subscription(org_id, db, at=now)
        if previous is None:
            raise LookupError(
                f"organization {org_id} has no subscription period holding to "
                f"move to {state.value!r}; bind a plan with set_plan first."
            )
        end = previous.valid_until if valid_until is ... else valid_until
        _refuse_endless_trial(state, end)
        period = await SubscriptionPeriod.replace_held(
            {"org_id": org_id},
            now=now,
            valid_until=end,
            by=by,
            reason=reason,
            db=db,
            plan=previous.plan,
            state=state,
            seats=previous.seats,
            external_ref=(
                external_ref if external_ref is not None else previous.external_ref
            ),
        )
        # The caps stay; the instant they give way to the default plan's is
        # the new period's end.
        await move_quota_boundary(org_account(org_id), end, db=db)
        _announce(db, org_id, None, period)
    return period


async def cancel_subscription(
    org_id: int,
    *,
    at: datetime | None = None,
    by: int | None = None,
    reason: str = "",
    db=None,
) -> SubscriptionPeriod | None:
    """End the organization's subscription: close the period holding at ``at``.

    From ``at`` (default now) no period holds and the organization acts under
    the default plan; the closed period keeps its plan, its state, when it was
    ended, by whom and why. Returns the closed period, or None when nothing
    held — a cancellation that finds nothing to cancel changes nothing and
    announces nothing. The metered caps give way to the default plan's at
    ``at`` — the instant the organization starts acting under it — on the
    quota rows :func:`set_plan` projected, by moving their boundary.
    """
    db = db if db is not None else SubscriptionPeriod.objects._get_db(for_write=True)
    async with db.transaction():
        closed = await SubscriptionPeriod.close(
            {"org_id": org_id}, at=at, by=by, reason=reason, db=db
        )
        if closed is not None:
            await move_quota_boundary(org_account(org_id), closed.valid_until, db=db)
            _announce(db, org_id, None, closed)
    return closed


def _refuse_endless_trial(state: SubscriptionState, end: datetime | None) -> None:
    """A trial ends: a ``TRIALING`` period needs a ``valid_until``."""
    if state is SubscriptionState.TRIALING and end is None:
        raise ValueError(
            "a TRIALING period must end: give valid_until (start_trial takes "
            "the trial's length)"
        )


async def start_trial(
    org_id: int,
    plan_name: str,
    registry: PlanRegistry,
    *,
    length: timedelta,
    engine: MeterEngine | None,
    seats: int | None = None,
    by: int | None = None,
    reason: str = "",
    db=None,
) -> SubscriptionPeriod:
    """Put ``org_id`` on ``plan_name`` as a trial that ends ``length`` from now.

    A ``TRIALING`` period with its end on it: until then the organization acts
    under the plan; at that instant no period holds and it is on the default
    plan — no job, no state flip, in every process at the same moment.
    Converting before the end is :func:`set_subscription_state` (``ACTIVE``,
    with the paid period's end) or :func:`set_plan`; after it, a new
    :func:`set_plan`.
    """
    if length <= timedelta(0):
        raise ValueError(f"a trial's length must be positive, got {length!r}")
    return await set_plan(
        org_id,
        plan_name,
        registry,
        engine=engine,
        seats=seats,
        state=SubscriptionState.TRIALING,
        valid_until=utc_now() + length,
        by=by,
        reason=reason,
        db=db,
    )


def add_month(moment: datetime) -> datetime:
    """One calendar month after ``moment``, clamped to the target month's length.

    A billing period is a calendar month, not 30 days: a subscription opened on
    the 31st ends on the 30th (or the 28th/29th) rather than drifting a day
    earlier every month. This is the only place the layer does calendar
    arithmetic.
    """
    year = moment.year + (moment.month // 12)
    month = moment.month % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


#: What a projected cap is when no plan declares it: no cap at all.
_NO_CAP = (float("inf"), "warn")


def _cap(limit: Limit) -> tuple[float, str]:
    """A declared limit as the (value, action) its quota row holds."""
    value = float("inf") if limit.value == UNLIMITED else float(limit.value)
    return value, limit.quota_action


async def _project_quotas(
    org_id: int,
    plan: Plan,
    outgoing: Plan | None,
    fallback: Plan,
    until: datetime | None,
    engine: MeterEngine | None,
    db,
) -> None:
    """Write the plan's metered caps onto the organization's meter account,
    on ``db`` — the transaction the plan binding itself runs in.

    Each quota row holds the plan's cap until ``until`` — the end of the
    period being opened — and names ``fallback``'s (the registry's default
    plan) for afterwards: at that instant no period holds and the organization
    acts under the default plan, so its caps are the ones metering enforces,
    from the same row, with no job and no per-request read of the ledger.
    ``until=None`` holds the plan's cap until the next binding; the fallback
    pair is written all the same, so a later change to the period's end
    (:func:`set_subscription_state`, :func:`cancel_subscription`) only moves
    the boundary (:func:`~hyperdjango.metering.move_quota_boundary`).

    The rows written are every cap the plan declares, every cap the outgoing
    plan declared and this one does not (released: no cap now), and every cap
    the fallback declares (no cap now unless the plan declares it, the
    fallback's after the boundary).
    """
    metered = plan.metered_limits
    released = _released_limits(outgoing, metered)
    after = fallback.metered_limits
    if not metered and not released and not after:
        return
    if engine is None:
        # A binding with no engine projects nothing — a deployment that meters
        # nothing — unless the plan itself declares a cap, which would then be
        # silently unenforced.
        if metered:
            raise ValueError(
                f"plan {plan.name!r} declares metered limits "
                f"{[limit.feature for limit in metered]} but no MeterEngine was "
                f"given; the caps would be unenforced"
            )
        return

    # One row per (meter, dimension, period): the cap now and the cap after.
    now_caps: dict[tuple[str, str, str], tuple[Limit, tuple[float, str]]] = {}
    for limit in released:
        now_caps[_limit_key(limit)] = (limit, _NO_CAP)
    for limit in metered:
        now_caps[_limit_key(limit)] = (limit, _cap(limit))
    after_caps = {_limit_key(limit): (limit, _cap(limit)) for limit in after}
    for key, (limit, _after) in after_caps.items():
        now_caps.setdefault(key, (limit, _NO_CAP))

    account = org_account(org_id)
    for key, (limit, (value, action)) in now_caps.items():
        next_value, next_action = after_caps[key][1] if key in after_caps else _NO_CAP
        await _set_quota(
            engine,
            account,
            plan,
            limit,
            value,
            action,
            db,
            until=until,
            next_value=next_value,
            next_action=next_action,
        )


def _limit_key(limit: Limit) -> tuple[str, str, str]:
    """What metering addresses a quota by."""
    return (limit.meter, limit.dimension, limit.period)


async def _set_quota(
    engine: MeterEngine,
    account: str,
    plan: Plan,
    limit: Limit,
    value: float,
    action: str,
    db,
    *,
    until: datetime | None,
    next_value: float,
    next_action: str,
) -> None:
    """Project one cap, translating an undeclared meter into a clear failure.

    A plan naming a meter nothing declared is a configuration error, not a
    condition to paper over: defining the meter here would invent dimensions
    the application never chose, and silently skipping the cap would leave it
    unenforced. So the engine's bare "Meter not found" is re-raised as the
    question the caller actually has to answer — which plan, which meter, and
    what declares it.
    """
    try:
        written = await engine.set_quota(
            account,
            limit.meter,
            limit.dimension,
            limit.period,
            value,
            action=action,
            valid_until=until,
            next_limit_value=next_value,
            next_action=next_action,
            db=db,
            source=QuotaSource.PLAN,
        )
    except ValueError as exc:
        # The engine raises ValueError for an unknown meter AND for other
        # rejections; only the unknown-meter case has this answer, so anything
        # else propagates untouched.
        if not str(exc).startswith("Meter not found"):
            raise
        raise ValueError(
            f"plan {plan.name!r} caps {limit.feature!r} against meter "
            f"{limit.meter!r}, which is not defined. Define it before binding "
            f"the plan — the organization layer's own meters come from "
            f"hyperdjango.orgs.metering.ensure_org_meters(engine), an "
            f"application's own from engine.define_meter(...)."
        ) from exc
    if not written:
        # The application set this cap itself; the plan does not rewrite it.
        # Said here, where the binding that would have changed it runs, and
        # listed by the doctor (orgs/app_quotas) for as long as it holds.
        logger.warning(
            "plan {plan} left the application's quota on {account} "
            "{meter}/{dimension}/{period} as it is: an application-set cap "
            "outranks a plan's",
            plan=plan.name,
            account=account,
            meter=limit.meter,
            dimension=limit.dimension,
            period=limit.period,
        )


def _released_limits(
    outgoing: Plan | None, metered: tuple[Limit, ...]
) -> tuple[Limit, ...]:
    """Caps the outgoing plan projected that the incoming plan does not."""
    if outgoing is None:
        return ()
    incoming = {(limit.meter, limit.dimension, limit.period) for limit in metered}
    return tuple(
        limit
        for limit in outgoing.metered_limits
        if (limit.meter, limit.dimension, limit.period) not in incoming
    )


async def check_limit(
    org_id: int,
    feature: str,
    current: float,
    registry: PlanRegistry,
    db=None,
) -> tuple[bool, float, Enforcement]:
    """Check a non-metered cap against the value the caller already knows.

    Returns ``(allowed, remaining, enforcement)``:

    - a plan that declares no cap for ``feature`` is uncapped —
      ``(True, inf, WARN)``,
    - ``-1`` unlimited — ``(True, inf, enforcement)``,
    - ``0`` disabled — ``(False, 0, enforcement)``, the feature is off,
    - otherwise ``remaining = value - current`` and the call is allowed while
      headroom is left, or beyond it whenever enforcement is not ``REJECT``.

    Metered caps belong to metering: use ``MeterEngine.check_quota`` for those,
    which counts the whole organization subtree instead of trusting a number
    the caller passed in.
    """
    plan = await current_plan(org_id, registry, db=db)
    limit = plan.limit_for(feature)
    if limit is None:
        return True, float("inf"), Enforcement.WARN
    if limit.value == UNLIMITED:
        return True, float("inf"), limit.enforcement
    if limit.value == 0:
        return False, 0.0, limit.enforcement
    remaining = float(limit.value) - float(current)
    allowed = remaining > 0 or limit.enforcement is not Enforcement.REJECT
    return allowed, remaining, limit.enforcement


async def seats_available(
    org_id: int,
    registry: PlanRegistry,
    active_member_count: int,
    db=None,
) -> bool:
    """True when the organization may add one more active member.

    The seat count comes from the subscription row when the organization has an
    entitled one (a sales-agreed seat count overrides the plan's), otherwise
    from the plan. ``0`` seats is unlimited.
    """
    seats = await seat_count(org_id, registry, db=db)
    return seats == 0 or active_member_count < seats


async def seat_count(org_id: int, registry: PlanRegistry, db=None) -> int:
    """How many seats ``org_id`` has; ``0`` is unlimited.

    The subscription's seat count when the organization has an entitled one (a
    sales-agreed number overrides the plan's), otherwise the default plan's.
    """
    snapshot = await _snapshot(org_id, db=db)
    return snapshot.seats if snapshot.entitled else registry.default_plan.seats


# ── Rate tiers ────────────────────────────────────────────────────────────


def make_plan_tier_resolver(
    registry: PlanRegistry, db=None
) -> Callable[[object], Awaitable[str | None]]:
    """A ``tier_resolver`` that maps a request's organization to its plan tier.

    Returns None — meaning "I have no opinion, use your own resolution" — for a
    request with no organization, and for an organization whose plan declares no
    ``rate_tier``. The lookup is served from the plan cache, so the common path
    costs no query.
    """

    async def resolve(request) -> str | None:
        org_id = request_org_id(request)
        if org_id is None:
            return None
        plan = await current_plan(org_id, registry, db=db)
        return plan.rate_tier or None

    return resolve


# An entitlement check reads a cached snapshot and the plan it names on every
# request that declares one; both classes are reached per request, as are the
# front's entry and the registry the front compares against.
for _plan_class in (_SubSnapshot, Plan, Limit, PlanRegistry, _PlanFront, _FrontLedger):
    pin_class(_plan_class)

del _plan_class


__all__ = [
    "UNLIMITED",
    "Enforcement",
    "Limit",
    "Plan",
    "PlanRegistry",
    "add_month",
    "bind_plan_registry",
    "bound_plan_registry",
    "cached_plan",
    "cancel_subscription",
    "check_limit",
    "current_plan",
    "current_subscription",
    "invalidate_plan_cache",
    "make_plan_tier_resolver",
    "seat_count",
    "seats_available",
    "set_plan",
    "set_subscription_state",
    "start_trial",
    "subscription_changed",
    "subscription_history",
]
