"""Quota plans, scoped grants, and the one admission decision that reads them.

A **quota plan** (:class:`~services.marketplace.models.QuotaPlan`) is a named
set of limits — how many requests may be in flight at once, how many may be
accepted per minute and per day, how many tokens (declared input plus the most
output each may produce) per minute. A plan is append-only: a new set of
limits is a new plan.

A **grant** (:class:`~services.marketplace.models.QuotaGrant`) puts one plan in
force for one scope, for a span of time — a frozen interval ledger keyed by the
scope, so one grant at a time holds per scope and a new one replaces it from an
instant. A scope is always an organization's use of one quota pool (a
fulfillment mode's: priority draws from realtime, batch is its own), narrowed
by any of:

* ``key`` — one of the organization's API keys (the platform's
  :class:`~hyperdjango.orgs.keys.OrgAPIKey`, the sub-key of a workspace);
* ``listing`` — sales on one listing;
* ``offer`` — sales on one offer.

A **reservation** (:mod:`services.marketplace.capacity`) is paid concurrency:
seats of a deployment's declared capacity held by one organization on one
offer, whose seat count is the in-flight limit of that organization's sales on
that offer. Paid concurrency is a quota grant, not a token surcharge.

**Admission** (:func:`admit`) is one decision, inside the transaction that
inserts the accepted request(s). It collects every grant in force whose scope
covers the sale — and the sale's reservation — and reads each limit: in
flight is the scope's pending requests, a per-minute rate is the scope's
snapshots accepted inside the minute (at most the limit's worth of rows), and
a per-day count is the grant's :class:`~services.marketplace.models.QuotaMinute`
rows — at most 1,440 — plus the one partial minute read exactly from the
snapshots, so the day window costs the same at a million sales a day as at
ten.

**Locks.** Every admission into an organization's pool takes the pool's lock
SHARED and reads the grants under it; a grant being made takes it
EXCLUSIVELY, so the grant set an admission reads holds until it commits and a
new grant's day count (backfilled from the snapshots under the exclusive
lock) misses no sale in flight. Only a sale some bucket covers then takes the
pool's counting lock, exclusively, and holds it to COMMIT: two covered sales
cannot both see room for the last place, and the minute counts are written
only under it. A sale no grant covers never waits for another sale. The order
is always shared pool lock, then counting lock — never an upgrade of one lock
from shared to exclusive, which two transactions would deadlock on. The
snapshots stay the source of truth: the doctor's ``quota_pressure`` compares
each day count with them (:func:`counted_drift`).

The grants are walked leaf to root — a key's before the organization's, an
offer's before a listing's before the pool's — and the first limit the sale
would pass refuses it: :class:`QuotaExhausted`, a 429 whose ``errors.quota``
names that bucket (``key.realtime.max_in_flight`` while the organization still
has budget) and whose IETF ``RateLimit-Policy`` / ``RateLimit`` headers and
``Retry-After`` say which limit, how much is left and when it frees.

Why not the platform's rate limiter (:mod:`hyperdjango.ratelimit`,
``Require.rate``): its counters are incremented before the request is decided
and live beside the database, while a sale here is admitted or refused in the
same transaction that writes it, against every scope at once — a refusal must
spend nothing, and a request that completes or times out must free its place
without anyone decrementing anything. The grants are the source of truth and
the rows are the count; the platform's IETF header codec
(:mod:`hyperdjango.ratelimit_client`) formats the answer.

Usage:
    plan = await create_plan(PlanSpec("starter", max_in_flight=4), by=op, db=db)
    await grant_plan(GrantSpec(org_id, "starter", "realtime", key_id=kid), by=op, db=db)
    async with db.transaction():
        await admit(sale, requests=1, tokens=1_200, at=utc_now(), db=db)
"""

import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango import HTTPException
from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Count, F, Min, Q, Sum
from hyperdjango.ledger import insert_new_rows
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.orgs import Organization
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.query import QuerySet
from hyperdjango.ratelimit_client import (
    QuotaPolicy,
    ServiceLimit,
    refusal_headers,
)
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.market import MarketNotFound, fulfillment_mode
from services.marketplace.models import (
    PENDING_STATES,
    QUANTITY_MAX,
    FulfillmentMode,
    InferenceRequest,
    Listing,
    Offer,
    QuotaGrant,
    QuotaMinute,
    QuotaPlan,
    RequestSnapshot,
    RequestState,
    Reservation,
)
from services.marketplace.observability import (
    QUOTA_REFUSALS,
    QuotaLimit,
    QuotaScopeLabel,
)

_THIS = sys.modules[__name__]

LOCK_NAMESPACE = "mkt_quota_pool"
"""The name every admission into a pool locks SHARED, and a grant being made
into it exclusively, with the organization and pool."""

