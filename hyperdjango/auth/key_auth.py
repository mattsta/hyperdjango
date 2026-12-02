"""The one implementation of "a signed API key establishes who the caller is".

Two middlewares turn a ``SignedAPIKeyMixin`` key into a request's identity: the
organizations layer's ``OrgAPIKeyAuth``, whose
keys act inside one organization, and
:class:`~hyperdjango.auth.user_api_keys.UserAPIKeyAuth`, whose keys act as the
platform user who owns them. What they share is most of what either does, and
it lives here, once:

* reading the key off the request (``Authorization: Bearer`` or an alternate
  header), and passing a request with no key straight through;
* the signature pre-check, which refuses a forged key before any database read
  and before any cache entry exists;
* the two verification maps — the raw key's reference hash, and what the key
  behind that hash authorizes — each bounded by a TTL and by
  ``KEY_CACHE_MAX_ENTRIES``, a refusal never stored;
* expiry re-read from the cached entry on every request, so a key stops at its
  expiry rather than at the end of a cache window;
* the per-thread front: a key this thread has already answered is held as the
  thread's own principal, so a repeat call reads nothing another thread reads;
* revocation and authorization-change fan-out, which empties every map and
  every thread's front of every live middleware of the class concerned;
* the ``last_used_at`` throttle, at most one write per key per minute.

What differs is what a verified key IS (its row and whatever else must be read
to decide it — the organization, for an organization key) and whose authority
it carries (the creator's inside the organization, or the owner's platform
groups and permissions). A subclass answers those in three methods —
:meth:`SignedKeyAuth._verify`, :meth:`SignedKeyAuth._check_entry` and
:meth:`SignedKeyAuth._admit` — and nothing else.

Cache lifetime: a subclass names its own setting by implementing
``_configured_cache_ttl`` (the setting is read there as a literal, so the gate
that proves every declared setting has a reader sees it), and the bounds come
from that setting's own declaration.
"""

import inspect
import itertools
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar, Protocol

from hyperdjango.auth.permissions import register_session_invalidation_hook
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.clock import utc_now
from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.exceptions import HTTPException
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.security import SecurityEvent, get_security_log
from hyperdjango.signing import SignedAPIKeyMixin
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.threadstate import thread_slot
from hyperdjango.timedeltas import delta_seconds
from hyperdjango.ttlcache import TTLCache

_logger = logger

# How stale a key's ``last_used_at`` may be before another write is worth it.
# A per-request UPDATE on the key row would make every API call a write and
# serialize concurrent callers on one row; a minute of resolution is all a
# "when was this key last seen" display needs.
TOUCH_INTERVAL_SECONDS = 60.0

# How long an owner's authority (roles, permissions, whether they may act at
# all) is reused across requests. Authority changes on the order of once per
# personnel action, and every RBAC mutation drops it immediately through the
# session-invalidation hook, so this bound only covers a change made by a path
# that bypassed RBAC entirely.
ROLES_TTL_SECONDS = 30.0

# How many distinct keys one middleware answers from memory. The caches are all
# bounded by the same population — a verified key, the raw string that names
# it, and the authority of whoever it acts as — so one number sizes them all.
# Past it the caches evict what traffic is not using, which is why this can be
# a fixed ceiling rather than an operator's problem: it bounds the memory a
# caller holding thousands of keys can make the process hold, and a working set
# larger than this degrades to the uncached cost, not to an error. Each entry is
# a handful of small fields, so this is well under a megabyte per middleware.
KEY_CACHE_MAX_ENTRIES = 4096

# The per-thread front of the verified-key maps: the thread's own copies of
# what a hit hands the request. One slot for every key middleware in the
# process; each thread's slot holds one front per middleware, by serial.
FRONT_SLOT: int = thread_slot("auth.key_auth.front")

# How many keys one thread's front holds for one middleware. A machine client
# presents one key over and over, so a thread's working set is a handful; past
# this the oldest is dropped and the next request with it refills from the
# shared maps, which is the cost it paid before the front existed.
FRONT_MAX_ENTRIES = 256

# The clock every expiry and touch decision is read from, unless a caller
# injects one. Pinned, because the middleware reads it on every request.
MONOTONIC: Callable[[], float] = immortal(time.monotonic)

# The refusal every "this key does not authenticate" cause answers with. One
# sentence for all of them on purpose: the cause is recorded in the metric and
# the security log, and telling a caller WHICH check its key failed tells a
# holder of a stolen key what to try next.
INVALID_KEY_DETAIL = "Invalid or revoked API key"


