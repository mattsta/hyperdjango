#!/usr/bin/env python3
# hyper-test: unit
"""A log line's time field is written natively, byte for byte what strftime writes.

What was wrong. A handler rendered its template with ``format_map``, and the
default templates open with ``{time:%Y-%m-%d %H:%M:%S.%f}``: the datetime's
``__format__``, which is ``strftime`` — a time tuple built, ``time.strftime``
looked up through the import system, libc ``strftime`` run — per record. It
was 1.9 of the 2.5 us a default-format line cost to render, the reason the
background writer could take barely more records per second than one thread
produces, and, rendered in place on twenty-four threads, 3 % of the machine's
control: every thread queued on the same shared lookups.

What the fix is. ``compile_time_fields`` cuts a template once, at handler
construction, at every ``{time:SPEC}`` field; ``render_template`` writes each
time field through ``_time_strftime`` (``time_ops.strftimeNative``) — the
numeric directives ``%Y %m %d %H %M %S %f %y %j`` and ``%%`` on an exact
datetime with a four-digit year — and ``format_map``s the text between. Any
other value or spec, a subclass, a conversion or a nested spec goes through
the object exactly as before.

What this proves. For thousands of datetimes (naive and aware, microsecond
zero and not, the ends of the four-digit years) and every supported
directive, alone and in combination with literals, the native text equals
``format(dt, spec)``; a spec with any other directive, a trailing ``%``, a
spec past the length ceiling, a subclass and a year outside 1000..9999 are
declined (None) rather than approximated; and a compiled template renders
exactly what ``format_map`` renders for the shipped formats, escaped braces,
several time fields, ``{time}``, ``{time!r}``, a nested spec, colour markup —
and fails the same way on a missing field. A handler built on the default
format uses the compiled form.

Measured peak RSS: 51 MB (run JSON peak_rss_mb); a few thousand short strings.
"""

import random
from datetime import UTC, datetime, timedelta, timezone

from hyperdjango.logging._handler import (
    Handler,
    compile_time_fields,
    render_template,
)
from hyperdjango.logging._logger import DEFAULT_FORMAT, PLAIN_FORMAT
from hyperdjango.logging._native_compat import log_format_time
from hyperdjango.logging._record import LogRecord, RecordFile, RecordLevel, RecordThread
from hyperdjango.testkit import check, finish, run_main

#: Datetimes drawn per spec.
_SAMPLES = 2000

#: Every directive the native formatter writes.
_DIRECTIVES = ("%Y", "%m", "%d", "%H", "%M", "%S", "%f", "%y", "%j", "%%")

#: The longest spec the native formatter takes (time_ops.STRFTIME_SPEC_MAX).
_SPEC_MAX = 64


class _LaterDatetime(datetime):
    """A datetime subclass: its ``__format__`` could be its own."""


def _datetimes(rng: random.Random) -> list[datetime]:
    zones = (None, UTC, timezone(timedelta(hours=-5)), timezone(timedelta(minutes=330)))
    out = [
        datetime(1000, 1, 1, 0, 0, 0, 0),
        datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2024, 2, 29, 12, 0, 0, 0, tzinfo=UTC),
        datetime(2023, 12, 31, 1, 2, 3, 4),
    ]
    for _ in range(_SAMPLES):
        out.append(
            datetime(
                rng.randint(1000, 9999),
                rng.randint(1, 12),
                rng.randint(1, 28),
                rng.randint(0, 23),
                rng.randint(0, 59),
                rng.randint(0, 59),
                rng.choice((0, rng.randint(0, 999_999))),
                tzinfo=rng.choice(zones),
            )
        )
    return out


def check_native_text_equals_strftime() -> None:
    rng = random.Random(0x10C)
    values = _datetimes(rng)
    specs = [
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y%m%dT%H%M%S",
        "[%j/%y] %%done ü",
        *_DIRECTIVES,
    ]
    for _ in range(40):
        pieces = [
            rng.choice(_DIRECTIVES + ("-", ":", " ", "T", "é", "x"))
            for _ in range(rng.randint(1, 12))
        ]
        specs.append("".join(pieces))
    mismatches: list[str] = []
    declined: list[str] = []
    for spec in specs:
        for value in values:
            native = log_format_time(value, spec)
            if native is None:
                declined.append(f"{spec!r} {value!r}")
            elif native != format(value, spec):
                mismatches.append(
                    f"{spec!r} {value!r}: {native!r} != {format(value, spec)!r}"
                )
    check(
        f"native text equals format(dt, spec) over {len(specs)} specs x {len(values)} datetimes",
        mismatches == [],
        "; ".join(mismatches[:3]),
    )
    check(
        "and none of those supported cases was declined",
        declined == [],
        "; ".join(declined[:3]),
    )