COUNT_NAMESPACE = "mkt_quota_count"
"""The name an admission some bucket covers locks exclusively, after the
pool's shared lock, with the organization and pool: the covered sales of one
pool are decided one at a time."""

ONE_MINUTE = timedelta(minutes=1)

MAX_PLAN_NAME = 64

NEAR_EXHAUSTION = 0.9
"""The share of a limit in use at which the doctor names a grant."""

_PENDING: tuple[RequestState, ...] = tuple(
    sorted(PENDING_STATES, key=lambda state: state.value)
)

WINDOWS: Mapping[QuotaLimit, timedelta] = frozendict(
    {
        QuotaLimit.REQUESTS_PER_MINUTE: timedelta(minutes=1),
        QuotaLimit.TOKENS_PER_MINUTE: timedelta(minutes=1),
        QuotaLimit.REQUESTS_PER_DAY: timedelta(days=1),
    }
)
"""The sliding window of each rate limit. ``max_in_flight`` has none: a place
frees when a request finishes, not at a clock time."""

LIMIT_ORDER: tuple[QuotaLimit, ...] = (
    QuotaLimit.MAX_IN_FLIGHT,
    QuotaLimit.REQUESTS_PER_MINUTE,
    QuotaLimit.TOKENS_PER_MINUTE,
    QuotaLimit.REQUESTS_PER_DAY,
)
"""The order one bucket's limits are read in."""


# ── Refusals ─────────────────────────────────────────────────────────────────


class QuotaRefused(ValueError):
    """A plan or a grant that cannot be made as stated."""


class PlanExists(ValueError):
    """A plan of that name exists already; a new set of limits is a new name."""


register_exception_status(QuotaRefused, 400, safe_detail=True)
register_exception_status(PlanExists, 409, safe_detail=True)


# ── Scopes and buckets ───────────────────────────────────────────────────────


class BucketSource(Enum):
    """Where a bucket's limits come from: an included grant, or a paid
    reservation's seats."""

    GRANT = "grant"
    RESERVATION = "reservation"


@dataclass(frozen=True, slots=True)
class Holding:
    """What an organization holds on one offer at an instant: its
    reservations in force there (``reservation_ids``, lowest first) and
    their seats summed — how many of its requests may be in flight on it."""

    offer_id: int
    seats: int
    reservation_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Sale:
    """What an admission is asked about: who pays, the key it came with (none
    for a session), the pool it draws from, the listing and offer it is sold
    on, and — for a mode that sells reserved capacity — what the
    organization holds on that offer."""

    org_id: int
    key_id: int | None
    pool: FulfillmentMode
    listing_id: int
    offer_id: int
    holding: Holding | None = None


@dataclass(frozen=True, slots=True)
class Scope:
    """An organization's use of one pool, narrowed by a key, a listing or an
    offer (``None`` = not narrowed)."""

    org_id: int
    pool_id: int
    key_id: int | None = None
    listing_id: int | None = None
    offer_id: int | None = None

    @property
    def principal(self) -> QuotaScopeLabel:
        """Whose budget it is: one key's, or the organization's."""
        return QuotaScopeLabel.KEY if self.key_id is not None else QuotaScopeLabel.ORG

    @property
    def qualifier(self) -> str:
        """What part of the pool it narrows to: an offer, a listing, or all."""
        if self.offer_id is not None:
            return "offer"
        if self.listing_id is not None:
            return "listing"
        return ""

    def covers(self, sale: Sale) -> bool:
        """Whether a sale falls inside this scope."""
        return (
            self.org_id == sale.org_id
            and self.pool_id == sale.pool.id
            and (self.key_id is None or self.key_id == sale.key_id)
            and (self.listing_id is None or self.listing_id == sale.listing_id)
            and (self.offer_id is None or self.offer_id == sale.offer_id)
        )

    @property
    def ledger_key(self) -> str:
        """The one text a grant's interval ledger holds one grant per."""

        def part(value: int | None) -> str:
            return "*" if value is None else str(value)

        return (
            f"organization {self.org_id} pool {self.pool_id} key {part(self.key_id)}"
            f" listing {part(self.listing_id)} offer {part(self.offer_id)}"
        )


