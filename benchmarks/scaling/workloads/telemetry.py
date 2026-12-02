"""Telemetry — what an application pays per traced request.

``trace_id_next`` mints the 128 bits of random a root span is identified by. It
runs once per sampled root span, which for an application that traces is once
per request, and it is the workload that says whether the tracer's cheapest
operation is also its most contended one: the Python implementation kept a byte
pool per thread in a module-level dict, and reaching that dict touched a
reference count every thread shares. It measured 1.2x across twenty-four
threads. Minting is native now, from a generator that belongs to the calling
thread, and this is the curve that holds it there.

``span_context_current`` is the other half of what a traced request pays: the
ambient "which span am I inside" read. Every span-aware helper asks it, and the
DB layer asks it once per query. The state belongs to the REQUEST rather than
to the thread — two requests multiplexed on one event-loop thread must not see
each other's span — so a ``ContextVar`` is the only correct shape, and the
curve is about what reaching that variable costs rather than about what to
replace it with.

The ``metric_*`` rows are the writes a request makes into the native metric
registry. A labelled vector used to resolve its label set under a reader/writer
lock taken shared per call, and a histogram observation was three atomic writes
on lines every worker shares; both read 4–6 % of control at 24 threads. The
vectors resolve through a table read with no lock now, and a histogram writes
only its thread's shard, summed at scrape.
"""

from collections.abc import Callable
from dataclasses import dataclass

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.database import _query_kind_labels
from hyperdjango.immortal import immortal
from hyperdjango.telemetry import context as span_context
from hyperdjango.telemetry import metrics
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.telemetry.tracing import _new_trace_id
from hyperdjango.telemetry.w3c import format_traceparent


def make_trace_id_next(_index: int) -> Callable[[int], None]:
    """One trace id, the way a root span asks for one.

    The callable is bound as a local: the subject is the minting, not the
    module-global lookup that reaches it.
    """
    mint = _new_trace_id

    def work(_i: int) -> None:
        mint()

    return work


@register
def _trace_id_next() -> ScalingWorkload:
    return ScalingWorkload(
        name="trace_id_next",
        area="telemetry",
        make_work=make_trace_id_next,
        description="a root span's 128-bit trace id, minted once per traced request",
        covers=("hyperdjango/telemetry/tracing.py",),
    )


def make_span_context_current(index: int) -> Callable[[int], None]:
    """``context.current()`` with a span installed, as a traced request reads it.

    Every span-aware helper — the log-correlation patcher, the tenant stamper,
    a middleware attaching an attribute — asks this ambient function for the
    span it is inside, and the DB layer's ``record_query`` asks it per query.
    The state belongs to the REQUEST (two requests multiplexed on one thread
    must not share a span), so a ``ContextVar`` is the only correct shape and
    the curve is about the cost of reaching it: the module-level name holding
    the variable is loaded on every call.

    Each thread installs its own ``SpanContext`` so the value handed back is
    not itself a shared object.
    """
    span_context.set(
        SpanContext(
            trace_id_high=index + 1,
            trace_id_low=index + 1,
            span_id=index + 1,
            parent_id=0,
            sampled=True,
        )
    )
    read = span_context.current

    def work(_i: int) -> None:
        read()

    return work


@register
def _span_context_current() -> ScalingWorkload:
    return ScalingWorkload(
        name="span_context_current",
        area="telemetry",
        make_work=make_span_context_current,
        description="the active span context, read ambiently inside a traced request",
        covers=("hyperdjango/telemetry/context.py",),
    )


def _own_context(index: int) -> SpanContext:
    """A context of this thread's own, with ids that fill all 64 bits."""
    return SpanContext(
        trace_id_high=0xF0E1D2C3B4A59687 - index,
        trace_id_low=0x0123456789ABCDEF + index,
        span_id=0x8899AABBCCDDEEFF - index,
        parent_id=0,
        sampled=True,
    )


def make_traceparent_format(index: int) -> Callable[[int], None]:
    """``format_traceparent``: the header a traced response carries, its ids
    written as 16 zero-padded hex digits each."""
    ctx = _own_context(index)
    fmt = format_traceparent

    def work(_i: int) -> None:
        fmt(ctx)

    return work


def make_span_log_extra(index: int) -> Callable[[int], None]:
    """``SpanContext.to_log_extra``: the trace fields every log record inside
    a span is stamped with when log correlation is on."""
    extra = _own_context(index).to_log_extra

    def work(_i: int) -> None:
        extra()

    return work


