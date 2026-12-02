"""Doctor checks: Security posture."""

import contextlib
import inspect

import argon2

from hyperdjango._hyperdjango_native import _db_query
from hyperdjango.conf import (
    DEFAULTS,
    get_setting,
    parse_bool,
    scrape_token,
    secret_key_refusal,
)
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.doctor._scrape import (
    ScrapeUnanswered,
    ensure_scrape,
    labelled_series_values,
    no_scrape_reason,
    probe_metrics,
)
from hyperdjango.fields import encrypted_columns
from hyperdjango.query import _model_registry
from hyperdjango.site_config import site_secret_readings
from hyperdjango.sqlident import qi
from hyperdjango.telemetry.scrape import is_gated_scrape
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
lazy from hyperdjango.app import HyperApp

#: The gauge family an application publishes at startup, one sample per
#: security middleware it composed into its stack.
_SECURITY_MIDDLEWARE_SERIES = "hyperdjango_security_middleware_configured"


@doctor_check("security", "argon2_available", order=10)
def check_argon2(ctx: DoctorContext) -> list[CheckResult]:
    """Whether argon2 password hashing works in this process (a hash and a
    verify). FAIL when it does not: nobody can sign in."""
    hasher = argon2.PasswordHasher()
    test_hash = hasher.hash("doctor_test")
    verified = hasher.verify(test_hash, "doctor_test")

    return [
        CheckResult(
            name="argon2_available",
            category="security",
            status=CheckStatus.PASS if verified else CheckStatus.FAIL,
            message="Argon2 password hashing ready",
        )
    ]


@doctor_check("security", "secret_key", order=20)
def check_secret_key(ctx: DoctorContext) -> list[CheckResult]:
    """Grade the signing key the way the boot grades it.

    With DEBUG off an unusable SECRET_KEY is not a posture note to act on
    later: the application refuses to start, because sessions, CSRF and every
    signed token would otherwise run on nothing an attacker cannot reproduce.
    This check said WARN, so the one tool whose job is to find the problem
    before a deploy does called the configuration survivable, and the operator
    found out from a process that exited instead.

    What counts as unusable is not decided here. It comes from
    :func:`hyperdjango.conf.secret_key_refusal`, which is also what the boot
    validator, the ``--prod`` guard and the systemd unit generator ask — so
    this check cannot call a key fine that the server will then refuse, which
    is exactly what happened while "too short" lived here as a separate WARN
    and "empty" lived in the validator as a refusal.
    """
    # The framework reads HYPER_SECRET_KEY (env) / HYPERDJANGO_SECRET_KEY
    # (Django) — NOT a bare SECRET_KEY. Resolve the effective value the same
    # way the app does so the check reflects what actually ships.
    secret = str(get_setting("SECRET_KEY") or "")
    refusal = secret_key_refusal(secret)
    if refusal is not None:
        debug = parse_bool(get_setting("DEBUG"))
        return [
            CheckResult(
                name="secret_key",
                category="security",
                status=CheckStatus.WARN if debug else CheckStatus.FAIL,
                message=(
                    f"SECRET_KEY is {refusal} (DEBUG is on — a development key "
                    "is generated per process)"
                    if debug
                    else f"SECRET_KEY is {refusal} and DEBUG is off — the "
                    "server will refuse to start"
                ),
                hint="Set HYPER_SECRET_KEY env var (or HYPERDJANGO_SECRET_KEY) for production",
            )
        ]
    return [
        CheckResult(
            name="secret_key",
            category="security",
            status=CheckStatus.PASS,
            message=f"SECRET_KEY configured ({len(secret)} chars)",
        )
    ]


def _encrypted_samples(handle: int) -> list[tuple[str, int | None, str]]:
    """For each encrypted column of every registered model whose table exists,
    ``(model.column, key index of its newest stored value, error)``: the index
    is 0 for the current key, 1.. for a fallback, None for no key."""
    found: list[tuple[str, int | None, str]] = []
    for model in list(_model_registry.values()):
        columns = encrypted_columns(model)
        if not columns:
            continue
        table = model._meta.table
        rows = _db_query(handle, "SELECT to_regclass($1) IS NOT NULL", [table])
        if not rows or not rows[0][0]:
            continue
        for name, custom in columns.items():
            where = f"{model.__name__}.{name}"
            sample = _db_query(
                handle,
                f"SELECT {qi(name)} FROM {qi(table)} WHERE {qi(name)} IS NOT NULL "  # noqa: S608 — identifiers quoted from the model
                f"ORDER BY {qi(model._meta.pk_field)} DESC LIMIT 1",
                [],
            )
            if not sample:
                continue
            try:
                found.append((where, custom.key_index(str(sample[0][0])), ""))
            except (ValueError, RuntimeError) as exc:
                found.append((where, None, str(exc)))
    return found


