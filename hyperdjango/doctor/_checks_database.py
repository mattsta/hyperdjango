"""Doctor checks: Database Connectivity."""

import asyncio
import subprocess
import time
from fractions import Fraction
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_configure,
    _db_pool_stats,
    _db_query,
    _db_stmt_cache_stats,
)
from hyperdjango.auth.user import RBAC_MODELS
from hyperdjango.conf import get_setting, resolve_database_url, split_search_path
from hyperdjango.connparams import describe_connection_url
from hyperdjango.database import Database
from hyperdjango.db_extensions import REGISTRY
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.migrations import ModelExtractor, SchemaRepairer, TableRepairPlan
from hyperdjango.models import model_schema_objects
from hyperdjango.schema_object_drift import SchemaObjectDrift, schema_object_drift
from hyperdjango.services_systemd import host_is_local
from hyperdjango.sketch import sample_quantile
from hyperdjango.unlogged_sequences import UNLOGGED_OWNED_SEQUENCES_SQL
from hyperdjango.urlsafe import redact_url_password, redact_urls_in_text


@doctor_check("database", "db_connect", order=10)
def check_db_connect(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the run's database answers: a pool opened with the deployment's
    CONNECT_TIMEOUT_MS (a failover list shares it among its hosts) and
    `SELECT 1`, the latency reported. FAIL with the driver's reason,
    redacted; the other database checks SKIP without it."""
    if ctx.skip_db or not ctx.database_url:
        return [
            CheckResult(
                name="db_connect",
                category="database",
                status=CheckStatus.SKIP,
                message="Database checks skipped"
                if ctx.skip_db
                else "No DATABASE_URL set",
            )
        ]

    try:
        start = time.perf_counter()
        # The locator's search path goes to the pool as a startup parameter,
        # exactly as ``Database`` sends it: every later check that reads the
        # catalogue or an unqualified table through this handle then answers
        # about the schema the application works in, not the server default.
        located = split_search_path(ctx.database_url)
        # The deployment's connect budget, not a constant: a failover list
        # shares it among its hosts, and 5 s split two ways failed a
        # reachable second host.
        handle = _db_configure(
            located.url,
            2,
            int(get_setting("CONNECT_TIMEOUT_MS")),
            0,
            None,
            None,
            0,
            located.search_path or None,
        )
        _db_query(handle, "SELECT 1", [])
        latency_ms = (time.perf_counter() - start) * 1000
        ctx.db_handle = handle
        return [
            CheckResult(
                name="db_connect",
                category="database",
                status=CheckStatus.PASS,
                message="PostgreSQL connected",
                metric_value=f"{latency_ms:.1f}ms",
            )
        ]
    # blind-except: the connectivity check reports any connection failure as a FAIL result with a hint, not raising and aborting the doctor run.
    except Exception as e:
        # Both halves go through the URL redactor. The hint used to print the
        # first 40 characters of the DSN, which for
        # postgresql://user:password@host/db is the password; and the driver's
        # own failure message quotes the whole connection string back. This is
        # the DB-unreachable path, which is precisely when the output is pasted
        # into a ticket or captured as a CI artifact, and `--json` writes it to
        # a file — so neither half may carry a credential.
        return [
            CheckResult(
                name="db_connect",
                category="database",
                status=CheckStatus.FAIL,
                message=f"Connection failed: {redact_urls_in_text(str(e))}",
                hint=f"Check DATABASE_URL: {redact_url_password(ctx.database_url)}",
            )
        ]


_CONNECTION_SECURITY_SQL = (
    "SELECT s.ssl, s.version, s.cipher, g.encrypted AS gss_encrypted, "
    "g.gss_authenticated, pg_is_in_recovery() AS in_recovery, "
    "inet_server_addr()::text AS server_addr, inet_server_port() AS server_port "
    "FROM pg_stat_ssl s JOIN pg_stat_gssapi g ON g.pid = s.pid "
    "WHERE s.pid = pg_backend_pid()"
)


@doctor_check("database", "connection_security", order=15)
def check_connection_security(ctx: DoctorContext) -> list[CheckResult]:
    """How the doctor's own session reached the server, from the server's
    side: TLS (version, cipher) per ``pg_stat_ssl``, GSSAPI encryption and
    authentication per ``pg_stat_gssapi``, the address it reached, and
    whether that server is in recovery (``pg_is_in_recovery()``: a standby,
    where every write fails).

    WARN for a session to a non-local server that is neither TLS- nor
    GSS-encrypted (the password exchange and every row cross the network in
    clear text: set ``sslmode`` or ``gssencmode``), and for a server in
    recovery (``target_session_attrs=read-write`` makes the driver skip
    one)."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="connection_security",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]
    rows = _db_query(ctx.db_handle, _CONNECTION_SECURITY_SQL, [])
    if not rows:
        return [
            CheckResult(
                name="connection_security",
                category="database",
                status=CheckStatus.SKIP,
                message="The server has no row for this session in pg_stat_ssl",
            )
        ]
    ssl, version, cipher, gss_encrypted, gss_authenticated, in_recovery, addr, port = (
        rows[0]
    )
    if ssl:
        transport = f"TLS {version} ({cipher})"
    elif gss_encrypted:
        transport = "GSSAPI-encrypted"
    else:
        transport = "clear text"
    where = f"{addr}:{port}" if addr else "a Unix-domain socket"
    detail = (
        f"{transport} to {where}"
        + ("; GSSAPI-authenticated" if gss_authenticated else "")
        + ("; the server is IN RECOVERY (a standby)" if in_recovery else "")
    )
    findings: list[str] = []
    local = not addr or host_is_local(str(addr).split("/")[0])
    if not ssl and not gss_encrypted and not local:
        findings.append("the session to a remote server is not encrypted")
    if in_recovery:
        findings.append("the server is a standby in recovery: writes fail")
    if findings:
        return [
            CheckResult(
                name="connection_security",
                category="database",
                status=CheckStatus.WARN,
                message="; ".join(findings),
                detail=detail,
                hint="Encrypt with sslmode=require (or verify-full) or "
                "gssencmode=require in the URL; reach the primary with "
                "target_session_attrs=read-write",
            )
        ]
    return [
        CheckResult(
            name="connection_security",
            category="database",
            status=CheckStatus.PASS,
            message=f"Session: {transport}",
            detail=detail,
        )
    ]


@doctor_check("database", "pg_version", order=20)
def check_pg_version(ctx: DoctorContext) -> list[CheckResult]:
    """The server's PostgreSQL version, graded against the versions the platform
    supports."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="pg_version",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]

    rows = _db_query(
        ctx.db_handle,
        "SELECT current_setting('server_version_num')::int, "
        "current_setting('server_version')",
        [],
    )
    number, shown = int(rows[0][0]), str(rows[0][1])
    status, hint = pg_version_grade(number)
    return [
        CheckResult(
            name="pg_version",
            category="database",
            status=status,
            message=f"PostgreSQL {shown}",
            hint=hint,
        )
    ]


#: The oldest server the platform runs on at all: schema introspection (the
#: migration diff, the repair, ``hyper setup``'s index checks) reads
#: ``pg_index.indnullsnotdistinct``, which PostgreSQL added in 15.
PG_MINIMUM_VERSION_NUM = 150000
#: The server the platform is built and tested against, and the oldest on
#: which every feature works: a versioned model's update and a model's file
#: column replacement read the row's old and new versions through
#: ``RETURNING WITH (OLD AS ..., NEW AS ...)`` (added in 18), and the driver's
#: ``sslnegotiation=direct`` needs 17.
PG_RECOMMENDED_VERSION_NUM = 180000


def pg_version_grade(version_num: int) -> tuple[CheckStatus, str]:
    """The doctor's verdict on a server by its ``server_version_num``: FAIL
    below the minimum (introspection cannot run there), WARN below the
    recommended release, PASS otherwise."""
    if version_num < PG_MINIMUM_VERSION_NUM:
        return (
            CheckStatus.FAIL,
            "PostgreSQL 15+ is required: schema introspection reads "
            "pg_index.indnullsnotdistinct (added in 15), so migrations, the "
            "schema repair and hyper setup fail on this server",
        )
    if version_num < PG_RECOMMENDED_VERSION_NUM:
        return (
            CheckStatus.WARN,
            "PostgreSQL 18 is what the platform is built and tested against: "
            "below it a versioned model's update and a model's file-column "
            "replacement fail (they use 18's RETURNING OLD/NEW), and below 17 "
            "sslnegotiation=direct is refused by the server",
        )
    return CheckStatus.PASS, ""


@doctor_check("database", "pool_stats", order=30)
def check_pool_stats(ctx: DoctorContext) -> list[CheckResult]:
    """The doctor's own pool's counters (total, available, in use). WARN when no
    connection is available."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="pool_stats",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]

    stats = _db_pool_stats(ctx.db_handle)
    total = stats.get("total", 0)
    available = stats.get("available", 0)
    in_use = stats.get("in_use", 0)

    status = CheckStatus.PASS if available > 0 else CheckStatus.WARN
    return [
        CheckResult(
            name="pool_stats",
            category="database",
            status=status,
            message=f"Pool: {total} total, {available} available, {in_use} in-use",
        )
    ]


@doctor_check("database", "stmt_cache", order=40)
def check_stmt_cache(ctx: DoctorContext) -> list[CheckResult]:
    """The prepared-statement cache's hit rate in this process. WARN below 50 %
    after 100 lookups: statements are being re-parsed."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="stmt_cache",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]

    stats = _db_stmt_cache_stats()
    hits = stats.get("hits", 0)
    misses = stats.get("misses", 0)
    entries = stats.get("entries", 0)
    total = hits + misses
    hit_rate = (hits / total * 100) if total > 0 else 0.0

    status = CheckStatus.PASS
    if total > 100 and hit_rate < 50:
        status = CheckStatus.WARN

    return [
        CheckResult(
            name="stmt_cache",
            category="database",
            status=status,
            message=f"Stmt cache: {hit_rate:.1f}% hit rate",
            detail=f"{hits} hits / {total} lookups, {entries} entries",
        )
    ]


@doctor_check("database", "extensions", order=50)
def check_extensions(ctx: DoctorContext) -> list[CheckResult]:
    """Check every extension declared in db_extensions.REGISTRY.

    Replaces the old pgvector-only check — driven by the same registry
    that `hyper db extensions ensure` and CI use, so adding a new
    feature-required extension automatically gets a doctor check.
    """
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="extensions",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]

    results: list[CheckResult] = []
    for ext in REGISTRY:
        check_name = f"ext_{ext.name}"
        try:
            avail = _db_query(
                ctx.db_handle,
                "SELECT 1 FROM pg_available_extensions WHERE name = $1",
                [ext.name],
            )
            enabled = _db_query(
                ctx.db_handle,
                "SELECT extversion FROM pg_extension WHERE extname = $1",
                [ext.name],
            )
        # blind-except: a per-extension probe query that fails is reported as a SKIP result and the loop continues with the remaining extensions.
        except Exception as e:
            results.append(
                CheckResult(
                    name=check_name,
                    category="database",
                    status=CheckStatus.SKIP,
                    message=f"{ext.name}: query failed ({e})",
                )
            )
            continue

        if not avail:
            hint_lines = [f"Required by: {', '.join(ext.required_by) or 'optional'}"]
            if ext.docker_image:
                hint_lines.append(f"Docker: {ext.docker_image}")
            if ext.apt_package:
                hint_lines.append(f"apt: install {ext.apt_package}")
            results.append(
                CheckResult(
                    name=check_name,
                    category="database",
                    status=CheckStatus.WARN,
                    message=f"{ext.name}: binary not installed in postgres server",
                    hint=" | ".join(hint_lines),
                )
            )
        elif not enabled:
            results.append(
                CheckResult(
                    name=check_name,
                    category="database",
                    status=CheckStatus.WARN,
                    message=f"{ext.name}: available but not enabled",
                    hint="Run: hyper db extensions ensure",
                )
            )
        else:
            # _db_query returns rows as positional tuples, not dicts — index
            # by position (SELECT extversion → column 0), never by key.
            version = enabled[0][0] if enabled and enabled[0] else "?"
            results.append(
                CheckResult(
                    name=check_name,
                    category="database",
                    status=CheckStatus.PASS,
                    message=f"{ext.name} v{version} enabled",
                )
            )
    return results


@doctor_check("database", "query_latency", order=60)
def check_query_latency(ctx: DoctorContext) -> list[CheckResult]:
    """The median round trip of five `SELECT 1`s. WARN at 10 ms or more: the
    network or the server is slow."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="query_latency",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]

    times: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        _db_query(ctx.db_handle, "SELECT 1", [])
        times.append((time.perf_counter() - start) * 1000)

    # Nearest rank, the platform's one quantile (hyperdjango.sketch); five
    # samples, so never None.
    p50 = sample_quantile(times, Fraction(1, 2)) or 0.0
    status = CheckStatus.PASS if p50 < 10 else CheckStatus.WARN

    return [
        CheckResult(
            name="query_latency",
            category="database",
            status=status,
            message=f"Query latency p50: {p50:.2f}ms",
            hint="" if p50 < 10 else "High latency — check network/connection",
        )
    ]


async def _plan_rbac_drift(database_url: str) -> tuple[TableRepairPlan, ...]:
    """Introspect the RBAC tables and report what each one is missing."""
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await SchemaRepairer.plan_many(db, RBAC_MODELS)
    finally:
        await db.disconnect()


@doctor_check("database", "rbac_schema", order=70)
def check_rbac_schema(ctx: DoctorContext) -> list[CheckResult]:
    """Report RBAC tables that predate the current model definitions.

    ``ensure_rbac_tables`` repairs this drift when it runs, but the first thing
    an upgraded deployment usually does is a seed or a permission grant, and a
    table missing a column fails that write with ``column "..." does not
    exist`` and no indication of why. Naming the table and the columns here —
    from the same additive diff the repair uses — turns that into something an
    operator reads before the failure rather than after it.
    """
    if ctx.skip_db or not ctx.database_url:
        return [
            CheckResult(
                name="rbac_schema",
                category="database",
                status=CheckStatus.SKIP,
                message="Database checks skipped"
                if ctx.skip_db
                else "No DATABASE_URL set",
            )
        ]

    try:
        plans = asyncio.run(_plan_rbac_drift(ctx.database_url))
    # blind-except: a drift probe that cannot reach the catalogs reports SKIP rather than aborting the doctor run; db_connect already reports connectivity.
    except Exception as e:
        return [
            CheckResult(
                name="rbac_schema",
                category="database",
                status=CheckStatus.SKIP,
                message=f"RBAC schema not inspected ({e})",
            )
        ]

    live = [p for p in plans if p.exists]
    if not live:
        return [
            CheckResult(
                name="rbac_schema",
                category="database",
                status=CheckStatus.SKIP,
                message="No RBAC tables in this database",
            )
        ]

    drifted = [p for p in live if p.has_drift]
    if not drifted:
        return [
            CheckResult(
                name="rbac_schema",
                category="database",
                status=CheckStatus.PASS,
                message=f"RBAC schema matches models ({len(live)} tables)",
            )
        ]

    detail_lines = [f"{plan.table}: {'; '.join(plan.describe())}" for plan in drifted]
    refused = sum(len(plan.refusals) for plan in drifted)
    return [
        CheckResult(
            name="rbac_schema",
            category="database",
            status=CheckStatus.FAIL if refused else CheckStatus.WARN,
            message=f"{len(drifted)} RBAC table(s) behind their models"
            + (f", {refused} change(s) the repair refuses" if refused else ""),
            detail=" | ".join(detail_lines),
            hint="Run: hyper setup (or call ensure_rbac_tables) to repair them"
            + ("; each REFUSED change needs an operator's decision" if refused else ""),
        )
    ]


async def _plan_registered_drift(database_url: str) -> tuple[TableRepairPlan, ...]:
    """Plan every table a registered model owns, as the repair would."""
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await SchemaRepairer.plan_many(db, ModelExtractor.table_owners())
    finally:
        await db.disconnect()


def _owned_by(model_class: type, package: str) -> bool:
    module = model_class.__module__
    return module == package or module.startswith(package + ".")


async def _missing_app_tables(database_url: str, package: str) -> tuple[int, list[str]]:
    """How many tables the application's own models own, and which are absent."""
    owners = [m for m in ModelExtractor.table_owners() if _owned_by(m, package)]
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        plans = await SchemaRepairer.plan_many(db, owners)
    finally:
        await db.disconnect()
    return len(plans), sorted(plan.table for plan in plans if not plan.exists)


@doctor_check("database", "unlogged_sequences", order=73)
def check_unlogged_sequences(ctx: DoctorContext) -> list[CheckResult]:
    """Every sequence an UNLOGGED table owns is LOGGED. One that is not was
    created before that rule (or by hand): if it reached a standby through
    WAL, the standby comes back from a promotion with the sequence
    zero-filled and every insert into its table refused -- sessions, caches,
    rate limits, the security log (hyperdjango.unlogged_sequences)."""
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="unlogged_sequences",
                category="database",
                status=CheckStatus.SKIP,
                message="No DB connection",
            )
        ]
    rows = _db_query(ctx.db_handle, UNLOGGED_OWNED_SEQUENCES_SQL, [])
    if not rows:
        return [
            CheckResult(
                name="unlogged_sequences",
                category="database",
                status=CheckStatus.PASS,
                message="every sequence of an unlogged table is logged",
            )
        ]
    named = ", ".join(f"{sequence} ({owner})" for sequence, owner in rows)
    return [
        CheckResult(
            name="unlogged_sequences",
            category="database",
            status=CheckStatus.FAIL,
            message=(
                f"{len(rows)} unlogged sequence(s) of unlogged tables: {named}; a "
                "standby promoted after receiving them through WAL refuses every "
                "insert into their tables"
            ),
            hint=(
                "Run `hyper setup` (it makes them logged), or "
                "ALTER SEQUENCE ... SET LOGGED"
            ),
        )
    ]


