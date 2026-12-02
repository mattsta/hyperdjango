# Runbooks

Step-by-step procedures for the operator's unplanned days: the database
fails over or restarts, TLS verification is turned on, a certificate, key or
password has to be rotated, a Kerberos ticket runs out, and circuits open
across the board. Each
says what to set up beforehand, what you will see, and what to do. The settings
named here are in the [settings reference](settings.md#complete-reference), the
checks in [Doctor checks](doctor.md), the readiness names in
[Deployment → What `/ready` checks](deployment.md#what-ready-checks).

## Database failover

### Before it happens

- **List every host in the URL, and ask for the writable one.**

    ```bash
    HYPER_DATABASE_URL='postgresql://app@db-a:5432,db-b:5432/shop?target_session_attrs=read-write'
    ```

    Hosts are tried in order under one connect deadline (`CONNECT_TIMEOUT_MS`,
    shared among them); a host that is unreachable, drops the handshake or is
    the wrong kind (a standby, for `read-write`) passes the connect to the
    next, and every reconnect of a pool goes through the same selection
    ([Connecting → Failover](connecting.md#failover-several-hosts)). Size
    `CONNECT_TIMEOUT_MS` for the list: a host that swallows packets holds the
    connect for its share
    ([sizing](connecting.md#sizing-connect_timeout_ms-for-a-host-list)). The job
    engine's database (`JOB_ENGINE_DATABASE_URL`, when it is separate) takes the
    same form.
- **Let a dead peer be noticed.** `DB_TCP_KEEPALIVE` (on by default),
  `DB_TCP_KEEPALIVE_IDLE_SECONDS`, `DB_TCP_KEEPALIVE_INTERVAL_SECONDS`,
  `DB_TCP_KEEPALIVE_COUNT` and `DB_TCP_USER_TIMEOUT_MS` bound how long a
  connection to a vanished primary looks alive; the defaults give up within
  about half a minute.
- **Probe it.** `app.mount_health()` and point the load balancer at `/ready`:
  its `database` check fails while no host answers. `DB_HEALTHCHECK_ENABLED`
  runs a background heartbeat and publishes `hyperdjango_db_pool_healthy`.
- **Alert on the driver's counters**:
  `hyperdjango_db_connect_failures_total{reason}` (`refused`, `timeout`,
  `not_target_session` — no host was the kind asked for — and the rest) and
  `hyperdjango_db_connections_replaced_total{reason=~"broken|server_closed"}`.

### While it happens

| You see | Why |
| ------- | --- |
| Requests fail (500) for a few seconds | a statement in flight on the lost primary raises `OperationalError` once (SQLSTATE `08006`, or `57P01` when the server shut it down) and is never re-sent; nothing retries a request's transaction for you |
| `/ready` → 503 with `"database": "error"` | no host answers `SELECT 1`; the load balancer drains the replica, which is what you want |
| `hyperdjango_db_connections_replaced_total{reason="server_closed"}` (idle ones) and `{reason="broken"}` (in flight) jump | connections to the old primary are closed and replaced; the replacements go through host selection |
| `hyperdjango_db_connect_failures_total{reason="not_target_session"}` rises | the standby is up but not yet promoted; it stops once one host is writable |
| `hyperdjango_jobs_claimed_total{how="released"}` rises | a live worker put back a claim whose answer was lost with its connection — nothing ran twice; not an alert |
| `channel_layer` (and, if it lasts, `<queue>.housekeeping`, `deadline_sweeper`) not ready | the LISTEN connection and the housekeeping passes need the database too; they recover on their own |

Do not restart the processes: the pools reconnect by themselves once a writable
host answers, inside `CONNECT_TIMEOUT_MS` per attempt. Every idle connection is
checked before its next use and replaced if the server dropped it, so the next
statement on each thread goes to the new primary. A connection still open to
an old primary that stayed up read-only (its writes fail with SQLSTATE `25006`)
moves when `POOL_MAX_LIFETIME_SECONDS` / `POOL_MAX_QUERIES` rotates it; lower
`POOL_MAX_LIFETIME_SECONDS` if that bound is too long for you, or restart.

### After it

1. `curl -s https://<host>/ready` reads `ok` for every check on every replica.
2. `uv run hyper doctor --category database` — `database/db_connect` passes,
   and `database/connection_security` names the host reached and says it is not
   in recovery (a standby would refuse every write).
3. `hyperdjango_jobs_claimed_total{how="reclaimed"}` — a non-zero increase
   means the monitor took jobs back from a worker that was lost mid-job (its
   process died with the old primary); idempotent jobs were requeued, the rest
   dead-lettered: `uv run hyper jobs dead-letters list`.
4. Redeliver what failed for good during the outage, once you have read why:
   `uv run hyper jobs dead-letters retry --queue <queue>`, and the same verb on
   `hyper messaging`, `hyper outcalls`, `hyper changefeed`,
   `hyper deadlines` and `hyper webhooks` (`dead-letters list|retry`; `hyper
   webhooks redeliver` re-sends a delivery that was delivered).

## PostgreSQL restart

A planned restart (a minor-version upgrade, a configuration change that needs
one) or a crash looks like a short failover to the same host.

- **Before:** nothing to configure beyond the
  [failover preparation](#before-it-happens) — keepalive on, `/ready` probed.
  `DB_POOL_ACQUIRE_TIMEOUT_MS` and `CONNECT_TIMEOUT_MS` decide how long a
  request waits for the server to come back before failing.
- **While it happens:** statements in flight fail once (`OperationalError`,
  SQLSTATE `57P01` "terminating connection due to administrator command", or
  `08006`); new statements fail to connect (`08001`, `err=ConnectionRefused`,
  `hyperdjango_db_connect_failures_total{reason="refused"}`, while nothing
  listens; the server's own `57P03` "the database system is starting up" once
  it listens but is not ready) until the server accepts connections; `/ready`
  answers 503 meanwhile.
- **After:** nothing to do. The idle connections the restart killed are found
  by the check every connection gets before use and replaced
  (`hyperdjango_db_connections_replaced_total{reason="server_closed"}` rises
  as each is next used), so no thread's next statement fails on a dead
  connection.
  `uv run hyper doctor --category database` confirms.

## Turning on verify-full against a managed PostgreSQL

`sslmode=prefer` — the default — encrypts when the server offers TLS but
verifies nothing and falls back to clear text, so it does not stop an attacker
on the network. Moving a running deployment to `verify-full`:

1. Fetch the provider's CA bundle (or plan on `sslrootcert=system` when its
   certificate chains to a public CA) and install it on every host, readable
   by the service user.
2. Change the URL in the environment file every unit loads, using the host
   NAME the certificate was issued for:
   `...?sslmode=verify-full&sslrootcert=/etc/ssl/certs/<provider>-bundle.pem`
   ([Connecting → TLS](connecting.md#recipe-verify-full-against-a-managed-postgresql)).
3. Restart one replica and run `uv run hyper doctor --category database` on
   it: `database/db_connect` passes and `database/connection_security` reads
   `TLS TLSv1.3 (…)`. A refusal names OpenSSL's reason (`hostname mismatch`:
   the URL names an address or an alias the certificate does not carry).
4. Restart the rest one at a time, waiting for `/ready` on each; the job
   engine's database URL (`HYPER_JOB_ENGINE_DATABASE_URL`) and any service's own
   URL take the same change.

## Certificate, CRL and password-file rotation

The driver reads its TLS files — `sslrootcert`, `sslcert`, `sslkey`, `sslcrl`
/ `sslcrldir` — once per pool, when the pool's first TLS connection builds its
context, and the `passfile` / service file once, when the pool is opened. A
file changed on disk reaches a running process only when it restarts.

1. Install the new file beside the old one first, and make it valid for both
   (a root bundle holding the old and new CA; a CRL from the new issuer), so a
   process that starts mid-rotation connects either way.
2. Replace the file at the path the URL names (`mv` into place, keeping the
   key at mode 0600 — a group- or world-readable key or password file is
   refused by name).
3. Restart the processes one replica at a time (`systemctl restart`, or
   `hyper service install` units), waiting for `/ready` on each.
4. `uv run hyper doctor --category database` — `database/connection_security`
   shows the TLS version the session now uses; a verification failure names
   OpenSSL's reason (`err=TlsCertificateVerifyFailed: …`).

A rotated **database password** follows the same order: let the server accept
both (a second role, or `ALTER ROLE … PASSWORD` timed with the restart), update
the URL, `PGPASSWORD` or password file, restart, then retire the old one.
Connections already open keep working through a password change; only new
connections authenticate.

## Kerberos ticket expiry

The driver checks for Kerberos credentials when it opens a connection. With
the defaults (`gssencmode=prefer`, `sslmode=prefer`), a process whose ticket
has run out opens its new connections without GSS — in clear text, against a
server without TLS — and nothing fails.

- **Before:** keep the ticket renewed well inside its lifetime (a timer
  running `kinit -k -t <keytab> <principal>` into the service's `KRB5CCNAME`,
  or a verified MIT client keytab), put `gssencmode=require` on the URL so an
  expired ticket is an error (`GssNoCredentials`) instead of a downgrade, and
  keep the server's `pg_hba.conf` on `hostgssenc` lines
  ([Connecting → Kerberos](connecting.md#kerberos-gssapi)).
- **You see:** with `require`, connects fail with `GssNoCredentials` and
  `hyperdjango_db_connect_failures_total{reason="gss"}` rises as connections
  are replaced; without it, `database/connection_security` reports
  `clear text` (or TLS) where it reported `GSSAPI-encrypted`.
- **Do:** renew the ticket (`kinit -k -t …` as the service user). New
  connections pick it up within a second — no restart.

## Key rotation

Every signing secret the platform reads is a setting, and every one that can
rotate without a gap takes a list, newest first: the first entry signs, every
entry verifies. A rotation is always the same three steps — prepend the new
value, wait until nothing signed by the old one is still in use, drop it — and
every process must hold the same list at each step (one environment file every
unit loads).

| Secret | Setting | What still verifies under an old entry | When the old entry can go |
| ------ | ------- | -------------------------------------- | ------------------------- |
| Session cookies | `SESSION_SIGNING_KEYS` | sessions signed before the rotation | after `SESSION_COOKIE_AGE_SECONDS` |
| Signed API keys (user, organization, service identity keys) | `API_KEY_SECRETS` | keys minted before the rotation | once those keys are re-minted (or revoked) |
| Signed public ids | `PUBLIC_ID_SECRETS` | ids handed out before the rotation (links, bookmarks) | when old ids may be forgotten |
| Encrypted columns (`EncryptedField`) | `SECRET_KEY` + `SECRET_KEY_FALLBACKS` | values stored before the rotation | after `reencrypt_stored`, when `security/encrypted_columns` passes |
| The `/metrics` scrape | `TELEMETRY_SCRAPE_TOKEN` + `TELEMETRY_SCRAPE_TOKEN_FALLBACKS` | scrapers still presenting the old token | when every scraper presents the new one |

### SECRET_KEY

`SESSION_SIGNING_KEYS`, `API_KEY_SECRETS`, `PUBLIC_ID_SECRETS` and
`CURSOR_SECRET` are derived from `SECRET_KEY` while they are empty — so
changing `SECRET_KEY` alone would sign everyone out, break every signed API
key and every public id at once. Pin them first:

1. **Pin the derived secrets** to the current key and deploy (nothing changes
   for anyone):

    ```bash
    HYPER_SESSION_SIGNING_KEYS="$OLD_SECRET_KEY"
    HYPER_API_KEY_SECRETS="$OLD_SECRET_KEY"
    HYPER_PUBLIC_ID_SECRETS="$OLD_SECRET_KEY"
    HYPER_CURSOR_SECRET="$OLD_SECRET_KEY"
    ```

2. **Change the key, keeping the old one for encrypted columns**, and deploy:

    ```bash
    HYPER_SECRET_KEY="$NEW_SECRET_KEY"
    HYPER_SECRET_KEY_FALLBACKS="$OLD_SECRET_KEY"
    ```

3. **Re-encrypt** every model with an `EncryptedField` under the new key:

    ```python
    from hyperdjango.fields import reencrypt_stored

    rewritten = await reencrypt_stored(Customer, db=app.db)
    ```

4. `uv run hyper doctor --category security` — `security/encrypted_columns`
   WARNs while a value decrypts only under a fallback, and FAILs if one decrypts
   under nothing (the old key was dropped too early: put it back). When it
   passes, drop `SECRET_KEY_FALLBACKS`.
5. Rotate each derived list on its own schedule, by prepending a new secret
   (`HYPER_SESSION_SIGNING_KEYS="$NEW,$OLD"`) as the table above says.

### Session cookies, API keys, public ids

Prepend, deploy, wait, drop:

```bash
HYPER_SESSION_SIGNING_KEYS="$NEW,$OLD"     # deploy; new cookies signed with $NEW
# … after SESSION_COOKIE_AGE_SECONDS …
HYPER_SESSION_SIGNING_KEYS="$NEW"          # deploy; a session signed with $OLD now reads as signed out
```

A single compromised API key is not a rotation: revoke the key itself —
`uv run hyper orgs keys revoke` (organization keys), `uv run hyper jobs keys
revoke` (the job front's keys), the account's key routes for user keys — and
mint its replacement.

`CSRF_SECRET`, `SESSION_SECRET` and `ADMIN_SECRET` take one value: set each
explicitly (the doctor WARNs while one is its per-process random default) and
expect a change to refuse the CSRF tokens of forms already open in a browser,
once.

### The scrape token

```bash
HYPER_TELEMETRY_SCRAPE_TOKEN="$NEW"
HYPER_TELEMETRY_SCRAPE_TOKEN_FALLBACKS="$OLD"   # deploy: both are served
# write $NEW into every Prometheus credentials_file, reload Prometheus
HYPER_TELEMETRY_SCRAPE_TOKEN_FALLBACKS=          # deploy: $OLD is refused
```

`hyperdjango_telemetry_scrapes_refused_total{reason="wrong_token"}` stays flat
through the rotation when every scraper moved before the fallback was dropped;
a rise after it names a scraper you missed. `hyper doctor`'s own probe of
`/metrics` presents the current token. The scrape rule is on
[Metrics](metrics.md#the-scrape-rule).

## Circuit storms

A circuit breaker opens when one piece of work keeps failing, so the platform
stops sending it to a dependency that is down. A storm — many circuits open at
once — almost always means one shared dependency is down (the database, a
payment provider, a mail relay), not many separate faults.

| Breaker | Holds | State | Settings |
| ------- | ----- | ----- | -------- |
| Job class circuit (`jorb_circuit`) | a job class on one queue: its jobs stay queued, never refused or dead-lettered | the jobs database, shared by every process | `JobQueue(circuit_failure_threshold=, circuit_recovery_seconds=, …)` |
| Task circuit | a `@task` function: new submissions raise `TaskCircuitOpenError` | this process's memory | `TASK_CIRCUIT_FAILURE_THRESHOLD`, `TASK_CIRCUIT_RECOVERY_SECONDS`, `TASK_CIRCUIT_FAILURE_WINDOW_SECONDS`, `TASK_CIRCUIT_PROBE_LEASE_SECONDS` |
| Messaging provider rotation | a channel provider that keeps failing leaves rotation; the channel's next provider takes its sends | per process | `MESSAGE_PROVIDER_FAILURES`, `MESSAGE_PROVIDER_COOLDOWN_SECONDS`, `MESSAGE_PROVIDER_ORDER` |

### What you see

- `hyperdjango_jobs_circuits_open` above zero, and `uv run hyper doctor
  --category jobs` WARNs on `jobs/circuits`, naming each held (queue, job
  class) and how many of its jobs wait.
- `uv run hyper jobs circuits list --open` — every circuit holding now.
- For tasks, `default_task_queue().get_all_circuit_breakers()` in the process.

### What to do

1. **Find the shared dependency.** Read one held class's last errors
   (`uv run hyper jobs jobs list --queue <queue>`, then `uv run hyper jobs jobs
   history <id>`): a storm whose classes all fail on the same host or the same
   SQLSTATE has one cause. Fix that, not the circuits.
2. **Leave the circuits alone while it is down.** A held job class is not
   losing work — its jobs wait in the queue. Each circuit sends one probe after
   its recovery window; a probe that fails holds it again, so the dependency is
   not hammered while it recovers.
3. **When it is back, let the probes close them** — within one recovery window
   — or close one by hand, the operator's "the dependency is back":
   `uv run hyper jobs circuits reset <queue> <job_name>`; its held jobs are
   claimed on the next claim.
4. **Redeliver what failed for good** before the circuit opened:
   `uv run hyper jobs dead-letters list --queue <queue>` to read them, then
   `uv run hyper jobs dead-letters retry --queue <queue> --job-name <name>`
   (`--dry-run` first). The other subsystems' dead letters are under
   `hyper messaging`, `hyper outcalls`, `hyper changefeed`, `hyper deadlines`
   and `hyper webhooks` (`dead-letters list|retry`).

A task circuit lives in one process: with several processes each opens and
probes on its own, and it ends with the process. Work whose failures should
hold every process at once belongs on a `JobQueue`
([Which background tool](tasks.md#which-background-tool)).

## The job engine

The job engine's own runbooks, each linked from the alert that fires it
(`services/pyjobby/alerts/jobs.rules.yml`), are in
[Jobs: operations § Runbooks](jobs/OPERATIONS.md#runbooks):

- [lost workers](jobs/OPERATIONS.md#runbook-lost-workers) — no live worker,
  workers dying, work reclaimed from a dead worker;
- [dead letters](jobs/OPERATIONS.md#runbook-dead-letters) — read, fix,
  `hyper jobs dead-letters retry` in one statement, or purge;
- [a circuit is open](jobs/OPERATIONS.md#runbook-a-circuit-is-open) — one
  job class held on one queue;
- [a schedule stopped firing](jobs/OPERATIONS.md#runbook-a-schedule-stopped-firing)
  — nothing running a scheduler, or the engine disabled it;
- [the database restarted or failed over](jobs/OPERATIONS.md#runbook-the-database-restarted-or-failed-over)
  — what workers do, what you see, the failover URL for the jobs database;
- [housekeeping failing](jobs/OPERATIONS.md#runbook-housekeeping-failing)
  and [hook errors](jobs/OPERATIONS.md#runbook-hook-errors).

Jobs API key rotation (`hyper jobs keys mint|list|revoke`) is in
[Jobs: the admin surface § Rotating keys](jobs/ADMIN_TOOLS.md#rotating-keys).
