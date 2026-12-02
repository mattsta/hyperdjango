"""What a router reports about a request it dispatched, taken in one place.

A router — the platform's own gateway (:mod:`services.marketplace.gateway`,
in process) or an external one (``POST /api/v1/requests/{uid}/usage``,
``…/attempts``, ``…/cancel``, ``…/fail``) — reports the same four things, and each is
taken by exactly one function here, so the HTTP endpoints and the gateway
cannot drift:

* :func:`report_trailer` — the stream trailer (or an estimate) with,
  optionally, the attempt's timing block: the block is validated before
  anything is taken (400 by name, and a ``request_duration`` the block's
  ``e2e_us`` contradicts), the usage is ingested
  (:func:`~services.marketplace.traffic.ingest_usage`), and the attempt is
  buffered only when this call took the usage (a replay buffers nothing).
* :func:`report_attempt` — an attempt that produced no usage
  (:func:`~services.marketplace.analytics.attempt_without_usage`).
* :func:`report_cancel` — the request was cancelled in flight, with the
  cancelled attempt's timing (outcome ``cancelled``), buffered once the
  cancel commits.
* :func:`report_failure` — the request failed in flight with nothing to
  fall back to, by its error class (:func:`failure_class` reads one off the
  wire), with — optionally — the failed attempt's timing (its error class
  the failure's), buffered once the failure commits.

This module is not on the money path: it imports the analytics writer, and
nothing the rater reads imports it.

Usage:
    taken = await report_trailer(uid, usage, timing, enqueue_rating=rate, db=db)
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class, pin_constants
from services.marketplace.analytics import (
    AttemptFact,
    AttemptReport,
    TimingRefused,
    attempt_without_usage,
    check_request_duration,
    record_attempt,
)
from services.marketplace.models import AttemptOutcome, ErrorClass, UsageSource
from services.marketplace.traffic import (
    Cancelled,
    CancelOutcome,
    Failed,
    Ingested,
    UsageReport,
    cancel_request,
    fail_request,
    ingest_usage,
)


class FailureRefused(ValueError):
    """A failure report that cannot be taken as stated: an error class that
    is no failure (a success is the trailer's, a cancel the cancel's), or an
    attempt whose outcome or error class says otherwise."""


register_exception_status(FailureRefused, 400, safe_detail=True)

FAILURE_CLASSES: frozendict[str, ErrorClass] = frozendict(
    {
        member.value: member
        for member in ErrorClass
        if member not in (ErrorClass.NONE, ErrorClass.CLIENT_CANCEL)
    }
)
"""The error classes a request fails by, by wire value."""


def failure_class(raw: str) -> ErrorClass:
    """``raw`` as the error class a request fails by, or
    :class:`FailureRefused` (400) naming the ones it may be."""
    found = FAILURE_CLASSES.get(raw)
    if found is None:
        raise FailureRefused(
            f"error_class must be one of {', '.join(sorted(FAILURE_CLASSES))}"
        )
    return found


@dataclass(frozen=True, slots=True)
class TrailerTaken:
    """A usage report taken, and the attempt it buffered (``None``: it
    carried no timing block, or it was a replay)."""

    ingested: Ingested
    attempt: AttemptFact | None


@dataclass(frozen=True, slots=True)
class CancelTaken:
    """A cancel taken, and the cancelled attempt it buffered."""

    cancelled: Cancelled
    attempt: AttemptFact | None


@dataclass(frozen=True, slots=True)
class FailureTaken:
    """A failure taken, and the failed attempt it buffered."""

    failed: Failed
    attempt: AttemptFact | None


async def report_trailer(
    uid: str,
    usage: UsageReport,
    timing: AttemptReport | None,
    *,
    enqueue_rating: Callable[[int], Awaitable[None]],
    db: Database,
) -> TrailerTaken:
    """Take ``usage`` for request ``uid`` and, when this call took it, buffer
    the attempt ``timing`` describes (module docstring)."""
    if timing is not None:
        if usage.source is not UsageSource.STREAM_TRAILER:
            raise TimingRefused(
                "an attempt's timing comes with its stream trailer; an estimate "
                "is sent before the call"
            )
        check_request_duration(timing, usage.metrics, usage.units)
    taken = await ingest_usage(uid, usage, enqueue_rating=enqueue_rating, db=db)
    fact: AttemptFact | None = None
    if timing is not None and taken.created and taken.snapshot is not None:
        fact = await record_attempt(uid, taken.snapshot, timing, taken.usage)
    return TrailerTaken(taken, fact)


async def report_attempt(uid: str, timing: AttemptReport, db: Database) -> AttemptFact:
    """Buffer an attempt of request ``uid`` that produced no usage."""
    return await attempt_without_usage(uid, timing, db)


async def report_cancel(
    uid: str, timing: AttemptReport | None, *, db: Database
) -> CancelTaken:
    """Cancel request ``uid`` in flight and, when this call cancelled it,
    buffer the cancelled attempt."""
    if timing is not None and timing.outcome is not AttemptOutcome.CANCELLED:
        raise TimingRefused(
            "a cancel's attempt is the cancelled one: outcome cancelled, "
            "error_class client_cancel"
        )
    cancelled = await cancel_request(uid, db=db)
    fact: AttemptFact | None = None
    if timing is not None and cancelled.outcome is CancelOutcome.CANCELLED:
        fact = await record_attempt(uid, cancelled.snapshot, timing, {})
    return CancelTaken(cancelled, fact)


async def report_failure(
    uid: str, error: ErrorClass, timing: AttemptReport | None, *, db: Database
) -> FailureTaken:
    """Fail request ``uid`` in flight by ``error`` (the request's
    ``error_code``) and, when this call failed it, buffer the failed attempt
    ``timing`` describes (its error class ``error``). Idempotent: the same
    failure again answers as it stands and buffers nothing."""
    if error.value not in FAILURE_CLASSES:
        raise FailureRefused(
            f"error class {error.value} is not a failure: a success is reported "
            "with its trailer, a cancel with the cancel"
        )
    if timing is not None:
        if timing.outcome is AttemptOutcome.SUCCEEDED:
            raise FailureRefused(
                "a failure's attempt did not succeed: a success is reported with "
                "its trailer"
            )
        if timing.error_class is not error:
            raise FailureRefused(
                f"the failed attempt's error_class is the failure's ({error.value}), "
                f"not {timing.error_class.value}"
            )
    failed = await fail_request(uid, error, db=db)
    fact: AttemptFact | None = None
    if timing is not None and not failed.duplicate:
        fact = await record_attempt(uid, failed.snapshot, timing, {})
    return FailureTaken(failed, fact)


for _cls in (TrailerTaken, CancelTaken, FailureTaken):
    pin_class(_cls)
pin_constants(globals(), ("FAILURE_CLASSES",))