@dataclass(slots=True)
class DisabledCache[K, V]:
    """What a zero cache lifetime gets: a cache that never holds anything.

    Zero is the value an operator reaches for when they want a revocation made
    anywhere to take effect on the very next call, and it is the first thing
    anyone types to take a cache out of the picture while diagnosing something.
    It used to raise ``ValueError: ttl must be > 0, got 0.0`` out of the cache
    constructor, naming neither the setting nor what to set instead, and the
    application did not start.

    So zero means what it reads as. Every ``get`` builds, nothing is stored,
    and ``invalidate`` has nothing to drop — the same surface the real cache
    presents, so the middleware above has one code path rather than a
    conditional at each of its call sites.
    """

    async def get(self, key: K, build: Callable[[], Awaitable[V] | V]) -> V:
        built = build()
        return await built if inspect.isawaitable(built) else built

    def peek(self, key: K) -> V | None:
        return None

    def expiry_of(self, key: K) -> float:
        return float("-inf")

    def invalidate(self, key: K | None = None) -> None:
        return None


pin_class(DisabledCache)


def resolve_cache_ttl(
    configured: float | None,
    *,
    owner: str,
    setting: str,
    read_setting: Callable[[], float],
) -> float:
    """The verified-key cache lifetime, refused when it is not a usable one.

    ``configured`` is what the caller passed to ``<owner>(cache_ttl_seconds=...)``, or
    None to take what ``read_setting`` returns — the value the subclass reads from
    ``setting``.

    The two are held to different bounds on purpose. The SETTING is what a
    deployment turns, so it carries the maximum: this number is the window in
    which a key revoked by another process keeps working, and nobody should be
    able to make that a day by typing a bigger number into an environment
    variable. An explicit ``cache_ttl_seconds=`` is a decision made in code, by someone
    who can see the class it configures — it is held only to "is this a
    lifetime at all", so a test or a single-process tool can pick a long one
    deliberately.

    Both accept ``0``, which means no cache: every request re-reads the key and
    a revocation made anywhere is in force on the next call.
    """
    if configured is not None:
        ttl = float(configured)
        if ttl < 0:
            raise ValueError(
                f"{owner}(cache_ttl_seconds=...) is {ttl:g}, which is not a "
                f"lifetime. Pass 0 to disable the cache so every revocation is "
                f"immediate, or a positive number of seconds."
            )
        return ttl

    definition = SETTING_DEFINITIONS[setting]
    low = float(definition.min_value)
    high = float(definition.max_value)
    ttl = float(read_setting())
    if not (low <= ttl <= high):
        raise ValueError(
            f"{setting} is {ttl:g}, outside the legal range "
            f"{low:g}..{high:g} seconds. This value is the "
            f"window in which a key revoked by ANOTHER process keeps "
            f"authenticating, so it is bounded on purpose: set 0 to disable "
            f"the cache and make every revocation immediate, or a value up to "
            f"{high:g} to trade that window for zero-query repeat "
            f"calls."
        )
    return ttl


class KeyFacts(Protocol):
    """What the shared machinery reads off a verified key's cached entry.

    Every subclass's entry carries these; what else it carries is its own.
    ``last_touch`` is the monotonic time ``last_used_at`` was last known to be
    current — the one mutable field, a single float store a racing worker reads
    either side of.
    """

    key_id: int
    expires_at: datetime | None
    last_touch: float


class KeyPrincipal(Protocol):
    """What a key middleware hands the request: a principal the platform
    principal surface reads (``OrgPrincipal``, ``UserKeyPrincipal``)."""

    @property
    def is_authenticated(self) -> bool: ...


# Every live key middleware, weakly held so a middleware that goes out of scope
# (a test's, an old app's) does not keep its cache — or its model — alive. The
# revocation paths fan out through this rather than through a module-level
# cache, because each middleware owns its own model and connection.
#
# The key is a serial number, not id(). An id is recycled the moment an object
# is collected, so a middleware constructed after another died could land on
# the dead one's key — inheriting its entry, or being erased when the dead
# one's weakref callback finally ran. A serial is never reused, so one entry
# names one middleware for the life of the process.
live_middlewares: weakref.WeakValueDictionary[int, SignedKeyAuth] = (
    weakref.WeakValueDictionary()
)
_live_serial = itertools.count()
_live_lock = threading.Lock()
# Whether the process-wide authority-invalidation hook has been registered. One
# hook covers every middleware; see register_middleware for why it is not one
# per instance.
_roles_hook_registered = False


