# Jobs: the live dashboard

**Pure PostgreSQL Implementation - NO Redis, NO Docker!**

Live, interactive dashboard for monitoring and managing jobs in real-time using WebSocket and PostgreSQL LISTEN/NOTIFY.

---

## 🎯 Features

- **Live Aggregates**: A whole-system snapshot (depths, backlog age, in-flight,
  recent outcomes, worker count) pushed once per second — **one database query
  per interval, shared by every connected dashboard**, and none at all while
  nobody is subscribed
- **Per-Job Watches**: Follow one specific job to completion, on a channel the
  database only emits _because_ you asked for that job
- **Interactive Management**: Cancel, retry, and adjust job priorities from the UI
- **Pure PostgreSQL**: Uses LISTEN/NOTIFY - no Redis or external message broker needed
- **Clean Frontend**: Pure HTML/CSS/JavaScript - no framework bloat
- **Self-Contained**: Simple, production-ready, no complex dependencies
- **Behind the sign-in**: the dashboard and its socket are the service front's,
  admitted by the platform's session and RBAC before the handshake
- **Scriptable**: a platform API key (`Authorization: Bearer`) is admitted
  before the handshake as its owner, for a monitor with no browser session
- **Multi-Server**: run the feed alone (`hyper jobs ws`), as many as you
  need behind a load balancer -- each polls once per interval for its own
  subscribers

---

## 🏗️ Architecture

```
PostgreSQL Database
    |
    |-- polled once per snapshot interval, ONLY while somebody is subscribed
    |   (one index-backed aggregate query, shared by all clients)
    |
    '-- NOTIFY jorb_done, gated on jorb.awaited
        (fires only for jobs a client explicitly watched)
    |
    v
WebSocket Server (platform Database pool + the process's LISTEN connection)
    |
    v
WebSocket Clients (browsers)
```

**Key Point**: the dashboard feed is a **poll of aggregates**, not a push of
transitions.

There is deliberately no per-transition NOTIFY channel. Two reasons:

- **It would be the platform's biggest write-path cost.** Committing a
  transaction that issued a NOTIFY takes a global exclusive lock held
  through fsync, so notifying commits serialise. The lock is taken per
  COMMIT, not per notification, so one ungated channel costs as much as all
  of them — measured at **2.6-2.9x** of completion-path throughput (12,019
  vs 31,591 jobs/s on one run, 11,917 vs 35,191 on another; 16 concurrent
  connections, one transaction per job, median of 5; see
  `pyjobby_tests/test_notify_gating.py`).
- **Nobody could consume it.** At a million jobs an hour that is ~830
  messages per second of individual transitions. A dashboard wants
  aggregates.

Nor can such a channel be demand-gated like the others, because a browser
has no polling fallback: a gate would silently _drop_ dashboard events
instead of delaying them. So the dashboard gets a different mechanism, the
one documented below.

---

## 📦 Components

### 1. Database Triggers (`hyperdjango/jobs/models.py (JORB_NOTIFY)`)

Every NOTIFY in the platform goes through one trigger function, `jorb_notify()`,
which declares each channel's topic, demand gate and payload in one place. The
two the feed listens on:

- **jorb_done**: a job reached a terminal state. **Demand-gated** on
  `jorb.awaited`, so it is emitted only for jobs somebody is waiting on — which
  is exactly what `watch_job` registers.
- **jorb_schedule_executed**: a scheduled job ran. Ungated, and affordable because
  it fires at cron rate on `jorb_schedule_log`, not on any hot path.

There is deliberately **no per-transition channel**. Do not add one back; see
the note in `hyperdjango/jobs/models.py (JORB_NOTIFY)` above the `jorb_notify()` function for
the cost.

### 2. The feed on the service front (`hyperdjango/jobs/live_feed.py`)

The feed is a route of the service's platform front (`services/pyjobby/app.py`,
on the registry's port under `hyper service run pyjobby`), served by the
native server's RFC 6455 WebSocket, on the platform's `Database`
(`hyperdjango.database.Database`, pg.zig):

