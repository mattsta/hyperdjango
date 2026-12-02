"""Doctor checks: Configuration validation."""

import contextlib
import os
import pathlib
import resource
import subprocess
import sys
from urllib.parse import urlsplit

from hyperdjango.capacity import (
    POOL_HEADROOM,
    WORKER_AUTO_CEILING,
    WORKER_AUTO_MIN,
    WORKER_HARD_MAX,
    PoolCapacity,
)
from hyperdjango.conf import (
    DEFAULT_CACHE_TTL,
    DEFAULT_LISTEN_BACKLOG,
    SETTING_DEFINITIONS,
    get_setting,
    is_explicitly_set,
    parse_bool,
    resolve_database_url,
    resolve_thread_count,
)
from hyperdjango.connparams import ConnectionTarget, describe_connection_url
from hyperdjango.database import resolve_pool_capacity
from hyperdjango.doctor._checks_build import read_native_config
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.doctor._scrape import ensure_scrape, labelled_series_values
from hyperdjango.process_scope import (
    ROLE_CONSEQUENCES,
    ROLE_REMEDIES,
    AuthorityRole,
    process_local_authorities,
)
from hyperdjango.urlsafe import redact_url_password, redact_urls_in_text

_POSTGRES_SCHEMES = frozenset({"postgres", "postgresql"})


def _effective_pool_size() -> PoolCapacity:
    """The pool this process will create — asked of the code that creates it.

    Both pool checks report on the pool that exists, because they read the
    single resolver `Database.__init__` reads. The doctor used to restate a
    formula instead: `min(max(cpu_count * 2, 32), 128)`, described as the
    native auto-tune. That auto-tune never runs — `Database` always passes an
    explicit size — so on any machine where `cpu_count * 2` differs from the
    derived worker budget both checks graded a pool the process did not have.
    """
    return resolve_pool_capacity()


def describe_target(target: ConnectionTarget) -> str:
    """One line naming what a connection URL makes the driver try: every host
    in order, the database, and the transport and session choices."""
    hosts = ", ".join(
        (
            f"{h.host or h.hostaddr} (socket)"
            if h.unix
            else f"{h.host or h.hostaddr}:{h.port}"
        )
        + (f" [hostaddr {h.hostaddr}]" if h.hostaddr and h.host else "")
        for h in target.hosts
    )
    return (
        f"hosts {hosts}; database {target.database or '(the user name)'}; "
        f"sslmode {target.sslmode}; gssencmode {target.gssencmode}; "
        f"target_session_attrs {target.target_session_attrs}"
        + (
            f"; load_balance_hosts {target.load_balance_hosts}"
            if len(target.hosts) > 1
            else ""
        )
    )


@doctor_check("config", "database_url_format", order=10)
def check_database_url(ctx: DoctorContext) -> list[CheckResult]:
    """The connection URL as the native driver reads it: a postgres scheme,
    then every parameter the driver honours -- a multi-host failover list
    (``host1:5432,host2:5432``), ``sslmode``, ``gssencmode``,
    ``target_session_attrs`` -- and nothing it refuses (``connect_timeout``,
    an unknown ``sslmode``), each named. PASS reports what a pool would try."""
    # Fall back to the single connection-URL authority (honors DATABASE_URL,
    # HYPER_DATABASE_URL, and the libpq PG* set) — the same value the server
    # and CLI use — so the doctor checks the URL that will actually be used.
    url = ctx.database_url or resolve_database_url()
    if not url:
        return [
            CheckResult(
                name="database_url_format",
                category="config",
                status=CheckStatus.SKIP,
                message="No DATABASE_URL configured",
            )
        ]

    scheme = urlsplit(url).scheme
    if scheme not in _POSTGRES_SCHEMES:
        return [
            CheckResult(
                name="database_url_format",
                category="config",
                status=CheckStatus.FAIL,
                message=f"Invalid scheme: {scheme}",
                hint="Use postgres:// or postgresql:// scheme",
            )
        ]
    try:
        target = describe_connection_url(url)
    except ValueError as exc:
        return [
            CheckResult(
                name="database_url_format",
                category="config",
                status=CheckStatus.FAIL,
                message=(
                    "the database driver refuses the URL: "
                    f"{redact_urls_in_text(str(exc))}"
                ),
                detail=redact_url_password(url),
                hint="Every parameter in the URL must be one the native driver "
                "honours (docs/database.md lists them); give a timeout as the "
                "CONNECT_TIMEOUT_MS setting.",
            )
        ]
    return [
        CheckResult(
            name="database_url_format",
            category="config",
            status=CheckStatus.PASS,
            message="DATABASE_URL valid",
            detail=describe_target(target),
        )
    ]


