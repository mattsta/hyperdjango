# Idempotency-Key

A client that retries a `POST` whose answer it never saw — a timeout, a dropped
connection, a proxy that gave up — cannot tell whether the first attempt ran.
Without help from the server the retry runs the handler again: a second charge,
a second invitation, a second API key. `IdempotencyMiddleware` makes a keyed
unsafe request execute **at most once** and answers every retry from what the
first attempt produced.

It implements the IETF
[`Idempotency-Key` header draft](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)
with the behaviour payment APIs settled on.

## Quick start

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.idempotency import IdempotencyMiddleware, require_idempotency_key
from hyperdjango.idempotency.database import DatabaseIdempotencyBackend

app.use(SessionAuth.from_settings())  # identity first: the key namespace is per caller
app.use(IdempotencyMiddleware(backend=DatabaseIdempotencyBackend()))


@app.post("/payments")
@require_idempotency_key  # a request without the header is 400
async def create_payment(request): ...
```

`uv run hyper setup --app app:app` creates the `hyper_idempotency_keys` table
once the application imports `hyperdjango.idempotency.database`.

The client sends a unique value per operation and reuses it on every retry of
that operation:

```http
POST /payments HTTP/1.1
Idempotency-Key: "8e03978e-40d5-43e8-bc93-6894a57f9324"
Content-Type: application/json

{"amount": 1000, "currency": "usd"}
```

## What a keyed request gets

| Situation                                                    | Answer                                                                            |
| ------------------------------------------------------------ | --------------------------------------------------------------------------------- |
| First request with the key                                   | Executes; status, headers and body are stored                                     |
| Retry, same request                                          | The stored response, with `Idempotent-Replayed: true` — the handler does not run  |
| Retry while the first is still running                       | **409** with `Retry-After: 1`                                                     |
| Same key, different request (method/path/query/body differs) | **422**                                                                           |
| No key, on a route declared `@require_idempotency_key`       | **400**                                                                           |
| Malformed key, or no authenticated caller                    | **400**                                                                           |
| In-memory store full                                         | **503** with `Retry-After: 1`                                                     |
| Safe method (`GET`, `HEAD`, ...) or no header                | Passes straight through — one header lookup                                       |

400, 409 and 422 are the codes the draft specifies. Every refusal uses the
platform's unified error body, with the message under the header's name:

```json
{
  "detail": "This Idempotency-Key was first used for a different request (method, path, query or body); use a new key for a new request.",
  "status": 422,
  "errors": { "Idempotency-Key": ["..."] }
}
```

## The key

A key is 1–255 visible ASCII characters other than `"` and `\`. It is
validated through the platform's validation engine
(`hyperdjango.idempotency.IdempotencyKeyHeader`), and the stored record's
column declares the same bounds from the same constants. The draft makes the
header a Structured Field String (`"abc"`); the bare token payment clients send
(`abc`) is accepted too, and both name the key `abc`.

## Scoping: one namespace per caller

A key lives in `(principal, method, path, key)`. The principal is **every**
identity the request authenticated as — the session user's id, a platform API
key, an organization API key together with its scopes — plus the active
tenant. A replay skips the handler, and with it the handler's authorization, so
a narrower credential must never be answered with a response a wider one
obtained, and one user acting in two organizations acts under two authorities.

A keyed request with no identity is refused (400) by default. Set
`IDEMPOTENCY_ANONYMOUS=client_ip` (or pass `anonymous="client_ip"`) to scope
anonymous keys to the resolved client address instead — callers behind one NAT
then share a namespace, which is why it is not the default.

## The fingerprint

Two requests are "the same" when their method, path, raw query string and body
match. A JSON body (`application/json` or any `+json` type) is compared in
canonical form — keys sorted, no insignificant whitespace — so a client that
re-serialises the same object on retry is not told it sent something else. Any
other body, and JSON that does not parse, is compared byte for byte. Headers
are not part of the fingerprint.

## What is stored and replayed

The status, the body, and the response headers, minus those that belong to the
exchange rather than to the result:

- `Set-Cookie` — a replay must not re-issue a session or CSRF cookie the first
  response minted; a rotated or ended session would come back to life;
- framing and hop-by-hop fields (`Content-Length`, `Transfer-Encoding`,
  `Connection`, `Date`, ...) — the serializer frames the replayed bytes;
- per-request correlation and timing (`X-Request-ID`, `traceparent`,
  `Server-Timing`, `X-Query-Count`, ...) — the retry has its own;
- rate-limit and app-version headers — their middleware writes current values.

