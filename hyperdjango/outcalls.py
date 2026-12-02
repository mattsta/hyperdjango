"""Outbound calls: one request to a URL someone configured, sent at least
once, its answer recorded.

A runbook action, a chat message, a ticket opened elsewhere — each is a
request to a URL an operator wrote, and each has to go even when the target
is down, go once per cause however often anything is retried, and leave a
record of what the target answered. :mod:`hyperdjango.webhooks` does that
for the platform's own signed envelope; this module does it for any request
a caller builds (method, headers, body), through the same SSRF-pinned
transport (:func:`hyperdjango.outbound.request`):

* a :class:`CallKind` is registered once per purpose (``pager.runbook``) and
  names its own target policy (its own pair of development settings —
  opening one kind's targets never opens another's), its response bound,
  its timeout, an optional ``headers_for`` hook (headers computed before
  EVERY attempt — a signature over the attempt's own timestamp, which a
  receiver's replay window judges), an optional ``target_for`` hook (the
  URL every attempt dials, when the URL is itself a credential — a chat
  webhook's — so the call row keeps only a redacted form of it) and an
  optional ``on_settled`` hook;
* :func:`place_call` writes an :class:`OutboundCall` (unique by its
  ``idempotency_key``: placing the same key twice is one call) AND enqueues
  its send — one idempotent job (``SendOutcall``) — in the caller's transaction: the
  call goes if and only if the transaction that caused it commits;
* the task sends OUTSIDE any transaction, records the attempt
  (:class:`OutboundCallAttempt`, appended, never changed) and the answer
  (status, the body up to the kind's bound, the address dialled); a 2xx is
  ``succeeded``; a 5xx, 408 or 429 and every transport failure (no answer,
  a name that did not resolve, a broken TLS handshake, a malformed answer)
  is retried after the queue's backoff; any other answer, a target the
  policy refuses or an answer past the bound is ``dead`` at once with its
  reason, as is a call whose attempts are spent;
* a settled call (succeeded or dead) runs its kind's ``on_settled`` hook in
  the transaction that records it, in the tenant the call was placed in —
  where a runbook's "remediated" answer resolves its incident.

A call records the tenant it was placed in as its four columns
(``tenant_kind`` / ``tenant_id`` / ``tenant_hierarchy`` / ``tenant_slug`` —
:class:`hyperdjango.tenancy.TenantColumns`, kind and id NULL together by
CHECK). A retry (:class:`OutcallDeadLetters`) inside a tenant sees only that tenant's calls,
and :func:`delete_tenant_calls` takes the :class:`TenantRef` it purges; both
match kind AND id, because an organization's id and a plain tenant's are
different id spaces. A re-armed call is sent in the tenant it was placed in.

A worker lost mid-send is retaken by the queue and sends again: at least
once per call. The request carries what the caller put in it — a caller
that wants the target to drop a duplicate sends its idempotency key in a
header.

:func:`install_outcalls` names the queue the sends run on, once per process.
"""

import math
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar

from hyperdjango import deadletters
from hyperdjango.audit import Actor, EntityRef, record_activity
from hyperdjango.clock import utc_now
from hyperdjango.constraints import Check
from hyperdjango.database import Database
from hyperdjango.deadletters import MAX_BATCH, ListOrder, RetryOutcome, outcome_of
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F, Q
from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Index, Model
from hyperdjango.outbound import (
    OutboundFailed,
    OutboundFailure,
    checked_header,
    request,
)
from hyperdjango.query import QuerySet
from hyperdjango.queueing import Queue
from hyperdjango.retention import Retention
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import (
    TenantColumns,
    TenantKind,
    TenantRef,
    get_tenant,
    tenant_context,
)
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.webhooks import Resolver, TargetPolicy, resolve_target
from hyperdjango.write_authority import authority_objects
lazy from hyperdjango.jobs.queue import JobQueue, job_name_of
lazy from hyperdjango.outcalls_jobs import SendOutcall