@doctor_check("security", "encrypted_columns", order=25)
def check_encrypted_columns(ctx: DoctorContext) -> list[CheckResult]:
    """Does the configured key ring still decrypt what ``EncryptedField``
    columns hold?

    The newest stored value of each encrypted column of every registered
    model is decrypted under ``SECRET_KEY`` and ``SECRET_KEY_FALLBACKS``.
    FAIL when no key decrypts one — ``SECRET_KEY`` was changed without moving
    the old key into the fallbacks, and every read of that column raises;
    WARN when only a fallback does — run ``reencrypt_stored`` before dropping
    it.
    """
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="encrypted_columns",
                category="security",
                status=CheckStatus.SKIP,
                message="No database connection",
            )
        ]
    samples = _encrypted_samples(ctx.db_handle)
    lost = [
        f"{where}{': ' + err if err else ''}"
        for where, idx, err in samples
        if idx is None
    ]
    stale = [where for where, idx, _ in samples if idx is not None and idx > 0]
    if lost:
        return [
            CheckResult(
                name="encrypted_columns",
                category="security",
                status=CheckStatus.FAIL,
                message=f"{len(lost)} encrypted column(s) hold values no configured "
                "key decrypts — every read of them raises",
                detail="; ".join(lost),
                hint="Put the SECRET_KEY these were written under back into "
                "SECRET_KEY_FALLBACKS",
            )
        ]
    if stale:
        return [
            CheckResult(
                name="encrypted_columns",
                category="security",
                status=CheckStatus.WARN,
                message=f"{len(stale)} encrypted column(s) still hold values under "
                "a SECRET_KEY_FALLBACKS key",
                detail="; ".join(stale),
                hint="Run hyperdjango.fields.reencrypt_stored(Model, db=db) for "
                "each, then drop the old key from SECRET_KEY_FALLBACKS",
            )
        ]
    return [
        CheckResult(
            name="encrypted_columns",
            category="security",
            status=CheckStatus.PASS,
            message=f"{len(samples)} encrypted column sample(s) decrypt under SECRET_KEY",
        )
    ]


@doctor_check("security", "csrf_secret", order=30)
def check_csrf_secret(ctx: DoctorContext) -> list[CheckResult]:
    """Whether CSRF_SECRET is set. WARN while it is the per-process random
    default: tokens issued by one process are refused by another, and
    every restart invalidates them."""
    # CSRF_SECRET has a per-process random default, so get_setting() always
    # returns something non-empty. To detect whether it was EXPLICITLY set for
    # production we resolve the effective value the way the app does (which sees
    # BOTH HYPER_CSRF_SECRET env AND the HYPERDJANGO_CSRF_SECRET Django override
    # — the latter was ignored when this only read os.environ) and treat a value
    # still equal to the auto-generated default as "not set".
    csrf = str(get_setting("CSRF_SECRET") or "")
    if not csrf or csrf == DEFAULTS.get("CSRF_SECRET"):
        return [
            CheckResult(
                name="csrf_secret",
                category="security",
                status=CheckStatus.WARN,
                message="CSRF_SECRET not set (using per-process random default)",
                hint="Set HYPER_CSRF_SECRET env var (or HYPERDJANGO_CSRF_SECRET) for production",
            )
        ]
    return [
        CheckResult(
            name="csrf_secret",
            category="security",
            status=CheckStatus.PASS,
            message="CSRF_SECRET configured",
        )
    ]


