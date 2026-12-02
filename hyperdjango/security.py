"""
Security event audit log.

Tracks security-relevant events separate from admin CRUD audit log:
- Authentication: login success/failure, logout, password change
- Authorization: permission denied, CSRF violation
- Rate limiting: rate limit exceeded
- Sessions: session created/destroyed, fixation attempt
- Suspicious: SQL injection attempt, XSS attempt, path traversal

Uses PostgreSQL UNLOGGED table for fast writes with multi-server visibility.

Usage:
    from hyperdjango.security import SecurityLog, SecurityEvent

    log = SecurityLog(db)  # hyper_security_log is created by hyper setup

    # Log events
    await log.log(SecurityEvent.LOGIN_SUCCESS, user_id=42, ip="1.2.3.4")
    await log.log(SecurityEvent.LOGIN_FAILED, ip="1.2.3.4", detail="invalid password")
    await log.log(SecurityEvent.PERMISSION_DENIED, user_id=42, detail="missing edit_product")
    await log.log(SecurityEvent.RATE_LIMIT_HIT, ip="1.2.3.4", detail="100/min exceeded")

    # Query
    events = await log.get_recent(limit=50)
    user_events = await log.get_for_user(42)
    ip_events = await log.get_for_ip("1.2.3.4")
    failed_logins = await log.get_by_event(SecurityEvent.LOGIN_FAILED, since_hours=1)

How long events are kept is the table's ``Meta.retention``
(``SECURITY_LOG_RETENTION_DAYS``, 90 by default), carried out by the platform's
one retention sweeper — ``add_retention_sweep`` on the application's job queue,
or ``retention.expire(SecurityLogEntry)`` for a pass now.
"""

import asyncio
import threading
from collections.abc import Coroutine
from datetime import datetime, timedelta

from hyperdjango.conf import get_setting
from hyperdjango.enums import Enum
from hyperdjango.logging import logger
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Index,
    Model,
)
from hyperdjango.retention import Retention
from hyperdjango.telemetry import metrics as _tel_metrics


class SecurityEvent(Enum):
    """Security event types."""

    # Authentication
    LOGIN_SUCCESS = "login_success"
    LOGIN_FAILED = "login_failed"
    LOGOUT = "logout"
    PASSWORD_CHANGED = "password_changed"
    PASSWORD_RESET_REQUESTED = "password_reset_requested"
    PASSWORD_RESET_COMPLETED = "password_reset_completed"

    # Authorization
    PERMISSION_DENIED = "permission_denied"
    CSRF_VIOLATION = "csrf_violation"
    AUTH_REQUIRED = "auth_required"
    # A /metrics request the one scrape rule refused (hyperdjango.telemetry.
    # scrape): every service records it the same way, its detail the bounded
    # reason (ScrapeRefusal), never the presented credential.
    METRICS_SCRAPE_REFUSED = "metrics_scrape_refused"

    # Rate limiting
    RATE_LIMIT_HIT = "rate_limit_hit"

    # Credentials. A minted or revoked API key is a new or ended way in to an
    # account, recorded by the platform's key verbs with the key's public id
    # and display prefix — never the key itself.
    API_KEY_CREATED = "api_key_created"
    API_KEY_REVOKED = "api_key_revoked"

    # Sessions
    #
    # There is no SESSION_FIXATION_ATTEMPT. Detecting one means recognising a
    # session id the server never issued being presented as valid, and this
    # platform cannot: `login` rotates the id unconditionally, so a fixed id
    # is replaced rather than noticed, and an id that was never issued simply
    # misses the store and is indistinguishable from an expired or forged
    # cookie — which is what INVALID_TOKEN already records. A member nothing
    # can ever emit is worse than an absent one: an operator querying for it
    # after a suspected fixation attack reads the empty result as "it did not
    # happen" rather than "nothing ever looked".
    SESSION_CREATED = "session_created"
    SESSION_DESTROYED = "session_destroyed"
    SESSION_EXPIRED = "session_expired"

    # Suspicious activity
    SUSPICIOUS_INPUT = "suspicious_input"
    PATH_TRAVERSAL_ATTEMPT = "path_traversal_attempt"
    INVALID_TOKEN = "invalid_token"

    # Outbound delivery (hyperdjango.webhooks). A refused target is a URL an
    # owner registered — or a name that re-resolved between registration and
    # a send — that points at a non-public address: the shape of a
    # server-side request forgery attempt. A disabled endpoint is one the
    # receiver itself retired (HTTP 410) and the platform stopped sending to.
    WEBHOOK_TARGET_REFUSED = "webhook_target_refused"
    WEBHOOK_ENDPOINT_DISABLED = "webhook_endpoint_disabled"