@doctor_check("config", "pool_size_vs_cpu", order=20)
def check_pool_size(ctx: DoctorContext) -> list[CheckResult]:
    """The database pool size this process will create (the resolver Database
    itself reads) against the CPU count. WARN when it is above four per
    core or below two."""
    capacity = _effective_pool_size()
    effective = capacity.resolved
    cpu_count = os.cpu_count() or 4

    status = CheckStatus.PASS
    hint = ""
    if effective > cpu_count * 4:
        status = CheckStatus.WARN
        hint = f"Pool size {effective} is very high for {cpu_count} cores"
    elif effective < 2:
        status = CheckStatus.WARN
        hint = "Pool size too small for concurrent requests"

    return [
        CheckResult(
            name="pool_size_vs_cpu",
            category="config",
            status=status,
            message=(
                f"Pool size: {effective} ({capacity.source.value}) "
                f"for {cpu_count} cores"
            ),
            detail=capacity.reason,
            hint=hint,
        )
    ]


@doctor_check("config", "pool_size_vs_thread_count", order=25)
def check_pool_size_vs_thread_count(ctx: DoctorContext) -> list[CheckResult]:
    """Warn if pool_size is undersized for the configured thread count.

    pg.zig's thread-owned slot fast path (see zig/src/db.zig
    `acquireConnByHandle` → `tryThreadOwned`) pins one connection per
    Zig HTTP worker thread for the lifetime of the process. If
    pool_size < thread_pool_size, the excess worker threads block
    forever in pool.acquire with no wakeup path (slot-holders never
    release). A derived pool size always clears the worker count with
    headroom to spare, but an operator who sets HYPER_POOL_SIZE=N below their
    thread count gets exactly the number they named, and can still hit this.

    The comparison is against the RESOLVED worker count, not the
    ``THREAD_POOL_SIZE`` setting. Against the setting this check passed on
    exactly the machines that have the problem: a 64-core host starts 64
    workers, and ``HYPER_POOL_SIZE=40`` was reported adequate "for
    thread_pool_size 24" while 24 of those workers would block forever.
    """
    thread_pool_size = resolve_thread_count().resolved
    # The size the pool is actually created with, from the resolver
    # `Database.__init__` uses, so this check and pool_size_vs_cpu grade the
    # pool the process has rather than two restatements of a formula.
    effective = _effective_pool_size().resolved

    # Need pool headroom above the worker count: the main thread pins one, and
    # every thread the platform starts (task workers, schedulers, the pool
    # heartbeat, a service's background jobs, executor threads) is a per-op
    # thread (hyperdjango.threadstart) taking a connection per operation from
    # what the request workers leave. Those threads never pin, so they are not
    # a term here: however many run, they share the headroom by turns.
    required_minimum = thread_pool_size + 1
    comfortable_minimum = thread_pool_size + POOL_HEADROOM

    if effective < required_minimum:
        return [
            CheckResult(
                name="pool_size_vs_thread_count",
                category="config",
                status=CheckStatus.FAIL,
                message=(
                    f"Pool size {effective} < thread_pool_size "
                    f"{thread_pool_size} — PATHOLOGICAL"
                ),
                detail=(
                    "pg.zig pins one connection per worker thread for "
                    "the process lifetime. Excess worker threads will "
                    "block forever in pool.acquire with no wakeup path."
                ),
                hint=(
                    f"Set HYPER_POOL_SIZE >= {comfortable_minimum} "
                    f"(or raise thread_pool_size floor)"
                ),
            )
        ]
    if effective < comfortable_minimum:
        return [
            CheckResult(
                name="pool_size_vs_thread_count",
                category="config",
                status=CheckStatus.WARN,
                message=(
                    f"Pool size {effective} is tight vs thread_pool_size "
                    f"{thread_pool_size}"
                ),
                detail=(
                    "No headroom for debug endpoints, pool heartbeat, "
                    "auto-tuner, or background tasks — any of them "
                    "could cause per-request contention."
                ),
                hint=(
                    f"Consider raising HYPER_POOL_SIZE to "
                    f"{comfortable_minimum} for comfortable headroom"
                ),
            )
        ]
    return [
        CheckResult(
            name="pool_size_vs_thread_count",
            category="config",
            status=CheckStatus.PASS,
            message=(
                f"Pool size {effective} is adequate for "
                f"thread_pool_size {thread_pool_size}"
            ),
            detail=f"Headroom: {effective - thread_pool_size} slots above worker threads",
        )
    ]


