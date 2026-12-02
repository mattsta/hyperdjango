"""Change records to a HyperManager hub, in order and durably — the producer.

A service that wants other services to hear "this changed" publishes a
metadata-only change record (``subject``, ``kind``, ``metadata``) to a
HyperManager hub, which pushes it to every subscriber whose grant covers the
subject; a subscriber then re-reads the authoritative state from the
producer. The hub is a wake-up, never the record.

:func:`publish` writes the record as a row of ``hyper_changefeed_records`` in
the CALLER's transaction: the change and its record commit together or not
at all, and a crash after the COMMIT loses nothing. A drain posts the rows
to the hub's ``/v1/events`` IN ROW ORDER, each with its ``dedupe_key`` (the
same key is the same event to the hub, so a post repeated after a crash
between the hub's answer and the row's removal appends nothing):

* posted — the row is deleted;
* the hub could not take it now (transport failure, 5xx, 408, 429) — the
  drain STOPS at that row and tries it again after a backoff
  (``CHANGEFEED_RETRY_DELAY_SECONDS`` doubling to
  ``CHANGEFEED_RETRY_MAX_SECONDS``), so nothing written after it overtakes
  it: a subscriber sees one producer's records in the order they were
  written — the order of commits wherever the producer writes one subject's
  records under that subject's lock, as HyperPager's incident lock and
  HyperSecret's secret row do;
* any other 4xx (a bad token, a subject outside the producer's grant) — the
  row is DEAD_LETTERED: retrying cannot help, and the drain goes on to the next row
  rather than holding the feed behind it. ``ChangeFeedDeadLetters`` lists them,
  puts them back (``hyper changefeed dead-letters``), and ``hyper doctor`` names them.

One drain runs at a time across every process (a transaction-scoped
advisory try-lock — a process that finds it held skips its turn), on the
idle workers of the queue :func:`install_changefeed` was given, every
``CHANGEFEED_DRAIN_INTERVAL_SECONDS``. :func:`drain` is the same pass, for a
test or a script.

The subject grammar lives HERE — the one authority every producer checks a
record against and the hub (``services/hypermanager/subjects.py``) validates
with: segments ``[a-z0-9][a-z0-9_.-]{0,63}`` joined by ``/``, at most
:data:`MAX_SUBJECT_LEN` characters; a kind ``[a-z][a-z_]{0,31}``. A record a
hub would refuse is refused at :func:`publish`, by name — never discovered
as a dead-lettered row later.

``install_changefeed(queue, client=None)`` is a deployment with no hub:
:func:`publish` writes nothing and answers False.
"""

import asyncio
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar

from hyperdjango import deadletters
from hyperdjango.audit import Actor
from hyperdjango.backoff import exponential
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.deadletters import (
    MAX_BATCH,
    ListOrder,
    RetryOutcome,
    outcome_of,
    states_of,
)
from hyperdjango.enums import StrEnum
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import try_locked_key
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import token_hex
from hyperdjango.query import QuerySet
from hyperdjango.queueing import Queue
from hyperdjango.serviceclient import (
    RequestError,
    ResponseError,
    ServerError,
    ServiceClient,
    ServiceError,
    ServiceUnavailable,
)
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.carry import TRACEPARENT_MAX, carried
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.write_authority import authority_objects
lazy from hyperdjango.jobs.queue import JobQueue

# ── The grammar (the one authority; the hub imports it) ─────────────────────

SEGMENT = r"[a-z0-9][a-z0-9_.-]{0,63}"
"""One subject segment."""
SUBJECT_PATTERN = rf"^{SEGMENT}(?:/{SEGMENT})*\Z"
"""A subject: segments joined by ``/``."""
PREFIX_PATTERN = rf"^{SEGMENT}(?:/{SEGMENT})*/?\Z"
"""A grant or subscription prefix: a subject, optionally ending with one ``/``."""
KIND_PATTERN = r"^[a-z][a-z_]{0,31}\Z"
MAX_SUBJECT_LEN = 200
MAX_PREFIX_LEN = MAX_SUBJECT_LEN + 1
MAX_KIND_LEN = 32
MAX_DEDUPE_KEY_LEN = 200
METADATA_MAX_BYTES = 4096
"""The JSON size of a record's metadata a hub accepts by default — a record
carries a nudge, never a payload."""
MAX_ERROR_LEN = 1024

