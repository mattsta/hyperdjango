"""Backoff: how long to wait before trying again, written once.

Every retry in the platform -- a deadline's handler, the change feed's head
row, a webhook delivery, the service client's request and its hub
reconnect, a worker's outcome write, a fleet member's restart, the job
engine's retry strategies -- waits a capped exponential of its failure count,
and some of them spread that wait so callers that failed together do not
return together. Eight copies wrote that arithmetic with four exponent clamps
and four jitter shapes; this module is the one arithmetic and the one jitter.

The exponential (:func:`exponential`) saturates: the cap is decided in
logarithms before ``factor ** n`` is formed, so no failure count -- a row
retried for months, a counter that never resets -- overflows a float, and no
caller needs its own exponent clamp.

THE jitter shape is additive, above the nominal (:func:`spread`): a wait of
``seconds`` becomes one in ``[seconds, seconds + min(seconds * fraction,
at_most))``. Chosen over "full" (``[0, n)``) and "equal" (``[n/2, n)``)
jitter because three of its callers wait a FLOOR that must not be undercut:
a server's ``Retry-After`` (the rate-limit client), a job's configured
``retry_delay_seconds`` and a webhook's ``WEBHOOK_RETRY_BASE_SECONDS`` (a
delivery waits at least the nominal delay the operator named). Full or equal
jitter would retry before the wait that was instructed or configured. The
spread is proportional to the wait, so at the cap -- where a herd that
failed together regroups -- it still spreads them (a fixed ``[0, base)``
spread is negligible there); ``at_most`` bounds it for callers whose waits
are long (the job engine spreads by at most 5 s). A caller with nothing to
spread (one supervisor, one drainer, one connection's own write) takes the
exponential alone.

:func:`jitter` is the uniform draw itself, for a pacing that is not a
backoff (a poll interval, a schedule offset).
"""

from __future__ import annotations

import math

# Lazy: the test kit's connect waits import this module on the bootstrap
# spine, which loads before the native extension exists
# (tests/test_no_native_bootstrap.py); the draw needs it only when called.
lazy from hyperdjango.native._crypto import random_unit

__all__ = ["exponential", "jitter", "saturating_power", "spread"]


def saturating_power(
    initial: float, base: float, exponent: int, ceiling: float
) -> float:
    """``initial * base ** exponent``, or ``ceiling`` when that would reach
    it, compared in logarithms so ``base ** exponent`` is never formed when
    it would overflow (``2.0 ** 1024`` raises ``OverflowError``). A base
    that is NaN or not positive (only a row written by hand can hold one) is
    no growth anyone can compute, and waits the ceiling."""
    if initial <= 0:
        return 0.0
    if not base > 0:
        return ceiling
    # Below the ceiling in logarithms means base ** exponent is below
    # ceiling / initial, a finite float: forming it cannot overflow (a large
    # negative exponent underflows to 0.0, which never raises).
    if exponent * math.log(base) >= math.log(ceiling / initial):
        return ceiling
    return initial * base**exponent


def exponential(
    failures: int, *, first: float, cap: float, factor: float = 2.0
) -> float:
    """Seconds to wait after the ``failures``-th failure (1-based): ``first``,
    then ``factor`` times the wait before, at most ``cap``. Saturating, so
    any ``failures`` is safe; ``failures`` below 1 is refused (there is no
    wait before a first failure). A ``first`` or ``cap`` of zero is no
    wait."""
    if failures < 1:
        raise ValueError(f"failures is at least 1, got {failures}")
    if not cap > 0 or not first > 0:
        return 0.0
    if first >= cap:
        return float(cap)
    return saturating_power(float(first), float(factor), failures - 1, float(cap))


def jitter(width: float) -> float:
    """A uniform draw from ``[0, width)``: the platform's one random spread
    (0 for a width that is not positive)."""
    if not width > 0:
        return 0.0
    return width * random_unit()


def spread(seconds: float, fraction: float, *, at_most: float = math.inf) -> float:
    """``seconds``, spread upward: a uniform draw from ``[seconds, seconds +
    min(seconds * fraction, at_most))``. Never shorter than ``seconds`` --
    the wait a caller was told or configured is a floor."""
    if not seconds > 0:
        return 0.0
    return seconds + jitter(min(seconds * fraction, at_most))