@doctor_check("database", "app_tables", order=74)
def check_app_tables(ctx: DoctorContext) -> list[CheckResult]:
    """Every table the loaded application's own models declare exists.

    An application served before ``hyper setup`` created its tables boots and
    then fails every request that reads one ("relation does not exist"). Bundled
    services each guarded against it with a startup hook of their own that
    counted rows, caught the error and logged "run hyper setup" — a probe per
    service, kept by copy, which let the service boot regardless. The question
    is the doctor's: with ``--app``, the models registered from the
    application's package (``ctx.app_package``) are the application's, and a
    table one declares that the database does not hold is a FAIL naming it.
    The platform's own models are left to the checks of the subsystems that own
    them (``rbac_schema``, the organization checks) — an application that does
    not use metering has no metering tables, and is not missing them.
    """
    if ctx.skip_db or not ctx.database_url or not ctx.app_package:
        return [
            CheckResult(
                name="app_tables",
                category="database",
                status=CheckStatus.SKIP,
                message="Database checks skipped"
                if ctx.skip_db
                else "No DATABASE_URL set"
                if not ctx.database_url
                else "No application named (--app)",
            )
        ]
    try:
        declared, missing = asyncio.run(
            _missing_app_tables(ctx.database_url, ctx.app_package)
        )
    # blind-except: a probe that cannot reach the catalogs reports SKIP rather than aborting the doctor run; db_connect already reports connectivity.
    except Exception as e:
        return [
            CheckResult(
                name="app_tables",
                category="database",
                status=CheckStatus.SKIP,
                message=f"Tables not inspected ({e})",
            )
        ]
    if not missing:
        return [
            CheckResult(
                name="app_tables",
                category="database",
                status=CheckStatus.PASS,
                message=f"{declared} table(s) of {ctx.app_package} exist",
            )
        ]
    return [
        CheckResult(
            name="app_tables",
            category="database",
            status=CheckStatus.FAIL,
            message=(
                f"{len(missing)} of {declared} table(s) {ctx.app_package}'s models "
                "declare do not exist"
            ),
            detail=", ".join(missing),
            hint="Run: hyper setup --app <the application> (it creates every "
            "table its models declare)",
        )
    ]


