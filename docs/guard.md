# HyperGuard — Declarative Route Protection

HyperGuard replaces scattered manual permission checks with a declarative requirement chain compiled at route registration time. Each route declares what it needs — authentication, resource access, custom checks — and the guard evaluates the chain per-request, short-circuiting on first failure.

## Quick Start

```python
from hyperdjango.guard import guard, Require


@app.post("/f/{forum_name}/submit")
@guard(
    Require.authenticated(redirect_url="/login"),
    Require.not_banned(),
    Require.resource("forum", resolver=resolve_forum_write, from_path="forum_name"),
)
async def forum_submit(request, forum_name: str):
    forum = request.guard.forum  # Resolved and validated by guard
    ...
```

## Requirements

Requirements are created via `Require.*` factory methods. They are frozen dataclasses — immutable after creation.

### Preconditions

Check request state from the user dict. No DB queries.

```python
Require.authenticated()  # User dict with 'id' key
Require.authenticated(redirect_url="/login")  # Redirect instead of 401
Require.staff()  # is_staff=True (checks groups, user dict, timeline)
Require.superuser()  # is_superuser=True
Require.api_key()  # A key middleware accepted a key (UserAPIKeyAuth / OrgAPIKeyAuth / APIKeyAuth)

# RBAC group membership (type-safe: rejects string/dict/int groups)
Require.group("editors")  # User in "editors" group
Require.group("admin")  # User in "admin" group
```

### Per-Action Rate Limits

```python
Require.rate("comment", 10, window_seconds=60)  # 10 comments a minute per caller
```

Counts one use of the named action per request in the process's configured
limiter (`hyperdjango.ratelimit.rate_limiter()`, chosen by
`RATE_LIMIT_BACKEND`: `"memory"` for this process, `"database"` for one count
across every server process). The caller is the signed-in account, else the
client address, so every route naming the same action spends the same budget.
A refusal is a 429 with `Retry-After`. Place it after the requirements that
authenticate and resolve resources, so a request those refuse is not counted.

### Timeline Status Checks

Query the StatusTimeline table for temporal access control.

```python
Require.not_banned()  # No active "banned" status
Require.not_muted()  # No active "muted" status
Require.has_active_status("access", "staff")  # Active timeline status required
Require.no_active_status("moderation", "banned")  # Deny if status is active
```

**Availability semantics** — the timeline lookup distinguishes three states:

- **Timeline answered** — the query result is authoritative.
- **Unavailable** (no `DATABASE_URL` configured, or the `hyper_status_events`
  table isn't provisioned) — benign: an unprovisioned timeline holds no
  status data, so checks fall back to session flags (`is_banned`,
  `is_muted`, or the requirement's `fallback_flag`).
- **Error** (connection failure, any other DB error) — fail closed: ban/mute
  and status checks deny with 403 "Account status check unavailable" rather
  than let a banned user through during an outage.

### Resource Resolvers

Resolve a named resource from path parameters + async lookup, store in guard context.

```python
Require.resource(
    "forum",  # Key name (accessible as request.guard.forum)
    resolver=my_forum_resolver,  # async (request, ctx, path_val) -> resource | None
    from_path="forum_name",  # Extract this path parameter
    deny_message="Forum not found",  # Custom 404 message
)
```

**Resolver signature:**

```python
async def my_forum_resolver(
    request, ctx: GuardContext, forum_name: str
) -> Forum | None:
    forum = await Forum.objects.filter(name=forum_name).first()
    if not forum:
        return None  # -> 404
    if forum.is_archived:
        raise HTTPException(403, "Forum is archived")  # Custom error
    return forum  # Stored in ctx.resources["forum"]
```

Resolvers can access previously-resolved resources via `ctx.resources`:

```python
async def resolve_post(request, ctx, pid):
    forum = ctx.resources["forum"]  # Resolved by earlier requirement
    post = await Post.objects.filter(id=int(pid), forum_id=forum.id).first()
    return post
```

### Custom Checks

Full control over evaluation logic:

```python
async def check_karma(request, ctx):
    uid = request.user.get("id", 0) if isinstance(request.user, dict) else 0
    if uid:
        user = await User.objects.filter(id=uid).first()
        if user and user.karma < 50:
            return GuardDenial(DenyReason.FORBIDDEN, "Need 50+ karma to post")
    return None  # Pass


Require.check("karma_check", fn=check_karma)
```

### OR Composition

Pass if ANY requirement passes:

```python
Require.any_of(
    Require.staff(),
    Require.check("is_mod", fn=check_is_mod),
)
```

### With organizations

Installing [Organizations](organizations.md) attaches seven more
requirements, evaluated against the organization resolved for the request:

| Requirement | Passes when |
| ----------- | ----------- |
| `Require.org_member()` | the caller belongs to the request's organization |
| `Require.org_role(role)` | the caller holds `role` there |
| `Require.org_permission(codename)` | the caller holds `codename` there |
| `Require.entitlement(feature)` | the organization's current plan grants `feature` (a 403 names the plan and the plans that do) |
| `Require.seat_available()` | the plan has room for one more active member |
| `Require.session()` | the caller is signed in with a session, not an API key (routes that issue or rebuild a session) |
| `Require.org_scope(scope)` | an API-key caller's scopes grant `scope` (a session caller passes; a person is not scope-limited) |

The membership, role, permission, session and scope checks read session or key
state with no database read; the entitlement reads the cached plan snapshot,
and the seat check one indexed count (see
[Organizations → Guards](organizations.md#guards)). The guard package imports
nothing from them: they attach through `Require.register`, so an application
that installs no organizations sees the built-in surface unchanged.
`Require.org_scope` is also what the OpenAPI document reads to list the scopes
a key needs for each operation.

## Guard Context

After all requirements pass, `request.guard` is a `GuardContext` with:

- `request.guard.forum` — attribute access to resolved resources
- `request.guard.resources["forum"]` — dict access
- `request.guard.metadata` — arbitrary metadata set by requirements

## Error Handling

| Requirement failure              | Status        | Message                       |
| -------------------------------- | ------------- | ----------------------------- |
| Not authenticated                | 401           | "Authentication required"     |
| Not authenticated + redirect_url | 302 redirect  | —                             |
| Not staff                        | 403           | "Staff access required"       |
| Not superuser                    | 403           | "Superuser access required"   |
| Banned                           | 403           | "Your account is suspended"   |
| Muted                            | 403           | "Your account has been muted" |
| Invalid API key                  | 401           | "Valid API key required"      |
| Resource not found               | 404           | Custom or "X not found"       |
| Resolver raises HTTPException    | Passthrough   | Resolver's message            |
| Custom denial                    | Custom status | Custom message                |

All denials are logged: `[GUARD] DENIED: POST /path user=alice(1) requirement=not_banned reason=forbidden status=403`

**The guard runs before the request body is read.** A handler that declares a
typed body (`async def create(request, note: NoteIn)`) has it read and
validated by dispatch; on a guarded route dispatch runs the guard chain first,
on the native server and under ASGI alike. An anonymous caller with a malformed
body is therefore told `401`, not a `400` describing a body it was never
allowed to send, and a signed-in caller's malformed body is the unified `400`.
A guarded route gets no native pre-validation schema (`PRE_VALIDATION`), since
the guard reads the session the middleware chain establishes after that
native pass; its body is validated in Python, after the guard.

## Intent-Based Resolver Pattern

For apps with rich access control (like HyperNews), create one resolver per intent:

```python
def make_forum_resolver(intent: ForumIntent):
    async def resolver(request, ctx, forum_name):
        forum = await Forum.objects.filter(name=forum_name).first()
        if not forum:
            return None
        # ... intent-specific checks (archived, locked, private, mod, admin)
        return ForumAccess(forum, is_member, is_mod, membership)
    return resolver

resolve_read = make_forum_resolver(ForumIntent.READ)
resolve_write = make_forum_resolver(ForumIntent.WRITE_POST)
resolve_moderate = make_forum_resolver(ForumIntent.MODERATE)
resolve_admin = make_forum_resolver(ForumIntent.ADMIN)

# Routes declare intent via which resolver they use:
@guard(Require.authenticated(), Require.resource("access", resolver=resolve_read, from_path="name"))
@guard(Require.authenticated(), Require.resource("access", resolver=resolve_write, from_path="name"))
@guard(Require.authenticated(), Require.resource("access", resolver=resolve_admin, from_path="name"))
```

## Route Scanning

At startup, scan for unguarded routes:

```python
from hyperdjango.guard.scanner import scan_routes, log_guard_summary

result = scan_routes(app)
log_guard_summary(result)
# [GUARD] 35 guarded routes, 5 unguarded (88% coverage)
# [GUARD] WARNING: POST /webhook (webhook_handler) has no guard
```

## Architecture

```
Require.*() factories  →  GuardRequirement (frozen)
                            ↓
@guard(req1, req2, ...)  →  GuardSpec (frozen, tuple of requirements)
                         →  GuardedHandler (the route's handler object)
                            ↓ (per request)
evaluate_guard(request)  →  GuardContext (resources + metadata)
                            ↓
request.guard            →  Access resolved resources in handler
```

Requirements are compiled once at decoration time. Per-request evaluation is a simple loop with short-circuit — no parsing, no allocation beyond the GuardContext.

Everything a request reads is built at declaration and pinned (never
reference-counted, see `hyperdjango.immortal`), because every serving thread
reads it: `@guard` returns a `GuardedHandler` that holds the spec and the
protected handler in two slots (a closure would read them out of cells every
thread shares); a `GuardSpec` pins itself, its tuple and each requirement's
evaluator when it is built; and the built-in requirements (`authenticated`,
`staff`, `group`/`role`, `permission`, `superuser`, `api_key`) are compiled
records holding their argument and every message they can answer with,
memoised per declaration — `Require.permission("x")` declared twice is one
requirement. A `GuardedHandler` is still a decorated function to everything
that asks: it carries the handler's name, docstring, `__wrapped__`,
signature and annotations, and `inspect.iscoroutinefunction` is true for it.
`scripts/bench_guard_wrapper_shape_scaling.py` prices the shapes across
threads.

## Policy Bridge: Require.policy()

Connect `@guard()` decorator to `.guard` policy files:

```python
from hyperdjango.guard import Require, PolicyRegistry

registry = PolicyRegistry()
registry.load_directory("policies/")


@guard(
    Require.authenticated(),
    Require.resource("forum", resolver=resolve_forum, from_path="name"),
    Require.policy(
        "Forum.write_post",
        registry=registry,
        resource_dict_fn=lambda r, ctx: {
            "is_archived": ctx.forum.is_archived,
            "is_locked": ctx.forum.is_locked,
        },
    ),
)
async def forum_submit(request, name: str):
    forum = request.guard.forum
```

For user-only policies (no resource fields), omit `resource_dict_fn`:

```python
Require.policy("Admin.access", registry=registry)  # checks user.is_staff
```

## SQL Generation: guard_filter()

Apply policy rules as SQL WHERE clauses on listing queries:

```python
posts = (
    await Post.objects.guard_filter(request.user, "read", registry=registry)
    .order_by("-created_at")
    .limit(20)
    .all()
)
# Generates: WHERE "is_public" = $1 AND NOT ("is_deleted" = $2)
```

Multiple allow rules are OR-joined. Deny rules become `NOT(...)`. Deny rules requiring Python (relation checks) cause the filter to return empty results (safe default).

## ViewSet Actions: @guard_action()

Protect REST ViewSet `@action` methods with declarative guards:

```python
from hyperdjango.guard import guard_action, Require
from hyperdjango.rest import action, ModelViewSet


class BookViewSet(ModelViewSet):
    @action(methods=["POST"], detail=True, url_path="publish")
    @guard_action(Require.authenticated(), Require.staff())
    async def publish(self, request, **kwargs):
        instance = await self.get_object()
        ...
```

`@action()` must be outermost (ViewSet dispatch needs its metadata). `@guard_action()` evaluates after ViewSet-level `permission_classes` but before the handler.

## WebSocket: @guard_websocket()

Protect WebSocket handlers with session-based authentication:

```python
from hyperdjango.guard import guard_websocket, Require


@app.websocket("/ws/chat")
@guard_websocket(auth, Require.authenticated())
async def chat(ws):
    user = ws.user  # the authenticated SessionUser
    guard = ws.guard  # GuardContext
```

On denial: accepts the WebSocket (ASGI requirement), sends error JSON, closes with code 4001 (auth), 4003 (forbidden), 4004 (not found), or 4029 (rate limited).

## WebSocket: `guard=` (pre-upgrade)

`@guard_websocket()` runs after `accept()`, so a denial costs a completed 101
handshake and reports itself as a WebSocket close code — invisible to proxies,
load balancers and rate limiters. Anything decidable from the handshake itself
(origin, session cookie, roles, permissions, bans) should instead run **before**
the upgrade, via the `guard=` kwarg on `@app.websocket`:

```python
from hyperdjango.guard import Require, websocket_upgrade_guard


@app.websocket(
    "/ws/chat",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def chat(ws): ...
```

The native server calls the guard synchronously with
`(path, query_string, headers, path_params)` before writing a single byte of
handshake response. Return `0`, `None` or `True` to admit; return `400`, `401`,
`403`, `404`, `429` or `503` to refuse with that HTTP status and no handshake at
all. The response is status-only — a denial never reflects a body back to an
unauthenticated peer.

A guard that decided WHO is connecting admits with
`UpgradeAdmission(user)` (`hyperdjango.websocket`), and the handler receives
that user as `ws.user` — on the native server and under ASGI alike.
`websocket_upgrade_guard()` does this with the `SessionUser` the cookie
resolved to, so a handler behind it reads `ws.user` and resolves nothing
again: one session resolution per connection.

```python
@app.websocket(
    "/ws/chat",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def chat(ws):
    await ws.accept()
    user = ws.user  # the SessionUser the upgrade admitted
```

A machine client presents an API key instead of a cookie. Hand the guard the
application's key middlewares — the same `identities` it gives
`use_web_stack` — and a handshake with no session that carries
`Authorization: Bearer <key>` or `X-API-Key: <key>` is run through them as an
HTTP request is: the key's owner is `ws.user` (a `UserKeyPrincipal`, its
owner's roles narrowed by the key's scopes), `Require.api_key()` holds, and a
forged, unknown, revoked or expired key is the `401` before the 101 — never
anonymous. A key is never read from the query string (every proxy logs URLs).

```python
keys = UserAPIKeyAuth(model=ApiKey)
use_web_stack(app, WebProfile.BROWSER, session=auth, identities=(keys,))


@app.websocket(
    "/ws/feed",
    guard=websocket_upgrade_guard(
        auth,
        Require.authenticated(),
        Require.permission("feed.read"),
        identities=(keys,),
    ),
)
async def feed(ws): ...
```

`path_params` holds the values the router captured from the pattern, converted to
the types it declared. A policy on a parameterized route is usually _about_ them,
and re-parsing the path inside the guard would be a second, divergent copy of the
routing it just went through:

```python
def only_open_rooms(path, query_string, headers, path_params) -> int:
    return 0 if path_params["rid"] in OPEN_ROOMS else 403


@app.websocket("/ws/room/{rid:int}", guard=only_open_rooms)
async def room(ws): ...
```

`websocket_upgrade_guard()` forwards them to the requirement chain as
`request.path_params`, so `Require.*` evaluators see the room, tenant or object
id the client actually asked for.

The gate is fail-closed: an exception, a coroutine, any other status, or any
non-integer return value all refuse with `403`, and the guard's exception text
is discarded rather than surfaced.

An unregistered WebSocket path is answered with `404` by the same gate, so a
typo in a client's URL no longer completes a handshake and then dies. So is a
path whose captured segment fails its declared converter — `/ws/room/abc` against
`{rid:int}` never reaches the guard at all.

`@app.channel()` takes the same `guard=` kwarg, so a channel-backed route can
refuse before the handshake too.

Keep `@guard_websocket()` for requirements that genuinely need the accepted
connection. It is not needed to get the user: the upgrade guard already hands
it over as `ws.user`, and stacking the decorator behind it only resolves the
same session a second time.

## Integrated Apps

HyperGuard `@guard()` across the bundled services — a sample of the patterns:

| App             | Routes        | Auth Pattern                                 |
| --------------- | ------------- | -------------------------------------------- |
| semantic_search | 4             | Session auth + API auth                      |
| rest_api        | 15            | Session + `UserAPIKeyAuth`: `Require.role`, `Require.staff` (a key is its owner) |
| content_hub     | 4             | Session auth + `Require.role("editor")`      |
| hyperai         | 9             | Session auth with redirect                   |
| websocket_chat  | 3 HTTP + 1 WS | pre-upgrade `guard=` hands `ws.user`         |
| multi_tenant    | 7             | Session auth + API key + tenant middleware   |
| bookstore_api   | 3             | `@guard_action` on ViewSet actions + API key |
| hypernews       | ~70           | `@guard` + intent-based forum/post resolvers |

## RBAC Group + Timeline Integration

### Group-Based Access

```python
# Require user belongs to a specific RBAC group
@guard(Require.authenticated(), Require.group("editors"))
async def edit_article(request): ...


# Type safety: groups must be a list. String/dict/int groups are rejected
# to prevent substring-match attacks ("staff" in "staffing" = True).
```

### Timeline-Based Access

Use `StatusTimelineMixin` for temporal access control instead of boolean flags:

```python
# Model with timeline categories
class User(StatusTimelineMixin, TimestampMixin, Model):
    class TimelineConfig:
        entity_type = "user"
        categories = {
            "moderation": ["banned", "muted", "warned"],
            "access": ["staff", "moderator"],
        }


# Guard checks timeline status (no boolean flags needed)
@guard(
    Require.authenticated(),
    Require.no_active_status("moderation", "banned"),  # Not currently banned
    Require.has_active_status("access", "staff"),  # Currently staff
)
async def admin_panel(request): ...


# Set status with actor attribution + optional expiry
await user.set_status(
    "moderation",
    "banned",
    reason="Repeated spam",
    actor_id=admin.id,
    expires_in=timedelta(days=30),
)

# Clear status
await user.clear_status("moderation", reason="Appeal approved", actor_id=admin.id)

# Query history
history = await user.get_status_history("moderation")
```

### Batch Optimization

Guard chains with multiple timeline lookups are batched via `active_statuses()`:

```python
# 1 query instead of N per-guard timeline checks
@guard(
    Require.authenticated(),
    Require.no_active_status("moderation", "banned"),
    Require.no_active_status("moderation", "muted"),
    Require.has_active_status("access", "staff"),
)
```