@doctor_check("security", "session_cookies", order=40)
def check_session_cookies(ctx: DoctorContext) -> list[CheckResult]:
    """Whether session cookies carry Secure and HttpOnly (SESSION_COOKIE_SECURE,
    SESSION_COOKIE_HTTPONLY). WARN naming the flag that is off."""
    # Resolve effective settings the way the app does (Django override >
    # HYPER_* env > default) rather than reading bare env names the framework
    # never consults. SESSION_COOKIE_SECURE is the one authority for the
    # cookie's Secure flag — SessionAuth reads it and nothing else — so what
    # this reports is what every session cookie carries. Defaults: SECURE=True,
    # HTTPONLY=True.
    secure = bool(get_setting("SESSION_COOKIE_SECURE"))
    httponly = bool(get_setting("SESSION_COOKIE_HTTPONLY"))

    issues: list[str] = []
    if not secure:
        issues.append(
            "SESSION_COOKIE_SECURE is off: session cookies are sent over plain HTTP"
        )
    if not httponly:
        issues.append("SESSION_COOKIE_HTTPONLY disabled")

    if not issues:
        return [
            CheckResult(
                name="session_cookies",
                category="security",
                status=CheckStatus.PASS,
                message="Session cookies: Secure + HttpOnly",
            )
        ]
    return [
        CheckResult(
            name="session_cookies",
            category="security",
            status=CheckStatus.WARN,
            message="; ".join(issues),
            hint=(
                "Session cookies are Secure unless SESSION_COOKIE_SECURE turns "
                "them off; leave it on (the default) outside a development "
                "server reached over plain HTTP"
            ),
        )
    ]


@doctor_check("security", "rbac_group_coverage", order=50)
def check_rbac_group_coverage(ctx: DoctorContext) -> list[CheckResult]:
    """Warn if users have is_staff/is_superuser=True without a GLOBAL RBAC role.

    ``is_staff``/``is_superuser`` are site-wide flags, so only a global
    membership of the ``staff``/``superuser`` roles backs them. A role granted
    inside a single tenant applies only in that tenant's context and therefore
    does not satisfy this check.
    """
    if ctx.db_handle < 0:
        return [
            CheckResult(
                name="rbac_group_coverage",
                category="security",
                status=CheckStatus.SKIP,
                message="No database connection",
            )
        ]

    # Check if hyper_users table exists
    try:
        rows = _db_query(
            ctx.db_handle,
            "SELECT to_regclass('hyper_users') IS NOT NULL",
            [],
        )
        # _db_query returns positional tuples; the EXISTS boolean is column 0.
        # The old ``rows[0].get("exists")`` raised AttributeError on a tuple,
        # which the except below swallowed → this check always SKIPped.
        if not rows or not rows[0][0]:
            return [
                CheckResult(
                    name="rbac_group_coverage",
                    category="security",
                    status=CheckStatus.SKIP,
                    message="hyper_users table not found",
                )
            ]
    # blind-except: the optional hyper_users table probe degrades to a SKIP result when the query can't run (table absent, DB unreachable).
    except Exception:
        return [
            CheckResult(
                name="rbac_group_coverage",
                category="security",
                status=CheckStatus.SKIP,
                message="Could not check hyper_users table",
            )
        ]

    # Find users with boolean flags but no matching RBAC group
    results: list[CheckResult] = []
    with contextlib.suppress(Exception):
        orphaned = _db_query(
            ctx.db_handle,
            """
            SELECT u.id, u.username,
                   u.is_staff, u.is_superuser
            FROM hyper_users u
            WHERE (u.is_staff = TRUE OR u.is_superuser = TRUE)
              AND NOT EXISTS (
                SELECT 1 FROM hyper_user_groups ug
                JOIN hyper_groups g ON g.id = ug.group_id
                WHERE ug.user_id = u.id
                  AND ug.tenant_id IS NULL
                  AND g.name IN ('staff', 'superuser')
              )
            """,
            [],
        )
        if orphaned:
            # Row columns are positional: (id, username, is_staff, is_superuser)
            # — username is index 1. The old ``r["username"]`` raised on the
            # tuple and was swallowed by contextlib.suppress above.
            usernames = ", ".join(str(r[1]) for r in orphaned)
            results.append(
                CheckResult(
                    name="rbac_group_coverage",
                    category="security",
                    status=CheckStatus.WARN,
                    message=f"{len(orphaned)} user(s) have is_staff/is_superuser without a global RBAC role: {usernames}",
                    hint="Run 'hyper createsuperuser' to auto-assign RBAC groups, or use PermissionChecker.add_user_to_group() — a tenant-scoped role does not back a site-wide flag",
                )
            )
        else:
            results.append(
                CheckResult(
                    name="rbac_group_coverage",
                    category="security",
                    status=CheckStatus.PASS,
                    message="All staff/superuser flags have matching global RBAC roles",
                )
            )
    if not results:
        results.append(
            CheckResult(
                name="rbac_group_coverage",
                category="security",
                status=CheckStatus.SKIP,
                message="Could not query RBAC group coverage",
            )
        )
    return results