class SecurityLogEntry(TimestampMixin, Model):
    """One security event: what happened, to whom, from where, and when.

    This class is the only description of ``hyper_security_log``; ``hyper
    setup`` and :meth:`SecurityLog.ensure_table` both create it from here. The
    table is UNLOGGED — a high-volume trail that may lose its last moments in a
    crash rather than pay WAL on every failed login. The indexes are the four
    reads :class:`SecurityLog` makes: by event, by user, by address, newest
    first. An event is kept ``SECURITY_LOG_RETENTION_DAYS`` past its
    ``timestamp``, read at every pass of the retention sweeper.
    """

    class Meta:
        table = "hyper_security_log"
        unlogged = True
        retention = Retention(
            keep=lambda: timedelta(
                days=int(get_setting("SECURITY_LOG_RETENTION_DAYS"))
            ),
            field="timestamp",
        )
        indexes = [
            Index(fields=("event",), name="idx_seclog_event"),
            Index(
                fields=("user_id",),
                where="user_id IS NOT NULL",
                name="idx_seclog_user",
            ),
            Index(
                fields=("ip_address",),
                where="ip_address IS NOT NULL",
                name="idx_seclog_ip",
            ),
            Index(fields=("-timestamp",), name="idx_seclog_ts"),
        ]

    id: int = Field(primary_key=True, auto=True)
    event: str = Field()
    user_id: int | None = Field(default=None)
    ip_address: str | None = Field(default=None)
    user_agent: str | None = Field(default=None)
    path: str | None = Field(default=None)
    detail: str | None = Field(default=None)
    timestamp: datetime = Field(db_default=DatabaseDefault("now()"))


def _row_to_dict(row) -> dict[str, int | str | None]:
    cols = [
        "id",
        "event",
        "user_id",
        "ip_address",
        "user_agent",
        "path",
        "detail",
        "timestamp",
    ]
    if isinstance(row, dict):
        return {c: row.get(c) for c in cols}
    return dict(zip(cols, row))


