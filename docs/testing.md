# Testing

HyperDjango provides a complete testing toolkit: an in-process HTTP client, a
base test class with database transaction isolation, WebSocket testing utilities,
and a rich set of assertion helpers. No server is started, no sockets are opened
-- every request is dispatched directly to your application in the same process.

```python
from hyperdjango.testing import TestClient, TestCase, TestWebSocket
```

---

## TestClient

`TestClient` is a synchronous HTTP client that dispatches requests directly to a
`HyperApp` instance. It handles cookie persistence, authentication headers,
JSON serialization, form encoding, and multipart file uploads automatically.

### Creating a Client

```python
from hyperdjango.testing import TestClient
from myapp import app

client = TestClient(app)
```

The `app` argument is a `HyperApp` instance. The client stores cookies across
requests (just like a browser), so session-based authentication works without
any extra configuration.

### Constructor

```python
TestClient(app, *, offload_timeout_seconds=DEFAULT_OFFLOAD_TIMEOUT_SECONDS)
```

| Parameter                 | Type       | Description                               |
| ------------------------- | ---------- | ----------------------------------------- |
| `app`                     | `HyperApp` | The application instance to test against. |
| `offload_timeout_seconds` | `float`    | How long a request may take when the client is called from inside a running event loop (default `DEFAULT_OFFLOAD_TIMEOUT_SECONDS`, 60 s). Must be positive. |

The client initializes with an empty cookie jar and no default headers.

Called from synchronous code (the usual case), a request completes on the
calling thread. Called from inside a running event loop — a sync client used
in an `async def` test — it cannot block that loop, so it completes the
request on a shared offload thread and waits at most
`offload_timeout_seconds`. A handler that has not finished by then raises
`TestClientRequestTimedOut` (a `TimeoutError`) naming the method, the path and
the bound, instead of holding the test forever. The handler keeps running on
the offload thread, so treat the error as the test's failure, not something to
retry. A handler that raises `TimeoutError` itself is answered as the app
answers any exception — its 500 — never mistaken for the bound.

---

## HTTP Methods

Every method returns a `TestResponse` object (documented below). All methods
are synchronous -- the client handles the async-to-sync bridge internally.

### `get(path, headers=None, **kwargs)`

Send a GET request.

```python
def get(
    self,
    path: str,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> TestResponse
```

| Parameter | Type                     | Default  | Description                                  |
| --------- | ------------------------ | -------- | -------------------------------------------- |
| `path`    | `str`                    | required | URL path, optionally including query string. |
| `headers` | `dict[str, str] \| None` | `None`   | Additional request headers.                  |

Query parameters can be included directly in the path:

```python
# Query string in the path
resp = client.get("/api/users?page=2&sort=name")
assert resp.ok

# Path without query
resp = client.get("/api/users")
```

**Example -- basic GET:**

```python
@app.get("/hello")
async def hello(request):
    return {"message": "Hello, World!"}


resp = client.get("/hello")
assert resp.status == 200
assert resp.json() == {"message": "Hello, World!"}
```

**Example -- GET with custom headers:**

```python
resp = client.get(
    "/api/data",
    headers={
        "Accept": "application/json",
        "X-Request-ID": "test-123",
    },
)
assert resp.ok
```

---

### `post(path, json=None, data=None, headers=None, **kwargs)`

Send a POST request. Supports JSON bodies, form-encoded data, raw bytes, and
multipart file uploads.

```python
def post(
    self,
    path: str,
    json: Any | None = None,
    data: dict[str, str] | bytes | str | None = None,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> TestResponse
```

| Parameter | Type                           | Default  | Description                                                     |
| --------- | ------------------------------ | -------- | --------------------------------------------------------------- |
| `path`    | `str`                          | required | URL path.                                                       |
| `json`    | `Any \| None`                  | `None`   | Body serialized as JSON. Sets `Content-Type: application/json`. |
| `data`    | `dict \| bytes \| str \| None` | `None`   | Form data (dict), raw bytes, or raw string body.                |
| `headers` | `dict[str, str] \| None`       | `None`   | Additional request headers.                                     |
| `files`   | `dict[str, tuple] \| None`     | `None`   | Multipart file uploads (passed via `**kwargs`).                 |

When `json` is provided, it takes precedence over `data`. When `data` is a dict,
the body is form-encoded with `Content-Type: application/x-www-form-urlencoded`.

**Example -- POST with JSON:**

```python
@app.post("/api/users")
async def create_user(request):
    body = await request.json()
    return Response.json({"id": 1, "name": body["name"]}, status=201)


resp = client.post("/api/users", json={"name": "Alice", "email": "alice@example.com"})
assert resp.status == 201
assert resp.json()["name"] == "Alice"
```

**Example -- POST with form data:**

```python
resp = client.post(
    "/login",
    data={
        "username": "admin",
        "password": "secret",
    },
)
assert resp.status == 200
```

**Example -- POST with raw bytes:**

```python
resp = client.post(
    "/api/raw",
    data=b"\x00\x01\x02",
    headers={
        "Content-Type": "application/octet-stream",
    },
)
```

---

### `put(path, json=None, data=None, headers=None, **kwargs)`

Send a PUT request. Parameters are identical to `post()`.

```python
def put(
    self,
    path: str,
    json: Any | None = None,
    data: dict[str, str] | bytes | str | None = None,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> TestResponse
```

| Parameter | Type                           | Default  | Description                 |
| --------- | ------------------------------ | -------- | --------------------------- |
| `path`    | `str`                          | required | URL path.                   |
| `json`    | `Any \| None`                  | `None`   | Body serialized as JSON.    |
| `data`    | `dict \| bytes \| str \| None` | `None`   | Form data or raw body.      |
| `headers` | `dict[str, str] \| None`       | `None`   | Additional request headers. |

**Example:**

```python
resp = client.put(
    "/api/users/1", json={"name": "Alice Updated", "email": "new@example.com"}
)
assert resp.ok
assert resp.json()["name"] == "Alice Updated"
```

---

### `patch(path, json=None, data=None, headers=None, **kwargs)`

Send a PATCH request for partial updates. Parameters are identical to `post()`.

```python
def patch(
    self,
    path: str,
    json: Any | None = None,
    data: dict[str, str] | bytes | str | None = None,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> TestResponse
```

| Parameter | Type                           | Default  | Description                 |
| --------- | ------------------------------ | -------- | --------------------------- |
| `path`    | `str`                          | required | URL path.                   |
| `json`    | `Any \| None`                  | `None`   | Body serialized as JSON.    |
| `data`    | `dict \| bytes \| str \| None` | `None`   | Form data or raw body.      |
| `headers` | `dict[str, str] \| None`       | `None`   | Additional request headers. |

**Example:**

```python
resp = client.patch("/api/users/1", json={"email": "updated@example.com"})
assert resp.ok
```

---

### `delete(path, headers=None, **kwargs)`

Send a DELETE request.

```python
def delete(
    self,
    path: str,
    headers: dict[str, str] | None = None,
    **kwargs,
) -> TestResponse
```

| Parameter | Type                     | Default  | Description                 |
| --------- | ------------------------ | -------- | --------------------------- |
| `path`    | `str`                    | required | URL path.                   |
| `headers` | `dict[str, str] \| None` | `None`   | Additional request headers. |

**Example:**

```python
resp = client.delete("/api/users/1")
assert resp.status == 204
```

---

### `request(method, path, **kwargs)`

The low-level method that all HTTP method helpers delegate to. Use this for
custom HTTP methods or when you need full control.

```python
def request(
    self,
    method: str,
    path: str,
    json: Any | None = None,
    data: dict[str, str] | bytes | str | None = None,
    files: dict[str, tuple[str, bytes, str]] | None = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> TestResponse
```

| Parameter      | Type                           | Default  | Description                                             |
| -------------- | ------------------------------ | -------- | ------------------------------------------------------- |
| `method`       | `str`                          | required | HTTP method (`"GET"`, `"POST"`, `"OPTIONS"`, etc).      |
| `path`         | `str`                          | required | URL path. May include `?query_string`.                  |
| `json`         | `Any \| None`                  | `None`   | JSON-serializable body.                                 |
| `data`         | `dict \| bytes \| str \| None` | `None`   | Form data or raw body.                                  |
| `files`        | `dict[str, tuple] \| None`     | `None`   | Multipart file uploads.                                 |
| `headers`      | `dict[str, str] \| None`       | `None`   | Request headers (merged with defaults).                 |
| `query_string` | `str`                          | `""`     | Explicit query string (overridden if `?` is in `path`). |

**Body encoding priority:**

1. If `json` is provided, the body is `json.dumps(json).encode()` with `Content-Type: application/json`.
2. If `files` is provided, a multipart body is built containing both `data` fields and `files`.
3. If `data` is a `dict`, it is form-encoded with `Content-Type: application/x-www-form-urlencoded`.
4. If `data` is `bytes` or `str`, it is sent as-is.

**Example -- custom HTTP method:**

```python
resp = client.request("OPTIONS", "/api/users")
assert "Allow" in resp.headers
```

---

## TestResponse

Every client method returns a `TestResponse` object that wraps the raw
`Response` with convenience accessors.

### Attribute Reference

