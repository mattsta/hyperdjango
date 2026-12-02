# Change Feed

`hyperdjango.changefeed` is the producer side of a HyperManager hub: a
service that wants other services to hear "this changed" publishes a
metadata-only **change record** (`subject`, `kind`, `metadata`), and the hub
pushes it to every subscriber whose grant covers the subject. A subscriber
then reads the authoritative state back from the producer — the hub is a
wake-up, never the record. The subscriber side is
[`ChangeFeedWatcher`](serviceclient.md#changefeedwatcher); the hub is the
bundled HyperManager service (`services/hypermanager/`).

## Install

```python
from hyperdjango.changefeed import install_changefeed
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.serviceclient import ServiceClient

outbound = JobQueue(app.db, name="outbound")
outbound.install(app)
hub_url = get_setting("MYAPP_HUB_URL")  # "" for none
install_changefeed(
    outbound,
    client=ServiceClient(hub_url, token=get_setting("MYAPP_HUB_TOKEN"))
    if hub_url
    else None,
)
```

The records live in the queue's database (`hyper_changefeed_records`, created
by `hyper setup`), which must be the one the publishing transactions write
to. The token is a hub identity with a publish grant on the producer's
subject prefix (HyperManager: `POST /v1/admin/identities` and
`/v1/admin/grants`). `client=None` is a deployment with no hub: `publish`
writes nothing and answers False — the feed is optional by construction.
HyperPager wires its hub from `HYPERPAGER_MANAGER_URL` /
`HYPERPAGER_MANAGER_TOKEN` this way.

## Publishing

```python
from hyperdjango.changefeed import publish

async with db.transaction():
    ...  # the change itself
    await publish(
        f"shop/{org_id}/order/{order.id}",
        "updated",
        {"order_id": order.id, "version": order.version},
        dedupe_key=f"order.{order.id}.{order.version}",
        db=db,
    )
```

- The record is a row written in the caller's transaction: the change and its
  record commit together or not at all, and a crash after COMMIT loses nothing.
- `dedupe_key` names the change: the same key is the same event to the hub,
  however often it is posted. Pass the change's own identity when it has one
  (a transition id, a version); without one the record mints a random key,
  kept on its row and stable across every retry.
- A record a hub would refuse is refused here, by name
  (`InvalidChangeRecord`): a subject is segments of `[a-z0-9][a-z0-9_.-]`
  (at most 64 characters each) joined by `/`, at most 200 characters; a kind
  is `[a-z][a-z_]` up to 32 characters; `metadata` is a small JSON object of
  ids and versions (4 KiB of JSON at most) — never a payload: a subscriber reads the
  state from you.
- The record carries the publishing span's `traceparent`, so the hub's spans
  join the producer's trace however late the post goes.

## Draining: order, retries and parking

The idle workers of the queue drain the rows every
`CHANGEFEED_DRAIN_INTERVAL_SECONDS` (0.5 s), at most `CHANGEFEED_DRAIN_BATCH`
(100) per pass, IN ROW ORDER, one drain at a time across every process (a
transaction-scoped advisory try-lock; a process that finds it held skips its
turn). Each post carries its `dedupe_key`:

| The hub answers | What happens |
| --------------- | ------------ |
| 2xx | the row is deleted |
| transport failure, 5xx, 408, 429 | the drain STOPS at that row and posts it again after `CHANGEFEED_RETRY_DELAY_SECONDS` (2 s), doubling to `CHANGEFEED_RETRY_MAX_SECONDS` (300 s): nothing written after it overtakes it |
| any other 4xx (a bad token, a subject outside the grant) | the row is **dead-lettered** (`dead_lettered`) — retrying cannot help — and the drain goes on to the next |

So a subscriber sees one producer's records in the order they were written —
the order of commits wherever the producer writes one subject's records under
that subject's lock, as HyperPager's incident lock does. A hub outage delays
announcements; it never loses one and never stops the producer.
`drain(limit=, at=)` is the same pass, for a test or a script;
`status()` answers whether this process publishes and to which hub.

## Dead-lettered records (the feed's dead letters)

A dead-lettered record waits for an operator: fix what refused it (the token, the
grant), then put it back — it goes in its row order:

```bash
uv run hyper changefeed dead-letters list --json
uv run hyper changefeed dead-letters retry --all --dry-run
uv run hyper changefeed dead-letters retry 41 42
```

From Python: `ChangeFeedDeadLetters(db)`, the platform's [dead-letter protocol](deadletters.md) — `.list(of=kind)` (oldest first: the order a retry puts them back in) and `.retry(ids | None, of=kind, actor=)` → `RetryOutcome`.
`delete_subjects(prefix, db=)` deletes every record still in the feed under a
subject prefix — an owner's purge (`pager/<org>/`): what it would have
announced is about rows that no longer exist.

## Observability

| Series | Labels | What |
| ------ | ------ | ---- |
| `hyperdjango_changefeed_published_total` | `result` | records handed to the feed: `queued`, or `disabled` (no hub) |
| `hyperdjango_changefeed_posts_total` | `outcome` | posts to the hub: `delivered`, `unavailable`, `refused` |

`hyper doctor --category changefeed` (`changefeed/records`) WARNs on dead-lettered
records (count and a sample) and on a backlog: the oldest queued record has
waited past `CHANGEFEED_BACKLOG_WARN_SECONDS` (300 s).

**Runbook — dead-lettered records.** The hub refused them for good. `last_error`
says why: 401/403 is the producer's token (rotated or revoked on the hub) or a
subject outside its grant. Fix the identity or the grant on the hub, then
`hyper changefeed dead-letters retry --all`.

**Runbook — backlog.** The head record's `last_error` names the hub's answer:
the hub is down or answering 5xx (the feed waits and retries by itself — check
the hub), or nothing drains: the queue given to `install_changefeed` is not
running on any process (`/ready` → `<queue>.workers`).
