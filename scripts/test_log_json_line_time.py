#!/usr/bin/env python3
# hyper-test: unit
"""A JSON log line carries the time its record was logged, rendered where it was logged.

What was wrong. ``json_line`` stamped every JSON object with
``_log_timestamp_iso()`` — the native clock read at the moment the line was
SERIALIZED — not with the record's own ``time``. JSON sinks serialize on the
background writer, so every JSON line's ``timestamp`` was when the writer got
to it: milliseconds late in a quiet process, seconds late behind a backlog or
a slow sink, and out of order with the events it describes whenever two
records were written in one batch. The build without the native extension
fell back to ``record["time"]``, so the two builds disagreed about what the
field means. And the JSON object itself was built on the writer thread, one
record at a time, capping JSON logging at what that one thread could
serialize.

What the fix is. ``_jsonline.json_line`` (one module, below both the handler
and the sinks) writes ``record_timestamp(record["time"])``: the record's own
instant, ISO 8601 with a fixed six-digit fraction and ``+00:00`` — the shape
the field always had — through the native time formatter, or
``isoformat(timespec="microseconds")`` for any other datetime. A handler
whose line is JSON (``is_json``/``serialize``, or a sink that declares
``writes_json_lines``: ``JsonSink`` always, ``FileSink`` when it serializes)
renders that object in ``prepare``, wherever it renders a text
line; ``JsonSink`` and a serializing ``FileSink`` write the line they are
handed, and build it themselves only when handed none.

What this proves. A record logged while the writer is parked in a sink and
written well afterwards carries, in its JSON ``timestamp``, its own time —
which parses back to exactly the record's datetime — not the write time; the
line reached the writer already rendered; a FileSink instance that
serializes, added without ``serialize=``, still writes JSON lines; a raw
record and a record with an exception still come out as JSON (the traceback
inside the object); ``colorize=True`` puts no escape codes in JSON; a
record written straight to a JsonSink with no line still renders; and the
``elapsed`` field, computed from the timedelta's fields instead of
``total_seconds()`` (which fetches a divisor from the datetime module's
shared state per call and ran at 17-30 % of control at 8 and 24 threads),
is exactly ``total_seconds()`` for twenty thousand timedeltas.

Measured peak RSS: 55 MB (run JSON peak_rss_mb); a handful of records.
"""

import io
import json
import random
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from hyperdjango.logging._core import Core
from hyperdjango.logging._jsonline import json_line, record_timestamp
from hyperdjango.logging._logger import Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.logging._sinks import FileSink, JsonSink
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.timedeltas import delta_seconds

_WAIT_SECONDS = 20.0

#: Random timedeltas compared against total_seconds.
_ELAPSED_SAMPLES = 20_000

#: How long the writer is held parked after the record is logged, so a write
#: time and a log time cannot be mistaken for each other.
_PARK_SECONDS = 0.2


@dataclass(slots=True)
class _Records:
    records: list[LogRecord] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.records.append(record)

    def stop(self) -> None:
        return


@dataclass(slots=True)
class _ParkedJson(JsonSink):
    """A JsonSink whose first batch waits at a gate, and which keeps the lines
    it was handed."""

    gate: threading.Event = field(default_factory=threading.Event)
    entered: threading.Event = field(default_factory=threading.Event)
    handed: list[str] = field(default_factory=list)

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        if not self.entered.is_set():
            self.entered.set()
            self.gate.wait(_WAIT_SECONDS)
        self.handed.extend(message for message, _record in lines)
        JsonSink.write_many(self, lines)