def register_middleware(middleware: SignedKeyAuth) -> int:
    """Add a middleware to the set revocation notifications fan out to.

    Returns the registry key, which the middleware keeps so
    :meth:`SignedKeyAuth.close` can release the entry deterministically.

    The authority-invalidation hook is registered once for the whole module
    rather than once per middleware. A bound method holds a strong reference to
    its instance and the hook registry never drops it, so registering one per
    middleware pinned every middleware ever constructed — and its model, and its
    database connection — for the life of the process, which is exactly what
    holding the registry weakly exists to prevent. The module-level hook fans
    out through this registry instead, so it holds nothing alive and an RBAC
    change still reaches every middleware that is.
    """
    global _roles_hook_registered
    with _live_lock:
        serial = next(_live_serial)
        live_middlewares[serial] = middleware
        register_hook = not _roles_hook_registered
        _roles_hook_registered = True
    # Outside _live_lock: the hook registry has a lock of its own, and taking
    # the two in a fixed nested order is a constraint worth not creating.
    if register_hook:
        register_session_invalidation_hook(_invalidate_all_authorities)
    return serial


def _live_of(kind: type[SignedKeyAuth]) -> list[SignedKeyAuth]:
    """Every live middleware that is a ``kind``."""
    with _live_lock:
        return [m for m in live_middlewares.values() if isinstance(m, kind)]


def _invalidate_all_authorities(user_id) -> None:
    """Session-invalidation hook: an RBAC change drops every live middleware's
    cached authorities.

    Dropping the whole map is both correct and the cheapest conservative choice
    — cheaper than indexing entries by user, on a path that runs once per
    personnel action.
    """
    for middleware in _live_of(SignedKeyAuth):
        middleware.drop_cached_roles()


def notify_revocation(
    kind: type[SignedKeyAuth],
    *,
    key_hash: str | None = None,
    org_id: int | None = None,
    user_id: int | None = None,
) -> None:
    """Drop the cached verification of every key the arguments could cover,
    in every live middleware of ``kind``."""
    for middleware in _live_of(kind):
        middleware.drop_cached(key_hash=key_hash, org_id=org_id, user_id=user_id)


def touch_anchor(last_used_at: datetime | None, now: float) -> float:
    """The middleware-clock time corresponding to a row's ``last_used_at``.

    Translates the wall-clock timestamp the row carries into the monotonic
    clock the cached throttle is measured on (``now`` is a reading of it), so
    a key already touched 40 seconds ago by another worker is not touched again
    for another 20 rather than immediately. A row never used has no anchor:
    touch at the next chance.
    """
    if last_used_at is None:
        return float("-inf")
    if last_used_at.tzinfo is None:
        last_used_at = last_used_at.replace(tzinfo=UTC)
    elapsed = delta_seconds(utc_now() - last_used_at)
    return now - max(elapsed, 0.0)


async def touch_last_used(model: type[SignedAPIKeyMixin], instance, db=None) -> bool:
    """Record that a key was just used, at most once per minute.

    Returns True when a write happened. The throttle is read off the row's own
    ``last_used_at`` rather than in-process state, so it holds across workers,
    processes and restarts instead of degrading to one write per worker per
    minute.
    """
    now = utc_now()
    previous = instance.last_used_at
    if previous is not None:
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=UTC)
        if delta_seconds(now - previous) < TOUCH_INTERVAL_SECONDS:
            return False
    qs = model.objects
    if db is not None:
        qs = qs.using(db)
    await qs.filter(id=instance.id).update(last_used_at=now)
    instance.last_used_at = now
    return True


def own_str(text: str) -> str:
    """A string equal to ``text`` that is a new object.

    Slicing and joining builds one; ``str(text)`` would hand back ``text``
    itself. Empty and one-character strings are the interpreter's own
    immortal singletons either way.
    """
    return text[:1] + text[1:] if len(text) > 1 else text


def own_int(value: int | None) -> int | None:
    """An int equal to ``value`` that is a new object (small ints are immortal
    and come back as themselves, which is just as good)."""
    return None if value is None else value + 0


def own_names(names: frozenset[str]) -> frozenset[str]:
    """A frozenset equal to ``names`` that is a new object.

    ``frozenset(names)`` would hand back ``names`` itself. Its members stay
    the shared strings, which costs nothing: a membership test finds an equal
    string by hash and compares it without taking a reference.
    """
    return frozenset([*names])


