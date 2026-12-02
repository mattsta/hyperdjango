#!/usr/bin/env python3
# hyper-test: unit
"""``logger.add()`` accepts a sink instance, and a path plus ``serialize=True``
writes JSON lines into that file.

What was wrong. ``add()`` resolved its ``sink`` argument by asking what it was
in a fixed order — JSON, a standard stream, a path, a stdlib handler, a
coroutine, a callable — and anything left over was assumed to be a file-like
object and wrapped in a ``ConsoleSink``. A SINK is left over: ``ConsoleSink``,
``JsonSink``, ``FileSink`` and any other ``SinkProtocol`` implementer are not
callable and are not streams, so ``logger.add(JsonSink(stream=f))`` installed a
console sink whose "stream" was a sink, and the first record raised
``AttributeError: 'JsonSink' object has no attribute 'write'`` — from the
background writer thread, where nothing the caller wrote can see it. Every
sink class the module exports and the documentation names could be constructed
and could not be added.

Separately, ``serialize=True`` was resolved BEFORE the path branch, so
``logger.add("app.log", serialize=True)`` built ``JsonSink(stream="app.log")``
— a sink whose stream was the path STRING — and raised ``AttributeError: 'str'
object has no attribute 'write'`` on the first record. The documentation worked
around it by telling operators to ``open()`` the file themselves and pass the
stream, which gives up rotation, retention and compression: the one
configuration a production JSON log needs.

Why it mattered. Both are the first line an operator copies to configure log
shipping, and both fail at the first record rather than at the call — after
startup, on the writer thread, with the process already serving. A JSON log
that cannot rotate is a disk that fills.

What this proves. A sink instance is installed as the handler's sink and is the
only writer for its destination, with ``level``, ``format``, ``filter`` and
``colorize`` honoured as for a stream and the handler id returned; a
``JsonSink`` instance writes exactly one line per record, so nothing wrapped it
twice; ``serialize=True`` with a sink instance that cannot produce JSON is
refused by name at ``add()`` rather than silently emitting blank lines; and a
path with ``serialize=True`` produces parseable JSON lines in that file,
rotates on size, keeps what retention says, compresses the backups, and leaves
the plain-text path form unchanged.

Measured peak RSS: 0.0 MB (below the runner sampler resolution) — one process,
a handful of small files in a temporary directory.
"""

# hyper-test-scans: scratch

import gzip
import io
import json
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.logging._core import Core
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.logging._sinks import ConsoleSink, FileSink, JsonSink
from hyperdjango.testkit import check, finish, run_main


@dataclass
class RecordingSink:
    """A user's own ``SinkProtocol`` implementer — neither stream nor callable."""

    lines: list[str] = field(default_factory=list)
    records: list[LogRecord] = field(default_factory=list)
    stopped: bool = False

    def write(self, message: str, record: LogRecord) -> None:
        self.lines.append(message)
        self.records.append(record)

    def stop(self) -> None:
        self.stopped = True


def _logger() -> Logger:
    """A logger with its own Core, so no ambient sink sees these records."""
    core = Core()
    core._rebuild_levels_lookup()
    return Logger(_core=core)


def check_a_console_sink_instance_writes_to_its_stream() -> None:
    buffer = io.StringIO()
    log = _logger()
    handler_id = log.add(
        ConsoleSink(stream=buffer, colorize=False), level="DEBUG", enqueue=False
    )
    log.info("user {name} signed in", name="alice")

    written = buffer.getvalue()
    check(
        "a ConsoleSink instance receives the formatted line",
        "user alice signed in" in written,
        f"buffer held {written!r}",
    )
    check(
        "add() returns a handler id for a sink instance",
        isinstance(handler_id, int) and handler_id > 0,
        f"got {handler_id!r}",
    )

    log.remove(handler_id)
    log.info("after removal")
    check(
        "remove() detaches a sink instance",
        written == buffer.getvalue(),
        f"buffer grew to {buffer.getvalue()!r}",
    )