Every final response is stored, **5xx included**: a handler that failed
part-way may already have had effects, and running it again is exactly what the
key exists to prevent. The middleware's own 400/409/422/503 answers are never
stored. If the middleware chain raises instead of answering, the key is
released and a retry executes.

### Large and streamed responses

A response body larger than `IDEMPOTENCY_MAX_RESPONSE_BYTES`, or a streamed
response, is delivered to the first caller normally and its key **stays held**,
so the handler still never runs twice. A retry gets the stored status and
headers with an empty body and `Idempotency-Body-Omitted: size` (or
`streaming`). A route declared `@require_idempotency_key` promises replayable
results, so a streamed response from it is refused with 500.

## Declaring routes

`@require_idempotency_key` makes a route refuse unsafe requests without the
header. It fails closed: a keyed request that reaches the route without the
middleware having claimed it — the middleware is not installed, or the method
is not in `IDEMPOTENCY_METHODS` — is refused with 500 rather than run without
the guarantee. Routes without the decorator still honour a key when one is
sent; the key is simply optional there.

## In-flight claims and leases

A claim holds its key for `IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS` seconds while its
request runs. If the process dies mid-request the key frees itself when the
lease ends and the next retry executes. Set the lease above the slowest keyed
handler: a handler still running when its lease ends can be run a second time
by a retry. Only the current claim can store or release a key, so a displaced
first request cannot overwrite the result of the retry that took over.

## Backends

| Backend                      | Where                                  | Use                                           |
| ---------------------------- | -------------------------------------- | --------------------------------------------- |
| `MemoryIdempotencyBackend`   | `hyperdjango.idempotency`              | One process; tests                            |
| `DatabaseIdempotencyBackend` | `hyperdjango.idempotency.database`     | Any number of processes sharing PostgreSQL    |

`MemoryIdempotencyBackend(max_entries=10_000, max_bytes=64 MiB)` is bounded in
both: a full store refuses a new key with 503 rather than evicting a live one,
and a body past the byte budget is stored as omitted (`capacity`) — evicting
would let a retry execute again.

`DatabaseIdempotencyBackend(db=None)` uses the default database unless given
one. The claim is a single `INSERT … ON CONFLICT … DO UPDATE … WHERE <expired
or lease over> RETURNING`: PostgreSQL serialises conflicting inserts on the
primary key, so of any number of simultaneous retries across any number of
processes exactly one owns the key. The table is **logged** on purpose: an
`UNLOGGED` table is emptied by crash recovery, and a store that forgets its
keys after a crash lets every retry of an already-executed payment run again.

Any object with the four async methods of `IdempotencyBackend` (`claim`,
`complete`, `release`, `purge_expired`) can be passed as `backend=`.

### Purging

Expired rows are invisible to every claim, so removing them is housekeeping:

```bash
uv run hyper idempotency status   # rows held, expired, in flight
uv run hyper idempotency purge    # delete the expired rows
```

## Middleware order

`IdempotencyMiddleware` declares its position, and the application refuses to
start if the stack violates it. It must be registered **after**:

- every identity establisher (`SessionAuth`, `APIKeyAuth`, `OrgAPIKeyAuth`) and
  tenant establisher (`TenantMiddleware`) — the namespace is built from both;
- any body encoder (`CompressionMiddleware`) — otherwise encoded bytes are
  stored and replayed to a client that never asked for that encoding;
- `CSRFMiddleware` — a replay must never answer a request CSRF would refuse.

## Settings

| Setting                          | Default        | Meaning                                                            |
| -------------------------------- | -------------- | ------------------------------------------------------------------ |
| `IDEMPOTENCY_METHODS`            | `"POST,PATCH"` | Methods whose keyed requests run at most once (`PUT`, `DELETE` ok) |
| `IDEMPOTENCY_TTL_SECONDS`                | `86400`        | Seconds a completed response stays replayable                      |
| `IDEMPOTENCY_IN_FLIGHT_LEASE_SECONDS`    | `120`          | Seconds an unfinished claim holds its key                          |
| `IDEMPOTENCY_MAX_RESPONSE_BYTES` | `1048576`      | Largest body kept for replay (0 keeps none)                        |
| `IDEMPOTENCY_ANONYMOUS`          | `"refuse"`     | Keyed request with no identity: `refuse` or `client_ip`            |

Each is also a constructor argument of `IdempotencyMiddleware` (`methods`,
`ttl`, `lease`, `max_response_bytes`, `anonymous`), which wins over the
setting.

## Telemetry

`hyperdjango_idempotency_total{result}` counts keyed requests by outcome:
`stored`, `replayed`, `conflict` (in flight), `mismatch`, `missing` (required
key absent), `invalid` (malformed key, no identity, streamed request body) and
`unavailable` (store full).
