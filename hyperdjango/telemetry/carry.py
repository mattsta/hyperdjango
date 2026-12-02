"""Trace context across a queue: the work a request enqueues stays its trace.

A job, a deadline or an outbound call is written in one flow and run
later in another — another thread, another process. :func:`carried` is the
active span's context as a W3C ``traceparent`` to store with the row ("" with
no span active, so nothing is stored when telemetry is off or the code ran
outside any trace); :func:`continue_in` installs it as the parent in the
``contextvars.Context`` the row's work runs in, so a span started there is a
child of the span that enqueued it — the sampling decision travels with it
(``ParentBased``). A value that does not parse continues nothing.
"""

import contextvars
from collections.abc import Sequence

from hyperdjango.telemetry.context import current
from hyperdjango.telemetry.context import set as set_current
from hyperdjango.telemetry.w3c import format_traceparent, parse_traceparent

TRACEPARENT_MAX = 64
"""The longest carried value stored (a version-00 traceparent is 55)."""


def carried() -> str:
    """The active span's context as a ``traceparent`` ("" without one)."""
    active = current()
    return "" if active is None else format_traceparent(active)


TRACEPARENT_HEADER = "traceparent"


def with_traceparent(
    headers: Sequence[tuple[str, str]], traceparent: str | None = None
) -> list[tuple[str, str]]:
    """``headers`` with a W3C ``traceparent`` added — ``traceparent`` when
    given (the context a row carried; "" adds none), else the active span's
    (:func:`carried`) — unless the caller set one itself. Every outbound
    request the platform makes goes through this, so the receiver's spans
    join the trace that caused the request."""
    value = carried() if traceparent is None else traceparent
    out = list(headers)
    if not value or len(value) > TRACEPARENT_MAX:
        return out
    if any(name.lower() == TRACEPARENT_HEADER for name, _ in out):
        return out
    out.append((TRACEPARENT_HEADER, value))
    return out


def continue_in(ctx: contextvars.Context, traceparent: str) -> bool:
    """Make ``traceparent`` the parent span of work run in ``ctx``; whether
    one was continued."""
    if not traceparent or len(traceparent) > TRACEPARENT_MAX:
        return False
    parent = parse_traceparent(traceparent)
    if parent is None:
        return False
    ctx.run(set_current, parent)
    return True


__all__ = [
    "TRACEPARENT_HEADER",
    "TRACEPARENT_MAX",
    "carried",
    "continue_in",
    "with_traceparent",
]
