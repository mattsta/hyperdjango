"""Analytics: what each attempt of a request did, as the router measured it.

The marketplace has no data plane: the router dispatches a request to a
provider and reports back. With the stream trailer
(``POST /api/v1/requests/{uid}/usage``) it may send the attempt's TIMING
BLOCK, and an attempt that produced no usage — a connect failure, a 5xx
before the first byte, a timeout, a client that went away — is reported on
its own (``POST /api/v1/requests/{uid}/attempts``): failures are facts too,
or a flaky provider's percentiles would be computed over its successes.

A timing block is durations in integer microseconds on the router's one
monotonic clock, never instants (two hosts' wall clocks are not one clock):

    queue_us         held the whole request → dispatched upstream
    route_us         held the whole request → accept chose the offer
    ttfb_us          dispatched → first byte of the upstream response
    ttft_us          dispatched → first generated token (reasoning or content)
    ttft_content_us  dispatched → first content token or tool call
    e2e_us           dispatched → last generated token (request_duration)
    client_e2e_us    held the whole request → response written to the client

Each is the platform metric of its name
(:mod:`hyperdjango.metrics_catalog`: ``queue_duration``, ``route_duration``,
``ttfb_duration``, ``ttft_duration``, ``ttft_content_duration``,
``request_duration``, ``client_duration``), so the block is bounded by the
platform catalog, reporter the router
(:func:`~hyperdjango.metrics_catalog.whole_count_bounds` — what
:func:`~hyperdjango.metrics_catalog.normalise_usage` decides about a whole
count, reduced to one comparison per value): an integer, not negative,
within its metric's bound and at most an hour, refused by name. What the
marks' order makes impossible is refused by name too
(:class:`~hyperdjango.metrics_catalog.ReportContradiction`, 400): a route
after dispatch, a first byte after the first token, a first content token
before the first token or after the last, a client that got its answer
before the last token, a token timing on a response that was not streamed,
an outcome its error class contradicts. ``request_duration`` means the
upstream wall time — dispatch to the last token — never the router's own
queue, so a trailer that states it and a timing block beside it must agree.

Every attempt becomes one :class:`~services.marketplace.models.AttemptTiming`
row, idempotent by ``{uid}:{attempt_no}``, with the request's dimensions
copied from its snapshot (model, listing, provider, deployment, offer, mode,
tier, organization, key, client application) and the usage the same report
stated (every input token, cache reads, cache writes, generated output). The
row goes through a background-only :class:`~hyperdjango.batchwriter.BatchWriter`
(:data:`TIMINGS`): the report pays the block's checks and an append of its
:class:`AttemptFact`, never a database round trip — the flush builds the row
(:func:`timing_row`) and writes it; a failed flush loses nothing (the batch
is re-buffered, the idempotency key makes the retry a no-op); past
:data:`TIMING_MAX_PENDING` rows the oldest are dropped and counted —
acceptable for telemetry, never for money. Telemetry never takes part in the
usage report's idempotency comparison and nothing on the money path reads
it.

Usage:
    report = attempt_report(AttemptFields(attempt_no=1, outcome="succeeded", ...))
    check_request_duration(report, metrics, units)
    await record_attempt(uid, snapshot, report, usage)
"""

import binascii
import os
import socket
from base64 import b64decode
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from hyperdjango.batchwriter import BatchWriter, DroppedRows
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class, pin_constants, pin_frozen_value
from hyperdjango.ledger import LedgerEntry, insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import (
    MeasuredBy,
    ReportContradiction,
    UsageRefused,
    WholeCountBounds,
    normalise_usage,
    whole_count_bounds,
)
from hyperdjango.sketch import LATENCY_US, ExpHistogram, SketchError
from hyperdjango.units import UnitError
from hyperdjango.validation.core.validator import ValidationErrors
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    AttemptOutcome,
    AttemptTiming,
    ErrorClass,
    InferenceRequest,
    RequestSnapshot,
    WriterDrop,
)
from services.marketplace.observability import (
    ATTEMPTS,
    TIMING_REFUSED,
    TimingRefusal,
)

MAX_US = 3_600_000_000
"""One hour in microseconds: the longest timing an attempt may report."""

MAX_ATTEMPT_NO = 16
"""The most attempts (the first dispatch and its fallbacks) one request has."""