- `GET /ws` — the feed. The upgrade is decided **before the 101** by the
  platform's session and RBAC (`websocket_upgrade_guard`): an anonymous
  handshake is a `401`, an account without `jobs.view` a `403`, a
  front already holding `MAX_CLIENTS` sockets a `503` — HTTP statuses every
  proxy and rate limiter in the path can see, with no handshake spent.
- Listens to PostgreSQL NOTIFY through the process's listener
  (`hyperdjango.listen`: one native connection per database), and acts only
  on notifications naming its own install (the schema its tables live in).
- Runs the aggregate poll and the LISTEN receivers on a platform thread of
  its own, started with the front and stopped with it. Every event for a
  client — a broadcast, a `jorb_done`, the reply to its own frame — goes into
  the client's outbox (a platform `ChannelBridge`, bounded, dropping the
  oldest when a client falls behind), and the socket's own loop sends it.
- Handles client actions: subscriptions and watches for every viewer;
  `cancel_job`, `rerun_job` and `set_priority` only for an account holding
  `jobs.operate` (`jobs_operator`, or a superuser) — a viewer's
  socket is answered `Permission denied: <action> requires
  jobs.operate`.
- `GET /api/live` — the feed's counters, its client count and whether its
  LISTEN is up (`notify_connection`), behind `jobs.view`.

The front reads `priority_ceiling`, `liveness_grace_seconds` and
`snapshot_interval_seconds` (the poll period, default 1 second) from the deployment's
`jobs.toml`, `JOBS_*` overriding each (`JOBS_SNAPSHOT_INTERVAL_SECONDS=2`);
`hyper jobs ws --snapshot-interval-seconds` overrides it for a standalone feed
server (below). The interval in force is `snapshot_interval_seconds` in
`GET /api/live`. A value that is not a finite number of seconds above 0 is
refused at startup, naming the key or the flag.

### 3. Live Dashboard (served at `/live`)

A single-page HTML dashboard that ships **inside the package**
(`hyperdjango/jobs/static/live-dashboard.html`) and is served by the front at `/live`,
behind the same sign-in as every admin page — read as package data, so there
is nothing to copy, clone or configure.