class SecurityLog:
    """Security event audit log backed by PostgreSQL UNLOGGED table.

    UNLOGGED = no WAL writes, fast for high-volume security events.
    Survives process restarts but not crashes (acceptable for logs).

    Write batching (opt-in):
        ``SecurityLog(db, batch_size=N)`` buffers events and writes them in a
        single multi-row INSERT once ``N`` have accumulated. This cuts write
        amplification during a brute-force burst (one INSERT per failed login
        becomes one INSERT per N). ``batch_size=1`` (the default) preserves the
        original write-through behaviour.

        Buffered events live in memory until flushed, so they share the same
        durability envelope as the UNLOGGED table (lost on crash). Call
        :meth:`flush` on shutdown / periodically to bound that window.
    """

    def __init__(self, db, *, batch_size: int = 1):
        self.db = db
        self._batch_size = max(1, batch_size)
        # Pending (event, user_id, ip, user_agent, path, detail) tuples.
        self._buffer: list[tuple] = []
        self._buffer_lock = threading.Lock()

    async def ensure_table(self):
        """Create the security log table and its indexes from
        :class:`SecurityLogEntry`, the provisioning ``hyper setup`` runs (a
        table an older release created is repaired to the model first).

        Failures are raised: a log table that could not be created is a trail
        every write to fails, and a missing index is a query that scans it.
        """
        await provision_tables(self.db, [SecurityLogEntry])

    async def log(
        self,
        event: SecurityEvent,
        *,
        user_id: int | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        path: str | None = None,
        detail: str | None = None,
    ):
        """Log a security event.

        With ``batch_size == 1`` this writes immediately. With a larger batch
        size the event is buffered and flushed as one multi-row INSERT once the
        buffer fills.
        """
        row = (event.value, user_id, ip, user_agent, path, detail)

        if self._batch_size <= 1:
            await self._write_rows([row])
            return

        to_flush: list[tuple] | None = None
        with self._buffer_lock:
            self._buffer.append(row)
            if len(self._buffer) >= self._batch_size:
                to_flush = self._buffer
                self._buffer = []
        if to_flush:
            await self._write_rows(to_flush)

    async def flush(self):
        """Write any buffered events immediately. Safe to call when empty."""
        with self._buffer_lock:
            to_flush = self._buffer
            self._buffer = []
        if to_flush:
            await self._write_rows(to_flush)

    async def _write_rows(self, rows: list[tuple]):
        """Insert one or more event rows in a single statement."""
        if not rows:
            return
        cols = "(event, user_id, ip_address, user_agent, path, detail)"
        placeholders = []
        params: list = []
        for i, row in enumerate(rows):
            base = i * 6
            placeholders.append(
                f"(${base + 1}, ${base + 2}, ${base + 3}, "
                f"${base + 4}, ${base + 5}, ${base + 6})"
            )
            params.extend(row)
        sql = f"INSERT INTO hyper_security_log {cols} VALUES " + ", ".join(placeholders)
        await self.db.execute(sql, *params)

    async def log_from_request(
        self,
        event: SecurityEvent,
        request,
        *,
        user_id: int | None = None,
        detail: str | None = None,
    ):
        """Log a security event, extracting IP/UA/path from a request object."""
        ip = request.client_ip
        user_agent = request.headers.get("user-agent", "")[:500]
        path = request.path

        # Auto-detect user_id from request if not provided
        if user_id is None:
            user = request.user
            if user is not None:
                user_id = user.id

        await self.log(
            event,
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            path=path,
            detail=detail,
        )

    # --- Query methods ---

    async def get_recent(self, limit: int = 100) -> list[dict[str, int | str | None]]:
        """Get the most recent security events."""
        rows = await self.db.query(
            "SELECT id, event, user_id, ip_address, user_agent, path, detail, timestamp "
            "FROM hyper_security_log ORDER BY timestamp DESC LIMIT $1",
            limit,
        )
        return [_row_to_dict(row) for row in rows]

    async def get_for_user(
        self, user_id: int, limit: int = 100
    ) -> list[dict[str, int | str | None]]:
        """Get security events for a specific user."""
        rows = await self.db.query(
            "SELECT id, event, user_id, ip_address, user_agent, path, detail, timestamp "
            "FROM hyper_security_log WHERE user_id = $1 ORDER BY timestamp DESC LIMIT $2",
            user_id,
            limit,
        )
        return [_row_to_dict(row) for row in rows]

    async def get_for_ip(
        self, ip: str, limit: int = 100
    ) -> list[dict[str, int | str | None]]:
        """Get security events from a specific IP address."""
        rows = await self.db.query(
            "SELECT id, event, user_id, ip_address, user_agent, path, detail, timestamp "
            "FROM hyper_security_log WHERE ip_address = $1 ORDER BY timestamp DESC LIMIT $2",
            ip,
            limit,
        )
        return [_row_to_dict(row) for row in rows]

    async def get_by_event(
        self,
        event: SecurityEvent,
        since_hours: int = 24,
        limit: int = 100,
    ) -> list[dict[str, int | str | None]]:
        """Get events of a specific type within a time window."""
        rows = await self.db.query(
            "SELECT id, event, user_id, ip_address, user_agent, path, detail, timestamp "
            "FROM hyper_security_log "
            "WHERE event = $1 AND timestamp > NOW() - $2 * INTERVAL '1 hour' "
            "ORDER BY timestamp DESC LIMIT $3",
            event.value,
            int(since_hours),
            limit,
        )
        return [_row_to_dict(row) for row in rows]

    async def count_by_event(self, event: SecurityEvent, since_hours: int = 1) -> int:
        """Count events of a specific type within a time window.

        Useful for detecting brute-force attacks:
            count = await log.count_by_event(SecurityEvent.LOGIN_FAILED, since_hours=1)
            if count > 100:
                # Lock out or alert
        """
        return await self.db.query_val(
            "SELECT COUNT(*) FROM hyper_security_log "
            "WHERE event = $1 AND timestamp > NOW() - $2 * INTERVAL '1 hour'",
            event.value,
            int(since_hours),
        )

    async def count_by_ip(
        self, ip: str, event: SecurityEvent, since_hours: int = 1
    ) -> int:
        """Count events from a specific IP within a time window.

        Useful for IP-level brute-force detection.
        """
        return await self.db.query_val(
            "SELECT COUNT(*) FROM hyper_security_log "
            "WHERE ip_address = $1 AND event = $2 "
            "AND timestamp > NOW() - $3 * INTERVAL '1 hour'",
            ip,
            event.value,
            int(since_hours),
        )