TIMING_MAX_PENDING = 100_000
"""The most attempt rows buffered before the oldest are dropped (counted)."""

TIMINGS_LEDGER = "marketplace.attempt_timings"
"""The attempt writer's ledger name: its drops are
``hyperdjango_ledger_rows_dropped_total{ledger="marketplace.attempt_timings"}``."""

TIMING_FLUSH_BATCH = 500
TIMING_FLUSH_INTERVAL = 0.25

ITL_B64_MAX = 4096
"""The longest base64 inter-token histogram a block may carry."""

_MICRO = "us"
_US_PER_SECOND = 1_000_000

_UPSTREAM_STATUS: frozendict[ErrorClass, tuple[int, int]] = frozendict(
    {
        ErrorClass.UPSTREAM_4XX: (400, 499),
        ErrorClass.UPSTREAM_429: (429, 429),
        ErrorClass.UPSTREAM_5XX: (500, 599),
    }
)


class TimingRefused(UsageRefused):
    """A timing block that cannot be taken as sent (400), named."""


register_exception_status(TimingRefused, 400, safe_detail=True)
register_exception_status(ReportContradiction, 400, safe_detail=True)


@dataclass(slots=True, init=False)
class AttemptFields:
    """A timing block as the router sent it — every field raw, validated by
    :func:`attempt_report`.

    Built once per usage report or attempts call, so the constructor is
    written rather than generated: a generated one reads closure cells every
    constructing thread shares (``tests/test_hot_dataclass_shape.py``)."""

    attempt_no: int
    outcome: str
    queue_us: int
    route_us: int
    error_class: str
    upstream_status: int | None
    streamed: bool
    ttfb_us: int | None
    ttft_us: int | None
    ttft_content_us: int | None
    e2e_us: int | None
    client_e2e_us: int | None
    client_cancelled: bool
    itl: str | None
    provider_claimed_ttft_us: int | None

    def __init__(
        self,
        attempt_no: int,
        outcome: str,
        queue_us: int,
        route_us: int,
        error_class: str = "none",
        upstream_status: int | None = None,
        streamed: bool = False,
        ttfb_us: int | None = None,
        ttft_us: int | None = None,
        ttft_content_us: int | None = None,
        e2e_us: int | None = None,
        client_e2e_us: int | None = None,
        client_cancelled: bool = False,
        itl: str | None = None,
        provider_claimed_ttft_us: int | None = None,
    ) -> None:
        self.attempt_no = attempt_no
        self.outcome = outcome
        self.queue_us = queue_us
        self.route_us = route_us
        self.error_class = error_class
        self.upstream_status = upstream_status
        self.streamed = streamed
        self.ttfb_us = ttfb_us
        self.ttft_us = ttft_us
        self.ttft_content_us = ttft_content_us
        self.e2e_us = e2e_us
        self.client_e2e_us = client_e2e_us
        self.client_cancelled = client_cancelled
        self.itl = itl
        self.provider_claimed_ttft_us = provider_claimed_ttft_us


@dataclass(slots=True, init=False)
class AttemptReport:
    """A timing block that passed every check: typed, bounded, consistent.
    Built only by :func:`attempt_report`, per report (constructor written,
    as :class:`AttemptFields`'s)."""

    attempt_no: int
    outcome: AttemptOutcome
    error_class: ErrorClass
    upstream_status: int | None
    streamed: bool
    queue_us: int
    route_us: int
    ttfb_us: int | None
    ttft_us: int | None
    ttft_content_us: int | None
    e2e_us: int | None
    client_e2e_us: int | None
    client_cancelled: bool
    itl: ExpHistogram | None
    provider_claimed_ttft_us: int | None

    def __init__(
        self,
        attempt_no: int,
        outcome: AttemptOutcome,
        error_class: ErrorClass,
        upstream_status: int | None,
        streamed: bool,
        queue_us: int,
        route_us: int,
        ttfb_us: int | None,
        ttft_us: int | None,
        ttft_content_us: int | None,
        e2e_us: int | None,
        client_e2e_us: int | None,
        client_cancelled: bool,
        itl: ExpHistogram | None,
        provider_claimed_ttft_us: int | None,
    ) -> None:
        self.attempt_no = attempt_no
        self.outcome = outcome
        self.error_class = error_class
        self.upstream_status = upstream_status
        self.streamed = streamed
        self.queue_us = queue_us
        self.route_us = route_us
        self.ttfb_us = ttfb_us
        self.ttft_us = ttft_us
        self.ttft_content_us = ttft_content_us
        self.e2e_us = e2e_us
        self.client_e2e_us = client_e2e_us
        self.client_cancelled = client_cancelled
        self.itl = itl
        self.provider_claimed_ttft_us = provider_claimed_ttft_us


