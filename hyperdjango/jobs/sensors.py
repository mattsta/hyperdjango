"""Sensors: jobs that wait for an external condition, holding no worker.

A sensor checks something outside the job engine -- a file landed, a partner's
API answers, a table has today's rows -- every ``poke_interval_seconds``, up to
its ``timeout_seconds``, and finishes the moment the check says yes::

    from hyperdjango.jobs import Sensor, SensorResult, SensorTimeout, job

    @job(name="file_landed")
    class FileLanded(Sensor):
        poke_interval_seconds = 300
        timeout_seconds = 6 * 3600
        on_timeout = SensorTimeout.SKIP

        async def poke(self, path: str) -> bool | SensorResult:
            size = await storage.size(path)        # None while absent
            return SensorResult(done=size is not None, value=size)

A sensor's arguments are its ``poke``'s (an enqueue, a DAG node's kwargs and a
bound upstream result are checked and typed against them), and it is a DAG node
like any job: ``FileLanded.node(path=...) >> load.node()``.

BETWEEN POKES IT HOLDS NOTHING. Each poke is a DXE step (visible in ``hyper
jobs jobs steps``: ``sensor.poke`` with what it answered), and the wait after
it is a durable ``sleep`` -- the job leaves its attempt, queued for the next
poke's instant, and a worker claims it again then. A sensor that waits a week
for a file costs a worker for the length of each poke and nothing in between.

THE TIMEOUT is ``timeout_seconds`` from the FIRST poke, recorded as a step
(``sensor.start``), so it survives retries, restarts and the sleeps between
pokes; each poke decides -- with the database clock, inside its step, so a
replay decides the same -- whether the condition held, whether the timeout
passed, and how long to sleep (never past the timeout). When it passes, the
sensor ends as its class's ``on_timeout`` says (:class:`SensorTimeout`):
``fail`` dead-letters it once, naming the timeout (no retry -- another attempt
would only wait again); ``skip`` ends it 'skipped', and a DAG node's downstream
follows its trigger rules as for any skip. ``timeout_seconds`` is also each
attempt's execution deadline (one poke never runs longer than the whole wait).

A poke that RAISES is a step failure like any other: the sensor's retry budget
applies, and the next attempt fast-forwards to the poke that failed. The
condition held is the job's result: the poke's ``SensorResult.value`` (None for
a bare ``True``), stored and handed to the node's downstream.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from hyperdjango.types import JSONValue

from . import dxe
from .db import SensorTimeout
from .enqueue_rules import WORKER_TIMEOUT
from .pj import STMTS, Job

#: A sensor's default timeout: a week (``Sensor.timeout_seconds``).
DEFAULT_SENSOR_TIMEOUT_SECONDS: Final = 7 * 24 * 3600


@dataclass(frozen=True, slots=True)
class SensorResult:
    """What one poke found: whether the condition holds (``done``), and the
    value the sensor finishes with when it does (its stored result)."""

    done: bool
    value: JSONValue = None


class Sensor(Job):
    """A job that pokes an external condition until it holds or its timeout
    passes. Subclasses implement :meth:`poke`; see the module docstring."""

    #: Seconds between pokes (the job holds no worker in between). Above 0.
    poke_interval_seconds: ClassVar[float] = 60.0
    #: Seconds from the first poke within which the condition must hold --
    #: and each attempt's execution deadline. A number above 0 (fractional
    #: seconds, as for any job's ``timeout_seconds``); never None.
    timeout_seconds: ClassVar[float] = DEFAULT_SENSOR_TIMEOUT_SECONDS
    #: What the sensor does when its timeout passes (:class:`SensorTimeout`).
    on_timeout: ClassVar[SensorTimeout] = SensorTimeout.FAIL

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        interval = cls.poke_interval_seconds
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int | float)
            or not math.isfinite(interval)
            or not interval > 0
        ):
            raise ValueError(
                f"{cls.__qualname__}.poke_interval_seconds is a number above 0, "
                f"got {interval!r}"
            )
        # Job.__init_subclass__ has held a number to the deadline check
        # (enqueue_rules.check_timeout_seconds); a sensor's timeout is also
        # its whole wait, so it must be a number.
        if cls.timeout_seconds is None or cls.timeout_seconds is WORKER_TIMEOUT:
            raise ValueError(
                f"{cls.__qualname__}.timeout_seconds is a sensor's whole wait, a "
                f"number of seconds above 0, got {cls.timeout_seconds!r}"
            )
        SensorTimeout(cls.on_timeout)

    @classmethod
    def typed_task(cls) -> Callable[..., object]:
        """A sensor's arguments are its :meth:`poke`'s."""
        return cls.poke

    def poke(
        self, **kwargs: Any
    ) -> bool | SensorResult | Awaitable[bool | SensorResult]:
        """Check the condition once: True (or ``SensorResult(done=True,
        value=...)``) when it holds, False (``done=False``) when not yet. May
        be ``async``. Runs as a DXE step, so what it answered is recorded."""
        raise NotImplementedError(f"{type(self).__qualname__} must implement poke()")

    async def _poke_once(
        self, kwargs: dict[str, JSONValue], deadline_iso: str
    ) -> dict[str, JSONValue]:
        """One poke, and the decision after it: ``done`` with its value, or
        ``timed_out``, or the seconds to sleep before the next poke (never past
        the deadline) -- decided here, with the database clock, so a replay of
        the step decides the same."""
        answered = self.poke(**kwargs)
        if isinstance(answered, Awaitable):
            answered = await answered
        if isinstance(answered, bool):
            result = SensorResult(done=answered)
        elif isinstance(answered, SensorResult):
            result = answered
        else:
            raise TypeError(
                f"{type(self).__qualname__}.poke() answers a bool or a "
                f"SensorResult, got {answered!r}"
            )
        if result.done:
            return {"done": True, "value": result.value, "sleep_seconds": None}
        now: datetime.datetime = await self.s._db().query_val(STMTS["now"])
        remaining = (
            datetime.datetime.fromisoformat(deadline_iso) - now
        ).total_seconds()
        if remaining <= 0:
            return {"done": False, "value": None, "sleep_seconds": None}
        return {
            "done": False,
            "value": None,
            "sleep_seconds": min(float(self.poke_interval_seconds), remaining),
        }

    async def _started(self) -> str:
        """The first poke's instant on the database clock, plus the timeout:
        the sensor's deadline."""
        now: datetime.datetime = await self.s._db().query_val(STMTS["now"])
        return (now + datetime.timedelta(seconds=self.timeout_seconds)).isoformat()

    async def task(self, **kwargs: JSONValue) -> JSONValue:
        """Poke until the condition holds (the job's result is its value) or
        the timeout passes (``dxe.SensorTimedOut``, which the worker ends as
        ``on_timeout`` says), sleeping durably between pokes."""
        deadline_iso: str = await self.step("sensor.start", self._started)
        while True:
            outcome: dict[str, JSONValue] = await self.step(
                "sensor.poke", self._poke_once, dict(kwargs), deadline_iso
            )
            if outcome["done"] is True:
                return outcome["value"]
            sleep_seconds = outcome["sleep_seconds"]
            if not isinstance(sleep_seconds, int | float):
                raise dxe.SensorTimedOut(
                    type(self).__qualname__,
                    float(self.timeout_seconds),
                    skip=SensorTimeout(self.on_timeout) is SensorTimeout.SKIP,
                )
            await self.sleep(float(sleep_seconds))


__all__ = [
    "DEFAULT_SENSOR_TIMEOUT_SECONDS",
    "Sensor",
    "SensorResult",
    "SensorTimeout",
]