@doctor_check("security", "debug_mode", order=15)
def check_debug_mode(ctx: DoctorContext) -> list[CheckResult]:
    """DEBUG must be OFF in production — the debug error page renders exception
    tracebacks and request details (information disclosure).

    Through ``parse_bool``, not ``bool``: the setting can still arrive as the
    string an operator wrote, and ``bool("0")`` and ``bool("false")`` are both
    True — so the plain cast reported DEBUG ON for a deployment that had
    switched it off in the two spellings people actually use.
    """
    if parse_bool(get_setting("DEBUG")):
        return [
            CheckResult(
                name="debug_mode",
                category="security",
                status=CheckStatus.WARN,
                message="DEBUG is ON — error pages leak tracebacks + request data",
                hint="Set DEBUG off in production (HYPER_DEBUG=0 / HYPERDJANGO_DEBUG=False)",
            )
        ]
    return [
        CheckResult(
            name="debug_mode",
            category="security",
            status=CheckStatus.PASS,
            message="DEBUG is off",
        )
    ]


def _check_random_secret(setting: str, env: str) -> CheckResult:
    """Flag a security secret still equal to its per-process random default."""
    value = str(get_setting(setting) or "")
    name = setting.lower()
    if not value or value == DEFAULTS.get(setting):
        return CheckResult(
            name=name,
            category="security",
            status=CheckStatus.WARN,
            message=f"{setting} not set (using per-process random default)",
            hint=f"Set {env} for production (sessions/tokens survive restarts + scale out)",
        )
    return CheckResult(
        name=name,
        category="security",
        status=CheckStatus.PASS,
        message=f"{setting} configured",
    )


@doctor_check("security", "session_secret", order=35)
def check_session_secret(ctx: DoctorContext) -> list[CheckResult]:
    """Whether SESSION_SECRET is set rather than its per-process random default.
    WARN while it is the default."""
    return [_check_random_secret("SESSION_SECRET", "HYPER_SESSION_SECRET")]


@doctor_check("security", "admin_secret", order=36)
def check_admin_secret(ctx: DoctorContext) -> list[CheckResult]:
    """Whether ADMIN_SECRET is set rather than its per-process random default.
    WARN while it is the default."""
    return [_check_random_secret("ADMIN_SECRET", "HYPER_ADMIN_SECRET")]


@doctor_check("security", "site_secrets", order=37)
def check_site_secrets(ctx: DoctorContext) -> list[CheckResult]:
    """Grade every ``SecretField`` of the site configs loaded in this process.

    A site config's secret — a hub publish token, an upstream credential — is
    graded when the config loads (:func:`hyperdjango.site_config.secret_refusal`):
    with DEBUG off a placeholder, the default committed in the source, or a
    value under the field's minimum refuses the load by the variable's name.
    This check reads what the latest load of each field recorded, so the same
    rule is visible before a deploy: FAIL with DEBUG off (the application
    refuses to load), WARN with DEBUG on (it loads here and will not in
    production). ``hyper doctor --app module:app`` imports the application
    first, which is what loads its site config.
    """
    readings = site_secret_readings()
    if not readings:
        return [
            CheckResult(
                name="site_secrets",
                category="security",
                status=CheckStatus.SKIP,
                message="No site config with secret fields is loaded in this process",
                hint="Run hyper doctor --app module:app to load the application's site config",
            )
        ]
    weak = [reading for reading in readings if reading.refusal is not None]
    if not weak:
        return [
            CheckResult(
                name="site_secrets",
                category="security",
                status=CheckStatus.PASS,
                message=(
                    f"{len(readings)} secret site-config field(s) hold values "
                    "this deployment chose"
                ),
            )
        ]
    debug = parse_bool(get_setting("DEBUG"))
    consequence = (
        "DEBUG is on — it loads here and is refused in production"
        if debug
        else "DEBUG is off — the application refuses to load"
    )
    return [
        CheckResult(
            name="site_secrets",
            category="security",
            status=CheckStatus.WARN if debug else CheckStatus.FAIL,
            message=(
                f"{reading.owner}.{reading.field} ({reading.source}) is "
                f"{reading.refusal}; {consequence}"
            ),
            hint=f"Set {reading.env_key} to a value this deployment chose",
        )
        for reading in weak
    ]


