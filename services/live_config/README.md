# Live Config — a three-service composition

Centralized secret/config distribution with **live invalidation**. A consumer
service (the **Storefront**) loads its runtime API keys from **HyperSecret** on
startup, caches them in memory, and subscribes to **HyperManager**'s change
feed. When an operator rotates a key in HyperSecret, the rotation propagates —
HyperSecret → HyperManager → Storefront — and the consumer converges on the new
value **with no restart and no polling loop**. Design rationale and the
credential model: [ARCHITECTURE.md](ARCHITECTURE.md).

This service does not fork or modify HyperSecret or HyperManager. They are its
**companions** in the service registry: the platform's runner starts them, and
the storefront talks to them purely over their HTTP + change-feed APIs (through
the published `SecretsClient`).

## The three services

| Service          | Role                                                        | Credential it holds                                                                      |
| ---------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| **HyperSecret**  | Secret store (ciphertext only); producer of change nudges   | `producer:hypersecret` → PUBLISH `secrets/`                                              |
| **HyperManager** | Change-notification hub (default live in-memory tier)       | —                                                                                        |
| **Storefront**   | Consumer: reads `prod/api`, watches the feed, serves config | `service:prod-api` → READ `prod/api`; `service:platform-api` → SUBSCRIBE `secrets/prod/` |

Each serves on the port the service registry gives it (`uv run hyper service
list`); `hyper service run live_config` prints all three URLs.

The Storefront's identities are **read-only** and **subscribe-only** — least
privilege. It can never write a secret or publish a change.

### Keys it manages (namespace `prod/api`)

| Key              | Class      | Behavior on the Storefront                            |
| ---------------- | ---------- | ----------------------------------------------------- |
| `stripe_pk_live` | public     | Publishable Stripe key — shown in full                |
| `maps_api_key`   | public     | Browser maps key — shown in full                      |
| `analytics_key`  | public     | Analytics client key — shown in full                  |
| `webhook_secret` | **secret** | Webhook signing secret — **used but never displayed** |

The secret-classified key is used through `secret_bytes()` (a wipeable
bytearray, zeroized after use) and shown only as a `sha256:` fingerprint. Its
plaintext never appears on any endpoint or in any log.

## Prerequisites

- PostgreSQL running locally (the companions each own a database:
  `hyper_service_hypersecret` and `hyper_service_hypermanager`).
- This repository, with `uv` (Python 3.15 free-threaded) and the native
  extension built (`uv run hyper-build`).

## Run the mesh (one command)

```bash
uv run hyper service run live_config
```

The platform's runner does the whole sequence the registry declares:

1. starts **HyperManager**, then **HyperSecret** (its own companion is
   HyperManager), each set up and seeded into its own database — their seeds
   mint the identity tokens and write the namespace KEK files;
2. runs `live_config`'s **prestart step** `provision-keys`
   (`provision_keys.py`), which publishes the four keys above into `prod/api`
   as `operator:admin` — the operator token is handed to that step and to
   nothing else (a key already at its value is left alone, so a re-run
   publishes nothing);
3. starts the **Storefront** with only its own bindings: HyperSecret's and
   HyperManager's URLs, its READ and SUBSCRIBE tokens, and the path of the
   `prod-api.kek` HyperSecret exposes;
4. prints every URL that answers and supervises all three until **Ctrl-C**
   (or `uv run hyper service stop live_config`), which stops the whole mesh.

