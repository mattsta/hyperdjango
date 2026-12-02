"""
Span context propagation via `contextvars.ContextVar` (v0.15.0+).

The active `SpanContext` is stored in a `ContextVar` so it
propagates automatically across `await` boundaries in async
handlers and across child tasks spawned via `asyncio.gather`.
Free-threading safe because each thread has its own context stack.

Usage (rarely called directly — `Tracer.start_span()` is the
canonical entry point; context is what `Span.current()` reads):

    from hyperdjango.telemetry.context import SpanContext, current, set, reset

    ctx = SpanContext(trace_id_high=..., trace_id_low=..., span_id=..., sampled=True)
    token = set(ctx)
    try:
        ...  # child spans inherit
    finally:
        reset(token)
"""

from contextvars import ContextVar, Token
from dataclasses import dataclass

from hyperdjango.immortal import immortal, object_setattr, pin_class


@dataclass(frozen=True, slots=True, init=False)
class SpanContext:
    """Immutable active-span identity for contextvar propagation.

    The constructor is written out because a FROZEN dataclass cannot assign to
    itself: the generated one reaches ``object.__setattr__`` through a closure
    cell, once PER FIELD, and that cell is one object every thread that builds
    a span context shares. Written against a pinned module-level binding of the
    same function, a six-field frozen class measures 10.2 M/s and 15.86x across
    twenty-four threads against 3.5 M/s and 4.20x generated (the
    ``written_frozen`` and ``generated_frozen`` arms of
    ``scripts/bench_dataclass_init_shape_scaling.py``). Frozen is KEPT — this
    identity is read from other threads and copied into log records, and
    immutability is what makes that safe.

    Fields match the W3C trace-context model:

        trace_id_high / trace_id_low:   the 128-bit trace ID, split so
                                        we can pass it as two u64s to
                                        the Zig FFI without needing a
                                        u128 dance at the C boundary
        span_id:                        64-bit span handle from the
                                        native ring (or 0 for
                                        unsampled/sentinel spans)
        parent_id:                      parent span handle (for child
                                        linkage) — 0 for root spans
        sampled:                        head-based sampling decision;
                                        children inherit so all spans
                                        in a trace have consistent
                                        sampling
    """

    trace_id_high: int
    trace_id_low: int
    span_id: int
    parent_id: int
    sampled: bool

    def __init__(
        self,
        trace_id_high: int,
        trace_id_low: int,
        span_id: int,
        parent_id: int,
        sampled: bool,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, all required, written through the pinned
        ``object.__setattr__`` because the class is frozen.
        """
        object_setattr(self, "trace_id_high", trace_id_high)
        object_setattr(self, "trace_id_low", trace_id_low)
        object_setattr(self, "span_id", span_id)
        object_setattr(self, "parent_id", parent_id)
        object_setattr(self, "sampled", sampled)

    @property
    def is_valid(self) -> bool:
        """True if this context carries a real span (non-sentinel)."""
        return self.span_id != 0

    @property
    def trace_id_hex(self) -> str:
        """Lowercase 32-char hex of the full 128-bit trace ID.

        Matches the W3C trace-context wire format used by every major
        OpenTelemetry collector. Use this when correlating logs +
        spans across services.
        """
        # Each id is 64 bits: eight big-endian bytes are its 16 zero-padded
        # hex digits, with no format spec (hyperdjango.padded).
        return (
            self.trace_id_high.to_bytes(8).hex() + self.trace_id_low.to_bytes(8).hex()
        )

    @property
    def span_id_hex(self) -> str:
        """Lowercase 16-char hex of the 64-bit span ID."""
        return self.span_id.to_bytes(8).hex()

    def to_log_extra(self) -> dict[str, str]:
        """Return a dict suitable for `logger.bind(**ctx.to_log_extra())`.

        Produces the three fields the JSON sink promotes to top-level
        for trace correlation:

            {"trace_id": "<hex>", "span_id": "<hex>", "trace_flags": "01"|"00"}

        These match the W3C/OTel field names so log aggregators
        can join logs and traces by trace_id without any extra
        mapping configuration.
        """
        return {
            "trace_id": self.trace_id_hex,
            "span_id": self.span_id_hex,
            "trace_flags": "01" if self.sampled else "00",
        }


# The span the calling request is inside. Default `None` means "no active
# span". A ContextVar because the state belongs to the REQUEST: it has to
# survive an await and it must not leak between two requests sharing a thread.
#
# PINNED. `current()` is ambient — the log-correlation patcher asks it per
# record, `note_active_tenant` asks it per request, the database layer asks it
# per query — so every call loads this module-level name, and an unpinned name
# costs a reference count every serving thread contends for. Pinning takes that
# cost off the read permanently for one call at import; the ContextVar itself
# lives for the process, which is what makes it eligible.
_current_span: ContextVar[SpanContext | None] = immortal(
    ContextVar(
        "hyper_telemetry_span",
        default=None,
    )
)


def current() -> SpanContext | None:
    """Return the active span context for the current task/thread.

    Returns None if no span has been started in this context yet —
    meaning we're outside any traced handler. Hot-path callers (e.g.
    `record_query` in the DB layer) should check for None before
    dereferencing.
    """
    return _current_span.get()


def set(ctx: SpanContext) -> Token:
    """Install `ctx` as the active span context.

    Returns a `Token` that MUST be passed to `reset(token)` on the
    same task/thread to restore the previous context. Use
    `contextmanager`-style try/finally or — preferred —
    `Tracer.start_span()` which handles this automatically.
    """
    return _current_span.set(ctx)


def reset(token: Token) -> None:
    """Restore the previous span context. Pairs with `set()`."""
    _current_span.reset(token)


# A SpanContext is built once per sampled span and read ambiently through the
# ContextVar by anything that wants the active trace — and it is type-tested on
# the way out of the variable. Pinning the class puts its MRO and the constants
# its body declares beyond reference counting for the life of the process.
pin_class(SpanContext)