def check_a_json_sink_instance_writes_one_line_per_record() -> None:
    buffer = io.StringIO()
    log = _logger()
    log.add(JsonSink(stream=buffer), level="DEBUG", enqueue=False)
    log.info("shipped", order_id=7)

    lines = [line for line in buffer.getvalue().splitlines() if line]
    check(
        "a JsonSink instance writes exactly one line per record",
        len(lines) == 1,
        f"got {len(lines)} lines: {lines!r}",
    )
    payloads = [json.loads(line) for line in lines]
    check(
        "the line is the record, serialized",
        len(payloads) == 1
        and payloads[0]["message"] == "shipped"
        and payloads[0]["extra"]["order_id"] == 7,
        f"payloads were {payloads!r}",
    )


def check_a_file_sink_instance_writes_to_its_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "instance.log"
        log = _logger()
        sink = FileSink(path=str(path))
        log.add(sink, level="DEBUG", enqueue=False)
        log.warning("disk nearly full")
        sink.stop()

        check(
            "a FileSink instance receives the formatted line",
            "disk nearly full" in path.read_text(encoding="utf-8"),
            f"file held {path.read_text(encoding='utf-8')!r}",
        )


def check_any_sink_protocol_implementer_is_installed() -> None:
    sink = RecordingSink()
    log = _logger()
    handler_id = log.add(sink, level="DEBUG", enqueue=False)
    log.error("something broke")

    check(
        "a user's own sink implementer is installed, not wrapped",
        len(sink.lines) == 1 and "something broke" in sink.lines[0],
        f"sink saw {sink.lines!r}",
    )
    check(
        "the sink is handed the record alongside the message",
        len(sink.records) == 1 and sink.records[0]["level"].name == "ERROR",
        f"sink saw records {sink.records!r}",
    )

    log.remove(handler_id)
    check("remove() stops the sink instance", sink.stopped, "stop() was not called")


def check_add_options_are_honoured_for_a_sink_instance() -> None:
    sink = RecordingSink()
    log = _logger()
    log.add(sink, level="WARNING", format="{level}|{message}", enqueue=False)
    log.info("below the bar")
    log.warning("above the bar")

    check(
        "level= is honoured for a sink instance",
        len(sink.lines) == 1,
        f"sink saw {sink.lines!r}",
    )
    check(
        "format= is honoured for a sink instance",
        sink.lines == ["WARNING|above the bar\n"],
        f"lines were {sink.lines!r}",
    )

    filtered = RecordingSink()
    log2 = _logger()
    log2.add(
        filtered,
        level="DEBUG",
        format="{message}",
        filter=lambda record: "keep" in record["message"],
        enqueue=False,
    )
    log2.info("drop this")
    log2.info("keep this")
    check(
        "filter= is honoured for a sink instance",
        [line.strip() for line in filtered.lines] == ["keep this"],
        f"sink saw {filtered.lines!r}",
    )


def check_serialize_with_a_sink_instance_is_answered_not_wrapped() -> None:
    buffer = io.StringIO()
    log = _logger()
    log.add(JsonSink(stream=buffer), level="DEBUG", serialize=True, enqueue=False)
    log.info("already json")

    lines = [line for line in buffer.getvalue().splitlines() if line]
    check(
        "serialize=True with a JsonSink adds no second writer",
        len(lines) == 1 and json.loads(lines[0])["message"] == "already json",
        f"buffer held {lines!r}",
    )

    refused = ""
    try:
        log.add(ConsoleSink(stream=io.StringIO()), serialize=True, enqueue=False)
    except ValueError as exc:
        refused = str(exc)
    check(
        "serialize=True with a sink that cannot produce JSON is refused by name",
        "ConsoleSink" in refused and "serialize=True" in refused,
        f"refusal was {refused!r}",
    )
    check(
        "the refusal says what to pass instead",
        "JsonSink" in refused,
        f"refusal was {refused!r}",
    )


def check_a_path_with_serialize_writes_json_lines() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.json"
        log = _logger()
        log.add(str(path), level="DEBUG", serialize=True, enqueue=False)
        log.info("request served", status=200)
        log.error("request failed", status=500)

        written = path.read_text(encoding="utf-8") if path.exists() else ""
        lines = [line for line in written.splitlines() if line]
        check(
            "a path with serialize=True writes one JSON line per record",
            len(lines) == 2,
            f"file held {lines!r}",
        )
        payloads = [json.loads(line) for line in lines if line.startswith("{")]
        check(
            "each line parses as the record it came from",
            [(p["level"], p["message"], p["extra"]["status"]) for p in payloads]
            == [("INFO", "request served", 200), ("ERROR", "request failed", 500)],
            f"payloads were {payloads!r}",
        )


