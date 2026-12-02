# Messaging

`hyperdjango.messaging` sends a direct message to a person through a channel
they registered: email, text message, phone call, push. Each message is sent
at least once per idempotency key, its attempts are recorded, and it is never
lost to a provider outage or a crashed worker.

For the in-app inbox, realtime pushes and per-kind preferences, see
[Notifications](notifications.md). Messaging is the per-address delivery
machinery that a pager, a verification flow or a security alert needs.

## Install

```python
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.messaging import install_messaging

queue = JobQueue(app.db, name="messaging")
install_messaging(queue, max_attempts=5, retry_delay_seconds=10.0, timeout_seconds=15.0)
queue.install(
    app
)  # workers start with the app; readiness "messaging" (+ .workers, .housekeeping)
```

## Channels

A channel adapter is one provider of one channel: it has a `name` (the channel
KIND a contact method stores, `sms`) and a `provider` (`acme`), normalises or
refuses an address (`checked_address`), and sends one `MessageRequest`,
answering a `MessageOutcome(kind, provider_message_id="", detail="")`:

| `OutcomeKind` | Meaning | What the platform does |
| --- | --- | --- |
| `SENT` | Accepted; `provider_message_id` is the provider's id for it | the delivery is `sent` (a receipt may later make it `delivered` or `failed`) |
| `RETRY` | Not now (the provider is busy, rate-limited, down) | the next provider of the channel is tried; with none left, the delivery is retried after the queue's backoff |
| `PERMANENT` | It will never go (a number the provider refuses) | the next provider is tried; refused by every one, the delivery is `dead_lettered` with every provider's `detail` |

Two more outcomes are the platform's, never an adapter's answer: a `send` that
RAISES is recorded as `error`, and one that has not answered within the
`timeout_seconds` given to `install_messaging` is CANCELLED and recorded as
`timeout`. Both are treated as `RETRY`. So an adapter answers what the
provider said and lets everything else raise; it bounds its own HTTP call
below that timeout, or the platform cancels it.

`MessageRequest` carries `delivery_id`, `idempotency_key`, `channel`,
`address` (as `checked_address` stored it), `subject` and `body`. A worker
lost mid-send sends the same request again: pass `idempotency_key` to the
provider (most SMS and push APIs take one) and it drops the duplicate.

Every adapter also DECLARES itself, and `register_channel` checks the
declaration by name:

| Attribute | What it declares |
| --- | --- |
| `name`, `provider` | 1–32 lowercase letters, digits, `-`, `_`, starting with a letter |
| `capabilities` | a `frozenset[ChannelCapability]`: `SEND` (required), `RECEIPTS`, `INBOUND`, `VERIFICATION` — each one something the platform does with the channel |
| `settings` | a `tuple[ChannelSetting, ...]`: each setting it reads, `ChannelSetting(name, help, required=True, secret=False)`; its value is `setting.value()` ("" when not set) |
| `address_grammar` | the addresses it takes, in words (`"an E.164 phone number"`) |

`checked_address(address)` answers the address as it will be stored, or
raises `ValueError` naming why it cannot be one — `add_contact` turns that
into `ContactRefused` (a 400 on the routes). A capability is enforced where it
is used: `start_verification` refuses a channel without `VERIFICATION`, and
`record_receipt` one without `RECEIPTS` (`ContactRefused`, 400); an `INBOUND`
adapter must implement `parse_inbound` and a `RECEIPTS` one `parse_receipts`
(below), or `register_channel` refuses it.

A setting is an ordinary HyperDjango setting name: registering the channel
declares it to the settings framework, so it resolves like the platform's own
— `HYPER_<NAME>` in the environment or `.env`, or Django settings
(`HYPERDJANGO_<NAME>`). A channel that names a platform setting reads it as the
platform defines it.

`EmailChannel` (`"email"`, provider `mail`, through the platform mail backend;
`SEND` and `VERIFICATION`) is registered by default, and no external provider
is bundled. `channel_names()` lists every installed channel, sorted — what a
configuration that names a channel is checked against — and
`installed_channels()` the adapters themselves. `unregister_channel(name)`
uninstalls one.

### Several providers for one channel