@dataclass(frozen=True, slots=True)
class Bucket:
    """One budget a sale is checked against: a scope, its limits and where
    they come from."""

    scope: Scope
    limits: tuple[tuple[QuotaLimit, int], ...]
    source: BucketSource
    source_id: int

    @property
    def label(self) -> QuotaScopeLabel:
        """The scope label the refusal counter carries."""
        return (
            QuotaScopeLabel.RESERVATION
            if self.source is BucketSource.RESERVATION
            else self.scope.principal
        )

    @property
    def rank(self) -> tuple[bool, bool, bool, bool]:
        """How specific it is: a key's before the organization's, then an
        offer's before a listing's before the whole pool's (a reservation is
        an organization's on one offer). Larger is more specific."""
        s = self.scope
        return (
            s.key_id is not None,
            s.offer_id is not None,
            s.listing_id is not None,
            self.source is BucketSource.RESERVATION,
        )

    def reason(self, pool: FulfillmentMode, limit: QuotaLimit) -> str:
        """The 429 reason code of this bucket's ``limit``: who, what part of
        the pool, the pool, the limit — ``key.realtime.max_in_flight``,
        ``org.offer.realtime.tokens_per_minute``,
        ``reservation.reserved.max_in_flight``."""
        if self.source is BucketSource.RESERVATION:
            return f"reservation.{pool.code}.{limit.value}"
        parts = [self.scope.principal.value]
        if self.scope.qualifier:
            parts.append(self.scope.qualifier)
        return ".".join([*parts, pool.code, limit.value])


def plan_limits(plan: QuotaPlan) -> tuple[tuple[QuotaLimit, int], ...]:
    """A plan's limits that are set, in :data:`LIMIT_ORDER`."""
    values: dict[QuotaLimit, int | None] = {
        QuotaLimit.MAX_IN_FLIGHT: plan.max_in_flight,
        QuotaLimit.REQUESTS_PER_MINUTE: plan.requests_per_minute,
        QuotaLimit.TOKENS_PER_MINUTE: plan.tokens_per_minute,
        QuotaLimit.REQUESTS_PER_DAY: plan.requests_per_day,
    }
    return tuple(
        (limit, value) for limit in LIMIT_ORDER if (value := values[limit]) is not None
    )


def grant_scope(grant: QuotaGrant) -> Scope:
    return Scope(
        grant.org_id,
        grant.pool_mode_id,
        grant.key_id,
        grant.listing_id,
        grant.offer_id,
    )


# ── Reading a limit ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Reading:
    """One limit of one bucket as read at an instant: what it allows, what is
    in use, and in how many seconds the oldest use leaves its window (0 when
    it does not leave by the clock — a place in flight)."""

    bucket: Bucket
    limit: QuotaLimit
    allowed: int
    used: int
    reset_seconds: int

    @property
    def remaining(self) -> int:
        return max(0, self.allowed - self.used)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "limit": self.limit.value,
            "allowed": self.allowed,
            "used": self.used,
            "remaining": self.remaining,
        }


@dataclass(frozen=True, slots=True)
class _Window:
    requests: int
    tokens: int
    oldest: datetime | None


def _narrowed(qs: QuerySet, scope: Scope) -> QuerySet:
    if scope.key_id is not None:
        qs = qs.filter(key_id=scope.key_id)
    if scope.listing_id is not None:
        qs = qs.filter(listing_id=scope.listing_id)
    if scope.offer_id is not None:
        qs = qs.filter(offer_id=scope.offer_id)
    return qs


async def in_flight(scope: Scope, db: Database) -> int:
    """How many of the scope's requests are pending now."""
    qs = InferenceRequest.objects.using(db).filter(
        org_id=scope.org_id, pool_mode_id=scope.pool_id, state__in=list(_PENDING)
    )
    return await _narrowed(qs, scope).count()


async def pool_modes(pool_id: int, db: Database) -> list[int]:
    """The modes whose sales draw from pool ``pool_id``: itself and every mode
    that shares its quota."""
    sharing = (
        await FulfillmentMode.objects.using(db)
        .filter(shares_quota_with_id=pool_id)
        .values("id")
        .all()
    )
    return sorted({pool_id, *(row["id"] for row in sharing)})


async def _window(
    scope: Scope,
    modes: Sequence[int],
    since: datetime,
    db: Database,
    *,
    before: datetime | None = None,
) -> _Window:
    """The scope's sales accepted after ``since`` (and before ``before``, when
    given): how many, the tokens they charged, and the oldest."""
    qs = RequestSnapshot.objects.using(db).filter(
        org_id=scope.org_id, mode_id__in=list(modes), priced_at__gt=since
    )
    if before is not None:
        qs = qs.filter(priced_at__lt=before)
    row = await _narrowed(qs, scope).aggregate(
        n=Count("id"), tokens=Sum("quota_tokens"), oldest=Min("priced_at")
    )
    n = row.get("n")
    tokens = row.get("tokens")
    oldest = row.get("oldest")
    return _Window(
        int(n) if n is not None else 0,
        int(tokens) if tokens is not None else 0,
        oldest if isinstance(oldest, datetime) else None,
    )


def minute_of(at: datetime) -> datetime:
    """The clock minute ``at`` falls in: the key of its :class:`QuotaMinute`."""
    return utc_truncate(at, TruncUnit.MINUTE)


