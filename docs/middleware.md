# Middleware

Middleware processes requests and responses globally. Each middleware wraps the next, forming a chain: request flows top-down, response flows bottom-up.

## Using Middleware

```python
from hyperdjango import HyperApp
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    SecurityHeadersMiddleware,
    TimingMiddleware,
    CompressionMiddleware,
    CSRFMiddleware,
)
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.ratelimit import RateLimitMiddleware

app = HyperApp("myapp")

# Add middleware (executed top-down on request, bottom-up on response)
app.use(SecurityHeadersMiddleware())
app.use(CORSMiddleware(origins=["https://myapp.com"]))
app.use(TimingMiddleware())
app.use(CompressionMiddleware(min_size=1024))
app.use(AccessLogMiddleware())
```

## The Standard Stack

An application normally installs the platform's standard stack in one call and
adds only what is its own:

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.web_stack import WebProfile, use_web_stack

auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,  # cookie-authenticated browser clients
    session=auth,
    rate_limit=True,  # RateLimitMiddleware() from RATE_LIMIT_*
)
```

Outermost first it installs `TimingMiddleware`; for `WebProfile.BROWSER`,
`CompressionMiddleware` then `VersionMiddleware`; `SecurityHeadersMiddleware`
(HSTS whenever the app is not in DEBUG; pass `security=` for a CSP of your
own); `cors=` when given; `CSRFMiddleware` whenever there is a session (it
stands aside under a HyperAdmin's prefix, which checks its own token); the session and
any further `identities=` (an API-key reader); and the limiter inside every
identity establisher — `rate_limit=True` for `RateLimitMiddleware()` from the
`RATE_LIMIT_*` settings, or a configured `RateLimitMiddleware(...)` of the
service's own. Middleware added with `app.use` afterwards sits inside the
stack, and the ordering declarations refuse a wrong position at startup.

CSRF protects the ambient credential, and the session cookie is that
credential, so the CSRF layer follows the session rather than the profile.
Under BROWSER every unsafe request carries the token. `WebProfile.API` is for
machine clients that present a credential on each request: no compression or
version layer, and only the unsafe requests that carry the session cookie are
checked — a request without it passes, and its response hands the client the
token cookie, so a client that has just signed in holds the token its next
cookie request echoes in `X-CSRFToken`. An application nobody signs in to with
a cookie (a service-to-service API) passes no `session=` and gets no CSRF
layer.

## Built-in Middleware

### SecurityHeadersMiddleware

Adds security headers to every response:

```python
app.use(
    SecurityHeadersMiddleware(
        hsts=True,  # Strict-Transport-Security
        hsts_max_age=31536000,  # 1 year
        content_type_nosniff=True,  # X-Content-Type-Options: nosniff
        frame_options="DENY",  # X-Frame-Options
        referrer_policy="strict-origin",  # Referrer-Policy
        coop="same-origin",  # Cross-Origin-Opener-Policy
    )
)
```

### CORSMiddleware

Cross-Origin Resource Sharing:

```python
app.use(
    CORSMiddleware(
        origins=["https://myapp.com", "https://admin.myapp.com"],
        methods=["GET", "POST", "PUT", "DELETE"],
        headers=["Authorization", "Content-Type"],
        expose_headers=["X-Total-Count", "X-Page"],  # readable by browser JS
        allow_credentials=True,
        max_age=3600,
    )
)
```

`expose_headers` lists response headers the browser is allowed to expose to
client-side JavaScript; it emits `Access-Control-Expose-Headers` on actual
(non-preflight) responses.

#### How a preflight is dispatched

A browser sends any non-simple cross-origin request — a JSON `POST`, anything
carrying `Authorization` — as two requests: an `OPTIONS` **preflight** carrying
`Access-Control-Request-Method`, then the real one, and only if the preflight
was answered with the matching policy. You register no `OPTIONS` route for this;
the platform routes a preflight to the middleware chain. The rule, one
statement, obeyed identically by the native Zig server and the ASGI path:

- **An `OPTIONS` carrying `Access-Control-Request-Method` is a preflight.** It is
  dispatched to the middleware chain for the path it names, resolved
  **method-agnostically** — some method serves that path, or it is a 404 as it
  always was. `CORSMiddleware` answers it: `204` with
  `Access-Control-Allow-Origin` / `-Methods` / `-Headers` / `-Max-Age` when the
  policy allows the origin, and `204` with none of them when it does not. That
  second case is the refusal a browser understands; a 404 would read as a
  routing mistake rather than a policy decision.
- **An `OPTIONS` without that header is an ordinary request.** It is routed by
  method like any other, so your own `OPTIONS` handler runs and a path without
  one answers 404. `CORSMiddleware` only decorates the response, as it does for
  a `GET`.
- **With no `CORSMiddleware` installed**, nothing claims a preflight and it gets
  the same 404 an unregistered method always did.

The native server's radix trie is keyed by method, so it is given a path-level
`OPTIONS` entry point into the chain for every pattern that registers no
`OPTIONS` of its own; the ASGI dispatcher reaches the same decision by asking
the router whether any method serves the path before it runs the chain.

#### CORS on a native auto-CRUD route

`app.add_db_route(...)` registers a route the Zig server answers from the
PostgreSQL wire without entering Python (see
[docs/database.md](database.md#native-auto-crud-routes)). **No middleware runs
on that request.** Not this one, and not any other: no authentication, no
session, no rate limiting, no CSRF, no tenancy scoping, no telemetry span, no
access-log line. A `RateLimitMiddleware` installed on the app does not count
these requests, and an `@app.middleware` of your own never sees one. That is the
point of registering one, and it is why the docstring treats the route as a
security decision rather than a performance knob.

Two response headers still appear, and neither comes from a chain. Both are
configuration rendered into the native responder at startup:

- the static `SecurityHeadersMiddleware` block, when that middleware is
  installed;
- the CORS headers `CORSMiddleware` itself would have written for the request's
  `Origin`, when THAT middleware is installed. The policy is not re-implemented
  natively: at startup the middleware renders, per origin its policy admits, the
  exact header bytes its own writer produces, and the native responder looks
  those up by `Origin` and splices them. An origin the allowlist refuses appears
  in no entry, so the response grants it nothing. A wildcard policy is one entry
  that answers every request, including one carrying no `Origin` — the same
  thing the middleware does with a wildcard.

The **preflight** for such a path is the exception, and it does not take that
path at all: it is dispatched into the middleware chain like every other
preflight, and `CORSMiddleware` answers it. A preflight is answered from the
request alone, is sent once per `max_age` per origin-and-method, and is not what
a native route exists to make fast — so there is exactly one preflight authority
on the platform, with no exception to remember.

Routing the whole request through the chain instead was measured rather than
argued: `scripts/bench_db_route_dispatch.py` puts the cheapest possible chain
twin — one `db.query_json` for the same row, with `CORSMiddleware` the only
middleware installed — at 32.4k rps against the native route's 115.0k. The chain
costs 71.8% of the throughput, so the route keeps its responder and the policy
is handed to it.

These routes exist only on the native server. Served through ASGI the app has no
such route and the path is a 404, preflight included.

### TimingMiddleware

Adds `X-Response-Time` header:

```python
app.use(TimingMiddleware())
# Response includes: X-Response-Time: 3.2ms
```

### CompressionMiddleware

Gzip compression for responses above a size threshold:

```python
app.use(CompressionMiddleware(min_size=1024))  # Compress responses > 1KB
```

### CSRFMiddleware

CSRF protection for POST/PUT/PATCH/DELETE:

```python
app.use(CSRFMiddleware(secret="your-csrf-secret"))
```

In templates rendered with `app.render(..., request=request)`, the built-in
context supplies the token and the field name (`_csrf_token`); AJAX clients send
the token in the `X-CSRFToken` header (`CSRF_HEADER_NAME`):

```html
<form method="post">
  <input type="hidden" name="{{ csrf_field }}" value="{{ csrf_token }}" />
  ...
