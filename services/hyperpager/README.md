# HyperPager — on-call, incidents and escalation

The guide — concepts, the life of an incident, the pages — is
[docs/hyperpager.md](../../docs/hyperpager.md); this is the reference.

An on-call platform on HyperDjango: schedules that say who is on call at any
instant, events from monitoring systems turned into alerts and incidents,
escalation runs with deadlines, notifications, acknowledgement and resolution,
and the automation hooks around all of it.

Every organization is a tenant ([`hyperdjango.orgs`](../../docs/organizations.md)):
its schedules, services, policies and incidents are scoped to it, its members
carry per-organization roles, its monitoring systems authenticate with
organization-owned API keys, and its plan decides the rate tier ingest runs
under. People are platform accounts.

## Run it (development)

```bash
uv run hyper service run hyperpager
```

or by hand, the same development setup:

```bash
# DESTRUCTIVE: --drop recreates the tables; the seed is demo data
uv run hyper setup --app services.hyperpager.app:app --drop \
    --seed services.hyperpager.seed:run
uv run hyper run --app services.hyperpager.app:app --port "$PORT"  # the registry's: `uv run hyper service info hyperpager`
```

The seed creates the Acme Operations organization with three responders —
`maya` (who owns it), `tom` and `ines` — and prints their passwords.