async def _counted_window(
    bucket: Bucket, modes: Sequence[int], since: datetime, db: Database
) -> _Window:
    """A grant's day window read from its minute counts: every whole minute
    after the one ``since`` falls in, summed from at most 1,440
    :class:`QuotaMinute` rows, plus the part of that first minute after
    ``since`` counted exactly from the snapshots (at most a minute of the
    scope's sales). The count is exact. The oldest use is the start of the
    earliest counted minute plus one minute when no sale of the first minute
    is in the window — never earlier than the true oldest use frees, so a
    Retry-After built on it is never too soon."""
    boundary = minute_of(since) + ONE_MINUTE
    whole = await (
        QuotaMinute.objects.using(db)
        .filter(grant_id=bucket.source_id, minute__gte=boundary, requests__gt=0)
        .aggregate(n=Sum("requests"), first=Min("minute"))
    )
    edge = await _window(bucket.scope, modes, since, db, before=boundary)
    counted = whole.get("n")
    first = whole.get("first")
    oldest = (
        edge.oldest
        if edge.oldest is not None
        else first + ONE_MINUTE
        if isinstance(first, datetime)
        else None
    )
    return _Window(
        edge.requests + (int(counted) if counted is not None else 0), 0, oldest
    )


def _counts_by_minute(bucket: Bucket) -> bool:
    """Whether a bucket's day window is kept as minute counts: a grant's whose
    plan sets ``requests_per_day``."""
    return bucket.source is BucketSource.GRANT and any(
        limit is QuotaLimit.REQUESTS_PER_DAY for limit, _ in bucket.limits
    )


class _Reader:
    """Reads the limits of one admission, each window at most once per
    scope."""

    def __init__(self, at: datetime, db: Database) -> None:
        self.at = at
        self.db = db
        self.modes: dict[int, list[int]] = {}
        self.windows: dict[tuple[Scope, timedelta], _Window] = {}

    async def read(self, bucket: Bucket, limit: QuotaLimit, allowed: int) -> Reading:
        scope = bucket.scope
        if limit is QuotaLimit.MAX_IN_FLIGHT:
            return Reading(bucket, limit, allowed, await in_flight(scope, self.db), 0)
        span = WINDOWS[limit]
        window = self.windows.get((scope, span))
        if window is None:
            modes = self.modes.get(scope.pool_id)
            if modes is None:
                modes = await pool_modes(scope.pool_id, self.db)
                self.modes[scope.pool_id] = modes
            if limit is QuotaLimit.REQUESTS_PER_DAY and _counts_by_minute(bucket):
                window = await _counted_window(bucket, modes, self.at - span, self.db)
            else:
                window = await _window(scope, modes, self.at - span, self.db)
            self.windows[(scope, span)] = window
        used = (
            window.tokens if limit is QuotaLimit.TOKENS_PER_MINUTE else window.requests
        )
        frees = span if window.oldest is None else window.oldest + span - self.at
        return Reading(
            bucket, limit, allowed, used, max(1, math.ceil(frees.total_seconds()))
        )


# ── The refusal ──────────────────────────────────────────────────────────────


class QuotaExhausted(HTTPException):
    """A sale that would pass a limit of a bucket covering it: 429.

    ``errors.quota`` is the bucket's reason code (the most specific bucket
    that is full — a sub-key's before its organization's); the headers are
    the IETF pair for that limit — ``RateLimit-Policy`` (the limit and its
    window) and ``RateLimit`` (what is left and when the oldest use frees) —
    and ``Retry-After``: the window's reset for a rate, one second for a
    place in flight (it frees when a request finishes, which no clock says).
    """

    def __init__(self, reason: str, reading: Reading, charge: int) -> None:
        self.reasons = [reason]
        self.reading = reading
        window = WINDOWS.get(reading.limit)
        unit = "tokens" if reading.limit is QuotaLimit.TOKENS_PER_MINUTE else "requests"
        headers = refusal_headers(
            QuotaPolicy(
                name=reason,
                quota=reading.allowed,
                window_seconds=0 if window is None else int(window.total_seconds()),
                quota_unit=unit,
            ),
            ServiceLimit(
                policy_name=reason,
                remaining=reading.remaining,
                reset=reading.reset_seconds,
            ),
            reading.reset_seconds,
        )
        # The base is named rather than reached through a zero-argument
        # super(): see HTTPException.
        HTTPException.__init__(
            self,
            429,
            f"quota {reason}: {reading.used} of {reading.allowed} "
            f"{unit if window is not None else 'in flight'} in use; {charge} more "
            "do not fit",
            headers,
            {"quota": [reason]},
        )


# ── Admission ────────────────────────────────────────────────────────────────


