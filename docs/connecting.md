# Connecting to PostgreSQL

Everything between your application and PostgreSQL goes through one native
driver and one connection URL. This page is the reference for both: every URL
parameter (honoured, or refused by name — none is ignored), TLS, Unix sockets,
failover across several hosts, Kerberos, password and service files, the
timeouts, how the pool keeps its connections healthy, cancelling a statement,
and how to see what the driver is doing.

Which variable names the database (`DATABASE_URL`, `HYPER_DATABASE_URL`,
`HyperApp(database=)`, the `PG*` set) is decided by one resolver:
[Database → Choosing the database](database.md#choosing-the-database-one-resolver).

## Quick start

```bash
HYPER_DATABASE_URL='postgresql://app:secret@db.internal:5432/shop?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.crt'
uv run hyper doctor --category database
```

`database/db_connect` connects with the same driver and settings the server
uses; `database/connection_security` reads back, from the server's side, how
the session arrived (TLS version and cipher, GSSAPI, the address, whether the
server is a standby); `database/pg_version` grades the server.

**PostgreSQL 18** is what the platform is built and tested against.
`hyper setup` runs on 15 or newer, but a versioned model's update and a
model's file-column replacement use PostgreSQL 18's `RETURNING OLD/NEW`, and
`sslnegotiation=direct` needs 17: `database/pg_version` fails below 15 and
warns below 18, naming what will not work.

### What a connect raises

| Exception | When |
| --------- | ---- |
| `RuntimeError` | the native extension is not built, or a query ran before `connect()` |
| `ValueError` | the URL or one of its parameters is refused (an unknown parameter, a value outside its choices, a contradiction); `hyperdjango.connparams` raises its subclass `ConnectionParameterError` |
| `OperationalError` (`hyperdjango.db`), server refused | PostgreSQL answered and refused the session: `sqlstate` is the SERVER's code — `3D000` the database does not exist, `28P01` the password is wrong, `28000` the role may not log in or no `pg_hba.conf` entry admits it, `53300` too many connections, `57P03` the server is starting or shutting down — and the message carries its own words (`database "shop" does not exist (SQLSTATE 3D000)`) |
| `OperationalError` (`hyperdjango.db`), no server answered | `sqlstate` is `08001`, and the message says why — `err=ConnectionRefused`, `err=TlsCertificateVerifyFailed: …`, `err=SocketTimedOut`, one outcome per host for a host list |

```python
from hyperdjango.database import Database
from hyperdjango.db import OperationalError

db = Database("postgresql://app@db.internal/shop?sslmode=verify-full")
try:
    await db.connect()
except ValueError as exc:
    print("fix the URL:", exc)
except OperationalError as exc:
    if exc.sqlstate == "08001":
        print("no server answered:", exc)  # network, DNS, TLS, timeout
    else:
        print("the server refused:", exc.sqlstate, exc.server_message)
```

Both are `OperationalError` — the connect failed either way — so code that
only needs "could not connect" catches the one class; code that must tell a
missing database from a wrong password from an unreachable host branches on
`sqlstate`. A pool that grows later (a connection opened for an acquire after
`connect()`) raises the same way.

Every message that names a connection string names it last, after
`; connection string: `, with the password withheld:

```
Failed to connect to database (err=ConnectionRefused, after 23 attempt(s), 9451ms, budget 10000ms; hosts: db-a:5432 ConnectionRefused; db-b:5432 ConnectionRefused); connection string: postgresql://app:<redacted>@db-a:5432,db-b:5432/shop
```

What is withheld: the password (userinfo, `password=`, `sslpassword=`), and
the credentials a malformed string puts where a NAME goes — a user name typed
as `name:password` (`?user=svc:secret`, `svc%3Asecret@host`: what follows the
colon), and userinfo written into the database name
(`postgresql://host:5432/svc:secret@db2/orders`: its password). The server
echoes those names when it refuses the session (`role "svc:..." does not
exist`), so a refusal's words are redacted the same way before they reach an
error. The Python twin is `hyperdjango.urlsafe.redact_url_password`.

## The connection URL

The native driver honours or refuses every query parameter on a connection
URL by name. Parameters mean what libpq says they mean
(<https://www.postgresql.org/docs/current/libpq-connect.html>); the one parser
is `zig/src/dsn.zig`, and `hyperdjango.connparams.SUPPORTED_PARAMETERS` is the
same list, read from it.

### The address

| Form                                                | Meaning |
| --------------------------------------------------- | ------- |
| `postgresql://user:password@host:port/dbname`       | One TCP host. IPv6 in brackets: `[::1]:5432`. `postgres://` is the same. |
| `postgresql://user@a:5432,b:5433/dbname`            | Several hosts, tried in order ([failover](#failover-several-hosts)). |
| `postgresql://user@%2Fvar%2Frun%2Fpostgresql/db`    | A Unix-domain socket directory (percent-encoded); the socket is `<dir>/.s.PGSQL.<port>`. |
| `user`, `password`, `dbname`, `host`, `port`        | The same, as query keywords: `?host=/var/run/postgresql`, `?host=a,b&port=5432` (one port for all) or `&port=5432,5433` (one each). A value contradicting the authority is refused. |
| `hostaddr`                                          | A numeric IPv4/IPv6 address (a comma list, one entry per host; an empty entry leaves its host to be looked up). The connection goes to the address with no name lookup; `host` is still the name `verify-full` checks the certificate against, the SNI sent and the password file's key, as libpq. A host list not as long as the hostaddr list, or an entry that is not a numeric address, is refused by name; `verify-full` with a hostaddr and no host is refused ("host name must be specified for a verified SSL connection"). |

A URL that names **no database** (in its path, as `?dbname=`, or through a
`service`) is refused rather than connecting to a role-named default. Every
URL component is percent-decoded, as libpq decodes it.

### Environment variables: one rule

The URL is the one authority. Before it reaches the driver, the platform
fills each of the user, password, host and port that it leaves out — each on
its own, as libpq does — from `PGUSER`, `PGPASSWORD`, `PGHOST` and `PGPORT`,
then from the OS user (`$USER`) and `localhost`, falling back to the role
`postgres`. So a URL naming its user and host still takes `PGPASSWORD` when it
names no password, and `PGPORT` when its one host names no port. What the URL
says anywhere counts as said (`?user=`, `?host=`), and a URL naming a
`service` is left to the service section. This happens in one place,
`hyperdjango.conf.fill_url_auth`.

Nothing else is read from the `PG*` family: `PGSSLMODE`, `PGSERVICE`,
`PGTARGETSESSIONATTRS` and the rest are not consulted — put the parameter on
the URL. The environment otherwise only locates files (`$HOME`,
`$PGPASSFILE`, `$PGSERVICEFILE`, `$PGSYSCONFDIR`) and, for Kerberos, the
GSSAPI library's own variables (`KRB5CCNAME`, `KRB5_CONFIG`). With no
database URL at all, a set `PGDATABASE` (plus any of `PGHOST`/`PGPORT`/
`PGUSER`/`PGPASSWORD`) is assembled into one — the last step of
[the resolver](database.md#choosing-the-database-one-resolver).

### Building a URL from parts

`hyperdjango.connparams` is the one helper: `connection_url(host=, port=,
dbname=, user=, password=, params=)` and `merge_connection_parameters(url,
params)` refuse an unsupported key, and one contradicting the URL, by name;
`connect_parameters(mapping)` takes libpq's keywords only, and refuses another
driver's spelling of one naming the keyword to write (`database` → `dbname`,
`ssl` → `sslmode`, `direct_tls` → `sslnegotiation`, `server_settings` /
`command_timeout` → `options`). The Django backend builds its URL through it
(a `HOST` that is a socket directory or a host list works), and so do the job
engine's `[db_params]` and `JobClient.create(host=..., **connect_params)`.

```python
from hyperdjango.connparams import connection_url

url = connection_url(
    host="db-a,db-b",
    port=5432,
    dbname="shop",
    user="app",
    params={"sslmode": "verify-full", "target_session_attrs": "read-write"},
)
```

## TLS

The driver speaks TLS through OpenSSL 3 (`hyper doctor --category build`
names the OpenSSL the extension runs on).

| Parameter                                             | Meaning |
| ----------------------------------------------------- | ------- |
| `sslmode`                                             | `disable` clear text; `allow` clear text, TLS if the server refuses that; `prefer` (the default, as libpq) TLS, clear text from a server without it or that refuses the TLS session; `require` TLS or nothing (chain not verified unless a root certificate file exists — then it is, as libpq); `verify-ca` chain verified; `verify-full` chain and host name/IP verified. |
| `sslrootcert`                                         | Root certificates; default `~/.postgresql/root.crt`. `system` is the platform trust store and needs `verify-full` (alone it implies it, as libpq 16+). |
| `sslcert`, `sslkey`, `sslpassword`                    | Client certificate and key; defaults `~/.postgresql/postgresql.crt` / `.key` when present. A key with group/world access is refused (libpq's rule). An encrypted key without `sslpassword` is refused, never prompted for. |
| `sslcertmode`                                         | `allow` (default), `disable`. `require` is refused. |
| `sslnegotiation`                                      | `postgres` (SSLRequest) or `direct` (PostgreSQL 17+ direct TLS, ALPN `postgresql`; needs `require` or stronger). |
| `sslsni`                                              | `1` (default) sends the host name as SNI; never for an address. |
| `ssl_min_protocol_version`, `ssl_max_protocol_version` | `TLSv1` … `TLSv1.3`; default minimum `TLSv1.2`. |
| `sslcompression`                                      | `0` only. |
| `channel_binding`                                     | `prefer` (default) binds SCRAM to the TLS session when the server offers SCRAM-SHA-256-PLUS; `require` refuses any authentication that is not so bound; `disable`. The binding hashes the server certificate with its signature's digest (RSA-PSS: the hash its parameters name, as libpq); a certificate whose signature names no digest (Ed25519, Ed448) gives no end point, so a server offering PLUS with one is refused before anything is sent — `ChannelBindingRequired` under `require`, `ChannelBindingUnavailable` under `prefer` (connect with `channel_binding=disable` to authenticate unbound), as libpq refuses it. |
| `sslcrl`, `sslcrldir`                                 | Certificate revocation lists: a PEM file of CRLs, and a directory of them under `openssl rehash` names (`<hash>.r0`). Checked whenever the chain is verified: with a root certificate FILE, and — a named list only — with `sslrootcert=system` (where libpq skips it; `~/.postgresql/root.crl` belongs with `root.crt` and is not read there); with neither named, `~/.postgresql/root.crl` is used when it exists beside a root file. With a list loaded every certificate of the chain needs a CRL from its issuer (libpq's CRL_CHECK + CRL_CHECK_ALL), and a revoked server certificate fails the handshake: `err=TlsCertificateVerifyFailed: certificate verify failed: certificate revoked`. Where libpq silently skips a list it cannot load, a named list that is missing or unreadable — or a `root.crl` that exists and does not load — is refused by name (`TlsRevocationListUnreadable`). `sslcrl` reads CRLs only: a certificate in the file is never taken as a trust anchor. |

The root certificates, CRLs, client certificate and key are **read once per
pool**, by its first connection that negotiates TLS — which is
`Database.connect()`'s own first connection whenever the server offers TLS,
so a missing or unusable file fails `Database.connect()` naming it. A server
that answers the SSLRequest with `N` (no TLS) makes the pool read no file and
build no TLS context, as libpq does. The TLS handshake runs under the
connect's one deadline. A failure says what OpenSSL said:
`err=TlsCertificateVerifyFailed: certificate verify failed: hostname
mismatch`. Because the files are read once, a rotated certificate, key or CRL
reaches a running process only when it restarts
([Runbooks → Certificate, CRL and password-file rotation](runbooks.md#certificate-crl-and-password-file-rotation)).

`sslmode=prefer`, the default, does not protect against an attacker on the
network: it falls back to clear text, and it does not verify whom it is
talking to. Across any network you do not own, use `verify-full`.
`database/connection_security` warns about a session to a non-local server
that is neither TLS- nor GSS-encrypted.

### Recipe: verify-full against a managed PostgreSQL

Managed services (RDS, Cloud SQL, Azure, and the like) sign their server
certificates with their own CA, published as a bundle. Install the bundle
where the service user can read it and name it:

```bash
HYPER_DATABASE_URL='postgresql://app@shop.abc123.eu-west-1.rds.amazonaws.com:5432/shop?sslmode=verify-full&sslrootcert=/etc/ssl/certs/rds-global-bundle.pem'
```

A provider whose certificate chains to a publicly trusted CA needs no bundle:
`sslrootcert=system` (the platform trust store; implies `verify-full`). Use
the host name the certificate was issued for — connecting by address with
`verify-full` fails the name check (give the name as `host` and the address
as `hostaddr` when you must skip DNS). After deploying, confirm from the
server's side:

```bash
uv run hyper doctor --category database   # connection_security: TLS TLSv1.3 (...)
```

### Recipe: client certificates

```bash
HYPER_DATABASE_URL='postgresql://app@db.internal/shop?sslmode=verify-full&sslrootcert=/etc/myapp/db-ca.crt&sslcert=/etc/myapp/client.crt&sslkey=/etc/myapp/client.key'
chmod 600 /etc/myapp/client.key    # a key others can read is refused
```

An encrypted key needs `sslpassword=` (keep the URL in the 0600 environment
file the unit loads, not in a world-readable unit). In `pg_hba.conf` the
server asks for the certificate with `hostssl ... cert` or
`clientcert=verify-full`.

### Recipe: direct TLS (PostgreSQL 17+)

```bash
HYPER_DATABASE_URL='postgresql://app@db.internal/shop?sslmode=verify-full&sslnegotiation=direct&sslrootcert=/etc/myapp/db-ca.crt'
```

The connection starts with the TLS handshake (ALPN `postgresql`), saving the
SSLRequest round trip; a server older than 17 refuses it.

### Recipe: revocation lists

```bash
HYPER_DATABASE_URL='postgresql://app@db.internal/shop?sslmode=verify-full&sslrootcert=/etc/myapp/db-ca.crt&sslcrl=/etc/myapp/db-ca.crl'
```

Every certificate of the chain then needs a CRL from its issuer — a list
covering only the leaf's issuer fails a chain with an intermediate.

### How the extension gets OpenSSL

The extension links OpenSSL 3 dynamically. A release wheel carries its own
copy ([Building and releasing](building.md#release-wheels-carry-their-own-openssl));
a source build links the build host's
([Building and releasing → Requirements](building.md#requirements)).

## Unix-domain sockets

```bash
HYPER_DATABASE_URL='postgresql://app@%2Fvar%2Frun%2Fpostgresql/shop'
HYPER_DATABASE_URL='postgresql:///shop?host=/var/run/postgresql&user=app'
```

A Unix-domain socket takes none of the TCP options (keepalive, the user
timeout, `TCP_NODELAY`): there is no network between its ends. As in libpq, it
is never encrypted, whatever `sslmode` says, and GSS encryption is not asked
for. A password file matches a socket in `/tmp` as `localhost`.

## Failover: several hosts

| Parameter              | Meaning |
| ---------------------- | ------- |
| `target_session_attrs` | `any` (default), `read-write`, `read-only`, `primary`, `standby`, `prefer-standby`, decided from the server (`pg_is_in_recovery()`, `transaction_read_only`) after it authenticates. |
| `load_balance_hosts`   | `disable` (in order) or `random` (shuffled per connect). |

Hosts are tried in order under the connect's one deadline
(`CONNECT_TIMEOUT_MS`), each given an equal share of what is left. A host that
cannot be reached, drops the connection during the handshake, or is the wrong
kind passes the connect on; a server that refuses the session (bad password,
unknown database) or a TLS failure ends it — the remaining hosts are not
tried, as libpq. Every reconnect of a pool goes through the same selection,
and a connect that fails for a transient reason (refused, timed out) runs the
selection again with backoff until the budget is spent.

### Recipe: a primary and a standby

```bash
HYPER_DATABASE_URL='postgresql://app@db-a:5432,db-b:5432/shop?target_session_attrs=read-write&sslmode=verify-full&sslrootcert=/etc/myapp/db-ca.crt'
```

Each new connection lands on whichever host accepts writes. A read replica
pool asks for `target_session_attrs=standby` (or `prefer-standby` to fall back
to the primary) and is a second `Database` ([Multi-database](multi-db.md)).

What the application sees when the primary fails over:

- A statement in flight on the lost primary raises `OperationalError` once
  — SQLSTATE `08006` when the connection dropped mid-statement, or the
  server's `57P01` when it was shut down around the session; its transaction
  is gone, and the driver never sends it again — retrying is the
  application's decision.
- The broken connection is replaced, through host selection; so is every
  idle one, at its next hand-out ([the idle check](#the-pools-connections)).
  The next statement reconnects and lands on the new primary — outside a
  transaction. Inside one, the transaction's remaining statements (its
  `COMMIT` included) are refused unsent with `TransactionConnectionLost`
  (`08H01`) until `ROLLBACK` ends it, never run on the new connection outside
  the transaction ([Transactions → Lost Connections](transactions.md#lost-connections)).
- A connection still open to an old primary that stayed up read-only is
  rotated by `POOL_MAX_LIFETIME_SECONDS` / `POOL_MAX_QUERIES`
  ([below](#the-pools-connections)); until then its writes fail with
  SQLSTATE `25006`.

The step-by-step operator procedure is
[Runbooks → Database failover](runbooks.md#database-failover).

### Sizing CONNECT_TIMEOUT_MS for a host list

`CONNECT_TIMEOUT_MS` (default 10 s) is the whole budget of one connect: name
resolution, TCP, TLS or GSS negotiation, authentication and the
`target_session_attrs` probe, for every host of the list. A host that refuses
at once costs nothing and the next is tried; a host that swallows packets
(powered off, a black-holed address) holds the connect for its share — with
two hosts and 10 s, five seconds pass before the second is tried. So size it
as **hosts × the slowest healthy handshake you accept**, with room for a
retry: three hosts behind a regional network at about one second each want
`HYPER_CONNECT_TIMEOUT_MS=6000` or more. The keepalive settings
(`DB_TCP_KEEPALIVE*`, `DB_TCP_USER_TIMEOUT_MS`) decide how soon an
established connection to a vanished host is noticed; this budget decides how
soon a new one gives up.

## Kerberos (GSSAPI)

| Parameter       | Meaning |
| --------------- | ------- |
| `gssencmode`    | `prefer` (the default, as a libpq built with GSSAPI): on a TCP connection, when this process has Kerberos credentials (a credential cache with time left), ask for GSS encryption first; a server that answers `N` keeps the connection for the next method (`sslmode`), and an exchange that fails or a GSS-encrypted session the server refuses is retried without GSS on a new connection. No credentials, a Unix socket, `channel_binding=require` or no GSSAPI library: no GSS encryption, nothing asked. `require`: GSS encryption or nothing — refused by name with no library (`GssUnavailable`), no credentials (`GssNoCredentials`), on a Unix socket (`GssEncryptionUnixSocket`) or when the server answers `N` (`GssRefusedByServer`). `disable`: never. A GSS-encrypted connection is not wrapped in TLS too, whatever `sslmode` says (libpq's rule). |
| `krbsrvname`    | The service part of the server's principal, `krbsrvname@host` (default `postgres`); the host is the connection's host NAME (a `hostaddr` target's name, or its address when it gave none). At most 63 bytes, no `@` or `/`. |
| `gsslib`        | `gssapi` (or empty). `sspi` is Windows's library and refused by name. |
| `gssdelegation` | `1` delegates the client's credentials to the server (`pg_stat_gssapi.credentials_delegated`; the server keeps them under `gss_accept_delegation = on`); `0` (default) does not. |

The same credentials authenticate a server that asks for GSSAPI
(`AuthenticationGSS`, `gss` in `pg_hba.conf`) on a connection that is not
GSS-encrypted, and `AuthenticationSSPI` is answered through GSSAPI as a libpq
without SSPI answers it. AuthenticationOk before the exchange has
authenticated the server is refused (`GssMutualAuthIncomplete`).
`gssencmode=require` with `channel_binding=require` is refused: a
GSS-encrypted connection never has the TLS session the binding needs.

The library is the host's — GSS.framework on macOS, `libgssapi_krb5.so.2`
(MIT, then Heimdal's `libgssapi.so.3`) on Linux — loaded with `dlopen` at the
first connection that needs it, never linked: the extension loads on a host
without it, `prefer` then asks for nothing, and a connection that needs
GSSAPI is refused naming the library it looked for. Every library call that
may reach the KDC runs under the connect's one deadline (`GssTimedOut`);
every token and packet is bounded — a server token over 65532 bytes
(`GssTokenTooLarge`), a packet over PostgreSQL's 16384 (`GssPacketTooLarge`),
a packet without confidentiality (`GssNotConfidential`) are refused by name.
A cancel of a GSS-encrypted session is sent GSS-encrypted to the same
principal. A failure says what the library said: `err=GssInitFailed: could
not initiate the GSSAPI security context: …`.

The `prefer` credential check is libpq's, made for a new connection; it costs
what the library's `gss_acquire_cred` costs (measured on macOS's
GSS.framework with no ticket: about 5 ms and a round trip to the credential
daemon; MIT's: about 1 ms). A "no credentials" answer is reused for one
second by the connections asking the same question (the same `KRB5CCNAME`),
so a pool opening many connections at once asks once; a ticket obtained with
`kinit` is seen within that second, and an answer that credentials exist is
never reused. The library calls run on a few threads that live for the
process, not a thread per connection. A deployment that never uses Kerberos
can set `gssencmode=disable` and make no GSSAPI call at all.

The GSSAPI path is verified end to end against an MIT KDC and a
PostgreSQL 18 built with GSSAPI, with macOS's GSS.framework as the client.
Linux's `libgssapi_krb5` is loaded the same way but has not been run in that
test; check a Linux deployment's first connection with
`database/connection_security`, which reads `pg_stat_gssapi`.

### Recipe: a Kerberos deployment

1. **The server.** PostgreSQL built with GSSAPI, its keytab
   (`krb_server_keyfile`) holding `postgres/db.internal@EXAMPLE.COM`, and a
   `pg_hba.conf` line that accepts only GSS-encrypted sessions:

    ```
    hostgssenc  shop  app@EXAMPLE.COM  10.0.0.0/8  gss include_realm=1 krb_realm=EXAMPLE.COM
    ```

2. **The library on the application host.** Debian/Ubuntu:
   `apt-get install libgssapi-krb5-2 krb5-user`; RHEL/Alma: `krb5-libs
   krb5-workstation`; macOS has GSS.framework. The library is loaded at the
   first connection that needs it, so a missing one fails at connect, not at
   import — `gssencmode=require` makes that failure name it
   (`GssUnavailable`).
3. **A credential cache the service can read.** Give the service its own
   cache file and keep a ticket in it from a keytab:

    ```ini
    # /etc/systemd/system/myapp.service.d/kerberos.conf
    [Service]
    Environment=KRB5CCNAME=FILE:/run/myapp/krb5cc
    Environment=KRB5_CONFIG=/etc/krb5.conf
    ```

    ```bash
    # as the service user, before the app starts and then on a timer well
    # inside the ticket lifetime (a systemd timer, cron, or k5start)
    kinit -k -t /etc/myapp/app.keytab app@EXAMPLE.COM
    ```

    MIT Kerberos can also obtain credentials straight from a client keytab
    (`KRB5_CLIENT_KTNAME=/etc/myapp/app.keytab`), with no `kinit` and no
    renewal timer. The driver asks through `gss_acquire_cred`, which is where
    MIT applies it, but that path is not exercised by the platform's tests:
    use the `kinit` timer unless you have confirmed the client keytab with
    `database/connection_security` on your hosts.
4. **The URL.**

    ```bash
    HYPER_DATABASE_URL='postgresql://app%40EXAMPLE.COM@db.internal:5432/shop?gssencmode=require'
    ```

    `require` makes a missing ticket an error (`GssNoCredentials`) instead of
    a quiet fall back.

**Ticket expiry.** Under the defaults (`gssencmode=prefer`, `sslmode=prefer`),
a process whose ticket has expired makes its new connections without GSS —
and, against a server without TLS, in clear text, with no error. Existing
connections are unaffected (the ticket is checked at connect), so the change
shows up only as connections are replaced. Use `gssencmode=require` (or
`sslmode=verify-full` as the protection that does not depend on the ticket),
renew the ticket well before it ends, and keep `pg_hba.conf` on `hostgssenc`
so the server refuses a session that is not GSS-encrypted.

## Password and service files

| Parameter                 | Meaning |
| ------------------------- | ------- |
| `passfile`                | When the URL names no password (an empty one, `user:@host` or `password=`, names none, as libpq): `passfile`, else `$PGPASSFILE`, else `~/.pgpass`, matched by libpq's rules per host (a socket in `/tmp` matches `localhost`). A file with group/world access is REFUSED by name (libpq warns and ignores it; ignoring it ends in an authentication failure that no longer says why). |
| `service`, `servicefile`  | A section of `servicefile`, else `$PGSERVICEFILE`, else `~/.pg_service.conf`, then `$PGSYSCONFDIR/pg_service.conf`, supplies every parameter the URL does not set. A section key this driver does not support is refused by name. |

Both files are read when the pool is opened (before it connects), up to
64 KiB, and not again: a rotated password in the file reaches a running
process when it restarts. A `PGPASSWORD` in the environment fills the URL's
password first ([the rule](#environment-variables-one-rule)), so the password
file is consulted only when neither the URL nor `PGPASSWORD` names one.

```bash
# ~/.pg_service.conf (or $PGSERVICEFILE)
[shop]
host=db-a,db-b
port=5432
dbname=shop
user=app
target_session_attrs=read-write
sslmode=verify-full
sslrootcert=/etc/myapp/db-ca.crt
```

```bash
HYPER_DATABASE_URL='postgresql:///?service=shop&passfile=/etc/myapp/pgpass'
```

## Settings, startup parameters and refusals

| Parameter                                 | Meaning |
| ----------------------------------------- | ------- |
| `options`                                 | libpq's: `-c name=value` settings (also `-cname=value`, `--name=value`), each a startup parameter. Any other switch is refused. |
| `search_path`                             | The schema. Precedence: an explicit `Database(search_path=)` argument, then this parameter, then a `-c search_path` in `options`. |
| `application_name`, `fallback_application_name` | Startup parameter (the fallback only when no `application_name`). |

Refused by name, saying why: `connect_timeout` and the `keepalives*` /
`tcp_user_timeout` family, each naming the platform setting that owns it and
its environment spelling (`CONNECT_TIMEOUT_MS` / `HYPER_CONNECT_TIMEOUT_MS`,
`DB_TCP_KEEPALIVE*`, `DB_TCP_USER_TIMEOUT_MS`), `sslkeylogfile`,
`requirepeer`, `require_auth`, `gsslib=sspi` (Windows only), `replication`,
`client_encoding`, protocol versions, and anything unknown. `timezone` is
always UTC (the TIMESTAMPTZ decoder depends on it).

## Timeouts

| Bound | Setting | What it bounds | When it runs out |
| ----- | ------- | -------------- | ---------------- |
| Connect | `CONNECT_TIMEOUT_MS` (10 s) | one whole connect: DNS, TCP, TLS/GSS, authentication, the `target_session_attrs` probe, every host of a list, and the retries within it | `OperationalError` `08001` (no server answered in time), naming each host's outcome |
| Waiting for a connection | `DB_POOL_ACQUIRE_TIMEOUT_MS` (10 s) | how long a statement waits for a pooled connection another thread holds | `OperationalError` `53300`, message `PoolAcquireTimeout` |
| A pool smaller than its pinning threads | — | every connection is owned for life by a thread (a native request worker), so no wait could end | `OperationalError` `53300` at once, message `Pool undersized` — raise `POOL_SIZE` or let it derive ([Pool](pool.md#how-the-pool-is-sized)) |
| A statement, every connection | `QUERY_TIMEOUT_MS` (`none`) | PostgreSQL's `statement_timeout`, a startup parameter on every connection of the pool | `QueryCanceled` (`57014`) |
| A statement, one transaction | `db.transaction(statement_timeout_seconds=)` / `db.set_statement_timeout(seconds)` | `SET LOCAL statement_timeout` for that transaction only | `QueryCanceled` (`57014`); the transaction rolls back |
| A silent peer | `DB_TCP_KEEPALIVE` (on), `DB_TCP_KEEPALIVE_IDLE_SECONDS`, `DB_TCP_KEEPALIVE_INTERVAL_SECONDS`, `DB_TCP_KEEPALIVE_COUNT`, `DB_TCP_USER_TIMEOUT_MS` | how long an established connection to a vanished host (partition, crash, NAT drop) looks alive while the driver waits on it | the read ends; `OperationalError` `08006` |

A URL can carry the statement timeout in libpq's spelling,
`?options=-cstatement_timeout%3D30000`, when `QUERY_TIMEOUT_MS` is unset;
giving both with different values is refused rather than one silently
winning. The connect and acquire budgets and the `DB_TCP_*` settings are
pulled by the driver each time a pool is opened. Every setting is in the
[settings reference](settings.md#complete-reference).

## The pool's connections

A `Database` is one native pool. Its size comes from one resolver
(`min_size`/`max_size` arguments, else `POOL_MIN_SIZE`/`POOL_SIZE`, else
derived from the worker count — [Pool → How the pool is sized](pool.md#how-the-pool-is-sized)).
`min_size` connections open at `connect()`; the rest open on demand. Each
native request worker keeps one connection for its life; other threads take
one per statement and give it back, and
[`hold_connection()`](database.md#holding-one-connection-for-a-block) keeps
one for a block.

- **Checked before every hand-out.** An idle connection — a pooled one, or a
  worker thread's own — is checked with one non-blocking peek of its socket
  before it is used. A healthy idle connection has nothing to say; one whose
  server process was terminated, restarted or failed over has a FATAL message,
  EOF or a hang-up waiting, and is closed and replaced (through host
  selection) before the statement is sent. So after a PostgreSQL restart or a
  failover, no thread's next statement fails on a connection that died while
  it sat idle. The peek costs a syscall and never waits; over TLS a session
  ticket on the socket is not mistaken for the server speaking.
- **Rotated by age and use.** `POOL_MAX_LIFETIME_SECONDS` (3600) and
  `POOL_MAX_QUERIES` (10000) close and replace a connection that has served
  its time — a pooled one when it comes back, and a worker thread's own
  before that thread's next statement, but only while it is idle: never
  inside a transaction block. `none` turns that rotation off (`0` is
  refused). This is what moves
  a connection off an old primary that stayed up read-only after a
  switchover.
- **Reset on give-back.** A connection going back to the pool has its session
  reset (`RESET ALL; CLOSE ALL; UNLISTEN *`); one whose reset fails is
  replaced.
- **Replaced when broken.** A connection that fails mid-statement is closed;
  the statement raises `OperationalError` (`08006`) and is not re-sent.

Each replacement is counted by reason in
`hyperdjango_db_connections_replaced_total{reason}`
([observability](#observing-the-driver)).

## Cancelling a statement

A cancelled await cancels the statement ON THE SERVER — when the operation
was offloaded. An operation offloaded from a multiplexing event loop (the
shared WebSocket loop pool, a job fleet's loops — `mark_loop_multiplexing`)
whose awaiting task is cancelled — `task.cancel()`, `asyncio.timeout(...)`,
`asyncio.wait_for(...)`, a job's deadline — sends PostgreSQL a CancelRequest
for the statement in flight, as libpq 17+ (`PQcancelBlocking`) and asyncpg
do:

- to the address the session's socket is connected to (or its Unix-domain
  socket), never the host name resolved again or another host of a list;
- over TLS when the session is (the same verification, client certificate and
  SNI, by the same negotiation, SSLRequest or direct), GSS-encrypted when the
  session is, in clear text when it is not;
- with the key the server gave at startup — 4 bytes (protocol 3.0) up to 256
  (3.2); a BackendKeyData outside that range is refused at connect
  (`BackendKeyDataInvalid`);
- from a canceller thread, under the pool's connect budget, never from the
  loop.

### What the caller sees

| Where the statement runs | `task.cancel()` / `asyncio.timeout()` | The statement |
| ------------------------ | ------------------------------------- | ------------- |
| Offloaded (a multiplexing loop: the shared WebSocket loops, a job fleet's loops) | `CancelledError` (`TimeoutError` from `asyncio.timeout`) at once | cancelled on the server (`57014`); an autocommit statement's effects are not kept; the connection goes back to the pool clean |
| Offloaded, inside `db.transaction()` | `CancelledError` once the statement has ended | cancelled on the server; the transaction rolls back |
| **Inline** (a native HTTP request handler, a script, a test — a single-flow loop) | nothing while the statement runs; the cancellation lands at the task's next real suspension — which may come after the `asyncio.timeout()` block has ended, and then nothing is raised at all | **not cancelled**: it runs to its end, and an autocommit statement commits |

An inline operation runs on the loop's own thread as a plain call: the loop
does not run, so neither does the timer `asyncio.timeout()` armed, until the
task next truly waits on something. On every native HTTP handler,
`asyncio.timeout()` around a query therefore does not stop the query. Bound a
statement there with the server's own timeout: `QUERY_TIMEOUT_MS` for every
connection, or for one transaction:

```python
async with db.transaction(statement_timeout_seconds=2.0):
    rows = await db.query("SELECT * FROM report_rows WHERE account_id = $1", account_id)
```

A statement past it raises `QueryCanceled` (SQLSTATE `57014`) whichever way it
runs, and the transaction rolls back
([Transactions → Statement Timeouts](transactions.md#statement-timeouts)).

### The details

The statement ends with SQLSTATE 57014 and the operation's thread reads it to
ReadyForQuery like any error: the connection goes back to the pool clean (a
query, pipeline, `copy_from`, `copy_to`, a statement inside a transaction —
which rolls back). The connection is not handed on until the cancel is
resolved (the server closed the cancel connection), so a cancel that arrives
after its statement finished lands on an idle server process, which ignores
it, and never on the next statement the connection runs (libpq's known race).
A cancel asked for before the operation started, or between its statements,
refuses the next statement it would start — it is never sent.

A statement can take more than one round trip: its first run on a connection
is Parse + Describe, then Bind + Execute (and a result type the pool has not
met yet — `void`, an enum, a domain, an extension's type — is read from the
catalogue in between, on a connection of its own); an `execute_many` sends
its rows in batches. Between rounds the server process is idle, and
PostgreSQL drops a cancel that reaches an idle process. So a cancel sent while
a statement is in flight refuses the statement's next round: it ends in
SQLSTATE 57014 (`canceling statement due to user request: the cancel reached
the server between the statement's round trips, so its next round was not
sent`) and the rest of it never runs.

The CancelRequest itself can still be lost the way libpq's can: one that
reaches the server before the statement's first bytes do finds the process
idle. A `QUERY_TIMEOUT_MS` bounds a statement whatever happens to its caller.
A cancel that cannot be delivered is logged (`a statement's cancel request
was not delivered: ...`) and counted.

## Observing the driver

### `pool_stats()`

`db.pool_stats()` returns what the native pool holds now:

| Key | Meaning |
| --- | ------- |
| `total`, `available`, `in_use`, `missing` | the pool's size (its slots); connections free; checked out; and slots with no connection behind them — not opened yet (they open on demand) or closed and not yet reopened. `in_use = total - available - missing` |
| `thread_owned` | connections owned for life by worker threads |
| `waiters`, `max_waiters` | threads waiting for a connection now, and the most at once |
| `wait_count`, `wait_total_ns`, `wait_max_ns` | waits for a connection, their total and longest duration |
| `acquire_count`, `timeout_count` | connections handed out, and waits that ran out (`PoolAcquireTimeout`) |
| `closed_count` | connections closed (each replaced, broken or rotated) |
| `stale_release_count` | give-backs refused because their lease was not the checkout's |
| `acquire_timeout_ms`, `connect_timeout_ms` | the two budgets as the pool holds them |
| `database`, `search_path` | the database, and the schema the pool's connections start in (`""` for the server's default) |
| `host` | the host of the target the newest connection reached (`host:port`, or a socket directory) — a failover list's current server; `""` before the first connect |
| `tls`, `tls_version`, `gss` | whether the newest connection is TLS (`TLSv1.3`; `""` in clear text) or GSS-encrypted |
| `registry_index`, `generation`, `pools_registered`, `active_handle` | the pool's place in the native registry |

`db.max_size`, `db.min_size` and `db.capacity` (the size and the rule that
produced it) are attributes of the `Database`.

### Metrics

With telemetry on ([Telemetry](telemetry.md)), the scrape carries, per pool
alias, `hyperdjango_pool_*` gauges sampled from `pool_stats()`
([Pool → Prometheus](pool.md#prometheus)), and the driver's own counters:

| Series | Labels |
| ------ | ------ |
| `hyperdjango_db_connect_failures_total` | `reason`: `dns`, `refused`, `timeout`, `tls`, `gss`, `server_refused` (authentication, an unknown database), `not_target_session` (no host was the kind `target_session_attrs` asked for), `other` |
| `hyperdjango_db_connections_replaced_total` | `reason`: `broken` (it failed mid-statement), `server_closed` (the server ended the session while it sat idle — found by the check before use), `lifetime`, `queries`, `reset_failed` (its session reset failed) |
| `hyperdjango_db_cancel_total` | `result`: `sent` (a CancelRequest for the statement in flight), `pending` (its next statement refused), `finished` (nothing left to cancel), `failed` (not delivered) |

`hyperdjango.database.cancel_stats()` returns the same cancel counts for this
process as a `CancelStats` (`sent`, `pending`, `finished`, `failed`), with or
without telemetry.

### Notes and doctor checks

The driver keeps a bounded ring of notes about connects — a handshake that
gave up, how many attempts and how long it took — and the platform writes
them through its logger as WARNINGs (`database driver: newConnection:
handshake FAILED err=ConnectionRefused (after 23 attempt(s), 9451ms, budget
10000ms)…`), on every telemetry drain tick and whenever a connect fails. A
note never carries a host, user or database: the raised error names the
target, redacted.

| Check | What it says |
| ----- | ------------ |
| `config/database_url_format` | the resolved URL parses, every host of a failover list included |
| `database/db_connect` | a connect with the server's settings succeeds within `CONNECT_TIMEOUT_MS` |
| `database/connection_security` | how the session arrived, from the server: TLS version and cipher (`pg_stat_ssl`), GSSAPI (`pg_stat_gssapi`), the address, and whether the server is in recovery; WARN for clear text to a non-local server or a standby |
| `database/pg_version` | FAIL below 15, WARN below 18 |
| `database/pool_stats` | the pool's counters; WARN when none is available |

The full list is the [doctor reference](doctor.md).

## Diagnosing the environment: `hyper db doctor`

`hyper doctor --category database` grades a configuration the application
already connects with. When nothing connects at all, `hyper db doctor` walks
the links underneath in dependency order and stops at the first broken one with
the fix for it, instead of the downstream `Failed to connect to database`:

```bash
uv run hyper db doctor                                        # the URL the settings resolve
uv run hyper db doctor --database postgresql://app@db.internal:5432/shop
```

It prints the URL it dialed (password withheld) and where that URL came from —
the `--database` flag, the settings resolution (`HYPER_DATABASE_URL`,
`DATABASE_URL`, the `PG*` set), or, with nothing configured, a development
default on `localhost` — then one line per check:

| Check | Fails when |
| ----- | ---------- |
| TCP reachability | nothing listens at the URL's host and port (nothing after it runs) |
| Authentication (TCP) | the role cannot log in, connecting to the `postgres` maintenance database so a missing target database does not hide it; the refusal is classified (password or SCRAM rejected, unknown role, refused, timed out) with the matching fix |
| Target database | the database the URL names does not exist (`createdb <name>`) |
| CREATEDB privilege | the role can neither create databases nor is a superuser |
| Create/drop round-trip | creating and dropping a scratch database fails |
| Extension `<name>` | a declared extension (`hyper db extensions list`) has no binary on the server — a warning |
| `max_connections` | below what the full parallel test suite needs — a warning |

The probes use the same native driver the server does. It exits `0` when every
check that is not a warning passes and `1` otherwise; fix the first `✗` and run
it again. Every `hyper db` command is listed in the
[CLI reference](cli.md#commands-overview).
