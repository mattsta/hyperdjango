"""Deterministic waiting and tamper helpers for timing-sensitive tests.

These replace ad-hoc versions that caused real CI flakes: a fixed ``sleep``
before asserting a converged metric (raced under CPU starvation), and an
"append X" token tamper that was a no-op whenever the token already ended in
``X`` — a ~1-in-62 false pass. The helpers here are convergence-based and
never no-op.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
from collections.abc import Awaitable, Callable

from hyperdjango.digits import ascii_digits

from .dbsetup import file_budget_seconds

_DEFAULT_INTERVAL_S = 0.01

# ── Waiting on another thread's Event ────────────────────────────────────────
# `event.wait(timeout=15)` followed by `raise` is the same defect as a fixed
# sleep before an assertion: 15 seconds is a claim about how fast the machine
# is, and inside a parallel suite it is regularly wrong. The wait below ends
# for a REASON instead — the event fired, or the thread that would have fired
# it is gone — and only falls back to a ceiling for a genuine hang. That
# ceiling is derived from the budget the runner published for the calling file,
# so it is always smaller than the runner's own timeout (our named error
# reaches the reader first) and always larger on a machine given more room.

#: Share of the calling file's budget a single event wait may consume. Small:
#: waiting on one thread to reach a checkpoint is a fraction of a file's work,
#: and the remainder still has to fund everything after it.
EVENT_BUDGET_SHARE = 0.25
#: Upper bound on any one event wait. Past this, a thread that has not reached
#: its checkpoint is wedged, not slow, and waiting longer only delays the
#: report.
MAX_EVENT_WAIT_S = 120.0
#: Poll granularity. Fine enough that a fast event costs nothing, coarse
#: enough that the loop is free.
EVENT_POLL_INTERVAL_S = 0.05


class EventNeverSignalled(AssertionError):
    """A thread never reached the checkpoint another thread was waiting for."""


def event_wait_ceiling(share: float = EVENT_BUDGET_SHARE) -> float:
    """The ceiling :func:`await_event` uses, derived from the file's budget."""
    return min(file_budget_seconds() * share, MAX_EVENT_WAIT_S)


def await_event(
    event: threading.Event,
    desc: str,
    *,
    producer: threading.Thread | None = None,
    share: float = EVENT_BUDGET_SHARE,
    interval_s: float = EVENT_POLL_INTERVAL_S,
) -> None:
    """Wait for ``event``, converging on an answer rather than on a clock.

    Returns as soon as the event is set. Raises :class:`EventNeverSignalled`
    when the answer is definitively NO — ``producer`` has exited without
    setting it, so no amount of further waiting can change the outcome — and
    names the checkpoint, the elapsed time and the machine's load average so
    the reader can tell a wedge from a starvation.

    ``producer`` must set ``event`` on EVERY exit path (including its own
    failure handling) for the early answer to be correct; that is the
    discipline this helper is meant to enforce on the threads tests spawn.
    Without a ``producer`` the wait still converges, just only via the ceiling.
    """
    start = time.monotonic()
    ceiling = event_wait_ceiling(share)
    while True:
        if event.wait(interval_s):
            return
        if producer is not None and not producer.is_alive():
            # The thread is gone. It either set the event on its way out (the
            # branch above would have caught that on the next poll, so re-check
            # once to close the race) or it never will.
            if event.is_set():
                return
            raise EventNeverSignalled(
                f"{desc}: the thread that would have signalled it exited "
                f"without doing so, after {time.monotonic() - start:.2f}s"
            )
        elapsed = time.monotonic() - start
        if elapsed >= ceiling:
            load = ", ".join(f"{v:.2f}" for v in os.getloadavg())
            alive = "" if producer is None else " (its thread is still running)"
            raise EventNeverSignalled(
                f"{desc}: not signalled within {elapsed:.1f}s{alive}. "
                f"Ceiling {ceiling:.1f}s, derived from this file's "
                f"{file_budget_seconds():.0f}s budget; load average {load}"
            )


# tamper cycles the last character to its neighbour within its own alphabet
# class; a class's final character wraps to the first so the result stays in
# class yet always differs from the input.
_STEP = 1
_DIGIT_LO, _DIGIT_HI = "0", "9"
_LOWER_LO, _LOWER_HI = "a", "z"
_UPPER_LO, _UPPER_HI = "A", "Z"
_SYMBOL_A, _SYMBOL_B = ".", "_"
_EMPTY_REPLACEMENT = "x"


def wait_until(
    pred: Callable[[], object],
    timeout_s: float,
    interval_s: float = _DEFAULT_INTERVAL_S,
    desc: str = "",
) -> None:
    """Block until ``pred()`` is truthy, polling every ``interval_s`` seconds.

    Raises :class:`TimeoutError` mentioning ``desc`` and the elapsed time once
    ``timeout_s`` passes without ``pred`` becoming truthy.
    """
    start = time.monotonic()
    deadline = start + timeout_s
    while True:
        if pred():
            return
        now = time.monotonic()
        if now >= deadline:
            label = f" [{desc}]" if desc else ""
            raise TimeoutError(f"wait_until{label} timed out after {now - start:.3f}s")
        time.sleep(interval_s)


async def await_until(
    pred: Callable[[], object | Awaitable[object]],
    timeout_s: float,
    interval_s: float = _DEFAULT_INTERVAL_S,
    desc: str = "",
) -> None:
    """Async twin of :func:`wait_until`, sleeping with :func:`asyncio.sleep`.

    ``pred`` may be synchronous or return an awaitable; an awaitable result is
    awaited each poll. Raises :class:`TimeoutError` mentioning ``desc`` and the
    elapsed time on expiry.
    """
    start = time.monotonic()
    deadline = start + timeout_s
    while True:
        result = pred()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        now = time.monotonic()
        if now >= deadline:
            label = f" [{desc}]" if desc else ""
            raise TimeoutError(f"await_until{label} timed out after {now - start:.3f}s")
        await asyncio.sleep(interval_s)


def tamper(token: str) -> str:
    """Return a string that is ALWAYS different from ``token``.

    The last character is cycled to its neighbour within its own alphabet class
    (digit, lowercase, uppercase, or symbol), wrapping the class's final
    character back to the first. The class is preserved so a tampered signed
    token stays structurally valid (e.g. still base62) while its decoded bytes
    differ — the exact property a rejection test needs. An empty input yields a
    fixed non-empty result.
    """
    if not token:
        return _EMPTY_REPLACEMENT
    last = token[-1]
    if ascii_digits(last):
        repl = _DIGIT_LO if last == _DIGIT_HI else chr(ord(last) + _STEP)
    elif last.islower():
        repl = _LOWER_LO if last == _LOWER_HI else chr(ord(last) + _STEP)
    elif last.isupper():
        repl = _UPPER_LO if last == _UPPER_HI else chr(ord(last) + _STEP)
    else:
        repl = _SYMBOL_B if last == _SYMBOL_A else _SYMBOL_A
    return token[:-1] + repl
