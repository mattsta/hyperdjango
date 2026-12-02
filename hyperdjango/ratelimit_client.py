"""
IETF-compliant rate limit client (draft-ietf-httpapi-ratelimit-headers-10).

Parses ``RateLimit-Policy`` and ``RateLimit`` response headers to track server
quota state and implement proper backoff. Respects ``Retry-After`` on 429/503.

Designed for:
- Inter-service HTTP calls
- Webhook delivery with backoff
- E2E test clients
- Any HTTP consumer that wants to respect server rate limits

Usage:
    from hyperdjango.ratelimit_client import RateLimitState

    state = RateLimitState()

    # Before each request:
    wait = state.wait_time()
    if wait > 0:
        await asyncio.sleep(wait)

    response = await http_client.get(url)

    # After each response:
    state.update_from_headers(response.status, response.headers)

    # Or use the high-level async helper:
    from hyperdjango.ratelimit_client import RateLimitedSession

    session = RateLimitedSession(base_url="http://api.example.com")
    resp = await session.get("/items")  # auto-waits, auto-updates state
"""

import base64
import contextlib
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

from hyperdjango.backoff import spread
from hyperdjango.clock import unix_time
from hyperdjango.digits import ascii_digits
from hyperdjango.native import fast_json_loads

#: The limit headers' field names as the platform spells them in a header
#: dict: lower-case, the wire serializers' spelling (see
#: :func:`refusal_headers`).
RETRY_AFTER = "retry-after"
RATELIMIT = "ratelimit"
RATELIMIT_POLICY = "ratelimit-policy"

# ─── Structured Fields Parsers ────────────────────────────────────────────────
#
# Minimal RFC 9651 Structured Fields parsers for RateLimit headers only.
# Not a full SF parser — only handles the shapes we emit and consume.


def _parse_sf_string(raw: str, pos: int) -> tuple[str, int]:
    """Parse an sf-string starting at pos. Returns (value, new_pos)."""
    if pos >= len(raw) or raw[pos] != '"':
        return "", pos
    pos += 1  # skip opening quote
    chars: list[str] = []
    while pos < len(raw):
        ch = raw[pos]
        if ch == "\\":
            pos += 1
            if pos < len(raw):
                chars.append(raw[pos])
                pos += 1
        elif ch == '"':
            pos += 1
            break
        else:
            chars.append(ch)
            pos += 1
    return "".join(chars), pos


def _parse_sf_params(raw: str, pos: int) -> tuple[dict[str, int | str | bytes], int]:
    """Parse sf-parameters (;key=value pairs). Returns (params_dict, new_pos)."""
    params: dict[str, int | str | bytes] = {}
    while pos < len(raw) and raw[pos] == ";":
        pos += 1  # skip ;
        # Parse param name
        name_start = pos
        while pos < len(raw) and raw[pos] not in (";", "=", ",", " "):
            pos += 1
        name = raw[name_start:pos]
        if pos < len(raw) and raw[pos] == "=":
            pos += 1  # skip =
            if pos < len(raw) and raw[pos] == '"':
                # sf-string value
                val, pos = _parse_sf_string(raw, pos)
                params[name] = val
            elif pos < len(raw) and raw[pos] == ":":
                # sf-byte-sequence value
                end = raw.index(":", pos + 1)
                params[name] = base64.b64decode(raw[pos + 1 : end])
                pos = end + 1
            else:
                # sf-integer value
                num_start = pos
                if pos < len(raw) and raw[pos] == "-":
                    pos += 1
                while pos < len(raw) and ascii_digits(raw[pos]):
                    pos += 1
                params[name] = int(raw[num_start:pos])
        else:
            # Boolean parameter (bare name = true)
            params[name] = 1
    return params, pos


