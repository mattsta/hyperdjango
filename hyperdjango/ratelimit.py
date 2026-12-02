"""
Pluggable rate limiter with multi-server coordination.

Backends:
- InMemoryBackend: per-process dict (single server, fast)
- DatabaseBackend: PostgreSQL UNLOGGED table (multi-server coordination)

Key strategies for multi-tenant support:
- IP-based (default)
- User-based (authenticated users)
- Org-based (multi-tenant organizations)
- Custom key function
- Tier-based (per-group rate limits from RBAC)

Usage:
    # Single server (in-memory)
    app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))

    # Multi-server (PostgreSQL UNLOGGED)
    backend = DatabaseRateLimitBackend(db)
    await backend.ensure_table()
    app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, backend=backend))

    # Multi-tenant (per-org limits)
    app.use(RateLimitMiddleware(
        max_requests=1000, window_seconds=60,
        key_func=org_key,
        backend=backend,
    ))

    # Hierarchical limits
    app.use(RateLimitMiddleware(max_requests=10, window_seconds=1, key_func=ip_key))      # 10/sec per IP
    app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, key_func=user_key))  # 100/min per user
    app.use(RateLimitMiddleware(max_requests=5000, window_seconds=3600, key_func=org_key))# 5K/hr per org

    # Tiered rate limiting (per-group)
    tiers = {
        "free": {"max_requests": 100, "window": 60},
        "pro": {"max_requests": 1000, "window": 60},
        "enterprise": {"max_requests": 10000, "window": 60},
    }
    app.use(TieredRateLimitMiddleware(tiers=tiers, default_tier="free", db=db))

    # Per-action limits inside a route: the process's one configured limiter
    # (RATE_LIMIT_BACKEND), through the guard
    @guard(Require.authenticated(), Require.rate("comment", 10, window_seconds=60))
"""

import fnmatch
import math
import re
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar, Protocol

from hyperdjango.auth.permissions import register_session_invalidation_hook
from hyperdjango.auth.user import Group, UserGroup
from hyperdjango.cache import DEFAULT_REAP_INTERVAL_SECONDS, PeriodicReap
from hyperdjango.conf import (
    get_setting,
    resolve_shard_count,
)
from hyperdjango.database import get_db, transaction_db
from hyperdjango.enums import StrEnum

if TYPE_CHECKING:
    from hyperdjango.database import Database
from hyperdjango.extensions import require_sync_callable
from hyperdjango.immortal import ProcessSlot, immortal
from hyperdjango.keybuilder import injective_join
from hyperdjango.locks import advisory_key_sql
from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Index, Model
from hyperdjango.models import Field as ModelField
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.ratelimit_client import (
    RETRY_AFTER,
    QuotaPolicy,
    ServiceLimit,
    format_ratelimit,
    format_ratelimit_policy,
    format_sf_string,
    merge_ratelimit_headers,
    retry_after_value,
)
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.retention import Retention, expire
from hyperdjango.security import SecurityEvent as _SecurityEvent
from hyperdjango.security import get_security_log as _get_security_log
from hyperdjango.signals import post_delete, post_save
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import request_org_id
from hyperdjango.ttlcache import TTLCache

# Rate-limit denials, labeled by backend kind (a small, bounded label set — the
# per-key detail lives in SecurityLog, not the metric). One process-wide series.
_rate_limit_hits_total = _tel_metrics.CounterVec(
    "hyperdjango_rate_limit_hits_total",
    "Rate-limit denials by middleware backend.",
    label_names=("backend",),
)

# Sentinel for RateLimitMiddleware fields that were NOT explicitly supplied by
# the caller. A plain int default cannot distinguish "caller passed 100" from
# "used the default", which would make an explicit argument indistinguishable
# from the fallback. With this sentinel __post_init__ can honor the precedence
# explicit arg > setting > module constant.
_UNSET: int = immortal(object())  # type: ignore[assignment]

# LOAD_TEST rate-limit bypass is announced exactly once per process (a benign
# double-log under free-threading is acceptable — no correctness impact).
_load_test_bypass_logged = False


def _log_load_test_bypass_once() -> None:
    """Log the LOAD_TEST rate-limit bypass exactly once per process."""
    global _load_test_bypass_logged
    if not _load_test_bypass_logged:
        _load_test_bypass_logged = True
        logger.warning(
            "LOAD_TEST enabled (LOAD_TEST setting / HYPER_LOAD_TEST env) — "
            "rate limiting is BYPASSED; all requests are allowed."
        )


# ─── IETF RateLimit Headers (draft-ietf-httpapi-ratelimit-headers-10) ─────────
#
# Two Structured Fields headers:
#   RateLimit-Policy: "name";q=quota;w=window     (static policy definition)
#   RateLimit: "name";r=remaining;t=reset          (dynamic per-request status)
#
# Plus RFC 9457 Problem Details on 429 responses.


