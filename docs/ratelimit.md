# Rate Limiting

Pluggable rate limiter with multi-server coordination, multi-tenant support, tiered limits per RBAC group, and per-path/method/cost rule-based limiting.

## Quick Start

```python
from hyperdjango.ratelimit import RateLimitMiddleware

# 100 requests per minute per IP (default)
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))
```

## Backends

### InMemoryRateLimitBackend (Default)

Per-process windowed token bucket. Fast, single-server only. State lost on restart. Thread-safe and sharded — buckets and locks are split 16 ways by `hash(key)` so unrelated keys never contend on one lock.

```python
# This is the default -- no configuration needed
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))
```

The in-memory backend keeps four numbers per key (token level, last-refill time, fixed-window index, admissions-this-window) — O(1) memory and O(1) per check, versus the old design that stored every request timestamp. It enforces two limits together: a hard per-window admission cap (never more than `max_requests` units in any fixed `window`-second window) and a continuously-refilling token bucket that smooths bursts within a window. This guarantees at most `max_requests` admissions per fixed window; a burst straddling a window boundary can admit up to `max_requests` in each of the two adjacent windows, the standard fixed-window property.

Methods:

| Method                                                        | Description                                                                       |
| ------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| `check_and_increment(key, max_requests, window, increment=1)` | Check limit and increment counter. Returns `(allowed, remaining, reset_seconds)`. |
| `reset(key)`                                                  | Reset rate limit for a key.                                                       |
| `cleanup()`                                                   | Remove all entries older than 1 hour.                                             |

#### Limits on in-process subjects

