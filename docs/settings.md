# Settings Reference

HyperDjango settings are configured via four sources, resolved in priority order (highest wins):

1. **`HYPERDJANGO_*` in Django `settings.py`** -- highest priority
2. **`HYPER_*` environment variables**
3. **`.env` file in project root** -- lowest priority
4. **Built-in defaults** -- fallback

All settings have sensible defaults. Only `SECRET_KEY` is required in production.
Every registered setting — type, default, range, and meaning — is listed in the
generated [complete reference](#complete-reference) at the end of this page.

**One environment spelling.** A platform setting is read from the environment
only as `HYPER_<NAME>`. The job engine's `JOBS_<KEY>` / `JOBS_WORKER_<FIELD>`
variables override keys of its `jobs.toml` file and nothing else; a bare
variable that names a platform setting (`JOB_ENGINE_DATABASE_URL`, `JOB_ENGINE_LOG_LEVEL`)
is refused on every jobs command, naming the `HYPER_` spelling to use
(`HYPER_JOB_ENGINE_DATABASE_URL`).

**"No limit" is `None`, and its one spelling in text is `none`.** A setting
whose "no limit" exists (a nullable setting: `QUERY_TIMEOUT_MS`,
`WS_PING_INTERVAL_SECONDS`, `ORG_API_KEY_MAX_LIFETIME_SECONDS` …) takes `None`
in Python and the literal `none` wherever the value is written as text — an
environment variable (`HYPER_QUERY_TIMEOUT_MS=none`), a site or command TOML
file (`default_timeout_seconds = "none"`), its environment override
(`JOBS_WORKER_DEFAULT_TIMEOUT_SECONDS=none`) and a command-line flag
(`--default-timeout-seconds none`). It applies wherever `None` is a declared
value that is not text (a text value's `None` is leaving it unsaid). `0` is
never a spelling of "none", and neither is an empty value: an unset shell
variable expands to empty, and a typo must not silently remove a limit, so
`HYPER_QUERY_TIMEOUT_MS=` is refused like any value that is not a number.

---

## Quick Start

```python
# settings.py (Django mode)
HYPERDJANGO_SECRET_KEY = "your-secret-key"
HYPERDJANGO_DEBUG = True
HYPERDJANGO_POOL_SIZE = 20
HYPERDJANGO_ALLOWED_HOSTS = ["example.com", "api.example.com"]
HYPERDJANGO_DATABASE_URL = "postgresql://user:pass@localhost/mydb"
```

```bash
# Or via environment variables
export HYPER_SECRET_KEY="your-secret-key"
export HYPER_DEBUG=true
export HYPER_POOL_SIZE=20
export HYPER_ALLOWED_HOSTS="example.com,api.example.com"
export HYPER_DATABASE_URL="postgresql://user:pass@localhost/mydb"
```

```bash
# Or via .env file in project root
SECRET_KEY=your-secret-key
DEBUG=true
POOL_SIZE=20
```

---

## Reading settings in code

`get_setting(name, default=None)` resolves a setting through the precedence
chain (Django override → `HYPER_<NAME>` env / `.env` → `DEFAULTS` → caller
default):

```python
from hyperdjango.conf import get_setting

pool_size = get_setting("POOL_SIZE")
```

### Requiring a setting (fail closed on defaults)

Security-critical settings — signing keys, credentials — must never run on an
auto-generated, empty, or too-weak default. `require_setting(name)` resolves
like `get_setting` but **raises `SettingNotConfigured`** unless the value is
safe to use — it rejects a value that was not explicitly provided (env /
`.env` / Django), one that is explicitly set but blank (`HYPER_X=""`), one
shorter than an optional `min_length`, or one a `validator` callback refuses.
An app that resolves it during import or startup then refuses to boot until it
is configured properly:

```python
from hyperdjango import HyperApp
from hyperdjango.conf import require_setting

# Refuses to start unless HYPER_SECRET_KEY (or a Django/.env value) is set to
# at least 32 characters — never signs with an ephemeral auto-generated key.
app = HyperApp(secret_key=require_setting("SECRET_KEY", min_length=32))
```

(An API-key model's `TokenConfig.keys` is not written this way: it is
`signing.api_key_signing_keys("<table>")`, derived from `API_KEY_SECRETS` or
`SECRET_KEY` and refused outside DEBUG when neither is set.)

`is_explicitly_set(name)` is the underlying predicate — `True` only when the
value came from the environment or Django, not from the built-in default:

```python
from hyperdjango.conf import is_explicitly_set

if not is_explicitly_set("SESSION_SIGNING_KEY"):
    logger.warning("Signing key is ephemeral — set it before production")
```

This is the opt-in, per-setting complement to marking a `SettingDefinition`
`required=True` (enforced by `validate_settings` at startup, and reported by `hyper doctor`):
`require_setting` fails at the point of use, for any **registered** setting an
app depends on.

> **The name must be registered.** `is_explicitly_set` — and therefore
> `require_setting` — only sees settings present in `SETTING_DEFINITIONS` (and
> `DEFAULTS`): env loading iterates `SETTING_DEFINITIONS` and the Django scan
> iterates `DEFAULTS`, so an unregistered app-custom name is invisible to both.
> `require_setting("MY_APP_SECRET")` raises **even with `HYPER_MY_APP_SECRET`
> exported**. Register the setting first with `register_setting` before
> requiring it.

### Declaring an application's own setting

`register_setting(SettingDefinition(...))` adds an application setting to
`SETTING_DEFINITIONS` and its default to `DEFAULTS`, then drops the resolution
caches, so `HYPER_<NAME>`, `.env` and `HYPERDJANGO_<NAME>` all reach
`get_setting` for it. An environment value is coerced to the declared type and
held to `min_value`/`max_value` like a platform setting's (out of range is
refused by name and the default used). Call it at import of the module that
owns the setting:

```python
from hyperdjango.conf import SettingDefinition, get_setting, register_setting

register_setting(
    SettingDefinition(
        name="MYAPP_EXPORT_BATCH",
        type=int,
        default=500,
        min_value=1,
        max_value=10_000,
        description="rows per export batch",
    )
)
batch = get_setting("MYAPP_EXPORT_BATCH")  # HYPER_MYAPP_EXPORT_BATCH=1000 → 1000
```

Registering an equal definition again is a no-op; a different definition
under a name already declared (the platform's or another application's) raises
`ValueError`.

---

## 1. Core

### SECRET_KEY

- **Type:** `str`
- **Default:** `""` (empty -- **required** in production)
- **Description:** Secret key used for session signing, CSRF tokens, and cryptographic signing. Must be set to a unique, unpredictable value in production. In debug mode, a random key is auto-generated with a warning.

```python
# settings.py
HYPERDJANGO_SECRET_KEY = "a-long-random-string-at-least-50-chars"
```

```bash
# Generate a secure key
python -c "import secrets; print(secrets.token_hex(32))"
```

- **Related:** `DEBUG`, `CSRF_COOKIE_*`, `SESSION_COOKIE_*`, `SECRET_KEY_FALLBACKS`

### SECRET_KEY_FALLBACKS

- **Type:** `list` | **Default:** `[]`
- **Description:** Previous `SECRET_KEY` values, newest first. `EncryptedField` decrypts a stored value under any of them (and `SECRET_KEY`) and encrypts only under `SECRET_KEY`, so rotating the key does not make stored secrets unreadable. After a rotation run `hyperdjango.fields.reencrypt_stored(Model, db=db)` for each model with an encrypted column, then drop the old key once `hyper doctor` (`security/encrypted_columns`) passes. See [Custom Fields](fields.md#12-encryptedfield).

---

### DEBUG

- **Type:** `bool`
- **Default:** `False`
- **Description:** Enable debug mode. When True, detailed error pages are shown, auto-generated SECRET_KEY is allowed, and extra logging is enabled. **Never enable in production.**

```python
# settings.py
HYPERDJANGO_DEBUG = True
```

```bash
# .env
HYPER_DEBUG=true
```

- **Related:** `SECRET_KEY`, `LOG_LEVEL`, `ALLOWED_HOSTS`

---

### ALLOWED_HOSTS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of hostnames/domains that the application is allowed to serve. When DEBUG is False and this list is empty, all requests will be rejected with a 400 error. Supports exact matches only (no wildcards).

```python
# settings.py
HYPERDJANGO_ALLOWED_HOSTS = ["example.com", "www.example.com", "api.example.com"]
```

```bash
# Environment (comma-separated)
HYPER_ALLOWED_HOSTS="example.com,www.example.com,api.example.com"
```

- **Related:** `DEBUG`, `SECURE_SSL_REDIRECT`

---

## 2. Database

### DATABASE_URL

- **Type:** `str`
- **Default:** `""`
- **Description:** PostgreSQL connection URL. HyperDjango uses pg.zig as its native PostgreSQL driver -- no other databases are supported.

A single resolver (`hyperdjango.conf.resolve_database_url()`) decides which database every component connects to, so you set **one** variable in whichever convention you prefer and the server, `get_db()`, the native driver, and every `hyper` CLI command (`setup`/`seed`/`migrate`/…) all agree. First non-empty wins:

1. `HyperApp(database=...)` constructor / Django `HYPERDJANGO_DATABASE_URL` — explicit override, beats every env var
2. `HYPER_DATABASE_URL` env var / `.env` — framework prefix
3. `DATABASE_URL` env var / `.env` — 12-factor / libpq URI
4. the libpq `PG*` set (`PGDATABASE` plus optional `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD`)

`get_setting("DATABASE_URL")` returns this resolved value, so any one of the forms below is sufficient on its own — you never need to set several to the same value.

```python
# settings.py
HYPERDJANGO_DATABASE_URL = "postgresql://user:password@localhost:5432/mydb"
```

```bash
# .env or environment — any ONE of these
DATABASE_URL=postgresql://user:password@db.example.com:5432/mydb?application_name=web
HYPER_DATABASE_URL=postgresql://user:password@localhost/mydb
PGDATABASE=mydb PGHOST=localhost PGUSER=myuser   # standard libpq PG* set
```

Every URL parameter the driver takes — TLS, Unix sockets, failover host lists,
Kerberos, password and service files — is on
[Connecting to PostgreSQL](connecting.md).

- **Related:** `POOL_SIZE`, `CONNECT_TIMEOUT_MS`, `QUERY_TIMEOUT_MS`

---

### POOL_SIZE

- **Type:** `int`
- **Default:** `0` (auto-tune: `THREAD_POOL_SIZE` + headroom + offload workers)
- **Min:** `0` | **Max:** `1024`
- **Description:** Connection pool size for pg.zig. Leave it at 0: the pool is then derived from the worker count the native server starts (one connection per worker thread, which pins one for life, + 8 headroom + the off-loop executor's slots, never below 32). An explicit value is used as given — below the worker count, statements fail with `Pool undersized` (SQLSTATE 53300), and `hyper doctor` fails on it. Keep the total across processes under PostgreSQL's `max_connections`; to shrink the pool, lower `THREAD_POOL_SIZE` and let the pool follow it.

```python
# settings.py -- a process whose pool is not the serving pool (a worker that
# runs no native HTTP server and few threads)
HYPERDJANGO_POOL_SIZE = 8
```

- **Related:** `POOL_MAX_QUERIES`, `POOL_MAX_LIFETIME_SECONDS`, `DATABASE_URL`, `DB_OFFLOAD_WORKERS`

---

### DB_OFFLOAD_WORKERS

- **Type:** `int`
- **Default:** `0` (auto: `min(cpu_count, 8)`)
- **Min:** `0` | **Max:** `128`
- **Description:** Maximum number of blocking DB round-trips that can run concurrently _off_ a multiplexing event loop. When a query is awaited on a loop that drives many connections (the shared WebSocket pool, and later the HTTP reactor), the synchronous native round-trip is offloaded to this bounded executor so it can't stall the loop's other connections; on a thread-per-request loop (ordinary HTTP handlers, tests, scripts) queries run inline and never touch it. The workers are folded into the connection-pool budget, so raising this also raises the auto-tuned pool size — keep the total under PostgreSQL `max_connections`. A pure-HTTP app never offloads, so the executor is never created.

```python
# settings.py -- WebSocket-heavy app doing DB work in socket handlers
HYPERDJANGO_DB_OFFLOAD_WORKERS = 16
```

- **Related:** `POOL_SIZE`, `THREAD_POOL_SIZE`, `WEBSOCKET_CONCURRENCY`

---

### POOL_MAX_QUERIES

- **Type:** `int`
- **Default:** `10000`
- **Min:** `1`; `none` (Python `None`) is no limit, and `0` is refused
- **Description:** Rotate connections after this many queries. Prevents long-lived connections from accumulating leaked resources (temp tables, prepared statements on the server, memory). Set it to `none` (`HYPER_POOL_MAX_QUERIES=none`) to disable query-count rotation. Applies to every connection alike: one coming back to the pool, and one a worker thread keeps for itself (replaced before that thread's next statement, while it is idle — never inside a transaction block).

```python
# settings.py
HYPERDJANGO_POOL_MAX_QUERIES = 50000  # longer-lived connections
```

- **Related:** `POOL_SIZE`, `POOL_MAX_LIFETIME_SECONDS`

---

### POOL_MAX_LIFETIME_SECONDS

- **Type:** `int`
- **Default:** `3600` (1 hour)
- **Min:** `1`; `none` (Python `None`) is no limit, and `0` is refused
- **Description:** Maximum connection age in seconds. Connections older than this are closed and replaced -- pooled ones when they come back, and the one a worker thread keeps for itself before that thread's next statement -- so after a switchover where the old primary stays up read-only, every connection reaches the new primary within this bound. A worker's own connection rotates only while idle, never inside a transaction block. (A connection the server dropped — a restart, a failover — is replaced at its next use by the idle check, not by this setting.) Set it to `none` (`HYPER_POOL_MAX_LIFETIME_SECONDS=none`) to disable age-based rotation.

```python
# settings.py
HYPERDJANGO_POOL_MAX_LIFETIME_SECONDS = 1800  # 30 minutes for aggressive rotation
```

- **Related:** `POOL_SIZE`, `POOL_MAX_QUERIES`

---

### CONNECT_TIMEOUT_MS

- **Type:** `int`
- **Default:** `10000` (10 seconds)
- **Min:** `100` | **Max:** `300000`
- **Description:** The whole budget of one connect, in milliseconds: name resolution, TCP, TLS or GSS negotiation, authentication and the `target_session_attrs` probe, and the retries within it. A host list shares it — each host gets an equal share of what is left, so with two hosts and 10 s a host that swallows packets holds the connect for 5 s before the next is tried. Size it as hosts × the slowest healthy handshake you accept ([Connecting → Sizing CONNECT_TIMEOUT_MS](connecting.md#sizing-connect_timeout_ms-for-a-host-list)). Not a query timeout (`QUERY_TIMEOUT_MS` is).

```python
# settings.py
HYPERDJANGO_CONNECT_TIMEOUT_MS = 5000  # one host on a local network
HYPERDJANGO_CONNECT_TIMEOUT_MS = 20000  # three hosts, cross-region
```

- **Related:** `QUERY_TIMEOUT_MS`, `DATABASE_URL`, `DB_POOL_ACQUIRE_TIMEOUT_MS`

---

### DB_POOL_ACQUIRE_TIMEOUT_MS

- **Type:** `int`
- **Default:** `10000` (10 seconds)
- **Min:** `1` | **Max:** `3600000`
- **Description:** How long a thread waits for a pooled connection another thread holds, in milliseconds. A budget of its own, separate from `CONNECT_TIMEOUT_MS`: the connect budget decides how soon a dead database host is noticed, this one how long a burst may queue for a connection. A wait that runs out raises an `OperationalError` with SQLSTATE `53300` whose message begins `PoolAcquireTimeout`. Closing a pool does not wait for this: every thread waiting in it is woken at the close and raises SQLSTATE `08003` with a message beginning `PoolClosed`. Pulled by the driver each time a pool is opened, like the `DB_TCP_*` settings.

```python
# settings.py
HYPERDJANGO_DB_POOL_ACQUIRE_TIMEOUT_MS = 30000  # queue bursts for up to 30 s
```

- **Related:** `CONNECT_TIMEOUT_MS`, `POOL_SIZE`

---

### QUERY_TIMEOUT_MS

- **Type:** `int | None`
- **Default:** `None` (unlimited)
- **Min:** `1`
- **Description:** PostgreSQL `statement_timeout` in milliseconds, set via startup params. Queries exceeding this duration are cancelled by the server. `None` (the default; `HYPER_QUERY_TIMEOUT_MS=none` in the environment) is no timeout -- the platform's one spelling of "no limit". Useful for preventing runaway queries in production.

```python
# settings.py
HYPERDJANGO_QUERY_TIMEOUT_MS = 30000  # 30 seconds -- kill long-running queries
```

- **Related:** `CONNECT_TIMEOUT_MS`, `DATABASE_URL`. To bound one transaction
  rather than every connection, use `db.transaction(statement_timeout_seconds=...)`
  (see `docs/transactions.md`, "Statement Timeouts").

---


## 3. Security

### SECURE_SSL_REDIRECT

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, all HTTP requests are redirected to HTTPS. Enable in production when your site is served exclusively over HTTPS. Make sure to set `SECURE_REDIRECT_EXEMPT` for paths that must remain accessible over HTTP (e.g., health check endpoints behind a load balancer).

```python
# settings.py -- production
HYPERDJANGO_SECURE_SSL_REDIRECT = True
```

- **Related:** `SECURE_SSL_HOST`, `SECURE_REDIRECT_EXEMPT`, `SECURE_PROXY_SSL_HEADER`

---

### SECURE_HSTS_SECONDS

- **Type:** `int`
- **Default:** `0` (disabled)
- **Min:** `0`
- **Description:** Sets the `Strict-Transport-Security` max-age header in seconds. Once enabled, browsers will refuse non-HTTPS connections for the specified duration. Start with a small value (e.g., 3600) and increase to 31536000 (1 year) once verified.

```python
# settings.py -- production rollout
HYPERDJANGO_SECURE_HSTS_SECONDS = 3600  # 1 hour (testing)
HYPERDJANGO_SECURE_HSTS_SECONDS = 31536000  # 1 year (production)
```

- **Related:** `SECURE_HSTS_INCLUDE_SUBDOMAINS`, `SECURE_HSTS_PRELOAD`, `SECURE_SSL_REDIRECT`

---

### SECURE_HSTS_INCLUDE_SUBDOMAINS

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, adds `includeSubDomains` to the HSTS header, enforcing HTTPS on all subdomains. Only enable when all subdomains support HTTPS.

```python
# settings.py
HYPERDJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS = True
```

- **Related:** `SECURE_HSTS_SECONDS`, `SECURE_HSTS_PRELOAD`

---

### SECURE_HSTS_PRELOAD

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, adds the `preload` directive to the HSTS header. This signals to browser vendors that the site should be included in the HSTS preload list (hardcoded HTTPS in browsers). Requires `SECURE_HSTS_SECONDS >= 31536000` and `SECURE_HSTS_INCLUDE_SUBDOMAINS = True`.

```python
# settings.py -- only after full HTTPS verification
HYPERDJANGO_SECURE_HSTS_PRELOAD = True
```

- **Related:** `SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS`

---

### SECURE_CONTENT_TYPE_NOSNIFF

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, sends the `X-Content-Type-Options: nosniff` header, preventing browsers from MIME-type sniffing. Should almost always be True.

```python
# settings.py
HYPERDJANGO_SECURE_CONTENT_TYPE_NOSNIFF = True  # default, keep enabled
```

- **Related:** `SECURE_REFERRER_POLICY`, `X_FRAME_OPTIONS`

---

### SECURE_REFERRER_POLICY

- **Type:** `str`
- **Default:** `"same-origin"`
- **Choices:** `no-referrer`, `no-referrer-when-downgrade`, `origin`, `origin-when-cross-origin`, `same-origin`, `strict-origin`, `strict-origin-when-cross-origin`, `unsafe-url`
- **Description:** Sets the `Referrer-Policy` header. Controls how much referrer information is included with requests. `same-origin` sends the full URL only for same-origin requests. `strict-origin-when-cross-origin` is a good alternative for sites with cross-origin links.

```python
# settings.py
HYPERDJANGO_SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
```

- **Related:** `SECURE_CONTENT_TYPE_NOSNIFF`, `SECURE_CROSS_ORIGIN_OPENER_POLICY`

---

### SECURE_PROXY_SSL_HEADER

- **Type:** `str`
- **Default:** `""` (disabled)
- **Description:** Header name indicating HTTPS behind a reverse proxy. When set, the application trusts this header to determine if the request was made over HTTPS. Common value is `"X-Forwarded-Proto"`. Only set this if you control the proxy and it strips/sets this header.

```python
# settings.py -- behind nginx/ALB
HYPERDJANGO_SECURE_PROXY_SSL_HEADER = "X-Forwarded-Proto"
```

- **Related:** `SECURE_SSL_REDIRECT`, `USE_X_FORWARDED_HOST`, `USE_X_FORWARDED_PORT`

---

### SECURE_REDIRECT_EXEMPT

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of regex patterns for URL paths that are exempt from SSL redirect. Useful for health check endpoints that need to remain accessible over HTTP behind a load balancer.

```python
# settings.py
HYPERDJANGO_SECURE_REDIRECT_EXEMPT = [
    r"^healthz$",
    r"^readyz$",
    r"^\.well-known/",
]
```

- **Related:** `SECURE_SSL_REDIRECT`, `SECURE_SSL_HOST`

---

### SECURE_SSL_HOST

- **Type:** `str`
- **Default:** `""` (same host)
- **Description:** Host to redirect SSL requests to. When empty, redirects preserve the original host. Set this only if HTTPS is served on a different hostname than HTTP.

```python
# settings.py
HYPERDJANGO_SECURE_SSL_HOST = "secure.example.com"
```

- **Related:** `SECURE_SSL_REDIRECT`, `SECURE_REDIRECT_EXEMPT`

---

### SECURE_CROSS_ORIGIN_OPENER_POLICY

- **Type:** `str`
- **Default:** `"same-origin"`
- **Choices:** `same-origin`, `same-origin-allow-popups`, `unsafe-none`
- **Description:** Sets the `Cross-Origin-Opener-Policy` header. `same-origin` prevents cross-origin documents from opening/accessing this window. `same-origin-allow-popups` allows popups opened by this page. `unsafe-none` disables the protection.

```python
# settings.py -- if using OAuth popups
HYPERDJANGO_SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin-allow-popups"
```

- **Related:** `SECURE_REFERRER_POLICY`, `SECURE_CSP`

---

### SECURE_CSP

- **Type:** `dict`
- **Default:** `{}` (no CSP header)
- **Description:** Content Security Policy directives as a dictionary. When non-empty, a `Content-Security-Policy` header is generated from these directives. Keys are CSP directive names, values are the directive values.

```python
# settings.py
HYPERDJANGO_SECURE_CSP = {
    "default-src": "'self'",
    "script-src": "'self' 'unsafe-inline' https://cdn.example.com",
    "style-src": "'self' 'unsafe-inline'",
    "img-src": "'self' data: https:",
    "font-src": "'self' https://fonts.gstatic.com",
    "connect-src": "'self' https://api.example.com",
}
```

- **Related:** `SECURE_CONTENT_TYPE_NOSNIFF`, `X_FRAME_OPTIONS`

---

### X_FRAME_OPTIONS

- **Type:** `str`
- **Default:** `"DENY"`
- **Choices:** `DENY`, `SAMEORIGIN`, `""`
- **Description:** Sets the `X-Frame-Options` header. `DENY` prevents all framing. `SAMEORIGIN` allows framing by the same origin. Empty string disables the header (use CSP `frame-ancestors` instead for modern browsers).

```python
# settings.py -- allow same-origin iframes
HYPERDJANGO_X_FRAME_OPTIONS = "SAMEORIGIN"
```

- **Related:** `SECURE_CSP`, `SECURE_CONTENT_TYPE_NOSNIFF`

---

## 4. CSRF

### CSRF_COOKIE_SECURE

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, the CSRF cookie is only sent over HTTPS. Enable in production when serving exclusively over HTTPS.

```python
# settings.py -- production
HYPERDJANGO_CSRF_COOKIE_SECURE = True
```

- **Related:** `CSRF_COOKIE_HTTPONLY`, `CSRF_COOKIE_SAMESITE`, `SESSION_COOKIE_SECURE`

---

### CSRF_COOKIE_HTTPONLY

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, the CSRF cookie is not accessible via JavaScript (`document.cookie`). The CSRF token is instead submitted via a hidden form field or the `X-CSRFToken` header.

```python
# settings.py
HYPERDJANGO_CSRF_COOKIE_HTTPONLY = True  # default, keep enabled
```

- **Related:** `CSRF_COOKIE_SECURE`, `CSRF_HEADER_NAME`

---

### CSRF_COOKIE_SAMESITE

- **Type:** `str`
- **Default:** `"Lax"`
- **Choices:** `Strict`, `Lax`, `None`
- **Description:** SameSite attribute for the CSRF cookie. `Lax` sends the cookie on top-level navigations and same-site requests. `Strict` only sends on same-site requests. `None` sends on all requests (requires `CSRF_COOKIE_SECURE = True`).

```python
# settings.py
HYPERDJANGO_CSRF_COOKIE_SAMESITE = "Strict"  # maximum protection
```

- **Related:** `CSRF_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`

---

### CSRF_TRUSTED_ORIGINS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of trusted origins for CSRF validation. Requests from these origins are allowed to make cross-origin POST/PUT/PATCH/DELETE requests. Include the scheme (https://).

```python
# settings.py
HYPERDJANGO_CSRF_TRUSTED_ORIGINS = [
    "https://admin.example.com",
    "https://app.example.com",
]
```

- **Related:** `CSRF_COOKIE_SECURE`, `CSRF_HEADER_NAME`

---

### CSRF_COOKIE_DOMAIN

- **Type:** `str`
- **Default:** `""` (current domain only)
- **Description:** Domain for the CSRF cookie. When empty, the cookie is scoped to the current domain. Set to a parent domain (e.g., `.example.com`) to share the CSRF cookie across subdomains.

```python
# settings.py -- share across subdomains
HYPERDJANGO_CSRF_COOKIE_DOMAIN = ".example.com"
```

- **Related:** `CSRF_COOKIE_PATH`, `SESSION_COOKIE_DOMAIN`

---

### CSRF_COOKIE_NAME

- **Type:** `str`
- **Default:** `"csrftoken"`
- **Description:** Name of the CSRF cookie. Change if you need to avoid conflicts with other applications running on the same domain.

```python
# settings.py
HYPERDJANGO_CSRF_COOKIE_NAME = "myapp_csrf"
```

- **Related:** `CSRF_HEADER_NAME`, `CSRF_COOKIE_PATH`

---

### CSRF_COOKIE_PATH

- **Type:** `str`
- **Default:** `"/"`
- **Description:** URL path for the CSRF cookie. The cookie is only sent for requests matching this path prefix.

```python
# settings.py
HYPERDJANGO_CSRF_COOKIE_PATH = "/"  # default, available site-wide
```

- **Related:** `CSRF_COOKIE_DOMAIN`, `CSRF_COOKIE_NAME`

---

### CSRF_COOKIE_AGE_SECONDS

- **Type:** `int`
- **Default:** `31449600` (approximately 1 year)
- **Min:** `0`
- **Description:** Maximum age of the CSRF cookie in seconds. The cookie is renewed on each request that includes it.

```python
# settings.py
HYPERDJANGO_CSRF_COOKIE_AGE_SECONDS = 86400  # 1 day -- shorter for higher security
```

- **Related:** `CSRF_COOKIE_NAME`, `SESSION_COOKIE_AGE_SECONDS`

---

### CSRF_HEADER_NAME

- **Type:** `str`
- **Default:** `"X-CSRFToken"`
- **Description:** HTTP header name for submitting the CSRF token. JavaScript clients send the token via this header instead of a form field.

```python
# settings.py
HYPERDJANGO_CSRF_HEADER_NAME = "X-CSRFToken"  # default
```

```javascript
// JavaScript client
fetch("/api/data", {
  method: "POST",
  headers: {
    "X-CSRFToken": getCookie("csrftoken"),
    "Content-Type": "application/json",
  },
  body: JSON.stringify(data),
});
```

- **Related:** `CSRF_COOKIE_NAME`, `CSRF_COOKIE_HTTPONLY`

---

### CSRF_SECRET

- **Type:** `str`
- **Default:** a random per-process value (`secrets.token_urlsafe(32)`)
- **Description:** Signing secret used by CSRFMiddleware to generate and verify CSRF tokens. When left unset it is auto-generated as a fresh random value each time the process starts — usable for local development, but it does **not** persist across restarts and is not shared across processes, so every restart/instance invalidates existing tokens. **Must be set explicitly in production** via `HYPER_CSRF_SECRET` (or `HYPERDJANGO_CSRF_SECRET` in Django settings).

```python
# settings.py (production)
HYPERDJANGO_CSRF_SECRET = "a-long-random-secret-for-csrf"
```

```bash
# Environment (recommended for production)
export HYPER_CSRF_SECRET="a-long-random-secret-for-csrf"
```

- **Related:** `CSRF_COOKIE_NAME`, `SECRET_KEY`, `SESSION_SECRET`

---

## 5. Sessions

### SESSION_COOKIE_AGE_SECONDS

- **Type:** `int`
- **Default:** `1209600` (2 weeks)
- **Min:** `0`
- **Description:** Session cookie maximum age in seconds. After this duration, the session expires and the user must re-authenticate.

```python
# settings.py
HYPERDJANGO_SESSION_COOKIE_AGE_SECONDS = 86400  # 1 day
HYPERDJANGO_SESSION_COOKIE_AGE_SECONDS = 604800  # 1 week
HYPERDJANGO_SESSION_COOKIE_AGE_SECONDS = 2592000  # 30 days
```

- **Related:** `SESSION_EXPIRE_AT_BROWSER_CLOSE`, `SESSION_COOKIE_SECURE`

---

### SESSION_COOKIE_SECURE

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, the session cookie carries `Secure` and is only sent over HTTPS. It is the one authority for that flag: every `SessionAuth` reads it, and none takes an argument that overrides it. Turn it off only for a development server reached over plain HTTP.

```python
# settings.py -- a development server on plain HTTP
HYPERDJANGO_SESSION_COOKIE_SECURE = False
```

- **Related:** `SESSION_COOKIE_HTTPONLY`, `SESSION_COOKIE_SAMESITE`, `CSRF_COOKIE_SECURE`

---

### SESSION_COOKIE_HTTPONLY

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, the session cookie is not accessible via JavaScript. Should always be True to prevent XSS attacks from stealing session tokens.

```python
# settings.py
HYPERDJANGO_SESSION_COOKIE_HTTPONLY = True  # default, never disable
```

- **Related:** `SESSION_COOKIE_SECURE`, `SESSION_COOKIE_SAMESITE`

---

### SESSION_COOKIE_SAMESITE

- **Type:** `str`
- **Default:** `"Lax"`
- **Choices:** `Strict`, `Lax`, `None`
- **Description:** SameSite attribute for the session cookie. Same semantics as CSRF_COOKIE_SAMESITE.

```python
# settings.py
HYPERDJANGO_SESSION_COOKIE_SAMESITE = "Lax"  # default
```

- **Related:** `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SAMESITE`

---

### SESSION_COOKIE_NAME

- **Type:** `str`
- **Default:** `"sessionid"`
- **Description:** Name of the session cookie. Change to avoid conflicts with other applications on the same domain.

```python
# settings.py
HYPERDJANGO_SESSION_COOKIE_NAME = "myapp_session"
```

- **Related:** `SESSION_COOKIE_DOMAIN`, `SESSION_COOKIE_PATH`

---

### SESSION_COOKIE_DOMAIN

- **Type:** `str`
- **Default:** `""` (current domain only)
- **Description:** Domain for the session cookie. Set to a parent domain to share sessions across subdomains.

```python
# settings.py -- share sessions across subdomains
HYPERDJANGO_SESSION_COOKIE_DOMAIN = ".example.com"
```

- **Related:** `SESSION_COOKIE_NAME`, `CSRF_COOKIE_DOMAIN`

---

### SESSION_COOKIE_PATH

- **Type:** `str`
- **Default:** `"/"`
- **Description:** URL path for the session cookie.

```python
# settings.py
HYPERDJANGO_SESSION_COOKIE_PATH = "/"  # default
```

- **Related:** `SESSION_COOKIE_DOMAIN`, `SESSION_COOKIE_NAME`

---

### SESSION_EXPIRE_AT_BROWSER_CLOSE

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, the session cookie is a "session cookie" that expires when the browser is closed. Overrides `SESSION_COOKIE_AGE_SECONDS` behavior.

```python
# settings.py -- banking/sensitive applications
HYPERDJANGO_SESSION_EXPIRE_AT_BROWSER_CLOSE = True
```

- **Related:** `SESSION_COOKIE_AGE_SECONDS`, `SESSION_SAVE_EVERY_REQUEST`

---

### SESSION_SAVE_EVERY_REQUEST

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, the session is saved to the database on every request, not just when the session data has been modified. This keeps session expiry sliding forward with each request. Increases database writes but ensures active sessions stay alive.

```python
# settings.py
HYPERDJANGO_SESSION_SAVE_EVERY_REQUEST = True
```

- **Related:** `SESSION_COOKIE_AGE_SECONDS`, `SESSION_EXPIRE_AT_BROWSER_CLOSE`

---

### SESSION_SECRET

- **Type:** `str`
- **Default:** a random per-process value (`secrets.token_urlsafe(32)`)
- **Description:** Secret used by SessionAuth for session cookie signing. When left unset it is auto-generated as a fresh random value each time the process starts — fine for local development, but it does **not** persist across restarts and is not shared across processes, so every restart/instance invalidates existing sessions. **Must be set explicitly in production** via `HYPER_SESSION_SECRET` (or `HYPERDJANGO_SESSION_SECRET` in Django settings).

```bash
# Environment (recommended for production)
export HYPER_SESSION_SECRET="a-long-random-secret-for-sessions"
```

- **Related:** `SESSION_SIGNING_KEY`, `SESSION_COOKIE_AGE_SECONDS`, `SECRET_KEY`

---

### SESSION_SIGNING_KEY

- **Type:** `str`
- **Default:** a random per-process value (`secrets.token_urlsafe(32)`)
- **Description:** Key used by TokenEngine for signed session cookies with key rotation support. When left unset it is auto-generated as a fresh random value each time the process starts — fine for local development, but it does **not** persist across restarts and is not shared across processes. **Must be set explicitly in production** via `HYPER_SESSION_SIGNING_KEY` (or `HYPERDJANGO_SESSION_SIGNING_KEY` in Django settings).

```bash
# Environment (recommended for production)
export HYPER_SESSION_SIGNING_KEY="a-long-random-key-for-token-signing"
```

- **Related:** `SESSION_SECRET`, `SESSION_COOKIE_AGE_SECONDS`

---

## 6. Authentication

### LOGIN_URL

- **Type:** `str`
- **Default:** `"/login/"`
- **Description:** URL to redirect unauthenticated users to when they access a view that requires authentication.

```python
# settings.py
HYPERDJANGO_LOGIN_URL = "/accounts/login/"
```

- **Related:** `LOGIN_REDIRECT_URL`, `LOGOUT_REDIRECT_URL`

---

### LOGIN_REDIRECT_URL

- **Type:** `str`
- **Default:** `"/"`
- **Description:** URL to redirect to after a successful login, when no `next` parameter is provided.

```python
# settings.py
HYPERDJANGO_LOGIN_REDIRECT_URL = "/dashboard/"
```

- **Related:** `LOGIN_URL`, `LOGOUT_REDIRECT_URL`

---

### LOGOUT_REDIRECT_URL

- **Type:** `str`
- **Default:** `"/"`
- **Description:** URL to redirect to after logout.

```python
# settings.py
HYPERDJANGO_LOGOUT_REDIRECT_URL = "/goodbye/"
```

- **Related:** `LOGIN_URL`, `LOGIN_REDIRECT_URL`

---

### PASSWORD_RESET_TIMEOUT_SECONDS

- **Type:** `int`
- **Default:** `259200` (3 days)
- **Min:** `1`
- **Description:** Duration in seconds that a password reset token remains valid. After this time, the token expires and the user must request a new one.

```python
# settings.py
HYPERDJANGO_PASSWORD_RESET_TIMEOUT_SECONDS = 86400  # 1 day -- more secure
```

- **Related:** `PASSWORD_MIN_LENGTH`, `PASSWORD_HASHER`

---

### PASSWORD_MIN_LENGTH

- **Type:** `int`
- **Default:** `8`
- **Min:** `1` | **Max:** `128`
- **Description:** Minimum password length enforced during user registration and password changes.

```python
# settings.py
HYPERDJANGO_PASSWORD_MIN_LENGTH = 12  # stricter for enterprise
```

- **Related:** `PASSWORD_HASHER`, `AUTH_PASSWORD_VALIDATORS`

---

### PASSWORD_HASHER

- **Type:** `str`
- **Default:** `"argon2id"`
- **Choices:** `argon2id`
- **Description:** Password hashing algorithm. Only `argon2id` is supported -- it is the current best practice for password hashing (winner of the Password Hashing Competition). No weaker algorithms (bcrypt, pbkdf2, scrypt) are available.

```python
# settings.py
HYPERDJANGO_PASSWORD_HASHER = "argon2id"  # only valid option
```

- **Related:** `PASSWORD_MIN_LENGTH`, `AUTH_PASSWORD_VALIDATORS`

---

### AUTH_PASSWORD_VALIDATORS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of password validator class paths. Each validator is called during password changes and registration to enforce password strength rules.

```python
# settings.py
HYPERDJANGO_AUTH_PASSWORD_VALIDATORS = [
    "hyperdjango.auth.validators.MinLengthValidator",
    "hyperdjango.auth.validators.NumericValidator",
    "hyperdjango.auth.validators.CommonPasswordValidator",
    "hyperdjango.auth.validators.UserAttributeSimilarityValidator",
]
```

- **Related:** `PASSWORD_MIN_LENGTH`, `PASSWORD_HASHER`

---

### ADMIN_SECRET

- **Type:** `str`
- **Default:** a random per-process value (`secrets.token_urlsafe(32)`)
- **Description:** Secret used by HyperAdmin for the admin panel login and session management. When left unset it is auto-generated as a fresh random value each time the process starts — fine for local development, but it does **not** persist across restarts and is not shared across processes. **Must be set explicitly in production** via `HYPER_ADMIN_SECRET` (or `HYPERDJANGO_ADMIN_SECRET` in Django settings).

```bash
# Environment (recommended for production)
export HYPER_ADMIN_SECRET="a-long-random-secret-for-admin"
```

- **Related:** `SESSION_SECRET`, `SECRET_KEY`

---

### SEED_PASSWORD

- **Type:** `str`
- **Default:** `""` (empty — generates random password and prints to stdout)
- **Description:** Global seed password for service seed files. When set, all calls to `seed_password(username)` return this value instead of generating a random password. Useful for CI/CD and E2E testing where you need predictable credentials.

```bash
# Environment — all seed users get this password
export HYPER_SEED_PASSWORD="my-test-password"
```

**Resolution order** (first non-empty wins):

1. `HYPER_SEED_PASSWORD_<USERNAME>` — per-user override (e.g., `HYPER_SEED_PASSWORD_DEMO`)
2. `HYPER_SEED_PASSWORD` — global override
3. Random — `secrets.token_urlsafe(16)`, printed to stdout

```python
from hyperdjango.auth.seed_utils import seed_password

password = seed_password("demo")  # resolves via settings, generates random if unset
```

- **Related:** `ADMIN_PASSWORD`

---

### ADMIN_PASSWORD

- **Type:** `str`
- **Default:** `""` (empty — generates random password and prints to stdout)
- **Description:** Password for the admin panel user created by `ensure_admin_user()`. When set, the admin user gets this password. When empty, a random password is generated and printed to stdout on first setup.

```bash
# Environment — admin panel login password
export HYPER_ADMIN_PASSWORD="my-admin-password"
```

```python
from hyperdjango.auth.permissions import PermissionChecker

checker = PermissionChecker(db)
admin = await checker.ensure_admin_user()  # resolves ADMIN_PASSWORD via get_setting()
```

The admin user is automatically assigned to the "staff" and "superuser" RBAC groups. This is idempotent — calling `ensure_admin_user()` multiple times is safe.

- **Related:** `SEED_PASSWORD`, `ADMIN_SECRET`

---

## 7. Email

### EMAIL_BACKEND

- **Type:** `str`
- **Default:** `"smtp"`
- **Choices:** `smtp`, `console`, `memory`
- **Description:** Email sending backend. `smtp` sends real emails via SMTP. `console` prints emails to stdout (development). `memory` stores emails in memory for testing.

```python
# settings.py -- development
HYPERDJANGO_EMAIL_BACKEND = "console"

# settings.py -- testing
HYPERDJANGO_EMAIL_BACKEND = "memory"

# settings.py -- production
HYPERDJANGO_EMAIL_BACKEND = "smtp"
```

`console` and `memory` report success without delivering anything. With `DEBUG`
off, the `deployment` system check raises `deployment.E002` (error) and
`hyper doctor --category config` reports the `email_backend` check as a warning,
so a production deploy left on a development backend is not silent. The same
pair flags `smtp` with an empty `EMAIL_HOST` (`deployment.E003`).

- **Related:** `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`

---

### EMAIL_HOST

- **Type:** `str`
- **Default:** `"localhost"`
- **Description:** SMTP server hostname.

```python
# settings.py
HYPERDJANGO_EMAIL_HOST = "smtp.sendgrid.net"
HYPERDJANGO_EMAIL_HOST = "smtp.gmail.com"
HYPERDJANGO_EMAIL_HOST = "email-smtp.us-east-1.amazonaws.com"  # AWS SES
```

- **Related:** `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`

---

### EMAIL_PORT

- **Type:** `int`
- **Default:** `25`
- **Min:** `1` | **Max:** `65535`
- **Description:** SMTP server port. Common values: 25 (unencrypted), 465 (implicit TLS), 587 (STARTTLS).

```python
# settings.py
HYPERDJANGO_EMAIL_PORT = 587  # STARTTLS (most common for modern providers)
HYPERDJANGO_EMAIL_PORT = 465  # implicit TLS/SSL
```

- **Related:** `EMAIL_HOST`, `EMAIL_USE_TLS`, `EMAIL_USE_SSL`

---

### EMAIL_HOST_USER

- **Type:** `str`
- **Default:** `""`
- **Description:** Username for SMTP authentication. Leave empty if your SMTP server does not require authentication.

```python
# settings.py
HYPERDJANGO_EMAIL_HOST_USER = "apikey"  # SendGrid
```

```bash
# .env -- keep credentials out of code
HYPER_EMAIL_HOST_USER=apikey
```

- **Related:** `EMAIL_HOST_PASSWORD`, `EMAIL_HOST`

---

### EMAIL_HOST_PASSWORD

- **Type:** `str`
- **Default:** `""`
- **Description:** Password for SMTP authentication. **Never commit this to version control.** Use environment variables or `.env` file.

```bash
# .env
HYPER_EMAIL_HOST_PASSWORD=SG.xxxxxxxxxxxxxxxxxxxxx
```

- **Related:** `EMAIL_HOST_USER`, `EMAIL_HOST`

---

### EMAIL_USE_TLS

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, use STARTTLS for the SMTP connection. The connection starts unencrypted and upgrades to TLS. Typically used with port 587. Mutually exclusive with `EMAIL_USE_SSL`.

```python
# settings.py
HYPERDJANGO_EMAIL_USE_TLS = True
HYPERDJANGO_EMAIL_PORT = 587
```

- **Related:** `EMAIL_USE_SSL`, `EMAIL_PORT`

---

### EMAIL_USE_SSL

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, use implicit TLS/SSL for the SMTP connection. The connection is encrypted from the start. Typically used with port 465. Mutually exclusive with `EMAIL_USE_TLS`.

```python
# settings.py
HYPERDJANGO_EMAIL_USE_SSL = True
HYPERDJANGO_EMAIL_PORT = 465
```

- **Related:** `EMAIL_USE_TLS`, `EMAIL_PORT`, `EMAIL_SSL_CERTFILE`

---

### EMAIL_SUBJECT_PREFIX

- **Type:** `str`
- **Default:** `"[HyperDjango] "`
- **Description:** String prepended to the subject of all outgoing emails sent by the framework (error notifications, etc.).

```python
# settings.py
HYPERDJANGO_EMAIL_SUBJECT_PREFIX = "[MyApp] "
```

- **Related:** `DEFAULT_FROM_EMAIL`, `SERVER_EMAIL`

---

### EMAIL_TIMEOUT_SECONDS

- **Type:** `int`
- **Default:** `30` (seconds)
- **Min:** `1` | **Max:** `300`
- **Description:** Timeout in seconds for SMTP connection establishment and operations.

```python
# settings.py
HYPERDJANGO_EMAIL_TIMEOUT_SECONDS = 10  # aggressive timeout for fast-failing
```

- **Related:** `EMAIL_HOST`, `EMAIL_BACKEND`

---

### EMAIL_SSL_CERTFILE

- **Type:** `str`
- **Default:** `""`
- **Description:** Path to a PEM-formatted SSL certificate file for client authentication with the SMTP server. Most SMTP providers do not require this.

```python
# settings.py
HYPERDJANGO_EMAIL_SSL_CERTFILE = "/etc/ssl/certs/smtp-client.pem"
```

- **Related:** `EMAIL_SSL_KEYFILE`, `EMAIL_USE_SSL`

---

### EMAIL_SSL_KEYFILE

- **Type:** `str`
- **Default:** `""`
- **Description:** Path to a PEM-formatted SSL private key file for client authentication with the SMTP server.

```python
# settings.py
HYPERDJANGO_EMAIL_SSL_KEYFILE = "/etc/ssl/private/smtp-client-key.pem"
```

- **Related:** `EMAIL_SSL_CERTFILE`, `EMAIL_USE_SSL`

---

### DEFAULT_FROM_EMAIL

- **Type:** `str`
- **Default:** `"webmaster@localhost"`
- **Description:** Default `From:` email address for outgoing emails sent to users (password resets, notifications, etc.).

```python
# settings.py
HYPERDJANGO_DEFAULT_FROM_EMAIL = "noreply@example.com"
HYPERDJANGO_DEFAULT_FROM_EMAIL = "My App <noreply@example.com>"
```

- **Related:** `SERVER_EMAIL`, `EMAIL_SUBJECT_PREFIX`

---

### SERVER_EMAIL

- **Type:** `str`
- **Default:** `"root@localhost"`
- **Description:** Email address used as the `From:` address for error notification emails sent to `ADMINS` and `MANAGERS`.

```python
# settings.py
HYPERDJANGO_SERVER_EMAIL = "errors@example.com"
```

- **Related:** `DEFAULT_FROM_EMAIL`, `ADMINS`, `MANAGERS`

---

## 8. Cache

### CACHE_BACKEND

- **Type:** `str`
- **Default:** `"memory"`
- **Choices:** `memory`, `database`
- **Description:** Cache backend type. `memory` uses an in-process LRU cache (fast, not shared across processes). `database` uses a PostgreSQL UNLOGGED table (shared across processes, survives restarts). PostgreSQL UNLOGGED tables provide fast shared caching for most workloads.

```python
# settings.py -- single process
HYPERDJANGO_CACHE_BACKEND = "memory"

# settings.py -- multi-process deployment
HYPERDJANGO_CACHE_BACKEND = "database"
```

- **Related:** `CACHE_TTL_SECONDS`, `CACHE_MAX_BYTES`, `CACHE_KEY_PREFIX`

---

### CACHE_TTL_SECONDS

- **Type:** `int`
- **Default:** `300` (5 minutes)
- **Min:** `0`
- **Description:** Default time-to-live for cache entries in seconds. Individual cache operations can override this value.

```python
# settings.py
HYPERDJANGO_CACHE_TTL_SECONDS = 60  # 1 minute for frequently changing data
HYPERDJANGO_CACHE_TTL_SECONDS = 3600  # 1 hour for relatively static data
```

- **Related:** `CACHE_BACKEND`, `CACHE_MAX_BYTES`

---

### CACHE_MAX_BYTES

- **Type:** `int`
- **Default:** `268435456` (256 MB)
- **Min:** `0`
- **Description:** Maximum total cache size in bytes. When the cache exceeds this size, least-recently-used entries are evicted.

```python
# settings.py
HYPERDJANGO_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512 MB
HYPERDJANGO_CACHE_MAX_BYTES = 64 * 1024 * 1024  # 64 MB for memory-constrained envs
```

- **Related:** `CACHE_BACKEND`, `CACHE_TTL_SECONDS`

---

### CACHE_KEY_PREFIX

- **Type:** `str`
- **Default:** `""`
- **Description:** Prefix prepended to all cache keys. Useful for namespacing when multiple applications share the same database cache table.

```python
# settings.py
HYPERDJANGO_CACHE_KEY_PREFIX = "myapp"
```

- **Related:** `CACHE_VERSION`, `CACHE_BACKEND`

---

### CACHE_VERSION

- **Type:** `int`
- **Default:** `1`
- **Min:** `1`
- **Description:** Default cache version number. Increment to invalidate all cache entries after a deployment that changes cached data structures.

```python
# settings.py
HYPERDJANGO_CACHE_VERSION = 2  # bump after schema change
```

- **Related:** `CACHE_KEY_PREFIX`, `CACHE_BACKEND`

---

## 9. Static Files and Media

### STATIC_URL

- **Type:** `str`
- **Default:** `"/static/"`
- **Description:** URL prefix for static files (CSS, JavaScript, images): what
  `{{ static() }}` / `{{ static_url() }}` link, and -- its path -- what
  `StaticFilesMiddleware` serves (`HyperApp(static=...)` serves through it).

```python
# settings.py
HYPERDJANGO_STATIC_URL = "/static/"
HYPERDJANGO_STATIC_URL = (
    "https://cdn.example.com/static/"  # CDN: linked as written, /static/ served
)
```

- **Related:** `STATIC_ROOT`, `STATIC_MAX_AGE_SECONDS`, `STATICFILES_DIRS`

---

### STATIC_ROOT

- **Type:** `str`
- **Default:** `""`
- **Description:** Absolute filesystem path where `collectstatic` gathers all static files for deployment. Typically set to a directory served by nginx or a CDN.

```python
# settings.py
HYPERDJANGO_STATIC_ROOT = "/var/www/myapp/static/"
```

- **Related:** `STATIC_URL`, `STATICFILES_DIRS`

---

### STATIC_MAX_AGE_SECONDS

- **Type:** `int`
- **Default:** `3600` (1 hour)
- **Min:** `0`
- **Description:** `Cache-Control: max-age` value in seconds for static file responses. Hashed/immutable files can use much longer values.

```python
# settings.py
HYPERDJANGO_STATIC_MAX_AGE_SECONDS = 86400  # 1 day
HYPERDJANGO_STATIC_MAX_AGE_SECONDS = 31536000  # 1 year (if using content hashing)
```

- **Related:** `STATIC_URL`

---

### STATICFILES_DIRS

- **Type:** `list`
- **Default:** `[]`
- **Description:** Additional directories (beyond each app's `static/` subdirectory) for the static file finder to search.

```python
# settings.py
HYPERDJANGO_STATICFILES_DIRS = [
    "/var/www/myapp/assets/",
    "/opt/shared/static/",
]
```

- **Related:** `STATIC_URL`, `STATIC_ROOT`

---

### MEDIA_URL

- **Type:** `str`
- **Default:** `"/media/"`
- **Description:** URL prefix for serving user-uploaded media files.

```python
# settings.py
HYPERDJANGO_MEDIA_URL = "/media/"
HYPERDJANGO_MEDIA_URL = "https://media.example.com/"  # CDN
```

- **Related:** `MEDIA_ROOT`

---

### MEDIA_ROOT

- **Type:** `str`
- **Default:** `""`
- **Description:** Absolute filesystem path for storing user-uploaded files. This directory must be writable by the application process.

```python
# settings.py
HYPERDJANGO_MEDIA_ROOT = "/var/www/myapp/media/"
```

- **Related:** `MEDIA_URL`, `DEFAULT_FILE_STORAGE`, `FILE_UPLOAD_PERMISSIONS`

---

### DEFAULT_FILE_STORAGE

- **Type:** `str`
- **Default:** `"filesystem"`
- **Description:** The storage backend `storage.default_storage()` builds: `"filesystem"` (a `FileSystemStorage` rooted at `MEDIA_ROOT`, or `uploads` under the working directory when that is empty), `"memory"` (a `MemoryStorage`, for tests), or a name an application registered with `storage.register_storage_backend`. The spelling is checked when settings load; a name no backend is registered under is refused by name when `default_storage()` is called. The same settings answer the same storage object.

```python
# settings.py
HYPERDJANGO_DEFAULT_FILE_STORAGE = "filesystem"
# a test server subprocess
# HYPER_DEFAULT_FILE_STORAGE=memory
```

- **Related:** `MEDIA_ROOT`, `MEDIA_URL`

---

## 10. File Upload

What an uploaded file may be — its extensions, the type each is stored and
served as, its size — is not a setting. It is an `UploadPolicy` declared where
the upload is taken (`hyperdjango.uploads`, see [uploads.md](uploads.md)), and
the request boundary refuses what it does not admit. A storage stores the bytes
it is handed. The settings below bound the multipart body itself and how a
storage writes.

### DATA_UPLOAD_MAX_NUMBER_FIELDS

- **Type:** `int`
- **Default:** `1000`
- **Min:** `1`
- **Description:** Maximum number of form fields (including file fields) that can be submitted in a single request. Protects against denial-of-service attacks via excessive form fields.

```python
# settings.py
HYPERDJANGO_DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000  # large forms
```

- **Related:** `DATA_UPLOAD_MAX_NUMBER_FILES`, `MAX_BODY_SIZE`

---

### DATA_UPLOAD_MAX_NUMBER_FILES

- **Type:** `int`
- **Default:** `100`
- **Min:** `1`
- **Description:** Maximum number of files that can be uploaded in a single request.

```python
# settings.py
HYPERDJANGO_DATA_UPLOAD_MAX_NUMBER_FILES = 20  # batch image upload
```

- **Related:** `DATA_UPLOAD_MAX_NUMBER_FIELDS`

---

### FILE_UPLOAD_TEMP_DIR

- **Type:** `str`
- **Default:** `""` (system temp directory)
- **Description:** Directory for temporary files during upload processing. When empty, uses the system default temp directory.

```python
# settings.py
HYPERDJANGO_FILE_UPLOAD_TEMP_DIR = "/var/tmp/myapp/uploads/"
```

- **Related:** `FILE_UPLOAD_PERMISSIONS`

---

### FILE_UPLOAD_PERMISSIONS

- **Type:** `int`
- **Default:** `0o644` (owner read/write, group/other read)
- **Min:** `0`
- **Description:** Unix file permissions applied to uploaded files (octal). Standard value is 0o644 for web-readable files.

```python
# settings.py
HYPERDJANGO_FILE_UPLOAD_PERMISSIONS = 0o644  # default
HYPERDJANGO_FILE_UPLOAD_PERMISSIONS = 0o640  # more restrictive
```

- **Related:** `FILE_UPLOAD_DIRECTORY_PERMISSIONS`, `MEDIA_ROOT`

---

### FILE_UPLOAD_DIRECTORY_PERMISSIONS

- **Type:** `int`
- **Default:** `0o755` (owner full, group/other read+execute)
- **Min:** `0`
- **Description:** Unix directory permissions applied to upload directories created by the application.

```python
# settings.py
HYPERDJANGO_FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o755  # default
HYPERDJANGO_FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o750  # more restrictive
```

- **Related:** `FILE_UPLOAD_PERMISSIONS`, `MEDIA_ROOT`

---

### FILE_UPLOAD_MAX_MEMORY_SIZE

- **Type:** `int`
- **Default:** `2621440` (2.5 MB)
- **Min:** `0`
- **Description:** Per-file size threshold (bytes): files smaller stay in memory, larger spill to disk.

```python
# settings.py
HYPERDJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE = 2621440  # 2.5 MB (default)
HYPERDJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE = (
    10485760  # 10 MB — keep larger files in memory
)
```

- **Related:** `FILE_UPLOAD_MAX_SIZE`, `FILE_UPLOAD_TEMP_DIR`

---

## 11. Server

### THREAD_POOL_SIZE

- **Type:** `int`
- **Default:** `24`
- **Min:** `1` | **Max:** `4096`
- **Description:** Worker threads in the Zig HTTP server pool. Left at the default the pool auto-sizes from the machine's usable cores, clamped to `[24, 512]`; an explicit value is used verbatim, clamped only by the hard ceiling. This setting is what you asked for — `hyperdjango.conf.resolve_thread_count()` is what runs, and every consumer sized against the server reads that. See "Worker pool sizing" in `docs/tuning.md`.

```python
# settings.py
HYPERDJANGO_THREAD_POOL_SIZE = 8  # small VPS
HYPERDJANGO_THREAD_POOL_SIZE = 48  # high-core-count server
```

- **Related:** `CPU_BUDGET`, `POOL_SIZE`, `MAX_BODY_SIZE`

---

### CPU_BUDGET

- **Type:** `str`
- **Default:** `""` (every usable core)
- **Description:** How much of the detected machine the worker auto-sizer may use: a bare count (`"8"`), a fraction (`"0.5"`) or a percent (`"50%"`). Lets one big host be shared without hand-sizing every pool. Ignored when `THREAD_POOL_SIZE` is pinned.

- **Related:** `THREAD_POOL_SIZE`

---

### THREAD_STACK_SIZE

- **Type:** `int`
- **Default:** `0` (the native default, 16 MB)
- **Min:** `0` | **Max:** `1073741824`
- **Description:** Per-worker thread stack in bytes. A positive value below the native floor of 256 KiB is raised to it — a stack too small for a real Python call chain overflows rather than erroring. Each worker reserves this much address space; only touched pages become resident.

---

### HTTP_REACTOR_COUNT

- **Type:** `int`
- **Default:** `0` (auto)
- **Min:** `0` | **Max:** `64`
- **Description:** Reactor groups in `reactor` mode — one poll set and work queue per group, so workers do not all convoy on a single queue mutex. Auto creates one group per ~32 workers. Ignored in `threaded` mode.

- **Related:** `HTTP_SERVER_MODEL`, `THREAD_POOL_SIZE`

---

### IDLE_TIMEOUT_MS

- **Type:** `int | None`
- **Default:** `30000`
- **Min:** `1` | **Max:** `604800000` (7 days)
- **Description:** Idle-connection reaping, and the receive timeout that catches a slowloris client, in milliseconds. The same value drives both connection models, so threaded and reactor agree on when a silent client is dropped. `None` (`HYPER_IDLE_TIMEOUT_MS=none`) disables both, and a parked connection may then hold an fd indefinitely; `0` is refused — it used to mean the same thing, and a number that reads as the tightest bound must not remove the bound. The native server holds what this says: `hyper doctor`'s `build/native_config` reads it back (`none` for no limit).

- **Related:** `SEND_TIMEOUT_MS`

---

### TCP_NODELAY

- **Type:** `bool`
- **Default:** `True`
- **Description:** Disable Nagle's algorithm on accepted connections. With it off a small response can wait for bytes that never arrive.

---

### JSON_MAX_DEPTH

- **Type:** `int`
- **Default:** `1000`
- **Min:** `1` | **Max:** `10000`
- **Description:** Maximum nesting depth the native JSON parser accepts. Aligned with CPython's recursion limit, so a document the parser accepts is one Python code can walk without blowing its own stack.

---

### WS_SEND_HIGH_WATER

- **Type:** `int`
- **Default:** `8388608` (8 MB)
- **Min:** `1024`
- **Description:** Per-connection outbound WebSocket backlog in bytes. Past it whole messages are shed, so one consumer that has stopped reading is dropped rather than allowed to grow memory without bound.

- **Related:** `WS_MAX_MESSAGE_SIZE`

---

### MAX_BODY_SIZE

- **Type:** `int`
- **Default:** `10485760` (10 MB)
- **Min:** `1`
- **Description:** Largest request body buffered in memory, in bytes. Above it the ASGI path rejects with 413 and the native server switches the request into streaming mode. Zero is rejected: it is the memory-to-streaming threshold, and a buffering threshold with no ceiling is an out-of-memory vector.

```python
# settings.py
HYPERDJANGO_MAX_BODY_SIZE = 50 * 1024 * 1024  # 50 MB for file upload API
```

- **Related:** `FILE_UPLOAD_MAX_MEMORY_SIZE`

---

### PORT

- **Type:** `int`
- **Default:** `8000`
- **Description:** TCP port for the HTTP server to listen on.

```python
# settings.py
HYPERDJANGO_PORT = 8080
```

```bash
export HYPER_PORT=8080
```

- **Related:** `HOST`

---

### HOST

- **Type:** `str`
- **Default:** `"127.0.0.1"`
- **Description:** IP address for the HTTP server to bind to. Use `"0.0.0.0"` to listen on all interfaces in production.

```python
# settings.py (production)
HYPERDJANGO_HOST = "0.0.0.0"
```

```bash
export HYPER_HOST="0.0.0.0"
```

**Both IP families are served.** A host that names a _place_ rather than one
particular interface address gets a listener in each family on the same port, so
an IPv6 client reaches the server as readily as an IPv4 one:

| `HOST`        | Reachable as                                                           |
| ------------- | ---------------------------------------------------------------------- |
| `"127.0.0.1"` | `127.0.0.1` and `::1` (the default, so `localhost` resolves to either) |
| `"0.0.0.0"`   | every IPv4 and every IPv6 interface                                    |
| `"::"`        | every interface, both families, through one socket                     |
| `"::1"`       | `::1` and `127.0.0.1`                                                  |
| anything else | exactly the address given                                              |

A specific address is bound exactly as written — asking for one interface gets
one interface. Where IPv6 is unavailable the second listener is simply absent
and the server serves the family the host does have.

- **Related:** `PORT`, `ALLOWED_HOSTS`

---

### CORS_ORIGINS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of allowed origins for CORS. **Deny-by-default** — with the
  empty default, no cross-origin request is granted an
  `Access-Control-Allow-Origin` header. Set explicit origins to enable CORS; use
  `["*"]` only to deliberately allow all origins (development).

```python
# settings.py (production)
HYPERDJANGO_CORS_ORIGINS = ["https://example.com", "https://app.example.com"]
```

```bash
# Environment (comma-separated)
export HYPER_CORS_ORIGINS="https://example.com,https://app.example.com"
```

- **Related:** `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`

---

### RATE_LIMIT_REQUESTS

- **Type:** `int`
- **Default:** `120`
- **Min:** `1`
- **Description:** Maximum number of requests allowed per rate limit window. Applied per-client by RateLimitMiddleware. Set to a high value or use `LOAD_TEST=True` to disable during benchmarking.

```python
# settings.py
HYPERDJANGO_RATE_LIMIT_REQUESTS = 60  # stricter limit
```

- **Related:** `RATE_LIMIT_WINDOW_SECONDS`, `LOAD_TEST`

---

### RATE_LIMIT_WINDOW_SECONDS

- **Type:** `int`
- **Default:** `60` (1 minute)
- **Min:** `1`
- **Description:** Duration of the rate limit window in seconds. After the window expires, the request counter resets.

### RATE_LIMIT_BACKEND

- **Type:** `str` | **Default:** `"memory"` | **Choices:** `"memory"`, `"database"`
- **Description:** Where the process's one action limiter (`hyperdjango.ratelimit.rate_limiter()`, used by `Require.rate(...)`) counts. `"memory"` counts in this process; `"database"` counts in the shared `hyper_rate_limits` table, so every server process enforces one limit. With `PROCESS_COUNT` above one, `"memory"` admits each process's own quota and `hyper doctor` reports it.

```python
# settings.py
HYPERDJANGO_RATE_LIMIT_WINDOW_SECONDS = 300  # 5-minute window
```

- **Related:** `RATE_LIMIT_REQUESTS`

---

## 12. URL Routing

### APPEND_SLASH

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, if a request URL does not match any route and does not end with a slash, the framework appends a slash and redirects. Provides clean URL behavior consistent with Django conventions.

```python
# settings.py
HYPERDJANGO_APPEND_SLASH = False  # disable for API-only servers
```

- **Related:** `PREPEND_WWW`

---

### PREPEND_WWW

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, requests to URLs without `www.` are redirected to `www.` versions. Useful for canonical URL enforcement.

```python
# settings.py
HYPERDJANGO_PREPEND_WWW = True  # redirect example.com -> www.example.com
```

- **Related:** `APPEND_SLASH`, `ALLOWED_HOSTS`

---

## 13. Proxy

### USE_X_FORWARDED_HOST

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, `request.get_host()` uses the `X-Forwarded-Host` header instead of the `Host` header. Enable when running behind a reverse proxy (nginx, ALB, CloudFront) that sets this header.

```python
# settings.py -- behind reverse proxy
HYPERDJANGO_USE_X_FORWARDED_HOST = True
```

- **Related:** `USE_X_FORWARDED_PORT`, `SECURE_PROXY_SSL_HEADER`

---

### USE_X_FORWARDED_PORT

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, the request port is determined from the `X-Forwarded-Port` header. Enable when running behind a reverse proxy that forwards on a different port.

```python
# settings.py -- behind reverse proxy
HYPERDJANGO_USE_X_FORWARDED_PORT = True
```

- **Related:** `USE_X_FORWARDED_HOST`, `SECURE_PROXY_SSL_HEADER`

---

### TRUSTED_PROXY_COUNT

- **Type:** `int`
- **Default:** `0`
- **Description:** Number of trusted reverse-proxy hops in front of the app. `0` (the default) means `X-Forwarded-For` / `X-Real-IP` are NOT trusted and `request.client_ip` comes from the socket peer — preventing IP spoofing (and the rate-limit-key spoofing / per-IP bucket memory exhaustion it enables). Set it to the number of proxies you actually run: the real client is then read from the correct hop of the forwarding chain (the entry just left of the last `TRUSTED_PROXY_COUNT` hops), clamped so a short or forged chain can never index past the real client.

```python
# settings.py -- one reverse proxy (e.g. nginx) in front
HYPERDJANGO_TRUSTED_PROXY_COUNT = 1
```

- **Related:** `TRUSTED_PROXIES`, `SECURE_PROXY_SSL_HEADER`

---

### TRUSTED_PROXIES

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of trusted proxy IP addresses. When the socket peer is one of these, `X-Forwarded-For` / `X-Real-IP` are honored regardless of `TRUSTED_PROXY_COUNT`, and the original client is taken from the left-most forwarded entry. Empty by default. Use this instead of a hop count when your proxies have known, stable addresses.

```python
# settings.py -- proxies with fixed addresses
HYPERDJANGO_TRUSTED_PROXIES = ["10.0.0.1", "10.0.0.2"]
```

**In-process mTLS terminator.** `MTLSTerminator.install(app, ...)` forwards over
loopback and injects `X-Real-IP` with the real client address, but that makes the
app's socket peer the loopback upstream — so `client_ip` would honor `X-Real-IP`
only if the loopback upstream is trusted. With `trust_upstream_ip=True` (the
default), `install` adds the loopback upstream address to this list automatically
(at the DEFAULTS layer), so `request.client_ip` reflects the injected `X-Real-IP`
and per-IP rate limiting keys on the real client instead of collapsing to
`127.0.0.1`. That automatic entry is **shadowed** if you set `TRUSTED_PROXIES`
explicitly here — when you configure the list by hand you own the policy, so
include the loopback upstream (`127.0.0.1`) yourself. See
[`docs/mtls.md`](mtls.md).

- **Related:** `TRUSTED_PROXY_COUNT`, `SECURE_PROXY_SSL_HEADER`

---

### MTLS_PROXY_SECRET

- **Type:** `str`
- **Default:** `""`
- **Description:** Shared attestation secret for the external-proxy mutual-TLS topology. When a TLS-terminating proxy in front of the app verifies client certificates, it must send this value in the `X-Hyper-MTLS-Attest` header alongside the verified-identity headers (`X-Hyper-MTLS-CN`, `X-Hyper-MTLS-Fingerprint`); the app honors those headers only when the attestation matches (constant-time comparison), so nothing that cannot present the secret can forge an identity. Empty (the default) disables the external-proxy path entirely — the in-process `MTLSTerminator` uses a per-process random secret and does not need this. See `docs/mtls.md` for a complete nginx configuration.

```python
# settings.py -- TLS-terminating proxy verifies client certs
HYPERDJANGO_MTLS_PROXY_SECRET = "a-long-random-shared-secret"
```

- **Related:** `USE_X_FORWARDED_HOST`, `SECURE_PROXY_SSL_HEADER`

---

## 14. Logging

### LOG_LEVEL

- **Type:** `str`
- **Default:** `"INFO"`
- **Choices:** `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`
- **Description:** Minimum logging level. Messages below this level are suppressed.

```python
# settings.py
HYPERDJANGO_LOG_LEVEL = "DEBUG"  # development -- verbose
HYPERDJANGO_LOG_LEVEL = "WARNING"  # production -- quiet
```

- **Related:** `LOG_FORMAT`, `DEBUG`

---

### LOG_FORMAT

- **Type:** `str`
- **Default:** `"text"`
- **Choices:** `text`, `json`
- **Description:** Log output format. `text` produces human-readable output with ANSI color support. `json` produces structured JSON lines for log aggregation services.

```python
# settings.py -- production
HYPERDJANGO_LOG_FORMAT = "json"
```

- **Related:** `LOG_LEVEL`

---

## 15. Messages

### MESSAGE_LEVEL

- **Type:** `int`
- **Default:** `20` (INFO)
- **Min:** `0`
- **Description:** Minimum message level to display. Messages below this level are silently discarded. Levels: 10=DEBUG, 20=INFO, 25=SUCCESS, 30=WARNING, 40=ERROR.

```python
# settings.py
HYPERDJANGO_MESSAGE_LEVEL = 10  # show all messages including debug
HYPERDJANGO_MESSAGE_LEVEL = 25  # only success, warning, error
```

- **Related:** `MESSAGE_TAGS`

---

### MESSAGE_TAGS

- **Type:** `dict`
- **Default:** `{}` (use built-in defaults)
- **Description:** Custom mapping of message level numbers to CSS class names. When empty, the built-in defaults are used. Override to match your frontend CSS framework.

```python
# settings.py -- Bootstrap 5 classes
HYPERDJANGO_MESSAGE_TAGS = {
    10: "alert-secondary",  # DEBUG
    20: "alert-info",  # INFO
    25: "alert-success",  # SUCCESS
    30: "alert-warning",  # WARNING
    40: "alert-danger",  # ERROR
}
```

- **Related:** `MESSAGE_LEVEL`

---

## 16. Internationalization

### LANGUAGE_CODE

- **Type:** `str`
- **Default:** `"en"`
- **Description:** Default language code (BCP 47 format). Used for locale-dependent formatting and translations.

```python
# settings.py
HYPERDJANGO_LANGUAGE_CODE = "en"
HYPERDJANGO_LANGUAGE_CODE = "fr"
HYPERDJANGO_LANGUAGE_CODE = "ja"
```

- **Related:** `TIME_ZONE`, `FIRST_DAY_OF_WEEK`

---

### TIME_ZONE

- **Type:** `str`
- **Default:** `"UTC"`
- **Description:** Default time zone for the application. Datetimes are stored as UTC in the database and converted to this time zone for display.

```python
# settings.py
HYPERDJANGO_TIME_ZONE = "UTC"  # default (recommended)
HYPERDJANGO_TIME_ZONE = "America/New_York"  # US Eastern
HYPERDJANGO_TIME_ZONE = "Europe/London"  # UK
HYPERDJANGO_TIME_ZONE = "Asia/Tokyo"  # Japan
```

- **Related:** `USE_TZ`, `DATETIME_FORMAT`

---

### USE_TZ

- **Type:** `bool`
- **Default:** `True`
- **Description:** When True, datetimes are stored as UTC in the database and converted to the configured time zone for display. Should always be True to avoid ambiguous datetime issues.

```python
# settings.py
HYPERDJANGO_USE_TZ = True  # default, always recommended
```

- **Related:** `TIME_ZONE`, `DATETIME_FORMAT`

---

### DATE_FORMAT

- **Type:** `str`
- **Default:** `"N j, Y"` (e.g., "March 28, 2026")
- **Description:** Default format for displaying dates. Uses Django/PHP-style format characters.

```python
# settings.py
HYPERDJANGO_DATE_FORMAT = "N j, Y"  # March 28, 2026
HYPERDJANGO_DATE_FORMAT = "Y-m-d"  # 2026-03-28 (ISO 8601)
HYPERDJANGO_DATE_FORMAT = "d/m/Y"  # 28/03/2026 (European)
```

- **Related:** `DATETIME_FORMAT`, `SHORT_DATE_FORMAT`, `DATE_INPUT_FORMATS`

---

### DATETIME_FORMAT

- **Type:** `str`
- **Default:** `"N j, Y, P"` (e.g., "March 28, 2026, 3:45 p.m.")
- **Description:** Default format for displaying datetimes.

```python
# settings.py
HYPERDJANGO_DATETIME_FORMAT = "Y-m-d H:i:s"  # 2026-03-28 15:45:00
```

- **Related:** `DATE_FORMAT`, `TIME_FORMAT`, `DATETIME_INPUT_FORMATS`

---

### TIME_FORMAT

- **Type:** `str`
- **Default:** `"P"` (e.g., "3:45 p.m.")
- **Description:** Default format for displaying time values.

```python
# settings.py
HYPERDJANGO_TIME_FORMAT = "H:i:s"  # 15:45:00 (24-hour)
HYPERDJANGO_TIME_FORMAT = "P"  # 3:45 p.m. (12-hour)
```

- **Related:** `DATETIME_FORMAT`, `DATE_FORMAT`

---

### SHORT_DATE_FORMAT

- **Type:** `str`
- **Default:** `"m/d/Y"` (e.g., "03/28/2026")
- **Description:** Short date display format used in compact contexts.

```python
# settings.py
HYPERDJANGO_SHORT_DATE_FORMAT = "Y-m-d"  # ISO style
HYPERDJANGO_SHORT_DATE_FORMAT = "d/m/Y"  # European style
```

- **Related:** `DATE_FORMAT`, `SHORT_DATETIME_FORMAT`

---

### SHORT_DATETIME_FORMAT

- **Type:** `str`
- **Default:** `"m/d/Y P"` (e.g., "03/28/2026 3:45 p.m.")
- **Description:** Short datetime display format used in compact contexts.

```python
# settings.py
HYPERDJANGO_SHORT_DATETIME_FORMAT = "Y-m-d H:i"  # 2026-03-28 15:45
```

- **Related:** `DATETIME_FORMAT`, `SHORT_DATE_FORMAT`

---

### DECIMAL_SEPARATOR

- **Type:** `str`
- **Default:** `"."`
- **Description:** Character used as the decimal separator in number formatting.

```python
# settings.py -- European locale
HYPERDJANGO_DECIMAL_SEPARATOR = ","
```

- **Related:** `THOUSAND_SEPARATOR`, `USE_THOUSAND_SEPARATOR`

---

### THOUSAND_SEPARATOR

- **Type:** `str`
- **Default:** `","`
- **Description:** Character used as the thousands grouping separator.

```python
# settings.py -- European locale
HYPERDJANGO_THOUSAND_SEPARATOR = "."

# settings.py -- space separator
HYPERDJANGO_THOUSAND_SEPARATOR = " "
```

- **Related:** `DECIMAL_SEPARATOR`, `USE_THOUSAND_SEPARATOR`, `NUMBER_GROUPING`

---

### USE_THOUSAND_SEPARATOR

- **Type:** `bool`
- **Default:** `False`
- **Description:** When True, numbers are formatted with thousand separators in templates and display functions.

```python
# settings.py
HYPERDJANGO_USE_THOUSAND_SEPARATOR = True  # 1,000,000 instead of 1000000
```

- **Related:** `THOUSAND_SEPARATOR`, `DECIMAL_SEPARATOR`, `NUMBER_GROUPING`

---

### NUMBER_GROUPING

- **Type:** `int`
- **Default:** `3`
- **Min:** `0` | **Max:** `10`
- **Description:** Number of digits per group when using thousands separators. Most locales use 3 (e.g., 1,000,000). Indian numbering uses 2 after the first group (not yet supported as variable grouping).

```python
# settings.py
HYPERDJANGO_NUMBER_GROUPING = 3  # default -- 1,000,000
```

- **Related:** `USE_THOUSAND_SEPARATOR`, `THOUSAND_SEPARATOR`

---

### FIRST_DAY_OF_WEEK

- **Type:** `int`
- **Default:** `0` (Sunday)
- **Min:** `0` | **Max:** `6`
- **Description:** First day of the week for calendar/date displays. 0=Sunday, 1=Monday, ..., 6=Saturday.

```python
# settings.py
HYPERDJANGO_FIRST_DAY_OF_WEEK = 0  # Sunday (US)
HYPERDJANGO_FIRST_DAY_OF_WEEK = 1  # Monday (Europe, ISO 8601)
```

- **Related:** `LANGUAGE_CODE`, `DATE_FORMAT`

---

### DATE_INPUT_FORMATS

- **Type:** `list`
- **Default:** `["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"]`
- **Description:** Accepted date input formats for form parsing. Formats are tried in order; the first match wins. Uses Python `strptime` format codes.

```python
# settings.py
HYPERDJANGO_DATE_INPUT_FORMATS = [
    "%Y-%m-%d",  # 2026-03-28 (ISO 8601)
    "%d/%m/%Y",  # 28/03/2026 (European)
    "%d.%m.%Y",  # 28.03.2026 (German)
]
```

- **Related:** `DATETIME_INPUT_FORMATS`, `DATE_FORMAT`

---

### DATETIME_INPUT_FORMATS

- **Type:** `list`
- **Default:** `["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S"]`
- **Description:** Accepted datetime input formats for form parsing.

```python
# settings.py
HYPERDJANGO_DATETIME_INPUT_FORMATS = [
    "%Y-%m-%d %H:%M:%S",  # 2026-03-28 15:45:00
    "%Y-%m-%dT%H:%M:%S",  # 2026-03-28T15:45:00 (ISO 8601)
    "%Y-%m-%d %H:%M",  # 2026-03-28 15:45
]
```

- **Related:** `DATE_INPUT_FORMATS`, `DATETIME_FORMAT`

---

### LOCALE_PATHS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of filesystem directories to scan for `.po` translation files. Each directory should contain subdirectories named by language code (e.g., `fr/LC_MESSAGES/django.po`). Used by `discover_translations()` and `load_translations()` in the i18n module. If empty and no explicit paths are passed, the i18n module falls back to `["locale"]`.

```python
# settings.py
HYPERDJANGO_LOCALE_PATHS = [
    "locale",
    "myapp/locale",
    "/opt/translations",
]
```

```bash
# Environment (comma-separated)
HYPER_LOCALE_PATHS="locale,myapp/locale"
```

- **Related:** `LANGUAGE_CODE`

---

## 17. Tasks

### TASK_WORKERS

- **Type:** `int`
- **Default:** `4`
- **Min:** `1` | **Max:** `64`
- **Description:** Number of background task worker threads. Each worker creates its own asyncio event loop and processes tasks from the shared priority queue. More workers allow higher task throughput at the cost of more threads and memory.

```python
# settings.py
HYPERDJANGO_TASK_WORKERS = 8  # 8 worker threads
```

```bash
HYPER_TASK_WORKERS=8
```

- **Related:** `TASK_MAX_QUEUE_SIZE`, `TASK_DEAD_LETTERS_MAX_SIZE`

---

### TASK_MAX_QUEUE_SIZE

- **Type:** `int`
- **Default:** `10000`
- **Min:** `1` | **Max:** `1000000`
- **Description:** Maximum number of pending tasks allowed in the queue. When the queue is full, new `.delay()` calls are dropped with a warning log and the task handle state is set to `REFUSED` with error `"Queue full"`. Increase for high-throughput workloads.

```python
# settings.py
HYPERDJANGO_TASK_MAX_QUEUE_SIZE = 50000
```

```bash
HYPER_TASK_MAX_QUEUE_SIZE=50000
```

- **Related:** `TASK_WORKERS`, `TASK_DEAD_LETTERS_MAX_SIZE`

---

### TASK_DEAD_LETTERS_MAX_SIZE

- **Type:** `int`
- **Default:** `10000`
- **Min:** `1` | **Max:** `1000000`
- **Description:** Maximum number of dead letters retained. When this limit is reached, the oldest dead letters are evicted to make room. Tasks become dead letters when all retry attempts are exhausted.

```python
# settings.py
HYPERDJANGO_TASK_DEAD_LETTERS_MAX_SIZE = 50000
```

```bash
HYPER_TASK_DEAD_LETTERS_MAX_SIZE=50000
```

- **Related:** `TASK_WORKERS`, `TASK_MAX_QUEUE_SIZE`

---

### JOB_ENGINE_DATABASE_URL

- **Type:** `str`
- **Default:** `""` (the platform's database, `DATABASE_URL`)
- **Description:** PostgreSQL URL of the database the job tables live on, when it is not the application's. The ONE place the jobs database is named: an application's embedded `JobQueue`, every `hyper jobs` command, the jobs front, the doctor's `jobs` checks and `JobClient.create()` / `.from_config()` all read it through `get_setting`, so one environment gives every half of a deployment the same database. A command's `--database` overrides it for one run; a `jobs.toml` `[db_params]` table adds libpq connection parameters to it (it never names another database). A bare `JOB_ENGINE_DATABASE_URL` variable is not this setting — its environment variable is `HYPER_JOB_ENGINE_DATABASE_URL` — and is refused by name on every jobs surface (as is every `JOBS_*` platform setting written bare), never silently ignored.

```bash
HYPER_JOB_ENGINE_DATABASE_URL=postgresql://jobs@db.internal/jobs
```

- **Related:** `DATABASE_URL`, `JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS`

---

### JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS

- **Type:** `float`
- **Default:** `10.0`
- **Min:** `0.1` | **Max:** `3600.0`
- **Description:** Seconds an embedded job fleet's graceful stop -- the application's shutdown sequence, `EmbeddedWorkers.stop()` / `JobQueue.stop()` without a timeout -- waits for each worker to finish the job it is running. A worker still running past it is left to finish while the process lives; if the process exits, the monitor reclaims its job. The task queue's own bound is `TASK_SHUTDOWN_TIMEOUT_SECONDS`, which does not govern durable jobs. Shutdown hooks as a whole are bounded by `SHUTDOWN_HOOK_BUDGET_SECONDS`: keep this under it.

```bash
HYPER_JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS=12
```

- **Related:** `TASK_SHUTDOWN_TIMEOUT_SECONDS`, `SHUTDOWN_HOOK_BUDGET_SECONDS`

---

### JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS

- **Type:** `float`
- **Default:** `5.0`
- **Min:** `0.001` | **Max:** `3600.0`
- **Description:** Seconds an enqueue naming an owner, on a queue with `max_pending_per_owner`, waits for that owner's admission lock; past it the enqueue is refused (`OwnerAdmissionTimeout`) and writes nothing. `JobClient(owner_admission_timeout_seconds=)` overrides it per client.

```bash
HYPER_JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS=2.5
```

- **Related:** `JOB_ENGINE_DATABASE_URL`

---

## 18. Features

### FILE_ROUTING

- **Type:** `bool`
- **Default:** `False`
- **Description:** Enable file-based routing. When True, the framework discovers routes automatically from files in the `FILE_ROUTING_DIR` directory, similar to Next.js file-system routing.

```python
# settings.py
HYPERDJANGO_FILE_ROUTING = True
```

- **Related:** `FILE_ROUTING_DIR`

---

### FILE_ROUTING_DIR

- **Type:** `str`
- **Default:** `"views"`
- **Description:** Directory for file-based route discovery. Relative to the project root. Each Python file in this directory becomes a route.

```python
# settings.py
HYPERDJANGO_FILE_ROUTING_DIR = "pages"  # use pages/ instead of views/
```

- **Related:** `FILE_ROUTING`

---

### PRE_VALIDATION

- **Type:** `bool`
- **Default:** `False`
- **Description:** Enable pre-GIL request validation. When True, incoming request bodies are validated in the native Zig extension before acquiring the GIL, allowing validation to run in parallel across all threads.

```python
# settings.py -- high-throughput API
HYPERDJANGO_PRE_VALIDATION = True
```

**Declaring the shape.** The shape is the handler's declared request body — a
parameter typed as a validation model (see
[Request bodies](patterns.md#request-bodies)). The same declaration is what
dispatch validates the body into and what OpenAPI documents:

```python
from hyperdjango.validation.core import BaseModel, Field


class CreateNote(BaseModel):
    title: str = Field(min_length=3, max_length=40)
    body: str


@app.post("/notes")
async def create_note(request, note: CreateNote): ...
```

The route is otherwise unchanged: the body is still validated in Python before
the handler runs, and the request still runs through the middleware chain. What
the setting adds is a filter in front of it. A JSON body that violates the
declared shape is answered `400` with the framework's
`{"detail", "status", "errors"}` body — its `errors` keyed by field name exactly
as the Python validator keys them — before the request acquires the GIL, so a
burst of malformed requests never competes for the interpreter and the check
itself runs in parallel across every worker. A form post (urlencoded or
multipart) is not JSON, so the native pass leaves it to Python, which reads it
as fields. A route behind `@guard` gets no native schema: its guard decides who
may send the request before the body is looked at, and the guard reads the
session the middleware chain establishes after this native pass — so its body
is validated in Python, after the guard.

A Django view served through `PreValidationMiddleware` declares its body with a
`hyper_schema` attribute instead; that middleware reads it before the view.

**The native pass is a filter, never the authority.** It only rejects what the
Python validator would certainly reject too — a missing required field, a `str`
/ `bool` / `list` field given the wrong JSON type, a string outside its declared
length. Anything it cannot be sure about it passes through for Python to decide,
including every numeric field: the Python validator accepts a whole-valued float
for an `int` (`5.0` becomes `5`), so checking int-ness natively could turn away a
body the application would have accepted. Nothing stops being validated; some of
it is simply validated on the other side of the GIL, as it always was.

---

### LOAD_TEST

- **Type:** `bool`
- **Default:** `False`
- **Description:** Disable rate limiting for load testing. When True, RateLimitMiddleware is bypassed entirely. **Never enable in production.**

```bash
# For load testing
HYPER_LOAD_TEST=1 uv run hyper start --app app:app
```

- **Related:** `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS`

---

## 19. Embeddings

### EMBEDDINGS_API_URL

- **Type:** `str`
- **Default:** `""`
- **Description:** URL for an OpenAI-compatible embeddings API endpoint. Used by the semantic search service. Empty disables embedding generation.

```bash
export HYPER_EMBEDDINGS_API_URL="https://api.openai.com/v1/embeddings"
```

- **Related:** `EMBEDDINGS_API_KEY`, `EMBEDDINGS_MODEL`

---

### EMBEDDINGS_API_KEY

- **Type:** `str`
- **Default:** `""`
- **Description:** API key for the embeddings service. Required when `EMBEDDINGS_API_URL` is set.

```bash
export HYPER_EMBEDDINGS_API_KEY="sk-..."
```

- **Related:** `EMBEDDINGS_API_URL`, `EMBEDDINGS_MODEL`

---

### EMBEDDINGS_MODEL

- **Type:** `str`
- **Default:** `"text-embedding-3-small"`
- **Description:** Model name passed to the embeddings API. Must match your provider's available models.

```python
# settings.py
HYPERDJANGO_EMBEDDINGS_MODEL = "text-embedding-3-large"
```

- **Related:** `EMBEDDINGS_API_URL`, `EMBEDDINGS_VECTOR_DIM`

---

### EMBEDDINGS_VECTOR_DIM

- **Type:** `int`
- **Default:** `1536`
- **Min:** `1`
- **Description:** Dimensionality of embedding vectors. Must match the output dimension of `EMBEDDINGS_MODEL`. Used for VectorField column sizing and HNSW index parameters.

```python
# settings.py -- text-embedding-3-large
HYPERDJANGO_EMBEDDINGS_VECTOR_DIM = 3072
```

- **Related:** `EMBEDDINGS_MODEL`, `EMBEDDINGS_API_URL`

---

## 20. Other

### ADMINS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of (name, email) tuples of people who receive error notification emails when unhandled exceptions occur in production.

```python
# settings.py
HYPERDJANGO_ADMINS = [
    ("Alice", "alice@example.com"),
    ("Bob", "bob@example.com"),
]
```

- **Related:** `MANAGERS`, `SERVER_EMAIL`, `EMAIL_SUBJECT_PREFIX`

---

### MANAGERS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of (name, email) tuples of people who receive broken link notifications and other management alerts.

```python
# settings.py
HYPERDJANGO_MANAGERS = [
    ("Ops Team", "ops@example.com"),
]
```

- **Related:** `ADMINS`, `SERVER_EMAIL`

---

### DISALLOWED_USER_AGENTS

- **Type:** `list`
- **Default:** `[]`
- **Description:** List of user-agent regex strings. Requests with User-Agent headers matching any of these patterns are rejected with a 403 Forbidden response.

```python
# settings.py
HYPERDJANGO_DISALLOWED_USER_AGENTS = [
    r"BadBot",
    r"Scrapy",
    r"python-requests/\d",
]
```

- **Related:** `ALLOWED_HOSTS`

---

### TEMPLATE_MAX_INCLUDE_DEPTH

- **Type:** `int` | **Default:** `100` | **Range:** 1–200
- **Description:** How many levels deep a template that includes itself (directly or through a cycle) may recurse while rendering. The recursion follows the data, so a deeper tree is refused with an error naming this setting rather than followed or truncated. `TemplateEngine(max_include_depth=...)` overrides it per engine.

---

### TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES

- **Type:** `int` | **Default:** `8388608` (8 MB) | **Range:** 64 KB – 1 GB
- **Description:** Template source bytes that static `{% include %}`, `{% extends %}` and `{% import %}` tags may bring into one compiled template. Static includes are inlined, so a partial included twice by a partial included twice doubles per level; a compile past this is refused with an error naming the setting. `TemplateEngine(max_include_expansion_bytes=...)` overrides it per engine.

---

## 21. Asset Versioning

### APP_VERSION

- **Type:** `str` | **Default:** `""`
- **Description:** Explicit app version string. Empty = auto-compute from manifest hash.

### APP_VERSION_HEADER

- **Type:** `bool` | **Default:** `True`
- **Description:** Emit `X-App-Version` and `X-App-Version-Action` headers on every response.

### APP_VERSION_MISMATCH

- **Type:** `str` | **Default:** `"prompt"` | **Choices:** `"prompt"`, `"reload"`, `"warn"`, `"ignore"`
- **Description:** Operator policy advertised as `X-App-Version-Action` when a client's page version differs from the serving version. `"prompt"` shows a dismissible "new version available" banner with a Reload button (user-initiated, so no in-flight state is destroyed); `"reload"` reloads at the next navigation boundary, never mid-interaction, and degrades to `"prompt"` if one reload did not clear the skew; `"warn"` logs to console; `"ignore"` injects no mismatch script and, as a response header, tells already-instrumented older clients to stand down. An invalid value is a startup error.

### APP_VERSION_CLIENT_BROADCAST

- **Type:** `bool` | **Default:** `True`
- **Description:** Broadcast each page's own version back to the server so a load balancer can pin a client to a matching backend through a rolling deploy. Gates the whole feature: the injected script's `X-Client-Version` header and `hyper_client_version` cookie, the middleware's inbound parse onto `request.client_version`, and the `hyperdjango_version_skew_requests_total` metric.

### VERSION_ENDPOINT

- **Type:** `bool` | **Default:** `True`
- **Description:** Mount `/version` JSON endpoint and `/cache/bust` invalidation endpoint.

### STATIC_DEV_VERSION_QUERY

- **Type:** `bool` | **Default:** `True`
- **Description:** In dev mode, append `?v=<content_hash>` to static file URLs for cache busting.

---

## 22. Telemetry

### TELEMETRY_ENABLED

- **Type:** `bool` | **Default:** `False`
- **Description:** Master switch. When False, all telemetry is zero-cost (no-op spans, no metric emission).

### TELEMETRY_SERVICE_NAME

- **Type:** `str` | **Default:** `"hyperdjango"`
- **Description:** Service name attached to every root span and metric.

### TELEMETRY_SAMPLE_RATIO

- **Type:** `float` | **Default:** `1.0` | **Range:** `0.0` to `1.0`
- **Description:** Head sampling ratio. `1.0` = trace every request, `0.01` = 1%.

### TELEMETRY_DRAIN_INTERVAL_SECONDS

- **Type:** `float` | **Default:** `5.0`
- **Description:** Background drain worker interval in seconds. Controls how often buffered spans/metrics are flushed to sinks.

### TELEMETRY_EXTRACT_TRACEPARENT

- **Type:** `bool` | **Default:** `True`
- **Description:** Honor incoming W3C `traceparent` headers for distributed trace propagation.

### TELEMETRY_SINKS

- **Type:** `list[str]` | **Default:** `["prometheus"]`
- **Description:** Active telemetry sinks. Options: `"prometheus"`, `"stdout"`, `"memory"` (test assertions).

### TELEMETRY_SPAN_RING_CAPACITY

- **Type:** `int` | **Default:** `4096`
- **Description:** MPSC span ring buffer capacity. Must be a power of 2 in range [256, 16M].

### TELEMETRY_AUTO_LOG_CORRELATION

- **Type:** `bool` | **Default:** `True`
- **Description:** Auto-inject `trace_id`/`span_id` into log records inside active spans.

---

## 23. Tuning

### STATICFILES_GZIP_MIN_SIZE

- **Type:** `int` | **Default:** `1024`
- **Description:** Minimum file size (bytes) for gzip pre-compression during collectstatic.

### STATICFILES_HASH_LENGTH

- **Type:** `int` | **Default:** `12`
- **Description:** Content-hash suffix length in hashed filenames (e.g., `styles.a1b2c3d4e5f6.css`).

### STATICFILES_MAX_POST_PROCESS_PASSES

- **Type:** `int` | **Default:** `5`
- **Description:** Maximum CSS `url()` rewrite iterations during collectstatic post-processing.

### STATICFILES_DEV_HASH_CACHE_MAX

- **Type:** `int` | **Default:** `1000`
- **Description:** Dev-mode `?v=hash` URL cache size (LRU eviction).

### TASK_MAX_COMPLETED_RESULTS

- **Type:** `int` | **Default:** `1000`
- **Description:** Maximum completed task results retained before LRU eviction.

### TASK_CLEANUP_INTERVAL

- **Type:** `float` | **Default:** `60.0`
- **Description:** Interval (seconds) between completed-task eviction checks.

### TASK_SHUTDOWN_TIMEOUT_SECONDS

- **Type:** `float` | **Default:** `30.0`
- **Description:** Worker shutdown grace period (seconds) for in-flight tasks.

### PERFORMANCE_HISTORY_SIZE

- **Type:** `int` | **Default:** `1000`
- **Description:** Request history ring buffer size for the performance dashboard.

### PERFORMANCE_N_PLUS_ONE_THRESHOLD

- **Type:** `int` | **Default:** `5`
- **Description:** Repeated-query count that triggers N+1 detection warning.

### SLOW_QUERY_SQL_LENGTH

- **Type:** `int` | **Default:** `500`
- **Description:** SQL text truncation length in slow query logs.

### SLOW_QUERY_PARAMS_LENGTH

- **Type:** `int` | **Default:** `200`
- **Description:** Parameter text truncation length in slow query logs.

### SLOW_QUERY_RETENTION_DAYS

- **Type:** `int` | **Default:** `7`
- **Description:** How many days to retain slow query log entries.

### SECURITY_LOG_RETENTION_DAYS

- **Type:** `int` | **Default:** `90`
- **Description:** How many days a security log event is kept. `hyper_security_log` declares it as its `Meta.retention`, read at every pass of the one retention sweeper.

### NOTIFICATION_RETENTION_DAYS

- **Type:** `int` | **Default:** `180`
- **Description:** How many days a notification is kept, read or not. `hyper_notifications` declares it as its `Meta.retention`, read at every pass of the one retention sweeper.

### WEBHOOK_MAX_ATTEMPTS

- **Type:** `int` | **Default:** `8`
- **Description:** Attempts a webhook delivery gets before it becomes a dead letter (state `dead_lettered`). An operator sends one again with `hyper webhooks dead-letters retry` (or `hyperdjango.webhooks.WebhookDeadLetters`). See [Webhooks](webhooks.md).

### WEBHOOK_RETRY_BASE_SECONDS

- **Type:** `float` | **Default:** `30.0`
- **Description:** Nominal delay after a delivery's first failed attempt. It doubles per attempt up to `WEBHOOK_RETRY_MAX_SECONDS`, and each delay is drawn from `[nominal, 1.5 × nominal)` so waiting deliveries do not all return at once and none returns sooner than the nominal delay.

### WEBHOOK_RETRY_MAX_SECONDS

- **Type:** `float` | **Default:** `21600.0`
- **Description:** Cap on the nominal delay between webhook delivery attempts (six hours).

### WEBHOOK_TIMEOUT_SECONDS

- **Type:** `float` | **Default:** `10.0`
- **Description:** The whole of one webhook attempt — name resolution, connect, TLS, sending the body and reading the response head — must finish within this many seconds, or the attempt is a timeout (retried).

### WEBHOOK_MAX_PAYLOAD_BYTES

- **Type:** `int` | **Default:** `262144`
- **Description:** Largest serialized event body `webhooks.emit()` accepts; a larger one is refused with `WebhookPayloadTooLarge` before anything is written.

### WEBHOOK_SIGNATURE_TOLERANCE_SECONDS

- **Type:** `int` | **Default:** `300`
- **Description:** The receivers' replay window: `WebhookVerifier` refuses a signature whose timestamp is further than this from its own clock, either way.

### WEBHOOK_ALLOW_HTTP

- **Type:** `bool` | **Default:** `False`
- **Description:** Development only: let webhook endpoints use plain `http`. Every other target must be `https`. `hyper doctor` fails with this on and DEBUG off.

### WEBHOOK_ALLOWED_PRIVATE_NETWORKS

- **Type:** `list` | **Default:** `[]`
- **Description:** Development only: CIDR networks (`["127.0.0.1/32"]`) a webhook target may resolve to although they are not public — a receiver on the developer's machine. Cloud metadata addresses stay refused whatever this holds. `hyper doctor` fails with this set and DEBUG off.

### WEBHOOK_ALLOWED_PORTS

- **Type:** `list` | **Default:** `[]`
- **Description:** The TCP ports a webhook target URL may name (`[443]` in production pins receivers to https's port); an empty list lets any port through. A URL naming another port is refused with `WebhookTargetRefused` at registration and at every send.

### WEBHOOK_SWEEP_INTERVAL_SECONDS

- **Type:** `float` | **Default:** `60.0`
- **Description:** How often an idle worker of the queue `install_webhooks` registered on recovers stuck deliveries: a `sending` row whose lease lapsed (its worker was lost) goes back to `retrying`, and a waiting row more than one lease past its attempt time (its task was lost) gets a new task. Both on the database clock.

### WEBHOOK_MAX_ENDPOINTS_PER_OWNER

- **Type:** `int` | **Default:** `16`
- **Description:** Webhook endpoints one owner may have registered at once; one more is refused with `WebhookEndpointLimitError`.

### WEBHOOK_FAILING_ENDPOINT_THRESHOLD

- **Type:** `int` | **Default:** `20`
- **Description:** Consecutive failed attempts at which `hyper doctor` reports an active webhook endpoint as failing.

### WEBHOOK_RETENTION_DAYS

- **Type:** `int` | **Default:** `30`
- **Description:** Days a finished webhook delivery (delivered, dead, gone or cancelled) and its attempts are kept past `finished_at`; `hyper_webhook_deliveries` declares it as its `Meta.retention`.

### RATELIMIT_CLEANUP_RETENTION_SECONDS

- **Type:** `float` | **Default:** `3600.0`
- **Description:** How long (seconds) to retain expired rate-limit entries.

### HOT_RELOAD_POLL_INTERVAL_SECONDS

- **Type:** `float` | **Default:** `1.0`
- **Description:** File poll interval (seconds) for fallback polling mode (kqueue/inotify preferred).

### HOT_RELOAD_SSE_HEARTBEAT_SECONDS

- **Type:** `float` | **Default:** `30.0`
- **Description:** SSE keepalive ping interval (seconds) for hot-reload connections.

### SSE_HEARTBEAT_SECONDS

- **Type:** `float` | **Default:** `15.0`
- **Description:** Seconds a `Response.sse` stream may sit with no event before it writes an SSE comment line (`: heartbeat`, ignored by every client). The write is how a client that went away is found — the native chunk loop then closes the stream and frees its worker thread; an idle stream with no heartbeat would hold its thread until its next event. Also keeps idle-timeout proxies from cutting the stream. The wait for the next event survives a heartbeat, so no event is lost to one.

### FILE_UPLOAD_MAX_SIZE

- **Type:** `int | None` | **Default:** `None` (no limit)
- **Description:** Maximum per-file size during multipart parsing, in bytes; a larger file is refused with 413. `none` (`HYPER_FILE_UPLOAD_MAX_SIZE=none`) is no limit; `0` is refused, not read as one.

### STREAM_BODY_CHUNK_SIZE

- **Type:** `int` | **Default:** `262144` (256 KB)
- **Description:** Chunk size for `request.stream()` and `UploadedFile.chunks()`.

---

## Complete reference

The sections above explain the settings an application usually touches, with
examples. The reference below is every setting the platform registers, one row
each, generated from the registry — it is the complete list, and a gate fails
when it and the registry disagree.

<!-- BEGIN generated settings reference -->
<!-- regenerate: uv run python scripts/gen_settings_reference.py --write -->

Every platform setting the registry declares, generated from
`hyperdjango.conf.SETTING_DEFINITIONS`. The environment spelling of any
setting is `HYPER_<NAME>`; the Django spelling is `HYPERDJANGO_<NAME>`;
a `.env` file takes the bare `<NAME>`. **Allowed** is the declared range
or choices (a value outside a range is refused and the default applies,
unless the entry says it is clamped); `none` = no limit marks a setting
whose no-limit value is `None` (written `none` in text).

### Database

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CONNECT_TIMEOUT_MS` | `int` | `10000` | 100 – 300000 | The whole budget of one connect in ms: name resolution, TCP, TLS/GSS, authentication, the target_session_attrs probe and the retries within it, shared by every host of a failover list (each gets an equal share of what is left). |
| `DATABASE_URL` | `str` | `""` | — | PostgreSQL connection URL |
| `DB_HEALTHCHECK_ENABLED` | `bool` | `False` | — | Run a background pool heartbeat (SELECT 1) and publish its verdict as hyperdjango_db_pool_healthy with latency gauges. Off costs nothing: no thread and no metric series. |
| `DB_HEALTHCHECK_FAILURE_THRESHOLD` | `int` | `3` | 1 – 1000 | Consecutive failed heartbeats before the pool is reported unhealthy |
| `DB_HEALTHCHECK_INTERVAL_SECONDS` | `float` | `15.0` | 0.1 – 3600.0 | Seconds between pool heartbeats |
| `DB_OFFLOAD_WORKERS` | `int` | `0` | 0 – 128 | Max concurrent DB round-trips offloaded off a multiplexing event loop (shared WebSocket pool / HTTP reactor) so one query can't stall the loop's other connections. 0 = auto (min(cpu, 8)). Folded into the pool connection budget. |
| `DB_POOL_ACQUIRE_TIMEOUT_MS` | `int` | `10000` | 1 – 3600000 | Max ms a thread waits for a pooled connection another thread holds (separate from CONNECT_TIMEOUT_MS); closing a pool wakes its waiters at once |
| `DB_SLOW_QUERY_LOG_ENABLED` | `bool` | `False` | — | Persist statements slower than the slow-query threshold to the hyper_slow_queries table, written off the query path by a background thread |
| `DB_TCP_KEEPALIVE` | `bool` | `True` | — | TCP keepalive on every database socket (detects a dead peer) |
| `DB_TCP_KEEPALIVE_COUNT` | `int` | `3` | 1 – 127 | Unanswered keepalive probes before the connection is declared dead |
| `DB_TCP_KEEPALIVE_IDLE_SECONDS` | `int` | `10` | 1 – 32767 | Seconds of silence before the first keepalive probe |
| `DB_TCP_KEEPALIVE_INTERVAL_SECONDS` | `int` | `5` | 1 – 32767 | Seconds between keepalive probes |
| `DB_TCP_USER_TIMEOUT_MS` | `int` | `30000` | 0 – 2147483647 | Max ms sent data may stay unacknowledged before the connection is dropped (0 = kernel default) |
| `POOL_MAX_LIFETIME_SECONDS` | `int` | `3600` | ≥ 1; `none` = no limit | Close and replace a connection older than this many seconds -- a pooled one when it comes back, a worker thread's own before its next statement while idle (never inside a transaction block); what moves connections off an old primary left up read-only. None (`none`) turns age rotation off; 0 is refused. |
| `POOL_MAX_QUERIES` | `int` | `10000` | ≥ 1; `none` = no limit | Close and replace a connection after this many queries -- a pooled one when it comes back, a worker thread's own before its next statement while idle (never inside a transaction block). None (`none`) turns query-count rotation off; 0 is refused. |
| `POOL_MIN_SIZE` | `int` | `0` | 0 – 1024 | Connections opened eagerly at pool creation (0 = minimum; the rest open on demand) |
| `POOL_SIZE` | `int` | `0` | 0 – 1024; outside: clamped | Connection pool size (0 = auto-tune; an explicit value is clamped to 1024) |
| `QUERY_TIMEOUT_MS` | `int` | `none` | ≥ 1; `none` = no limit | PostgreSQL statement_timeout in ms (None: unlimited) |
| `SETUP_DDL_LOCK_TIMEOUT_MS` | `int` | `30000` | 1 – 86400000 | Max ms a setup/repair schema statement waits for a table lock before it is refused, naming the backends holding it |
| `SETUP_LOCK_WAIT_SECONDS` | `int` | `600` | 1 – 86400 | Max seconds a setup waits for another setup of the same schema to finish (setups of one schema run one at a time) before it is refused, naming the session that holds it |

### Security

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `ALLOWED_HOSTS` | `list` | `[]` | — | List of allowed hostnames |
| `DEBUG` | `bool` | `False` | — | Enable debug mode |
| `SECRET_KEY` | `str` | `""` | required in production | Secret key for sessions, CSRF, signing |
| `SECRET_KEY_FALLBACKS` | `list` | `[]` | — | Previous SECRET_KEY values, newest first. EncryptedField decrypts a stored value under any of them (and SECRET_KEY), and encrypts only under SECRET_KEY; after a rotation run hyperdjango.fields.reencrypt_stored and drop a fallback once hyper doctor finds no value under it. |
| `SECURE_CONTENT_TYPE_NOSNIFF` | `bool` | `True` | — | Set X-Content-Type-Options: nosniff |
| `SECURE_CROSS_ORIGIN_OPENER_POLICY` | `str` | `same-origin` | `same-origin` · `same-origin-allow-popups` · `unsafe-none` | Cross-Origin-Opener-Policy header value |
| `SECURE_CSP` | `dict` | `{}` | — | Content Security Policy directives (empty = no CSP) |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `bool` | `False` | — | Include subdomains in HSTS |
| `SECURE_HSTS_PRELOAD` | `bool` | `False` | — | Enable HSTS preload |
| `SECURE_HSTS_SECONDS` | `int` | `0` | ≥ 0 | HSTS max-age in seconds (0 = disabled) |
| `SECURE_PROXY_SSL_HEADER` | `str` | `""` | — | Header name indicating HTTPS behind proxy (e.g. X-Forwarded-Proto) |
| `SECURE_REDIRECT_EXEMPT` | `list` | `[]` | — | Regex patterns exempt from SSL redirect |
| `SECURE_REFERRER_POLICY` | `str` | `same-origin` | `no-referrer` · `no-referrer-when-downgrade` · `origin` · `origin-when-cross-origin` · `same-origin` · `strict-origin` · `strict-origin-when-cross-origin` · `unsafe-url` | Referrer-Policy header value |
| `SECURE_SSL_HOST` | `str` | `""` | — | Host to redirect SSL to (empty = same host) |
| `SECURE_SSL_REDIRECT` | `bool` | `False` | — | Redirect HTTP to HTTPS |
| `X_FRAME_OPTIONS` | `str` | `DENY` | `` · `DENY` · `SAMEORIGIN` | X-Frame-Options header value |

### CSRF

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CSRF_COOKIE_AGE_SECONDS` | `int` | `31449600` | ≥ 0 | CSRF cookie max age in seconds (default 1 year) |
| `CSRF_COOKIE_DOMAIN` | `str` | `""` | — | Domain for CSRF cookie (empty = current domain only) |
| `CSRF_COOKIE_HTTPONLY` | `bool` | `True` | — | Set HttpOnly flag on CSRF cookie |
| `CSRF_COOKIE_NAME` | `str` | `csrftoken` | — | Name of the CSRF cookie |
| `CSRF_COOKIE_PATH` | `str` | `/` | — | Path for CSRF cookie |
| `CSRF_COOKIE_SAMESITE` | `str` | `Lax` | `Lax` · `None` · `Strict` | SameSite attribute for CSRF cookie |
| `CSRF_COOKIE_SECURE` | `bool` | `False` | — | Set Secure flag on CSRF cookie |
| `CSRF_HEADER_NAME` | `str` | `X-CSRFToken` | — | HTTP header name for CSRF token |
| `CSRF_TRUSTED_ORIGINS` | `list` | `[]` | — | List of trusted origins for CSRF validation |

### Cache

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CACHE_BACKEND` | `str` | `memory` | `database` · `memory` | Cache backend type |
| `CACHE_KEY_PREFIX` | `str` | `""` | — | Prefix for all cache keys |
| `CACHE_MAX_BYTES` | `int` | `268435456` | ≥ 0 | Maximum cache size in bytes |
| `CACHE_TTL_SECONDS` | `int` | `300` | ≥ 0 | Default cache TTL in seconds |
| `CACHE_VERSION` | `int` | `1` | ≥ 1 | Default cache version number |
| `QUERY_CACHE_VERSION_TTL_SECONDS` | `float` | `0.0` | ≥ 0.0 | Seconds a process may reuse a query-cache table-version counter read from a shared backend; 0 reads it on every cached query |

### Auth and sessions

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `AUTH_EPOCH_LOCAL_TTL_SECONDS` | `float` | `1.0` | ≥ 0.0 | Seconds a process may reuse a user's auth epoch read from a process-shared session store; the longest an authorization change made in another process can go unseen. 0 reads it on every authenticated request |
| `AUTH_PASSWORD_VALIDATORS` | `list` | `[]` | — | List of password validator class paths |
| `LOGIN_REDIRECT_URL` | `str` | `/` | — | URL to redirect to after successful login |
| `LOGIN_URL` | `str` | `/login/` | — | URL to redirect unauthenticated users to |
| `LOGOUT_REDIRECT_URL` | `str` | `/` | — | URL to redirect to after logout |
| `PASSWORD_HASHER` | `str` | `argon2id` | `argon2id` | Password hashing algorithm |
| `PASSWORD_MIN_LENGTH` | `int` | `8` | 1 – 128 | Minimum password length |
| `PASSWORD_RESET_TIMEOUT_SECONDS` | `int` | `259200` | ≥ 1 | Password reset token validity in seconds (default 3 days) |
| `SESSION_COOKIE_AGE_SECONDS` | `int` | `1209600` | ≥ 0 | Session cookie max age in seconds |
| `SESSION_COOKIE_DOMAIN` | `str` | `""` | — | Domain for session cookie (empty = current domain only) |
| `SESSION_COOKIE_HTTPONLY` | `bool` | `True` | — | Set HttpOnly flag on session cookie |
| `SESSION_COOKIE_NAME` | `str` | `sessionid` | — | Session cookie name |
| `SESSION_COOKIE_PATH` | `str` | `/` | — | Path for session cookie |
| `SESSION_COOKIE_SAMESITE` | `str` | `Lax` | `Lax` · `None` · `Strict` | SameSite attribute for session cookie |
| `SESSION_COOKIE_SECURE` | `bool` | `True` | — | Set the Secure flag on the session cookie: the one authority for it. On by default; turn it off only for a development server reached over plain HTTP |
| `SESSION_EXPIRE_AT_BROWSER_CLOSE` | `bool` | `False` | — | Expire session when browser closes |
| `SESSION_SAVE_EVERY_REQUEST` | `bool` | `False` | — | Save session to DB on every request (not just when modified) |

### App Secrets

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `ADMIN_SECRET` | `str` | random per session | — | HyperAdmin panel secret (auto-generated if not set) |
| `API_KEY_SECRETS` | `list` | `[]` | — | Secrets the HMAC signing keys of signed API keys (SignedAPIKeyMixin models whose TokenConfig.keys is signing.api_key_signing_keys(table)) are derived from, newest first: the first signs, every one verifies, so rotating is prepending a new secret and keeping the old one while the keys it signed are still in use. Each model's key is derived from each secret and the model's table. Empty = SECRET_KEY alone. With neither set, a DEBUG process signs with a per-process key (keys do not survive a restart) and a production process refuses to sign. |
| `CSRF_SECRET` | `str` | random per session | — | CSRF middleware signing secret (auto-generated if not set) |
| `CURSOR_SECRET` | `str` | `""` | — | Cursor-pagination signing secret. Empty falls back to SECRET_KEY, then an ephemeral per-process key (cursors won't survive restarts). |
| `PUBLIC_ID_SECRETS` | `list` | `[]` | — | Secrets the HMAC keys of signed opaque ids (IDMixin, IDMode.SIGNED) are derived from, newest first: the first signs, every one verifies, so rotating is prepending a new secret and keeping the old one until the ids it signed may be forgotten. Each model's key is derived from each secret and the model's table, so one secret never signs two models' ids alike. Empty = SECRET_KEY alone. With neither set, a DEBUG process signs with a per-process key (ids do not survive a restart) and a production process refuses to sign. |
| `SESSION_SECRET` | `str` | random per session | — | SessionAuth secret (auto-generated if not set) |
| `SESSION_SIGNING_KEY` | `str` | random per session | — | Default TokenEngine signing key, used where the framework builds an engine an application did not supply — today, the signer for invitation tokens on an OrgService constructed without one. An installed organization layer signs with the application's own SessionAuth engine instead, so this is the fallback for a service built by hand. Auto-generated per process when unset, which is portable across neither processes nor restarts: set it in any deployment that runs more than one. |
| `SESSION_SIGNING_KEYS` | `list` | `[]` | — | Secrets the keys of session cookies (SessionAuth.from_settings) and of their session auth hashes are derived from, newest first: the first signs every new cookie, every one still verifies, so rotating is prepending a new secret and keeping the old one until the sessions it signed have expired. Empty = SECRET_KEY alone. With neither set, a DEBUG process signs with a per-process key (sessions do not survive a restart) and a production process refuses to start, naming this setting. |

### User API keys

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `USER_API_KEY_CACHE_TTL_SECONDS` | `int` | `5` | 0 – 300 | Seconds UserAPIKeyAuth reuses a verified user-owned API key's immutable facts (key id, owner, scopes, expiry) instead of re-reading them. A forged key is refused by the signature pre-check and never reaches the cache, expiry is re-checked on every request, and revocation in this process drops the affected entries at once; this bound covers only a revocation made by another process. 0 disables the cache entirely. The maximum is 300 because this number IS the cross-process revocation window. |
| `USER_API_KEY_MAX_ACTIVE` | `int` | `20` | 1 – 1000 | Most live (active and unexpired) user-owned API keys one account may hold. A mint past it is refused with 409 until a key is revoked or expires, so neither a script in a loop nor a stolen session can fill the key table, and the key listing stays one bounded page. |
| `USER_API_KEY_MAX_LIFETIME_SECONDS` | `int` | `31536000` | 60 – 315360000 | Furthest ahead, in seconds, that a user-owned API key minted by mint_user_api_key (and the routes mount_user_api_key_routes installs) may expire. A key is a bearer credential that outlives the session that minted it, so every key expires: a mint that names no lifetime gets this one, and one asking for more is refused by name. Default one year; at most ten. |

### Seed credentials

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `ADMIN_PASSWORD` | `str` | `""` | — | Password for hyper_users admin (empty = random, printed at seed time) |
| `SEED_PASSWORD` | `str` | `""` | — | Global password for all seed users (empty = random per user) |
| `SUPERUSER_PASSWORD` | `str` | `""` | — | Password for `createsuperuser --noinput` (env-only in practice) |

### Commands

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `COMMANDS` | `str` | `""` | — | Comma-separated extra command-module paths for `hyper` command discovery (in addition to the default 'commands' package). |
| `COMMAND_TRACEBACK` | `bool` | `False` | — | A `hyper` command that fails unexpectedly prints its traceback after the one-line report (as `--traceback` does for one run; DEBUG does it too). |

### Server

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CORS_ORIGINS` | `list` | `[]` | — | CORS allowed origins list (empty = no cross-origin requests) |
| `CPU_BUDGET` | `str` | `""` | — | How much of the detected machine the worker auto-sizer may use. Empty = every usable core. A bare count ('8'), a fraction ('0.5') or a percent ('50%'). Ignored when THREAD_POOL_SIZE is pinned. |
| `GC_FREEZE_AFTER_BOOT` | `bool` | `True` | — | Once a serving process has booted, collect and gc.freeze() its heap so later cyclic collections (stop-the-world on the free-threaded build) skip the objects that live for the process. See hyperdjango.gcpolicy. |
| `HOST` | `str` | `127.0.0.1` | — | Server listen host |
| `HTTP_MAX_PENDING` | `int` | `0` | ≥ 0; `none` = no limit | Threaded-mode load-shedding cap. Once the accept backlog exceeds this many pending connections (all workers pinned), new connections get a fast 503 Service Unavailable instead of being accepted and starved — so threaded mode degrades gracefully at its margin. 0 = auto (THREAD_POOL_SIZE × 8, the default); a positive int is the cap; None (`none`) is no limit: never shed. Ignored in reactor mode. |
| `HTTP_REACTOR_COUNT` | `int` | `0` | 0 – 64 | Reactor groups in reactor mode — one poll set and work queue per group, so workers do not all convoy on one queue mutex. 0 = auto (one group per ~32 workers). Ignored in threaded mode. |
| `HTTP_SERVER_MODEL` | `str` | `reactor` | `reactor` · `threaded` | Native HTTP connection model. 'reactor' (default, SAFE): idle keep-alive connections wait in a kqueue/epoll reactor, so the server holds thousands of concurrent connections (bounded by fds/memory, not the thread pool) and degrades gracefully under load — the right default for public/general web serving. 'threaded': one worker thread per connection (max live ≈ THREAD_POOL_SIZE) — ~10% higher peak throughput and lower latency, but STARVES connections past the pool size, and a slow or hostile client holds its thread for as long as it takes to send its request (up to the receive timeout). TRUSTED CLIENTS ONLY: internal microservices on known, pinned connection counts behind a connection-pooling proxy — never a public-facing deploy. The reactor parks every partial request on the reactor, so no client can hold a worker while it waits. |
| `IDLE_TIMEOUT_MS` | `int` | `30000` | 1 – 604800000; `none` = no limit | Idle-connection reaping in ms, and the receive timeout that catches a slowloris client in both connection models. None (`none`) disables both, and a parked connection may then hold an fd forever; 0 is refused. |
| `JSON_MAX_DEPTH` | `int` | `1000` | 1 – 10000 | Maximum nesting depth the native JSON parser accepts. Aligned with CPython's recursion limit, so a document the parser accepts is one Python code can walk without blowing its own stack. |
| `LISTEN_BACKLOG` | `int` | `4096` | ≥ 0 | Native listen() backlog (accept queue depth). The kernel silently clamps this to somaxconn. Needs headroom ABOVE the largest burst of simultaneous connects: the queue must hold the whole burst while the acceptor drains it, and an overflowed connection is dropped with no error at either end. |
| `MAX_BODY_SIZE` | `int` | `10485760` | ≥ 1 | Largest request body buffered in memory, in bytes. Bodies above it are rejected with 413 under ASGI and switched to streaming mode by the native server. Must be positive — see docs/tuning.md. |
| `PORT` | `int` | `8000` | 1 – 65535 | Server listen port |
| `REQUEST_BODY_MIN_RATE` | `int` | `1024` | 0 – 1000000000 | Bytes per second a request body streamed past MAX_BODY_SIZE must keep arriving at once REQUEST_BODY_MIN_RATE_GRACE_MS has passed; a slower body is refused with 408 so a trickling client cannot hold the handler's worker. 0 disables the floor (the idle timeout still bounds each wait). Bodies within MAX_BODY_SIZE never hold a worker: they wait on the reactor. |
| `REQUEST_BODY_MIN_RATE_GRACE_MS` | `int` | `5000` | 0 – 604800000 | How long a streamed request body may take before REQUEST_BODY_MIN_RATE is enforced (ms), for a client's slow start. |
| `SEND_TIMEOUT_MS` | `int` | `30000` | ≥ 0 | Slow-client socket send timeout in ms. 0 = unbounded (a stuck client can pin a worker's send indefinitely). |
| `SHUTDOWN_HOOK_BUDGET_SECONDS` | `int` | `15` | 1 – 3600 | Seconds the Python half of shutdown gets after the native drain window closes: on_shutdown hooks, background-subsystem drain and pool disconnect. Generated service units set their stop timeout to the native drain window plus this — see docs/tuning.md. |
| `TCP_NODELAY` | `bool` | `True` | — | Disable Nagle's algorithm on accepted connections. Off means a small response can wait ~40ms for bytes that never arrive. |
| `THREAD_POOL_SIZE` | `int` | `24` | 0 – 4096; outside: clamped | Server worker thread pool size. Left at the default the pool auto-sizes from usable cores, clamped to [24, 512]; an explicit value overrides that and is clamped only by the hard ceiling of 4096. |
| `THREAD_STACK_SIZE` | `int` | `0` | 0 – 1073741824 | Per-worker thread stack in bytes. 0 = the native default (16 MB). A positive value below the native floor of 262144 is raised to it — a stack too small for a real Python call chain overflows instead of erroring. |
| `WORKER_WARMUP` | `bool` | `True` | — | Each native worker builds its event loop and, when the application's database is open, takes its pinned connection before the server accepts its first connection (instead of on its first request). Off: built lazily. An application's own on_worker_start hooks run either way. |
| `WS_ALLOWED_ORIGINS` | `list` | `[]` | — | Cross-origin WebSocket allowlist (CSWSH defense). Same-origin connections are always allowed; empty = same-origin only; '*' = any. |

### Multi-Tenancy

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `TENANT_STATUS_TTL_SECONDS` | `float` | `5.0` | 0.0 – 3600.0 | Seconds each thread caches a tenant's existence and suspension for the verified resolvers. Bounds how long a suspension takes to reach every thread; 0 reads the status source on every request. |
| `TENANT_STRICT` | `bool` | `True` | — | Fail closed: a TenantMixin model queried with no active tenant context (and not .unscoped()) returns zero rows instead of all tenants' data. Set False only for non-security multi-tenant apps. |

### Organizations

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `ORG_ALLOW_SWITCH` | `bool` | `True` | — | Honor an explicit organization selection from the request (header or path). When False the active organization is whatever the session established and client selection is ignored. |
| `ORG_API_KEY_CACHE_TTL_SECONDS` | `int` | `5` | 0 – 300 | Seconds OrgAPIKeyAuth reuses a verified organization API key's immutable facts (key id, organization, creator, scopes, expiry) instead of re-reading them, turning a repeat call from a machine client into a zero-query request. A forged key is refused by the signature pre-check and never reaches the cache, expiry is re-checked on every request, and revocation in this process drops the affected entries at once; this bound covers only a revocation made by another process. 0 disables the cache entirely: every request re-reads the key, so a revocation made by any process takes effect on the very next call. The maximum is 300 because this number IS the cross-process revocation window — a larger one means a key revoked elsewhere keeps authenticating for that long, which is not a tuning decision a deployment should be able to make silently. |
| `ORG_API_KEY_MAX_LIFETIME_SECONDS` | `int` | `none` | ≥ 1; `none` = no limit | Furthest ahead, in seconds, that an organization API key's expires_at may be set by OrgService.create_api_key. A key is a bearer credential that outlives the session that minted it, so a deployment with a rotation policy states it here and the write authority enforces it — 31536000 for 'no key lives past a year'. None, the default, imposes no maximum: an expiry is still required to be a readable timestamp in the future, which is the part that was never checked at all. |
| `ORG_API_KEY_PREFIX` | `str` | `sk_org_` | — | The display prefix every key of hyperdjango.orgs.keys.OrgAPIKey (the platform's organization key model) begins with, read when that module is imported. It names the kind of credential in a log line or a leaked-secret scan and is not part of what is verified; the signature is. Lowercase letters, digits and '_', ending in '_'. |
| `ORG_DIRECT_ADD` | `bool` | `False` | — | Let an organization administrator add an existing user as an active member without that user's acceptance. Off by default: adding somebody who is not yet a member issues an invitation bound to their account, which they accept. A site superuser or an account holding organization.operate adds directly either way. |
| `ORG_ENFORCE_QUOTAS` | `bool` | `True` | — | Whether the organizations installer enforces the quotas its plans project. On by default: a plan that declares Enforcement.REJECT promises the request is denied at the cap, and writing the quota row without reading it is the worst of both — the cap is visible, the usage is exact, and every request is served. Turning this off with a REJECT limit declared is refused at install time. |
| `ORG_EXEMPT_PATHS` | `str` | `""` | — | Comma-separated request-path prefixes that ORG_REQUIRE does not apply to, e.g. '/onboarding/,/api/invites/'. An authenticated user who belongs to no organization reaches these unscoped instead of being denied, which is what lets a fresh invitee accept an invitation or create their first organization. Every other path stays fail-closed. Each prefix must start with '/'. |
| `ORG_HEADER` | `str` | `x-org-id` | — | Request header carrying an explicit organization selection, as a slug or an id. Must be lowercase, matching the normalized header names the request layer exposes. |
| `ORG_INVITES_PER_HOUR` | `int` | `100` | 1 – 1000000; `none` = no limit | Most invitations one organization may send — issue or resend — in any hour, counted from its own audit trail under its row lock, so the count is exact across processes and survives a restart. An invitation is an email a stranger receives in the organization's name, so an organization that can send without limit is a spam relay; past the limit OrgService refuses with InviteRateLimitError (429). None (`none`) is no limit; 0 is refused. |
| `ORG_INVITES_RESERVE_SEATS` | `bool` | `False` | — | Count every live invitation against the plan's seats, so an invitation is refused when accepting it could not be honoured, instead of the invitee signing up and then being refused. |
| `ORG_MEMBERSHIP` | `str` | `multi` | `multi` · `single` | How many organizations one user may belong to. 'multi' = many (a global account switching between organizations); 'single' = exactly one (an organization-first product), where a second membership is refused by the membership authority. |
| `ORG_PATH_PREFIX` | `str` | `""` | — | Routing prefix for organization-scoped URLs, e.g. '/o/' for /o/{slug}/... . Must start and end with '/'; empty disables path-based organization selection. |
| `ORG_PERSONAL` | `bool` | `False` | — | Auto-create a personal organization for each new user. Requires ORG_MEMBERSHIP='multi', since a personal organization is an additional membership. |
| `ORG_REQUIRE` | `bool` | `True` | — | Fail closed: an authenticated request that resolves to no organization is denied rather than served without organization context. Set False for products where organizations are optional. |
| `ORG_SESSION_MAX_MEMBERSHIPS` | `int` | `50` | ≥ 1; `none` = no limit | Most membership entries materialized into one session. Every entry travels with the session — into its store row, and into the cookie when the store is cookie-backed — so a user in thousands of organizations would otherwise make every session proportional to a number the deployment does not control. The active organization is always kept; the rest fill the budget in organization-id order. A membership outside the cap is still a membership: switching into it reads it from the database and rebuilds the session with it active. None (`none`) is no cap; 0 is refused. |
| `ORG_SIGNUP` | `str` | `open` | `invite` · `open` | How organizations come into existence. 'open' = any authenticated user may create one; 'invite' = users join only through an invite and organization creation requires a privileged actor. |

### Rate Limiting

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `RATELIMIT_CLEANUP_RETENTION_SECONDS` | `int` | `3600` | ≥ 60 | Seconds to retain rate limit entries before cleanup. |
| `RATELIMIT_IETF_HEADERS` | `bool` | `True` | — | Emit IETF RateLimit + RateLimit-Policy headers (draft-ietf-httpapi-ratelimit-headers-10). |
| `RATELIMIT_LEGACY_HEADERS` | `bool` | `True` | — | Emit legacy x-ratelimit-* headers alongside IETF headers. |
| `RATELIMIT_MAX_BUCKETS` | `int` | `100000` | ≥ 1 | Hard cap on the number of in-memory rate-limit buckets. When a shard is full the oldest (least-recently-refilled) bucket is evicted, bounding memory even under a flood of distinct keys. |
| `RATELIMIT_PROBLEM_DETAILS` | `bool` | `True` | — | Use RFC 9457 Problem Details JSON format for 429 responses. |
| `RATELIMIT_TIER_CACHE_MAX_ENTRIES` | `int` | `4096` | ≥ 1 | Hard cap on cached per-user rate-limit tiers, per limiter. A working set larger than this degrades to the uncached cost — one query per request — not to an error. |
| `RATELIMIT_TIER_CACHE_TTL_SECONDS` | `float` | `300.0` | 1.0 – 86400.0 | Seconds a tiered rate limiter reuses a user's resolved tier before asking the database again. A tier-changing write made by THIS process drops the entry at COMMIT regardless, so this is the backstop for changes made elsewhere — a raw SQL update, another server — and bounds how long one of those can stand. |
| `RATE_LIMIT_BACKEND` | `str` | `memory` | `database` · `memory` | Where the process's action limiter (ratelimit.rate_limiter(), Require.rate) counts: this process's memory, or the shared hyper_rate_limits table every process counts in. |
| `RATE_LIMIT_REQUESTS` | `int` | `120` | ≥ 1 | Rate limit: requests per window |
| `RATE_LIMIT_WINDOW_SECONDS` | `int` | `60` | ≥ 1 | Rate limit: window in seconds |
| `SHARD_COUNT` | `int` | `0` | 0 – 1024 | Shards for per-key striped in-memory maps (rate-limit backends, WebSocket message limiter). 0 = auto-tune to THREAD_POOL_SIZE x 16, clamped to [16, 1024] and rounded up to a power of two. Raise only if a profile shows shard contention; the auto-tune already targets a low thread-to-shard collision rate. |

### Embeddings

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `EMBEDDINGS_API_KEY` | `str` | `""` | — | Embeddings API key |
| `EMBEDDINGS_API_URL` | `str` | `""` | — | OpenAI-compatible embeddings API endpoint |
| `EMBEDDINGS_MODEL` | `str` | `text-embedding-3-small` | — | Embedding model name |
| `EMBEDDINGS_VECTOR_DIM` | `int` | `1536` | ≥ 1 | Embedding vector dimension |

### Features

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `FILE_ROUTING` | `bool` | `False` | — | Enable file-based routing |
| `FILE_ROUTING_DIR` | `str` | `views` | — | Directory for file-based route discovery |
| `LOAD_TEST` | `bool` | `False` | — | Disable rate limiting for load tests |
| `PRE_VALIDATION` | `bool` | `False` | — | Enable pre-GIL request validation |

### Email

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DEFAULT_FROM_EMAIL` | `str` | `webmaster@localhost` | — | Default From: email address |
| `EMAIL_BACKEND` | `str` | `smtp` | `console` · `memory` · `smtp` | Email sending backend |
| `EMAIL_HOST` | `str` | `localhost` | — | SMTP server hostname |
| `EMAIL_HOST_PASSWORD` | `str` | `""` | — | SMTP authentication password |
| `EMAIL_HOST_USER` | `str` | `""` | — | SMTP authentication username |
| `EMAIL_PORT` | `int` | `25` | 1 – 65535 | SMTP server port |
| `EMAIL_SSL_CERTFILE` | `str` | `""` | — | Path to SSL certificate file for SMTP |
| `EMAIL_SSL_KEYFILE` | `str` | `""` | — | Path to SSL key file for SMTP |
| `EMAIL_SUBJECT_PREFIX` | `str` | `[HyperDjango]` | — | Subject prefix for outgoing emails |
| `EMAIL_TIMEOUT_SECONDS` | `int` | `30` | 1 – 300 | SMTP connection timeout in seconds |
| `EMAIL_USE_SSL` | `bool` | `False` | — | Use implicit TLS/SSL for SMTP |
| `EMAIL_USE_TLS` | `bool` | `False` | — | Use STARTTLS for SMTP |
| `SERVER_EMAIL` | `str` | `root@localhost` | — | Email address for error notification messages |

### Static Files

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `STATICFILES_DEV_HASH_CACHE_MAX` | `int` | `4096` | ≥ 64 | Max entries in dev-mode static file hash cache. |
| `STATICFILES_DIRS` | `list` | `[]` | — | Additional directories for static file finders |
| `STATICFILES_GZIP_MIN_SIZE` | `int` | `1024` | ≥ 0 | Minimum file size in bytes before gzip compression kicks in. |
| `STATICFILES_HASH_LENGTH` | `int` | `12` | 4 – 32 | Hex chars in content-hash filenames (e.g., styles.a1b2c3d4e5f6.css). |
| `STATICFILES_MAX_POST_PROCESS_PASSES` | `int` | `5` | 1 – 20 | Maximum CSS url() rewrite iterations during collectstatic. |
| `STATIC_MAX_AGE_SECONDS` | `int` | `3600` | ≥ 0 | Cache-Control max-age for static files |
| `STATIC_ROOT` | `str` | `""` | — | Filesystem path for collected static files |
| `STATIC_URL` | `str` | `/static/` | — | URL prefix for static files |

### Media and storage

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DEFAULT_FILE_STORAGE` | `str` | `filesystem` | — | Storage backend default_storage() builds: filesystem, memory, or a name added with register_storage_backend |
| `MEDIA_ROOT` | `str` | `""` | — | Filesystem path for user-uploaded files |
| `MEDIA_URL` | `str` | `/media/` | — | URL prefix for user-uploaded media files |

### Request bounds

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `REQUEST_MAX_BULK_ROWS` | `int` | `1000` | 1 – 100000 | Maximum rows one request may create, update or delete in bulk |
| `REQUEST_MAX_COOKIES` | `int` | `100` | 1 – 10000 | Maximum cookies one request may carry |
| `REQUEST_MAX_HEADERS` | `int` | `100` | 1 – 10000 | Maximum headers one request may carry |
| `REQUEST_MAX_IN_LIST` | `int` | `1000` | 1 – 100000 | Maximum values on the right-hand side of a request-built IN |
| `REQUEST_MAX_LIMIT` | `int` | `1000` | 1 – 1000000 | Maximum rows one request may ask a single query to return |
| `REQUEST_MAX_NESTING` | `int` | `8` | 1 – 100 | Maximum structural nesting a request may ask to be traversed |
| `REQUEST_MAX_OFFSET` | `int` | `1000000` | 0 – 1000000000 | Maximum rows one request may ask the database to skip |
| `REQUEST_MAX_RENDER_DIGITS` | `int` | `100` | 1 – 4300 | Maximum decimal digits a humanizing filter will render |
| `REQUEST_MAX_SEARCH_LEN` | `int` | `200` | 1 – 100000 | Maximum characters in a free-text search parameter |
| `REQUEST_MAX_SEARCH_TERMS` | `int` | `16` | 1 – 1000 | Maximum terms a free-text search parameter may split into |

### Uploads

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DATA_UPLOAD_MAX_NUMBER_FIELDS` | `int` | `1000` | ≥ 1 | Maximum number of form fields per request |
| `DATA_UPLOAD_MAX_NUMBER_FILES` | `int` | `100` | ≥ 1 | Maximum number of files per upload request |
| `FILE_UPLOAD_DIRECTORY_PERMISSIONS` | `int` | `493` | ≥ 0 | Directory permissions for upload directories (octal) |
| `FILE_UPLOAD_MAX_MEMORY_SIZE` | `int` | `2621440` | ≥ 0 | Per-file size threshold (bytes): files smaller stay in memory, larger spill to disk. |
| `FILE_UPLOAD_MAX_SIZE` | `int` | `none` | ≥ 1; `none` = no limit | Maximum size per uploaded file (bytes). None (`none`, the default) is no limit; 0 is refused. |
| `FILE_UPLOAD_PERMISSIONS` | `int` | `420` | ≥ 0 | File permissions for uploaded files (octal) |
| `FILE_UPLOAD_TEMP_DIR` | `str` | `""` | — | Temporary directory for file uploads (empty = system temp) |
| `RUNTIME_DIR` | `str` | `.hyper/run` | — | Directory for the pid files and output logs `hyper start` and `hyper service run` keep about the servers they start (relative paths resolve against the directory the command runs from) |
| `STREAM_BODY_CHUNK_SIZE` | `int` | `262144` | 4096 – 16777216 | Chunk size (bytes) for request.stream() and UploadedFile.chunks(). |

### Templates

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `TEMPLATE_MAX_INCLUDE_DEPTH` | `int` | `100` | 1 – 200 | Deepest a template that includes itself (directly or through a cycle) may recurse while rendering; deeper data is refused by name. |
| `TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES` | `int` | `8388608` | 65536 – 1073741824 | Template source bytes that static include/extends/import tags may bring into one compiled template; a compile past it is refused by name. |

### WebSockets

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CHANNELS_MAX_LIVE` | `int` | `65536` | 1 – 16777216 | Channels one channel layer holds live at once — a channel with a subscriber or a present user, or created with retain=True. Channel names are often chosen by clients, so the subscribe or join that would make one more live is refused with ChannelLimitError. A channel is released when its last subscriber and present user leave. The same bound applies, separately, to the groups a layer holds (a group with a member), and a PgChannelLayer LISTENs once per live channel, so it bounds the listener's LISTEN list too. |
| `LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION` | `int` | `64` | 1 – 65536 | Subscriptions one LiveQuery connection (one client) may hold at once. Every subscription is work on every change that matches it, so a client choosing how many it opens is refused past this with LiveSubscriptionLimitError. |
| `WEBSOCKET_CONCURRENCY` | `str` | `shared` | `shared` · `thread` | WebSocket concurrency model. 'shared' (default): multiplex connections over a small event-loop pool — no thread-pool connection ceiling, multi-core throughput, flat memory. 'thread': one OS thread per connection (max = THREAD_POOL_SIZE). |
| `WEBSOCKET_HTTP_WORKER_RESERVE` | `int` | `4` | 1 – 1024 | Workers held back for HTTP in 'thread' WebSocket concurrency, so WebSockets cannot occupy the whole pool and silence the HTTP server. Ignored in 'shared' mode. |
| `WEBSOCKET_LOOP_COUNT` | `int` | `0` | 0 – 128 | Event loops in the shared WebSocket pool (0 = auto, min(cpu, 8)). |
| `WEBSOCKET_MAX_CONNECTIONS` | `int` | `10000` | ≥ 1; `none` = no limit | Ceiling on live WebSocket connections, enforced natively before the 101 handshake — an upgrade past the cap is refused with 503 and never becomes a WebSocket. None (`none`) is no limit (fds/memory only); 0 is refused. In 'thread' concurrency the effective cap is further reduced to THREAD_POOL_SIZE - WEBSOCKET_HTTP_WORKER_RESERVE. |
| `WS_MAX_MESSAGE_SIZE` | `int` | `16777216` | 1024 – 1073741824 | Largest WebSocket message the native server will accept, in bytes (measured after fragment reassembly). A peer that exceeds it is closed. |
| `WS_PING_INTERVAL_SECONDS` | `int` | `30` | 1 – 3600; `none` = no limit | Seconds between server-initiated WebSocket pings. None disables keepalive pings entirely. |
| `WS_PONG_TIMEOUT_SECONDS` | `int` | `120` | 1 – 86400 | Seconds a WebSocket peer may go without answering a ping before the connection is dropped. Keep it well above WS_PING_INTERVAL_SECONDS. |
| `WS_SEND_HIGH_WATER` | `int` | `8388608` | ≥ 1024 | Per-connection outbound WebSocket backlog in bytes. Past it whole messages are shed, so one consumer that has stopped reading is dropped rather than allowed to grow memory without bound. |

### Logging

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `LOG_FORMAT` | `str` | `text` | `json` · `text` | Log output format |
| `LOG_LEVEL` | `str` | `INFO` | `CRITICAL` · `DEBUG` · `ERROR` · `INFO` · `WARNING` | Logging level |

### Proxy

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `MTLS_PROXY_SECRET` | `str` | `""` | — | Shared attestation secret for the external-proxy mTLS topology. When a TLS-terminating proxy in front of the app verifies client certificates, it must send this value in X-Hyper-MTLS-Attest alongside the verified-identity headers; hyperdjango.mtls honors those headers only when the attestation matches (constant-time). Empty (default) disables the external-proxy path entirely — the in-process MTLSTerminator uses a per-process random secret and does not need this. |
| `TRUSTED_PROXIES` | `list` | `[]` | — | List of trusted proxy IP addresses. When the socket peer is one of these, X-Forwarded-For / X-Real-IP are honored regardless of TRUSTED_PROXY_COUNT. Empty by default. |
| `TRUSTED_PROXY_COUNT` | `int` | `0` | ≥ 0 | Number of trusted reverse-proxy hops in front of the app. 0 (default) means X-Forwarded-For / X-Real-IP are NOT trusted and request.client_ip comes from the socket peer — preventing IP spoofing (and the rate-limit-key spoofing / bucket-OOM it enables). Set to the number of proxies you actually run to honor XFF. |
| `USE_X_FORWARDED_HOST` | `bool` | `False` | — | Use X-Forwarded-Host header for request.get_host() |
| `USE_X_FORWARDED_PORT` | `bool` | `False` | — | Use X-Forwarded-Port header for request port |

### URL

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `APPEND_SLASH` | `bool` | `True` | — | Append trailing slash to URLs that lack one |
| `PREPEND_WWW` | `bool` | `False` | — | Prepend www. to URLs that lack it |

### Messages

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `MESSAGE_LEVEL` | `int` | `20` | ≥ 0 | Minimum message level to display (default 20 = INFO) |
| `MESSAGE_TAGS` | `dict` | `{}` | — | Custom message level to CSS class tag mapping |

### Internationalization

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DATETIME_FORMAT` | `str` | `N j, Y, P` | — | Default datetime display format |
| `DATETIME_INPUT_FORMATS` | `list` | `['%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%m/%d/%Y %H:%M:%S']` | — | Accepted datetime input formats (strptime) |
| `DATE_FORMAT` | `str` | `N j, Y` | — | Default date display format |
| `DATE_INPUT_FORMATS` | `list` | `['%Y-%m-%d', '%m/%d/%Y', '%m/%d/%y']` | — | Accepted date input formats (strptime) |
| `DECIMAL_SEPARATOR` | `str` | `.` | — | Decimal separator character |
| `FIRST_DAY_OF_WEEK` | `int` | `0` | 0 – 6 | First day of the week (0=Sunday, 1=Monday) |
| `LANGUAGE_CODE` | `str` | `en` | — | Default language code (BCP 47) |
| `LOCALE_PATHS` | `list` | `[]` | — | Directories to scan for .po translation files |
| `NUMBER_GROUPING` | `int` | `3` | 0 – 10 | Number of digits per group for thousands separator |
| `SHORT_DATETIME_FORMAT` | `str` | `m/d/Y P` | — | Short datetime display format |
| `SHORT_DATE_FORMAT` | `str` | `m/d/Y` | — | Short date display format |
| `THOUSAND_SEPARATOR` | `str` | `,` | — | Thousands grouping separator character |
| `TIME_FORMAT` | `str` | `P` | — | Default time display format |
| `TIME_ZONE` | `str` | `UTC` | — | Default time zone (must resolve via zoneinfo) |
| `USE_THOUSAND_SEPARATOR` | `bool` | `False` | — | Enable thousands separator in number formatting |
| `USE_TZ` | `bool` | `True` | — | Store datetimes as UTC in the database |

### Telemetry

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `TELEMETRY_AUTO_LOG_CORRELATION` | `bool` | `True` | — | When telemetry is enabled, automatically inject trace_id, span_id, and trace_flags into every log record's extra dict via a logger patcher. The JSON sink auto-promotes those fields to top level so log aggregators join logs to traces with zero extra mapping. Set False to opt out — useful for hot-loop logging where the contextvar lookup is unwanted overhead, or when wiring a custom patcher that handles correlation differently. |
| `TELEMETRY_DRAIN_INTERVAL_SECONDS` | `float` | `1.0` | 0.01 – 300.0 | Seconds between background span/metric drain ticks |
| `TELEMETRY_DRAIN_STALE_INTERVALS` | `int` | `5` | 1 – 1000 | How many drain intervals may pass with no completed drain before /metrics reports the exporter as stale and answers 503. A dead drain thread otherwise serves the last good exposition forever at HTTP 200, which reads as 'no traffic' rather than 'no exporter'. Raise it only if the drain legitimately takes longer than the interval under load. |
| `TELEMETRY_ENABLED` | `bool` | `False` | — | Master switch for metrics + span recording. Zero cost when False. |
| `TELEMETRY_EXTRACT_TRACEPARENT` | `bool` | `True` | — | Parse incoming W3C `traceparent` header as the parent context |
| `TELEMETRY_OTLP_ENDPOINT` | `str` | `http://localhost:4318` | — | Base URL of the OTLP/HTTP collector the otlp sink POSTs /v1/traces to |
| `TELEMETRY_OTLP_HEADERS` | `str` | `""` | — | Headers sent with every OTLP batch, name=value,name=value (usually the collector's credential; never logged) |
| `TELEMETRY_OTLP_TIMEOUT_SECONDS` | `float` | `5.0` | 0.1 – 60.0 | Seconds the otlp sink waits for the collector per batch |
| `TELEMETRY_SAMPLE_RATIO` | `float` | `0.01` | 0.0 – 1.0 | Head sampling ratio — 0.0 = off, 1.0 = record every root span |
| `TELEMETRY_SCRAPE_TOKEN` | `str` | `""` | — | The token a scrape of a token-gated /metrics presents, as 'Authorization: Scrape <token>' (Prometheus: authorization: {type: Scrape, credentials_file: ...}). The one /metrics every service mounts (app.mount_metrics, hyperdjango.telemetry.scrape) and hyper doctor's own probe of /metrics both read it, so the doctor scrapes the server it diagnoses. Empty (default): no token — /metrics is served only with DEBUG on (and, with app.mount_metrics(permission=), to a holder of that permission). |
| `TELEMETRY_SCRAPE_TOKEN_FALLBACKS` | `list` | `[]` | — | Previous scrape tokens a gated /metrics still admits beside TELEMETRY_SCRAPE_TOKEN, so a rotation has no gap: set the new token with the old one here, move every scraper to the new one, then drop the old one (a scrape presenting it is then counted wrong_token). Honoured only while TELEMETRY_SCRAPE_TOKEN is set; hyper doctor's probe presents the current token. |
| `TELEMETRY_SERVICE_NAME` | `str` | `hyperdjango` | — | Service name attached as the default tracer identity |
| `TELEMETRY_SINKS` | `list` | `['prometheus']` | — | List of built-in sink names to attach: prometheus\|stdout\|memory\|otlp |
| `TELEMETRY_SPAN_RING_CAPACITY` | `int` | `16384` | 256 – 16777216 | Number of slots in the native span ring buffer. MUST be a power of 2. Default 16384 = 4 MB. Larger = more burst headroom; smaller = lower memory footprint. |

### Versioning

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `APP_BUILD_COMMIT` | `str` | `""` | — | Git commit the running build was released from, surfaced in /version metadata. Kept OUT of the version string itself (release stamps stay clean digit runs; package indexes reject local version suffixes). `hyper release` prints the value to wire into the deploy environment. |
| `APP_VERSION` | `str` | `""` | — | Explicit app version string (git SHA, semver, build number). When non-empty, takes priority over auto-computed versions from the static manifest or registered components. |
| `APP_VERSION_CLIENT_BROADCAST` | `bool` | `True` | — | Broadcast each page's own version back to the server so a load balancer can pin a client to a matching backend through a rolling deploy. Gates the whole feature: the injected script's X-Client-Version header + hyper_client_version cookie, the middleware's inbound parse onto request.client_version, and the hyperdjango_version_skew_requests_total metric. |
| `APP_VERSION_HEADER` | `bool` | `True` | — | Emit X-App-Version header on all HTTP responses. |
| `APP_VERSION_MISMATCH` | `str` | `prompt` | `ignore` · `prompt` · `reload` · `warn` | Operator policy advertised as X-App-Version-Action when a client's page version differs from the serving version: 'prompt' (default) shows a dismissible 'new version available' banner with a Reload button — user-initiated, so no in-flight state is destroyed; 'reload' reloads at the next navigation boundary (never mid-interaction) and degrades to 'prompt' if one reload did not clear the skew; 'warn' logs to console; 'ignore' injects no mismatch script and, as a response header, tells already-instrumented older clients to stand down. |
| `STATIC_DEV_VERSION_QUERY` | `bool` | `True` | — | In dev mode (no collectstatic), append ?v=<content_hash> to static URLs generated by the static_url() template helper. |
| `VERSION_ENDPOINT` | `bool` | `True` | — | Mount /version endpoint when mount_version() is called. |

### Tasks

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `TASK_CIRCUIT_FAILURE_THRESHOLD` | `int` | `5` | ≥ 1 | Consecutive failures before a task's circuit breaker opens |
| `TASK_CIRCUIT_FAILURE_WINDOW_SECONDS` | `float` | `300.0` | ≥ 0.0 | Rolling window (seconds) for circuit-breaker failure counting |
| `TASK_CIRCUIT_PROBE_LEASE_SECONDS` | `float` | `300.0` | ≥ 1.0 | Seconds a half-open circuit's single recovery probe holds the circuit. A probe that is refused, cancelled or lost releases it at once; one that never reports back releases it when this lease ends, so a lost probe cannot keep the circuit shut forever. |
| `TASK_CIRCUIT_RECOVERY_SECONDS` | `float` | `30.0` | ≥ 0.0 | Seconds an open circuit waits before probing recovery |
| `TASK_CLEANUP_INTERVAL` | `int` | `100` | ≥ 1 | Check result eviction every N task completions. |
| `TASK_DEAD_LETTERS_MAX_SIZE` | `int` | `10000` | 1 – 1000000 | Maximum number of dead letters kept |
| `TASK_MAX_COMPLETED_RESULTS` | `int` | `10000` | ≥ 100 | Maximum completed task results retained before eviction. |
| `TASK_MAX_PENDING_PER_OWNER` | `int` | `none` | ≥ 1; `none` = no limit | Max pending tasks per owner (the owner= an enqueue names); None (`none`, the default) is no limit; 0 is refused. |
| `TASK_MAX_QUEUE_SIZE` | `int` | `10000` | 1 – 1000000 | Maximum number of pending tasks in the queue |
| `TASK_SHUTDOWN_TIMEOUT_SECONDS` | `int` | `5` | 1 – 60 | Seconds to wait for task workers to finish on shutdown. |
| `TASK_TIMEOUT_STOP_GRACE_SECONDS` | `float` | `1.0` | 0.0 – 60.0 | Seconds a timed-out synchronous task is given to stop after task_stop_requested() turns true. A task still running after it is abandoned: it is reported as such and retried only when it is declared idempotent, because Python cannot stop the thread and a retry would run beside it. |
| `TASK_WORKERS` | `int` | `4` | 1 – 64 | Number of background task worker threads |

### Metering write-behind buffer

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `METERING_BUFFER_MAX_EVENTS` | `int` | `10000` | 1 – 1000000 | Buffered events past which a recording caller helps drain: it flushes inline when no flush is running, or waits a bounded time for the running one. Ten times this depth is the hard bound; past it the oldest events are dropped and counted in hyperdjango_metering_dropped_total, which only a database refusing every flush for that long can cause. |
| `METERING_FLUSH_INTERVAL_SECONDS` | `float` | `1.0` | 0.05 – 60.0 | Seconds between metering buffer flushes. This is the window in which a crash loses buffered usage, and the window a quota read would go stale over if it did not add the pending delta. Longer coalesces more writes per aggregate row. |
| `METERING_SETTLE_GRACE_SECONDS` | `float` | `60.0` | 0.0 – 86400.0 | Seconds, beyond one METERING_FLUSH_INTERVAL_SECONDS, that must pass after a window ends before a final read of it (a billing period close) is allowed. Covers usage buffered in OTHER processes, which this process cannot flush. Usage that still arrives later is billed as an adjustment line on the next close of that window. |
| `METERING_STATE_TTL_SECONDS` | `float` | `1.0` | 0.0 – 3600.0 | Seconds a process may keep recording from its cached meter and account active states before it re-reads the shared metering generation; the longest a deactivation made in another process can go unseen. 0 reads it on every record |

### Performance / Diagnostics

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DOCTOR_FSEVENTSD_WARN_MB` | `int` | `4096` | ≥ 1 | Compressed megabytes of macOS fseventsd at which `hyper doctor` warns. The daemon accumulates filesystem-event history without bound and never gives it back until it is restarted. |
| `NOTIFICATION_RETENTION_DAYS` | `int` | `180` | ≥ 1 | Days a notification is kept, read or not; the retention sweeper deletes older ones. |
| `PERFORMANCE_HISTORY_SIZE` | `int` | `1000` | ≥ 10 | Request history ring buffer size for PerformanceMiddleware. |
| `PERFORMANCE_N_PLUS_ONE_THRESHOLD` | `int` | `5` | ≥ 2 | Repeated query count that triggers N+1 detection warning. |
| `SECURITY_LOG_RETENTION_DAYS` | `int` | `90` | ≥ 1 | Days a security log event is kept; the retention sweeper deletes older ones. |
| `SLOW_QUERY_PARAMS_LENGTH` | `int` | `500` | ≥ 50 | Parameter text truncation length in slow query log. |
| `SLOW_QUERY_RETENTION_DAYS` | `int` | `7` | ≥ 1 | Days to retain slow query log entries before cleanup. |
| `SLOW_QUERY_SQL_LENGTH` | `int` | `2000` | ≥ 100 | SQL text truncation length in slow query log. |

### Webhooks

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `WEBHOOK_ALLOWED_PORTS` | `list` | `[]` | — | The TCP ports a webhook target URL may name (e.g. [443]); an empty list lets any port through. Checked at registration and at every send. |
| `WEBHOOK_ALLOWED_PRIVATE_NETWORKS` | `list` | `[]` | — | Development only: CIDR networks a webhook target may resolve to even though they are not public (e.g. ['127.0.0.1/32'] for a local receiver). Cloud metadata addresses are refused whatever this holds. |
| `WEBHOOK_ALLOW_HTTP` | `bool` | `False` | — | Development only: let webhook endpoints use plain http. Every other target must be https; hyper doctor warns when this is on with DEBUG off. |
| `WEBHOOK_FAILING_ENDPOINT_THRESHOLD` | `int` | `20` | ≥ 1 | Consecutive failed attempts at which hyper doctor reports an active webhook endpoint as failing. |
| `WEBHOOK_MAX_ATTEMPTS` | `int` | `8` | 1 – 50 | Attempts a webhook delivery gets before it becomes a dead letter (state dead_lettered; an operator sends it again with `hyper webhooks dead-letters retry`). |
| `WEBHOOK_MAX_ENDPOINTS_PER_OWNER` | `int` | `16` | 1 – 1000 | Webhook endpoints one owner may have registered at once. |
| `WEBHOOK_MAX_PAYLOAD_BYTES` | `int` | `262144` | 1024 – 16777216 | Largest serialized event body webhooks.emit() accepts. |
| `WEBHOOK_RETENTION_DAYS` | `int` | `30` | ≥ 1 | Days a finished webhook delivery (delivered, dead, gone or cancelled) and its attempts are kept; the retention sweeper deletes older ones. |
| `WEBHOOK_RETRY_BASE_SECONDS` | `float` | `30.0` | 0.0 – 86400.0 | Nominal delay after a webhook delivery's first failed attempt; it doubles per attempt up to WEBHOOK_RETRY_MAX_SECONDS, and each delay is drawn from [nominal, 1.5 x nominal) so retries spread out and none comes back sooner than the nominal delay. |
| `WEBHOOK_RETRY_MAX_SECONDS` | `float` | `21600.0` | 0.0 – 604800.0 | Cap on the nominal delay between webhook delivery attempts. |
| `WEBHOOK_SIGNATURE_TOLERANCE_SECONDS` | `int` | `300` | 1 – 86400 | How far a signed webhook's timestamp may be from the receiver's clock (either way) before WebhookVerifier refuses it as a replay. |
| `WEBHOOK_SWEEP_INTERVAL_SECONDS` | `float` | `60.0` | 1.0 – 3600.0 | How often an idle worker of the webhook queue recovers stuck deliveries: a 'sending' row whose lease lapsed, or a waiting row long past its attempt time whose task was lost. |
| `WEBHOOK_TIMEOUT_SECONDS` | `float` | `10.0` | 0.1 – 120.0 | The whole of one webhook attempt — name resolution, connect, TLS, sending the body and reading the response head — must finish in this many seconds, or the attempt is a timeout. |

### Outbound calls

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `OUTCALL_DEAD_LETTERS_WINDOW_SECONDS` | `float` | `86400.0` | 60.0 – 2592000.0 | `hyper doctor` (outcalls/dead_letters) warns about the calls dead-lettered within this many seconds — a recent failure an operator can act on (hyper outcalls dead-letters retry), not every dead letter the 30-day retention keeps. |
| `OUTCALL_STUCK_SECONDS` | `float` | `900.0` | 60.0 – 604800.0 | An outbound call still queued or sending with no change for this many seconds makes `hyper doctor` warn (outcalls/stuck): no worker is sending it. Longer than the longest wait between two attempts plus one attempt's timeout. |

### Deadlines

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `DEADLINE_LAG_WARN_SECONDS` | `float` | `60.0` | 1.0 – 86400.0 | `hyper doctor` (deadlines/lag) warns when the oldest due deadline has waited this many seconds unfired: no DeadlineSweeper runs against the database, or it cannot keep up. |

### Messaging

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `MESSAGE_PROVIDER_COOLDOWN_SECONDS` | `float` | `60.0` | 1.0 – 86400.0 | Seconds a failing channel provider stays out of rotation before it is tried again (a channel whose providers are all out still tries them). |
| `MESSAGE_PROVIDER_FAILURES` | `int` | `3` | 1 – 1000 | A channel provider that refuses, times out or raises this many times in a row leaves rotation for MESSAGE_PROVIDER_COOLDOWN_SECONDS seconds; the channel's next provider takes its sends. |
| `MESSAGE_PROVIDER_ORDER` | `dict` | `{}` | — | Channel name -> its providers' names, in the order a send tries them ({'sms': ['twilio', 'vonage']}); a provider not named follows in registration order. Provider choice is configuration, not code. |
| `MESSAGE_STUCK_SECONDS` | `float` | `900.0` | 60.0 – 604800.0 | A message delivery still queued or sending with no change for this many seconds is stuck — no worker is sending it; a service's doctor reading names it. |

### Amazon SNS ingest

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `SNS_ALLOWED_PRIVATE_NETWORKS` | `list` | `[]` | — | Development only: CIDR networks an SNS certificate or subscribe URL may resolve to though they are not public (a test signer on loopback). |
| `SNS_ALLOW_HTTP` | `bool` | `False` | — | Development only: an SNS message's SigningCertURL and SubscribeURL may be plain http (SNS itself always uses https). |
| `SNS_TRUSTED_HOSTS` | `list` | `[]` | — | Hosts (host or host:port) whose certificates and subscribe URLs are trusted besides SNS's own sns.<region>.amazonaws.com — development only: a test serving its own signing certificate. |

### Change feed

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `CHANGEFEED_BACKLOG_WARN_SECONDS` | `float` | `300.0` | 1.0 – 604800.0 | A change record still waiting for the hub after this many seconds makes `hyper doctor` warn (changefeed/backlog): the hub is down or failing, or no worker is draining. |
| `CHANGEFEED_DRAIN_BATCH` | `int` | `100` | 1 – 10000 | Change records one drain pass posts at most; the rest wait for the next pass. |
| `CHANGEFEED_DRAIN_INTERVAL_SECONDS` | `float` | `0.5` | 0.05 – 3600.0 | How often the idle workers of the queue given to install_changefeed post queued change records to the hub — the latency a subscriber hears of a change with, at most, beside the queue's poll interval. |
| `CHANGEFEED_RETRY_DELAY_SECONDS` | `float` | `2.0` | 0.1 – 3600.0 | Seconds the change feed waits before posting again a record the hub could not take (transport failure, 5xx, 408, 429); the wait doubles each time, up to CHANGEFEED_RETRY_MAX_SECONDS. Nothing behind that record is posted meanwhile — the feed keeps its order. |
| `CHANGEFEED_RETRY_MAX_SECONDS` | `float` | `300.0` | 0.1 – 86400.0 | The longest the change feed waits between two posts of a record the hub could not take; it retries at this interval until the hub answers. |

### Idempotency-Key

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `IDEMPOTENCY_ANONYMOUS` | `str` | `refuse` | `client_ip` · `refuse` | What a keyed request with no authenticated identity gets. 'refuse' (default) answers 400: the key namespace is per caller, and without an identity one caller could replay another's response. 'client_ip' scopes anonymous keys to the resolved client address instead — callers behind one NAT then share a namespace. |
| `IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS` | `int` | `120` | 1 – 86400 | Seconds a claimed key stays held while its first request has not finished. A duplicate inside the lease is answered 409 with Retry-After; a claim whose process died is taken over by the next request once the lease ends, which executes the handler again. Set it above the slowest keyed handler: a handler still running when its lease ends can be run a second time by a retry. |
| `IDEMPOTENCY_MAX_RESPONSE_BYTES` | `int` | `1048576` | 0 – 67108864 | Largest response body kept for replay. A larger response is still delivered to the first caller and its key is still held, so the handler never runs twice; a retry is answered with the stored status and headers, an empty body, and Idempotency-Body-Omitted: size. 0 keeps no bodies at all. |
| `IDEMPOTENCY_METHODS` | `str` | `POST,PATCH` | — | Comma-separated HTTP methods whose requests carrying an Idempotency-Key header IdempotencyMiddleware executes at most once per (key, caller, method, path). POST and PATCH are the two the IETF Idempotency-Key draft names as not idempotent by definition; PUT and DELETE may be added. A safe method (GET, HEAD, OPTIONS, TRACE) is refused: it has no effect to deduplicate. |
| `IDEMPOTENCY_TTL_SECONDS` | `int` | `86400` | 60 – 2592000 | Seconds a completed keyed request's response stays replayable, counted from when it completed. A retry inside the window gets the stored response; after it the key is free and a request carrying it executes again. 24 hours by default, as payment APIs use. |

### Hot Reload

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `HOT_RELOAD_POLL_INTERVAL_SECONDS` | `float` | `0.3` | ≥ 0.05 | Seconds between file polls in fallback mode (no native watcher). |
| `HOT_RELOAD_SSE_HEARTBEAT_SECONDS` | `int` | `30` | ≥ 5 | Seconds between SSE keepalive pings for hot reload clients. |
| `SSE_HEARTBEAT_SECONDS` | `float` | `15.0` | 0.05 – 3600.0 | Seconds a Response.sse stream may sit with no event before it writes an SSE comment line. The write is how a client that went away is found: a stream with nothing to send would otherwise hold its worker thread until its next event, which on an idle stream is never. Also keeps idle-timeout proxies from cutting the stream. |
| `SSE_SHUTDOWN_RETRY_MS` | `int` | `2000` | 0 – 3600000 | The retry hint, in milliseconds, of the 'ended' event (reason 'shutdown') a Response.sse stream sends when the server begins shutting down: how long the browser's EventSource waits before it reconnects, to another replica or to this one restarted. The stream then closes, so the shutdown drain does not wait for it. |

### Jobs

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `JOB_ENGINE_DATABASE_URL` | `str` | `""` | — | PostgreSQL URL of the database the job engine's tables live on, when it is not the application's own -- the ONE place it is named. Every hyper jobs command (unless given --database), the front, the doctor, JobClient.create() / .from_config(), an embedded JobQueue and EmbeddedWorkers use it; empty: the platform's database (DATABASE_URL). An enqueue riding a transaction on the application's database is then refused by name (CrossDatabaseEnqueue). |
| `JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS` | `float` | `5.0` | 0.1 – 3600.0 | Seconds between writes of a RUNNING attempt's buffered log lines to jorb_log; the attempt's end writes the rest. What a reader of a running job's logs lags by, and what a worker that dies mid-attempt can lose. |
| `JOB_ENGINE_LOG_LEVEL` | `str` | `INFO` | `CRITICAL` · `DEBUG` · `ERROR` · `INFO` · `SUCCESS` · `TRACE` · `WARNING` | The lowest level a job's attempt log captures: a record the job logs below it is not kept (it still reaches the process's own sinks). |
| `JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT` | `int` | `1000` | 1 – 100000 | The lines one attempt of a job keeps in its attempt log (jorb_log): what the job logs through the platform logger while the attempt runs. Past it the OLDEST are dropped -- the worker's buffer and the table keep the newest this many -- and readers show how many earlier lines were dropped (hyper jobs jobs logs, GET /api/jobs/{id}/logs). Each line is at most hyperdjango.jobs.attempt_logs.MAX_LINE_CHARS characters. There is no unbounded setting: a job looping on a log call must not grow the table without limit. |
| `JOB_ENGINE_MAX_MAP_LENGTH` | `int` | `1000` | 1 – 100000 | The most child jobs one mapped DAG node (some_job.expand(arg=upstream)) may be expanded into: a run records the value when it is created (jorb_dag.max_map_length), and a mapped node whose upstream returns a longer list is dead-lettered naming both numbers instead of writing the children. The bound on a run's fan-out from one upstream result. |
| `JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS` | `float` | `5.0` | 0.001 – 3600.0 | Seconds an enqueue naming an owner, on a queue with max_pending_per_owner, waits for that owner's admission lock -- held by another enqueue for the same owner until its transaction ends. Past it the enqueue is refused (OwnerAdmissionTimeout) and writes nothing, instead of stalling behind a transaction held open. JobClient(owner_admission_timeout_seconds=) overrides it per client. |
| `JOB_ENGINE_SHUTDOWN_TIMEOUT_SECONDS` | `float` | `10.0` | 0.1 – 3600.0 | Seconds an embedded job fleet's graceful stop (the application's shutdown sequence, EmbeddedWorkers.stop() / JobQueue.stop() without a timeout) waits for each worker to finish the job it is running. A worker still running past it is left to finish if the process lives on; if it exits, the monitor reclaims the job. The in-process task queue's own bound is TASK_SHUTDOWN_TIMEOUT_SECONDS. The application's shutdown hooks as a whole are bounded by SHUTDOWN_HOOK_BUDGET_SECONDS, so keep this under it. |

### Deployment

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `PROCESS_COUNT` | `int` | `1` | 1 – 100000 | How many server processes serve this application against the same database — on this host and every other. The platform cannot count processes on other hosts, so this is the operator's statement of it. Above one, the doctor FAILs every installed authority whose state lives in one process's memory (in-memory rate limiter, LocMem cache or query cache, in-memory session store, in-process login lockout, OAuth nonce set, in-memory task queue, unclaimed scheduler): each process would decide from its own copy. |

### Other

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `ADMINS` | `list` | `[]` | — | List of (name, email) tuples for error notification recipients |
| `DISALLOWED_USER_AGENTS` | `list` | `[]` | — | List of user-agent regex strings to block |
| `MANAGERS` | `list` | `[]` | — | List of (name, email) tuples for broken link notifications |

### `hyperdjango.jws`

| Setting | Type | Default | Allowed | Description |
| ------- | ---- | ------- | ------- | ----------- |
| `JWS_MAX_BYTES` | `int` | `262144` | 256 – 16777216 | the longest JWS (or detached payload) verification reads, in bytes |

<!-- END generated settings reference -->

---

## Environment variables

Every setting is read from the environment as `HYPER_<NAME>`
(`HYPER_POOL_SIZE=20`); the bare `<NAME>` is the spelling only inside a `.env`
file. Values are text, read by the setting's declared type:

| Target Type | Rule | Example |
| ----------- | ---- | ------- |
| `bool` | `1`, `true`, `yes`, `on` are true and `0`, `false`, `no`, `off` (or empty) are false, case-insensitive; any other value is refused by the variable's name and the default applies | `HYPER_DEBUG=true` |
| `int` | a bare run of ASCII digits (a leading `-` only where the range admits a negative value); `1_000`, `+5` and ` 5 ` are refused | `HYPER_POOL_SIZE=20` |
| `float` | a plain finite decimal (`0.5`, `1e3`); `nan`, `inf` and `1_0` are refused | `HYPER_TELEMETRY_SAMPLE_RATIO=0.05` |
| `list` | comma-separated, each item whitespace-trimmed; empty is the empty list | `HYPER_ALLOWED_HOSTS=a.com,b.com` |
| `dict` | a JSON object; anything else (an array, a word, malformed JSON) is refused by the variable's name and the default applies | `HYPER_MESSAGE_PROVIDER_ORDER={"sms": ["acme", "twilio"]}` |
| `str` | taken as written | `HYPER_SECRET_KEY=abc` |

A nullable setting (the reference marks it "`none` = no limit") also takes the
literal `none`. A value outside the declared range is refused by name and the
default applies, unless the reference says the setting is clamped.

---

## .env File Format

Place a `.env` file in your project root for local development:

```env
# .env -- development configuration
SECRET_KEY=dev-secret-key-not-for-production
DEBUG=true
DATABASE_URL=postgresql://localhost/mydb

# These are equivalent (HYPER_ prefix is optional in .env):
ALLOWED_HOSTS=localhost,127.0.0.1
HYPER_ALLOWED_HOSTS=localhost,127.0.0.1

# Email (console backend for development)
EMAIL_BACKEND=console

# Logging
LOG_LEVEL=DEBUG
LOG_FORMAT=text

# Features
HOT_RELOAD=true
FILE_ROUTING=true
```

### Format Rules

The `.env` file is read by `hyperdjango.envfile`, the one codec for every
`KEY=value` file the platform reads or writes (the systemd `EnvironmentFile` of
`hyper systemd install` and `hyper service install`, a service's `.env.local`,
`secrets-run --output`). Its grammar is systemd's `EnvironmentFile=` grammar,
which the shell also reads the same way:

- One `KEY=VALUE` per line; `KEY` is a variable name (`[A-Za-z_][A-Za-z0-9_]*`)
- Lines starting with `#` or `;` are comments; blank lines are ignored
- A bare value keeps its interior spaces and loses the ones around it; a
  backslash takes the next character literally (`a\ b` is `a b`)
- `'single quotes'` keep everything inside verbatim
- `"double quotes"` keep everything inside but `\"`, `\\`, `\$` and `` \` ``,
  which stand for the character after the backslash
- Quoted and bare pieces join: `"a" 'b' c` is `abc`; a quote after the first
  character of a bare value is an ordinary character (`a"b"` is `a"b"`)
- No variable interpolation: `$HOME` is the five characters `$HOME`
- A line with no `=`, a key that is not a variable name, a quoted value that
  is not closed on its line, or a line ending in a backslash is refused with
  the file and line number -- never skipped or guessed at

Writing goes through `hyperdjango.envfile.write_env_file`: a value is written
bare when it is made of letters, digits and `_-.,:/@%+=`, otherwise
double-quoted with those four characters escaped, so it reads back exactly. A
value no line can carry (a newline, a carriage return, NUL, U+FEFF, a Unicode
noncharacter or a lone surrogate) is refused by name.

### Resolution Priority in .env

1. `HYPER_<NAME>` in real environment variables (highest priority)
2. `HYPER_<NAME>` in `.env` file
3. Bare `<NAME>` in `.env` file (lowest priority)

### Custom .env Path

```python
from hyperdjango.conf import load_env_settings
import pathlib

settings = load_env_settings(dotenv_path=pathlib.Path("/etc/myapp/.env"))
```

---

## Startup Validation

Validate all settings at application startup:

```python
from hyperdjango.conf import validate_settings

errors = validate_settings()
if errors:
    for error in errors:
        print(f"Configuration error: {error}")
    raise SystemExit(1)
```

### What validate_settings() Checks

- **Required settings:** `SECRET_KEY` must be non-empty in production (`DEBUG=False`). In debug mode, a random key is auto-generated with a warning.
- **Type checking:** Each setting must match its declared type (`int`, `str`, `bool`, `list`, `dict`).
- **Range checking:** Numeric settings are validated against `min_value` and `max_value` constraints (e.g., `POOL_SIZE` must be 0-1024, `EMAIL_PORT` must be 1-65535).
- **Choice checking:** String settings with restricted values are validated against the allowed set (e.g., `LOG_LEVEL` must be one of DEBUG/INFO/WARNING/ERROR/CRITICAL).

### Validation Examples

```python
errors = validate_settings({"POOL_SIZE": -1})
# ["POOL_SIZE: value -1 is below minimum 0"]

errors = validate_settings({"LOG_LEVEL": "TRACE"})
# ["LOG_LEVEL: value 'TRACE' is not one of ['CRITICAL', 'DEBUG', 'ERROR', 'INFO', 'WARNING']"]

errors = validate_settings({"THREAD_POOL_SIZE": "fast"})
# ["THREAD_POOL_SIZE: expected type int, got str ('fast')"]

errors = validate_settings({"EMAIL_PORT": 99999})
# ["EMAIL_PORT: value 99999 is above maximum 65535"]

errors = validate_settings({"SECRET_KEY": "", "DEBUG": False})
# ["SECRET_KEY: required setting is not set"]
```

---

## Django Migration Guide

Mapping Django settings to their HyperDjango equivalents:

| Django Setting                      | HyperDjango Setting                                | Notes                                                      |
| ----------------------------------- | -------------------------------------------------- | ---------------------------------------------------------- |
| `SECRET_KEY`                        | `HYPERDJANGO_SECRET_KEY`                           | Same purpose                                               |
| `DEBUG`                             | `HYPERDJANGO_DEBUG`                                | Same purpose                                               |
| `ALLOWED_HOSTS`                     | `HYPERDJANGO_ALLOWED_HOSTS`                        | Same purpose                                               |
| `DATABASES`                         | `HYPERDJANGO_DATABASE_URL`                         | Single URL instead of dict (PostgreSQL only)               |
| `CACHES`                            | `HYPERDJANGO_CACHE_BACKEND`                        | `"memory"` or `"database"`                                 |
| `EMAIL_HOST`                        | `HYPERDJANGO_EMAIL_HOST`                           | Same purpose                                               |
| `EMAIL_PORT`                        | `HYPERDJANGO_EMAIL_PORT`                           | Same purpose                                               |
| `EMAIL_HOST_USER`                   | `HYPERDJANGO_EMAIL_HOST_USER`                      | Same purpose                                               |
| `EMAIL_HOST_PASSWORD`               | `HYPERDJANGO_EMAIL_HOST_PASSWORD`                  | Same purpose                                               |
| `EMAIL_USE_TLS`                     | `HYPERDJANGO_EMAIL_USE_TLS`                        | Same purpose                                               |
| `EMAIL_USE_SSL`                     | `HYPERDJANGO_EMAIL_USE_SSL`                        | Same purpose                                               |
| `EMAIL_BACKEND`                     | `HYPERDJANGO_EMAIL_BACKEND`                        | `"smtp"`, `"console"`, `"memory"` (not class paths)        |
| `DEFAULT_FROM_EMAIL`                | `HYPERDJANGO_DEFAULT_FROM_EMAIL`                   | Same purpose                                               |
| `SERVER_EMAIL`                      | `HYPERDJANGO_SERVER_EMAIL`                         | Same purpose                                               |
| `STATIC_URL`                        | `HYPERDJANGO_STATIC_URL`                           | Same purpose                                               |
| `STATIC_ROOT`                       | `HYPERDJANGO_STATIC_ROOT`                          | Same purpose                                               |
| `STATICFILES_DIRS`                  | `HYPERDJANGO_STATICFILES_DIRS`                     | Same purpose                                               |
| `MEDIA_URL`                         | `HYPERDJANGO_MEDIA_URL`                            | Same purpose                                               |
| `MEDIA_ROOT`                        | `HYPERDJANGO_MEDIA_ROOT`                           | Same purpose                                               |
| `SESSION_COOKIE_AGE_SECONDS`                | `HYPERDJANGO_SESSION_COOKIE_AGE_SECONDS`                   | Same purpose                                               |
| `SESSION_COOKIE_SECURE`             | `HYPERDJANGO_SESSION_COOKIE_SECURE`                | Same purpose                                               |
| `SESSION_COOKIE_HTTPONLY`           | `HYPERDJANGO_SESSION_COOKIE_HTTPONLY`              | Same purpose                                               |
| `SESSION_COOKIE_SAMESITE`           | `HYPERDJANGO_SESSION_COOKIE_SAMESITE`              | Same purpose                                               |
| `SESSION_COOKIE_NAME`               | `HYPERDJANGO_SESSION_COOKIE_NAME`                  | Same purpose                                               |
| `SESSION_COOKIE_DOMAIN`             | `HYPERDJANGO_SESSION_COOKIE_DOMAIN`                | Same purpose                                               |
| `SESSION_COOKIE_PATH`               | `HYPERDJANGO_SESSION_COOKIE_PATH`                  | Same purpose                                               |
| `SESSION_EXPIRE_AT_BROWSER_CLOSE`   | `HYPERDJANGO_SESSION_EXPIRE_AT_BROWSER_CLOSE`      | Same purpose                                               |
| `SESSION_SAVE_EVERY_REQUEST`        | `HYPERDJANGO_SESSION_SAVE_EVERY_REQUEST`           | Same purpose                                               |
| `CSRF_COOKIE_SECURE`                | `HYPERDJANGO_CSRF_COOKIE_SECURE`                   | Same purpose                                               |
| `CSRF_COOKIE_HTTPONLY`              | `HYPERDJANGO_CSRF_COOKIE_HTTPONLY`                 | Same purpose                                               |
| `CSRF_COOKIE_SAMESITE`              | `HYPERDJANGO_CSRF_COOKIE_SAMESITE`                 | Same purpose                                               |
| `CSRF_COOKIE_DOMAIN`                | `HYPERDJANGO_CSRF_COOKIE_DOMAIN`                   | Same purpose                                               |
| `CSRF_COOKIE_NAME`                  | `HYPERDJANGO_CSRF_COOKIE_NAME`                     | Same purpose                                               |
| `CSRF_COOKIE_AGE_SECONDS`                   | `HYPERDJANGO_CSRF_COOKIE_AGE_SECONDS`                      | Same purpose                                               |
| `CSRF_TRUSTED_ORIGINS`              | `HYPERDJANGO_CSRF_TRUSTED_ORIGINS`                 | Same purpose                                               |
| `SECURE_SSL_REDIRECT`               | `HYPERDJANGO_SECURE_SSL_REDIRECT`                  | Same purpose                                               |
| `SECURE_HSTS_SECONDS`               | `HYPERDJANGO_SECURE_HSTS_SECONDS`                  | Same purpose                                               |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS`    | `HYPERDJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS`       | Same purpose                                               |
| `SECURE_HSTS_PRELOAD`               | `HYPERDJANGO_SECURE_HSTS_PRELOAD`                  | Same purpose                                               |
| `SECURE_CONTENT_TYPE_NOSNIFF`       | `HYPERDJANGO_SECURE_CONTENT_TYPE_NOSNIFF`          | Same purpose                                               |
| `SECURE_REFERRER_POLICY`            | `HYPERDJANGO_SECURE_REFERRER_POLICY`               | Same purpose                                               |
| `SECURE_PROXY_SSL_HEADER`           | `HYPERDJANGO_SECURE_PROXY_SSL_HEADER`              | String header name instead of tuple                        |
| `SECURE_REDIRECT_EXEMPT`            | `HYPERDJANGO_SECURE_REDIRECT_EXEMPT`               | Same purpose                                               |
| `SECURE_SSL_HOST`                   | `HYPERDJANGO_SECURE_SSL_HOST`                      | Same purpose                                               |
| `SECURE_CROSS_ORIGIN_OPENER_POLICY` | `HYPERDJANGO_SECURE_CROSS_ORIGIN_OPENER_POLICY`    | Same purpose                                               |
| `X_FRAME_OPTIONS`                   | `HYPERDJANGO_X_FRAME_OPTIONS`                      | Same purpose                                               |
| `PASSWORD_HASHERS`                  | `HYPERDJANGO_PASSWORD_HASHER`                      | Single string, `argon2id` only (not a list of class paths) |
| `LOGIN_URL`                         | `HYPERDJANGO_LOGIN_URL`                            | Same purpose                                               |
| `LOGIN_REDIRECT_URL`                | `HYPERDJANGO_LOGIN_REDIRECT_URL`                   | Same purpose                                               |
| `LOGOUT_REDIRECT_URL`               | `HYPERDJANGO_LOGOUT_REDIRECT_URL`                  | Same purpose                                               |
| `PASSWORD_RESET_TIMEOUT_SECONDS`            | `HYPERDJANGO_PASSWORD_RESET_TIMEOUT_SECONDS`               | Same purpose                                               |
| `AUTH_PASSWORD_VALIDATORS`          | `HYPERDJANGO_AUTH_PASSWORD_VALIDATORS`             | Same purpose                                               |
| `LOGGING`                           | `HYPERDJANGO_LOG_LEVEL` + `HYPERDJANGO_LOG_FORMAT` | Simplified: level + format instead of dict config          |
| `APPEND_SLASH`                      | `HYPERDJANGO_APPEND_SLASH`                         | Same purpose                                               |
| `PREPEND_WWW`                       | `HYPERDJANGO_PREPEND_WWW`                          | Same purpose                                               |
| `USE_X_FORWARDED_HOST`              | `HYPERDJANGO_USE_X_FORWARDED_HOST`                 | Same purpose                                               |
| `USE_X_FORWARDED_PORT`              | `HYPERDJANGO_USE_X_FORWARDED_PORT`                 | Same purpose                                               |
| `ADMINS`                            | `HYPERDJANGO_ADMINS`                               | Same purpose                                               |
| `MANAGERS`                          | `HYPERDJANGO_MANAGERS`                             | Same purpose                                               |
| `DISALLOWED_USER_AGENTS`            | `HYPERDJANGO_DISALLOWED_USER_AGENTS`               | Same purpose                                               |
| `FILE_UPLOAD_MAX_MEMORY_SIZE`       | `HYPERDJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE`          | Same purpose                                               |
| `DATA_UPLOAD_MAX_NUMBER_FIELDS`     | `HYPERDJANGO_DATA_UPLOAD_MAX_NUMBER_FIELDS`        | Same purpose                                               |
| `FILE_UPLOAD_TEMP_DIR`              | `HYPERDJANGO_FILE_UPLOAD_TEMP_DIR`                 | Same purpose                                               |
| `FILE_UPLOAD_PERMISSIONS`           | `HYPERDJANGO_FILE_UPLOAD_PERMISSIONS`              | Same purpose                                               |
| `FILE_UPLOAD_DIRECTORY_PERMISSIONS` | `HYPERDJANGO_FILE_UPLOAD_DIRECTORY_PERMISSIONS`    | Same purpose                                               |
| `LANGUAGE_CODE`                     | `HYPERDJANGO_LANGUAGE_CODE`                        | Same purpose                                               |
| `TIME_ZONE`                         | `HYPERDJANGO_TIME_ZONE`                            | Same purpose                                               |
| `USE_TZ`                            | `HYPERDJANGO_USE_TZ`                               | Same purpose                                               |
| `DATE_FORMAT`                       | `HYPERDJANGO_DATE_FORMAT`                          | Same purpose                                               |
| `DATETIME_FORMAT`                   | `HYPERDJANGO_DATETIME_FORMAT`                      | Same purpose                                               |
| `TIME_FORMAT`                       | `HYPERDJANGO_TIME_FORMAT`                          | Same purpose                                               |
| `DATE_INPUT_FORMATS`                | `HYPERDJANGO_DATE_INPUT_FORMATS`                   | Same purpose                                               |
| `DATETIME_INPUT_FORMATS`            | `HYPERDJANGO_DATETIME_INPUT_FORMATS`               | Same purpose                                               |
| `MESSAGE_LEVEL`                     | `HYPERDJANGO_MESSAGE_LEVEL`                        | Same purpose                                               |
| `MESSAGE_TAGS`                      | `HYPERDJANGO_MESSAGE_TAGS`                         | Same purpose                                               |

### Key Differences from Django

1. **Single database URL** instead of Django's `DATABASES` dict -- PostgreSQL only via pg.zig
2. **PostgreSQL UNLOGGED tables for caching** -- use `CACHE_BACKEND = "database"`
3. **No class paths for backends** -- use simple strings (`"smtp"`, `"console"`, `"memory"`)
4. **argon2id only** -- no weaker password hashers (bcrypt, pbkdf2, scrypt)
5. **Environment-first** -- all settings configurable via `HYPER_*` env vars and `.env` files
6. **Flat settings** -- no nested dicts (each setting is a single value with its own name)
7. **Built-in validation** -- `validate_settings()` checks types, ranges, and choices at startup