| Attribute / Method | Type             | Description                                                                                                                                                                                            |
| ------------------ | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `status`           | `int`            | HTTP status code (e.g. `200`, `404`, `500`).                                                                                                                                                           |
| `ok`               | `bool`           | `True` if status is in the `2xx` range.                                                                                                                                                                |
| `body`             | `bytes`          | Raw response body as bytes.                                                                                                                                                                            |
| `text()`           | `str`            | Body decoded as UTF-8 string.                                                                                                                                                                          |
| `json()`           | `Any`            | Body parsed as JSON (returns `dict`, `list`, etc). Raises `ValueError` when the body is not JSON, quoting the status and the start of the body — so an HTML error page or an empty `204` names itself. |
| `headers`          | `dict[str, str]` | Response headers.                                                                                                                                                                                      |

### Checking Status

```python
resp = client.get("/api/users")

# Boolean check
assert resp.ok  # True for any 2xx

# Exact status
assert resp.status == 200

# Check for specific error codes
resp = client.get("/nonexistent")
assert resp.status == 404
assert not resp.ok
```

### Reading the Body

```python
# As JSON
data = resp.json()
assert data["users"][0]["name"] == "Alice"

# As text
html = resp.text()
assert "<h1>Welcome</h1>" in html

# As raw bytes
raw = resp.body
assert raw.startswith(b"\x89PNG")
```

### Inspecting Headers

```python
resp = client.get("/api/data")
assert resp.headers["content-type"] == "application/json"
assert "x-request-id" in resp.headers
```

---

## Authentication Helpers

The `TestClient` provides multiple authentication strategies. Cookies persist
across requests automatically, so session-based auth works out of the box.

### Session Authentication (Cookie-Based)

Post to your login endpoint directly. Cookies are stored and sent on all
subsequent requests:

```python
# Login via your app's login endpoint
client.post("/login", json={"username": "admin", "password": "secret"})

# All subsequent requests include the session cookie
resp = client.get("/dashboard")
assert resp.ok

# Verify protected content is accessible
resp = client.get("/api/me")
assert resp.json()["username"] == "admin"
```

### `set_auth(token, scheme="Bearer")`

Set an `Authorization` header for all subsequent requests. Returns `self` for
chaining.

```python
def set_auth(self, token: str, scheme: str = "Bearer") -> TestClient
```

| Parameter | Type  | Default    | Description                  |
| --------- | ----- | ---------- | ---------------------------- |
| `token`   | `str` | required   | The token value.             |
| `scheme`  | `str` | `"Bearer"` | Authorization scheme prefix. |

**Example:**

```python
# Bearer token (default)
client.set_auth("eyJhbGciOi...")
resp = client.get("/api/protected")
# Sends: Authorization: Bearer eyJhbGciOi...

# Custom scheme
client.set_auth("my-token", scheme="Token")
resp = client.get("/api/protected")
# Sends: Authorization: Token my-token
```

### `set_api_key(key, header="x-api-key")`

Set an API key header for all subsequent requests. Returns `self` for chaining.

```python
def set_api_key(self, key: str, header: str = "x-api-key") -> TestClient
```

| Parameter | Type  | Default       | Description         |
| --------- | ----- | ------------- | ------------------- |
| `key`     | `str` | required      | The API key value.  |
| `header`  | `str` | `"x-api-key"` | Header name to use. |

**Example:**

```python
client.set_api_key("sk_live_abc123")
resp = client.get("/api/data")
# Sends: x-api-key: sk_live_abc123

# Custom header name
client.set_api_key("my-key", header="X-Custom-Auth")
# Sends: X-Custom-Auth: my-key
```

### `clear_auth()`

Remove all authentication headers (`authorization` and `x-api-key`). Returns
`self` for chaining.

```python
client.set_auth("token123")
client.get("/api/data")  # authenticated

client.clear_auth()
resp = client.get("/api/data")  # unauthenticated
assert resp.status == 401
```

### `login_oauth2(provider, user_data)`

Simulate a complete OAuth2 login without going through the redirect flow. This
creates a session directly with the given provider and user data, as if the user
completed the full OAuth2 authorization code exchange.

```python
def login_oauth2(self, provider: str, user_data: dict) -> TestClient
```

| Parameter   | Type   | Description                                         |
| ----------- | ------ | --------------------------------------------------- |
| `provider`  | `str`  | OAuth2 provider name (e.g. `"google"`, `"github"`). |
| `user_data` | `dict` | User profile data from the provider.                |

Requires `SessionAuth` middleware to be registered on the app.

**Example:**

```python
client.login_oauth2(
    "google",
    {
        "email": "alice@gmail.com",
        "name": "Alice",
        "sub": "google-id-123",
    },
)

# Session cookie is set -- subsequent requests are authenticated
resp = client.get("/dashboard")
assert resp.ok
assert resp.json()["email"] == "alice@gmail.com"
```

### `reset_cookies()`

Clear all stored cookies. This effectively logs the user out of session-based
authentication.

```python
client.reset_cookies()
resp = client.get("/dashboard")
assert resp.status == 401  # no longer authenticated
```

### Setting Custom Headers Per-Request

Any request method accepts a `headers` parameter that is merged with default
headers for that single request:

```python
# One-off custom header
resp = client.get(
    "/api/data",
    headers={
        "Authorization": "Bearer one-time-token",
        "Accept-Language": "fr",
    },
)

# Default headers still apply to other requests
resp = client.get("/api/other")
```

---

## File Upload Testing

Multipart file uploads use the `files` parameter on `post()` (or `request()`).
Each entry is a tuple of `(filename, content_bytes, content_type)`.

### Single File Upload

```python
resp = client.post(
    "/upload",
    files={
        "document": ("report.pdf", b"%PDF-1.4 content here", "application/pdf"),
    },
)
assert resp.status == 201
assert resp.json()["filename"] == "report.pdf"
```

### Multiple File Uploads

```python
resp = client.post(
    "/upload-many",
    files={
        "photo": ("sunset.jpg", b"\xff\xd8\xff\xe0...", "image/jpeg"),
        "document": ("notes.txt", b"Meeting notes...", "text/plain"),
    },
)
assert resp.ok
```

### Files with Form Fields

When `files` is provided alongside `data`, both are included in the multipart
body:

```python
resp = client.post(
    "/upload",
    data={"title": "Q4 Report", "category": "finance"},
    files={
        "attachment": (
            "q4.xlsx",
            spreadsheet_bytes,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    },
)
assert resp.status == 201
```

### File Upload Format Reference

The `files` parameter is a dict where:

| Key        | Type                     | Description                               |
| ---------- | ------------------------ | ----------------------------------------- |
| field name | `str`                    | The form field name for the file input.   |
| value      | `tuple[str, bytes, str]` | `(filename, content_bytes, content_type)` |

The client builds a proper `multipart/form-data` body with a random boundary,
so your handler receives the file exactly as it would from a real browser upload.

---

## WebSocket Testing

`TestWebSocket` is a mock WebSocket connection for testing `@app.websocket`
handlers without a real server or network connection.

### Creating a TestWebSocket

```python
from hyperdjango.testing import TestWebSocket

ws = TestWebSocket()
```

### TestWebSocket API

| Method / Property                   | Type                 | Description                                           |
| ----------------------------------- | -------------------- | ----------------------------------------------------- |
| `await accept()`                    | `None`               | Mark the WebSocket as accepted.                       |
| `await send_text(data)`             | `None`               | Send a text message (queued for inspection).          |
| `await send_bytes(data)`            | `None`               | Send a binary message (queued for inspection).        |
| `await receive_text()`              | `str`                | Pop the next message from the receive queue as text.  |
| `await receive_bytes()`             | `bytes`              | Pop the next message from the receive queue as bytes. |
| `await close(code=1000, reason="")` | `None`               | Mark the WebSocket as closed.                         |
| `feed(*messages)`                   | `None`               | Pre-load messages into the receive queue.             |
| `accepted`                          | `bool`               | `True` if `accept()` was called.                      |
| `closed`                            | `bool`               | `True` if `close()` was called.                       |
| `sent_messages`                     | `list[str \| bytes]` | All messages sent via `send_text`/`send_bytes`.       |

### `accept()`

Mark the connection as accepted. Your handler should call this before sending
or receiving messages.

```python
ws = TestWebSocket()
assert not ws.accepted

await ws.accept()
assert ws.accepted
```

### `feed(*messages)`

Pre-load messages into the receive queue. This is the primary way to simulate
incoming client messages. Call `feed()` before calling `receive_text()` or
`receive_bytes()`.

```python
ws = TestWebSocket()
ws.feed("Hello", "World")

msg1 = await ws.receive_text()  # "Hello"
msg2 = await ws.receive_text()  # "World"
```

Messages are consumed in FIFO order. Calling `receive_text()` or
`receive_bytes()` on an empty queue raises `RuntimeError`.

### `send_text(data)` / `send_bytes(data)`

Queue an outgoing message. After your handler runs, inspect `sent_messages` to
verify what was sent:

```python
ws = TestWebSocket()
await ws.accept()
await ws.send_text("echo: Hello")
await ws.send_bytes(b"\x00\x01")

assert ws.sent_messages == ["echo: Hello", b"\x00\x01"]
```

### `close(code=1000, reason="")`

Mark the WebSocket as closed with an optional close code and reason.

```python
await ws.close(code=1001, reason="going away")
assert ws.closed
```

### Full WebSocket Test Example

```python
from hyperdjango.testing import TestWebSocket


async def test_echo_handler():
    """Test a WebSocket echo handler."""
    ws = TestWebSocket()

    # Pre-load messages the handler will receive
    ws.feed("Hello", "World")

    # Simulate handler logic
    await ws.accept()
    msg1 = await ws.receive_text()
    await ws.send_text(f"echo: {msg1}")
    msg2 = await ws.receive_text()
    await ws.send_text(f"echo: {msg2}")
    await ws.close()

    # Verify
    assert ws.accepted
    assert ws.closed
    assert ws.sent_messages == ["echo: Hello", "echo: World"]
```