A WebSocket connection's message rate or a room member's lives in one process,
so it is limited in-process whatever `RATE_LIMIT_BACKEND` says, on the same
backend: `ratelimit.in_process_limiter()` is the process's one
`InMemoryRateLimitBackend` for them, and `admit_in_process(limiter, key, limit,
window, cost=1)` is `admit()` without the await — an `Admission`, and a refusal
counted in `hyperdjango_rate_limit_hits_total{backend="memory"}`.
`realtime.WebSocketRateLimiter` and `realtime.Room` are built on it (see
[realtime](realtime.md#websocketratelimiter)); no other limiter keeps its own
buckets or reads the wall clock (`tests/test_rate_limits_through_the_platform.py`).

### DatabaseRateLimitBackend (Multi-Server)

PostgreSQL UNLOGGED table for cross-server coordination. Uses fixed time windows (not sliding) for efficient SQL aggregation. UNLOGGED = no WAL overhead.

```python
from hyperdjango.ratelimit import RateLimitMiddleware, DatabaseRateLimitBackend

backend = DatabaseRateLimitBackend(
    db
)  # its table, hyper_rate_limits, is created by hyper setup

app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, backend=backend))
```

The database backend creates an UNLOGGED table:

```sql
CREATE UNLOGGED TABLE IF NOT EXISTS hyper_rate_limits (
    key VARCHAR(255) NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (key, window_start)
)
```

Uses PostgreSQL `INSERT ON CONFLICT` for atomic upsert. Each `(key, window_start)` pair tracks a count. Window start is truncated to the second.

Methods:

| Method                                                        | Description                                                           |
| ------------------------------------------------------------- | --------------------------------------------------------------------- |
| `ensure_table()`                                              | Create the table and index outside `hyper setup` (scripts, tests).   |
| `check_and_increment(key, max_requests, window, increment=1)` | Atomic check + upsert. Returns `(allowed, remaining, reset_seconds)`. |
| `reset(key)`                                                  | Delete all entries for a key.                                         |
| `cleanup()`                                                   | Remove entries older than 1 hour.                                     |
| `get_usage(key, window)`                                      | Get current usage stats: `{"count": int, "first_request": datetime}`. |

## Key Functions

Key functions determine **what** gets rate limited. They receive the request and return a string key.

### `ip_key` (Default)

Rate limit by client IP address:

```python
# This is the default
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))
# Equivalent to:
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, key_func=ip_key))
```

Key format: `ip:192.168.1.1`

### `user_key`

Rate limit by authenticated user ID. Falls back to `ip_key` for unauthenticated requests:

```python
from hyperdjango.ratelimit import RateLimitMiddleware, user_key

app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, key_func=user_key))
```

Key format: `user:42`, read from `request.user.id` (falling back to the username when there is no id). "Nobody is signed in" is `is_authenticated` being False, not the user attribute being `None`: a request that never met an auth middleware carries `None`, one that did carries `AnonymousUser`, and **both** fall through to `ip_key` — so each anonymous caller gets its own budget instead of every one of them sharing a single bucket that one client could exhaust.

### `org_key`

Rate limit by organization (multi-tenant). The entire organization shares one rate limit pool. When the org hits its limit, **all users in that org** are blocked:

```python
from hyperdjango.ratelimit import RateLimitMiddleware, org_key

app.use(
    RateLimitMiddleware(
        max_requests=5000,
        window_seconds=3600,  # 5K requests per hour per org
        key_func=org_key,
    )
)
```

Key format: `org:5`. The organization comes from `request_org_id`, the one authority for that question, in precedence order:

1. `request.api_principal.org_id` — the organization an API key belongs to, established when the key was verified; no context overrides it.
2. The organization this request **resolved to**. Under the multi-membership shape a caller may act inside a non-active membership by claiming it, and the claim is verified against their memberships before it becomes a context.
3. `request.user.org_id` — the session's active organization, for a request that resolved none of its own.

Every step is state established by authentication, never a client-supplied header, so a caller cannot spend another organization's budget by claiming to be inside it. Step 2 is the one a hand-rolled key function omits, and omitting it rate-limits a claimed request against the wrong organization — the caller reads one organization's rows while spending another's budget. A request that acts inside no organization falls back to `user_key`, and an unauthenticated one to `ip_key`.

### `composite_key`

Combine multiple key strategies into one:

```python
from hyperdjango.ratelimit import composite_key, org_key, user_key

# Rate limit per user WITHIN each org
app.use(
    RateLimitMiddleware(
        max_requests=100,
        window_seconds=60,
        key_func=composite_key(org_key, user_key),
    )
)
```

Key format: `org:5:user:42`. Joins the results of each function with `:`.

### Custom Key Functions

Rate limit by any attribute:

```python
def plan_key(request):
    """Rate limit by billing plan."""
    if request.user and isinstance(request.user, dict):
        return f"plan:{request.user.get('plan', 'free')}"
    return f"ip:{request.client_ip}"


app.use(RateLimitMiddleware(max_requests=1000, window_seconds=60, key_func=plan_key))
```

A key function must accept a request and return a string. The string is used as the rate limit bucket identifier.

## RateLimitMiddleware

The base rate limiter middleware.

### Parameters

| Parameter      | Type                                                   | Default                      | Description                                     |
| -------------- | ------------------------------------------------------ | ---------------------------- | ----------------------------------------------- |
| `max_requests` | `int`                                                  | `100`                        | Maximum requests allowed per window             |
| `window`       | `int`                                                  | `60`                         | Window size in seconds                          |
| `key_func`     | `Callable`                                             | `ip_key`                     | Function to extract rate limit key from request |
| `backend`      | `InMemoryRateLimitBackend \| DatabaseRateLimitBackend` | `InMemoryRateLimitBackend()` | Storage backend                                 |

### Behavior

On each request, the middleware:

1. Calls `key_func(request)` to get the rate limit key
2. Calls `backend.check_and_increment(key, max_requests, window)` to check and increment
3. If **allowed**: calls the next middleware/handler, then adds rate limit headers to the response
4. If **denied**: returns HTTP 429 with rate limit headers and a JSON body

## Response Headers

Every response a limiter lets through carries the IETF `RateLimit-Policy` and
`RateLimit` fields (structured-field lists: the policy's name, quota `q`,
window `w`; the remaining count `r` and seconds to reset `t`) and, alongside
them, the legacy `X-RateLimit-*` headers:

```
RateLimit-Policy: "default";q=100;w=60
RateLimit: "default";r=73;t=42
X-RateLimit-Limit: 100        # Max requests allowed in window
X-RateLimit-Remaining: 73     # Requests remaining in current window
X-RateLimit-Reset: 42         # Seconds until window resets
```

The policy name is the middleware's `policy_name` (default `"default"`).

When rate limited, the response is an RFC 9457 problem document:

```
HTTP/1.1 429 Too Many Requests
Content-Type: application/problem+json
Retry-After: 42
RateLimit-Policy: "default";q=100;w=60
RateLimit: "default";r=0;t=42
X-RateLimit-Limit: 100
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 42

{
  "type": "https://iana.org/assignments/http-problem-types#quota-exceeded",
  "title": "Rate limit exceeded",
  "status": 429,
  "detail": "Quota exceeded for policy default",
  "violated-policies": ["default"],
  "retry_after": 42
}
```

`Retry-After` is never `0`: a refusal always asks the client to wait at least
one second.

Three settings choose what is sent:

| Setting                     | Default | Effect                                                                                       |
| --------------------------- | ------- | -------------------------------------------------------------------------------------------- |
| `RATELIMIT_IETF_HEADERS`    | `True`  | Send `RateLimit-Policy` and `RateLimit`                                                      |
| `RATELIMIT_LEGACY_HEADERS`  | `True`  | Send `X-RateLimit-Limit`/`-Remaining`/`-Reset` (and the tier/rule/cost headers below)        |
| `RATELIMIT_PROBLEM_DETAILS` | `True`  | Answer 429 with the problem document above; with it (or the IETF headers) off, the 429 is the platform's unified error body `{"detail": "Rate limit exceeded", ...}` as `application/json` |

The tiered and rule-based middlewares add additional headers:

```
X-RateLimit-Tier: pro          # User's resolved tier (tiered/rule-based only)
X-RateLimit-Rule: heavy-report # Matched rule name (rule-based only)
X-RateLimit-Cost: 5            # Cost of this request (rule-based, when > 1)
```

### More than one limit on a response

The IETF `RateLimit-Policy` and `RateLimit` fields are lists, and a response can
be bound by several limits at once: stacked limiters, or a handler's
`QuotaExceeded` refusal (a monthly allowance, see the organizations guide) inside
a per-minute limiter. A limiter never writes over what a response already names
— `merge_ratelimit_headers` adds its policy to the lists, a policy two limiters
both name appears once with the lower remaining, and the single-valued
`X-RateLimit-*` headers report the limit with the least left. Header names are
case-insensitive, so the same holds whatever spelling a handler used: a
`RateLimit` written by a handler and the limiter's `ratelimit` are merged into
one line when the response is serialized (`fold_header_spellings`), and any
other field written under two spellings goes out once:

```
HTTP/1.1 429 Too Many Requests
Retry-After: 431822
RateLimit-Policy: "llm_usage.tokens";q=10000;w=2592000;qu="tokens", "api-minute";q=60;w=60
RateLimit: "llm_usage.tokens";r=0;t=431822, "api-minute";r=57;t=41
X-RateLimit-Limit: 10000
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 431822
```

A response no other limit touched takes the precomputed single-policy path; the
check that decides it is one lookup on the response's own header map.

## Hierarchical Rate Limits

Stack multiple rate limiters for layered protection. Each middleware runs independently:

```python
from hyperdjango.ratelimit import (
    RateLimitMiddleware,
    DatabaseRateLimitBackend,
    ip_key,
    user_key,
    org_key,
)

# Layer 1: Anti-DDoS -- 10 requests/second per IP
app.use(RateLimitMiddleware(max_requests=10, window_seconds=1))

# Layer 2: Anti-abuse -- 100 requests/minute per user
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, key_func=user_key))

# Layer 3: Billing tier -- 5K requests/hour per organization
app.use(
    RateLimitMiddleware(
        max_requests=5000,
        window_seconds=3600,
        key_func=org_key,
        backend=DatabaseRateLimitBackend(db),  # multi-server coordination
    )
)
```

The first middleware that denies the request short-circuits the chain.

## TieredRateLimitMiddleware

Per-group tiered rate limiting. Each RBAC group can have a `rate_limit_tier` field (e.g., `"free"`, `"pro"`, `"enterprise"`). The middleware resolves the tier of the user's most urgent group (the lowest `priority` number — the platform's rule, lower = more urgent) and applies the corresponding limit.

### Setup

```python
from hyperdjango.ratelimit import TieredRateLimitMiddleware

tiers = {
    "free": {"max_requests": 100, "window": 60},
    "pro": {"max_requests": 1000, "window": 60},
    "enterprise": {"max_requests": 10000, "window": 60},
}

mw = TieredRateLimitMiddleware(tiers=tiers, default_tier="free", db=db)
app.use(mw)
```

The `rate_limit_tier` column this reads is declared by the `Group` model, so
`hyper setup` — or `PermissionChecker.ensure_tables()` — has already created it.

### Parameters

| Parameter       | Type                        | Default                      | Description                                                        |
| --------------- | --------------------------- | ---------------------------- | ------------------------------------------------------------------ |
| `tiers`         | `dict[str, dict[str, int]]` | required                     | Tier definitions: `{"name": {"max_requests": N, "window": S}}`     |
| `default_tier`  | `str`                       | `"free"`                     | Fallback tier for anonymous users or users without a tier          |
| `db`            | database                    | `None`                       | Database connection for tier resolution                            |
| `backend`       | backend                     | `InMemoryRateLimitBackend()` | Storage backend for counters                                       |
| `key_func`      | `Callable`                  | `user_key`                   | Key extraction function                                            |
| `tier_resolver` | `Callable`                  | `None`                       | Async `(request) -> str \| None`, consulted before the group query |

### Tier Resolution

1. Call `tier_resolver(request)` when one is set. A non-`None` answer is the tier and the group query never runs; `None` means "no opinion" and resolution continues below.
2. Get `user_id` from `request.user`
3. Query `hyper_groups` via `hyper_user_groups` join, filtering for groups with a non-empty `rate_limit_tier`, ordered by `priority ASC`
4. Take the most urgent (lowest-numbered) group's tier
5. Cache the result per-process (cleared on restart or via `clear_tier_cache()`)

```sql
SELECT g.rate_limit_tier FROM hyper_groups g
JOIN hyper_user_groups ug ON g.id = ug.group_id
WHERE ug.user_id = $1 AND g.rate_limit_tier != ''
ORDER BY g.priority ASC, g.id ASC LIMIT 1
```

### Cache Management

```python
mw.clear_tier_cache()  # Clear all cached tiers
mw.clear_tier_cache(user_id=42)  # Clear tier for specific user
```

Call `clear_tier_cache()` when a user's group membership or a group's tier assignment changes.

### Organization plan tiers

A tier often belongs to the organization a request acts inside — see
[Organizations](organizations.md) for the plan model behind it. A plan states
the budget its tier grants, and the limiter is built from the plans, so the
numbers are written once, beside the plan that sells them:

```python
from hyperdjango.orgs import Plan, PlanRegistry
from hyperdjango.ratelimit import RateLimit, TieredRateLimitMiddleware

plans = PlanRegistry()
plans.register(
    Plan(
        name="free",
        seats=3,
        entitlements=frozenset(),
        rate_tier="free",
        rate_limit=RateLimit(300, 60),
    ),
    default=True,
)
plans.register(
    Plan(
        name="pro",
        seats=10,
        entitlements=frozenset(),
        rate_tier="pro",
        rate_limit=RateLimit(3000, 60),
    )
)

app.use(TieredRateLimitMiddleware.from_plans(plans))
```

`from_plans` takes the tiers from the plans' budgets, the default tier from the
default plan, and resolves each request through `make_plan_tier_resolver`
(below). It refuses, naming the plan, a plan whose tier has no budget, two
plans granting one tier different budgets, and a default plan with no tier; a
`rate_limit` without a `rate_tier` is refused when the plan is declared.

### Tier Resolver (a plan sets the tier)

A tier often belongs to the **organization** a request acts inside rather than to the user making it: an organization's subscription buys its limits, and the same person may act in two organizations on the same limiter. `tier_resolver` is that hook — an async `(request) -> str | None` consulted before the group query on both `TieredRateLimitMiddleware` and `RuleBasedRateLimitMiddleware`:

```python
from hyperdjango.orgs.plans import make_plan_tier_resolver

app.use(
    TieredRateLimitMiddleware(
        tiers=tiers,
        default_tier="free",
        db=db,
        key_func=org_key,
        tier_resolver=make_plan_tier_resolver(plans),
    )
)
```

`make_plan_tier_resolver(registry)` maps the request's organization (API principal first, then the session user's active organization) to `current_plan(...).rate_tier`. It is served from the plan cache, so the common path costs no query.

