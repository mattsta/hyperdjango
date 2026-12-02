# CSRF Protection

Cross-Site Request Forgery protection for POST, PUT, PATCH, and DELETE requests.

## What is CSRF

CSRF is an attack where a malicious website tricks a user's browser into making requests to your application using the user's existing session cookies. For example, a hidden form on `evil.com` could submit a POST request to `yourapp.com/transfer-money` -- and because the browser automatically attaches cookies, the request would be authenticated as the victim.

CSRF protection works by requiring a secret token that the malicious site cannot know. Only pages served by your own application have access to the token, so forged cross-origin requests are rejected.

## How It Works

1. **Token generation**: When CSRFMiddleware is active, a cryptographic token is generated per session. The token is derived from the session secret using HMAC-SHA256, so it is unpredictable and tied to the session.
2. **Token delivery**: The token is rendered into your page as the template variable `{{ csrf_token }}` — use it for a hidden form field AND for JavaScript (e.g. `<meta name="csrf-token" content="{{ csrf_token }}">`, then read it in JS). A `csrftoken` cookie is also set for the double-submit comparison, but it is **HttpOnly by default** (`CSRF_COOKIE_HTTPONLY=True`), so JavaScript cannot read it — get the token from the rendered template variable, not from the cookie. (Set `CSRF_COOKIE_HTTPONLY=False` only if you specifically need JS to read the cookie.)
3. **Token submission**: On form submission, the token is sent back as either a hidden form field (`_csrf_token`) or an HTTP header (`X-CSRFToken`).
4. **Validation**: The middleware compares the submitted token against the expected value. If they do not match (or if no token is submitted), the request is rejected with HTTP 403 Forbidden.

## Setup

An application that uses the standard stack gets CSRF with its session — there
is nothing to add. `use_web_stack(app, profile, session=...)` installs the
middleware whenever a session is given, tells it which cookie is the session
(`session_cookies`), and for `WebProfile.API` checks only the writes that
carry that cookie (`ambient_only`, below).

Installed by hand:

```python
from hyperdjango.standalone_middleware import CSRFMiddleware

app.use(CSRFMiddleware())
```

### CSRFMiddleware parameters

| Parameter         | Type             | Default             | Description                                                                         |
| ----------------- | ---------------- | ------------------- | ----------------------------------------------------------------------------------- |
| `secret`          | `str`            | `SECRET_KEY`        | Key the token's HMAC signature is made with. Must be kept secret.                   |
| `field_name`      | `str`            | `"_csrf_token"`     | Form field a form post sends the token in                                           |
| `header_name`     | `str \| None`    | `CSRF_HEADER_NAME`  | Header a script sends the token in (`X-CSRFToken`)                                  |
| `cookie_name`     | `str \| None`    | `CSRF_COOKIE_NAME`  | Cookie the token is set in (`csrftoken`)                                            |
| `exempt_paths`    | `set[str]`       | empty               | Exact paths that skip the check                                                     |
| `exempt_prefixes` | `set[str]`       | empty               | Path prefixes that skip the check, matched on a segment boundary                    |
| `session_cookies` | `frozenset[str]` | empty               | The cookies that carry the caller's identity                                        |
| `ambient_only`    | `bool`           | `False`             | Check only unsafe requests that carry one of `session_cookies`; requires them       |

The cookie attributes (`cookie_domain`, `cookie_path`, `cookie_age`,
`cookie_secure`, `cookie_httponly`, `cookie_samesite`) and `trusted_origins`
default to their `CSRF_*` settings.

## Safe Methods

CSRF validation only applies to state-changing HTTP methods:

| Method    | CSRF Required |
| --------- | ------------- |
| `GET`     | No            |
| `HEAD`    | No            |
| `OPTIONS` | No            |
| `TRACE`   | No            |
| `POST`    | **Yes**       |
| `PUT`     | **Yes**       |
| `PATCH`   | **Yes**       |
| `DELETE`  | **Yes**       |

GET, HEAD, OPTIONS, and TRACE are considered "safe" methods because they should not cause side effects. These requests pass through the middleware without any token check.

## In Templates

Include the CSRF token in every form that uses POST (or PUT/PATCH/DELETE):

```html
<form method="post" action="/submit">
  <input type="hidden" name="_csrf_token" value="{{ csrf_token }}" />
  <input type="text" name="message" />
  <button type="submit">Send</button>
</form>
```

The `csrf_token` variable is automatically available in the template context when CSRFMiddleware is active. You do not need to pass it manually from your view.

The default form field name is `_csrf_token` (`field_name`), the default cookie is `csrftoken` (`CSRF_COOKIE_NAME`) and the default header is `X-CSRFToken` (`CSRF_HEADER_NAME`).

