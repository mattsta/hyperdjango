# Webhooks

`hyperdjango.webhooks` sends signed event notifications to URLs that other
systems register: "your batch finished", "this invoice was paid". It gives
you:

- **endpoints** that an owner registers, each with a URL, an event-type filter,
  an active flag and a signing secret (encrypted at rest, rotatable);
- a **transactional outbox**. `emit()` writes the deliveries inside your
  transaction, so an event goes out if and only if the change that produced
  it commits;
- **retries** on a job queue (`hyperdjango.jobs.queue.JobQueue`) with jittered exponential backoff, a
  bounded number of attempts, a dead-letter state and an operator redeliver
  verb;
- **signed requests** (HMAC-SHA256 over a timestamp and the body) and a
  `WebhookVerifier` for the receiving side;
- **SSRF-safe targets**. Private, loopback, link-local and metadata addresses
  are refused at registration and again at every send, and the send connects
  to the address that was checked;
- **metrics, security events and doctor checks** for deliveries that stop
  arriving.

## Setup

The tables (`hyper_webhook_endpoints`, its subscription rows
`hyper_webhook_endpoint_event_types` and `hyper_webhook_endpoint_filters`,
`hyper_webhook_deliveries`, `hyper_webhook_attempts`) are models, so
`hyper setup` creates them when your application imports
`hyperdjango.webhooks`. Attempts are jobs
(`hyperdjango.webhooks_jobs.AttemptDelivery`) on a job queue, so they survive
a restart and are shared by every server process:

```python
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.webhooks import WebhookEventType, install_webhooks, register_event_type

register_event_type(WebhookEventType("batch.completed", "A batch finished"))
register_event_type(WebhookEventType("invoice.paid", "An invoice was paid"))

queue = JobQueue(app.db, name="webhooks")
attempt_job = install_webhooks(queue)  # deliveries are attempt jobs on the queue
queue.install(app)  # this process's workers make the attempts
```

`install_webhooks` returns the delivery job class (`AttemptDelivery`), so a
caller can name the attempt jobs without importing the jobs module:
`job_name_of(attempt_job)` is the `job_name` every attempt row carries, which is
what you count or search them by
(`client.search_jobs(job_name=job_name_of(attempt_job))`, `hyper jobs jobs
list`).

Event types are declared once, at import. `emit()` refuses a type that was
never declared, and an endpoint can subscribe only to declared types.

## Endpoints

An endpoint belongs to an **owner**, an `EntityRef` such as
`EntityRef("org", org.id)` or `EntityRef("user", user.id)`. Every verb takes the
owner and reaches only that owner's endpoints. When the endpoint or delivery
belongs to someone else, the verb raises `WebhookEndpointNotFound` or returns
False.

```python
from hyperdjango.audit import EntityRef
from hyperdjango.webhooks import create_endpoint, rotate_secret, set_endpoint_active

owner = EntityRef("org", org.id)
created = await create_endpoint(
    owner,
    "https://hooks.example.com/in",
    event_types=["batch.completed"],  # empty: every declared type
    description="Production receiver",
)
created.secret  # "whsec_…" — hand it to the owner now

new_secret = await rotate_secret(owner, created.endpoint.id)  # 24 h overlap
await set_endpoint_active(owner, created.endpoint.id, False)  # pause it
```

- The secret is stored in an `EncryptedField`, so the column holds a Fernet
  token keyed by `SECRET_KEY`. It is also excluded from `to_dict()`. Changing
  `SECRET_KEY` makes every stored secret unreadable, so rotate the endpoints'
  secrets when you rotate the key.
- **Rotation.** `rotate_secret(owner, id, overlap=timedelta(hours=24))` makes
  a new secret current. During the overlap, every delivery carries two
  signatures, one per secret, so the receiver can move to the new secret at
  any point inside the overlap without rejecting a delivery. `overlap=timedelta(0)`
  retires the old secret at once.
- An owner has at most `WEBHOOK_MAX_ENDPOINTS_PER_OWNER` endpoints (16 by
  default). The next one raises `WebhookEndpointLimitError`.