`name` is the channel KIND a contact method stores (`sms`); `provider`
names the adapter among that channel's providers (`twilio`, `vonage`). A
channel may have several, registered like any adapter, and a send tries them
in order inside ONE attempt:

- the order is `MESSAGE_PROVIDER_ORDER` (`{"sms": ["twilio", "vonage"]}`),
  then registration order for providers it does not name — provider choice is
  configuration, never code;
- a provider that refuses (`PERMANENT`), asks to retry, times out or raises
  hands the message to the next one; each provider's try is its own
  `MessageAttempt` row (`n`, `provider`, outcome), and the delivery records
  the provider that sent it (`MessageDelivery.provider`, whose id
  `provider_message_id` is);
- refused for good by every provider tried, the delivery is `dead_lettered` with
  every provider's reason; otherwise it is retried after the queue's backoff;
- a provider failing `MESSAGE_PROVIDER_FAILURES` (default 3) times in a row
  leaves rotation for `MESSAGE_PROVIDER_COOLDOWN_SECONDS` seconds (default 60) and
  sends skip it — unless every provider of the channel is out, when all are
  tried. `provider_healthy(channel, provider)` answers it, and
  `hyperdjango_message_provider_healthy{channel, provider}` reads 0 while it
  cools down. The rotation is per process: each replica judges a provider on
  the sends it made.

A capability is the channel's if any of its providers declares it, and the
first provider in order checks addresses. `channel_providers(channel)` lists
them in the order a send tries them.

### A provider as a plugin: a worked adapter

A provider — SMS, voice, push — ships in its own distribution. Its module
calls `register_channel` when imported, and its `pyproject.toml` names the
module in the `hyperdjango.messaging` entry-point group (not
`hyperdjango.channels`, which is the WebSocket pub/sub module):

```toml
[project.entry-points."hyperdjango.messaging"]
acme_sms = "acme_sms.channel"
```

This is a complete adapter for an HTTP SMS API that takes a bearer token,
answers `{"id": …}`, and posts signed delivery receipts back:

```python
# acme_sms/channel.py
import re
from dataclasses import dataclass

from hyperdjango.messaging import (
    ChannelCapability,
    ChannelSetting,
    DeliveryReceipt,
    InboundRefused,
    MessageOutcome,
    MessageRequest,
    OutcomeKind,
    register_channel,
)
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.native._crypto import hmac_sha256_verify, signing_key
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.request import Request
from hyperdjango.webhooks import TargetPolicy

API_URL = "https://api.acme-sms.example/v1/messages"
TOKEN = ChannelSetting("ACME_SMS_TOKEN", "API token", secret=True)
SENDER = ChannelSetting("ACME_SMS_FROM", "the sending number, E.164")
RECEIPT_SECRET = ChannelSetting(
    "ACME_SMS_RECEIPT_SECRET", "signs delivery receipts", secret=True
)
E164 = re.compile(r"\+[1-9][0-9]{6,14}\Z")


@dataclass(frozen=True, slots=True)
class AcmeSms:
    name: str = "sms"
    provider: str = "acme"
    capabilities: frozenset[ChannelCapability] = frozenset(
        {
            ChannelCapability.SEND,
            ChannelCapability.RECEIPTS,
            ChannelCapability.VERIFICATION,
        }
    )
    settings: tuple[ChannelSetting, ...] = (TOKEN, SENDER, RECEIPT_SECRET)
    address_grammar: str = "an E.164 phone number (+15551234567)"

    def checked_address(self, address: str) -> str:
        number = address.replace(" ", "").replace("-", "")
        if not E164.match(number):
            raise ValueError(f"{address!r} is not an E.164 phone number")
        return number

    async def send(self, message: MessageRequest) -> MessageOutcome:
        body = fast_json_dumps(
            {"to": message.address, "from": SENDER.value(), "text": message.body}
        )
        try:
            answer = await request(
                "POST",
                API_URL,
                policy=TargetPolicy(),  # https, public addresses only
                max_bytes=4096,
                timeout_seconds=10.0,  # below install_messaging's timeout
                body=body,
                headers=(
                    ("Authorization", f"Bearer {TOKEN.value()}"),
                    ("Content-Type", "application/json"),
                    # The provider drops a repeat of a send a lost worker made.
                    ("Idempotency-Key", message.idempotency_key),
                ),
            )
        except OutboundFailed as exc:  # no answer: try again later
            return MessageOutcome(OutcomeKind.RETRY, detail=str(exc))
        if 200 <= answer.status < 300:
            sent = fast_json_loads(answer.body)
            return MessageOutcome(OutcomeKind.SENT, provider_message_id=str(sent["id"]))
        if answer.status in (408, 429) or answer.status >= 500:
            return MessageOutcome(OutcomeKind.RETRY, detail=f"HTTP {answer.status}")
        return MessageOutcome(
            OutcomeKind.PERMANENT, detail=f"HTTP {answer.status}: {answer.body[:200]!r}"
        )

    async def parse_receipts(self, callback: Request) -> tuple[DeliveryReceipt, ...]:
        signature = callback.headers.get("x-acme-signature", "")
        if not hmac_sha256_verify(
            signing_key(RECEIPT_SECRET.value()), callback.body, signature
        ):
            raise InboundRefused("bad or missing X-Acme-Signature")
        receipts = fast_json_loads(callback.body)["receipts"][:100]
        return tuple(
            DeliveryReceipt(str(r["id"]), r["status"] == "delivered") for r in receipts
        )


register_channel(AcmeSms())
```