SEGMENT_RE = immortal(re.compile(rf"^{SEGMENT}\Z"))
KIND_RE = immortal(re.compile(KIND_PATTERN))
_SUBJECT_RE = immortal(re.compile(SUBJECT_PATTERN))
_PREFIX_RE = immortal(re.compile(PREFIX_PATTERN))

#: Statuses in 4xx that mean "later", not "never".
_RETRYABLE_STATUSES = frozenset({408, 429})

_AUTHORITY = "hyperdjango.changefeed"
_DRAIN_LOCK = "changefeed.drain"


def valid_subject(subject: str) -> bool:
    return len(subject) <= MAX_SUBJECT_LEN and _SUBJECT_RE.match(subject) is not None


def valid_prefix(prefix: str) -> bool:
    return len(prefix) <= MAX_PREFIX_LEN and _PREFIX_RE.match(prefix) is not None


def valid_kind(kind: str) -> bool:
    return KIND_RE.match(kind) is not None


# ── The outbox ──────────────────────────────────────────────────────────────


class ChangeState(StrEnum):
    """``queued`` until posted (then the row is gone), ``dead_lettered`` when the
    hub refused it for good."""

    QUEUED = deadletters.QUEUED
    DEAD_LETTERED = deadletters.DEAD_LETTERED


class ChangeRecord(TimestampMixin, Model):
    """One record bound for the hub, written in its change's transaction.

    Rows are posted in ``id`` order and deleted once the hub has them; what
    stays is what has not gone yet (``queued``, the head of them waiting
    for ``next_attempt_at``) and what the hub refused (``dead_lettered``)."""

    class Meta:
        table = "hyper_changefeed_records"
        write_authority = _AUTHORITY
        indexes = [
            Index(fields=("state", "id"), name="idx_changefeed_records_state_id"),
        ]

    id: int = Field(primary_key=True, auto=True, db_type="BIGINT")
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT_LEN)
    kind: str = Field(min_length=1, max_length=MAX_KIND_LEN)
    metadata: dict[str, JSONValue] = Field(default_factory=dict)
    dedupe_key: str = Field(min_length=1, max_length=MAX_DEDUPE_KEY_LEN)
    state: ChangeState = Field(default=ChangeState.QUEUED)
    attempts: int = Field(default=0)
    next_attempt_at: datetime = Field()
    last_error: str = Field(default="", max_length=MAX_ERROR_LEN)
    trace: str = Field(default="", max_length=TRACEPARENT_MAX)
    """The span that published it, as a ``traceparent`` ("" with none): the
    post to the hub carries it, so the hub's spans join the producer's trace
    however late the drain sends it."""


CHANGEFEED_MODELS: tuple[type[Model], ...] = (ChangeRecord,)

_writes = authority_objects(ChangeRecord, sys.modules[__name__])


# ── Errors ──────────────────────────────────────────────────────────────────


class ChangeFeedNotInstalled(RuntimeError):
    """:func:`publish` or :func:`drain` before :func:`install_changefeed`."""


class InvalidChangeRecord(ValueError):
    """A record the hub would refuse — named at :func:`publish`."""


# ── Installation ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Installed:
    # The queue's interface (hyperdjango.queueing): naming JobQueue in a
    # dataclass field would load the job engine whenever this module loads.
    queue: Queue
    client: ServiceClient | None


@dataclass(frozen=True, slots=True)
class ChangeFeedStatus:
    """Whether this process publishes, and to which hub."""

    installed: bool
    enabled: bool
    hub: str


@dataclass(frozen=True, slots=True)
class DrainResult:
    """One drain pass: rows posted, rows dead-lettered, whether the head row is
    waiting for its retry (``held``), and whether another process held the
    drain so this pass did nothing (``skipped``)."""

    delivered: int = 0
    dead_lettered: int = 0
    held: bool = False
    skipped: bool = False


class PostOutcome(StrEnum):
    DELIVERED = "delivered"
    UNAVAILABLE = "unavailable"
    REFUSED = "refused"


_installed: _Installed | None = None