- **Filters.** `filters={"service_id": [3, 4], "urgency": ["high"]}` narrows
  the events of its types an endpoint receives: an event reaches it only
  when, for EVERY filtered field, the event's `data` holds that top-level
  field with one of the accepted values. A field the event does not have
  matches nothing, `true` is not `1`, and an integral float (`3.0`) is the
  integer it equals. A filter has at most 8 fields, each with 1 to 64
  accepted values: strings (up to 256 characters), 64-bit integers or
  true/false. `set_endpoint_filters(owner, id, filters)` replaces them (`{}`:
  no narrowing). The match happens in the same statement that writes the
  deliveries, for `emit` and `emit_many` alike.
- **Where a subscription lives.** The database decides which endpoints an
  event reaches, so what an endpoint subscribes to is rows, never a document
  in the endpoint row: one `hyper_webhook_endpoint_event_types` row per
  listed type (none: every type; unique per endpoint), one
  `hyper_webhook_endpoint_filters` row per accepted value (`field_name`,
  `kind` = `text` / `integer` / `boolean`, and the value in `text_value`,
  `int_value` (BIGINT) or `bool_value`, a CHECK holding exactly one set).
  Both go with their endpoint (`ON DELETE CASCADE`). `emit` passes the
  event's top-level scalar fields as typed arrays and matches them against
  those rows. `created.subscription` and
  `endpoint_subscriptions(endpoints)` read a subscription back as an
  `EndpointSubscription(event_types, filters)`.

## Emitting events

```python
from hyperdjango.webhooks import emit

async with db.transaction():
    batch.status = "done"
    await batch.save()
    await emit(
        owner,
        "batch.completed",
        {"batch_id": batch.id},
        event_id=f"batch-{batch.id}-completed",
    )
```

`emit()` writes one delivery for each of the owner's active endpoints that
wants the type, and one attempt job for each delivery, all in the caller's
transaction. On ROLLBACK there is nothing to send. On COMMIT the workers pick
the tasks up.

When the caller's transaction is open on a `Database` handle of its own (a
service verb that takes `db=`, a script's `Database(url)`), pass that handle:
`await emit(owner, "batch.completed", data, event_id=..., db=db)`. The
deliveries and their tasks are then written in that handle's transaction:
each attempt job is enqueued with `using=` that handle (`JobQueue.enqueue`), so
it rides the emit's transaction even when another transaction, on another
handle, is the flow's innermost one, and is gone with the deliveries on
ROLLBACK. Without `db=`, `emit()` writes through the process default (`get_db()`).
`create_endpoint(..., db=db)` takes the same argument.

**`event_id` is the idempotency key.** `(endpoint, event_id)` is unique. If an
endpoint already has a delivery for that id, emitting the id again writes
nothing for that endpoint, whatever `data` holds the second time: the first
emit of an id is the event. The return value, `Emitted`, lists the delivery
ids it wrote and the endpoints that were duplicates. Without an `event_id`,
each call gets a random id.

The body is the JSON envelope below. It is serialized once, stored as the
exact bytes that are signed, and never rewritten:

```json
{"id": "batch-7-completed", "type": "batch.completed",
 "created_at": "2026-09-27T12:00:00.123456+00:00", "data": {"batch_id": 7}}
```

`emit()` refuses the following before it writes anything:

- a `data` value with no JSON form (NaN, bytes, a non-string key): `ValueError`;
- a body larger than `WEBHOOK_MAX_PAYLOAD_BYTES`: `WebhookPayloadTooLarge`;
- a malformed event id (1–128 characters of letters, digits and `. _ : -`).

## The request

Each attempt is one `POST` to the endpoint's URL:

| Header                  | Value                                                    |
| ----------------------- | -------------------------------------------------------- |
| `Content-Type`          | `application/json`                                       |
| `Hyper-Webhook-Id`      | the event id: deduplicate on it                          |
| `Hyper-Webhook-Event`   | the event type                                           |
| `Hyper-Webhook-Attempt` | 1, 2, … (restarts at 1 after a redelivery)               |
| `Hyper-Signature`       | `t=<unix seconds>,v1=<hex>[,v1=<hex>]`                   |

Each `v1` is the hex HMAC-SHA256 of `"<t>." + body` under one of the
endpoint's live secrets. There are two during a rotation.

## Receiving: verification and the replay window