### Testing with Channels

When testing pub/sub with the channel layer, use `InMemoryChannelLayer` for
isolation:

```python
from hyperdjango.channels import Channel, ChannelGroup, InMemoryChannelLayer


async def test_channel_broadcast():
    layer = InMemoryChannelLayer()

    # Create channels
    ch1 = Channel("user-1", layer)
    ch2 = Channel("user-2", layer)

    # Create a group and subscribe both
    group = ChannelGroup("chat-room", layer)
    await group.subscribe(ch1)
    await group.subscribe(ch2)

    # Publish to the group
    await group.publish({"type": "message", "text": "Hello everyone"})

    # Both channels receive the message
    msg1 = await ch1.receive()
    msg2 = await ch2.receive()
    assert msg1["text"] == "Hello everyone"
    assert msg2["text"] == "Hello everyone"
```

---

## TestCase

`TestCase` is a base class that provides database transaction isolation and
assertion helpers. Each test method runs inside a PostgreSQL `SAVEPOINT` that is
rolled back when the test finishes -- full isolation without manual cleanup.

### Basic Usage

```python
from hyperdjango.testing import TestCase
from myapp import app


class TestUsers(TestCase):
    db_url = "postgres://localhost/mydb_test"
    app = app  # optional: creates self.client

    async def asyncSetUp(self):
        """Runs before each test (inside savepoint)."""
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS users "
            "(id SERIAL PRIMARY KEY, name TEXT, email TEXT)"
        )

    async def test_create(self):
        await self.db.execute(
            "INSERT INTO users (name, email) VALUES ($1, $2)",
            "Alice",
            "alice@example.com",
        )
        rows = await self.db.query("SELECT * FROM users")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Alice")

    async def test_isolation(self):
        """Previous test's INSERT was rolled back automatically."""
        rows = await self.db.query("SELECT * FROM users")
        self.assertEqual(len(rows), 0)


# Run all tests
TestUsers.run_all()
```

### Class Attributes

| Attribute | Type                 | Description                                                               |
| --------- | -------------------- | ------------------------------------------------------------------------- |
| `app`     | `HyperApp \| None`   | If set, `self.client` is created as a `TestClient(app)` for each test.    |
| `db_url`  | `str`                | PostgreSQL connection URL. Also reads `DATABASE_URL` env var as fallback. |
| `db`      | `Database \| None`   | Database connection, set automatically during test execution.             |
| `client`  | `TestClient \| None` | Test client, set automatically if `app` is provided.                      |

### Lifecycle Methods

Tests are discovered and executed in alphabetical order. The lifecycle is:

```
asyncSetUpClass()           -- once per class
    BEGIN                   -- outer transaction
    for each test method:
        SAVEPOINT sp_xxx    -- isolation boundary
        asyncSetUp()        -- per-test setup
        test_xxx()          -- the test itself
        asyncTearDown()     -- per-test cleanup
        ROLLBACK TO sp_xxx  -- undo all changes
    ROLLBACK                -- undo outer transaction
asyncTearDownClass()        -- once per class
```

#### `asyncSetUp(self)`

Runs before each test method, inside the savepoint. Use this to create tables,
insert seed data, or configure per-test state.

```python
async def asyncSetUp(self):
    await self.db.execute(
        "CREATE TABLE IF NOT EXISTS products "
        "(id SERIAL PRIMARY KEY, name TEXT, price NUMERIC)"
    )
    await self.db.execute(
        "INSERT INTO products (name, price) VALUES ($1, $2)",
        "Widget",
        9.99,
    )
```

#### `asyncTearDown(self)`

Runs after each test method, still inside the savepoint (before rollback). Use
this for any cleanup that needs to happen before the savepoint rollback.

```python
async def asyncTearDown(self):
    # Cleanup temporary files, close connections, etc.
    pass
```

#### `asyncSetUpClass(cls)`

Class method. Runs once before all tests in the class, before the outer
transaction begins.

```python
@classmethod
async def asyncSetUpClass(cls):
    # One-time expensive setup
    pass
```

#### `asyncTearDownClass(cls)`

Class method. Runs once after all tests in the class, after the outer
transaction is rolled back.

```python
@classmethod
async def asyncTearDownClass(cls):
    # One-time cleanup
    pass
```

### Running Tests

```python
# Run all test_ methods in the class
TestUsers.run_all()
```

`run_all()` returns a tuple of `(passed, failed, errors)`:

```python
passed, failed, errors = TestUsers.run_all()
assert failed == 0
```

Output:

```
  PASS: test_create
  PASS: test_isolation

Results: 2 passed, 0 failed
```

---

## Assertions

### Value Assertions

All assertion methods accept an optional `msg` parameter for custom error
messages.

| Method                           | Description               |
| -------------------------------- | ------------------------- |
| `assertEqual(a, b)`              | `a == b`                  |
| `assertNotEqual(a, b)`           | `a != b`                  |
| `assertTrue(val)`                | `val` is truthy           |
| `assertFalse(val)`               | `val` is falsy            |
| `assertIsNone(val)`              | `val is None`             |
| `assertIsNotNone(val)`           | `val is not None`         |
| `assertIn(member, container)`    | `member in container`     |
| `assertNotIn(member, container)` | `member not in container` |
| `assertGreater(a, b)`            | `a > b`                   |
| `assertGreaterEqual(a, b)`       | `a >= b`                  |
| `assertLess(a, b)`               | `a < b`                   |
| `assertIsInstance(obj, cls)`     | `isinstance(obj, cls)`    |

**Examples:**

```python
self.assertEqual(user["name"], "Alice")
self.assertNotEqual(resp.status, 500)
self.assertTrue(resp.ok)
self.assertFalse(resp.json().get("is_admin"))
self.assertIsNone(resp.json().get("deleted_at"))
self.assertIsNotNone(resp.json().get("id"))
self.assertIn("alice", [u["name"] for u in users])
self.assertNotIn("admin", public_roles)
self.assertGreater(len(rows), 0)
self.assertGreaterEqual(resp.json()["count"], 10)
self.assertLess(resp.json()["latency_ms"], 100)
self.assertIsInstance(resp.json(), dict)
```

### Exception Assertion

Use `assertRaises` as a context manager to verify that specific exceptions
are raised:

```python
with self.assertRaises(ValueError):
    int("not_a_number")

with self.assertRaises(KeyError):
    d = {}
    _ = d["missing"]

# Access the exception after the block
ctx = self.assertRaises(ValueError)
with ctx:
    int("bad")
assert "invalid literal" in str(ctx.exception)
```

### Response Assertions

Purpose-built assertions for testing HTTP responses. These provide clear error
messages that include the actual status code and body content.

| Method                            | Description                                          |
| --------------------------------- | ---------------------------------------------------- |
| `assertOk(resp)`                  | Status is `2xx`.                                     |
| `assertStatus(resp, code)`        | Exact status code match.                             |
| `assertContains(resp, text)`      | Response body contains the given text.               |
| `assertNotContains(resp, text)`   | Response body does not contain the given text.       |
| `assertRedirects(resp, url)`      | Status is `3xx` and `Location` header matches `url`. |
| `assertJsonEqual(resp, expected)` | JSON body equals the expected dict/list.             |

**Examples:**

```python
resp = client.get("/api/users")
self.assertOk(resp)
self.assertStatus(resp, 200)

resp = client.get("/nonexistent")
self.assertStatus(resp, 404)
self.assertContains(resp, "not found")
self.assertNotContains(resp, "server error")

resp = client.get("/old-page")
self.assertRedirects(resp, "/new-page")

resp = client.get("/api/user/1")
self.assertJsonEqual(resp, {"id": 1, "name": "Alice"})
```

---

## Database Test Patterns

### Savepoint-Based Isolation

Every test method in a `TestCase` subclass runs inside a PostgreSQL `SAVEPOINT`.
When the test finishes (whether it passes or fails), the savepoint is rolled
back. This means:

- Each test starts with a clean database state.
- Tests cannot interfere with each other.
- No manual cleanup (`DELETE FROM ...`) is needed.
- Schema changes (`CREATE TABLE`, `ALTER TABLE`) inside tests are also rolled back.

```python
class TestOrders(TestCase):
    db_url = "postgres://localhost/mydb_test"

    async def asyncSetUp(self):
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS orders "
            "(id SERIAL PRIMARY KEY, total NUMERIC, status TEXT)"
        )

    async def test_create_order(self):
        await self.db.execute(
            "INSERT INTO orders (total, status) VALUES ($1, $2)", 99.99, "pending"
        )
        rows = await self.db.query("SELECT * FROM orders")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

    async def test_no_leakage(self):
        # The INSERT from test_create_order was rolled back
        rows = await self.db.query("SELECT * FROM orders")
        self.assertEqual(len(rows), 0)
```

### Testing with Real Data

HyperDjango tests use a real PostgreSQL database -- never mocks. This ensures
your SQL, constraints, indexes, and types are validated at test time.

```python
class TestConstraints(TestCase):
    db_url = "postgres://localhost/mydb_test"

    async def asyncSetUp(self):
        await self.db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id SERIAL PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                balance NUMERIC CHECK (balance >= 0)
            )
        """)

    async def test_unique_constraint(self):
        await self.db.execute(
            "INSERT INTO accounts (email, balance) VALUES ($1, $2)",
            "alice@example.com",
            100,
        )
        # Duplicate email raises an error
        with self.assertRaises(Exception):
            await self.db.execute(
                "INSERT INTO accounts (email, balance) VALUES ($1, $2)",
                "alice@example.com",
                200,
            )

    async def test_check_constraint(self):
        # Negative balance violates CHECK constraint
        with self.assertRaises(Exception):
            await self.db.execute(
                "INSERT INTO accounts (email, balance) VALUES ($1, $2)",
                "bob@example.com",
                -50,
            )
```