def _refused(reason: TimingRefusal, error: Exception) -> Exception:
    TIMING_REFUSED.inc_tuple((reason.value,))
    return error


_OUTCOMES: frozendict[str, AttemptOutcome] = frozendict(
    {member.value: member for member in AttemptOutcome}
)
_ERROR_CLASSES: frozendict[str, ErrorClass] = frozendict(
    {member.value: member for member in ErrorClass}
)
"""Each enum by its wire value: one pinned dict read per block, where calling
the enum class walks its lookup machinery."""


def _enum[E: ("AttemptOutcome", "ErrorClass")](
    table: dict[str, E], raw: str, what: str
) -> E:
    member = table.get(raw) if type(raw) is str else None
    if member is None:
        valid = ", ".join(table)
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(f"{what} must be one of {valid}"),
        )
    return member


def _itl(raw: str | None) -> ExpHistogram | None:
    """The inter-token gaps as a histogram of :data:`LATENCY_US`, or a
    refusal naming why the encoding is not one."""
    if raw is None:
        return None
    if len(raw) > ITL_B64_MAX or not raw.isascii():
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(f"itl is base64 text of at most {ITL_B64_MAX} characters"),
        )
    try:
        return ExpHistogram.decode(LATENCY_US, b64decode(raw, validate=True))
    except (binascii.Error, SketchError) as exc:
        raise _refused(
            TimingRefusal.MALFORMED, TimingRefused(f"itl is not a histogram: {exc}")
        ) from None


_TIMING_METRICS = (
    "queue_duration",
    "route_duration",
    "ttfb_duration",
    "ttft_duration",
    "ttft_content_duration",
    "request_duration",
    "client_duration",
)
"""The platform metric each timing field is, in the block's field order."""


_TIMING_FIELDS = (
    "queue_us",
    "route_us",
    "ttfb_us",
    "ttft_us",
    "ttft_content_us",
    "e2e_us",
    "client_e2e_us",
)
"""The block's timing fields, in the order of :data:`_TIMING_METRICS`."""


def _limits_of(bounds: WholeCountBounds) -> tuple[WholeCountBounds, tuple[int, ...]]:
    """``bounds`` and, per timing field in order, the most microseconds it
    may state: the catalog's bound, capped at an attempt's hour."""
    limits = tuple(min(bounds.maxima[code], MAX_US) for code in _TIMING_METRICS)
    published = (bounds, limits)
    pin_frozen_value(published)
    return published


_LIMITS: tuple[WholeCountBounds, tuple[int, ...]] = _limits_of(
    whole_count_bounds(_TIMING_METRICS, unit=_MICRO, reporter=MeasuredBy.ROUTER)
)
"""The catalog's bounds for the timing metrics and the limits derived from
them, published as ONE tuple so a reader never pairs new bounds with old
limits."""


def _timing_limits() -> tuple[int, ...]:
    """The most microseconds each timing field may state — what
    :func:`~hyperdjango.metrics_catalog.normalise_usage` decides about the
    block, reduced to one comparison per value
    (:func:`~hyperdjango.metrics_catalog.whole_count_bounds`). Rebuilt when
    the catalog publishes a new table (a metric registered or replaced), so
    the catalog stays the one authority on the bound."""
    global _LIMITS  # noqa: PLW0603 — the module's one published limits
    published = _LIMITS
    if published[0].current():
        return published[1]
    published = _LIMITS = _limits_of(
        whole_count_bounds(_TIMING_METRICS, unit=_MICRO, reporter=MeasuredBy.ROUTER)
    )
    return published[1]