# ---------------------------------------------------------------------------
# Global singleton
# ---------------------------------------------------------------------------

_security_log: SecurityLog | None = None


def get_security_log() -> SecurityLog | None:
    """Get the global security log instance."""
    return _security_log


def set_security_log(log: SecurityLog | None):
    """Set the global security log instance.

    Passing None removes it, which teardown does; the gauge is republished
    either way rather than being stamped to 1 unconditionally, so it never
    claims an audit log the process no longer has.
    """
    global _security_log
    _security_log = log
    _sample_security_log_configured()


# ---------------------------------------------------------------------------
# Emission — the one way the framework records an authentication event
# ---------------------------------------------------------------------------
#
# The enum above declares seventeen event types and the framework emitted four
# of them. Every event in its authentication half — login, logout, password
# reset, session invalidation — was declared and produced by nothing, which is
# worse than an absent event type: an operator querying `hyper_security_log`
# for failed logins after a compromise finds an empty result and reads it as
# "there were none" rather than "nobody ever wrote one".
#
# Two things are emitted for each event, because they answer different
# questions. The counter gives the RATE without a database — "are failed
# logins spiking" is a dashboard question and its answer must not depend on an
# audit log the deployment may not have configured. The log row gives the
# ACTOR — who, from where, when — which is the question asked after the fact,
# and which must never be a metric label.
#
# Neither may change the authentication decision that already happened. The
# counter cannot throw. The row is written inside a handler that warns and
# swallows, exactly as the guard's denial path does.

_auth_events_total = _tel_metrics.CounterVec(
    "hyperdjango_auth_events_total",
    "Authentication and session-lifecycle events by type. A rising "
    "login_failed rate against a flat login_success rate is a credential "
    "sweep; invalid_token on the session path is a forged cookie.",
    label_names=("event",),
)
_security_log_configured = _tel_metrics.Gauge(
    "hyperdjango_security_log_configured",
    "1 when this process has an audit log installed via set_security_log. "
    "0 means every security event the framework emits is counted and then "
    "discarded, so there will be no forensic record after an incident.",
)


def _sample_security_log_configured() -> None:
    """Sampler — publish whether this process can persist a security event.

    A sampler rather than a one-shot set at configuration time, because
    telemetry may be enabled after `set_security_log` was called (or never),
    and a gauge that silently keeps the value from before the switch would
    report the opposite of the truth.
    """
    _security_log_configured.set(1 if _security_log is not None else 0)


_tel_metrics.register_sampler(_sample_security_log_configured)

# Tasks scheduled from synchronous call sites. Held so the event loop cannot
# collect a write mid-flight; each removes itself when it completes.
_pending_writes: set[asyncio.Task] = set()