@dataclass(slots=True, init=False)
class FrontEntry:
    """One key as a thread's front holds it: what a hit needs, owned by this thread.

    ``principal`` is what ``request.user`` becomes, built from this thread's own
    copies of the cached facts and handed to every request this thread serves
    with the key until the entry expires — a principal is frozen, so one object
    answers them all. ``api_principal`` is what ``request.api_principal``
    becomes, for a middleware whose principal also names an organization; None
    leaves the request's own untouched. ``expiry`` is the earliest expiry of the
    shared entries it was derived from, so the copy never outlives what it
    copied. ``expires_at`` is the key's own expiry, re-checked on every hit
    exactly as the shared path checks it. ``verified`` is the shared entry,
    reached only when the touch throttle comes due (at most once a minute per
    thread), so ``last_used_at`` is still written once a minute per key rather
    than once per thread; ``last_touch`` is this thread's reading of that
    throttle.
    """

    principal: KeyPrincipal
    api_principal: KeyPrincipal | None
    expiry: float
    expires_at: datetime | None
    last_touch: float
    verified: KeyFacts

    def __init__(
        self,
        principal: KeyPrincipal,
        api_principal: KeyPrincipal | None,
        expiry: float,
        expires_at: datetime | None,
        last_touch: float,
        verified: KeyFacts,
    ) -> None:
        self.principal = principal
        self.api_principal = api_principal
        self.expiry = expiry
        self.expires_at = expires_at
        self.last_touch = last_touch
        self.verified = verified


@dataclass(slots=True)
class Admission:
    """What a subclass's :meth:`SignedKeyAuth._admit` decides for a verified key.

    ``principal`` becomes ``request.user`` (unless a session already identified
    the caller), ``api_principal`` becomes ``request.api_principal`` when it is
    not None, and ``expiry`` is the earliest expiry of every cached answer the
    principal was built from, so the thread's front copy never outlives any of
    them.
    """

    principal: KeyPrincipal
    api_principal: KeyPrincipal | None
    expiry: float


#: One thread's fronts, by the serial of the middleware that owns each.
ThreadFronts = dict[int, BoundedMap[str, FrontEntry]]


def release_fronts(
    serial: int,
    registered: list[tuple[ThreadFronts, BoundedMap[str, FrontEntry]]],
    lock: threading.Lock,
) -> None:
    """Take a middleware's fronts out of every thread that holds one.

    Run by ``close()``, and by the finalizer when a middleware nobody closed
    is collected, so a thread does not keep the fronts of a middleware that no
    longer exists. It names nothing about the middleware but its serial, so
    the finalizer holding it keeps nothing alive.
    """
    with lock:
        for owner, _front in registered:
            owner.pop(serial, None)
        registered.clear()


def extract_key(request, header: str, alt_header: str) -> str | None:
    """Pull a raw API key from the Authorization or alternate header.

    ``Authorization`` is read as ``Bearer <key>``; a value with any other scheme
    is ignored rather than misread as a key, so a session's ``Basic``/``Digest``
    header never reaches key verification.
    """
    raw = request.headers.get(header)
    if raw:
        scheme, _, value = raw.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
        if header != "authorization" and raw.strip():
            return raw.strip()
    if alt_header:
        alt = request.headers.get(alt_header)
        if alt and alt.strip():
            return alt.strip()
    return None