### The first visit

A visitor who arrives with no CSRF cookie still renders a real token. On a safe request the middleware mints the token, publishes it on `request.cookies[CSRF_COOKIE_NAME]` **before** the handler runs, and sets the same value as a cookie on the response — so the form in that very first response carries the token its POST will be validated against. Read the token from `request.cookies` in a handler or context processor and it is never empty:

```python
context["csrf_token"] = request.cookies.get("csrftoken", "")
```

### Multiple forms on one page

Each form needs its own hidden input, but they all use the same token value:

```html
<form method="post" action="/create">
  <input type="hidden" name="_csrf_token" value="{{ csrf_token }}" />
  <input type="text" name="title" />
  <button type="submit">Create</button>
</form>

<form method="post" action="/delete/{{ item.id }}">
  <input type="hidden" name="_csrf_token" value="{{ csrf_token }}" />
  <button type="submit">Delete</button>
</form>
```

## For AJAX/JavaScript Requests

For JavaScript-initiated requests (fetch, XMLHttpRequest), send the token in the `X-CSRFToken` header instead of a form field.

### Reading the token

The token is available from a cookie or a meta tag. The meta tag approach is recommended:

```html
<!-- In your base template <head> -->
<meta name="csrf-token" content="{{ csrf_token }}" />
```

```javascript
// Read token from meta tag
const token = document.querySelector('meta[name="csrf-token"]').content;

fetch("/api/items", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "X-CSRFToken": token,
  },
  body: JSON.stringify({ name: "New Item" }),
});
```

### Reading from cookie

Only with `CSRF_COOKIE_HTTPONLY=False` (the cookie is HttpOnly by default, so script cannot read it) can the token be read from the `csrftoken` cookie instead:

```javascript
function getCsrfToken() {
  const match = document.cookie.match(/csrftoken=([^;]+)/);
  return match ? match[1] : null;
}

fetch("/api/items", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "X-CSRFToken": getCsrfToken(),
  },
  body: JSON.stringify({ name: "New Item" }),
});
```

### Global fetch wrapper

To avoid repeating the header on every request, create a wrapper:

```javascript
const csrfToken = document.querySelector('meta[name="csrf-token"]').content;

async function apiFetch(url, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    "X-CSRFToken": csrfToken,
    ...options.headers,
  };
  return fetch(url, { ...options, headers });
}

// Usage
await apiFetch("/api/items", {
  method: "POST",
  body: JSON.stringify({ name: "New Item" }),
});
```

## Callers that carry no cookie: `ambient_only`

CSRF is an attack on a credential the browser attaches by itself — a cookie. A
caller that authenticates with an API key or a Bearer token sends it
explicitly, and a forged cross-site request cannot. So an API does not exempt
its key-authenticated paths; it names its session cookie and checks only the
writes that carry it:

```python
CSRFMiddleware(session_cookies=frozenset({"session"}), ambient_only=True)
```

A write with no session cookie passes (its key or token is checked by the
authentication that follows); a write that carries the session cookie must
echo the token like any browser write. `use_web_stack(..., WebProfile.API,
session=...)` configures exactly this, so one path serves a browser session and
an API key alike without an exemption list to keep in step with the routes.

## Exempt Paths

A path is exempt only when no caller of it uses a cookie identity — a webhook
whose request is verified by its signature (Stripe, GitHub):

```python
app.use(CSRFMiddleware(exempt_paths={"/hooks/stripe", "/hooks/github"}))
```

`exempt_prefixes` exempts a subtree, matched on a segment boundary
(`"/hooks"` exempts `/hooks/stripe`, not `/hookshot`). Through the web stack,
pass `csrf_exempt_paths=` / `csrf_exempt_prefixes=`. Never exempt a path a
browser session reaches — a form in your own pages, or a JSON endpoint your
pages call with the session cookie.

## Token Validation Flow

On an unsafe request the middleware:

1. reads the submitted token — the `X-CSRFToken` header, else the
   `_csrf_token` form field;
2. compares it with the `csrftoken` cookie (constant time);
3. verifies the server's HMAC signature on both, so only a token this server
   minted is accepted — a planted cookie echoed in the header is not.

A missing token, a mismatch, or a signature that does not verify is a 403.

### The 403 response

A refusal is the platform's unified error body, `application/json`, its
`detail` naming which check failed — `CSRF token missing`, `CSRF token
mismatch` or `CSRF token invalid` (a signature that does not verify):

```json
{ "detail": "CSRF token missing", "status": 403 }
```

