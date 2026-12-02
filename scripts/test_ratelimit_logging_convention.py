"""A rate-limit log line carries what it says it carries.

The framework's modules were split across two logging conventions. Most use the
platform logger, which formats with ``str.format`` and brace-style fields.
Eighteen held a stdlib ``logging.getLogger`` and formatted with ``%``. The
stdlib bridge routes the second into the first's sinks, so nothing was invisible
— but the SOURCE still asked every author to know which convention a file used
before writing a line in it, and getting it wrong is silent: a ``%``-style
message emitted through the platform logger prints its placeholders verbatim and
drops every argument. That has already happened here once, to the helper that
reports a failing signal receiver, which logged the literal string
``signal %r receiver %r raised %s``.

``ratelimit.py`` was one of the eighteen. It is on the platform logger now, and
its one message with an argument is brace-style.

This test proves the outcome rather than the import: it drives the limiter into
the denial path with an audit log that raises, and asserts the record the
platform logger emitted contains the failure's own text — not a ``%s``. Reverting
the message to ``%``-style leaves the placeholder in the line and the error
nowhere, and this fails.

``tests/test_platform_logger_only.py`` is the standing gate that keeps a new
stdlib logger, or a new ``%``-style message on the platform logger, out of the
package.

Run: uv run hyper-test ratelimit_logging_convention
"""

# hyper-test: unit

import asyncio
from dataclasses import dataclass, field

from hyperdjango.logging import logger
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.response import Response
from hyperdjango.security import set_security_log
from hyperdjango.testkit import check, finish, run_main

_FAILURE_TEXT = "audit sink is down"


@dataclass
class FakeRequest:
    client_ip: str = "203.0.113.9"
    path: str = "/probe"
    method: str = "GET"
    user: object = None
    api_principal: object = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class RaisingSecurityLog:
    """An audit log whose write fails, which the limiter must survive and report."""

    async def log_from_request(self, event, request, detail: str = "") -> None:
        raise RuntimeError(_FAILURE_TEXT)


async def _call_next(request: FakeRequest) -> Response:
    return Response.json({"ok": True})


async def run_tests() -> None:
    records: list[str] = []
    handler_id = logger.add(
        lambda rec, msg: records.append(str(msg)), level="DEBUG", enqueue=False
    )
    # dynamic-attr: SecurityLog is a concrete class; the limiter only ever calls
    # log_from_request on it, and a real one needs a database connection this
    # unit test has no business opening.
    set_security_log(RaisingSecurityLog())  # type: ignore[arg-type]
    try:
        middleware = RateLimitMiddleware(max_requests=1, window_seconds=60)
        request = FakeRequest()
        first = await middleware(request, _call_next)
        second = await middleware(request, _call_next)

        check("the first request is admitted", first.status == 200, str(first.status))
        check("the second is refused", second.status == 429, str(second.status))

        logger.complete()
        reported = [line for line in records if "SecurityLog.log_from_request" in line]
        check(
            "the failing audit write is reported at all",
            len(reported) == 1,
            f"{len(reported)} matching records of {len(records)}",
        )
        line = reported[0] if reported else ""
        check(
            "and the line names the failure instead of a placeholder",
            _FAILURE_TEXT in line,
            line,
        )
        check(
            "no format placeholder survived into the emitted line",
            "%s" not in line and "{err}" not in line,
            line,
        )
    finally:
        set_security_log(None)
        logger.remove(handler_id)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
