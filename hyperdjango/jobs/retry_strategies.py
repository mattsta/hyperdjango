"""
Retry strategies for the job engine

Provides configurable retry backoff strategies to replace fixed retry intervals.
Supports exponential, linear, fibonacci, fixed, and quadratic strategies.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from hyperdjango.backoff import saturating_power, spread
from hyperdjango.enums import StrEnum


class RetryStrategy(StrEnum):
    """Retry backoff strategies"""

    FIXED = "fixed"  # Constant delay: initial_delay every attempt
    QUADRATIC = "quadratic"  # Steeply growing: initial * attempt^2
    EXPONENTIAL = "exponential"  # Exponential backoff (recommended)
    LINEAR = "linear"  # Linear increase
    FIBONACCI = "fibonacci"  # Fibonacci sequence


#: The longest one retry may wait, in seconds: a year. Every delay a policy
#: names is refused above it at enqueue (:func:`check_retry_policy`), and
#: :func:`calculate_retry_delay` saturates at it whatever a row holds, so the
#: wait it returns always fits a ``timedelta``, ``now() + delay`` and a
#: PostgreSQL interval. A "retry" a year out is a reschedule; past that the
#: arithmetic itself stops being representable (``timedelta`` holds about
#: 2.7 million years, ``datetime`` ends at year 9999).
RETRY_DELAY_CEILING_SECONDS: Final[float] = 365.0 * 86400.0

#: The largest exponential multiplier a policy may name. The calculator
#: saturates whatever it is given, so this is not what keeps it finite: it is
#: the line past which a "backoff" is a typo (``retry_backoff=1e200``), and
#: such a policy is refused by name at enqueue rather than reaching the
#: ceiling on its second retry.
RETRY_BACKOFF_CEILING: Final[float] = 1000.0

#: The largest retry budget a job may name. ``jorb.max_attempts`` and
#: ``error_count`` are INTEGER columns; a budget in the tens of thousands is
#: already "retry forever" spelled as a number, and the bound keeps an
#: accidental ``max_attempts=10**12`` from being written (or failing at the
#: INSERT, far from the call that asked for it).
MAX_ATTEMPTS_CEILING: Final[int] = 100_000


def _saturating_product(initial: float, factor: float, ceiling: float) -> float:
    """``initial * factor``, or ``ceiling`` when that would reach it --
    decided BEFORE multiplying, so no input overflows (``factor`` may be an
    arbitrarily large int, e.g. a Fibonacci number)."""
    if initial <= 0 or factor <= 0:
        return 0.0
    if factor >= ceiling / initial:
        return ceiling
    return initial * factor


def _saturating_fibonacci(initial: float, n: int, ceiling: float) -> float:
    """``initial * F(n)`` (F(1) = F(2) = 1), or ``ceiling`` once that reaches
    it: the sequence is walked only until it does, so the walk is bounded by
    the ceiling (about 60 steps), never by the attempt number."""
    if initial <= 0 or n <= 0:
        return 0.0
    a, b = 0, 1
    for _ in range(n - 1):
        a, b = b, a + b
        if initial * b >= ceiling:
            return ceiling
    return min(initial * b, ceiling)


def calculate_retry_delay(
    error_count: int,
    strategy: str = "exponential",
    initial_delay: float = 1.0,
    max_delay: float = 3600.0,
    multiplier: float = 2.0,
) -> datetime.timedelta:
    """
    Calculate next retry delay based on strategy.

    Args:
        error_count: Number of previous failures (1-based)
        strategy: 'fixed', 'exponential', 'linear', 'fibonacci'
        initial_delay: Starting delay in seconds (fractional: 0.05 is 50 ms)
        max_delay: Maximum delay in seconds
        multiplier: Backoff multiplier (for exponential; a job's
            ``retry_backoff``)

    Returns:
        timedelta for retry delay

    Examples:
        >>> calculate_retry_delay(1, 'exponential')  # 1 second
        >>> calculate_retry_delay(5, 'exponential')  # 16 seconds
        >>> calculate_retry_delay(10, 'exponential')  # 512 seconds (capped at max_delay)

    Exponential (default): 1, 2, 4, 8, 16, 32, 64, 128...
    Linear: 1, 2, 3, 4, 5, 6, 7, 8...
    Fibonacci: 1, 1, 2, 3, 5, 8, 13, 21...
    Fixed: 1, 1, 1, 1, 1... (constant initial_delay)
    Quadratic: 1, 4, 9, 16, 25... (initial * attempt^2)

    SATURATING: the strategy's growth is capped at ``max_delay`` before it is
    formed, and ``max_delay`` (and ``initial_delay``) at
    :data:`RETRY_DELAY_CEILING_SECONDS`, so no attempt number and no row --
    including one written by hand past the enqueue's checks -- makes this
    raise. It runs inside a worker's failure path and the monitor's timeout
    sweep, where an ``OverflowError`` would kill the worker's loop or roll the
    sweep's whole batch back on every cycle.
    """
    # Compared before float(): float() of a huge int raises OverflowError.
    ceiling = (
        RETRY_DELAY_CEILING_SECONDS
        if max_delay >= RETRY_DELAY_CEILING_SECONDS
        else float(max_delay)
    )
    if not ceiling > 0:  # 0, or NaN from a hand-written row
        return datetime.timedelta(0)
    initial = ceiling if initial_delay >= ceiling else float(initial_delay)
    if not initial > 0:
        return datetime.timedelta(0)
    n = max(int(error_count), 0)

    delay: float
    if strategy == "fixed":
        # Constant delay: every attempt waits the same amount
        delay = initial

    elif strategy == "quadratic":
        # Quadratic backoff: initial * attempts^2 (steeper than linear,
        # gentler than exponential at low attempt counts)
        delay = _saturating_product(initial, n * n, ceiling)

    elif strategy == "linear":
        # Linear backoff: initial * attempts
        delay = _saturating_product(initial, n, ceiling)

    elif strategy == "fibonacci":
        # Fibonacci backoff: F(1)=1, F(2)=1, F(3)=2, F(4)=3, F(5)=5...
        delay = _saturating_fibonacci(initial, n, ceiling)

    else:
        # Exponential backoff: initial * (multiplier ^ (attempts - 1)); also
        # what an unknown strategy means
        delay = saturating_power(initial, multiplier, n - 1, ceiling)

    # Spread to prevent a thundering herd (0-10% of delay, max 5 seconds),
    # never shorter than the strategy's delay: the platform's one jitter
    # (hyperdjango.backoff.spread).
    delay = spread(delay, 0.1, at_most=5.0)

    # Cap at max_delay. Deliberately NOT int(): truncating to whole seconds
    # quantizes the jitter away, which is the one thing jitter must not do.
    # A batch failing together at error_count=5 spreads over [16.0, 17.6);
    # truncated, all of it collapses onto 16 or 17 -- two buckets, i.e. the
    # thundering herd the jitter was added to prevent. run_at is
    # TIMESTAMPTZ with microsecond resolution, so there is nothing to round
    # for.
    delay = min(delay, ceiling)

    return datetime.timedelta(seconds=delay)


#: The engine's retry defaults, in ONE place: what a retry option means when
#: nothing names it -- not the job's enqueue (or DAG node, or its DAG's
#: node_defaults), not its class, and (for ``max_attempts``) not the worker's
#: ``--max-attempts``, whose own default is this one. The resolution order is
#: :func:`resolve_retry_columns`'s.
DEFAULT_RETRY_STRATEGY = "exponential"
DEFAULT_MAX_ATTEMPTS = 10
#: Seconds, fractional: the delay columns are DOUBLE PRECISION.
DEFAULT_RETRY_DELAY_SECONDS = 1.0
DEFAULT_MAX_RETRY_DELAY_SECONDS = 3600.0
#: The exponential strategy's multiplier (jorb.retry_backoff): each retry
#: waits twice the one before.
DEFAULT_RETRY_BACKOFF = 2.0

#: The retry options, as ONE set: what an enqueue, a DAG node, a DAG's
#: ``node_defaults`` and a Job class's settings may each name, and the jorb
#: columns a row carries them in (NULL: not named by its enqueue).
RETRY_OPTIONS: Final = (
    "retry_strategy",
    "max_attempts",
    "retry_delay_seconds",
    "max_retry_delay_seconds",
    "retry_backoff",
)

#: Each retry column every strategy reads, and what a row that does not carry
#: it means. (``retry_backoff`` is the exponential strategy's alone:
#: :func:`retry_backoff_of`.)
_RETRY_DEFAULTS: frozendict[str, str | int | float] = frozendict(
    {
        "retry_strategy": DEFAULT_RETRY_STRATEGY,
        "max_attempts": DEFAULT_MAX_ATTEMPTS,
        "retry_delay_seconds": DEFAULT_RETRY_DELAY_SECONDS,
        "max_retry_delay_seconds": DEFAULT_MAX_RETRY_DELAY_SECONDS,
    }
)

#: The strategies a retry policy may name, derived from the enum so a
#: strategy added above is accepted the moment it exists.
_RETRY_STRATEGIES: Final = frozenset(RetryStrategy)


@dataclass(slots=True, init=False)
class RetryPolicy:
    """Retry options as ONE source names them (an enqueue, a node, a DAG's
    node_defaults, a Job class), checked: each None where that source names
    none, so the next one in the resolution order decides
    (:func:`resolve_retry_columns`)."""

    retry_delay_seconds: float | None
    max_retry_delay_seconds: float | None
    retry_backoff: float | None
    retry_strategy: str | None
    max_attempts: int | None

    def __init__(
        self,
        retry_delay_seconds: float | None,
        max_retry_delay_seconds: float | None,
        retry_backoff: float | None,
        retry_strategy: str | None = None,
        max_attempts: int | None = None,
    ) -> None:
        """Written out: one is built for every enqueue, and a generated
        constructor reads closure cells (tests/test_hot_dataclass_shape.py)."""
        self.retry_delay_seconds = retry_delay_seconds
        self.max_retry_delay_seconds = max_retry_delay_seconds
        self.retry_backoff = retry_backoff
        self.retry_strategy = retry_strategy
        self.max_attempts = max_attempts


#: A policy that names nothing: a Job class declaring no retry setting.
NO_RETRY_POLICY: Final = RetryPolicy(None, None, None)


def _checked_seconds(name: str, value: float) -> float:
    # bool is an int, and True seconds is a typo, not a delay.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(
            f"{name} is a number of seconds (int or float), not {type(value).__name__}"
        )
    if isinstance(value, int) and value > RETRY_DELAY_CEILING_SECONDS:
        # compared as an int: float() of a huge int raises OverflowError
        raise ValueError(
            f"{name} must be at most {RETRY_DELAY_CEILING_SECONDS:g} seconds "
            f"(a year), got {value!r}"
        )
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"{name} must be a finite number of seconds >= 0, got {value!r}"
        )
    if seconds > RETRY_DELAY_CEILING_SECONDS:
        raise ValueError(
            f"{name} must be at most {RETRY_DELAY_CEILING_SECONDS:g} seconds "
            f"(a year), got {value!r}"
        )
    return seconds


def check_max_attempts(max_attempts: int) -> int:
    """A retry budget, refused by name when it is no budget: not an int (a
    bool is a typo), below 0, or above :data:`MAX_ATTEMPTS_CEILING`. 0 and 1
    both mean "never retried". Every source of one checks it here
    (:func:`check_retry_policy`), and so does the worker's ``--max-attempts``
    -- what a job nothing else names one for spends -- through its settings."""
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise TypeError(
            f"max_attempts is a whole number of attempts, not "
            f"{type(max_attempts).__name__}"
        )
    if not 0 <= max_attempts <= MAX_ATTEMPTS_CEILING:
        raise ValueError(
            f"max_attempts must be between 0 and {MAX_ATTEMPTS_CEILING}, got "
            f"{max_attempts!r}"
        )
    return max_attempts


def check_retry_strategy(retry_strategy: str) -> str:
    """A strategy's name (a :class:`RetryStrategy` is one), refused by name
    when it names none: :func:`calculate_retry_delay` treats an unknown
    strategy as exponential, so a typo would be accepted and silently produce
    the wrong backoff forever. (The column's CHECK holds every other writer to
    the same values.)"""
    if not isinstance(retry_strategy, str) or retry_strategy not in _RETRY_STRATEGIES:
        raise ValueError(
            f"retry_strategy must be one of {sorted(_RETRY_STRATEGIES)}, got "
            f"{retry_strategy!r} — an unknown strategy would fall back to "
            f"exponential silently"
        )
    return RetryStrategy(retry_strategy).value


def _checked_backoff(retry_backoff: float) -> float:
    if isinstance(retry_backoff, bool) or not isinstance(retry_backoff, int | float):
        raise TypeError(
            f"retry_backoff is a multiplier (int or float), not "
            f"{type(retry_backoff).__name__}"
        )
    if isinstance(retry_backoff, int) and retry_backoff > RETRY_BACKOFF_CEILING:
        # compared as an int: float() of a huge int raises OverflowError
        raise ValueError(
            f"retry_backoff must be at most {RETRY_BACKOFF_CEILING:g}, got "
            f"{retry_backoff!r}"
        )
    backoff = float(retry_backoff)
    if not math.isfinite(backoff) or backoff < 1:
        raise ValueError(
            f"retry_backoff must be a finite multiplier >= 1, got "
            f"{retry_backoff!r}: below 1 each retry would wait less than the "
            f"one before"
        )
    if backoff > RETRY_BACKOFF_CEILING:
        raise ValueError(
            f"retry_backoff must be at most {RETRY_BACKOFF_CEILING:g}, got "
            f"{retry_backoff!r}: each retry would wait over a thousand times "
            f"the one before"
        )
    return backoff


def check_retry_on(
    retry_on: tuple[type[BaseException], ...] | None, what: str
) -> tuple[type[BaseException], ...] | None:
    """``retry_on`` (a Job class's, named ``what``) if it is None -- every
    failure is retried -- or a non-empty tuple of exception classes, the
    failures that are; TypeError naming ``what`` otherwise. An empty tuple
    would retry nothing, which ``max_attempts=1`` already says."""
    if retry_on is None:
        return None
    if (
        not isinstance(retry_on, tuple)
        or not retry_on
        or not all(
            isinstance(kind, type) and issubclass(kind, BaseException)
            for kind in retry_on
        )
    ):
        raise TypeError(
            f"{what} is None (retry every failure) or a non-empty tuple of "
            f"exception classes, got {retry_on!r}"
        )
    return retry_on


def check_retry_policy(
    retry_delay_seconds: float | None = None,
    max_retry_delay_seconds: float | None = None,
    retry_backoff: float | None = None,
    *,
    retry_strategy: str | None = None,
    max_attempts: int | None = None,
) -> RetryPolicy:
    """The retry options one source names (None: it names none), refused by
    name when they are no policy: a delay that is negative, NaN or infinite
    (a retry that would run before the failure, or never) or above
    :data:`RETRY_DELAY_CEILING_SECONDS`; a backoff below 1 (waits that
    shrink), above :data:`RETRY_BACKOFF_CEILING` or not finite; a strategy
    that is not one (:func:`check_retry_strategy`); a budget outside
    :func:`check_max_attempts`. Every source checks through here -- an
    enqueue (``JobClient.build_enqueue_row``), a DAG node and a DAG's
    node_defaults (``dags.check_node_options``), a Job class when it is
    defined -- and the jorb CHECK constraints hold any other writer to the
    same bounds."""
    return RetryPolicy(
        None
        if retry_delay_seconds is None
        else _checked_seconds("retry_delay_seconds", retry_delay_seconds),
        None
        if max_retry_delay_seconds is None
        else _checked_seconds("max_retry_delay_seconds", max_retry_delay_seconds),
        None if retry_backoff is None else _checked_backoff(retry_backoff),
        None if retry_strategy is None else check_retry_strategy(retry_strategy),
        None if max_attempts is None else check_max_attempts(max_attempts),
    )


def resolve_retry_columns(
    job: dict[str, Any], declared: RetryPolicy, max_attempts: int
) -> bool:
    """Fill, in place, each retry column ``job`` (a claimed row) leaves NULL,
    by THE one resolution order every retry option has: the row's own value
    (its enqueue's, or its DAG node's, the node's over its DAG's
    node_defaults) > its job class's declared setting (``declared``,
    :attr:`Job.retry_policy`; :data:`NO_RETRY_POLICY` when the class did not
    load) > the worker's default -- ``max_attempts``, its ``--max-attempts``
    -- else the engine default. Resolved by the WORKER, so it holds however
    the row was written: a typed enqueue, an enqueue by name from a process
    that never imported the class, the scheduler, a DAG run, a batch.

    True when it filled any: the worker then stamps the policy on the row as
    the attempt starts (``pj.STMTS["run-stamp-retry"]``), so the monitor --
    SQL that never sees the class -- retries a timed-out or lost attempt
    under the same policy. A row it has been stamped on fills nothing."""
    filled = False
    if job.get("retry_strategy") is None:
        job["retry_strategy"] = (
            DEFAULT_RETRY_STRATEGY
            if declared.retry_strategy is None
            else declared.retry_strategy
        )
        filled = True
    if job.get("max_attempts") is None:
        job["max_attempts"] = (
            max_attempts if declared.max_attempts is None else declared.max_attempts
        )
        filled = True
    if job.get("retry_delay_seconds") is None:
        job["retry_delay_seconds"] = (
            DEFAULT_RETRY_DELAY_SECONDS
            if declared.retry_delay_seconds is None
            else declared.retry_delay_seconds
        )
        filled = True
    if job.get("max_retry_delay_seconds") is None:
        job["max_retry_delay_seconds"] = (
            DEFAULT_MAX_RETRY_DELAY_SECONDS
            if declared.max_retry_delay_seconds is None
            else declared.max_retry_delay_seconds
        )
        filled = True
    if job.get("retry_backoff") is None:
        job["retry_backoff"] = (
            DEFAULT_RETRY_BACKOFF
            if declared.retry_backoff is None
            else declared.retry_backoff
        )
        filled = True
    return filled


def get_retry_config(job: Mapping[str, Any] | None) -> dict[str, Any]:
    """
    The retry configuration of one job, read from its retry columns.

    Args:
        job: the job's row (``retry_strategy``, ``max_attempts``,
            ``retry_delay_seconds``, ``max_retry_delay_seconds`` -- any other keys
            are ignored), or None

    Returns:
        Dict with retry configuration:
        - retry_strategy: str
        - max_attempts: int
        - retry_delay_seconds: float (seconds)
        - max_retry_delay_seconds: float (seconds)

    A column the row does not carry, or carries as NULL, is the engine
    default. The worker never reads one NULL: it fills each from the job
    class and its own default first (:func:`resolve_retry_columns`) and
    stamps them on the row as the attempt starts, so the monitor reads a
    running row's resolved policy here. A NULL left for this to fill is a
    row written by hand, or a projection that omits the column.
    """
    row = job or {}
    return {
        name: default if row.get(name) is None else row[name]
        for name, default in _RETRY_DEFAULTS.items()
    }


def calculate_retry_from_job(
    job: Mapping[str, Any], error_count: int
) -> datetime.timedelta:
    """
    Calculate retry delay for a job based on its retry columns.

    Args:
        job: Job record from database
        error_count: Number of errors so far

    Returns:
        timedelta for retry delay
    """
    config = get_retry_config(job)

    return calculate_retry_delay(
        error_count,
        strategy=config["retry_strategy"],
        initial_delay=config["retry_delay_seconds"],
        max_delay=config["max_retry_delay_seconds"],
        multiplier=retry_backoff_of(job),
    )


def retry_backoff_of(job: Mapping[str, Any] | None) -> float:
    """The exponential strategy's multiplier for one job: its
    ``retry_backoff`` column, or :data:`DEFAULT_RETRY_BACKOFF` for a row
    that does not carry it (a projection without the column, or None)."""
    backoff = None if job is None else job.get("retry_backoff")
    return DEFAULT_RETRY_BACKOFF if backoff is None else float(backoff)
