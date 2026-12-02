#!/usr/bin/env python3
# hyper-test: unit
"""FileSink rotation, retention and compression mean what their arguments say.

What was wrong. ``FileSink`` had three independent, partial parsers and no
refusal. ``rotation="00:00"`` — the time-of-day form the documentation offers
and the production example in ``docs/logging.md`` uses — matched neither the
size regex nor the interval regex, so both rotation fields stayed ``None``, the
sink never rotated, retention never ran (it only runs inside a rotation) and
nothing was said: the log grew until the disk filled. ``retention="30 days"``
was truncated to its leading integer and applied as a FILE COUNT, so
``retention="1 month"`` kept exactly ONE rotated file instead of a month of
them. ``compression="zip"`` was accepted and silently did nothing, leaving the
rotated files uncompressed. And rotated files were named ``app.log.<ts>`` while
the documentation showed ``app.<ts>.log``, so a shipper glob written as
``*.log`` from the docs collected the live file only and shipped no history.

Why it mattered. Every one of these is an operator following the documentation
and getting silence instead of the behaviour it describes — unbounded log
growth on the host, or an audit window a month shorter than the one that was
configured.

What this proves. One grammar parses every documented form once at construction
into a frozen ``RotationPolicy`` / ``RetentionPolicy``; a spec the sink cannot
honour is refused by name at construction instead of stored as "not
configured"; a time-of-day sink rotates when the clock passes its time (the
clock is injected, not slept through); age retention deletes by mtime and count
retention by count; unsupported compression is refused; and a rotated file is
named ``app.<ts>.log``.

Measured peak RSS: below the runner sampler resolution (0.0 MB reported); the
file builds only a handful of small files in a temporary directory.
"""

# hyper-test-scans: scratch

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.logging._record import LogRecord
from hyperdjango.logging._sinks import (
    FileSink,
    parse_compression,
    parse_retention,
    parse_rotation,
)
from hyperdjango.testkit import check, finish, run_main

# A fixed instant to anchor every clock-driven case: 2026-03-26 09:00:00 local.
_ANCHOR = time.mktime((2026, 3, 26, 9, 0, 0, 0, 0, -1))
_DAY = 86400.0


@dataclass(slots=True)
class MovableClock:
    """A clock the test moves by hand instead of waiting for one."""

    now: float

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _record() -> LogRecord:
    return LogRecord(message="x", name="t")


def _write(sink: FileSink, text: str) -> None:
    sink.write(text, _record())


def check_documented_rotation_forms_parse() -> None:
    size = parse_rotation("10 MB")
    check(
        'rotation="10 MB" is a size of 10,000,000 bytes (SI decimal)',
        (size.kind, size.size_bytes) == ("size", 10_000_000),
        f"{size}",
    )
    binary = parse_rotation("10 MiB")
    check(
        'rotation="10 MiB" is a size of 10 MiB (IEC binary)',
        (binary.kind, binary.size_bytes) == ("size", 10 * 1024**2),
        f"{binary}",
    )
    raw = parse_rotation(10_000_000)
    check(
        "rotation=10_000_000 is a size in bytes",
        (raw.kind, raw.size_bytes) == ("size", 10_000_000),
        f"{raw}",
    )
    day = parse_rotation("1 day")
    check(
        'rotation="1 day" is a 86400 s interval',
        (day.kind, day.interval_seconds) == ("interval", 86400),
        f"{day}",
    )
    hours = parse_rotation("6 hours")
    check(
        'rotation="6 hours" is a 21600 s interval',
        (hours.kind, hours.interval_seconds) == ("interval", 21600),
        f"{hours}",
    )
    daily = parse_rotation("daily")
    check(
        'rotation="daily" is a 86400 s interval',
        (daily.kind, daily.interval_seconds) == ("interval", 86400),
        f"{daily}",
    )
    for spec, hhmm in (("00:00", (0, 0)), ("12:30", (12, 30)), ("23:59", (23, 59))):
        policy = parse_rotation(spec)
        check(
            f"rotation={spec!r} is a time of day {hhmm}",
            (policy.kind, policy.at_hour, policy.at_minute) == ("time_of_day", *hhmm),
            f"{policy}",
        )

    def predicate(message: str, handle: object) -> bool:
        return False

    fn = parse_rotation(predicate)
    check(
        "a callable rotation is kept as the predicate",
        fn.kind == "callable" and fn.predicate is predicate,
        f"{fn}",
    )
    check("rotation=None is no rotation", parse_rotation(None).kind == "none")