### Table Creation in Tests

Since savepoints roll back schema changes, you can create tables in
`asyncSetUp` and they will be cleaned up automatically:

```python
async def asyncSetUp(self):
    await self.db.execute("""
        CREATE TABLE IF NOT EXISTS temp_data (
            id SERIAL PRIMARY KEY,
            key TEXT NOT NULL,
            value JSONB
        )
    """)
```

Use `CREATE TABLE IF NOT EXISTS` to handle the case where the table already
exists from the class-level outer transaction.

### Transaction Testing

The test savepoint does not prevent you from testing your own transaction logic.
Nested `atomic()` blocks create additional savepoints within the test savepoint:

```python
class TestTransactions(TestCase):
    db_url = "postgres://localhost/mydb_test"

    async def asyncSetUp(self):
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS ledger (id SERIAL PRIMARY KEY, amount NUMERIC)"
        )

    async def test_atomic_rollback(self):
        """Test that a failed atomic block rolls back its changes."""
        await self.db.execute("INSERT INTO ledger (amount) VALUES ($1)", 100)

        try:
            async with self.db.atomic():
                await self.db.execute("INSERT INTO ledger (amount) VALUES ($1)", 200)
                raise ValueError("Simulated failure")
        except ValueError:
            pass

        # The 200 insert was rolled back, but the 100 insert remains
        rows = await self.db.query("SELECT * FROM ledger")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount"], 100)
```

**Key rules:**

- Do not call `BEGIN` or `COMMIT` in tests -- transactions are managed automatically.
- Nested `atomic()` blocks create additional savepoints within the test savepoint.
- Schema changes (`CREATE TABLE`, `ALTER TABLE`) inside tests are also rolled back.

---

## Fixtures and Test Data

### Creating Test Data in asyncSetUp

The simplest approach is to insert data directly in `asyncSetUp`. Since each
test gets a fresh savepoint, the data is always clean:

```python
class TestUserAPI(TestCase):
    db_url = "postgres://localhost/mydb_test"
    app = app

    async def asyncSetUp(self):
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS users "
            "(id SERIAL PRIMARY KEY, name TEXT, email TEXT, role TEXT)"
        )
        # Seed data for every test
        await self.db.execute(
            "INSERT INTO users (name, email, role) VALUES ($1, $2, $3)",
            "Alice",
            "alice@example.com",
            "admin",
        )
        await self.db.execute(
            "INSERT INTO users (name, email, role) VALUES ($1, $2, $3)",
            "Bob",
            "bob@example.com",
            "user",
        )

    async def test_list_users(self):
        resp = self.client.get("/api/users")
        self.assertOk(resp)
        self.assertEqual(len(resp.json()), 2)

    async def test_filter_admins(self):
        resp = self.client.get("/api/users?role=admin")
        self.assertOk(resp)
        users = resp.json()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["name"], "Alice")
```

### Factory Functions

For complex test data, use factory functions that create objects with sensible
defaults:

```python
async def create_user(db, name="Test User", email=None, role="user"):
    """Create a test user with defaults."""
    email = email or f"{name.lower().replace(' ', '.')}@example.com"
    await db.execute(
        "INSERT INTO users (name, email, role) VALUES ($1, $2, $3)",
        name,
        email,
        role,
    )
    rows = await db.query("SELECT * FROM users WHERE email = $1", email)
    return rows[0]


async def create_order(db, user_id, total=99.99, status="pending"):
    """Create a test order with defaults."""
    await db.execute(
        "INSERT INTO orders (user_id, total, status) VALUES ($1, $2, $3)",
        user_id,
        total,
        status,
    )
    rows = await db.query(
        "SELECT * FROM orders WHERE user_id = $1 ORDER BY id DESC LIMIT 1",
        user_id,
    )
    return rows[0]


class TestOrderWorkflow(TestCase):
    db_url = "postgres://localhost/mydb_test"

    async def asyncSetUp(self):
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS users "
            "(id SERIAL PRIMARY KEY, name TEXT, email TEXT, role TEXT)"
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS orders "
            "(id SERIAL PRIMARY KEY, user_id INT, total NUMERIC, status TEXT)"
        )

    async def test_user_places_order(self):
        user = await create_user(self.db, name="Alice")
        order = await create_order(self.db, user["id"], total=150.00)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["total"], 150.00)
```

### Shared Setup with asyncSetUpClass

For expensive setup that should only happen once per test class (not per test),
use `asyncSetUpClass`:

```python
class TestReporting(TestCase):
    db_url = "postgres://localhost/mydb_test"

    @classmethod
    async def asyncSetUpClass(cls):
        """Create schema once for all tests."""
        # This runs before the outer BEGIN transaction
        pass

    async def asyncSetUp(self):
        """Seed per-test data (rolled back after each test)."""
        for i in range(100):
            await self.db.execute(
                "INSERT INTO events (name, timestamp) VALUES ($1, NOW())",
                f"event-{i}",
            )
```

---

## Testing with TestClient and TestCase Together

When `app` is set on a `TestCase` subclass, a fresh `TestClient` is created for
each test method, providing both HTTP testing and database access:

```python
class TestFullStack(TestCase):
    db_url = "postgres://localhost/mydb_test"
    app = app

    async def asyncSetUp(self):
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS items "
            "(id SERIAL PRIMARY KEY, name TEXT, price NUMERIC)"
        )

    async def test_create_and_read(self):
        # Create via API
        resp = self.client.post("/api/items", json={"name": "Widget", "price": 9.99})
        self.assertStatus(resp, 201)
        item_id = resp.json()["id"]

        # Verify in database
        rows = await self.db.query("SELECT * FROM items WHERE id = $1", item_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Widget")

        # Read back via API
        resp = self.client.get(f"/api/items/{item_id}")
        self.assertOk(resp)
        self.assertJsonEqual(resp, {"id": item_id, "name": "Widget", "price": 9.99})

    async def test_delete(self):
        # Seed directly in DB
        await self.db.execute(
            "INSERT INTO items (id, name, price) VALUES ($1, $2, $3)",
            1,
            "Gadget",
            19.99,
        )

        # Delete via API
        resp = self.client.delete("/api/items/1")
        self.assertStatus(resp, 204)

        # Verify gone
        rows = await self.db.query("SELECT * FROM items WHERE id = $1", 1)
        self.assertEqual(len(rows), 0)
```

---

## Cookie Management

The `TestClient` persists cookies across requests, just like a browser. Cookies
set via `Set-Cookie` response headers are automatically stored and sent on
subsequent requests.

```python
# Login sets a session cookie
resp = client.post("/login", json={"username": "admin", "password": "secret"})
# Session cookie is now stored

# Subsequent requests include the cookie
resp = client.get("/dashboard")
assert resp.ok

# Inspect cookies directly
print(client._cookies)

# Clear all cookies (effectively logging out)
client.reset_cookies()
resp = client.get("/dashboard")
assert resp.status == 401
```

### Cookie Expiration

When a response sets a cookie with `Max-Age=0`, the client removes it:

```python
# Logout endpoint sets Max-Age=0
resp = client.post("/logout")
# Session cookie is now removed

resp = client.get("/dashboard")
assert resp.status == 401
```

---

## Running Tests with pytest

While `TestCase.run_all()` provides a standalone runner, you can also use
pytest with standard `assert` statements and the `TestClient`:

```python
import pytest
from myapp import app
from hyperdjango.testing import TestClient


@pytest.fixture
def client():
    return TestClient(app)


def test_homepage(client):
    resp = client.get("/")
    assert resp.ok
    assert "Welcome" in resp.text()


def test_api_create_user(client):
    resp = client.post("/api/users", json={"name": "Alice"})
    assert resp.status == 201
    assert resp.json()["name"] == "Alice"


def test_not_found(client):
    resp = client.get("/nonexistent")
    assert resp.status == 404


def test_auth_required(client):
    resp = client.get("/api/protected")
    assert resp.status == 401

    client.set_auth("valid-token")
    resp = client.get("/api/protected")
    assert resp.ok
```

Run with:

```bash
uv run pytest tests/test_api.py -v
```

---

## Test Runner

HyperDjango includes a parallel test runner (`hyper-test`) that classifies tests by their declared marker and runs them with maximum concurrency.

### Usage

```bash
uv run hyper-test                    # Run all tests (parallel)
uv run hyper-test rest admin         # Filter by pattern
uv run hyper-test --list             # Show all tests with classification
uv run hyper-test --serial           # Force sequential execution
uv run hyper-test --scripts-only     # Only scripts/test_*.py
uv run hyper-test --pytest-only      # Only tests/ pytest suites
uv run hyper-test --build=debug      # Run every child against the Debug native build
uv run hyper-test --fail-fast        # Stop at the first failed file
uv run hyper-test --skip-exclusive   # Every file but the exclusive lane
uv run hyper-test --only-exclusive   # Only the exclusive lane (CI: its own job)
uv run hyper-test --shard=2/3        # Part 2 of 3 of whatever else is selected (CI: one part per runner)
```

### Time budgets on a slower host