async def buckets_for(sale: Sale, at: datetime, db: Database) -> list[Bucket]:
    """Every bucket covering ``sale`` at ``at``, most specific first: the
    grants in force whose scope covers it, and its reservation."""
    grants = (
        await QuotaGrant.objects.using(db)
        .filter(org_id=sale.org_id, pool_mode_id=sale.pool.id)
        .current(at)
        .all()
    )
    covering = [g for g in grants if grant_scope(g).covers(sale)]
    plans: dict[int, QuotaPlan] = {}
    if covering:
        rows = (
            await QuotaPlan.objects.using(db)
            .filter(id__in=sorted({g.plan_id for g in covering}))
            .all()
        )
        plans = {p.id: p for p in rows}
    buckets = [
        Bucket(grant_scope(g), plan_limits(plans[g.plan_id]), BucketSource.GRANT, g.id)
        for g in covering
    ]
    if sale.holding is not None:
        held = sale.holding
        buckets.append(
            Bucket(
                Scope(sale.org_id, sale.pool.id, offer_id=held.offer_id),
                ((QuotaLimit.MAX_IN_FLIGHT, held.seats),),
                BucketSource.RESERVATION,
                held.reservation_ids[0],
            )
        )
    buckets.sort(key=lambda b: b.rank, reverse=True)
    return buckets


async def admit(
    sale: Sale, *, requests: int, tokens: int, at: datetime, db: Database
) -> tuple[Reading, ...]:
    """Admit ``requests`` new requests declaring ``tokens`` for ``sale``, or
    refuse (:class:`QuotaExhausted`, 429) at the most specific bucket that
    has no room. Called inside the transaction that inserts them; the locks
    are held until it ends, so the reads and the inserts are one decision
    across every process. The readings of every limit that admitted it.

    Two locks, in this order (module docstring, "Locks"): the pool's, SHARED
    — every admission into the pool holds it, and only a grant being made
    takes it exclusively, so the grants read under it are the ones in force
    until this commits; then, only when some bucket covers the sale, the
    pool's counting lock, exclusive — two covered sales cannot both see room
    for the last place. A sale no grant or reservation covers takes the
    shared lock alone and never waits for another sale."""
    await locked_key(db, LOCK_NAMESPACE, sale.org_id, sale.pool.id, shared=True)
    buckets = await buckets_for(sale, at, db)
    if not buckets:
        return ()
    await locked_key(db, COUNT_NAMESPACE, sale.org_id, sale.pool.id)
    reader = _Reader(at, db)
    readings: list[Reading] = []
    for bucket in buckets:
        for limit, allowed in bucket.limits:
            reading = await reader.read(bucket, limit, allowed)
            charge = tokens if limit is QuotaLimit.TOKENS_PER_MINUTE else requests
            if reading.used + charge > allowed:
                QUOTA_REFUSALS.inc_tuple((bucket.label.value, limit.value))
                raise QuotaExhausted(bucket.reason(sale.pool, limit), reading, charge)
            readings.append(reading)
    for bucket in buckets:
        if _counts_by_minute(bucket):
            await _count(bucket.source_id, minute_of(at), requests, db)
    return tuple(readings)


async def _count(grant_id: int, minute: datetime, requests: int, db: Database) -> None:
    """Add ``requests`` to one grant's count for one minute. The caller holds
    the pool's counting lock (or its exclusive pool lock), the only writers
    of a grant's minutes, so reading the minute and writing it back is never
    interleaved with another writer's."""
    row = (
        await QuotaMinute.objects.using(db)
        .filter(grant_id=grant_id, minute=minute)
        .first()
    )
    writes = authority_objects(QuotaMinute, _THIS).using(db)
    if row is None:
        await writes.bulk_create(
            [QuotaMinute(grant_id=grant_id, minute=minute, requests=requests)]
        )
    else:
        await writes.filter(id=row.id).update(requests=F("requests") + requests)


BACKFILL_PAGE = 10_000
"""How many snapshots one page of a new grant's day count reads."""


async def _backfill_day(grant: QuotaGrant, at: datetime, db: Database) -> int:
    """Count a new day-limited grant's scope's sales of the last day into its
    minutes, from the snapshots — keyset-paged, so memory is one page. Called
    under the pool's exclusive lock: every admission that could add a sale
    has committed or waits, so nothing is counted twice or missed. The number
    of sales counted."""
    scope = grant_scope(grant)
    modes = await pool_modes(scope.pool_id, db)
    since = at - WINDOWS[QuotaLimit.REQUESTS_PER_DAY]
    per_minute: dict[datetime, int] = {}
    after: tuple[datetime, int] | None = None
    while True:
        qs = _narrowed(
            RequestSnapshot.objects.using(db).filter(
                org_id=scope.org_id, mode_id__in=modes, priced_at__gt=since
            ),
            scope,
        )
        if after is not None:
            qs = qs.filter(
                Q(priced_at__gt=after[0]) | Q(priced_at=after[0], id__gt=after[1])
            )
        page = (
            await qs.order_by("priced_at", "id")
            .limit(BACKFILL_PAGE)
            .values("id", "priced_at")
            .all()
        )
        for row in page:
            minute = minute_of(row["priced_at"])
            per_minute[minute] = per_minute.get(minute, 0) + 1
        if len(page) < BACKFILL_PAGE:
            break
        after = (page[-1]["priced_at"], page[-1]["id"])
    if per_minute:
        await (
            authority_objects(QuotaMinute, _THIS)
            .using(db)
            .bulk_create(
                [
                    QuotaMinute(grant_id=grant.id, minute=minute, requests=n)
                    for minute, n in sorted(per_minute.items())
                ]
            )
        )
    return sum(per_minute.values())


