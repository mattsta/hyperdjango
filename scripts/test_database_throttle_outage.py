"""A database throttle's backend outage is counted and logged once; no backend is refused.

# hyper-test: unit

Run: uv run hyper-test database_throttle_outage

What was wrong
--------------
``DatabaseThrottle.allow_request`` had two quiet ways to stop rate limiting:

* With no backend set (``DatabaseThrottle.set_backend`` never called at
  startup) it logged a warning and allowed the request — on EVERY request. The
  limit was off for the life of the process, and the reason was one line in a
  flood of identical lines.
* When the backend raised, it logged a full traceback and allowed the request —
  again on every request. The fail-open is the decided behaviour (a database
  blip must not refuse all traffic), but an outage became a log flood at
  request rate, and nothing counted how many requests went through unlimited.

What this proves
----------------
With no backend, the first request the throttle has to count raises
``ThrottleBackendNotConfigured`` naming the throttle class, instead of being
allowed. With a failing backend every request is still allowed, each one is
counted in ``hyperdjango_throttle_backend_errors_total{throttle}``, and the
logger receives exactly one error record for the outage however many requests
fail; the first successful answer logs exactly one recovery record, and a
second outage logs again. A denial from a healthy backend is still a denial.

Peak RSS: under 60 MB — no database; the backend is a stand-in.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from hyperdjango.logging import logger
from hyperdjango.rest import (
    DatabaseAnonThrottle,
    DatabaseThrottle,
    ThrottleBackendNotConfigured,
)
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

METRIC = "hyperdjango_throttle_backend_errors_total"


@dataclass(slots=True)
class _Request:
    """What a throttle reads off a request."""

    user: None = None
    client_ip: str = "10.1.2.3"
    headers: dict[str, str] = field(default_factory=dict)


class _View:
    throttle_scope = "x"


@dataclass(slots=True)
class _Backend:
    """A stand-in DatabaseRateLimitBackend that fails while ``down`` is set."""

    down: bool = False
    allow: bool = True
    calls: int = 0

    async def check_and_increment(
        self, key: str, max_requests: int, window: int, increment: int = 1
    ) -> tuple[bool, int, int]:
        self.calls += 1
        if self.down:
            raise ConnectionError("Database connection unavailable")
        return self.allow, 0, 30


def _errors_counted() -> float:
    for line in collect_prometheus_text().decode("utf-8").splitlines():
        if line.startswith(f'{METRIC}{{throttle="DatabaseAnonThrottle"}} '):
            return float(line.rpartition(" ")[2])
    return 0.0


async def _allow(throttle: DatabaseThrottle) -> bool:
    return await throttle.allow_request(_Request(), _View())


async def run() -> None:
    saved = DatabaseThrottle._db_backend
    records: list[tuple[str, str]] = []

    def sink(record, message) -> None:
        if "throttle backend" in str(message):
            records.append((record["level"].name, str(message)))

    handler = logger.add(sink, level="DEBUG", enqueue=False)
    enable()
    try:
        DatabaseThrottle._db_backend = None
        try:
            await _allow(DatabaseAnonThrottle())
            raised: BaseException | None = None
        except ThrottleBackendNotConfigured as exc:
            raised = exc
        check(
            "a throttle with no backend refuses the request by name",
            raised is not None and "DatabaseAnonThrottle" in str(raised),
            repr(raised),
        )

        backend = _Backend(down=True)
        DatabaseThrottle._db_backend = backend
        before = _errors_counted()
        results = [await _allow(DatabaseAnonThrottle()) for _ in range(5)]
        check(
            "a failing backend still lets every request through",
            all(results),
            repr(results),
        )
        check(
            "each failed check is counted",
            _errors_counted() - before == 5.0,
            f"counted {_errors_counted() - before}",
        )
        logger.complete()
        errors = [r for r in records if r[0] == "ERROR"]
        check(
            "the outage is logged once, not per request",
            len(errors) == 1 and "DatabaseAnonThrottle" in errors[0][1],
            repr(records),
        )

        backend.down = False
        for _ in range(3):
            await _allow(DatabaseAnonThrottle())
        logger.complete()
        recoveries = [r for r in records if "answering again" in r[1]]
        check("recovery is logged exactly once", len(recoveries) == 1, repr(records))

        backend.down = True
        await _allow(DatabaseAnonThrottle())
        await _allow(DatabaseAnonThrottle())
        logger.complete()
        errors = [r for r in records if r[0] == "ERROR"]
        check("a second outage logs once more", len(errors) == 2, repr(records))

        backend.down = False
        backend.allow = False
        throttle = DatabaseAnonThrottle()
        denied = not await _allow(throttle)
        check(
            "a healthy backend's denial is still a denial",
            denied and throttle.get_wait() == 30,
            f"denied={denied} wait={throttle.get_wait()}",
        )
    finally:
        DatabaseThrottle._db_backend = saved
        disable()
        logger.remove(handler)


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