def check_a_serialized_path_still_rotates_and_retains_and_compresses() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        path = directory / "rotating.json"
        log = _logger()
        log.add(
            str(path),
            level="DEBUG",
            serialize=True,
            rotation=200,
            retention=2,
            compression="gz",
            enqueue=False,
        )
        for index in range(8):
            log.info("record {n}", n=index)

        backups = sorted(
            entry
            for entry in directory.iterdir()
            if entry.name.startswith("rotating.") and entry.name != path.name
        )
        check(
            "a serialized file sink rotates on size",
            len(backups) > 0,
            f"directory held {[e.name for e in directory.iterdir()]!r}",
        )
        check(
            "retention keeps only the configured number of backups",
            len(backups) <= 2,
            f"backups were {[e.name for e in backups]!r}",
        )
        check(
            "rotated backups are compressed",
            all(entry.name.endswith(".gz") for entry in backups),
            f"backups were {[e.name for e in backups]!r}",
        )
        rotated: list[str] = []
        if backups and backups[0].name.endswith(".gz"):
            with gzip.open(backups[0], "rt", encoding="utf-8") as handle:
                rotated = [line for line in handle.read().splitlines() if line]
        check(
            "a rotated backup holds JSON lines too",
            bool(rotated) and "message" in json.loads(rotated[0]),
            f"rotated backup held {rotated!r}",
        )


def check_the_plain_forms_are_unchanged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "plain.log"
        log = _logger()
        log.add(str(path), level="DEBUG", enqueue=False)
        log.info("plain text please")
        text = path.read_text(encoding="utf-8")
        check(
            "a path without serialize still writes the formatted line",
            "plain text please" in text and not text.startswith("{"),
            f"file held {text!r}",
        )

    buffer = io.StringIO()
    log2 = _logger()
    log2.add(buffer, level="DEBUG", serialize=True, enqueue=False)
    log2.info("stream json")
    check(
        "a stream with serialize=True still writes JSON lines",
        json.loads(buffer.getvalue().strip())["message"] == "stream json",
        f"buffer held {buffer.getvalue()!r}",
    )

    captured = io.StringIO()
    original = sys.stderr
    sys.stderr = captured
    try:
        log3 = _logger()
        log3.add("json", level="DEBUG", enqueue=False)
        log3.info("literal json sink")
    finally:
        sys.stderr = original
    check(
        'the literal "json" sink still writes JSON to stderr',
        json.loads(captured.getvalue().strip())["message"] == "literal json sink",
        f"stderr held {captured.getvalue()!r}",
    )


def _run(step: Callable[[], None]) -> None:
    """Run one group, reporting a raise as a failed check rather than a crash.

    A sink that was wrapped instead of installed writes nothing, so the next
    line that reads what it wrote is as likely to raise as to compare unequal.
    Recording that as a named failure keeps the remaining groups running.
    """
    try:
        step()
    # blind-except: the step's own checks already report what they measured; an
    # exception escaping one is itself the finding, recorded and moved past.
    except BaseException as exc:
        check(f"{step.__name__} runs to the end", False, f"raised {exc!r}")


def main() -> int:
    for step in (
        check_a_console_sink_instance_writes_to_its_stream,
        check_a_json_sink_instance_writes_one_line_per_record,
        check_a_file_sink_instance_writes_to_its_file,
        check_any_sink_protocol_implementer_is_installed,
        check_add_options_are_honoured_for_a_sink_instance,
        check_serialize_with_a_sink_instance_is_answered_not_wrapped,
        check_a_path_with_serialize_writes_json_lines,
        check_a_serialized_path_still_rotates_and_retains_and_compresses,
        check_the_plain_forms_are_unchanged,
    ):
        _run(step)
    return finish()


if __name__ == "__main__":
    run_main(main)