def check_unhonourable_rotation_is_refused() -> None:
    for spec in ("00:00:00:00", "every other tuesday", "10 parsecs", "25:00", "12:60"):
        refused = ""
        try:
            parse_rotation(spec)
        except ValueError as exc:
            refused = str(exc)
        check(
            f"rotation={spec!r} is refused by name",
            repr(spec) in refused,
            f"got {refused!r}",
        )
    refused = ""
    try:
        parse_rotation(0)
    except ValueError as exc:
        refused = str(exc)
    check("rotation=0 bytes is refused", "0" in refused, f"got {refused!r}")


def check_time_of_day_rotation_fires_when_the_clock_passes_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "app.log")
        clock = MovableClock(now=_ANCHOR)
        sink = FileSink(path=path, rotation="00:00", clock=clock)

        _write(sink, "before midnight\n")
        backups = sink._backup_paths()
        check(
            "a time-of-day sink does not rotate before its time",
            backups == [],
            f"{[b.name for b in backups]}",
        )

        # 09:00 -> 23:59:59 the same day: still before the configured 00:00.
        clock.advance(14 * 3600.0 + 59 * 60.0 + 59.0)
        _write(sink, "one second early\n")
        check(
            "still no rotation one second before the configured time",
            sink._backup_paths() == [],
        )

        clock.advance(2.0)  # past 00:00
        _write(sink, "past midnight\n")
        backups = sink._backup_paths()
        check(
            "the sink rotates once the clock passes 00:00",
            len(backups) == 1,
            f"{[b.name for b in backups]}",
        )
        rotated_text = backups[0].read_text() if backups else ""
        check(
            "the rotated file holds the pre-rotation lines",
            "before midnight" in rotated_text,
            rotated_text,
        )
        check(
            "the live file holds only what was written after the rotation",
            Path(path).read_text() == "",
            Path(path).read_text(),
        )

        clock.advance(_DAY)
        _write(sink, "next day\n")
        check(
            "a time-of-day sink rotates again the following day",
            len(sink._backup_paths()) == 2,
            f"{[b.name for b in sink._backup_paths()]}",
        )
        sink.stop()


def check_interval_rotation_uses_the_injected_clock() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "app.log")
        clock = MovableClock(now=_ANCHOR)
        sink = FileSink(path=path, rotation="6 hours", clock=clock)
        _write(sink, "a\n")
        check("no rotation inside the interval", sink._backup_paths() == [])
        clock.advance(6 * 3600.0)
        _write(sink, "b\n")
        check(
            "the interval sink rotates when the interval elapses",
            len(sink._backup_paths()) == 1,
            f"{[b.name for b in sink._backup_paths()]}",
        )
        sink.stop()


def check_rotated_name_is_stem_timestamp_suffix() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "app.log")
        sink = FileSink(path=path, rotation=40)
        for i in range(6):
            _write(sink, f"line {i} padded out to force a rotation\n")
        # Read the directory directly, not the sink's own backup matcher: the
        # question here is what a log shipper configured from the docs sees.
        produced = sorted(p.name for p in Path(tmp).iterdir())
        check("size rotation produced rotated files", len(produced) >= 3, f"{produced}")
        shipped = sorted(p.name for p in Path(tmp).glob("*.log"))
        check(
            "a *.log shipper glob collects the rotated history, not just the live file",
            shipped == produced,
            f"glob saw {shipped}, directory holds {produced}",
        )
        for name in produced:
            if name == "app.log":
                continue
            check(
                f"{name} is app.<timestamp>.log",
                name.startswith("app.2") and name.endswith(".log"),
                name,
            )
        sink.stop()