```python
from hyperdjango.webhooks import WebhookSignatureError, WebhookVerifier

verifier = WebhookVerifier(secrets=(HOOK_SECRET,))  # built once


@app.post("/hooks/in")
async def receive(request):
    try:
        hook = verifier.verify(request.body, request.headers.get("hyper-signature", ""))
    except WebhookSignatureError as exc:
        return Response.error(400, f"bad signature: {exc.reason}")
    if await seen_before(hook.event_id):
        return Response.json({"ok": True})  # a retry or a replay
    await handle(hook.event_type, hook.data)
    return Response.json({"ok": True})
```

- A signature verifies when **any** `v1` in the header matches **any**
  secret the verifier holds. The comparison runs in constant time over every
  pair. A receiver that is rotating its own secret holds both secrets.
- **Replay window.** The verifier refuses a signature whose timestamp is more
  than `WEBHOOK_SIGNATURE_TOLERANCE_SECONDS` (300 by default) from its own
  clock, in either direction. Inside the window, a captured request can be
  replayed byte for byte and it will verify. That is why a receiver must
  **deduplicate on the event id**.
- Delivery is **at least once**. An attempt whose worker is lost after the
  request left, but before its outcome was recorded, is made again once its
  lease lapses. A receiver can therefore see the same event id twice even
  without an attacker.
- Parsing is bounded. A header longer than 1024 characters, more than 8
  signatures, or a timestamp that is not a short run of digits is refused
  before any HMAC runs.

Answer with any 2xx status to accept a delivery. Answer `410 Gone` to retire
the URL (see below). Any other answer is a failure, and the delivery is
retried.

## Retries, dead letters and redelivery

| Outcome           | Cause                                                       | What follows                                            |
| ----------------- | ----------------------------------------------------------- | ------------------------------------------------------- |
| `success`         | 2xx                                                         | delivery `delivered`; endpoint failure count reset      |
| `http_error`      | any other status except 410                                 | retried                                                 |
| `timeout`         | the attempt passed `WEBHOOK_TIMEOUT_SECONDS`                | retried                                                 |
| `transport_error` | DNS, connect, TLS, a malformed or oversized response head   | retried                                                 |
| `gone`            | 410                                                         | delivery `gone`; endpoint disabled; its unsent deliveries `cancelled` |
| `refused`         | the host now resolves to a non-public address               | delivery `dead_lettered` at once; endpoint disabled (`disabled_reason="refused"`), its unsent deliveries `cancelled`; a security event is recorded |
| `error`           | this platform could not make the attempt (the endpoint row did not read — e.g. its secret no longer decrypts) | retried, then dead-lettered; logged with its traceback |

After failed attempt *n*, the next attempt waits a delay drawn from
`[nominal, 1.5 × nominal)` (never sooner than the nominal; `hyperdjango.backoff`), where `nominal = min(WEBHOOK_RETRY_BASE_SECONDS × 2^(n-1),
WEBHOOK_RETRY_MAX_SECONDS)`: 30 s, 1 min, 2 min, … up to 6 h. The next attempt
is an attempt job deferred by that delay (`run_in_seconds=` on the queue, measured by
the database's clock). When attempt number `WEBHOOK_MAX_ATTEMPTS` (8 by
default) also fails, the delivery becomes a **dead letter** (state `dead_lettered`).

Every attempt is a row in `hyper_webhook_attempts` that is never updated. The
row records the outcome, the HTTP status, the duration, the address connected
to, the error, and the first 512 bytes of the response body.

```python
from hyperdjango.webhooks import (
    WebhookDeadLetters,
    attempts_for,
    redeliver,
    run_due,
)

letters = WebhookDeadLetters(db, owner)  # the platform's dead-letter protocol
for letter in await letters.list():
    print(letter.id, letter.event_type, letter.last_error)
    tries = await attempts_for(letter.id, owner=owner)  # [] for another owner's
await letters.retry(None, actor=actor)  # every dead letter, attempt 1
await redeliver(delivery_id, owner=owner)  # ANY finished delivery, sent again
await run_due()  # attempt everything due now
```