- Live queue list with state badges
- Real-time queue statistics
- Event log
- Connection status indicator
- Cancel/re-run actions (an operator's; a viewer sees them refused)
- Auto-reconnect on disconnect

The page derives its websocket URL from its own address (`wss://` when it was
served over HTTPS), so it works unchanged on any host or port and behind a
TLS-terminating proxy; the browser's session cookie admits it.

**Open** (signed in; `$BASE` is the front's URL, which `hyper service run pyjobby` prints):

```
$BASE/live
```

---

## 🚀 Quick Start

### Step 1: Run the service

```bash
uv run hyper service run pyjobby
```

`hyper setup` builds the schema (the notification triggers this feed relies
on ship in `hyperdjango/jobs/models.py (JORB_NOTIFY)`) and the seed provisions the
roles and the `operator` and `viewer` accounts; the front starts the feed.
To run the feed alone instead, against a database that already has the
schema: `uv run hyper jobs ws --snapshot-interval-seconds 1` (dashboard at
`http://127.0.0.1:8082/`; see
[The feed as a server of its own](#the-feed-as-a-server-of-its-own)).

### Step 2: Sign in and open the dashboard

Browse to `$BASE/auth/login`, sign in, and open
`$BASE/live` — the same front serves the page and the
websocket it talks to.

### Step 3: Enqueue Some Jobs

```python
from hyperdjango.jobs.client import JobClient
import asyncio


async def test_live_updates():
    async with await JobClient.create() as client:  # the platform's database
        # Enqueue jobs - watch them appear in dashboard!
        for i in range(10):
            await client.enqueue("test.DemoJob", task_id=i, queue="default")
            await asyncio.sleep(0.5)


asyncio.run(test_live_updates())
```

Watch the jobs appear live in the dashboard!

---

## 🔌 WebSocket Protocol

Every frame, both ways, is the platform's WebSocket envelope
(`hyperdjango.channels.ws_frame`): a JSON object whose string `type` names it.
A client names the action it asks for in `type`; the server's frames carry
`type`, an ISO 8601 `timestamp` and their payload under `data`, and an error
is `{"type": "error", "detail": ...}`.

### Connection

```javascript
const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`); // from a page the front served: the session cookie admits it

ws.onopen = () => {
  console.log("Connected!");

  // Subscribe to channels
  ws.send(
    JSON.stringify({
      type: "subscribe",
      channels: ["jobs", "queues:default", "schedules"],
    }),
  );
};
```

A client with no browser session -- a monitor, a CI job watching a deploy --
presents a platform API key in the handshake, never in the URL. It is the
key's owner on the socket: a viewer's key subscribes and watches, an
operator's key also cancels, reruns and adjusts priorities; a forged, revoked
or expired key is the 401 before the handshake, and one whose owner (or
scopes) lacks `jobs.view` the 403. Keys are minted at
`POST /api/keys` ([ADMIN_TOOLS.md](ADMIN_TOOLS.md#scripting-the-api-with-a-key)).

```python
# any client that can set handshake headers (websockets, aiohttp, ...)
headers = {"Authorization": f"Bearer {key}"}  # or {"X-API-Key": key}
async with websockets.connect(
    "wss://feed.example/ws", additional_headers=headers
) as ws:
    await ws.send(json.dumps({"type": "subscribe", "channels": ["jobs"]}))
```

### Events Received

#### connected

```json
{
  "type": "connected",
  "timestamp": "2025-11-18T10:30:00.000Z",
  "data": {
    "server": "jobs-websocket",
    "version": "1.0.0",
    "backend": "PostgreSQL LISTEN/NOTIFY"
  }
}
```

#### dashboard

The aggregate snapshot, on the `jobs` channel, once per snapshot interval (`snapshot_interval_seconds`, 1 second by default).
Counts are per queue and fleet-wide; ages are in seconds; `backlog` counts only
_claimable_ work, so a job deliberately scheduled for next week is `queued` but
is not backlog.

```json
{
  "type": "dashboard",
  "timestamp": "2025-11-18T10:30:01.000Z",
  "data": {
    "snapshot_interval_seconds": 1.0,
    "window_seconds": 60.0,
    "workers_live": 12,
    "totals": {
      "queued": 431,
      "claimed": 8,
      "running": 24,
      "waiting": 3,
      "backlog_depth": 402,
      "scheduled": 29,
      "backlog_oldest_age_seconds": 37.2,
      "inflight_oldest_age_seconds": 4.1,
      "finished": 1893,
      "dead_lettered": 4,
      "cancelled": 0,
      "skipped": 0
    },
    "queues": {
      "default": {
        "queued": 431,
        "claimed": 8,
        "running": 24,
        "waiting": 3,
        "backlog_depth": 402,
        "scheduled": 29,
        "backlog_oldest_age_seconds": 37.2,
        "inflight_oldest_age_seconds": 4.1,
        "finished": 1893,
        "dead_lettered": 4,
        "cancelled": 0,
        "skipped": 0,
        "paused": false,
        "workers_live": 12
      }
    }
  }
}
```

`finished` / `dead_lettered` / `cancelled` / `skipped` are counts over the last
`window_seconds`, not over all of history.

#### watching / unwatched

The reply to `watch_job` / `unwatch_job`. The `state` in a `watching` reply is
the job's state at the moment the watch was registered — if it is already
terminal, no `jorb_done` is coming and none is owed.

```json
{
  "type": "watching",
  "timestamp": "2025-11-18T10:30:01.000Z",
  "data": { "job_id": 12345, "channel": "job:12345", "state": "running" }
}
```

#### jorb_done

A watched job reached a terminal state.

```json
{
  "type": "jorb_done",
  "timestamp": "2025-11-18T10:30:09.000Z",
  "data": { "id": 12345, "state": "finished" }
}
```

#### queue_stats

One queue's slice of the same snapshot, on `queues:{queue_name}`. Same fields
as a `dashboard` entry, plus the queue name — it is cut from the same query,
not fetched separately.

```json
{
  "type": "queue_stats",
  "timestamp": "2025-11-18T10:30:05.000Z",
  "data": {
    "queue": "default",
    "queued": 42,
    "claimed": 2,
    "running": 5,
    "waiting": 3,
    "backlog_depth": 40,
    "scheduled": 2,
    "backlog_oldest_age_seconds": 12.4,
    "inflight_oldest_age_seconds": 3.0,
    "finished": 190,
    "dead_lettered": 1,
    "cancelled": 0,
    "paused": false,
    "workers_live": 12
  }
}
```

`queued` and `backlog` are the same number — jobs claimable _now_ — under the
two names this feed serves: `backlog` pairs with `backlog_oldest_age_seconds`
for the dashboard, `queued` is the state name the rest of the platform uses.
`scheduled` (queued with a `run_at` in the future) is reported separately
and is deliberately NOT part of either: deferred work is not the fleet falling
behind. This is the same split `hyper jobs queues stats` and `/metrics` report,
so all three agree on what "queued" means.

#### jorb_schedule_executed

On the `schedules` channel. `data` is the NOTIFY payload without its
`install` key. The trigger in `hyperdjango/jobs/models.py (JORB_NOTIFY)` builds five keys —
`install`, the schema the schedule lives in, plus the four below — and the
server drops a notification naming another install (every NOTIFY channel is
database-wide, so one database's installs all hear each other) and strips
`install` from the rest. There is no `next_run_at` and no duration: ask
`hyper jobs schedules show NAME` for the next firing time.

```json
{
  "type": "jorb_schedule_executed",
  "timestamp": "2025-11-18T10:30:10.000Z",
  "data": {
    "schedule_id": 10,
    "schedule_name": "daily-cleanup",
    "result": "fired",
    "job_id": 12346
  }
}
```

This is the one **ungated** channel: it fires at cron rate on
`jorb_schedule_log`, never on a job hot path, and its consumer (this
dashboard) has no polling fallback, so a gate would drop events rather than
delay them.

#### subscribed / unsubscribed

The replies to `subscribe` / `unsubscribe`. `subscribed` echoes the client's
**full** channel set after the change; `unsubscribed` echoes just the
channels named in the request.

```json
{
  "type": "subscribed",
  "timestamp": "2025-11-18T10:30:00.100Z",
  "data": { "channels": ["jobs", "queues:default", "schedules"] }
}
```

#### job_cancelled

The reply to a `cancel_job` that took effect: the operator verb's outcome
(`operating.CancelOutcome`, the admin API's and `jobs cancel --json`'s
shape): `state` the job is in after, `cancel_requested` true when a job
already executing was asked to stop. A job that could not be cancelled gets
an `error` event naming why instead.

```json
{
  "type": "job_cancelled",
  "timestamp": "2025-11-18T10:30:11.000Z",
  "data": { "job_id": 12345, "state": "cancelled", "cancel_requested": false }
}
```

#### job_rerun

The reply to a `rerun_job` that took effect. `fresh` is always `true` from
this surface and is stated in the payload rather than assumed — "restart
from step 1" and "resume from checkpoints" are opposite answers to the same
button. The payload is the verb's `RequeueOutcome`. A job that cannot be
re-run gets an `error` event naming why instead.

```json
{
  "type": "job_rerun",
  "timestamp": "2025-11-18T10:30:12.000Z",
  "data": { "job_id": 12345, "state": "queued", "fresh": true }
}
```

#### priority_set

The reply to a `set_priority` that matched a `queued` or `waiting` job. The
payload is the verb's `EditOutcome` (the job's claim gates after the edit),
the admin API's answer for the same verb, and the edit is recorded in the
job's history as a `priority_set` event naming the socket's account. Anything
else — job
gone, already running, or a priority above the fleet's ceiling — is an
`error` event naming why (`Job 12345 is running: only a queued or waiting
job's claim gates are edited`).

```json
{
  "type": "priority_set",
  "timestamp": "2025-11-18T10:30:13.000Z",
  "data": { "job_id": 12345, "priority": 500, "app_version": null }
}
```

#### stats

The reply to `get_stats`. Server counters, the `jorb_queue` control rows,
the live worker count, and this connection's own view — it is a connection
diagnostic, not the dashboard feed (that is `dashboard`, above).

```json
{
  "type": "stats",
  "timestamp": "2025-11-18T10:30:14.000Z",
  "data": {
    "server": {
      "total_connections": 42,
      "current_connections": 7,
      "messages_sent": 9130,
      "messages_received": 88,
      "events_received": 311,
      "snapshot_queries": 1304,
      "errors": 0
    },
    "queues": {
      "default": {
        "paused": false,
        "max_active_jobs": null,
        "rate_limit": null
      }
    },
    "workers_live": 12,
    "client": {
      "connected_at": "2025-11-18T10:40:00+00:00",
      "channels": ["jobs", "queues:default"],
      "actions_remaining": 7
    }
  }
}
```

#### error

Every rejected frame and every failed action: the platform's error frame
(`hyperdjango.channels.error_frame`), `detail` as the HTTP error contract
names it. The text is truncated to `MAX_ERROR_MESSAGE_LENGTH` because it
quotes client-supplied values — a large frame must never buy a larger reply.

```json
{
  "type": "error",
  "detail": "Job 12345 not found or cannot be cancelled"
}
```

There is no alert event. Nothing in the platform decides that a queue is too
deep — thresholds belong to the operator, not to the feed — and the
`queue_stats` payload above already carries what an alert would have said
(`backlog`, `backlog_oldest_age_seconds`, `paused`, `workers_live`), once per
interval, for every queue. A client that wants an alert compares those to its
own threshold. There is deliberately no server-side alert channel: a
subscription to a channel nothing emits is a client waiting forever.

### Actions Sent

#### subscribe

```json
{
  "type": "subscribe",
  "channels": ["jobs", "queues:default", "schedules"]
}
```

#### unsubscribe

```json
{
  "type": "unsubscribe",
  "channels": ["queues:processing"]
}
```

#### watch_job

Follow one specific job to its terminal state. This is the per-job primitive —
there is no feed of every transition to filter.

Registering a watch sets `jorb.awaited` on that row, which is the demand gate
`jorb_done` is built on: the database emits a completion notification _because_
you asked, and emits nothing for jobs nobody watched. The `watching` reply
carries the job's current state, so watching an already-finished job answers
immediately instead of hanging.

```json
{
  "type": "watch_job",
  "job_id": 12345
}
```

#### unwatch_job

```json
{
  "type": "unwatch_job",
  "job_id": 12345
}
```

#### cancel_job

```json
{
  "type": "cancel_job",
  "job_id": 12345
}
```

#### rerun_job

Named for what it does: re-runs a terminal job, **including one that
finished successfully** — which repeats its side effects. (The admin API
and CLI `retry` verbs refuse finished jobs; this dashboard action is the
explicit "do it again anyway".)

```json
{
  "type": "rerun_job",
  "job_id": 12345
}
```

#### set_priority

```json
{
  "type": "set_priority",
  "job_id": 12345,
  "priority": 500
}
```

#### get_stats

```json
{
  "type": "get_stats"
}
```

---

## 📊 Channels

Clients subscribe to specific channels to filter events:

- **jobs**: the whole-system aggregate snapshot (`dashboard` events)
- **queues:{queue_name}**: that queue's slice of the same snapshot
  (`queue_stats` events) — fed from the same single query, so a per-queue
  dashboard costs no extra database work
- **schedules**: schedule execution events
- **job:{job_id}**: created by `watch_job`; carries that job's completion.
  Subscribing to it by name does nothing useful — the notification only exists
  because `watch_job` registered demand for it.

Example subscription:

```javascript
ws.send(
  JSON.stringify({
    type: "subscribe",
    channels: [
      "jobs", // All jobs
      "queues:default", // Default queue only
      "queues:processing", // Processing queue only
      "schedules", // Schedule events
    ],
  }),
);
```

---

## ⚡ Performance

- **Database cost of the feed**: one index-backed query per
  snapshot interval, **independent of the number of connected dashboards
  and independent of job throughput**, and zero while nobody is subscribed.
  That bound is the whole reason the per-transition feed was deleted; it is
  asserted, exactly, in `pyjobby_tests/test_ws_snapshot.py`.
- **Latency**: bounded by the snapshot interval (default 1s) for aggregates;
  sub-second push for a watched job's completion.
- **Connections**: 1000+ concurrent WebSocket clients per server — they share
  one snapshot, so the database does not notice them.
- **Overhead of a watch**: one row flag per watched job, one notification per
  watched job's completion.

---

## 🔒 Resource Bounds

A socket is admitted only for a signed-in account holding
`jobs.view`, decided before the handshake; once admitted, every frame
is still hostile input, so every one of these is a bound on what a client can
make the front hold — not a protocol limit.

- **Max connections per front**: 100 (`MAX_CLIENTS`, `max_clients=`). Beyond
  it the upgrade is refused with **503** before the handshake, and logged.
  The per-connection limits below bound what ONE client costs; nothing in
  them bounds N clients, and every accepted connection is a task and an
  outbox.
- **Max subscriptions per client**: 100 channels
- **Max actions per second**: 10 actions/second (`max_actions_per_second=`) —
  charged per inbound frame, before it is parsed, so a flood of garbage is
  metered like a flood of work. Each connection is a key on the platform's
  in-process limiter (`hyperdjango.ratelimit.in_process_limiter()`): the
  monotonic clock, the `RATELIMIT_MAX_BUCKETS` cap, a refusal counted in
  `hyperdjango_rate_limit_hits_total{backend="memory"}`, the key released when
  the connection closes. `get_stats` reports the connection's
  `actions_remaining` in the current window
- **Max inbound frame**: the native server refuses a frame over
  `WS_MAX_MESSAGE_SIZE` while framing it (close code 1009); under that, a
  frame over 64 Ki characters (`MAX_MESSAGE_LENGTH`) is refused before it is
  parsed, and metered
- **Outbox**: 1000 pending events per client (`MAX_PENDING_EVENTS`); a client
  that cannot keep up loses the oldest (a dashboard wants the latest state),
  not the connection
- **Error replies**: capped at 200 characters and never carrying a database
  message. A failing handler logs the exception server-side and tells the
  client only that it failed: a database error's text quotes the SQL, the
  relation and the column.
- **Automatic cleanup**: a socket's subscriptions and watches go with it
  (which is what frees a connection slot)
- **Heartbeat**: the native server's ping/pong (`WS_PING_INTERVAL_SECONDS`,
  `WS_PONG_TIMEOUT_SECONDS`)

---

## 🏥 Health Check

The feed's counters are `GET /api/live` on the front or on `hyper jobs ws`
(behind `jobs.view`: a session, or a key); the server's own liveness
and readiness are `GET /health` and `GET /ready` (the database answers and
The engine's schema is installed), on both.

```bash
curl -H "Authorization: Bearer $JOBS_KEY" http://127.0.0.1:8082/api/live
curl http://127.0.0.1:8082/health
```

`/api/live` answers:

```json
{
  "status": "healthy",
  "stats": {
    "total_connections": 42,
    "current_connections": 5,
    "messages_sent": 1234,
    "messages_received": 567,
    "events_received": 890,
    "snapshot_queries": 3600,
    "errors": 0
  },
  "clients": 5,
  "max_clients": 100,
  "snapshot_interval_seconds": 1.0,
  "notify_connection": true,
  "timestamp": "2025-11-18T10:30:00.000Z"
}
```

---

## 🎨 Frontend Customization

The dashboard is `hyperdjango/jobs/static/live-dashboard.html` inside the
package; edit it there (or edit a copy and serve it yourself).

### The WebSocket URL is derived, not configured

```javascript
const WS_URL =
  (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws";
```

The page connects back to the server that served it, so a different host,
port, or a TLS-terminating proxy all work with no edit. Opened directly over
`file://` the page has no origin and no session cookie, so there is no feed
it could be admitted to: open it from the front's `/live`.

### Change Colors

```css
/* Modify the <style> section */
.badge.running {
  background: #your-color;
  color: #your-text-color;
}
```

### Add New Features

The dashboard is plain JavaScript - easy to extend:

```javascript
// Add custom event handler
if (event.type === "your_custom_event") {
  // Your logic here
}
```

---

## 🚧 Production Deployment

### Running as Service

The feed is part of the front, so it runs wherever the front runs:

```bash
sudo uv run hyper service install pyjobby --enable --start
```

### The feed as a server of its own

To deploy the feed apart from the admin -- its own host, unit and bind
address, scaled on its own -- run `hyper jobs ws`. It is
the front's feed on a server of its own: the same sign-in, keys, guards and
resource bounds, the dashboard at `/`, the socket at `/ws`, the counters at
`/api/live`, and `/health` / `/ready`; it serves no admin page or API
(`hyper jobs web` serves those, and its pages link here with
`--live-url`).

```bash
hyper jobs -c /etc/jobs/jobs.toml ws --host 0.0.0.0 --port 8082 --snapshot-interval-seconds 2
```

```ini
# /etc/systemd/system/jobs-ws.service
[Unit]
Description=jobs live feed
After=network-online.target

[Service]
# DATABASE_URL, SECRET_KEY (shared with the front), JOBS_* (0600)
EnvironmentFile=/etc/jobs/env
ExecStart=/srv/app/.venv/bin/hyper jobs -c /etc/jobs/jobs.toml ws --port 8082
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now jobs-ws
```

**Multi-Server.** Run as many feed servers as the dashboards need behind
one proxy location; each polls the snapshot once per interval for its own
subscribers (none while it has none) and LISTENs once, so the database cost
is one query per interval per server. Give every server -- and the front --
the same `SESSION_SIGNING_KEYS` (else `SECRET_KEY`) and cookie domain, and a
browser signed in once is admitted by any of them.

### Behind NGINX

```nginx
# The whole front: pages, API, sign-in, the dashboard and its WebSocket
location / {
    proxy_pass http://127.0.0.1:REPLACE-WITH-PORT;  # the front's port
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_read_timeout 86400;
}
```

With the feed on servers of its own, route the feed's paths to them and the
rest to the admin (`hyper jobs web` on 8081, or the front):

```nginx
upstream jobs_feed { server 10.0.0.11:8082; server 10.0.0.12:8082; }

location /ws {
    proxy_pass http://jobs_feed;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 86400;
}
location /api/live { proxy_pass http://jobs_feed; }
location / { proxy_pass http://localhost:8081; }
```

The dashboard page is the feed server's `/`; serve it from a host or location
of its own (`feed.example/` proxied whole to `jobs_feed`) and point
`hyper jobs web --live-url` at it. It derives its socket URL from its own
address, so it connects to `/ws` on whatever host served it.

### SSL/TLS

NGINX terminates TLS and forwards to the local server. Nothing in the page
needs changing: it derives its websocket URL from its own address, so a page
served over `https://your-domain.com/` connects to
`wss://your-domain.com/ws` on its own.

---

## 🐛 Troubleshooting

### WebSocket Won't Connect

1. Check the front is running and you are signed in: `GET /ready` answers
   200, and an upgrade refused with `401` is no session (sign in at
   `/auth/login`), `403` an account without a jobs role, `503` a front
   at its connection cap:

   ```bash
   curl $BASE/ready
   ```

2. Check PostgreSQL connection:

   ```bash
   psql jobs -c "SELECT 1"
   ```

3. Check the schema's triggers are installed (`hyper jobs db status` names any that are not):
   ```bash
   psql jobs -c "SELECT trigger_name FROM information_schema.triggers WHERE trigger_name LIKE 'jorb_%'"
   ```

### Not Receiving Updates

1. Subscribe to channels:

   ```javascript
   ws.send(JSON.stringify({ type: "subscribe", channels: ["jobs"] }));
   ```

2. Remember that snapshots are **only** produced while somebody is
   subscribed. A server with no subscribers issues no queries and sends
   nothing — that is the design, not a fault.

3. Check PostgreSQL NOTIFY is working, using the channel that still exists:

   ```bash
   # Terminal 1
   psql jobs -c "LISTEN jorb_done;"

   # Terminal 2 — register demand, then finish the job
   psql jobs -c "UPDATE jorb SET awaited=TRUE WHERE id=123;"
   psql jobs -c "UPDATE jorb SET state='finished' WHERE id=123;"

   # Terminal 1 should show NOTIFY
   ```

   Without the first UPDATE nothing is sent, and that is correct: the channel
   is demand-gated.

4. Check server logs for errors

### High Memory Usage

- Lower `max_clients` (default: 100) — the server-wide connection cap
- Limit max subscriptions per client (default: 100)
- Raise the snapshot interval (`snapshot_interval_seconds` in jobs.toml,
  `JOBS_SNAPSHOT_INTERVAL_SECONDS`, `hyper jobs ws --snapshot-interval-seconds`;
  default: 1 second)
- Limit job list size in frontend (default: 100 jobs)

---

## 🎓 Examples

### Simple Monitor

```html
<!DOCTYPE html>
<html>
  <body>
    <div id="jobs"></div>
    <script>
      const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`); // from a page the front served: the session cookie admits it

      ws.onopen = () => {
        ws.send(
          JSON.stringify({
            type: "subscribe",
            channels: ["jobs"],
          }),
        );
      };

      ws.onmessage = (event) => {
        const msg = JSON.parse(event.data);
        if (msg.type === "dashboard") {
          const t = msg.data.totals;
          document.getElementById("jobs").textContent =
            `${t.running} running, ${t.backlog_depth} waiting ` +
            `(head of queue ${t.backlog_oldest_age_seconds.toFixed(0)}s old)`;
        }
      };
    </script>
  </body>
</html>
```

### Node.js Client

```javascript
const WebSocket = require("ws");

const ws = new WebSocket(process.env.BASE.replace(/^http/, "ws") + "/ws"); // BASE: the front's URL; send the session cookie or an API key

ws.on("open", () => {
  console.log("Connected");

  // Subscribe
  ws.send(
    JSON.stringify({
      type: "subscribe",
      channels: ["jobs", "queues:default"],
    }),
  );
});

ws.on("message", (data) => {
  const event = JSON.parse(data);
  console.log("Event:", event.type, event.data);

  // Alert when the fleet falls behind. Aggregates, not individual jobs:
  // there is no per-transition feed to filter, by design.
  if (event.type === "dashboard") {
    for (const [queue, stats] of Object.entries(event.data.queues)) {
      if (stats.backlog_oldest_age_seconds > 300) {
        console.warn(
          `${queue} head of queue is ${stats.backlog_oldest_age_seconds}s old`,
        );
      }
    }
  }
});
```

### Python Client

```python
import asyncio
import os
import websockets
import json


async def monitor():
    uri = (
        os.environ["BASE"].replace("http", "ws", 1) + "/ws"
    )  # BASE: the front's URL; send the session cookie (Cookie: sessionid=...)

    async with websockets.connect(uri) as ws:
        # Subscribe
        await ws.send(
            json.dumps({"type": "subscribe", "channels": ["jobs", "queues:default"]})
        )

        # Receive events
        async for message in ws:
            event = json.loads(message)
            print(f"Event: {event['event']}")
            print(f"Data: {event['data']}")


asyncio.run(monitor())
```

---

## 📚 See Also

- [CLIENT_LIBRARY.md](CLIENT_LIBRARY.md) - Python client for job submission
- [ADMIN_TOOLS.md](ADMIN_TOOLS.md) - CLI and Admin API
- [RECURRING_SCHEDULER.md](RECURRING_SCHEDULER.md) - Cron-based scheduling

---

## 💡 Why No Redis?

**PostgreSQL LISTEN/NOTIFY is perfect for this use case:**

✅ **Already there**: You're using PostgreSQL anyway
✅ **Reliable**: Transactions guarantee message delivery
✅ **Simple**: No extra infrastructure to maintain
✅ **Fast enough**: Sub-second latency for 1000+ events/sec
✅ **Scalable**: Each WebSocket server listens independently

**When you might need Redis:**

- 10,000+ concurrent WebSocket connections
- Cross-datacenter message distribution
- Message persistence beyond PostgreSQL

For most use cases, PostgreSQL LISTEN/NOTIFY is simpler and sufficient!

---

## 🎉 Summary

You now have a **production-ready, real-time WebSocket dashboard** for monitoring and managing jobs with:

- ✅ Live job updates
- ✅ Interactive management
- ✅ Clean, simple architecture
- ✅ NO external dependencies (Redis, Docker, etc.)
- ✅ Pure PostgreSQL solution
- ✅ Self-contained and maintainable

**Start monitoring your jobs in real-time today!**