_THIS = sys.modules[__name__]
_AUTHORITY = "hyperdjango.outcalls"

KIND_MAX = 64
KEY_MAX = 200
URL_MAX = 2048
HEADERS_MAX = 32
BODY_MAX = 256 * 1024
"""The largest request body a call may carry."""
RESPONSE_MAX = 64 * 1024
"""The most of an answer's body a kind may keep."""
DETAIL_MAX = 1024
OWNER_TYPE_MAX = 64
KEEP_SETTLED = timedelta(days=30)
_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})


class CallState(Enum):
    QUEUED = deadletters.QUEUED
    SENDING = "sending"
    SUCCEEDED = "succeeded"
    """The target answered 2xx."""
    DEAD_LETTERED = deadletters.DEAD_LETTERED
    """It will not be sent again: refused for good, or its attempts are spent."""


class CallOutcome(Enum):
    """What one attempt came to."""

    SUCCESS = "success"
    RETRY_STATUS = "retry_status"
    """A 5xx, 408 or 429 — tried again."""
    REJECTED = "rejected"
    """Any other answer (a 3xx is not followed, a 4xx will not change)."""
    REFUSED = "refused"
    """The target is one the kind's policy does not send to."""
    TOO_LARGE = "too_large"
    """The answer ran past the kind's bound."""
    UNREACHABLE = "unreachable"
    """No answer: unresolved, connect, TLS, timeout or a malformed answer."""
    ERROR = "error"
    """Ours: a failure before or after the request — tried again."""


_RETRIED = frozenset(
    {CallOutcome.RETRY_STATUS, CallOutcome.UNREACHABLE, CallOutcome.ERROR}
)
_RETRY_STATUSES = frozenset({408, 429})