def _duration_refused(index: int, value: int) -> Exception:
    """The refusal of timing field ``index`` stating ``value``, by name."""
    name, code = _TIMING_FIELDS[index], _TIMING_METRICS[index]
    if type(value) is not int:
        message = f"{name} must be an integer count of microseconds"
    elif value < 0:
        message = f"{name} ({code}) is {value} us; a duration is not negative"
    elif value > MAX_US:
        message = f"{name} is {value} us; at most {MAX_US} (one hour)"
    else:
        message = (
            f"{name} ({code}) is {value} us; at most {_timing_limits()[index]} "
            "(the metric's per-report bound)"
        )
    return _refused(TimingRefusal.MALFORMED, TimingRefused(message))


def _durations(fields: AttemptFields) -> None:
    """The block's timings checked against the platform catalog: each a
    whole count of microseconds, not negative, within its metric's bound
    and an attempt's hour."""
    for index, (value, limit) in enumerate(
        zip(
            (
                fields.queue_us,
                fields.route_us,
                fields.ttfb_us,
                fields.ttft_us,
                fields.ttft_content_us,
                fields.e2e_us,
                fields.client_e2e_us,
            ),
            _timing_limits(),
            strict=True,
        )
    ):
        if value is not None and (type(value) is not int or not 0 <= value <= limit):
            raise _duration_refused(index, value)


def _contradiction(message: str) -> Exception:
    return _refused(TimingRefusal.CONTRADICTION, ReportContradiction(message))


def _out_of_order(earlier: str, first: int, later: str, second: int) -> Exception:
    """The refusal of two marks from dispatch the stream's order contradicts."""
    return _contradiction(
        f"{earlier}={first} is after {later}={second}: "
        f"{earlier.removesuffix('_us')} comes first"
    )


def _check_outcome(report: AttemptReport) -> None:
    outcome, error = report.outcome, report.error_class
    if outcome is AttemptOutcome.SUCCEEDED:
        if error is not ErrorClass.NONE:
            raise _contradiction(
                f"a succeeded attempt has error_class none, not {error.value}"
            )
        if report.e2e_us is None:
            raise _contradiction("a succeeded attempt states e2e_us")
    elif error is ErrorClass.NONE:
        raise _contradiction(
            f"a {outcome.value} attempt names its error_class; none is a success's"
        )
    if (outcome is AttemptOutcome.CANCELLED) != (error is ErrorClass.CLIENT_CANCEL):
        raise _contradiction(
            "outcome cancelled and error_class client_cancel go together "
            f"(got {outcome.value} / {error.value})"
        )
    timeout = (
        error is ErrorClass.TIMEOUT_FIRST_BYTE or error is ErrorClass.TIMEOUT_TOTAL
    )
    if (outcome is AttemptOutcome.TIMED_OUT) != timeout:
        raise _contradiction(
            "outcome timed_out and a timeout error_class go together "
            f"(got {outcome.value} / {error.value})"
        )
    status = report.upstream_status
    if status is None:
        return
    band = _UPSTREAM_STATUS.get(error)
    if band is not None and not band[0] <= status <= band[1]:
        raise _contradiction(
            f"error_class {error.value} and upstream_status {status} disagree"
        )


def _check_marks(report: AttemptReport) -> None:
    ttfb = report.ttfb_us
    ttft = report.ttft_us
    content = report.ttft_content_us
    e2e = report.e2e_us
    if report.route_us > report.queue_us:
        raise _contradiction(
            f"route_us={report.route_us} is after queue_us={report.queue_us}: the "
            "offer is chosen before the request is dispatched"
        )
    if not report.streamed and (
        ttft is not None or content is not None or report.itl is not None
    ):
        raise _contradiction(
            "a response that was not streamed has no token timings (ttft_us, "
            "ttft_content_us, itl)"
        )
    if content is not None and ttft is None:
        raise _contradiction("ttft_content_us without ttft_us: content is a token")
    if ttft is not None:
        if ttfb is not None and ttfb > ttft:
            raise _out_of_order("ttfb_us", ttfb, "ttft_us", ttft)
        if content is not None and ttft > content:
            raise _out_of_order("ttft_us", ttft, "ttft_content_us", content)
    if e2e is not None:
        if ttfb is not None and ttfb > e2e:
            raise _out_of_order("ttfb_us", ttfb, "e2e_us", e2e)
        if ttft is not None and ttft > e2e:
            raise _out_of_order("ttft_us", ttft, "e2e_us", e2e)
        if content is not None and content > e2e:
            raise _out_of_order("ttft_content_us", content, "e2e_us", e2e)
    client = report.client_e2e_us
    if client is not None:
        # The last upstream mark. The checks above ordered every pair that
        # is stated (ttfb <= ttft <= content <= e2e, and content needs ttft),
        # so it is the latest of them that is stated.
        if e2e is not None:
            last = e2e
        elif content is not None:
            last = content
        elif ttft is not None:
            last = ttft
        elif ttfb is not None:
            last = ttfb
        else:
            last = 0
        if client < report.queue_us + last:
            raise _contradiction(
                f"client_e2e_us={report.client_e2e_us} is before the dispatch "
                f"(queue_us={report.queue_us}) plus the last upstream mark "
                f"({last} us): the client cannot have its answer first"
            )