Every file has a time budget (`# hyper-test-timeout: N`, else 180 s), measured
on a developer machine. `HYPER_TEST_TIMEOUT_SCALE` multiplies every budget at
once — CI sets 4, because a four-core runner under load runs several times
slower — and never shortens one (unset, unparseable or below 1 is 1).

### Progress

Every result line ends with how far the run has got —
`[412/2014 (20%), 12m05s elapsed, ~48m left]`, the estimate being the pace so
far over what remains — and while files run, a line every 60 s says the same
and names what is running (`progress: 412/2014 (20%), … -- 11 running: …`),
so a long file or the exclusive lane is never just silence.
`scripts/ci_watch.py job` reads the run's total back out of a CI log.

### Stopping at the first failure

`--fail-fast` ends the run when a file fails: nothing more starts, and every
file still running is stopped the way Ctrl-C stops it (its whole process tree
killed, its databases released). The summary counts what finished, names the
file that stopped the run, and the run exits non-zero. CI runs the suite this
way, so a defect is reported in minutes rather than at the end of the full
suite; a clean run is unaffected.

### The exclusive lane as its own stage

Files marked `# hyper-test-concurrency: exclusive` measure the machine (thread
scaling) and run first, one at a time, with the whole host. `--skip-exclusive`
runs every other file; `--only-exclusive` runs just those. Together the two
are exactly the full suite (`scripts/test_runner_exclusive_stage.py` holds it),
and CI runs them as separate jobs side by side, so the lane no longer runs
serially in front of the suite.

### One stage across several runners