Two verbs put a delivery back. `WebhookDeadLetters.retry(ids | None)` (the
platform's [dead-letter protocol](deadletters.md); `of=` filters by event
type) takes only dead letters (state `dead_lettered`) and answers a
`RetryOutcome` — the ids it put back, and each other id refused with why
(not there, not a dead letter, its endpoint off);
`redeliver(id)` takes any finished delivery — delivered, dead-lettered or
cancelled — and is how a receiver that lost an event it acknowledged gets it
again. Without `owner` each is the operator's unscoped form;
`attempts_for(id, owner=None)` is the operator's read, stated at the call
(`owner` has no default). On the command line they are
`hyper webhooks dead-letters list|retry` — the same shape as every platform
dead-letter group — and `hyper webhooks redeliver <id>` (see
[CLI](cli.md#hyper-webhooks)). A delivery
is put back only while its endpoint is active, as a new **generation**: every
task carries the generation it was queued for, so a retry queued before a
cancel and redeliver does nothing to the redelivered one (it cannot skip its
backoff). `run_due(limit)` claims and attempts every delivery due by the
platform clock. Use it to drain a backlog now, or in a test that moves the
clock.

Each attempt is made under a **lease** on its delivery row (`WEBHOOK_TIMEOUT_SECONDS`
plus a margin), stamped and compared on the **database's** clock — never a
worker's, so hosts whose clocks disagree cannot both find one lease lapsed.
Every write of the outcome is fenced on the lease token, so two workers, or a
worker and a sweep, never send the same attempt twice. Finished deliveries
and their attempts are deleted `WEBHOOK_RETENTION_DAYS` after they finish.

**Nothing stays `sending`.** A claimed attempt always ends in a recorded
outcome or is taken back:

- A failure of this platform's own after the claim (the endpoint row does not
  read, a bug in the send) is an `error` attempt, retried and dead-lettered
  like any failure.
- A task whose attempt is held under a live lease — another worker sending
  it, or one that failed after claiming — is not done: it queues itself again
  for the lease's end (`state: deferred`) and takes the claim back if it
  lapsed.
- `install_webhooks` registers `sweep_stuck()` as an idle job of the queue
  (`JobQueue.on_idle`): every `WEBHOOK_SWEEP_INTERVAL_SECONDS` (60 by
  default) an idle worker puts each `sending` row whose lease lapsed back to
  `retrying`, and gives each waiting row more than a lease and a sweep past its
  attempt time (its task was lost) a new task. It returns a
  `SweepResult(lapsed, overdue)` and is public for an operator.
- `hyper doctor` warns (`webhooks/stuck_deliveries`) about any delivery the
  sweep should have recovered and did not — the queue's workers are not
  running.

## Targets: what a URL may be

Checked at `create_endpoint()` **and again at every send**:

- The scheme is `https`. Plain `http` is allowed only with the development
  setting `WEBHOOK_ALLOW_HTTP`.
- The URL has no credentials and no fragment, is at most 2048 characters of
  plain ASCII, and contains no spaces or control characters. Write an
  international host name in its `xn--` form. Every label of the host name is
  1 to 63 letters, digits, hyphens or underscores and the name at most 253
  characters (`a..example.com` is refused, not handed to the resolver).
- The port is one of `WEBHOOK_ALLOWED_PORTS` when that setting lists any
  (`[443]` pins receivers to https's port; the default `[]` allows any).
- An IPv4 literal must be four decimal octets. Octal, hex, short and integer
  spellings (`0177.0.0.1`, `2130706433`, `127.1`) are refused, because
  parsers disagree about what they mean.
- The host is resolved, and **every** address it resolves to must be public.
  Loopback, private, link-local, reserved, multicast, CGNAT and unspecified
  addresses are refused (`hyperdjango.net.ip_is_blocked`), and so are IPv6
  site-local `fec0::/10` and Azure's WireServer `168.63.129.16`. One private
  answer among public ones refuses the whole name. The development setting
  `WEBHOOK_ALLOWED_PRIVATE_NETWORKS` (for example `["127.0.0.1/32"]` for a
  local receiver) lets listed networks through. The cloud metadata addresses
  (`169.254.169.254`, `169.254.170.2`, the EKS Pod Identity agent
  `169.254.170.23` and `fd00:ec2::23`, `fd00:ec2::254`, `100.100.100.200`,
  `168.63.129.16`) are refused whatever it lists.
- **DNS rebinding.** The send connects to the addresses it just checked, not
  to the name. TLS still verifies the certificate against the name, and the
  `Host` header carries the name. A name that answers publicly when checked
  and internally a moment later cannot move the request. A name whose answer
  changes between registration and a send is refused at the send.
- Redirects are never followed. The response is read to its head (at most
  100 header lines of at most 8 KiB each) and at most 512 bytes of body.

A refused target raises `WebhookTargetRefused` at registration, or records a
`refused` attempt at send. In both cases a `SecurityEvent.WEBHOOK_TARGET_REFUSED`
is recorded when a [security log](security.md) is installed. A 410 records
`SecurityEvent.WEBHOOK_ENDPOINT_DISABLED`.

## Observability

| Series                                          | Type      | Labels / meaning                                                  |
| ----------------------------------------------- | --------- | ----------------------------------------------------------------- |
| `hyperdjango_webhook_attempts_total`            | counter   | `outcome`: success, http_error, gone, timeout, transport_error, refused, error |
| `hyperdjango_webhook_deliveries_total`          | counter   | `result`: delivered, dead_lettered, gone, cancelled               |
| `hyperdjango_webhook_emitted_total`             | counter   | `result`: new, duplicate                                          |
| `hyperdjango_webhook_attempt_duration_seconds`  | histogram | one attempt, name resolution to response head                     |
| `hyperdjango_dead_letters{subsystem="webhooks"}` | gauge   | dead-lettered deliveries, counted when this process dead-letters or redelivers one ([dead-letter family](deadletters.md), with `hyperdjango_dead_letters_total` and `_requeued_total`) |

`hyper doctor` has a `webhooks` category:

- `dead_letters` warns with the count and a sample.
- `failing_endpoints` warns for active endpoints with at least
  `WEBHOOK_FAILING_ENDPOINT_THRESHOLD` consecutive failures.
- `stuck_deliveries` warns for deliveries claimed more than two sweep
  intervals past their lease, or waiting that long past their attempt time
  plus a lease: nothing is recovering them.
- `target_policy` fails when either development target setting is on with
  DEBUG off.

## Settings

| Setting                               | Default  | Meaning                                         |
| ------------------------------------- | -------- | ----------------------------------------------- |
| `WEBHOOK_MAX_ATTEMPTS`                | 8        | attempts before a dead letter                   |
| `WEBHOOK_RETRY_BASE_SECONDS`          | 30.0     | nominal delay after the first failure           |
| `WEBHOOK_RETRY_MAX_SECONDS`           | 21600.0  | cap on the nominal delay                        |
| `WEBHOOK_TIMEOUT_SECONDS`             | 10.0     | the whole attempt                               |
| `WEBHOOK_MAX_PAYLOAD_BYTES`           | 262144   | largest event body                              |
| `WEBHOOK_SIGNATURE_TOLERANCE_SECONDS` | 300      | receivers' replay window                        |
| `WEBHOOK_ALLOW_HTTP`                  | False    | development: plain-http targets                 |
| `WEBHOOK_ALLOWED_PRIVATE_NETWORKS`    | []       | development: networks let through               |
| `WEBHOOK_ALLOWED_PORTS`               | []       | ports a target may name; [] = any               |
| `WEBHOOK_SWEEP_INTERVAL_SECONDS`      | 60.0     | how often idle workers recover stuck deliveries |
| `WEBHOOK_MAX_ENDPOINTS_PER_OWNER`     | 16       | endpoints per owner                             |
| `WEBHOOK_FAILING_ENDPOINT_THRESHOLD`  | 20       | consecutive failures the doctor warns at        |
| `WEBHOOK_RETENTION_DAYS`              | 30       | days a finished delivery is kept                |

## Testing

`install_webhooks(queue, resolver=...)` replaces name resolution for every
target check. The resolver is an async callable `(host, port) -> addresses`.
A test can use it to map a name to a local receiver, or to rebind a name
between registration and a send.

Retry timing follows the platform clock. Move it with
`hyperdjango.testkit.clock.shifted_wall_clock` and call `run_due()`; never
sleep. `scripts/test_webhooks.py` does all of this against an asyncio
receiver on loopback.

## Why invitations do not use it

`hyperdjango.orgs.delivery` (invitation delivery) stays separate. An
invitation message carries the invitee's raw bearer token, which by design
exists nowhere but in that message: never in the database, a log line or a
signal. A durable outbox stores the body so that it can be retried. Routing
invitations through it would put the credential in a table. Invitations also
go to a person, usually by email, rather than to a URL an owner registered. An
application that wants invitations to reach another system passes an
`invite_delivery` that calls its own mailer or API.