def attempt_report(fields: AttemptFields) -> AttemptReport:
    """``fields`` as a validated :class:`AttemptReport`, or a refusal by
    name: :class:`TimingRefused` for a malformed value (an unknown outcome
    or error class, a timing that is no integer, negative or past an hour,
    an inter-token histogram that does not decode), and
    :class:`~hyperdjango.metrics_catalog.ReportContradiction` for values
    the stream's order makes impossible (module docstring)."""
    if (
        type(fields.attempt_no) is not int
        or not 1 <= fields.attempt_no <= MAX_ATTEMPT_NO
    ):
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(f"attempt_no is 1 to {MAX_ATTEMPT_NO}"),
        )
    outcome = _enum(_OUTCOMES, fields.outcome, "outcome")
    if outcome is AttemptOutcome.DISPATCHED:
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(
                "outcome dispatched is accept's; an attempt reports how it ended"
            ),
        )
    error = _enum(_ERROR_CLASSES, fields.error_class, "error_class")
    status = fields.upstream_status
    if status is not None and (type(status) is not int or not 100 <= status <= 599):
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused("upstream_status is an HTTP status, 100 to 599"),
        )
    claimed = fields.provider_claimed_ttft_us
    if claimed is not None and (type(claimed) is not int or not 0 <= claimed <= MAX_US):
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(f"provider_claimed_ttft_us is 0 to {MAX_US}"),
        )
    _durations(fields)
    report = AttemptReport(
        fields.attempt_no,
        outcome,
        error,
        status,
        fields.streamed,
        fields.queue_us,
        fields.route_us,
        fields.ttfb_us,
        fields.ttft_us,
        fields.ttft_content_us,
        fields.e2e_us,
        fields.client_e2e_us,
        fields.client_cancelled,
        _itl(fields.itl),
        claimed,
    )
    _check_outcome(report)
    _check_marks(report)
    return report


def check_request_duration(
    report: AttemptReport, metrics: Mapping[str, int], units: Mapping[str, str]
) -> None:
    """A trailer that states ``request_duration`` beside a timing block
    states the same quantity twice (dispatch to the last token): refused by
    name when they differ."""
    stated = metrics.get("request_duration")
    if stated is None or report.e2e_us is None:
        return
    unit = units.get("request_duration", "")
    try:
        seconds = normalise_usage(
            {"request_duration": stated},
            units={"request_duration": unit} if unit else None,
        ).quantities["request_duration"]
    except UnitError:
        # The usage report's own refusal names it; the check has nothing to add.
        return
    if seconds * _US_PER_SECOND != report.e2e_us:
        raise _contradiction(
            f"request_duration is {seconds} s and the attempt's e2e_us is "
            f"{report.e2e_us} us: both are the upstream wall time, dispatch to "
            "the last token"
        )


# ── The buffered writer ──────────────────────────────────────────────────────