def parse_ratelimit_policy(header: str) -> list[dict[str, int | str | bytes]]:
    """Parse a RateLimit-Policy header value into a list of policy dicts.

    Each dict has:
        name: str           — policy identifier
        q: int              — quota
        w: int              — window seconds (0 if absent)
        qu: str             — quota unit ("requests" if absent)
        pk: bytes           — partition key (b"" if absent)

    Example:
        >>> parse_ratelimit_policy('"burst";q=100;w=60, "daily";q=1000;w=86400')
        [{"name": "burst", "q": 100, "w": 60, "qu": "requests", "pk": b""},
         {"name": "daily", "q": 1000, "w": 86400, "qu": "requests", "pk": b""}]
    """
    if not header or not header.strip():
        return []

    results: list[dict[str, int | str | bytes]] = []
    pos = 0
    raw = header.strip()

    while pos < len(raw):
        # Skip whitespace and commas
        while pos < len(raw) and raw[pos] in (" ", ","):
            pos += 1
        if pos >= len(raw):
            break

        # Parse the item key (sf-string)
        name, pos = _parse_sf_string(raw, pos)
        if not name:
            break

        # Parse parameters
        params, pos = _parse_sf_params(raw, pos)

        results.append(
            {
                "name": name,
                "q": params.get("q", 0),
                "w": params.get("w", 0),
                "qu": params.get("qu", "requests"),
                "pk": params.get("pk", b""),
            }
        )

    return results


def parse_ratelimit(header: str) -> list[dict[str, int | str | bytes]]:
    """Parse a RateLimit header value into a list of service limit dicts.

    Each dict has:
        policy_name: str    — matches a QuotaPolicy name
        r: int              — remaining quota units
        t: int              — seconds until reset (0 if absent)
        pk: bytes           — partition key (b"" if absent)

    Example:
        >>> parse_ratelimit('"default";r=50;t=30')
        [{"policy_name": "default", "r": 50, "t": 30, "pk": b""}]
    """
    if not header or not header.strip():
        return []

    results: list[dict[str, int | str | bytes]] = []
    pos = 0
    raw = header.strip()

    while pos < len(raw):
        while pos < len(raw) and raw[pos] in (" ", ","):
            pos += 1
        if pos >= len(raw):
            break

        name, pos = _parse_sf_string(raw, pos)
        if not name:
            break

        params, pos = _parse_sf_params(raw, pos)

        results.append(
            {
                "policy_name": name,
                "r": params.get("r", 0),
                "t": params.get("t", 0),
                "pk": params.get("pk", b""),
            }
        )

    return results


# ─── Structured Fields Formatters ─────────────────────────────────────────────
#
# The writing half of the same codec. The server's limiters format through
# these, and a response carrying the fields under more than one spelling is
# folded through them, so reading and writing a RateLimit list is one module.


@dataclass(slots=True)
class QuotaPolicy:
    """A quota policy for the IETF RateLimit-Policy header."""

    name: str
    quota: int
    window_seconds: int = 0
    quota_unit: str = "requests"
    partition_key: bytes = b""


@dataclass(slots=True)
class ServiceLimit:
    """Current service limit for the IETF RateLimit header."""

    policy_name: str
    remaining: int
    reset: int = 0
    partition_key: bytes = b""


def format_sf_string(s: str) -> str:
    """Format an sf-string per RFC 9651: quoted, with \\ and \" escaped.

    RFC 9651 sf-string chars are 0x20-0x7E (visible ASCII + space).
    Control characters (CR, LF, tabs, null bytes) are stripped to prevent
    header injection.
    """
    # Strip non-printable / control characters (only allow 0x20-0x7E)
    cleaned = "".join(c for c in s if 0x20 <= ord(c) <= 0x7E)
    return '"' + cleaned.replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_sf_byte_sequence(b: bytes) -> str:
    """Format an sf-byte-sequence per RFC 9651: :base64:"""
    return ":" + base64.b64encode(b).decode("ascii") + ":"


