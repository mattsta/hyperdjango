# Operating HyperPager in production

What it takes to run HyperPager so that it pages people when the things it
watches break — and keeps doing so when parts of itself break. The service's
features, routes and configuration are in [README.md](README.md); this is the
operator's side: deploying it, running several replicas, the database under
them, what it guarantees, backups, alerting on it, drilling it, and what each
health check means and what to do about it.

## Deploying

`hyper service run hyperpager` is for development: on a checkout's first run
it sets up its database with `--drop`, loads the Acme demo seed and mints this
checkout's own secrets — on a second host that would drop the first host's
data and sign with keys the first does not accept. A production deployment is
three things, each done once, and then any number of identical replicas.

### 1. One database, provisioned once

One PostgreSQL (a primary with a synchronous standby: "The database" below),
and one `hyper setup` against it per release — never `--drop`, never the demo
`--seed`, never from a replica's start-up:

```bash
export DATABASE_URL='postgresql://pager@db1:5432,db2:5432/hyper_service_hyperpager?target_session_attrs=read-write'
uv run hyper setup --app services.hyperpager.app:app
uv run hyper doctor --app services.hyperpager.app:app --category database
```

`hyper_service_hyperpager` is the database `hyper service install` points its
unit at (below); under your own process manager the name is yours.

`hyper setup` creates what is missing and repairs additively; run it again
after each upgrade, from one place, before the replicas restart. An
organization's catalog is then built without the seed ("A new organization",
below).

### 2. One set of secrets, on every replica

Every replica must hold the same `SECRET_KEY`, `SESSION_SECRET`,
`SESSION_SIGNING_KEY`, `CSRF_SECRET` and `ADMIN_SECRET` (and
`SESSION_SIGNING_KEYS` / `API_KEY_SECRETS` / `PUBLIC_ID_SECRETS` when you use
the rotation lists, and `TELEMETRY_SCRAPE_TOKEN`): a cookie, an integration key
or a one-time link signed by one replica must verify on another. Keep them in
your secret store and hand every replica the same values — never let a host
mint its own. The doctor's `security` category WARNs on a per-process random
default.

### 3. One configuration

Platform settings (bare `NAME=value`) go in the checkout's `.env`, or the
environment; HyperPager's own in `services/hyperpager/site.toml` (copy
`site.toml.example`), or `HYPERPAGER_<KEY>` (every key: README
"Configuration"). For several replicas:

```bash
# <checkout>/.env — the same on every replica
PROCESS_COUNT=4                  # server processes on this database, all hosts
RATE_LIMIT_BACKEND=database      # ingest ceiling and plan tiers counted cluster-wide
CACHE_BACKEND=database
TELEMETRY_ENABLED=true
```

```toml
# services/hyperpager/site.toml — the same on every replica
public_url = "https://pager.example.com"   # ack/resolve links and chat buttons
```

### 4. Each replica

**With systemd** — `hyper service install` writes the unit and its 0600
environment file from the registry:

```bash
# On the first host: the unit, and services/hyperpager/.env.local with the
# secrets it resolved (an exported HYPER_<NAME> wins; else minted once).
sudo env DATABASE_URL="$DATABASE_URL" uv run hyper service install hyperpager \
    --no-setup --host 0.0.0.0 --enable --start
# Every other host: the SAME secrets first -- copy services/hyperpager/.env.local
# (0600) from the first host, or export each HYPER_<NAME> from your secret
# store -- then the same command.
```

- `--no-setup`: the database was provisioned in step 1; a unit provisions
  nothing. (`--no-seed` instead creates missing tables without the demo seed;
  an install never drops anything.)
- The unit's database is `hyper_service_hyperpager` on the server(s)
  `DATABASE_URL` names — its hosts and parameters (`target_session_attrs`,
  `sslmode`) kept, the database part replaced: the one step 1 provisioned.
- The HyperManager hub is a SOFT companion (`Wants=`): its unit is installed
  beside HyperPager, and its outage never stops paging. Without its demo seed
  there is no producer identity to read: the install says so and writes the
  unit without `HYPERPAGER_MANAGER_URL` / `HYPERPAGER_MANAGER_TOKEN` (no change
  feed) unless you export both — a hub you run, and a token for an identity
  with a publish grant on `pager/` ("The change-feed hub", below).
- `hyper service install hyperpager --dry-run` prints the units and the
  environment file (secrets redacted) without writing anything.