Neither is a production deployment: `hyper service run` sets up a database of
its own on a checkout's first run (with `--drop`), loads the demo seed and
mints this checkout's secrets. Deploying — one database provisioned once,
every replica on the same secrets, started without setup or seed — is
[OPERATIONS.md](OPERATIONS.md#deploying).

## Surfaces

| Path          | What                                                       |
| ------------- | ---------------------------------------------------------- |
| `/`           | The organization's on-call overview (sign-in required)     |
| `/incidents`, `/incidents/{id}`, `/incidents/{id}/postmortem` | The dashboard (live), one incident's page, its postmortem |
| `/oncall`, `/oncall/me` | Who is on call now and next; my own shifts |
| `/schedules`, `/schedules/{id}` | Schedules and their editor (preview before saving) |
| `/policies`, `/policies/{id}` | Escalation policies and their editor (each level's reach) |
| `/services`, `/services/{id}` | Services and teams (create a service, a team, put a member on one) and each service's integration setup (URLs, keys, test event) |
| `/api/me`     | Who the caller is, the organization and plan it acts under |
| `/api/schedules/…` | Schedules: layers, overrides, publish, who is on call, coverage |
| `/v2/enqueue` | Event ingest, PagerDuty Events v2-compatible (integration key) |
| `/api/services/…` | Services: create (`POST /api/services`), read, replace (`PUT`), delete (409 while an incident is open); their integration keys (mint, list, rotate, revoke) |
| `/api/teams/…` | Teams: list, create, replace, delete; `/api/teams/{id}/members` lists, adds (an active member of the organization, by username) and removes members |
| `/api/alerts/…` | Alerts: one lifetime per open `(service, dedup_key)`, with its events; `…/events/{event_id}/explain` explains one |
| `/api/incidents/…` | Incidents: list, detail (alerts and transitions), acknowledge, resolve |
| `/api/escalation-policies/…` | Escalation policies: levels, fallback, reachability report |
| `/api/oncall?service_id=` | Who a service's incident pages first, now or `at=` |
| `/api/me/…` | My contact methods (verify by code), page rules by urgency, quiet hours |
| `/api/rules/{scope}/{id}/…` | Routing rules of the organization (`organization/0`), a team or a service: draft, check, publish, versions |
| `/api/me/rules/…` | My own routing rules (how I am paged) |
| `/api/webhooks/…` | The organization's outbound webhooks: endpoints, filters, deliveries, redeliver |
| `/api/services/{id}/runbooks`, `/api/runbooks/…` | Runbook actions: a URL an incident's moves call; its calls under `/api/incidents/{id}/runbook-calls` |
| `/api/status-pages`, `/status/{slug}` (+ `/rss`, `/atom`) | Status pages: what the public is told, derived from open incidents |
| `/api/ticketing`, `/api/incidents/{id}/ticket` | Tickets in HyperTicket: the helpdesk, an incident's ticket |
| `/api/services/{id}/chat-channels`, `/api/chat-channels/…`, `/chat/{org}/incidents/{id}/{action}` | Chat channels: Slack/Teams posts on incident moves, their buttons' page; posts under `/api/incidents/{id}/chat-posts` |
| `/api/services/{id}/heartbeats`, `/api/heartbeats/…` | Heartbeat monitors: a job that must keep pinging `/v2/heartbeats/{name}/ping` |
| `/api/services/{id}/maintenance`, `/api/maintenance/…` | Maintenance windows: open, extend, end |
| `/api/services/{id}/grouping`, `…/grouping/preview`, `…/grouping/corpus` | Alert grouping: the setting, a candidate's replay, the labelled history |
| `/api/incidents/{id}/merge`, `/api/alerts/{id}/move` | People correcting grouping: merge, move, split |
| `/api/orgs/…` | The organizations layer: members, invites, keys, plans     |
| `/api/calls/{id}/retry` | Re-arm a dead outbound call (a runbook action's, a ticket's) |
| `/v2/alertmanager`, `/v2/webhook`, `/v2/sns`, `/v2/heartbeats/{name}/ping` | The other ingest sources (below), each with the integration key |
| `/analytics` | Incident analytics: MTTA/MTTR, noise, flapping, paging load (`analytics` entitlement) |
| `/l/{token}` | The one-tap acknowledge / resolve page a message links to (no session) |
| `/chat/{org}/incidents/{id}/{action}` | A chat button's confirm page |
| `/notifications`, `/notifications/…` | The signed-in person's inbox: a page's in-app leg, read marks, preferences |
| `/messaging/inbound/{channel}/{provider}`, `/messaging/receipts/{channel}/{provider}` | A channel provider's callbacks: replies to a page, delivery receipts (verified by the channel plugin) |
| `/jobs/web/{job_name}` | Job classes' own web surfaces (the platform job engine's) |
| `/login`, `/register`, `/password`, `/logout` | Sign-in (the platform's) |
| `/health`, `/ready` | Liveness; readiness (what `/ready` checks: "Watching HyperPager" below) |
| `/metrics` | Prometheus exposition, behind the scrape token |
| `/docs`, `/openapi.json` | OpenAPI document (each operation's `pager.*` scope) and Swagger UI |
| `/admin/`     | HyperAdmin — every HyperPager table, read-only (each has one writer), credentials never shown |

The pages (`/`, `/incidents…`, `/oncall…`, `/schedules…`, `/policies…`,
`/services…`, `/analytics`), the dashboard's live stream and bulk verbs, a
service's test event and a person's own settings (`/api/me/…`) are a
signed-in person's: an organization key, whatever its scopes, is refused
there (403). Keys use the `/api/…` routes, each behind its scope.

## Plans

An organization acts under one of the plans declared in `app.py`
(`hyper orgs set-plan`; a canceled or past-due subscription acts under
`free`). The seed puts Acme on `team`.

| Plan   | Seats     | Entitlements             | Metered (`http_requests`, warn) | Rate tier                     |
| ------ | --------- | ------------------------ | ------------------------------- | ----------------------------- |
| `free` | 5         | —                        | 100,000                         | `rate_limit_free` per window  |
| `team` | unlimited | `analytics`, `automation` | 10,000,000                     | `rate_limit_team` per window  |

Each entitlement is checked where the feature is used
(`services/hyperpager/entitlements.py`, the platform's
`Require.entitlement`); an organization whose plan lacks it gets the 403 that
names its plan and the feature, before anything is read or written:

| Entitlement  | Routes it gates |
| ------------ | --------------- |
| `analytics`  | `GET /analytics`, `GET /api/analytics/incidents`, `GET /api/analytics/load` |
| `automation` | `POST /api/webhooks`, `POST /api/webhooks/{id}/rotate`, `PUT /api/webhooks/{id}/active`, `PUT /api/webhooks/{id}/filters`, `POST /api/webhooks/deliveries/{id}/redeliver`; `POST /api/services/{id}/runbooks`, `PUT /api/runbooks/{id}`, `POST /api/runbooks/{id}/rotate`; `POST /api/services/{id}/chat-channels`, `PUT /api/chat-channels/{id}` |

`automation` is changing what fires on an incident's moves. Reading it (the
endpoint, action and channel lists, deliveries, runbook calls, chat posts)
and removing it (`DELETE`) are every plan's, so an organization that leaves
`team` can see and delete what it configured; what it configured keeps
firing until it does. Re-arming a dead outbound call (`POST
/api/calls/{id}/retry`) is every plan's too — a ticket's call is one, and
ticketing, status pages, heartbeats and maintenance windows are not gated —
as is a chat button (a member acknowledging or resolving an incident).

## Schedules

A schedule is a stack of layers (position 0 at the bottom) and overrides above
them all. A layer is a rotation: handoff times of the local day in its own
zone, a turn of `boundaries_per_turn` of them, its members in order, and
optional spans of the local week it applies in. Who is on call at an instant
is the override covering it, else the highest layer whose turn covers it.

| Method and path | What |
| --- | --- |
| `POST /api/schedules` | Create a draft schedule (`name`, `zone`, `description`, `team_id`) |
| `GET /api/schedules` | The organization's schedules, cursor pages |
| `GET /api/schedules/{id}?days=` | One schedule, its layers and overrides over the next days |
| `PUT /api/schedules/{id}/layers/{position}` | The layer at a position, from now on |
| `DELETE /api/schedules/{id}/layers/{position}` | End the layer in force at a position, now |
| `POST /api/schedules/{id}/overrides` | Somebody on call for `[valid_from, valid_until)` |
| `GET /api/schedules/{id}/overrides?start=&end=` | The overrides of a horizon |
| `DELETE /api/schedules/{id}/overrides/{override_id}` | Cancel an override (one in force ends now) |
| `POST /api/schedules/{id}/shifts/take` | "Take my shift": `to_user_id` covers `from_user_id`'s `[start, end)` |
| `POST /api/schedules/{id}/shifts/swap` | Two people trade shifts (`first`, `second`: `user_id`, `start`, `end`) |
| `POST /api/schedules/{id}/publish` | Require the next `coverage_days` days covered (0: draft) |
| `GET /api/schedules/{id}/oncall?at=` | Who is on call at an instant, and why |
| `GET /api/schedules/{id}/coverage?days=` | Exact gaps and single-person spans ahead |
| `GET /api/schedules/{id}/materialize?start=&end=` | Who is on call over a horizon, as intervals |
| `POST /api/schedules/{id}/layers/{position}/preview?days=` | What a layer would make of the schedule over the next days — intervals, gaps, single-source spans, `would_refuse` — written nowhere |
| `POST /api/schedules/{id}/advise` | The smallest team that keeps the rules; `alternative` compares a second rule set |
| `POST /api/schedules/{id}/generate` | A roster for a horizon that keeps the rules, or the minimal set that cannot all hold; `apply` writes it as overrides |
| `GET /api/schedules/{id}/calendar?days=&user_id=` | The same as an iCalendar (RFC 5545) from the start of today (UTC): one event per interval, one person's with `user_id` |

Edits take effect now, never in the past: an instant before an edit still
resolves to the definition in force then. An override is no exception — one
whose `valid_until` is already past is refused (400), one under way is
written from now (the answer carries the stored `valid_from`). A layer's
`PUT` answers the layer as stored, the same as a read gives back: its
handoffs and restriction spans in time order, whatever order they were
named in (`start_index` counts the day's handoffs in time order). A published schedule refuses any
edit that would leave an instant of its window with nobody on call — a 409
whose `errors.coverage_gap` is the first gap's `[start, end]`. Writes need an
organization owner or admin; an organization key also needs the
`pager.schedules.write` scope, and reads need `pager.schedules.read`.
Instants are ISO 8601 with an offset (a zone suffix is accepted); a naive one
is refused.

Rotations can be generated: `POST /api/schedules/{id}/generate` names the
people, the horizon (`start_date`, `days`, the `handoff_minutes` that cut each
local day into slots in the schedule's zone) and the rules — `coverage`
(people per slot), `max_streak`, `rest_after_nights` (`r` nights in a row,
then `d` slots off), `weekend_cap`, `cap`, `unavailable` intervals. It
answers a roster (each person's shifts) or, when the rules cannot all hold,
the conflict — drop any rule named and a roster exists (`minimal`: false
only when the request's conflict budget ran out before every rule in it was
tried); a demand past what the caps and absences allow is said before any
search. Solved in process by the platform's SAT solver (`hyperdjango.sat`);
`apply` writes the roster as overrides (one person on call per instant) from
`applied_from` — the later of now and the roster's start: shifts already
over are not written, one under way is written from now. A request's cost is
bounded twice: a problem whose formula would hold more than 2^21 literals
(`rostering.generate.MAX_ENCODED_LITERALS`, counted before any of it is
built — people × slots × the coverage, caps and streaks) is refused 400
naming its size; and every solve the request makes — the search, each step
of minimising a conflict, a fair-roster or smallest-team search, both sides
of a comparison — draws on one budget of 2,000,000 conflicts
(`REQUEST_CONFLICT_BUDGET`), past which it answers `undecided`. With
`rules.fair_nights` the roster is the fairest on nights: its largest share
of night slots for any one person (`max_nights`) is the least any roster
keeping the rules can have. `POST /api/schedules/{id}/advise` answers the
smallest team of the people that can keep the rules, and with `alternative`
compares a second rule set: whether each can hold, its conflict, its largest
night and slot shares.

The pages: `/schedules` lists them and `/schedules/{id}` is an editor — the
layers in force, a layer form whose Preview lays the coming weeks out with
the exact checker (gaps highlighted; a published schedule that would refuse
the save says so) before Save puts the layer, and Publish.

Shifts are handed off through overrides. A take or a swap is refused (400)
unless each shift's person is on call for all of it as the schedule resolves
now; a shift under way is handed off from now. An override of the giver's
inside the shift is split around it. A swap is both hand-offs or neither. Any
member may hand off a shift of their own, or swap one; owners and admins may
hand off anybody's, and only they cancel overrides.

`/oncall` is the hot path every page and escalation asks: each server thread
holds the definition it last read and answers from it, but only at the
schedule version it reads from the database on every lookup — so a write on
any replica is answered by every replica's next lookup, with no message to
lose and no interval to wait out.

## Event ingest

Each service has integration keys (`POST /api/services/{id}/keys`, owner or
admin; the key is shown in that answer only). A monitoring system sends events
to `POST /v2/enqueue` with the key as the Events v2 `routing_key`, as the
password of HTTP Basic, as a bearer token, or in `X-Routing-Key` (`$BASE` is
the URL `uv run hyper service run hyperpager` prints):

```bash
curl -X POST "$BASE/v2/enqueue" -H 'content-type: application/json' -d '{
  "routing_key": "hp_int_…", "event_action": "trigger",
  "payload": {"summary": "p99 over 2s", "source": "prom-eu-1", "severity": "critical"}}'
# 202 {"status": "success", "message": "Event processed", "dedup_key": "…"}
```

The event is recorded before the 202. `acknowledge` and `resolve` name the
`dedup_key`; a trigger without one is given one. A retry that must not be
recorded twice sends `Idempotency-Key`. Ingest accepts the integration key and
nothing else — not a session, not an organization API key — and acts in the
key's organization: metered and rate-tiered by its plan. Keys rotate with an
overlap (`…/keys/{key_id}/rotate`) and revoke at once.

### The Events v2 contract

| Field | Required | Bound | What |
| ----- | -------- | ----- | ---- |
| `routing_key` | one of four ways | 512 | the integration key (or Basic password, `Authorization: Bearer`, `X-Routing-Key`) |
| `event_action` | yes | `trigger`, `acknowledge`, `resolve` | |
| `dedup_key` | on `acknowledge` / `resolve` | 1–255 | the alert key; a trigger without one is given one (answered) |
| `timestamp` | no | ISO 8601 with an offset | an extension: when the source says ANY event happened (below) |
| `payload.summary` | on `trigger` | 1–1024 | the alert's summary, and an incident's title |
| `payload.source` | on `trigger` | 1–255 | the affected system |
| `payload.severity` | on `trigger` | `critical`, `error`, `warning`, `info` | |
| `payload.timestamp` | no | ISO 8601 with an offset | when the source says a trigger happened |
| `payload.component`, `payload.group`, `payload.class` | no | 255 each | read by grouping and by rules (`event.component` …) |
| `payload.custom_details` | no | an object, the request body's bound | kept exactly; rules read it as `event.details.<path>` |

The fields Events v2 defines that HyperPager does not keep (`images`, `links`,
`client`) are accepted and ignored. A time a source states
orders the event against its key's other events when it is within five
minutes of receipt — a resolve that overtook its trigger on the wire still
closes it — and an event stating none, or one further off, is ordered when it
was received.

Every refusal is the platform's unified error body:

| Status | When | Body |
| ------ | ---- | ---- |
| 202 | recorded | `{"status": "success", "message": "Event processed", "dedup_key": "…"}` |
| 400 | the body breaks the contract above | `{"detail": "…", "status": 400, "errors": {"payload": […]}}` — `errors` names each field |
| 401 | no integration key, a revoked or unknown one, an organization key | `{"detail": "…", "status": 401}` |
| 429 | the service is past `ingest_ceiling_per_minute`, or the plan's rate tier | `{"detail": "…", "status": 429}` with `Retry-After` |

A 429 is refused, not recorded: the source sends it again after
`Retry-After`. A 400 means the source must change what it sends
(`pager/ingest_payload_refusals` names the key).

### Any source: a declared mapping

A source with its own JSON posts to `/v2/webhook`; the integration key
carries a MAPPING that says how that JSON becomes events — data, validated
when it is set, no code per source:

```bash
curl -X PUT …/api/services/7/keys/12/mapping -d '{"mapping": {
  "events": "/checks",
  "action": [{"from": "/status", "map": {"down": "trigger", "up": "resolve"}}],
  "dedup_key": [{"template": "uptime.{#/site}.{/name}"}],
  "summary": [{"template": "{/name} is down on {#/site}"}],
  "source": [{"from": "#/site"}],
  "severity": [{"from": "/tier", "map": {"gold": "critical"}, "default": "warning"}],
  "timestamp": [{"from": "/since", "format": "unix_s"}]}}'
```

Each field is a list of rules tried in order: a JSON Pointer (`from`, RFC
6901 — into the event's item, or `#/…` into the whole body), a `template`
with `{pointer}` fields, or a constant `value`; then a `map` and a
`default`. `events` points at an array of items (absent: the body is one
event); `details` (default the item) is kept exactly. A wrong mapping is
refused with every wrong place named; `POST /api/mappings/preview` shows
what a payload would record without writing it; `GET /api/mappings/presets`
lists the mappings a key can take by name (`{"preset": "…"}`).

### Grafana and Datadog

Both are presets of the declared mapping — set one on a key
(`PUT …/keys/{id}/mapping {"preset": "grafana"}`) and point the source at
`/v2/webhook`:

- **Grafana** (unified alerting webhook contact point): authorization
  header `Bearer hp_int_…` (or Basic with the key as password). One event
  per alert, keyed `grafana.<fingerprint>`; firing at `startsAt`, resolved
  at `endsAt`; summary, source (`instance`), severity and class from the
  alert's annotations and labels.
- **Datadog** (Webhooks integration): a custom header `X-Routing-Key:
  hp_int_…` and this payload —

  ```json
  {"alert_id": "$ALERT_ID", "transition": "$ALERT_TRANSITION",
   "title": "$EVENT_TITLE", "message": "$EVENT_MSG", "priority": "$PRIORITY",
   "type": "$ALERT_TYPE", "date": "$DATE", "hostname": "$HOSTNAME",
   "scope": "$ALERT_SCOPE", "link": "$LINK", "tags": "$TAGS"}
  ```

  Triggered (and Re-Triggered, Warn, No Data, Renotify) is a trigger,
  Recovered a resolve, keyed `datadog.<alert_id>.<scope>`; P1–P5 set the
  severity, else the alert type does.

### Amazon SNS and CloudWatch alarms

Subscribe an HTTPS endpoint to the topic with the integration key as the
URL's Basic password — `https://sns:hp_int_…@pager.example/v2/sns`. Every
message's signature is verified (platform `hyperdjango.sns`: SHA-1 or
SHA-256 RSA with SNS's certificate, which is trusted only at
`sns.<region>.amazonaws.com` over https); a forged or altered message is
403. The subscription confirms itself: its SubscribeURL is visited as a
recorded, retried outbound call. A notification's `Message`, when it is a
CloudWatch alarm's state change, is mapped by the `cloudwatch` preset —
ALARM triggers, OK resolves, keyed by the alarm's ARN; a key with its own
mapping maps any JSON Message with it; any other Message is one alert
named by its Subject.

### Maintenance windows

`POST /api/services/{id}/maintenance {"duration_minutes": 60, "reason": "…",
"pass_severities": ["critical"]}` opens a window (or `starts_at`/`ends_at`).
Inside it the service's events are recorded and folded into their alerts
but page nobody — but for the severities that pass. Rules see
`service.in_maintenance` at every stage (`when service.in_maintenance ==
true then set urgency low`). When the window ends — on time, or early with
`POST /api/maintenance/{id}/end` — every alert it held that is still open is
triggered again and pages: the source is still firing after the work.
`PUT /api/maintenance/{id} {"ends_at": …}` moves the end.

### Heartbeats

A job whose failure is silence — a backup, a cron, a consumer — gets a
heartbeat on its service (`POST /api/services/{id}/heartbeats`
`{"name", "interval_seconds", "grace_seconds"}`) and pings it with the
service's integration key, every run:

```bash
curl -X POST https://pager.example/v2/heartbeats/nightly-backup/ping \
     -H 'X-Routing-Key: hp_int_…'
```

No ping within the interval and the grace (from its creation, before the
first) is a miss: the heartbeat is `down` and its alert
`heartbeat.<id>` triggers, through the same rules and escalation as any
event; the next ping resolves it. A paused heartbeat expects nothing.

### Prometheus Alertmanager

Point a webhook receiver at `/v2/alertmanager` with the integration key as
its credential — either form works:

```yaml
receivers:
  - name: hyperpager
    webhook_configs:
      - url: https://pager.example/v2/alertmanager
        max_alerts: 500
        http_config:
          authorization: {type: Bearer, credentials: hp_int_…}
          # or: basic_auth: {username: alertmanager, password: hp_int_…}
```

Each alert of a notification is one event: firing is a trigger, resolved a
resolve, keyed `am.<fingerprint>` (one HyperPager alert per Alertmanager
alert, however often it is notified); `summary` from the `summary`
annotation, `source` the `instance` label, `component` the `job`, `class` the
`alertname`, `group` the notification's `groupKey`, `severity` from the
`severity` label; every label and annotation is kept exactly in the event's
details. A notification counts against the ingest ceiling as its alerts, and
one of more than 500 is refused.

## Alerts

Events become alerts: the events of one `(service, dedup_key)` are folded —
a trigger opens an alert (or joins the open one), an acknowledge marks it, a
resolve closes it, and the next trigger opens a new lifetime. The database
holds one alert per key at any instant. The fold orders events by when their
source says they happened (an event's `timestamp`, or a trigger's
`payload.timestamp`) when that is within five minutes of receipt, else by
when they were received — so a resolve that overtook its trigger still closes
it, and every arrival order of one stream ends in the same alerts. An event
that arrives out of order is refolded from its own instant, resumed from the
alert as it stood just before (read from the alert's row and a few index
probes): it costs the events received around it, never the whole history of
an alert open for hours.

A storm is counted, not dropped. A trigger stating exactly what a stored
trigger of its key states, at the SAME effective instant (a retry, a monitor
re-sending one sample), is counted on that event (its `repeats`) and on the
alert (`event_count`, `coalesced_count`) instead of stored — and only those:
the two tie on everything the fold orders by, so no event, however late, can
be ordered between them, and the count goes wherever a late resolve moves
the event. It is stored anyway when storing it would move an incident (the
alert has none, or a person resolved it — a trigger then opens one). Every
other repeat, even one a millisecond later, is stored: a late resolve or a
late trigger of other content can be ordered between it and the one before,
and only stored events keep the fold exact; compaction (below) bounds what a
long storm stores. Past a service's `ingest_ceiling_per_minute` (default
6000; `HYPERPAGER_INGEST_CEILING_PER_MINUTE`) ingest answers 429 with
`Retry-After` — refused, never silently lost.

An open alert's stored history is bounded too, however distinct its events:
past `alert_history_max` stored events (default 65,536;
`HYPERPAGER_ALERT_HISTORY_MAX`, 64 to 1,048,576) the intake that stores the
next one compacts the alert, under the key's lock — its SETTLED events (more
than five minutes before every instant a later event can still order at) are
deleted, up to 1000 at a time, but for the few a refold reads: its identity,
its first trigger, its latest trigger and acknowledgement, its first
acknowledgement, and the event its incident was decided from. The deleted
ones (and the repeats counted on them) are counted in `coalesced_count`, so
`event_count` still counts every event, and the alert stays exactly the fold
over every event it was sent.
An event stated inside the deleted history (only an instant past the skew
bound can be: a deadline fired late) is ordered at the compaction's horizon
(`compacted_before`). Why the default: an event stays unsettled up to ten
minutes after it is received, so at the ceiling one key holds up to
`10 × ingest_ceiling_per_minute` events no compaction may touch — 60,000 at
the default; the bound sits above that with room for a compaction batch,
about 64 MB of rows on one alert in the worst storm, where before it grew
without end (~6000 rows a minute). The bound holds while it exceeds that
figure plus six and ingest stays within the ceiling cluster-wide; the
doctor's `pager/alert_history` warns when either does not.

Two consequences, accepted: a compacted event is deleted before the 30-day
`EVENT_RETENTION` (its count stays on the alert), and explaining it (`GET
/api/alerts/{id}/events/{event_id}/explain`) answers the 404 that says it
was compacted into the alert. A kept event is explained there as the
incident's events are: its recorded decision, made again with the rules in
force then.

Raw events are otherwise kept while anything could refold them: an open
alert's unsettled and kept events stay however old; once an alert has closed
(or an event belongs to no alert), an event settles five minutes later — no
later event can order before that — and the platform's hourly retention
sweep deletes it 30 days after (`EVENT_RETENTION`). The alert itself, with
its event count, stays.

## Incidents

An alert belongs to an incident by its service's grouping (below). An
incident's urgency is the
service's `urgency_rule` — `high`, `low`, or `by_severity` (critical and
error are high). An incident moves `triggered → acknowledged → resolved`
(or straight to resolved): the source acknowledging an alert acknowledges its
incident, the last of an incident's alerts to resolve resolves it, and any
member acknowledges or resolves it through the API. A move the state does not
allow is a 409. Every move is a numbered transition with its cause and actor
and an activity event, written by one module (`incidents.py`) under the
incident's lock. A source still triggering an alert whose incident a person
resolved is still firing: the alert moves to a new incident.

When an incident resolves on its own is the service's `resolution_rule`:
every alert resolved by its source (`all_alerts`, the default), any one
(`any_alert`), or never (`human_only` — a person resolves it). With
`auto_resolve_minutes`, an incident still open that long after it was last
triggered is resolved; `ack_timeout_minutes` triggers an acknowledged one
again, and a snooze (`POST /api/incidents/{id}/snooze`) or a reassignment
(`/reassign`) does the same at its moment. A person's resolve leaves the
alerts to their sources.

These settings are the service's DEFAULT routing rules (a scope of their
own, just above the built-in rules): an organization, team or service rule
set overrides any of them (`set urgency`, `set ack_timeout`, `set
auto_resolve`, `set resolution`, `route policy "…"`). The event stage
decides at ingest — `suppress` (recorded, folded into its alert, no incident
moved), `set severity` (the stated one kept), `set urgency`, `set priority`,
`label k = "v"`, `route service "…"`, `set grouping`, `set grouping_window`; the incident stage decides when an
incident opens and every time it triggers again, and what it decided is
recorded on the incident (with the trace of rule versions and the rule that
decided each field), so its timeouts, resolution and escalation follow what
was decided then. A publish reaches the process that made it at once and
every other process within a second.

### Grouping

Dedup makes one condition one alert (its `dedup_key`); grouping decides
which different alerts are one incident. `GET/PUT
/api/services/{id}/grouping {"mode", "window_seconds", "fields",
"similarity_percent"}`:

| `mode`      | A new alert joins…                                                                                                                                                                    |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `per_alert` | nothing: every alert is its own incident (the default)                                                                                                                                |
| `window`    | the service's open incident triggered within the window (fixed from its opening)                                                                                                      |
| `content`   | the open incident whose `fields` (`event.component`, `event.class`, `labels.cluster`, `event.details.region` …) all have the alert's values, last grouped into within the window (it rolls; 24 h at most) |
| `similar`   | the open incident whose token set (source, component, group, class, labels, the summary's words with numbers masked) is most alike, Jaccard ≥ `similarity_percent`, the window rolling as content's |

An event-stage rule overrides the mode and window for the alert its event
opens: `when event.class == "Batch" then set grouping window, set
grouping_window 30m`. `POST /api/services/{id}/grouping/preview` replays a
candidate over the service's recent alerts and answers the incidents it
would have made, the reduction, and its B-cubed agreement with the
incidents they got (agreement, not accuracy — the setting in force made
them). On a generated labelled corpus (`grouping_eval.synthetic_corpus`,
the model stated in its module), a 30-minute window merges unrelated
problems (B-cubed precision 0.41–0.48: a merged problem pages nobody) where
content on the component keeps 0.77–0.84 at recall 0.78–0.84; per-alert is
precise with recall 0.36–0.40. Per-alert stays the default until real
labelled history says otherwise.

People correct grouping, and every correction is a label. `POST
/api/incidents/{id}/merge {"incidents": [ids]}` folds other open incidents
of the service into this one (their alerts move here; they resolve, cause
`merged`, their escalation stopped); `POST /api/alerts/{id}/move
{"incident_id": id}` moves an alert to another open incident of its
service, `{"incident_id": null}` out into an incident of its own, which
pages. An incident left with no alert resolves (`merged`). `GET
/api/services/{id}/grouping/corpus?days=7` is the service's recent alerts as
a labelled corpus — one JSON object per line (`application/x-ndjson`), each
the event that opened the alert, its truth the incident it is in now,
`corrected` when a person moved it — which `grouping_eval.load_corpus`
reads back and scores any setting against; the preview counts the
corrected alerts it was scored on.

### The incident dashboard

`/incidents` is the organization's incidents, newest first, filtered by
service, urgency and state. It refreshes itself as incidents move: every
incident transition publishes a hint on the organization's channel when it
commits (`/incidents/events`, Server-Sent Events, on PostgreSQL LISTEN/NOTIFY
so a move on any replica reaches every replica's dashboards). Select rows
and acknowledge or resolve them together (`POST /incidents/bulk`, the same
verbs as the API, one incident at a time; one already past the action is
skipped). Keys: `j`/`k` move, `x` selects, `a` acknowledges, `r` resolves,
`/` focuses the filters.

When the live stream stops, the page says why under its heading
(`static/live.js`, shared with the incident page) and reconnects only where
that can succeed: signed out — a sign-in link, no reconnect; no longer a
member of the organization — named, no reconnect; too many dashboards open
(past `dashboard_streams_per_person`) — a Retry button, and one retry of its
own after the wait the refusal names (`retry_ms`); the live channel closed
under the stream — "reconnecting", and the browser comes back after the
stream's `retry` (5 s) and reads the rows again, since a move made while it
was away is not replayed. A replica with no room for another stream is
retried by the browser after the refusal's `retry` (30 s).

### One incident's page

`/incidents/{id}` is one incident: acknowledge, resolve, snooze, reassign
(to an active member) and write a note (`POST /api/incidents/{id}/notes`,
1–4000 characters; the notes are in the incident's JSON too); a timeline of
every move, every page, every message a page sent and every note, in time
order; the responders, each with how their newest message stands; and the
alerts. It reloads itself when the incident moves. Another organization's
incident is the 404 a missing one is.

Its postmortem (`/incidents/{id}/postmortem`; `GET`/`PUT
/api/incidents/{id}/postmortem`, `GET …/postmortem.md` to export) is a
draft written from the record — the incident's facts, its timeline, the
sections to fill (impact, cause, what went well, what to change) and links —
until someone saves it; from then on it is their text.

### Who is on call

`/oncall` is every schedule — grouped by the team that owns it — with who is
on call now and who is next, and every service with who an incident of it
pages first now (its escalation policy's first level, resolved by the
engine). `/oncall/me` is the signed-in person's own shifts on every schedule
over the next two weeks, each with a link to that schedule's calendar of
their shifts.

### Analytics

`/analytics` (and `GET /api/analytics/incidents?days=&group_by=service|team|urgency`)
is MTTA and MTTR per group over a window: the median with a 95% bootstrap
interval and the 90th percentile once a cell has 20 observed times (counts
only below that), the incidents still open, and the Kaplan–Meier median
that counts them; how many incidents healed themselves (their source
resolved them within five minutes, nobody acknowledging); alerts per
incident; and the alert keys that triggered three or more times (flapping).
`GET /api/analytics/load?days=` (and the page's last table) is each person's
pages and night pages (before 06:00 in their own quiet-hours zone), with
how fairly both fall — Jain's index (1 is even) and the Gini coefficient
(0 is even).

## Escalation policies

A service's incidents page its escalation policy: level 1's targets first —
a schedule (whoever is on call then), a user, or a team — then, after the
level's timeout with no acknowledgement, level 2, and so on; the policy goes
round `repeat_count` more times, then pages its fallback. A policy is written
whole (`PUT` replaces it and raises its version), and it is refused unless
every level and the fallback reach an active member of the organization at
every instant of the next 14 days (409, `errors.unreachable` names the level
— `0` for the fallback — and the first range). Membership is read live: the
reachability report shows the gaps a suspended member leaves, and
`/api/oncall` never names one. A reachability report (`?days=`, up to 366)
lays out at most 1540 schedule-days — the distinct schedules a policy names
× the days asked (`escalation.REACH_SCHEDULE_DAYS_MAX`, sized so the 14-day
write check of the largest policy always fits); past it the report is
refused (400) naming the longest horizon that policy may ask for. A policy a
service uses cannot be deleted.

An incident that is still triggered once its alert is in starts an
escalation run: level 1 is paged at once, and every level's timeout is a
deadline in the platform ledger (`hyperdjango.deadlines`), fired once
across every process, that pages the next level — round after round, then
the fallback, after which the run is exhausted. Acknowledging or resolving
the incident stops the run under the incident's lock, so nothing is paged
after it. Each person paged is a page row (step, level, round, the target
that reached them); delivering pages is the notification rows' work.

The pages: `/policies` lists them; `/policies/{id}` is an editor — each
level's reach over the next 14 days (where it reaches nobody, as the engine
computes it), its levels of targets (schedules, teams, people) with their
timeouts, and the fallback — saving through the API, so a definition that
reaches nobody is refused naming the level and the range; `/policies/new`
starts one.

### Setting up an integration

`/services` lists the services; `/services/{id}` is a service's setup: the
URL of every ingest source with a copy button, its integration keys (prefix,
state, when each last received — "never" until its source has sent — and
what ingest last refused from it), creating a key (shown once), a test event
(a real trigger through the intake: it opens an incident and pages by the
service's policy), and the events it last received.

## How a page reaches a person

Each person adds contact methods (`/api/me/contacts`), verified by a code
the channel sends (platform `hyperdjango.messaging`). Their page rules say,
per urgency, which verified contact is messaged and how many minutes after
the page; with no rules every verified contact is messaged at once. Quiet
hours (a zone and spans of the week) hold a low-urgency page until they end;
a high-urgency page never waits. Both are the built-in PAGE-stage routing
rules, so a person (`/api/me/rules`), a service, a team or the organization
can change them: `page via <channel> after <delay>` (each verified contact
on that channel), and inside quiet hours `quiet hold`, `deliver`, `skip`, or
`escalate_through` — withheld, and when everyone a level reached is quiet
and escalating through, the LEVEL-stage rules decide: `level proceed` (the
built-in: the next level is paged at once) or `level wait` (its timeout).
Each page records what was decided for it, and by which rule. A message due at once is sent with the
page; a later one is a deadline that sends it only while the incident is
still triggered, so acknowledging stops the messages not yet sent. Each
message is a platform delivery: sent at least once, retried, dead-lettered
with its reason.

## Routing rules

Every decision the pager makes is configuration in one small language
(`services/hyperpager/rules/rules.lark`, parsed by Lark), with built-in
defaults and overrides per organization, team, service and person — its
reference, every field each stage reads and every decision it makes, is
[Routing rules](../../docs/hyperpager-rules.md):

```
on event:
  staging: when event.source matches "staging-*" then suppress stop
  when event.severity in [critical, error] then set urgency high
on page:
  when incident.urgency == low and recipient.quiet == true then quiet hold
  when always then page via sms, page via email after 5m
```

A rule set is drafted (it may not check yet), checked — every finding with
its line and column — and published as a new version; a narrower scope's
decision overrides a wider one's unless the wider rule is `locked`. Versions
are a frozen ledger, so the rules in force at any past instant are kept.

Before publishing, try it: `POST /api/rules/{scope}/{id}/simulate` decides a
stated input (`{"stage": "event", "facts": {"event.severity": "critical"},
"service_id": 3}`) with a candidate — the body's `text`, else the draft —
and shows every rule, every condition atom and what overrode what;
`…/backtest` replays the event stage of recent stored events and lists each
one whose decision would change, field by field. After the fact,
`GET /api/incidents/{id}/explain` explains its event, incident and page
decisions with the rules in force then. The same from a shell, with
`HYPER_COMMANDS=services.hyperpager.commands`: `hyper pager-rules-check`,
`hyper pager-rules-simulate`, `hyper pager-rules-backtest`.

## One-click links

When the deployment sets its public address (`public_url` in `site.toml`,
or `HYPERPAGER_PUBLIC_URL`), every page's message carries an acknowledge and
a resolve link (`/l/<token>`, platform `hyperdjango.onetime`): signed, for
the person paged, single-use, live 24 hours. Opening one shows what it will
do and spends nothing (a mail scanner fetching it changes nothing); its
button acts with no session, as that person (`actor_via: link`), while they
are still a member. A used or expired link is 410, a forged one 404.

## Outbound: webhooks and the change feed

Every move HyperPager makes — an alert triggered, acknowledged or resolved
by its source; an incident triggered, acknowledged or resolved; an
escalation step paged, a run stopped — is one transition, and each
transition goes out two ways, written in the transaction that made it:

- **Webhooks** (platform `hyperdjango.webhooks`). An owner or admin
  registers endpoints (`POST /api/webhooks`, the secret answered once),
  subscribed to event types (`pager.incident.acknowledged` …; `GET
  /api/webhooks` lists them) and filtered to some of the organization's
  services and an urgency. Each delivery is signed (`Hyper-Signature`), sent
  at least once with backoff and a dead letter, and carries the
  transition's id (`pager.incident.<id>.<seq>`) as `Hyper-Webhook-Id` — a
  receiver dedupes on it. `GET /api/webhooks/{id}/deliveries` and
  `POST /api/webhooks/deliveries/{id}/redeliver` replay one.
- **The change feed** (platform `hyperdjango.changefeed`). With a
  HyperManager hub configured (`manager_url` / `manager_token`, or
  `HYPERPAGER_MANAGER_URL` / `HYPERPAGER_MANAGER_TOKEN`; `hyper service run
  hyperpager` starts the hub as a companion and wires both), each
  transition is a metadata-only record `pager/<org>/<subject>/<id>`, kind
  the transition's, its dedupe key the transition's id. A hub grant on
  `pager/<org>/` gives a subscriber one organization; the record carries
  ids, the sequence, the service and the urgency — never a summary — and
  the subscriber reads the rest from this API.

### Runbook actions

An owner or admin registers, per service, a URL to call when an incident of
it triggers, is acknowledged or is resolved (`POST
/api/services/{id}/runbooks`, its secret answered once). Each call is the
platform's outbound call (`hyperdjango.outcalls`): placed in the move's
transaction, sent at least once (5xx, 408, 429 and transport failures
retried), signed per attempt with the action's secret in the webhook
envelope — a receiver checks it with `WebhookVerifier` — and recorded with
every attempt and the answer (`GET /api/incidents/{id}/runbook-calls`). An
action that `may_resolve` resolves the incident (cause `remediated`) when it
answers `{"remediated": true}`, unless the incident resolves by a person
only. Targets are https and public unless `PAGER_RUNBOOK_ALLOW_HTTP` /
`PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS` open them (development only;
`hyper doctor` fails them with DEBUG off).

### Chat channels

An owner or admin registers, per service, a Slack or Teams channel's
incoming webhook (`POST /api/services/{id}/chat-channels {"name", "kind":
"slack"|"teams", "url", "event_types"}`): Slack's incoming webhook (or a
Slack-compatible receiver), or a Teams Workflows "when a webhook request is
received" URL. On each move it names, the channel gets a message in its own
shape — Slack `text` and Block Kit `blocks`, Teams an Adaptive Card — with
the incident, its service, urgency and alert count, and, when the
deployment has a `public_url`, Acknowledge / Resolve buttons (those the
incident still allows). A button opens `/chat/{org}/incidents/{id}/{ack|resolve}`:
signed out, it sends you to sign in and back; signed in and a member, you
confirm and the incident moves as you. The link is no credential — a channel
is shared. The URL is the channel's credential: stored encrypted, dialled at
each attempt (`outcalls` `target_for`), never answered — the list and the
posts (`GET /api/incidents/{id}/chat-posts`) show its host. Text a source
sent is escaped for each shape (it cannot become a link or a mention).
Targets are https and public unless `PAGER_CHAT_ALLOW_HTTP` /
`PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS` open them (development only).

### Answering a page by replying

On a channel whose provider takes inbound messages (a text-message plugin
that declares `INBOUND`, see `docs/messaging.md`), the person paged can
answer the page message itself: a reply starting `ack` (`a`, `1`,
`acknowledge`) acknowledges the incident, `resolve` (`r`, `2`, `resolved`)
resolves it, as that person (`ActorVia.CHANNEL`), in the page's organization,
while they are still an active member; anything else is ignored. The
provider calls back `POST /messaging/inbound/{channel}/{provider}`, which
carries no session (and is exempt from CSRF): the channel plugin verifies the
provider's signature, and only a VERIFIED contact method's message is acted
on (`services/hyperpager/replies.py`).

### Tickets in HyperTicket

An owner or admin configures the organization's helpdesk (`PUT
/api/ticketing {"base_url", "api_key", "ticket_type", "auto_urgency"}`): its
address, an organization key HyperTicket minted with
`hyperticket.tickets.write`, the ticket type (`incident`), and optionally an
urgency whose incidents open a ticket as they trigger. A responder opens one
for any incident (`POST /api/incidents/{id}/ticket`, 202). Either way it is
ONE outbound call per incident to HyperTicket's `POST /api/tickets`, the
incident named as its `external_ref` (`hyperpager:<org>:incident:<id>`), so a
retry, a second click or a re-trigger is the same ticket at both ends; the
key goes in each attempt's `Authorization` header — never stored with the
call, never answered. The ticket's description names the incident and its
back-link is the incident's address here (with a `public_url`). The answer
is recorded as the incident's ticket (`GET /api/incidents/{id}/ticket`: the
helpdesk's number and page, and the calls). No table is shared (D2): a
helpdesk that is down is a call retried, never a page delayed. Targets are
https and public unless `PAGER_TICKET_ALLOW_HTTP` /
`PAGER_TICKET_ALLOWED_PRIVATE_NETWORKS` open them (development only).

### Automation loops

An automation that answers a webhook (or a change record) by sending an
event back can page forever. Every transition therefore carries its
`origin` — the chain of moves that led to the event that caused it, oldest
first — in the webhook envelope (schema 2) and the change record's metadata.
An automation calling back states `Hyper-Origin: <origin…>,<id>` (comma
separated: the chain it received, then that transition's `id`). An event
whose chain is `origin_hops_max` long (`HYPERPAGER_ORIGIN_HOPS_MAX`, default
3, at most 16) is the end of the loop: recorded and folded into its alert,
but `looped` and suppressed, and nothing it does is published. Rules see the
count as `event.hops` and may stop sooner (`when event.hops >= 1 then
suppress`). A person's acknowledge or a deadline starts no chain.

## Status pages

An owner or admin publishes some of the organization's services under
public names (`POST /api/status-pages {"slug", "title", "description",
"components": [{"service_id", "name"}]}`). Anyone reads `GET /status/{slug}`
(JSON), `/status/{slug}/rss` and `/status/{slug}/atom`, signed out, cacheable
for 30 s. A component's status is DERIVED from its service's open incidents —
`major_outage` while a high-urgency one is open, `degraded` while a
low-urgency one is, otherwise `operational` (`maintenance` inside a
maintenance window) — and every change is appended, at the instant of the
incident move that caused it, as the history the feeds are. Nothing of any
incident is public: not its title, its id, its summary or its source. A
disabled page is the 404 an unknown one is.

## Organization API keys and scopes

An organization API key (`hyper orgs keys`, or `/api/orgs/…/keys`) acts for
its creator, but only as far as its scopes say: each `/api` operation needs
the `pager.*` scope below (a signed-in person is not scope-limited — their
organization role decides). `/docs` shows the same per operation. The pages
and a person's own settings (`/api/me/…`) refuse a key whatever its scopes.

<!-- BEGIN generated pager scopes -->
<!-- regenerate: uv run python scripts/gen_hyperpager_reference.py --write -->

| Scope | Operations a key holding it may call |
| ----- | ------------------------------------ |
| `pager.alerts.read` | `GET /api/alerts/{alert_id}/events/{event_id}/explain`, `GET /api/alerts/{alert_id}`, `GET /api/alerts` |
| `pager.chat.read` | `GET /api/incidents/{incident_id}/chat-posts`, `GET /api/services/{service_id}/chat-channels` |
| `pager.chat.write` | `DELETE /api/chat-channels/{channel_id}`, `POST /api/services/{service_id}/chat-channels`, `PUT /api/chat-channels/{channel_id}` |
| `pager.events.write` | `POST /v2/alertmanager`, `POST /v2/enqueue`, `POST /v2/heartbeats/{name}/ping`, `POST /v2/sns`, `POST /v2/webhook` |
| `pager.grouping.read` | `GET /api/services/{service_id}/grouping` |
| `pager.grouping.write` | `GET /api/services/{service_id}/grouping/corpus`, `POST /api/services/{service_id}/grouping/preview`, `PUT /api/services/{service_id}/grouping` |
| `pager.heartbeats.read` | `GET /api/services/{service_id}/heartbeats` |
| `pager.heartbeats.write` | `DELETE /api/heartbeats/{heartbeat_id}`, `POST /api/services/{service_id}/heartbeats`, `PUT /api/heartbeats/{heartbeat_id}` |
| `pager.incidents.read` | `GET /api/analytics/incidents`, `GET /api/analytics/load`, `GET /api/incidents/{incident_id}/explain`, `GET /api/incidents/{incident_id}/postmortem.md`, `GET /api/incidents/{incident_id}/postmortem`, `GET /api/incidents/{incident_id}/ticket`, `GET /api/incidents/{incident_id}`, `GET /api/incidents` |
| `pager.incidents.write` | `POST /api/alerts/{alert_id}/move`, `POST /api/incidents/{incident_id}/acknowledge`, `POST /api/incidents/{incident_id}/merge`, `POST /api/incidents/{incident_id}/notes`, `POST /api/incidents/{incident_id}/reassign`, `POST /api/incidents/{incident_id}/resolve`, `POST /api/incidents/{incident_id}/snooze`, `POST /api/incidents/{incident_id}/ticket`, `PUT /api/incidents/{incident_id}/postmortem` |
| `pager.integrations.read` | `GET /api/mappings/presets`, `GET /api/services/{service_id}/keys/{key_id}/mapping`, `GET /api/services/{service_id}/keys`, `POST /api/mappings/preview` |
| `pager.integrations.write` | `DELETE /api/services/{service_id}/keys/{key_id}`, `POST /api/services/{service_id}/keys/{key_id}/rotate`, `POST /api/services/{service_id}/keys`, `PUT /api/services/{service_id}/keys/{key_id}/mapping` |
| `pager.maintenance.read` | `GET /api/services/{service_id}/maintenance` |
| `pager.maintenance.write` | `POST /api/maintenance/{window_id}/end`, `POST /api/services/{service_id}/maintenance`, `PUT /api/maintenance/{window_id}` |
| `pager.policies.read` | `GET /api/escalation-policies/{policy_id}/reachability`, `GET /api/escalation-policies/{policy_id}`, `GET /api/escalation-policies`, `GET /api/oncall` |
| `pager.policies.write` | `DELETE /api/escalation-policies/{policy_id}`, `POST /api/escalation-policies`, `PUT /api/escalation-policies/{policy_id}`, `PUT /api/services/{service_id}/escalation-policy` |
| `pager.rules.read` | `GET /api/rules/{scope}/{scope_id}/versions/{version}`, `GET /api/rules/{scope}/{scope_id}/versions`, `GET /api/rules/{scope}/{scope_id}`, `POST /api/rules/{scope}/{scope_id}/backtest`, `POST /api/rules/{scope}/{scope_id}/check`, `POST /api/rules/{scope}/{scope_id}/simulate` |
| `pager.rules.write` | `POST /api/rules/{scope}/{scope_id}/publish`, `PUT /api/rules/{scope}/{scope_id}/draft` |
| `pager.runbooks.read` | `GET /api/incidents/{incident_id}/runbook-calls`, `GET /api/services/{service_id}/runbooks` |
| `pager.runbooks.write` | `DELETE /api/runbooks/{action_id}`, `POST /api/calls/{call_id}/retry`, `POST /api/runbooks/{action_id}/rotate`, `POST /api/services/{service_id}/runbooks`, `PUT /api/runbooks/{action_id}` |
| `pager.schedules.read` | `GET /api/schedules/{schedule_id}/calendar`, `GET /api/schedules/{schedule_id}/coverage`, `GET /api/schedules/{schedule_id}/materialize`, `GET /api/schedules/{schedule_id}/oncall`, `GET /api/schedules/{schedule_id}/overrides`, `GET /api/schedules/{schedule_id}`, `GET /api/schedules` |
| `pager.schedules.write` | `DELETE /api/schedules/{schedule_id}/layers/{position}`, `DELETE /api/schedules/{schedule_id}/overrides/{override_id}`, `POST /api/schedules/{schedule_id}/advise`, `POST /api/schedules/{schedule_id}/generate`, `POST /api/schedules/{schedule_id}/layers/{position}/preview`, `POST /api/schedules/{schedule_id}/overrides`, `POST /api/schedules/{schedule_id}/publish`, `POST /api/schedules/{schedule_id}/shifts/swap`, `POST /api/schedules/{schedule_id}/shifts/take`, `POST /api/schedules`, `PUT /api/schedules/{schedule_id}/layers/{position}` |
| `pager.services.read` | `GET /api/services/{service_id}`, `GET /api/services` |
| `pager.services.write` | `DELETE /api/services/{service_id}`, `POST /api/services`, `PUT /api/services/{service_id}` |
| `pager.status.read` | `GET /api/status-pages/{page_id}`, `GET /api/status-pages` |
| `pager.status.write` | `DELETE /api/status-pages/{page_id}`, `POST /api/status-pages`, `PUT /api/status-pages/{page_id}` |
| `pager.teams.read` | `GET /api/teams/{team_id}/members`, `GET /api/teams` |
| `pager.teams.write` | `DELETE /api/teams/{team_id}/members/{user_id}`, `DELETE /api/teams/{team_id}`, `POST /api/teams/{team_id}/members`, `POST /api/teams`, `PUT /api/teams/{team_id}` |
| `pager.ticketing.read` | `GET /api/ticketing` |
| `pager.ticketing.write` | `DELETE /api/ticketing`, `PUT /api/ticketing` |
| `pager.webhooks.read` | `GET /api/webhooks/{endpoint_id}/deliveries`, `GET /api/webhooks` |
| `pager.webhooks.write` | `DELETE /api/webhooks/{endpoint_id}`, `POST /api/webhooks/deliveries/{delivery_id}/redeliver`, `POST /api/webhooks/{endpoint_id}/rotate`, `POST /api/webhooks`, `PUT /api/webhooks/{endpoint_id}/active`, `PUT /api/webhooks/{endpoint_id}/filters` |

<!-- END generated pager scopes -->

## Operator commands

With `HYPER_COMMANDS=services.hyperpager.commands`, each in one organization
(`--org`), each answering JSON through the functions the HTTP surface runs:

```
hyper pager-oncall --org acme --service 3                # who it pages first
hyper pager-oncall --org acme --schedule 2 --at 2026-12-24T23:00:00+00:00
hyper pager-page --org acme --service 3 --summary "db down" --severity critical
hyper pager-ack --org acme --incident 41 --user maya
hyper pager-resolve --org acme --incident 41 --user maya
hyper pager-schedule-check --org acme --schedule 2 --days 14   # exit 1 on a gap
hyper pager-replay --org acme --service 3 --file storm.json [--preview]
hyper pager-team-create --org beta --name Platform
hyper pager-team-add-member --org beta --team 1 --user maya --role manager
hyper pager-service-create --org beta --name db --team 1   # then mint its key on /services/1
```

Every option carries its help (`hyper pager-oncall --help`); an id not given
is `none`, never `0`. The commands read the service's settings -- its secrets
among them -- from the installed unit's environment file
(`/etc/hyperdjango/hyperdjango-hyperpager.env`, or the user unit's), else
`services/hyperpager/.env.local`; when none is readable to the account
running them, `hyper` names the module that failed, the reason and those
files. `team-create`, `team-add-member` and `service-create` build a new
organization's catalog without the seed (as `POST /api/teams`,
`/api/teams/{id}/members` and `/api/services` do).

`page` opens (or folds into) an alert as HyperPager's own source, which pages
as any trigger; `ack` / `resolve` act as the named active member, recorded
as `cli` (not a session). `schedule-check` fails on a gap — a CI check of a
schedule change. `replay` sends a fixture (`{"source": "alertmanager" |
"events_v2" | "grafana" | "datadog" | "cloudwatch", "events":
[{"after_seconds": 0, "body": {…}}, …]}`) through that source's adapter and
records each body's events at `--start` (now) plus its offset; `--preview`
prints the mapped events and records nothing.

## Watching HyperPager

What each health check and alert means and what to do about it — and the
guarantees they watch — is [OPERATIONS.md](OPERATIONS.md#health-checks-what-each-means-what-to-do);
this is what there is to watch.

**`/metrics`.** With telemetry on (`HYPER_TELEMETRY_ENABLED`), `GET /metrics`
is the Prometheus exposition for a scrape presenting `Authorization: Scrape
<token>`, the token being the platform's `TELEMETRY_SCRAPE_TOKEN` setting
(`HYPER_TELEMETRY_SCRAPE_TOKEN`; Prometheus: `authorization: {type: Scrape,
credentials_file: …}` — not `Bearer`, which is an organization key here);
with no token configured it is served only in DEBUG. Name the scrape job
`hyperpager`: the shipped alert rules' liveness alert reads
`up{job="hyperpager"}`.

```yaml
scrape_configs:
  - job_name: hyperpager
    authorization: {type: Scrape, credentials_file: /etc/prometheus/hyperpager.token}
    static_configs:
      - targets: ["pager-a.internal", "pager-b.internal"]  # host[:port] of each replica
```

Beside the platform's series — HTTP, database, the job queues
(`hyperdjango_jobs_*`), messages (`hyperdjango_message_*`), outbound calls
(`hyperdjango_outcall_*`), webhooks (`hyperdjango_webhook_*`), deadlines
(`hyperdjango_deadlines_total`, `hyperdjango_deadline_*`) — every HyperPager series is `hyperdjango_pager_*`
(`tests/test_hyperpager_metrics_one_prefix.py`):

<!-- BEGIN generated pager metrics -->
<!-- regenerate: uv run python scripts/gen_hyperpager_reference.py --write -->

| Series | Type | Labels | What |
| ------ | ---- | ------ | ---- |
| `hyperdjango_pager_dashboard_streams_ended_total` | counter | `reason` | Open dashboard SSE streams ended by the server, by what ended (session, membership or channel) |
| `hyperdjango_pager_dashboard_streams_open` | gauge | — | Dashboard SSE streams open on this replica (each holds a worker thread) |
| `hyperdjango_pager_dashboard_streams_refused_total` | counter | `reason` | Dashboard SSE streams refused at admission, by the limit that refused them |
| `hyperdjango_pager_escalation_step_lag_seconds` | histogram | — | How late an escalation level's step fired after it was due. |
| `hyperdjango_pager_escalation_steps_total` | counter | `outcome` | Escalation steps, by whether they paged anyone (paged) or no target resolved to an active member (nobody). |
| `hyperdjango_pager_events_compacted_total` | counter | — | Settled events of open alerts deleted by compaction past ALERT_HISTORY_MAX (counted on their alert's coalesced_count). |
| `hyperdjango_pager_events_looped_total` | counter | — | Events whose origin chain reached the hop bound: recorded, nothing published. |
| `hyperdjango_pager_events_suppressed_total` | counter | — | Events a routing rule suppressed: recorded and folded, no incident moved. |
| `hyperdjango_pager_events_total` | counter | `action`, `outcome` | Events received, by action and what became of them: stored as a row, or coalesced (an identical same-instant repeat counted on its stored twin). |
| `hyperdjango_pager_i10_intakes_total` | counter | `result` | Intakes that paged, within or over the I10 budget. |
| `hyperdjango_pager_ingest_ceiling_refused_total` | counter | — | Events refused with 429: their service was past its ingest ceiling. |
| `hyperdjango_pager_ingest_refused_total` | counter | `route`, `status` | Ingest requests refused for what they said (not who sent them), by route and status. |
| `hyperdjango_pager_ingest_to_page_seconds` | histogram | — | I10: from an intake's start to its first page enqueued, for intakes that paged. |
| `hyperdjango_pager_open_alerts` | gauge | — | Alerts open (triggered or acknowledged). |
| `hyperdjango_pager_open_incidents` | gauge | `state`, `urgency` | Incidents open, by state and urgency, across organizations. |
| `hyperdjango_pager_page_messages_total` | counter | `outcome` | A page's messages: queued for delivery, no_route (no rule or verified contact, or a rule's contact gone or unverified), or withheld (inside the person's quiet hours, by a skip or escalate_through rule). |
| `hyperdjango_pager_quiet_levels_total` | counter | `decision` | Escalation steps whose people were all quiet and escalating through, by what the level-stage rules decided: proceed (the next level at once) or wait (this level's timeout). |
| `hyperdjango_pager_rule_references_missing_total` | counter | `kind` | A routing rule routed to a service or policy the organization no longer has; the default stood. |
| `hyperdjango_pager_rules_unusable_total` | counter | — | Stored rule versions skipped because they no longer check against the running code's catalog (the wider scopes decided instead). |
| `hyperdjango_pager_running_escalations` | gauge | — | Escalation runs still paging. |
| `hyperdjango_pager_transitions_total` | counter | `subject` | Transitions published on the bus, by subject. |
| `hyperdjango_pager_unrouted_total` | counter | — | Incidents (or re-triggers) whose service has no escalation policy. |

<!-- END generated pager metrics -->

Spans `pager.ingest` and `pager.escalation.step` join the request's trace.

**`/ready`.** A load balancer takes a replica out while any of these is not
`ok` (what each means is in [deployment](../../docs/deployment.md#what-ready-checks)):

| Check | Not `ok` while |
| ----- | -------------- |
| `database` | `SELECT 1` fails |
| `organizations` | an organization table, the role groups, the plan registry or the request meter is missing |
| `channel_layer` | the live dashboard's LISTEN connection is down: this replica's dashboards would miss the others' moves |
| `deadline_sweeper` | no deadline sweep completed within its stale window: escalation steps and timeouts are not firing here |
| `hyperpager.messages`, `….workers`, `….housekeeping` | the page-message queue's workers, or its in-process scheduler/monitor, are not running |
| `hyperpager.outbound`, `….workers`, `….housekeeping` | the same for webhooks, runbook calls, chat posts, tickets and the change feed |
| `hyperpager.maintenance`, `….workers`, `….housekeeping` | the same for the retention sweeps |

**`hyper doctor --app services.hyperpager.app:app`** runs the platform's
checks and HyperPager's `pager` category — every check, with what to do, is
in [OPERATIONS.md](OPERATIONS.md#health-checks-what-each-means-what-to-do) —
and the `messaging`, `outcalls`, `webhooks`, `changefeed`, `deadlines` and
`jobs` categories of the subsystems it runs on. The doctor reads the same
scrape token and presents it, so its observability checks scrape this server.

## Configuration

`site.toml` (copy `site.toml.example`; `${NAME}` in a value reads that
environment variable) or `HYPERPAGER_<KEY>` environment variables, which win.
A value outside its range is refused at boot, naming it. The scrape token is
the platform's `TELEMETRY_SCRAPE_TOKEN`; the database, secrets and every other
platform setting are the platform's ([settings](../../docs/settings.md)).

<!-- BEGIN generated pager config -->
<!-- regenerate: uv run python scripts/gen_hyperpager_reference.py --write -->

| `site.toml` key | Environment | Default | What |
| --------------- | ----------- | ------- | ---- |
| `name` | `HYPERPAGER_NAME` | `"HyperPager"` | The product name the pages, titles and messages show. |
| `tagline` | `HYPERPAGER_TAGLINE` | `"On-call, incidents and escalation"` | The line under the name on the sign-in page. |
| `logo_icon` | `HYPERPAGER_LOGO_ICON` | `""` | A short text or emoji mark shown beside the name when there is no logo. |
| `logo_url` | `HYPERPAGER_LOGO_URL` | `""` | The logo image's URL; empty: none. |
| `favicon_url` | `HYPERPAGER_FAVICON_URL` | `""` | The favicon's URL; empty: the default. |
| `footer_text` | `HYPERPAGER_FOOTER_TEXT` | `"Powered by HyperDjango"` | The pages' footer. |
| `theme` | `HYPERPAGER_THEME_<COLOUR>` | `[theme]` table | The colour palette (`[theme]` in `site.toml`). |
| `font_family` | `HYPERPAGER_FONT_FAMILY` | `"Inter, system-ui, sans-serif"` | The pages' CSS font stack. |
| `base_font_size` | `HYPERPAGER_BASE_FONT_SIZE` | `"15px"` | The pages' base CSS font size. |
| `public_url` | `HYPERPAGER_PUBLIC_URL` | `""` | The address people reach this deployment at (`https://pager.example`), for the acknowledge / resolve links in a page's messages; empty: the messages carry no links, and chat posts no Acknowledge / Resolve buttons. |
| `ingest_ceiling_per_minute` | `HYPERPAGER_INGEST_CEILING_PER_MINUTE` | `6000` | Events one service may send per minute before ingest answers 429 with Retry-After — the hard ceiling past which a storm is refused, not recorded. Counted by the platform's rate limiter: per replica with the in-memory backend, cluster-wide with `RATE_LIMIT_BACKEND=database`. |
| `alert_history_max` | `HYPERPAGER_ALERT_HISTORY_MAX` | `65536` | The most events one open alert stores (`events.ALERT_HISTORY_MAX`). Past it the alert's SETTLED events — those no later event can order before — are compacted: deleted but for the few a refold reads, and counted on the alert (`coalesced_count`). An event stays unsettled for up to ten minutes after it is received (a source timestamp five minutes ahead, then the five-minute skew bound), so at the ingest ceiling one key holds up to `10 × ingest_ceiling_per_minute` unsettled events (60,000 at the default) that no compaction may touch: the bound holds only above that (plus the six a compaction keeps), which the doctor's `pager/alert_history` checks. The default is that, plus a compaction batch, rounded up to a power of two — about 64 MB of rows per alert in the worst storm (~1 KB an event with its decision trace), against an unbounded history before. 64 to 1,048,576 (refused at boot otherwise). |
| `rate_limit_window_seconds` | `HYPERPAGER_RATE_LIMIT_WINDOW_SECONDS` | `60` | Seconds in the tiered rate limiter's window. |
| `rate_limit_free` | `HYPERPAGER_RATE_LIMIT_FREE` | `1200` | Requests per window the `free` plan's rate tier grants. |
| `rate_limit_team` | `HYPERPAGER_RATE_LIMIT_TEAM` | `60000` | Requests per window the `team` plan's rate tier grants. Event ingest is the traffic that matters here, and a monitoring system in an alert storm is exactly the caller that must not be throttled into losing the storm — the team tier is sized for it. |
| `origin_hops_max` | `HYPERPAGER_ORIGIN_HOPS_MAX` | `3` | How many automated moves may lead to an event before it is the end of a loop: an event whose `Hyper-Origin` chain is this long is recorded and folded into its alert, suppressed, and publishes nothing — so an automation that answers a webhook with an event cannot page forever. 1 to 16; rules see the count as `event.hops` and may stop sooner. |
| `manager_url` | `HYPERPAGER_MANAGER_URL` | `""` | A HyperManager hub every transition is announced to as a change record (`pager/<org>/<subject>/<id>`); empty: none is (nothing is written to the change feed). |
| `manager_token` | `HYPERPAGER_MANAGER_TOKEN` | `""` | **Secret**; never printed. The hub credential of an identity with a publish grant on `pager/`. |
| `i10_budget_ms` | `HYPERPAGER_I10_BUDGET_MS` | `100` | I10: ingest → first page enqueued, at most this many milliseconds (1 to 60,000). Set from the first measurement of the path (OPERATIONS.md "Scale"): p99 83.3 ms at 4 concurrent intakes on a 10-core host, the bound with ~20 % headroom, on a histogram bucket edge (`hyperdjango_pager_ingest_to_page_seconds` has one at 0.1 s). Every intake that pages is counted within or over it (`hyperdjango_pager_i10_intakes_total`). |
| `i10_objective_per_mille` | `HYPERPAGER_I10_OBJECTIVE_PER_MILLE` | `990` | The share of paging intakes I10 promises within budget, per mille (990: 99 %; 1 to 999); the doctor's burn rate is the share over budget against the 1 − objective the SLO allows. |
| `dashboard_streams_per_person` | `HYPERPAGER_DASHBOARD_STREAMS_PER_PERSON` | `4` | Live dashboard streams (`/incidents/events`) one person holds open at once on a replica (at least 1); one more is refused (`refused` event). |
| `dashboard_stream_worker_reserve` | `HYPERPAGER_DASHBOARD_STREAM_WORKER_RESERVE` | `8` | Worker threads a replica never gives to dashboard streams — an open stream holds one for as long as it is open, and ingest, the one-time links and the probes must always find one. A replica serves at most its resolved worker count less this many streams (at least 1). |
| `dashboard_reauthorize_seconds` | `HYPERPAGER_DASHBOARD_REAUTHORIZE_SECONDS` | `30` | Seconds between an open dashboard stream's re-checks of its session and membership (over 0, at most 3600): one whose session ended or whose membership was removed ends within this, however many hints it is carrying. |
| `i10_min_sample` | `HYPERPAGER_I10_MIN_SAMPLE` | `20` | The fewest paging intakes in an hour the doctor judges I10's burn from (1 to 10,000); with fewer it reports them and passes no verdict. |

The platform settings HyperPager registers (a deployment sets them like
any setting: `HYPER_<NAME>` in the environment, Django settings, `.env`):

| Setting | Environment | Default | What |
| ------- | ----------- | ------- | ---- |
| `PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS` | `HYPER_PAGER_CHAT_ALLOWED_PRIVATE_NETWORKS` | `[]` | development only: CIDRs of non-public addresses a chat channel may post to (a receiver on loopback) |
| `PAGER_CHAT_ALLOW_HTTP` | `HYPER_PAGER_CHAT_ALLOW_HTTP` | `False` | development only: a chat channel may post to a plain-http URL |
| `PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS` | `HYPER_PAGER_RUNBOOK_ALLOWED_PRIVATE_NETWORKS` | `[]` | development only: CIDRs of non-public addresses a runbook action may call (a script on loopback) |
| `PAGER_RUNBOOK_ALLOW_HTTP` | `HYPER_PAGER_RUNBOOK_ALLOW_HTTP` | `False` | development only: a runbook action may call a plain-http URL |
| `PAGER_TICKET_ALLOWED_PRIVATE_NETWORKS` | `HYPER_PAGER_TICKET_ALLOWED_PRIVATE_NETWORKS` | `[]` | development only: CIDRs of non-public addresses the helpdesk may be on (a helpdesk on loopback) |
| `PAGER_TICKET_ALLOW_HTTP` | `HYPER_PAGER_TICKET_ALLOW_HTTP` | `False` | development only: the helpdesk may be a plain-http URL |

<!-- END generated pager config -->