async def _persist_auth_event(
    log: SecurityLog,
    event: SecurityEvent,
    request: object | None,
    user_id: int | None,
    ip: str | None,
    detail: str | None,
) -> None:
    """Write one event row, never letting the write reach the caller."""
    try:
        if request is not None:
            await log.log_from_request(event, request, user_id=user_id, detail=detail)
        else:
            await log.log(event, user_id=user_id, ip=ip, detail=detail)
    # Persisting the event must never change or block the authentication
    # decision that already happened; the failure is warned and swallowed so
    # the caller still gets its answer.
    # blind-except: audit-log side effect must never break an auth decision.
    except Exception as exc:
        logger.warning(
            "SecurityLog write failed for {event}: {err}",
            event=event.value,
            err=exc,
        )


def _schedule(coro: Coroutine) -> None:
    """Run an audit write on the running loop, or discard it cleanly.

    Synchronous call sites — `login`, `logout`, `record_failed_login` — are
    called from inside async handlers, so the loop is there and the write runs
    on it. When there is no loop (a synchronous script, a unit test) the
    coroutine is closed rather than abandoned, because an un-awaited coroutine
    is a warning, and the platform's test contract is zero warnings.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return
    task = loop.create_task(coro)
    _pending_writes.add(task)
    task.add_done_callback(_pending_writes.discard)


def record_auth_event(
    event: SecurityEvent,
    request: object | None = None,
    *,
    user_id: int | None = None,
    ip: str | None = None,
    detail: str | None = None,
) -> None:
    """Count an authentication event, and persist it when an audit log exists.

    The synchronous form, for call sites that are inside an async handler but
    are not themselves coroutines. Counting happens first and unconditionally,
    so the rate survives a deployment with no audit log and a failing write
    alike.
    """
    _auth_events_total.inc_tuple((event.value,))
    log = _security_log
    if log is None:
        return
    _schedule(_persist_auth_event(log, event, request, user_id, ip, detail))


def record_security_event(
    event: SecurityEvent,
    request: object | None = None,
    *,
    user_id: int | None = None,
    ip: str | None = None,
    detail: str | None = None,
) -> None:
    """Persist a non-authentication security event, when an audit log exists.

    The same isolated write as `record_auth_event`, without the authentication
    counter: a refused path traversal is not a login outcome and belongs in
    neither that rate nor that dashboard panel. It exists so a call site
    outside a coroutine — a static-file handler, a storage path check — does
    not hand-roll the get-log, try, log_from_request, swallow sequence, which
    is how an event ends up recorded at one site and forgotten at the next.
    """
    log = _security_log
    if log is None:
        return
    _schedule(_persist_auth_event(log, event, request, user_id, ip, detail))


async def arecord_security_event(
    event: SecurityEvent,
    request: object | None = None,
    *,
    user_id: int | None = None,
    ip: str | None = None,
    detail: str | None = None,
) -> None:
    """Await the audit row of a non-authentication security event.

    The asynchronous form of `record_security_event`, for a call site that is
    already a coroutine — a background scan, an async handler: the write runs
    on the caller's loop without blocking it, and is finished when this
    returns, so a job that exits right afterwards still has its record. The
    same contract as the synchronous form: nothing when no audit log is
    installed, and a failed write is warned and swallowed, never raised into
    the caller. No authentication counter moves.
    """
    log = _security_log
    if log is None:
        return
    await _persist_auth_event(log, event, request, user_id, ip, detail)


async def arecord_auth_event(
    event: SecurityEvent,
    request: object | None = None,
    *,
    user_id: int | None = None,
    ip: str | None = None,
    detail: str | None = None,
) -> None:
    """Count an authentication event and await its audit row.

    The asynchronous form. Preferred wherever the call site is already a
    coroutine: the row is written within the request rather than after it, so
    a process that exits immediately afterwards still has the record.
    """
    _auth_events_total.inc_tuple((event.value,))
    log = _security_log
    if log is None:
        return
    await _persist_auth_event(log, event, request, user_id, ip, detail)