@dataclass(slots=True, init=False)
class AttemptFact:
    """One attempt as the report stated it — what the request path buffers.

    The request pays for validating the block and for this record; building
    the :class:`~services.marketplace.models.AttemptTiming` row (a model of
    thirty-odd validated columns, the usage counted into integers) is the
    flush's work (:func:`timing_row`, called by :func:`persist_timings` on
    the writer's background thread). ``observed_at`` is taken here, when the
    report arrived. ``snapshot`` and ``usage`` are the request's own, never
    written after the report took them. Constructor written: one per report
    (``tests/test_hot_dataclass_shape.py``).
    """

    uid: str
    snapshot: RequestSnapshot
    report: AttemptReport
    usage: Mapping[str, Decimal]
    observed_at: datetime

    def __init__(
        self,
        uid: str,
        snapshot: RequestSnapshot,
        report: AttemptReport,
        usage: Mapping[str, Decimal],
        observed_at: datetime,
    ) -> None:
        self.uid = uid
        self.snapshot = snapshot
        self.report = report
        self.usage = usage
        self.observed_at = observed_at

    @property
    def idempotency_key(self) -> str:
        """``{uid}:{attempt_no}`` — the row's key, one per attempt."""
        return f"{self.uid}:{self.report.attempt_no}"


def attempt_fact(
    uid: str,
    snapshot: RequestSnapshot,
    report: AttemptReport,
    usage: Mapping[str, Decimal],
) -> AttemptFact:
    """The buffered record of one attempt, observed now."""
    return AttemptFact(uid, snapshot, report, usage, utc_now())


async def persist_timings(
    entries: list[LedgerEntry[AttemptFact]], db: Database | None = None
) -> None:
    """Write one batch of attempts as rows on ``db`` (the default database);
    a row whose ``{uid}:{attempt_no}`` is already written (a retried flush, a
    replayed report) is skipped.

    A fact whose row the model refuses is logged by its key and left out:
    the block was checked on the request path, so a refusal here is a
    defect, and a batch that can never be written would be retried forever
    and hold every later attempt behind it."""
    rows: list[AttemptTiming] = []
    for entry in entries:
        try:
            rows.append(timing_row(entry.row))
        except ValidationErrors as exc:
            logger.error(
                "attempt {key} was not written: its row is refused ({err})",
                key=entry.row.idempotency_key,
                err=exc,
            )
    await insert_new_rows(AttemptTiming, rows, conflict=("idempotency_key",), db=db)


_HOST = socket.gethostname()[:255]
"""This process's host, as a drop record names it."""


async def persist_timing_drops(report: DroppedRows, db: Database | None = None) -> None:
    """Record attempt rows this process dropped at the writer's bound
    (:class:`~services.marketplace.models.WriterDrop`), once a flush has
    succeeded — what ``marketplace.timing_writer_drops`` reads across
    processes."""
    await WriterDrop(
        ledger=report.ledger,
        rows=report.rows,
        first_dropped_at=report.first_at,
        last_dropped_at=report.last_at,
        host=_HOST,
        pid=os.getpid(),
    ).save(db=db)


def timing_writer(
    persist: Callable[
        [list[LedgerEntry[AttemptFact]]], Awaitable[None]
    ] = persist_timings,
    persist_drops: Callable[[DroppedRows], Awaitable[None]] = persist_timing_drops,
    *,
    max_pending: int = TIMING_MAX_PENDING,
) -> BatchWriter[AttemptFact]:
    """A background-only writer of attempt rows (``persist``, ``persist_drops``
    and the bound replaceable for a test that makes a flush fail or the
    bound bite)."""
    return BatchWriter(
        persist,
        flush_batch=TIMING_FLUSH_BATCH,
        flush_interval_seconds=TIMING_FLUSH_INTERVAL,
        name=TIMINGS_LEDGER,
        max_pending=max_pending,
        inline_flush=False,
        persist_drops=persist_drops,
    )


TIMINGS: BatchWriter[AttemptFact] = timing_writer()
"""The process's writer of attempt rows (installed on the app's lifecycle)."""
TIMINGS.pin_process_lifetime()


def _count(usage: Mapping[str, Decimal], code: str) -> int | None:
    """A stated usage quantity as the whole count a fact row holds."""
    value = usage.get(code)
    return None if value is None else int(value)


