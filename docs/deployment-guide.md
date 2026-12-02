# Deployment Guide

Production deployment for HyperDjango applications: building, configuring, running as a service, and pre-flight checks.

> **Complete working example:** See [`services/deployment/`](https://github.com/mattsta/hyperdjango/tree/main/services/deployment) for a ready-to-use deployment kit with systemd unit, nginx config, env template, logrotate config, health probes, and step-by-step instructions in `DEPLOY.md`.

---

## Table of Contents

- [Production Build](#production-build)
- [Environment Configuration](#environment-configuration)
- [Running in Production](#running-in-production)
- [systemd Service](#systemd-service)
- [Docker Deployment](#docker-deployment)
- [Reverse Proxy with nginx](#reverse-proxy-with-nginx)
- [Pre-Flight Checks](#pre-flight-checks)
- [Database Setup](#database-setup)
- [Static Files](#static-files)
- [Security Checklist](#security-checklist)
- [Monitoring](#monitoring)
- [Migration Notes for Django Users](#migration-notes-for-django-users)

---

## Production Build

An application installed from the published wheel has nothing to build: the
wheel carries the compiled extension (ReleaseFast) and its own OpenSSL, for
CPython 3.15 free-threaded. A deployment from a source checkout builds it:

```bash
uv run hyper-build          # ReleaseFast, installed into hyperdjango/
```

That needs Zig 0.17+ and the OpenSSL 3 development files on the build host.
`--safe` (ReleaseSafe, keeps the safety checks) and `--debug` (Debug) are the
other two builds; never serve production from Debug. Then, on the target host:

```bash
uv run hyper doctor --category build   # extension, OpenSSL, CPU target, host CPU verdict
```

Requirements, the three builds, release wheels and the machines they run on:
[Building and releasing](building.md).

---

## Environment Configuration

HyperDjango reads configuration from environment variables with the `HYPER_` prefix:

```bash
# Required
HYPER_SECRET_KEY=your-256-bit-secret-key-here
HYPER_DATABASE_URL=postgres://user:password@dbhost:5432/mydb

# Recommended
HYPER_DEBUG=false
HYPER_ALLOWED_HOSTS=myapp.com,api.myapp.com

# Optional
HYPER_POOL_SIZE=0              # 0 = auto (THREAD_POOL_SIZE + headroom)
HYPER_POOL_MIN_SIZE=0          # 0 = open 2 up front, grow the rest on demand
HYPER_CONNECT_TIMEOUT_MS=10000    # ms
HYPER_QUERY_TIMEOUT_MS=30000      # ms
HYPER_MAX_BODY_SIZE=10485760   # 10MB
```

### .env File Support

Place a `.env` file in the project root:

```bash
# .env
SECRET_KEY=your-256-bit-secret-key-here
DATABASE_URL=postgres://user:password@localhost:5432/mydb
DEBUG=false
```

### Secrets in config files

A config file the platform loads — a service's `site.toml`, `jobs.toml`,
a command's `--config` file — keeps secrets out of itself with `${NAME}`
references, replaced by the environment variable's value when it loads:

```toml
token = "${APP_WEBHOOK_TOKEN}"
endpoint = "https://${APP_REGION}.api.example.com/v1"
```

A reference to a variable that is not set stops the process naming the
variable (never an empty string); `$${` is a literal `${`. See
[site-config.md](site-config.md#environment-references-in-the-file).

### Application Configuration

```python
# app.py
import os
from hyperdjango import HyperApp

app = HyperApp(
    title="My Production App",
    database=os.environ["HYPER_DATABASE_URL"],
    debug=False,
    max_body_size=10 * 1024 * 1024,  # 10MB
)
```

### Full Environment Variable Reference

| Variable                          | Default   | Description                                                                                                                                                              |
| --------------------------------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `HYPER_SECRET_KEY`                | None      | HMAC signing key for sessions and CSRF                                                                                                                                   |
| `HYPER_DATABASE_URL`              | None      | PostgreSQL connection string                                                                                                                                             |
| `HYPER_DEBUG`                     | `"false"` | Debug mode (enables detailed errors, hot reload)                                                                                                                         |
| `HYPER_ALLOWED_HOSTS`             | empty     | Comma-separated allowed hostnames; empty accepts none                                                                                                                    |
| `HYPER_POOL_SIZE`                 | `0`       | DB connection pool size (0 = auto)                                                                                                                                       |
| `HYPER_POOL_MIN_SIZE`             | `0`       | Connections opened at startup (0 = 2; rest grow on demand)                                                                                                               |
| `HYPER_CONNECT_TIMEOUT_MS`           | `10000`   | Whole budget of one connect in ms — DNS, TCP, TLS/GSS, auth, the `target_session_attrs` probe — shared by every host of a failover list ([sizing](connecting.md#sizing-connect_timeout_ms-for-a-host-list)) |
| `HYPER_QUERY_TIMEOUT_MS`             | empty     | PostgreSQL statement_timeout in ms (empty: none)                                                                                                                                      |
| `HYPER_DB_POOL_ACQUIRE_TIMEOUT_MS` | `10000`  | Max ms a thread waits for a pooled connection another thread holds (separate from the connect timeout); closing the pool wakes waiters at once with `PoolClosed`          |
| `HYPER_DB_TCP_KEEPALIVE`          | `"true"`  | TCP keepalive on every database socket: a dead peer (partition, crashed host, NAT drop) ends a parked read with ConnectionTimedOut instead of holding the thread forever |
| `HYPER_DB_TCP_KEEPALIVE_IDLE_SECONDS`     | `10`      | Seconds of silence before the first probe                                                                                                                                |
| `HYPER_DB_TCP_KEEPALIVE_INTERVAL_SECONDS` | `5`       | Seconds between probes (dead after IDLE + INTERVAL x COUNT)                                                                                                              |
| `HYPER_DB_TCP_KEEPALIVE_COUNT`    | `3`       | Unanswered probes before the connection is dropped                                                                                                                       |
| `HYPER_DB_TCP_USER_TIMEOUT_MS`    | `30000`   | Max ms sent data may stay unacknowledged (Linux TCP_USER_TIMEOUT; macOS TCP_RXT_CONNDROPTIME in whole seconds); 0 = kernel default                                       |
| `HYPER_SETUP_LOCK_WAIT_SECONDS` | `600` | Max seconds a `hyper setup` waits for another setup of the same schema to finish (setups of one schema run one at a time, on an advisory lock held for the setup); it then fails naming the session holding the lock |
| `HYPER_SETUP_DDL_LOCK_TIMEOUT_MS` | `30000`   | Max ms one `hyper setup` / table-creation / schema-repair statement waits for a table lock; it then fails naming every backend holding one (pid, state, statement)        |
| `HYPER_POOL_MAX_QUERIES`          | `10000`   | Rotate a connection after N queries — a worker thread's own included, while idle (`none` = off)                                                                            |
| `HYPER_POOL_MAX_LIFETIME_SECONDS`         | `3600`    | Rotate a connection older than this — a worker thread's own included, while idle (`none` = off)                                                                            |

---

## Running in Production

### Direct Execution

```python
# app.py
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=8000,
        prod=True,  # Enables production validation checks
    )
```

```bash
uv run hyper run
```

The `prod=True` flag enables:

- Production validation (secret key set, debug disabled, etc.)
- Graceful shutdown on SIGTERM/SIGINT
- No hot reload or debug error pages

### Binding for a reverse proxy

`app.run()` binds a TCP host and port — `run(host=None, port=None, prod=False)`
— and so does `hyper run`/`hyper start`. There is no Unix-socket bind. Behind
nginx, bind the loopback address and proxy to it:

```python
app.run(host="127.0.0.1", port=8000, prod=True)
```

### Job workers and several processes

An application with durable work installs its `JobQueue`s, and the web process
runs their workers, scheduler and monitor — nothing else to start. A dedicated
fleet is `hyper jobs worker` as a process of its own. Both, the jobs database
(`JOB_ENGINE_DATABASE_URL`) and pool room are in
[Deployment → Running the job engine in production](deployment.md#running-the-job-engine-in-production);
running more than one web or worker process — `PROCESS_COUNT`, shared backends,
shared secrets — is
[Production Scaling → Running several processes](production-scaling.md#running-several-processes).

---

## systemd Service

For anything under `services/`, generate the unit instead of writing one —
`hyper service install <name>` derives every field from the service registry and
handles the dependency, readiness and grouping details below for you. See
[Running the bundled
services](running-services.md#running-a-service-permanently-systemd-units).

For your own app, create `/etc/systemd/system/myapp.service`:

```ini
[Unit]
Description=MyApp HyperDjango Application
After=network.target postgresql.service
Wants=postgresql.service
StartLimitIntervalSec=600
StartLimitBurst=30

[Service]
Type=exec
User=myapp
Group=myapp
WorkingDirectory=/opt/myapp
EnvironmentFile=/etc/myapp/myapp.env
# PostgreSQL readiness gate — After= only orders start JOBS. On Debian/Ubuntu
# postgresql.service is Type=oneshot ExecStart=/bin/true (a meta unit for the
# per-cluster postgresql@N-main.service instances, which are Type=forking), so
# ordering after it says nothing about the server accepting connections. Pair
# this gate with the restart backoff above so a boot-time race retries into
# success instead of hitting the start limit.
ExecStartPre=/usr/bin/env pg_isready --host=localhost --port=5432 --timeout=5
ExecStart=/opt/myapp/.venv/bin/python -m hyperdjango.cli run --host 127.0.0.1 --port 8000 --app app:app --prod
ExecStop=/bin/kill -TERM $MAINPID
# No ExecReload. The native server installs handlers for SIGTERM and SIGINT
# only — there is no SIGHUP reload path — so this unit is RESTART-ONLY. An
# ExecReload=/bin/kill -HUP $MAINPID would report success while doing nothing
# (or killing the process on SIGHUP's default disposition).
KillSignal=SIGTERM
KillMode=mixed
TimeoutStopSec=45
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=myapp

# Security hardening
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/myapp/media /opt/myapp/static
PrivateTmp=true
ProtectKernelTunables=true
ProtectKernelModules=true

[Install]
WantedBy=multi-user.target
```

Secrets belong in the 0600 `EnvironmentFile`, never in `Environment=` lines:
`/etc/systemd/system` is world-readable, and `systemctl show` prints
`Environment=` values to anyone who asks.

```bash
sudo install -d -m 700 /etc/myapp
sudo install -m 600 /dev/null /etc/myapp/myapp.env
# HYPER_SECRET_KEY=..., HYPER_DATABASE_URL=..., HYPER_DEBUG=false
```

The unit name in `After=`/`Wants=` varies by distro — Debian and Ubuntu also
ship per-cluster instances such as `postgresql@18-main.service`. Check what your
host actually has (`systemctl list-unit-files 'postgres*'`) before copying the
line, and drop it entirely when the database is on another host: there is no
local unit to order against, and the `pg_isready` gate carries the dependency.

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable myapp
sudo systemctl start myapp
sudo systemctl status myapp

# Configuration changed? Restart — this unit does not support reload.
sudo systemctl restart myapp

# View logs
sudo journalctl -u myapp -f
```

---

## Docker Deployment

### Dockerfile

The one image recipe is in [Deployment → Docker](deployment.md#docker): built
from the wheel on a glibc ≥ 2.34 base, the free-threaded Python installed by
uv, an unprivileged user, a health check that needs no `curl`, and
`libgssapi-krb5-2` only when the database uses Kerberos.

### docker-compose.yml

```yaml
services:
  db:
    image: postgres:18
    environment:
      POSTGRES_DB: myapp
      POSTGRES_USER: myapp
      POSTGRES_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD}
    volumes:
      # PostgreSQL 18's image keeps its data under /var/lib/postgresql/18/...
      - pgdata:/var/lib/postgresql
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U myapp"]
      interval: 5s
      timeout: 5s
      retries: 5

  app:
    build: .
    ports:
      - "8000:8000"
    environment:
      HYPER_DATABASE_URL: postgres://myapp:${DB_PASSWORD}@db:5432/myapp
      HYPER_SECRET_KEY: ${HYPER_SECRET_KEY:?set HYPER_SECRET_KEY}
      HYPER_DEBUG: "false"
    depends_on:
      setup:
        condition: service_completed_successfully
    restart: always

  # Creates the tables from the models, once, before the app starts.
  setup:
    build: .
    command: ["hyper", "setup", "--app", "app:app"]
    environment:
      HYPER_DATABASE_URL: postgres://myapp:${DB_PASSWORD}@db:5432/myapp
      HYPER_SECRET_KEY: ${HYPER_SECRET_KEY:?set HYPER_SECRET_KEY}
    depends_on:
      db:
        condition: service_healthy

volumes:
  pgdata:
```

```bash
DB_PASSWORD=... HYPER_SECRET_KEY=... docker compose up -d
docker compose logs -f app
```

---

## Reverse Proxy with nginx

In production, HyperDjango should sit behind a reverse proxy. The Zig HTTP server is fast and correct, but a production reverse proxy handles concerns that application servers shouldn't: TLS termination, static file serving with sendfile(2), request buffering against slow clients, connection limits against DDoS, HTTP/2 multiplexing, and access logging at the edge.

### Why a Reverse Proxy

| Concern                  | nginx handles it                          | HyperDjango handles it          |
| ------------------------ | ----------------------------------------- | ------------------------------- |
| TLS/SSL termination      | Yes (OpenSSL, hardware offload)           | No                              |
| HTTP/2 and HTTP/3        | Yes                                       | No (HTTP/1.1 only)              |
| Slow client buffering    | Yes (spools full request before proxying) | No (reads directly from socket) |
| Connection rate limiting | Yes (limit_conn, limit_req)               | Yes (RateLimitMiddleware)       |
| Static file serving      | Yes (sendfile, no copy to userspace)      | Yes (but wastes app threads)    |
| Graceful reload          | Yes (binary upgrade, zero downtime)       | Yes (SIGTERM drain)             |

**Architecture:** Client → nginx (TLS, HTTP/2, static files) → HyperDjango (application logic, DB queries, templates)

### TCP Proxy (localhost)

The simplest setup. nginx connects to HyperDjango on a TCP port:

```nginx
upstream hyperdjango {
    server 127.0.0.1:8000;

    # Keep persistent connections to the backend.
    # The Zig HTTP server handles keepalive natively.
    keepalive 32;
}

server {
    listen 80;
    server_name myapp.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name myapp.com;

    # TLS — Let's Encrypt via certbot
    ssl_certificate     /etc/letsencrypt/live/myapp.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/myapp.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;

    # HSTS — tell browsers to always use HTTPS
    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains; preload" always;

    # Static files — served directly by nginx, never hits Python
    location /static/ {
        alias /opt/myapp/staticfiles/;
        expires 1y;
        add_header Cache-Control "public, immutable";
        access_log off;
    }

    # WebSocket routes — requires HTTP/1.1 upgrade
    location /ws/ {
        proxy_pass http://hyperdjango;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 86400s;  # Keep WS connections alive for 24h
    }

    # Health check for upstream monitoring
    location = /health {
        proxy_pass http://hyperdjango;
        proxy_set_header Host $host;
        access_log off;
    }

    # Application — all other requests
    location / {
        proxy_pass http://hyperdjango;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";  # Enable keepalive to upstream

        # Match HyperDjango's MAX_BODY_SIZE (default 10MB)
        client_max_body_size 10m;

        # Buffer the full response before sending to slow clients.
        # This frees the Zig worker thread immediately.
        proxy_buffering on;
        proxy_buffer_size 4k;
        proxy_buffers 8 8k;
    }
}
```

### Loopback proxy (same host)

When nginx and HyperDjango run on the same machine, bind the server to
`127.0.0.1` so nothing off-host can reach it directly and nginx owns the public
listener:

```bash
uv run hyper start --app app:app --host 127.0.0.1 --port 8000
```

```nginx
upstream hyperdjango {
    server 127.0.0.1:8000;
    keepalive 32;
}

# The rest of the server {} block is identical to the TCP example above.
```

### TLS with Let's Encrypt

```bash
# Install certbot
sudo apt install certbot python3-certbot-nginx

# Issue certificate (nginx must be running)
sudo certbot --nginx -d myapp.com -d www.myapp.com

# Auto-renewal (certbot installs a systemd timer by default)
sudo systemctl status certbot.timer
```

Certbot modifies your nginx config to add `ssl_certificate` and `ssl_certificate_key` directives and sets up automatic renewal.

### Rate Limiting: nginx vs HyperDjango

Use **both layers** — they serve different purposes:

| Layer                                 | Purpose                                    | Key type              | Storage                                     |
| ------------------------------------- | ------------------------------------------ | --------------------- | ------------------------------------------- |
| **nginx** `limit_req`                 | Protect the server from volumetric attacks | IP address            | Shared memory (fast, no DB)                 |
| **HyperDjango** `RateLimitMiddleware` | Per-user/per-tenant business limits        | User ID, API key, org | PostgreSQL UNLOGGED (shared across servers) |

```nginx
# nginx layer: 50 req/sec burst with nodelay (volumetric protection)
limit_req_zone $binary_remote_addr zone=api:10m rate=50r/s;

server {
    location /api/ {
        limit_req zone=api burst=100 nodelay;
        proxy_pass http://hyperdjango;
        # ... proxy headers ...
    }
}
```

```python
# HyperDjango layer: 120 req/min per authenticated user (business logic)
app.use(RateLimitMiddleware(max_requests=120, window_seconds=60))
```

### Full Production Config

See [`services/deployment/nginx.conf`](https://github.com/mattsta/hyperdjango/blob/main/services/deployment/nginx.conf) for a complete, annotated production config combining all of the above.

---

## Pre-Flight Checks

Run `hyper doctor` before deploying to catch configuration issues:

```bash
uv run hyper doctor
```

This runs the full diagnostic check set across every category:

| Category      | Checks                                               |
| ------------- | ---------------------------------------------------- |
| build         | Native extension compiled, Zig version, release mode |
| python        | Python version, free-threading, GIL status           |
| database      | Connection, pool health, prepared statements         |
| perf          | Cache config, thread pool, debug mode off            |
| config        | Settings validation, secret key strength             |
| filesystem    | File permissions, path accessibility                 |
| security      | Secret key set, debug disabled, CORS configured      |
| observability | Telemetry health, request log, websocket admission   |
| orgs          | Organizations schema, quotas, API keys, sessions     |
| billing       | Every registered plan has a recurring price in force |
| messaging     | Every channel plugin imported; every required channel setting set |
| webhooks      | Dead letters, failing endpoints, loosened target checks |
| changefeed    | Change records the hub refused (parked), a stalled backlog |
| outcalls      | Outbound calls dead-lettered within `OUTCALL_DEAD_LETTERS_WINDOW_SECONDS` (re-arm with `hyper outcalls dead-letters retry`), calls stuck queued/sending past `OUTCALL_STUCK_SECONDS`, call kinds whose targets are loosened |
| deadlines     | Deadlines dead-lettered, of every kind (re-arm with `hyper deadlines dead-letters retry`); a due deadline unfired past `DEADLINE_LAG_WARN_SECONDS` (no sweeper, or one behind) |
| jobs          | The job engine: schema, workers, queues, unclaimable work, dead letters, schedules, circuits holding a class, schedules nothing is connected to fire |

`hyper doctor --list` prints every registered check -- category, name and the
question it answers -- read from the registry (`--list --json` adds each
check's full description: what it reads, what its WARN/FAIL means, the remedy).

### CI Integration

```bash
# JSON output for CI pipelines
uv run hyper doctor --json

# Check specific category
uv run hyper doctor --category build
uv run hyper doctor --category security
```

A `--category` name that does not exist is refused with exit code 2 and the
list of the names that do, so a CI step scoped to a misspelt category fails
loudly instead of passing green having run nothing.

`hyper doctor` runs even when the native extension has not been built: the
build category reports that as a FAIL and names the command that builds it,
which is the first thing to run on a fresh checkout. Commands that cannot work
without the extension refuse with exit code 2 and the same instruction.

Example CI step (GitHub Actions):

```yaml
- name: Pre-flight checks
  run: |
    uv run hyper-build   # a source checkout; a wheel install has nothing to build
    uv run hyper doctor --json > doctor-report.json
    if jq -e '.summary.failed > 0' doctor-report.json; then
      echo "Doctor checks failed"
      cat doctor-report.json
      exit 1
    fi
```

---

## Database Setup

### Run Migrations

```bash
uv run hyper migrate
```

### Create Admin User

```bash
uv run hyper createsuperuser
```

### Auth Tables

If using the auth system, ensure tables exist:

```python
from hyperdjango.auth import PermissionChecker
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables

checker = PermissionChecker(app.db)
await checker.ensure_tables()

store = DatabaseSessionStore()
await ensure_session_tables()  # the tables `hyper setup` also creates
```

---

## Static Files

### Collect Static Files

```bash
uv run hyper collectstatic
```

This copies static files from all configured directories into a single output directory with content-hashed filenames for cache busting.

### Production Static Serving

In production, serve static files from a CDN or reverse proxy (nginx), not from the application server:

**nginx:**

```nginx
server {
    listen 80;
    server_name myapp.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name myapp.com;

    ssl_certificate /etc/letsencrypt/live/myapp.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/myapp.com/privkey.pem;

    location /static/ {
        alias /opt/myapp/staticfiles/;
        expires 1y;
        add_header Cache-Control "public, immutable";
    }

    location /ws/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 10m;
    }
}
```

---

## Security Checklist

Before deploying to production, verify:

- [ ] `HYPER_SECRET_KEY` is set to a strong, unique value (256+ bits)
- [ ] `HYPER_DEBUG` is `"false"`
- [ ] Database uses a strong password with limited network access
- [ ] Native extension built ReleaseFast (`uv run hyper-build`, the default; not a `--debug` or `--safe` sibling)
- [ ] HTTPS configured (via reverse proxy or load balancer)
- [ ] CORS origins restricted to your domains
- [ ] Rate limiting enabled
- [ ] Security headers middleware active (HSTS, CSP, X-Frame-Options)
- [ ] CSRF protection enabled for browser-facing endpoints
- [ ] `hyper doctor` passes all checks
- [ ] Session cookies set to `secure=True` and `httponly=True`
- [ ] Database connection uses SSL in production
- [ ] File upload size limited via `max_body_size`
- [ ] Logging configured for production (JSON format, no debug output)

---

## Monitoring

### Health Checks

Register health check endpoints:

`add_health_check(name, check)` is a plain method, not a decorator, and
`mount_health()` installs the two endpoints — the readiness one is what runs
the checks, and startup refuses checks registered without it
(`UnservedHealthCheckError`):

```python
import shutil


def check_disk():
    """Returns True if disk space is sufficient."""
    return shutil.disk_usage("/").free > 1_000_000_000  # 1GB free


app.add_health_check("disk", check_disk)
app.mount_health()
```

The readiness route already checks the database (`database`, a `SELECT 1`)
and every check the platform's subsystems register — job queues, the channel
layer, organizations; the full list, and what to do when each goes false, is
[Deployment → What `/ready` checks](deployment.md#what-ready-checks).

These are accessible at:

- `GET /health` -- Liveness probe (always 200 if server is running)
- `GET /ready` -- Readiness probe (runs all registered health checks)

Pass other paths if your orchestrator expects them:
`app.mount_health("/health/live", "/health/ready")`.

### Performance Dashboard

```python
from hyperdjango.performance import PerformanceMiddleware

app.use(
    PerformanceMiddleware(
        slow_query_threshold_ms=100,
        enabled=True,
        dashboard_path="/debug/performance",
    )
)
```

### Pool Statistics

```python
stats = app.db.pool_stats()  # synchronous
print(stats)  # Pool size, active connections, idle connections, wait queue
```

---

## Migration Notes for Django Users

| Django                                          | HyperDjango                           |
| ----------------------------------------------- | ------------------------------------- |
| `gunicorn myapp.wsgi`                           | `uv run hyper run`                    |
| `python manage.py collectstatic`                | `uv run hyper collectstatic`          |
| `python manage.py migrate`                      | `uv run hyper migrate`                |
| `python manage.py createsuperuser`              | `uv run hyper createsuperuser`        |
| `settings.py` with `DATABASES` dict             | `HYPER_DATABASE_URL` env var          |
| `SECRET_KEY` in settings                        | `HYPER_SECRET_KEY` env var            |
| `ALLOWED_HOSTS` list                            | `HYPER_ALLOWED_HOSTS` comma-separated |
| PostgreSQL UNLOGGED tables for caching/sessions | Built-in                              |
| External task broker for background jobs        | Durable work: `JobQueue` ([Jobs](jobs.md)), rows in PostgreSQL; fire-and-forget side effects: `@app.task` (in memory, lost on restart) |
| `manage.py check --deploy`                      | `uv run hyper doctor`                 |

---

## Production Checklist

A comprehensive checklist of 25 items to verify before every production deployment. Run through each category systematically.

### Critical Security

1. **SECRET_KEY is set and strong.** `HYPER_SECRET_KEY` must be a random value of at least 256 bits (64 hex characters). Load from an environment variable or secrets manager, never commit to source control.

2. **DEBUG is disabled.** `HYPER_DEBUG=false`. Debug mode leaks source code, local variables, settings, and internal paths in error responses.

3. **ALLOWED_HOSTS is restrictive.** `HYPER_ALLOWED_HOSTS` must list only your actual domain names (e.g., `myapp.com,api.myapp.com`). Never use `*` in production.

4. **HTTPS is enforced.** All traffic must go through TLS. Configure your reverse proxy (nginx) to redirect HTTP to HTTPS. Set `HSTS` headers to prevent downgrade attacks.

5. **HSTS is enabled.** Add `Strict-Transport-Security: max-age=31536000; includeSubDomains` via `SecurityHeadersMiddleware(hsts=True)`. Once set, browsers will refuse plain HTTP for the configured duration.

6. **CSRF protection is active.** For browser-facing endpoints that accept POST/PUT/DELETE, ensure CSRF middleware is enabled. API endpoints using API keys or OAuth2 tokens do not need CSRF.

7. **Session cookies are secure.** Configure `SessionAuth` with `cookie_secure=True` (only sent over HTTPS), `cookie_httponly=True` (not accessible to JavaScript), and `cookie_samesite="Lax"` or `"Strict"`.

8. **Admin access is restricted.** HyperAdmin should not be accessible from the public internet. Restrict by IP, require VPN, or at minimum require `is_staff=True` authentication.

9. **CORS origins are explicit.** `CORSMiddleware(origins=["https://myapp.com"])` -- never use `origins=["*"]` in production.

10. **Security headers are configured.** Enable `SecurityHeadersMiddleware` to set `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`, and `Permissions-Policy`.

### Database

11. **Database password is strong and not in source control.** Load from `HYPER_DATABASE_URL` environment variable. The database user should have only the privileges needed by the application.

12. **Database connection uses TLS.** Add `?sslmode=verify-full&sslrootcert=system` for a cloud database whose certificate chains to a public CA, or `?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.crt` for a self-hosted one; `sslmode=require` encrypts without verifying the server. `hyper doctor`'s `database/connection_security` confirms from the server's side. See [Connecting to PostgreSQL → TLS](connecting.md#tls).

13. **Connection pool is tuned.** Set `HYPER_POOL_SIZE` appropriate to your workload and PostgreSQL `max_connections`. The default (auto = THREAD_POOL_SIZE + headroom, so the pool is never smaller than the worker-thread count that pins connections) is a reasonable starting point.

14. **Query timeout is set.** `HYPER_QUERY_TIMEOUT_MS=30000` (30 seconds) prevents runaway queries from holding connections indefinitely.

15. **Database backups are configured and tested.** Use `pg_dump` on a schedule, or your cloud provider's automated backup feature. Test restoring from a backup at least once.

### Application

16. **Native extension is the release build.** The wheel carries ReleaseFast, and `uv run hyper-build` builds it by default from a checkout. The Debug build (`--debug`) includes bounds checking and debug symbols that slow production workloads significantly — `hyperdjango.native.build_mode` reports which one a process loaded, and `hyper doctor --category build` checks it.

17. **Static files are collected.** Run `uv run hyper collectstatic` before deployment. Serve static files from a CDN or reverse proxy with long-lived cache headers (`Cache-Control: public, max-age=31536000, immutable`).

18. **Rate limiting is enabled.** Configure `RateLimitMiddleware` or the rule-based rate limiter to protect against abuse. Set appropriate limits per IP, per user, and per endpoint.

19. **File upload size is limited.** Set `max_body_size` on the app (default 10MB). Match this with your reverse proxy's `client_max_body_size`.

### Logging and Monitoring

20. **Logging is configured for production.** Use JSON-formatted logs (machine-parseable) with appropriate log levels. Disable debug-level logging. Send logs to a centralized log aggregation system.

21. **Error reporting is set up.** Configure an error monitoring service to capture unhandled exceptions with full context. Do not rely on email notifications for error reporting at scale.

22. **Health check endpoints are registered.** Register at least a database health check with `app.add_health_check("database", check_db)` and call `app.mount_health()`. That exposes `/health` for liveness probes and `/ready` for readiness probes; pass explicit paths if your orchestrator expects different ones.

23. **Monitoring and alerting are active.** Monitor response times (p50, p95, p99), error rates, database connection pool utilization, and disk usage. Set alerts for anomalies.

### Operational

24. **Graceful shutdown is configured.** Use `app.run(prod=True)` which handles `SIGTERM`/`SIGINT` gracefully, draining in-flight requests before stopping. In Docker or Kubernetes, ensure the stop grace period is long enough for request draining.

### Running the Checklist

Automate the most important checks with `hyper doctor`:

```bash
# Run all checks
uv run hyper doctor

# Fail the CI pipeline if any check fails
uv run hyper doctor --ci

# Or read the counts out of the JSON report yourself
uv run hyper doctor --json | python gate.py
```

```python
# gate.py
import json
import sys

report = json.load(sys.stdin)
if report["summary"]["failed"] > 0:
    print(f"FAILED: {report['summary']['failed']} checks failed")
    sys.exit(1)
print(f"OK: all {report['summary']['passed']} checks passed")
```

The counts live under `summary` (`passed`, `warned`, `failed`, `skipped`);
there is no top-level `failed`. `hyper doctor --ci` applies the same gate and
exits non-zero itself, including on a security check that is only a warning.

`hyper doctor` covers build verification, Python version, database connectivity, pool health, prepared statements, cache configuration, secret key strength, debug mode, and CORS settings.
