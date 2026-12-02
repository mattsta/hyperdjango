# CLI Commands

The `hyper` command-line tool for project management, database operations, and development. All commands are run via `uv run hyper`.

`--json` goes after the verb, on every command: `hyper orgs list --json`,
`hyper idempotency purge --json`, `hyper jobs queues list --json`. Only a verb
that answers in JSON takes it (a verb that does not refuses the flag rather
than ignoring it), and the answer is written by the HTTP API's JSON writer.
An `@command` verb declares it as `hyperdjango.commands.JsonFlag`; the
argparse built-ins declare it with `hyperdjango.cliflags.add_json_flag` on the
leaf parser, never on a group; `tests/test_cli_json_through_the_platform.py`
holds it.

Every other option follows the verb the same way: `hyper orgs audit acme
--actor admin --limit 50 --cursor <next_cursor>`, `hyper idempotency status
--database postgres://...`. Options are declared on the verb that reads them
(a parameter of its `@command`; shared between the argparse built-ins through
parent parsers), so the `orgs` and `idempotency` groups declare none and an
option before the verb is refused (exit 2); the same gate holds it.

A verb that deletes or takes something out of service asks first: `hyper
setup --drop`, `hyper service uninstall`, `hyper idempotency purge`, `hyper
orgs purge-*` / `deactivate` / `suspend` / `schedule-deletion` / `members
remove`, `hyper jobs jobs delete` / `queues purge` / `schedules delete` /
`dead-letters purge`. `-y/--yes` answers for a script; with no terminal and no
`--yes` the verb is refused (exit 2) and nothing changes; `--dry-run`, where a
verb has one, previews. See [Commands](commands.md#destructive-verbs-ask-one-way).

## Commands Overview

Every built-in verb, then every command group; each group's commands are
listed under [Command groups](#command-groups), and `hyper doctor`'s checks
in [the doctor reference](doctor.md).

<!-- BEGIN generated cli commands overview -->
<!-- regenerate: uv run python scripts/gen_cli_reference.py --write -->

| Command | Description |
| ------- | ----------- |
| `hyper new` | Create a new project |
| `hyper run` | Start the dev server |
| `hyper release` | Mint the next release stamp (UTC-ms version, forward-only) |
| `hyper routes` | List all routes |
| `hyper doctor` | Diagnose platform health |
| `hyper createsuperuser` | Create a superuser |
| `hyper makemigrations` | Generate migration from model changes |
| `hyper migrate` | Apply pending migrations |
| `hyper showmigrations` | List migrations with applied status |
| `hyper rollback` | Rollback most recent migration |
| `hyper db verify` | Verify models match live DB schema |
| `hyper db snapshot` | Save current schema snapshot |
| `hyper db doctor` | Diagnose the PostgreSQL environment (connectivity, auth, privileges, extensions, capacity) with exact remediation |
| `hyper db extensions list` | Print the declared extension registry |
| `hyper db extensions ensure` | CREATE EXTENSION IF NOT EXISTS for each declared extension |
| `hyper collectstatic` | Collect static files with content hashes |
| `hyper shell` | Interactive Python shell with auto-imports |
| `hyper dbshell` | Open psql connected to the database |
| `hyper inspectdb` | Generate Model classes from existing DB tables |
| `hyper dumpdata` | Dump model data to JSON fixtures |
| `hyper loaddata` | Load JSON fixtures into database |
| `hyper setup` | Create tables from models and optionally seed data |
| `hyper start` | Start server in background |
| `hyper stop` | Stop running server gracefully |
| `hyper restart` | Restart server (stop + start) |
| `hyper status` | Check if server is running |
| `hyper systemd install` | Generate and install systemd unit |
| `hyper systemd uninstall` | Remove systemd unit |
| `hyper systemd status` | Show service status |
| `hyper benchmark` | Run EXPLAIN ANALYZE performance benchmarks |
| `hyper bench-scale` | Thread scale-out measurement: run, compare, ledger (source checkout) |
| `hyper profile attach` | Sample every thread of a running process |
| `hyper profile replay` | Convert a --format binary capture to another format |
| `hyper service list` | Table of every bundled service |
| `hyper service info` | Everything needed to run one service, manual commands included |
| `hyper service run` | Set up, seed and serve a service (and its companions) |
| `hyper service stop` | Stop a service and its companions |
| `hyper service install` | Install systemd units for a service (and its companions) |
| `hyper service uninstall` | Remove the systemd units `service install` created |
| `hyper version` | Show version |
| `hyper jobs` | The job engine: durable jobs on PostgreSQL, operated from here, and the processes that run them ([its commands](#commands-jobs)) |
| `hyper orgs` | Organizations without the admin site: every change goes through OrgService and is recorded against --actor ([its commands](#commands-orgs)) |
| `hyper idempotency` | The Idempotency-Key store ([its commands](#commands-idempotency)) |
| `hyper messaging` | Message deliveries the platform gave up on ([its commands](#commands-messaging)) |
| `hyper outcalls` | Outbound calls the platform gave up on ([its commands](#commands-outcalls)) |
| `hyper changefeed` | Change-feed records the hub refused ([its commands](#commands-changefeed)) |
| `hyper deadlines` | Deadlines whose handler failed for good ([its commands](#commands-deadlines)) |
| `hyper webhooks` | Webhook deliveries ([its commands](#commands-webhooks)) |

<!-- END generated cli commands overview -->

---

## hyper service

Runs the services bundled in `services/` — from a clean clone to a serving
process in one command. Every machine-readable fact about a service (app path,
seed, port, required secrets, companions) lives in
`hyperdjango/services_registry.py`, the single source of truth the CLI and the
e2e suite both read.

```bash
uv run hyper service list                  # every service: port, needs, what it demonstrates
uv run hyper service info hypersecret      # full detail + the equivalent manual commands
uv run hyper service run hypernews         # set up, seed and serve
uv run hyper service run hypersecret       # starts its companion (hypermanager) first
uv run hyper service run pyjobby           # the job platform: front + worker, scheduler, monitor
uv run hyper service stop hypersecret      # stops the service and its companions
uv run hyper service install hypersecret --dry-run   # print the systemd units, change nothing
sudo uv run hyper service install hypersecret --enable --start
sudo uv run hyper service uninstall hypersecret      # remove the units it created
```

### hyper service run

```bash
uv run hyper service run <name> [--port N] [--no-seed] [--fresh]
```

| Option      | Description                                           |
| ----------- | ----------------------------------------------------- |
| `--port N`  | Override the service's registry port                  |
| `--no-seed` | Create tables but skip seed data                      |
| `--fresh`   | Drop and recreate tables before seeding (DESTRUCTIVE) |

In order, `run`:

1. **Verifies the native extension** and, if missing, prints the exact build
   command. It never builds silently.
2. **Resolves a per-service database** — `hyper_service_<name>`, derived from
   your ambient `DATABASE_URL` — so running one service never drops another's
   tables. A missing database is provisioned by `hyper setup`'s existing
   auto-creation.
3. **Resolves secrets.** Services with `require_setting(..., min_length=32)`
   gates get stable random values generated on first run and persisted to
   `services/<name>/.env.local` (gitignored, mode 0600), so the seed process
   and the server process sign with identical keys. Credentials that only a
   human can supply (`EMBEDDINGS_API_KEY`) are reported, never invented.
4. **Runs `hyper setup`** (plus the seed unless `--no-seed`).
5. **Starts companions first**, wiring each dependent with the companion's
   live URL and the identity token its seed minted, then starts the service —
   printing every URL worth opening and the demo credentials.
6. **Starts the processes a service declares** beside its app (PyJobby: its
   worker fleet, scheduler and monitor), once the app is ready, each in a
   process group of its own with the service's environment and its own log
   (`.hyper/run/service.<name>.<process>.log`).
   `hyper service install` writes each one a unit of its own
   (`hyperdjango-<service>-<process>.service`, `PartOf=` the app's).
7. **Supervises.** Ctrl-C (or SIGTERM), a `hyper service stop` from another
   terminal, or any supervised process dying tears the whole set down cleanly.

Ports live in the **8600-8699** block, deliberately disjoint from the e2e
suite's reserved test ports (18100-19260) so serving a service never collides
with a test run.

### First-run example

```bash
$ uv run hyper service run hypersecret
  native extension present
  hypermanager: generated HYPER_SECRET_KEY, HYPER_ADMIN_SECRET -> services/hypermanager/.env.local
  hypersecret:  generated HYPER_SECRET_KEY, HYPER_ADMIN_SECRET -> services/hypersecret/.env.local
  PostgreSQL reachable
── hypermanager ─────────────────
  database ready (hyper_service_hypermanager)
  hypermanager is serving
── hypersecret ─────────────────
  database ready (hyper_service_hypersecret)
  hypersecret is serving

  hypermanager  (companion)  http://127.0.0.1:8611
      http://127.0.0.1:8611/admin/           HyperAdmin panel
  hypersecret   (main app)   http://127.0.0.1:8613
      http://127.0.0.1:8613/docs             Swagger UI

  Press Ctrl-C to stop everything.
```

### hyper service install / uninstall

```bash
uv run hyper service install <name> [--enable] [--start] [--user] [--dry-run]
                                    [--port N] [--host H] [--run-as USER] [--no-setup]
                                    [--no-seed]
uv run hyper service uninstall <name> [--user] [--dry-run]
```

| Option          | Description                                                                   |
| --------------- | ----------------------------------------------------------------------------- |
| `--enable`      | Enable the units so they start at boot                                        |
| `--start`       | Start them immediately                                                        |
| `--user`        | Install `systemctl --user` units under `~/.config/systemd/user` (no root)     |
| `--dry-run`     | Print the unit files (secrets redacted) and systemctl commands; write nothing |
| `--port N`      | Override the registry port for the named service                              |
| `--host H`      | Bind address baked into `ExecStart` (default `127.0.0.1`)                     |
| `--run-as USER` | Account the unit runs as (default: the user who invoked `sudo`)               |
| `--no-setup`    | Skip `hyper setup` (+ seed); assume the database is already prepared          |
| `--no-seed`     | Run `hyper setup` for the tables only, without the demo seed (production)     |

An install never drops anything: its `hyper setup` runs without `--drop`, so a
second replica installed against a shared database keeps the data there.

Everything in the unit is derived from the registry, and the `EnvironmentFile`
reuses the service's already-persisted `.env.local` secrets so seeded tokens
keep verifying. Companions get their own units, ordered first and bound to the
parent's lifecycle; database-backed units get a `pg_isready` `ExecStartPre` gate
and restart backoff; all units join `hyperdjango.target`. These units are
**restart-only** — the server has no SIGHUP reload path, so no `ExecReload` is
emitted. Full reference:
[Running the bundled services](running-services.md#running-a-service-permanently-systemd-units).

---

## hyper new

Create a new project with scaffolded files and configuration.

```bash
uv run hyper new myproject              # minimal project
uv run hyper new myproject --with-db    # + database configuration
uv run hyper new myproject --with-auth  # + authentication
uv run hyper new myproject --with-admin # + admin interface
uv run hyper new myproject --full       # all of the above
```

### Options

| Flag           | Description                                                         |
| -------------- | ------------------------------------------------------------------- |
| `--with-db`    | Add database configuration, `models.py`, and migration setup        |
| `--with-auth`  | Add authentication (login/logout views, User model, session config) |
| `--with-admin` | Add HyperAdmin interface with auto-CRUD                             |
| `--full`       | Enable all flags: `--with-db --with-auth --with-admin`              |

### Generated file structure

**Minimal (`hyper new myproject`):**

```
myproject/
├── app.py              # Application entry point, HyperApp(views=, templates=, static=)
├── views/
│   └── index.py        # File-based route module
├── templates/          # HTML templates (empty)
├── static/             # Static files (empty)
├── pyproject.toml      # Python project config with the hyperdjango dependency
├── .python-version     # 3.15t
├── Makefile            # run / setup / test targets
├── .gitignore
└── README.md
```

**With database (`--with-db`):**

```
myproject/
├── app.py
├── models.py           # Example model with TimestampMixin
├── views/
│   └── index.py
├── templates/
├── static/
├── .env.example        # DATABASE_URL and the other environment variables
├── pyproject.toml
├── .python-version
├── Makefile
├── .gitignore
└── README.md
```

**With auth (`--with-auth`, implies `--with-db`):**

```
myproject/
├── app.py              # SessionAuth + DatabaseSessionStore wired
├── models.py
├── views/
│   └── index.py
├── templates/
│   └── login.html      # Login form template
├── static/
├── .env.example
├── pyproject.toml
├── .python-version
├── Makefile
├── .gitignore
└── README.md
```

**Full (`--full`, adds HyperAdmin):** the same tree as `--with-auth`; the
difference is in `app.py`, which also registers the admin.

There is no `migrations/` directory and no `templates/base.html`: migrations are
created by `hyper makemigrations` when you first need them, and the scaffold
ships no base template.

### Generated app.py (--full)

```python
from hyperdjango import HyperApp, Response
from hyperdjango.database import Database
from hyperdjango.auth import SessionAuth
from hyperdjango.conf import get_setting
from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.admin import HyperAdmin

app = HyperApp(
    title="myproject",
    views="views",
    templates="templates",
    static="static",
    debug=True,
)

# Auth setup — db= installs the RBAC checker so @require_permission works
session_store = DatabaseSessionStore()
auth = SessionAuth.from_settings(store=session_store, db=app.db)
app.use(auth)

# Admin setup
admin = HyperAdmin(app, prefix="/admin")
admin.register_auth_models()

# Health checks
app.mount_health()


@app.get("/")
async def index(request):
    return Response.json({"message": "Welcome to myproject!"})


@app.get("/login")
async def login_page(request):
    return Response.html("<h1>Login</h1>")


if __name__ == "__main__":
    app.run()
```

The database connection is not configured in code: the framework resolves it
from `DATABASE_URL` / `HYPER_DATABASE_URL` / the libpq `PG*` variables, which is
what `.env.example` documents.

---

## hyper run

Start the development server using the native Zig HTTP server.

```bash
uv run hyper run                    # default: 127.0.0.1:8000
uv run hyper run --port 3000        # custom port
uv run hyper run --host 0.0.0.0     # accept connections from other hosts
uv run hyper run --prod             # production mode
```

### Options

| Flag     | Default     | Description                                                            |
| -------- | ----------- | ---------------------------------------------------------------------- |
| `--host` | `127.0.0.1` | Bind address. Use `0.0.0.0` to accept off-host connections             |
| `--port` | `8000`      | Port number                                                            |
| `--prod` | off         | Production mode: validates config, disables debug, requires SECRET_KEY |
| `--app`  | `app:app`   | App import path (`module:variable`)                                    |

An unset `--host`/`--port` falls through to the `HOST`/`PORT` settings
(`HYPER_HOST`, `HYPER_PORT`, or Django settings); the `127.0.0.1:8000` literal
is the last fallback, applied by `app.run()`.

### Development mode (default)

- Hot reload enabled: file changes trigger automatic restart via native kqueue/inotify watcher
- Debug error pages with tracebacks
- Verbose logging to stdout

### Production mode (`--prod`)

Production mode performs configuration validation before starting:

- **SECRET_KEY required:** Refuses to start without a configured secret key
- **Debug disabled:** No tracebacks in error responses
- **Hot reload disabled:** No file watching overhead
- **Optimized logging:** Structured JSON logs instead of human-readable

```bash
SECRET_KEY=your-secret-here uv run hyper run --prod --port 8080
```

---

## hyper start

Start the server as a background daemon. Writes a PID file and redirects output to a log file.

```bash
hyper start --app app:app --port 8000 --prod
```

### Options

| Flag     | Default     | Description     |
| -------- | ----------- | --------------- |
| `--host` | `127.0.0.1` | Bind address    |
| `--port` | `8000`      | Port number     |
| `--app`  | `app:app`   | App import path |
| `--prod` | off         | Production mode |

Keeps the PID file and the output log in `RUNTIME_DIR` (default `.hyper/run/`): `<port>.pid` and `<port>.log`. `hyper stop`, `status` and `restart` find the server through that PID file, and remove one whose process is gone. A server started any other way (systemd, a test harness, a foreground `hyper run`) writes no file where it runs.

---

## hyper stop

Gracefully stop a running server. Sends SIGTERM, waits for the drain timeout, then SIGKILL as fallback.

```bash
hyper stop --port 8000
hyper stop --port 8000 --timeout-seconds 60    # Wait longer for drain
```

### Options

| Flag        | Default | Description                    |
| ----------- | ------- | ------------------------------ |
| `--port`    | `8000`  | Port of the server to stop     |
| `--timeout-seconds` | `30`    | Seconds to wait before SIGKILL |

---

## hyper restart

Stop and restart the server.

```bash
hyper restart --app app:app --port 8000 --prod
```

Inherits all options from `hyper start` plus `--timeout-seconds` from `hyper stop`.

---

## hyper status

Check if a server is running on the given port.

```bash
hyper status --port 8000
```

Reads the PID file and verifies the process is alive. Cleans up stale PID files.

---

## hyper systemd

Manage systemd service integration for production deployments.

### hyper systemd install

Generate and install a systemd unit file with production-grade defaults. The
unit comes from the same generator as `hyper service install` (same hardening,
detected PostgreSQL ordering, `pg_isready` gate); the 0600 secrets file is
written by `hyperdjango.envfile`, so systemd reads every value back exactly.

```bash
# As root: install and optionally enable
sudo hyper systemd install --app app:app --port 8000 --enable

# Without root: generates unit file in current directory
hyper systemd install --app app:app --port 8000
```

| Flag       | Default      | Description                  |
| ---------- | ------------ | ---------------------------- |
| `--host`   | `0.0.0.0`    | Bind address                 |
| `--port`   | `8000`       | Port number                  |
| `--app`    | `app:app`    | App import path              |
| `--name`   | dir name     | Service name                 |
| `--user`   | current user | Run-as user                  |
| `--enable` | off          | Enable and start immediately |

### hyper systemd uninstall

Stop, disable, and remove the systemd unit file.

```bash
sudo hyper systemd uninstall
```

### hyper systemd status

Show the current service status via `systemctl status`.

```bash
hyper systemd status
```

---

## hyper setup

Create database tables from app models. Introspects all `Model` subclasses loaded by the app, generates `CREATE TABLE IF NOT EXISTS` SQL for each, and executes it. Tables are created referenced-first (`hyperdjango.graphorder`, the platform's one graph order) so foreign key dependencies are satisfied.

```bash
uv run hyper setup --app myapp.app:app                    # create tables
uv run hyper setup --app myapp.app:app --seed seed:run     # create + seed
uv run hyper setup --app myapp.app:app --drop              # drop and recreate (DESTRUCTIVE)
uv run hyper setup --app services.rest_api.app:app         # dotted module paths work
```

### Options

| Flag         | Description                                                       |
| ------------ | ----------------------------------------------------------------- |
| `--app`      | App import path (`module:attribute`). Required.                   |
| `--database` | Override database URL (default: reads from app's `database_url`)  |
| `--seed`     | Seed function import path (`module:function`; a bare `module` calls `run`), read by `hyperdjango.appload` like `--app` and loaded before any table is touched -- a path naming no function exits 2 naming it. Runs after tables. |
| `--drop`     | Drop all tables before recreating. **DESTRUCTIVE.**               |

### How it works

1. **Imports the app module** — this registers all `Model` subclasses in the model registry
2. **Reads the database URL** from the app or `--database` flag
3. **Sorts models by FK dependencies** with `hyperdjango.graphorder` (referenced tables first; a self-reference orders nothing)
4. **Generates SQL** for each model: column types, PRIMARY KEY, UNIQUE, DEFAULT, FOREIGN KEY REFERENCES
5. **Handles special Meta options**: `Meta.unlogged = True` generates `CREATE UNLOGGED TABLE`, `Meta.storage` adds `WITH (fillfactor = ..., ...)`, `Meta.comment` / `Field(description=)` become `COMMENT ON`, composite primary keys generate table-level `PRIMARY KEY (col_a, col_b)` constraints
6. **Creates vector indexes** with optional `WITH (...)` tuning parameters from `VectorField(index_params=...)`
7. **Executes** DDL in dependency order, in three phases (`hyperdjango.migrations.provision_tables`): every table that does not exist is created whole, with its indexes and triggers; then every table that already existed is repaired to its model (declared renames run, missing columns added, what only an operator can decide refused by name — see [Upgrading a database an older release created](migrations.md#upgrading-a-database-an-older-release-created)); and only then are those tables' own indexes, triggers and comments asked for. An index over a column a later release added therefore never runs before the column exists, and a re-run on a current schema runs no DDL. The `ensure_*` provisioning helpers (RBAC, organizations, tenancy, sessions, metering, pricing, rate limits) go through the same function
8. **Creates `Meta.functions`, then `Meta.triggers`, then `Meta.views`**, once every table exists, each changed only where it is not as declared (see [Models](models.md#metafunctions-and-metaviews-sql-functions-and-views-from-models))
9. **Runs the seed** (`--seed`) under `hyperdjango.provisioning`: a seed that opens the application's lifespan starts what the server starts, except the job fleet's scheduler, monitor and idle jobs -- the serving processes fire the deployment's schedules and run its periodic work, never a setup run (see [Jobs](jobs.md#what-the-workers-run-beside-the-jobs))

Setups of one schema run one at a time: each holds the schema's setup lock (a transaction-level
advisory lock in a transaction of its own, on a connection of its own) while it runs, and a second waits up to `SETUP_LOCK_WAIT_SECONDS`
(600 s) and then finds the work done, or is refused naming the session holding the lock. The
tables are still created and repaired in their own short transactions, so a live database's
writers wait on one table at a time.

Steps 3 to 8 are one function, `hyperdjango.schema_setup.setup_schema(models, db=db, drop=False)`.
Call it to build a schema in-process (a service installing its own schema, a test building one to
test against) and the result is the schema `hyper setup` builds. It raises `SchemaSetupFailed`
naming every table PostgreSQL refused, after attempting the rest.

### Field type mapping

| Python type | PostgreSQL type                   |
| ----------- | --------------------------------- |
| `int`       | `INTEGER` (or `SERIAL` if `auto`) |
| `str`       | `TEXT` (or `VARCHAR(n)`)          |
| `float`     | `DOUBLE PRECISION`                |
| `bool`      | `BOOLEAN`                         |
| `datetime`  | `TIMESTAMPTZ`                     |
| `bytes`     | `BYTEA`                           |

### Default values

`Field(default=...)` values are translated to SQL `DEFAULT` clauses:

| Python default   | SQL DEFAULT          |
| ---------------- | -------------------- |
| `True` / `False` | `DEFAULT TRUE/FALSE` |
| `0`, `42`        | `DEFAULT 0`, `42`    |
| `"hello"`        | `DEFAULT 'hello'`    |
| `"now()"`        | `DEFAULT NOW()`      |
| `""`             | `DEFAULT ''`         |

### Example

```python
# models.py
from datetime import datetime
from hyperdjango.models import Field, Model


class User(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(unique=True)
    email: str = Field()
    is_active: bool = Field(default=True)
    created_at: datetime = Field(default="now()")
```

```bash
$ uv run hyper setup --app myapp:app
Found 1 model(s): User
  users ✓
1 table(s) created.
Setup complete!
```

Generated SQL:

```sql
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE,
    email VARCHAR(255),
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
```

---

## hyper routes

List all registered routes with their HTTP methods and handler names.

```bash
uv run hyper routes
```

### Output format

```
METHOD  PATTERN              NAME            VIEW
-------------------------------------------------------------------
GET     /                    index           views.index.index
GET     /articles/           article_list    views.articles.list
GET     /articles/{id:int}/  article_detail  views.articles.detail
POST    /articles/           article_create  views.articles.create
DELETE  /articles/{id:int}/  article_delete  views.articles.delete
GET     /health              -               hyperdjango.app.HyperApp.mount_health.<locals>.liveness
WS      /ws/chat             chat            views.ws.chat_handler
```

Every listing a `hyper` command prints (`routes`, `service list`, `orgs`,
`jobs`, the dead-letter verbs) is drawn by one renderer,
`hyperdjango.termout.print_table`: each column as wide as its widest cell,
nothing cut while the row fits, and a row too wide for the terminal budget
gives width back from its widest column first, never below a header.

The output includes:

- **METHOD**: HTTP method (GET, POST, PUT, DELETE, PATCH) or WS for WebSocket
- **PATTERN**: URL pattern with parameter types shown (e.g., `{id:int}`, `{slug:str}`)
- **NAME**: the route name used by `reverse()`, or `-` when the route is unnamed
- **VIEW**: the resolved import path of the handler (`module.qualname`)

The listing is written to stdout and every diagnostic to stderr, so
`hyper routes --format json | jq` and `hyper routes > routes.txt` get the routes
and nothing else.

### Options

```bash
uv run hyper routes --format json        # machine-readable: [{method, pattern, name, view}]
uv run hyper routes --format stacked     # one route per block, with the view path
uv run hyper routes --prefix /api        # only routes whose pattern starts with /api
uv run hyper routes --unsorted           # preserve registration order (default: sorted by pattern)
```

`--format` accepts `tabular` (default), `stacked`, or `json`.

---

## hyper makemigrations

Detect model changes by comparing the registered model definitions against the
live database schema, and write the difference as a numbered SQL migration file.

```bash
uv run hyper makemigrations --app app:app
uv run hyper makemigrations --app app:app --name add_user_email  # custom migration name
uv run hyper makemigrations --app app:app --dry-run              # preview without writing
```

### Options

| Flag             | Description                                                      |
| ---------------- | ---------------------------------------------------------------- |
| `--name`         | Name for the migration file (default `auto`)                     |
| `--app PATH`     | App import path, loaded so the models are registered             |
| `--database URL` | Database URL (falls back to `DATABASE_URL`)                      |
| `--dry-run`      | Print the operations and their SQL without writing any files     |
| `--dir PATH`     | Migrations directory (default `migrations`)                      |

### How it works

1. Introspects the live database schema from the PostgreSQL catalogs
2. Reads every registered Model class and its fields
3. Diffs the two: new and dropped tables and columns, declared renames, type,
   nullability and default changes, indexes, constraints, foreign keys
4. Prints a deployment-safety warning for each operation that locks or
   rewrites a table, then writes the next numbered file in `migrations/`

A difference only an operator can decide is refused with `MigrationRefused`,
naming each table and column, and no file is written (exit status 1).
The [migrations guide](migrations-guide.md) walks through the whole workflow.

### Generated migration file

A migration is SQL, not Python: `makemigrations` writes the statements the
operations produce, with the reverse of each one under `-- DOWN`, so a migration
can be read, edited and applied by `psql` as well as by `hyper migrate`.

```sql
-- migrations/0002_add_user_email_20260214_120355.sql
-- Migration 0002: add_user_email
-- Generated at 2026-02-14 12:03:55
-- Operations: 1

-- UP
-- Add column users.email (varchar(254))
ALTER TABLE "users" ADD COLUMN "email" varchar(254) NOT NULL;

-- DOWN
-- Reverse: Add column users.email (varchar(254))
ALTER TABLE "users" DROP COLUMN IF EXISTS "email";
```

### Dry run output

```bash
uv run hyper makemigrations --app app:app --dry-run
```

```
Operations (1):
  - Add column users.email (varchar(254))

-- SQL Preview (dry run) --
  ALTER TABLE "users" ADD COLUMN "email" varchar(254) NOT NULL;
```

---

## hyper migrate

Apply pending migrations to the database. `migrate` only moves forward; going
backwards is `hyper rollback`, a separate command with its own `--target`.

```bash
uv run hyper migrate                           # apply all pending
uv run hyper migrate --dry-run                 # print the SQL, apply nothing
uv run hyper migrate --fake 0004_add_categories  # record one as applied
```

### Options

| Flag             | Description                                                  |
| ---------------- | ------------------------------------------------------------ |
| `--database URL` | Database URL (falls back to `DATABASE_URL`)                  |
| `--app PATH`     | App import path, loaded so the models are registered         |
| `--fake NAME`    | Record that one named migration as applied, executing no SQL |
| `--dry-run`      | Print the SQL that would run without applying it             |
| `--dir PATH`     | Migrations directory (default `migrations`)                  |

### Apply all pending

```bash
uv run hyper migrate
```

```
  Applied: 0001_initial
  Applied: 0002_add_user_email
  Applied: 0003_add_articles
3 migration(s) applied.
```

With nothing pending the command prints `No pending migrations.`

### Fake one migration

Useful when you have applied a schema change by hand and need the tracking
table to agree. `--fake` takes the migration name, not a bare flag:

```bash
uv run hyper migrate --fake 0004_add_categories
```

```
Marked 0004_add_categories as applied (fake).
```

---

## hyper rollback

Roll back applied migrations, most recent first.

```bash
uv run hyper rollback                # roll back the most recent migration
uv run hyper rollback --target 0003  # roll back down to (excluding) 0003
```

### Options

| Flag             | Description                                      |
| ---------------- | ------------------------------------------------ |
| `--database URL` | Database URL (falls back to `DATABASE_URL`)      |
| `--target NAME`  | Roll back every migration applied after this one |
| `--dir PATH`     | Migrations directory (default `migrations`)      |

```
  Rolled back: 0005_add_tags
  Rolled back: 0004_add_categories
2 migration(s) rolled back.
```

With nothing applied the command prints `Nothing to rollback.`

---

## hyper showmigrations

List every migration on disk with its applied status.

```bash
uv run hyper showmigrations
```

```
  [X] 0001_initial
  [X] 0002_add_user_email
  [ ] 0003_add_articles
```

### Options

| Flag             | Description                                 |
| ---------------- | ------------------------------------------- |
| `--database URL` | Database URL (falls back to `DATABASE_URL`) |
| `--dir PATH`     | Migrations directory (default `migrations`) |

---

## hyper createsuperuser

Create an admin user interactively. Prompts for username, email, and password.

```bash
uv run hyper createsuperuser
```

### Interactive prompts

```
Username: admin
Email: admin@example.com
Password: ********
Password (confirm): ********
Superuser 'admin' created successfully.
```

### Validation

- **Username**: Required, must be unique
- **Email**: Required, must be a valid email format, must be unique
- **Password**: Required, minimum 8 characters, checked against password validators (no common passwords, not too similar to username)
- **Confirm password**: Must match

If validation fails, the prompt repeats with an error message:

```
Username: admin
Email: admin@example.com
Password: ********
Password (confirm): ********
Error: This password is too common. Please choose a different password.
Password: ********
Password (confirm): ********
Superuser 'admin' created successfully.
```

The password is hashed with argon2id before storage. The user is created with `is_superuser=True` and `is_staff=True`.

---

## hyper collectstatic

Collect static files from all registered static directories into a single `STATIC_ROOT` directory for production serving.

```bash
uv run hyper collectstatic                    # collect to STATIC_ROOT
uv run hyper collectstatic --dry-run          # preview without copying
uv run hyper collectstatic --clear            # clear destination first
```

### Options

| Flag        | Description                                         |
| ----------- | --------------------------------------------------- |
| `--dry-run` | Show which files would be collected without copying |
| `--clear`   | Delete everything in STATIC_ROOT before collecting  |

### Content-hash manifesting

Collected files are renamed with a content hash for cache busting:

```
static/
├── style.css          → staticfiles/style.abc123def.css
├── app.js             → staticfiles/app.789xyz456.js
└── images/logo.png    → staticfiles/images/logo.fa3b2c1d.png
```

A `staticfiles.json` manifest is generated that maps original names to hashed
names. The `static()` template global reads that manifest (it is
`hyperdjango.staticfiles.get_static_url` under its template name); `static_url()`
is the development helper that appends a `?v=<hash>` query instead:

```html
<link rel="stylesheet" href="{{ static('style.css') }}" />
<!-- Renders: <link rel="stylesheet" href="/static/style.abc123def.css"> -->
```

### CSS url() rewriting

CSS files have their `url()` references rewritten to point to the hashed filenames:

```css
/* Before */
background: url(../images/logo.png);

/* After */
background: url(../images/logo.fa3b2c1d.png);
```

### Dry run output

```bash
uv run hyper collectstatic --dry-run
```

```
Would collect:
  static/style.css → staticfiles/style.abc123def.css
  static/app.js → staticfiles/app.789xyz456.js
  static/images/logo.png → staticfiles/images/logo.fa3b2c1d.png

3 files would be collected (dry-run mode, no files copied).
```

---

## hyper shell

Interactive Python shell with the app context pre-loaded. Uses the standard Python REPL.

```bash
uv run hyper shell
```

### Pre-loaded namespace

When the shell starts, these are already imported and available:

| Name          | Description                                                     |
| ------------- | --------------------------------------------------------------- |
| `app`         | The HyperApp instance                                           |
| `db`          | Database connection object                                      |
| All models    | Every registered Model class (e.g., `User`, `Article`, `Order`) |
| `asyncio`     | The asyncio module                                              |
| `asyncio.run` | For running async operations                                    |

### Example session

```pycon
>>> User
<class 'models.User'>
>>> asyncio.run(User.objects.count())
42
>>> asyncio.run(User.objects.filter(active=True).all())
[User(id=1, name='Alice'), User(id=2, name='Bob'), ...]
>>> user = asyncio.run(User.objects.get(id=1))
>>> user.name
'Alice'
>>> user.name = "Alice Smith"
>>> asyncio.run(user.save())
>>> asyncio.run(db.query("SELECT version()"))
[('PostgreSQL 16.13 ...',)]
```

### Running async code

Since the shell is a standard synchronous REPL, use `asyncio.run()` to execute async operations:

```pycon
>>> import asyncio
>>> asyncio.run(Article.objects.filter(title__contains="Python").all())
[Article(id=5, title='Python Tips'), Article(id=12, title='Advanced Python')]
```

---

## hyper dbshell

Open an interactive PostgreSQL shell (`psql`) connected to the project's database.

```bash
uv run hyper dbshell
```

The command reads database connection settings from the app configuration and launches `psql` with the correct host, port, database, and user.

### Options

| Flag             | Description                                 |
| ---------------- | ------------------------------------------- |
| `--database URL` | Database URL (falls back to `DATABASE_URL`) |

`dbshell` takes no other arguments and forwards nothing to `psql`: the argv it
builds comes from the database URL alone. To run one statement
non-interactively, call `psql` directly, or go through the ORM with
`hyper shell -c` (which `exec`s the string at module level, so wrap async calls
in `asyncio.run`):

```bash
uv run hyper shell -c "print(asyncio.run(db.query_val('SELECT count(*) FROM users')))"
```

### Example session

```
psql (16.13)
Type "help" for help.

myproject=> \dt
              List of relations
 Schema |      Name      | Type  | Owner
--------+----------------+-------+-------
 public | articles       | table | postgres
 public | users          | table | postgres
 public | migrations     | table | postgres
(3 rows)

myproject=> SELECT id, name, email FROM users LIMIT 5;
 id |  name  |      email
----+--------+-----------------
  1 | Alice  | alice@example.com
  2 | Bob    | bob@example.com
(2 rows)
```

---

## hyper inspectdb

Generate HyperDjango model code from existing database tables. Useful for integrating with legacy databases or bootstrapping models from an existing schema.

```bash
uv run hyper inspectdb                   # all tables
uv run hyper inspectdb --table users     # specific table
```

### Options

| Flag           | Description                              |
| -------------- | ---------------------------------------- |
| `--table NAME` | Generate model for a specific table only |

### Output

The command prints Python model code to stdout. Redirect to a file to save:

```bash
uv run hyper inspectdb > models.py
uv run hyper inspectdb --table users >> models.py
```

### Example output

```python
class User(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    email: str = Field(unique=True)
    is_active: bool = Field(default=True)
    created_at: datetime | None = Field(default=None)
```

### PostgreSQL type mapping

The command maps PostgreSQL column types to Python types:

| PostgreSQL Type            | Python Type         | Field Options                    |
| -------------------------- | ------------------- | -------------------------------- |
| `integer`, `serial`        | `int`               | `auto=True` for serial           |
| `bigint`, `bigserial`      | `int`               | `auto=True` for bigserial        |
| `smallint`                 | `int`               |                                  |
| `text`                     | `str`               |                                  |
| `varchar(N)`               | `str`               | `max_length=N`                   |
| `char(N)`                  | `str`               | `max_length=N`                   |
| `boolean`                  | `bool`              |                                  |
| `real`, `double precision` | `float`             |                                  |
| `numeric(P,S)`             | `Decimal`           | `max_digits=P, decimal_places=S` |
| `timestamp`, `timestamptz` | `datetime`          |                                  |
| `date`                     | `date`              |                                  |
| `time`, `timetz`           | `time`              |                                  |
| `uuid`                     | `UUID`              |                                  |
| `jsonb`, `json`            | `dict[str, object]` |                                  |
| `bytea`                    | `bytes`             |                                  |
| `inet`, `cidr`             | `str`               |                                  |

### Introspection capabilities

The `inspectdb` command detects:

- **Primary keys**: Columns in the primary key constraint get `primary_key=True`
- **Auto-increment**: Serial/bigserial columns get `auto=True`
- **Foreign keys**: Detected and annotated as comments (e.g., `# FK -> users.id`)
- **Unique constraints**: Single-column unique constraints get `unique=True`
- **Nullable**: Nullable columns use `Type | None` and `default=None`
- **Default values**: Server defaults are mapped to Python values where possible
- **Table naming**: Table name `user_profiles` generates class name `UserProfile`

### Foreign key detection

```python
class Order(Model):
    class Meta:
        table = "orders"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field()  # FK -> users.id
    product_id: int = Field()  # FK -> products.id
    quantity: int = Field()
    total: int = Field()
    created_at: datetime | None = Field(default=None)
```

---

## hyper doctor

Diagnose build, Python, database, performance, configuration, filesystem,
security, observability, deadline and (with the job engine) jobs readiness.
Each category holds named checks that report PASS, WARN, FAIL or SKIP; every
registered check carries a docstring -- the question it answers, what a WARN
or FAIL means -- which `hyper doctor --list` prints.

```bash
# Full diagnostic
hyper doctor

# One category
hyper doctor --category security

# Skip everything that needs a database
hyper doctor --no-db

# Machine-readable, and CI-friendly (exit 1 on any failure)
hyper doctor --json
hyper doctor --ci

# Import the application first, so security/site_secrets grades its site
# config's SecretField values (placeholder, committed default, too short)
hyper doctor --app services.hypersecret.app:app --category security

# Set a plugin's declared option for this run (repeatable)
hyper doctor --category jobs --opt jobs.max_depth=50000 --opt jobs.max_age_seconds=900

# List every registered check instead of running them (from the registry:
# category, name, the question it answers; --json adds the full description)
hyper doctor --list
hyper doctor --list --category database --json
```

`database/db_connect` connects with the deployment's `CONNECT_TIMEOUT_MS`
(a failover list shares it among its hosts); `config/database_url_format`
reads the URL with the native driver's own parser -- a multi-host list
(`host1:5432,host2:5432`) passes and is reported host by host with its
`sslmode`, `gssencmode` and `target_session_attrs`, and a parameter the driver
refuses (`connect_timeout`, an unknown `sslmode`) FAILs naming it.
`security/metrics_ungated` FAILs when the exposition is served outside
`mount_metrics`: with `--app`, a `GET /metrics` route (or one serving a
Prometheus sink's handler) the gate did not register; without it, a running
server that answers an anonymous scrape while a scrape token is set or DEBUG
is off. `build/native_extension` reports the target the extension was compiled
for (CPU level, macOS minimum) and FAILs an x86-64-v3 build on a CPU without
the v3 features.

`security/site_secrets` reads what each site-config load recorded for its
`SecretField` fields: FAIL with DEBUG off (the application refuses to load),
WARN with DEBUG on (it loads here and is refused in production), each naming
the field, where its value came from and the variable that sets it. With no
site config loaded in the process it is SKIP — pass `--app`.

`database/app_tables` reads the models registered from the loaded
application's package (`services.notes_api` for
`--app services.notes_api.app:app`) and FAILs naming every table one declares
that the database does not hold — the application was started before
`hyper setup` created its schema. The platform's own models are left to the
checks of the subsystems that own them. Without `--app` it is SKIP. An
application does not probe its own schema at startup; this is the check that
answers it:

```bash
hyper doctor --app services.notes_api.app:app --category database
```

`database/schema_objects` checks every `Meta.functions`, `Meta.triggers` and
`Meta.views` declaration of the registered models against the live schema. It
WARNs naming each object that is `missing` or `not as declared`, and each
application trigger a table's model `no longer declared`s; it is the change
`hyper setup` would make. It finds this by running each object's own guarded
statement in a transaction that is rolled back and asking whether that
transaction wrote the object's catalog rows, so it is the same comparison setup
makes. A probe that cannot get its lock within 2 s reports `not probed` rather
than waiting. Two models declaring one name differently is a FAIL. With no
declarations it is SKIP.

`perf/admin_search_indexes` reads every HyperAdmin panel the loaded
application mounts and WARNs naming each changelist search column with no
trigram index declared. The admin searches with `col::text ILIKE '%q%'`, a
substring match only a `gin_trgm_ops` index serves, so without one every
search scans the table. Declare `Meta.search` with a trigram part, or
`Index(fields=(col,), using="gin", opclasses=("gin_trgm_ops",))`, or narrow the
model's `search_fields`. It is a WARN because a small table scans in no time,
and it is the doctor's question rather than a boot warning because the default
search set is every text field. Without `--app`, or with no admin, it is SKIP:

```bash
hyper doctor --app services.content_hub.app:app --category perf
```

### Adding your own checks

A check takes a `DoctorContext` and returns a list of `CheckResult`, and is
registered with `@doctor_check(category, name)`:

```python
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext, doctor_check


@doctor_check("acme", "licence_key", order=10)
def check_licence_key(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the licence key is present and unexpired. FAIL when it is
    missing or past its date."""
    return [
        CheckResult(
            name="licence_key",
            category="acme",
            status=CheckStatus.PASS,
            message="licence key is present and unexpired",
        )
    ]
```

`order` sequences the checks within a category; checks sharing an order run in
registration order. The docstring is what `hyper doctor --list` shows: its
first paragraph the question the check answers, the rest what it reads and
what a WARN or FAIL means. A category the platform does not know about — `"acme"`
here — is reported after the platform's own, under its own name.

For a distribution outside the platform, declare an entry point in the
`hyperdjango.doctor` group whose value is the module holding the checks:

```toml
[project.entry-points."hyperdjango.doctor"]
acme = "acme.doctor_checks"
```

The platform's own categories are imported the same way without an entry
point: `hyperdjango.doctor.PLATFORM_CHECK_MODULES` names
`hyperdjango.jobs.doctor` as the `jobs` category, and `hyper doctor --category
jobs` runs its checks (`hyper jobs doctor` is the same run with the
deployment's own `--config`, `--database` and backlog thresholds, which are
its declared doctor options — see below). Its checks read the JOBS database: with no
`--database`, the one every jobs surface resolves (the `JOB_ENGINE_DATABASE_URL`
setting, else the platform's); a run that names a database
asks about that one. A plugin whose tables may live elsewhere reads
`ctx.database_url_explicit` (False when `hyper doctor` resolved the URL from
the settings rather than being given `--database`) to make the same choice.

`hyper doctor` imports every such module once per process before it runs
anything, which is what registers the checks. An entry point that will not
import is reported as one FAIL check named after the entry, under
**Extensions**, and the rest of the report is still produced — a doctor that
refuses to run because a plugin is broken is useless in exactly the situation
it exists for.

Registering a check under a `category.name` another check already holds is
refused, naming both. Pass `@doctor_check(..., replace=True)` to substitute
your own version of a check deliberately.

### Options a plugin's checks read

A check's thresholds belong to the run, not the check. A plugin declares each
option once, typed (`int`, `float`, `str` or `bool`), with its default and
help, at import beside its checks:

```python
from hyperdjango.doctor import doctor_option

doctor_option(
    "acme",
    "max_lag_seconds",
    type=int,
    default=300,
    help="WARN when replication lag passes this",
)


@doctor_check("acme", "replication_lag", order=20)
def check_lag(ctx: DoctorContext) -> list[CheckResult]:
    limit = ctx.option_int("acme.max_lag_seconds")
    ...
```

A run sets it with `hyper doctor --opt acme.max_lag_seconds=60` (repeatable)
or `run_doctor(options={"acme.max_lag_seconds": "60"})`; the check reads the
run's value through `ctx.option(key)` or the typed `ctx.option_int`,
`option_float`, `option_str` and `option_bool`, which raise `TypeError` for
an option declared another type. A run that sets nothing gets the declared
defaults, and so does a `DoctorContext` built by hand in a test.

The values are resolved after the plugins are imported and before any check
runs. An option nobody declared (the message lists the declared ones), a
value that is not the declared type, and an `--opt` that is not
`category.name=value` are refused: `DoctorOptionError` from `run_doctor`,
exit 2 (the usage-error code) from `hyper doctor`. A typo'd threshold never
silently keeps the default. `declared_options()` lists every declaration.
The `jobs` category's `jobs.config`, `jobs.max_depth` and
`jobs.max_age_seconds` are the working example.

### An application's own checks

An application that is not an installed distribution — a bundled service —
has no entry point to declare. It registers its checks on itself with
`@app.doctor_check(category, name)`, and `hyper doctor --app` runs them with
the platform's:

```python
from hyperdjango import HyperApp
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext

app = HyperApp(title="Marketplace")


@app.doctor_check("marketplace", "finalize_backlog")
def finalize_backlog(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name="finalize_backlog",
            category="marketplace",
            status=CheckStatus.PASS,
            message="no usage is past its report deadline",
        )
    ]
```

```bash
hyper doctor --app services.marketplace.app:app
hyper doctor --app services.marketplace.app:app --category marketplace --json
```

- The checks exist only when the run names the application: without `--app`,
  `--category marketplace` is an unknown category (exit 2). `--app` naming
  something that is not a `HyperApp` exits 2.
- `ctx.app` is the loaded application, for a check that asks it something
  (`ctx.database_url` is the run's database, as for every check, and
  `ctx.database_url_explicit` whether the run named it). Checks are
  synchronous; a check that needs the async ORM drives it with
  `asyncio.run(...)` on a `Database(ctx.database_url)` of its own.
- Categories stay bounded: an application's category is its own — a
  lowercase identifier of at most 32 characters, never one of the platform's
  (`security`, `database`, …), and at most four per application — so the
  platform's sections, and the `--ci` security gate, report only what the
  platform found.
- The duplicate policy is the platform's: the same function under the same
  `category.name` is a no-op, a different one is refused naming both,
  `replace=True` takes the name over. An application check whose
  `category.name` an installed plugin already registered is refused
  (`DoctorCheckConflict`, exit 2) before anything runs.

---

## hyper benchmark

Run EXPLAIN ANALYZE performance benchmarks against a seeded database. Detects query plan regressions (timing, new sequential scans) by comparing against a saved baseline.

```bash
# Run benchmarks
hyper benchmark

# Save current results as the baseline — honoured only if they pass
hyper benchmark --save-baseline

# Accept a REGRESSED result as the new baseline (deliberate override)
hyper benchmark --force-baseline

# JSON output for CI pipelines
hyper benchmark --json

# Custom database and threshold
hyper benchmark --database postgres://localhost/mydb --threshold 1.5

# Smaller dataset for faster runs
hyper benchmark --posts 10000
```

### Options

| Option             | Default         | Description                                                   |
| ------------------ | --------------- | ------------------------------------------------------------- |
| `--database`       | `$DATABASE_URL` | PostgreSQL connection URL                                     |
| `--save-baseline`  | false           | Save to `benchmarks/baselines/explain.json` — only if the run passes      |
| `--force-baseline` | false           | Save even a regressed run (accepts the regression on purpose) |
| `--json`           | false           | Output as JSON                                                |
| `--threshold`      | 2.0             | Regression detection multiplier                               |
| `--posts`          | 50000           | Number of posts to seed                                       |

### What It Tests

14 benchmark queries covering critical access patterns:

- **Front page sorts**: hot, new, top, controversial, rising (all must use indexes)
- **Single record**: post by PK, vote check (index lookup)
- **Pagination**: keyset pagination with composite ordering
- **Aggregation**: author score summaries, post counts
- **Search**: ILIKE title search
- **Joins**: post + author join with ordering

### Regression Detection

When a `benchmarks/baselines/explain.json` baseline exists, the tool compares:

- **Timing regression**: query > baseline \* threshold → FAIL
- **New sequential scan**: index scan → seq scan → FAIL
- **Improvements**: query < baseline \* 0.5 → reported

The comparison always runs first, including under `--save-baseline`. A run that
regresses exits 1 and leaves `benchmarks/baselines/explain.json` untouched, so one save on a
bad build cannot quietly become the new baseline and disarm the gate for every
run after it. When a regression is genuinely intended (an accepted trade-off, a
deliberate schema change), `--force-baseline` writes it and says so loudly — and
leaves a greppable record in the command history.

### CI Integration

```yaml
# GitHub Actions
- name: Performance regression check
  run: |
    hyper benchmark --save-baseline  # first run
    # ... make changes ...
    hyper benchmark --threshold 2.0  # detect regressions
```

Exit code 0 = pass, 1 = regression detected.

---

## hyper jobs

The job engine's operator CLI ([Jobs](jobs.md)). `uv run hyper jobs --help`
lists every command; the full reference — every verb, its options and its
output — is [Admin Tools](jobs/ADMIN_TOOLS.md) in the job engine reference.
Every command reads the jobs database the one way: `--database` as given, else
the `JOB_ENGINE_DATABASE_URL` setting (`HYPER_JOB_ENGINE_DATABASE_URL`), else the
platform's database.

```bash
uv run hyper jobs worker --queue shop.billing --workers 8   # a dedicated worker fleet
uv run hyper jobs scheduler                                  # the recurring schedule executor
uv run hyper jobs monitor                                    # timeouts, dead-worker recovery, retention
uv run hyper jobs jobs list --queue shop.billing --state queued
uv run hyper jobs jobs why 1234                              # why a job is not running
uv run hyper jobs jobs enqueue send_receipt --queue shop.billing   # enqueue one job by name
uv run hyper jobs dead-letters list
uv run hyper jobs dead-letters retry --queue shop.billing --dry-run
uv run hyper jobs circuits list --open
uv run hyper jobs schedules run shop.close_stale_carts      # fire a schedule now
uv run hyper jobs keys mint --user alice --scopes jobs.view   # a key for the job front
uv run hyper jobs doctor                                     # the jobs checks (exit 1 on any FAIL)
```

## Dead letters of the queued subsystems

Each subsystem that gives up on work keeps what it gave up on, and each is
operated with the job engine's two verbs: `list`, and `retry` by id, by filter
or `--all` (`--dry-run` shows what it would touch). `--database` (else
`DATABASE_URL`) is the application's database; a retried message or outbound
call or webhook delivery is enqueued on the job queue `--send-queue` names, where
the application's workers send it. An id the retry did not take is named and
the command exits 1; a retry naming nothing without `--all` is a usage error
(exit 2).

```bash
uv run hyper messaging dead-letters list --channel sms
uv run hyper messaging dead-letters retry 41 42 --send-queue hyperpager.messages
uv run hyper outcalls dead-letters retry --all --dry-run
uv run hyper changefeed dead-letters list      # the records the hub refused (parked)
uv run hyper deadlines dead-letters retry 7     # re-armed, due now, with a full attempt budget
uv run hyper webhooks dead-letters list --json
uv run hyper webhooks dead-letters retry --all --send-queue hooks
```

## hyper profile

Samples every thread of a running process with Tachyon, CPython 3.15's
sampling profiler — the first tool of the
[profile-driven workflow](profiling.md), because a per-thread profiler hides
cross-thread contention.

```bash
uv run hyper profile attach 4242 --seconds 10 --format flamegraph -o logs/profile.html
uv run hyper profile attach 4242 --mode wall --format binary -o logs/profile.bin
uv run hyper profile replay logs/profile.bin --format pstats -o logs/profile.pstats
```

---

## hyper idempotency

Housekeeping for the PostgreSQL `Idempotency-Key` store
(`hyper_idempotency_keys`, see [Idempotency-Key](idempotency.md)). An expired
row is already invisible to every claim, so purging only keeps the table small;
run it from cron at any cadence. The two verbs are `@command`s
(`hyperdjango.idempotency.commands`); `hyper idempotency` lists them. `purge`
deletes, so it asks first (`--yes` for a script).

```bash
uv run hyper idempotency status            # rows held, expired, in flight
uv run hyper idempotency purge             # delete the expired rows
uv run hyper idempotency purge --json      # one JSON object: total, expired, in_flight, purged
uv run hyper idempotency status --database postgres://...
```

---

## hyper webhooks

The operator view of the outbound webhook outbox (see [Webhooks](webhooks.md)),
in the shape of the other dead-letter groups above. `dead-letters list` shows
the most recent deliveries that used every attempt (state `dead_lettered`),
every owner's; `dead-letters retry` sends dead letters again from their first
attempt — by id or `--all`, `--dry-run` to see which. `redeliver` is a
different verb: it sends ANY finished delivery again — delivered,
dead-lettered or cancelled — for a receiver that lost an event it was sent.
Retried and redelivered jobs go on the job queue named by `--send-queue`, where the
application's webhook workers claim them; a delivery whose endpoint is
switched off is not put back, and the command exits 1 naming each id it did
not take.

```bash
uv run hyper webhooks dead-letters list                  # newest dead letters
uv run hyper webhooks dead-letters list --json --limit 20
uv run hyper webhooks dead-letters retry --all --dry-run
uv run hyper webhooks dead-letters retry 41 42 --send-queue hooks
uv run hyper webhooks redeliver 41                       # a delivered event, sent again
```

---

## Command groups

The commands of each platform command group, with the first paragraph of
each one's help. `hyper <group> --help` prints the same list and
`hyper <group> <command> --help` the full help of one.

<!-- BEGIN generated cli command groups -->
<!-- regenerate: uv run python scripts/gen_cli_reference.py --write -->

### `hyper jobs` { #commands-jobs }

The job engine: durable jobs on PostgreSQL, operated from here, and the processes that run them.

| Command | Description |
| ------- | ----------- |
| `hyper jobs assets add-partitions` | Add keys to a dynamic partitions set (DynamicPartitions(name)) |
| `hyper jobs assets backfill` | Backfill a selection of assets over its partitions |
| `hyper jobs assets checks` | List an asset's check answers, newest first |
| `hyper jobs assets freshness` | List freshness misses, newest first: each asset not materialized within its policy's max lag |
| `hyper jobs assets history` | List an asset's materializations and observations, newest first |
| `hyper jobs assets lineage` | Show an asset's lineage: the assets it reads, and those that read it |
| `hyper jobs assets list` | List the declared assets: partitions, last materialization, freshness, staleness and check status |
| `hyper jobs assets materialize` | Materialize a selection of assets (and their checks) in one run |
| `hyper jobs assets observe` | Record an observation of an asset produced elsewhere |
| `hyper jobs assets partitions` | List one page of an asset's partitions (newest first) with each one's status: missing, materialized, stale, check_failed, check_pending, materializing |
| `hyper jobs assets show` | Show one asset: lineage, checks, newest events, and why automation did or did not run it |
| `hyper jobs bench all` | Run every benchmark and print one summary table. |
| `hyper jobs bench claim` | Claim throughput and contention through the real jorb_claim(). |
| `hyper jobs bench e2e` | End-to-end throughput and latency through a REAL worker fleet. |
| `hyper jobs bench enqueue` | Enqueue throughput, and what NOTIFY costs at the commit lock. |
| `hyper jobs bench notify` | Notifications per job lifecycle, unobserved AND observed. |
| `hyper jobs bench plans` | EXPLAIN (ANALYZE, BUFFERS) every hot query; non-zero on a bad plan. |
| `hyper jobs bench replay` | What a long checkpoint log costs to resume. |
| `hyper jobs bench resolve` | What resolving a job class costs per job, and what --reload adds. |
| `hyper jobs circuits list` | List the per-job-class circuit breakers (jorb_circuit) |
| `hyper jobs circuits reset` | Close one circuit by hand: its held jobs are claimed on the next claim |
| `hyper jobs dags backfill` | Backfill a declared DAG over a range of its schedule's ticks |
| `hyper jobs dags backfills` | List backfills with their progress: a DAG's (ticks walked) and an asset selection's (partitions walked; ``hyper jobs assets backfill``) |
| `hyper jobs dags cancel` | Cancel a DAG run: every live job of it and of its child runs |
| `hyper jobs dags cancel-backfill` | Cancel a running backfill and its live runs |
| `hyper jobs dags clear` | Clear nodes of a DAG run: put them -- and every node after them -- back to be released again by the run's gate |
| `hyper jobs dags limits` | Set a declared DAG's run limits |
| `hyper jobs dags list` | List the declared DAGs (@dag), as their queues last wrote them |
| `hyper jobs dags mark` | Set a DAG node's outcome by hand: finished, dead_lettered or skipped |
| `hyper jobs dags rerun` | Run a DAG run again, in place: every node cleared, the run back through admission |
| `hyper jobs dags runs` | List DAG runs, newest first, with their stored state |
| `hyper jobs dags show` | Show a DAG run: its state, identity, interval, params and a page of its jobs |
| `hyper jobs dags sla-misses` | List SLA misses, newest first: each run (or node) not finished by its SLA instant, what it was doing then, and whether its run is still going |
| `hyper jobs dags trigger` | Start a run of a declared DAG |
| `hyper jobs dags visualize` | Visualize a DAG run's structure (ASCII art) |
| `hyper jobs db setup` | Build the schema the models declare, or bring this one to it |
| `hyper jobs db status` | Show how the schema differs from the models |
| `hyper jobs dead-letters list` | List the dead-lettered jobs, newest first |
| `hyper jobs dead-letters purge` | Delete dead-lettered jobs (permanent!): by id, by queue and job class, or --all |
| `hyper jobs dead-letters retry` | Requeue dead-lettered jobs: by id, by queue and job class, or --all |
| `hyper jobs doctor` | Run the job platform's health checks (exit 1 on any FAIL) |
| `hyper jobs jobs cancel` | Cancel one or more jobs. |
| `hyper jobs jobs delete` | Delete one or more jobs (permanent!) |
| `hyper jobs jobs enqueue` | Enqueue one job by name and print its id: a smoke test or a hand-run |
| `hyper jobs jobs fork` | FORK a job into a NEW job that starts at a given step |
| `hyper jobs jobs history` | Show a job's full history: transitions (with per-attempt errors) and edits |
| `hyper jobs jobs inspect` | Show detailed information about a job |
| `hyper jobs jobs list` | List jobs with optional filtering |
| `hyper jobs jobs logs` | Show what a job logged in one of its attempts |
| `hyper jobs jobs mark` | Set a job's outcome by hand: finished, dead_lettered or skipped |
| `hyper jobs jobs rerun` | RE-RUN a terminal job — including a FINISHED one (repeats side effects) |
| `hyper jobs jobs retry-stats` | Show retry statistics from the jorb_history audit trail |
| `hyper jobs jobs set-app-version` | Re-pin (or unpin) a queued or waiting job's app version. |
| `hyper jobs jobs set-priority` | Change a queued or waiting job's priority. |
| `hyper jobs jobs steps` | Show a job's DXE step checkpoints |
| `hyper jobs jobs timeout-stats` | Show timeout statistics (from jorb.timeout_at/state) |
| `hyper jobs jobs why` | Explain, in one command, why a job is not running |
| `hyper jobs keys list` | An account's live keys, newest first (never a key itself) |
| `hyper jobs keys mint` | Mint a key for an account and print it, once |
| `hyper jobs keys revoke` | Revoke one of an account's keys: it stops working now |
| `hyper jobs monitor` | Run the monitor: timeouts, dead-worker recovery and retention. |
| `hyper jobs queues limits` | Set (or show, with no options) a queue's limits and circuit breaker |
| `hyper jobs queues list` | List all queues with their pause/limit controls |
| `hyper jobs queues pause` | Pause a queue (workers stop claiming from it immediately) |
| `hyper jobs queues pending` | Show one owner's live jobs on a queue against its per-owner limit |
| `hyper jobs queues purge` | Purge (delete) jobs from a queue |
| `hyper jobs queues resume` | Resume a paused queue |
| `hyper jobs queues show` | Show one queue's controls and statistics |
| `hyper jobs queues stats` | Show statistics for every queue |
| `hyper jobs scheduler` | Run the recurring (cron) schedule executor. |
| `hyper jobs schedules add` | Create new recurring schedule |
| `hyper jobs schedules delete` | Delete a recurring schedule |
| `hyper jobs schedules disable` | Disable an enabled schedule |
| `hyper jobs schedules enable` | Enable a disabled schedule |
| `hyper jobs schedules history` | Show schedule execution history |
| `hyper jobs schedules list` | List recurring schedules |
| `hyper jobs schedules run` | Fire a schedule now and print the id of the job that runs it |
| `hyper jobs schedules show` | Show schedule details |
| `hyper jobs schedules stats` | Show execution statistics for all schedules |
| `hyper jobs stats` | Show the job system's stats: rates, counts and levels (a snapshot; /metrics is the scrape) |
| `hyper jobs version` | Print the platform's version (the engine has none of its own) |
| `hyper jobs web` | Serve the web admin alone: the pages, /api/*, /api/keys, /metrics and the job classes' endpoints, behind the platform's sign-in and API keys. |
| `hyper jobs worker` | Run a fleet of workers: --workers threads on EACH --queue, one process (or, with --isolation processes, one supervised process per worker). |
| `hyper jobs workers list` | List registered workers (live and recently dead) |
| `hyper jobs workers stats` | Show worker registry statistics |
| `hyper jobs ws` | Serve the live dashboard alone: the page at /, the feed at /ws and its counters at /api/live, behind the platform's sign-in and API keys. |

### `hyper orgs` { #commands-orgs }

Organizations without the admin site: every change goes through OrgService and is recorded against --actor.

| Command | Description |
| ------- | ----------- |
| `hyper orgs audit` | One organization's audit trail, newest first (--cursor <next_cursor> pages) |
| `hyper orgs cancel-deletion` | Cancel a scheduled deletion inside its grace |
| `hyper orgs cancel-subscription` | End the subscription now; the organization falls to the default plan |
| `hyper orgs deactivate` | Take an organization out of service (owner-only) |
| `hyper orgs ensure-roles` | Seed the owner/admin/member/billing role templates (idempotent) |
| `hyper orgs export` | Write an organization's export to stdout (NDJSON) |
| `hyper orgs invites list` | Who has been invited, and whether the link still works |
| `hyper orgs invites revoke` | Withdraw one invitation, killing the token it issued |
| `hyper orgs keys list` | Which API keys authenticate against this organization |
| `hyper orgs keys revoke` | Stop one API key from authenticating, now |
| `hyper orgs list` | Every organization with members, plan and seats |
| `hyper orgs members remove` | Remove a member, with their roles and the keys they created |
| `hyper orgs members suspend` | Keep the membership but grant nothing through it |
| `hyper orgs members unsuspend` | Return a suspended member to active (takes a seat) |
| `hyper orgs purge-deletions` | Delete organizations whose deletion grace ran out (asks first) |
| `hyper orgs purge-invites` | Count invitations that expired unaccepted or were withdrawn |
| `hyper orgs purge-keys` | Revoke API keys past their expiry that still say active |
| `hyper orgs reactivate` | End the owner's deactivation (owner-only) |
| `hyper orgs rename` | Rename an organization; the old slug redirects for a year |
| `hyper orgs schedule-deletion` | Take an organization out of service and delete it after a grace |
| `hyper orgs set-plan` | Put an organization on a plan |
| `hyper orgs set-roles` | Replace a member's roles inside one organization |
| `hyper orgs show` | One organization with its members and their roles |
| `hyper orgs start-trial` | Put an organization on a plan as a trial that ends |
| `hyper orgs subscription-state` | Move a subscription to active, trialing or past_due, from now |
| `hyper orgs suspend` | Suspend an organization (operator: organization.operate) |
| `hyper orgs transfer` | Make a member the owner, and point owner_user_id at them |
| `hyper orgs unsuspend` | Lift the operator's suspension (organization.operate) |

### `hyper idempotency` { #commands-idempotency }

The Idempotency-Key store.

| Command | Description |
| ------- | ----------- |
| `hyper idempotency purge` | Delete the expired rows |
| `hyper idempotency status` | Rows held, how many expired, how many still in flight |

### `hyper messaging` { #commands-messaging }

Message deliveries the platform gave up on.

| Command | Description |
| ------- | ----------- |
| `hyper messaging dead-letters list` | The dead-lettered message deliveries, newest first |
| `hyper messaging dead-letters retry` | Send dead-lettered deliveries again, each from a fresh attempt budget |

### `hyper outcalls` { #commands-outcalls }

Outbound calls the platform gave up on.

| Command | Description |
| ------- | ----------- |
| `hyper outcalls dead-letters list` | The dead-lettered outbound calls, newest first |
| `hyper outcalls dead-letters retry` | Re-arm dead-lettered outbound calls with a fresh attempt budget (recorded as outcall.retried) |

### `hyper changefeed` { #commands-changefeed }

Change-feed records the hub refused.

| Command | Description |
| ------- | ----------- |
| `hyper changefeed dead-letters list` | The records the hub refused for good, oldest first (the order a retry puts them back in) |
| `hyper changefeed dead-letters retry` | Put dead-lettered records back in the feed (once what refused them is fixed) |

### `hyper deadlines` { #commands-deadlines }

Deadlines whose handler failed for good.

| Command | Description |
| ------- | ----------- |
| `hyper deadlines dead-letters list` | The deadlines whose handler failed every attempt, newest first |
| `hyper deadlines dead-letters retry` | Re-arm dead-lettered deadlines, due now with their kind's full attempt budget |

### `hyper webhooks` { #commands-webhooks }

Webhook deliveries.

| Command | Description |
| ------- | ----------- |
| `hyper webhooks dead-letters list` | The dead-lettered webhook deliveries, every owner's, newest first |
| `hyper webhooks dead-letters retry` | Send dead-lettered deliveries again, each from its first attempt (while its endpoint is active) |
| `hyper webhooks redeliver` | Send finished deliveries again from their first attempt -- delivered, dead-lettered, gone or cancelled (a receiver that lost an event) |

<!-- END generated cli command groups -->

---

## Custom Management Commands

Custom commands are registered with the `@command` decorator from
`hyperdjango.commands`. There is no `app.command` method: commands live in a
module, not on the application object, so `hyper <name>` can reach them without
importing the app.

The decorator derives the command's arguments from the function's typed
signature — one `--name` option per parameter, `bool` parameters becoming flags,
parameters without a default becoming required.

```python
from hyperdjango.commands import command


@command(name="seed", help="Seed the database with test data")
async def seed_command(users: int = 10, articles: int = 50, verbose: bool = False):
    from models import Article, User

    for i in range(users):
        await User(name=f"User {i}", email=f"user{i}@example.com").save()
    for i in range(articles):
        await Article(title=f"Article {i}", body=f"Content {i}").save()
    if verbose:
        print(f"Seeded {users} users and {articles} articles.")
```

Run it:

```bash
uv run hyper seed --users 25 --articles 100 --verbose
uv run hyper seed --help
```

`--help` on a custom command prints the options derived from the signature:

```
Usage: hyper seed [OPTIONS]

  Seed the database with test data

Options:
  --users <int>  (default: 10)
  --articles <int>  (default: 50)
  --verbose
```

### Where commands are discovered

Before dispatching an unknown command name, the CLI imports, in order:

1. every comma-separated module path in the `HYPER_COMMANDS` setting
   (`HYPER_COMMANDS=myapp.commands,billing.commands`);
2. a top-level `commands` module or package in the project root.

(and the platform's command group the command line names, and every
`hyperdjango.commands` entry point). A project with no top-level `commands`
module is not told about it; any other module that fails to import is warned
about at discovery -- `Command module 'X' failed to import: ModuleNotFoundError: No
module named 'Y' (a dependency is missing: no module named 'Y'). Its commands
are NOT registered.` (a module named in `HYPER_COMMANDS` that is not there at
all says `the module does not exist`) -- whatever command was
run (it may resolve from another module, or from commands the broken module
registered before it failed). The unknown-command answer names it too with its
reason -- `command module X failed to import: SettingNotConfigured: …` -- so a
broken import never reads as "no such command". A bundled service's command module (`services.<name>.commands`)
first reads the service's environment file -- the installed unit's
(`/etc/hyperdjango/hyperdjango-<name>.env`, else the user unit's), else
`services/<name>/.env.local` -- for the variables the process does not
already have; when none is readable the failure names those files.

`hyper --help` ends with every command group (`jobs`, `messaging`,
`outcalls`, `changefeed`, `deadlines`, each with its line) and every plugin
command with its help, and names any command module that failed to import.

### Positional and flag arguments

Parameters with no default are required and may also be given positionally:

```python
from hyperdjango.commands import command


@command(help="Import users from a CSV file")
async def import_csv(filename: str, limit: int = 0): ...
```

```bash
uv run hyper import_csv users.csv --limit 500
uv run hyper import_csv --filename users.csv
```

The command name defaults to the function name when `name=` is omitted.
Registering a second command under a name already taken raises; pass
`replace=True` to take it over deliberately.

A command returns `0` on success. An exception inside it is reported on stderr
and becomes exit code `1`; an unknown command name is exit code `2`.
