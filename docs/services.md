# Bundled Services

The production-ready services in `services/`, showcasing every major HyperDjango feature (`uv run hyper service list` prints them all). Each is a package with its own `app.py` and e2e tests; every one that owns tables also has a `seed.py` (hello, benchmark_app and live_config — whose two companions own the tables — do not).

## Quick Start

```bash
uv run hyper service list          # every service, its port, what it demonstrates
uv run hyper service run <name>    # set up, seed and serve — including companions
```

Starting from an empty machine? **[Zero to Running: Clone and Run a
Service](running-services.md)** is the full path from `git clone` to an open
browser tab, with prerequisites and troubleshooting.

`hyper service run` reads `hyperdjango/services_registry.py`, the single source
of truth for every service's app path, seed, port, required secrets and
companions. It gives each service its own `hyper_service_<name>` database,
generates and persists any signing secrets it needs, and prints every URL worth
opening. See [CLI → hyper service](cli.md#hyper-service) for the full flow and
the equivalent manual commands (`hyper service info <name>` prints them too).

The **Port** column below is the registry port each service binds under
`hyper service run` — all inside the 8600-8699 block, disjoint from the e2e
suite's reserved test ports.

## Service Catalog

### Beginner

| Service        | Directory     | Showcases                                                         | Port |
| -------------- | ------------- | ----------------------------------------------------------------- | ---- |
| **Hello**      | `hello/`      | Minimal starter — two routes, no database, no middleware          | 8609 |
| **Notes API**  | `notes_api/`  | Session auth, typed bodies, a CounterCache, cursor pagination, FTS, HyperAdmin | 8618 |
| **Forms Demo** | `forms_demo/` | Form validation, ModelForm, cross-field clean, file uploads       | 8607 |
| **REST API**   | `rest_api/`   | Platform accounts + roles, signed ids keyed by the deployment secret, author-only drafts, staff API keys that act as their owner (`UserAPIKeyAuth`), OpenAPI/Swagger | 8619 |

### Intermediate

| Service            | Directory         | Showcases                                                                                                      | Port |
| ------------------ | ----------------- | -------------------------------------------------------------------------------------------------------------- | ---- |
| **Full Stack**     | `full_stack/`     | Templates, forms, admin panel, project/task CRUD                                                               | 8608 |
| **Bookstore API**  | `bookstore_api/`  | ViewSets, serializers, CursorPagination, ETag, nested routers, RBAC                                            | 8603 |
| **Content Hub**    | `content_hub/`    | Q objects, OneToOneField, STI, custom actions, RBAC roles                                                      | 8605 |
| **WebSocket Chat** | `websocket_chat/` | Zig RFC 6455, rooms, presence, typing indicators, Channel pub/sub                                              | 8622 |
| **Task Queue**     | `task_queue/`     | @app.task, priorities, retry, dead letters, TaskGroup, cron scheduling                                                  | 8621 |
| **Blog Platform**  | `blog_platform/`  | XML sitemaps, RSS/Atom feeds, i18n (LocaleMiddleware), multi-language                                          | 8602 |
| **CMS Lite**       | `cms_lite/`       | Flat pages (FlatPageRegistry), URL redirects (RedirectRegistry)                                                | 8604 |
| **Metering API**   | `metering_api/`   | Organization-billed metering: member usage rolls up, one shared quota, IETF RateLimit headers, Decimal pricing | 8616 |

### Advanced

| Service              | Directory          | Showcases                                                                                                                                                                                                                                                                                                | Port |
| -------------------- | ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---- |
| **HyperNews**        | `hypernews/`       | Voting system, eigenvector ranking, StatusTimeline, keyset pagination                                                                                                                                                                                                                                    | 8612 |
| **HyperAI**          | `hyperai/`         | Organization-owned AI chat: org API keys, plans with metered token allowances, usage rollup and cost, SSE streaming                                                                                                                                                                                      | 8610 |
| **HyperTicket**      | `hyperticket/`     | Multi-organization helpdesk on `hyperdjango.orgs`: agents and customers as members with per-org roles, code-declared plans with metered quotas, Decimal prices, SLA, realtime                                                                                                                            | 8614 |
| **[HyperPager](hyperpager.md)** | `hyperpager/`      | On-call and incident response on `hyperdjango.orgs`: schedules resolved to who is on call at an instant, events to alerts to incidents, escalation with deadlines, notification, signed ack links, inbound/outbound integrations                                                                         | 8627 |
| **HyperSecret**      | `hypersecret/`     | Envelope-encrypted secret manager: client-side crypto, grants, audit, mTLS, live rotation                                                                                                                                                                                                                | 8613 |
| **HyperManager**     | `hypermanager/`    | Infrastructure change-feed hub: live WS pub/sub by default, opt-in durable ledger, prefix grants, mTLS                                                                                                                                                                                                   | 8611 |
| **[PyJobby](jobs/reference.md)** | `pyjobby/`         | PostgreSQL job platform with a durable execution engine: a worker fleet, cron scheduler and monitor run as the service's declared processes beside a platform front (`uv run hyper service run pyjobby`); schema from its models through `hyper setup`; the web admin, JSON API and the live dashboard (a native WebSocket admitted before the upgrade) on the front behind sign-in and RBAC (`jobs_viewer` / `jobs_operator`) or an API key, `/metrics` behind the scrape token, each half also a server of its own (`hyper jobs web` / `ws`) | 8628 |
| **Live Config Mesh** | `live_config/`     | Composition of HyperSecret + HyperManager + a Storefront consumer: fetch API keys on startup, cache in memory, hot-reload live on rotation via the change feed; `hyper service run live_config` starts its companions, publishes the keys in a prestart step that alone holds the operator token, and wires least-privilege credentials from registry bindings; plus a scripted rotation walkthrough | 8615 |
| **OrgSaaS**          | `org_saas/`        | Organizational users: memberships, per-org roles, invites, org-owned API keys, plans/seats/entitlements, usage rollup with a per-member breakdown, plan-driven rate tiers — one flag (`ORG_SAAS_MEMBERSHIP`) runs it as an open, switchable product or an invitation-only, one-organization-per-user one | 8625 |
| **Multi-Tenant**     | `multi_tenant/`    | install_organizations, organizations as tenants, per-org RBAC roles, plans/seats, org API keys                                                                                                                                                                                                           | 8617 |
| **Semantic Search**  | `semantic_search/` | pgvector, HNSW cosine similarity, OpenAI-compatible embeddings API                                                                                                                                                                                                                                       | 8620 |
| **Marketplace** ([IRX](irx.md)) | `marketplace/`     | LLM inference marketplace: catalog, provider organizations with a publisher role, listings and deployments, offers versioned in time (no overlap, held by the database), peak/off-peak rate cards by a named zone's wall clock, rate cards as per-metric prices in any unit (tokens — content and reasoning apart — characters, audio seconds, router-measured request time) with billing granularity and a double-billing refusal, offer index, exact Decimal quotes, requests frozen on a snapshot, a balanced three-party ledger, one predicate matcher, provider reports settled by a contract deadline, issues, batches, quotas and reserved concurrency, funded promotions, dual statements; a provider and customer portal (server-rendered pages over the same verbs, sign-in form, CSRF-checked forms, htmx quote) and the architecture's ten fixtures as one e2e file | 8626 |

### Infrastructure

| Service        | Directory        | Showcases                                                      | Port |
| -------------- | ---------------- | -------------------------------------------------------------- | ---- |
| **Deployment** | `deployment/`    | systemd, nginx, health probes, settings-driven production config | 8606 |
| **Benchmark**  | `benchmark_app/` | Minimal routes for load-testing raw native HTTP throughput      | 8601 |

## Features by Service

| Feature                     | Services                                                                                                                                                                                                                             |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **HyperAdmin**              | All except hello, benchmark_app, deployment, forms_demo, live_config, rest_api |
| **Swagger UI**              | Every service (`mount_docs`, held by `tests/test_services_skeleton.py`) |
| **SessionAuth**             | All auth-enabled services                                                                                                                                                                                                            |
| **RBAC Groups**             | bookstore_api, content_hub, full_stack, hypernews, hyperticket, org_saas (per-organization roles)                                                                                                                                    |
| **XML Sitemaps**            | blog_platform                                                                                                                                                                                                                        |
| **RSS/Atom Feeds**          | blog_platform                                                                                                                                                                                                                        |
| **i18n**                    | blog_platform                                                                                                                                                                                                                        |
| **Flat Pages**              | cms_lite                                                                                                                                                                                                                             |
| **URL Redirects**           | cms_lite                                                                                                                                                                                                                             |
| **Organizations**           | org_saas, multi_tenant, hyperai, metering_api, hyperticket, marketplace (org_saas is the canonical `hyperdjango.orgs` consumer: memberships, per-org roles, invites, org keys, plans and seats, usage rollup — both product shapes from one flag) |
| **Usage Metering**          | metering_api, hyperai, org_saas (per-request rollup from the member to the organization)                                                                                                                                             |
| **IETF Rate Limit Headers** | metering_api, hyperai, hyperticket, marketplace (quota refusals name the capped dimension) |
| **Meta.indexes / Meta.search** | hypernews, hyperticket, notes_api (full-text `Meta.search`); admin search columns with no trigram index are reported by `hyper doctor` (`perf/admin_search_indexes`) |
| **StatusTimeline**          | hypernews (ban/mute/staff), hyperticket (lock/mute/agent)                                                                                                                                                                            |
| **Telemetry**               | bookstore_api, hyperai, hypernews, hypersecret, hypermanager, hyperticket, task_queue, marketplace (`configure_from_settings`; all but marketplace pass `debug_defaults=True`, so spans and metrics are on under DEBUG) |
| **Envelope Encryption**     | hypersecret (AES-256-GCM client-side, AAD slot binding, KEK rotation)                                                                                                                                                                |
| **API keys**                | rest_api, bookstore_api (`UserAPIKeyMixin` + `UserAPIKeyAuth`: a key acts as its owner); hyperai, hyperticket, multi_tenant, org_saas, metering_api, marketplace (organization-owned `OrgAPIKey`); hypersecret + hypermanager (service identities) |
| **mTLS (client certs)**     | hypersecret + hypermanager (in-process terminator or external proxy; CA + cert issuance CLI)                                                                                                                                         |
| **Live change feed (WS)**   | hypermanager (three tiers: default live pub/sub, in-memory reconnect catch-up, opt-in durable ledger + cursor replay), hypersecret (watch → live rotation convergence)                                                               |
| **WebSocket**               | websocket_chat (native Zig RFC 6455)                                                                                                                                                                                                 |
| **CursorPagination**        | blog_platform, bookstore_api, content_hub, deployment, hyperai, hyperticket, multi_tenant, notes_api, rest_api |

## Seed Credentials — Dynamic by Default

No service ships with hardcoded passwords. Every seed user (and the
HyperAdmin panel user) gets its password from the settings system at seed
time, falling back to a randomly-generated value that is printed to the
startup log.

**Resolution order for app users (via `seed_password("username")`):**

1. `HYPER_SEED_PASSWORD_<USERNAME>` setting (per-user override, e.g. `HYPER_SEED_PASSWORD_ALICE`)
2. `HYPER_SEED_PASSWORD` setting (global fallback for all seed users)
3. Random — `random_password()`, one the password validators accept for that user — printed to the log so the operator can record it

**Resolution order for the HyperAdmin panel user (via `ensure_admin_user()`):**

1. Explicit `password=` argument
2. `HYPER_ADMIN_PASSWORD` setting
3. Random — `random_password()`, accepted by the validators for that account — printed to the log

### Running an example with a known password

```bash
HYPER_SEED_PASSWORD=mydevpw HYPER_ADMIN_PASSWORD=mydevpw \
  uv run hyper setup --app services.bookstore_api.app:app --drop \
  --seed services.bookstore_api.seed:run

HYPER_SEED_PASSWORD=mydevpw HYPER_ADMIN_PASSWORD=mydevpw \
  uv run hyper run --app services.bookstore_api.app:app
```

### Letting the seed pick random passwords

```bash
uv run hyper setup --app services.bookstore_api.app:app --drop \
  --seed services.bookstore_api.seed:run
# Look for "Generated seed password for 'admin': <token>" in the startup log.
```

E2E tests set both env vars in `hyperdjango/test_runner.py` so every test run gets a
deterministic, isolated password (`SEED_PASSWORD` / `ADMIN_PASSWORD` constants
in `e2e_helper.py`).
