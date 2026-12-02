"""
HyperDjango settings with defaults, validation, and environment loading.

All settings are namespaced under HYPERDJANGO_* in Django's settings.
Environment variables use HYPER_* prefix (e.g. HYPER_SECRET_KEY, HYPER_DEBUG).

Usage in Django settings.py:
    HYPERDJANGO_POOL_SIZE = 0          # 0 = auto-tune from THREAD_POOL_SIZE (+ headroom)
    HYPERDJANGO_POOL_MAX_QUERIES = 10000  # rotate connections after N queries (None = never)
    HYPERDJANGO_POOL_MAX_LIFETIME_SECONDS = 3600  # max connection age in seconds (None = no limit)
    HYPERDJANGO_CONNECT_TIMEOUT_MS = 10000    # ms — TCP connect timeout (non-blocking + poll)
    HYPERDJANGO_QUERY_TIMEOUT_MS = None       # ms — PostgreSQL statement_timeout (None = no limit)

Usage via environment:
    HYPER_SECRET_KEY=mysecret HYPER_DEBUG=true uv run hyper run

Usage via .env file (project root):
    SECRET_KEY=mysecret
    DEBUG=true
"""

import contextlib
import ipaddress
import json
import logging
import os
import pathlib
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import (
    SplitResult,
    parse_qsl,
    quote,
    urlencode,
    urlsplit,
)

# Django is an optional dependency. PEP 810 lazy imports bind its names
# here and import nothing until a probe below uses them, inside its try.
lazy from django.conf import settings as _django_conf_settings
lazy from django.test.signals import setting_changed as _django_setting_changed

from hyperdjango.capacity import (
    POOL_EXPLICIT_MAX,
    WORKER_AUTO_CEILING,
    WORKER_AUTO_MIN,
    WORKER_HARD_MAX,
    ThreadCapacity,
    ThreadCountSource,
    auto_workers,
    cpu_budget,
    detect_cores,
)
from hyperdjango.civil import zone_info
from hyperdjango.digits import ascii_digits
from hyperdjango.envfile import read_env_file
from hyperdjango.immortal_compat import immortal, immortalize_values, pin_constants
lazy from hyperdjango.connparams import split_authority as _split_authority

_logger = logging.getLogger("hyperdjango.conf")

#: The one spelling of "no value" (None) wherever a configuration value is
#: written as text: an environment variable (``HYPER_QUERY_TIMEOUT_MS=none``,
#: a site config's ``JOBS_WORKER_DEFAULT_TIMEOUT_SECONDS=none``), a TOML file
#: (``default_timeout_seconds = "none"``) and a command-line flag
#: (``--default-timeout-seconds none``). It names None only where None is a
#: declared value (a nullable setting, a ``T | None`` field or flag) and the
#: value is not text -- a text value's None is leaving it unsaid. Never an
#: empty value: an unset shell variable expands to empty, and a typo must not
#: silently remove a limit, so an empty value is refused like any other value
#: that is not one.
NONE_LITERAL: Final = "none"

# This module is ONE of the two sanctioned environment boundaries (the other is
# site_config.py). It is the single authority that turns HYPER_*/PG*/DATABASE_URL
# environment into settings; every other framework module reads values through
# get_setting()/resolve_database_url() and never touches os.environ directly.
# scripts/check_no_os_environ.py enforces this.

# ── Shared platform constants ──────────────────────────────────────────────────
# Used across multiple modules. Import from here to avoid magic number duplication.

# Time constants (seconds)
ONE_MINUTE = 60
ONE_HOUR = 3600
ONE_DAY = 86400

# Pagination
DEFAULT_PAGE_SIZE = 25
DEFAULT_MAX_PAGE_SIZE = 100

# Rate limiting
DEFAULT_RATE_LIMIT_MAX_REQUESTS = 100
DEFAULT_RATE_LIMIT_WINDOW = 60  # 1 minute

# Caching
DEFAULT_CACHE_TTL = 300  # 5 minutes
DEFAULT_MAX_CACHE_BYTES = 256 * 1024 * 1024  # 256 MB

# Performance monitoring
DEFAULT_SLOW_QUERY_THRESHOLD_MS = 100.0

# Content types
CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_FORM = "application/x-www-form-urlencoded"
CONTENT_TYPE_MULTIPART = "multipart/form-data"

# Headers
HEADER_CONTENT_TYPE = "content-type"

# Search
MAX_SEARCH_LENGTH = 200
MAX_REGEX_LENGTH = 100

# The spellings of a boolean, matched case-insensitively after stripping
# surrounding whitespace. "on" is included because HTML checkboxes submit
# `name=on` when checked; "" is false because an empty field is an unset flag.
# Nothing outside these two sets is a boolean.
TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})
FALSY_STRINGS = frozenset({"0", "false", "no", "off", ""})


# How much of a refused string a parse_bool refusal repeats back.
_BOOL_ECHO_CHARS = 32