@doctor_check("security", "allowed_hosts", order=45)
def check_allowed_hosts(ctx: DoctorContext) -> list[CheckResult]:
    """An empty or wildcard ALLOWED_HOSTS lets a forged Host header drive
    host-derived redirects/absolute URLs (Host-header attacks)."""
    hosts = get_setting("ALLOWED_HOSTS") or []
    if not hosts:
        return [
            CheckResult(
                name="allowed_hosts",
                category="security",
                status=CheckStatus.WARN,
                message="ALLOWED_HOSTS is empty (any Host header accepted)",
                hint="Set ALLOWED_HOSTS to your domain(s) for production",
            )
        ]
    if "*" in hosts:
        return [
            CheckResult(
                name="allowed_hosts",
                category="security",
                status=CheckStatus.WARN,
                message="ALLOWED_HOSTS contains '*' (any Host header accepted)",
                hint="List explicit domain(s) instead of '*' for production",
            )
        ]
    return [
        CheckResult(
            name="allowed_hosts",
            category="security",
            status=CheckStatus.PASS,
            message=f"ALLOWED_HOSTS set ({len(hosts)} host(s))",
        )
    ]


#: What each missing security middleware costs, in the words an operator needs
#: to decide whether to act. Ordered as the report should read them.
_SECURITY_MIDDLEWARE_COSTS: tuple[tuple[str, str, str], ...] = (
    (
        "security_headers",
        "security headers",
        "clickjacking, MIME sniffing and referrer leakage are left to the "
        "browser's defaults",
    ),
    (
        "csrf",
        "CSRF protection",
        "every cookie-authenticated write is forgeable from another origin",
    ),
    (
        "cors",
        "CORS",
        "a browser client on another origin cannot call this API at all",
    ),
)


@doctor_check("security", "middleware", order=48)
def check_security_middleware(ctx: DoctorContext) -> list[CheckResult]:
    """Which security middlewares the RUNNING process installed.

    Not a settings question: an application composes its stack in code, so the
    only place the answer exists is the process serving traffic. It publishes
    one gauge per middleware at startup and this reads it back from that
    process's own scrape — the same arrangement the audit-log and request-log
    checks use, and the reason they are read from a scrape at all.

    Absence is a WARN rather than a FAIL because each of the three is a
    deliberate choice for some applications: an API behind a gateway that sets
    its headers, a token-authenticated service with no cookies to forge, a
    service with no browser clients. The check names what is absent and what
    that costs, and leaves the decision where it belongs.
    """
    ensure_scrape(ctx)
    if not ctx.metrics_text:
        return [
            CheckResult(
                name="middleware",
                category="security",
                status=CheckStatus.SKIP,
                message="No scrape available — cannot check the middleware stack",
                detail=no_scrape_reason(ctx),
                hint=(
                    "Start the server with telemetry enabled and /metrics "
                    "mounted, then re-run"
                ),
            )
        ]
    published = labelled_series_values(
        ctx.metrics_text, _SECURITY_MIDDLEWARE_SERIES, "kind"
    )
    if not published:
        return [
            CheckResult(
                name="middleware",
                category="security",
                status=CheckStatus.SKIP,
                message="The scrape does not carry the security-middleware gauge",
                detail=(
                    "The running server predates the gauge, or its telemetry "
                    "was configured after its startup sequence ran."
                ),
            )
        ]
    missing = [
        (label, cost)
        for kind, label, cost in _SECURITY_MIDDLEWARE_COSTS
        if published.get(kind, 0.0) < 1
    ]
    if not missing:
        return [
            CheckResult(
                name="middleware",
                category="security",
                status=CheckStatus.PASS,
                message="Security headers, CSRF and CORS are all installed",
            )
        ]
    return [
        CheckResult(
            name="middleware",
            category="security",
            status=CheckStatus.WARN,
            message="Not installed: " + ", ".join(label for label, _ in missing),
            detail="; ".join(f"without {label}, {cost}" for label, cost in missing),
            hint="app.use(SecurityHeadersMiddleware()) / CSRFMiddleware() / CORSMiddleware()",
        )
    ]