_published_total = _tel_metrics.CounterVec(
    "hyperdjango_changefeed_published_total",
    "Change records handed to the feed, by result (queued, disabled).",
    label_names=("result",),
)
_posts_total = _tel_metrics.CounterVec(
    "hyperdjango_changefeed_posts_total",
    "Posts of change records to the hub, by outcome (delivered, unavailable, refused).",
    label_names=("outcome",),
)
_QUEUED = ("queued",)
_DISABLED = ("disabled",)


def _count_dead_lettered() -> None:
    deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.CHANGEFEED)


def _config() -> _Installed:
    installed = _installed
    if installed is None:
        raise ChangeFeedNotInstalled(
            "the change feed is not installed: call install_changefeed(queue, "
            "client=...) with the JobQueue whose idle workers drain it"
        )
    return installed


def install_changefeed(queue: JobQueue, *, client: ServiceClient | None) -> None:
    """Make :func:`publish` usable and drain the records to ``client`` (the
    hub; ``None``: no hub, nothing is written) on ``queue``'s idle workers.
    The records live on ``queue``'s database, which must be the one the
    publishing transactions write to. The application starts the queue."""
    global _installed
    queue.on_idle(
        "hyperdjango.changefeed.drain",
        _drain_on_idle,
        every_seconds=float(get_setting("CHANGEFEED_DRAIN_INTERVAL_SECONDS")),
    )
    _installed = _Installed(queue=queue, client=client)


def status() -> ChangeFeedStatus:
    installed = _installed
    if installed is None:
        return ChangeFeedStatus(installed=False, enabled=False, hub="")
    client = installed.client
    return ChangeFeedStatus(
        installed=True,
        enabled=client is not None,
        hub="" if client is None else client.base_url,
    )


# ── Publishing ──────────────────────────────────────────────────────────────


def check_record(
    subject: str, kind: str, metadata: JSONObject, dedupe_key: str
) -> None:
    """Raise :class:`InvalidChangeRecord` naming what a hub would refuse."""
    if not valid_subject(subject):
        raise InvalidChangeRecord(
            f"subject {subject[:MAX_SUBJECT_LEN]!r} is not segments of "
            f"[a-z0-9][a-z0-9_.-]{{0,63}} joined by '/', at most "
            f"{MAX_SUBJECT_LEN} characters"
        )
    if not valid_kind(kind):
        raise InvalidChangeRecord(
            f"kind {kind[: MAX_KIND_LEN + 8]!r} is not [a-z][a-z_]{{0,31}}"
        )
    if not 1 <= len(dedupe_key) <= MAX_DEDUPE_KEY_LEN:
        raise InvalidChangeRecord(
            f"a dedupe key is 1 to {MAX_DEDUPE_KEY_LEN} characters, "
            f"not {len(dedupe_key)}"
        )
    size = len(fast_json_dumps(metadata))
    if size > METADATA_MAX_BYTES:
        raise InvalidChangeRecord(
            f"metadata is {size} bytes of JSON, past {METADATA_MAX_BYTES}: a "
            "change record carries ids and versions, never a payload"
        )


async def publish(
    subject: str,
    kind: str,
    metadata: JSONObject,
    *,
    dedupe_key: str | None = None,
    db: Database | None = None,
) -> bool:
    """Write one change record for the hub, in the caller's transaction (on
    ``db`` when it is open there). ``dedupe_key`` names the change — the same
    key is the same event to the hub, however often it is posted: pass the
    change's own identity when it has one (a transition id), so publishing
    the same change twice is one event. ``None``: the record is its own
    change, keyed by a random key minted here and kept on its row (stable
    across every retry, never reused — a row id would be reused once the
    table is re-created, and a hub that keeps its keys would drop the new
    record as a repeat). Answers False, writing nothing, when this process
    has no hub; raises :class:`InvalidChangeRecord` for a record a hub would
    refuse."""
    installed = _config()
    if dedupe_key is None:
        dedupe_key = f"cf-{token_hex(16)}"
    check_record(subject, kind, metadata, dedupe_key)
    if installed.client is None:
        _published_total.inc_tuple(_DISABLED)
        return False
    await ChangeRecord(
        subject=subject,
        kind=kind,
        metadata=dict(metadata),
        dedupe_key=dedupe_key,
        next_attempt_at=utc_now(),
        trace=carried(),
    ).save(db)
    _published_total.inc_tuple(_QUEUED)
    return True