MINUTES_KEPT = timedelta(days=2)
"""How long a grant's minute counts are kept: a day window reads the last
day's, and one more day of slack lets a slow tick never prune a minute still
read."""


async def prune_quota_minutes(at: datetime, db: Database) -> int:
    """Delete every grant's minute counts older than :data:`MINUTES_KEPT` —
    no day window reads them again. The number deleted."""
    return await (
        authority_objects(QuotaMinute, _THIS)
        .using(db)
        .filter(minute__lt=at - MINUTES_KEPT)
        .delete()
    )


async def counted_drift(
    views: Sequence[GrantView], at: datetime, db: Database
) -> list[str]:
    """Every day-limited grant among ``views`` whose minute counts disagree
    with its snapshots — the doctor's reconciliation of the projection
    against the rows it projects. One snapshot read per such grant."""
    found: list[str] = []
    for view in views:
        for reading in view.readings:
            if reading.limit is not QuotaLimit.REQUESTS_PER_DAY:
                continue
            if not _counts_by_minute(reading.bucket):
                continue
            modes = await pool_modes(view.scope.pool_id, db)
            straight = await _window(
                view.scope,
                modes,
                at - WINDOWS[QuotaLimit.REQUESTS_PER_DAY],
                db,
            )
            if straight.requests != reading.used:
                found.append(
                    f"grant {view.grant.id}: {reading.used} counted, "
                    f"{straight.requests} sold in the day"
                )
    return found


async def pool_of(mode: FulfillmentMode, db: Database) -> FulfillmentMode:
    """The mode whose quota pool ``mode`` draws from: the one its
    ``shares_quota_with`` names, else itself."""
    if mode.shares_quota_with_id is None:
        return mode
    pool = (
        await FulfillmentMode.objects.using(db)
        .filter(id=mode.shares_quota_with_id)
        .first()
    )
    if pool is None:
        raise MarketNotFound(
            f"mode {mode.code}'s quota pool {mode.shares_quota_with_id} is gone"
        )
    return pool


async def reservations_in_force(
    org_id: int, offer_ids: Sequence[int], at: datetime, db: Database
) -> dict[int, Holding]:
    """What ``org_id`` holds at ``at`` on each of ``offer_ids`` where it
    holds anything: its reservations in force there, their seats summed."""
    if not offer_ids:
        return {}
    rows = (
        await Reservation.objects.using(db)
        .filter(org_id=org_id, offer_id__in=sorted(set(offer_ids)))
        .current(at)
        .order_by("id")
        .all()
    )
    by_offer: dict[int, list[Reservation]] = {}
    for row in rows:
        by_offer.setdefault(row.offer_id, []).append(row)
    return {
        offer_id: Holding(
            offer_id, sum(r.seats for r in held), tuple(r.id for r in held)
        )
        for offer_id, held in by_offer.items()
    }


# ── Plans and grants: the operator's verbs ───────────────────────────────────


@dataclass(frozen=True, slots=True)
class PlanSpec:
    """A plan as the operator states it: a name and at least one limit."""

    name: str
    max_in_flight: int | None = None
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    requests_per_day: int | None = None


async def create_plan(spec: PlanSpec, *, by: int | None, db: Database) -> QuotaPlan:
    """Make a named plan (the operator's). Refused when it names no limit or
    a limit outside ``[0, QUANTITY_MAX]`` (400), or when the name is taken
    (409 — a plan's limits never change under the grants that name it)."""
    if not 0 < len(spec.name) <= MAX_PLAN_NAME:
        raise QuotaRefused(f"a plan's name is 1 to {MAX_PLAN_NAME} characters")
    limits = {
        "max_in_flight": spec.max_in_flight,
        "requests_per_minute": spec.requests_per_minute,
        "tokens_per_minute": spec.tokens_per_minute,
        "requests_per_day": spec.requests_per_day,
    }
    if all(value is None for value in limits.values()):
        raise QuotaRefused("a plan sets at least one limit")
    for label, value in limits.items():
        if value is not None and not 0 <= value <= QUANTITY_MAX:
            raise QuotaRefused(f"{label} is a count from 0 to {QUANTITY_MAX}")
    written = await insert_new_rows(
        QuotaPlan,
        [QuotaPlan(name=spec.name, created_by=by, **limits)],
        conflict=("name",),
        db=db,
    )
    if not written:
        raise PlanExists(
            f"plan {spec.name!r} exists already; a plan's limits never change — "
            "name the new set of limits"
        )
    logger.info(
        "marketplace: quota plan {name} made by {by}: {limits}",
        name=spec.name,
        by=by,
        limits={k: v for k, v in limits.items() if v is not None},
    )
    return written[0]