Semantics:

- A non-`None` tier wins outright, including a tier this limiter does not define — that resolves to `default_tier` rather than falling back to the group tier, so a stale tier name cannot hand a caller someone else's limits.
- `None` is "no opinion": group resolution runs as usual. `make_plan_tier_resolver` returns `None` for a request with no organization, and for a plan that declares no `rate_tier`.
- A resolved tier is **never** written to the per-user tier cache. That cache is keyed by user alone, so caching an organization's tier there would carry one organization's limits into another organization's requests by the same user. Only the group-derived tier is cached; a resolver is consulted on every request and does its own caching (the plan cache, in the organizations case).
- Pair it with `key_func=org_key` so the counter is the organization's too — otherwise the organization's tier is spent one user at a time.

### Database Column

The `rate_limit_tier` column belongs to the `Group` model, which is the only
place it is declared:

```python
class Group(TimestampMixin, Model):
    rate_limit_tier: str = Field(default="")
```

`hyper setup` and `PermissionChecker.ensure_tables()` both build `hyper_groups`
from that declaration, so the column is there before a limiter reads it. The
rate limiter never provisions it.

Set a group's tier via SQL or the admin UI:

```sql
UPDATE hyper_groups SET rate_limit_tier = 'pro' WHERE name = 'paid_users';
```

