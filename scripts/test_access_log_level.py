#!/usr/bin/env python3
# hyper-test: unit
"""``AccessLogMiddleware(level=)`` decides the level of the access line.

What was wrong. The constructor stored ``level`` on the instance and nothing
ever read it: every request's line went out through ``log.info`` whatever was
passed, and the class docstring advertised ``level="WARNING"`` as "Only log
slow/error", which no code implemented. A deployment that asked for its access
lines at DEBUG got them at INFO, and a 500 was logged at the same level as a
200, so a sink filtering on level could not separate failures from traffic. A
misspelled level was accepted silently.

What the fix is. ``level`` is the level a request's line is emitted at. A
request that ended in a server error — a 5xx status, or a result that was not a
``Response`` so no status could be read (logged as -1) — is emitted at ERROR,
or at ``level`` when that is higher. Both are resolved to (name, number) once
at construction, a level the logger does not define is refused there, and the
line goes through ``_log`` with the call site kept as the middleware's own.

What this proves. The line's level follows ``level`` for successful and client
error responses, rises to ERROR for a 5xx and for an unreadable status, is
never lowered below a ``level`` above ERROR, accepts a level number, refuses an
unknown name at construction, names the middleware as its call site, and lets
a sink's own level keep only the failures.

Measured peak RSS: 69 MB (run JSON peak_rss_mb); a handful of records.
"""

from dataclasses import dataclass, field

from hyperdjango.logging._core import Core
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class _Request:
    request_id: str = "req-1"
    path: str = "/items"
    method: str = "GET"
    client_ip: str = "203.0.113.9"
    user: None = None


@dataclass(slots=True)
class _Records:
    records: list[LogRecord] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.records.append(record)

    def stop(self) -> None:
        return

    def levels(self) -> list[str]:
        return [record["level"].name for record in self.records]


@dataclass(slots=True)
class _NotAResponse:
    """What a custom exception handler might return instead of a Response."""

    body: bytes = b""


def _logger(sink_level: str = "TRACE") -> tuple[Logger, _Records]:
    log = Logger(_core=Core())
    sink = _Records()
    log.add(sink, level=sink_level, enqueue=False)
    return log, sink


def _serve(middleware: AccessLogMiddleware, result: Response | _NotAResponse) -> None:
    async def call_next(_request: _Request) -> Response | _NotAResponse:
        return result

    coro = middleware(_Request(), call_next)
    try:
        coro.send(None)
    except StopIteration:
        return
    coro.close()
    raise AssertionError("the middleware suspended on a ready response")


def _statuses(*codes: int) -> list[Response]:
    return [Response(body=b"", status=code) for code in codes]


def check_level_sets_the_line_and_server_errors_rise_to_error() -> None:
    for level, want_ok, want_error in (
        ("INFO", "INFO", "ERROR"),
        ("DEBUG", "DEBUG", "ERROR"),
        ("warning", "WARNING", "ERROR"),
        ("CRITICAL", "CRITICAL", "CRITICAL"),
        (5, "TRACE", "ERROR"),
    ):
        log, sink = _logger()
        middleware = AccessLogMiddleware(logger_instance=log, level=level)
        for response in _statuses(200, 302, 404, 500, 503):
            _serve(middleware, response)
        _serve(middleware, _NotAResponse())
        want = [want_ok, want_ok, want_ok, want_error, want_error, want_error]
        check(
            f"level={level!r}: 2xx/3xx/4xx at {want_ok}, 5xx and unknown at "
            f"{want_error}",
            sink.levels() == want,
            f"levels={sink.levels()}",
        )
        check(
            f"level={level!r}: the unreadable status is recorded as -1",
            sink.records[-1]["extra"]["status"] == -1,
            f"status={sink.records[-1]['extra']['status']}",
        )


def check_an_unknown_level_is_refused() -> None:
    log, _sink = _logger()
    refused = False
    try:
        AccessLogMiddleware(logger_instance=log, level="VERBOSE")
    except ValueError as error:
        refused = "VERBOSE" in str(error)
    check("an unknown level name is refused at construction", refused)


def check_the_line_names_the_middleware() -> None:
    log, sink = _logger()
    _serve(AccessLogMiddleware(logger_instance=log), _statuses(200)[0])
    record = sink.records[0]
    check(
        "the record's call site is the middleware, as it was through log.info",
        record["function"] == "__call__" and record["file"].name == "access.py",
        f"function={record['function']} file={record['file'].name}",
    )
    check(
        "the line and its fields are unchanged",
        record["message"].startswith("GET /items 200 ")
        and record["extra"]["status"] == 200,
        f"message={record['message']!r}",
    )


def check_a_sink_level_keeps_only_failures() -> None:
    log, sink = _logger(sink_level="WARNING")
    middleware = AccessLogMiddleware(logger_instance=log, level="DEBUG")
    for response in _statuses(200, 201, 404, 500, 200, 502):
        _serve(middleware, response)
    statuses = [record["extra"]["status"] for record in sink.records]
    check(
        "level=DEBUG with a WARNING sink keeps exactly the server errors",
        statuses == [500, 502],
        f"statuses={statuses}",
    )


def main() -> bool:
    check_level_sets_the_line_and_server_errors_rise_to_error()
    check_an_unknown_level_is_refused()
    check_the_line_names_the_middleware()
    check_a_sink_level_keeps_only_failures()
    return finish()


if __name__ == "__main__":
    run_main(main)