async def plan_named(name: str, db: Database) -> QuotaPlan:
    plan = await QuotaPlan.objects.using(db).filter(name=name).first()
    if plan is None:
        raise MarketNotFound(f"quota plan {name!r} does not exist")
    return plan


@dataclass(frozen=True, slots=True)
class GrantSpec:
    """A grant as the operator states it: the organization, the plan, a mode
    (the grant is for the pool it draws from) and the narrowing, if any."""

    org_id: int
    plan: str
    mode: str
    key_id: int | None = None
    listing_id: int | None = None
    offer_id: int | None = None


async def grant_plan(spec: GrantSpec, *, by: int | None, db: Database) -> QuotaGrant:
    """Put ``spec.plan`` in force for its scope from now — the operator's
    verb. The grant in force for the same scope, if any, ends where this one
    begins; requests already in flight stay, and a smaller limit only refuses
    new ones until enough finish. Refused (404) for an organization, plan,
    mode, key, listing or offer that does not exist, and (400) for a key that
    is not the organization's or an offer not on the listing named."""
    if await Organization.objects.using(db).filter(id=spec.org_id).first() is None:
        raise MarketNotFound(f"organization {spec.org_id} does not exist")
    plan = await plan_named(spec.plan, db)
    pool = await pool_of(await fulfillment_mode(spec.mode, db), db)
    if spec.key_id is not None:
        key = await OrgAPIKey.objects.using(db).filter(id=spec.key_id).first()
        if key is None:
            raise MarketNotFound(f"key {spec.key_id} does not exist")
        if key.org_id != spec.org_id:
            raise QuotaRefused(
                f"key {spec.key_id} is not one of organization {spec.org_id}'s"
            )
    if spec.listing_id is not None:
        if await Listing.objects.using(db).filter(id=spec.listing_id).first() is None:
            raise MarketNotFound(f"listing {spec.listing_id} does not exist")
    if spec.offer_id is not None:
        offer = await Offer.objects.using(db).filter(id=spec.offer_id).first()
        if offer is None:
            raise MarketNotFound(f"offer {spec.offer_id} does not exist")
        if spec.listing_id is not None and offer.listing_id != spec.listing_id:
            raise QuotaRefused(
                f"offer {spec.offer_id} is not on listing {spec.listing_id}"
            )
    scope = Scope(spec.org_id, pool.id, spec.key_id, spec.listing_id, spec.offer_id)
    async with db.transaction():
        # Exclusive: every admission into the pool holds this lock shared, so
        # each one in flight has committed before the grant exists, and none
        # after reads the grants until it has — its day count below misses
        # no sale and counts none twice.
        await locked_key(db, LOCK_NAMESPACE, spec.org_id, pool.id)
        # The service's clock, the one every snapshot's priced_at was read on.
        at = utc_now()
        grant = await QuotaGrant.replace(
            {"scope": scope.ledger_key},
            valid_until=None,
            by=by,
            reason="superseded",
            db=db,
            plan_id=plan.id,
            org_id=spec.org_id,
            pool_mode_id=pool.id,
            key_id=spec.key_id,
            listing_id=spec.listing_id,
            offer_id=spec.offer_id,
            granted_by=by,
        )
        if plan.requests_per_day is not None:
            await _backfill_day(grant, at, db)
    logger.info(
        "marketplace: plan {plan} in force for {scope} (granted by {by})",
        plan=plan.name,
        scope=scope.ledger_key,
        by=by,
    )
    return grant