# ── Draining ────────────────────────────────────────────────────────────────


def retry_delay(attempts: int) -> timedelta:
    """How long the head row waits after its ``attempts``-th failure (1..)."""
    # Not spread: one drainer works the head row, so no herd returns at once.
    return timedelta(
        seconds=exponential(
            attempts,
            first=float(get_setting("CHANGEFEED_RETRY_DELAY_SECONDS")),
            cap=float(get_setting("CHANGEFEED_RETRY_MAX_SECONDS")),
        )
    )


def post_outcome(error: ServiceError | None) -> PostOutcome:
    """What one post came to, from what the client raised (``None``: a 2xx).

    A 2xx whose body would not decode (``ResponseError``) is delivered — the
    hub has the record; a transport failure, 5xx, 408 or 429 is unavailable
    (the feed waits and retries); anything else in 4xx — 401/403 included —
    is refused (dead-lettered)."""
    if error is None or isinstance(error, ResponseError):
        return PostOutcome.DELIVERED
    if isinstance(error, ServiceUnavailable | ServerError):
        return PostOutcome.UNAVAILABLE
    if isinstance(error, RequestError) and error.status in _RETRYABLE_STATUSES:
        return PostOutcome.UNAVAILABLE
    return PostOutcome.REFUSED


async def _post(client: ServiceClient, row: ChangeRecord) -> tuple[PostOutcome, str]:
    body: JSONObject = {
        "subject": row.subject,
        "kind": row.kind,
        "metadata": row.metadata,
        "dedupe_key": row.dedupe_key,
    }
    try:
        await asyncio.to_thread(
            client.request,
            "POST",
            "/v1/events",
            json_body=body,
            idempotent=True,
            traceparent=row.trace,
        )
    except ServiceError as exc:
        return post_outcome(exc), str(exc)
    return PostOutcome.DELIVERED, ""


async def drain(*, limit: int | None = None, at: datetime | None = None) -> DrainResult:
    """Post queued records to the hub in row order, up to ``limit``
    (``CHANGEFEED_DRAIN_BATCH``), judged at ``at`` (the platform clock) —
    see the module docstring. Skipped when another process is draining."""
    installed = _config()
    client = installed.client
    if client is None:
        return DrainResult()
    db = installed.queue.db
    batch = int(get_setting("CHANGEFEED_DRAIN_BATCH")) if limit is None else limit
    now = utc_now() if at is None else at
    delivered = dead_lettered = 0
    held = False
    async with db.transaction():
        if not await try_locked_key(db, _DRAIN_LOCK):
            return DrainResult(skipped=True)
        rows = await (
            _writes.using(db)
            .filter(state=ChangeState.QUEUED)
            .order_by("id")
            .limit(batch)
            .all()
        )
        for row in rows:
            if row.next_attempt_at > now:
                held = True
                break
            outcome, error = await _post(client, row)
            _posts_total.inc_tuple((outcome.value,))
            if outcome is PostOutcome.DELIVERED:
                await _writes.using(db).filter(id=row.id).delete()
                delivered += 1
            elif outcome is PostOutcome.UNAVAILABLE:
                attempts = row.attempts + 1
                await (
                    _writes.using(db)
                    .filter(id=row.id)
                    .update(
                        attempts=attempts,
                        next_attempt_at=now + retry_delay(attempts),
                        last_error=error[:MAX_ERROR_LEN],
                    )
                )
                if attempts == 1:
                    logger.warning(
                        "change feed: the hub could not take {s} {k} ({e}); "
                        "the feed waits and retries",
                        s=row.subject,
                        k=row.kind,
                        e=error,
                    )
                held = True
                break
            else:
                await (
                    _writes.using(db)
                    .filter(id=row.id)
                    .update(
                        state=ChangeState.DEAD_LETTERED,
                        attempts=row.attempts + 1,
                        last_error=error[:MAX_ERROR_LEN],
                    )
                )
                await db.defer_effect(_count_dead_lettered)
                logger.error(
                    "change feed: the hub refused {s} {k} for good ({e}); "
                    "dead-lettered as record {i}",
                    s=row.subject,
                    k=row.kind,
                    e=error,
                    i=row.id,
                )
                dead_lettered += 1
    return DrainResult(delivered=delivered, dead_lettered=dead_lettered, held=held)


