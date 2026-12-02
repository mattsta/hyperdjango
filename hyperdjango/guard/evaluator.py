"""
HyperGuard evaluator — runs a GuardSpec's requirement chain against a request.

Evaluates requirements in order, short-circuiting on first failure.
On success, attaches GuardContext to request.guard.
On failure, raises HTTPException with appropriate status and message.
Denied access is logged for audit trail.
"""

from urllib.parse import quote

from hyperdjango.exceptions import HTTPException
from hyperdjango.guard.principals import check_principal
from hyperdjango.guard.types import (
    _REDIRECT_URL_KEY,
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardSpec,
)
from hyperdjango.logging import logger
from hyperdjango.ratelimit_client import RETRY_AFTER, retry_after_value
from hyperdjango.response import Response
from hyperdjango.security import SecurityEvent as _SecurityEvent
from hyperdjango.security import get_security_log as _get_security_log
from hyperdjango.telemetry import metrics as _tel_metrics

# ── Native telemetry (zero cost when disabled) ──────────────────────────────
#
# Guard denial counter labeled by DenyReason — bounded enum (~6 values).
# A second `requirement` label is intentionally NOT used because the
# requirement name is user-defined and unbounded; it lives in the
# audit logger / SecurityLog instead.

_guard_denials_total = _tel_metrics.CounterVec(
    "hyperdjango_guard_denials_total",
    "HyperGuard requirement denials by reason.",
    label_names=("reason",),
)


async def evaluate_guard(request: object, spec: GuardSpec) -> GuardContext:
    """Evaluate all requirements in the spec against the request.

    Returns GuardContext with resolved resources on success.
    Raises HTTPException on first failed requirement.
    Raises GuardConfigurationError when request.user is a type no requirement
    can question — a wiring fault, which must not read as a denial.
    Logs denied access for audit trail.
    """
    check_principal(request.user)
    ctx = GuardContext()

    for requirement in spec.requirements:
        denial = await requirement.evaluate_fn(request, ctx)
        if denial is not None:
            # Native telemetry — bumped first so the metric is recorded
            # even if the audit logger or SecurityLog raises. The reason
            # label is the bounded DenyReason enum value.
            _guard_denials_total.inc_tuple((denial.reason.value,))
            # Audit log: who was denied, why, on which route
            _log_denial(request, requirement.name, denial)
            # SecurityLog: persist permission denial for compliance tracking
            await _log_denial_to_security(request, requirement.name, denial)

            # Special case: redirect for unauthenticated users
            if (
                denial.reason == DenyReason.NOT_AUTHENTICATED
                and _REDIRECT_URL_KEY in ctx.metadata
            ):
                redirect_url = ctx.metadata[_REDIRECT_URL_KEY]
                raise _RedirectDenial(str(redirect_url), request.path)
            status = denial.effective_status
            # 429 producers all carry Retry-After (F3): a guard rate-limit
            # denial forwards its back-off through HTTPException.headers, which
            # the single mapper always emits.
            headers = None
            if status == 429 and denial.retry_after is not None:
                headers = {RETRY_AFTER: retry_after_value(denial.retry_after)}
            raise HTTPException(status, denial.message, headers=headers)

    return ctx


def _log_denial(request: object, requirement_name: str, denial: GuardDenial) -> None:
    """Log a guard denial for audit trail (local logger).

    This is the one record that names both the actor and the check that
    refused it, so it is emitted field by field rather than pre-rendered: the
    JSON sink promotes them to top-level keys and "denials grouped by check for
    the last hour" is an aggregation instead of a regex over a message that
    breaks the first time a username contains a space.

    A 401 stays at INFO — an unauthenticated request to a guarded route is
    ordinary traffic. A 403 or a 429 is somebody who got past authentication
    and was still refused, which is what an operator wants to see at the
    default production level, so those are WARNING.
    """
    user = request.user
    user_id = user.id if user is not None else 0
    username = user.username if user is not None else "anonymous"
    status = denial.effective_status
    emit = logger.info if status == 401 else logger.warning
    emit(
        "[GUARD] DENIED {method} {route} actor={actor} check={check} "
        "reason={reason} status={status}",
        method=request.method,
        route=request.path,
        actor=username,
        user_id=user_id,
        check=requirement_name,
        reason=denial.reason.value,
        status=status,
    )


async def _log_denial_to_security(
    request: object, requirement_name: str, denial: GuardDenial
) -> None:
    """Persist guard denial to SecurityLog (if configured).

    Uses AUTH_REQUIRED for not-authenticated denials, PERMISSION_DENIED for
    everything else. Safe to call unconditionally — no-op when SecurityLog
    is not configured.
    """
    sec_log = _get_security_log()
    if sec_log is None:
        return
    event = (
        _SecurityEvent.AUTH_REQUIRED
        if denial.reason == DenyReason.NOT_AUTHENTICATED
        else _SecurityEvent.PERMISSION_DENIED
    )
    try:
        await sec_log.log_from_request(
            event,
            request,
            detail=f"requirement={requirement_name} reason={denial.reason.value}",
        )
    # Persisting the denial to SecurityLog must never change or block the guard
    # decision that already happened; a logging failure is warned and swallowed
    # so the denial still returns to the caller.
    # blind-except: audit-log side effect must never break the guard decision.
    except Exception as e:
        logger.warning("SecurityLog.log_from_request failed: {err}", err=e)


class _RedirectDenial(Exception):
    """Internal: signals that the guard wants a redirect, not an error response."""

    def __init__(self, redirect_url: str, original_path: str):
        self.redirect_url = redirect_url
        self.original_path = original_path


def build_redirect_response(exc: _RedirectDenial) -> Response:
    """Build a redirect response from a redirect denial.

    The original_path is URL-encoded to prevent open redirect and parameter injection.
    """
    url = exc.redirect_url
    if exc.original_path and exc.original_path != "/":
        sep = "&" if "?" in url else "?"
        encoded_path = quote(exc.original_path, safe="")
        url = f"{url}{sep}next={encoded_path}"
    return Response.redirect(url, status=302)