async def end_grant(
    grant_id: int, *, by: int | None, reason: str, db: Database
) -> QuotaGrant:
    """End grant ``grant_id`` now — the operator's verb; the grant as it now
    stands.

    The end is the interval ledger's ``close`` of the grant's scope, under the
    pool's lock taken EXCLUSIVELY (as :func:`grant_plan` takes it): every
    admission in flight has committed before the grant ends, and every one
    after reads the grants without it. From then no grant of that scope
    limits it — no grant is no limit — so an operator who means "this
    organization may buy nothing" puts a plan of zeros in force
    (:func:`grant_plan`); ending a grant takes its limits away. The history
    stays on the ledger. 404 for a grant that does not exist; 400 for one not
    in force now (ended already, or replaced)."""
    grant = await QuotaGrant.objects.using(db).filter(id=grant_id).first()
    if grant is None:
        raise MarketNotFound(f"grant {grant_id} does not exist")
    async with db.transaction():
        await locked_key(db, LOCK_NAMESPACE, grant.org_id, grant.pool_mode_id)
        holding = (
            await QuotaGrant.objects.using(db)
            .filter(scope=grant.scope)
            .current(utc_now())
            .first()
        )
        if holding is None or holding.id != grant.id:
            raise QuotaRefused(f"grant {grant_id} is not in force now")
        ended = await QuotaGrant.close(
            {"scope": grant.scope}, by=by, reason=reason, db=db
        )
        if ended is None:
            raise QuotaRefused(f"grant {grant_id} is not in force now")
    logger.info(
        "marketplace: grant {grant} for {scope} ended (by {by}): {reason}",
        grant=grant.id,
        scope=grant.scope,
        by=by,
        reason=reason,
    )
    return ended


# ── What an organization (and the doctor) reads ──────────────────────────────


@dataclass(frozen=True, slots=True)
class GrantView:
    """A grant in force, its plan, and each of its limits as read now."""

    grant: QuotaGrant
    plan: QuotaPlan
    pool: FulfillmentMode
    readings: tuple[Reading, ...]

    @property
    def scope(self) -> Scope:
        return grant_scope(self.grant)

    def to_json(self) -> dict[str, JSONValue]:
        scope = self.scope
        return {
            "id": self.grant.id,
            "plan": self.plan.name,
            "pool": self.pool.code,
            "scope": scope.principal.value
            + (f".{scope.qualifier}" if scope.qualifier else ""),
            "key_id": scope.key_id,
            "listing_id": scope.listing_id,
            "offer_id": scope.offer_id,
            "valid_from": self.grant.valid_from.isoformat(),
            "limits": [r.to_json() for r in self.readings],
        }


async def grant_views(
    at: datetime, db: Database, org_id: int | None = None
) -> list[GrantView]:
    """The grants in force at ``at`` (one organization's, or every one), each
    limit read as :func:`admit` would read it."""
    qs = QuotaGrant.objects.using(db).current(at)
    if org_id is not None:
        qs = qs.filter(org_id=org_id)
    grants = await qs.order_by("id").all()
    if not grants:
        return []
    plans = {
        p.id: p
        for p in await QuotaPlan.objects.using(db)
        .filter(id__in=sorted({g.plan_id for g in grants}))
        .all()
    }
    modes = {
        m.id: m
        for m in await FulfillmentMode.objects.using(db)
        .filter(id__in=sorted({g.pool_mode_id for g in grants}))
        .all()
    }
    reader = _Reader(at, db)
    views: list[GrantView] = []
    for grant in grants:
        plan = plans[grant.plan_id]
        bucket = Bucket(
            grant_scope(grant), plan_limits(plan), BucketSource.GRANT, grant.id
        )
        readings = tuple(
            [
                await reader.read(bucket, limit, allowed)
                for limit, allowed in bucket.limits
            ]
        )
        views.append(GrantView(grant, plan, modes[grant.pool_mode_id], readings))
    return views


@dataclass(frozen=True, slots=True)
class PoolUsage:
    """One pool as an organization sees it: the organization-wide
    ``max_in_flight`` in force (``None`` = none) and how much of the pool it
    holds in flight now."""

    pool: FulfillmentMode
    max_in_flight: int | None
    in_flight: int

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "pool": self.pool.code,
            "max_in_flight": self.max_in_flight,
            "in_flight": self.in_flight,
        }


async def pool_usage(
    org_id: int, views: Sequence[GrantView], db: Database
) -> list[PoolUsage]:
    """Every pool of the catalog (a mode that shares no other's), with
    ``org_id``'s organization-wide in-flight limit among ``views`` and its
    pending count in it."""
    modes = await FulfillmentMode.objects.using(db).order_by("id").all()
    whole: dict[int, int] = {}
    for view in views:
        s = view.scope
        if s.key_id is None and s.listing_id is None and s.offer_id is None:
            for limit, allowed in plan_limits(view.plan):
                if limit is QuotaLimit.MAX_IN_FLIGHT:
                    whole[s.pool_id] = allowed
    return [
        PoolUsage(
            pool,
            whole.get(pool.id),
            await in_flight(Scope(org_id, pool.id), db),
        )
        for pool in modes
        if pool.shares_quota_with_id is None
    ]


def near_exhaustion(views: Sequence[GrantView]) -> list[tuple[GrantView, Reading]]:
    """Every limit of ``views`` at or past :data:`NEAR_EXHAUSTION` of what it
    allows — what the doctor names."""
    return [
        (view, reading)
        for view in views
        for reading in view.readings
        if reading.allowed > 0 and reading.used >= NEAR_EXHAUSTION * reading.allowed
    ]