`--shard=K/N` runs part K of N of whatever the rest of the command selects
(patterns, `--skip-exclusive`, `--affected`), dealt last from that selection:
heaviest file first by its time budget (its `# hyper-test-timeout:`, else its
kind's default), each to the part with the least budget so far, ties by name.
Every part computes the same deal, so the parts are disjoint, together they
are the whole selection, and a failed part re-runs exactly its own files —
with no timing history a fresh CI runner lacks. `--list --shard=K/N` prints a
part's files; a part dealt none (more parts than files) passes with nothing to
run. A sharded run is never recorded as the full suite. CI runs the suite
stage of `test` and `test-safe` as `--shard=1/3`, `2/3` and `3/3` on three
runners each (`scripts/test_runner_shard.py` holds the partition).

### Native build mode

`--build=release|releasesafe|debug` selects which installed native extension
every test child loads. Build the mode first — the three coexist, so this costs
you nothing you already have:

```bash
uv run hyper-build --debug           # installs _hyperdjango_native.debug<suffix>
uv run hyper-test --build=debug      # every child loads it
```

This matters because ReleaseFast — the production build and the default —
compiles Zig's bounds, overflow and illegal-behaviour checks OUT. A green suite
under it is silent about all of them: an index past the end of a fixed buffer
writes what it lands on and the run still passes. ReleaseSafe keeps those checks
at roughly production speed and Debug keeps all of them, so a violation becomes
a panic with a stack trace instead of silent corruption. A Debug run is slower —
measure it on your own machine and expect a whole-suite factor, not a
rounding-error one — which is why it is a mode you choose, not the default.

With no flag the runner follows `HYPER_NATIVE_BUILD` when it is already set (a
CI job selecting a mode for the whole job keeps it) and production otherwise. A
misspelled mode exits 2 before anything runs. The mode is on the summary line
(`Build: Debug (debug)`) and in the run's `.json` as `run.native_build`;
`hyper doctor` reads the newest FULL run's summary and reports which mode the
platform was last exercised under. The runner PROCESS keeps whatever build it
imported at startup — it is the harness, not the subject.

See [Architecture](architecture.md), "Native Build Modes", for the file layout
and the loader.

### Settings, child processes and zone data

**A setting under test.** `get_setting` resolves a Django setting, then a
`HYPER_*` environment variable (and `.env`), then `DEFAULTS`. The runner exports
`HYPER_*` variables into every test process, so patching `DEFAULTS` writes to
the lowest tier and is silently outvoted. `testkit.override_setting` installs
the value above all four tiers for the block, sets the matching `HYPER_<NAME>`
variable so `os.environ` readers and subprocesses started inside the block
agree, and restores exactly what it displaced (including an absent variable):

```python
from hyperdjango.conf import get_setting
from hyperdjango.testkit import override_setting

with override_setting("DEBUG", False):
    assert get_setting("DEBUG") is False
```

It is process-wide, not per-thread, and blocks nest.

**A child process that must see the defaults.**
`hyperdjango.testkit.settings.without_hyper_settings(os.environ)` returns the
environment with every `HYPER_*` setting override removed, keeping only
`HYPER_NATIVE_BUILD`: that names which compiled extension the child loads, and
a child that lost it would load the production build, which a Debug- or
ReleaseSafe-only checkout does not have. A child given a minimal environment
(`PATH` and `HOME` only) adds `native_build_env()`, the selector alone (empty
when unset):

```python
import os
import subprocess
import sys

from hyperdjango.testkit.settings import native_build_env, without_hyper_settings

defaults_env = without_hyper_settings(os.environ)
minimal_env = {
    "PATH": os.environ["PATH"],
    "HOME": os.environ["HOME"],
    **native_build_env(),
}
subprocess.run(
    [sys.executable, "-c", "import hyperdjango"], env=minimal_env, check=True
)
```

**Zone data.** `ZoneInfo(key)` reads the host's system zone directory first and
the lockfile-pinned `tzdata` package only for keys the host lacks, so a test of
one tzdata edition's rules passes on one host and fails on another.
`hyperdjango.testkit.zonedata.pin_zone_directory(directory)` makes `directory`
the only system path (every other key comes from `tzdata`) and clears the zone
cache. It is process-wide, so call it at import, before the first zone is read;
a missing directory raises `FileNotFoundError`:

```python
from pathlib import Path

from hyperdjango.testkit.zonedata import pin_zone_directory

pin_zone_directory(Path(__file__).resolve().parent / "fixtures" / "tzdata-2026b")
```

### Classification

Every `scripts/test_*.py` declares its resource kind with a `# hyper-test: <kind>`
marker; the marker is the sole source of the kind, and a file without one is a
loud classification error (enforced by `scripts/check_test_markers.py`):

| Kind            | Description                        | Host lane class                                  |
| --------------- | ---------------------------------- | ------------------------------------------------ |
| **unit**        | No DB, no server                   | `unit` (≤ 50, sized from memory)                 |
| **db_isolated** | Reads `DATABASE_URL` env var       | `db` (≤ cores, ≤ 32), own schema                 |
| **db_django**   | Uses `DJANGO_SETTINGS_MODULE`      | `db`, own database via `PGDATABASE`              |
| **db_shared**   | Hardcodes database name            | `shared` (1 — sequential host-wide)              |
| **e2e**         | Starts HTTP server via `AppRunner` | `e2e` (≤ 0.6 × cores, ≤ 20), own schema/database |

The widths are the HOST's, shared by every runner on it — see "Host admission"
below. Orthogonal per-file markers tune scheduling without changing the kind:
`# hyper-test-timeout: <seconds>` (budget override), `# hyper-test-concurrency: low`
(the width-2 `low` class, for starvation-sensitive files), `# hyper-test-concurrency: exclusive`
(runs first, alone, holding every lane of the host), and
`# hyper-test-flaky: <reason>` (quarantine: one retry on failure, tallied in
the summary; the reason text is mandatory). `# hyper-test-opt-in: <word>`
makes a script a measurement that runs only when a pattern names it exactly
(`hyper-test hyperpager_soak`, with or without the `test_` prefix): never in a
full run, never picked up by a substring (`hyper-test hyperpager` does not
start the soak) — the scripts' twin of a pytest file's opt-in marker.
`# hyper-test-db: <mode>` applies to `e2e` only and opts a file out of its own
database. See [Test Harness](test-harness.md)
for the full taxonomy, the shared `testkit` assertion/e2e API, and the test
environment contract.

### Memory

Two gates, and they answer different questions.

**Before a file starts**, the runner admits it against free memory: the lane's
width is a CPU number, and this is the memory half of the same question. The
threshold is twice the median per-file peak the run has observed, floored at
1024 MB, overridable with `HYPER_TEST_MIN_FREE_MB`. Nothing is ever refused —
a file waits, and starts anyway once the 90 s budget is spent.

**While it runs**, every file has a hard resident ceiling over its whole
process subtree: `HYPER_TEST_MAX_RSS_MB`, 4096 MB by default and never below 512. The half-second sampler that records each file's peak compares it against
that ceiling; a file past it has its process group killed, counts as FAILED
with the peak and the ceiling in the summary and in `killed_rss` in the run's
`.json`, and the rest of the run carries on. A file that genuinely needs more
declares `# hyper-test-max-rss-mb: N`, capped at half the host's memory. The
sampler is the whole of the enforcement, on every platform: no kernel limit is
set on a child at spawn. Linux's data limit (`resource.RLIMIT_DATA`) counts
virtual memory — every thread's stack and TLS block, allocator heaps reserved
and not yet touched — and the platform's servers are thread-heavy, so a server
resident in well under a gigabyte reserves more than the host's physical
memory; under any such limit it died at thread start.

A file that builds large inputs and wants a runaway refused by the kernel caps
ITSELF with `hyperdjango.testkit.memory.cap_own_data(budget_bytes)` at import:
the limit is the process's current data size plus the budget plus headroom for
64 threads, so the interpreter's own reservations and the threads it starts are
not counted against the input budget. Linux only; a no-op elsewhere.

Admission decides whether a file **starts**; the ceiling decides what it may
**grow to**. Without the second, one file holding twenty gigabytes takes the
host down and the kernel picks what to reap — as likely PostgreSQL as the test.

Each file's entry in the run `.json` carries `peak_rss_mb` and `rss_samples`.
Read them together: `rss_samples` of zero means no tick ever covered the file
(it began and ended inside one sampling interval), so its peak of `0.0` is
"never measured", not "used nothing".

The run budget (`HYPER_TEST_MAX_TOTAL_RSS_MB` in megabytes, or
`HYPER_TEST_MAX_TOTAL_RSS_SHARE` as a share of the host; a quarter by default,
three quarters on CI, where the runner is the run's alone) is a share of the
HOST, so a new file is admitted against the live
total of every file in flight on the host — this run's, plus the ones other
runners hold lanes for, measured from the test process each lane names. When
the total passes the budget the runner stops the heaviest of ITS OWN files; it
never signals another runner's.

### Host admission

Several runners share one host: the orchestrator's run in the main checkout,
agents' targeted runs in their worktrees, a nested runner a detector drives.
Each used to size its lanes for itself and hold a file for the one-minute load
average at most 60 s, then start it anyway. None knew the others' files: three
concurrent targeted runs took a ten-core host to load 55–68, and DDL-heavy
files (`hyper setup`, `create_table_for_model`, RBAC `TRUNCATE`) were killed at
their setup ceilings — each passed alone in 15 s. The load average lags and is
the same number for every runner, so it cannot divide the host among them.

So the lanes belong to the host. Each is a file in `~/.hyper-test.lanes/`
(beside the host lock), one per class and slot — `unit-0.lane` … `e2e-5.lane`
— and a file runs only while its runner holds an exclusive `flock` on one:

- **Every runner computes the same widths** from the same host (usable cores,
  the memory budget, the per-kind cost defaults), so three concurrent runs share
  ten `db` lanes instead of taking ten each. A single run on a quiet host gets
  exactly the widths it always had, and takes a free lane without waiting.
- **The lock dies with its holder.** It belongs to an open file description:
  the runner hands the descriptor to the test process too, so the lane is free
  when the last of them is gone — a runner killed outright, a file killed at
  its timeout, a crash. Nothing is written that can go stale; nothing is reaped.
- **A file waits for a lane with no ceiling.** Lanes are held by running files
  and running files end. The time a file waited is in its `lane_wait_s`, and
  the summary's `Lanes:` line names every OTHER runner a file waited behind,
  with the seconds and file count (`run.lanes.waited_on_others` in the `.json`).
- **The load-average hold is the brake inside the lanes, without a ceiling.**
  A file over `HYPER_TEST_MAX_LOAD_PER_CORE` × usable cores waits until the
  load falls or this run's own files in flight have ended; the old "admitted
  anyway after 60 s" path is gone.
- **The DB-heavy classes are the `db` and `e2e` lanes.** Their widths are the
  ones measured safe for one PostgreSQL on a ten-core host (10 and 6, where
  20/13 overran the postmaster); host-wide they now bound that one PostgreSQL,
  which is what they were measured against. `db_shared` files take the single
  `shared` lane, so two checkouts never run them at once.
- **An `exclusive` file takes the whole host**: the one `exclusive` lane, then
  every lane of every class, waiting for other runners' files to finish. It
  measures the machine, so nothing else on the machine runs while it does.
- **A nested runner runs inside its parent's lane.** The runner sets
  `HYPER_TEST_HOST_LANE=<class>/<n>@<checkout>` on every file it starts; a runner
  that finds it keeps its pools local (its parent's lane already covers the
  whole tree). `HYPER_TEST_NO_HOST_LOCK=1` makes the pools local too.
- `HYPER_TEST_{UNIT,DB,E2E}_CONCURRENCY=N` sets a class's width (the runner
  uses lanes `0..N-1`); `--serial` runs one of this run's files per class
  without narrowing the host for anyone else; `HYPER_TEST_LANES_DIR` points a
  detector at a private pool.

Each file's `.json` entry carries `lane`, `lane_held_from`, `lane_held_to`
(epoch seconds) and `lane_wait_s`: across every run on the host, no more
intervals of one class overlap than it has lanes
(`scripts/test_runner_host_lanes_shared.py` proves it from two concurrent
runs' JSON; `scripts/test_runner_host_lanes.py` proves the pool itself).

### Driving a nested run over stub files

A test of the runner itself writes stub `test_*.py` files and runs
`hyper-test` over them. Those stubs never go into `scripts/`: that directory is
what every tree-scanning gate reads while other files run, and a gate that
caught a stub half-written, or breaking by design the rule it checks, failed on
a file no commit contains. `HYPER_TEST_SCRIPTS_DIR`
(`hyperdjango.testkit.SCRIPTS_DIR_ENV`) names the directory the runner
discovers script tests in instead of `scripts/`, and
`hyperdjango.testkit.stub_scripts_dir(stem)` is a private one inside the
test's per-process scratch directory. Git decides which files in a root are
tests only when the root is in a work tree that does not ignore it; a scratch
root is trusted whole. Children run from the project root wherever their file
lives, and a stub that imports helpers from `scripts/` puts that directory on
`sys.path` itself. `tests/test_no_writes_into_scripts.py` fails on any test
that writes into `scripts/`.

### Where a test file's tables live

Every `db_isolated` file, and every isolated `e2e` group, gets tables of its
own. That isolation is a **schema**, not a database. The run leases ONE
database (a slot of the host's pool, below), creates a schema per file inside
it, and hands each file a locator carrying `?search_path=<schema>,public`. The
native driver takes
that parameter off the URL and applies it as a PostgreSQL connection **startup
parameter**, so it holds for every connection of the pool — the ones opened on
demand, the one pinned to each worker thread, the one pinned for a transaction,
the ones reopened after a drop (see `docs/database.md`). Unqualified DDL and
queries then resolve inside the file's own schema exactly as they resolved
inside its own database, and two files' identically-named tables are two tables.

`PGOPTIONS` is set alongside it so `psql` and any other libpq client in the same
subprocess looks at the same tables; `AppRunner` forwards the test process's
resolved locator to the server subprocess it launches, so a server and its test
always agree.

The reason is cost. A schema is a few catalogue rows; a database is a physical
copy of the whole template catalogue — about three hundred files on PostgreSQL 18. A full run used to mint one per file.

A file declares `# hyper-test-isolation: database` when a schema is not enough,
and that is a real category rather than an escape hatch. Separation by schema is
separation of NAMESPACES; everything PostgreSQL scopes to a database stays
shared:

- **LISTEN/NOTIFY** channels are database-wide, so two files listening on the
  same channel name would hear each other.
- **The catalogue** is database-wide, so a file asking `information_schema` or
  `pg_tables` about a table name that other files also create sees every copy,
  not its own.
- Anything reading `pg_stat_activity`, `pg_database` or `pg_prepared_statements`
  for "this database" is counting the whole run.
- Introspection that hard-codes `public` (`hyper db verify`, `inspectdb
--schema`, `TableRepair`), and `CREATE DATABASE` itself.

`db_django` files always get a database, whatever they declare: Django resolves
its connection through `PGDATABASE` and its own settings and never sees the
locator.

An `e2e` file opts out of isolation entirely with `# hyper-test-db: shared` (the
ambient `hyperdjango_test` database), or joins a multi-file group with
`# hyper-test-db: group:<name>`; files sharing one are serialized with each
other and run concurrently with everything else.

A file that needs a SECOND store — a replica, a tenant, an analytics store,
anything whose point is that two of them differ — declares
`# hyper-test-databases: <alias>[,<alias>]` and reads each back with
`isolated_database_url(alias="<alias>")`. Those are **databases**: a difference
proven between two databases is the stronger statement, and the one file using
the marker points a connection-manager alias at its extra. The runner leases
them from the same pool as every other database it hands out, prepares them in
the same batch and waits for them before the file starts. Do not issue
`CREATE DATABASE` from inside a test: the statement is submitted while the
runner's own provisioning batch is still running, joins the back of a queue
hundreds of creations long, and spends the file's budget waiting instead of
testing.

### Run databases are leased, never dropped

Every database the runner hands out — the run database that holds the
per-file schemas, and each whole-database target (`# hyper-test-isolation:
database`, `db_django`, `# hyper-test-databases:` extras) — is a **slot**
leased from a host-wide pool (`hyperdjango/testkit/dbslots.py`):

- A slot is a database `hd_slot_<tag>_<n>` plus a lease file
  `~/.hyper-test-slots/<n>.lock` (`HYPER_TEST_SLOTS_DIR` moves the directory).
  An exclusive `flock` on the file IS the lease: the kernel drops it when the
  holder exits, however it exits, so a SIGKILLed run's slots are free at once
  and there is nothing to reclaim. The tag is derived from the host name and
  the lease directory, so two hosts sharing one PostgreSQL server never lease
  the same database.
- A run leases the lowest free indices, so the pool grows only to the host's
  peak concurrent demand (a new slot is `createdb --strategy=wal_log`, which
  forces no checkpoint) and every later run reuses it. The summary says
  `N/N leased (R reused, C created)`; in steady state `created` is 0.
- A slot is **reset** before use and again when the run releases it: every
  connection still open to it is terminated (a lease means no live run uses
  it), and every user schema including `public`, every extension, event
  trigger, publication, large object and database-level setting is dropped,
  then `public` is recreated as a fresh database has it. A residue count must
  then read zero, or the slot is refused with the count in the output. Dropping
  relations unlinks their files at the next ordinary checkpoint; it forces
  none.

Why: every `DROP DATABASE` makes PostgreSQL take an immediate checkpoint that
flushes every dirty buffer of the WHOLE server, and a second drop issued while
one is in flight waits for its own. Runs used to drop their `hd_run_<pid>` and
per-file databases when they ended, and several targeted runs on one host (the
orchestrator and agents in worktrees) end at nearly the same moment: a lock
snapshot caught eight such drops from other runs 65–71 s in
`IPC:CheckpointStart`/`CheckpointDone` with eleven more queued on the database
lock, and every file still running on the server stalled behind them.
`scripts/bench_drop_database_checkpoint.py` measures it (drops vs schema
resets, alone and N at once, under a background writer, with a bystander's
commit latency); `scripts/test_runner_database_slots.py` is the detector —
three runners started at once drop nothing and lease disjoint slots, and a
second run reuses the pool.

### Run artifacts

Every run writes three files beside each other in `logs/test_runs/` and names
them at the end (the session log is also printed on the very first line, before
any other output):

| Artifact               | Holds                                                       |
| ---------------------- | ----------------------------------------------------------- |
| `<run>.log`            | The session transcript — everything the terminal showed.    |
| `<run>.subprocess.log` | Every test file's raw stdout + stderr, appended in order.   |
| `<run>.json`           | The machine-readable summary, and the index into the above. |

The `.json` records each file's kind, duration, retries, effective timeout,
peak RSS, and its `transcript_offset` / `transcript_bytes` — a byte offset and
length in `<run>.subprocess.log`, so a reader or a CI job opens that file in
binary, seeks, and reads exactly one test's output without scanning. It is the
artifact CI trends and the first place to look when a run is slow or flaky.

`run.databases` in that summary — and the `Databases:` line in the run's own
output — reports how many databases the run leased (`reused`, `created`,
`slots`), how many **schemas** it made, how long the batch took, how many slots
were reset at release, and how many databases were dropped or `left_for_quiet`.
Read the databases and schemas together: that is the run's largest effect on
the filesystem, not a footnote. Every `CREATE DATABASE` copies a template, which
on PostgreSQL 18 is about three hundred files and seven and a half megabytes; a
`CREATE SCHEMA` is a few catalogue rows.

**Nothing drops a database while a run is in progress — this run's or another
one's.** The runner's own databases are slots and are never dropped (above).
What remains to drop is what a test made for itself and orphans of dead runs.
The outermost run publishes a deferred-drop ledger
(`HYPER_TEST_DEFERRED_DROPS`) to everything it starts; `--prune-dbs` inside a
run hands orphans to it, and a test that made a database of its own releases it
with `hyperdjango.testkit.release_database(name)` — deferred inside a run,
dropped at once when the file is run by hand. After its last file the outermost
run drops the ledger's names and reaps orphans of dead runs **only if it can
take the host lock exclusively** — no other run or build is in progress on the
host, and none can start until it exits. Otherwise it drops nothing and reports
the names as `left for a quiet host` (`run.databases.left_for_quiet`); they
carry dead pids, and the next run that ends alone — every full run holds the
lock exclusively — or `--prune-dbs` reclaims them.
`scripts/check_test_database_calls.py` refuses a `dropdb` or literal
`DROP DATABASE` anywhere else in test code, the testkit or the runner.

Measured on the reference machine with `scripts/count_pg_file_churn.py` — which
samples the data directory while a command runs, because the files a run
creates are unlinked again before it ends — before slots, when every run still
created and dropped its databases:

| Full run            | File creations | Databases | Schemas |
| ------------------- | -------------: | --------: | ------: |
| a database per file |        135,347 |       341 |       0 |
| a schema per file   |     **47,405** |        49 |     295 |

2.86x fewer, 87,942 creations removed from every run. Roughly 32,700 of what is
left is per-file DDL — the tables and indexes the tests themselves create, which
schemas do not remove — so even zero databases would only reach 4.1x on this
metric. The template copy has gone from three quarters of the run's filesystem
cost to under a third.

Two things that do NOT help, both measured rather than argued. A template
database holding the framework schema makes the number **worse**: the catalogue
copy is unchanged and every clone additionally carries the template's own
relations (87 files on top of 300 for the RBAC and session tables), while the
per-file DDL a template removes is a median of 15 files per database — 1.12x
MORE creations across a full run. Leasing databases and resetting them between
tenants was first set aside for its contamination surface; it is now how every
database is provisioned, with that surface closed by a reset that drops
everything a tenant can leave and a residue count that refuses a slot that did
not come back empty — and it removes the template copies from every run after
the first.

To measure it yourself:

```bash
uv run python scripts/count_pg_file_churn.py --out logs/churn.json -- uv run hyper-test
```

A file that **failed, crashed or timed out** additionally gets its own
`logs/test_runs/subprocess/<file>.log`, and the `.json` names it in that file's
`output_log`. That is the per-file transcript with the traceback, and it is
what the run summary points you at. A file that **passed** is in the run
transcript only, and any per-file log left there by an earlier run is removed —
so `logs/test_runs/subprocess/` always describes the latest run rather than the
union of every run since someone last cleaned it out.

A file stopped at its budget is filed with a hang report
(`hyperdjango/testkit/hangreport.py`), read while the file is still stuck:

- the Python frames faulthandler writes at the SIGABRT (`hang_excerpt`);
- every thread's native stack, sampled before the abort (`native_stacks`);
- the client-side database state of every process of the stopped tree, read
  from inside each one (`client_pool_snapshot`): for each live pool -- a
  `Database`'s, or one a Django backend connection opened
  (`hyperdjango/db/pgzig_connection.py`), each line naming which -- its size,
  in use, available, unopened slots, threads waiting in the acquire (and the
  most that ever waited), connections owned by a thread for life, and the
  acquire timeout. A process that opens a pool while
  `HYPER_TEST_POOL_PROBE_DIR` is set (the runner sets it for each file) parks
  one thread on a request FIFO there (`hyperdjango/poolprobe.py`); it answers
  even while every other thread is blocked in native code. A thread parked in
  the pool's acquire is a wait no backend row shows, and this is where it
  shows;
- what the server was doing (`database_snapshot`): lock waits, backends stuck
  in one state, and the stopped process's own connections.

A `hyper setup` attempt stopped at its no-progress bound
(`hyperdjango/testkit/dbsetup.py`) carries the same pool section in its stall
report, read from the attempt's processes before the abort: in the runner's
probe directory when the calling file has one, else in one made for the
attempt.

Throwaway PostgreSQL clusters (`hyperdjango/testkit/pgcluster.py`) keep their
data under the checkout's `logs/` but their Unix sockets under
`~/.hyper-test-sock/<hash of the data directory>` (`SOCKET_ROOT`): a socket
path must fit the 104-byte `sun_path` on macOS, which a worktree's `logs/`
does not. The directory is made 0700 and removed with the run's clusters.

Writing a per-file log for all seven hundred-odd files every run, pass or fail,
was a filesystem-event source with no reader: the retained bytes are trivial,
but on macOS `fseventsd` records every one of those opens and truncates and
accumulates them without bound. `hyper doctor` warns when that accumulation
gets out of hand — see the `perf/fseventsd` check.

**Never pipe or `tee` `hyper-test`.** It writes all of the above itself and
prints the paths; piping through `grep | head` throws the failure away and
forces a rerun.

Databases abandoned by a killed run are reclaimed with
`uv run hyper-test --prune-dbs`, which drops every pid-named test database
(`hd_x_*`, and the `hd_run_*`/`hd_t*`/`hd_e2e_*` shapes older runners made)
whose creating process is gone and which nothing is connected to, drops the
slots of any pool whose lease directory no longer exists (a test's private
pool), and removes orphaned `.test_scratch/` directories in the same pass. It
takes the host lock exclusively, so it waits for every run on the host to
finish and its drops never land on one. It prints the slot pool's size and how
many slots are leased; slots of a live pool are reset and reused, never
pruned. A runner in another worktree keeps its own.

### Performance

The parallel runner executes 18,800+ tests across 455 files in under two minutes. All tests run in parallel — zero sequential. The speedup comes from:

- asyncio subprocess management (no ProcessPoolExecutor overhead)
- Per-test database isolation (all DB tests can run in parallel)
- Semaphore-based concurrency control per test category
- `HYPER_TEST_PARALLEL=1` env var for performance threshold awareness

### Process Cleanup

- On Ctrl-C: all child processes are killed immediately
- `AppRunner` reclaims the test port from a stale server this checkout started before launching, and after readiness requires `/_ready` to name the pid of the child it started (`ForeignServerError` otherwise — an orphan answering the port is refused, never served against)
- Server subprocesses use `start_new_session=True` for process group cleanup
- `SIGTERM` first, `SIGKILL` fallback after 5 seconds

---

### The local test PostgreSQL

Test sessions already commit without waiting for the WAL flush: the runner puts
`-csynchronous_commit=off` in every locator it hands a file (and in
`PGOPTIONS`), so a suite's own checkpoints never stall a test's commit. For a
PostgreSQL that exists only for local testing, `scripts/tune_test_postgres.sh`
goes further: fsync and full-page writes off, a 16 GB WAL budget, 30-minute
checkpoints and buffers sized for the machine, all through `ALTER SYSTEM`
(`--reset` removes exactly those). Measured on a 10-core, 64 GB host, the
longest checkpoint in a full suite went from 270 s to 10 s. Never run it
against a cluster whose data you need: with fsync off, a crash can corrupt it.

## Quick Reference

### TestClient Methods

| Method                                            | Description                        |
| ------------------------------------------------- | ---------------------------------- |
| `get(path, headers=None)`                         | Send GET request.                  |
| `post(path, json=None, data=None, headers=None)`  | Send POST request.                 |
| `put(path, json=None, data=None, headers=None)`   | Send PUT request.                  |
| `patch(path, json=None, data=None, headers=None)` | Send PATCH request.                |
| `delete(path, headers=None)`                      | Send DELETE request.               |
| `request(method, path, **kwargs)`                 | Send request with any HTTP method. |
| `set_auth(token, scheme="Bearer")`                | Set Authorization header.          |
| `set_api_key(key, header="x-api-key")`            | Set API key header.                |
| `clear_auth()`                                    | Remove auth headers.               |
| `login_oauth2(provider, user_data)`               | Simulate OAuth2 login.             |
| `reset_cookies()`                                 | Clear all cookies.                 |

### TestResponse Attributes

| Attribute | Type    | Description         |
| --------- | ------- | ------------------- |
| `status`  | `int`   | HTTP status code.   |
| `ok`      | `bool`  | `True` if `2xx`.    |
| `body`    | `bytes` | Raw body.           |
| `text()`  | `str`   | UTF-8 decoded body. |
| `json()`  | `Any`   | Parsed JSON body.   |
| `headers` | `dict`  | Response headers.   |

### TestCase Lifecycle

| Method                 | Scope | Description                               |
| ---------------------- | ----- | ----------------------------------------- |
| `asyncSetUpClass()`    | Class | Runs once before all tests.               |
| `asyncSetUp()`         | Test  | Runs before each test (inside savepoint). |
| `asyncTearDown()`      | Test  | Runs after each test (before rollback).   |
| `asyncTearDownClass()` | Class | Runs once after all tests.                |

### TestWebSocket Methods

| Method                      | Description               |
| --------------------------- | ------------------------- |
| `await accept()`            | Accept the connection.    |
| `await send_text(data)`     | Send text message.        |
| `await send_bytes(data)`    | Send binary message.      |
| `await receive_text()`      | Receive text from queue.  |
| `await receive_bytes()`     | Receive bytes from queue. |
| `await close(code, reason)` | Close the connection.     |
| `feed(*messages)`           | Pre-load receive queue.   |
| `accepted`                  | Connection accepted?      |
| `closed`                    | Connection closed?        |
| `sent_messages`             | List of sent messages.    |

---

## Hypothesis Property-Based Testing

HyperDjango uses [Hypothesis](https://hypothesis.readthedocs.io/) for property-based fuzz testing across all critical subsystems. Unlike hand-written tests that check specific inputs, hypothesis generates thousands of random inputs and verifies invariant properties hold for ALL of them.

### Running Fuzz Tests

```bash
# Run all fuzz suites (CI mode — ~30s total)
uv run hyper-test fuzz

# Run a specific fuzz suite
uv run python scripts/test_signing_fuzz.py
uv run python scripts/test_json_fuzz.py

# Run with full iterations (benchmarking mode)
HYPER_BENCH_FULL=1 uv run python scripts/test_where_node_benchmark.py
```

### Fuzz Test Suites

#### Tier 1 — Security Boundaries

| Suite                 | File                      | What It Proves                                                                                           |
| --------------------- | ------------------------- | -------------------------------------------------------------------------------------------------------- |
| **Token signing**     | `test_signing_fuzz.py`    | encode/decode roundtrip for ANY data; ANY bit-flip → reject; key rotation; wrong key → reject            |
| **JSON parser**       | `test_json_fuzz.py`       | Zig SIMD json_loads/json_dumps roundtrip for ANY Python object; stdlib parity; unicode; deep nesting     |
| **Template engine**   | `test_template_fuzz.py`   | render_string never crashes; filter chains produce strings; autoescape prevents XSS; if/else/for correct |
| **Serializer fields** | `test_serializer_fuzz.py` | DateTime/Date/Time/UUID/Decimal/Email/Choice/IP roundtrip; invalid input → ValueError                    |
| **HMAC cursor**       | `test_cursor_fuzz.py`     | Cursor sign/verify roundtrip for all types; ANY payload byte tamper → reject; garbage → reject           |

#### Tier 2 — Core Platform Correctness

| Suite                 | File                           | What It Proves                                                                                             |
| --------------------- | ------------------------------ | ---------------------------------------------------------------------------------------------------------- |
| **WhereNode cache**   | `test_where_node_fuzz.py`      | Cache hit == cache miss for ANY filters; compile $N count == values; Q structural key; fast params == tree |
| **ORM lookups**       | `test_lookups_fuzz.py`         | resolve_lookup valid SQL; node matches lookup; bind_params count; transform chains; LIKE values            |
| **SIMD batch**        | `test_simd_validation_fuzz.py` | batch int/string validation matches per-element scalar for ANY inputs                                      |
| **URL router**        | `test_router_fuzz.py`          | register → resolve roundtrip; param extraction; no collision; unregistered → None                          |
| **RBAC hierarchy**    | `test_rbac_fuzz.py`            | Parent→child inheritance; direct perms; revoke; multi-group union; deep hierarchy; no default perms        |
| **Mixin composition** | `test_mixin_fuzz.py`           | SoftDelete/Versioned cache key differs; fast params == tree; cache hit == miss; SQL correctness            |
| **Form validation**   | `test_forms_fuzz.py`           | Valid data accepted; invalid rejected; choice validation; missing required field                           |

#### Tier 3 — Adversarial Web Security

| Suite                 | File                         | What It Proves                                                                                             |
| --------------------- | ---------------------------- | ---------------------------------------------------------------------------------------------------------- |
| **HTTP input**        | `test_http_input_fuzz.py`    | Query string/cookie/path/header with ANY input → no crash; null bytes; path traversal; html_escape         |
| **Template sandbox**  | `test_sandbox_fuzz.py`       | 17 known Jinja2 CVE escape patterns blocked; dunder access blocked; multi-step chains blocked              |
| **SQL injection**     | `test_sql_injection_fuzz.py` | ALL SQL injection payloads parameterized in filter/Q/where_raw; never interpolated into SQL                |
| **CSRF tokens**       | `test_csrf_fuzz.py`          | Token roundtrip; ANY mutation → reject; truncated → reject; garbage → reject; wrong secret → reject        |
| **Redirects/headers** | `test_redirect_fuzz.py`      | Redirect with ANY URL → no crash; evil URLs handled; set_cookie no crash; JSON response no crash           |
| **Multipart**         | `test_multipart_fuzz.py`     | Form field roundtrip; file upload roundtrip; boundary in content; empty body; multiple fields; large files |
| **Password hashing**  | `test_password_fuzz.py`      | hash/verify roundtrip for ANY password (including unicode); wrong password → reject; salt uniqueness       |
| **String ops**        | `test_string_ops_fuzz.py`    | html_escape == stdlib; url_encode == stdlib; url_decode roundtrip; xor_bytes roundtrip                     |

#### Infrastructure

| Suite              | File                            | What It Proves                                                                                                                |
| ------------------ | ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| **Zig s# audit**   | `test_zig_s_hash_audit.py`      | ALL Zig native functions handle non-UTF-8 input from ASGI latin-1 decode                                                      |
| **Free-threading** | `test_free_threading_stress.py` | 24 threads × 1000 ops: compiled cache, lookups, LocMemCache, WhereNode, model registry, signals, QuerySet, templates, signing |

### How to Write a New Fuzz Test

Each fuzz test proves a **property** — an invariant that must hold for ALL inputs:

```python
from hypothesis import given, settings
from hypothesis import strategies as st


@given(value=st.text(max_size=100))
@settings(max_examples=500, deadline=2000)
def test_roundtrip(value):
    """encode(x) → decode() == x for ANY string."""
    encoded = my_encode(value)
    decoded = my_decode(encoded)
    assert decoded == value
```

**Key patterns:**

| Pattern              | Use For                          | Example                                   |
| -------------------- | -------------------------------- | ----------------------------------------- |
| **Roundtrip**        | Serialization, encoding, hashing | `decode(encode(x)) == x`                  |
| **Tamper rejection** | Crypto, signing, HMAC            | Flip any byte → decode returns None       |
| **Crash resilience** | Parsers, input handling          | `parse(any_garbage)` → no crash           |
| **Parity**           | Native vs stdlib                 | `zig_func(x) == python_func(x)`           |
| **Parameterization** | SQL safety                       | Injection payload in params, never in SQL |

**Strategies for common types:**

```python
# SQL injection payloads
st.sampled_from(["' OR '1'='1", "'; DROP TABLE users; --", ...])

# Adversarial strings (null bytes, CRLF, path traversal)
st.one_of(st.text(), st.sampled_from(["\x00", "\r\n", "../../etc/passwd"]))

# JSON-compatible objects (recursive)
st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text()),
    lambda c: st.one_of(st.lists(c), st.dictionaries(st.text(), c)),
)

# Valid email addresses
st.builds(
    lambda l, d, t: f"{l}@{d}.{t}",
    st.text(min_size=1, max_size=20, alphabet="abcdef"),
    st.text(min_size=1, max_size=10, alphabet="abcdef"),
    st.sampled_from(["com", "org", "net"]),
)
```

### When Hypothesis Finds a Bug

1. **Read the full traceback** — identify exactly which line crashes
2. **Fix the system** — never hack the test to skip the failing input
3. **Add a hardcoded regression test** for the exact failing input
4. **Rerun the fuzz suite** — verify the fix works for all random inputs
5. **Run full test suite** — verify the fix doesn't break anything else