## RuleBasedRateLimitMiddleware

Multi-dimensional rate limiting with per-path, per-method, per-tier rules. Supports cost-based rate limiting where expensive endpoints consume more quota units per request.

### Setup

```python
from hyperdjango.ratelimit import RuleBasedRateLimitMiddleware

tiers = {
    "free": {"max_requests": 100, "window": 60},
    "pro": {"max_requests": 1000, "window": 60},
    "enterprise": {"max_requests": 10000, "window": 60},
}

mw = RuleBasedRateLimitMiddleware(tiers=tiers, default_tier="free", db=db)
await mw.ensure_tables()  # Creates rules table + tier column

app.use(mw)
```

### Parameters

| Parameter         | Type                        | Default                      | Description                          |
| ----------------- | --------------------------- | ---------------------------- | ------------------------------------ |
| `tiers`           | `dict[str, dict[str, int]]` | required                     | Fallback tier definitions            |
| `default_tier`    | `str`                       | `"free"`                     | Default tier for unmatched users     |
| `db`              | database                    | `None`                       | Database connection                  |
| `backend`         | backend                     | `InMemoryRateLimitBackend()` | Counter storage                      |
| `key_func`        | `Callable`                  | `user_key`                   | Key extraction function              |
| `rules_cache_ttl_seconds` | `int`                       | `60`                         | Seconds between rule reloads from DB |