</form>
```

### RateLimitMiddleware

Rate limiting per IP, user, or custom key:

```python
from hyperdjango.ratelimit import RateLimitMiddleware, InMemoryRateLimitBackend

app.use(
    RateLimitMiddleware(
        backend=InMemoryRateLimitBackend(),
        max_requests=100,
        window_seconds=60,
        key_func=lambda r: r.client_ip,
    )
)
```

See [Rate Limiting](ratelimit.md) for tiered and rule-based limiting.

### AccessLogMiddleware

Structured access logging:

```python
from hyperdjango.logging.access import AccessLogMiddleware

app.use(AccessLogMiddleware())
# Logs: 200 GET /api/users 3.2ms
```

### TelemetryMiddleware

Prometheus-compatible metrics and distributed tracing. Emits
`hyperdjango_http_requests_total` and `hyperdjango_http_request_duration_seconds`
per request, plus one span carrying the method, route, status and peer. It is
installed by `configure_from_settings`, which also starts the drain worker and
registers the shutdown hook — so an application wires the scrape endpoint rather
than the middleware:

```python
from hyperdjango.telemetry import configure_from_settings

telemetry = configure_from_settings(app)
if telemetry is not None and telemetry.prometheus_sink is not None:
    app.mount_metrics(telemetry.prometheus_sink.handler)
