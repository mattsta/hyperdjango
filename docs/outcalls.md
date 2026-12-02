# Outbound Calls

`hyperdjango.outcalls` sends one request to a URL someone configured — a
runbook action, a chat message, a ticket opened in another system — at least
once, from the transaction that caused it, and keeps a record of every
attempt and of what the target answered.

[Webhooks](webhooks.md) do this for the platform's own signed event envelope,
to endpoints their owners register. An outbound call is the general form: the
caller builds the request (method, headers, body), and a **call kind** says
what targets it may reach and what happens when it settles. Both go through
the same SSRF-pinned transport (`hyperdjango.outbound.request`): https and
public addresses only, the address checked at every attempt and dialled as
checked, redirects never followed.

## Install

```python
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.outcalls import install_outcalls

outbound = JobQueue(app.db, name="outbound")
install_outcalls(outbound, max_attempts=6, retry_delay_seconds=5.0)
outbound.install(
    app
)  # workers start with the app; /ready "outbound" (+ .workers, .housekeeping)
```

The calls live in the queue's database, which must be the one the placing
transactions write to. `max_attempts` attempts each; the wait before a retry
starts at `retry_delay_seconds` and doubles. One queue per process: a second
`install_outcalls` with another queue is refused. HyperPager runs its calls,
webhooks and chat posts on `hyperpager.outbound`.

## A call kind

A kind is registered once per purpose, at import, beside its hooks:

```python
from hyperdjango.database import Database
from hyperdjango.outcalls import CallKind, OutboundCall, register_call_kind
from hyperdjango.webhooks import TargetPolicy


async def remediated(call: OutboundCall, db: Database) -> None:
    """Runs in the transaction that records the call succeeded or dead."""
    if call.response_status == 200 and b'"remediated": true' in call.response_body:
        ...  # resolve the incident the call was placed for (call.source_id)


RUNBOOK = register_call_kind(
    CallKind(
        name="ops.runbook",
        label="Runbook action",
        policy=lambda: TargetPolicy.from_named_settings(
            allow_http="OPS_RUNBOOK_ALLOW_HTTP",
            allowed_private_networks="OPS_RUNBOOK_ALLOWED_PRIVATE_NETWORKS",
        ),
        response_bytes=8192,
        timeout_seconds=10.0,
        on_settled=remediated,
    )
)
```

| Field | What |
| ----- | ---- |
| `name`, `label` | the kind's id (1–64 characters; it is on every call row and metric) and its description |
| `policy` | a function answering the `TargetPolicy` its calls may dial — each kind its own pair of development settings (`TargetPolicy.from_named_settings`), so opening one kind's targets never opens another's |
| `response_bytes` | how much of an answer's body is kept (0 to 64 KiB); an answer past it is `too_large` and the call is dead — an answer it cannot read whole is not one it can act on |
| `timeout_seconds` | one attempt, name resolution to the answer's last byte (over 0, at most 120) |
| `headers_for(call, n, db)` | headers computed before EVERY attempt `n` (1, 2, …), outside any transaction — a signature over the attempt's own timestamp, which a receiver's replay window judges |
| `target_for(call, db)` | the URL each attempt dials instead of the stored `url`, for a target whose URL is itself a credential (a chat webhook): the owner stores it encrypted, the call row keeps a redacted form |
| `on_settled(call, db)` | runs in the transaction that records the call `succeeded` or dead, in the tenant the call was placed in |

The two named settings are the kind's own: declare them once
(`hyperdjango.conf.register_setting(SettingDefinition(...))`, a `bool` and a
`list` defaulting to off) so the environment and `.env` reach them as they
reach the platform's. With DEBUG off, `hyper doctor`'s `outcalls/target_policy` FAILs a
kind whose policy lets plain http or a private network through.

## Placing a call

```python
from hyperdjango.audit import EntityRef
from hyperdjango.outcalls import check_target, place_call

await check_target("ops.runbook", url)  # refuse a bad URL when it is configured

async with db.transaction():
    ...  # the change the call is about
    await place_call(
        "ops.runbook",
        EntityRef("runbook_action", action.id),
        url,
        idempotency_key=f"runbook:{action.id}:incident:{incident.id}:{seq}",
        method="POST",
        headers=(("Content-Type", "application/json"),),
        body=payload,
        source_id=incident.id,
        db=db,
    )
```

- The call row (`hyper_outbound_calls`) and its send job are written in the
  caller's transaction: the call goes if and only if that transaction commits.
- The `idempotency_key` names the cause: placing the same key twice is one
  call (the existing one is answered, nothing new is enqueued).
- Refused at placing, writing nothing (`CallRefused`, 400): an unknown kind, a
  method other than GET/POST/PUT/DELETE, a header with CR or LF, more than 32
  headers, a body past 256 KiB, a key or URL out of bounds.
- `check_target(kind, url)` refuses a URL the kind's policy would refuse at
  send (`WebhookTargetRefused`, 400) — call it where an operator configures
  the URL, so a typo is a 400 then rather than a dead call later.
- The call records the tenant it was placed in, and `on_settled` runs there.

