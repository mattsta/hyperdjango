# Security Guide

Comprehensive guide to securing HyperDjango applications: CSRF protection, CORS, security headers, rate limiting, input validation, SQL injection prevention, XSS prevention, and password security.

---

## Table of Contents

- [Security Middleware Stack](#security-middleware-stack)
- [CSRF Protection](#csrf-protection)
- [CORS Configuration](#cors-configuration)
- [Security Headers](#security-headers)
- [Rate Limiting](#rate-limiting)
- [Input Validation](#input-validation)
- [SQL Injection Prevention](#sql-injection-prevention)
- [XSS Prevention](#xss-prevention)
- [Password Security](#password-security)
- [Session Security](#session-security)
- [Security Audit Logging](#security-audit-logging)
- [Configuration Reference](#configuration-reference)
- [Migration Notes for Django Users](#migration-notes-for-django-users)

---

## Security Middleware Stack

A production application installs the platform's standard stack with
`use_web_stack` (see [middleware.md](middleware.md#the-standard-stack)). The
same stack written out by hand, outermost first:

```python
from hyperdjango import HyperApp, RateLimitMiddleware
from hyperdjango.auth import SessionAuth
from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    CSRFMiddleware,
    SecurityHeadersMiddleware,
)

app = HyperApp("myapp", database="postgres://localhost/mydb")

# Registration order is request order: the first-registered middleware is
# the outermost.
# 1. Security headers on ALL responses
app.use(
    SecurityHeadersMiddleware(
        hsts=True,
        hsts_max_age=31536000,
        csp="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'",
        frame_options="DENY",
        content_type_nosniff=True,
        referrer_policy="strict-origin-when-cross-origin",
    )
)

# 2. CORS for API endpoints
app.use(
    CORSMiddleware(
        origins=["https://myapp.com", "https://admin.myapp.com"],
        methods=["GET", "POST", "PUT", "DELETE"],
        headers=["Content-Type", "Authorization", "X-CSRFToken"],
        allow_credentials=True,
        max_age=86400,
    )
)

# 3. CSRF protection, then the session it protects
store = DatabaseSessionStore(max_age=86400)
auth = SessionAuth.from_settings(store=store)
app.use(CSRFMiddleware(session_cookies=frozenset({auth.cookie_name})))
app.use(auth)

# 4. Rate limiting INSIDE authentication, so a per-user key sees the user
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))
```

A rate limiter registered before the identity establisher is refused at
startup (`RuntimeError`): outside authentication it cannot see the caller, and
every signed-in user would share one bucket. See
[middleware.md](middleware.md#middleware-ordering).

---

## CSRF Protection

CSRF protection prevents cross-site request forgery by requiring a token on state-changing requests (POST, PUT, PATCH, DELETE).

### How It Works

1. `CSRFMiddleware` uses the double-submit cookie pattern: it issues a signed
   token in a cookie (`CSRF_COOKIE_NAME`, default `csrftoken`). On a safe
   request (GET, HEAD, OPTIONS) with no cookie yet, the token is published on
   `request.cookies` before the handler runs, so a first-time visitor's form
   already renders it.
2. Every unsafe request must echo the token in the `X-CSRFToken` header
   (`CSRF_HEADER_NAME`) or the `_csrf_token` form field.
3. A missing, mismatched or badly signed token is refused with 403 (`CSRF
   token missing` / `mismatch` / `invalid`) before the handler runs, counted in
   `hyperdjango_csrf_violations_total{reason=missing|mismatch|bad_signature}`.

### Configuration

Every parameter defaults to its setting; pass one only to override it:

```python
from hyperdjango.standalone_middleware import CSRFMiddleware

app.use(
    CSRFMiddleware(
        cookie_name="csrftoken",
        header_name="X-CSRFToken",
        trusted_origins=["https://admin.myapp.com"],
        exempt_prefixes={"/webhooks"},
    )
)
```

The signing secret comes from `secret=`, else `CSRF_SECRET`, `SESSION_SECRET`
or `SECRET_KEY`. An empty or placeholder secret (`change-me`, `secret`, ...)
is refused with `ValueError` at construction: a secret that is in public source
makes every token forgeable.

### Sending the CSRF Token

For API clients, read the CSRF token from the cookie and include it in the request header:

```javascript
// JavaScript frontend
const csrfToken = document.cookie
  .split("; ")
  .find((row) => row.startsWith("csrftoken="))
  ?.split("=")[1];

fetch("/api/products", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "X-CSRFToken": csrfToken,
  },
  body: JSON.stringify({ name: "Widget", price: 29.99 }),
  credentials: "include",
});
```

For HTML forms rendered with `app.render(..., request=request)`, the built-in
context supplies both the token and the field name (`_csrf_token`):

```html
<form method="POST" action="/products/create">
  <input type="hidden" name="{{ csrf_field }}" value="{{ csrf_token }}" />
  <input type="text" name="name" />
  <button type="submit">Create</button>
</form>
```

### Exempt Endpoints

- `exempt_paths` / `exempt_prefixes` skip the check for exact paths and for
  path prefixes (matched on a segment boundary: `/admin` exempts `/admin/...`,
  never `/administrator`).
- With `session_cookies` naming the session cookie, an unsafe request whose
  only credential is an API key it presents (`Authorization: Bearer` or
  `X-API-Key`) and that carries no session cookie is not checked: a cross-site
  forger cannot set those headers. A request carrying both is checked.
- `ambient_only=True` (requires `session_cookies`) checks only the unsafe
  requests that carry the session cookie, the shape `WebProfile.API` uses for
  machine clients.

---

## CORS Configuration

Control which origins can make cross-origin requests:

```python
from hyperdjango.standalone_middleware import CORSMiddleware

# Strict: specific origins only
app.use(
    CORSMiddleware(
        origins=["https://myapp.com", "https://admin.myapp.com"],
        methods=["GET", "POST", "PUT", "DELETE"],
        headers=["Content-Type", "Authorization", "X-CSRFToken"],
        allow_credentials=True,
        max_age=86400,  # Preflight cache time in seconds
    )
)

# Development: allow all origins (never use in production)
app.use(CORSMiddleware(origins=["*"]))
```

### CORS Parameters

| Parameter           | Type        | Default                                                | Description                         |
| ------------------- | ----------- | ------------------------------------------------------ | ----------------------------------- |
| `origins`           | `list[str]` | `["*"]`                                                | Allowed origin URLs                 |
| `methods`           | `list[str]` | `["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]` | Allowed HTTP methods                |
| `headers`           | `list[str]` | `["*"]`                                                | Allowed request headers             |
| `allow_credentials` | `bool`      | `False`                                                | Allow cookies/auth headers          |
| `max_age`           | `int`       | `86400`                                                | Preflight cache duration in seconds |

### Common Mistakes

1. Setting `origins=["*"]` with `allow_credentials=True` -- browsers reject this combination.
2. Forgetting to include `X-CSRFToken` in `headers` when using CSRF protection.
3. Not including `Content-Type` in `headers` for JSON APIs.

---

## Security Headers

The `SecurityHeadersMiddleware` adds protective HTTP headers to every response:

```python
from hyperdjango.standalone_middleware import SecurityHeadersMiddleware

app.use(
    SecurityHeadersMiddleware(
        hsts=True,
        hsts_max_age=31536000,  # 1 year
        csp="default-src 'self'; script-src 'self'; img-src 'self' data:",
        frame_options="DENY",
        content_type_nosniff=True,
        referrer_policy="strict-origin-when-cross-origin",
        permissions_policy="camera=(), microphone=(), geolocation=()",
    )
)
```

HSTS `includeSubDomains` and `preload` come from the
`SECURE_HSTS_INCLUDE_SUBDOMAINS` and `SECURE_HSTS_PRELOAD` settings.

### Headers Set

| Header                      | Value                                 | Purpose                  |
| --------------------------- | ------------------------------------- | ------------------------ |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | Force HTTPS              |
| `Content-Security-Policy`   | `default-src 'self'`                  | Prevent XSS, injection   |
| `X-Frame-Options`           | `DENY`                                | Prevent clickjacking     |
| `X-Content-Type-Options`    | `nosniff`                             | Prevent MIME sniffing    |
| `Referrer-Policy`           | `strict-origin-when-cross-origin`     | Control referrer leakage |
| `Permissions-Policy`        | `camera=(), microphone=()`            | Disable browser features |

### Content Security Policy Examples

```python
# Strict (no inline scripts, no external resources)
csp = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'"

# Allow inline styles (common for CSS frameworks)
csp = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'"

# Allow CDN resources
csp = "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; style-src 'self' https://cdn.jsdelivr.net"

# Allow images from anywhere
csp = "default-src 'self'; img-src *"

# Report violations (useful during rollout)
csp = "default-src 'self'; report-uri /api/csp-report"
```

### Per-View Overrides

```python
from hyperdjango.shortcuts import xframe_options_deny


@app.get("/embed")
@xframe_options_deny
async def no_embed(request):
    """Override X-Frame-Options for this specific view."""
    return Response.html("<h1>Cannot be embedded</h1>")
```

---

## Rate Limiting

### In-Memory Rate Limiting (Single Server)

```python
from hyperdjango import RateLimitMiddleware

# 100 requests per minute per IP
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60))
```

### Database-Backed Rate Limiting (Multi-Server)

```python
from hyperdjango.ratelimit import DatabaseRateLimitBackend, RateLimitMiddleware

backend = DatabaseRateLimitBackend(
    app.db
)  # its table, hyper_rate_limits, is created by hyper setup

app.use(
    RateLimitMiddleware(
        max_requests=100,
        window_seconds=60,
        backend=backend,
    )
)
```

### Hierarchical Rate Limits

Apply different limits at different scopes:

```python
from hyperdjango.ratelimit import ip_key, org_key, user_key

# Layer 1: 10 requests/second per IP (burst protection)
app.use(RateLimitMiddleware(max_requests=10, window_seconds=1, key_func=ip_key))

# Layer 2: 100 requests/minute per user
app.use(RateLimitMiddleware(max_requests=100, window_seconds=60, key_func=user_key))

# Layer 3: 5000 requests/hour per organization
app.use(RateLimitMiddleware(max_requests=5000, window_seconds=3600, key_func=org_key))
```

### Tiered Rate Limiting (Per-Plan Limits)

```python
from hyperdjango.ratelimit import TieredRateLimitMiddleware

tiers = {
    "free": {"max_requests": 100, "window": 60},
    "pro": {"max_requests": 1000, "window": 60},
    "enterprise": {"max_requests": 10000, "window": 60},
}

app.use(
    TieredRateLimitMiddleware(
        tiers=tiers,
        default_tier="free",
        db=app.db,
    )
)
```

### Rule-Based Rate Limiting

Different limits for different endpoints:

```python
from hyperdjango.ratelimit import RuleBasedRateLimitMiddleware

rules = [
    {"path": "/api/auth/login", "method": "POST", "max_requests": 5, "window": 60},
    {"path": "/api/auth/register", "method": "POST", "max_requests": 3, "window": 300},
    {"path": "/api/search", "method": "GET", "max_requests": 30, "window": 60},
    {"path": "/api/*", "method": "*", "max_requests": 100, "window": 60},
]

app.use(RuleBasedRateLimitMiddleware(rules=rules, db=app.db))
```

### Rate Limit Response

When a client exceeds the limit, a 429 response is returned:

```json
{ "error": "Rate limit exceeded", "retry_after": 42 }
```

The `Retry-After` header indicates when the client can retry.

---

## Input Validation

### Model-Level Validation (Native Zig SIMD)

Model fields with validation constraints are checked at the native level using SIMD-accelerated validation:

```python
from hyperdjango.models import Field, Model


class UserRegistration(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(min_length=3, max_length=30, regex=r"^[a-zA-Z0-9_]+$")
    email: str = Field()  # Email validation via native SIMD (63ns per email)
    age: int = Field(ge=13, le=150)
    password: str = Field(min_length=8)
```

Validation performance:

- 1.6M model validations/second (full model with all fields)
- 6.7M individual field validations/second
- 51.5M integer range checks/second (SIMD 4-wide)
- 63ns per email validation (SIMD)

### Form Validation

```python
from hyperdjango.forms import CharField, Form, IntegerField


class ContactForm(Form):
    name = CharField(max_length=100, required=True)
    email = CharField(max_length=200, required=True)
    message = CharField(widget="textarea", required=True)
    age = IntegerField(min_value=0, max_value=150, required=False)

    def clean(self, data):
        """Cross-field validation."""
        errors = {}
        if data.get("message") and len(data["message"]) < 10:
            errors["message"] = ["Message must be at least 10 characters"]
        return errors


form = ContactForm(data=request.json)
if form.is_valid():
    cleaned = form.cleaned_data
else:
    errors = form.errors  # {"name": ["This field is required"], ...}
```

### Request Body Size Limit

```python
app = HyperApp(
    "myapp",
    max_body_size=10 * 1024 * 1024,  # 10MB (default)
)
```

Requests exceeding the body size limit are rejected before the body is read.

---

## SQL Injection Prevention

All database queries use parameterized placeholders. User input is NEVER interpolated into SQL strings.

### Parameterized Queries (Safe)

```python
# ORM queries are always parameterized
users = await User.objects.filter(username=user_input).all()
# Generates: SELECT * FROM users WHERE username = $1
# With params: [user_input]

# Raw queries use $N placeholders
rows = await db.query(
    "SELECT * FROM products WHERE name ILIKE $1 AND price < $2",
    f"%{search_term}%",
    max_price,
)

# where_raw uses {idx} placeholders (converted to $N internally)
results = await Product.objects.where_raw(
    "(name ILIKE {idx} OR description ILIKE {idx})",
    f"%{search_term}%",
).all()
```

### What NOT to Do

```python
# DANGEROUS: string interpolation (NEVER do this)
# rows = await db.query(f"SELECT * FROM users WHERE name = '{name}'")

# DANGEROUS: format strings in SQL
# rows = await db.query("SELECT * FROM users WHERE name = '%s'" % name)
```

The pg.zig driver sends parameters separately from the SQL statement using the PostgreSQL binary protocol. Parameters are never parsed as SQL.

---

## XSS Prevention

### Template Auto-Escaping

The native Zig template engine auto-escapes all output by default:

```html
{# User input is automatically HTML-escaped #}
<p>{{ user.name }}</p>
{# If user.name = '
<script>
  alert("xss");
</script>
' #} {# Output:
<p>&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;</p>
#}
```

To disable escaping for trusted content:

```html
{# Only use for content you trust completely #} {% autoescape false %} {{
trusted_html_content }} {% endautoescape %} {# Or per-variable #} {{
trusted_content | safe }}
```

### JSON Response Escaping

`Response.json()` serializes data via the native SIMD JSON serializer, which properly escapes all string values:

```python
# Special characters are escaped in JSON output
return Response.json({"message": user_input})
# Produces valid JSON with escaped quotes, backslashes, etc.
```

### SIMD HTML Escaping

The native Zig `html_escape` function processes strings 1.7-3.4x faster than Python:

```python
from hyperdjango.native import html_escape

safe_html = html_escape(user_input)
# Escapes: & < > " '
```

---

## Password Security

### argon2id Hashing

All passwords are hashed with argon2id, the recommended algorithm for password hashing (RFC 9106). It is:

- Memory-hard: resistant to GPU/ASIC attacks
- Time-hard: configurable iteration count
- Side-channel resistant: the "id" variant

```python
from hyperdjango.auth import hash_password, needs_rehash, verify_password

# Hash (includes random salt)
hashed = hash_password("user-password")

# Verify (constant-time comparison)
is_valid = verify_password("user-password", hashed)

# Automatic rehashing when parameters are upgraded
if needs_rehash(hashed):
    new_hash = hash_password("user-password")
```

### Password Strength Validation

```python
from hyperdjango.auth.validators import validate_password

errors = validate_password("short")
# ["Password must be at least 8 characters"]

errors = validate_password("12345678")
# ["Password is entirely numeric"]

errors = validate_password("password123")
# ["Password is too common"]

errors = validate_password("Xk9#mP2$vL7!", user=user)
# [] (valid)
```

Built-in validators:

- Minimum length (default: 8 characters)
- Maximum length
- Numeric-only check
- Common password list (20,000+ passwords)
- User attribute similarity (username, email)

---

## Session Security

### Secure Session Configuration

```python
from hyperdjango.auth import SessionAuth
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables

store = DatabaseSessionStore(max_age=86400)  # 24 hours
await ensure_session_tables()  # the tables `hyper setup` also creates

app.use(SessionAuth.from_settings(store=store, cookie_name="session"))
```

Everything security-relevant is a setting, not an argument: the signing keys
are `SESSION_SIGNING_KEYS` (newest first) or `SECRET_KEY`, refused by name
outside DEBUG when missing or weak; `SESSION_COOKIE_SECURE` (default
`True`) keeps the cookie off plain HTTP; `SESSION_COOKIE_HTTPONLY` (default `True`) keeps it from JavaScript and
`SESSION_COOKIE_SAMESITE` (default `"Lax"`) keeps it off most cross-site
requests.

### Session Invalidation

A password change ends every other session the account holds, once the new hash has committed, and keeps the session that made the change under a new id:

```python
from hyperdjango.auth import KeptSession, change_password

await change_password(
    user, "new-password", keep_session=KeptSession(auth, request, response)
)
# Every other browser signed in to this account is signed out now;
# this one carries on with a re-issued cookie.
```

### Manual Session Invalidation

```python
# Invalidate all sessions for a specific user
await store.delete_user_sessions(user_id=user.id)
```

---

## Security Audit Logging

Track security-relevant events:

```python
from hyperdjango.security import SecurityEvent, SecurityLog

security_log = SecurityLog(app.db)  # hyper_security_log is created by hyper setup

# Log events
await security_log.log(
    SecurityEvent(
        event_type="login_success",
        user_id=user.id,
        ip_address=request.client_ip,
        details={"username": user.username},
    )
)

await security_log.log(
    SecurityEvent(
        event_type="login_failed",
        ip_address=request.client_ip,
        details={"username": attempted_username},
    )
)

# Query events
events = await security_log.get_events(
    event_type="login_failed",
    ip_address="192.168.1.100",
    since=utc_now() - timedelta(hours=1),
)

# User activity
activity = await security_log.get_user_events(user_id=user.id, limit=50)
```

Old events expire by the table's `Meta.retention` — `SECURITY_LOG_RETENTION_DAYS`
(90 by default), carried out by the platform's one [retention sweeper](retention.md)
(`add_retention_sweep(queue)` on a `JobQueue`, docs/jobs.md), or once, now, by
`await retention.expire(SecurityLogEntry)`.

### Event Types

| Event Type          | When Logged                   |
| ------------------- | ----------------------------- |
| `login_success`     | Successful authentication     |
| `login_failed`      | Failed authentication attempt |
| `logout`            | User logout                   |
| `password_changed`  | Password update               |
| `permission_denied` | Authorization failure         |
| `rate_limited`      | Rate limit exceeded           |
| `csrf_failed`       | CSRF token validation failure |

---

## Configuration Reference

A parameter left at `None` takes its setting, so most deployments configure
these through settings and pass nothing.

### SecurityHeadersMiddleware

| Parameter                    | Type                     | Default (setting)                                | Description                         |
| ---------------------------- | ------------------------ | ------------------------------------------------ | ----------------------------------- |
| `hsts`                       | `bool`                   | `False`                                          | Send HSTS with `hsts_max_age`       |
| `hsts_max_age`               | `int`                    | `31536000`                                       | HSTS max-age when `hsts=True`       |
| `csp`                        | `str \| dict[str, str]`  | `SECURE_CSP` (`{}`, none)                        | Content-Security-Policy             |
| `frame_options`              | `str`                    | `X_FRAME_OPTIONS` (`"DENY"`)                     | X-Frame-Options                     |
| `content_type_nosniff`       | `bool`                   | `SECURE_CONTENT_TYPE_NOSNIFF` (`True`)           | X-Content-Type-Options: nosniff     |
| `referrer_policy`            | `str`                    | `SECURE_REFERRER_POLICY` (`"same-origin"`)       | Referrer-Policy                     |
| `cross_origin_opener_policy` | `str`                    | `SECURE_CROSS_ORIGIN_OPENER_POLICY` (`"same-origin"`) | Cross-Origin-Opener-Policy     |
| `permissions_policy`         | `str`                    | `None`                                           | Permissions-Policy                  |
| `ssl_redirect`               | `bool`                   | `SECURE_SSL_REDIRECT`                            | Redirect plain HTTP to HTTPS        |
| `ssl_host`                   | `str`                    | `SECURE_SSL_HOST`                                | Host the redirect targets           |
| `proxy_ssl_header`           | `str`                    | `SECURE_PROXY_SSL_HEADER`                        | Header a trusted proxy marks HTTPS  |
| `redirect_exempt`            | `list[str]`              | `SECURE_REDIRECT_EXEMPT`                         | Path patterns never redirected      |

Without `hsts=True`, the HSTS max-age is `SECURE_HSTS_SECONDS` (`0`, no header).

### CSRFMiddleware

| Parameter          | Type             | Default (setting)                            | Description                                         |
| ------------------ | ---------------- | -------------------------------------------- | --------------------------------------------------- |
| `secret`           | `str`            | `CSRF_SECRET`, `SESSION_SECRET`, `SECRET_KEY` | Token signing key; a placeholder is refused        |
| `cookie_name`      | `str`            | `CSRF_COOKIE_NAME` (`"csrftoken"`)           | CSRF cookie name                                    |
| `header_name`      | `str`            | `CSRF_HEADER_NAME` (`"X-CSRFToken"`)         | Header an unsafe request echoes the token in        |
| `field_name`       | `str`            | `"_csrf_token"`                              | Form field an unsafe request echoes the token in    |
| `cookie_domain`    | `str`            | `CSRF_COOKIE_DOMAIN` (`""`)                  | Cookie Domain                                       |
| `cookie_path`      | `str`            | `CSRF_COOKIE_PATH` (`"/"`)                   | Cookie Path                                         |
| `cookie_age`       | `int`            | `CSRF_COOKIE_AGE_SECONDS` (`31449600`)       | Cookie Max-Age in seconds                           |
| `cookie_secure`    | `bool`           | `CSRF_COOKIE_SECURE` (`False`)               | Cookie Secure flag                                  |
| `cookie_httponly`  | `bool`           | `CSRF_COOKIE_HTTPONLY` (`True`)              | Cookie HttpOnly flag                                |
| `cookie_samesite`  | `str`            | `CSRF_COOKIE_SAMESITE` (`"Lax"`)             | Cookie SameSite                                     |
| `trusted_origins`  | `list[str]`      | `CSRF_TRUSTED_ORIGINS` (`[]`)                | Origins allowed on unsafe requests                  |
| `exempt_paths`     | `set[str]`       | empty                                        | Exact paths never checked                           |
| `exempt_prefixes`  | `set[str]`       | empty                                        | Path prefixes never checked (segment boundary)      |
| `session_cookies`  | `frozenset[str]` | empty                                        | Session cookies; key-only requests skip the check   |
| `ambient_only`     | `bool`           | `False`                                      | Check only requests carrying `session_cookies`      |

GET, HEAD and OPTIONS are never checked; the set is fixed, not a parameter.

### RateLimitMiddleware

| Parameter        | Type       | Default (setting)                     | Description                        |
| ---------------- | ---------- | ------------------------------------- | ---------------------------------- |
| `max_requests`   | `int`      | `RATE_LIMIT_REQUESTS` (`120`)         | Max requests per window            |
| `window_seconds` | `int`      | `RATE_LIMIT_WINDOW_SECONDS` (`60`)    | Window size in seconds             |
| `key_func`       | `callable` | `ip_key`                              | Function to extract rate limit key |
| `backend`        | backend    | `InMemoryRateLimitBackend()`          | Storage backend                    |
| `policy_name`    | `str`      | `"default"`                           | Name in the `RateLimit` headers    |

---

## Migration Notes for Django Users

### Key Differences

| Django                                      | HyperDjango                                             |
| ------------------------------------------- | ------------------------------------------------------- |
| `{% csrf_token %}` template tag             | `X-CSRFToken` header or the `_csrf_token` hidden field  |
| `django-cors-headers` package               | Built-in `CORSMiddleware`                               |
| `SECURE_HSTS_SECONDS` setting               | Same setting, or `SecurityHeadersMiddleware(hsts=True)` |
| `SECURE_CONTENT_TYPE_NOSNIFF` setting       | Same setting, or `content_type_nosniff=`                |
| `X_FRAME_OPTIONS` setting                   | Same setting, or `frame_options=`                       |
| `django-ratelimit` package                  | Built-in `RateLimitMiddleware`                          |
| PostgreSQL UNLOGGED table for rate limiting | Built-in                                                |
| `django.contrib.auth.hashers`               | `hyperdjango.auth.passwords` (argon2id only)            |
| Multiple password hashers                   | Single hasher (argon2id)                                |
| `settings.py` security config               | Same settings, or middleware constructor parameters     |

### What Stayed the Same

- CSRF protection concept (token verification on state-changing requests)
- Session-based authentication (server-side sessions, signed cookies)
- Parameterized queries for SQL injection prevention
- Auto-escaping in templates for XSS prevention
- Password hashing with automatic upgrade support