```

`mount_metrics` serves it at `/metrics` behind the scrape rule ([Metrics](metrics.md#the-scrape-rule)). `configure_from_settings` returns
`None` when `TELEMETRY_ENABLED` is off, which is the default and costs one
branch per metric. Database, pool, cache, task and refusal series are registered
by the modules that own them and come out of the same scrape. See
[Metrics](metrics.md) for the operator's view and [Telemetry](telemetry.md) for
the full reference.

## Writing Custom Middleware

### Function-Based

```python
async def timing_middleware(request, call_next):
    """Measure request processing time."""
    import time

    start = time.perf_counter()
    response = await call_next(request)
    elapsed = (time.perf_counter() - start) * 1000
    response.headers["X-Response-Time"] = f"{elapsed:.1f}ms"
    return response


app.use(timing_middleware)
```

### Class-Based

```python
class BearerAuthMiddleware:
    """Check authentication on every request."""

    def __init__(self, exclude_paths: list[str] | None = None):
        self.exclude_paths = exclude_paths or ["/health", "/login"]

    async def __call__(self, request, call_next):
        if request.path in self.exclude_paths:
            return await call_next(request)

        token = request.headers.get("authorization", "")
        if not token.startswith("Bearer "):
            return Response.json({"error": "Unauthorized"}, status=401)

        # Validate token, set request.user
        request.user = await validate_token(token[7:])
        return await call_next(request)


app.use(BearerAuthMiddleware(exclude_paths=["/health", "/login", "/docs"]))
```

### Short-Circuit (Early Return)

Middleware can return a response without calling `call_next`:

```python
async def maintenance_middleware(request, call_next):
    if MAINTENANCE_MODE:
        return Response.json({"error": "Service under maintenance"}, status=503)
    return await call_next(request)
```

### Modify Request

```python
async def request_id_middleware(request, call_next):
    import uuid

    request.headers["X-Request-ID"] = str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request.headers["X-Request-ID"]
    return response
```

### Modify Response

```python
async def cache_control_middleware(request, call_next):
    response = await call_next(request)
    if request.method == "GET" and response.status == 200:
        response.headers["Cache-Control"] = "public, max-age=300"
    return response
```

### Replacing a Streaming Response

A middleware may return a different response from the one it received —
an error page, a cached answer, another stream — or raise after receiving
it. When the dropped response streams, the chain closes its body right
there (`aclose()` on it: an upstream connection, a file, a gateway relay
is released now), on the native server, under ASGI and in the
`TestClient` alike. To keep streaming the same body in a new response,
move it with `take_stream()`, and the chain leaves it alone:

```python
async def retag_middleware(request, call_next):
    response = await call_next(request)
    if response.is_streaming:
        return Response.stream(response.take_stream(), status=203)
    return response
```

A middleware may call `call_next` more than once — a retry. Every
response it received and did not return is released the same way, the
first answer as well as the last:

```python
async def retry_once_middleware(request, call_next):
    response = await call_next(request)
    if response.status == 503:
        response = await call_next(request)  # the 503's stream is released
    return response
```

## Middleware Ordering

Middleware executes in the order you add it: the first-registered middleware is
the outermost, so requests flow top-down and responses unwind bottom-up:

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.ratelimit import RateLimitMiddleware, user_key
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    CORSMiddleware,
    SecurityHeadersMiddleware,
    TimingMiddleware,
)

app.use(TimingMiddleware())  # 1st on request, last on response
app.use(CompressionMiddleware())  # encodes the body last on the way out
app.use(SecurityHeadersMiddleware())
app.use(CORSMiddleware(origins=["https://app.example.com"]))
app.use(SessionAuth.from_settings())  # establishes request.user
app.use(RateLimitMiddleware(key_func=user_key))  # sees the caller it keys on
```

**Recommended order** (this is the order `use_web_stack` installs, above):

1. Timing (outermost — measures everything inside it)
2. Compression, then version headers / cohort broadcast (the version layer
   must be registered **after** compression — see below)
3. Security headers
4. CORS (answers preflight; its `middleware_order` declares no requirement —
   a preflight carries no credentials, so an identity establisher on either
   side of it changes nothing)