def format_ratelimit_policy(policies: list[QuotaPolicy]) -> str:
    """Format the RateLimit-Policy header value.

    Example: "burst";q=100;w=60, "daily";q=1000;w=86400
    """
    parts: list[str] = []
    for p in policies:
        item = format_sf_string(p.name) + f";q={p.quota}"
        if p.window_seconds > 0:
            item += f";w={p.window_seconds}"
        if p.quota_unit != "requests":
            item += f";qu={format_sf_string(p.quota_unit)}"
        if p.partition_key:
            item += f";pk={format_sf_byte_sequence(p.partition_key)}"
        parts.append(item)
    return ", ".join(parts)


def format_ratelimit(limits: list[ServiceLimit]) -> str:
    """Format the RateLimit header value.

    Example: "burst";r=50;t=30
    """
    parts: list[str] = []
    for lim in limits:
        item = format_sf_string(lim.policy_name) + f";r={lim.remaining}"
        if lim.reset > 0:
            item += f";t={lim.reset}"
        if lim.partition_key:
            item += f";pk={format_sf_byte_sequence(lim.partition_key)}"
        parts.append(item)
    return ", ".join(parts)


def retry_after_value(seconds: int) -> str:
    """The ``retry-after`` value of a refusal that lifts in ``seconds`` (whole
    seconds, rounded up by the caller): at least one — see
    :func:`refusal_headers` for why a refusal never sends ``0``."""
    return str(max(1, seconds))


def refusal_headers(
    policy: QuotaPolicy, limit: ServiceLimit, retry_after: int
) -> dict[str, str]:
    """The headers of a refusal that one limit made: ``retry-after`` and the
    IETF ``ratelimit-policy`` / ``ratelimit`` pair naming that limit, what is
    left and when it resets.

    The one writer of a refusal's limit headers: a limit enforced outside the
    request-path limiter (a metering quota, a service's admission) states the
    numbers it read and gets the same fields a limiter's 429 carries, never a
    hand-spelled header.

    Two rules, both stated here so every refusal agrees:

    * Field names are lower-case (:data:`RETRY_AFTER`, :data:`RATELIMIT`,
      :data:`RATELIMIT_POLICY`). HTTP field names are case-insensitive, and
      lower-case is the platform's spelling: both wire serializers emit it,
      and every platform reader of a header dict looks it up so —
      ``set_ratelimit_headers`` merging a limiter's policy into a list a
      refusal already wrote, the idempotency replay filter.
    * ``retry-after`` is whole seconds, at least one. ``Retry-After: 0`` is
      legal HTTP ("retry now"), but a refusal never truthfully says it: the
      moment its limit lifts is in the future, or the request would not have
      been refused, so the caller rounds its wait UP and a value under one
      (a sub-second wait already floored) is sent as one. A client that
      waits what it was told is not refused again for the same limit.
    """
    return {
        RETRY_AFTER: retry_after_value(retry_after),
        RATELIMIT_POLICY: format_ratelimit_policy([policy]),
        RATELIMIT: format_ratelimit([limit]),
    }


class MalformedRateLimitField(ValueError):
    """A RateLimit / RateLimit-Policy / X-RateLimit-* value whose number is
    not an integer. Refused by name rather than read as 0: a 0 read into
    ``r`` tells a client its allowance is spent, and wins every "least
    remaining" merge — the malformed entry would become the binding limit."""