**With your own process manager** — run, on every replica, with the shared
environment:

```bash
uv run hyper run --app services.hyperpager.app:app --prod --host 0.0.0.0 --port "$PORT"  # the port your load balancer forwards to
```

Put a load balancer in front that probes `/ready` (no stickiness needed:
sessions and the login lockout are in the database), and confirm the replica
set with the checklist below.

### The change-feed hub (optional)

Every incident move can be announced to a HyperManager hub as a change record
(`pager/<org>/<subject>/<id>`). Run the hub as its own deployment
(`services/hypermanager/`), create an identity for HyperPager with a publish
grant on `pager/` (`POST /v1/admin/identities`, `POST /v1/admin/grants` with an
admin identity), and give every replica `HYPERPAGER_MANAGER_URL` and
`HYPERPAGER_MANAGER_TOKEN`. Without them nothing is written to the feed; with
them, a hub outage only delays announcements ([Change Feed](../../docs/changefeed.md)).

### The replica checklist

1. `PROCESS_COUNT` states the server processes on this database across every
   host, and `hyper doctor --app services.hyperpager.app:app --category config`
   passes `config/process_local_authorities` — with `PROCESS_COUNT=1` it always
   passes and only lists what would have to change, so set the count first
   ([Running several processes](../../docs/production-scaling.md#running-several-processes)).
2. `RATE_LIMIT_BACKEND=database`: the ingest ceiling and the plans' rate tiers
   are then counted once across replicas (in memory, each replica allows the
   full ceiling — and an open alert's storage bound assumes the ceiling holds
   cluster-wide: `pager/alert_history`).
3. `CACHE_BACKEND=database` (the doctor names the in-memory cache as a process-
   local authority).
4. The same secrets on every replica (`hyper doctor --category security`).
5. `/ready` probed by the load balancer, and `/metrics` scraped as job
   `hyperpager` (README "Watching HyperPager").
6. `hyper doctor --app services.hyperpager.app:app` clean on one replica.

## A new organization, without the seed

An organization registered in production has no services and no teams, so
nothing can be paged and no integration key exists to ingest with. Its owner
or an admin builds the catalog, on `/services` (the "New service", "New team"
and "Add to team" forms) or through the API, then mints a key on the
service's setup page:

```bash
# teams and members (an active member of the organization, by username)
curl -X POST /api/teams -d '{"name": "Platform"}'
curl -X POST /api/teams/1/members -d '{"username": "maya", "role": "manager"}'
# a service on the team, then its integration key (shown once)
curl -X POST /api/services -d '{"name": "db", "team_id": 1}'
curl -X POST /api/services/1/keys -d '{"name": "alertmanager"}'
```

An organization API key needs `pager.teams.write` / `pager.services.write`
(and `pager.integrations.write` for the key). An operator does the same from
the host:

```bash
export HYPER_COMMANDS=services.hyperpager.commands
hyper pager-team-create --org acme --name Platform
hyper pager-team-add-member --org acme --team 1 --user maya --role manager
hyper pager-service-create --org acme --name db --team 1
```

The operator commands read the service's settings -- its secrets among them
-- from the installed unit's environment file
(`/etc/hyperdjango/hyperdjango-hyperpager.env`, or the user unit's), else
`services/hyperpager/.env.local`; when none is readable to the account
running them, the error names those files.

## Running several replicas

Every HyperPager process is the same: the web front, the ingest routes and
its background loops, all in one process (one systemd unit, or one `hyper run
--app services.hyperpager.app:app --prod`, deployed as above). Run two or more
behind a load balancer that probes `/ready`. Nothing needs a leader:

| Loop | Why several replicas are safe |
| --- | --- |
| Deadline sweeper (escalation steps, delayed messages, quiet-hour releases) | A due deadline is claimed `FOR UPDATE SKIP LOCKED` and fired in the claim's transaction: exactly one replica fires it, and its effects commit with the claim (`hyperdjango.deadlines`). |
| Message, outbound and maintenance queues (`hyperpager.messages`, `hyperpager.outbound`, `hyperpager.maintenance`) | Job queues (`hyperdjango.jobs`): a job is claimed by one worker; a worker lost mid-send is found by any replica's monitor and its job retried (`hyperdjango_jobs_stuck` while it waits, `hyperdjango_jobs_claimed_total{how="reclaimed"}` when it is taken back), and the send is idempotent by its key. |
| Maintenance schedules (retention sweeps) | A schedule in `jorb_schedule`, fired once per tick across the cluster by any replica's scheduler, each firing a job. |
| The live dashboard | Changes reach every replica's subscribers through PostgreSQL `LISTEN/NOTIFY` (`PgChannelLayer`, delivered on the layer's own loop); `/ready` → `channel_layer` is unhealthy while that LISTEN is lost, so a replica whose dashboards would miss the others' moves leaves the balancer until it has LISTENed again. An open dashboard holds one worker thread for as long as it is open, and an idle one writes an SSE comment every `SSE_HEARTBEAT_SECONDS` (15) so a closed tab frees its thread. A replica admits at most its worker count less `dashboard_stream_worker_reserve` (8) streams and `dashboard_streams_per_person` (4) per person; a stream past either gets one `refused` event and ends (`hyperdjango_pager_dashboard_streams_refused_total{reason}`; open streams: `hyperdjango_pager_dashboard_streams_open`), so dashboards can never take the workers ingest needs. An open stream re-checks its session and membership every `dashboard_reauthorize_seconds` (30) — on its own schedule, so a busy organization's streams are re-checked as often as an idle one's — and ends when either is gone with an `ended` event naming which (`{"reason": "session"}`, or `{"reason": "membership", "org": <name>}`; `hyperdjango_pager_dashboard_streams_ended_total{reason}`, and one INFO line naming the person and organization). A stream whose live channel closes under it ends the same way with `{"reason": "channel"}` and a 5 s `retry` (counted under `reason="channel"`). A replica that is shutting down (a deploy, a restart) ends every open stream with `{"reason": "shutdown"}` and an `SSE_SHUTDOWN_RETRY_MS` (2 s) `retry` before it drains — the platform's `Response.sse` does it, so the stream no longer holds the 30 s drain window and the page reconnects to a replica still serving. The page (`static/live.js`) says which ending it was: signed out (a sign-in link) and no longer a member stop for good; a channel or shutdown ending reconnects after the `retry` and re-reads the rows; a `refused` for the person (its data carries `retry_ms`) shows a Retry button and retries once by itself after that wait — so a person with too many tabs open sees why, rather than a page reconnecting every 30 s with nothing on screen. Size `THREAD_POOL_SIZE` for the dashboards a replica serves plus its ingest concurrency. |
| Sessions and the login lockout | In the database (`DatabaseSessionStore`, `DatabaseLoginLockout`): a person signed in through one replica is served by every other, signing out ends the session everywhere, and the replicas together allow one lockout's worth of guesses. The load balancer needs no stickiness. |

What makes any replica fit to serve any request is the replica checklist
above: `PROCESS_COUNT` set to the real count (with `PROCESS_COUNT=1` the
doctor's `config/process_local_authorities` always passes), the rate limiter
and cache on the database, and the same secrets everywhere.

Scale out for availability first — two replicas in different failure
domains — and for load second: one replica's ingest path is measured in the
I10 budget (`i10_budget_ms`, default 100 ms per intake to its first page
enqueued; how it was set and what a replica sustains: "Scale" below).

## Scale

Two readings, each ONE run of the code as it stood (2026-11-07), on a 10-core
Apple M1 Max shared with other work — the host's load is beside each, and a
quieter host reads faster. Re-run them with the commands given; each writes its
numbers to `logs/`.

**One replica's ingest path — the I10 budget** (`uv run python
scripts/bench_hyperpager_ingest_wrk.py --connections 4`; 1-minute load 12.9 →
14.0). Every request a new alert: event, fold, incident, escalation run, level
1's pages, deadline — 29 statements in one transaction
(`scripts/count_hyperpager_intake.py`). I10 as the intakes measured it
(`Page.intake_us`, 4,404 intakes): **p50 13.9 ms, p99 83.3 ms**, p99.9 130 ms.
The HTTP answer, commit included: 138 req/s, p50 25.5 ms, p99 126 ms. The path
is round-trip bound (Tachyon: the top self time is the database calls). The
default `i10_budget_ms` is **100 ms**: that p99 with ~20 % headroom, on a bucket
edge of `hyperdjango_pager_ingest_to_page_seconds`. The in-process path is also a
scaling workload, `pager_ingest` (`uv run python -m benchmarks.scaling run
--only pager_ingest --with-database`).

**Two replicas soaked for 10 minutes** (`uv run hyper-test hyperpager_soak`;
a throwaway PostgreSQL 18 cluster, `fsync = off`; each replica
`THREAD_POOL_SIZE=64`; 10 cores, 1-minute load 17.1 at the start, median 36
over the soak — the soak's own processes and the host's other work). Before the
load, 2,000 organizations with 4,000 services and 4,000 open incidents, made
through the service's own writers in 45 s. Then at once: an ingest storm through each
replica (wrk, 8 connections, 400 services, 9 triggers to 1 resolve), a one-key
storm, a pacer opening and resolving Acme incidents ten times a second, 20 live
dashboards per replica on Acme's stream (40 Acme members, one dashboard each —
inside `dashboard_streams_per_person`), and wrk on the public status page.

| Measurement | Reading |
| --- | --- |
| Ingest, replica a / b | 393 / 362 req/s, p50 16.5 / 17.9 ms, p99 210 / 212 ms |
| One-key storm (coalescing) | 91 req/s, p50 19.3 ms, p99 208 ms |
| Events recorded | 518,674 in 600 s (864/s; rows plus coalesced counts) |
| Pacer (each event to its 202) | 11,296 events, p50 31 ms, p99 243 ms |
| Live dashboards (40) | every one stayed subscribed and received all 11,297 moves; a move to its arrival p50 16.8 ms, p99 184 ms, worst 1.5 s |
| Status page | 1,019 req/s, p50 3.2 ms, p99 117 ms |
| Replica RSS a / b | 478 / 478 MB at the start, peak 568 / 590 MB, 521 / 402 MB at the end |
| PostgreSQL connections | 155 → peak 167 (two replicas' pools, listeners, job workers) |
| Incidents | 57,069 at the end, ~11,200 open throughout |
| Errors | 0 non-2xx, 0 socket errors, 0 pacer failures, 0 dashboard errors |

At the end I13 (every event answered 202 recorded), I5 (no incident silently
stuck, no pager deadline dead-lettered) and I6 (every run's steps once each and none
early; 5,654 pages to verified contacts, 5,654 messages, each sent once) held.

What this soak found, fixed with it: a transaction on a worker thread past the
native slot table's 64 threads ran its statements on different connections
(deadlocks, a savepoint refused, two writers past an alert key's lock); a
dashboard on one replica never received the moves made through the other; a
dashboard signed in through one replica was sent to the other's sign-in page;
and an idle dashboard whose tab closed held its worker thread for good. A
later run found the soak itself stale (its 40 dashboards were one person's,
32 refused by the per-person limit added after it) and, beside it, that an
open stream re-checked its session only in a pause between hints — a busy
organization's dashboards were never re-checked; both fixed.

## The database

HyperPager is as available as its PostgreSQL. Run a primary with at least one
streaming replica and a failover manager (Patroni, a managed service's own);
point HyperPager at the address that follows the primary. A failover drops
every connection: the driver replaces a failed connection on its next use,
in-flight requests fail and are retried by their callers (an integration
retries its webhook; a person retries the click), and the deadline ledger
fires whatever came due during the gap as soon as a sweep runs again —
nothing that was due is skipped.

**Replicate synchronously.** An event is answered 202 only once its row has
committed (I13). Across a failover that holds only if the standby that is
promoted already had the commit: run the standby synchronously
(`synchronous_commit = on` and the standby named in
`synchronous_standby_names`, or your failover manager's synchronous mode).
With asynchronous replication a failover can lose the last events the old
primary acknowledged. Point HyperPager at every host with
`target_session_attrs=read-write` (`postgresql://…@db1:5432,db2:5432/pager?target_session_attrs=read-write`)
and each connection finds the primary of the moment.

**Drilled.** `uv run hyper-test hyperpager_drills` runs two replicas against a
throwaway primary and synchronous standby and breaks them: PostgreSQL
restarted and then failed over mid-traffic, a replica killed with a page in
flight, a webhook target that stops answering, and a replica's clock stepped
forward and back. After each it reads back from the database that every
event answered 202 is recorded, that no incident is stuck and that every
escalation step fired exactly once.

**Connection pooling.** Each process keeps its own pool (`POOL_SIZE`,
derived from `THREAD_POOL_SIZE`; `hyper doctor --category database`). An
external pooler is optional; if you put one in front, it must be in
**session** mode: HyperPager holds `LISTEN` connections, takes advisory
locks for the duration of a statement's transaction, and uses named prepared
statements, none of which survive transaction-mode pooling. Size PostgreSQL's
`max_connections` for every replica's pool plus its listener connections.

## Storms

A monitoring system in trouble can send thousands of events a minute for one
alert. HyperPager records a storm, bounds what it stores, and refuses only
past a ceiling — never silently (how each step works: README "Alerts"):

1. **Every event is answered and counted.** An identical repeat at the same
   instant as a stored trigger is counted on it (`repeats`, the alert's
   `coalesced_count`); every other event is a row (~1 KB with its decision
   trace) — `hyperdjango_pager_events_total{action,outcome}`.
2. **An open alert's storage is bounded.** Past `alert_history_max` (65,536)
   stored events the intake compacts the alert's settled events
   (`hyperdjango_pager_events_compacted_total`): at most about 64 MB per open
   alert, however long the storm. The bound holds while `alert_history_max`
   exceeds `10 × ingest_ceiling_per_minute + 6` and the ceiling holds
   cluster-wide (`RATE_LIMIT_BACKEND=database`); `pager/alert_history` checks
   both.
3. **Past the ceiling, refused with 429.** Past `ingest_ceiling_per_minute`
   (6000) events per service per minute, ingest answers 429 with `Retry-After`
   (`hyperdjango_pager_ingest_ceiling_refused_total`) and the source sends
   again. Accepted consequences of compaction: a compacted event is gone before
   the 30-day event retention (its count stays), and explaining it answers the
   404 that says so.

**Runbook — a storm (`HyperPagerIngestCeilingRefusing`).** A service is past
its ingest ceiling: its source is retrying refused events. The series is
cluster-wide, so find the source by its burst: the service's setup page
(`/services/{id}`) lists the events it last received, and the storming alert's
`event_count` and `coalesced_count` climb (`GET /api/alerts/{id}`). A source
in a loop (re-sending one alert) is the source's to fix; a real burst may
warrant a higher `HYPERPAGER_INGEST_CEILING_PER_MINUTE` — and then a higher
`HYPERPAGER_ALERT_HISTORY_MAX` too (keep it above `10 × ceiling + 6`), and
the disk for it. With the in-memory rate limiter each replica allows the full
ceiling: set `RATE_LIMIT_BACKEND=database`.

## Guarantees

What HyperPager promises, how, and what holds it to it. The ids are the ones
the doctor, the alerts and the tests name.

| Id | Guarantee | Mechanism | Proved by | Watched by |
| -- | --------- | --------- | --------- | ---------- |
| I5 | **No incident is silently stuck**: every incident ends acknowledged, resolved, or with its escalation exhausted and its fallback paged | each level's timeout is a row of the deadline ledger, fired once across the cluster; a step that keeps failing is dead-lettered, never dropped | `scripts/test_hyperpager_escalation_runs.py`, `test_hyperpager_drills.py`, `test_hyperpager_soak.py` | `pager/stuck_escalations`; `HyperPagerEscalationStepsLate`, `HyperPagerDeadlineSweepsFailing` |
| I6 | **Each step fires once**: every escalation step, timeout and delayed message has its effect once, despite replicas, crashes and retries | the deadline is claimed `FOR UPDATE SKIP LOCKED` and its effects commit with the claim; sends are idempotent jobs keyed by the page | `scripts/test_deadlines.py`, `test_hyperpager_drills.py`, `test_hyperpager_soak.py` | `deadlines/dead_letters`, `deadlines/lag`; `HyperPagerDeadlinesBehind` |
| I10 | **Ingest to page within budget**: an intake's start to its first page enqueued, within `i10_budget_ms` (100 ms) for `i10_objective_per_mille` (99 %) of paging intakes | measured per intake (`Page.intake_us`, `hyperdjango_pager_ingest_to_page_seconds`, `hyperdjango_pager_i10_intakes_total`) | `scripts/test_hyperpager_observability.py`, `test_e2e_hyperpager_observability.py`; "Scale" above | `pager/ingest_to_page_slo`; `HyperPagerIngestToPageFastBurn` / `SlowBurn` |
| I13 | **No loss after 202**: an event answered 202 is recorded durably before the answer | the event row commits before the response; `Idempotency-Key` makes a retry one event; across a failover, synchronous replication ("The database") | `scripts/test_hyperpager_events.py`, `test_e2e_hyperpager_storm.py`, `test_hyperpager_drills.py` | the drills' and soak's read-back; refusals are `pager/ingest_rejections` / `ingest_payload_refusals` |
| I14 | **Order does not matter**: out-of-order and duplicate events (a resolve before its trigger, retries, skewed clocks) end in the same alerts as the stream in order | alerts are folded by each event's effective instant within a five-minute skew bound, refolded when an event lands in the past | `scripts/test_hyperpager_alert_fold.py`, `test_hyperpager_alerts.py` (every permutation of a stream), `test_hyperpager_compaction.py` | `pager/alert_history` |
| D2 | **Nothing shared with HyperTicket**: a ticket is one outbound call to its API per incident, never a table both write | `hyperdjango.outcalls`; the incident's id is the ticket's `external_ref` | `scripts/test_e2e_hyperpager_ticketing.py` | `outcalls/calls` |

A helpdesk, hub, chat service or runbook target that is down is a call
retried, never a page delayed: paging depends only on the database.

## Plans

An organization's plan (README "Plans": what each grants and every route an
entitlement gates) decides its rate tier, its metered request quota and two
entitlements, each refused with a 403 naming the plan and the feature where it
is used. Move an organization with the operator CLI (`--app` binds the plans
`app.py` declares; `--actor` is who the change is recorded as):

```bash
uv run hyper orgs set-plan <slug> team --app services.hyperpager.app:app --actor <operator>
```

A canceled or past-due subscription acts under `free`. Leaving
`team` stops the organization changing its automation, not what it already
configured: its endpoints, actions and channels keep firing until it deletes
them, which every plan may.

## Backups and point-in-time recovery

Take continuous WAL archiving plus periodic base backups (pgBackRest, WAL-G,
or `pg_basebackup` with `archive_command`), and test a restore on a schedule.
After restoring to a point in time:

- incidents, pages and escalations are as they were at that instant; the
  deadline sweeper fires every deadline that is due by now, so escalations
  resume where they stood rather than skipping levels;
- a message whose send was recorded after the restore point is sent again —
  delivery is at least once, and each carries its idempotency key so a
  provider that deduplicates drops the repeat;
- integration keys, contact verifications and one-time links minted after
  the point are gone: re-issue keys to the integrations that need them.

Retention (`MessageDelivery`, security log, history) is swept by the
maintenance scheduler; a restored database is swept again on the next tick.

## Alerting on HyperPager itself

A pager cannot be the only thing that notices it is down. Load
[`alerts/hyperpager.rules.yml`](alerts/hyperpager.rules.yml) into the
Prometheus that scrapes HyperPager (`/metrics`, with
`authorization: {type: Scrape, credentials_file: …}` — the platform's
`TELEMETRY_SCRAPE_TOKEN`), and route its alerts through an Alertmanager whose
receivers are **not** this HyperPager: a second paging service, a phone
tree, the on-call alias's email. Scrape every replica as job `hyperpager`
(the liveness rule reads `up{job="hyperpager"}`; README "Watching
HyperPager"). The rules cover the I10 burn (fast and slow), late escalation
steps and deadline lag, failing deadline sweeps, a provider out of rotation,
a channel's sends failing, incidents on a service with no escalation policy,
a service past its ingest ceiling, pages with no route, a job taken back from
a lost worker (at once) and jobs stuck in flight, and a replica that cannot be
scraped. Each names the section below that says what to do.

`HyperPagerWatchdog` always fires. Send it to an external dead-man's switch
(a heartbeat service that pages when the heartbeat STOPS): that is the
proof that Prometheus, its rules and Alertmanager are themselves alive. Every
series the rules name is held to the code by
`scripts/test_hyperpager_alert_rules.py`.

## Drilling a deployment

`uv run hyper-test hyperpager_drills` and `hyperpager_soak` are the developer's
drills: a throwaway cluster on the build host. A deployment is drilled on
itself — a staging copy with the production topology, or production in a
window you announce — with a test service whose escalation policy pages a
drill rota (people who expect it), and the same read-back after each step:

| Step | Break | Expect |
| ---- | ----- | ------ |
| 1 | Send a trigger to the test service (`hyper pager-page --org <org> --service <id> --summary drill --severity critical`) | one incident, the rota paged once per contact method, a 202 for every event |
| 2 | While a page is in flight, kill one replica (`systemctl kill -s KILL hyperdjango-hyperpager`) | the other replicas carry on; the lost worker's send is taken back and sent once (`HyperPagerJobsReclaimed` fires — expected here) |
| 3 | Switch the database over (your failover manager's switchover) mid-traffic | statements in flight fail once and are retried by their callers; every event answered 202 before the switch is in the new primary; `/ready` recovers on every replica |
| 4 | Point a webhook endpoint at a target that answers 503 | its deliveries retry, then dead-letter; `hyper webhooks dead-letters list` names them; `retry` after the target recovers |
| 5 | Leave the rota unacknowledged | each level fires once, on time (`hyperdjango_pager_escalation_step_lag_seconds`), then the fallback |

After each: `hyper doctor --app services.hyperpager.app:app --category pager`
(no stuck escalation, no undelivered or stuck page), `hyper deadlines
dead-letters list` (no failed step), and the incident's page (`/incidents/{id}`):
every step once, every message sent once. Acknowledge and resolve the drill
incident when done.

## Health checks: what each means, what to do

`hyper doctor --app services.hyperpager.app:app` runs the platform's checks
and HyperPager's own (`--category pager`); `--json` / `--ci` for automation;
`hyper doctor --list --app services.hyperpager.app:app` lists every check.

### `stuck_escalations`

FAIL: a pager deadline dead-lettered (its handler raised every retry), or an
escalation is running with nothing pending — an incident that will not page
anyone again. The finding names the newest dead-lettered deadline and its error;
fix the cause, then reassign the incident or page its service by hand
(`hyper pager-page`) so somebody is reached. Late steps without failures are
`HyperPagerEscalationStepsLate`: the sweeper is behind — check the
replicas are up and the database is not saturated.

### `ingest_to_page_slo`

WARN/FAIL: the last hour's I10 burn — intakes that took longer than
`i10_budget_ms` from arrival to their first page enqueued — at 1x / 14.4x
the budget. Profile the ingest path on a quiet replica
(`scripts/profile_live_server.py`), check database latency
(`hyper doctor --category database`), and add replicas if one is CPU-bound.
No verdict below `i10_min_sample` intakes.

### `undelivered_pages`

FAIL: page messages dead in the last day (every attempt spent, or refused
for good) — those people were not reached on that channel. The finding
names the newest's channel and error. The escalation went on to its next
level as the policy says.

- Read why: `hyper messaging dead-letters list --channel <channel>` (each
  delivery's `last_error` names every provider's reason) and
  `hyper doctor --category messaging` (a plugin that would not import, a
  required setting nobody set).
- A provider that fails `MESSAGE_PROVIDER_FAILURES` (3) sends in a row leaves
  rotation for `MESSAGE_PROVIDER_COOLDOWN_SECONDS` (60 s) on that replica —
  `hyperdjango_message_provider_healthy{channel,provider}` reads 0 and
  `HyperPagerProviderOutOfRotation` fires — and the channel's next provider
  takes its sends. A channel with ONE provider has nothing to fall back on:
  install a second (`MESSAGE_PROVIDER_ORDER`, [Messaging](../../docs/messaging.md#several-providers-for-one-channel)).
- Once the provider is back, send what died again:
  `hyper messaging dead-letters retry --channel <channel> --send-queue hyperpager.messages`.
  A page that is no longer wanted (the incident resolved since) is better left.

### `stuck_pages`

FAIL: page messages queued or sending with no change for
`MESSAGE_STUCK_SECONDS`: no worker is sending them. Check the message queue
is running on some replica (`/ready` → `hyperpager.messages`) and that its
workers are not wedged on a provider that never answers (the send timeout
bounds each attempt).

The two alerts on the job queues point here. `HyperPagerJobsReclaimed`
fires on the first job the monitor takes back from a lost worker
(`increase(hyperdjango_jobs_claimed_total{how="reclaimed"}[15m]) > 0`, no
waiting period): a replica or one of its workers died, or stalled past the
liveness grace, mid-job. The job was requeued (a send runs again; it is
idempotent by its key) or, when it was running and is not idempotent,
dead-lettered. Find the replica that went away (its log,
`hyper jobs workers list`), and check for attempts that came back after
it (`hyperdjango_jobs_attempts_superseded_total`: a worker that was only partitioned,
whose outcome the epoch fence discarded). `HyperPagerJobsStuck`
(`hyperdjango_jobs_stuck` above zero for 15 minutes) covers the wait before the
monitor finds such a worker, and a job wedged on a live one.

### `ingest_rejections`

WARN: integrations whose key, bearer or SNS signature did not verify, or
whose plan tier refused them, in the last hour (from the security trail). A
monitoring system is sending with a revoked or mistyped key: re-issue its
integration key, or raise the organization's plan if it is rate-limited.

### `ingest_payload_refusals`

WARN: keys whose events ingest refused for what they said — a payload or a
mapping that no longer holds (a source changed its format). The finding
names the key; fix its mapping or the source.

### `coverage`

WARN: a schedule an escalation targets leaves nobody on call in the next 7
days; the finding names the first gap. Add a layer or an override before the
gap begins.

### `unreachable_people`

WARN: people an escalation can page who have no verified contact method —
paging them reaches nobody. Ask them to add and verify one; a page that
finds no route is counted (`HyperPagerPagesWithNoRoute`).

### `alert_history`

WARN: `alert_history_max` does not exceed what one key can hold unsettled at
`ingest_ceiling_per_minute` (`10 × ceiling + 6`), so a storm at the ceiling
stores past it; or an open alert stores more than it now — ingest past the
ceiling (the in-memory rate limiter counts per replica), or a storm whose
first trigger is not yet settled. Raise `HYPERPAGER_ALERT_HISTORY_MAX`, lower
`HYPERPAGER_INGEST_CEILING_PER_MINUTE`, or count the ceiling cluster-wide
(`RATE_LIMIT_BACKEND=database`). Nothing is lost either way: the bound is
storage, every event is still counted.

### `zone_database`

WARN: the IANA time-zone release this process resolves zones with differs
from the `tzdata` package beside it, so replicas may disagree about some
instants. Deploy the same `tzdata` everywhere.

### `rule_channels`

FAIL: page rules that message a contact method on a channel nobody
installed — that step of a page reaches nobody. Install the channel's plugin
(a `hyperdjango.messaging` entry point) or move the rules to another contact
method.

### Unrouted incidents

`HyperPagerIncidentsUnrouted` (`hyperdjango_pager_unrouted_total`): an
incident opened, or triggered again, on a service with no escalation policy —
nobody was paged for it. Give the service a policy (`PUT
/api/services/{id}/escalation-policy`, or its setup page), then page the open
incident's on-call by hand (`hyper pager-page`) or reassign it.

### The platform's categories

HyperPager runs on the platform's subsystems, and the doctor's other
categories judge them on its database (`--category <name>`):

| Category | What it says | What to do |
| -------- | ------------ | ---------- |
| `messaging` | a channel plugin that would not import; a required channel setting nobody set | install or fix the plugin; set the setting (`HYPER_<NAME>`) — [Messaging](../../docs/messaging.md) |
| `deadlines` | `deadlines/dead_letters`: steps and timeouts whose handler failed every attempt — escalations that never happened; `deadlines/lag`: the oldest due deadline waited past `DEADLINE_LAG_WARN_SECONDS` | read `hyper deadlines dead-letters list`, fix the cause, `hyper deadlines dead-letters retry` within seven days (retention deletes dead-lettered rows then); lag: no replica's sweeper is running or the database is slow (`/ready` → `deadline_sweeper`) — [Deadlines](../../docs/deadlines.md) |
| `webhooks` | dead-lettered deliveries; endpoints failing continuously; development target settings on | the receiver is the organization's: once it answers, `hyper webhooks dead-letters retry --all --send-queue hyperpager.outbound` — [Webhooks](../../docs/webhooks.md) |
| `outcalls` | runbook calls, tickets, chat posts and SNS confirmations that died; calls stuck unsent | `hyper outcalls dead-letters list`, fix the target, `hyper outcalls dead-letters retry <id> --send-queue hyperpager.outbound` (an organization re-arms its own from `POST /api/calls/{id}/retry`) — [Outbound Calls](../../docs/outcalls.md) |
| `changefeed` | records the hub refused (dead-lettered); a backlog the hub is not taking | fix the producer identity or grant on the hub, `hyper changefeed dead-letters retry --all`; a backlog is the hub down or the outbound queue not running — [Change Feed](../../docs/changefeed.md) |
| `jobs` | the three job queues' workers, schedules, dead letters, circuits, housekeeping | [the job engine's runbooks](../pyjobby/docs/OPERATIONS.md#runbooks); HyperPager's queues are `hyperpager.messages`, `hyperpager.outbound`, `hyperpager.maintenance` |