@register
def _traceparent_format() -> ScalingWorkload:
    return ScalingWorkload(
        name="traceparent_format",
        area="telemetry",
        make_work=make_traceparent_format,
        description="the W3C traceparent header of a traced request",
        covers=("hyperdjango/telemetry/w3c.py",),
    )


@register
def _span_log_extra() -> ScalingWorkload:
    return ScalingWorkload(
        name="span_log_extra",
        area="telemetry",
        make_work=make_span_log_extra,
        description="trace_id/span_id hex fields stamped on a log record in a span",
        covers=("hyperdjango/telemetry/context.py",),
    )


# ── Metric writes ────────────────────────────────────────────────────────────
#
# A request bumps several module-level metrics — the HTTP counter vector and
# duration histogram, a cache operation counter per hit, the DB query counter —
# and each is one native write on a metric every worker shares. The subject is
# the shared metric, so the metric instances are module-level singletons the
# way the platform's are; the label tuples are pinned constants, the way a call
# site writes them.
#
# The enabled rows switch telemetry on for their measurement only (setup /
# teardown), restoring whatever the process had: the facade's `_enabled` check
# is part of every row, and the disabled row is the cost an application that
# never opted in pays.

_METRIC_COUNTER = metrics.Counter(
    "bench_scaling_metric_counter_total", "scaling workload subject"
)
_METRIC_COUNTER_VEC = metrics.CounterVec(
    "bench_scaling_metric_vec_total",
    "scaling workload subject",
    label_names=("backend", "op"),
)
_METRIC_GAUGE = metrics.Gauge("bench_scaling_metric_gauge", "scaling workload subject")
_METRIC_HISTOGRAM = metrics.Histogram(
    "bench_scaling_metric_seconds", "scaling workload subject"
)
_METRIC_HISTOGRAM_VEC = metrics.HistogramVec(
    "bench_scaling_metric_vec_seconds",
    "scaling workload subject",
    label_names=("method",),
)
_METRIC_LABELS = immortal(("locmem", "get"))
_METRIC_METHOD = immortal(("GET",))


@dataclass(slots=True)
class _TelemetrySwitch:
    """Telemetry on for one measurement, then back to what the process had."""

    prior: bool = False

    def on(self) -> None:
        self.prior = metrics.is_enabled()
        metrics.enable()

    def restore(self) -> None:
        if not self.prior:
            metrics.disable()


_SWITCH = _TelemetrySwitch()


def _warm_series() -> None:
    _SWITCH.on()
    _METRIC_COUNTER_VEC.inc_tuple(_METRIC_LABELS)
    _METRIC_HISTOGRAM_VEC.observe_tuple(_METRIC_METHOD, 0.003)


def make_metric_counter_inc(_index: int) -> Callable[[int], None]:
    subject = _METRIC_COUNTER

    def work(_i: int) -> None:
        subject.inc()

    return work


def make_metric_counter_vec_inc_tuple(_index: int) -> Callable[[int], None]:
    subject = _METRIC_COUNTER_VEC
    labels = _METRIC_LABELS

    def work(_i: int) -> None:
        subject.inc_tuple(labels)

    return work


def make_metric_gauge_set(index: int) -> Callable[[int], None]:
    subject = _METRIC_GAUGE
    value = index + 1

    def work(_i: int) -> None:
        subject.set(value)

    return work


def make_metric_histogram_observe(_index: int) -> Callable[[int], None]:
    subject = _METRIC_HISTOGRAM

    def work(_i: int) -> None:
        subject.observe(0.003)

    return work


def make_metric_histogram_vec_observe(_index: int) -> Callable[[int], None]:
    subject = _METRIC_HISTOGRAM_VEC
    labels = _METRIC_METHOD

    def work(_i: int) -> None:
        subject.observe_tuple(labels, 0.003)

    return work


@register
def _metric_counter_inc() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_counter_inc",
        area="telemetry",
        make_work=make_metric_counter_inc,
        description="Counter.inc() on one shared module-level counter, telemetry on",
        covers=("hyperdjango/telemetry/metrics.py", "zig/src/metrics_py.zig"),
        setup=_SWITCH.on,
        teardown=_SWITCH.restore,
    )