@doctor_check("database", "schema_drift", order=75)
def check_schema_drift(ctx: DoctorContext) -> list[CheckResult]:
    """Every table whose live shape is not its model's, and what repair would do.

    ``hyper setup`` and the subsystems' ``ensure_*_tables`` repair a table to
    its model at startup — converting column types, tightening nullability,
    adding and rebuilding unique constraints and foreign keys, indexes and
    checks — and refuse by name what only an operator can decide (rows that do
    not convert, rows a new constraint would refuse). This lists, per table,
    every change that repair would make and every refusal it would raise,
    before the startup meets them: FAIL when anything would be refused (the
    startup would stop), WARN when there are changes still to make or columns
    and unique constraints the model does not declare (kept, never dropped).

    Planned for every model registered in this process whose table exists in
    the database — the framework's own and whichever application models are
    imported.
    """
    if ctx.skip_db or not ctx.database_url:
        return [
            CheckResult(
                name="schema_drift",
                category="database",
                status=CheckStatus.SKIP,
                message="Database checks skipped"
                if ctx.skip_db
                else "No DATABASE_URL set",
            )
        ]
    try:
        plans = asyncio.run(_plan_registered_drift(ctx.database_url))
    # blind-except: a drift probe that cannot reach the catalogs reports SKIP rather than aborting the doctor run; db_connect already reports connectivity.
    except Exception as e:
        return [
            CheckResult(
                name="schema_drift",
                category="database",
                status=CheckStatus.SKIP,
                message=f"Schema not inspected ({e})",
            )
        ]
    live = [plan for plan in plans if plan.exists]
    findings = [plan for plan in live if plan.has_findings]
    if not findings:
        return [
            CheckResult(
                name="schema_drift",
                category="database",
                status=CheckStatus.PASS,
                message=f"{len(live)} table(s) match their models",
            )
        ]
    refused = sum(len(plan.refusals) for plan in findings)
    changes = sum(1 for plan in findings if plan.has_drift)
    status = CheckStatus.FAIL if refused else CheckStatus.WARN
    return [
        CheckResult(
            name="schema_drift",
            category="database",
            status=status,
            message=(
                f"{len(findings)} of {len(live)} table(s) differ from their models"
                + (f"; {refused} change(s) the repair refuses" if refused else "")
                + (f"; {changes} to repair" if changes else "")
            ),
            detail=" | ".join(
                f"{plan.table}: {'; '.join(plan.describe())}" for plan in findings
            ),
            hint=(
                "Run: hyper setup with the application loaded to repair them"
                + (
                    "; a REFUSED change needs an operator's decision (fix or "
                    "remove the rows named, or migrate by hand)"
                    if refused
                    else ""
                )
            ),
        )
    ]