class OutboundCall(TimestampMixin, Model):
    """One request bound for one URL, and what came of it."""

    class Meta:
        table = "hyper_outbound_calls"
        write_authority = (_AUTHORITY, "hyperdjango.retention")
        indexes = [
            Index(fields=("owner_type", "owner_id"), name="idx_outbound_calls_owner"),
            Index(fields=("kind", "state"), name="idx_outbound_calls_kind_state"),
            # A tenant's purge (delete_tenant_calls) and a tenant's re-arm
            # (OutcallDeadLetters.retry) find its calls here.
            Index(
                fields=("tenant_kind", "tenant_id"),
                name="idx_outbound_calls_tenant",
                where="tenant_id IS NOT NULL",
            ),
        ]
        constraints = [
            # A tenant is a kind AND an id or neither (TenantColumns).
            Check(
                "hyper_outbound_calls_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]
        retention = Retention(
            keep=KEEP_SETTLED,
            field="updated_at",
            where=Q(
                state__in=[CallState.SUCCEEDED.value, CallState.DEAD_LETTERED.value]
            ),
        )

    id: int = Field(primary_key=True, auto=True, db_type="BIGINT")
    idempotency_key: str = Field(min_length=1, max_length=KEY_MAX, unique=True)
    kind: str = Field(min_length=1, max_length=KIND_MAX)
    owner_type: str = Field(min_length=1, max_length=OWNER_TYPE_MAX)
    owner_id: int = Field(db_type="BIGINT")
    source_id: int | None = Field(default=None, db_type="BIGINT")
    """The caller's own row the call was placed from (a runbook action),
    for its kind's hooks."""
    method: str = Field(min_length=3, max_length=6)
    url: str = Field(min_length=1, max_length=URL_MAX)
    headers: list[list[str]] = Field(default_factory=list)
    body: bytes = Field(default=b"")
    state: CallState = Field(default=CallState.QUEUED)
    attempts: int = Field(default=0, ge=0)
    rearmed: int = Field(default=0, ge=0)
    """How many times a person re-armed it dead (:meth:`OutcallDeadLetters.retry`): each
    gives it a fresh budget of the installed attempts."""
    response_status: int | None = Field(default=None)
    response_body: bytes = Field(default=b"")
    """The last answer's body, up to its kind's bound."""
    response_address: str = Field(default="", max_length=64)
    last_error: str = Field(default="", max_length=DETAIL_MAX)
    settled_at: datetime | None = Field(default=None)
    settle_error: str = Field(default="", max_length=DETAIL_MAX)
    """Why the kind's on_settled hook failed on this call ("" when it ran)."""
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the call was placed in names; NULL for a
    call placed in no tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the call was placed in, in the id space tenant_kind names."""
    tenant_hierarchy: list[int] = Field(
        default_factory=list,
        db_type="BIGINT[]",
        db_default=DatabaseDefault("'{}'"),
    )
    """That tenant's ancestor chain (TenantRef.hierarchy); empty when none."""
    tenant_slug: str = Field(default="")
    """The name the placing request reached the tenant by; a label only."""

    @property
    def owner(self) -> EntityRef:
        return EntityRef(self.owner_type, self.owner_id)

    @property
    def tenant(self) -> TenantRef | None:
        """The tenant the call was placed in (None: none), read back strictly
        from its four columns (:meth:`TenantColumns.ref`)."""
        return TenantColumns.stored(
            None if self.tenant_kind is None else self.tenant_kind.value,
            self.tenant_id,
            self.tenant_hierarchy,
            self.tenant_slug,
        ).ref()


class OutboundCallAttempt(TimestampMixin, Model):
    """One attempt of one call."""

    class Meta:
        table = "hyper_outbound_call_attempts"
        write_authority = _AUTHORITY
        unique_together = [("call_id", "n")]

    id: int = Field(primary_key=True, auto=True, db_type="BIGINT")
    call_id: int = Field(
        foreign_key=OutboundCall, on_delete="CASCADE", db_type="BIGINT"
    )
    n: int = Field(ge=1)
    outcome: CallOutcome = Field()
    status: int | None = Field(default=None)
    address: str = Field(default="", max_length=64)
    detail: str = Field(default="", max_length=DETAIL_MAX)
    duration_ms: int = Field(default=0, ge=0)


OUTCALL_MODELS: tuple[type[Model], ...] = (OutboundCall, OutboundCallAttempt)

_calls = authority_objects(OutboundCall, _THIS)
_attempts = authority_objects(OutboundCallAttempt, _THIS)


# ── Kinds ────────────────────────────────────────────────────────────────────

type SettledHook = Callable[[OutboundCall, Database], Awaitable[None]]
type HeadersHook = Callable[
    [OutboundCall, int, Database], Awaitable[Sequence[tuple[str, str]]]
]
type TargetHook = Callable[[OutboundCall, Database], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class CallKind:
    """One purpose of outbound calls.

    ``policy`` answers the targets its calls may dial (each kind its own
    pair of development settings — ``TargetPolicy.from_named_settings``);
    ``response_bytes`` is how much of an answer's body is kept (past it the
    call is dead: an answer it cannot read whole is not one it can act on);
    ``timeout`` bounds one attempt, resolution to the answer's last byte;
    ``headers_for(call, n, db)`` answers headers sent with attempt ``n``
    (1, 2, …) besides the call's own (run before it, outside any
    transaction; checked like them);
    ``target_for(call, db)`` answers the URL an attempt dials in place of
    the call's stored ``url`` — for a target whose URL is its credential,
    stored by its owner encrypted, the call row keeping a redacted form
    (run before every attempt, outside any transaction; the policy judges
    what it answers, and its failure is that attempt's, retried);
    ``on_settled`` runs in the transaction that records a call succeeded or
    dead."""

    name: str
    label: str
    policy: Callable[[], TargetPolicy]
    response_bytes: int = 8192
    timeout_seconds: float = 10.0
    headers_for: HeadersHook | None = None
    on_settled: SettledHook | None = None
    target_for: TargetHook | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.name) <= KIND_MAX:
            raise ValueError(f"a call kind's name is 1 to {KIND_MAX} characters")
        if not 0 <= self.response_bytes <= RESPONSE_MAX:
            raise ValueError(f"response_bytes is 0 to {RESPONSE_MAX}")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout is more than 0 and at most 120 seconds")


_KINDS: Registry[str, CallKind] = Registry(
    subject="outbound call kind", call="register_call_kind"
)


def register_call_kind(kind: CallKind, *, replace: bool = False) -> CallKind:
    """Make ``kind`` placeable (at import, beside its hook)."""
    return _KINDS.register(kind.name, kind, replace=replace)


def call_kinds() -> tuple[CallKind, ...]:
    return tuple(_KINDS.snapshot().values())


def _kind(name: str) -> CallKind:
    found = _KINDS.snapshot().get(name)
    if found is None:
        raise CallRefused(f"no outbound call kind {name!r} is registered")
    return found


# ── Installation ─────────────────────────────────────────────────────────────


class OutcallsNotInstalled(RuntimeError):
    """:func:`place_call` before :func:`install_outcalls`."""


class CallRefused(ValueError):
    """A call that cannot be placed as stated (400)."""


register_exception_status(CallRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class _Installed:
    # The queue's interface (hyperdjango.queueing): naming JobQueue in a
    # dataclass field would load the job engine whenever this module loads.
    queue: Queue
    max_attempts: int
    #: The send job's retry budget and first delay (doubling from there).
    job_attempts: int
    retry_delay_seconds: float
    resolver: Resolver | None


@dataclass(slots=True)
class _Slot:
    installed: _Installed | None = None


_slot = _Slot()

_settle_failures_total = _tel_metrics.CounterVec(
    "hyperdjango_outcall_settle_failures_total",
    "Settled outbound calls whose kind's on_settled hook raised, by kind.",
    label_names=("kind",),
)
_attempts_total = _tel_metrics.CounterVec(
    "hyperdjango_outcall_attempts_total",
    "Outbound call attempts, by kind and outcome.",
    label_names=("kind", "outcome"),
)


def install_outcalls(
    queue: JobQueue,
    *,
    max_attempts: int = 6,
    retry_delay_seconds: float = 5.0,
    resolver: Resolver | None = None,
) -> None:
    """Send outbound calls through ``queue`` (its database is where calls
    live): at most ``max_attempts`` attempts each, ``retry_delay_seconds``
    before the first retry (doubling). ``resolver`` replaces the host's name
    resolution for every target (a test seam)."""
    if max_attempts < 1 or not (
        math.isfinite(retry_delay_seconds) and retry_delay_seconds > 0
    ):
        raise ValueError("attempts >= 1 and a finite, positive retry delay (seconds)")
    existing = _slot.installed
    if existing is not None:
        if existing.queue is queue:
            return
        raise RuntimeError("outbound calls are installed on another queue already")
    # Resolving the job class registers it in this process now, so a worker
    # that claims a pending send before any call is placed here runs it.
    logger.info(
        "outcalls: sends are {job} on queue {queue}",
        job=job_name_of(SendOutcall),
        queue=queue.name,
    )
    _slot.installed = _Installed(
        queue=queue,
        max_attempts=max_attempts,
        # Headroom over max_attempts: a call re-armed or a lost worker also
        # spends a job attempt, and the call row decides when to stop.
        job_attempts=max_attempts + 4,
        retry_delay_seconds=float(retry_delay_seconds),
        resolver=resolver,
    )


async def _enqueue_send(installed: _Installed, call_id: int) -> None:
    """The send job for ``call_id``, on the caller's transaction when one is
    open (exponential backoff from ``retry_delay_seconds``)."""
    await installed.queue.enqueue(
        SendOutcall,
        max_attempts=installed.job_attempts,
        retry_delay_seconds=installed.retry_delay_seconds,
        call_id=call_id,
    )


async def _enqueue_placed(installed: _Installed, call: OutboundCall) -> None:
    """The send job for ``call``, enqueued inside the tenant it was placed in
    (none when it was placed in none) — not the re-arming caller's, which an
    operator acting across tenants does not have."""
    placed = call.tenant
    if placed is None:
        await _enqueue_send(installed, call.id)
        return
    with tenant_context(placed.tenant_id, placed.hierarchy, placed.kind, placed.slug):
        await _enqueue_send(installed, call.id)


def _installed() -> _Installed:
    installed = _slot.installed
    if installed is None:
        raise OutcallsNotInstalled(
            "outbound calls are not installed: call install_outcalls(queue) at boot"
        )
    return installed


# ── Placing ──────────────────────────────────────────────────────────────────


async def check_target(kind: str, url: str) -> None:
    """Refuse ``url`` now (``WebhookTargetRefused``, 400 with a generic
    detail) when ``kind``'s policy would refuse it at send — at the moment
    an operator configures it, not as a dead call later."""
    found = _kind(kind)
    await resolve_target(url, policy=found.policy(), resolver=_resolver())


def _resolver() -> Resolver | None:
    installed = _slot.installed
    return None if installed is None else installed.resolver


async def place_call(
    kind: str,
    owner: EntityRef,
    url: str,
    *,
    idempotency_key: str,
    method: str = "POST",
    headers: Sequence[tuple[str, str]] = (),
    body: bytes = b"",
    source_id: int | None = None,
    db: Database,
) -> OutboundCall:
    """Write one call and enqueue its send, in the caller's transaction on
    ``db``; the existing call when that key was placed before (nothing new
    is enqueued). Refused (:class:`CallRefused`) when it could never be
    sent as stated."""
    installed = _installed()
    _kind(kind)
    if method not in _METHODS:
        raise CallRefused(f"method {method!r} is not one of {sorted(_METHODS)}")
    if not 1 <= len(idempotency_key) <= KEY_MAX:
        raise CallRefused(f"an idempotency key is 1 to {KEY_MAX} characters")
    if not 1 <= len(url) <= URL_MAX:
        raise CallRefused(f"a URL is 1 to {URL_MAX} characters")
    if len(headers) > HEADERS_MAX:
        raise CallRefused(f"a call carries at most {HEADERS_MAX} headers")
    for name, value in headers:
        try:
            checked_header(name, value)
        except ValueError as exc:
            raise CallRefused(str(exc)) from None
    if len(body) > BODY_MAX:
        raise CallRefused(f"a call's body is at most {BODY_MAX} bytes")
    tenant = TenantColumns.of(get_tenant())
    made = await _calls.using(db).bulk_create(
        [
            OutboundCall(
                idempotency_key=idempotency_key,
                kind=kind,
                owner_type=owner.type,
                owner_id=owner.int_id,
                source_id=source_id,
                method=method,
                url=url,
                headers=[[name, value] for name, value in headers],
                body=body,
                tenant_kind=tenant.kind,
                tenant_id=tenant.tenant_id,
                tenant_hierarchy=list(tenant.hierarchy),
                tenant_slug=tenant.slug,
            )
        ],
        ignore_conflicts=True,
        unique_fields=("idempotency_key",),
    )
    if made and made[0].id is not None:
        await _enqueue_send(installed, made[0].id)
        return made[0]
    existing = (
        await OutboundCall.objects.using(db)
        .filter(idempotency_key=idempotency_key)
        .first()
    )
    assert existing is not None  # the conflict that skipped the insert
    return existing


async def calls_for(
    owner: EntityRef, *, kind: str | None = None, limit: int = 50, db: Database
) -> list[OutboundCall]:
    """``owner``'s calls, newest first."""
    chosen = OutboundCall.objects.using(db).filter(
        owner_type=owner.type, owner_id=owner.int_id
    )
    if kind is not None:
        chosen = chosen.filter(kind=kind)
    return await chosen.order_by("-id").limit(limit).all()


async def delete_tenant_calls(tenant: TenantRef, *, db: Database) -> int:
    """Erase every call placed in ``tenant`` (their attempts go with them),
    in ``db``'s open transaction — the tenant's purge. Matched by kind AND
    id: an organization's id and a plain tenant's are different id spaces.
    How many."""
    return (
        await _calls.using(db)
        .filter(tenant_kind=tenant.kind, tenant_id=tenant.tenant_id)
        .delete()
    )


async def attempts_of(call_id: int, *, db: Database) -> list[OutboundCallAttempt]:
    """A call's attempts, in order."""
    return (await attempts_of_calls([call_id], db=db))[call_id]


async def attempts_of_calls(
    call_ids: Sequence[int], *, db: Database
) -> dict[int, list[OutboundCallAttempt]]:
    """Each call's attempts, in order, in one query (a call with none: an
    empty list)."""
    found: dict[int, list[OutboundCallAttempt]] = {c: [] for c in call_ids}
    if not found:
        return found
    for attempt in (
        await OutboundCallAttempt.objects.using(db)
        .filter(call_id__in=list(found))
        .order_by("call_id", "n")
        .all()
    ):
        found[attempt.call_id].append(attempt)
    return found


# ── Sending ──────────────────────────────────────────────────────────────────


class _RetryLater(Exception):
    """The send should be tried again after the queue's backoff."""


@dataclass(frozen=True, slots=True)
class _Result:
    outcome: CallOutcome
    status: int | None = None
    body: bytes = b""
    address: str = ""
    detail: str = ""


def outcome_of_status(status: int) -> CallOutcome:
    """What an answer's status makes of an attempt."""
    if 200 <= status <= 299:
        return CallOutcome.SUCCESS
    if status >= 500 or status in _RETRY_STATUSES:
        return CallOutcome.RETRY_STATUS
    return CallOutcome.REJECTED


def outcome_of_failure(kind: OutboundFailure) -> CallOutcome:
    """What a request that produced no answer makes of an attempt."""
    if kind is OutboundFailure.REFUSED:
        return CallOutcome.REFUSED
    if kind is OutboundFailure.TOO_LARGE:
        return CallOutcome.TOO_LARGE
    return CallOutcome.UNREACHABLE


async def _attempt(
    call: OutboundCall, n: int, kind: CallKind, db: Database
) -> tuple[_Result, int]:
    started = time.monotonic()
    try:
        headers = [(name, value) for name, value in call.headers]
        if kind.headers_for is not None:
            headers.extend(await kind.headers_for(call, n, db))
        url = call.url if kind.target_for is None else await kind.target_for(call, db)
        if not 1 <= len(url) <= URL_MAX:
            raise CallRefused(f"a URL is 1 to {URL_MAX} characters")
        answer = await request(
            call.method,
            url,
            policy=kind.policy(),
            max_bytes=kind.response_bytes,
            timeout_seconds=kind.timeout_seconds,
            body=call.body,
            headers=headers,
            resolver=_resolver(),
        )
    except OutboundFailed as exc:
        result = _Result(outcome_of_failure(exc.kind), detail=str(exc))
    # blind-except: whatever goes wrong of ours around the request is that
    # attempt's outcome — recorded and retried; the call is never lost to it.
    except Exception as exc:
        result = _Result(CallOutcome.ERROR, detail=f"{type(exc).__name__}: {exc}")
    else:
        result = _Result(
            outcome_of_status(answer.status),
            status=answer.status,
            body=answer.body,
            address=answer.address,
            detail="" if 200 <= answer.status <= 299 else f"answered {answer.status}",
        )
    return result, int((time.monotonic() - started) * 1000)


_FINAL = frozenset({CallState.SUCCEEDED, CallState.DEAD_LETTERED})


async def send_call(call_id: int) -> str:
    """The send job's work: one attempt of one call, its outcome recorded."""
    installed = _installed()
    db = installed.queue.db
    call = await OutboundCall.objects.using(db).filter(id=call_id).first()
    if call is None or call.state in _FINAL:
        return "settled"
    kind = _KINDS.snapshot().get(call.kind)
    rows = _calls.using(db)
    budget = installed.max_attempts * (call.rearmed + 1)
    if kind is None or call.attempts >= budget:
        reason = (
            f"no outbound call kind {call.kind!r} is registered in this process"
            if kind is None
            else call.last_error or "the last attempt's outcome was lost"
        )
        async with db.transaction():
            await rows.filter(id=call.id).update(
                state=CallState.DEAD_LETTERED,
                last_error=reason[:DETAIL_MAX],
                settled_at=utc_now(),
            )
            # Counted once the write commits, never one rolled back.
            await db.defer_effect(_count_dead)
            if kind is not None:
                await _settled(kind, call.id, db)
        logger.warning(
            "outbound call {id} ({kind}) dead: {reason}",
            id=call.id,
            kind=call.kind,
            reason=reason,
        )
        return "dead_lettered"
    n = call.attempts + 1
    await rows.filter(id=call.id).update(state=CallState.SENDING, attempts=n)
    result, took = await _attempt(call, n, kind, db)
    _attempts_total.inc_tuple((call.kind, result.outcome.value))
    now = utc_now()
    async with db.transaction():
        await _attempts.using(db).bulk_create(
            [
                OutboundCallAttempt(
                    call_id=call.id,
                    n=n,
                    outcome=result.outcome,
                    status=result.status,
                    address=result.address,
                    detail=result.detail[:DETAIL_MAX],
                    duration_ms=took,
                )
            ],
            ignore_conflicts=True,
            unique_fields=("call_id", "n"),
        )
        answered = {
            "response_status": result.status,
            "response_body": result.body,
            "response_address": result.address,
        }
        if result.outcome is CallOutcome.SUCCESS:
            await rows.filter(id=call.id).update(
                state=CallState.SUCCEEDED, last_error="", settled_at=now, **answered
            )
            await _settled(kind, call.id, db)
            return "succeeded"
        if result.outcome not in _RETRIED or n >= budget:
            await rows.filter(id=call.id).update(
                state=CallState.DEAD_LETTERED,
                last_error=result.detail[:DETAIL_MAX],
                settled_at=now,
                **answered,
            )
            # Counted once the write commits, never one rolled back.
            await db.defer_effect(_count_dead)
            await _settled(kind, call.id, db)
            logger.warning(
                "outbound call {id} ({kind}) dead after {n} attempt(s): {detail}",
                id=call.id,
                kind=call.kind,
                n=n,
                detail=result.detail,
            )
            return "dead_lettered"
        await rows.filter(id=call.id).update(
            state=CallState.QUEUED, last_error=result.detail[:DETAIL_MAX], **answered
        )
    raise _RetryLater(result.detail)


def _count_dead() -> None:
    deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.OUTCALLS)


@dataclass(frozen=True, slots=True)
class OutcallDeadLetters:
    """Outbound calls' dead letters on ``db`` (``deadletters.DeadLetters``):
    the dead calls, of a ``kind`` (``of``), newest first. A retry re-arms
    each: queued again with a fresh budget of the installed attempts (its
    earlier attempts stay on record), sent by the queue, the act recorded as
    ``outcall.retried`` by ``actor``. Inside a tenant a retry sees only that
    tenant's calls (its kind AND id): another tenant's reads as not there.
    The send is enqueued in the tenant the call was placed in, so its kind's
    ``on_settled`` hook runs there whoever re-armed it."""

    FILTER: ClassVar[str] = "kind"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "call"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.OUTCALLS
    )

    db: Database

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[OutboundCall]:
        chosen = OutboundCall.objects.using(self.db).filter(
            state=CallState.DEAD_LETTERED
        )
        if of is not None:
            chosen = chosen.filter(kind=of)
        return await chosen.order_by("-settled_at", "-id").limit(limit).all()

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        tenant = get_tenant()
        visible = _calls.using(self.db)
        if tenant is not None:
            visible = visible.filter(
                tenant_kind=tenant.kind, tenant_id=tenant.tenant_id
            )
        chosen = visible.filter(state=CallState.DEAD_LETTERED)
        if asked is not None:
            chosen = chosen.filter(id__in=asked)
        if of is not None:
            chosen = chosen.filter(kind=of)
        dead = list(
            await chosen.order_by("id")
            .limit(MAX_BATCH)
            .values_list("id", flat=True)
            .all()
        )
        taken = dead if dry_run else await self._rearm(dead, visible, actor)
        states = (
            {
                int(row["id"]): CallState(row["state"]).value
                for row in await visible.filter(id__in=asked)
                .values("id", "state")
                .all()
            }
            if asked
            else {}
        )
        if not dry_run:
            await deadletters.count_requeued(self.SUBSYSTEM, len(taken), self.db)
        return outcome_of(asked, taken, states, noun=self.NOUN, dry_run=dry_run)

    async def _rearm(
        self, dead: Sequence[int], visible: QuerySet, actor: Actor
    ) -> Sequence[int]:
        """Re-arm each of ``dead``, one transaction each; the ids re-armed
        (one another operator re-armed first is not)."""
        installed = _installed()
        taken: list[int] = []
        for call_id in dead:
            async with self.db.transaction():
                moved = await visible.filter(
                    id=call_id, state=CallState.DEAD_LETTERED
                ).update(
                    state=CallState.QUEUED,
                    rearmed=F("rearmed") + 1,
                    settled_at=None,
                    settle_error="",
                )
                if not moved:
                    continue
                call = (
                    await OutboundCall.objects.using(self.db).filter(id=call_id).first()
                )
                assert call is not None  # moved just now, in this transaction
                await record_activity(
                    "outcall.retried",
                    EntityRef("outbound_call", call.id),
                    actor=actor,
                    detail={"kind": call.kind, "attempts": call.attempts},
                )
                await _enqueue_placed(installed, call)
            taken.append(call_id)
            logger.info(
                "outbound call {id} ({kind}) re-armed by {actor}",
                id=call.id,
                kind=call.kind,
                actor=actor.id,
            )
        return taken

    def describe(self, row: OutboundCall) -> dict[str, JSONValue]:
        return {
            "id": row.id,
            "kind": row.kind,
            "attempts": row.attempts,
            "settled_at": None
            if row.settled_at is None
            else format_datetime(row.settled_at),
        }


async def _settled(kind: CallKind, call_id: int, db: Database) -> None:
    """The kind's hook on a settled call, in a SAVEPOINT of its own: a hook
    that raises rolls back only what it wrote — never the attempt or the
    state just recorded, which would send the call again — and its failure is
    recorded on the call (``settle_error``), logged and counted."""
    if kind.on_settled is None:
        return
    settled = await OutboundCall.objects.using(db).filter(id=call_id).first()
    assert settled is not None  # updated just now, in this transaction
    try:
        async with db.transaction():
            await kind.on_settled(settled, db)
    # blind-except: the call already went and its answer is recorded; a hook
    # that fails on it (any defect of the hook's) must not undo that record
    # and re-send — the failure is kept on the call for whoever reads it.
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"[:DETAIL_MAX]
        _settle_failures_total.inc_tuple((kind.name,))
        logger.error(
            "outbound call {id} ({kind}): its settle hook failed: {detail}",
            id=call_id,
            kind=kind.name,
            detail=detail,
        )
        await _calls.using(db).filter(id=call_id).update(settle_error=detail)


for _cls in (CallKind, _Installed, _Result, OutcallDeadLetters):
    pin_class(_cls)
del _cls

__all__ = [
    "BODY_MAX",
    "OUTCALL_MODELS",
    "RESPONSE_MAX",
    "URL_MAX",
    "CallKind",
    "CallOutcome",
    "CallRefused",
    "CallState",
    "OutboundCall",
    "OutboundCallAttempt",
    "OutcallsNotInstalled",
    "attempts_of",
    "attempts_of_calls",
    "call_kinds",
    "calls_for",
    "check_target",
    "OutcallDeadLetters",
    "delete_tenant_calls",
    "install_outcalls",
    "outcome_of_failure",
    "outcome_of_status",
    "place_call",
    "register_call_kind",
]