def _as_int(value: int | str | bytes, parameter: str) -> int:
    """A parsed sf-integer parameter; anything else is refused by name."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise MalformedRateLimitField(
        f"rate-limit parameter {parameter}={value!r} is not an sf-integer"
    )


def quota_policies(header: str) -> list[QuotaPolicy]:
    """A ``RateLimit-Policy`` value read back as the policies it names."""
    policies: list[QuotaPolicy] = []
    for parsed in parse_ratelimit_policy(header):
        pk = parsed["pk"]
        policies.append(
            QuotaPolicy(
                name=str(parsed["name"]),
                quota=_as_int(parsed["q"], "q"),
                window_seconds=_as_int(parsed["w"], "w"),
                quota_unit=str(parsed["qu"]),
                partition_key=pk if isinstance(pk, bytes) else b"",
            )
        )
    return policies


def service_limits(header: str) -> list[ServiceLimit]:
    """A ``RateLimit`` value read back as the limits it reports."""
    limits: list[ServiceLimit] = []
    for parsed in parse_ratelimit(header):
        pk = parsed["pk"]
        limits.append(
            ServiceLimit(
                policy_name=str(parsed["policy_name"]),
                remaining=_as_int(parsed["r"], "r"),
                reset=_as_int(parsed["t"], "t"),
                partition_key=pk if isinstance(pk, bytes) else b"",
            )
        )
    return limits


def merge_ratelimit_headers(
    headers: dict[str, str],
    policies: list[QuotaPolicy],
    limits: list[ServiceLimit],
    *,
    include_ietf: bool = True,
    include_legacy: bool = True,
) -> None:
    """Add ``policies``/``limits`` to the limits ``headers`` already names.

    The IETF RateLimit fields are lists: a response bound by two limits — a
    monthly quota the handler enforced and the per-minute limiter around it —
    names both, and a client paces itself by the one with the least left.
    Writing one limiter's single policy over the lists hid the limit that
    actually refused the request, so a client read "59 left this minute" off a
    response telling it the month's allowance was spent.

    Each policy appears once, by name: when two limiters name the same policy
    the entry with less remaining is kept, with its own policy parameters.
    The legacy ``x-ratelimit-*`` headers, which can carry only one limit,
    carry the one with the least remaining.

    ``headers`` is read and written under the lower-case names. Called by a
    limiter only when the response already carries a ``ratelimit`` field, so a
    response no other limiter touched pays nothing for it; a spelling the
    limiter did not look for is merged the same way when the response is
    serialized (:func:`fold_ratelimit_spellings`).
    """
    merged_policies: dict[str, QuotaPolicy] = {
        policy.name: policy
        for policy in quota_policies(headers.get("ratelimit-policy", ""))
    }
    merged_limits: dict[str, ServiceLimit] = {
        limit.policy_name: limit
        for limit in service_limits(headers.get("ratelimit", ""))
    }
    ours = {policy.name: policy for policy in policies}
    for limit in limits:
        held = merged_limits.get(limit.policy_name)
        if held is not None and held.remaining <= limit.remaining:
            continue
        merged_limits[limit.policy_name] = limit
        policy = ours.get(limit.policy_name)
        if policy is not None:
            merged_policies[limit.policy_name] = policy
    for policy in policies:
        merged_policies.setdefault(policy.name, policy)

    if include_ietf:
        headers["ratelimit-policy"] = format_ratelimit_policy(
            list(merged_policies.values())
        )
        headers["ratelimit"] = format_ratelimit(list(merged_limits.values()))
    if include_legacy and merged_limits:
        tightest = min(merged_limits.values(), key=lambda lim: lim.remaining)
        bound = merged_policies.get(tightest.policy_name)
        if bound is not None:
            headers["x-ratelimit-limit"] = str(bound.quota)
        headers["x-ratelimit-remaining"] = str(tightest.remaining)
        if tightest.reset > 0:
            headers["x-ratelimit-reset"] = str(tightest.reset)
        else:
            headers.pop("x-ratelimit-reset", None)


#: The fields one limiter writes together, by their wire (lower-case) names.
RATELIMIT_FIELDS = frozenset(
    {
        "ratelimit",
        "ratelimit-policy",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
    }
)


def fold_ratelimit_spellings(
    folded: dict[str, str], spellings: dict[str, list[str]]
) -> None:
    """Merge the rate-limit fields a response carried under several spellings.

    ``spellings`` maps each wire name to the values written under each of its
    spellings, in the order they were written; ``folded`` is the one-per-name
    map being built, which this rewrites for the rate-limit fields. Header
    names are case-insensitive, so a handler's ``RateLimit`` and a limiter's
    ``ratelimit`` are one field: the lists are merged exactly as a limiter
    merges into a response that already names a limit — each policy once, the
    entry with less remaining kept — and the legacy ``x-ratelimit-*`` fields,
    which can carry one limit, are recomputed from the merged list. The n-th
    ``RateLimit-Policy`` spelling is read with the n-th ``RateLimit`` one:
    whoever wrote one list under a spelling wrote its policies beside it.

    Without a ``RateLimit`` list to recompute from, the legacy fields keep the
    smallest ``x-ratelimit-remaining`` (the binding one) and the limit and reset
    written under the same spelling as it, read by the same position.
    """
    limit_values = spellings.get("ratelimit", [])
    policy_values = spellings.get("ratelimit-policy", [])
    legacy = any(
        name in spellings
        for name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")
    )
    if limit_values:
        merged: dict[str, str] = {"ratelimit": limit_values[0]}
        if policy_values:
            merged["ratelimit-policy"] = policy_values[0]
        for index in range(1, max(len(limit_values), len(policy_values))):
            merge_ratelimit_headers(
                merged,
                quota_policies(policy_values[index])
                if index < len(policy_values)
                else [],
                service_limits(limit_values[index])
                if index < len(limit_values)
                else [],
                include_legacy=False,
            )
        if legacy:
            merge_ratelimit_headers(merged, [], [], include_ietf=False)
        for name, value in merged.items():
            folded[name] = value
        return
    if len(policy_values) > 1:
        by_name: dict[str, QuotaPolicy] = {}
        for value in policy_values:
            for policy in quota_policies(value):
                by_name.setdefault(policy.name, policy)
        folded["ratelimit-policy"] = format_ratelimit_policy(list(by_name.values()))
    remaining = spellings.get("x-ratelimit-remaining", [])
    binding = 0
    if len(remaining) > 1:
        binding = min(
            range(len(remaining)), key=lambda index: _as_int_text(remaining[index])
        )
        folded["x-ratelimit-remaining"] = remaining[binding]
    for name in ("x-ratelimit-limit", "x-ratelimit-reset"):
        values = spellings.get(name, [])
        if len(values) > 1:
            folded[name] = values[binding] if binding < len(values) else values[0]


def _as_int_text(value: str) -> int:
    """A legacy integer field's value; text that is not one is refused."""
    text = value.strip()
    # bounded: at most 19 digits, which is below 2**63.
    if text.isascii() and text.isdigit() and len(text) <= 19:
        return int(text)
    raise MalformedRateLimitField(
        f"x-ratelimit-remaining value {value[:64]!r} is not a non-negative integer"
    )