async def _registered_object_drift(
    database_url: str,
) -> tuple[SchemaObjectDrift, ...]:
    """The declared functions, triggers and views not as declared, for every
    model registered in this process."""
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await schema_object_drift(ModelExtractor.table_owners(), db=db)
    finally:
        await db.disconnect()


@doctor_check("database", "schema_objects", order=76)
def check_schema_objects(ctx: DoctorContext) -> list[CheckResult]:
    """Every declared ``Meta.functions`` / ``Meta.triggers`` / ``Meta.views``
    object is as declared.

    ``hyper setup`` brings them to their declarations; this reports, before
    a deploy runs it, each one that is missing or differs, and each
    application trigger a table's model no longer declares. It runs each
    object's own guarded statement in a transaction that is rolled back
    (``hyperdjango.schema_object_drift``), so it is the comparison setup makes:
    WARN for anything setup would change, PASS when nothing.
    """
    owners = ModelExtractor.table_owners()
    try:
        declared = model_schema_objects(owners)
    except TypeError as conflict:
        # Two registered models declare one function or view name
        # differently: setup would refuse the same way.
        return [
            CheckResult(
                name="schema_objects",
                category="database",
                status=CheckStatus.FAIL,
                message="Conflicting function, trigger or view declarations",
                detail=str(conflict),
                hint="Declare each function and view once, on the model that owns it",
            )
        ]
    if not (declared.functions or declared.trigger_tables or declared.views):
        return [
            CheckResult(
                name="schema_objects",
                category="database",
                status=CheckStatus.SKIP,
                message="No registered model declares functions, triggers or views",
            )
        ]
    if ctx.skip_db or not ctx.database_url:
        return [
            CheckResult(
                name="schema_objects",
                category="database",
                status=CheckStatus.SKIP,
                message="Database checks skipped"
                if ctx.skip_db
                else "No DATABASE_URL set",
            )
        ]
    try:
        drift = asyncio.run(_registered_object_drift(ctx.database_url))
    # blind-except: a probe that cannot reach the catalogs reports SKIP rather than aborting the doctor run; db_connect already reports connectivity.
    except Exception as e:
        return [
            CheckResult(
                name="schema_objects",
                category="database",
                status=CheckStatus.SKIP,
                message=f"Schema objects not inspected ({e})",
            )
        ]
    counted = (
        f"{len(declared.functions)} function(s), {len(declared.triggers)} "
        f"trigger(s), {len(declared.views)} view(s)"
    )
    if not drift:
        return [
            CheckResult(
                name="schema_objects",
                category="database",
                status=CheckStatus.PASS,
                message=f"{counted} as declared",
            )
        ]
    return [
        CheckResult(
            name="schema_objects",
            category="database",
            status=CheckStatus.WARN,
            message=f"{len(drift)} declared object(s) not as declared, of {counted}",
            detail=" | ".join(item.describe() for item in drift),
            hint="Run: hyper setup with the application loaded (it brings each "
            "to its declaration)",
        )
    ]