def check_what_it_declines() -> None:
    when = datetime(2026, 9, 25, 7, 8, 9, 123456, tzinfo=UTC)
    cases = {
        "a zone name": "%Z",
        "the locale's date and time": "%c",
        "a trailing percent": "%Y-%",
        "a spec past the ceiling": "%Y" * (_SPEC_MAX // 2 + 1),
    }
    for label, spec in cases.items():
        check(f"declines {label}", log_format_time(when, spec) is None)
    check(
        "declines a datetime subclass",
        log_format_time(_LaterDatetime(2026, 1, 2), "%Y") is None,
    )
    check(
        "declines a year outside 1000..9999",
        log_format_time(datetime(999, 1, 1), "%Y") is None,
    )
    check(
        "declines a time, which has no date",
        log_format_time(when.time(), "%H") is None,
    )


def _record(when: datetime) -> LogRecord:
    return {
        "time": when,
        "level": RecordLevel("INFO", 20, ""),
        "name": "app.module",
        "function": "handler",
        "line": 42,
        "message": "GET /x {not a field} 200",
        "file": RecordFile("m.py", "/srv/m.py"),
        "thread": RecordThread(7, "worker"),
        "width": "10",
    }


def check_compiled_templates_render_what_format_map_renders() -> None:
    templates = (
        PLAIN_FORMAT,
        DEFAULT_FORMAT,
        "{{literal}} {time:%H:%M} and {{{time:%S}}} {message}",
        "{time:%Y} {time:%f} {time:%A} {level}",
        "plain {time} {time!r} {time:{width}} {message}",
        "<green>{time:%Y-%m-%d}</green> {level: <8} {file}:{line} {thread}",
        "{message}{time:%j}",
    )
    rng = random.Random(0xF0)
    values = _datetimes(rng)[:300]
    diffs: list[str] = []
    for template in templates:
        compiled = compile_time_fields(template)
        for when in values:
            record = _record(when)
            want = template.format_map(record)
            got = (
                template.format_map(record)
                if compiled is None
                else render_template(compiled, record)
            )
            if got != want:
                diffs.append(f"{template!r}: {got!r} != {want!r}")
    check(
        "a compiled template renders exactly what format_map renders",
        diffs == [],
        "; ".join(diffs[:2]),
    )
    check(
        "the shipped formats are compiled; a template with no time spec is not",
        compile_time_fields(PLAIN_FORMAT) is not None
        and compile_time_fields(DEFAULT_FORMAT) is not None
        and compile_time_fields("{message} {time}") is None,
    )
    compiled = compile_time_fields("{time:%Y} {missing}")
    raised = None
    try:
        render_template(compiled, _record(datetime(2026, 1, 1)))
    except KeyError as exc:
        raised = exc
    check(
        "a missing field raises the KeyError format_map raises",
        isinstance(raised, KeyError),
    )
    no_time = _record(datetime(2026, 1, 1))
    del no_time["time"]
    raised = None
    try:
        render_template(compile_time_fields(PLAIN_FORMAT), no_time)
    except KeyError as exc:
        raised = exc
    check("and so does a record with no time", isinstance(raised, KeyError))


def check_a_handler_uses_the_compiled_form() -> None:
    class _Sink:
        def write(self, message: str, record: object) -> None:
            return

        def stop(self) -> None:
            return

    handler = Handler(sink=_Sink(), level_no=0, format_str=PLAIN_FORMAT)
    record = _record(datetime(2026, 9, 25, 7, 8, 9, 5, tzinfo=UTC))
    check(
        "a handler on the default format holds its compiled template",
        handler._template is not None,
    )
    check(
        "and renders the line format_map would",
        handler._render(record) == PLAIN_FORMAT.format_map(record) + "\n",
        repr(handler._render(record)),
    )
    handler.stop()


def main() -> bool:
    check_native_text_equals_strftime()
    check_what_it_declines()
    check_compiled_templates_render_what_format_map_renders()
    check_a_handler_uses_the_compiled_form()
    return finish()


if __name__ == "__main__":
    run_main(main)