5. CSRF, then authentication (`SessionAuth`, `APIKeyAuth`)
6. Tenant resolution (`TenantMiddleware`)
7. Rate limiting, metering, flash messages — everything that needs to know
   the caller
8. Access logging and your own middleware (innermost — full context)

Rate limiting goes **inside** authentication, not before it. A limiter outside
the identity establisher sees no caller, so `user_key` and the organization
keys collapse every signed-in caller into one anonymous bucket. That order is
refused at startup.

### Ordering declarations

The platform enforces ordering from declarations, not from this list. A
middleware class states where it must sit with a `middleware_order` class
attribute, a `MiddlewareOrder` from `hyperdjango.middleware.ordering`:

| Field    | Meaning                                                                |
| -------- | ---------------------------------------------------------------------- |
| `after`  | types that must ALL be registered before this middleware               |
| `before` | types that must ALL be registered after this middleware                |
| `reason` | appended to the startup refusal, so the operator learns what breaks    |

The types are usually **capability markers**, which a middleware subclasses to
say what it does:

| Marker                | Means                                   | Ships on                                  |
| --------------------- | --------------------------------------- | ----------------------------------------- |
| `IdentityEstablisher` | decides who the caller is               | `SessionAuth`, `APIKeyAuth`, signed keys  |
| `TenantEstablisher`   | decides which tenant the request is in  | `TenantMiddleware`                        |
| `BodyEncoder`         | rewrites the response body (encodes it) | `CompressionMiddleware`                   |

The declarations that ship: `RateLimitMiddleware`, `MessageMiddleware` and
`TenantMiddleware` declare `after={IdentityEstablisher}`; `MeteringMiddleware`
declares `after={IdentityEstablisher, TenantEstablisher}`; `VersionMiddleware`
declares `after={BodyEncoder}`. A constraint applies only when both sides are
installed — a stack with no identity establisher satisfies
`after={IdentityEstablisher}`.

A custom middleware states its own requirement the same way:

```python
from dataclasses import dataclass
from typing import ClassVar

from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder


@dataclass(slots=True)
class AuditMiddleware:
    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason="the audit record names the caller, which only exists after authentication",
    )

    async def __call__(self, request, call_next):
        response = await call_next(request)
        record_access(request.user, request.path, response.status)
        return response
```

And a middleware that resolves a credential into `request.user` subclasses the
marker, so every limiter, meter and message store is ordered against it:

```python
from dataclasses import dataclass

from hyperdjango.middleware.ordering import IdentityEstablisher


@dataclass(slots=True, eq=False)
class MtlsPrincipalAuth(IdentityEstablisher):
    async def __call__(self, request, call_next):
        request.user = principal_from_client_certificate(request)
        return await call_next(request)
```

`MiddlewareStack.validate()` checks every declaration once at startup, before
the server binds. A violated one raises `RuntimeError` naming both middlewares,
the order to build instead (`app.use(SessionAuth(...)) then
app.use(RateLimitMiddleware(...))`) and the declared reason. A plain function
middleware, or a class that declares nothing, carries no constraint.

`VersionMiddleware` injects `<script>` tags into HTML bodies, so it must see
uncompressed bytes. Because responses unwind innermost-first, the middleware
registered **last** touches the body **first** — so `CompressionMiddleware` has
to be registered before it. The wrong order raises at startup. See
[versioning.md](versioning.md).

## Exception Handling in Middleware

Exceptions propagate up through the middleware chain. Use try/except to handle them:

```python
async def error_handler_middleware(request, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        logger.error(f"Unhandled error: {e}")
        return Response.json({"error": "Internal server error"}, status=500)


# Or use the built-in exception handler system:
@app.exception_handler(ValueError)
async def handle_value_error(request, exc):
    return Response.json({"error": str(exc)}, status=400)
```

## Session Middleware

Set up session-based authentication:

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables

session_store = DatabaseSessionStore()
await ensure_session_tables()  # the tables `hyper setup` also creates

app.use(SessionAuth.from_settings(store=session_store))
# Now request.user is populated for authenticated requests
```

## Authentication Middleware

The `SessionAuth` middleware:

1. Reads the `session_id` cookie from the request
2. Looks up the session in the database
3. Sets `request.user` to the authenticated user (or None)
4. Sets `request.session_id` to the session key

```python
@app.get("/profile")
async def profile(request):
    if not request.user:
        return redirect("/login/")
    return render(request, "profile.html", {"user": request.user})
```