@doctor_check("database", "pgvector_trusted", order=200)
def check_pgvector_trusted(ctx: DoctorContext) -> list[CheckResult]:
    """pgvector installations that omit upstream's `trusted = true` control
    flag require SUPERUSER for CREATE EXTENSION — every VectorField setup and
    per-database extension bootstrap then fails with "permission denied to
    create extension" for normal roles. `scripts/dev_bootstrap.sh` marks the
    control file trusted when it can."""

    # Same gate as every database-category check: --no-db turns the category
    # off (the runner applies that), and no configured database is a SKIP.
    database_url = ctx.database_url or resolve_database_url()
    if ctx.skip_db or not database_url:
        return [
            CheckResult(
                name="pgvector_trusted",
                category="database",
                status=CheckStatus.SKIP,
                message=(
                    "database checks skipped (--no-db)"
                    if ctx.skip_db
                    else "no database configured"
                ),
            )
        ]

    # What follows reads files on THIS machine, which describes the server the
    # DSN names only when the DSN names this machine. For a remote database it
    # is a verdict about the wrong host stated with the confidence of one about
    # the right host.
    # Every host of a failover list: the files describe the server only when
    # each candidate is this machine.
    try:
        hosts = [
            h.host or h.hostaddr or ""
            for h in describe_connection_url(database_url).hosts
        ]
    except ValueError:
        hosts = [""]
    host = ",".join(hosts)
    if not all(host_is_local(h) for h in hosts):
        return [
            CheckResult(
                name="pgvector_trusted",
                category="database",
                status=CheckStatus.SKIP,
                message=f"database is on {host} — its extension files are not here",
                detail=(
                    "The control file carrying `trusted = true` lives on the "
                    "database server; only a check running there can read it."
                ),
            )
        ]

    candidates: list[Path] = []
    try:
        sharedir = subprocess.run(
            ["pg_config", "--sharedir"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if sharedir:
            candidates.append(Path(sharedir) / "extension" / "vector.control")
    except OSError, subprocess.SubprocessError:
        pass
    candidates.extend(Path("/usr/share/postgresql").glob("*/extension/vector.control"))

    for p in candidates:
        cand = str(p)
        if not p.is_file():
            continue
        try:
            trusted = any(
                line.strip().startswith("trusted")
                for line in p.read_text().splitlines()
            )
        except OSError:
            continue
        return [
            CheckResult(
                name="pgvector_trusted",
                category="database",
                status=CheckStatus.PASS if trusted else CheckStatus.WARN,
                message=(
                    f"pgvector control trusted ({cand})"
                    if trusted
                    else f"pgvector NOT marked trusted ({cand}) — CREATE "
                    "EXTENSION needs superuser; VectorField setup fails for "
                    "normal roles"
                ),
                hint=(
                    ""
                    if trusted
                    else "bash scripts/dev_bootstrap.sh  (marks it trusted), or: "
                    f"echo 'trusted = true' | sudo tee -a {cand}"
                ),
            )
        ]
    return [
        CheckResult(
            name="pgvector_trusted",
            category="database",
            status=CheckStatus.SKIP,
            message="pgvector control file not found (extension not installed)",
        )
    ]