def check_the_timestamp_is_the_records_own_time() -> None:
    core = Core()
    log = Logger(_core=core)
    stream = io.StringIO()
    sink = _ParkedJson(stream=stream)
    records = _Records()
    log.add(sink, level="DEBUG", enqueue=True)
    log.add(records, level="DEBUG", format="{message}", enqueue=True)
    log.info("first")
    sink.entered.wait(_WAIT_SECONDS)
    log.info("logged while the writer is parked")
    # timing-window: the write happens at least this long after the record is logged; the check below is that the stamp is the record's time, which a write-time stamp would miss by this much
    threading.Event().wait(_PARK_SECONDS)
    sink.gate.set()
    log.complete()
    log.shutdown()
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    target = [
        r
        for r in records.records
        if r["message"] == "logged while the writer is parked"
    ]
    parked = [
        line for line in lines if line["message"] == "logged while the writer is parked"
    ]
    check("the parked record was written once", len(parked) == 1 and len(target) == 1)
    if len(parked) == 1 and len(target) == 1:
        stamp = parked[0]["timestamp"]
        check(
            "its JSON timestamp is the record's own time, not the write time",
            stamp == record_timestamp(target[0]["time"]),
            f"{stamp} vs record {target[0]['time']!r}",
        )
        check(
            "and parses back to exactly the record's datetime",
            datetime.fromisoformat(stamp) == target[0]["time"],
            stamp,
        )
        check(
            "in the fixed shape: six-digit fraction and +00:00",
            len(stamp) == 32 and stamp.endswith("+00:00") and stamp[19] == ".",
            stamp,
        )
    check(
        "the lines reached the writer already rendered as JSON",
        len(sink.handed) >= 1 and all(line.startswith("{") for line in sink.handed),
        f"{sink.handed[:1]}",
    )


def check_json_rendering_in_every_shape(tmp: Path) -> None:
    core = Core()
    log = Logger(_core=core)
    path = tmp / "serialized.log"
    file_sink = FileSink(path=str(path), serialize=True)
    log.add(file_sink, level="DEBUG", format="{message}", enqueue=False)
    stream = io.StringIO()
    log.add(JsonSink(stream=stream), level="DEBUG", colorize=True, enqueue=False)
    log.opt(raw=True).info("raw line")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")
    log.remove()
    file_lines = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    check(
        "a FileSink instance that serializes, added without serialize=, writes JSON lines",
        [line["message"] for line in file_lines] == ["raw line", "failed"],
        f"{path.read_text(encoding='utf-8')[:120]!r}",
    )
    stream_text = stream.getvalue()
    stream_lines = [json.loads(line) for line in stream_text.splitlines()]
    check(
        "a raw record through a JSON sink is still a JSON object",
        stream_lines[0]["message"] == "raw line",
    )
    check(
        "an exception is inside the object, traceback included",
        stream_lines[1]["exception"]["type"] == "ValueError"
        and "boom" in stream_lines[1]["exception"]["traceback"],
        f"{stream_lines[1].get('exception')}",
    )
    check("colorize=True puts no escape codes in JSON", "\x1b[" not in stream_text)


def check_a_sink_handed_no_line_renders_the_record() -> None:
    log = Logger(_core=Core())
    records = _Records()
    log.add(records, level="DEBUG", format="{message}", enqueue=False)
    log.info("direct")
    record = records.records[0]
    stream = io.StringIO()
    JsonSink(stream=stream).write("", record)
    check(
        "JsonSink.write with no line renders the record itself",
        stream.getvalue() == json_line(record) + "\n",
        stream.getvalue()[:80],
    )
    log.remove()


def check_elapsed_seconds_is_total_seconds() -> None:
    rng = random.Random(0xE1)
    deltas = [
        timedelta(0),
        timedelta(microseconds=1),
        timedelta(days=-1, microseconds=5),
        timedelta(days=999_999, seconds=86_399, microseconds=999_999),
    ]
    for _ in range(_ELAPSED_SAMPLES):
        deltas.append(
            timedelta(
                days=rng.randint(-10_000, 10_000),
                seconds=rng.randint(0, 86_399),
                microseconds=rng.randint(0, 999_999),
            )
        )
    differ = [d for d in deltas if delta_seconds(d) != d.total_seconds()]
    check(
        f"delta_seconds is exactly total_seconds over {len(deltas)} timedeltas",
        differ == [],
        f"{differ[:3]}",
    )


def main() -> bool:
    tmp = Path("logs") / "test_log_json_line_time"
    tmp.mkdir(parents=True, exist_ok=True)
    for stale in tmp.glob("*.log"):
        stale.unlink()
    check_the_timestamp_is_the_records_own_time()
    check_json_rendering_in_every_shape(tmp)
    check_a_sink_handed_no_line_renders_the_record()
    check_elapsed_seconds_is_total_seconds()
    return finish()


if __name__ == "__main__":
    run_main(main)