`uv run hyper service info live_config` prints every one of those commands by
hand, with the wiring on each. The same declarations drive
`hyper service install live_config` (systemd): the prestart step becomes a
oneshot unit with an environment file of its own — see
[Running services](../../docs/running-services.md#prestart-steps-deployment-steps-between-companions-and-the-app).

## See the live config

```bash
export STOREFRONT_URL=http://127.0.0.1:<port>   # the Storefront URL the run printed
curl -s $STOREFRONT_URL/config | python -m json.tool
```

Or open the human-readable status page at the Storefront's root. Each key
shows its version, value (or mask), freshness, and whether the change feed is
connected.

`feed_connected` is read from the watcher's own socket state
(`ChangeFeedWatcher.connected`), not tracked locally, so it goes **false the
moment the hub is lost** — the window in which values keep being served but
stop being invalidated, and can therefore age up to `cache_ttl_seconds`. `feed_drops`
counts feed sessions lost since startup: a climbing count means a flapping hub.
Startup waits up to `feed_connect_timeout_seconds` (15s) for the first connect so the
reported state is accurate from the first request; if the hub is down the
storefront still comes up on its warmed cache and says so.

Endpoints:

| Method | Path                | Purpose                                                                                      |
| ------ | ------------------- | -------------------------------------------------------------------------------------------- |
| GET    | `/`                 | Human-readable status page                                                                   |
| GET    | `/config`           | JSON: `feed_connected`, `feed_drops`, `{key: {version, value_or_masked, refreshed_at, ...}}` |
| GET    | `/events`           | Server-Sent Events: a snapshot, then a notice per rotation                                   |
| GET    | `/health`           | Liveness (`mount_health`)                                                                    |
| GET    | `/ready`            | Readiness: config loaded, feed watcher running (`mount_health`)                              |

## The live-rotation demo

The money shot — a rotation propagates into the running consumer. In a second
terminal, with the mesh up:

```bash
uv run python -m services.live_config.demo
```

It reads the Storefront's current config (noting `stripe_pk_live`'s version),
rotates that key in HyperSecret as the operator, then polls the Storefront
until the version increments — proving the change flowed through the feed into
the running consumer. It prints a before/after and confirms the
secret-classified key is never exposed. It finds the mesh through the ports the
run recorded and acts with the `provision-keys` step's own bindings, so it
names no port, path or token itself.

Do it by hand instead:

```bash
export HYPERSECRET_URL=http://127.0.0.1:<port>   # the HyperSecret URL the run printed
export HYPERSECRET_TOKEN=$(jq -r '."operator:admin"' services/hypersecret/.runtime/secret_demo/tokens.json)
KEK=services/hypersecret/.runtime/secret_demo/prod-api.kek

# note the current version
curl -s $STOREFRONT_URL/config | python -c "import sys,json;print(json.load(sys.stdin)['keys']['stripe_pk_live']['version'])"

# rotate (a put is also a rotation)
uv run python -m services.hypersecret.provision \
    put prod/api stripe_pk_live --kek-file "$KEK" --value pk_live_ROTATED_v2

# re-read — the version has incremented and the value changed, no restart
curl -s $STOREFRONT_URL/config | python -m json.tool
```

What to observe: the Storefront never restarts, yet `stripe_pk_live` shows the
new version and value within a moment of the rotation. HyperSecret pushed a
metadata-only nudge to HyperManager; the Storefront's watcher invalidated the
cached key and lazily re-fetched. The `webhook_secret` mask never changes to
plaintext.

## Clean teardown

**Ctrl-C** in the `hyper service run` terminal (or `uv run hyper service stop
live_config` from another) stops all three services. The companions' data
stays in their databases; `uv run hyper service run live_config --fresh`
drops and re-seeds them.

## Test

```bash
uv run hyper-test e2e_live_config
```

Boots all three services on isolated ports/databases and asserts: the
provisioning step publishes the keys and a re-run publishes nothing; the
Storefront loads them at their initial versions; a rotation in HyperSecret is
reflected within a bounded wait (live propagation through the feed); and the
secret-classified key is never exposed in plaintext on any endpoint.

## Layout

```
live_config/
├── app.py             the Storefront: in-memory config cache + feed watcher + endpoints
├── config.py          StorefrontConfig (LIVE_CONFIG_* env / TOML tunables)
├── provision_keys.py  the prestart step: publish the storefront's keys as the operator
├── demo.py            scripted live-rotation proof (before/after) against a running mesh
├── README.md          this runbook
└── ARCHITECTURE.md    data flow, credential/scoping model, security posture
```