@register
def _metric_counter_vec_inc_tuple() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_counter_vec_inc_tuple",
        area="telemetry",
        make_work=make_metric_counter_vec_inc_tuple,
        description="CounterVec.inc_tuple() on an existing label set, telemetry on",
        covers=("hyperdjango/telemetry/metrics.py", "zig/src/metrics_py.zig"),
        setup=_warm_series,
        teardown=_SWITCH.restore,
    )


@register
def _metric_counter_vec_inc_disabled() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_counter_vec_inc_disabled",
        area="telemetry",
        make_work=make_metric_counter_vec_inc_tuple,
        description="CounterVec.inc_tuple() with telemetry off: the enabled check alone",
        covers=("hyperdjango/telemetry/metrics.py",),
    )


@register
def _metric_gauge_set() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_gauge_set",
        area="telemetry",
        make_work=make_metric_gauge_set,
        description="Gauge.set() from every thread on one gauge, telemetry on",
        covers=("hyperdjango/telemetry/metrics.py", "zig/src/metrics_py.zig"),
        setup=_SWITCH.on,
        teardown=_SWITCH.restore,
        reference=(
            "a gauge is one cell by contract (last writer wins, which per-thread "
            "shards cannot keep) and no request path writes one: samplers publish "
            "gauges once per drain tick; kept to show what a per-request gauge "
            "write would cost"
        ),
    )


@register
def _metric_histogram_observe() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_histogram_observe",
        area="telemetry",
        make_work=make_metric_histogram_observe,
        description="Histogram.observe() on one shared histogram, telemetry on",
        covers=("hyperdjango/telemetry/metrics.py", "zig/src/metrics_py.zig"),
        setup=_SWITCH.on,
        teardown=_SWITCH.restore,
    )


@register
def _metric_histogram_vec_observe() -> ScalingWorkload:
    return ScalingWorkload(
        name="metric_histogram_vec_observe",
        area="telemetry",
        make_work=make_metric_histogram_vec_observe,
        description="HistogramVec.observe_tuple() on an existing label set, telemetry on",
        covers=("hyperdjango/telemetry/metrics.py", "zig/src/metrics_py.zig"),
        setup=_warm_series,
        teardown=_SWITCH.restore,
    )


# ── The statement-kind label a query's duration is filed under ───────────────
#
# With telemetry on, every query's duration is observed under the kind of its
# statement (`select`, `insert`, ...), read from the statement's first keyword
# and memoised on the statement text in a bounded map. The ORM issues a small,
# repeating set of compiled statements, so the steady state is a hit; raw SQL
# built per call is the miss-and-evict shape.

#: The repeating statements an ORM-backed request issues.
_QUERY_KIND_STATEMENTS = (
    "SELECT id, title, author_id FROM books WHERE id = $1",
    "SELECT COUNT(*) FROM books WHERE published",
    "INSERT INTO books (title, author_id) VALUES ($1, $2) RETURNING id",
    "UPDATE books SET title = $1 WHERE id = $2",
    "DELETE FROM books WHERE id = $1",
    "\n    SELECT b.id, a.name\n    FROM books b JOIN authors a ON a.id = b.author_id",
    "BEGIN",
    "COMMIT",
)


def make_db_query_kind_labels(_index: int) -> Callable[[int], None]:
    """The label tuple for a statement already seen, as a steady-state query
    reads it. The statements are this thread's own copies; the memo is the
    platform's."""
    labels = _query_kind_labels
    statements = tuple(own_str(sql) for sql in _QUERY_KIND_STATEMENTS)
    count = len(statements)

    def work(i: int) -> None:
        labels(statements[i % count])

    return work


def make_db_query_kind_labels_raw(index: int) -> Callable[[int], None]:
    """The label tuple for raw SQL built per call: every statement new, so
    every call classifies, stores and evicts."""
    labels = _query_kind_labels
    prefix = own_str(f"SELECT {index} AS thread, ")

    def work(i: int) -> None:
        labels(f"{prefix}{i} AS n")

    return work


@register
def _db_query_kind_labels() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_query_kind_labels",
        area="telemetry",
        make_work=make_db_query_kind_labels,
        description="a repeating statement's kind label, out of the bounded memo",
        covers=("hyperdjango/database.py",),
    )


@register
def _db_query_kind_labels_raw() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_query_kind_labels_raw",
        area="telemetry",
        make_work=make_db_query_kind_labels_raw,
        description="a never-seen statement's kind label: classify, store, evict",
        covers=("hyperdjango/database.py",),
    )