def parse_bool(value: object) -> bool:
    """Read a value as a bool — the single source of truth for string→bool.

    Used by typed form bodies, forms, admin coercion, serializers, REST
    filters, settings and doctor checks so the rules never drift. Semantics:

    - An actual ``bool`` passes through unchanged, and so does the integer
      ``0`` or ``1`` (a JSON body or a Python setting may spell a flag so).
    - A ``str`` is matched case-insensitively, after stripping surrounding
      whitespace, against :data:`TRUTHY_STRINGS` (``1/true/yes/on``) and
      :data:`FALSY_STRINGS` (``0/false/no/off`` and the empty string).
    - Anything else raises ``ValueError`` naming the value. ``"banana"`` is
      not a spelling of false: reading every unrecognised string as ``False``
      turned a typo — ``HYPER_DEBUG=ture``, ``?active=flase``, a form field a
      client got wrong — into a value nobody sent, silently. Each caller turns
      the refusal into its own "refused by name" (a 400 naming the field, a
      form error, an ignored setting logged by its variable).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in TRUTHY_STRINGS:
            return True
        if text in FALSY_STRINGS:
            return False
    elif isinstance(value, int) and (value == 0 or value == 1):
        return value == 1
    # The value comes from a request as often as from a setting; its echo in the
    # refusal is cut to a length a message can carry.
    if isinstance(value, str):
        shown = repr(value[:_BOOL_ECHO_CHARS])
        if len(value) > _BOOL_ECHO_CHARS:
            shown += "…"
    else:
        shown = f"a value of type {type(value).__name__}"
    raise ValueError(
        f"{shown} is not a boolean (expected true/false, yes/no, on/off or 1/0)"
    )


def env_flag(name: str) -> bool:
    """A switch read from the environment variable ``name`` -- a runner or
    tool knob (``HYPER_TEST_NO_HOST_LOCK``), never a platform setting, which
    is read through :func:`get_setting`. Unset is False; set, it is
    :func:`parse_bool`'s reading, so ``1``/``true``/``yes``/``on`` all switch
    it on and a spelling that is not a boolean is refused naming the
    variable, where ``== "1"`` read ``true`` and ``ture`` alike as off."""
    # env-boundary: the caller's own knob, named by the caller.
    raw = os.environ.get(name)
    if raw is None:
        return False
    try:
        return parse_bool(raw)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc


WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})
METERING_BUCKETS = ("hourly", "daily", "monthly")

# Server worker pool. These are the NATIVE server's own bounds — capacity.py
# mirrors zig/src/server.zig and test_capacity_scaling pins that lockstep — so
# conf re-exports them rather than restating the numbers. Restating them is how
# the declared range came to disagree with the layer that enforces it: conf
# validated THREAD_POOL_SIZE against 128 while the server accepted up to 4096,
# so a legal value was rejected on the one path that goes through validation.
DEFAULT_THREAD_POOL_SIZE = WORKER_AUTO_MIN
MAX_THREAD_POOL_SIZE = WORKER_HARD_MAX

# The remaining native-server knobs. Every one of these is read by the Zig
# server, and every one is declared here so it can be set through settings and
# is bounds-checked before the server starts rather than silently clamped
# inside the native layer. The numbers MUST equal their Zig counterparts;
# test_native_config_bridge parses zig/src and pins each pair.
MIN_THREAD_STACK_SIZE = 256 * 1024  # server.zig MIN_STACK_SIZE
MAX_THREAD_STACK_SIZE = 1024 * 1024 * 1024  # fat-finger guard, not a Zig bound
MAX_REACTOR_COUNT = 64  # server.zig MAX_REACTOR_COUNT
DEFAULT_LISTEN_BACKLOG = 4096  # py.zig DEFAULT_LISTEN_BACKLOG
DEFAULT_SEND_TIMEOUT_MS = 30_000  # server.zig DEFAULT_SEND_TIMEOUT_MS
DEFAULT_IDLE_TIMEOUT_MS = 30_000  # server.zig DEFAULT_IDLE_TIMEOUT_MS
MAX_IDLE_TIMEOUT_MS = 7 * 24 * 60 * 60 * 1000  # server.zig MAX_IDLE_TIMEOUT_MS
DEFAULT_JSON_MAX_DEPTH = 1000  # json_parser.zig default_max_depth
MAX_JSON_MAX_DEPTH = 10_000  # json_parser.zig max_depth_ceiling
DEFAULT_WS_SEND_HIGH_WATER = 8 * 1024 * 1024  # websocket_server.zig default_hw
DEFAULT_WEBSOCKET_MAX_CONNECTIONS = (
    10_000  # websocket_server.zig DEFAULT_WS_MAX_CONNECTIONS
)

# How long the native server spends draining in-flight requests after SIGTERM
# before it stops waiting. Compiled into the server, mirrored here because the
# Python teardown — on_shutdown hooks, background-subsystem drain, pool
# disconnect — only begins once that drain returns, so anything that has to
# outlast the whole shutdown (a service manager's stop timeout) is this plus a
# budget for the Python half.
NATIVE_DRAIN_TIMEOUT_S = 30  # server.zig DRAIN_TIMEOUT_S

# The native span ring's own bounds. The ring finds a slot with an AND mask, so
# the capacity must be a power of two as well as inside the range; the native
# `configure` refuses anything else and the server does not start. The maximum
# is also what a span handle's slot field can name — the native layer derives
# the field width from it — and `_span_max_capacity()` / `_span_min_capacity()`
# publish both numbers so these mirrors are checked rather than assumed.
SPAN_RING_MIN_CAPACITY = 256  # span_ring.zig MIN_RING_CAPACITY
SPAN_RING_MAX_CAPACITY = 1 << 24  # span_ring.zig MAX_RING_CAPACITY

# ── Shard sizing for per-key striped in-memory maps ──────────────────────────
#
# Used by every structure that partitions a dict + lock by key hash so that
# unrelated keys never serialize against each other: the rate-limit backends
# and the WebSocket message limiter today.
#
# The multiplier is measured, not assumed. `scripts/bench_shared_cache.py`
# sweeps shard counts against thread counts on the real limiter; the results
# (logs/bench_shard_sweep.txt) show throughput still climbing well past the
# thread count, because what shards actually buy is not just lock exclusion —
# it is a lower probability that two threads touch the SAME shard object at
# all, and every shared object touched per operation costs a contended atomic
# refcount under free-threading. So the target is collision probability
# (threads/shards), which wants shards >> threads, not shards ~= threads.
#
# Measured on 10 cores, 5000 distinct keys, median of 2 x 1.5 s runs:
#
#     shards      4 threads   24 threads   48 threads
#     16            1.18 M      0.82 M       0.87 M
#     64            1.38 M      1.37 M       1.32 M
#     256           1.40 M      1.84 M       1.89 M
#     512           1.43 M      1.95 M       1.96 M
#
# 16 -> 512 is +138% at 24 threads and costs ~60 KB per limiter instance.
# Gains past 512 are inside jitter, so that is the cap. Low thread counts are
# flat across the whole range, so a large default never penalises small
# deployments.
#
# Derived from the resolved worker count rather than os.cpu_count() for two
# reasons: the contention is between concurrent REQUEST threads (the sweep
# varied threads at a fixed core count and the knee moved with threads), and
# the worker count is what the operator tunes. It is the RESOLVED count, not
# the THREAD_POOL_SIZE setting: on a machine the server auto-scales past the
# default, sizing the shard array from the setting would leave a 128-worker
# server striped for 24. This mirrors the POOL_SIZE auto-tune, which derives
# from the same source.
DEFAULT_SHARD_MULTIPLIER = 16
MIN_SHARD_COUNT = 16
MAX_SHARD_COUNT = 1024
# Below this many entries per shard, a bounded map spends its life evicting:
# the per-shard cap is `max_entries // shards`, so over-sharding a small cap
# turns an LRU into a thrash. Shard count is reduced until this holds.
MIN_ENTRIES_PER_SHARD = 64


def _next_power_of_two(n: int) -> int:
    """Smallest power of two >= n (>= 1). Shard counts are powers of two so
    the index can be `hash(key) & (n - 1)` instead of a modulo."""
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def resolve_shard_count(max_entries: int = 0) -> int:
    """Return the shard count for a per-key striped map.

    ``max_entries`` is the caller's hard cap on total tracked entries (0 =
    unbounded). When set, the result is reduced so each shard still gets at
    least ``MIN_ENTRIES_PER_SHARD`` of that budget — otherwise raising the
    shard count would shrink each shard's slice until it thrashes.

    An explicit ``SHARD_COUNT`` setting overrides the auto-tune entirely; it is
    still rounded up to a power of two and clamped to the supported range.
    """
    configured = int(get_setting("SHARD_COUNT") or 0)
    if configured > 0:
        shards = _next_power_of_two(configured)
    else:
        threads = resolve_thread_count().resolved
        shards = _next_power_of_two(threads * DEFAULT_SHARD_MULTIPLIER)
    shards = min(max(shards, MIN_SHARD_COUNT), MAX_SHARD_COUNT)

    if max_entries > 0:
        affordable = max_entries // MIN_ENTRIES_PER_SHARD
        if affordable < shards:
            # Round DOWN here: rounding up would violate the floor we are
            # enforcing. Never drop below MIN_SHARD_COUNT — a tiny cap is not
            # a reason to serialize every key on one lock.
            shards = max(MIN_SHARD_COUNT, _next_power_of_two(affordable + 1) >> 1)
    return shards


@dataclass(frozen=True, slots=True)
class ShutdownBudget:
    """How long a full graceful shutdown of this process can take.

    ``drain_seconds`` is the native server's own window for finishing in-flight
    requests after SIGTERM. ``hook_seconds`` is what the Python teardown needs
    AFTER that window closes: ``on_shutdown`` hooks, the background-subsystem
    drain, then every pool disconnect — none of which start until
    ``server.run()`` returns. ``stop_timeout_seconds`` is their sum, and it is
    the number a service manager must wait before it escalates to SIGKILL.
    """

    drain_seconds: int
    hook_seconds: int

    @property
    def stop_timeout_seconds(self) -> int:
        return self.drain_seconds + self.hook_seconds


def resolve_shutdown_budget() -> ShutdownBudget:
    """The shutdown budget for generated service units — the ONE authority.

    Both unit generators used to emit ``TimeoutStopSec=30``, the same literal as
    the native drain window, so systemd sent SIGKILL at the exact moment the
    drain gave up — before a single ``on_shutdown`` hook ran and before any pool
    disconnected. The failure only appears on a deployment whose in-flight
    requests actually use the whole drain window, which is the deployment
    graceful shutdown exists for. Deriving the stop timeout from the drain
    window plus a declared hook budget means the two cannot line up again, and
    an operator with slow shutdown hooks raises ``SHUTDOWN_HOOK_BUDGET_SECONDS``
    rather than editing generated units.
    """
    return ShutdownBudget(
        drain_seconds=NATIVE_DRAIN_TIMEOUT_S,
        hook_seconds=int(get_setting("SHUTDOWN_HOOK_BUDGET_SECONDS")),
    )


def resolve_thread_count() -> ThreadCapacity:
    """How many request worker threads this process runs — the ONE authority.

    Two numbers used to answer this question. ``THREAD_POOL_SIZE`` is what the
    operator asked for and defaults to the historic 24; the native server,
    handed no explicit value, sizes its pool from the machine's usable
    capacity instead (``capacity.auto_workers``). On anything bigger than the
    auto floor those disagree, and ten of the eleven callers took the static
    24 — including the one doctor check written to catch the pool/thread
    deadlock, which passed on a 64-worker box with a 40-connection pool while
    the excess workers would block forever in ``pool.acquire``.

    So this reproduces the native decision once, in the order the native
    server makes it, and returns the answer with its reasons attached. An
    explicit value wins verbatim (clamped only by the hard ceiling that guards
    a fat-finger); otherwise the capacity equation fills it in. "Explicit"
    means the same condition the settings->native bridge uses to decide there
    is something to publish: supplied by the environment or Django, or a
    ``DEFAULTS`` entry that is no longer the shipped default. The bridge then
    publishes ``resolved`` to the native server, so what starts and what every
    consumer sizes itself against are the same number by construction.

    This lives here rather than in ``capacity`` because the answer needs a
    setting, ``get_setting`` lives here, and ``capacity`` is imported by this
    module — the machine equation stays there, the settings half stays here.
    """
    requested = int(get_setting("THREAD_POOL_SIZE") or 0)
    cores = detect_cores()
    budget = cpu_budget(str(get_setting("CPU_BUDGET") or ""))
    pinned = requested > 0 and (
        is_explicitly_set("THREAD_POOL_SIZE") or requested != DEFAULT_THREAD_POOL_SIZE
    )
    if pinned:
        resolved = min(requested, WORKER_HARD_MAX)
        reason = (
            f"pinned at {requested}"
            if resolved == requested
            else f"pinned at {requested}, clamped to the hard maximum {WORKER_HARD_MAX}"
        )
        return ThreadCapacity(
            requested=requested,
            resolved=resolved,
            source=ThreadCountSource.PINNED,
            cores=cores,
            budget=budget,
            reason=reason,
        )
    resolved = auto_workers(budget)
    if resolved == budget:
        reason = f"auto from {cores} usable core(s), budget {budget}"
    elif resolved == WORKER_AUTO_MIN:
        reason = (
            f"auto from {cores} usable core(s), budget {budget}, raised to the "
            f"floor of {WORKER_AUTO_MIN}"
        )
    else:
        reason = (
            f"auto from {cores} usable core(s), budget {budget}, capped at the "
            f"auto ceiling of {WORKER_AUTO_CEILING}"
        )
    return ThreadCapacity(
        requested=requested,
        resolved=resolved,
        source=ThreadCountSource.AUTO,
        cores=cores,
        budget=budget,
        reason=reason,
    )


# Static files
STATIC_FILE_MAX_AGE = ONE_HOUR  # Cache-Control: max-age for static files
STATIC_FILE_IMMUTABLE_MAX_AGE = 365 * ONE_DAY  # 1 year for hashed/immutable files

# Time units
ONE_WEEK = 7 * ONE_DAY

# Test runner
TEST_TIMEOUT_SECONDS = 300


# ── Setting definition with validation metadata ──────────────────────────────


@dataclass(slots=True)
class SettingDefinition:
    """Validation metadata for a single setting."""

    name: str
    type: type  # int, str, bool, list, etc.
    default: object
    required: bool = False  # if True, must be set explicitly (in production)
    min_value: int | float | None = None
    max_value: int | float | None = None
    # What a value outside ``[min_value, max_value]`` means for THIS setting —
    # the one place that answer is written down.
    #
    # "refuse" (the default) drops the value and applies the shipped default,
    # because folding it into the range would be a different configuration than
    # the operator asked for and a worse one: ``MAX_BODY_SIZE=0`` clamped to its
    # minimum of 1 byte would 413 every request carrying a body, silently.
    #
    # "clamp" folds it in, for the settings whose ENFORCING layer already
    # clamps: the worker count and the pool size are resolved through
    # ``resolve_thread_count`` / ``capacity.resolve_pool_size``, which cap an
    # explicit value at the hard ceiling and say so in the reason they return.
    # Refusing there would contradict the resolver — a fat-fingered
    # ``HYPER_THREAD_POOL_SIZE=999999`` is meant to start a server at the
    # maximum, and refusing it instead silently starts one at the default.
    out_of_range: Literal["refuse", "clamp"] = "refuse"
    choices: frozenset[str] | None = None  # valid string values
    # Optional extra validator. Receives the resolved value and raises
    # ValueError with a clear message if the value is invalid. Used for
    # checks that can't be expressed as a simple range/choice (e.g. a
    # TIME_ZONE that must resolve via zoneinfo).
    validator: Callable[[object], None] | None = None
    description: str = ""
    # A duration (or count) whose "no limit" is None rather than a magic 0.
    # The env tier reads the literal ``none`` (``HYPER_<NAME>=none``,
    # :data:`NONE_LITERAL`) as None; every other tier passes None itself. An
    # empty value is not None: it is refused like any value that is not one.
    nullable: bool = False


# ── Custom setting validators ─────────────────────────────────────────────────


def _validate_time_zone(value: object) -> None:
    """Validate TIME_ZONE resolves to a real IANA zone.

    Resolved by :func:`hyperdjango.civil.zone_info`, the one zone authority,
    so a name this accepts is exactly a name every formatter and calendar
    accepts. Raises ValueError naming the bad zone if it can't be resolved,
    instead of silently accepting a misconfigured zone.
    """
    if not isinstance(value, str):
        raise ValueError(f"TIME_ZONE: {value!r} is not a zone name (a str)")
    try:
        zone_info(value)
    except ValueError as exc:
        raise ValueError(
            f"TIME_ZONE: {value!r} is not a valid time zone "
            f"(zoneinfo could not resolve it)"
        ) from exc


STORAGE_BACKEND_NAME_RE = immortal(re.compile(r"[a-z][a-z0-9_]{0,63}\Z"))


def _validate_cidr_list(value: object) -> None:
    """A list of CIDR network strings (``'127.0.0.1/32'``, ``'fd00::/8'``)."""
    if not isinstance(value, list):
        raise ValueError(
            f"expected a list of CIDR networks, got {type(value).__name__}"
        )
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{item!r} is not a CIDR network string")
        try:
            ipaddress.ip_network(item, strict=True)
        except ValueError as exc:
            raise ValueError(f"{item[:64]!r} is not a CIDR network: {exc}") from exc


def _validate_secret_list(value: object) -> None:
    """A list of non-empty secret strings."""
    if not isinstance(value, list):
        raise ValueError(f"expected a list of secrets, got {type(value).__name__}")
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError("every entry is a non-empty secret string")


def _validate_port_list(value: object) -> None:
    """A list of TCP port numbers, each 1..65535."""
    if not isinstance(value, list):
        raise ValueError(f"expected a list of ports, got {type(value).__name__}")
    for item in value:
        if (
            isinstance(item, bool)
            or not isinstance(item, int)
            or not 1 <= item <= 65535
        ):
            raise ValueError(f"{item!r} is not a TCP port (1..65535)")


def _validate_storage_backend_name(value: object) -> None:
    """DEFAULT_FILE_STORAGE is a backend NAME. Whether it is registered is
    answered by ``storage.default_storage()``, which runs after applications
    have registered theirs; here only the spelling is checked."""
    if not isinstance(value, str) or not STORAGE_BACKEND_NAME_RE.match(value):
        raise ValueError(
            f"DEFAULT_FILE_STORAGE: {str(value)[:64]!r} is not a storage backend "
            f"name (lowercase letters, digits and underscores, starting with a "
            f"letter — e.g. 'filesystem' or 'memory')"
        )


def _validate_api_key_prefix(value: object) -> None:
    """An API key display prefix: lowercase letters, digits and ``_``, starting
    with a letter and ending in ``_`` so the key after it reads apart."""
    text = str(value)
    if not (
        text.endswith("_")
        and text[:1].isalpha()
        and text.isascii()
        and all(c.islower() or ascii_digits(c) or c == "_" for c in text)
        and len(text) <= 32
    ):
        raise ValueError(
            f"ORG_API_KEY_PREFIX: {value!r} must be at most 32 lowercase "
            f"letters, digits and '_', starting with a letter and ending in "
            f"'_' (for example 'sk_org_')"
        )


#: The methods an Idempotency-Key may be honoured on. The safe methods are
#: absent because they have no effect for a key to deduplicate.
IDEMPOTENCY_ALLOWED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def parse_idempotency_methods(value: str) -> frozenset[str]:
    """The method set an ``IDEMPOTENCY_METHODS`` value names, or a refusal.

    One parser for the setting validator and for the middleware that reads the
    setting, so what validates is exactly what runs.
    """
    methods = frozenset(m.strip().upper() for m in value.split(",") if m.strip())
    if not methods:
        raise ValueError("IDEMPOTENCY_METHODS: names no method")
    unknown = methods - IDEMPOTENCY_ALLOWED_METHODS
    if unknown:
        raise ValueError(
            f"IDEMPOTENCY_METHODS: {sorted(unknown)} cannot carry an "
            f"Idempotency-Key; allowed: {sorted(IDEMPOTENCY_ALLOWED_METHODS)}"
        )
    return methods


def validate_idempotency_methods(value: object) -> None:
    """Refuse an ``IDEMPOTENCY_METHODS`` value the middleware would refuse."""
    if not isinstance(value, str):
        raise ValueError(f"IDEMPOTENCY_METHODS: expected a str, got {value!r}")
    parse_idempotency_methods(value)


def validate_span_ring_capacity(value: object) -> None:
    """Refuse a span ring capacity the native ring will refuse at boot.

    The ring locates a slot with an AND mask, so its capacity must be a power
    of two inside ``[SPAN_RING_MIN_CAPACITY, SPAN_RING_MAX_CAPACITY]``; the
    native ``configure`` raises otherwise and telemetry never starts.

    This is the one place that rule is written on the Python side. Telemetry
    bootstrap calls it before it configures the ring, the settings validator
    calls it through this setting's declaration, and ``hyper doctor`` calls it
    to grade ``TELEMETRY_SPAN_RING_CAPACITY`` — so the doctor cannot certify a
    capacity the boot it is predicting would reject, which is exactly what it
    used to do for 1000.
    """
    capacity = int(value)
    if capacity < SPAN_RING_MIN_CAPACITY or capacity > SPAN_RING_MAX_CAPACITY:
        raise ValueError(
            f"TELEMETRY_SPAN_RING_CAPACITY: {capacity} is outside "
            f"[{SPAN_RING_MIN_CAPACITY}, {SPAN_RING_MAX_CAPACITY}]"
        )
    if capacity & (capacity - 1):
        raise ValueError(
            f"TELEMETRY_SPAN_RING_CAPACITY: {capacity} is not a power of 2 "
            f"(the ring indexes slots with an AND mask)"
        )


SCRAPE_TOKEN_MIN_CHARS = 16
"""The shortest scrape token accepted — a credential, not a label."""

SCRAPE_SCHEME = "Scrape"
"""The ``Authorization`` scheme a scrape token travels under — declared with
the setting so the gate (``hyperdjango.telemetry.scrape``) and the doctor's
probe, which must run without the native extension, share one form."""


def scrape_token() -> str:
    """The configured scrape token (``TELEMETRY_SCRAPE_TOKEN``), "" for none."""
    return str(get_setting("TELEMETRY_SCRAPE_TOKEN"))


def scrape_token_fallbacks() -> tuple[str, ...]:
    """The previous scrape tokens still admitted (``TELEMETRY_SCRAPE_TOKEN_
    FALLBACKS``) while every scraper moves to the current one. Honoured only
    beside a current token: with none configured there is nothing to rotate
    from, and the no-token rule (``DEBUG`` only) applies."""
    if not scrape_token():
        return ()
    return tuple(
        str(token) for token in get_setting("TELEMETRY_SCRAPE_TOKEN_FALLBACKS")
    )


def scrape_authorization(token: str) -> str:
    """The ``Authorization`` header value that presents ``token``."""
    return f"{SCRAPE_SCHEME} {token}"


def validate_scrape_token(value: object) -> None:
    """Refuse a ``TELEMETRY_SCRAPE_TOKEN`` a scrape could not present.

    Empty is no token. Otherwise it travels in an HTTP header
    (``Authorization: Scrape <token>``), so it is visible ASCII with no
    whitespace, and it is a credential, so it is at least
    :data:`SCRAPE_TOKEN_MIN_CHARS` long.
    """
    if not isinstance(value, str):
        raise ValueError(f"TELEMETRY_SCRAPE_TOKEN: expected a str, got {type(value)}")
    if not value:
        return
    if not all("!" <= c <= "~" for c in value):
        raise ValueError(
            "TELEMETRY_SCRAPE_TOKEN: only visible ASCII (no spaces or control "
            "characters) can travel in an Authorization header"
        )
    if len(value) < SCRAPE_TOKEN_MIN_CHARS:
        raise ValueError(
            f"TELEMETRY_SCRAPE_TOKEN: {len(value)} characters is shorter than "
            f"the {SCRAPE_TOKEN_MIN_CHARS} a credential needs"
        )


def validate_scrape_token_fallbacks(value: object) -> None:
    """Refuse a ``TELEMETRY_SCRAPE_TOKEN_FALLBACKS`` entry a scrape could not
    present -- each held to :func:`validate_scrape_token` -- or an empty one
    (an empty entry is no token, so it can admit nothing)."""
    if not isinstance(value, list):
        raise ValueError(
            f"TELEMETRY_SCRAPE_TOKEN_FALLBACKS: expected a list, got {type(value)}"
        )
    for entry in value:
        if not isinstance(entry, str) or not entry:
            raise ValueError(
                "TELEMETRY_SCRAPE_TOKEN_FALLBACKS: every entry is a previous "
                "token (a non-empty string)"
            )
        validate_scrape_token(entry)


# ── Setting definitions registry ──────────────────────────────────────────────

#: The ``default`` of a setting whose default is a fresh random value minted
#: per process: DEFAULTS mints it, the settings reference prints this text.
RANDOM_PER_PROCESS = "<random per session>"

SETTING_DEFINITIONS: dict[str, SettingDefinition] = {
    # ── Database ──
    "POOL_SIZE": SettingDefinition(
        name="POOL_SIZE",
        type=int,
        default=0,
        min_value=0,
        max_value=POOL_EXPLICIT_MAX,
        # capacity.resolve_pool_size caps an explicit size at POOL_EXPLICIT_MAX
        # and reports that it did; the declared bound is that same ceiling, so
        # it folds here rather than refusing a pool the resolver would have run.
        out_of_range="clamp",
        description=(
            f"Connection pool size (0 = auto-tune; an explicit value is "
            f"clamped to {POOL_EXPLICIT_MAX})"
        ),
    ),
    "POOL_MIN_SIZE": SettingDefinition(
        name="POOL_MIN_SIZE",
        type=int,
        default=0,
        min_value=0,
        max_value=1024,
        description="Connections opened eagerly at pool creation (0 = minimum; the rest open on demand)",
    ),
    "POOL_MAX_QUERIES": SettingDefinition(
        name="POOL_MAX_QUERIES",
        type=int,
        default=10000,
        min_value=1,
        nullable=True,
        description=(
            "Close and replace a connection after this many queries -- a "
            "pooled one when it comes back, a worker thread's own before its "
            "next statement while idle (never inside a transaction block). "
            "None (`none`) turns query-count rotation off; 0 is refused."
        ),
    ),
    "POOL_MAX_LIFETIME_SECONDS": SettingDefinition(
        name="POOL_MAX_LIFETIME_SECONDS",
        type=int,
        default=3600,
        min_value=1,
        nullable=True,
        description=(
            "Close and replace a connection older than this many seconds -- a "
            "pooled one when it comes back, a worker thread's own before its "
            "next statement while idle (never inside a transaction block); "
            "what moves connections off an old primary left up read-only. "
            "None (`none`) turns age rotation off; 0 is refused."
        ),
    ),
    "CONNECT_TIMEOUT_MS": SettingDefinition(
        name="CONNECT_TIMEOUT_MS",
        type=int,
        default=10000,
        min_value=100,
        max_value=300000,
        description=(
            "The whole budget of one connect in ms: name resolution, TCP, "
            "TLS/GSS, authentication, the target_session_attrs probe and the "
            "retries within it, shared by every host of a failover list (each "
            "gets an equal share of what is left)."
        ),
    ),
    "DB_POOL_ACQUIRE_TIMEOUT_MS": SettingDefinition(
        name="DB_POOL_ACQUIRE_TIMEOUT_MS",
        type=int,
        default=10000,
        min_value=1,
        max_value=3600000,
        description=(
            "Max ms a thread waits for a pooled connection another thread "
            "holds (separate from CONNECT_TIMEOUT_MS); closing a pool wakes its "
            "waiters at once"
        ),
    ),
    "QUERY_TIMEOUT_MS": SettingDefinition(
        name="QUERY_TIMEOUT_MS",
        type=int,
        default=None,
        min_value=1,
        nullable=True,
        description="PostgreSQL statement_timeout in ms (None: unlimited)",
    ),
    "DB_TCP_KEEPALIVE": SettingDefinition(
        name="DB_TCP_KEEPALIVE",
        type=bool,
        default=True,
        description="TCP keepalive on every database socket (detects a dead peer)",
    ),
    "DB_TCP_KEEPALIVE_IDLE_SECONDS": SettingDefinition(
        name="DB_TCP_KEEPALIVE_IDLE_SECONDS",
        type=int,
        default=10,
        min_value=1,
        max_value=32767,
        description="Seconds of silence before the first keepalive probe",
    ),
    "DB_TCP_KEEPALIVE_INTERVAL_SECONDS": SettingDefinition(
        name="DB_TCP_KEEPALIVE_INTERVAL_SECONDS",
        type=int,
        default=5,
        min_value=1,
        max_value=32767,
        description="Seconds between keepalive probes",
    ),
    "DB_TCP_KEEPALIVE_COUNT": SettingDefinition(
        name="DB_TCP_KEEPALIVE_COUNT",
        type=int,
        default=3,
        min_value=1,
        max_value=127,
        description="Unanswered keepalive probes before the connection is declared dead",
    ),
    "DB_TCP_USER_TIMEOUT_MS": SettingDefinition(
        name="DB_TCP_USER_TIMEOUT_MS",
        type=int,
        default=30000,
        min_value=0,
        max_value=2147483647,
        description="Max ms sent data may stay unacknowledged before the connection is dropped (0 = kernel default)",
    ),
    "SETUP_DDL_LOCK_TIMEOUT_MS": SettingDefinition(
        name="SETUP_DDL_LOCK_TIMEOUT_MS",
        type=int,
        default=30000,
        min_value=1,
        max_value=86400000,
        description="Max ms a setup/repair schema statement waits for a table lock before it is refused, naming the backends holding it",
    ),
    "SETUP_LOCK_WAIT_SECONDS": SettingDefinition(
        name="SETUP_LOCK_WAIT_SECONDS",
        type=int,
        default=600,
        min_value=1,
        max_value=86400,
        description="Max seconds a setup waits for another setup of the same schema to finish (setups of one schema run one at a time) before it is refused, naming the session that holds it",
    ),
    "DATABASE_URL": SettingDefinition(
        name="DATABASE_URL",
        type=str,
        default="",
        description="PostgreSQL connection URL",
    ),
    "DB_OFFLOAD_WORKERS": SettingDefinition(
        name="DB_OFFLOAD_WORKERS",
        type=int,
        default=0,
        min_value=0,
        max_value=128,
        description=(
            "Max concurrent DB round-trips offloaded off a multiplexing event "
            "loop (shared WebSocket pool / HTTP reactor) so one query can't "
            "stall the loop's other connections. 0 = auto (min(cpu, 8)). "
            "Folded into the pool connection budget."
        ),
    ),
    "DB_HEALTHCHECK_ENABLED": SettingDefinition(
        name="DB_HEALTHCHECK_ENABLED",
        type=bool,
        default=False,
        description=(
            "Run a background pool heartbeat (SELECT 1) and publish its "
            "verdict as hyperdjango_db_pool_healthy with latency gauges. "
            "Off costs nothing: no thread and no metric series."
        ),
    ),
    "DB_HEALTHCHECK_INTERVAL_SECONDS": SettingDefinition(
        name="DB_HEALTHCHECK_INTERVAL_SECONDS",
        type=float,
        default=15.0,
        min_value=0.1,
        max_value=3600.0,
        description="Seconds between pool heartbeats",
    ),
    "DB_HEALTHCHECK_FAILURE_THRESHOLD": SettingDefinition(
        name="DB_HEALTHCHECK_FAILURE_THRESHOLD",
        type=int,
        default=3,
        min_value=1,
        max_value=1000,
        description=(
            "Consecutive failed heartbeats before the pool is reported unhealthy"
        ),
    ),
    "DB_SLOW_QUERY_LOG_ENABLED": SettingDefinition(
        name="DB_SLOW_QUERY_LOG_ENABLED",
        type=bool,
        default=False,
        description=(
            "Persist statements slower than the slow-query threshold to the "
            "hyper_slow_queries table, written off the query path by a "
            "background thread"
        ),
    ),
    # ── Security ──
    "SECRET_KEY": SettingDefinition(
        name="SECRET_KEY",
        type=str,
        default="",
        required=True,
        description="Secret key for sessions, CSRF, signing",
    ),
    "SECRET_KEY_FALLBACKS": SettingDefinition(
        name="SECRET_KEY_FALLBACKS",
        type=list,
        default=[],
        validator=_validate_secret_list,
        description=(
            "Previous SECRET_KEY values, newest first. EncryptedField "
            "decrypts a stored value under any of them (and SECRET_KEY), and "
            "encrypts only under SECRET_KEY; after a rotation run "
            "hyperdjango.fields.reencrypt_stored and drop a fallback once "
            "hyper doctor finds no value under it."
        ),
    ),
    "DEBUG": SettingDefinition(
        name="DEBUG",
        type=bool,
        default=False,
        description="Enable debug mode",
    ),
    "ALLOWED_HOSTS": SettingDefinition(
        name="ALLOWED_HOSTS",
        type=list,
        default=[],
        description="List of allowed hostnames",
    ),
    "SECURE_SSL_REDIRECT": SettingDefinition(
        name="SECURE_SSL_REDIRECT",
        type=bool,
        default=False,
        description="Redirect HTTP to HTTPS",
    ),
    "SECURE_HSTS_SECONDS": SettingDefinition(
        name="SECURE_HSTS_SECONDS",
        type=int,
        default=0,
        min_value=0,
        description="HSTS max-age in seconds (0 = disabled)",
    ),
    "SECURE_HSTS_INCLUDE_SUBDOMAINS": SettingDefinition(
        name="SECURE_HSTS_INCLUDE_SUBDOMAINS",
        type=bool,
        default=False,
        description="Include subdomains in HSTS",
    ),
    "SECURE_HSTS_PRELOAD": SettingDefinition(
        name="SECURE_HSTS_PRELOAD",
        type=bool,
        default=False,
        description="Enable HSTS preload",
    ),
    "SECURE_CONTENT_TYPE_NOSNIFF": SettingDefinition(
        name="SECURE_CONTENT_TYPE_NOSNIFF",
        type=bool,
        default=True,
        description="Set X-Content-Type-Options: nosniff",
    ),
    "SECURE_REFERRER_POLICY": SettingDefinition(
        name="SECURE_REFERRER_POLICY",
        type=str,
        default="same-origin",
        choices=frozenset(
            {
                "no-referrer",
                "no-referrer-when-downgrade",
                "origin",
                "origin-when-cross-origin",
                "same-origin",
                "strict-origin",
                "strict-origin-when-cross-origin",
                "unsafe-url",
            }
        ),
        description="Referrer-Policy header value",
    ),
    "SECURE_PROXY_SSL_HEADER": SettingDefinition(
        name="SECURE_PROXY_SSL_HEADER",
        type=str,
        default="",
        description="Header name indicating HTTPS behind proxy (e.g. X-Forwarded-Proto)",
    ),
    "SECURE_REDIRECT_EXEMPT": SettingDefinition(
        name="SECURE_REDIRECT_EXEMPT",
        type=list,
        default=[],
        description="Regex patterns exempt from SSL redirect",
    ),
    "SECURE_SSL_HOST": SettingDefinition(
        name="SECURE_SSL_HOST",
        type=str,
        default="",
        description="Host to redirect SSL to (empty = same host)",
    ),
    "SECURE_CROSS_ORIGIN_OPENER_POLICY": SettingDefinition(
        name="SECURE_CROSS_ORIGIN_OPENER_POLICY",
        type=str,
        default="same-origin",
        choices=frozenset({"same-origin", "same-origin-allow-popups", "unsafe-none"}),
        description="Cross-Origin-Opener-Policy header value",
    ),
    "SECURE_CSP": SettingDefinition(
        name="SECURE_CSP",
        type=dict,
        default={},
        description="Content Security Policy directives (empty = no CSP)",
    ),
    "X_FRAME_OPTIONS": SettingDefinition(
        name="X_FRAME_OPTIONS",
        type=str,
        default="DENY",
        choices=frozenset({"DENY", "SAMEORIGIN", ""}),
        description="X-Frame-Options header value",
    ),
    # ── CSRF ──
    "CSRF_COOKIE_SECURE": SettingDefinition(
        name="CSRF_COOKIE_SECURE",
        type=bool,
        default=False,
        description="Set Secure flag on CSRF cookie",
    ),
    "CSRF_COOKIE_HTTPONLY": SettingDefinition(
        name="CSRF_COOKIE_HTTPONLY",
        type=bool,
        default=True,
        description="Set HttpOnly flag on CSRF cookie",
    ),
    "CSRF_COOKIE_SAMESITE": SettingDefinition(
        name="CSRF_COOKIE_SAMESITE",
        type=str,
        default="Lax",
        choices=frozenset({"Strict", "Lax", "None"}),
        description="SameSite attribute for CSRF cookie",
    ),
    "CSRF_TRUSTED_ORIGINS": SettingDefinition(
        name="CSRF_TRUSTED_ORIGINS",
        type=list,
        default=[],
        description="List of trusted origins for CSRF validation",
    ),
    "CSRF_COOKIE_DOMAIN": SettingDefinition(
        name="CSRF_COOKIE_DOMAIN",
        type=str,
        default="",
        description="Domain for CSRF cookie (empty = current domain only)",
    ),
    "CSRF_COOKIE_NAME": SettingDefinition(
        name="CSRF_COOKIE_NAME",
        type=str,
        default="csrftoken",
        description="Name of the CSRF cookie",
    ),
    "CSRF_COOKIE_PATH": SettingDefinition(
        name="CSRF_COOKIE_PATH",
        type=str,
        default="/",
        description="Path for CSRF cookie",
    ),
    "CSRF_COOKIE_AGE_SECONDS": SettingDefinition(
        name="CSRF_COOKIE_AGE_SECONDS",
        type=int,
        default=31449600,
        min_value=0,
        description="CSRF cookie max age in seconds (default 1 year)",
    ),
    "CSRF_HEADER_NAME": SettingDefinition(
        name="CSRF_HEADER_NAME",
        type=str,
        default="X-CSRFToken",
        description="HTTP header name for CSRF token",
    ),
    # ── Cache ──
    "CACHE_BACKEND": SettingDefinition(
        name="CACHE_BACKEND",
        type=str,
        default="memory",
        choices=frozenset({"memory", "database"}),
        description="Cache backend type",
    ),
    "CACHE_TTL_SECONDS": SettingDefinition(
        name="CACHE_TTL_SECONDS",
        type=int,
        default=300,
        min_value=0,
        description="Default cache TTL in seconds",
    ),
    "CACHE_MAX_BYTES": SettingDefinition(
        name="CACHE_MAX_BYTES",
        type=int,
        default=256 * 1024 * 1024,
        min_value=0,
        description="Maximum cache size in bytes",
    ),
    "CACHE_KEY_PREFIX": SettingDefinition(
        name="CACHE_KEY_PREFIX",
        type=str,
        default="",
        description="Prefix for all cache keys",
    ),
    "CACHE_VERSION": SettingDefinition(
        name="CACHE_VERSION",
        type=int,
        default=1,
        min_value=1,
        description="Default cache version number",
    ),
    "QUERY_CACHE_VERSION_TTL_SECONDS": SettingDefinition(
        name="QUERY_CACHE_VERSION_TTL_SECONDS",
        type=float,
        default=0.0,
        min_value=0.0,
        description=(
            "Seconds a process may reuse a query-cache table-version counter "
            "read from a shared backend; 0 reads it on every cached query"
        ),
    ),
    # ── Auth and sessions ──
    "PASSWORD_HASHER": SettingDefinition(
        name="PASSWORD_HASHER",
        type=str,
        default="argon2id",
        choices=frozenset({"argon2id"}),
        description="Password hashing algorithm",
    ),
    "LOGIN_URL": SettingDefinition(
        name="LOGIN_URL",
        type=str,
        default="/login/",
        description="URL to redirect unauthenticated users to",
    ),
    "LOGIN_REDIRECT_URL": SettingDefinition(
        name="LOGIN_REDIRECT_URL",
        type=str,
        default="/",
        description="URL to redirect to after successful login",
    ),
    "LOGOUT_REDIRECT_URL": SettingDefinition(
        name="LOGOUT_REDIRECT_URL",
        type=str,
        default="/",
        description="URL to redirect to after logout",
    ),
    "PASSWORD_RESET_TIMEOUT_SECONDS": SettingDefinition(
        name="PASSWORD_RESET_TIMEOUT_SECONDS",
        type=int,
        default=259200,
        min_value=1,
        description="Password reset token validity in seconds (default 3 days)",
    ),
    "AUTH_PASSWORD_VALIDATORS": SettingDefinition(
        name="AUTH_PASSWORD_VALIDATORS",
        type=list,
        default=[],
        description="List of password validator class paths",
    ),
    "SESSION_COOKIE_AGE_SECONDS": SettingDefinition(
        name="SESSION_COOKIE_AGE_SECONDS",
        type=int,
        default=1209600,
        min_value=0,
        description="Session cookie max age in seconds",
    ),
    "AUTH_EPOCH_LOCAL_TTL_SECONDS": SettingDefinition(
        name="AUTH_EPOCH_LOCAL_TTL_SECONDS",
        type=float,
        default=1.0,
        min_value=0.0,
        description=(
            "Seconds a process may reuse a user's auth epoch read from a "
            "process-shared session store; the longest an authorization change "
            "made in another process can go unseen. 0 reads it on every "
            "authenticated request"
        ),
    ),
    "SESSION_COOKIE_SECURE": SettingDefinition(
        name="SESSION_COOKIE_SECURE",
        type=bool,
        default=True,
        description=(
            "Set the Secure flag on the session cookie: the one authority for "
            "it. On by default; turn it off only for a development server "
            "reached over plain HTTP"
        ),
    ),
    "SESSION_COOKIE_HTTPONLY": SettingDefinition(
        name="SESSION_COOKIE_HTTPONLY",
        type=bool,
        default=True,
        description="Set HttpOnly flag on session cookie",
    ),
    "SESSION_COOKIE_SAMESITE": SettingDefinition(
        name="SESSION_COOKIE_SAMESITE",
        type=str,
        default="Lax",
        choices=frozenset({"Strict", "Lax", "None"}),
        description="SameSite attribute for session cookie",
    ),
    "SESSION_COOKIE_NAME": SettingDefinition(
        name="SESSION_COOKIE_NAME",
        type=str,
        default="sessionid",
        description="Session cookie name",
    ),
    "SESSION_EXPIRE_AT_BROWSER_CLOSE": SettingDefinition(
        name="SESSION_EXPIRE_AT_BROWSER_CLOSE",
        type=bool,
        default=False,
        description="Expire session when browser closes",
    ),
    "SESSION_COOKIE_DOMAIN": SettingDefinition(
        name="SESSION_COOKIE_DOMAIN",
        type=str,
        default="",
        description="Domain for session cookie (empty = current domain only)",
    ),
    "SESSION_COOKIE_PATH": SettingDefinition(
        name="SESSION_COOKIE_PATH",
        type=str,
        default="/",
        description="Path for session cookie",
    ),
    "SESSION_SAVE_EVERY_REQUEST": SettingDefinition(
        name="SESSION_SAVE_EVERY_REQUEST",
        type=bool,
        default=False,
        description="Save session to DB on every request (not just when modified)",
    ),
    "PASSWORD_MIN_LENGTH": SettingDefinition(
        name="PASSWORD_MIN_LENGTH",
        type=int,
        default=8,
        min_value=1,
        max_value=128,
        description="Minimum password length",
    ),
    # ── App Secrets ──
    "CSRF_SECRET": SettingDefinition(
        name="CSRF_SECRET",
        type=str,
        default=RANDOM_PER_PROCESS,
        description="CSRF middleware signing secret (auto-generated if not set)",
    ),
    "SESSION_SECRET": SettingDefinition(
        name="SESSION_SECRET",
        type=str,
        default=RANDOM_PER_PROCESS,
        description="SessionAuth secret (auto-generated if not set)",
    ),
    "SESSION_SIGNING_KEY": SettingDefinition(
        name="SESSION_SIGNING_KEY",
        type=str,
        default=RANDOM_PER_PROCESS,
        description=(
            "Default TokenEngine signing key, used where the framework builds "
            "an engine an application did not supply — today, the signer for "
            "invitation tokens on an OrgService constructed without one. An "
            "installed organization layer signs with the application's own "
            "SessionAuth engine instead, so this is the fallback for a service "
            "built by hand. Auto-generated per process when unset, which is "
            "portable across neither processes nor restarts: set it in any "
            "deployment that runs more than one."
        ),
    ),
    "ADMIN_SECRET": SettingDefinition(
        name="ADMIN_SECRET",
        type=str,
        default=RANDOM_PER_PROCESS,
        description="HyperAdmin panel secret (auto-generated if not set)",
    ),
    # ── User API keys ──
    "USER_API_KEY_CACHE_TTL_SECONDS": SettingDefinition(
        name="USER_API_KEY_CACHE_TTL_SECONDS",
        type=int,
        default=5,
        min_value=0,
        max_value=300,
        description=(
            "Seconds UserAPIKeyAuth reuses a verified user-owned API key's "
            "immutable facts (key id, owner, scopes, expiry) instead of "
            "re-reading them. A forged key is refused by the signature "
            "pre-check and never reaches the cache, expiry is re-checked on "
            "every request, and revocation in this process drops the affected "
            "entries at once; this bound covers only a revocation made by "
            "another process. 0 disables the cache entirely. The maximum is "
            "300 because this number IS the cross-process revocation window."
        ),
    ),
    "USER_API_KEY_MAX_LIFETIME_SECONDS": SettingDefinition(
        name="USER_API_KEY_MAX_LIFETIME_SECONDS",
        type=int,
        default=31536000,
        min_value=60,
        max_value=315360000,
        description=(
            "Furthest ahead, in seconds, that a user-owned API key minted by "
            "mint_user_api_key (and the routes mount_user_api_key_routes "
            "installs) may expire. A key is a bearer credential that outlives "
            "the session that minted it, so every key expires: a mint that "
            "names no lifetime gets this one, and one asking for more is "
            "refused by name. Default one year; at most ten."
        ),
    ),
    "USER_API_KEY_MAX_ACTIVE": SettingDefinition(
        name="USER_API_KEY_MAX_ACTIVE",
        type=int,
        default=20,
        min_value=1,
        max_value=1000,
        description=(
            "Most live (active and unexpired) user-owned API keys one account "
            "may hold. A mint past it is refused with 409 until a key is "
            "revoked or expires, so neither a script in a loop nor a stolen "
            "session can fill the key table, and the key listing stays one "
            "bounded page."
        ),
    ),
    # ── App Secrets ──
    "PUBLIC_ID_SECRETS": SettingDefinition(
        name="PUBLIC_ID_SECRETS",
        type=list,
        default=[],
        description=(
            "Secrets the HMAC keys of signed opaque ids (IDMixin, "
            "IDMode.SIGNED) are derived from, newest first: the first signs, "
            "every one verifies, so rotating is prepending a new secret and "
            "keeping the old one until the ids it signed may be forgotten. "
            "Each model's key is derived from each secret and the model's "
            "table, so one secret never signs two models' ids alike. Empty = "
            "SECRET_KEY alone. With neither set, a DEBUG process signs with a "
            "per-process key (ids do not survive a restart) and a production "
            "process refuses to sign."
        ),
    ),
    "API_KEY_SECRETS": SettingDefinition(
        name="API_KEY_SECRETS",
        type=list,
        default=[],
        description=(
            "Secrets the HMAC signing keys of signed API keys "
            "(SignedAPIKeyMixin models whose TokenConfig.keys is "
            "signing.api_key_signing_keys(table)) are derived from, newest "
            "first: the first signs, every one verifies, so rotating is "
            "prepending a new secret and keeping the old one while the keys it "
            "signed are still in use. Each model's key is derived from each "
            "secret and the model's table. Empty = SECRET_KEY alone. With "
            "neither set, a DEBUG process signs with a per-process key (keys do "
            "not survive a restart) and a production process refuses to sign."
        ),
    ),
    "SESSION_SIGNING_KEYS": SettingDefinition(
        name="SESSION_SIGNING_KEYS",
        type=list,
        default=[],
        description=(
            "Secrets the keys of session cookies (SessionAuth.from_settings) "
            "and of their session auth hashes are derived from, newest first: "
            "the first signs every new cookie, every one still verifies, so "
            "rotating is prepending a new secret and keeping the old one until "
            "the sessions it signed have expired. Empty = SECRET_KEY alone. "
            "With neither set, a DEBUG process signs with a per-process key "
            "(sessions do not survive a restart) and a production process "
            "refuses to start, naming this setting."
        ),
    ),
    "CURSOR_SECRET": SettingDefinition(
        name="CURSOR_SECRET",
        type=str,
        default="",
        description=(
            "Cursor-pagination signing secret. Empty falls back to SECRET_KEY, "
            "then an ephemeral per-process key (cursors won't survive restarts)."
        ),
    ),
    # ── Seed credentials ──
    "SEED_PASSWORD": SettingDefinition(
        name="SEED_PASSWORD",
        type=str,
        default="",
        description="Global password for all seed users (empty = random per user)",
    ),
    "ADMIN_PASSWORD": SettingDefinition(
        name="ADMIN_PASSWORD",
        type=str,
        default="",
        description="Password for hyper_users admin (empty = random, printed at seed time)",
    ),
    "SUPERUSER_PASSWORD": SettingDefinition(
        name="SUPERUSER_PASSWORD",
        type=str,
        default="",
        description="Password for `createsuperuser --noinput` (env-only in practice)",
    ),
    # ── Commands ──
    "COMMANDS": SettingDefinition(
        name="COMMANDS",
        type=str,
        default="",
        description=(
            "Comma-separated extra command-module paths for `hyper` command "
            "discovery (in addition to the default 'commands' package)."
        ),
    ),
    # ── Server ──
    "PORT": SettingDefinition(
        name="PORT",
        type=int,
        default=8000,
        min_value=1,
        max_value=65535,
        description="Server listen port",
    ),
    "HOST": SettingDefinition(
        name="HOST",
        type=str,
        default="127.0.0.1",
        description="Server listen host",
    ),
    "CORS_ORIGINS": SettingDefinition(
        name="CORS_ORIGINS",
        type=list,
        default=[],
        description="CORS allowed origins list (empty = no cross-origin requests)",
    ),
    "WS_ALLOWED_ORIGINS": SettingDefinition(
        name="WS_ALLOWED_ORIGINS",
        type=list,
        default=[],
        description=(
            "Cross-origin WebSocket allowlist (CSWSH defense). Same-origin "
            "connections are always allowed; empty = same-origin only; '*' = any."
        ),
    ),
    # ── Multi-Tenancy ──
    "TENANT_STRICT": SettingDefinition(
        name="TENANT_STRICT",
        type=bool,
        default=True,
        description=(
            "Fail closed: a TenantMixin model queried with no active tenant "
            "context (and not .unscoped()) returns zero rows instead of all "
            "tenants' data. Set False only for non-security multi-tenant apps."
        ),
    ),
    "TENANT_STATUS_TTL_SECONDS": SettingDefinition(
        name="TENANT_STATUS_TTL_SECONDS",
        type=float,
        default=5.0,
        min_value=0.0,
        max_value=3600.0,
        description=(
            "Seconds each thread caches a tenant's existence and suspension "
            "for the verified resolvers. Bounds how long a suspension takes to "
            "reach every thread; 0 reads the status source on every request."
        ),
    ),
    # ── Organizations ──
    "ORG_MEMBERSHIP": SettingDefinition(
        name="ORG_MEMBERSHIP",
        type=str,
        default="multi",
        choices=frozenset({"multi", "single"}),
        description=(
            "How many organizations one user may belong to. 'multi' = many "
            "(a global account switching between organizations); 'single' = "
            "exactly one (an organization-first product), where a second "
            "membership is refused by the membership authority."
        ),
    ),
    "ORG_SIGNUP": SettingDefinition(
        name="ORG_SIGNUP",
        type=str,
        default="open",
        choices=frozenset({"open", "invite"}),
        description=(
            "How organizations come into existence. 'open' = any authenticated "
            "user may create one; 'invite' = users join only through an invite "
            "and organization creation requires a privileged actor."
        ),
    ),
    "ORG_PERSONAL": SettingDefinition(
        name="ORG_PERSONAL",
        type=bool,
        default=False,
        description=(
            "Auto-create a personal organization for each new user. Requires "
            "ORG_MEMBERSHIP='multi', since a personal organization is an "
            "additional membership."
        ),
    ),
    "ORG_REQUIRE": SettingDefinition(
        name="ORG_REQUIRE",
        type=bool,
        default=True,
        description=(
            "Fail closed: an authenticated request that resolves to no "
            "organization is denied rather than served without organization "
            "context. Set False for products where organizations are optional."
        ),
    ),
    "ORG_DIRECT_ADD": SettingDefinition(
        name="ORG_DIRECT_ADD",
        type=bool,
        default=False,
        description=(
            "Let an organization administrator add an existing user as an "
            "active member without that user's acceptance. Off by default: "
            "adding somebody who is not yet a member issues an invitation "
            "bound to their account, which they accept. A site superuser or "
            "an account holding organization.operate adds directly either way."
        ),
    ),
    "ORG_INVITES_RESERVE_SEATS": SettingDefinition(
        name="ORG_INVITES_RESERVE_SEATS",
        type=bool,
        default=False,
        description=(
            "Count every live invitation against the plan's seats, so an "
            "invitation is refused when accepting it could not be honoured, "
            "instead of the invitee signing up and then being refused."
        ),
    ),
    "ORG_ALLOW_SWITCH": SettingDefinition(
        name="ORG_ALLOW_SWITCH",
        type=bool,
        default=True,
        description=(
            "Honor an explicit organization selection from the request (header "
            "or path). When False the active organization is whatever the "
            "session established and client selection is ignored."
        ),
    ),
    "ORG_HEADER": SettingDefinition(
        name="ORG_HEADER",
        type=str,
        default="x-org-id",
        description=(
            "Request header carrying an explicit organization selection, as a "
            "slug or an id. Must be lowercase, matching the normalized header "
            "names the request layer exposes."
        ),
    ),
    "ORG_PATH_PREFIX": SettingDefinition(
        name="ORG_PATH_PREFIX",
        type=str,
        default="",
        description=(
            "Routing prefix for organization-scoped URLs, e.g. '/o/' for "
            "/o/{slug}/... . Must start and end with '/'; empty disables "
            "path-based organization selection."
        ),
    ),
    "ORG_EXEMPT_PATHS": SettingDefinition(
        name="ORG_EXEMPT_PATHS",
        type=str,
        default="",
        description=(
            "Comma-separated request-path prefixes that ORG_REQUIRE does not "
            "apply to, e.g. '/onboarding/,/api/invites/'. An authenticated "
            "user who belongs to no organization reaches these unscoped "
            "instead of being denied, which is what lets a fresh invitee "
            "accept an invitation or create their first organization. Every "
            "other path stays fail-closed. Each prefix must start with '/'."
        ),
    ),
    "ORG_API_KEY_CACHE_TTL_SECONDS": SettingDefinition(
        name="ORG_API_KEY_CACHE_TTL_SECONDS",
        type=int,
        default=5,
        min_value=0,
        max_value=300,
        description=(
            "Seconds OrgAPIKeyAuth reuses a verified organization API key's "
            "immutable facts (key id, organization, creator, scopes, expiry) "
            "instead of re-reading them, turning a repeat call from a machine "
            "client into a zero-query request. A forged key is refused by the "
            "signature pre-check and never reaches the cache, expiry is "
            "re-checked on every request, and revocation in this process drops "
            "the affected entries at once; this bound covers only a revocation "
            "made by another process. 0 disables the cache entirely: every "
            "request re-reads the key, so a revocation made by any process "
            "takes effect on the very next call. The maximum is 300 because "
            "this number IS the cross-process revocation window — a larger one "
            "means a key revoked elsewhere keeps authenticating for that long, "
            "which is not a tuning decision a deployment should be able to "
            "make silently."
        ),
    ),
    "ORG_INVITES_PER_HOUR": SettingDefinition(
        name="ORG_INVITES_PER_HOUR",
        type=int,
        default=100,
        min_value=1,
        max_value=1_000_000,
        nullable=True,
        description=(
            "Most invitations one organization may send — issue or resend — "
            "in any hour, counted from its own audit trail under its row lock, "
            "so the count is exact across processes and survives a restart. "
            "An invitation is an email a stranger receives in the "
            "organization's name, so an organization that can send without "
            "limit is a spam relay; past the limit OrgService refuses with "
            "InviteRateLimitError (429). None (`none`) is no limit; 0 is "
            "refused."
        ),
    ),
    "ORG_API_KEY_MAX_LIFETIME_SECONDS": SettingDefinition(
        name="ORG_API_KEY_MAX_LIFETIME_SECONDS",
        type=int,
        default=None,
        min_value=1,
        nullable=True,
        description=(
            "Furthest ahead, in seconds, that an organization API key's "
            "expires_at may be set by OrgService.create_api_key. A key is a "
            "bearer credential that outlives the session that minted it, so a "
            "deployment with a rotation policy states it here and the write "
            "authority enforces it — 31536000 for 'no key lives past a year'. "
            "None, the default, imposes no maximum: an expiry is still required "
            "to be a readable timestamp in the future, which is the part that "
            "was never checked at all."
        ),
    ),
    "ORG_API_KEY_PREFIX": SettingDefinition(
        name="ORG_API_KEY_PREFIX",
        type=str,
        default="sk_org_",
        validator=_validate_api_key_prefix,
        description=(
            "The display prefix every key of hyperdjango.orgs.keys.OrgAPIKey "
            "(the platform's organization key model) begins with, read when "
            "that module is imported. It names the kind of credential in a "
            "log line or a leaked-secret scan and is not part of what is "
            "verified; the signature is. Lowercase letters, digits and '_', "
            "ending in '_'."
        ),
    ),
    "ORG_SESSION_MAX_MEMBERSHIPS": SettingDefinition(
        name="ORG_SESSION_MAX_MEMBERSHIPS",
        type=int,
        default=50,
        min_value=1,
        nullable=True,
        description=(
            "Most membership entries materialized into one session. Every "
            "entry travels with the session — into its store row, and into the "
            "cookie when the store is cookie-backed — so a user in thousands "
            "of organizations would otherwise make every session proportional "
            "to a number the deployment does not control. The active "
            "organization is always kept; the rest fill the budget in "
            "organization-id order. A membership outside the cap is still a "
            "membership: switching into it reads it from the database and "
            "rebuilds the session with it active. None (`none`) is no cap; "
            "0 is refused."
        ),
    ),
    # ── Rate Limiting ──
    "RATE_LIMIT_REQUESTS": SettingDefinition(
        name="RATE_LIMIT_REQUESTS",
        type=int,
        default=120,
        min_value=1,
        description="Rate limit: requests per window",
    ),
    "RATE_LIMIT_WINDOW_SECONDS": SettingDefinition(
        name="RATE_LIMIT_WINDOW_SECONDS",
        type=int,
        default=60,
        min_value=1,
        description="Rate limit: window in seconds",
    ),
    "RATE_LIMIT_BACKEND": SettingDefinition(
        name="RATE_LIMIT_BACKEND",
        type=str,
        default="memory",
        choices=frozenset({"memory", "database"}),
        description=(
            "Where the process's action limiter (ratelimit.rate_limiter(), "
            "Require.rate) counts: this process's memory, or the shared "
            "hyper_rate_limits table every process counts in."
        ),
    ),
    # ── Embeddings ──
    "EMBEDDINGS_API_URL": SettingDefinition(
        name="EMBEDDINGS_API_URL",
        type=str,
        default="",
        description="OpenAI-compatible embeddings API endpoint",
    ),
    "EMBEDDINGS_API_KEY": SettingDefinition(
        name="EMBEDDINGS_API_KEY",
        type=str,
        default="",
        description="Embeddings API key",
    ),
    "EMBEDDINGS_MODEL": SettingDefinition(
        name="EMBEDDINGS_MODEL",
        type=str,
        default="text-embedding-3-small",
        description="Embedding model name",
    ),
    "EMBEDDINGS_VECTOR_DIM": SettingDefinition(
        name="EMBEDDINGS_VECTOR_DIM",
        type=int,
        default=1536,
        min_value=1,
        description="Embedding vector dimension",
    ),
    # ── Features ──
    "LOAD_TEST": SettingDefinition(
        name="LOAD_TEST",
        type=bool,
        default=False,
        description="Disable rate limiting for load tests",
    ),
    # ── Email ──
    "EMAIL_HOST": SettingDefinition(
        name="EMAIL_HOST",
        type=str,
        default="localhost",
        description="SMTP server hostname",
    ),
    "EMAIL_PORT": SettingDefinition(
        name="EMAIL_PORT",
        type=int,
        default=25,
        min_value=1,
        max_value=65535,
        description="SMTP server port",
    ),
    "EMAIL_HOST_USER": SettingDefinition(
        name="EMAIL_HOST_USER",
        type=str,
        default="",
        description="SMTP authentication username",
    ),
    "EMAIL_HOST_PASSWORD": SettingDefinition(
        name="EMAIL_HOST_PASSWORD",
        type=str,
        default="",
        description="SMTP authentication password",
    ),
    "EMAIL_USE_TLS": SettingDefinition(
        name="EMAIL_USE_TLS",
        type=bool,
        default=False,
        description="Use STARTTLS for SMTP",
    ),
    "EMAIL_USE_SSL": SettingDefinition(
        name="EMAIL_USE_SSL",
        type=bool,
        default=False,
        description="Use implicit TLS/SSL for SMTP",
    ),
    "EMAIL_BACKEND": SettingDefinition(
        name="EMAIL_BACKEND",
        type=str,
        default="smtp",
        choices=frozenset({"smtp", "console", "memory"}),
        description="Email sending backend",
    ),
    "DEFAULT_FROM_EMAIL": SettingDefinition(
        name="DEFAULT_FROM_EMAIL",
        type=str,
        default="webmaster@localhost",
        description="Default From: email address",
    ),
    "EMAIL_SUBJECT_PREFIX": SettingDefinition(
        name="EMAIL_SUBJECT_PREFIX",
        type=str,
        default="[HyperDjango] ",
        description="Subject prefix for outgoing emails",
    ),
    "EMAIL_TIMEOUT_SECONDS": SettingDefinition(
        name="EMAIL_TIMEOUT_SECONDS",
        type=int,
        default=30,
        min_value=1,
        max_value=300,
        description="SMTP connection timeout in seconds",
    ),
    "EMAIL_SSL_CERTFILE": SettingDefinition(
        name="EMAIL_SSL_CERTFILE",
        type=str,
        default="",
        description="Path to SSL certificate file for SMTP",
    ),
    "EMAIL_SSL_KEYFILE": SettingDefinition(
        name="EMAIL_SSL_KEYFILE",
        type=str,
        default="",
        description="Path to SSL key file for SMTP",
    ),
    "SERVER_EMAIL": SettingDefinition(
        name="SERVER_EMAIL",
        type=str,
        default="root@localhost",
        description="Email address for error notification messages",
    ),
    # ── Static Files ──
    "STATIC_URL": SettingDefinition(
        name="STATIC_URL",
        type=str,
        default="/static/",
        description="URL prefix for static files",
    ),
    "STATIC_ROOT": SettingDefinition(
        name="STATIC_ROOT",
        type=str,
        default="",
        description="Filesystem path for collected static files",
    ),
    "STATIC_MAX_AGE_SECONDS": SettingDefinition(
        name="STATIC_MAX_AGE_SECONDS",
        type=int,
        default=3600,
        min_value=0,
        description="Cache-Control max-age for static files",
    ),
    "STATICFILES_DIRS": SettingDefinition(
        name="STATICFILES_DIRS",
        type=list,
        default=[],
        description="Additional directories for static file finders",
    ),
    # ── Media and storage ──
    "MEDIA_URL": SettingDefinition(
        name="MEDIA_URL",
        type=str,
        default="/media/",
        description="URL prefix for user-uploaded media files",
    ),
    "MEDIA_ROOT": SettingDefinition(
        name="MEDIA_ROOT",
        type=str,
        default="",
        description="Filesystem path for user-uploaded files",
    ),
    "DEFAULT_FILE_STORAGE": SettingDefinition(
        name="DEFAULT_FILE_STORAGE",
        type=str,
        default="filesystem",
        validator=_validate_storage_backend_name,
        description=(
            "Storage backend default_storage() builds: filesystem, memory, or "
            "a name added with register_storage_backend"
        ),
    ),
    # ── Request bounds ──
    "REQUEST_MAX_LIMIT": SettingDefinition(
        name="REQUEST_MAX_LIMIT",
        type=int,
        default=1000,
        min_value=1,
        max_value=1000000,
        description="Maximum rows one request may ask a single query to return",
    ),
    "REQUEST_MAX_OFFSET": SettingDefinition(
        name="REQUEST_MAX_OFFSET",
        type=int,
        default=1000000,
        min_value=0,
        max_value=1000000000,
        description="Maximum rows one request may ask the database to skip",
    ),
    "REQUEST_MAX_IN_LIST": SettingDefinition(
        name="REQUEST_MAX_IN_LIST",
        type=int,
        default=1000,
        min_value=1,
        max_value=100000,
        description="Maximum values on the right-hand side of a request-built IN",
    ),
    "REQUEST_MAX_BULK_ROWS": SettingDefinition(
        name="REQUEST_MAX_BULK_ROWS",
        type=int,
        default=1000,
        min_value=1,
        max_value=100000,
        description="Maximum rows one request may create, update or delete in bulk",
    ),
    "REQUEST_MAX_HEADERS": SettingDefinition(
        name="REQUEST_MAX_HEADERS",
        type=int,
        default=100,
        min_value=1,
        max_value=10000,
        description="Maximum headers one request may carry",
    ),
    "REQUEST_MAX_COOKIES": SettingDefinition(
        name="REQUEST_MAX_COOKIES",
        type=int,
        default=100,
        min_value=1,
        max_value=10000,
        description="Maximum cookies one request may carry",
    ),
    "REQUEST_MAX_SEARCH_LEN": SettingDefinition(
        name="REQUEST_MAX_SEARCH_LEN",
        type=int,
        default=MAX_SEARCH_LENGTH,
        min_value=1,
        max_value=100000,
        description="Maximum characters in a free-text search parameter",
    ),
    "REQUEST_MAX_SEARCH_TERMS": SettingDefinition(
        name="REQUEST_MAX_SEARCH_TERMS",
        type=int,
        default=16,
        min_value=1,
        max_value=1000,
        description="Maximum terms a free-text search parameter may split into",
    ),
    "REQUEST_MAX_NESTING": SettingDefinition(
        name="REQUEST_MAX_NESTING",
        type=int,
        default=8,
        min_value=1,
        max_value=100,
        description="Maximum structural nesting a request may ask to be traversed",
    ),
    "REQUEST_MAX_RENDER_DIGITS": SettingDefinition(
        name="REQUEST_MAX_RENDER_DIGITS",
        type=int,
        default=100,
        min_value=1,
        max_value=4300,
        description="Maximum decimal digits a humanizing filter will render",
    ),
    # ── Uploads ──
    "DATA_UPLOAD_MAX_NUMBER_FIELDS": SettingDefinition(
        name="DATA_UPLOAD_MAX_NUMBER_FIELDS",
        type=int,
        default=1000,
        min_value=1,
        description="Maximum number of form fields per request",
    ),
    "DATA_UPLOAD_MAX_NUMBER_FILES": SettingDefinition(
        name="DATA_UPLOAD_MAX_NUMBER_FILES",
        type=int,
        default=100,
        min_value=1,
        description="Maximum number of files per upload request",
    ),
    "FILE_UPLOAD_TEMP_DIR": SettingDefinition(
        name="FILE_UPLOAD_TEMP_DIR",
        type=str,
        default="",
        description="Temporary directory for file uploads (empty = system temp)",
    ),
    "RUNTIME_DIR": SettingDefinition(
        name="RUNTIME_DIR",
        type=str,
        default=".hyper/run",
        description="Directory for the pid files and output logs `hyper start` and "
        "`hyper service run` keep about the servers they start (relative paths "
        "resolve against the directory the command runs from)",
    ),
    "FILE_UPLOAD_PERMISSIONS": SettingDefinition(
        name="FILE_UPLOAD_PERMISSIONS",
        type=int,
        default=0o644,
        min_value=0,
        description="File permissions for uploaded files (octal)",
    ),
    "FILE_UPLOAD_DIRECTORY_PERMISSIONS": SettingDefinition(
        name="FILE_UPLOAD_DIRECTORY_PERMISSIONS",
        type=int,
        default=0o755,
        min_value=0,
        description="Directory permissions for upload directories (octal)",
    ),
    "FILE_UPLOAD_MAX_MEMORY_SIZE": SettingDefinition(
        name="FILE_UPLOAD_MAX_MEMORY_SIZE",
        type=int,
        default=2621440,
        min_value=0,
        description="Per-file size threshold (bytes): files smaller stay in memory, larger spill to disk.",
    ),
    "FILE_UPLOAD_MAX_SIZE": SettingDefinition(
        name="FILE_UPLOAD_MAX_SIZE",
        type=int,
        default=None,
        min_value=1,
        nullable=True,
        description=(
            "Maximum size per uploaded file (bytes). None (`none`, the "
            "default) is no limit; 0 is refused."
        ),
    ),
    "STREAM_BODY_CHUNK_SIZE": SettingDefinition(
        name="STREAM_BODY_CHUNK_SIZE",
        type=int,
        default=262144,
        min_value=4096,
        max_value=16777216,
        description="Chunk size (bytes) for request.stream() and UploadedFile.chunks().",
    ),
    # ── Templates ──
    "TEMPLATE_MAX_INCLUDE_DEPTH": SettingDefinition(
        name="TEMPLATE_MAX_INCLUDE_DEPTH",
        type=int,
        default=100,
        min_value=1,
        max_value=200,
        description=(
            "Deepest a template that includes itself (directly or through a cycle) "
            "may recurse while rendering; deeper data is refused by name."
        ),
    ),
    "TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES": SettingDefinition(
        name="TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES",
        type=int,
        default=8 * 1024 * 1024,
        min_value=64 * 1024,
        max_value=1024 * 1024 * 1024,
        description=(
            "Template source bytes that static include/extends/import tags may "
            "bring into one compiled template; a compile past it is refused by name."
        ),
    ),
    # ── Server ──
    "HTTP_SERVER_MODEL": SettingDefinition(
        name="HTTP_SERVER_MODEL",
        type=str,
        default="reactor",
        choices=frozenset({"threaded", "reactor"}),
        description=(
            "Native HTTP connection model. 'reactor' (default, SAFE): idle "
            "keep-alive connections wait in a kqueue/epoll reactor, so the server "
            "holds thousands of concurrent connections (bounded by fds/memory, not "
            "the thread pool) and degrades gracefully under load — the right "
            "default for public/general web serving. 'threaded': one worker thread "
            "per connection (max live ≈ THREAD_POOL_SIZE) — ~10% higher peak "
            "throughput and lower latency, but STARVES connections past the pool "
            "size, and a slow or hostile client holds its thread for as long as "
            "it takes to send its request (up to the receive timeout). TRUSTED "
            "CLIENTS ONLY: internal microservices on known, pinned connection "
            "counts behind a connection-pooling proxy — never a public-facing "
            "deploy. The reactor parks every partial request on the reactor, so "
            "no client can hold a worker while it waits."
        ),
    ),
    "HTTP_MAX_PENDING": SettingDefinition(
        name="HTTP_MAX_PENDING",
        type=int,
        default=0,
        min_value=0,
        nullable=True,
        description=(
            "Threaded-mode load-shedding cap. Once the accept backlog exceeds this "
            "many pending connections (all workers pinned), new connections get a "
            "fast 503 Service Unavailable instead of being accepted and starved — "
            "so threaded mode degrades gracefully at its margin. 0 = auto "
            "(THREAD_POOL_SIZE × 8, the default); a positive int is the cap; "
            "None (`none`) is no limit: never shed. Ignored in reactor mode."
        ),
    ),
    "GC_FREEZE_AFTER_BOOT": SettingDefinition(
        name="GC_FREEZE_AFTER_BOOT",
        type=bool,
        default=True,
        description="Once a serving process has booted, collect and gc.freeze() its heap so later cyclic collections (stop-the-world on the free-threaded build) skip the objects that live for the process. See hyperdjango.gcpolicy.",
    ),
    "WORKER_WARMUP": SettingDefinition(
        name="WORKER_WARMUP",
        type=bool,
        default=True,
        description="Each native worker builds its event loop and, when the application's database is open, takes its pinned connection before the server accepts its first connection (instead of on its first request). Off: built lazily. An application's own on_worker_start hooks run either way.",
    ),
    "THREAD_POOL_SIZE": SettingDefinition(
        name="THREAD_POOL_SIZE",
        type=int,
        default=24,
        # 0 is the documented "size me from the machine" value that
        # resolve_thread_count reads, so it is inside the range, not below it.
        min_value=0,
        # The enforcing layer is the native server, which clamps an explicit
        # override to WORKER_HARD_MAX. A lower declared bound did not make the
        # server safer — it only rejected values the server would have accepted,
        # and only on the path that goes through validation, while the same
        # number set as HYPER_THREAD_POOL_SIZE sailed past. The declared bound
        # now matches the layer that actually enforces it — and folds into it,
        # because that is what the resolver does with a value above the ceiling.
        max_value=WORKER_HARD_MAX,
        out_of_range="clamp",
        description=(
            "Server worker thread pool size. Left at the default the pool "
            "auto-sizes from usable cores, clamped to "
            f"[{WORKER_AUTO_MIN}, {WORKER_AUTO_CEILING}]; an explicit value "
            f"overrides that and is clamped only by the hard ceiling of "
            f"{WORKER_HARD_MAX}."
        ),
    ),
    # ── WebSockets ──
    "WEBSOCKET_CONCURRENCY": SettingDefinition(
        name="WEBSOCKET_CONCURRENCY",
        type=str,
        default="shared",
        choices=frozenset({"shared", "thread"}),
        description=(
            "WebSocket concurrency model. 'shared' (default): multiplex "
            "connections over a small event-loop pool — no thread-pool "
            "connection ceiling, multi-core throughput, flat memory. "
            "'thread': one OS thread per connection (max = THREAD_POOL_SIZE)."
        ),
    ),
    "WEBSOCKET_LOOP_COUNT": SettingDefinition(
        name="WEBSOCKET_LOOP_COUNT",
        type=int,
        default=0,
        min_value=0,
        max_value=128,
        description="Event loops in the shared WebSocket pool (0 = auto, min(cpu, 8)).",
    ),
    "WEBSOCKET_MAX_CONNECTIONS": SettingDefinition(
        name="WEBSOCKET_MAX_CONNECTIONS",
        type=int,
        default=DEFAULT_WEBSOCKET_MAX_CONNECTIONS,
        min_value=1,
        nullable=True,
        description=(
            "Ceiling on live WebSocket connections, enforced natively before "
            "the 101 handshake — an upgrade past the cap is refused with 503 "
            "and never becomes a WebSocket. None (`none`) is no limit "
            "(fds/memory only); 0 is refused. "
            "In 'thread' concurrency the effective cap is further reduced to "
            "THREAD_POOL_SIZE - WEBSOCKET_HTTP_WORKER_RESERVE."
        ),
    ),
    "WEBSOCKET_HTTP_WORKER_RESERVE": SettingDefinition(
        name="WEBSOCKET_HTTP_WORKER_RESERVE",
        type=int,
        default=4,
        min_value=1,
        max_value=1024,
        description=(
            "Workers held back for HTTP in 'thread' WebSocket concurrency, so "
            "WebSockets cannot occupy the whole pool and silence the HTTP "
            "server. Ignored in 'shared' mode."
        ),
    ),
    "LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION": SettingDefinition(
        name="LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION",
        type=int,
        default=64,
        min_value=1,
        max_value=65536,
        description=(
            "Subscriptions one LiveQuery connection (one client) may hold at "
            "once. Every subscription is work on every change that matches "
            "it, so a client choosing how many it opens is refused past this "
            "with LiveSubscriptionLimitError."
        ),
    ),
    "CHANNELS_MAX_LIVE": SettingDefinition(
        name="CHANNELS_MAX_LIVE",
        type=int,
        default=65536,
        min_value=1,
        max_value=16 * 1024 * 1024,
        description=(
            "Channels one channel layer holds live at once — a channel with a "
            "subscriber or a present user, or created with retain=True. "
            "Channel names are often chosen by clients, so the subscribe or "
            "join that would make one more live is refused with "
            "ChannelLimitError. A channel is released when its last "
            "subscriber and present user leave. The same bound applies, "
            "separately, to the groups a layer holds (a group with a member), "
            "and a PgChannelLayer LISTENs once per live channel, so it bounds "
            "the listener's LISTEN list too."
        ),
    ),
    "WS_MAX_MESSAGE_SIZE": SettingDefinition(
        name="WS_MAX_MESSAGE_SIZE",
        type=int,
        default=16 * 1024 * 1024,
        min_value=1024,
        max_value=1024 * 1024 * 1024,
        description=(
            "Largest WebSocket message the native server will accept, in bytes "
            "(measured after fragment reassembly). A peer that exceeds it is "
            "closed."
        ),
    ),
    "WS_PING_INTERVAL_SECONDS": SettingDefinition(
        name="WS_PING_INTERVAL_SECONDS",
        type=int,
        default=30,
        min_value=1,
        max_value=3600,
        nullable=True,
        description=(
            "Seconds between server-initiated WebSocket pings. None disables "
            "keepalive pings entirely."
        ),
    ),
    "WS_PONG_TIMEOUT_SECONDS": SettingDefinition(
        name="WS_PONG_TIMEOUT_SECONDS",
        type=int,
        default=120,
        min_value=1,
        max_value=86400,
        description=(
            "Seconds a WebSocket peer may go without answering a ping before "
            "the connection is dropped. Keep it well above WS_PING_INTERVAL_SECONDS."
        ),
    ),
    # ── Server ──
    "THREAD_STACK_SIZE": SettingDefinition(
        name="THREAD_STACK_SIZE",
        type=int,
        default=0,
        min_value=0,
        max_value=MAX_THREAD_STACK_SIZE,
        description=(
            "Per-worker thread stack in bytes. 0 = the native default (16 MB). "
            f"A positive value below the native floor of {MIN_THREAD_STACK_SIZE} "
            "is raised to it — a stack too small for a real Python call chain "
            "overflows instead of erroring."
        ),
    ),
    "CPU_BUDGET": SettingDefinition(
        name="CPU_BUDGET",
        type=str,
        default="",
        description=(
            "How much of the detected machine the worker auto-sizer may use. "
            "Empty = every usable core. A bare count ('8'), a fraction ('0.5') "
            "or a percent ('50%'). Ignored when THREAD_POOL_SIZE is pinned."
        ),
    ),
    "HTTP_REACTOR_COUNT": SettingDefinition(
        name="HTTP_REACTOR_COUNT",
        type=int,
        default=0,
        min_value=0,
        max_value=MAX_REACTOR_COUNT,
        description=(
            "Reactor groups in reactor mode — one poll set and work queue per "
            "group, so workers do not all convoy on one queue mutex. 0 = auto "
            "(one group per ~32 workers). Ignored in threaded mode."
        ),
    ),
    "IDLE_TIMEOUT_MS": SettingDefinition(
        name="IDLE_TIMEOUT_MS",
        type=int,
        default=DEFAULT_IDLE_TIMEOUT_MS,
        min_value=1,
        max_value=MAX_IDLE_TIMEOUT_MS,
        nullable=True,
        description=(
            "Idle-connection reaping in ms, and the receive timeout that "
            "catches a slowloris client in both connection models. None "
            "(`none`) disables both, and a parked connection may then hold an "
            "fd forever; 0 is refused."
        ),
    ),
    "TCP_NODELAY": SettingDefinition(
        name="TCP_NODELAY",
        type=bool,
        default=True,
        description=(
            "Disable Nagle's algorithm on accepted connections. Off means a "
            "small response can wait ~40ms for bytes that never arrive."
        ),
    ),
    "JSON_MAX_DEPTH": SettingDefinition(
        name="JSON_MAX_DEPTH",
        type=int,
        default=DEFAULT_JSON_MAX_DEPTH,
        min_value=1,
        max_value=MAX_JSON_MAX_DEPTH,
        description=(
            "Maximum nesting depth the native JSON parser accepts. Aligned "
            "with CPython's recursion limit, so a document the parser accepts "
            "is one Python code can walk without blowing its own stack."
        ),
    ),
    # ── WebSockets ──
    "WS_SEND_HIGH_WATER": SettingDefinition(
        name="WS_SEND_HIGH_WATER",
        type=int,
        default=DEFAULT_WS_SEND_HIGH_WATER,
        min_value=1024,
        description=(
            "Per-connection outbound WebSocket backlog in bytes. Past it whole "
            "messages are shed, so one consumer that has stopped reading is "
            "dropped rather than allowed to grow memory without bound."
        ),
    ),
    # ── Server ──
    "LISTEN_BACKLOG": SettingDefinition(
        name="LISTEN_BACKLOG",
        type=int,
        default=4096,
        min_value=0,
        description=(
            "Native listen() backlog (accept queue depth). The kernel silently "
            "clamps this to somaxconn. Needs headroom ABOVE the largest burst "
            "of simultaneous connects: the queue must hold the whole burst "
            "while the acceptor drains it, and an overflowed connection is "
            "dropped with no error at either end."
        ),
    ),
    "SEND_TIMEOUT_MS": SettingDefinition(
        name="SEND_TIMEOUT_MS",
        type=int,
        default=30000,
        min_value=0,
        description=(
            "Slow-client socket send timeout in ms. 0 = unbounded (a stuck "
            "client can pin a worker's send indefinitely)."
        ),
    ),
    "REQUEST_BODY_MIN_RATE": SettingDefinition(
        name="REQUEST_BODY_MIN_RATE",
        type=int,
        default=1024,
        min_value=0,
        max_value=1_000_000_000,
        description=(
            "Bytes per second a request body streamed past MAX_BODY_SIZE must "
            "keep arriving at once REQUEST_BODY_MIN_RATE_GRACE_MS has passed; "
            "a slower body is refused with 408 so a trickling client cannot "
            "hold the handler's worker. 0 disables the floor (the idle timeout "
            "still bounds each wait). Bodies within MAX_BODY_SIZE never hold a "
            "worker: they wait on the reactor."
        ),
    ),
    "REQUEST_BODY_MIN_RATE_GRACE_MS": SettingDefinition(
        name="REQUEST_BODY_MIN_RATE_GRACE_MS",
        type=int,
        default=5000,
        min_value=0,
        max_value=MAX_IDLE_TIMEOUT_MS,
        description=(
            "How long a streamed request body may take before "
            "REQUEST_BODY_MIN_RATE is enforced (ms), for a client's slow start."
        ),
    ),
    "MAX_BODY_SIZE": SettingDefinition(
        name="MAX_BODY_SIZE",
        type=int,
        default=10 * 1024 * 1024,
        # Zero is rejected rather than treated as "unlimited". It used to mean
        # two different things: the ASGI path read it as "never reject a body",
        # while the native server ignored it and silently kept its own default,
        # so the same configuration produced two different servers. Nor can the
        # native path implement "unlimited" — it uses this number to decide when
        # a body stops being buffered in memory and starts streaming, and a
        # buffering threshold with no ceiling is an out-of-memory vector.
        min_value=1,
        description=(
            "Largest request body buffered in memory, in bytes. Bodies above it "
            "are rejected with 413 under ASGI and switched to streaming mode by "
            "the native server. Must be positive — see docs/tuning.md."
        ),
    ),
    "SHUTDOWN_HOOK_BUDGET_SECONDS": SettingDefinition(
        name="SHUTDOWN_HOOK_BUDGET_SECONDS",
        type=int,
        default=15,
        min_value=1,
        max_value=3600,
        description=(
            "Seconds the Python half of shutdown gets after the native drain "
            "window closes: on_shutdown hooks, background-subsystem drain and "
            "pool disconnect. Generated service units set their stop timeout to "
            "the native drain window plus this — see docs/tuning.md."
        ),
    ),
    # ── Logging ──
    "LOG_LEVEL": SettingDefinition(
        name="LOG_LEVEL",
        type=str,
        default="INFO",
        choices=frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}),
        description="Logging level",
    ),
    "LOG_FORMAT": SettingDefinition(
        name="LOG_FORMAT",
        type=str,
        default="text",
        choices=frozenset({"text", "json"}),
        description="Log output format",
    ),
    # ── Proxy ──
    "USE_X_FORWARDED_HOST": SettingDefinition(
        name="USE_X_FORWARDED_HOST",
        type=bool,
        default=False,
        description="Use X-Forwarded-Host header for request.get_host()",
    ),
    "USE_X_FORWARDED_PORT": SettingDefinition(
        name="USE_X_FORWARDED_PORT",
        type=bool,
        default=False,
        description="Use X-Forwarded-Port header for request port",
    ),
    "TRUSTED_PROXY_COUNT": SettingDefinition(
        name="TRUSTED_PROXY_COUNT",
        type=int,
        default=0,
        min_value=0,
        description=(
            "Number of trusted reverse-proxy hops in front of the app. "
            "0 (default) means X-Forwarded-For / X-Real-IP are NOT trusted and "
            "request.client_ip comes from the socket peer — preventing IP "
            "spoofing (and the rate-limit-key spoofing / bucket-OOM it enables). "
            "Set to the number of proxies you actually run to honor XFF."
        ),
    ),
    "TRUSTED_PROXIES": SettingDefinition(
        name="TRUSTED_PROXIES",
        type=list,
        default=[],
        description=(
            "List of trusted proxy IP addresses. When the socket peer is one of "
            "these, X-Forwarded-For / X-Real-IP are honored regardless of "
            "TRUSTED_PROXY_COUNT. Empty by default."
        ),
    ),
    "MTLS_PROXY_SECRET": SettingDefinition(
        name="MTLS_PROXY_SECRET",
        type=str,
        default="",
        description=(
            "Shared attestation secret for the external-proxy mTLS topology. "
            "When a TLS-terminating proxy in front of the app verifies client "
            "certificates, it must send this value in X-Hyper-MTLS-Attest "
            "alongside the verified-identity headers; hyperdjango.mtls honors "
            "those headers only when the attestation matches (constant-time). "
            "Empty (default) disables the external-proxy path entirely — the "
            "in-process MTLSTerminator uses a per-process random secret and "
            "does not need this."
        ),
    ),
    # ── URL ──
    "APPEND_SLASH": SettingDefinition(
        name="APPEND_SLASH",
        type=bool,
        default=True,
        description="Append trailing slash to URLs that lack one",
    ),
    "PREPEND_WWW": SettingDefinition(
        name="PREPEND_WWW",
        type=bool,
        default=False,
        description="Prepend www. to URLs that lack it",
    ),
    # ── Messages ──
    "MESSAGE_LEVEL": SettingDefinition(
        name="MESSAGE_LEVEL",
        type=int,
        default=20,
        min_value=0,
        description="Minimum message level to display (default 20 = INFO)",
    ),
    "MESSAGE_TAGS": SettingDefinition(
        name="MESSAGE_TAGS",
        type=dict,
        default={},
        description="Custom message level to CSS class tag mapping",
    ),
    # ── Other ──
    "ADMINS": SettingDefinition(
        name="ADMINS",
        type=list,
        default=[],
        description="List of (name, email) tuples for error notification recipients",
    ),
    "MANAGERS": SettingDefinition(
        name="MANAGERS",
        type=list,
        default=[],
        description="List of (name, email) tuples for broken link notifications",
    ),
    "DISALLOWED_USER_AGENTS": SettingDefinition(
        name="DISALLOWED_USER_AGENTS",
        type=list,
        default=[],
        description="List of user-agent regex strings to block",
    ),
    # ── Internationalization ──
    "LANGUAGE_CODE": SettingDefinition(
        name="LANGUAGE_CODE",
        type=str,
        default="en",
        description="Default language code (BCP 47)",
    ),
    "TIME_ZONE": SettingDefinition(
        name="TIME_ZONE",
        type=str,
        default="UTC",
        validator=_validate_time_zone,
        description="Default time zone (must resolve via zoneinfo)",
    ),
    "USE_TZ": SettingDefinition(
        name="USE_TZ",
        type=bool,
        default=True,
        description="Store datetimes as UTC in the database",
    ),
    "DATE_FORMAT": SettingDefinition(
        name="DATE_FORMAT",
        type=str,
        default="N j, Y",
        description="Default date display format",
    ),
    "DATETIME_FORMAT": SettingDefinition(
        name="DATETIME_FORMAT",
        type=str,
        default="N j, Y, P",
        description="Default datetime display format",
    ),
    "TIME_FORMAT": SettingDefinition(
        name="TIME_FORMAT",
        type=str,
        default="P",
        description="Default time display format",
    ),
    "SHORT_DATE_FORMAT": SettingDefinition(
        name="SHORT_DATE_FORMAT",
        type=str,
        default="m/d/Y",
        description="Short date display format",
    ),
    "SHORT_DATETIME_FORMAT": SettingDefinition(
        name="SHORT_DATETIME_FORMAT",
        type=str,
        default="m/d/Y P",
        description="Short datetime display format",
    ),
    "DECIMAL_SEPARATOR": SettingDefinition(
        name="DECIMAL_SEPARATOR",
        type=str,
        default=".",
        description="Decimal separator character",
    ),
    "THOUSAND_SEPARATOR": SettingDefinition(
        name="THOUSAND_SEPARATOR",
        type=str,
        default=",",
        description="Thousands grouping separator character",
    ),
    "USE_THOUSAND_SEPARATOR": SettingDefinition(
        name="USE_THOUSAND_SEPARATOR",
        type=bool,
        default=False,
        description="Enable thousands separator in number formatting",
    ),
    "NUMBER_GROUPING": SettingDefinition(
        name="NUMBER_GROUPING",
        type=int,
        default=3,
        min_value=0,
        max_value=10,
        description="Number of digits per group for thousands separator",
    ),
    "FIRST_DAY_OF_WEEK": SettingDefinition(
        name="FIRST_DAY_OF_WEEK",
        type=int,
        default=0,
        min_value=0,
        max_value=6,
        description="First day of the week (0=Sunday, 1=Monday)",
    ),
    "DATE_INPUT_FORMATS": SettingDefinition(
        name="DATE_INPUT_FORMATS",
        type=list,
        default=["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"],
        description="Accepted date input formats (strptime)",
    ),
    "DATETIME_INPUT_FORMATS": SettingDefinition(
        name="DATETIME_INPUT_FORMATS",
        type=list,
        default=["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S"],
        description="Accepted datetime input formats (strptime)",
    ),
    # ── Features ──
    "FILE_ROUTING": SettingDefinition(
        name="FILE_ROUTING",
        type=bool,
        default=False,
        description="Enable file-based routing",
    ),
    "FILE_ROUTING_DIR": SettingDefinition(
        name="FILE_ROUTING_DIR",
        type=str,
        default="views",
        description="Directory for file-based route discovery",
    ),
    "PRE_VALIDATION": SettingDefinition(
        name="PRE_VALIDATION",
        type=bool,
        default=False,
        description="Enable pre-GIL request validation",
    ),
    # ── Telemetry ──
    "TELEMETRY_ENABLED": SettingDefinition(
        name="TELEMETRY_ENABLED",
        type=bool,
        default=False,
        description="Master switch for metrics + span recording. Zero cost when False.",
    ),
    "TELEMETRY_SERVICE_NAME": SettingDefinition(
        name="TELEMETRY_SERVICE_NAME",
        type=str,
        default="hyperdjango",
        description="Service name attached as the default tracer identity",
    ),
    "TELEMETRY_SAMPLE_RATIO": SettingDefinition(
        name="TELEMETRY_SAMPLE_RATIO",
        type=float,
        default=0.01,
        min_value=0.0,
        max_value=1.0,
        description="Head sampling ratio — 0.0 = off, 1.0 = record every root span",
    ),
    "TELEMETRY_DRAIN_INTERVAL_SECONDS": SettingDefinition(
        name="TELEMETRY_DRAIN_INTERVAL_SECONDS",
        type=float,
        default=1.0,
        min_value=0.01,
        max_value=300.0,
        description="Seconds between background span/metric drain ticks",
    ),
    "TELEMETRY_EXTRACT_TRACEPARENT": SettingDefinition(
        name="TELEMETRY_EXTRACT_TRACEPARENT",
        type=bool,
        default=True,
        description="Parse incoming W3C `traceparent` header as the parent context",
    ),
    "TELEMETRY_SINKS": SettingDefinition(
        name="TELEMETRY_SINKS",
        type=list,
        default=["prometheus"],
        description="List of built-in sink names to attach: prometheus|stdout|memory|otlp",
    ),
    "TELEMETRY_OTLP_ENDPOINT": SettingDefinition(
        name="TELEMETRY_OTLP_ENDPOINT",
        type=str,
        default="http://localhost:4318",
        description="Base URL of the OTLP/HTTP collector the otlp sink POSTs /v1/traces to",
    ),
    "TELEMETRY_OTLP_HEADERS": SettingDefinition(
        name="TELEMETRY_OTLP_HEADERS",
        type=str,
        default="",
        description="Headers sent with every OTLP batch, name=value,name=value "
        "(usually the collector's credential; never logged)",
    ),
    "TELEMETRY_OTLP_TIMEOUT_SECONDS": SettingDefinition(
        name="TELEMETRY_OTLP_TIMEOUT_SECONDS",
        type=float,
        default=5.0,
        min_value=0.1,
        max_value=60.0,
        description="Seconds the otlp sink waits for the collector per batch",
    ),
    "TELEMETRY_SPAN_RING_CAPACITY": SettingDefinition(
        name="TELEMETRY_SPAN_RING_CAPACITY",
        type=int,
        default=16384,
        min_value=SPAN_RING_MIN_CAPACITY,
        max_value=SPAN_RING_MAX_CAPACITY,
        validator=validate_span_ring_capacity,
        description=(
            "Number of slots in the native span ring buffer. MUST be a "
            "power of 2. Default 16384 = 4 MB. Larger = more burst "
            "headroom; smaller = lower memory footprint."
        ),
    ),
    "TELEMETRY_AUTO_LOG_CORRELATION": SettingDefinition(
        name="TELEMETRY_AUTO_LOG_CORRELATION",
        type=bool,
        default=True,
        description=(
            "When telemetry is enabled, automatically inject trace_id, "
            "span_id, and trace_flags into every log record's extra dict "
            "via a logger patcher. The JSON sink auto-promotes those "
            "fields to top level so log aggregators join logs to traces "
            "with zero extra mapping. "
            "Set False to opt out — useful for hot-loop logging where "
            "the contextvar lookup is unwanted overhead, or when wiring "
            "a custom patcher that handles correlation differently."
        ),
    ),
    "TELEMETRY_DRAIN_STALE_INTERVALS": SettingDefinition(
        name="TELEMETRY_DRAIN_STALE_INTERVALS",
        type=int,
        default=5,
        min_value=1,
        max_value=1000,
        description=(
            "How many drain intervals may pass with no completed drain "
            "before /metrics reports the exporter as stale and answers 503. "
            "A dead drain thread otherwise serves the last good exposition "
            "forever at HTTP 200, which reads as 'no traffic' rather than "
            "'no exporter'. Raise it only if the drain legitimately takes "
            "longer than the interval under load."
        ),
    ),
    "TELEMETRY_SCRAPE_TOKEN": SettingDefinition(
        name="TELEMETRY_SCRAPE_TOKEN",
        type=str,
        default="",
        validator=validate_scrape_token,
        description=(
            "The token a scrape of a token-gated /metrics presents, as "
            "'Authorization: Scrape <token>' (Prometheus: authorization: "
            "{type: Scrape, credentials_file: ...}). The one /metrics every "
            "service mounts (app.mount_metrics, hyperdjango.telemetry.scrape) "
            "and hyper doctor's own probe of /metrics both read it, so the "
            "doctor scrapes the server it diagnoses. Empty (default): no "
            "token — /metrics is served only with DEBUG on (and, with "
            "app.mount_metrics(permission=), to a holder of that permission)."
        ),
    ),
    "TELEMETRY_SCRAPE_TOKEN_FALLBACKS": SettingDefinition(
        name="TELEMETRY_SCRAPE_TOKEN_FALLBACKS",
        type=list,
        default=[],
        validator=validate_scrape_token_fallbacks,
        description=(
            "Previous scrape tokens a gated /metrics still admits beside "
            "TELEMETRY_SCRAPE_TOKEN, so a rotation has no gap: set the new "
            "token with the old one here, move every scraper to the new one, "
            "then drop the old one (a scrape presenting it is then counted "
            "wrong_token). Honoured only while TELEMETRY_SCRAPE_TOKEN is set; "
            "hyper doctor's probe presents the current token."
        ),
    ),
    # ── Versioning ──
    "APP_VERSION": SettingDefinition(
        name="APP_VERSION",
        type=str,
        default="",
        description=(
            "Explicit app version string (git SHA, semver, build number). "
            "When non-empty, takes priority over auto-computed versions "
            "from the static manifest or registered components."
        ),
    ),
    "APP_VERSION_HEADER": SettingDefinition(
        name="APP_VERSION_HEADER",
        type=bool,
        default=True,
        description="Emit X-App-Version header on all HTTP responses.",
    ),
    "APP_VERSION_MISMATCH": SettingDefinition(
        name="APP_VERSION_MISMATCH",
        type=str,
        default="prompt",
        choices=frozenset({"prompt", "reload", "warn", "ignore"}),
        description=(
            "Operator policy advertised as X-App-Version-Action when a "
            "client's page version differs from the serving version: "
            "'prompt' (default) shows a dismissible 'new version available' "
            "banner with a Reload button — user-initiated, so no in-flight "
            "state is destroyed; 'reload' reloads at the next navigation "
            "boundary (never mid-interaction) and degrades to 'prompt' if "
            "one reload did not clear the skew; 'warn' logs to console; "
            "'ignore' injects no mismatch script and, as a response header, "
            "tells already-instrumented older clients to stand down."
        ),
    ),
    "APP_VERSION_CLIENT_BROADCAST": SettingDefinition(
        name="APP_VERSION_CLIENT_BROADCAST",
        type=bool,
        default=True,
        description=(
            "Broadcast each page's own version back to the server so a load "
            "balancer can pin a client to a matching backend through a "
            "rolling deploy. Gates the whole feature: the injected script's "
            "X-Client-Version header + hyper_client_version cookie, the "
            "middleware's inbound parse onto request.client_version, and the "
            "hyperdjango_version_skew_requests_total metric."
        ),
    ),
    "APP_BUILD_COMMIT": SettingDefinition(
        name="APP_BUILD_COMMIT",
        type=str,
        default="",
        description=(
            "Git commit the running build was released from, surfaced in "
            "/version metadata. Kept OUT of the version string itself (release "
            "stamps stay clean digit runs; package indexes reject local "
            "version suffixes). `hyper release` prints the value to "
            "wire into the deploy environment."
        ),
    ),
    "VERSION_ENDPOINT": SettingDefinition(
        name="VERSION_ENDPOINT",
        type=bool,
        default=True,
        description="Mount /version endpoint when mount_version() is called.",
    ),
    "STATIC_DEV_VERSION_QUERY": SettingDefinition(
        name="STATIC_DEV_VERSION_QUERY",
        type=bool,
        default=True,
        description=(
            "In dev mode (no collectstatic), append ?v=<content_hash> to "
            "static URLs generated by the static_url() template helper."
        ),
    ),
    # ── Static Files ──
    "STATICFILES_GZIP_MIN_SIZE": SettingDefinition(
        name="STATICFILES_GZIP_MIN_SIZE",
        type=int,
        default=1024,
        min_value=0,
        description="Minimum file size in bytes before gzip compression kicks in.",
    ),
    "STATICFILES_HASH_LENGTH": SettingDefinition(
        name="STATICFILES_HASH_LENGTH",
        type=int,
        default=12,
        min_value=4,
        max_value=32,
        description="Hex chars in content-hash filenames (e.g., styles.a1b2c3d4e5f6.css).",
    ),
    "STATICFILES_MAX_POST_PROCESS_PASSES": SettingDefinition(
        name="STATICFILES_MAX_POST_PROCESS_PASSES",
        type=int,
        default=5,
        min_value=1,
        max_value=20,
        description="Maximum CSS url() rewrite iterations during collectstatic.",
    ),
    "STATICFILES_DEV_HASH_CACHE_MAX": SettingDefinition(
        name="STATICFILES_DEV_HASH_CACHE_MAX",
        type=int,
        default=4096,
        min_value=64,
        description="Max entries in dev-mode static file hash cache.",
    ),
    # ── Tasks ──
    "TASK_MAX_COMPLETED_RESULTS": SettingDefinition(
        name="TASK_MAX_COMPLETED_RESULTS",
        type=int,
        default=10000,
        min_value=100,
        description="Maximum completed task results retained before eviction.",
    ),
    "TASK_CLEANUP_INTERVAL": SettingDefinition(
        name="TASK_CLEANUP_INTERVAL",
        type=int,
        default=100,
        min_value=1,
        description="Check result eviction every N task completions.",
    ),
    "TASK_SHUTDOWN_TIMEOUT_SECONDS": SettingDefinition(
        name="TASK_SHUTDOWN_TIMEOUT_SECONDS",
        type=int,
        default=5,
        min_value=1,
        max_value=60,
        description="Seconds to wait for task workers to finish on shutdown.",
    ),
    # ── Organizations ──
    "ORG_ENFORCE_QUOTAS": SettingDefinition(
        name="ORG_ENFORCE_QUOTAS",
        type=bool,
        default=True,
        description=(
            "Whether the organizations installer enforces the quotas its plans "
            "project. On by default: a plan that declares Enforcement.REJECT "
            "promises the request is denied at the cap, and writing the quota "
            "row without reading it is the worst of both — the cap is visible, "
            "the usage is exact, and every request is served. Turning this off "
            "with a REJECT limit declared is refused at install time."
        ),
    ),
    # ── Metering write-behind buffer ──
    "METERING_FLUSH_INTERVAL_SECONDS": SettingDefinition(
        name="METERING_FLUSH_INTERVAL_SECONDS",
        type=float,
        default=1.0,
        min_value=0.05,
        max_value=60.0,
        description=(
            "Seconds between metering buffer flushes. This is the window in "
            "which a crash loses buffered usage, and the window a quota read "
            "would go stale over if it did not add the pending delta. Longer "
            "coalesces more writes per aggregate row."
        ),
    ),
    "METERING_BUFFER_MAX_EVENTS": SettingDefinition(
        name="METERING_BUFFER_MAX_EVENTS",
        type=int,
        default=10000,
        min_value=1,
        max_value=1000000,
        description=(
            "Buffered events past which a recording caller helps drain: it "
            "flushes inline when no flush is running, or waits a bounded time "
            "for the running one. Ten times this depth is the hard bound; past "
            "it the oldest events are dropped and counted in "
            "hyperdjango_metering_dropped_total, which only a database "
            "refusing every flush for that long can cause."
        ),
    ),
    "METERING_SETTLE_GRACE_SECONDS": SettingDefinition(
        name="METERING_SETTLE_GRACE_SECONDS",
        type=float,
        default=60.0,
        min_value=0.0,
        max_value=86400.0,
        description=(
            "Seconds, beyond one METERING_FLUSH_INTERVAL_SECONDS, that must pass after "
            "a window ends before a final read of it (a billing period close) "
            "is allowed. Covers usage buffered in OTHER processes, which this "
            "process cannot flush. Usage that still arrives later is billed as "
            "an adjustment line on the next close of that window."
        ),
    ),
    "METERING_STATE_TTL_SECONDS": SettingDefinition(
        name="METERING_STATE_TTL_SECONDS",
        type=float,
        default=1.0,
        min_value=0.0,
        max_value=3600.0,
        description=(
            "Seconds a process may keep recording from its cached meter and "
            "account active states before it re-reads the shared metering "
            "generation; the longest a deactivation made in another process "
            "can go unseen. 0 reads it on every record"
        ),
    ),
    # ── Performance / Diagnostics ──
    "PERFORMANCE_HISTORY_SIZE": SettingDefinition(
        name="PERFORMANCE_HISTORY_SIZE",
        type=int,
        default=1000,
        min_value=10,
        description="Request history ring buffer size for PerformanceMiddleware.",
    ),
    "PERFORMANCE_N_PLUS_ONE_THRESHOLD": SettingDefinition(
        name="PERFORMANCE_N_PLUS_ONE_THRESHOLD",
        type=int,
        default=5,
        min_value=2,
        description="Repeated query count that triggers N+1 detection warning.",
    ),
    "SLOW_QUERY_SQL_LENGTH": SettingDefinition(
        name="SLOW_QUERY_SQL_LENGTH",
        type=int,
        default=2000,
        min_value=100,
        description="SQL text truncation length in slow query log.",
    ),
    "SLOW_QUERY_PARAMS_LENGTH": SettingDefinition(
        name="SLOW_QUERY_PARAMS_LENGTH",
        type=int,
        default=500,
        min_value=50,
        description="Parameter text truncation length in slow query log.",
    ),
    "SLOW_QUERY_RETENTION_DAYS": SettingDefinition(
        name="SLOW_QUERY_RETENTION_DAYS",
        type=int,
        default=7,
        min_value=1,
        description="Days to retain slow query log entries before cleanup.",
    ),
    "SECURITY_LOG_RETENTION_DAYS": SettingDefinition(
        name="SECURITY_LOG_RETENTION_DAYS",
        type=int,
        default=90,
        min_value=1,
        description=(
            "Days a security log event is kept; the retention sweeper "
            "deletes older ones."
        ),
    ),
    "NOTIFICATION_RETENTION_DAYS": SettingDefinition(
        name="NOTIFICATION_RETENTION_DAYS",
        type=int,
        default=180,
        min_value=1,
        description=(
            "Days a notification is kept, read or not; the retention sweeper "
            "deletes older ones."
        ),
    ),
    # ── Webhooks ──
    "WEBHOOK_MAX_ATTEMPTS": SettingDefinition(
        name="WEBHOOK_MAX_ATTEMPTS",
        type=int,
        default=8,
        min_value=1,
        max_value=50,
        description=(
            "Attempts a webhook delivery gets before it becomes a dead letter "
            "(state dead_lettered; an operator sends it again with `hyper "
            "webhooks dead-letters retry`)."
        ),
    ),
    "WEBHOOK_RETRY_BASE_SECONDS": SettingDefinition(
        name="WEBHOOK_RETRY_BASE_SECONDS",
        type=float,
        default=30.0,
        min_value=0.0,
        max_value=86400.0,
        description=(
            "Nominal delay after a webhook delivery's first failed attempt; it "
            "doubles per attempt up to WEBHOOK_RETRY_MAX_SECONDS, and each "
            "delay is drawn from [nominal, 1.5 x nominal) so retries spread out "
            "and none comes back sooner than the nominal delay."
        ),
    ),
    "WEBHOOK_RETRY_MAX_SECONDS": SettingDefinition(
        name="WEBHOOK_RETRY_MAX_SECONDS",
        type=float,
        default=21600.0,
        min_value=0.0,
        max_value=604800.0,
        description="Cap on the nominal delay between webhook delivery attempts.",
    ),
    "WEBHOOK_TIMEOUT_SECONDS": SettingDefinition(
        name="WEBHOOK_TIMEOUT_SECONDS",
        type=float,
        default=10.0,
        min_value=0.1,
        max_value=120.0,
        description=(
            "The whole of one webhook attempt — name resolution, connect, TLS, "
            "sending the body and reading the response head — must finish in "
            "this many seconds, or the attempt is a timeout."
        ),
    ),
    "WEBHOOK_MAX_PAYLOAD_BYTES": SettingDefinition(
        name="WEBHOOK_MAX_PAYLOAD_BYTES",
        type=int,
        default=262144,
        min_value=1024,
        max_value=16777216,
        description="Largest serialized event body webhooks.emit() accepts.",
    ),
    "WEBHOOK_SIGNATURE_TOLERANCE_SECONDS": SettingDefinition(
        name="WEBHOOK_SIGNATURE_TOLERANCE_SECONDS",
        type=int,
        default=300,
        min_value=1,
        max_value=86400,
        description=(
            "How far a signed webhook's timestamp may be from the receiver's "
            "clock (either way) before WebhookVerifier refuses it as a replay."
        ),
    ),
    "WEBHOOK_ALLOW_HTTP": SettingDefinition(
        name="WEBHOOK_ALLOW_HTTP",
        type=bool,
        default=False,
        description=(
            "Development only: let webhook endpoints use plain http. Every "
            "other target must be https; hyper doctor warns when this is on "
            "with DEBUG off."
        ),
    ),
    "WEBHOOK_ALLOWED_PRIVATE_NETWORKS": SettingDefinition(
        name="WEBHOOK_ALLOWED_PRIVATE_NETWORKS",
        type=list,
        default=[],
        validator=_validate_cidr_list,
        description=(
            "Development only: CIDR networks a webhook target may resolve to "
            "even though they are not public (e.g. ['127.0.0.1/32'] for a "
            "local receiver). Cloud metadata addresses are refused whatever "
            "this holds."
        ),
    ),
    "WEBHOOK_ALLOWED_PORTS": SettingDefinition(
        name="WEBHOOK_ALLOWED_PORTS",
        type=list,
        default=[],
        validator=_validate_port_list,
        description=(
            "The TCP ports a webhook target URL may name (e.g. [443]); an "
            "empty list lets any port through. Checked at registration and at "
            "every send."
        ),
    ),
    "WEBHOOK_SWEEP_INTERVAL_SECONDS": SettingDefinition(
        name="WEBHOOK_SWEEP_INTERVAL_SECONDS",
        type=float,
        default=60.0,
        min_value=1.0,
        max_value=3600.0,
        description=(
            "How often an idle worker of the webhook queue recovers stuck "
            "deliveries: a 'sending' row whose lease lapsed, or a waiting row "
            "long past its attempt time whose task was lost."
        ),
    ),
    "WEBHOOK_MAX_ENDPOINTS_PER_OWNER": SettingDefinition(
        name="WEBHOOK_MAX_ENDPOINTS_PER_OWNER",
        type=int,
        default=16,
        min_value=1,
        max_value=1000,
        description="Webhook endpoints one owner may have registered at once.",
    ),
    "WEBHOOK_FAILING_ENDPOINT_THRESHOLD": SettingDefinition(
        name="WEBHOOK_FAILING_ENDPOINT_THRESHOLD",
        type=int,
        default=20,
        min_value=1,
        description=(
            "Consecutive failed attempts at which hyper doctor reports an "
            "active webhook endpoint as failing."
        ),
    ),
    "WEBHOOK_RETENTION_DAYS": SettingDefinition(
        name="WEBHOOK_RETENTION_DAYS",
        type=int,
        default=30,
        min_value=1,
        description=(
            "Days a finished webhook delivery (delivered, dead, gone or "
            "cancelled) and its attempts are kept; the retention sweeper "
            "deletes older ones."
        ),
    ),
    # ── Outbound calls ──
    "OUTCALL_STUCK_SECONDS": SettingDefinition(
        name="OUTCALL_STUCK_SECONDS",
        type=float,
        default=900.0,
        min_value=60.0,
        max_value=604800.0,
        description=(
            "An outbound call still queued or sending with no change for this "
            "many seconds makes `hyper doctor` warn (outcalls/stuck): no "
            "worker is sending it. Longer than the longest wait between two "
            "attempts plus one attempt's timeout."
        ),
    ),
    "OUTCALL_DEAD_LETTERS_WINDOW_SECONDS": SettingDefinition(
        name="OUTCALL_DEAD_LETTERS_WINDOW_SECONDS",
        type=float,
        default=86400.0,
        min_value=60.0,
        max_value=2592000.0,
        description=(
            "`hyper doctor` (outcalls/dead_letters) warns about the calls dead-lettered "
            "within this many seconds — a recent failure an operator can act "
            "on (hyper outcalls dead-letters retry), not every dead letter the 30-day retention keeps."
        ),
    ),
    # ── Deadlines ──
    "DEADLINE_LAG_WARN_SECONDS": SettingDefinition(
        name="DEADLINE_LAG_WARN_SECONDS",
        type=float,
        default=60.0,
        min_value=1.0,
        max_value=86400.0,
        description=(
            "`hyper doctor` (deadlines/lag) warns when the oldest due deadline "
            "has waited this many seconds unfired: no DeadlineSweeper runs "
            "against the database, or it cannot keep up."
        ),
    ),
    # ── Commands ──
    "COMMAND_TRACEBACK": SettingDefinition(
        name="COMMAND_TRACEBACK",
        type=bool,
        default=False,
        description=(
            "A `hyper` command that fails unexpectedly prints its traceback "
            "after the one-line report (as `--traceback` does for one run; "
            "DEBUG does it too)."
        ),
    ),
    # ── Messaging ──
    "MESSAGE_PROVIDER_ORDER": SettingDefinition(
        name="MESSAGE_PROVIDER_ORDER",
        type=dict,
        default={},
        description=(
            "Channel name -> its providers' names, in the order a send tries "
            "them ({'sms': ['twilio', 'vonage']}); a provider not named follows "
            "in registration order. Provider choice is configuration, not code."
        ),
    ),
    "MESSAGE_PROVIDER_FAILURES": SettingDefinition(
        name="MESSAGE_PROVIDER_FAILURES",
        type=int,
        default=3,
        min_value=1,
        max_value=1000,
        description=(
            "A channel provider that refuses, times out or raises this many "
            "times in a row leaves rotation for MESSAGE_PROVIDER_COOLDOWN_SECONDS "
            "seconds; the channel's next provider takes its sends."
        ),
    ),
    "MESSAGE_PROVIDER_COOLDOWN_SECONDS": SettingDefinition(
        name="MESSAGE_PROVIDER_COOLDOWN_SECONDS",
        type=float,
        default=60.0,
        min_value=1.0,
        max_value=86400.0,
        description=(
            "Seconds a failing channel provider stays out of rotation before it "
            "is tried again (a channel whose providers are all out still tries "
            "them)."
        ),
    ),
    "MESSAGE_STUCK_SECONDS": SettingDefinition(
        name="MESSAGE_STUCK_SECONDS",
        type=float,
        default=900.0,
        min_value=60.0,
        max_value=604800.0,
        description=(
            "A message delivery still queued or sending with no change for "
            "this many seconds is stuck — no worker is sending it; a "
            "service's doctor reading names it."
        ),
    ),
    # ── Amazon SNS ingest ──
    "SNS_ALLOW_HTTP": SettingDefinition(
        name="SNS_ALLOW_HTTP",
        type=bool,
        default=False,
        description=(
            "Development only: an SNS message's SigningCertURL and SubscribeURL "
            "may be plain http (SNS itself always uses https)."
        ),
    ),
    "SNS_ALLOWED_PRIVATE_NETWORKS": SettingDefinition(
        name="SNS_ALLOWED_PRIVATE_NETWORKS",
        type=list,
        default=[],
        validator=_validate_cidr_list,
        description=(
            "Development only: CIDR networks an SNS certificate or subscribe "
            "URL may resolve to though they are not public (a test signer on "
            "loopback)."
        ),
    ),
    "SNS_TRUSTED_HOSTS": SettingDefinition(
        name="SNS_TRUSTED_HOSTS",
        type=list,
        default=[],
        description=(
            "Hosts (host or host:port) whose certificates and subscribe URLs "
            "are trusted besides SNS's own sns.<region>.amazonaws.com — "
            "development only: a test serving its own signing certificate."
        ),
    ),
    # ── Change feed ──
    "CHANGEFEED_RETRY_DELAY_SECONDS": SettingDefinition(
        name="CHANGEFEED_RETRY_DELAY_SECONDS",
        type=float,
        default=2.0,
        min_value=0.1,
        max_value=3600.0,
        description=(
            "Seconds the change feed waits before posting again a record the "
            "hub could not take (transport failure, 5xx, 408, 429); the wait "
            "doubles each time, up to CHANGEFEED_RETRY_MAX_SECONDS. Nothing "
            "behind that record is posted meanwhile — the feed keeps its order."
        ),
    ),
    "CHANGEFEED_RETRY_MAX_SECONDS": SettingDefinition(
        name="CHANGEFEED_RETRY_MAX_SECONDS",
        type=float,
        default=300.0,
        min_value=0.1,
        max_value=86400.0,
        description=(
            "The longest the change feed waits between two posts of a record "
            "the hub could not take; it retries at this interval until the "
            "hub answers."
        ),
    ),
    "CHANGEFEED_DRAIN_INTERVAL_SECONDS": SettingDefinition(
        name="CHANGEFEED_DRAIN_INTERVAL_SECONDS",
        type=float,
        default=0.5,
        min_value=0.05,
        max_value=3600.0,
        description=(
            "How often the idle workers of the queue given to "
            "install_changefeed post queued change records to the hub — the "
            "latency a subscriber hears of a change with, at most, beside the "
            "queue's poll interval."
        ),
    ),
    "CHANGEFEED_DRAIN_BATCH": SettingDefinition(
        name="CHANGEFEED_DRAIN_BATCH",
        type=int,
        default=100,
        min_value=1,
        max_value=10000,
        description=(
            "Change records one drain pass posts at most; the rest wait for "
            "the next pass."
        ),
    ),
    "CHANGEFEED_BACKLOG_WARN_SECONDS": SettingDefinition(
        name="CHANGEFEED_BACKLOG_WARN_SECONDS",
        type=float,
        default=300.0,
        min_value=1.0,
        max_value=604800.0,
        description=(
            "A change record still waiting for the hub after this many "
            "seconds makes `hyper doctor` warn (changefeed/backlog): the hub "
            "is down or failing, or no worker is draining."
        ),
    ),
    # ── Performance / Diagnostics ──
    "DOCTOR_FSEVENTSD_WARN_MB": SettingDefinition(
        name="DOCTOR_FSEVENTSD_WARN_MB",
        type=int,
        default=4096,
        min_value=1,
        description=(
            "Compressed megabytes of macOS fseventsd at which `hyper doctor` "
            "warns. The daemon accumulates filesystem-event history without "
            "bound and never gives it back until it is restarted."
        ),
    ),
    # ── Rate Limiting ──
    "RATELIMIT_CLEANUP_RETENTION_SECONDS": SettingDefinition(
        name="RATELIMIT_CLEANUP_RETENTION_SECONDS",
        type=int,
        default=3600,
        min_value=60,
        description="Seconds to retain rate limit entries before cleanup.",
    ),
    "SHARD_COUNT": SettingDefinition(
        name="SHARD_COUNT",
        type=int,
        default=0,
        min_value=0,
        max_value=MAX_SHARD_COUNT,
        description=(
            "Shards for per-key striped in-memory maps (rate-limit backends, "
            "WebSocket message limiter). 0 = auto-tune to THREAD_POOL_SIZE x "
            f"{DEFAULT_SHARD_MULTIPLIER}, clamped to "
            f"[{MIN_SHARD_COUNT}, {MAX_SHARD_COUNT}] and rounded up to a power "
            "of two. Raise only if a profile shows shard contention; the "
            "auto-tune already targets a low thread-to-shard collision rate."
        ),
    ),
    "RATELIMIT_MAX_BUCKETS": SettingDefinition(
        name="RATELIMIT_MAX_BUCKETS",
        type=int,
        default=100000,
        min_value=1,
        description=(
            "Hard cap on the number of in-memory rate-limit buckets. When a "
            "shard is full the oldest (least-recently-refilled) bucket is "
            "evicted, bounding memory even under a flood of distinct keys."
        ),
    ),
    "RATELIMIT_TIER_CACHE_TTL_SECONDS": SettingDefinition(
        name="RATELIMIT_TIER_CACHE_TTL_SECONDS",
        type=float,
        default=300.0,
        min_value=1.0,
        max_value=86400.0,
        description=(
            "Seconds a tiered rate limiter reuses a user's resolved tier before "
            "asking the database again. A tier-changing write made by THIS "
            "process drops the entry at COMMIT regardless, so this is the "
            "backstop for changes made elsewhere — a raw SQL update, another "
            "server — and bounds how long one of those can stand."
        ),
    ),
    "RATELIMIT_TIER_CACHE_MAX_ENTRIES": SettingDefinition(
        name="RATELIMIT_TIER_CACHE_MAX_ENTRIES",
        type=int,
        default=4096,
        min_value=1,
        description=(
            "Hard cap on cached per-user rate-limit tiers, per limiter. A "
            "working set larger than this degrades to the uncached cost — one "
            "query per request — not to an error."
        ),
    ),
    "RATELIMIT_IETF_HEADERS": SettingDefinition(
        name="RATELIMIT_IETF_HEADERS",
        type=bool,
        default=True,
        description="Emit IETF RateLimit + RateLimit-Policy headers (draft-ietf-httpapi-ratelimit-headers-10).",
    ),
    "RATELIMIT_LEGACY_HEADERS": SettingDefinition(
        name="RATELIMIT_LEGACY_HEADERS",
        type=bool,
        default=True,
        description="Emit legacy x-ratelimit-* headers alongside IETF headers.",
    ),
    "RATELIMIT_PROBLEM_DETAILS": SettingDefinition(
        name="RATELIMIT_PROBLEM_DETAILS",
        type=bool,
        default=True,
        description="Use RFC 9457 Problem Details JSON format for 429 responses.",
    ),
    # ── Idempotency-Key ──
    "IDEMPOTENCY_METHODS": SettingDefinition(
        name="IDEMPOTENCY_METHODS",
        type=str,
        default="POST,PATCH",
        validator=validate_idempotency_methods,
        description=(
            "Comma-separated HTTP methods whose requests carrying an "
            "Idempotency-Key header IdempotencyMiddleware executes at most once "
            "per (key, caller, method, path). POST and PATCH are the two the "
            "IETF Idempotency-Key draft names as not idempotent by definition; "
            "PUT and DELETE may be added. A safe method (GET, HEAD, OPTIONS, "
            "TRACE) is refused: it has no effect to deduplicate."
        ),
    ),
    "IDEMPOTENCY_TTL_SECONDS": SettingDefinition(
        name="IDEMPOTENCY_TTL_SECONDS",
        type=int,
        default=86400,
        min_value=60,
        max_value=30 * 86400,
        description=(
            "Seconds a completed keyed request's response stays replayable, "
            "counted from when it completed. A retry inside the window gets the "
            "stored response; after it the key is free and a request carrying "
            "it executes again. 24 hours by default, as payment APIs use."
        ),
    ),
    "IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS": SettingDefinition(
        name="IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS",
        type=int,
        default=120,
        min_value=1,
        max_value=86400,
        description=(
            "Seconds a claimed key stays held while its first request has not "
            "finished. A duplicate inside the lease is answered 409 with "
            "Retry-After; a claim whose process died is taken over by the next "
            "request once the lease ends, which executes the handler again. Set "
            "it above the slowest keyed handler: a handler still running when "
            "its lease ends can be run a second time by a retry."
        ),
    ),
    "IDEMPOTENCY_MAX_RESPONSE_BYTES": SettingDefinition(
        name="IDEMPOTENCY_MAX_RESPONSE_BYTES",
        type=int,
        default=1048576,
        min_value=0,
        max_value=64 * 1024 * 1024,
        description=(
            "Largest response body kept for replay. A larger response is still "
            "delivered to the first caller and its key is still held, so the "
            "handler never runs twice; a retry is answered with the stored "
            "status and headers, an empty body, and "
            "Idempotency-Body-Omitted: size. 0 keeps no bodies at all."
        ),
    ),
    "IDEMPOTENCY_ANONYMOUS": SettingDefinition(
        name="IDEMPOTENCY_ANONYMOUS",
        type=str,
        default="refuse",
        choices=frozenset({"refuse", "client_ip"}),
        description=(
            "What a keyed request with no authenticated identity gets. "
            "'refuse' (default) answers 400: the key namespace is per caller, "
            "and without an identity one caller could replay another's "
            "response. 'client_ip' scopes anonymous keys to the resolved client "
            "address instead — callers behind one NAT then share a namespace."
        ),
    ),
    # ── Hot Reload ──
    "HOT_RELOAD_POLL_INTERVAL_SECONDS": SettingDefinition(
        name="HOT_RELOAD_POLL_INTERVAL_SECONDS",
        type=float,
        default=0.3,
        min_value=0.05,
        description="Seconds between file polls in fallback mode (no native watcher).",
    ),
    "HOT_RELOAD_SSE_HEARTBEAT_SECONDS": SettingDefinition(
        name="HOT_RELOAD_SSE_HEARTBEAT_SECONDS",
        type=int,
        default=30,
        min_value=5,
        description="Seconds between SSE keepalive pings for hot reload clients.",
    ),
    "SSE_HEARTBEAT_SECONDS": SettingDefinition(
        name="SSE_HEARTBEAT_SECONDS",
        type=float,
        default=15.0,
        min_value=0.05,
        max_value=3600.0,
        description=(
            "Seconds a Response.sse stream may sit with no event before it "
            "writes an SSE comment line. The write is how a client that went "
            "away is found: a stream with nothing to send would otherwise hold "
            "its worker thread until its next event, which on an idle stream "
            "is never. Also keeps idle-timeout proxies from cutting the stream."
        ),
    ),
    "SSE_SHUTDOWN_RETRY_MS": SettingDefinition(
        name="SSE_SHUTDOWN_RETRY_MS",
        type=int,
        default=2000,
        min_value=0,
        max_value=3_600_000,
        description=(
            "The retry hint, in milliseconds, of the 'ended' event (reason "
            "'shutdown') a Response.sse stream sends when the server begins "
            "shutting down: how long the browser's EventSource waits before "
            "it reconnects, to another replica or to this one restarted. The "
            "stream then closes, so the shutdown drain does not wait for it."
        ),
    ),
    # ── Tasks ──
    "TASK_WORKERS": SettingDefinition(
        name="TASK_WORKERS",
        type=int,
        default=4,
        min_value=1,
        max_value=64,
        description="Number of background task worker threads",
    ),
    "TASK_MAX_QUEUE_SIZE": SettingDefinition(
        name="TASK_MAX_QUEUE_SIZE",
        type=int,
        default=10000,
        min_value=1,
        max_value=1000000,
        description="Maximum number of pending tasks in the queue",
    ),
    "TASK_DEAD_LETTERS_MAX_SIZE": SettingDefinition(
        name="TASK_DEAD_LETTERS_MAX_SIZE",
        type=int,
        default=10000,
        min_value=1,
        max_value=1000000,
        description="Maximum number of dead letters kept",
    ),
    "TASK_MAX_PENDING_PER_OWNER": SettingDefinition(
        name="TASK_MAX_PENDING_PER_OWNER",
        type=int,
        default=None,
        min_value=1,
        nullable=True,
        description=(
            "Max pending tasks per owner (the owner= an enqueue names); None "
            "(`none`, the default) is no limit; 0 is refused."
        ),
    ),
    "TASK_CIRCUIT_FAILURE_THRESHOLD": SettingDefinition(
        name="TASK_CIRCUIT_FAILURE_THRESHOLD",
        type=int,
        default=5,
        min_value=1,
        description="Consecutive failures before a task's circuit breaker opens",
    ),
    "TASK_CIRCUIT_RECOVERY_SECONDS": SettingDefinition(
        name="TASK_CIRCUIT_RECOVERY_SECONDS",
        type=float,
        default=30.0,
        min_value=0.0,
        description="Seconds an open circuit waits before probing recovery",
    ),
    "TASK_CIRCUIT_FAILURE_WINDOW_SECONDS": SettingDefinition(
        name="TASK_CIRCUIT_FAILURE_WINDOW_SECONDS",
        type=float,
        default=300.0,
        min_value=0.0,
        description="Rolling window (seconds) for circuit-breaker failure counting",
    ),
    "TASK_CIRCUIT_PROBE_LEASE_SECONDS": SettingDefinition(
        name="TASK_CIRCUIT_PROBE_LEASE_SECONDS",
        type=float,
        default=300.0,
        min_value=1.0,
        description=(
            "Seconds a half-open circuit's single recovery probe holds the "
            "circuit. A probe that is refused, cancelled or lost releases it at "
            "once; one that never reports back releases it when this lease "
            "ends, so a lost probe cannot keep the circuit shut forever."
        ),
    ),
    "TASK_TIMEOUT_STOP_GRACE_SECONDS": SettingDefinition(
        name="TASK_TIMEOUT_STOP_GRACE_SECONDS",
        type=float,
        default=1.0,
        min_value=0.0,
        max_value=60.0,
        description=(
            "Seconds a timed-out synchronous task is given to stop after "
            "task_stop_requested() turns true. A task still running after it "
            "is abandoned: it is reported as such and retried only when it is "
            "declared idempotent, because Python cannot stop the thread and a "
            "retry would run beside it."
        ),
    ),
    # ── Jobs ──
    "JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS": SettingDefinition(
        name="JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS",
        type=float,
        default=5.0,
        min_value=0.001,
        max_value=3600.0,
        description=(
            "Seconds an enqueue naming an owner, on a queue with "
            "max_pending_per_owner, waits for that owner's admission lock -- "
            "held by another enqueue for the same owner until its transaction "
            "ends. Past it the enqueue is refused (OwnerAdmissionTimeout) and "
            "writes nothing, instead of stalling behind a transaction held "
            "open. JobClient(owner_admission_timeout_seconds=) overrides it per client."
        ),
    ),
    "JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS": SettingDefinition(
        name="JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS",
        type=float,
        default=10.0,
        min_value=0.1,
        max_value=3600.0,
        description=(
            "Seconds an embedded job fleet's graceful stop (the application's "
            "shutdown sequence, EmbeddedWorkers.stop() / JobQueue.stop() without "
            "a timeout) waits for each worker to finish the job it is running. "
            "A worker still running past it is left to finish if the process "
            "lives on; if it exits, the monitor reclaims the job. The "
            "in-process task queue's own bound is TASK_SHUTDOWN_TIMEOUT_SECONDS. "
            "The application's shutdown hooks as a whole are bounded by "
            "SHUTDOWN_HOOK_BUDGET_SECONDS, so keep this under it."
        ),
    ),
    "JOB_ENGINE_MAX_MAP_LENGTH": SettingDefinition(
        name="JOB_ENGINE_MAX_MAP_LENGTH",
        type=int,
        default=1000,
        min_value=1,
        max_value=100000,
        description=(
            "The most child jobs one mapped DAG node (some_job.expand(arg="
            "upstream)) may be expanded into: a run records the value when it is "
            "created (jorb_dag.max_map_length), and a mapped node whose upstream "
            "returns a longer list is dead-lettered naming both numbers instead "
            "of writing the children. The bound on a run's fan-out from one "
            "upstream result."
        ),
    ),
    "JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT": SettingDefinition(
        name="JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT",
        type=int,
        default=1000,
        min_value=1,
        max_value=100000,
        description=(
            "The lines one attempt of a job keeps in its attempt log (jorb_log): "
            "what the job logs through the platform logger while the attempt "
            "runs. Past it the OLDEST are dropped -- the worker's buffer and the "
            "table keep the newest this many -- and readers show how many "
            "earlier lines were dropped (hyper jobs jobs logs, GET "
            "/api/jobs/{id}/logs). Each line is at most "
            "hyperdjango.jobs.attempt_logs.MAX_LINE_CHARS characters. There is "
            "no unbounded setting: a job looping on a log call must not grow "
            "the table without limit."
        ),
    ),
    "JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS": SettingDefinition(
        name="JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS",
        type=float,
        default=5.0,
        min_value=0.1,
        max_value=3600.0,
        description=(
            "Seconds between writes of a RUNNING attempt's buffered log lines to "
            "jorb_log; the attempt's end writes the rest. What a reader of a "
            "running job's logs lags by, and what a worker that dies mid-attempt "
            "can lose."
        ),
    ),
    "JOB_ENGINE_LOG_LEVEL": SettingDefinition(
        name="JOB_ENGINE_LOG_LEVEL",
        type=str,
        default="INFO",
        choices=frozenset(
            {"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}
        ),
        description=(
            "The lowest level a job's attempt log captures: a record the job "
            "logs below it is not kept (it still reaches the process's own "
            "sinks)."
        ),
    ),
    "JOB_ENGINE_DATABASE_URL": SettingDefinition(
        name="JOB_ENGINE_DATABASE_URL",
        type=str,
        default="",
        description=(
            "PostgreSQL URL of the database the job engine's tables live on, "
            "when it is not the application's own -- the ONE place it is "
            "named. Every hyper jobs command (unless given --database), the "
            "front, the doctor, JobClient.create() / .from_config(), an "
            "embedded JobQueue and EmbeddedWorkers use it; empty: the "
            "platform's database "
            "(DATABASE_URL). An enqueue riding a transaction on the "
            "application's database is then refused by name "
            "(CrossDatabaseEnqueue)."
        ),
    ),
    # ── Deployment ──
    "PROCESS_COUNT": SettingDefinition(
        name="PROCESS_COUNT",
        type=int,
        default=1,
        min_value=1,
        max_value=100_000,
        description=(
            "How many server processes serve this application against the same "
            "database — on this host and every other. The platform cannot count "
            "processes on other hosts, so this is the operator's statement of "
            "it. Above one, the doctor FAILs every installed authority whose "
            "state lives in one process's memory (in-memory rate limiter, "
            "LocMem cache or query cache, in-memory session store, in-process "
            "login lockout, OAuth nonce set, in-memory task queue, unclaimed "
            "scheduler): each process would decide from its own copy."
        ),
    ),
    # ── Internationalization ──
    "LOCALE_PATHS": SettingDefinition(
        name="LOCALE_PATHS",
        type=list,
        default=[],
        description="Directories to scan for .po translation files",
    ),
}


# ── Default settings ──────────────────────────────────────────────────────────
#
# DEFAULTS is DERIVED from the definitions above: one declaration per setting.
# It used to be a 320-entry literal copy of every ``SettingDefinition.default``
# kept beside them, held equal only by two tests that compared the copies.


def _default_of(definition: SettingDefinition) -> object:
    """The value DEFAULTS holds for ``definition``: its default, a fresh
    secret for a per-process random one, and a container copied so a write to
    DEFAULTS (``patch.dict``-style tests) never edits the definition."""
    default = definition.default
    if default == RANDOM_PER_PROCESS:
        return secrets.token_urlsafe(32)
    if isinstance(default, list):
        return list(default)
    if isinstance(default, dict):
        return dict(default)
    return default


DEFAULTS: dict[str, object] = {
    name: _default_of(definition) for name, definition in SETTING_DEFINITIONS.items()
}


# ── Settings validation ──────────────────────────────────────────────────────


#: The shortest ``SECRET_KEY`` this platform will sign production traffic with.
#:
#: Everything that mints a key for a deployment already produces more than this
#: — ``secrets.token_urlsafe(32)`` is 43 characters — and the registry's own
#: secret requirements use 32 as their floor, so this is the number the
#: platform already believed in without ever enforcing it.
SECRET_KEY_MIN_LENGTH = 32


def secret_key_refusal(value: str) -> str | None:
    """Why *value* cannot be a production signing key, or ``None`` if it can.

    The ONE rule. Emptiness was the only thing anything ever tested, and that
    left a whole class of key through: a short constant signs every session
    cookie, CSRF token, password-reset link and API key on a deployment, and a
    short constant that was published in a repository signs them for anybody
    who can read it. A key is not a boolean.

    The sentence it returns is written to be pasted into a terminal by whoever
    has to fix it, so every caller — the boot validator, the ``--prod`` guard,
    ``hyper doctor``, the systemd unit generator — says the same thing about
    the same key rather than each grading it on its own scale.
    """
    if not value:
        return "not set"
    if len(value) < SECRET_KEY_MIN_LENGTH:
        return (
            f"only {len(value)} characters; at least {SECRET_KEY_MIN_LENGTH} "
            "random characters are required (python -c "
            "'import secrets; print(secrets.token_urlsafe(32))')"
        )
    return None


class SettingsError(RuntimeError):
    """A setting violates its own declaration, so the process refuses to run.

    Its own class because the refusal has one correct presentation — the
    message, without a traceback, to whoever tried to start the server — and a
    caller cannot tell that apart from any other ``RuntimeError`` escaping the
    boot. ``hyper run`` and ``hyper start`` catch exactly this and print what
    it says.

    ``settings`` holds the names that failed, so a caller can report on one
    without parsing the message.
    """

    def __init__(self, message: str, settings: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.settings = settings


def range_refusal(defn: SettingDefinition, value: object) -> str | None:
    """Why *value* is outside ``defn``'s declared bounds, or None if it is not.

    The ONE rule for ``min_value`` / ``max_value``. Every tier that resolves a
    setting asks this same function, so a bound declared once is enforced
    everywhere a value can arrive. It used to be applied only where
    ``validate_settings`` was called, which the env tier never is: a
    ``HYPER_*`` variable had its TYPE coerced and its RANGE ignored, so
    ``HYPER_MAX_BODY_SIZE=0`` resolved to 0 against a declared minimum of 1 —
    the ASGI bridge then rejected every request carrying a body while the
    native server, which treats 0 as "unset", kept its own default and changed
    nothing. Neither layer said anything.

    ``out_of_range`` does not change what is out of range — a bound is a bound
    on every tier, and boot validation refuses a value past it by name whatever
    the policy says. The policy decides what the ENV tier does on the way into
    the override cache: ``"refuse"`` drops the value and the default applies;
    ``"clamp"`` passes it through untouched, because that setting's resolver
    folds it into the range itself (the worker count and the pool size), and
    boot validation still names the fat-finger before a server is built.
    """
    if not isinstance(value, (int, float)):
        return None
    if defn.min_value is not None and value < defn.min_value:
        return f"value {value} is below minimum {defn.min_value}"
    if defn.max_value is not None and value > defn.max_value:
        return f"value {value} is above maximum {defn.max_value}"
    return None


def validate_settings(settings: dict[str, object] | None = None) -> list[str]:
    """Validate settings against SETTING_DEFINITIONS.

    If *settings* is None, uses get_all_settings() to gather current values.
    Returns a list of error strings (empty list = all valid). Each error
    starts with the name of the setting it is about, which is what lets the
    refusal name them on its first line.
    """
    if settings is None:
        settings = get_all_settings()

    errors: list[str] = []

    for name, defn in SETTING_DEFINITIONS.items():
        value = settings.get(name, defn.default)

        # ── Required check (SECRET_KEY must be usable in production) ──
        if defn.required:
            debug = settings.get("DEBUG", False)
            refusal = secret_key_refusal(str(value or ""))
            if refusal is not None:
                if debug:
                    if not value:
                        value = secrets.token_hex(32)
                        settings[name] = value
                        _logger.warning(
                            "%s not set — using auto-generated key (development only)",
                            name,
                        )
                else:
                    errors.append(
                        f"{name}: required setting is {refusal}. DEBUG is off, so "
                        f"no development key is generated — set {name} (env "
                        f"HYPER_{name} or the Django setting HYPERDJANGO_{name})"
                    )
                    continue

        # ── Skip validation on empty non-required strings ──
        if value == "" and defn.type is str and not defn.required:
            continue

        # ── None is the declared "no limit" of a nullable setting ──
        if value is None and defn.nullable:
            continue

        # ── Type check ──
        if not isinstance(value, defn.type):
            errors.append(
                f"{name}: expected type {defn.type.__name__}, "
                f"got {type(value).__name__} ({value!r})"
            )
            continue

        # ── Range checks (int/float only) ──
        out_of_range = range_refusal(defn, value)
        if out_of_range is not None:
            errors.append(f"{name}: {out_of_range}")

        # ── Choice check (str only) ──
        if defn.choices is not None and isinstance(value, str):
            if value not in defn.choices:
                errors.append(
                    f"{name}: value {value!r} is not one of {sorted(defn.choices)}"
                )

        # ── Custom validator hook (raises ValueError on invalid value) ──
        if defn.validator is not None:
            try:
                defn.validator(value)
            except ValueError as exc:
                errors.append(str(exc))

    return errors


# ── Environment loading ──────────────────────────────────────────────────────


def _strict_int(raw: str, *, allow_negative: bool) -> int:
    """An environment integer: a bare run of ASCII digits, nothing else.

    ``int()`` is a Python-literal parser, not an environment one: it takes
    ``"1_000"``, ``"+5"``, ``" 5 "`` and ``"٥"`` (any Unicode decimal digit).
    Every one of those is a spelling the native readers of the same variable
    refuse — they take a bare run of ASCII digits — so the two halves of one
    process could disagree about whether a knob was set at all, and a typo
    such as ``1_0000`` for ``10000`` reached the server as a number nobody
    wrote. A leading ``-`` is accepted only for a setting whose declared range
    admits a negative value. Anything else raises ValueError, which the loader
    reports by the variable's name and skips.
    """
    digits = raw[1:] if allow_negative and raw[:1] == "-" else raw
    if not (digits.isascii() and digits.isdigit()):
        raise ValueError("not a bare run of ASCII digits")
    return int(raw)


# A plain decimal number: optional sign, digits with an optional fraction (or a
# fraction alone), an optional exponent. ASCII only, anchored with \Z.
_ENV_FLOAT_RE = immortal(
    re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
)


def _strict_float(raw: str, *, allow_negative: bool) -> float:
    """An environment float: a plain ASCII decimal, finite.

    ``float()`` takes ``"inf"``, ``"nan"``, ``"1_0"``, surrounding whitespace
    and non-ASCII digits, so a typo or a non-number reached a setting as a
    value nobody meant (``nan`` compares false with every bound). A leading
    ``-`` is accepted only where the declared range admits a negative value.
    Anything else raises ValueError, reported by the variable's name.
    """
    if not _ENV_FLOAT_RE.match(raw):
        raise ValueError("not a plain decimal number")
    if raw[:1] == "-" and not allow_negative:
        raise ValueError("a negative value is outside this setting's range")
    value = float(raw)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("not a finite number")
    return value


def _coerce_value(
    raw: str, target_type: type, *, allow_negative: bool = False
) -> object:
    """Coerce a raw string from environment to the target type.

    Integers are parsed strictly (:func:`_strict_int`); ``allow_negative`` is
    whether the setting's declared range admits a value below zero. A
    mapping (``MESSAGE_PROVIDER_ORDER``, ``SECURE_CSP``) is a JSON object --
    anything else is refused, never kept as the string it was (which every
    reader of the setting would then misread).
    """
    if target_type is bool:
        return parse_bool(raw)
    if target_type is int:
        return _strict_int(raw, allow_negative=allow_negative)
    if target_type is float:
        return _strict_float(raw, allow_negative=allow_negative)
    if target_type is dict:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("a mapping setting is a JSON object")
        return parsed
    if target_type is list:
        # Comma-separated values, strip whitespace
        if not raw.strip():
            return []
        return [item.strip() for item in raw.split(",")]
    # str — return as-is
    return raw


def load_env_settings(
    env: dict[str, str] | None = None,
    dotenv_path: pathlib.Path | None = None,
) -> dict[str, object]:
    """Load settings from HYPER_* environment variables and optional .env file.

    Reads HYPER_<NAME> from environment and maps to <NAME> in settings.
    Also reads a .env file from project root (if it exists) as a lower-priority
    source. Environment variables override .env values.

    Returns a dict of setting name -> coerced value (only settings that were
    found in the environment / .env file).
    """
    if env is None:
        env = dict(os.environ)

    # ── Load .env file (lower priority) ──
    file_vars: dict[str, str] = {}
    if dotenv_path is not None:
        file_vars = read_env_file(dotenv_path)
    else:
        # Auto-detect .env in current working directory
        default_env = pathlib.Path.cwd() / ".env"
        file_vars = read_env_file(default_env)

    result: dict[str, object] = {}

    for name, defn in SETTING_DEFINITIONS.items():
        env_key = f"HYPER_{name}"

        # Environment variable takes priority over .env file
        raw: str | None = env.get(env_key)
        if raw is None:
            # Check .env file (with HYPER_ prefix first, then bare name)
            raw = file_vars.get(env_key)
            if raw is None:
                raw = file_vars.get(name)
        if raw is None:
            continue

        if defn.nullable and raw == NONE_LITERAL:
            # The platform's one spelling of None in text: no limit. An empty
            # value is NOT it -- an unset shell variable expands to empty, and
            # a typo must not silently remove a limit -- so "" falls through
            # to the coercion below and is refused by name.
            result[name] = None
            continue

        # Coerce per-key: a single malformed value (e.g. HYPER_POOL_SIZE=abc,
        # which int() rejects) must NOT abort the whole load and silently discard
        # every other override — including security secrets that would then fall
        # back to an insecure auto-default. Log only the offending KEY and its
        # expected type; NEVER the value or the exception message (int()/float()
        # ValueErrors echo the bad literal, which may be a secret). Keep loading.
        try:
            coerced = _coerce_value(
                raw,
                defn.type,
                allow_negative=defn.min_value is None or defn.min_value < 0,
            )
        except ValueError, TypeError:
            _logger.error(
                "Ignoring malformed env setting %s: could not coerce to %s",
                env_key,
                defn.type.__name__,
            )
            continue

        # A declared bound is enforced here, on the way into the cache, by the
        # same rule every other tier asks. This runs once per process when the
        # env overrides are first loaded — never per ``get_setting`` call, which
        # is a hot path. What the ENV tier does with a value outside the bound
        # is the setting's own declaration: a clamping setting (the worker
        # count, the pool size) passes the value through untouched, because its
        # resolver folds it into the range and boot validation still names the
        # fat-finger before a server is built; every other setting refuses the
        # value by NAME and falls back to its default, the way a malformed one
        # already did. The value is echoed, because a range message is about a
        # number the operator typed, not about a secret.
        if defn.out_of_range == "clamp":
            result[name] = coerced
            continue

        out_of_range = range_refusal(defn, coerced)
        if out_of_range is not None:
            _logger.error(
                "Ignoring out-of-range env setting %s: %s (using the default)",
                env_key,
                out_of_range,
            )
            continue

        result[name] = coerced

    return result


# ── Settings access ──────────────────────────────────────────────────────────


# ── Settings resolution cache ────────────────────────────────────────────
#
# get_setting() is on the hot path — called ~6 times per request to look up
# values like CACHE_KEY_PREFIX, CACHE_VERSION, APPEND_SLASH, etc. In the v0.14.4
# hypernews profile it showed up at 396ms self-time / 324K calls on the cached
# `/` endpoint alone. The old implementation did a Python-level
# `from django.conf import settings` inside the function body on EVERY call
# plus an f-string format plus a getattr against Django's LazySettings proxy.
#
# Strategy: split the two sources. Django overrides are cached in
# _DJANGO_OVERRIDES (populated lazily on first call, auto-invalidated via
# the ``setting_changed`` signal). DEFAULTS is read fresh on every call
# because dict.get is ~40 ns — not a hot path cost, and because test code
# uses ``unittest.mock.patch.dict(DEFAULTS, ...)`` to override defaults
# locally and expects those overrides to take effect immediately.

# Sentinel: name not found in any source. Pinned — every tier of every
# get_setting call compares against it, so an ordinary object here would put a
# reference count all twenty-four threads share in the middle of the hot path.
_SETTING_MISSING = immortal(object())

# Cached Django settings proxy. Resolved lazily on first call. None means
# "not yet probed"; False means "Django not available (standalone mode)".
_django_settings_ref: object = None


class _UnpopulatedOverrides(dict):
    """Sentinel marking the Django-override cache as not-yet-scanned.

    An empty ``dict`` whose *type* signals "unpopulated". ``get_setting``
    performs a SINGLE atomic read of the ``_DJANGO_OVERRIDES`` global and
    decides purely from the value it read: if it is one of these sentinels,
    (re)populate; otherwise use it directly. Encoding the populated-state in
    the reference itself (instead of a separate boolean flag) removes the
    read-flag-then-read-dict TOCTOU that let a concurrent invalidation slip
    an emptied dict in between — the root of the "wrong default returned"
    race under free-threading. Being a real (empty) dict also preserves the
    ``in`` / ``len`` / ``.get`` introspection some scripts perform,
    and keeping it distinct from a genuinely-empty populated dict avoids
    re-scanning Django on every call when a project sets zero overrides.
    """

    # Subclasses the builtin ``dict`` (a C type) so the sentinel is itself a
    # real empty dict.
    # slots-required: a @dataclass cannot model a ``dict`` subclass.
    __slots__ = ()


# The ONE not-yet-scanned sentinel. Every site that invalidates the Django
# tier publishes this same pinned instance rather than a fresh one: nothing
# ever writes into it (it is only ever read by an ``isinstance`` test, a
# ``.get`` that misses and a ``len``), so one instance is all the state there
# is, and it is the instance a reader meets on every call before the first
# population and after every invalidation. One pinned object, not one per
# invalidation — pinning is permanent, so a per-invalidation sentinel would be
# an unbounded set of objects that are never freed.
_UNPOPULATED_OVERRIDES: _UnpopulatedOverrides = immortal(_UnpopulatedOverrides())

# Cache of names that Django settings override (resolved values only).
# Populated lazily on first ``get_setting`` call. Auto-invalidated via the
# ``setting_changed`` signal wired in ``_subscribe_to_setting_changed``.
# Published only via whole-object reference swap — never mutated in place, and
# every published dict is pinned with its values by the populating function.
_DJANGO_OVERRIDES: dict[str, object] = _UNPOPULATED_OVERRIDES

# Cache of env-var overrides loaded from HYPER_* environment variables and
# the .env file. Populated lazily on first ``get_setting`` call. Persists
# for the process lifetime — env vars don't change at runtime.
#
# Published the same way as the Django tier and for the same reason: by
# swapping the reference, never by mutating the dict readers hold. The
# flag-and-mutate shape this replaced had the TOCTOU the Django tier was fixed
# away from — a reader that saw the flag False repopulated the dict, and a
# concurrent ``clear_settings_cache`` then emptied the dict every later reader
# believed was populated, so a process with ``HYPER_APPEND_SLASH=false`` set
# handed out the DEFAULT instead.
#
# The not-yet-scanned state lives in the reference itself, and it is ``None``
# rather than the Django tier's empty-dict sentinel: this is the hot path, and
# ``None`` is immortal, so testing for it costs a constant load. (The Django
# tier's sentinel is pinned too now, so both tiers read for free; ``None``
# stays here because nothing introspects this dict from outside, which is the
# only thing the empty-dict sentinel buys.)
_ENV_OVERRIDES: dict[str, object] | None = None

# Forced overrides — the one tier above all four resolution sources.
#
# The four sources are ordered by how permanent they are: a Django setting
# outranks an environment variable, which outranks DEFAULTS. That ordering is
# right for a running process and wrong for a caller that needs to ASK a
# question: "what does this code do when DEBUG is off". Such a caller cannot
# reach the answer by patching DEFAULTS, because whichever higher tier is
# already set keeps winning and the patch silently measures the other branch —
# and it must not reach it by editing Django settings or the environment
# either, since those belong to the process, not to the question.
#
# So one tier sits above the four, empty in every process that does not use it.
# ``hyperdjango.testkit.override_setting`` is its only intended writer; it
# restores exactly what it found. The read cost when unused is the truth test
# of an empty dict, which is why ``get_setting`` checks the dict itself rather
# than a companion flag.
#
# The dict is pinned: that truth test is the FIRST thing every get_setting call
# does, so an ordinary object here would be a reference count every thread
# contends for on a line whose whole point is to cost nothing. What a test
# writes into it stays ordinary, and is restored away.
_FORCED_OVERRIDES: dict[str, object] = immortal({})


def force_setting(name: str, value: object) -> object:
    """Install a highest-precedence value for ``name``; return the old entry.

    The return value is opaque — hand it back to :func:`unforce_setting`
    unchanged. It encodes "there was no forced value here before" as well as a
    previous one, so nested overrides of the same name unwind correctly.
    """
    previous = _FORCED_OVERRIDES.get(name, _SETTING_MISSING)
    _FORCED_OVERRIDES[name] = value
    return previous


def unforce_setting(name: str, previous: object) -> None:
    """Undo one :func:`force_setting`, restoring exactly what it displaced."""
    if previous is _SETTING_MISSING:
        _FORCED_OVERRIDES.pop(name, None)
    else:
        _FORCED_OVERRIDES[name] = previous


def _resolve_django_settings() -> object:
    """Return the Django settings LazySettings proxy, or False if unavailable.

    "Unavailable" covers both the case where Django isn't installed AND
    the case where Django is importable but settings aren't configured
    (no DJANGO_SETTINGS_MODULE, no settings.configure() call). Cached
    after first probe so we don't pay the import + configured check on
    every get_setting() call.

    When Django IS configured, also subscribes to the ``setting_changed``
    signal so runtime mutations (e.g. from ``@override_settings`` in tests,
    or direct assignment) auto-invalidate the get_setting() cache.
    """
    global _django_settings_ref
    # Resolve into a LOCAL and return the LOCAL — never re-read the global at
    # the return. A concurrent clear_settings_cache() sets the global back to
    # None; if we returned the global here it could read as None mid-call, and
    # _populate_django_overrides() would then treat None as a live settings
    # object (None is not False), getattr its way to an empty override dict,
    # and publish it — every reader then sees the DEFAULTS fallback instead of
    # the configured value. Resolving into `ref` closes that window: the
    # returned value is always the proxy or False, never None.
    ref = _django_settings_ref
    if ref is None:
        try:
            # Django is optional: the lazy binding imports it here, and an
            # absent Django raises ImportError on this line, inside the try.
            django_settings = _django_conf_settings

            # LazySettings.configured is a property that returns True if
            # settings have been loaded. False means access would raise
            # ImproperlyConfigured — treat the whole proxy as unavailable.
            if django_settings.configured:
                ref = django_settings
                _django_settings_ref = ref
                _subscribe_to_setting_changed()
            else:
                ref = False
                _django_settings_ref = False
        # blind-except: probing an unconfigured/half-initialized Django settings proxy can raise ImproperlyConfigured (or import errors); treat settings as unavailable and fall back to built-in defaults rather than crashing every get_setting() call.
        except Exception:
            ref = False
            _django_settings_ref = False
    return ref


# Guard to avoid double-registering the setting_changed receiver.
_setting_changed_subscribed = False


def _subscribe_to_setting_changed() -> None:
    """Auto-invalidate ``_DJANGO_OVERRIDES`` when Django settings change.

    Django fires ``django.test.signals.setting_changed`` whenever a setting
    is set via ``@override_settings`` or ``settings.configure()`` or any
    direct assignment through ``LazySettings.__setattr__``. Hook into it
    so tests that mutate HYPERDJANGO_* settings at runtime see the new
    values on the next get_setting() call without needing to remember
    to call clear_settings_cache() manually.
    """
    global _setting_changed_subscribed
    if _setting_changed_subscribed:
        return
    try:
        setting_changed = _django_setting_changed

        def _on_setting_changed(sender, setting, value, enter, **kwargs):
            # Only invalidate for HYPERDJANGO_* settings — ignore unrelated ones.
            if isinstance(setting, str) and setting.startswith("HYPERDJANGO_"):
                # Invalidate the whole Django-override snapshot: next
                # get_setting() re-probes Django and rebuilds. Lower the
                # POPULATED flag FIRST, then swap in a fresh empty dict so a
                # concurrent reader never sees a half-cleared dict (which
                # would race pop -> KeyError under free-threading). Single
                # atomic reference swap; never mutate the live dict in place.
                global _DJANGO_OVERRIDES
                _DJANGO_OVERRIDES = _UNPOPULATED_OVERRIDES
                # Let derived caches (e.g. cache.py namespace memo) refresh.
                _notify_settings_changed()

        # Hold a strong reference to prevent GC (signal uses weakrefs by default).
        global _setting_changed_receiver
        _setting_changed_receiver = _on_setting_changed
        setting_changed.connect(_setting_changed_receiver, weak=False)
        _setting_changed_subscribed = True
    # blind-except: setting_changed auto-invalidation is a test-time convenience; django.test.signals may be unavailable in production, in which case we simply skip subscribing (callers can still clear_settings_cache() manually).
    except Exception:
        pass


# Strong ref to the signal receiver, so it isn't garbage collected.
_setting_changed_receiver = None


# Observers notified whenever the settings cache is invalidated. Lets downstream
# modules (e.g. cache.py's namespace memo) drop derived caches without polling
# get_setting() on every hot-path call.
#
# Copy-on-write behind ``_observers_lock``: registration can happen after import
# time and the notify loop can run from any thread, which is the platform's rule
# for when a registry takes a lock (see ``hyperdjango.extensions``). The read is
# one attribute load, so an invalidation never blocks on a registration.
_settings_changed_observers: tuple[Callable[[], None], ...] = ()
_observers_lock = threading.Lock()


def register_settings_changed_hook(fn: Callable[[], None]) -> None:
    """Register a callback fired when the settings cache is invalidated.

    Duplicate policy: an observer list that DEDUPs by identity — the same
    function registered twice is notified once, so a module re-imported under
    a second name does not drop its derived cache twice per invalidation.
    """
    global _settings_changed_observers
    with _observers_lock:
        if fn not in _settings_changed_observers:
            _settings_changed_observers = (*_settings_changed_observers, fn)


def _notify_settings_changed() -> None:
    for fn in _settings_changed_observers:
        with contextlib.suppress(Exception):
            fn()


def clear_settings_cache() -> None:
    """Invalidate the get_setting() caches (Django + env) and proxy ref.

    Call this from tests after mutating Django settings or env vars at
    runtime so subsequent get_setting() calls re-probe the sources of
    truth. Typically not needed for Django settings because the
    ``setting_changed`` signal auto-invalidates them.
    """
    global _django_settings_ref, _DJANGO_OVERRIDES, _ENV_OVERRIDES
    # Single atomic reference swap back to the unpopulated sentinel — the next
    # get_setting() rebuilds. Readers do one atomic read of _DJANGO_OVERRIDES,
    # so they see either the old fully-populated snapshot or this sentinel,
    # never a half-cleared dict.
    _DJANGO_OVERRIDES = _UNPOPULATED_OVERRIDES
    _ENV_OVERRIDES = None
    _django_settings_ref = None
    _notify_settings_changed()


_register_setting_lock = threading.Lock()


def register_setting(definition: SettingDefinition) -> None:
    """Declare an application's own setting, so every tier resolves it.

    ``get_setting`` reads ``HYPER_<NAME>``, ``.env`` and Django
    ``HYPERDJANGO_<NAME>`` only for names in ``SETTING_DEFINITIONS`` — an
    application name that is not declared resolves to its ``DEFAULTS`` entry
    whatever the operator exported. This adds the definition and its default,
    then drops the resolution caches so the next ``get_setting`` reads the
    environment again with the name included. An environment value is coerced
    to ``definition.type`` and held to its range exactly as a platform
    setting's is (a value outside it is refused by name and the default used).

    Call it at import of the module that owns the setting, before the value is
    read.

    Duplicate policy: registering an equal definition again is a no-op; a
    different definition under a name already declared — the platform's own or
    another application's — raises ``ValueError``, because taking the name over
    would change what an existing setting means for every reader in the
    process.
    """
    with _register_setting_lock:
        existing = SETTING_DEFINITIONS.get(definition.name)
        if existing is not None:
            if existing == definition:
                return
            raise ValueError(
                f"setting {definition.name} is already declared with a different "
                f"definition; choose another name"
            )
        SETTING_DEFINITIONS[definition.name] = definition
        DEFAULTS[definition.name] = definition.default
    clear_settings_cache()


def _populate_env_overrides() -> dict[str, object]:
    """Populate ``_ENV_OVERRIDES`` from HYPER_* env vars + .env file.

    Called lazily from ``get_setting`` on first use, like the Django overrides
    path. Env vars are static at runtime so this only runs once per process.

    Builds a fresh dict and publishes it with one assignment, then returns it,
    so the caller reads the snapshot it published rather than re-reading a
    global a concurrent invalidation may already have replaced.

    The dict and every value in it are pinned BEFORE the publish, so the first
    reader to see the published snapshot already reads it for free. See
    :func:`_populate_django_overrides` for what bounds the number of pinned
    snapshots.
    """
    global _ENV_OVERRIDES
    fresh: dict[str, object] = {}
    with contextlib.suppress(Exception):
        fresh.update(load_env_settings())
    immortalize_values(fresh)
    _ENV_OVERRIDES = immortal(fresh)
    return fresh


def _populate_django_overrides() -> dict[str, object]:
    """Populate ``_DJANGO_OVERRIDES`` by scanning Django settings once.

    Iterates every key in DEFAULTS and probes Django settings for the
    corresponding HYPERDJANGO_* attribute. Any attribute that Django
    defines (overrides a default or provides a new value) is cached.
    Called lazily from ``get_setting`` on first use.

    Thread-safety: builds a FRESH dict and publishes it with a single atomic
    reference swap — the live dict readers hold is never mutated in place.
    Returns the freshly published dict so the caller holds a consistent
    snapshot even if a concurrent invalidation resets the cache right after.

    Lifetime: the published dict and every value in it are pinned before the
    swap, so the snapshot every later call reads costs no reference count. What
    bounds the pinned set is that a serving process populates ONCE — env vars
    and Django settings do not change under it. Only an invalidation
    (``clear_settings_cache``, or the ``setting_changed`` signal, both of them
    test-time operations) builds a second snapshot, and a test suite performs a
    countable number of those; each leaves behind one small dict of settings
    values that is never freed.
    """
    global _DJANGO_OVERRIDES
    django_settings = _resolve_django_settings()
    if django_settings is False:
        fresh: dict[str, object] = {}
        _DJANGO_OVERRIDES = immortal(fresh)
        return fresh
    fresh = {}
    _sentinel = object()
    for name in DEFAULTS:
        full_name = "HYPERDJANGO_" + name
        try:
            # NOTE: getattr required here because django_settings is a LazySettings
            # proxy object — attributes are loaded dynamically from the settings
            # module and cannot be accessed via direct attribute syntax
            # dynamic-attr: django_settings is a Django LazySettings proxy; full_name is a runtime-composed setting name resolved dynamically from the user's settings module
            val = getattr(django_settings, full_name, _sentinel)  # noqa: B009 — Django LazySettings proxy requires getattr
        # blind-except: resolving one HYPERDJANGO_* setting off the LazySettings proxy is best-effort; a lazy-import/config error for that key leaves it at the sentinel so the built-in default applies, without aborting the whole settings snapshot.
        except Exception:
            val = _sentinel
        if val is not _sentinel:
            fresh[name] = val
    # Publish the fully-built dict with a single atomic reference swap. A reader
    # that observes a non-sentinel _DJANGO_OVERRIDES is therefore guaranteed to
    # read this complete dict — never one being filled in place. Return the fresh
    # dict so the caller has a consistent snapshot regardless of any concurrent
    # invalidation. Pin it and its values first, so it is already free to read
    # when the first reader meets it.
    immortalize_values(fresh)
    _DJANGO_OVERRIDES = immortal(fresh)
    return fresh


# ── Database URL resolution (single authority) ────────────────────────────────


def _assemble_pg_url(env: dict[str, str]) -> str:
    """Assemble a connection URL from the standard libpq ``PG*`` variables.

    Returns ``""`` unless ``PGDATABASE`` (the one part with no sane default) is
    present. Host / port / user fall back to the libpq conventions
    (``localhost`` / ``5432`` / OS user); the password is included only when set.
    """
    database = (env.get("PGDATABASE") or "").strip()
    if not database:
        return ""
    host = (env.get("PGHOST") or "").strip() or "localhost"
    port = (env.get("PGPORT") or "").strip() or "5432"
    user = (
        env.get("PGUSER") or env.get("USER") or env.get("USERNAME") or ""
    ).strip() or "postgres"
    # Raw environment values, percent-encoded into the URL: the drivers that
    # read it decode every component, as libpq does.
    user = quote(user, safe="")
    password = quote(env.get("PGPASSWORD") or "", safe="")
    auth = f"{user}:{password}@" if password else f"{user}@"
    return f"postgresql://{auth}{host}:{port}/{quote(database, safe='')}"


# ── The schema half of "which database" ───────────────────────────────────────
#
# A connection locator answers two questions, not one: which database, and which
# schema inside it. The second lives here beside the first because it travels
# the same way — a URL is the single string that survives being handed to a
# subprocess through the environment — and because the pool that consumes it
# must not be the thing that defines it: `hyperdjango.database` imports the
# native driver, and the test runner classifies files on machines where that has
# not been built.

#: The URL query parameter that names the schema search path, in this
#: framework's own spelling.
SEARCH_PATH_QUERY_KEY = "search_path"

#: libpq's own spelling of the same thing: `?options=-csearch_path%3Dmyschema`,
#: the parameter every libpq-based client, `psql` among them, already
#: understands. A locator written this way reaches EVERY client the same way —
#: hand it to `psql`, to Django, or to the native driver and all three land in
#: the same schema — which the plain `search_path=` spelling cannot do, because libpq
#: refuses a URI query parameter it does not know. It is what this module emits.
OPTIONS_QUERY_KEY = "options"

#: Widest search path the native driver will send, matching MAX_SEARCH_PATH_LEN
#: in `zig/src/db.zig`: eight 63-byte identifiers with separators and quoting.
MAX_SEARCH_PATH_LEN = 512

#: Longest PostgreSQL identifier, in bytes.
MAX_SCHEMA_IDENT_LEN = 63

#: One element of a search path: a bare SQL identifier, or the one special entry
#: PostgreSQL itself understands. Quoted identifiers are NOT accepted — a caller
#: wanting one is asking for a name this framework would have to re-quote
#: correctly on the way into a startup packet, and refusing is the honest answer.
_SEARCH_PATH_ELEMENT_RE = immortal(re.compile(r"^(?:\$user|[A-Za-z_][A-Za-z0-9_$]*)\Z"))

#: `-csearch_path=x` and `-c search_path=x` are both libpq-legal.
_LIBPQ_SEARCH_PATH_RE = immortal(re.compile(r"(?:\A|\s)-c\s*search_path\s*=\s*(\S+)"))


@dataclass(frozen=True, slots=True)
class DatabaseLocator:
    """A connection URL split from the search path it carried.

    ``url`` is what a driver connects with. Whether the schema was left ON that
    URL depends on the spelling it arrived in — see :func:`split_search_path`.
    """

    url: str
    search_path: str


def validate_search_path(search_path: str) -> str:
    """Return ``search_path`` if it is one this framework will send, else raise.

    The value ends up verbatim in a PostgreSQL startup message, so its shape is
    checked HERE rather than discovered at connect: a comma-separated list of
    bare identifiers, each within PostgreSQL's 63-byte limit, the whole list
    within :data:`MAX_SEARCH_PATH_LEN`. Empty means "leave the server default
    alone" and is always allowed.

    A rejected value raises ``ValueError`` naming the element at fault, because
    the alternative — sending it and letting the server refuse the connection —
    reports a schema typo as a database outage.
    """
    if not search_path:
        return ""
    if len(search_path.encode()) > MAX_SEARCH_PATH_LEN:
        raise ValueError(
            f"search_path is {len(search_path.encode())} bytes, over the "
            f"{MAX_SEARCH_PATH_LEN}-byte limit this driver will send"
        )
    elements = [part.strip() for part in search_path.split(",")]
    for element in elements:
        if not element:
            raise ValueError(
                f"search_path {search_path!r} has an empty element; it must be "
                "a comma-separated list of schema names"
            )
        if len(element.encode()) > MAX_SCHEMA_IDENT_LEN:
            raise ValueError(
                f"search_path element {element!r} is longer than PostgreSQL's "
                f"{MAX_SCHEMA_IDENT_LEN}-byte identifier limit"
            )
        if _SEARCH_PATH_ELEMENT_RE.match(element) is None:
            raise ValueError(
                f"search_path element {element!r} is not a bare schema name. "
                "Use unquoted identifiers (letters, digits, underscore, "
                "dollar; not starting with a digit)."
            )
    return ",".join(elements)


def search_path_url(url: str, search_path: str) -> str:
    """The locator ``url`` carrying ``search_path``, in libpq's own spelling.

    Written as ``?options=-csearch_path%3D…`` rather than ``?search_path=…``
    because the first is a parameter every PostgreSQL client already understands
    and the second is only ours: hand the result to ``psql``, to Django, or to
    the native driver and all three land in the same schema, where a locator in
    our own spelling would be refused by the first two.
    """
    validated = validate_search_path(search_path)
    if not validated:
        return url
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [
        (key, value)
        for key, value in pairs
        if key not in (SEARCH_PATH_QUERY_KEY, OPTIONS_QUERY_KEY)
    ]
    # Only the search_path setting is replaced: every other switch already in
    # ``options`` (``-c lock_timeout=…``, ``-c application_name=…``) is kept as
    # written, escapes included. Replacing the whole parameter dropped them.
    # The last ``options`` is the one libpq reads, so it is the one merged.
    present = [value for key, value in pairs if key == OPTIONS_QUERY_KEY]
    others = _options_without_search_path(present[-1]) if present else []
    # No space between -c and the setting: a space would have to survive being
    # percent-encoded by every hand that passes this string along, and the
    # spelling without one is just as legal.
    merged = " ".join([*others, f"-csearch_path={validated}"])
    kept.append((OPTIONS_QUERY_KEY, merged))
    return unsplit_url(parts._replace(query=urlencode(kept, quote_via=quote)))


def _split_libpq_options(options: str) -> list[tuple[str, str]]:
    """``options`` split the way PostgreSQL splits it: ``(raw, decoded)`` words.

    Words are separated by whitespace, and a backslash makes the next character
    part of the word (``-c application_name=a\\ b``). ``raw`` is the word as
    written, escapes kept, so it can be put back unchanged; ``decoded`` is its
    value, for reading the setting's name.
    """
    words: list[tuple[str, str]] = []
    index = 0
    length = len(options)
    while index < length:
        if options[index].isspace():
            index += 1
            continue
        start = index
        decoded: list[str] = []
        while index < length and not options[index].isspace():
            if options[index] == "\\" and index + 1 < length:
                index += 1
            decoded.append(options[index])
            index += 1
        words.append((options[start:index], "".join(decoded)))
    return words


def _options_without_search_path(options: str) -> list[str]:
    """The words of ``options`` with every ``search_path`` setting removed.

    A setting is spelled ``-c name=value``, ``-cname=value`` or
    ``--name=value``; its name is matched as PostgreSQL matches a setting's
    name (case-insensitively, ``-`` read as ``_`` in the ``--`` form). Every
    other word is returned exactly as written.
    """
    words = _split_libpq_options(options)
    kept: list[str] = []
    index = 0
    while index < len(words):
        raw, decoded = words[index]
        if decoded == "-c" and index + 1 < len(words):
            setting_words = [raw, words[index + 1][0]]
            setting = words[index + 1][1]
            index += 2
        elif decoded.startswith("-c") and decoded != "-c":
            setting_words = [raw]
            setting = decoded[2:]
            index += 1
        elif decoded.startswith("--"):
            setting_words = [raw]
            setting = decoded[2:].replace("-", "_")
            index += 1
        else:
            kept.append(raw)
            index += 1
            continue
        if setting.partition("=")[0].strip().lower() != "search_path":
            kept.extend(setting_words)
    return kept


def split_search_path(url: str) -> DatabaseLocator:
    """Read the schema off a connection URL, in either spelling.

    ``?options=-csearch_path=…`` is libpq's parameter and is LEFT on the URL:
    other clients in the same process read it from there, and anything else the
    caller put in ``options`` is theirs to keep. ``?search_path=…`` is ours
    alone, so it is taken OFF — a URL carrying it is one libpq would refuse, and
    handing that back would break every tool the locator is passed to next. An
    explicit ``search_path`` parameter wins over one inside ``options``.
    """
    parts = urlsplit(url)
    if not parts.query:
        return DatabaseLocator(url=url, search_path="")
    kept: list[tuple[str, str]] = []
    explicit = ""
    from_options = ""
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == SEARCH_PATH_QUERY_KEY:
            explicit = value
            continue
        if key == OPTIONS_QUERY_KEY:
            match = _LIBPQ_SEARCH_PATH_RE.search(value)
            if match:
                from_options = match.group(1)
        kept.append((key, value))
    found = explicit or from_options
    if not found:
        return DatabaseLocator(url=url, search_path="")
    stripped = (
        unsplit_url(parts._replace(query=urlencode(kept, quote_via=quote)))
        if explicit
        else url
    )
    return DatabaseLocator(url=stripped, search_path=validate_search_path(found))


def unsplit_url(parts: SplitResult) -> str:
    """``urlunsplit`` for a connection URL: the ``//`` is kept when the
    authority is empty (``postgresql:///db?host=/var/run/postgresql``).
    ``urlunsplit`` drops it for any scheme outside ``urllib.parse.uses_netloc``
    -- ``postgresql`` and ``postgres`` are not in it -- and ``postgresql:/db``
    is not a connection URL."""
    url = f"{parts.scheme}://{parts.netloc}{parts.path}"
    if parts.query:
        url += f"?{parts.query}"
    if parts.fragment:
        url += f"#{parts.fragment}"
    return url


def _env_hostlist(hosts_text: str, ports_text: str | None) -> str:
    """``$PGHOST`` (and ``$PGPORT``) as an authority host list: a socket
    directory percent-encoded, an IPv6 address bracketed, one port for every
    host or one each."""
    hosts = hosts_text.split(",")
    ports = ports_text.split(",") if ports_text else []
    entries: list[str] = []
    for index, host in enumerate(hosts):
        text = (
            quote(host, safe="")
            if host.startswith("/")
            else (f"[{host}]" if ":" in host else host)
        )
        port = (
            ports[0]
            if len(ports) == 1
            else (ports[index] if index < len(ports) else "")
        )
        entries.append(f"{text}:{port}" if port else text)
    return ",".join(entries)


def fill_url_auth(url: str) -> str:
    """Fill any username / password / host / port a DB URL leaves out.

    This is the SINGLE place the framework reads the libpq ``PG*`` (and the
    ``USER``/``USERNAME`` OS-user fallbacks) to complete a bare URL such as
    ``postgres://host/db`` or ``postgres:///db``. The connection layer delegates
    here rather than reading ``PG*`` itself, so conf.py is the sole DB-env
    boundary. Empty input passes through unchanged (nothing to complete). Each
    component is filled on its own, as libpq fills it: a URL that carries user
    and host but no password still takes ``PGPASSWORD``, and one whose single
    host names no port takes ``PGPORT``, whatever else it names (each used to
    be skipped once the URL named its user); a URL leaving out nothing the
    environment supplies is returned as written. The database name
    is never invented — a URL naming no database stays invalid and is rejected
    at connection time (``database._ensure_url_user``).

    What the URL says anywhere counts as said: a ``user`` or ``host`` in its
    query string (``?host=/var/run/postgresql``) is not shadowed by one filled
    into the authority, and a URL naming a connection ``service`` is returned
    as written — the service section supplies what the URL leaves out, and
    anything filled in here would win over it. The authority is read as the
    native parser reads it (``connparams.split_authority``: host lists, IPv6,
    a socket directory's case kept), never through ``urlparse().port``.
    """
    if not url:
        return url
    parts = urlsplit(url)
    query_keys = {key for key, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if "service" in query_keys:
        return url
    authority = _split_authority(parts.netloc)
    user_given = authority.user is not None or "user" in query_keys
    host_given = authority.hosts is not None or "host" in query_keys
    password_given = authority.password is not None or "password" in query_keys
    env = os.environ
    # A password goes in the authority beside its user; a URL naming its user
    # only in the query has no authority user to put it beside.
    password_missing = (
        not password_given
        and authority.user is not None
        and bool(env.get("PGPASSWORD"))
    )
    # A port goes beside a single authority host that names none. (It used to
    # be filled only when the URL also left out its user, so PGPORT reached
    # `postgres://db/app` and not `postgres://app@db/app`.)
    port_missing = (
        authority.hosts is not None
        and authority.ports is None
        and "," not in authority.hosts
        and "port" not in query_keys
        and bool(env.get("PGPORT"))
    )
    if user_given and host_given and not password_missing and not port_missing:
        return url
    # What the URL already carries is still percent-encoded; what comes from
    # the environment is a raw value and is encoded on the way in, because
    # every driver reading the result decodes it — a password with an ``@`` or
    # a ``%`` in it must reach the server as itself.
    if authority.user is not None:
        userinfo = authority.user
    elif "user" in query_keys:
        userinfo = ""
    else:
        userinfo = quote(
            env.get("PGUSER") or env.get("USER") or env.get("USERNAME") or "postgres",
            safe="",
        )
    password = authority.password
    if password is None and "password" not in query_keys and env.get("PGPASSWORD"):
        password = quote(env["PGPASSWORD"], safe="")
    if userinfo and password is not None:
        auth = f"{userinfo}:{password}@"
    elif userinfo:
        auth = f"{userinfo}@"
    else:
        auth = ""
    hostlist = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    if authority.hosts is None and "host" not in query_keys:
        hostlist = _env_hostlist(env.get("PGHOST") or "localhost", env.get("PGPORT"))
    elif port_missing:
        hostlist = f"{hostlist}:{env['PGPORT']}"
    return unsplit_url(parts._replace(netloc=f"{auth}{hostlist}"))


def resolve_database_url() -> str:
    """Resolve the effective PostgreSQL connection URL — the ONE authority.

    Every component that needs "which database" — the server / ``get_db()``, the
    production-config guard, and every ``hyper`` CLI command (setup, seed,
    migrate, makemigrations, shell, dbshell, inspectdb, …) — resolves through
    this function, either directly or via ``get_setting("DATABASE_URL")`` which
    delegates here. So a user sets ONE variable in ANY accepted convention and
    the whole framework agrees on the same database.

    Precedence (first non-empty wins):
      a. **Explicit override** — a Django ``HYPERDJANGO_DATABASE_URL`` setting or
         the ``HyperApp(database=...)`` constructor bridge (which writes
         ``DEFAULTS["DATABASE_URL"]``). An explicit URL beats every env var.
      b. ``HYPER_DATABASE_URL`` env var / ``.env`` entry (framework convention).
      c. ``DATABASE_URL`` env var / ``.env`` entry (12-factor / libpq URI).
      d. Assembled from the libpq ``PG*`` set when ``PGDATABASE`` is present
         (``postgresql://PGUSER:PGPASSWORD@PGHOST:PGPORT/PGDATABASE``).
      e. ``""`` — not configured; callers raise their own clear error.

    The connection layer (:func:`hyperdjango.database._ensure_url_user`) then
    fills any user / password / host / port the resolved URL still omits via
    :func:`fill_url_auth` — the SINGLE place the framework reads the libpq
    ``PG*`` / OS defaults — so a bare ``postgres://host/db`` also works and no
    other module needs to touch ``PG*``.
    """
    # A forced override is the tier above all four, here as in get_setting:
    # the CLI commands and the doctor call this function directly, and a value
    # a test forced must be the database they connect to as well.
    forced = _FORCED_OVERRIDES.get("DATABASE_URL", _SETTING_MISSING)
    if isinstance(forced, str) and forced:
        return forced
    # (a) Explicit override: Django setting, then the constructor bridge.
    django_overrides = _DJANGO_OVERRIDES
    if isinstance(django_overrides, _UnpopulatedOverrides):
        django_overrides = _populate_django_overrides()
    django_val = django_overrides.get("DATABASE_URL")
    if isinstance(django_val, str) and django_val:
        return django_val
    defaults_val = DEFAULTS.get("DATABASE_URL")
    if isinstance(defaults_val, str) and defaults_val:
        return defaults_val
    # (b) / (c) env var, then .env file — the env var wins per key.
    file_vars = read_env_file(pathlib.Path.cwd() / ".env")
    for key in ("HYPER_DATABASE_URL", "DATABASE_URL"):
        val = os.environ.get(key) or file_vars.get(key)
        if val:
            return val
    # (d) Assemble from the libpq PG* set; (e) "" when nothing is configured.
    return _assemble_pg_url(os.environ)


def get_all_settings() -> dict[str, object]:
    """Return all current settings with defaults applied.

    Merges: DEFAULTS <- env/dotenv <- Django settings <- forced overrides
    (highest priority) — the same four tiers, in the same order, that
    :func:`get_setting` resolves one name through.

    The forced tier is the one ``testkit.override_setting`` writes. It used to
    be missing here, so every reader of the whole set — ``validate_settings``
    and therefore the boot refusal — answered from the tiers beneath it: a
    value installed "above all four tiers" reached ``get_setting`` and not the
    check that decides whether a server may start with it. An out-of-range
    override was worse than invisible, because the environment copy the
    override also writes is dropped on load by the range rule, so the check
    validated the default and passed.
    """
    # Start with defaults
    result: dict[str, object] = dict(DEFAULTS)

    # Layer on environment settings
    env_settings = load_env_settings()
    result.update(env_settings)

    # Layer on Django settings (highest priority)
    django_settings = _resolve_django_settings()
    if django_settings is not False:
        _sentinel = object()
        for name in DEFAULTS:
            full_name = "HYPERDJANGO_" + name
            # NOTE: getattr required here because django_settings is a LazySettings
            # proxy object — attributes are loaded dynamically from the settings
            # module and cannot be accessed via direct attribute syntax
            # dynamic-attr: django_settings is a Django LazySettings proxy; full_name is a runtime-composed setting name resolved dynamically from the user's settings module
            val = getattr(django_settings, full_name, _sentinel)  # noqa: B009 — Django LazySettings proxy requires getattr
            if val is not _sentinel:
                result[name] = val

    # DATABASE_URL is resolved by the single authority (also honors bare
    # DATABASE_URL / the PG* set, which the layered scan above does not) so the
    # reported value matches exactly what get_db()/the CLI will connect to.
    result["DATABASE_URL"] = resolve_database_url()

    # The forced tier last, above every source — DATABASE_URL included.
    result.update(_FORCED_OVERRIDES)

    return result


# Security-sensitive settings whose DEFAULT is a fresh random value per process.
# When one of these resolves from DEFAULTS (no env/Django override), warn once:
# every restart would otherwise invalidate the sessions, CSRF tokens and signed
# values minted under the previous one. Public because deployment tooling needs
# the same list — `hyper service install` mints and PERSISTS every one of these
# so a systemd-restarted service keeps signing identically.
AUTO_RANDOM_SECRET_SETTINGS = frozenset(
    {
        "CSRF_SECRET",
        "SESSION_SECRET",
        "SESSION_SIGNING_KEY",
        "ADMIN_SECRET",
        "SECRET_KEY",
    }
)
_warned_auto_secrets: set[str] = set()


def get_setting(name: str, default: object = None) -> object:
    """Get a HyperDjango setting with fallback to default.

    Resolution order (highest precedence first):
      1. Django settings (HYPERDJANGO_<NAME>)
      2. Environment variables (HYPER_<NAME>) and .env file
      3. DEFAULTS dict
      4. Caller-provided ``default`` — only for a name NOT in DEFAULTS; for a
         registered name a default is refused (TypeError): it would never apply

    Works even when Django is not configured (standalone mode).

    Hot path:
      - Django overrides are cached in ``_DJANGO_OVERRIDES`` (populated
        once on first call; auto-invalidated via the ``setting_changed``
        signal when tests mutate settings).
      - Env-var overrides are cached in ``_ENV_OVERRIDES`` (populated
        once; env vars don't change at runtime).
      - DEFAULTS is read fresh on every call because tests frequently
        use ``unittest.mock.patch.dict(DEFAULTS, ...)`` to inject local
        overrides, and ``dict.get`` is ~40 ns — not a hot-path cost.

    ``DATABASE_URL`` is special-cased to the single connection-URL authority
    :func:`resolve_database_url`, so every reader of the setting (server,
    ``get_db``, the prod-config guard) honors the full precedence — the
    constructor bridge / Django setting, then ``HYPER_DATABASE_URL``, then bare
    ``DATABASE_URL``, then the libpq ``PG*`` set — from one source of truth.
    """
    # A caller default for a registered name never applies — DEFAULTS answers
    # first — so stating one either restates the registered value or states a
    # different one that silently loses. Refused by name; a call that passes
    # none pays one identity test.
    if default is not None and name in DEFAULTS:
        raise TypeError(
            f"get_setting({name!r}, default): {name} is a registered setting, "
            f"so DEFAULTS[{name!r}] = {DEFAULTS[name]!r} answers before any caller "
            f"default. Drop the default, or state a different value in the "
            f"DEFAULTS tier (DEFAULTS[{name!r}] = ...)."
        )
    # A forced override outranks every source below, DATABASE_URL included —
    # it exists precisely so a caller can ask what this code does under a value
    # the process is not configured with. The dict is empty in any process that
    # never installs one, so the cost here is a single truth test.
    if _FORCED_OVERRIDES:
        forced = _FORCED_OVERRIDES.get(name, _SETTING_MISSING)
        if forced is not _SETTING_MISSING:
            return forced
    if name == "DATABASE_URL":
        return resolve_database_url()
    # Django overrides: ONE atomic read of the published snapshot, then a
    # single .get. The populated-state is encoded in the reference itself
    # (an _UnpopulatedOverrides sentinel means "not yet scanned"), so a
    # single global read decides everything — no read-flag-then-read-dict
    # window for a concurrent invalidation to slip an emptied dict through,
    # and never `name in dict` then `dict[name]` (that TOCTOU races the
    # invalidators and raises KeyError under free-threading).
    # _populate_django_overrides() returns the fresh dict it publishes, so
    # this caller always ends up holding a complete, consistent snapshot.
    django_overrides = _DJANGO_OVERRIDES
    if isinstance(django_overrides, _UnpopulatedOverrides):
        django_overrides = _populate_django_overrides()
    val = django_overrides.get(name, _SETTING_MISSING)
    if val is not _SETTING_MISSING:
        return val
    # Env overrides: ONE atomic read, then a single .get, exactly as above.
    env_overrides = _ENV_OVERRIDES
    if env_overrides is None:
        env_overrides = _populate_env_overrides()
    env_val = env_overrides.get(name, _SETTING_MISSING)
    if env_val is not _SETTING_MISSING:
        return env_val
    # One dict lookup, not two (`name in DEFAULTS` then `DEFAULTS[name]`).
    # DEFAULTS only ever holds real config values, never the private sentinel,
    # so a sentinel result unambiguously means "not present".
    val = DEFAULTS.get(name, _SETTING_MISSING)
    if val is not _SETTING_MISSING:
        # Warn once per process when a security secret falls through to the
        # auto-generated default (no env var or Django override provided).
        if name in AUTO_RANDOM_SECRET_SETTINGS and name not in _warned_auto_secrets:
            _warned_auto_secrets.add(name)
            if val:
                _logger.warning(
                    "Using auto-generated %s (random per session, won't persist across restarts). "
                    "Set HYPER_%s env var or HYPERDJANGO_%s in Django settings for production.",
                    name,
                    name,
                    name,
                )
        return val
    return default


class SettingNotConfigured(RuntimeError):
    """A setting that must be explicitly configured was left at its default.

    Raised by :func:`require_setting` for security-critical settings that must
    never run on an auto-generated or empty value.
    """


def is_explicitly_set(name: str) -> bool:
    """Return True if ``name`` was provided by the environment or Django.

    "Explicitly set" means a ``HYPER_<name>`` environment variable, a ``.env``
    entry, or a ``HYPERDJANGO_<name>`` Django setting supplied the value — i.e.
    resolution did NOT fall through to the built-in ``DEFAULTS`` (which, for a
    security secret, is a random per-process value). Use it to tell a
    configured value apart from an auto-generated one.

    Example::

        if not is_explicitly_set("SESSION_SIGNING_KEY"):
            logger.warning("Signing key is ephemeral — set it for production")

    A forced override counts as explicitly set, for the same reason it wins in
    :func:`get_setting`: code under an override must see one consistent answer
    about the value AND about where it came from, or a guard that checks both
    takes a path the override was meant to close off.
    """
    if _FORCED_OVERRIDES and name in _FORCED_OVERRIDES:
        return True
    django_overrides = _DJANGO_OVERRIDES
    if isinstance(django_overrides, _UnpopulatedOverrides):
        django_overrides = _populate_django_overrides()
    if name in django_overrides:
        return True
    env_overrides = _ENV_OVERRIDES
    if env_overrides is None:
        env_overrides = _populate_env_overrides()
    return name in env_overrides


def require_setting(
    name: str,
    *,
    min_length: int = 0,
    validator: Callable[[object], None] | None = None,
) -> object:
    """Return a setting that MUST be explicitly and validly configured, or fail.

    Resolves ``name`` like :func:`get_setting`, then rejects, by raising
    :class:`SettingNotConfigured`, any value that is not safe to use:

    - **not explicitly provided** (env / ``.env`` / Django) — it would fall
      through to the built-in default (for a security secret, a random
      per-process value);
    - **explicitly set but empty/blank** (``HYPER_X=""``) — being "set" is not
      enough, an empty signing key is still forgeable-trivial;
    - **shorter than ``min_length``** characters, when given — e.g. reject a
      2-character signing key;
    - **rejected by ``validator``** — an optional callable that raises on a
      value failing an app-specific constraint (charset, prefix, entropy…).

    Use it for security-critical settings — signing keys, credentials — that
    must never silently run on an auto-generated, empty, or too-weak value: an
    app that resolves one during import/startup then refuses to start until it
    is configured properly, rather than booting on an insecure default.

    This is the opt-in, per-setting complement to the ``required=True`` flag on
    a :class:`SettingDefinition` (which is only enforced by ``validate_settings``
    / ``hyper check``): ``require_setting`` fails at the point of use, for any
    *registered* setting an app depends on without wiring a separate check.

    The setting MUST be registered — present in ``SETTING_DEFINITIONS`` (and
    ``DEFAULTS``). ``is_explicitly_set`` only sees registered names:
    ``load_env_settings`` iterates ``SETTING_DEFINITIONS`` and the Django scan
    iterates ``DEFAULTS``, so an unregistered app-custom name is invisible to
    both. ``require_setting("MY_APP_SECRET")`` therefore raises even with
    ``HYPER_MY_APP_SECRET`` exported — register it first (add a
    ``SettingDefinition`` / ``DEFAULTS`` entry).

    Example — sign tokens only with an explicitly configured, ≥32-char key::

        from hyperdjango.conf import require_setting
        from hyperdjango.signing import SigningKey

        class TokenConfig:
            keys = [SigningKey(secret=require_setting(
                "SESSION_SIGNING_KEY", min_length=32))]
    """
    if not is_explicitly_set(name):
        raise SettingNotConfigured(
            f"{name} must be explicitly configured (set HYPER_{name}, a .env "
            f"entry, or Django HYPERDJANGO_{name}); it has no safe default. "
            f'Generate one, e.g. python -c "import secrets; '
            f'print(secrets.token_urlsafe(48))".'
        )
    value = get_setting(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise SettingNotConfigured(
            f"{name} is set but empty — provide a real value, not a blank."
        )
    # Measure the trimmed length: surrounding whitespace is not entropy, so
    # "  ab  " must not satisfy min_length=6. Blank-only values are already
    # rejected above.
    if min_length and isinstance(value, str) and len(value.strip()) < min_length:
        raise SettingNotConfigured(
            f"{name} is too short ({len(value.strip())} chars); needs at least "
            f"{min_length}. Generate a stronger value."
        )
    if validator is not None:
        validator(value)  # raises (SettingNotConfigured / ValueError) if invalid
    return value


# ── Process-lifetime tables ───────────────────────────────────────────────────
#
# Everything ``get_setting`` reads on its hot path is pinned: here, at the
# three sentinel and table creations above, and in the two functions that
# publish the cached tiers. The reason is the free-threaded interpreter and
# not memory: a read of an ordinary shared object writes a reference count
# every thread contends for, and this function is called several times on EVERY
# request — the router's APPEND_SLASH, the cache key's CACHE_KEY_PREFIX and
# CACHE_VERSION, the session store's SESSION_SAVE_EVERY_REQUEST — so whatever
# it costs at width is a ceiling over every path above it. Measured on this
# machine before the pins, settings reads ran at 4.6 M/s on one thread and
# 0.35 M/s across twenty-four: adding threads made them slower.
#
# ``DEFAULTS`` is pinned WITH its values, because the value is what a caller
# gets back and therefore what it would otherwise have to reference-count.
# A value a test writes into one of these tables — ``patch.dict(DEFAULTS, ...)``
# into this one, ``testkit.override_setting`` into the forced tier — is an
# ordinary object and stays one; writing into a pinned dict is legal, the test
# reads back exactly what it wrote, and the pinned original is restored when
# the patch unwinds.
#
# ``_UnpopulatedOverrides`` is the class the hot path names on every call
# (the ``isinstance`` test that decides whether the Django tier has been
# scanned); ``AUTO_RANDOM_SECRET_SETTINGS`` and ``_warned_auto_secrets`` are
# the two the DEFAULTS branch names before it returns. ``TRUTHY_STRINGS`` and
# ``FALSY_STRINGS`` are what ``parse_bool`` reads for every boolean a form
# post or a query string carries.
pin_constants(
    globals(),
    (
        "DEFAULTS",
        "AUTO_RANDOM_SECRET_SETTINGS",
        "_warned_auto_secrets",
        "_UnpopulatedOverrides",
        "TRUTHY_STRINGS",
        "FALSY_STRINGS",
    ),
)
# The VALUES, explicitly: the last tier of ``get_setting`` returns one of these
# to its caller, so the value is the object a request-path read would otherwise
# reference-count, and pinning the table alone leaves the expensive half of the
# read exactly where it was. Most of what a module's text spells literally is
# already immortal as a code constant; what this call reaches is the computed
# values — a generated secret, a large int, a list default — which is precisely
# the set that a "the literals are already fine" reading would have missed.
immortalize_values(DEFAULTS)


# ── Settings the native layer reads from the environment ───────────────────

#: Every ``HYPER_*`` variable the native layer reads, and the setting that
#: supplies it. Exporting all of them is what makes the documented resolution
#: order (Django setting > HYPER_* env > DEFAULTS) true on the native side:
#: the bridge covered five, so the other nine could only be set by env var and
#: a value written into Django settings changed nothing while the doctor —
#: reading the same settings — reported it as the running configuration.
#:
#: The bridge does not read the environment; it reads settings, and
#: ``get_setting`` is where a ``HYPER_*`` variable is resolved. So a variable
#: still works, it just arrives through one door and is bounds-checked at
#: startup on the way instead of being clamped, unnoticed, inside Zig.
#:
#: Knobs absent from this list are derived rather than copied: THREAD_POOL_SIZE
#: (resolve_thread_count), WEBSOCKET_MAX_CONNECTIONS
#: (resolve_ws_max_connections), the multipart caps and the WebSocket protocol
#: limits (direct native calls), and the conditionally-published knobs below.
#: ``test_native_config_bridge`` enumerates the HYPER_* names in zig/src and
#: fails on any that is in none of those lists.
NATIVE_ENV_EXPORTS: tuple[tuple[str, str], ...] = (
    ("HYPER_HTTP_SERVER_MODEL", "HTTP_SERVER_MODEL"),
    ("HYPER_CPU_BUDGET", "CPU_BUDGET"),
    ("HYPER_THREAD_STACK_SIZE", "THREAD_STACK_SIZE"),
    ("HYPER_HTTP_REACTOR_COUNT", "HTTP_REACTOR_COUNT"),
    ("HYPER_LISTEN_BACKLOG", "LISTEN_BACKLOG"),
    ("HYPER_SEND_TIMEOUT_MS", "SEND_TIMEOUT_MS"),
    ("HYPER_IDLE_TIMEOUT_MS", "IDLE_TIMEOUT_MS"),
    # The floor a body streamed past MAX_BODY_SIZE must keep arriving at, and
    # the grace before it applies: the native chunk reader waits no longer
    # than the moment a trickling client falls below it.
    ("HYPER_REQUEST_BODY_MIN_RATE", "REQUEST_BODY_MIN_RATE"),
    ("HYPER_REQUEST_BODY_MIN_RATE_GRACE_MS", "REQUEST_BODY_MIN_RATE_GRACE_MS"),
    ("HYPER_TCP_NODELAY", "TCP_NODELAY"),
    ("HYPER_JSON_MAX_DEPTH", "JSON_MAX_DEPTH"),
    ("HYPER_WS_SEND_HIGH_WATER", "WS_SEND_HIGH_WATER"),
    ("HYPER_APPEND_SLASH", "APPEND_SLASH"),
    # The master telemetry switch. It used to gate only the Python metric
    # facade: the native server registered and bumped its own counters whether
    # the operator had asked for telemetry or not, and the Prometheus exposition
    # served them — so one scrape carried native series counting traffic from
    # before telemetry was configured, beside Python series starting at zero.
    # Publishing it here is what makes "disabled" mean disabled on both sides of
    # the boundary.
    ("HYPER_TELEMETRY_ENABLED", "TELEMETRY_ENABLED"),
    # The header-count ceiling. `limits.max_headers()` applied it on the ASGI
    # path only, so the one server this platform ships accepted every header
    # that fit in the 8 KiB header block — about two thousand — while the
    # security documentation told operators to lower this setting for a public
    # edge. Publishing it here makes the native header scanner the enforcement
    # point, with the setting as its single source.
    ("HYPER_REQUEST_MAX_HEADERS", "REQUEST_MAX_HEADERS"),
)


#: Knobs published only when the operator named a value, because their unset
#: state is not expressible as a number the native reader would accept.
#:
#: HTTP_MAX_PENDING is the whole list. The setting says 0 for "auto (workers
#: x 8)" and None (`none`) for "no limit, never shed"; the native reader reads
#: the ABSENCE of the variable as auto and an explicit 0 as never shed. So:
#: a positive cap is written as itself, None is written as 0, and auto removes
#: the variable, so a value from an earlier configuration cannot survive into
#: this one.
NATIVE_ENV_WHEN_NAMED: tuple[tuple[str, str], ...] = (
    ("HYPER_HTTP_MAX_PENDING", "HTTP_MAX_PENDING"),
)