### RateLimitRule Model

Rules are stored in the `hyper_rate_limit_rules` table:

```sql
CREATE TABLE IF NOT EXISTS hyper_rate_limit_rules (
    id SERIAL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    path_pattern VARCHAR(500) NOT NULL DEFAULT '*',
    method VARCHAR(10) NOT NULL DEFAULT '*',
    tier VARCHAR(50) NOT NULL DEFAULT '*',
    max_requests INTEGER NOT NULL DEFAULT 100,
    window_seconds INTEGER NOT NULL DEFAULT 60,
    cost INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
)
```

| Column           | Description                                                                    |
| ---------------- | ------------------------------------------------------------------------------ |
| `name`           | Human-readable rule name (appears in `X-RateLimit-Rule` header)                |
| `path_pattern`   | Glob pattern (`fnmatch`). `"*"` matches all, `"/api/reports*"` matches prefix. |
| `method`         | HTTP method or `"*"` for all methods                                           |
| `tier`           | Rate limit tier name or `"*"` for all tiers                                    |
| `max_requests`   | Maximum requests per window for this rule                                      |
| `window_seconds` | Window size in seconds                                                         |
| `cost`           | How many quota units each matching request consumes (default 1)                |
| `priority`       | Lower numbers match first (evaluated in ASC order; default 100)                |
| `is_active`      | Inactive rules are ignored                                                     |

### Adding Rules

Via SQL:

```sql
-- Expensive report endpoint: 20 requests/minute, costs 5 units each, for free tier
INSERT INTO hyper_rate_limit_rules (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES ('expensive-reports-free', '/api/reports*', 'GET', 'free', 20, 60, 5, 20);

-- Write API: 50 requests/minute for free tier
INSERT INTO hyper_rate_limit_rules (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES ('write-api-free', '/api/*', 'POST', 'free', 50, 60, 1, 50);

-- Bulk import: 5 requests/hour, costs 10 units, all tiers
INSERT INTO hyper_rate_limit_rules (name, path_pattern, method, tier, max_requests, window_seconds, cost, priority)
VALUES ('bulk-import', '/api/import', 'POST', '*', 5, 3600, 10, 10);
```

Via the `RateLimitRule` model:

```python
from hyperdjango.ratelimit import RateLimitRule

rule = RateLimitRule(
    name="expensive-reports-free",
    path_pattern="/api/reports*",
    method="GET",
    tier="free",
    max_requests=20,
    window_seconds=60,
    cost=5,
    priority=20,
)
await rule.save(db)
```

### Rule Matching

Rules are evaluated in priority order, lowest number first. The first matching rule wins. Matching logic:

1. **Method**: exact match or `"*"` wildcard
2. **Tier**: exact match or `"*"` wildcard
3. **Path**: `fnmatch` glob pattern matching

If no rule matches, the tier's default limits from the `tiers` dict apply.

### Separate Counters

Each rule gets its own counter key. A user rate-limited on `/api/reports*` by the "expensive-reports-free" rule still has their full quota for other endpoints:

```
user:42:rule:1    # Counter for rule ID 1 (expensive-reports)
user:42:rule:2    # Counter for rule ID 2 (write-api)
user:42:tier:free # Counter for tier default (when no rule matches)
```

### Cost Multipliers

The `cost` field controls how many quota units each request consumes. With `cost=5` and `max_requests=20`, the effective limit is 4 requests (4 \* 5 = 20 units).

### Cache Management

Rules are cached in-process with TTL-based refresh (default 60 seconds):

```python
mw.clear_rules_cache()  # Force reload on next request
mw.clear_tier_cache()  # Clear user tier cache
mw.clear_tier_cache(user_id=42)  # Clear for specific user
```

### 429 Response Body

When rate limited by a rule:

```json
{
  "detail": "Rate limit exceeded",
  "retry_after": 42,
  "tier": "free",
  "rule": "expensive-reports-free",
  "cost": 5
}
```

## Usage Stats (Database Backend)

Query current usage for a key:

```python
backend = DatabaseRateLimitBackend(db)
usage = await backend.get_usage("user:42", window=60)
# {"count": 73, "first_request": datetime(...)}
```

## Cleanup

A database-backed counter row carries `expires_at` — the end of the longest
window that counted it. The backend deletes the expired rows from its own
admission path once per `reap_interval_seconds`, and `RateLimitCounter` declares
`Retention.at_expiry("expires_at")`, so the platform's one [retention sweeper](retention.md)
(`add_retention_sweep`) covers a limiter that has stopped admitting. An explicit
pass:

```python
await backend.cleanup()  # the table's Meta.retention, carried out now
```

For the in-memory backend, cleanup removes all expired entries across all keys:

```python
backend = InMemoryRateLimitBackend()
backend.cleanup()
```

## Complete Example

Combining all three levels of rate limiting:

```python
from hyperdjango import HyperApp
from hyperdjango.ratelimit import (
    RateLimitMiddleware,
    TieredRateLimitMiddleware,
    RuleBasedRateLimitMiddleware,
    DatabaseRateLimitBackend,
    ip_key,
)

app = HyperApp("myapi")

# Option A: Simple -- just basic IP rate limiting
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))

# Option B: Tiered -- per-group limits
tiers = {
    "free": {"max_requests": 100, "window": 60},
    "pro": {"max_requests": 1000, "window": 60},
    "enterprise": {"max_requests": 10000, "window": 60},
}
mw = TieredRateLimitMiddleware(tiers=tiers, default_tier="free", db=db)
app.use(mw)

# Option C: Rule-based -- per-path/method/cost with tier integration
mw = RuleBasedRateLimitMiddleware(tiers=tiers, default_tier="free", db=db)
await mw.ensure_tables()
app.use(mw)

# All options: add a DDoS layer on top
app.use(RateLimitMiddleware(max_requests=10, window_seconds=1, key_func=ip_key))
```