Each refusal also counts in `hyperdjango_csrf_violations_total{reason}` and,
when a SecurityLog is configured, records a `CSRF_VIOLATION` event.

## CSRF for Forms vs APIs

| Scenario                   | Authentication         | CSRF Needed | Approach                                  |
| -------------------------- | ---------------------- | ----------- | ----------------------------------------- |
| HTML form                  | Session cookie         | **Yes**     | Hidden `_csrf_token` field                |
| AJAX from same-origin page | Session cookie         | **Yes**     | `X-CSRFToken` header                      |
| API with API key           | API key header         | No          | `ambient_only` (the API web stack's)      |
| OAuth2 API                 | Bearer token           | No          | `ambient_only` (the API web stack's)      |
| Webhook                    | Signature verification | No          | Exempt the path                           |

The rule: if the request is authenticated via cookies that the browser sends automatically, you need CSRF. If the request requires a manually-attached credential (API key, Bearer token), you do not.

## SameSite Cookie Protection

In addition to CSRF tokens, the session cookie carries `SameSite=Lax` for defense in depth. This tells the browser not to send the cookie on cross-origin POST requests. It is the default of the `SESSION_COOKIE_SAMESITE` setting (and `SESSION_COOKIE_HTTPONLY` and `SESSION_COOKIE_SECURE` both default to `True`), so the one line an application writes carries it:

```python
app.use(SessionAuth.from_settings())
```

`SameSite=Lax` allows the cookie to be sent on top-level GET navigations (clicking a link to your site) but blocks it on cross-origin form submissions and AJAX requests. This stops most CSRF attacks at the browser level, before the token check even runs.

**Important**: SameSite is a defense-in-depth measure, not a replacement for CSRF tokens. Older browsers may not support it, and there are edge cases (e.g., same-site subdomains) where it does not fully protect.

## Testing with CSRF

`TestClient` runs the application's whole middleware chain, CSRF included —
there is no switch that turns the check off, so a test exercises exactly what a
browser meets. Its cookie jar keeps the `csrftoken` cookie a safe request
minted, and `client.cookie("csrftoken")` reads it back to echo in the header:

```python
from hyperdjango.testing import TestClient


def test_csrf_is_enforced():
    client = TestClient(app)
    # A safe request mints the token cookie.
    client.get("/")
    token = client.cookie("csrftoken")

    # Without the header the write is refused...
    assert client.post("/api/items", json={"name": "Widget"}).status == 403

    # ...and with it, accepted.
    created = client.post(
        "/api/items", json={"name": "Widget"}, headers={"X-CSRFToken": token}
    )
    assert created.status == 201
```

A form post sends the token as the `_csrf_token` field instead:
`client.post("/items", data={"name": "Widget", "_csrf_token": token})`.

## Common CSRF Errors and Solutions

### "CSRF token missing or invalid" on form submission

**Cause**: The hidden `_csrf_token` input is missing from the form.

**Fix**: Add the hidden field:

```html
<input type="hidden" name="_csrf_token" value="{{ csrf_token }}" />
```

### "CSRF token missing or invalid" on AJAX request

**Cause**: The `X-CSRFToken` header is not being sent.

**Fix**: Add the header to your fetch call:

```javascript
headers: { "X-CSRFToken": token }
```

### CSRF errors after deploying a new version

**Cause**: The `secret` key changed between deployments, invalidating all existing tokens.

**Fix**: Keep the `secret` stable across deployments. Store it in an environment variable, not in code.

### CSRF errors in iframe or cross-origin context

**Cause**: The browser is blocking the cookie due to SameSite policy.

**Fix**: If you legitimately need cross-origin form submission (rare), you may need to adjust the SameSite setting. In most cases, cross-origin form submission is exactly what CSRF protection is designed to block -- verify this is not an actual attack.

### CSRF errors with file uploads

**Cause**: Multipart form data must include the `_csrf_token` field like any other form field.

**Fix**: The hidden input works the same way in multipart forms:

```html
<form method="post" action="/upload" enctype="multipart/form-data">
  <input type="hidden" name="_csrf_token" value="{{ csrf_token }}" />
  <input type="file" name="document" />
  <button type="submit">Upload</button>
</form>
```

## Security Notes

- Always use HTTPS in production -- CSRF tokens can be intercepted over HTTP
- The `secret` parameter must be kept confidential. If it leaks, an attacker can forge valid tokens.
- API endpoints using Bearer tokens or API keys do not need CSRF -- the token itself proves the request is intentional
- CSRF protects against attacks where a malicious site triggers requests using the user's browser cookies
- Rotate your secret key if you suspect it has been compromised. This will invalidate all active sessions and tokens.