def timing_row(fact: AttemptFact) -> AttemptTiming:
    """The fact row of one attempt: the request's frozen dimensions, the
    router's timings and the usage the same report stated."""
    snapshot, report, usage = fact.snapshot, fact.report, fact.usage
    chars_in = _count(usage, "characters_in")
    chars_out = _count(usage, "characters_out")
    if chars_in is None:
        characters = chars_out
    elif chars_out is None:
        characters = chars_in
    else:
        characters = chars_in + chars_out

    return AttemptTiming(
        idempotency_key=fact.idempotency_key,
        request_id=snapshot.request_id,
        attempt_no=report.attempt_no,
        observed_at=fact.observed_at,
        priced_at=snapshot.priced_at,
        org_id=snapshot.org_id,
        key_id=snapshot.key_id,
        client_app_id=snapshot.client_app_id,
        model_id=snapshot.model_id,
        listing_id=snapshot.listing_id,
        provider_id=snapshot.provider_id,
        provider_org_id=snapshot.provider_org_id,
        deployment_id=snapshot.deployment_id,
        offer_id=snapshot.offer_id,
        mode_id=snapshot.mode_id,
        tier_id=snapshot.tier_id,
        currency=snapshot.currency,
        outcome=report.outcome,
        error_class=report.error_class,
        upstream_status=report.upstream_status,
        streamed=report.streamed,
        client_cancelled=report.client_cancelled,
        queue_us=report.queue_us,
        route_us=report.route_us,
        ttfb_us=report.ttfb_us,
        ttft_us=report.ttft_us,
        ttft_content_us=report.ttft_content_us,
        e2e_us=report.e2e_us,
        client_e2e_us=report.client_e2e_us,
        input_total=_count(usage, "tokens_in"),
        cache_read=_count(usage, "cached_tokens_in"),
        cache_write=_count(usage, "cache_write_tokens_in"),
        out_gen=_count(usage, "tokens_out"),
        content_out=_count(usage, "content_tokens_out"),
        reasoning=_count(usage, "reasoning_tokens"),
        characters=characters,
        itl=report.itl,
        provider_claimed_ttft_us=report.provider_claimed_ttft_us,
    )


async def record_attempt(
    uid: str,
    snapshot: RequestSnapshot,
    report: AttemptReport,
    usage: Mapping[str, Decimal],
    writer: BatchWriter[AttemptFact] = TIMINGS,
) -> AttemptFact:
    """Buffer one attempt — an append; the writer's background flush
    builds its row and writes it."""
    fact = attempt_fact(uid, snapshot, report, usage)
    ATTEMPTS.inc_tuple((report.outcome.value, report.error_class.value))
    await writer.record(fact)
    return fact


async def attempt_without_usage(
    uid: str, report: AttemptReport, db: Database
) -> AttemptFact:
    """Take an attempt that produced no usage (``POST …/attempts``): the
    request must exist and be accepted (404 otherwise), and a succeeded
    attempt is reported with its usage, never here."""
    if report.outcome is AttemptOutcome.SUCCEEDED:
        raise _refused(
            TimingRefusal.MALFORMED,
            TimingRefused(
                "a succeeded attempt is reported with its usage (the trailer); "
                "this endpoint takes the attempts that produced none"
            ),
        )
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    snapshot = (
        None
        if request is None
        else await RequestSnapshot.objects.using(db)
        .filter(request_id=request.id)
        .first()
    )
    if snapshot is None:
        raise _refused(
            TimingRefusal.UNKNOWN_REQUEST,
            MarketNotFound(f"request {uid} does not exist"),
        )
    return await record_attempt(uid, snapshot, report, {})


def timing_json(fact: AttemptFact) -> dict[str, int | str | bool | None]:
    """A buffered attempt as the router's receipt shows it."""
    report = fact.report
    return {
        "request_id": fact.uid,
        "attempt_no": report.attempt_no,
        "outcome": report.outcome.value,
        "error_class": report.error_class.value,
        "streamed": report.streamed,
        "idempotency_key": fact.idempotency_key,
    }


for _cls in (AttemptFields, AttemptReport, AttemptFact):
    pin_class(_cls)
for _enum_cls in (AttemptOutcome, ErrorClass):
    pin_class(_enum_cls)
    for _member in _enum_cls:
        immortal(_member)
        # The wire value is the key a block's string is looked up by.
        immortal(_member.value)
pin_constants(
    globals(),
    (
        "_OUTCOMES",
        "_ERROR_CLASSES",
        "_TIMING_METRICS",
        "_TIMING_FIELDS",
        "_UPSTREAM_STATUS",
    ),
)