## Sending, retries, dead letters

The send runs outside any transaction and appends an attempt
(`hyper_outbound_call_attempts`: outcome, status, the address dialled, how
long, the reason):

| Outcome | Cause | What follows |
| ------- | ----- | ------------ |
| `success` | 2xx | the call is `succeeded`; `on_settled` runs |
| `retry_status` | 5xx, 408, 429 | retried after the backoff |
| `unreachable` | no answer: unresolved name, connect, TLS, timeout, a malformed answer | retried |
| `error` | ours, before or after the request | retried |
| `rejected` | any other answer (a 3xx is not followed, a 4xx will not change) | `dead_lettered` at once |
| `refused` | the target is one the kind's policy does not send to | `dead_lettered` at once |
| `too_large` | the answer ran past `response_bytes` | `dead_lettered` at once |

A call whose attempts are spent is `dead_lettered` too, with its last reason
in `last_error`; `on_settled` runs for it as for a success. A worker lost
mid-send is retaken by the queue and the request is sent again — at least
once per call: a caller that wants the target to drop a duplicate sends its
idempotency key in a header. An `on_settled` hook that raises rolls back only
what it wrote, in a savepoint of its own: the call stays recorded as sent
(never sent again), and the failure is kept on the call (`settle_error`),
logged and counted.

A dead call is re-armed once its cause is fixed — queued again with a fresh
attempt budget, its earlier attempts kept, the act recorded as
`outcall.retried` by the actor:

```python
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.outcalls import OutcallDeadLetters

letters = OutcallDeadLetters(db)  # the platform's dead-letter protocol
for call in await letters.list(of="ops.runbook"):
    print(call.id, call.url, call.response_status, call.last_error)
outcome = await letters.retry([call_id], actor=Actor(user.id, ActorVia.SESSION))
outcome.require(call_id)  # DeadLetterNotFound (404) / DeadLetterRefused (409)
```

`OutcallDeadLetters` is `hyperdjango.deadletters.DeadLetters` (the same
`list` / `retry` → `RetryOutcome(taken, refused)` every queued subsystem
answers, [Dead letters](deadletters.md)). A retry inside a tenant sees only
that tenant's calls (another's is refused as not found) and refuses a call
that is not dead, each by id with why; `require(id)` raises the named refusal
for a surface that retries one. From the command line, every tenant's:

```bash
uv run hyper outcalls dead-letters list --kind ops.runbook
uv run hyper outcalls dead-letters retry --all --dry-run
uv run hyper outcalls dead-letters retry 41 42 --send-queue outbound   # the application's queue
```

`--send-queue` names the job queue the application's workers run the sends on,
where the re-armed send is enqueued (HyperPager: `hyperpager.outbound`). An id
that is not dead is named and the command exits 1. HyperPager also re-arms a
runbook action's or ticket's call from its API (`POST /api/calls/{id}/retry`).

## Reading and erasing

- `calls_for(owner, kind=None, limit=50, db=)` — an owner's calls, newest
  first; `attempts_of(call_id, db=)` its attempts in order.
- `delete_tenant_calls(tenant, db=)` — every call placed in a tenant, with its
  attempts, in the caller's transaction: the tenant's purge (matched by kind
  AND id — an organization's id and a plain tenant's are different id
  spaces).
- Settled calls and their attempts are deleted by the [retention sweep](retention.md) 30 days
  after they settled.

## Observability

| Series | Labels | What |
| ------ | ------ | ---- |
| `hyperdjango_outcall_attempts_total` | `kind`, `outcome` | every attempt |
| `hyperdjango_dead_letters_total` | `subsystem="outcalls"` | calls that died (the platform's [dead-letter family](deadletters.md); why is the call's `last_error`) |
| `hyperdjango_dead_letters_requeued_total` | `subsystem="outcalls"` | dead calls a person re-armed |
| `hyperdjango_outcall_settle_failures_total` | `kind` | settled calls whose `on_settled` raised |

`hyper doctor --category outcalls`:

- `outcalls/calls` WARNs naming the calls dead-lettered within
  `OUTCALL_DEAD_LETTERS_WINDOW_SECONDS` (a day by default — a recent failure
  to act on, not every dead letter the 30-day retention keeps), and the calls
  still queued or sending with no change for `OUTCALL_STUCK_SECONDS`
  (15 minutes): no worker is sending them — check the queue's `/ready`
  entries and its workers;
- `outcalls/target_policy` (above).

**Runbook — dead calls.** Read `last_error` and the attempts
(`hyper outcalls dead-letters list`): `rejected` with a 4xx is the target
refusing the request as built (a revoked credential, a changed API) — fix the
configuration, then retry; `refused` is the target now resolving to an address
the policy forbids — the URL is wrong, or someone pointed it inward; spent
attempts on `unreachable` are an outage that outlasted the backoff — retry
once the target answers.

**Runbook — stuck calls.** Nothing is sending: the queue's workers are down
(`/ready` → `<queue>.workers`) or wedged on a target that never answers (the
kind's timeout bounds each attempt). A lost worker's job is taken back by the
queue's monitor.