@doctor_check("config", "native_setting_bounds", order=25)
def check_native_setting_bounds(ctx: DoctorContext) -> list[CheckResult]:
    """Assert the declared setting bounds match the layer that enforces them.

    A validated range is only useful if it is the range the server actually
    applies. THREAD_POOL_SIZE was declared with a maximum of 128 while the
    native server accepted up to its hard ceiling, so a perfectly legal value
    was rejected on the one path that goes through validation (a Django setting)
    and sailed past on every other (the env var the server reads itself). This
    fails loudly if the two drift apart again, and separately reports a
    configured pool size the automatic sizer would never choose on its own.
    """
    results: list[CheckResult] = []

    workers = SETTING_DEFINITIONS["THREAD_POOL_SIZE"]
    body = SETTING_DEFINITIONS["MAX_BODY_SIZE"]
    mismatches: list[str] = []
    if workers.max_value != WORKER_HARD_MAX:
        mismatches.append(
            f"THREAD_POOL_SIZE max_value={workers.max_value} but the native "
            f"server clamps an explicit override at {WORKER_HARD_MAX}"
        )
    if workers.default != WORKER_AUTO_MIN:
        mismatches.append(
            f"THREAD_POOL_SIZE default={workers.default} but the native auto "
            f"sizer floors at {WORKER_AUTO_MIN}"
        )
    if (body.min_value or 0) < 1:
        mismatches.append(
            "MAX_BODY_SIZE allows 0, which the native server cannot express — "
            "it uses the value as an in-memory buffering threshold"
        )

    if mismatches:
        results.append(
            CheckResult(
                name="native_setting_bounds",
                category="config",
                status=CheckStatus.FAIL,
                message="Declared setting bounds disagree with the native server",
                detail="; ".join(mismatches),
                hint=(
                    "Re-export the bounds from hyperdjango.capacity in "
                    "hyperdjango/conf.py instead of restating the numbers"
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="native_setting_bounds",
                category="config",
                status=CheckStatus.PASS,
                message="Declared setting bounds match the native server",
                detail=(
                    f"THREAD_POOL_SIZE auto [{WORKER_AUTO_MIN}, "
                    f"{WORKER_AUTO_CEILING}], explicit ceiling {WORKER_HARD_MAX}"
                ),
            )
        )

    configured = int(get_setting("THREAD_POOL_SIZE") or 0)
    if configured > WORKER_AUTO_CEILING:
        results.append(
            CheckResult(
                name="thread_pool_size_above_auto_ceiling",
                category="config",
                status=CheckStatus.WARN,
                message=(
                    f"THREAD_POOL_SIZE={configured} is above the auto ceiling "
                    f"of {WORKER_AUTO_CEILING}"
                ),
                detail=(
                    "Legal, but the automatic sizer would never choose this — "
                    "each worker reserves a full thread stack, and the database "
                    "pool must hold one connection per worker."
                ),
                hint=f"Confirm HYPER_POOL_SIZE >= {configured + 8}",
            )
        )
    return results


@doctor_check("config", "cache_ttl", order=30)
def check_cache_ttl(ctx: DoctorContext) -> list[CheckResult]:
    """The default cache TTL the cache layer applies. Informational: always PASS."""
    return [
        CheckResult(
            name="cache_ttl",
            category="config",
            status=CheckStatus.PASS,
            message=f"Cache TTL: {DEFAULT_CACHE_TTL}s",
        )
    ]


#: Mail backends that deliberately do not deliver: one prints to stdout,
#: the other keeps messages in a list for tests. Both report success, so a
#: production deploy left on one of them silently discards every
#: password-reset and notification email with nothing to show for it.
DEV_EMAIL_BACKENDS = frozenset({"console", "memory"})


@doctor_check("config", "email_backend", order=35)
def check_email_backend(ctx: DoctorContext) -> list[CheckResult]:
    """Flag a mail backend that cannot deliver outside development.

    Deliberately in the "config" category, not "security": the CI gate
    escalates any non-PASS security check to a hard failure, and a pipeline
    that intentionally runs on the console backend should be told about it,
    not broken by it.
    """
    if parse_bool(get_setting("DEBUG")):
        return [
            CheckResult(
                name="email_backend",
                category="config",
                status=CheckStatus.SKIP,
                message="DEBUG is on — a development mail backend is expected",
            )
        ]

    backend = str(get_setting("EMAIL_BACKEND")).strip().lower()
    if backend in DEV_EMAIL_BACKENDS:
        return [
            CheckResult(
                name="email_backend",
                category="config",
                status=CheckStatus.WARN,
                message=f"EMAIL_BACKEND is {backend!r} with DEBUG off",
                detail=(
                    "This backend reports success without delivering anything, "
                    "so every password-reset and notification email is "
                    "silently discarded."
                ),
                hint="Set EMAIL_BACKEND=smtp with EMAIL_HOST/EMAIL_PORT",
            )
        ]

    host = str(get_setting("EMAIL_HOST")).strip()
    if not host:
        return [
            CheckResult(
                name="email_backend",
                category="config",
                status=CheckStatus.WARN,
                message=f"EMAIL_BACKEND is {backend!r} but EMAIL_HOST is empty",
                hint="Set EMAIL_HOST to your SMTP server's hostname",
            )
        ]

    return [
        CheckResult(
            name="email_backend",
            category="config",
            status=CheckStatus.PASS,
            message=f"Mail backend: {backend} via {host}",
        )
    ]


@doctor_check("config", "connect_timeout", order=40)
def check_connect_timeout(ctx: DoctorContext) -> list[CheckResult]:
    """The CONNECT_TIMEOUT_MS setting: the budget one database connect (TCP, TLS
    and authentication, every host of a failover list) runs under. WARN
    outside 100 ms .. 300 s."""
    timeout_ms = int(get_setting("CONNECT_TIMEOUT_MS") or 10000)
    status = CheckStatus.PASS
    if timeout_ms < 100 or timeout_ms > 300000:
        status = CheckStatus.WARN

    return [
        CheckResult(
            name="connect_timeout",
            category="config",
            status=status,
            message=f"Connect timeout: {timeout_ms}ms",
            hint="" if status == CheckStatus.PASS else "Recommended: 100ms-300s",
        )
    ]


# ── Native HTTP server tuning ─────────────────────────────────────────────
# These settings are read by the Zig HTTP layer (see zig/src/py.zig and
# zig/src/server.zig). The defaults mirrored here come from conf, which is also
# what the settings->native bridge publishes, so there is one copy of each
# number rather than one per reader.


def _native_backlog_and_source() -> tuple[int, str]:
    """The listen backlog and where the number came from.

    When a server is running in this process the answer is read back from the
    native layer — the value the kernel was actually given. Otherwise it is the
    configured one, and the check says so, because a configured value is a
    prediction and the two used to be reported identically.
    """
    cfg = read_native_config()
    if cfg.resolved:
        return cfg.listen_backlog, "running"
    backlog = int(get_setting("LISTEN_BACKLOG") or 0)
    if backlog <= 0:
        backlog = DEFAULT_LISTEN_BACKLOG
    return backlog, "configured" if is_explicitly_set("LISTEN_BACKLOG") else "default"


def _read_somaxconn() -> int | None:
    """Kernel accept-queue cap. Returns None if it can't be determined."""
    if sys.platform == "linux":
        try:
            return int(pathlib.Path("/proc/sys/net/core/somaxconn").read_text().strip())
        except OSError, ValueError:
            return None
    # darwin / *BSD expose it via sysctl kern.ipc.somaxconn
    for key in ("kern.ipc.somaxconn", "net.core.somaxconn"):
        try:
            out = subprocess.run(
                ["sysctl", "-n", key],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if out.returncode == 0 and out.stdout.strip():
                return int(out.stdout.strip())
        except OSError, ValueError, subprocess.SubprocessError:
            continue
    return None


@doctor_check("config", "http_server_model", order=50)
def check_http_server_model(ctx: DoctorContext) -> list[CheckResult]:
    """Sanity-check the native HTTP connection model + its shedding cap."""
    model = str(get_setting("HTTP_SERVER_MODEL") or "reactor").lower()
    if model not in ("reactor", "threaded"):
        return [
            CheckResult(
                name="http_server_model",
                category="config",
                status=CheckStatus.WARN,
                message=f"Unknown HTTP_SERVER_MODEL: {model!r}",
                hint="Use 'reactor' (safe default) or 'threaded' (bounded conns)",
            )
        ]

    if model == "threaded":
        thread_pool_size = resolve_thread_count().resolved
        max_pending = get_setting("HTTP_MAX_PENDING")
        backlog = (
            "no limit (never shed)"
            if max_pending is None
            else f"≈ {int(max_pending) or thread_pool_size * 8} pending conns"
        )
        return [
            CheckResult(
                name="http_server_model",
                category="config",
                status=CheckStatus.WARN,
                message=(
                    f"HTTP model 'threaded' — live connections capped at "
                    f"thread_pool_size ({thread_pool_size})"
                ),
                detail=(
                    f"Load-shed backlog {backlog} "
                    f"(HTTP_MAX_PENDING={'none' if max_pending is None else max_pending or 'auto'}). Excess "
                    "connections get a fast 503, and a slow or hostile client "
                    "holds its worker thread until its request is complete or "
                    "the receive timeout fires. 'reactor' parks partial requests "
                    "and idle connections without a worker."
                ),
                hint=(
                    "Use 'threaded' only for trusted clients on known-bounded "
                    "connection counts (internal services); public-facing "
                    "deploys use 'reactor'"
                ),
            )
        ]

    return [
        CheckResult(
            name="http_server_model",
            category="config",
            status=CheckStatus.PASS,
            message="HTTP model 'reactor' (safe default — graceful under load)",
        )
    ]


@doctor_check("config", "listen_backlog", order=51)
def check_listen_backlog(ctx: DoctorContext) -> list[CheckResult]:
    """Warn when the listen backlog exceeds the kernel somaxconn (silent clamp)."""
    backlog, src = _native_backlog_and_source()
    somaxconn = _read_somaxconn()

    if somaxconn is None:
        return [
            CheckResult(
                name="listen_backlog",
                category="config",
                status=CheckStatus.PASS,
                message=f"Listen backlog: {backlog} ({src})",
                detail="Could not read kernel somaxconn to cross-check.",
            )
        ]

    if backlog > somaxconn:
        return [
            CheckResult(
                name="listen_backlog",
                category="config",
                status=CheckStatus.WARN,
                message=(
                    f"Listen backlog {backlog} > somaxconn {somaxconn} — "
                    "kernel silently clamps the accept queue"
                ),
                detail=(
                    "Under a connection storm the accept queue fills at "
                    f"{somaxconn} and drops SYNs before userspace can shed."
                ),
                hint=(
                    "Raise the sysctl (net.core.somaxconn on Linux, "
                    "kern.ipc.somaxconn on macOS) to at least the backlog"
                ),
            )
        ]

    return [
        CheckResult(
            name="listen_backlog",
            category="config",
            status=CheckStatus.PASS,
            message=f"Listen backlog: {backlog} ({src}) ≤ somaxconn {somaxconn}",
        )
    ]


@doctor_check("config", "fd_limit", order=52)
def check_fd_limit(ctx: DoctorContext) -> list[CheckResult]:
    """In reactor mode live connections are bounded by open-fd limit, not the
    pool — warn if RLIMIT_NOFILE is too low to cover the accept backlog plus
    pool + worker headroom."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

    backlog, _src = _native_backlog_and_source()
    pool_effective = _effective_pool_size().resolved
    thread_pool_size = resolve_thread_count().resolved
    # Rough floor: one fd per queued connection + pool sockets + worker fds,
    # plus a fixed slack for listeners, logs, the native runtime, etc.
    expected = backlog + pool_effective + thread_pool_size + 64

    if soft != resource.RLIM_INFINITY and soft < expected:
        return [
            CheckResult(
                name="fd_limit",
                category="config",
                status=CheckStatus.WARN,
                message=(
                    f"Open-fd limit {soft} < ~{expected} needed for "
                    f"backlog {backlog} + pool {pool_effective} + workers"
                ),
                detail=(
                    "In reactor mode live connections are bounded by fds, not "
                    "the pool. A low limit caps concurrent connections and can "
                    "cause accept() failures under load."
                ),
                hint=(
                    f"Raise the soft limit (ulimit -n / LimitNOFILE) toward "
                    f"{hard if hard != resource.RLIM_INFINITY else 65536}"
                ),
            )
        ]

    soft_disp = "unlimited" if soft == resource.RLIM_INFINITY else str(soft)
    return [
        CheckResult(
            name="fd_limit",
            category="config",
            status=CheckStatus.PASS,
            message=f"Open-fd limit: {soft_disp} (need ~{expected})",
        )
    ]


@doctor_check("config", "send_timeout", order=53)
def check_send_timeout(ctx: DoctorContext) -> list[CheckResult]:
    """Sanity-check the slow-client socket send timeout (SEND_TIMEOUT_MS)."""
    native = read_native_config()
    timeout_ms = (
        native.send_timeout_ms
        if native.resolved
        else int(
            get_setting("SEND_TIMEOUT_MS")
            or 0  # 0 = the "disabled" value below; keep the explicit 0 the user set
        )
    )
    if not native.resolved and not is_explicitly_set("SEND_TIMEOUT_MS"):
        return [
            CheckResult(
                name="send_timeout",
                category="config",
                status=CheckStatus.PASS,
                message=f"Send timeout: {timeout_ms}ms (default)",
            )
        ]

    if timeout_ms == 0:
        return [
            CheckResult(
                name="send_timeout",
                category="config",
                status=CheckStatus.WARN,
                message="Send timeout disabled (0 = unbounded)",
                detail="Slow/stuck clients can pin a worker's send indefinitely.",
                hint="Set HYPER_SEND_TIMEOUT_MS to a positive value (e.g. 30000)",
            )
        ]

    return [
        CheckResult(
            name="send_timeout",
            category="config",
            status=CheckStatus.PASS,
            message=f"Send timeout: {timeout_ms}ms",
        )
    ]


@doctor_check("config", "ephemeral_port_overlap", order=60)
def check_ephemeral_port_overlap(ctx: DoctorContext) -> list[CheckResult]:
    """The server's fixed port must not sit inside the kernel's EPHEMERAL
    port range without a reservation — the kernel then hands it out as an
    outbound SOURCE port and bind() randomly fails with EADDRINUSE. Stock
    ranges (32768-60999) never overlap common server ports; the failure mode
    appears on boxes tuned for load generation (range widened to 1024-65535)
    and presents as nondeterministic startup failures under load."""
    range_path = pathlib.Path("/proc/sys/net/ipv4/ip_local_port_range")
    if not range_path.exists():
        return [
            CheckResult(
                name="ephemeral_port_overlap",
                category="config",
                status=CheckStatus.SKIP,
                message="ephemeral port range not inspectable (non-Linux)",
            )
        ]
    try:
        lo_s, hi_s = range_path.read_text().split()
        port = int(get_setting("PORT") or 8000)
    except OSError, ValueError:
        return [
            CheckResult(
                name="ephemeral_port_overlap",
                category="config",
                status=CheckStatus.SKIP,
                message="ephemeral port range unreadable",
            )
        ]
    # The reservation list is optional: a kernel built without it, or a
    # container that does not expose it, still has an ephemeral range worth
    # diagnosing. Unreadable means "nothing is reserved", not "say nothing".
    reserved = ""
    with contextlib.suppress(OSError):
        reserved = (
            pathlib.Path("/proc/sys/net/ipv4/ip_local_reserved_ports")
            .read_text()
            .strip()
        )
    lo, hi = int(lo_s), int(hi_s)

    def _is_reserved(p: int) -> bool:
        for part in reserved.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                if int(a) <= p <= int(b):
                    return True
            elif int(part) == p:
                return True
        return False

    overlapped = lo <= port <= hi and not _is_reserved(port)
    return [
        CheckResult(
            name="ephemeral_port_overlap",
            category="config",
            status=CheckStatus.WARN if overlapped else CheckStatus.PASS,
            message=(
                f"server port {port} is INSIDE the ephemeral range {lo}-{hi} "
                "and not reserved — bind() can randomly fail with EADDRINUSE"
                if overlapped
                else f"server port {port} clear of ephemeral range {lo}-{hi}"
            ),
            hint=(
                f"sudo sysctl -w net.ipv4.ip_local_reserved_ports={port} "
                "(and persist it in /etc/sysctl.d/)"
                if overlapped
                else ""
            ),
        )
    ]


#: The gauge family a running server publishes, one sample per role, counting
#: the installed authorities of that role whose state lives in its memory.
_PROCESS_LOCAL_SERIES = "hyperdjango_process_local_authorities"

#: Role names as the scrape spells them, for reading its labels back.
_ROLE_BY_NAME: frozendict[str, AuthorityRole] = frozendict(
    {role.value: role for role in AuthorityRole}
)


def _process_local_roles(ctx: DoctorContext) -> dict[AuthorityRole, list[str]]:
    """Every process-local authority this run can see, by role, with where from.

    Three sources, because the answer lives in three places: this process's
    own installations (a doctor run inside the application — a test, an
    embedded check), a running server's scrape (the application's process,
    which the CLI's process never is), and the settings file for the one
    authority a setting chooses (``CACHE_BACKEND``).
    """
    found: dict[AuthorityRole, list[str]] = {}
    for entry in process_local_authorities():
        found.setdefault(entry.role, []).append(entry.implementation)
    ensure_scrape(ctx)
    if ctx.metrics_text:
        published = labelled_series_values(
            ctx.metrics_text, _PROCESS_LOCAL_SERIES, "role"
        )
        for role_name, count in published.items():
            role = _ROLE_BY_NAME.get(role_name)
            if role is not None and count >= 1:
                found.setdefault(role, []).append("the running server's scrape")
    if str(get_setting("CACHE_BACKEND") or "memory") == "memory":
        found.setdefault(AuthorityRole.CACHE, []).append("CACHE_BACKEND='memory'")
    return found


@doctor_check("config", "process_local_authorities", order=70)
def check_process_local_authorities(ctx: DoctorContext) -> list[CheckResult]:
    """Cross-process state is durable or refused.

    With ``PROCESS_COUNT`` above one, every authority that decides from state
    in one process's memory — a limiter's counters, a lockout's failures, a
    queue's circuit breakers, a scheduler's ticks — decides differently in
    each process, and nothing inside any single process can see it happening.
    That is a FAIL naming each role, what goes wrong with it and what to use
    instead. With one process the same authorities are correct, and the check
    lists which of them would have to change before a second is added.
    """
    process_count = int(get_setting("PROCESS_COUNT"))
    found = _process_local_roles(ctx)
    if not found:
        return [
            CheckResult(
                name="process_local_authorities",
                category="config",
                status=CheckStatus.PASS,
                message=(
                    f"PROCESS_COUNT={process_count}; no process-local authority "
                    "is installed"
                ),
            )
        ]
    roles = sorted(found, key=lambda r: r.value)
    listed = "; ".join(
        f"{role.value} ({', '.join(sorted(set(found[role])))})" for role in roles
    )
    if process_count <= 1:
        return [
            CheckResult(
                name="process_local_authorities",
                category="config",
                status=CheckStatus.PASS,
                message=(
                    f"PROCESS_COUNT=1; {len(roles)} role(s) keep their state in "
                    "this process, which is correct for one process"
                ),
                detail=f"Change before running a second process: {listed}",
            )
        ]
    return [
        CheckResult(
            name="process_local_authorities",
            category="config",
            status=CheckStatus.FAIL,
            message=(
                f"PROCESS_COUNT={process_count}, and {len(roles)} role(s) decide "
                f"from one process's memory: {', '.join(r.value for r in roles)}"
            ),
            detail="; ".join(
                f"{role.value} ({', '.join(sorted(set(found[role])))}): "
                f"{ROLE_CONSEQUENCES[role]}"
                for role in roles
            ),
            hint="; ".join(f"{role.value} → {ROLE_REMEDIES[role]}" for role in roles),
        )
    ]