def parse_retry_after(header: str) -> int:
    """Parse a Retry-After header value.

    Supports:
    - Integer seconds: "30"
    - HTTP-date: "Mon, 05 Aug 2019 09:27:05 GMT" (converted to seconds from now)

    Returns seconds to wait. 0 if unparseable.
    """
    if not header:
        return 0
    header = header.strip()
    # Try integer first
    try:
        return max(0, int(header))
    except ValueError:
        pass
    # Try HTTP-date
    try:
        dt = parsedate_to_datetime(header)
        delta = dt.timestamp() - unix_time()
        return max(0, int(delta))
    except ValueError, TypeError:
        # Unparseable HTTP-date (parsedate_to_datetime raises ValueError/TypeError
        # on malformed input) — treat as "no wait".
        return 0


# ─── Policy Tracker ──────────────────────────────────────────────────────────


@dataclass(slots=True)
class PolicyState:
    """Tracked state for a single quota policy."""

    name: str
    quota: int = 0
    window_seconds: int = 0
    quota_unit: str = "requests"
    remaining: int = 0
    reset_monotonic: float = 0.0  # monotonic time when quota resets
    partition_key: bytes = b""


@dataclass
class RateLimitState:
    """Client-side rate limit state tracker.

    Parses IETF RateLimit headers from HTTP responses and tracks per-policy
    quota state. Computes wait times with jittered backoff.

    Attributes:
        policies: tracked policy states keyed by policy name
        blocked_until: monotonic time until which all requests should wait
        max_wait: maximum wait time in seconds (prevents DoS via huge reset values)
        jitter_factor: random jitter as fraction of wait time (0.0 = none, 0.2 = 20%)
    """

    max_wait: float = 300.0
    jitter_factor: float = 0.1
    policies: dict[str, PolicyState] = field(default_factory=dict)
    blocked_until: float = 0.0
    _last_status: int = field(default=0, init=False)

    def update_from_headers(
        self,
        status: int,
        headers: dict[str, str],
    ) -> None:
        """Update state from HTTP response headers.

        Call this after every HTTP response. Handles:
        - RateLimit-Policy → update quota/window definitions
        - RateLimit → update remaining/reset per policy
        - Retry-After → set global block (on 429/503)
        - Problem Details body parsing (optional)

        Args:
            status: HTTP response status code
            headers: Response headers (case-insensitive keys)
        """
        self._last_status = status
        now = time.monotonic()

        # Normalize header keys to lowercase
        h: dict[str, str] = {k.lower(): v for k, v in headers.items()}

        # Parse RateLimit-Policy (static policy definition)
        policy_hdr = h.get("ratelimit-policy", "")
        if policy_hdr:
            for p in parse_ratelimit_policy(policy_hdr):
                name = str(p["name"])
                ps = self.policies.get(name)
                if ps is None:
                    ps = PolicyState(name=name)
                    self.policies[name] = ps
                ps.quota = int(p["q"])
                ps.window_seconds = int(p["w"])
                ps.quota_unit = str(p["qu"])
                pk = p["pk"]
                if isinstance(pk, bytes):
                    ps.partition_key = pk

        # Parse RateLimit (dynamic per-request status)
        rl_hdr = h.get("ratelimit", "")
        if rl_hdr:
            for lim in parse_ratelimit(rl_hdr):
                name = str(lim["policy_name"])
                ps = self.policies.get(name)
                if ps is None:
                    ps = PolicyState(name=name)
                    self.policies[name] = ps
                ps.remaining = int(lim["r"])
                t = int(lim["t"])
                if t > 0:
                    ps.reset_monotonic = now + min(t, self.max_wait)

        # Handle Retry-After on 429/503
        if status in (429, 503):
            retry_after = parse_retry_after(h.get("retry-after", ""))
            if retry_after > 0:
                self.blocked_until = now + min(retry_after, self.max_wait)

        # Fall back to legacy x-ratelimit-* headers if no IETF headers present
        if not rl_hdr and not policy_hdr:
            self._update_from_legacy(h, now, status)

    def _update_from_legacy(self, h: dict[str, str], now: float, status: int) -> None:
        """Fall back to parsing x-ratelimit-* headers."""
        limit_str = h.get("x-ratelimit-limit", "")
        remaining_str = h.get("x-ratelimit-remaining", "")
        reset_str = h.get("x-ratelimit-reset", "")

        if not limit_str and not remaining_str:
            return

        name = "default"
        ps = self.policies.get(name)
        if ps is None:
            ps = PolicyState(name=name)
            self.policies[name] = ps

        if limit_str:
            with contextlib.suppress(ValueError):
                ps.quota = int(limit_str)
        if remaining_str:
            with contextlib.suppress(ValueError):
                ps.remaining = int(remaining_str)
        if reset_str:
            with contextlib.suppress(ValueError):
                ps.reset_monotonic = now + min(int(reset_str), self.max_wait)

    def wait_time(self) -> float:
        """Compute how many seconds the client should wait before the next request.

        Returns 0.0 if no waiting is needed.

        Logic (per RFC recommendations):
        1. If blocked by Retry-After → wait until blocked_until
        2. If any policy has remaining=0 → wait until its reset_monotonic
        3. Otherwise → 0.0 (proceed immediately)
        4. Jitter is added to prevent thundering herd

        The returned value is capped at max_wait.
        """
        now = time.monotonic()

        # Check global block (Retry-After)
        if self.blocked_until > now:
            wait = self.blocked_until - now
            # Cap AFTER jitter: jitter must never push the wait past max_wait
            # (jittering min(wait, max_wait) could exceed max_wait). Result ∈ [0, max_wait].
            return min(spread(wait, self.jitter_factor), self.max_wait)

        # Check per-policy exhaustion
        max_policy_wait = 0.0
        for ps in self.policies.values():
            if ps.remaining <= 0 and ps.reset_monotonic > now:
                policy_wait = ps.reset_monotonic - now
                max_policy_wait = max(max_policy_wait, policy_wait)

        if max_policy_wait > 0:
            # Cap AFTER jitter so the returned wait is always within [0, max_wait].
            return min(spread(max_policy_wait, self.jitter_factor), self.max_wait)

        return 0.0

    def should_proceed(self) -> bool:
        """Return True if the client should send the next request now.

        Equivalent to ``wait_time() == 0.0`` but avoids the jitter computation.
        """
        now = time.monotonic()
        if self.blocked_until > now:
            return False
        for ps in self.policies.values():
            if ps.remaining <= 0 and ps.reset_monotonic > now:
                return False
        return True

    def most_restrictive_policy(self) -> PolicyState | None:
        """Return the policy with the lowest remaining quota.

        Useful for adaptive request pacing — spread remaining quota evenly
        over the reset window.
        """
        if not self.policies:
            return None
        return min(self.policies.values(), key=lambda ps: ps.remaining)

    def pace_interval(self) -> float:
        """Compute the optimal interval between requests to avoid hitting the limit.

        Returns seconds between requests, or 0.0 if no pacing is needed.

        Based on: remaining / time_until_reset = safe requests per second.
        Inverse gives the interval.
        """
        now = time.monotonic()
        min_interval = 0.0

        for ps in self.policies.values():
            if ps.remaining <= 0:
                continue
            time_left = ps.reset_monotonic - now
            if time_left <= 0:
                continue
            # Safe rate: remaining / time_left requests per second
            # Interval: time_left / remaining
            interval = time_left / ps.remaining
            min_interval = max(min_interval, interval)

        return min_interval

    def reset(self) -> None:
        """Clear all tracked state."""
        self.policies.clear()
        self.blocked_until = 0.0
        self._last_status = 0

    @property
    def is_rate_limited(self) -> bool:
        """True if the last response was a 429."""
        return self._last_status == 429

    @property
    def is_service_unavailable(self) -> bool:
        """True if the last response was a 503 (temporary reduced capacity)."""
        return self._last_status == 503