Configure it like any setting, and point the provider's receipt webhook at
`https://<your host>/messaging/receipts/sms/acme` (mounted by
`mount_receipt_routes`, below):

```bash
HYPER_ACME_SMS_TOKEN=…
HYPER_ACME_SMS_FROM=+15550100
HYPER_ACME_SMS_RECEIPT_SECRET=…
HYPER_MESSAGE_PROVIDER_ORDER='{"sms": ["acme"]}'
```

Every such module is imported once per process, on the first channel lookup.
One that will not import is recorded rather than raised — every other channel
still loads — and `hyper doctor --category messaging` reports it:

- `messaging/channels` lists each installed channel provider
  (`channel/provider`) with its capabilities and address grammar, in the
  order a send tries them, and FAILs naming a plugin that would not import;
- `messaging/channel_settings` FAILs naming each required setting an installed
  channel declares and nobody set (a secret's value is never printed).

HyperPager's `pager/rule_channels` (`hyper doctor --app
services.hyperpager.app:app`) FAILs naming the page rules that message a
contact method on a channel nobody installed — a step of a page that would
reach nobody.

`hyperdjango.testkit.fake_channel.FakeChannel` is a scripted,
fault-injecting provider for tests. Each send to an address takes the next
mode of that address's script: `ok`, `retry`, `permanent`, `hang` or `raise`.

`FakeChannel` lives in the test's process. For a server the test started as
a subprocess, `hyperdjango.testkit.http_channel.RelayChannel` (channel
`relay`) sends each message as a POST to `<HTTP_RELAY_CHANNEL_URL>/<address>`:
a `testkit.webhook_receiver.Receiver` the test runs. The receiver's answer is
the provider's answer: 2xx is sent, 4xx is permanent, anything else is a
retry. `Answer(hold=True)` holds a request unanswered until `release_held()`.
`write_plugin_site(dir)` writes the channel as an installed plugin. Put `dir`
on the server's `PYTHONPATH`.

## Contact methods and verification

```python
from hyperdjango.messaging import add_contact, start_verification, confirm_verification

contact = await add_contact(user.id, "sms", "+15550100", label="mobile", db=db)
await start_verification(contact.id, db=db)  # sends a 6-digit code through the channel
ok = await confirm_verification(contact.id, "123456", db=db)
```

There is one row per (user, channel, address), and a person holds at most
`CONTACTS_PER_USER_MAX` (20) of them — each address can be sent verification
codes, so that bound is the bound on the codes one person can have sent to
others; one more is refused (`ContactRefused`, a 400 on the routes).

The code:

- is stored only as an HMAC under `SECRET_KEY`;
- expires after ten minutes;
- allows five wrong tries;
- works once.

A message to an unverified contact is refused unless the caller passes
`require_verified=False` (the verification message itself does).

## Sending

```python
from hyperdjango.messaging import send_message

async with db.transaction():
    ...  # what the message is about
    await send_message(
        contact,
        purpose="pager.page",
        subject="Incident 42",
        body="Payments API is down",
        idempotency_key="page:42:7:3",
        db=db,
    )
```

`send_message` writes a `MessageDelivery` row and enqueues one idempotent job
(`DeliverMessage`) in the caller's transaction. The message goes if and only if
that transaction commits. The same `idempotency_key` is one delivery, sent
once. The row records the tenant it was sent in as `tenant_kind` beside
`tenant_id` (NULL together, by CHECK; indexed together): an organization's
id and a plain tenant's are different id spaces, so a query for a tenant's
deliveries names both.

The task sends outside any transaction, bounded by `timeout`, and records a
`MessageAttempt`. Outcomes `sent`, `retry`, `permanent`, `timeout` and
`error` (the adapter raised) are each recorded.

- **RETRY, timeout or error** — retried after the queue's backoff.
- **PERMANENT, or `max_attempts` spent** — the delivery is `dead_lettered`, with the
  last reason in `last_error`.
- **A worker lost mid-send** — the queue takes the row back and the message is
  sent again. The adapter receives the idempotency key so the provider can
  drop the duplicate.

## Delivery receipts

`record_receipt(channel, provider_message_id, delivered=True|False, db=)`
takes a provider's later word, and moves a `sent` delivery to `delivered` or
`failed`. A channel that declares `RECEIPTS` implements `parse_receipts(request)
-> tuple[DeliveryReceipt, ...]` (`register_channel` refuses one without it):
it VERIFIES its provider's delivery callback and returns
`DeliveryReceipt(provider_message_id, delivered)` per message, or raises
`InboundRefused`. `mount_receipt_routes(app)` mounts `POST
/messaging/receipts/{channel}/{provider}` and returns its prefix for the
application's `csrf_exempt_prefixes`: 404 for a provider that is not installed
or declares no receipts; 401 for a callback that does not verify (a security
event, counted `hyperdjango_message_receipts_total{result="refused"}`); else
200 with whether each receipt matched a sent message.

## Dead letters

A dead letter keeps its (encrypted) body until retention deletes it, so it can
be sent again: `MessageDeadLetters(db)` is the platform's dead-letter protocol
([Dead letters](deadletters.md)) — `.list(of=channel)` lists them newest
first and `.retry(ids|None, of=channel, actor=)` requeues them from a fresh
attempt budget, answering a `RetryOutcome` (a delivery whose body was already
cleared is refused as not sendable). From
the command line: `hyper messaging dead-letters list [--channel C]` and
`hyper messaging dead-letters retry ID…|--channel C|--all [--dry-run] --send-queue
<the application's message JobQueue name>` — `--send-queue` is where the retried
send is enqueued, so it must be the queue the application's workers run
(HyperPager's is `hyperpager.messages`):

```bash
uv run hyper messaging dead-letters list --channel sms --json
uv run hyper messaging dead-letters retry --channel sms --dry-run --send-queue hyperpager.messages
uv run hyper messaging dead-letters retry 41 42 --send-queue hyperpager.messages
```

Read why first (`last_error` names every provider's reason): a retry of a
message a provider refuses for good dead-letters it again.

States run `queued → sending → sent → delivered`, or end at `failed` or
`dead_lettered`. Settled deliveries are deleted by the [retention sweep](retention.md) 30 days later.

## Inbound: replies through the channel

A channel that declares `INBOUND` lets a person answer a message through it.
Its adapter also implements `parse_inbound(request) -> tuple[InboundMessage,
...]` (`register_channel` refuses an INBOUND channel without one): it
VERIFIES its provider's callback — the provider's signature is the request's
only credential — and returns what it carries (`InboundMessage(address,
text, in_reply_to="", provider_message_id="")`), or raises `InboundRefused`.
Each message carries its provider's own id (`provider_message_id`): the
platform acts on an id once, so it must be the provider's stable id for the
message, the same on every retry of the callback.

`mount_inbound_routes(app)` mounts `POST /messaging/inbound/{channel}/{provider}`
and returns its prefix for the application's `csrf_exempt_prefixes` (the
callback carries no session). For each message the platform
(`receive_inbound`):

0. refuses a message with no provider id (or one past 255 characters) as
   `unidentified` — it could not be acted on exactly once;
1. finds the VERIFIED contact methods with that address on the channel —
   none, and the message is `unknown` (nothing acts on an address nobody
   verified);
2. finds the delivery it answers: the one the provider threaded it to
   (`in_reply_to` = our `provider_message_id`), else that contact's newest
   sent message within `INBOUND_REPLY_WINDOW` (24 h); several people sharing
   the address with nothing saying whose message it answers is `unknown` —
   acting for one of them would be a guess;
3. hands an `InboundReply(channel, provider, contact, delivery, text)` to the
   handler the delivery's PURPOSE registered with `on_inbound(purpose,
   handler)`; no handler is `unhandled`. The handler runs in a transaction
   that also records the message's id (`InboundReceipt`, table
   `hyper_message_inbound`, kept 30 days): a callback the provider retries,
   or a signed one replayed — even after a newer page, which a reply that
   does not thread would otherwise answer — is `duplicate` and acts no
   second time; two copies racing meet the receipt's unique key and the
   loser's transaction rolls back with its effects.

The route answers 404 for a channel provider that is not installed or takes
no inbound messages, 401 for a callback its channel could not verify
(recorded as an `INVALID_TOKEN` security event), and otherwise 200 with one
result per message. `hyperdjango_message_inbound_total{channel, result}`
counts them. An action a handler takes is the contact's owner's, as
`ActorVia.CHANNEL`. HyperPager's page replies (`ack`, `resolve`) are the
working example (`services/hyperpager/replies.py`).

`FakeChannel(capabilities=…INBOUND…, inbound_secret=…)` takes callbacks
signed `X-Fake-Signature: hmac_sha256_hex(signing_key(secret), body)` with a
body `{"messages": [{"address", "text", "id"?, "in_reply_to"?}]}` (`id` is the
provider message id; omit it to send an unidentified message).

## Stuck deliveries

`stuck_deliveries(purpose=None, at=None, db=)` answers the deliveries still
`queued` or `sending` with no change for longer than `MESSAGE_STUCK_SECONDS`
(default 900): no worker is sending them, and nothing has failed yet to say
so. It returns a `StuckDeliveries` with the count, the oldest delivery and
the bound. A service's doctor check reads it — HyperPager's
`pager/stuck_pages` FAILs on a page message stuck this way. The default is
longer than the longest wait between two attempts plus one attempt's
timeout, so a delivery waiting out its backoff is never reported.

## Observability

| Series | Type | Labels | What |
| ------ | ---- | ------ | ---- |
| `hyperdjango_message_attempts_total` | counter | `channel`, `provider`, `outcome` | every provider try: `sent`, `retry`, `permanent`, `timeout`, `error` |
| `hyperdjango_message_send_duration_seconds` | histogram | `channel`, `provider` | how long a provider took to answer one try (timeouts and errors included) |
| `hyperdjango_message_provider_healthy` | gauge | `channel`, `provider` | 1 in rotation, 0 cooling down after `MESSAGE_PROVIDER_FAILURES` failures in a row |
| `hyperdjango_message_receipts_total` | counter | `channel`, `result` | delivery receipts: `delivered`, `failed`, `unmatched` (no sent message carried that id), `refused` (the callback did not verify) |
| `hyperdjango_message_inbound_total` | counter | `channel`, `result` | inbound messages, by what came of each (above) |

`hyper doctor --category messaging` checks the channels and their settings
(above); dead and stuck deliveries are judged by the service that sends them
(HyperPager: `pager/undelivered_pages`, `pager/stuck_pages`).

| Setting | Default | What |
| ------- | ------- | ---- |
| `MESSAGE_PROVIDER_ORDER` | `{}` | channel → its providers in the order a send tries them |
| `MESSAGE_PROVIDER_FAILURES` | 3 | failures in a row that take a provider out of rotation |
| `MESSAGE_PROVIDER_COOLDOWN_SECONDS` | 60 | how long it stays out |
| `MESSAGE_STUCK_SECONDS` | 900 | queued or sending with no change this long is stuck |