#: The lines every Prometheus exposition carries: what tells a scrape from a
#: page that happens to answer 200.
_EXPOSITION_MARKERS = ("# TYPE ", "# HELP ")


def _hand_mounted_scrapes(app: HyperApp) -> list[str]:
    """The GET routes of ``app`` that serve a scrape outside ``mount_metrics``:
    a route at ``/metrics``, or one whose handler is a Prometheus sink's,
    that the gate did not register."""
    found: list[str] = []
    for route in app.router._all_routes:
        if route.method != "GET":
            continue
        handler = route.handler
        is_sink = (
            inspect.ismethod(handler) and handler.__func__ is PrometheusSink.handler
        )
        if (route.pattern == "/metrics" or is_sink) and not is_gated_scrape(handler):
            found.append(f"GET {route.pattern} ({handler.__qualname__})")
    return found


@doctor_check("security", "metrics_ungated", order=49)
def check_metrics_ungated(ctx: DoctorContext) -> list[CheckResult]:
    """Is ``/metrics`` behind the scrape rule, or open to anyone?

    The exposition names every route, queue, tenant count and failure series
    the process has; ``mount_metrics`` serves it only to the scrape token
    (``Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>``), a permitted signed-in
    person or a service identity. FAIL when a route serves it outside that
    gate: with ``--app``, a GET ``/metrics`` route (or one serving a
    Prometheus sink's handler) that ``mount_metrics`` did not register; else a
    running server that answers an anonymous ``GET /metrics`` with an
    exposition while a token is configured or DEBUG is off. Fix: replace
    ``app.get("/metrics")(sink.handler)`` with ``app.mount_metrics(sink.handler)``.
    """
    remedy = (
        "Serve the exposition with app.mount_metrics(handler), never "
        'app.get("/metrics"): the scrape token gates it (TELEMETRY_SCRAPE_TOKEN)'
    )
    if ctx.app is not None:
        ungated = _hand_mounted_scrapes(ctx.app)
        if ungated:
            return [
                CheckResult(
                    name="metrics_ungated",
                    category="security",
                    status=CheckStatus.FAIL,
                    message="A metrics route is registered outside mount_metrics: "
                    + "; ".join(ungated),
                    hint=remedy,
                )
            ]
        return [
            CheckResult(
                name="metrics_ungated",
                category="security",
                status=CheckStatus.PASS,
                message="Every metrics route of the application is mount_metrics'",
            )
        ]
    try:
        probe = probe_metrics(authorized=False)
    except ScrapeUnanswered as exc:
        return [
            CheckResult(
                name="metrics_ungated",
                category="security",
                status=CheckStatus.SKIP,
                message="The running server did not answer an anonymous scrape",
                detail=str(exc),
            )
        ]
    if probe is None:
        return [
            CheckResult(
                name="metrics_ungated",
                category="security",
                status=CheckStatus.SKIP,
                message="No running server to probe (pass --app to read its routes)",
            )
        ]
    status, body = probe
    exposed = status == 200 and any(m in body for m in _EXPOSITION_MARKERS)
    admitted_by_debug = not scrape_token() and parse_bool(get_setting("DEBUG"))
    if exposed and not admitted_by_debug:
        return [
            CheckResult(
                name="metrics_ungated",
                category="security",
                status=CheckStatus.FAIL,
                message="The running server serves /metrics to an anonymous client",
                detail=f"GET /metrics with no credential answered {status} with an exposition",
                hint=remedy,
            )
        ]
    return [
        CheckResult(
            name="metrics_ungated",
            category="security",
            status=CheckStatus.PASS,
            message=(
                "An anonymous scrape is admitted only because DEBUG is on and no "
                "scrape token is set"
                if exposed
                else f"An anonymous scrape is refused ({status})"
            ),
        )
    ]