async def _drain_on_idle() -> None:
    await drain()


# ── Operating ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ChangeFeedDeadLetters:
    """The feed's dead letters on ``db`` (``deadletters.DeadLetters``): the
    records the hub refused for good, of a ``kind`` (``of``), OLDEST first --
    on purpose: a retry puts them back in the feed, and they go in their row
    order, so the list reads in the order they will be posted. Retry once
    what refused them is fixed (the producer's token or grant)."""

    FILTER: ClassVar[str] = "kind"
    ORDER: ClassVar[ListOrder] = ListOrder.OLDEST_FIRST
    NOUN: ClassVar[str] = "record"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.CHANGEFEED
    )

    db: Database

    def _dead(self, ids: Sequence[int] | None, of: str | None) -> QuerySet:
        chosen = _writes.using(self.db).filter(state=ChangeState.DEAD_LETTERED)
        if ids is not None:
            chosen = chosen.filter(id__in=list(ids))
        if of is not None:
            chosen = chosen.filter(kind=of)
        return chosen

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[ChangeRecord]:
        return await self._dead(None, of).order_by("id").limit(limit).all()

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        chosen = self._dead(asked, of)
        if dry_run:
            taken = list(
                await chosen.order_by("id")
                .limit(MAX_BATCH)
                .values_list("id", flat=True)
                .all()
            )
        else:
            rows = await chosen.update(
                state=ChangeState.QUEUED,
                attempts=0,
                next_attempt_at=utc_now(),
                last_error="",
                returning=["id"],
            )
            taken = [int(r["id"]) for r in rows]
        states = await states_of(self.db, ChangeRecord._meta.table, asked)
        if taken and not dry_run:
            logger.info(
                "change feed: records {ids} put back by actor {actor} ({via})",
                ids=sorted(taken),
                actor=actor.id,
                via=actor.via,
            )
        if not dry_run:
            await deadletters.count_requeued(self.SUBSYSTEM, len(taken), self.db)
        return outcome_of(asked, taken, states, noun=self.NOUN, dry_run=dry_run)

    def describe(self, row: ChangeRecord) -> dict[str, JSONValue]:
        return {
            "id": row.id,
            "subject": row.subject,
            "kind": row.kind,
            "attempts": row.attempts,
            "last_error": row.last_error,
        }


async def delete_subjects(prefix: str, *, db: Database) -> int:
    """Every record still in the feed (queued or dead-lettered) whose subject is
    under ``prefix`` — an owner's purge (``pager/<org>/``): what it would
    have announced is about rows that no longer exist. How many."""
    if not prefix or not valid_prefix(prefix.rstrip("/")):
        raise ValueError(f"{prefix[:MAX_PREFIX_LEN]!r} is not a subject prefix")
    return await _writes.using(db).filter(subject__startswith=prefix).delete()


for _cls in (_Installed, ChangeFeedStatus, DrainResult, ChangeFeedDeadLetters):
    pin_class(_cls)
del _cls

__all__ = [
    "CHANGEFEED_MODELS",
    "KIND_PATTERN",
    "KIND_RE",
    "MAX_DEDUPE_KEY_LEN",
    "MAX_PREFIX_LEN",
    "MAX_SUBJECT_LEN",
    "METADATA_MAX_BYTES",
    "PREFIX_PATTERN",
    "SEGMENT_RE",
    "SUBJECT_PATTERN",
    "ChangeFeedNotInstalled",
    "ChangeFeedStatus",
    "ChangeRecord",
    "ChangeState",
    "DrainResult",
    "InvalidChangeRecord",
    "PostOutcome",
    "check_record",
    "delete_subjects",
    "drain",
    "install_changefeed",
    "ChangeFeedDeadLetters",
    "post_outcome",
    "publish",
    "retry_delay",
    "status",
    "valid_kind",
    "valid_prefix",
    "valid_subject",
]
