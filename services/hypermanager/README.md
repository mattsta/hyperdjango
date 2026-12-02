# HyperManager

An infrastructure change-notification hub: producers publish metadata-only
change records under hierarchical subjects; subscribers learn that a covered
subject changed and re-pull whatever changed from the producing system on their
own schedule. The hub carries _that something changed_ — never the changed
value. Design: [ARCHITECTURE.md](ARCHITECTURE.md).

HyperSecret is the first producer (secret rotations/expiries/exposures);
anything that manages infrastructure can publish. Services subscribe and
converge live instead of restarting.

## Delivery tiers

A hub runs one of three tiers, chosen at boot by two config selectors. The same
wire protocol and the same client serve all three — the `hello` frame declares
which tier is running.

| `HYPERMANAGER_LEDGER_MODE` | `HYPERMANAGER_CATCH_UP_RING_SIZE` | Tier          | What you get                                                                     |
| -------------------------- | --------------------------------- | ------------- | -------------------------------------------------------------------------------- |
| `0` (default)              | `> 0` (default 1024)              | **catchup**   | Live in-memory pub/sub; a bounded ring lets a brief reconnect replay the misses. |
| `0`                        | `0`                               | **ephemeral** | Live pub/sub, no ring — every (re)connect resyncs. Simplest tier.                |
| `1`                        | (n/a)                             | **ledger**    | Opt-in durable audited log: at-least-once ordered replay + retention.            |

- **Default (catchup / ephemeral)** — a publish assigns an in-memory monotonic
  sequence and pushes the event straight to connected subscribers whose prefixes
  cover the subject; the client refetches the changed state itself. In catchup a
  bounded ring retains recent events so a subscriber that briefly dropped off
  replays exactly what it missed; overrunning the ring (or a restart) resyncs.
  No Postgres on this path. Best-effort by design — a live nudge, not a log.
- **Ledger (`HYPERMANAGER_LEDGER_MODE=1`)** — the opt-in persistent-audit tier:
  an append-only `ChangeEvent` log whose id is the feed position is the single
  ordered source of truth. Subscribers pull `replay(after=<position>)` in order and
  the live WebSocket carries only content-free wake hints, so ordering and
  **at-least-once** delivery hold by construction under concurrent publishers,
  sharded fan-out, and dropped or coalesced wakes. Adds retention trimming,
  `/v1/events` replay, `/v1/head`, and idempotent-publish durability.

## Features (all tiers)

- **Hierarchical subjects + prefix grants** — `secrets/prod/api/stripe_key`;
  identities are granted publish/subscribe on subject prefixes, enforced on every
  delivery (and on replay in ledger mode), fail closed.
- **Two authentication legs** — signed bearer tokens (`hmk_…`, hashed at rest,
  revocable) or network-verified mTLS client certificates (CN = identity),
  through one gate.
- **Idempotent publish** — a publish may carry a dedupe key; a re-POST of the
  same key returns the existing event instead of appending a duplicate. Durable
  and race-safe per producer in ledger mode; best-effort against a bounded
  recent-key set in the in-memory tiers.
- **Cross-replica fan-out** — `PgChannelLayer` (Postgres LISTEN/NOTIFY) when
  `HYPERMANAGER_PG_FANOUT=1`; single-process in-memory otherwise.
- **Ops** — Prometheus `/metrics`, health probes, HyperAdmin, OpenAPI docs, and
  (ledger mode) scheduled retention trimming.

## Setup

Three secrets must be set explicitly — the app **fails closed** (refuses to
boot) rather than run on an auto-generated per-process default:

- `HYPER_SECRET_KEY` — sessions / CSRF / signing (≥32 chars), and the secret
  the identity tokens' signing key is derived from (`HYPER_API_KEY_SECRETS`,
  newest first, overrides it for rotation); it must be stable across
  `hyper setup` and `hyper start`.
- `HYPER_ADMIN_SECRET` — the HyperAdmin panel session secret (≥32 chars).

```bash
export HYPER_SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(48))")
export HYPER_ADMIN_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(48))")
uv run hyper setup --app services.hypermanager.app:app --seed services.hypermanager.seed:run
uv run hyper start --app services.hypermanager.app:app --port "$PORT"  # the registry's: `uv run hyper service info hypermanager`
```