@dataclass(slots=True, frozen=True)
class RateLimit:
    """A request budget: at most ``max_requests`` in any ``window`` seconds.

    What a plan grants (``Plan.rate_limit``) and what a tiered limiter enforces
    for the tier that plan names. Both numbers are positive integers; anything
    else is refused here rather than turned into a limiter that admits nothing
    or everything.
    """

    max_requests: int
    window_seconds: int

    def __post_init__(self) -> None:
        for name, value in (
            ("max_requests", self.max_requests),
            ("window_seconds", self.window_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(
                    f"RateLimit.{name} must be a positive integer, got {value!r}"
                )

    def as_tier(self) -> dict[str, int]:
        """The tier entry a :class:`TieredRateLimitMiddleware` reads."""
        return {"max_requests": self.max_requests, "window": self.window_seconds}


class PlanRateLimits(Protocol):
    """What :meth:`TieredRateLimitMiddleware.from_plans` needs of a plan registry.

    The organizations layer's plan registry answers it; the limiter names the
    shape rather than importing that layer, which imports this module and
    which core modules name only at their declared touch points.
    """

    def rate_limits(self) -> dict[str, RateLimit]:
        """Each rate tier the plans name, with the budget it grants."""
        ...

    def default_rate_tier(self) -> str:
        """The tier of the plan an organization acts under by default."""
        ...

    def rate_tier_resolver(self) -> Callable[[Request], Awaitable[str | None]]:
        """The resolver mapping a request's organization to its plan's tier."""
        ...


# RFC 9457 Problem Types for rate limiting
#: One rate-limit key's transaction-scoped lock, in the session's schema (see
#: hyperdjango.locks): the counts it serialises live in this schema's table.
_KEY_LOCK_SQL = f"SELECT pg_advisory_xact_lock({advisory_key_sql('$1')})"

_PROBLEM_TYPE_BASE = "https://iana.org/assignments/http-problem-types#"

PROBLEM_QUOTA_EXCEEDED = f"{_PROBLEM_TYPE_BASE}quota-exceeded"
PROBLEM_TEMPORARY_REDUCED = f"{_PROBLEM_TYPE_BASE}temporary-reduced-capacity"
PROBLEM_ABNORMAL_USAGE = f"{_PROBLEM_TYPE_BASE}abnormal-usage-detected"


def build_problem_detail(
    problem_type: str,
    title: str,
    status: int,
    detail: str,
    violated_policies: list[str],
) -> dict[str, str | int | list[str]]:
    """Build an RFC 9457 Problem Details JSON body."""
    return {
        "type": problem_type,
        "title": title,
        "status": status,
        "detail": detail,
        "violated-policies": violated_policies,
    }


def set_ratelimit_headers(
    response: Response,
    policies: list[QuotaPolicy],
    limits: list[ServiceLimit],
    *,
    include_ietf: bool = True,
    include_legacy: bool = True,
    tier_name: str = "",
    rule_name: str = "",
    cost: int = 0,
) -> None:
    """Set rate limit headers on a response (shared by all middlewares).

    A response that already names a limit — a ``QuotaExceeded`` refusal from
    the handler, or a limiter installed further in — keeps it: this limiter's
    policies are merged into the lists (:func:`merge_ratelimit_headers`)
    rather than written over them.
    """
    headers = response.headers
    if "ratelimit" in headers:
        merge_ratelimit_headers(
            headers,
            policies,
            limits,
            include_ietf=include_ietf,
            include_legacy=include_legacy,
        )
    else:
        if include_ietf:
            headers["ratelimit-policy"] = format_ratelimit_policy(policies)
            headers["ratelimit"] = format_ratelimit(limits)
        if include_legacy:
            if policies:
                headers["x-ratelimit-limit"] = str(policies[0].quota)
            if limits:
                headers["x-ratelimit-remaining"] = str(limits[0].remaining)
                if limits[0].reset > 0:
                    headers["x-ratelimit-reset"] = str(limits[0].reset)

    if include_legacy:
        if tier_name:
            response.headers["x-ratelimit-tier"] = tier_name
        if rule_name:
            response.headers["x-ratelimit-rule"] = rule_name
        if cost > 1:
            response.headers["x-ratelimit-cost"] = str(cost)


def build_429_response(
    policies: list[QuotaPolicy],
    limits: list[ServiceLimit],
    reset: int,
    *,
    include_ietf: bool = True,
    include_legacy: bool = True,
    include_problem_details: bool = True,
    tier_name: str = "",
    rule_name: str = "",
    cost: int = 0,
) -> Response:
    """Build a complete 429 response with IETF and/or legacy headers."""
    policy_names = [p.name for p in policies]

    if include_problem_details and include_ietf:
        body: dict[str, str | int | list[str]] = build_problem_detail(
            problem_type=PROBLEM_QUOTA_EXCEEDED,
            title="Rate limit exceeded",
            status=429,
            detail=f"Quota exceeded for polic{'y' if len(policy_names) == 1 else 'ies'} {', '.join(policy_names)}",
            violated_policies=policy_names,
        )
        body["retry_after"] = reset
        resp = Response.json(body, status=429)
        resp.headers["content-type"] = "application/problem+json"
    else:
        resp = Response.error(429, "Rate limit exceeded")

    resp.headers[RETRY_AFTER] = retry_after_value(reset)
    set_ratelimit_headers(
        resp,
        policies,
        limits,
        include_ietf=include_ietf,
        include_legacy=include_legacy,
        tier_name=tier_name,
        rule_name=rule_name,
        cost=cost,
    )
    return resp


# ─── Key Strategies ────────────────────────────────────────────────────────────


def ip_key(request) -> str:
    """Rate limit by client IP address (default)."""
    return f"ip:{request.client_ip}"


def user_key(request) -> str:
    """Rate limit by authenticated user, falling back to the caller's address.

    "Nobody is signed in" is ``is_authenticated`` being False, not the user
    attribute being None. Both anonymous shapes reach this: a request that
    never met an auth middleware carries None, and one that did carries
    :class:`~hyperdjango.auth.user.AnonymousUser`. Testing for None alone let
    the second shape fall through to a shared constant key, putting every
    anonymous caller in the process into ONE bucket that any single client
    could exhaust for all of them.
    """
    user = request.user
    if user is None or not user.is_authenticated:
        return ip_key(request)
    return f"user:{user.id or user.username}"


def org_key(request) -> str:
    """Rate limit by organization (multi-tenant).

    The organization comes from :func:`~hyperdjango.tenancy.request_org_id`,
    the one authority for it: an organization API key's principal, then the
    organization the request resolved to, then the session user's active one.
    Every step is state established by authentication — a claimed organization
    is verified against the caller's memberships before it becomes a context —
    so one caller cannot spend another organization's budget by claiming to be
    in it. Falls back to :func:`user_key` (and through it to :func:`ip_key`)
    when the request acts inside no organization.
    """
    org = request_org_id(request)
    if org is not None:
        return f"org:{org}"
    return user_key(request)


async def _resolved_tier(
    resolver: Callable | None,
    request,
    tiers: dict[str, dict[str, int]],
    default_tier: str,
) -> str | None:
    """The tier an external resolver claims for this request, or None.

    None means "no opinion": the caller falls through to its own group-based
    resolution. A non-None claim wins outright — including a claim naming a
    tier this limiter does not define, which resolves to ``default_tier``
    rather than silently falling back to the group tier, so a stale tier name
    cannot hand a caller someone else's limits.

    A resolver tier is deliberately never cached: it varies with the
    organization the request acts inside, while the per-user tier cache is
    keyed by user alone, so caching it there would leak one organization's
    limits into another organization's requests by the same user.
    """
    if resolver is None:
        return None
    tier = await resolver(request)
    if tier is None:
        return None
    return tier if tier in tiers else default_tier


def composite_key(*key_funcs: Callable) -> Callable:
    """Combine multiple key strategies into one.

    Joined injectively rather than with a bare ``":".join``. Every component
    embeds user-controlled text — ``user_key`` falls back to ``user.username``,
    and an org id is whatever the tenant column holds — so a plain join is not
    injective: distinct component lists collapse onto one string and two
    principals then share a single rate-limit bucket.
    """

    def key_func(request) -> str:
        return injective_join([fn(request) for fn in key_funcs])

    return key_func


def rule_bucket_key(identity: str, rule_id: int, tier_name: str) -> str:
    """Bucket key for one principal under one rule, or under its tier default.

    Joined injectively, not with an f-string. Both the identity and the tier
    name are text we do not control — the identity ends in a username or a
    tenant id (see ``user_key``/``org_key``), and the tier name comes from the
    group's tier column — so a plain ``f"{identity}:tier:{tier_name}"`` is not
    injective: identity ``"a"`` with tier ``"b:tier:c"`` and identity
    ``"a:tier:b"`` with tier ``"c"`` both produce ``"a:tier:b:tier:c"``, and
    those two principals then share one rate-limit counter. Length-prefixing
    each component makes an embedded separator data, never a boundary.
    """
    if rule_id:
        return injective_join([identity, "rule", str(rule_id)])
    return injective_join([identity, "tier", tier_name])


# ─── In-Memory Backend ────────────────────────────────────────────────────────


class InMemoryRateLimitBackend:
    """In-process windowed-token-bucket rate limiter.

    Fast, single-process only. State lost on restart.

    Algorithm — **windowed token bucket** (O(1) memory + O(1) time per check).
    Each key stores four numbers: the current token level, the last-refill
    timestamp, the current fixed-window index, and the number of units already
    admitted in that window. Two limits are enforced together:

    1. A hard per-window admission cap: no more than ``max_requests`` units are
       admitted within any single fixed window of ``window`` seconds. The count
       resets when the window rolls.
    2. A continuously-refilling token bucket (rate ``max_requests / window``,
       burst ``max_requests``) that smooths bursts *within* a window.

    A request for ``increment`` units is admitted only if BOTH the remaining
    window allowance (``max_requests - admitted_this_window``) AND the available
    tokens are ``>= increment``. This guarantees at most ``max_requests`` units
    per fixed window — closing the loophole where a plain token bucket admits up
    to ~2x the limit (an initially-full bucket *plus* a window's worth of
    continuous refill) — while keeping O(1) memory. It replaces the old limiter
    that stored EVERY request timestamp per key (O(n) memory + an O(n)
    list-slice per check) behind one global lock.

    Semantics vs. the old exact sliding window: identical per-window ceiling
    (never more than ``max_requests`` admissions per fixed window) and, after a
    full idle window, the allowance and bucket both reset so a caller that goes
    quiet for ``window`` seconds regains its full quota (matching the old
    "window expired" behaviour). The bound is per *fixed* window rather than an
    exact trailing sliding window; a burst straddling a boundary can therefore
    admit up to ``max_requests`` in each of the two adjacent windows, the same
    property as any fixed-window limiter.

    Thread-safe and *sharded*: buckets and locks are split across
    ``_NUM_SHARDS`` partitions keyed by ``hash(key)`` so unrelated keys never
    contend on one global lock.

    ``is_process_shared`` is False: the counters live in this process, so with
    several server processes each admits its own ``max_requests`` and the
    doctor refuses it (see :mod:`hyperdjango.process_scope`).
    """

    is_process_shared: bool = False

    def __init__(
        self,
        max_buckets: int | None = None,
        shards: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        # The clock windows and refill are measured on: a duration, so the
        # monotonic clock (the OS never steps it). A test holds a window still
        # by handing in a clock that reads a constant.
        self._clock: Callable[[], float] = clock
        if max_buckets is None:
            max_buckets = int(get_setting("RATELIMIT_MAX_BUCKETS") or 0)
        # Shard count is auto-tuned from THREAD_POOL_SIZE (see
        # conf.resolve_shard_count for the measurements behind the multiplier).
        # It is passed the bucket cap so a small cap can never be sliced into
        # shards too thin to hold anything.
        self._NUM_SHARDS = (
            shards if shards is not None else resolve_shard_count(max_buckets)
        )
        # Power of two, so the shard index is a mask instead of a modulo.
        self._shard_mask = self._NUM_SHARDS - 1
        # Each shard: {key: [tokens, last_refill, window_idx, admitted_in_window]}
        self._shards: list[dict[str, list[float]]] = [
            {} for _ in range(self._NUM_SHARDS)
        ]
        self._locks: list[threading.Lock] = [
            threading.Lock() for _ in range(self._NUM_SHARDS)
        ]
        self._is_async = False
        # Hard cap on total buckets, split evenly across shards. When a shard is
        # full a new key evicts the oldest one (see check_and_increment), so the
        # dict can never grow past ``_max_buckets * _NUM_SHARDS`` (<= configured
        # total) regardless of how many distinct keys arrive between cleanups.
        self._max_buckets = (
            max(1, max_buckets // self._NUM_SHARDS) if max_buckets > 0 else 0
        )

    def _shard_for(self, key: str) -> tuple[dict[str, list[float]], threading.Lock]:
        # `&` rather than `%`: the shard count is a power of two, and Python's
        # `&` on a negative hash still lands in [0, mask].
        idx = hash(key) & self._shard_mask
        return self._shards[idx], self._locks[idx]

    def check_and_increment(
        self, key: str, max_requests: int, window: int, increment: int = 1
    ) -> tuple[bool, int, int]:
        """Check rate limit and increment counter atomically.

        increment: how many units this request costs (default 1).
        Returns (allowed, remaining, reset_seconds).
        """
        now = self._clock()
        w = float(window) if window > 0 else 1.0
        refill_rate = max_requests / w  # tokens replenished per second
        win_idx = now // w  # current fixed-window index

        buckets, lock = self._shard_for(key)
        with lock:
            bucket = buckets.get(key)
            if bucket is None:
                # New key grows the shard. Enforce a hard per-shard cap so a
                # flood of distinct keys (even legitimate, un-spoofable peer IPs)
                # can never OOM the process between cleanup runs: when the shard
                # is full, evict the least-recently-refilled bucket first (LRU).
                max_buckets = self._max_buckets
                if max_buckets > 0 and len(buckets) >= max_buckets:
                    oldest_key = min(buckets, key=lambda k: buckets[k][1])
                    del buckets[oldest_key]
                tokens = float(max_requests)
                last = now
                cur_win = win_idx
                admitted = 0.0
            else:
                tokens, last, cur_win, admitted = bucket
                elapsed = now - last
                if elapsed > 0:
                    tokens = min(float(max_requests), tokens + elapsed * refill_rate)
                    last = now
                # Rolling into a new fixed window clears the admission counter.
                if win_idx != cur_win:
                    cur_win = win_idx
                    admitted = 0.0

            # Remaining admissions allowed in this fixed window.
            window_allowance = max_requests - admitted
            # Must satisfy BOTH the window cap and the token bucket.
            available = min(window_allowance, tokens)

            if available >= increment:
                tokens -= increment
                admitted += increment
                buckets[key] = [tokens, last, cur_win, admitted]
                remaining = int(min(tokens, max_requests - admitted))
                deficit = max_requests - tokens
                reset = math.ceil(deficit / refill_rate) if deficit > 0 else 0
                return True, remaining, reset

            buckets[key] = [tokens, last, cur_win, admitted]
            remaining = int(max(0.0, min(tokens, window_allowance)))
            if window_allowance < increment:
                # Window cap hit — quota only returns when the window rolls.
                reset = max(1, math.ceil((cur_win + 1) * w - now))
            else:
                # Token-limited — wait for enough tokens to accrue.
                reset = max(1, math.ceil((increment - tokens) / refill_rate))
            return False, remaining, reset

    def reset(self, key: str):
        """Reset rate limit for a key."""
        buckets, lock = self._shard_for(key)
        with lock:
            buckets.pop(key, None)

    def cleanup(self):
        """Drop buckets that have sat idle beyond the retention window.

        A bucket refills fully after `window` seconds of inactivity, so once it
        has been idle past the retention horizon it carries no useful state.
        """
        now = self._clock()
        retention = int(get_setting("RATELIMIT_CLEANUP_RETENTION_SECONDS"))
        for buckets, lock in zip(self._shards, self._locks):
            with lock:
                stale = [
                    k
                    for k, b in buckets.items()
                    # b = [tokens, last_refill, window_idx, admitted]
                    if now - b[1] > retention
                ]
                for k in stale:
                    del buckets[k]


# ─── Database Backend ─────────────────────────────────────────────────────────


class RateLimitCounter(TimestampMixin, Model):
    """One fixed window's admission count for one rate-limit key.

    The distributed backend keeps one row per ``(key, window_start)`` pair and
    upserts the count into it, so the primary key is the pair and every read the
    backend makes is a prefix of it. The table is UNLOGGED because its whole
    contents are a few seconds of admission history: a crash that loses them
    costs one window of accounting, and paying WAL for that on every request is
    the wrong trade.

    This class is the only description of the table. There used to be a literal
    ``CREATE UNLOGGED TABLE`` beside no model at all, which meant ``hyper setup``
    could not see the table and it existed only in a process that had called
    ``ensure_table()`` — an application that wired the backend without that call
    got a limiter that raised on its first request instead of limiting anything.

    Each row carries ``expires_at`` — the end of the longest window that has
    counted it — so whether a row may go is a fact of the row, the same for
    every process. The retention used to be the largest window THIS process
    had happened to serve, learned at runtime: a process that had not yet seen
    the daily rule reaped another process's daily buckets after an hour, and
    the daily quota collapsed to an hourly one.

    The declared index is the one ``cleanup()`` needs: it deletes by
    ``expires_at`` alone, which the primary key cannot serve.
    """

    class Meta:
        table = "hyper_rate_limits"
        unlogged = True
        # A row goes once no window counts it. Admission reaps on its own
        # write path; the platform sweeper covers a limiter that stopped
        # writing.
        retention = Retention.at_expiry("expires_at")
        indexes = [
            Index(fields=("expires_at",), name="idx_ratelimits_expires_at"),
        ]

    key: str = ModelField(primary_key=True)
    window_start: datetime = ModelField(primary_key=True)
    count: int = ModelField(default=1)
    # A row written before this column existed gets now() and is reaped at the
    # next sweep: at most one window of accounting, which is what an UNLOGGED
    # table already gives up on a crash.
    expires_at: datetime = ModelField(db_default=DatabaseDefault("now()"))


class DatabaseRateLimitBackend:
    """PostgreSQL UNLOGGED table rate limiter.

    Multi-server coordination via shared PostgreSQL.
    Uses fixed time windows (not sliding) for efficient SQL aggregation.
    UNLOGGED table = no WAL overhead.

    Each (key, window_start) pair has a count. Window start is truncated
    to the window size (e.g., for 60s window, 12:03:00 → 12:03:00).

    Expired rows are deleted from the admission path itself, once per
    ``reap_interval_seconds`` per process (:class:`~hyperdjango.cache.PeriodicReap`):
    one row per key per second is written here, and nothing else in the
    platform would ever delete them.

    ``is_process_shared`` is True: every process counts in the same rows.
    """

    is_process_shared: bool = True

    def __init__(
        self, db, *, reap_interval_seconds: float = DEFAULT_REAP_INTERVAL_SECONDS
    ):
        self.db = db
        self._is_async = True
        self._reap = PeriodicReap(reap_interval_seconds)

    async def ensure_table(self):
        """Create the counter table and its index, from the model that declares it.

        This is the same call ``hyper setup`` makes, so an application that
        provisions here and one that provisions through the CLI cannot end up
        with different tables. Failures are raised: a counter table that could
        not be created is a limiter whose every check errors, and a missing index
        is a cleanup that sequentially scans the table it is trying to trim.

        A table built before the model gained a column (``expires_at``) is
        brought forward by the same provisioning the RBAC and metering tables
        use (:func:`~hyperdjango.migrations.provision_tables`) — ``CREATE
        TABLE IF NOT EXISTS`` alone leaves it as it was, and every admission
        would then fail on the missing column. The repair runs before the
        table's indexes are asked for: the model's index is on that column.
        """
        await provision_tables(self.db, [RateLimitCounter])

    async def check_and_increment(
        self, key: str, max_requests: int, window: int, increment: int = 1
    ) -> tuple[bool, int, int]:
        """Check rate limit and increment counter atomically.

        Uses PostgreSQL's INSERT ON CONFLICT for atomic upsert.
        Fixed time windows for efficient aggregation across servers.
        increment: how many units this request costs (default 1).

        Returns (allowed, remaining, reset_seconds).
        """
        # A naive "SELECT SUM … then INSERT" is a check-then-act race: two
        # concurrent requests can both read a count below the limit and both
        # insert, admitting max+N and defeating the distributed backend.
        # READ COMMITTED alone does not fix it — the buckets live in separate
        # per-second rows, so the row-level lock on ON CONFLICT does not
        # serialize requests that land in different seconds of the same
        # window. Serialize per key with a transaction-scoped advisory lock:
        # all requests for one key run one-at-a-time, and the lock is released
        # automatically at COMMIT/ROLLBACK.
        async with self.db.transaction() as db:
            await db.execute(_KEY_LOCK_SQL, key)

            count_row = await db.query_one(
                "SELECT COALESCE(SUM(count), 0) AS total FROM hyper_rate_limits "
                "WHERE key = $1 AND window_start > NOW() - $2 * INTERVAL '1 second'",
                key,
                int(window),
            )
            current_count = 0
            if count_row:
                current_count = (
                    count_row["total"] if isinstance(count_row, dict) else count_row[0]
                )
                current_count = int(current_count) if current_count else 0

            if current_count + increment > max_requests:
                return False, max(0, max_requests - current_count), window

            # Atomic upsert: increment or create. The row lives until the end
            # of the longest window that counts it.
            await db.execute(
                "INSERT INTO hyper_rate_limits (key, window_start, count, expires_at) "
                "VALUES ($1, date_trunc('second', NOW()), $2, "
                "date_trunc('second', NOW()) + $3 * INTERVAL '1 second') "
                "ON CONFLICT (key, window_start) DO UPDATE SET "
                "count = hyper_rate_limits.count + $2, "
                "expires_at = GREATEST(hyper_rate_limits.expires_at, EXCLUDED.expires_at)",
                key,
                increment,
                int(window),
            )

            remaining = max(0, max_requests - current_count - increment)
            admitted = (True, remaining, window)
        await self._reap_expired()
        return admitted

    async def _reap_expired(self) -> None:
        """Run :meth:`cleanup` when it is due, outside any transaction.

        A failed sweep is logged; the admission it follows has been decided.
        """
        if transaction_db(self.db) is not None or not self._reap.due():
            return
        try:
            await self.cleanup()
        # blind-except: the admission this follows is already decided and
        # counted; a failed sweep of expired rows must not turn it into an
        # error. The next interval retries, and the cause is logged.
        except Exception:
            logger.exception("hyper_rate_limits expired-row reap failed")

    async def reset(self, key: str):
        """Reset rate limit for a key."""
        await self.db.execute("DELETE FROM hyper_rate_limits WHERE key = $1", key)

    async def cleanup(self):
        """Remove the rows no window counts any more.

        A row goes once its ``expires_at`` — the end of the longest window
        that counted it — has passed, which every process agrees on. Admission
        calls this itself once per ``reap_interval_seconds``; an explicit call sweeps
        now. It is the table's ``Meta.retention`` carried out once, in bounded
        batches.
        """
        await expire(RateLimitCounter, db=self.db)

    async def get_usage(self, key: str, window: int) -> dict[str, int | None]:
        """Get current usage stats for a key."""
        row = await self.db.query_one(
            "SELECT COALESCE(SUM(count), 0) AS total, "
            "MIN(window_start) AS first_request "
            "FROM hyper_rate_limits "
            "WHERE key = $1 AND window_start > NOW() - $2 * INTERVAL '1 second'",
            key,
            int(window),
        )
        if row:
            return {
                "count": int(row["total"]) if row["total"] else 0,
                "first_request": row.get("first_request"),
            }
        return {"count": 0, "first_request": None}


# ─── Middleware ────────────────────────────────────────────────────────────────


# ─── The configured limiter ────────────────────────────────────────────────


type RateLimitBackend = InMemoryRateLimitBackend | DatabaseRateLimitBackend

#: The process's one action limiter, built from RATE_LIMIT_BACKEND on first
#: use or installed by set_rate_limiter. Read without the lock once set.
_rate_limiter: ProcessSlot[RateLimitBackend] = immortal(ProcessSlot())
_rate_limiter_lock = threading.Lock()


def _build_rate_limiter() -> RateLimitBackend:
    if get_setting("RATE_LIMIT_BACKEND") == "database":
        return DatabaseRateLimitBackend(get_db())
    return InMemoryRateLimitBackend()


def rate_limiter() -> RateLimitBackend:
    """The process's action limiter, from the ``RATE_LIMIT_BACKEND`` setting.

    ``"memory"`` counts in this process; ``"database"`` counts in the shared
    ``hyper_rate_limits`` table on the application's database, so every
    server process enforces one limit. Built once, on first use (a request,
    when the database is connected), and installed as the process's
    rate-limit authority so the doctor reports a process-local one.
    """
    limiter = _rate_limiter.value
    if limiter is not None:
        return limiter
    return _install_rate_limiter(None)


def set_rate_limiter(backend: RateLimitBackend | None) -> None:
    """Install ``backend`` as the action limiter; None rebuilds from settings."""
    if backend is None:
        with _rate_limiter_lock:
            _rate_limiter.value = None
        return
    _install_rate_limiter(backend)


def _install_rate_limiter(backend: RateLimitBackend | None) -> RateLimitBackend:
    with _rate_limiter_lock:
        if backend is None:
            if _rate_limiter.value is not None:
                return _rate_limiter.value
            backend = _build_rate_limiter()
        install_authority(AuthorityRole.RATE_LIMIT, backend)
        _rate_limiter.value = backend
        return backend


@dataclass(frozen=True, slots=True)
class Admission:
    """One limiter decision: admitted or not, what is left, when it resets."""

    allowed: bool
    remaining: int
    reset: int


async def admit(key: str, limit: int, window: int, *, cost: int = 1) -> Admission:
    """Count ``cost`` uses of ``key`` (1 or more: a request that carries
    several units of work — a batch of events — is counted as them) against
    ``limit`` per ``window`` seconds; refused whole when they do not all fit.

    The configured :func:`rate_limiter` decides; a refusal is counted in
    ``hyperdjango_rate_limit_hits_total`` under the backend's kind.
    """
    if cost < 1:
        raise ValueError(f"an admission costs 1 or more, not {cost}")
    limiter = rate_limiter()
    if limiter._is_async:
        allowed, remaining, reset = await limiter.check_and_increment(
            key, limit, window, cost
        )
        if not allowed:
            _rate_limit_hits_total.inc_tuple(("database",))
        return Admission(allowed=allowed, remaining=remaining, reset=reset)
    return admit_in_process(limiter, key, limit, window, cost=cost)


def admit_in_process(
    limiter: InMemoryRateLimitBackend,
    key: str,
    limit: int,
    window: int,
    *,
    cost: int = 1,
) -> Admission:
    """:func:`admit` over an in-process limiter, without awaiting.

    For limits whose subject lives in this process and nowhere else -- a
    WebSocket connection's message rate, a room member's -- where a database
    round trip per message buys nothing (no other process sees the
    connection). The same windowed token bucket on the monotonic clock, the
    same bucket cap (``RATELIMIT_MAX_BUCKETS``), and a refusal is counted in
    ``hyperdjango_rate_limit_hits_total{backend="memory"}``.
    """
    if cost < 1:
        raise ValueError(f"an admission costs 1 or more, not {cost}")
    allowed, remaining, reset = limiter.check_and_increment(key, limit, window, cost)
    if not allowed:
        _rate_limit_hits_total.inc_tuple(("memory",))
    return Admission(allowed=allowed, remaining=remaining, reset=reset)


#: The process's limiter for subjects that only exist in this process (see
#: :func:`in_process_limiter`), built on first use.
_in_process_limiter: ProcessSlot[InMemoryRateLimitBackend] = immortal(ProcessSlot())


def in_process_limiter() -> InMemoryRateLimitBackend:
    """The limiter for per-connection and per-room limits.

    One :class:`InMemoryRateLimitBackend` per process, whatever
    ``RATE_LIMIT_BACKEND`` says: a WebSocket connection or a room's member
    list lives in one process, so its limit has nothing to share with the
    others. Callers keep their keys apart with :func:`injective_join`; the
    bucket cap is ``RATELIMIT_MAX_BUCKETS`` (the least recently refilled
    bucket goes when a shard is full), so connections that were never reset
    cannot grow it without bound.
    """
    limiter = _in_process_limiter.value
    if limiter is not None:
        return limiter
    with _rate_limiter_lock:
        if _in_process_limiter.value is None:
            _in_process_limiter.value = InMemoryRateLimitBackend()
        return _in_process_limiter.value


def action_key(request, action: str) -> str:
    """The limiter key for ``action`` by this request's caller.

    The caller is :func:`user_key`'s — the signed-in account, else the
    client address — so one account's actions share one bucket whichever
    route they arrive through.
    """
    return injective_join([user_key(request), "action", action])


@dataclass
class RateLimitMiddleware:
    """Pluggable rate limiter middleware.

    Supports both in-memory (single server) and database (multi-server) backends.
    Supports multi-tenant key strategies (IP, user, org, custom).

    Usage:
        # Simple IP-based (default)
        app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))

        # Per-user with DB backend
        backend = DatabaseRateLimitBackend(db)
        app.use(RateLimitMiddleware(
            max_requests=100, window_seconds=60,
            key_func=user_key,
            backend=backend,
        ))

        # Hierarchical: stack multiple middlewares
        app.use(RateLimitMiddleware(max_requests=10, window_seconds=1))       # 10/sec per IP
        app.use(RateLimitMiddleware(max_requests=1000, window_seconds=3600,
                                    key_func=org_key, backend=db_backend))  # 1K/hr per org
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason=(
            "A limiter installed outside authentication sees no caller, so every "
            "key_func that names one (user_key, org/tenant keys) collapses every "
            "signed-in caller into a single anonymous bucket — a silent failure that "
            "looks like a working rate limit until one user exhausts everyone's quota."
        ),
    )

    max_requests: int = _UNSET
    window_seconds: int = _UNSET
    key_func: Callable | None = None
    backend: InMemoryRateLimitBackend | DatabaseRateLimitBackend | None = None
    policy_name: str = "default"

    def __post_init__(self):
        # Precedence: explicit constructor arg > setting > module constant.
        # A caller that omits max_requests/window inherits the configured
        # RATE_LIMIT_REQUESTS/RATE_LIMIT_WINDOW_SECONDS settings (previously the module
        # constants were used directly, so RATE_LIMIT_REQUESTS was inert).
        if self.max_requests is _UNSET:
            self.max_requests = int(get_setting("RATE_LIMIT_REQUESTS"))
        if self.window_seconds is _UNSET:
            self.window_seconds = int(get_setting("RATE_LIMIT_WINDOW_SECONDS"))
        require_sync_callable(
            self.key_func, owner="RateLimitMiddleware", param="key_func"
        )
        if self.key_func is None:
            self.key_func = ip_key
        if self.backend is None:
            self.backend = InMemoryRateLimitBackend()
        install_authority(AuthorityRole.RATE_LIMIT, self.backend)
        self._include_ietf = bool(get_setting("RATELIMIT_IETF_HEADERS"))
        self._include_legacy = bool(get_setting("RATELIMIT_LEGACY_HEADERS"))
        self._include_problem_details = bool(get_setting("RATELIMIT_PROBLEM_DETAILS"))
        # LOAD_TEST disables throttling entirely (documented behaviour that was
        # never wired up). Honors the LOAD_TEST setting / HYPER_LOAD_TEST env.
        self._load_test = bool(get_setting("LOAD_TEST"))
        if self._load_test:
            _log_load_test_bypass_once()

        # Precompute the constant header pieces once — name/quota/window/policy
        # are fixed per instance, so the RateLimit-Policy string, the legacy
        # limit value, and the sf-formatted policy name never need re-serializing
        # (char-by-char) on the hot allowed path. Only remaining/reset vary.
        self._policy_header = format_ratelimit_policy(
            [
                QuotaPolicy(
                    name=self.policy_name,
                    quota=self.max_requests,
                    window_seconds=self.window_seconds,
                )
            ]
        )
        self._limit_str = str(self.max_requests)
        self._ratelimit_name_prefix = format_sf_string(self.policy_name)
        # Metric label: distinguish the in-memory limiter from the DB-backed one.
        self._backend_label = ("database",) if self.backend._is_async else ("memory",)

    def _set_ratelimit_headers(self, response, remaining, reset):
        """Set the allowed-path headers from precomputed static pieces.

        Equivalent to set_ratelimit_headers() for this middleware's case (no
        partition-key / tier / rule / cost) but avoids rebuilding the
        QuotaPolicy/ServiceLimit lists and re-serializing the constant strings
        on every request — only remaining/reset are formatted per call.

        A response that already names a limit (a quota refusal, an inner
        limiter) takes the merge path instead, which keeps what it names; the
        test for it is one lookup on the response's own header map.
        """
        headers = response.headers
        if "ratelimit" in headers:
            merge_ratelimit_headers(
                headers,
                [
                    QuotaPolicy(
                        name=self.policy_name,
                        quota=self.max_requests,
                        window_seconds=self.window_seconds,
                    )
                ],
                [
                    ServiceLimit(
                        policy_name=self.policy_name, remaining=remaining, reset=reset
                    )
                ],
                include_ietf=self._include_ietf,
                include_legacy=self._include_legacy,
            )
            return
        if self._include_ietf:
            headers["ratelimit-policy"] = self._policy_header
            if reset > 0:
                headers["ratelimit"] = (
                    f"{self._ratelimit_name_prefix};r={remaining};t={reset}"
                )
            else:
                headers["ratelimit"] = f"{self._ratelimit_name_prefix};r={remaining}"
        if self._include_legacy:
            headers["x-ratelimit-limit"] = self._limit_str
            headers["x-ratelimit-remaining"] = str(remaining)
            if reset > 0:
                headers["x-ratelimit-reset"] = str(reset)

    async def __call__(self, request, call_next):
        if self._load_test:
            return await call_next(request)

        key = self.key_func(request)

        if self.backend._is_async:
            allowed, remaining, reset = await self.backend.check_and_increment(
                key, self.max_requests, self.window_seconds
            )
        else:
            allowed, remaining, reset = self.backend.check_and_increment(
                key, self.max_requests, self.window_seconds
            )

        if not allowed:
            # Bump the metric before the SecurityLog write so a denial is always
            # counted even if SecurityLog is unconfigured or the audit write raises.
            _rate_limit_hits_total.inc_tuple(self._backend_label)
            sec_log = _get_security_log()
            if sec_log is not None:
                try:
                    await sec_log.log_from_request(
                        _SecurityEvent.RATE_LIMIT_HIT,
                        request,
                        detail=f"{self.max_requests}/{self.window_seconds}s exceeded key={key}",
                    )
                # blind-except: SecurityLog audit write is best-effort telemetry; a logging-backend failure is warned about but must not break rate limiting.
                except Exception as e:
                    logger.warning("SecurityLog.log_from_request failed: {err}", err=e)

            # Error path is cold — build the policy/limit objects here only.
            policies = [
                QuotaPolicy(
                    name=self.policy_name,
                    quota=self.max_requests,
                    window_seconds=self.window_seconds,
                )
            ]
            limits = [
                ServiceLimit(policy_name=self.policy_name, remaining=0, reset=reset)
            ]
            return build_429_response(
                policies,
                limits,
                reset,
                include_ietf=self._include_ietf,
                include_legacy=self._include_legacy,
                include_problem_details=self._include_problem_details,
            )

        response = await call_next(request)
        self._set_ratelimit_headers(response, max(0, remaining), reset)
        return response


# ─── Tiered Rate Limiting ─────────────────────────────────────────────────────

# The two tables whose rows decide a user's tier: a group carries the tier, a
# membership row decides which groups are the user's. Read from the models that
# declare them rather than spelled again here.
_GROUPS_TABLE = Group._meta.table
_USER_GROUPS_TABLE = UserGroup._meta.table

# Every live tier-resolving limiter, weakly held so a middleware that goes out
# of scope — a test's, a replaced app's — does not keep its cache alive or keep
# receiving notifications on its behalf. Keyed by identity because these
# middlewares are value-comparing dataclasses and therefore unhashable; two
# separately configured limiters are two entries regardless.
_live_tier_limiters: weakref.WeakValueDictionary[
    int, TieredRateLimitMiddleware | RuleBasedRateLimitMiddleware
] = weakref.WeakValueDictionary()
_live_tier_lock = threading.Lock()


def _register_tier_limiter(middleware) -> None:
    """Add a limiter to the set tier-change notifications fan out to."""
    with _live_tier_lock:
        _live_tier_limiters[id(middleware)] = middleware


def _drop_cached_tiers(user_id: int | None) -> None:
    """Drop one user's cached tier — or every user's — from every live limiter."""
    with _live_tier_lock:
        targets = list(_live_tier_limiters.values())
    for middleware in targets:
        middleware.clear_tier_cache(user_id)


def _drop_cached_tiers_when_the_write_lands(user_id: int | None) -> None:
    """Drop cached tiers once the write that changed them is visible.

    Inside a transaction the new tier cannot be read by anyone else until
    COMMIT, so dropping the cache inline leaves a window in which another
    request reads the PRE-write row and caches it — behind a drop that has
    already run and cannot remove it. The stale tier then stands for the life of
    the process, which is the entire failure this invalidation exists to
    prevent. Deferring to COMMIT closes it: the drop runs after the new tier is
    visible, and is discarded on rollback, where nothing changed. With no
    transaction open in this flow the write has landed and the drop runs now.
    """
    db = transaction_db()
    if db is None:
        _drop_cached_tiers(user_id)
    else:
        db.on_commit(lambda: _drop_cached_tiers(user_id))


# An RBAC mutation that changes one user's memberships fans out through this
# hook already — it is what drops their sessions — so a tier that changed with
# a role reaches their next request instead of standing until the process
# restarts.
register_session_invalidation_hook(_drop_cached_tiers_when_the_write_lands)


@post_save.connect(dispatch_uid="ratelimit_tier_cache_post_save")
def _drop_tiers_on_save(sender, **kwargs) -> None:
    """A row whose write can change somebody's tier drops the cached answer.

    Two tables can: a group's own ``rate_limit_tier``, which changes the tier of
    every one of its members at once, and a membership row. A group edit gives
    no user id — finding the affected members would be a query run from a signal
    — so it drops every cached tier, which is one query per user to rebuild and
    the only conservative choice available.
    """
    instance = kwargs.get("instance")
    if instance is None:
        return
    table = instance._meta.table
    if table == _GROUPS_TABLE:
        _drop_cached_tiers_when_the_write_lands(None)
    elif table == _USER_GROUPS_TABLE:
        _drop_cached_tiers_when_the_write_lands(instance.user_id)


@post_delete.connect(dispatch_uid="ratelimit_tier_cache_post_delete")
def _drop_tiers_on_delete(sender, **kwargs) -> None:
    """Deleting a group, or a membership, changes a tier the same way."""
    instance = kwargs.get("instance")
    if instance is None:
        return
    table = instance._meta.table
    if table == _GROUPS_TABLE:
        _drop_cached_tiers_when_the_write_lands(None)
    elif table == _USER_GROUPS_TABLE:
        _drop_cached_tiers_when_the_write_lands(instance.user_id)


def _new_tier_cache() -> TTLCache[int, str]:
    """The bounded, expiring map a tiered limiter caches resolved tiers in.

    A tier costs one query to resolve and changes rarely, so it is cached per
    user. The map used to be a plain dict with neither a ceiling nor a lifetime:
    a process serving a large user base held one entry for every user it had
    ever seen, forever, in a number no operator could observe or set, and an
    entry written before a tier changed outside this process — a raw SQL update,
    an admin acting on another server — stood until the process restarted.

    ``TTLCache`` answers both, and is the same map the organizations package's
    API-key caches take for the same job. The invalidation hooks above remain
    the fast path: a tier-changing write on THIS process drops the entry at
    COMMIT, and the TTL is only the backstop for the changes those hooks cannot
    see.
    """
    return TTLCache(
        ttl=float(get_setting("RATELIMIT_TIER_CACHE_TTL_SECONDS")),
        max_entries=int(get_setting("RATELIMIT_TIER_CACHE_MAX_ENTRIES")),
    )


async def _group_tier(
    db: Database,
    tiers: dict[str, dict[str, int]],
    default_tier: str,
    user_id: int,
) -> str:
    """The tier one user's most urgent group assigns (the LOWEST priority
    number: the platform's rule, lower = more urgent), or the default.

    One definition, read by both tiered limiters: they resolved the same tier
    from the same table with two copies of this query, so a correction to either
    had to be made twice to hold.
    """
    row = await db.query_one(
        "SELECT g.rate_limit_tier FROM hyper_groups g "
        "JOIN hyper_user_groups ug ON g.id = ug.group_id "
        # The tier cache is keyed by user alone, so only a role that holds
        # everywhere may set the tier: a role granted inside one organization
        # would otherwise raise the user's limits on every request, including
        # requests made in another organization. A per-plan tier belongs to the
        # organization's subscription instead.
        "WHERE ug.user_id = $1 AND ug.tenant_id IS NULL AND g.rate_limit_tier != '' "
        "ORDER BY g.priority ASC, g.id ASC LIMIT 1",
        user_id,
    )
    if row is None:
        return default_tier
    val = row["rate_limit_tier"] if isinstance(row, dict) else row[0]
    if val and val in tiers:
        return val
    return default_tier


@dataclass
class TieredRateLimitMiddleware:
    """Per-group tiered rate limiter.

    Each group/role can have a rate_limit_tier (e.g., "free", "pro", "enterprise").
    The middleware resolves the user's most urgent group's tier (the lowest
    priority number) and applies
    the corresponding rate limit. Falls back to default_tier for anonymous
    or users without a tier.

    Tiers are defined as:
        {"tier_name": {"max_requests": int, "window": int}}

    The user's tier is determined by their most urgent group (lowest
    priority number) that has
    a non-empty rate_limit_tier field. That column belongs to the ``Group``
    model, which is where it is declared and where its DDL comes from — this
    middleware reads it and does not provision it. ``hyper setup``, or
    ``PermissionChecker.ensure_tables()``, builds ``hyper_groups`` with the
    column already on it.

    Usage:
        tiers = {
            "free": {"max_requests": 100, "window": 60},
            "pro": {"max_requests": 1000, "window": 60},
            "enterprise": {"max_requests": 10000, "window": 60},
        }
        app.use(TieredRateLimitMiddleware(tiers=tiers, default_tier="free", db=db))

    ``tier_resolver`` overrides that group query with any async
    ``(request) -> str | None``. The organizations package supplies one that
    returns the active organization's plan tier, so a subscription sets the
    limits without a group ever being consulted; returning None hands the
    decision back to the group resolution below.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason=(
            "A limiter installed outside authentication sees no caller, so every "
            "key_func that names one (user_key, org/tenant keys) collapses every "
            "signed-in caller into a single anonymous bucket — a silent failure that "
            "looks like a working rate limit until one user exhausts everyone's quota."
        ),
    )

    tiers: dict[str, dict[str, int]]
    default_tier: str = "free"
    db: Database | None = None
    backend: InMemoryRateLimitBackend | DatabaseRateLimitBackend | None = None
    key_func: Callable | None = None
    tier_resolver: Callable | None = None

    def __post_init__(self):
        if self.key_func is None:
            self.key_func = user_key
        if self.backend is None:
            self.backend = InMemoryRateLimitBackend()
        install_authority(AuthorityRole.RATE_LIMIT, self.backend)
        # Cache: user_id → tier_name, dropped when a write changes what it holds
        # (see _register_tier_limiter and the notifications that fan out to it).
        self._tier_cache = _new_tier_cache()
        _register_tier_limiter(self)
        self._include_ietf = bool(get_setting("RATELIMIT_IETF_HEADERS"))
        self._include_legacy = bool(get_setting("RATELIMIT_LEGACY_HEADERS"))
        self._include_problem_details = bool(get_setting("RATELIMIT_PROBLEM_DETAILS"))
        self._load_test = bool(get_setting("LOAD_TEST"))
        if self._load_test:
            _log_load_test_bypass_once()

    @classmethod
    def from_plans(
        cls,
        plans: PlanRateLimits,
        *,
        backend: InMemoryRateLimitBackend | DatabaseRateLimitBackend | None = None,
        key_func: Callable | None = None,
    ) -> TieredRateLimitMiddleware:
        """A limiter whose tiers, default and resolution all come from ``plans``.

        Each plan declares ``rate_tier`` and ``rate_limit``; the tiers are those
        budgets, the default tier is the default plan's, and a request is
        limited by the tier of the plan its organization is on. The numbers
        live on the plan that grants them instead of a second ``tiers`` dict
        written beside the plans.
        """
        return cls(
            tiers={
                tier: limit.as_tier() for tier, limit in plans.rate_limits().items()
            },
            default_tier=plans.default_rate_tier(),
            backend=backend,
            key_func=key_func,
            tier_resolver=plans.rate_tier_resolver(),
        )

    async def get_user_tier(self, request) -> str:
        """Resolve this request's rate limit tier.

        ``tier_resolver`` is consulted first and wins whenever it returns a
        tier; the user's most urgent group's tier (lowest priority number)
        resolves it otherwise.
        """
        override = await _resolved_tier(
            self.tier_resolver, request, self.tiers, self.default_tier
        )
        if override is not None:
            return override

        user = request.user
        if user is None:
            return self.default_tier

        user_id = user.id
        if user_id is None:
            return self.default_tier

        db = self.db
        if db is None:
            return self.default_tier

        return await self._tier_cache.get(
            user_id, lambda: _group_tier(db, self.tiers, self.default_tier, user_id)
        )

    def clear_tier_cache(self, user_id: int | None = None):
        """Clear the tier cache for a user, or (``None``) for every user."""
        self._tier_cache.invalidate(user_id)

    async def __call__(self, request, call_next):
        if self._load_test:
            return await call_next(request)

        tier_name = await self.get_user_tier(request)
        tier = self.tiers.get(tier_name, self.tiers.get(self.default_tier, {}))
        max_requests = tier.get("max_requests", 100)
        window = tier.get("window", 60)

        key = self.key_func(request)

        if self.backend._is_async:
            allowed, remaining, reset = await self.backend.check_and_increment(
                key, max_requests, window
            )
        else:
            allowed, remaining, reset = self.backend.check_and_increment(
                key, max_requests, window
            )

        policies = [
            QuotaPolicy(name=tier_name, quota=max_requests, window_seconds=window)
        ]
        limits = [
            ServiceLimit(
                policy_name=tier_name, remaining=max(0, remaining), reset=reset
            )
        ]

        if not allowed:
            # Counted and on the security trail like the plain limiter's
            # refusals: a plan tier refusing a caller is visible, never silent.
            _rate_limit_hits_total.inc_tuple(
                ("database",) if self.backend._is_async else ("memory",)
            )
            sec_log = _get_security_log()
            if sec_log is not None:
                try:
                    await sec_log.log_from_request(
                        _SecurityEvent.RATE_LIMIT_HIT,
                        request,
                        detail=f"tier {tier_name}: {max_requests}/{window}s exceeded",
                    )
                # blind-except: SecurityLog audit write is best-effort telemetry; a logging-backend failure is warned about but must not break rate limiting.
                except Exception as e:
                    logger.warning("SecurityLog.log_from_request failed: {err}", err=e)
            limits[0] = ServiceLimit(policy_name=tier_name, remaining=0, reset=reset)
            return build_429_response(
                policies,
                limits,
                reset,
                include_ietf=self._include_ietf,
                include_legacy=self._include_legacy,
                include_problem_details=self._include_problem_details,
                tier_name=tier_name,
            )

        response = await call_next(request)
        set_ratelimit_headers(
            response,
            policies,
            limits,
            include_ietf=self._include_ietf,
            include_legacy=self._include_legacy,
            tier_name=tier_name,
        )
        return response


# ─── Rule-Based Rate Limiting ─────────────────────────────────────────────────


class RuleMethod(StrEnum):
    """The request methods a rate-limit rule matches — or every one (``*``).

    A closed set: the matcher compares the request's method, upper-cased,
    to the rule's, so a rule stored as ``"get"`` or ``"FETCH"`` could never
    match anything. The model column is annotated with this, so a write of
    any other value is refused by name and the CHECK the annotation derives
    holds it for raw SQL too; the admin's select offers exactly these.
    """

    ANY = "*"
    GET = "GET"
    HEAD = "HEAD"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"
    OPTIONS = "OPTIONS"


#: Longest rule name or tier name a rule row holds.
RULE_TEXT_MAX_LENGTH = 200
#: Longest path glob a rule row holds.
RULE_PATTERN_MAX_LENGTH = 2048
#: Longest window a rule may count over: one year.
RULE_WINDOW_MAX_SECONDS = 366 * 86_400


class RateLimitRule(TimestampMixin, Model):
    """A rate limit rule that matches requests by path, method, and tier.

    Rules are evaluated in priority order, LOWER first (the platform's rule:
    lower = more urgent). The first matching
    rule determines the rate limit. If no rule matches, the tier default applies.

    path_pattern: glob pattern (fnmatch). "*" matches all, "/api/reports*" matches prefix.
    method: HTTP method or "*" for all methods.
    tier: rate_limit_tier name or "*" for all tiers.
    cost: how many units each matching request costs against the quota (default 1).

    This class is the only description of the table. The index it declares is
    the one the reload query needs: every load is
    ``WHERE is_active = TRUE ORDER BY priority ASC``, so the index leads on the
    filter and carries the sort. It keeps its original name, because an index
    name is schema-global and a rename creates a second index beside the first
    rather than replacing it.
    """

    class Meta:
        table = "hyper_rate_limit_rules"
        # The name its default permissions were seeded under (the admin slug).
        permission_name = "rate-limit-rules"
        indexes = [
            Index(fields=("is_active", "priority"), name="idx_rl_rules_active"),
        ]

    id: int = ModelField(primary_key=True, auto=True)
    name: str = ModelField(min_length=1, max_length=RULE_TEXT_MAX_LENGTH)
    path_pattern: str = ModelField(
        default="*", min_length=1, max_length=RULE_PATTERN_MAX_LENGTH
    )
    method: RuleMethod = ModelField(default=RuleMethod.ANY)
    tier: str = ModelField(default="*", min_length=1, max_length=RULE_TEXT_MAX_LENGTH)
    # A window of zero seconds counts nothing (``window_start > now - 0``)
    # and turns the limit off; a zero or negative quota or cost refunds the
    # caller instead of charging it. Each is at least one, declared here so
    # the validation engine refuses it on every write and the derived CHECK
    # refuses it for every writer.
    max_requests: int = ModelField(default=100, ge=1)
    window_seconds: int = ModelField(default=60, ge=1, le=RULE_WINDOW_MAX_SECONDS)
    cost: int = ModelField(default=1, ge=1)
    #: Lower = matched first (the platform's priority rule).
    priority: int = ModelField(default=100)
    is_active: bool = ModelField(default=True)


def match_rule(rules: list[dict], path: str, method: str, tier: str) -> dict | None:
    """Find the first matching rule for a request.

    Rules must be sorted by priority ASC (lower first). Returns None if no match.
    Matching: method and tier use exact match or '*' wildcard.
    Path uses fnmatch glob patterns, case-sensitively on every platform
    (``fnmatchcase``), the same as :class:`CompiledRuleIndex`.
    """
    method_upper = method.upper()
    for rule in rules:
        if not rule.get("is_active", True):
            continue
        # Method match
        rule_method = rule.get("method", "*")
        if rule_method != "*" and rule_method.upper() != method_upper:
            continue
        # Tier match
        rule_tier = rule.get("tier", "*")
        if rule_tier != "*" and rule_tier != tier:
            continue
        # Path match (fnmatch glob)
        rule_path = rule.get("path_pattern", "*")
        if rule_path != "*" and not fnmatch.fnmatchcase(path, rule_path):
            continue
        return rule
    return None


#: The most distinct path patterns whose compiled form is pinned. A rule set
#: is operator-written and reloaded from the database every
#: ``rules_cache_ttl_seconds`` seconds, so the same few patterns come back on every
#: reload; interning them here means a reload reuses the pinned compilation
#: instead of pinning a fresh one each time. Past this many distinct patterns
#: a new one is compiled ordinary — still correct, only no longer free to read
#: at width — so the pinned set can never grow without bound.
GLOB_PLAN_PIN_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class _GlobPlan:
    """How one path pattern is tested, decided once per distinct pattern.

    ``regex`` is ``fnmatch.translate(pattern)`` compiled — the same regular
    expression ``fnmatch.fnmatchcase`` builds — and it is what a pattern with
    glob syntax in the middle is matched with. The other three shapes never
    reach it: ``*`` matches everything, a pattern whose only glob character is
    one trailing ``*`` is a ``startswith``, and a pattern with no glob
    character at all is an equality test.
    """

    pattern: str
    regex: re.Pattern[str]
    is_wildcard: bool
    is_prefix_only: bool
    is_exact: bool
    prefix: str


_GLOB_CHARS = frozenset("*?[")

#: pattern → its plan, pinned whole (keys, records and what they hold): every
#: rule reload reads it and every request matches through what it holds.
_GLOB_PLANS: dict[str, _GlobPlan] = immortal({})
_GLOB_PLANS_LOCK = threading.Lock()


def _glob_plan(pattern: str) -> _GlobPlan:
    """The interned plan for ``pattern``, compiling and pinning it on first sight.

    Called when a rule index is BUILT, never per request. The request path
    used to call ``fnmatch.fnmatch`` per candidate rule, which reaches the
    ``functools.lru_cache`` in front of ``fnmatch``'s compiler — a critical
    section every call takes — and read ``ratelimit_rule_match`` at 6–62 % of
    this machine's control across twenty-four threads. A compiled pattern read
    off a pinned record is a plain ``re.Pattern.match``.

    Case-sensitive on every platform: this is ``fnmatchcase``. ``fnmatch``
    folds case through ``os.path.normcase``, which is the identity on macOS
    and Linux and lower-cases only on Windows, and a URL path is
    case-sensitive wherever the server runs.
    """
    with _GLOB_PLANS_LOCK:
        plan = _GLOB_PLANS.get(pattern)
        if plan is not None:
            return plan
        is_wildcard = pattern == "*"
        is_prefix_only = (
            not is_wildcard
            and pattern.endswith("*")
            and _GLOB_CHARS.isdisjoint(pattern[:-1])
        )
        is_exact = _GLOB_CHARS.isdisjoint(pattern)
        plan = _GlobPlan(
            pattern=pattern,
            regex=re.compile(fnmatch.translate(pattern)),
            is_wildcard=is_wildcard,
            is_prefix_only=is_prefix_only,
            is_exact=is_exact,
            prefix=pattern[:-1] if is_prefix_only else "",
        )
        if len(_GLOB_PLANS) < GLOB_PLAN_PIN_LIMIT:
            immortal(plan.pattern)
            immortal(plan.regex)
            immortal(plan.prefix)
            immortal(plan)
            _GLOB_PLANS[plan.pattern] = plan
        return plan


@dataclass(slots=True)
class _CompiledRule:
    """A rule with its path pattern's interned test plan resolved."""

    rule: dict[str, int | str | bool]
    path_pattern: str
    is_wildcard_path: bool  # True if path_pattern == "*"
    is_prefix_only: bool  # True if pattern ends with "*" and has no other globs
    is_exact: bool  # True if the pattern has no glob character at all
    prefix: str  # For prefix-only patterns, the fixed prefix (without trailing "*")
    regex: re.Pattern[str]  # fnmatch.translate(path_pattern), compiled once


def _path_matches(compiled: _CompiledRule, path: str) -> bool:
    """Check if a compiled rule's path pattern matches the given path."""
    if compiled.is_wildcard_path:
        return True
    if compiled.is_prefix_only:
        return path.startswith(compiled.prefix)
    if compiled.is_exact:
        return path == compiled.path_pattern
    return compiled.regex.match(path) is not None


@dataclass(slots=True)
class CompiledRuleIndex:
    """Pre-indexed rule set for O(1) method+tier lookup + fast path matching.

    Groups rules by (method, tier) combination so we only check rules that
    could possibly match the request's method and tier. Separates wildcard-path
    rules (match everything) from pattern rules.

    For rules with simple prefix patterns like "/api/*", uses startswith(); for
    a pattern with no glob character, equality; for the rest, the pattern's
    compiled regular expression (see :func:`_glob_plan`).
    """

    # Indexed by (method, tier) → list of compiled rules, sorted by priority ASC.
    # Keys use "*" for wildcard method/tier.
    _index: dict[tuple[str, str], list[_CompiledRule]]
    _rule_count: int

    @staticmethod
    def build(rules: list[dict[str, int | str | bool]]) -> CompiledRuleIndex:
        """Compile a list of rule dicts into an indexed lookup structure."""
        index: dict[tuple[str, str], list[_CompiledRule]] = {}

        for rule in rules:
            if not rule.get("is_active", True):
                continue

            method_key = (
                rule.get("method", "*").upper()
                if rule.get("method", "*") != "*"
                else "*"
            )
            tier_key = rule.get("tier", "*")
            plan = _glob_plan(rule.get("path_pattern", "*"))
            compiled = _CompiledRule(
                rule=rule,
                path_pattern=plan.pattern,
                is_wildcard_path=plan.is_wildcard,
                is_prefix_only=plan.is_prefix_only,
                is_exact=plan.is_exact,
                prefix=plan.prefix,
                regex=plan.regex,
            )

            key = (method_key, tier_key)
            if key not in index:
                index[key] = []
            index[key].append(compiled)

        # Sort each bucket by priority ASC so match() can merge-scan efficiently
        for bucket in index.values():
            bucket.sort(key=lambda c: c.rule.get("priority", 100))

        return CompiledRuleIndex(_index=index, _rule_count=len(rules))

    def match(
        self, path: str, method: str, tier: str
    ) -> dict[str, int | str | bool] | None:
        """Find the first matching rule using the compiled index.

        Iterates buckets in specificity order without allocating a merged list.
        Each bucket is pre-sorted by priority ASC at build time, so we check
        the most urgent (lowest-numbered) rules first across all applicable
        buckets.
        """
        method_upper = method.upper()

        # Check buckets in specificity order, merging by priority without allocation.
        # Each bucket is already sorted by priority ASC from build().
        keys = (
            (method_upper, tier),
            (method_upper, "*"),
            ("*", tier),
            ("*", "*"),
        )
        buckets = []
        for key in keys:
            bucket = self._index.get(key)
            if bucket is not None:
                buckets.append(bucket)

        if not buckets:
            return None

        # Single bucket fast path — no merge needed
        if len(buckets) == 1:
            for compiled in buckets[0]:
                if _path_matches(compiled, path):
                    return compiled.rule
            return None

        # Multi-bucket: merge-scan by priority (each bucket pre-sorted ASC)
        # Use index pointers to walk all buckets simultaneously; a tie goes
        # to the more specific bucket (the earlier one).
        indices = [0] * len(buckets)
        while True:
            best_idx = -1
            best_priority = 0
            for i, bucket in enumerate(buckets):
                if indices[i] < len(bucket):
                    p = bucket[indices[i]].rule.get("priority", 100)
                    if best_idx == -1 or p < best_priority:
                        best_priority = p
                        best_idx = i
            if best_idx == -1:
                break
            compiled = buckets[best_idx][indices[best_idx]]
            indices[best_idx] += 1
            if _path_matches(compiled, path):
                return compiled.rule

        return None

    @property
    def rule_count(self) -> int:
        return self._rule_count


@dataclass
class RuleBasedRateLimitMiddleware:
    """Multi-dimensional rate limiter with per-path, per-method, per-tier rules.

    Resolves the user's tier from RBAC groups, then matches the request against
    stored rules to find the appropriate limit. Supports cost-based rate limiting
    where expensive endpoints consume more quota units per request.

    Rules are stored in hyper_rate_limit_rules and cached in-process with TTL-based
    refresh. If no rule matches, falls back to the tier's default limits.

    Usage:
        tiers = {
            "free": {"max_requests": 100, "window": 60},
            "pro": {"max_requests": 1000, "window": 60},
            "enterprise": {"max_requests": 10000, "window": 60},
        }
        mw = RuleBasedRateLimitMiddleware(tiers=tiers, default_tier="free", db=db)
        await mw.ensure_tables()

        # Add rules via SQL or admin UI:
        # INSERT INTO hyper_rate_limit_rules (name, path_pattern, method, tier, max_requests, window, cost, priority)
        # VALUES ('expensive-reports-free', '/api/reports*', 'GET', 'free', 20, 60, 5, 10);
        # VALUES ('write-api-free', '/api/*', 'POST', 'free', 50, 60, 1, 50);

        app.use(mw)

    ``tier_resolver`` overrides the group query with any async
    ``(request) -> str | None`` — the organizations package supplies one that
    returns the active organization's plan tier — and returning None hands the
    decision back to the group resolution.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason=(
            "A limiter installed outside authentication sees no caller, so every "
            "key_func that names one (user_key, org/tenant keys) collapses every "
            "signed-in caller into a single anonymous bucket — a silent failure that "
            "looks like a working rate limit until one user exhausts everyone's quota."
        ),
    )

    tiers: dict[str, dict[str, int]]
    default_tier: str = "free"
    db: Database | None = None
    backend: InMemoryRateLimitBackend | DatabaseRateLimitBackend | None = None
    key_func: Callable | None = None
    tier_resolver: Callable | None = None
    rules_cache_ttl_seconds: int = 60  # seconds between rule reloads

    def __post_init__(self):
        if self.key_func is None:
            self.key_func = user_key
        if self.backend is None:
            self.backend = InMemoryRateLimitBackend()
        install_authority(AuthorityRole.RATE_LIMIT, self.backend)
        self._tier_cache = _new_tier_cache()
        self._cache_lock = threading.Lock()
        _register_tier_limiter(self)
        # Rules + compiled index + load time are held as ONE tuple reference so
        # a single atomic attribute swap publishes them together. Readers snapshot
        # the reference once and can never observe a torn (rules, index) pair.
        self._rules_state: (
            tuple[list[dict[str, int | str | bool]], CompiledRuleIndex | None, float]
            | None
        ) = None
        # In-flight guard (protected by _cache_lock) so a TTL expiry does not let
        # N concurrent requests each fire the DB reload (thundering herd).
        self._rules_loading: bool = False
        self._include_ietf = bool(get_setting("RATELIMIT_IETF_HEADERS"))
        self._include_legacy = bool(get_setting("RATELIMIT_LEGACY_HEADERS"))
        self._include_problem_details = bool(get_setting("RATELIMIT_PROBLEM_DETAILS"))
        self._load_test = bool(get_setting("LOAD_TEST"))
        if self._load_test:
            _log_load_test_bypass_once()

    async def ensure_tables(self):
        """Create the rules table and its index, from the model that declares it.

        This is the provisioning ``hyper setup`` runs, so an application that
        provisions here and one that provisions through the CLI cannot end up
        with different tables (one an older release created is repaired to the
        model). Failures are raised: a rules table that could not be created
        is a limiter that will match no rule and silently let every request
        through at the tier default.

        The tier column this middleware reads on ``hyper_groups`` is not touched
        here — it belongs to the ``Group`` model and arrives with the RBAC
        tables.
        """
        if self.db is not None:
            await provision_tables(self.db, [RateLimitRule])

    async def get_user_tier(self, request) -> str:
        """Resolve this request's rate limit tier.

        ``tier_resolver`` is consulted first and wins whenever it returns a
        tier; the user's most urgent group's tier (lowest priority number)
        resolves it otherwise.
        """
        override = await _resolved_tier(
            self.tier_resolver, request, self.tiers, self.default_tier
        )
        if override is not None:
            return override

        user = request.user
        if user is None:
            return self.default_tier

        user_id = user.id
        if user_id is None:
            return self.default_tier

        db = self.db
        if db is None:
            return self.default_tier

        return await self._tier_cache.get(
            user_id, lambda: _group_tier(db, self.tiers, self.default_tier, user_id)
        )

    def clear_tier_cache(self, user_id: int | None = None):
        """Clear the tier cache for a user, or (``None``) for every user."""
        self._tier_cache.invalidate(user_id)

    def clear_rules_cache(self):
        """Force rules to reload on next request."""
        # Single atomic swap — no torn intermediate state to observe.
        self._rules_state = None

    async def _ensure_rules_loaded(self):
        """Load/refresh rules from DB with TTL-based caching."""
        now = time.monotonic()
        state = self._rules_state
        if state is not None and (now - state[2]) < self.rules_cache_ttl_seconds:
            return

        if self.db is None:
            # Publish the empty state as ONE reference (index built for []).
            self._rules_state = ([], CompiledRuleIndex.build([]), now)
            return

        # Thundering-herd guard. We must not hold the threading.Lock across the
        # DB `await` (that would block the event-loop thread and can deadlock a
        # sibling coroutine on the same loop), so the lock only brackets the
        # fast check-and-claim. If another coroutine is already reloading, serve
        # the current (possibly stale/None) state instead of piling on the DB.
        with self._cache_lock:
            state = self._rules_state
            if (
                state is not None
                and (time.monotonic() - state[2]) < self.rules_cache_ttl_seconds
            ):
                return
            if self._rules_loading:
                return
            self._rules_loading = True

        try:
            rows = await self.db.query(
                "SELECT id, name, path_pattern, method, tier, max_requests, window_seconds, cost, priority, is_active "
                "FROM hyper_rate_limit_rules WHERE is_active = TRUE ORDER BY priority ASC, id ASC"
            )
            cols = [
                "id",
                "name",
                "path_pattern",
                "method",
                "tier",
                "max_requests",
                "window_seconds",
                "cost",
                "priority",
                "is_active",
            ]
            result = []
            for r in rows:
                d = dict(zip(cols, r)) if not isinstance(r, dict) else r
                result.append(d)
            # Build the index BEFORE publishing, then swap the whole
            # (rules, index, time) triple in one atomic assignment so readers
            # never see the new rules paired with a stale/None index.
            index = CompiledRuleIndex.build(result)
            self._rules_state = (result, index, time.monotonic())
        finally:
            with self._cache_lock:
                self._rules_loading = False

    async def __call__(self, request, call_next):
        if self._load_test:
            return await call_next(request)

        # Resolve user tier
        tier_name = await self.get_user_tier(request)

        # Load rules
        await self._ensure_rules_loaded()

        # Find matching rule using compiled index (fast) or linear scan (fallback).
        # Snapshot the state reference ONCE so rules and index stay consistent
        # even if another coroutine swaps in a fresh reload concurrently.
        path = request.path
        method = request.method
        state = self._rules_state
        rules = state[0] if state is not None else []
        index = state[1] if state is not None else None
        if index is not None:
            matched = index.match(path, method, tier_name)
        else:
            matched = match_rule(rules, path, method, tier_name)

        if matched:
            # bounded: the three numbers of a RULE row — the request chose which
            # rule matched, never what the rule says; an operator wrote these
            max_requests = int(matched.get("max_requests", 100))
            # bounded: the same rule row
            window = int(matched.get("window_seconds", 60))
            # bounded: the same rule row
            cost = int(matched.get("cost", 1))
            rule_id = matched.get("id", 0)
            rule_name = matched.get("name", "")
        else:
            # Fallback to tier defaults
            tier_config = self.tiers.get(
                tier_name, self.tiers.get(self.default_tier, {})
            )
            max_requests = tier_config.get("max_requests", 100)
            window = tier_config.get("window", 60)
            cost = 1
            rule_id = 0
            rule_name = ""

        # Separate counters per rule (or per tier when no rule matched).
        key = rule_bucket_key(self.key_func(request), rule_id, tier_name)

        # Check and increment with cost
        if self.backend._is_async:
            allowed, remaining, reset = await self.backend.check_and_increment(
                key, max_requests, window, cost
            )
        else:
            allowed, remaining, reset = self.backend.check_and_increment(
                key, max_requests, window, cost
            )

        policy_name = rule_name or f"tier:{tier_name}"
        policies = [
            QuotaPolicy(name=policy_name, quota=max_requests, window_seconds=window)
        ]
        limits = [
            ServiceLimit(
                policy_name=policy_name, remaining=max(0, remaining), reset=reset
            )
        ]

        if not allowed:
            limits[0] = ServiceLimit(policy_name=policy_name, remaining=0, reset=reset)
            return build_429_response(
                policies,
                limits,
                reset,
                include_ietf=self._include_ietf,
                include_legacy=self._include_legacy,
                include_problem_details=self._include_problem_details,
                tier_name=tier_name,
                rule_name=rule_name,
                cost=cost,
            )

        response = await call_next(request)
        set_ratelimit_headers(
            response,
            policies,
            limits,
            include_ietf=self._include_ietf,
            include_legacy=self._include_legacy,
            tier_name=tier_name,
            rule_name=rule_name,
            cost=cost,
        )
        return response