# ─── Problem Details Parser ──────────────────────────────────────────────────


@dataclass(slots=True)
class RateLimitProblem:
    """Parsed RFC 9457 Problem Details from a rate limit 429/503 response."""

    problem_type: str = ""
    title: str = ""
    status: int = 0
    detail: str = ""
    violated_policies: list[str] = field(default_factory=list)
    retry_after: int = 0


def parse_problem_detail(body: str | bytes | dict[str, object]) -> RateLimitProblem:
    """Parse an RFC 9457 Problem Details JSON body from a rate limit response.

    Accepts raw string/bytes (JSON-decoded) or an already-parsed dict.
    Returns a RateLimitProblem with extracted fields.
    """
    if isinstance(body, (str, bytes)):
        try:
            data = fast_json_loads(body)
        except ValueError:
            return RateLimitProblem()
    else:
        data = body

    if not isinstance(data, dict):
        return RateLimitProblem()

    violated = data.get("violated-policies", [])
    if not isinstance(violated, list):
        violated = []

    return RateLimitProblem(
        problem_type=str(data.get("type", "")),
        title=str(data.get("title", "")),
        status=int(data.get("status", 0)),
        detail=str(data.get("detail", "")),
        violated_policies=[str(v) for v in violated],
        retry_after=int(data.get("retry_after", 0)),
    )
