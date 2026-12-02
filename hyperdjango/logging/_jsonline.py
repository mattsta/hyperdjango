"""A log record as one JSON object — the one serialization every JSON sink writes.

Serialization is a FORMAT, not a destination: the same object has to come out
whether the line lands on a stream (``JsonSink``) or in a rotating file
(``FileSink(serialize=True)``), and whether the handler renders it on the
thread that logged or a sink renders it for a caller that handed it no line.
It lives here, once, below both the handler and the sinks, so none of them can
drift into a different JSON shape for the same record.
"""

from datetime import UTC, datetime

from hyperdjango.immortal_compat import immortal
from hyperdjango.logging._native_compat import json_dumps as fast_json_dumps
from hyperdjango.logging._native_compat import log_format_time
from hyperdjango.logging._record import NO_EXCEPTION, LogRecord
from hyperdjango.timedeltas import delta_seconds

# OTel fields promoted from extra to top-level in JSON output
_OTEL_PROMOTE_KEYS = ("trace_id", "span_id", "trace_flags")

#: The native time formatter and the serializer, PINNED: called once per JSON
#: record, from every thread that renders one.
_format_time = immortal(log_format_time)
_dumps = immortal(fast_json_dumps)

#: The civil part of an ISO 8601 stamp with a fixed six-digit fraction.
_ISO_CIVIL = "%Y-%m-%dT%H:%M:%S.%f"


def record_timestamp(when: datetime) -> str:
    """The record's own instant as ISO 8601, fraction always six digits.

    ``2026-09-25T07:08:09.000123+00:00`` for the aware UTC datetime every
    record carries — the shape the line has always had — written by the
    native formatter; ``isoformat(timespec="microseconds")`` (the same text)
    for any other datetime a patcher put there, or where no native formatter
    is built.
    """
    if when.tzinfo is UTC:
        civil = _format_time(when, _ISO_CIVIL)
        if civil is not None:
            return civil + "+00:00"
    return when.isoformat(timespec="microseconds")


def json_line(record: LogRecord) -> str:
    """Render one record as a JSON object, with no trailing newline.

    ``timestamp`` is the record's own time — when it was logged — not the
    moment a writer got round to serializing it.
    """
    obj = {
        "timestamp": record_timestamp(record["time"]),
        "level": record["level"].name,
        "message": record["message"],
        "module": record["module"],
        "function": record["function"],
        "line": record["line"],
        "name": record.get("name", ""),
        "thread": {"id": record["thread"].id, "name": record["thread"].name},
        "process": {"id": record["process"].id, "name": record["process"].name},
        "elapsed": delta_seconds(record["elapsed"]),
    }

    extra = record.get("extra")
    if extra:
        obj["extra"] = extra
        # Promote OTel fields to top level
        for key in _OTEL_PROMOTE_KEYS:
            val = extra.get(key)
            if val is not None:
                obj[key] = val

    # Exception
    exc = record.get("exception")
    if exc is not None and exc is not NO_EXCEPTION and exc.type is not None:
        # Serialize the *formatted* traceback string (frames included), not a
        # bare bool. RecordException.__str__ renders the full
        # traceback.format_exception() output; when the traceback object is
        # absent (e.g. after pickling across processes) it still yields the
        # "Type: value" header so the field is never a useless boolean.
        tb_str = str(exc)
        obj["exception"] = {
            "type": exc.type.__name__ if exc.type else None,
            "value": str(exc.value) if exc.value else None,
            "traceback": tb_str or None,
        }

    json_bytes = _dumps(obj)
    if isinstance(json_bytes, bytes):
        return json_bytes.decode("utf-8")
    return json_bytes
