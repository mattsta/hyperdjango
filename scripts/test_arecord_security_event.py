# hyper-test: unit
"""``arecord_security_event`` awaits a security event's row, and never raises.

What was wrong. A coroutine recording a non-authentication security event had
two choices: the synchronous ``record_security_event``, which schedules the
write as a task and returns before it lands (a background job that exits right
after loses the row), or ``get_security_log().log(...)`` directly — what
hypernews's voting-ring scan did — which lets a failed INSERT raise into the
job and stop it at the first pair. The authentication half already had the
awaited form (``arecord_auth_event``); the rest did not.

What this proves. ``arecord_security_event`` writes the event's row through
the installed ``SecurityLog`` before it returns, with the event, user, address
and detail the caller gave (from the request when one is passed); with no log
installed it does nothing; a log whose write fails is warned about and the
call returns normally, so a scan goes on to its next event; and the
authentication counter does not move for a non-authentication event.
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango.logging import logger
from hyperdjango.request import Request
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    _auth_events_total,
    arecord_security_event,
    set_security_log,
)
from hyperdjango.telemetry import metrics
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class Written:
    event: str
    user_id: int | None
    ip: str | None
    path: str | None
    detail: str | None


@dataclass(slots=True)
class Rows:
    written: list[Written] = field(default_factory=list)
    fail: bool = False


class RecordingLog(SecurityLog):
    """A SecurityLog whose write lands in memory (or fails on demand)."""

    def __init__(self, rows: Rows):
        SecurityLog.__init__(self, None)
        self.rows = rows

    async def _write_rows(self, rows):
        if self.rows.fail:
            raise ConnectionError("database unreachable")
        for event, user_id, ip, _agent, path, detail in rows:
            self.rows.written.append(Written(event, user_id, ip, path, detail))


async def run() -> None:
    rows = Rows()
    set_security_log(None)
    await arecord_security_event(SecurityEvent.SUSPICIOUS_INPUT, detail="no log")
    check("with no log installed nothing is written", rows.written == [])

    set_security_log(RecordingLog(rows))
    try:
        await arecord_security_event(
            SecurityEvent.SUSPICIOUS_INPUT,
            user_id=7,
            ip="203.0.113.9",
            detail="voting ring 7<->8",
        )
        check(
            "the row is written before the call returns",
            rows.written
            == [
                Written("suspicious_input", 7, "203.0.113.9", None, "voting ring 7<->8")
            ],
            rows.written,
        )

        request = Request(method="GET", path="/f/python", headers={})
        await arecord_security_event(
            SecurityEvent.SUSPICIOUS_INPUT, request, detail="from a request"
        )
        check(
            "a request's path is recorded with the event",
            rows.written[-1].path == "/f/python"
            and rows.written[-1].detail == "from a request",
            rows.written[-1],
        )

        warnings: list[str] = []
        sink = logger.add(
            lambda record, message: warnings.append(record["message"]),
            level="WARNING",
            colorize=False,
        )
        rows.fail = True
        try:
            await arecord_security_event(
                SecurityEvent.SUSPICIOUS_INPUT, detail="lost to an outage"
            )
            raised = ""
        # blind-except: the contract under test is that nothing is raised; any exception is the failure
        except Exception as exc:
            raised = repr(exc)
        finally:
            # Records reach sinks through the logger's background writer;
            # complete() waits until every one queued so far has been written.
            logger.complete()
            logger.remove(sink)
            rows.fail = False
        check("a failed write is not raised into the caller", raised == "", raised)
        check(
            "a failed write is warned about",
            any("SecurityLog write failed" in m for m in warnings),
            warnings,
        )
    finally:
        set_security_log(None)


def main() -> int:
    was = metrics.is_enabled()
    metrics.enable()
    try:
        before = _auth_events_total.value(("suspicious_input",))
        asyncio.run(run())
        after = _auth_events_total.value(("suspicious_input",))
    finally:
        if not was:
            metrics.disable()
    check(
        "the authentication counter does not move",
        after == before,
        (before, after),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