Seeding writes demo tokens to `services/hypermanager/.demo/tokens.json` and
provisions identities: `producer:hypersecret` (publish `secrets/`),
`service:platform-api` (subscribe `secrets/prod/`), `service:staging-worker`
(subscribe `secrets/staging/`), and `operator:admin`. Identities carry coarse
**scopes** — `feed` for the change-notification API (publish and the live feed;
plus replay/head in ledger mode), `admin` for provisioning — with prefix
grants authorizing which subjects on top.

## Subscribing (application server)

```python
from services.hypermanager.client import ManagerClient

mgr = ManagerClient("https://hypermanager.internal", token="hmk_...")


def on_change(event):
    # {"subject":"secrets/prod/api/stripe_key", "kind":"rotated", ...}
    reload_dependency(event["subject"])


watcher = mgr.watch(["secrets/prod/"], on_change)  # threaded, tier-agnostic
# ... later ...
watcher.stop()
```

`watch()` returns a framework `ChangeFeedWatcher` (from
`hyperdjango.serviceclient`). One call works against every tier with no per-tier
code: it announces its `client_id` + `prefixes` and adopts whatever delivery
model the hub advertises in `hello`. Against the default tiers it receives each
event in the feed frame and reconnects with automatic catch-up (or a resync on
overrun/restart); against a ledger hub it pulls contiguous replay pages in order
and treats the WebSocket purely as a wake hint. `on_reset(response)` fires on a
full resync. `after=N` is the ledger position to start from (ignored by the in-frame
tiers, which resume from their own `last_seq`).

## Publishing (producer)

```python
mgr = ManagerClient("https://hypermanager.internal", token="hmk_...")  # publish grant
mgr.publish("secrets/prod/api/stripe_key", "rotated", {"version": 7})
```

A producer that may publish the same change twice (a retried task, an outbox
drained again) passes a key stable across the attempts —
`mgr.publish(subject, kind, metadata, dedupe_key=str(outbox_row.id))` — and a
repeat returns the first event. Without one, `publish()` mints a per-call key and
marks the request idempotent, so the transport may safely retry it, but a second
call is a second event. Metadata is capped and must never contain secret
material — the hub is a notification bus, not a value transport.

When a `dedupe_key` is **reused** (through the SDK or a direct POST to
`/v1/events`), the key — not the body — is the identity: the original event is
returned and a changed subject/kind/metadata is dropped, not applied. Dedup is
scoped per producer, so two producers may reuse the same natural key without
colliding. In ledger mode this is durable and race-safe; in the in-memory tiers
it is best-effort (a much-later re-publish of an evicted key may append again).

### From a service, in order and durably: `hyperdjango.changefeed`

A HyperDjango service does not post to the hub on its request path. It calls
`await changefeed.publish(subject, kind, metadata, dedupe_key=..., db=db)`
inside the transaction that made the change: the record is a row of
`hyper_changefeed_records` that commits with the change or not at all. One
drain at a time (across every process) posts the rows in row order, each with
its dedupe key, and deletes them. A transport failure, 5xx, 408 or 429 holds
the feed at that row and retries it with a doubling wait
(`CHANGEFEED_RETRY_DELAY_SECONDS` to `CHANGEFEED_RETRY_MAX_SECONDS`), so
nothing overtakes it; any other 4xx dead-letters the row (`hyper changefeed dead-letters`,
`hyper doctor` category `changefeed`) and the feed goes
on. The subject grammar is the platform's
(`hyperdjango.changefeed.SUBJECT_PATTERN`), the one this hub validates with,
so a record the hub would refuse is refused at `publish`. Install it once per
process — `install_changefeed(queue, client=ServiceClient(url, token=...))`,
drained by `queue`'s idle workers (a `hyperdjango.jobs.queue.JobQueue`; `client=None`: no hub, nothing written).
HyperPager is the reference producer (`services/hyperpager/feed.py`).

## mTLS

```python
mgr = ManagerClient(
    "https://secrets.internal:9443",
    ca_file="ca.crt",
    client_cert_file="platform-api.crt",
    client_key_file="platform-api.key",
)
```

The in-process `MTLSTerminator` verifies the client certificate against the
private CA and forwards attested identity to the app; the feed WebSocket upgrades
through it transparently. Certificate issuance and the external-proxy (nginx)
alternative are shared with HyperSecret — see
`services/hypersecret/provision.py` (`ca`/`cert` commands) and
`services/hypersecret/deploy/nginx-mtls.conf`.

## Wire protocol

One protocol, tier declared in `hello`:

```
client → {"type":"subscribe","prefixes":[…],"client_id":…,"last_seq":…,"after":…}
server → {"type":"hello","mode":"ephemeral"|"catchup"|"ledger","seq":…,"head":…,"resync":…}

# ephemeral / catchup: the event itself, in the frame
server → {"type":"event","subject":…,"kind":…,"seq":N,"metadata":{…}}

# ledger: a wake hint; the subscriber pulls /v1/events?after=<position>
server → {"type":"wake","head":N}
```

In catchup, the hub first replays the missed events (`seq > last_seq`) then
streams live ones; `resync:true` (ephemeral, or a catchup overrun/restart) tells
the subscriber to full-resync from the producer first.

## Key routes

| Method | Path                                        | Purpose                                                         |
| ------ | ------------------------------------------- | --------------------------------------------------------------- |
| POST   | `/v1/events`                                | Publish a change record (publish grant)                         |
| WS     | `/ws/feed?prefixes=a,b`                     | Live feed (subscribe grant)                                     |
| GET    | `/v1/events?after=N&prefix=…&limit=…`       | Ledger replay from N: `entries`, `next_after`, `reset` — ledger only |
| GET    | `/v1/head`                                  | `{"head": N}`, the gapless head — ledger mode only             |
| POST   | `/v1/admin/identities` · `/v1/admin/grants` | Provision identity / upsert grant (admin scope)                 |
| DELETE | `/v1/admin/identities/{name}`               | Revoke an identity (admin scope)                                |
| POST   | `/v1/admin/identities/{name}/rotate`        | New token; the old one works for `overlap_seconds` (admin)      |
| GET    | `/v1/audit`                                 | Query the access trail (admin scope)                            |
| GET    | `/health` `/ready` `/admin/` `/api/docs`    | Ops surface (open)                                              |
| GET    | `/metrics`                                  | Prometheus scrape (requires an identity — token or client cert) |

`POST /v1/admin/identities` is also how a **revoked** identity is brought back: a
plain re-POST of an existing name is a `409`, but `{"name": …, "reactivate":
true}` on a revoked name reactivates it (and re-audits). Reactivation restores
the identity's original token/cert — `is_active` is the single revocation switch
both auth legs check — so rotate it (`POST /v1/admin/identities/{name}/rotate`,
which keeps the previous token valid for `overlap_seconds`, default one hour) if
it was revoked for compromise. Identities, rotation, the access trail and the
gated scrape are the platform service-identity kit
(`hyperdjango.auth.service_identity`); this service owns only its prefix grants. `/metrics` is gated behind a resolved identity so a scrape can't leak
the hub's traffic shape; `/health` and `/ready` stay open.

## Configuration

App tunables load through `HyperManagerConfig` (`config.py`): override with
`HYPERMANAGER_<FIELD>` env vars or a `site.toml` — e.g.
`HYPERMANAGER_LEDGER_MODE=1`, `HYPERMANAGER_CATCH_UP_RING_SIZE=4096`,
`HYPERMANAGER_PG_FANOUT=1`, `HYPERMANAGER_RETENTION_DAYS=7` (ledger),
`HYPERMANAGER_MTLS_LISTEN_PORT=9443`.

## Architecture

```
hypermanager/
├── app.py           server: publish, WS feed (3 tiers), ledger replay/head,
│                    admin, lifecycle
├── catchup.py       in-memory seq + bounded ring + resume query (default tiers)
├── models.py        ChangeEvent (ledger/position), ManagerIdentity, TopicGrant
│                    + subject grammar & prefix matching
├── authz.py         prefix grants (the snapshot the platform service-identity
│                    authority caches per identity)
├── client.py        ManagerClient on hyperdjango.serviceclient (publish,
│                    replay, watch → mode-aware ChangeFeedWatcher)
├── config.py        HyperManagerConfig (env/TOML tunables + tier selectors)
├── seed.py          demo identities, grants, sample events
└── ARCHITECTURE.md  delivery tiers + design rationale
```

Tests: `scripts/test_e2e_hypermanager.py` (all three tiers over the native
server: catch-up replay/resync, ephemeral, and the ledger replay/head/
retention/gapless/concurrent-dedupe suite in ledger mode; plus mTLS),
`scripts/test_e2e_hypersecret_live.py` (end-to-end live rotation convergence
with HyperSecret), `scripts/test_hypermanager_fuzz.py` (subject grammar,
catch-up seq/ring/resume + dedupe properties, mTLS head-rewrite),
`scripts/test_mtls_unit.py` (certificate issuance + terminator handshake).
