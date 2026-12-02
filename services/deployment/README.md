# Deployment

Production deployment reference with systemd service, nginx reverse proxy, health probes, and environment-based configuration.

## Quick Start

```bash
# 1. Build release binary
uv run hyper-build --install

# 2. Run diagnostics
uv run hyper doctor

# 3. Create tables and seed data
uv run hyper setup --app services.deployment.app:app --seed services.deployment.seed:run

# 4. Install as a systemd service (Linux) — registry-driven, companions
#    and PostgreSQL readiness gate included. --dry-run prints it first.
sudo uv run hyper service install deployment --enable --start

# 5. Verify
curl http://localhost:8000/health
curl http://localhost:8000/ready
```

## Features

- All configuration through settings — environment variables or `.env` (no hardcoded secrets)
- Liveness probe (`/health`) that does not query the database
- Readiness probe (`/ready`) that verifies database connectivity
- Production middleware stack: HSTS (auto-enabled in production), CORS, rate limiting, security headers
- Graceful shutdown with connection draining
- Structured logging
- systemd unit file with security hardening
- nginx reverse proxy config with TLS, caching, and WebSocket support
- logrotate configuration for log management
- Environment template (`env.example`) documenting all variables

## Platform Features Demonstrated

- **Health probes** separated by purpose (liveness vs readiness)
- **SecurityHeadersMiddleware** with HSTS auto-enabled when DEBUG=0
- **RateLimitMiddleware** for production traffic shaping
- **Platform identity** — no service user table and no password column.
  Accounts are `hyper_users` rows the operator provisions (`hyper
  createsuperuser`, or the seed's `ensure_admin_user` / `create_user`); the
  account endpoints are the platform's `mount_account_routes` (login with the
  lockout counted before any password is checked, logout, and a password
  change through `change_password`), with open registration switched off.
- **SessionAuth + TokenEngine** — signed, key-versioned session cookies, keys
  from settings.
- **RBAC + `@guard`** — archiving an item is an operator action:
  `Require.staff()` admits the `staff` role, a plain account gets 403.
- **Typed request bodies** — `POST /api/items/` declares its body as a
  validation model; a bad body is the unified 400 before the handler runs.
- **CursorPagination** for API endpoints
- **hyper service install** for registry-driven systemd units (see
  [docs/running-services.md](../../docs/running-services.md))
- **hyper doctor** for deployment diagnostics

## Configuration

Every value is a setting: a `HYPER_*` environment variable or a line in `.env`
(`env.example` lists them).

```bash
DATABASE_URL=postgres://user:pass@host/dbname
SECRET_KEY=your-production-secret-key
DEBUG=0
CORS_ORIGINS=https://example.com,https://www.example.com
```

## API Endpoints

```
GET  /health                      Liveness probe (no DB query)
GET  /ready                       Readiness probe (verifies DB connection)
GET  /api/items/                  List items (cursor-paginated)
POST /api/items/                  Create item (signed in)
POST /api/items/{id}/archive      Archive item (staff role)
POST /auth/login                  Sign in (session cookie)
POST /auth/logout                 Sign out
POST /auth/password               Change own password (other sessions end)
```

Seeded accounts: `admin` (superuser, `staff` role; password from
`HYPER_ADMIN_PASSWORD`) and `operator` (plain; password from `seed_password`).

## Project Structure

```
deployment/
    app.py              Production-ready application
    seed.py             Sample data seeder
    env.example         Environment variable template
    nginx.conf          nginx reverse proxy configuration
    logrotate.conf      Log rotation configuration
    DEPLOY.md           Detailed deployment guide
```