@dataclass
class SignedKeyAuth[E: KeyFacts, K, A](IdentityEstablisher):
    """Middleware base: a signed API key becomes the request's principal.

    No key on the request → pass through untouched (a session request is
    unaffected). A key that is forged, unknown, revoked or expired → 401: fail
    closed, never "anonymous". What else refuses, and with what, is the
    subclass's.

    Declares the :class:`~hyperdjango.middleware.ordering.IdentityEstablisher`
    capability: it resolves a credential into ``request.user``, so anything
    that reads the caller — a limiter keyed per caller, the usage meter, a
    tenant resolver — must be registered after it.

    Per-request cost on the authenticated path within ``cache_ttl_seconds``: no query,
    no signature arithmetic, no coroutine but the one ``call_next`` needs — a
    thread-slot read, two lookups in dictionaries this thread owns, a clock
    read and an expiry comparison. A miss costs the signature pre-check, the
    subclass's verification reads and — unless the owner's authority is still
    cached — its authority read. A forgery costs no query and no cache entry:
    the pre-check rejects it before either. ``last_used_at`` costs at most one
    UPDATE per key per minute, on hits and misses alike.

    Cache semantics: two maps, both bounded by ``cache_ttl_seconds`` and by
    ``KEY_CACHE_MAX_ENTRIES``, and both dropped together by every revocation
    path so there is one lifetime to reason about rather than two.

    The first maps the raw key string a caller presents to its reference hash.
    Deriving that hash is a signed-token decode, and for a valid key it is the
    most expensive thing on the request — far more than the lookup it feeds —
    so a repeat caller, which is what a machine client is, should not pay it
    again. It is a pure function of the raw string and the model's signing
    keys, so a stale entry is not a thing that exists; the map is dropped with
    the verified one anyway, so a revoked key's string is not held past its
    revocation. A raw key whose signature does not verify never reaches it: the
    pre-check raises the refusal from inside the factory, so nothing is stored.
    Neither does a well-signed key the database refuses — the memo is dropped
    when the verification behind it refuses, so a caller holding the signing
    secret cannot fill the map with keys that name nothing.

    The second maps a reference hash to what the key authorizes. Only a
    successful verification is cached: an unknown hash raises out of the
    factory and is never stored. Expiry is re-checked from the cached
    ``expires_at`` on every request, so an expiring key stops working on time
    rather than at the end of a TTL, and the entry is dropped when that check
    refuses. Revocation in this process takes effect when the write that
    revoked the key commits, through :func:`notify_revocation`; a revocation
    made by another process is bounded by ``cache_ttl_seconds`` instead, which is why
    the default is a few seconds.

    Per-thread front: the maps and the authority cache are shared by every
    server thread, and so is every entry they hand back. On this interpreter
    each of those reads is a reference count all the threads contend for,
    which held the one-key-from-every-thread shape to 15 % of the machine's
    control. So once a thread has answered a key from the maps, it keeps its
    OWN copy: a principal built from its own copies of the facts, in a front
    reached through a native thread slot, keyed by the raw key. A repeat call
    on that thread reads nothing another thread reads. The copy expires with
    the earliest of the entries it was built from, re-checks the key's own
    expiry on every hit exactly as the shared path does, and is dropped from
    every thread by every path that drops the shared entries — a store that
    raced an invalidation is refused under the same lock the invalidation
    holds — so the front changes the cost of a hit and nothing about what a hit
    may answer.

    Attributes:
        model: The concrete ``SignedAPIKeyMixin`` model to verify against.
        header: Primary header, read as ``Bearer <key>``.
        alt_header: Also accepted, read verbatim. Empty string disables it.
        touch: Whether to maintain ``last_used_at``.
        roles_ttl_seconds: Seconds an owner's authority is reused.
        cache_ttl_seconds: Seconds a verified key's facts, and the decode that names
            them, are reused. ``0`` disables caching entirely, so a revocation
            made by any process is in force on the next call. Left unset it
            comes from the subclass's setting, and is then held to the range
            that setting declares. Passed explicitly it is a decision made in
            code and only has to be a lifetime.
        db: Optional connection for the reads (default: the global one).
        clock: The monotonic clock every cache expiry and the ``last_used_at``
            throttle are read from. Production passes nothing; a test proving
            TTL behaviour passes one it can advance.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it reads the request's own header and establishes "
            "the identity a machine caller acts as, so it declares the "
            "IdentityEstablisher capability and everything that reads the "
            "caller orders itself against that."
        )
    )

    #: The outcome counter this kind of middleware reports to, labelled by
    #: ``result``. Declared by each subclass.
    outcomes: ClassVar[CounterVec]

    model: type[SignedAPIKeyMixin]
    header: str = "authorization"
    alt_header: str = "x-api-key"
    touch: bool = True
    roles_ttl_seconds: float = ROLES_TTL_SECONDS
    cache_ttl_seconds: float | None = None
    db: object | None = None
    clock: Callable[[], float] = MONOTONIC
    # The owner's authority, by whatever key the subclass reads it under.
    _roles: TTLCache[K, A] = field(init=False, repr=False, default=None)
    # Either the real cache or the no-op stand-in a zero TTL asks for; both
    # present the same surface, so nothing below this branches on which.
    _verified: TTLCache[str, E] | DisabledCache[str, E] = field(
        init=False, repr=False, default=None
    )
    _raw_hashes: TTLCache[str, str] | DisabledCache[str, str] = field(
        init=False, repr=False, default=None
    )
    # This middleware's key in the process-wide registry. Excluded from
    # comparison so two middlewares are still told apart by their configuration
    # rather than by the order they were built in.
    _serial: int = field(init=False, repr=False, compare=False, default=-1)
    # The per-thread fronts: every (thread's fronts, this middleware's front
    # in it) pair, the lock that orders a front store against an invalidation,
    # and the generation every invalidation bumps.
    _fronts: list[tuple[ThreadFronts, BoundedMap[str, FrontEntry]]] = field(
        init=False, repr=False, compare=False, default=None
    )
    _front_lock: threading.Lock = field(
        init=False, repr=False, compare=False, default=None
    )
    _front_gen: int = field(init=False, repr=False, compare=False, default=0)

    def __post_init__(self) -> None:
        # Read on every request and handed to the headers lookup, so pinned:
        # lower() builds a new string, and an ordinary string every thread
        # reads is a reference count they all contend for. Two short header
        # names per middleware — bounded by how many are ever built.
        self.header = immortal(self.header.lower())
        self.alt_header = immortal(self.alt_header.lower() if self.alt_header else "")
        # Capped like the other two: one entry per owner that has presented a
        # key, bounded by the number of distinct keys and so by the same
        # ceiling.
        self._roles = TTLCache(
            ttl=self.roles_ttl_seconds,
            max_entries=KEY_CACHE_MAX_ENTRIES,
            clock=self.clock,
        )
        self._build_extra_caches()
        self.cache_ttl_seconds = resolve_cache_ttl(
            self.cache_ttl_seconds,
            owner=type(self).__name__,
            setting=self._cache_ttl_setting_name(),
            read_setting=self._configured_cache_ttl,
        )
        if self.cache_ttl_seconds == 0:
            # Caching switched off: verify from the database every time, so a
            # revocation performed by any process is in force on the next call.
            self._verified = DisabledCache()
            self._raw_hashes = DisabledCache()
        else:
            # Capped: the keys are reference hashes, and a caller holding
            # thousands of distinct keys must not be able to grow the map
            # without bound.
            self._verified = TTLCache(
                ttl=self.cache_ttl_seconds,
                max_entries=KEY_CACHE_MAX_ENTRIES,
                clock=self.clock,
            )
            # Same ceiling for the same reason, and the same TTL: an entry here
            # exists only alongside a verified one, and both are dropped
            # together.
            self._raw_hashes = TTLCache(
                ttl=self.cache_ttl_seconds,
                max_entries=KEY_CACHE_MAX_ENTRIES,
                clock=self.clock,
            )
        self._fronts = []
        self._front_lock = threading.Lock()
        # Registration also wires the process-wide authority-invalidation hook,
        # so an RBAC change reaches the next API-key request instead of waiting
        # out the TTL.
        self._serial = register_middleware(self)
        weakref.finalize(
            self, release_fronts, self._serial, self._fronts, self._front_lock
        )

    # ── What a subclass answers ───────────────────────────────────────────

    def _build_extra_caches(self) -> None:
        """Build any authority cache beyond ``_roles``. None by default."""
        return None

    def _cache_ttl_setting_name(self) -> str:
        """The setting whose declared bounds hold the cache lifetime."""
        raise NotImplementedError

    def _configured_cache_ttl(self) -> float:
        """The cache lifetime as the setting names it, read as a literal."""
        raise NotImplementedError

    def _drop_authorities(self) -> None:
        """Drop every cached authority. The base holds ``_roles`` only."""
        self._roles.invalidate()

    async def _verify(self, reference_hash: str, request) -> E:
        """The uncached half: read the key row and whatever decides it.

        Refuses by raising (through :meth:`_refuse`), naming the cause, so a
        refusal is never cached.
        """
        raise NotImplementedError

    async def _check_entry(self, entry: E, request) -> None:
        """Refuse a cached entry for a reason re-read on every miss of the
        front (an organization out of service, say). Nothing by default."""
        return None

    async def _admit(self, entry: E, request, expiry: float) -> Admission:
        """Whose authority the key carries, now, as the principal it becomes.

        ``expiry`` is the earliest expiry of the verification maps' entries;
        the answer's must be no later.
        """
        raise NotImplementedError

    # ── Shared machinery ──────────────────────────────────────────────────

    async def _refuse(
        self, request, result: str, status: int, detail: str, context: str = ""
    ) -> None:
        """Count the refusal, record it, and raise it.

        One place, so the causes cannot drift back into being
        indistinguishable, and so adding one cannot forget to report it.
        ``context`` is appended to the security-log line; it names only what
        the caller's own valid key already disclosed to them.
        """
        self.outcomes.inc_tuple((result,))
        log = get_security_log()
        if log is not None:
            try:
                await log.log_from_request(
                    SecurityEvent.AUTH_REQUIRED,
                    request,
                    detail=f"api_key result={result}{context}",
                )
            # blind-except: recording a refusal must never turn it into a 500.
            # The refusal itself is the security control; the row is the record
            # of it.
            except Exception:
                _logger.exception("security log write failed for api_key refusal")
        raise HTTPException(status, detail)

    def close(self) -> None:
        """Release this middleware from the process-wide revocation fan-out.

        A process that rebuilds its middleware stack, and a test that builds
        one per case, would otherwise leave the old instance registered until
        the garbage collector reached it, and every revocation would fan out to
        middlewares nothing can reach. This makes the release immediate. The
        caches go with it: after ``close()`` nothing may be served from memory,
        so a middleware left installed by mistake fails safe by paying for a
        fresh verification rather than by trusting a stale one.
        """
        with _live_lock:
            live_middlewares.pop(self._serial, None)
        self._verified.invalidate()
        self._raw_hashes.invalidate()
        self._drop_authorities()
        self._clear_fronts()
        release_fronts(self._serial, self._fronts, self._front_lock)

    def drop_cached_roles(self) -> None:
        """Drop this middleware's cached authorities after an RBAC change."""
        self._drop_authorities()
        self._clear_fronts()

    def _clear_fronts(self) -> None:
        """Empty every thread's front, and refuse any store already in flight.

        Called after the shared maps are invalidated, never before: a fill that
        reads the generation after this bump must find those maps already
        emptied, and a fill that read it before is refused at its store. The
        fronts are other threads' dictionaries; clearing one is a rare write
        against its owner's reads, which dict operations make safe.
        """
        with self._front_lock:
            self._front_gen += 1
            for _owner, front in self._fronts:
                front.clear()

    def drop_cached(
        self,
        *,
        key_hash: str | None = None,
        org_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        """Drop this middleware's cached verifications for the named keys.

        ``key_hash`` drops exactly that key. ``org_id`` or ``user_id`` drops the
        whole map, authorities included: the cache is keyed by reference hash
        and revocation is rare, so clearing is both correct and cheaper than
        maintaining a second index on the hot path. No argument drops
        everything too.

        The raw-key memo goes whole in every case. It is keyed by the raw
        string, so there is no index from the hash a revocation names back to
        the strings that produce it; and clearing it is one map swap on a path
        that runs once per revocation. Keeping it would not serve a revoked key
        — the memo carries no authorization, only a hash — but it would give
        the two maps two different lifetimes, and leave a revoked key's raw
        string in memory after the revocation that was supposed to end it.
        """
        if key_hash is not None and org_id is None and user_id is None:
            self._verified.invalidate(key_hash)
        else:
            self._verified.invalidate()
            # A change of who may act (suspension, removal, deactivation)
            # changes what a key may do without touching RBAC, so the
            # authorities go with the verifications.
            self._drop_authorities()
        self._raw_hashes.invalidate()
        # Every principal a front holds was built from these maps and carries
        # the owner's authority, so any drop empties all of them.
        self._clear_fronts()

    async def _pre_check(self, raw: str, request) -> str:
        """The memoized half of verification: what stored hash this key names.

        Strips the display prefix and verifies the signature, which for a valid
        key is a signed-token decode and the most expensive step on the
        request. It touches no database, so a forgery is refused here for the
        price of the decode that failed.

        It refuses by raising for the same reason :meth:`_verify` does: the
        refusal travels out of the cache's factory, so a key that does not
        verify leaves no entry behind and the next attempt with it costs
        exactly what this one did.
        """
        reference_hash = self.model.reference_hash(raw)
        if reference_hash is None:
            await self._refuse(request, "forged", 401, INVALID_KEY_DETAIL)
        return reference_hash

    async def _touch(self, entry: E, now: float) -> None:
        """Refresh ``last_used_at`` at most once a minute, without reading it.

        The row's own timestamp is what the throttle was read from before the
        cache existed; on a hit there is no row, so the entry carries the time
        the write last happened. Stamping the entry BEFORE the await keeps a
        burst of concurrent hits to one UPDATE rather than one per request.
        ``now`` is a reading of the middleware's clock.
        """
        if now - entry.last_touch < TOUCH_INTERVAL_SECONDS:
            return
        entry.last_touch = now
        qs = self.model.objects
        if self.db is not None:
            qs = qs.using(self.db)
        await qs.filter(id=entry.key_id).update(last_used_at=utc_now())

    def _raw_key(self, request) -> str | None:
        """The raw key the request presents, or None: ``header`` as
        ``Bearer <key>``, else ``alt_header`` verbatim. A subclass that reads
        its key elsewhere (a declared transport) answers it here."""
        return extract_key(request, self.header, self.alt_header)

    async def __call__(self, request, call_next):
        raw = self._raw_key(request)
        if raw is None:
            return await call_next(request)

        now = self.clock()
        # The per-thread front: a key this thread has already answered, held
        # as this thread's own objects. Everything read from here to
        # call_next is owned by this thread, so a hit shares nothing — not the
        # maps, not their entries, not the facts inside them.
        fronts = _tls_get(FRONT_SLOT)
        if fronts is not None:
            front = fronts.get(self._serial)
            if front is not None:
                hit = front.get(raw)
                if hit is not None:
                    expires_at = hit.expires_at
                    if hit.expiry > now and (
                        expires_at is None or utc_now() <= expires_at
                    ):
                        api_principal = hit.api_principal
                        if api_principal is not None:
                            request.api_principal = api_principal
                        user = request.user
                        if user is None or not user.is_authenticated:
                            request.user = hit.principal
                        request.api_key_valid = True
                        self.outcomes.inc_tuple(("ok",))
                        if (
                            self.touch
                            and now - hit.last_touch >= TOUCH_INTERVAL_SECONDS
                        ):
                            hit.last_touch = now
                            await self._touch(hit.verified, now)
                            hit.last_touch = hit.verified.last_touch
                        return await call_next(request)
                    # Past its copy's lifetime, or past the key's own expiry:
                    # the shared path below decides, exactly as it did before
                    # the front existed, and refills or refuses.
                    front.pop(raw, None)
        return await self._authenticate(raw, request, call_next, now)

    async def _authenticate(self, raw: str, request, call_next, now: float):
        """The shared path: the two verification maps, then the authority.

        Reached by a key this thread's front does not hold. Each map is read
        synchronously first and awaited only on a miss, so a key another
        thread already verified costs no coroutine here either. A success is
        copied into this thread's front, unless an invalidation ran since this
        call began.
        """
        generation = self._front_gen

        # Signature first, always: a forged key is refused inside the factory,
        # having touched neither map and no database. What the memo saves on a
        # repeat call is the decode, not the decision — a key that does not
        # verify has no entry to be found in the first place.
        reference_hash = self._raw_hashes.peek(raw)
        if reference_hash is None:
            reference_hash = await self._raw_hashes.get(
                raw, lambda: self._pre_check(raw, request)
            )

        try:
            # A refusal raises out of the factory, so it is never stored:
            # caching "unknown" would make a newly issued key wait out a TTL,
            # and would let a caller holding the signing secret fill the map
            # with hashes of nothing.
            entry = self._verified.peek(reference_hash)
            if entry is None:
                entry = await self._verified.get(
                    reference_hash, lambda: self._verify(reference_hash, request)
                )
            # Re-checked every request off the cached expiry, so a key expiring
            # inside a TTL window stops working at its expiry, not at the
            # window's. The entry goes with the refusal: it can never become
            # valid again, and a client that keeps presenting it would
            # otherwise keep the entry marked as recently used, holding a slot
            # against keys that still work.
            if entry.expires_at is not None and utc_now() > entry.expires_at:
                self._verified.invalidate(reference_hash)
                await self._refuse(request, "expired", 401, INVALID_KEY_DETAIL)
            await self._check_entry(entry, request)
        except HTTPException:
            # Whatever the database said about this key, it is not one this
            # process should hold a memo for: the pre-check only proves a
            # signature, and a well-signed key naming no row is precisely what
            # a caller holding the signing secret can mint without limit.
            self._raw_hashes.invalidate(raw)
            raise

        admission = await self._admit(
            entry,
            request,
            min(
                self._raw_hashes.expiry_of(raw),
                self._verified.expiry_of(reference_hash),
            ),
        )
        principal = admission.principal
        api_principal = admission.api_principal
        if api_principal is not None:
            request.api_principal = api_principal
        # A session that already identified the caller is not overwritten: the
        # human stays the identity.
        user = request.user
        if user is None or not user.is_authenticated:
            request.user = principal
        # Derived from the same acceptance, so "a valid key is present" cannot
        # answer differently from "a principal is present".
        request.api_key_valid = True

        self.outcomes.inc_tuple(("ok",))

        if self.touch:
            await self._touch(entry, now)

        expiry = admission.expiry
        if expiry > now:
            self._store_front(
                raw,
                FrontEntry(
                    principal=principal,
                    api_principal=api_principal,
                    expiry=expiry,
                    expires_at=entry.expires_at,
                    last_touch=entry.last_touch,
                    verified=entry,
                ),
                generation,
            )

        return await call_next(request)

    def _store_front(self, raw: str, stored: FrontEntry, generation: int) -> None:
        """Keep ``stored`` in this thread's front, unless an invalidation ran.

        ``generation`` is what :attr:`_front_gen` read when the answer began.
        The comparison and the store happen under the lock every invalidation
        bumps it under, so an answer read before a revocation can never be
        stored after it.
        """
        fronts = _tls_get(FRONT_SLOT)
        if fronts is None:
            fronts = {}
            _tls_set(FRONT_SLOT, fronts)
        with self._front_lock:
            if self._front_gen != generation:
                return
            front = fronts.get(self._serial)
            if front is None:
                front = BoundedMap(FRONT_MAX_ENTRIES)
                fronts[self._serial] = front
                self._fronts.append((fronts, front))
            # The front holds itself to FRONT_MAX_ENTRIES, oldest out first.
            front[raw] = stored


pin_class(SignedKeyAuth)


# The middleware answers every key-authenticated request, and a hit hands the
# request what its front holds; each class is reached per request.
for _key_class in (SignedKeyAuth, FrontEntry, Admission):
    pin_class(_key_class)

del _key_class


__all__ = [
    "Admission",
    "FrontEntry",
    "KeyFacts",
    "KeyPrincipal",
    "SignedKeyAuth",
    "notify_revocation",
    "touch_last_used",
]