def check_retention_duration_is_an_age() -> None:
    month = parse_retention("1 month")
    check(
        'retention="1 month" is an age of 30 days, not one file',
        (month.kind, month.max_age_seconds) == ("age", 30 * _DAY),
        f"{month}",
    )
    thirty = parse_retention("30 days")
    check(
        'retention="30 days" is an age of 30 days',
        (thirty.kind, thirty.max_age_seconds) == ("age", 30 * _DAY),
        f"{thirty}",
    )
    count = parse_retention(5)
    check(
        "retention=5 is a count of five files",
        (count.kind, count.count) == ("count", 5),
        f"{count}",
    )
    refused = ""
    try:
        parse_retention("forever")
    except ValueError as exc:
        refused = str(exc)
    check(
        "an unparseable retention is refused by name",
        "'forever'" in refused,
        f"got {refused!r}",
    )


def check_age_retention_deletes_by_mtime() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.log"
        sink = FileSink(path=str(path), rotation=40, retention="7 days")
        now = time.time()
        # Four rotated files: two inside the window, two outside it.
        ages = {"2026-01-01_00-00-00": 40.0, "2026-01-02_00-00-00": 9.0}
        fresh = {"2026-03-01_00-00-00": 2.0, "2026-03-02_00-00-00": 0.5}
        for stamp, days in {**ages, **fresh}.items():
            rotated = Path(tmp) / f"app.{stamp}.log"
            rotated.write_text("old\n")
            os.utime(rotated, (now - days * _DAY, now - days * _DAY))
        # A sibling that shares the stem but is not a rotated log.
        sidecar = Path(tmp) / "app.pid"
        sidecar.write_text("1234\n")

        sink._apply_retention()
        surviving = sorted(p.name for p in Path(tmp).glob("app.*.log"))
        check(
            "age retention deletes the files older than the window",
            surviving == ["app.2026-03-01_00-00-00.log", "app.2026-03-02_00-00-00.log"],
            f"{surviving}",
        )
        check("a stem sibling that is not a rotated log survives", sidecar.exists())
        sink.stop()


def check_count_retention_deletes_by_count() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.log"
        sink = FileSink(path=str(path), rotation=40, retention=2)
        now = time.time()
        for stamp in (
            "2026-03-01_00-00-00",
            "2026-03-02_00-00-00",
            "2026-03-03_00-00-00",
            "2026-03-04_00-00-00",
        ):
            rotated = Path(tmp) / f"app.{stamp}.log"
            rotated.write_text("old\n")
            # All recent: an age policy would keep every one of them.
            os.utime(rotated, (now, now))
        sink._apply_retention()
        surviving = sorted(p.name for p in Path(tmp).glob("app.2*.log"))
        check(
            "count retention keeps exactly the N most recent",
            surviving == ["app.2026-03-03_00-00-00.log", "app.2026-03-04_00-00-00.log"],
            f"{surviving}",
        )
        sink.stop()


def check_compression_is_honoured_or_refused() -> None:
    for ext in ("gz", "bz2", "xz"):
        check(f"compression={ext!r} is supported", parse_compression(ext) == ext)
    for ext in ("zip", "tar", "tar.gz", "brotli"):
        refused = ""
        try:
            parse_compression(ext)
        except ValueError as exc:
            refused = str(exc)
        check(
            f"compression={ext!r} is refused by name at construction",
            repr(ext) in refused,
            f"got {refused!r}",
        )
    refused = ""
    try:
        FileSink(path="/dev/null", compression="zip")
    except ValueError as exc:
        refused = str(exc)
    check(
        "a FileSink with an unsupported compression refuses to construct",
        "'zip'" in refused,
        f"got {refused!r}",
    )

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.log"
        sink = FileSink(path=str(path), rotation=40, compression="gz")
        for i in range(6):
            _write(sink, f"line {i} padded out to force a rotation\n")
        gzipped = sorted(p.name for p in Path(tmp).glob("*.gz"))
        check(
            "rotated files are compressed to app.<ts>.log.gz",
            gzipped
            and all(n.startswith("app.2") and n.endswith(".log.gz") for n in gzipped),
            f"{gzipped}",
        )
        sink.stop()


def main() -> int:
    check_documented_rotation_forms_parse()
    check_unhonourable_rotation_is_refused()
    check_time_of_day_rotation_fires_when_the_clock_passes_it()
    check_interval_rotation_uses_the_injected_clock()
    check_rotated_name_is_stem_timestamp_suffix()
    check_retention_duration_is_an_age()
    check_age_retention_deletes_by_mtime()
    check_count_retention_deletes_by_count()
    check_compression_is_honoured_or_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
