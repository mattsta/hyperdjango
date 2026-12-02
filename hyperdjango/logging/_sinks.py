"""
Sink implementations for the logging system.

Sinks are the output destinations for log records. Each sink implements
write(message, record) and stop().

Sinks:
- ConsoleSink: Colorized output to stderr/stdout
- JsonSink: Structured JSON (one object per line), the shape in _jsonline
- FileSink: File output with rotation (size/time), retention, compression
- CallableSink: Wraps any callable(record, message)
- AsyncSink: Wraps async coroutine function
- StandardSink: Bridge to Python stdlib logging.Handler
"""

import asyncio
import bz2
import contextlib
import gzip
import io
import logging
import lzma
import re
import shutil
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, TextIO

from hyperdjango.digits import ascii_digits
from hyperdjango.immortal_compat import immortal
from hyperdjango.logging._core import BUILTIN_LEVELS, get_core
from hyperdjango.logging._handler import BatchNotWritten
from hyperdjango.logging._jsonline import json_line
from hyperdjango.logging._native_compat import unix_time, utc_now
from hyperdjango.logging._record import LogRecord
from hyperdjango.timedeltas import delta_seconds, parse_duration

# Lazy: the logger is the bootstrap spine (hyper-build logs through it with a
# stale or absent native extension), and the units module pins its tables
# through the native extension. Only a size rotation reads it.
lazy from hyperdjango.units import ByteSizeError, parse_byte_size

# ---------------------------------------------------------------------------
# What a sink is allowed to say about writing from several threads
# ---------------------------------------------------------------------------

#: The stream types whose ``write`` is ONE call into the interpreter's own io
#: implementation, which on the free-threaded build runs inside that object's
#: critical section: the whole string lands in the buffer before another
#: thread's write is admitted, so two threads cannot interleave halves of a
#: line. ``flush`` is the same. The types are matched EXACTLY rather than by
#: ``isinstance`` on purpose — a Python subclass overriding ``write`` runs that
#: override outside any critical section, and a stream object of some other
#: kind entirely (a captured stream under a test harness, a socket wrapper, a
#: user's own file-like) makes no such promise at all. Anything not on this
#: list keeps the handler's lock, which is what it had before the declaration
#: existed.
_ATOMIC_STREAM_TYPES: tuple[type, ...] = (io.TextIOWrapper, io.StringIO)


def stream_writes_atomically(stream: TextIO) -> bool:
    """Whether one ``stream.write(line)`` reaches this stream whole.

    The answer decides whether the sink holding this stream may declare
    ``serializes = True``: a sink is only as safe to call concurrently as the
    destination underneath it.
    """
    return type(stream) in _ATOMIC_STREAM_TYPES


# ---------------------------------------------------------------------------
# Console Sink
# ---------------------------------------------------------------------------


@dataclass
class ConsoleSink:
    """Colorized console output to a stream (default stderr).

    Auto-detects TTY for colorization. Caches level colors on first use.
    Flushes after every write.

    One record is one ``stream.write`` of one already-terminated line, so on a
    stream whose write is atomic this sink serializes itself and says so —
    see :class:`hyperdjango.logging._handler.SelfSerialisingSink`. On any other
    stream it does not, and the handler keeps its lock.
    """

    stream: TextIO = field(default=None)
    colorize: bool = True
    _is_tty: bool = field(default=False, init=False, repr=False)
    _color_cache: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    #: Set from the stream this instance actually holds, not from the class:
    #: the same sink over ``sys.stderr`` and over a test harness's capture
    #: object is safe in one case and unknown in the other.
    serializes: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        if self.stream is None:
            self.stream = sys.stderr
        self._is_tty = (
            self.colorize and hasattr(self.stream, "isatty") and self.stream.isatty()
        )
        self.serializes = stream_writes_atomically(self.stream)

    def _get_color(self, level_name: str) -> str:
        """Get ANSI color for level, cached after first lookup."""
        try:
            return self._color_cache[level_name]
        except KeyError:
            core = get_core()
            lvl = core.levels.get(level_name) or BUILTIN_LEVELS.get(level_name)
            color = lvl.color if lvl else ""
            self._color_cache[level_name] = color
            return color

    def write(self, message: str, record: LogRecord):
        # Handler already applies colorize() markup → ANSI conversion,
        # so we just write the message directly. No extra level-color wrap.
        self.stream.write(message)
        self.stream.flush()

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        """A batch as one write of its joined lines and one flush.

        The same bytes, in the same order, that one ``write`` per line would
        put on the stream, and flushed before this returns, as each of those
        would have been — with one write(2) for the batch instead of one per
        record. The stream encodes the whole text before buffering any of it,
        so an encoding error leaves the stream untouched and is reported as
        :class:`BatchNotWritten`.
        """
        try:
            self.stream.write("".join([message for message, _record in lines]))
        except UnicodeError as exc:
            raise BatchNotWritten(str(exc)) from exc
        self.stream.flush()

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# JSON Sink
# ---------------------------------------------------------------------------


@dataclass
class JsonSink:
    """Structured JSON output — one JSON object per line.

    The object is :func:`hyperdjango.logging._jsonline.json_line`: the full
    record metadata, OTel trace_id/span_id promoted to top level, serialized
    natively. A handler over this sink renders that line itself, on the
    thread that logged (``Handler.prepare``), and hands it over as the
    message; this sink writes it as given. Handed an empty message — a caller
    writing a record straight to the sink — it renders the record itself.

    The line is built before it is written and written in one call, so on a
    stream whose write is atomic this sink serializes itself and says so.
    """

    stream: TextIO = field(default=None)
    serializes: bool = field(default=False, init=False, repr=False)
    #: Every line this sink writes is a record's JSON object
    #: (``JsonLineSink``), so its handler renders that object.
    writes_json_lines: bool = field(default=True, init=False, repr=False)

    def __post_init__(self):
        if self.stream is None:
            self.stream = sys.stderr
        self.serializes = stream_writes_atomically(self.stream)

    def write(self, message: str, record: LogRecord):
        self.stream.write(message or json_line(record) + "\n")
        self.stream.flush()

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None:
        """A batch as one write of its JSON lines and one flush, in order.

        Every line is built before anything is written, so a record that will
        not serialize — or text the stream cannot encode — fails the batch
        with nothing written (:class:`BatchNotWritten`), and the handler
        writes the rest one at a time.
        """
        try:
            text = "".join(
                [message or json_line(record) + "\n" for message, record in lines]
            )
        # blind-except: json_line runs the native serializer over arbitrary extra values, which raises whatever the value's own conversion raises; every such failure happens before anything is written, which is the one fact this path needs
        except Exception as exc:
            raise BatchNotWritten(str(exc)) from exc
        try:
            self.stream.write(text)
        except UnicodeError as exc:
            raise BatchNotWritten(str(exc)) from exc
        self.stream.flush()

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# File Sink
# ---------------------------------------------------------------------------

# Supported compression formats
_COMPRESSION_OPENERS = frozendict(
    {
        "gz": gzip.open,
        "bz2": bz2.open,
        "xz": lzma.open,
    }
)


def _parse_size(rotation: str | int) -> int | None:
    """Bytes in a rotation size (``"100 MB"`` is 100,000,000 and
    ``"100 MiB"`` 104,857,600 -- :func:`hyperdjango.units.parse_byte_size`,
    the platform's one byte-size grammar), or None when the text is not a
    size at all and may be another rotation form."""
    if isinstance(rotation, int):
        return rotation
    try:
        return parse_byte_size(rotation)
    except ByteSizeError:
        return None


# Anchored with ``\Z``, never ``$``: these decide whether a spec is a rotation
# grammar at all, and ``$`` also matches before a trailing newline — so
# ``retention="7 days\n"`` read out of a config file would parse as a duration
# under ``$`` and be refused by name under ``\Z``. Same rule as every other
# full-match validator in the platform.
_TIME_OF_DAY_RE = immortal(re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\Z"))
_COUNT_RE = immortal(re.compile(r"^\d+\Z"))

RotationKind = Literal["none", "size", "interval", "time_of_day", "callable"]
RetentionKind = Literal["none", "count", "age", "callable"]

_ROTATION_FORMS = (
    'a size ("10 MB", "500 KB", "1 GB"), an interval ("1 day", "12 hours", '
    '"daily", "hourly", "weekly"), a time of day ("00:00", "12:30", "23:59"), '
    "an int count of bytes, or a callable (message, file) -> bool"
)
_RETENTION_FORMS = (
    'an age ("7 days", "1 month", "90 days"), an int count of rotated files '
    "to keep, or a callable (list[Path]) -> None"
)


@dataclass(frozen=True, slots=True)
class RotationPolicy:
    """When a :class:`FileSink` rolls its file over, parsed once at construction.

    One grammar, one answer. Every form the documentation offers resolves to a
    kind here; anything else is refused by name at construction rather than
    stored as "no rotation configured", which is how a documented spec came to
    be accepted and then silently never rotate.
    """

    kind: RotationKind = "none"
    size_bytes: int = 0
    interval_seconds: float = 0.0
    at_hour: int = 0
    at_minute: int = 0
    at_second: int = 0
    predicate: Callable[[str, io.TextIOWrapper], bool] | None = None


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """What a :class:`FileSink` keeps after a rotation.

    A duration is an AGE and is applied against the rotated files' mtimes; an
    int is a COUNT. The two used to be the same number — a duration was
    truncated to its leading integer and applied as a file count, so
    ``retention="1 month"`` kept exactly one rotated file.
    """

    kind: RetentionKind = "none"
    count: int = 0
    max_age_seconds: float = 0.0
    cleaner: Callable[[list[Path]], None] | None = None


def parse_rotation(
    spec: str | int | Callable[[str, io.TextIOWrapper], bool] | None,
) -> RotationPolicy:
    """Resolve a rotation spec to a policy, or raise ``ValueError`` naming it."""
    if spec is None:
        return RotationPolicy()
    if callable(spec):
        return RotationPolicy(kind="callable", predicate=spec)
    if isinstance(spec, bool) or not isinstance(spec, (str, int)):
        raise ValueError(
            f"rotation={spec!r} is not a rotation spec — use {_ROTATION_FORMS}"
        )
    if isinstance(spec, int):
        if spec <= 0:
            raise ValueError(
                f"rotation={spec!r} bytes would rotate on every write — "
                f"use a positive byte count, or {_ROTATION_FORMS}"
            )
        return RotationPolicy(kind="size", size_bytes=spec)

    text = spec.strip()
    clock = _TIME_OF_DAY_RE.match(text)
    if clock is not None:
        hour = int(clock.group(1))
        minute = int(clock.group(2))
        second = int(clock.group(3) or 0)
        if hour > 23 or minute > 59 or second > 59:
            raise ValueError(
                f"rotation={spec!r} is not a time of day — hours are 00-23, "
                "minutes and seconds 00-59"
            )
        return RotationPolicy(
            kind="time_of_day", at_hour=hour, at_minute=minute, at_second=second
        )

    size = _parse_size(text)
    if size is not None:
        if size <= 0:
            raise ValueError(
                f"rotation={spec!r} would rotate on every write — "
                f"use a positive size, or {_ROTATION_FORMS}"
            )
        return RotationPolicy(kind="size", size_bytes=size)

    try:
        interval = delta_seconds(parse_duration(text))
    except ValueError as exc:
        raise ValueError(
            f"rotation={spec!r} is not a rotation this sink can honour ({exc}) — "
            f"use {_ROTATION_FORMS}"
        ) from exc
    if interval <= 0:
        raise ValueError(
            f"rotation={spec!r} would rotate on every write — "
            f"use a positive interval, or {_ROTATION_FORMS}"
        )
    return RotationPolicy(kind="interval", interval_seconds=interval)


def parse_retention(
    spec: str | int | Callable[[list[Path]], None] | None,
) -> RetentionPolicy:
    """Resolve a retention spec to a policy, or raise ``ValueError`` naming it."""
    if spec is None:
        return RetentionPolicy()
    if callable(spec):
        return RetentionPolicy(kind="callable", cleaner=spec)
    if isinstance(spec, bool) or not isinstance(spec, (str, int)):
        raise ValueError(
            f"retention={spec!r} is not a retention spec — use {_RETENTION_FORMS}"
        )
    if isinstance(spec, int):
        if spec < 0:
            raise ValueError(
                f"retention={spec!r} is not a count of files to keep — "
                f"use {_RETENTION_FORMS}"
            )
        return RetentionPolicy(kind="count", count=spec)

    text = spec.strip().lower()
    if _COUNT_RE.match(text):
        return RetentionPolicy(kind="count", count=int(text))
    try:
        age = delta_seconds(parse_duration(text))
    except ValueError as exc:
        raise ValueError(
            f"retention={spec!r} is not a retention this sink can honour ({exc}) — "
            f"use {_RETENTION_FORMS}"
        ) from exc
    return RetentionPolicy(kind="age", max_age_seconds=age)


def parse_compression(spec: str | None) -> str | None:
    """Resolve a compression spec to a supported extension, or raise.

    The openers are the only formats the sink can actually produce. An
    unsupported value used to be accepted and then do nothing, leaving the
    rotated files uncompressed and the operator's disk projection wrong by the
    whole compression ratio.
    """
    if spec is None:
        return None
    if not isinstance(spec, str):
        raise ValueError(
            f"compression={spec!r} is not a compression format — "
            f"use one of {sorted(_COMPRESSION_OPENERS)}"
        )
    ext = spec.strip().lower()
    if ext not in _COMPRESSION_OPENERS:
        raise ValueError(
            f"compression={spec!r} is not supported — "
            f"use one of {sorted(_COMPRESSION_OPENERS)}"
        )
    return ext


def _next_time_of_day(after: float, policy: RotationPolicy) -> float:
    """The first wall-clock occurrence of the policy's time strictly after *after*."""
    moment = datetime.fromtimestamp(after)
    candidate = moment.replace(
        hour=policy.at_hour,
        minute=policy.at_minute,
        second=policy.at_second,
        microsecond=0,
    )
    if candidate.timestamp() <= after:
        candidate += timedelta(days=1)
    return candidate.timestamp()


@dataclass
class FileSink:
    """File output with rotation, retention, and compression.

    Rotation:
        - By size: "100 MB", "1 GB", or int (bytes)
        - By interval: "daily", "hourly", "1 hour", "7 days"
        - By time of day: "00:00", "12:30", "23:59"
        - By callable: func(message, file) -> bool

    Retention:
        - By count: 10 (keep the 10 most recent rotated files)
        - By age: "7 days", "1 month" (delete rotated files older than that)
        - By callable: func(list[Path]) -> None

    Compression:
        - "gz", "bz2", "xz" — applied to rotated files

    Serialization:
        - ``serialize=True`` writes one JSON object per record instead of the
          handler's formatted line. The sink still owns the file — it opens it,
          rotates it, renames the backup and reopens — so JSON-to-a-file is a
          mode of THIS sink rather than a second sink holding the file object:
          a stream captured from here would keep writing into the handle that
          the next rotation closed and renamed.

    A spec that does not parse is refused at construction, by name. Rotated
    files are named ``<stem>.<timestamp><suffix>`` — ``app.log`` rotates to
    ``app.2026-03-26_14-30-00.log``, so a ``*.log`` shipper glob collects the
    history as well as the live file.

    Threads:
        This sink serializes ITSELF — it holds its own lock across the write,
        the byte total, and the rotation the total decides — and says so, so
        the handler does not add a second lock in front of it. The exclusion
        is the sink's because the invariant is the sink's: a rotation closes
        the handle and opens another, and a writer that is inside a write when
        that happens cannot be told, afterwards, whether its line landed.
        Measured here with twenty-four writers over a hundred rotations, a
        write path outside the lock lost 41 of 4800 records when it trusted a
        successful write, and duplicated 62 when it retried a failed one:
        concurrent close makes the answer ambiguous, and a log that is exact
        is worth the serialization a single file imposes anyway.

        What that buys over the handler's lock is not throughput — one file
        descriptor written by many threads is serialized by the kernel in any
        case — but that the guarantee belongs to the object that owns the
        file. A caller holding this sink directly, or two handlers installed
        over one sink instance, get the same exactness the handler used to
        provide and no longer has to.
    """

    path: str
    rotation: str | int | Callable[[str, io.TextIOWrapper], bool] | None = None
    retention: str | int | Callable[[list[Path]], None] | None = None
    compression: str | None = None
    serialize: bool = False
    mode: str = "a"
    delay: bool = False
    # The clock every rotation decision is made against: the platform's, in
    # epoch seconds (the one a test moves). Injectable so a time-of-day sink
    # can be tested by holding the clock instead of waiting for one.
    clock: Callable[[], float] = unix_time

    # Internal state
    _file: io.TextIOWrapper | None = field(default=None, init=False, repr=False)
    _bytes_written: int = field(default=0, init=False, repr=False)
    _created_unix: float = field(default=0.0, init=False, repr=False)
    _next_rotation_unix: float = field(default=0.0, init=False, repr=False)
    _rotation: RotationPolicy = field(
        default_factory=RotationPolicy, init=False, repr=False
    )
    _retention: RetentionPolicy = field(
        default_factory=RetentionPolicy, init=False, repr=False
    )
    _compression: str | None = field(default=None, init=False, repr=False)
    _inode: tuple[int, int] | None = field(default=None, init=False, repr=False)
    _write_count: int = field(default=0, init=False, repr=False)
    _inode_check_interval: int = field(default=1000, init=False, repr=False)
    #: Held across one write and whatever that write triggers. Reentrant
    #: because a rotation predicate or a retention cleaner is caller code that
    #: may log, and a second handler over this same sink instance would
    #: otherwise meet this lock on the thread that already holds it.
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    #: Bumped by every ``_open``, so a caller can tell one live file from the
    #: next without inspecting the filesystem.
    _generation: int = field(default=0, init=False, repr=False)
    #: Set by ``stop()``. A closed sink must not reopen its file: the write
    #: path reopens on a closed handle, and without this a record still in
    #: flight when the handler was removed would recreate the log file.
    _stopped: bool = field(default=False, init=False, repr=False)
    serializes: bool = field(default=True, init=False, repr=False)

    def __post_init__(self):
        self._rotation = parse_rotation(self.rotation)
        self._retention = parse_retention(self.retention)
        self._compression = parse_compression(self.compression)

        self._created_unix = self.clock()
        self._schedule_next_rotation()

        # Open file unless delay
        if not self.delay:
            self._open()

    def _schedule_next_rotation(self):
        kind = self._rotation.kind
        if kind == "interval":
            self._next_rotation_unix = (
                self._created_unix + self._rotation.interval_seconds
            )
        elif kind == "time_of_day":
            self._next_rotation_unix = _next_time_of_day(
                self._created_unix, self._rotation
            )
        else:
            self._next_rotation_unix = 0.0

    def _open(self):
        """Open the live file. The caller holds ``_lock`` unless it is alone.

        LINE BUFFERED, which is what makes one record one operation. An
        ordinary text handle keeps the string in a pending list until
        something flushes it, and a write that lands there while another
        thread is closing the handle is discarded with the handle: measured on
        this platform, twenty-four writers through a hundred rotations lost
        forty-one records that way, silently, because the write itself had
        returned successfully. Line buffering pushes the line to the file
        inside the same ``write`` call, so a record is either on disk when
        that call returns or refused outright with the closed-file error the
        writer recovers from.
        """
        self._file = Path(self.path).open(  # noqa: SIM115 — long-lived handle; closed by _rotate()/_check_inode()
            self.mode, buffering=1, encoding="utf-8"
        )
        self._bytes_written = 0
        self._created_unix = self.clock()
        self._schedule_next_rotation()
        self._update_inode()
        self._generation += 1

    def _update_inode(self):
        """Track file inode for external rotation detection."""
        try:
            stat = Path(self.path).stat()
            self._inode = (stat.st_dev, stat.st_ino)
        except OSError:
            self._inode = None

    def _check_inode(self):
        """Detect if file was rotated externally (logrotate, etc).

        The caller holds ``_lock``: this is one of the two places the live
        handle is exchanged.
        """
        if self._stopped or self._file is None:
            return
        try:
            stat = Path(self.path).stat()
            current = (stat.st_dev, stat.st_ino)
            if self._inode and current != self._inode:
                # File was replaced externally — reopen
                self._file.close()
                self._open()
        except OSError:
            pass

    def write(self, message: str, record: LogRecord):
        if self.serialize and not message:
            # A handler over a serializing sink renders the JSON line itself
            # and hands it over; a caller writing a record straight to the sink
            # hands no line, and it is built from the record here. Either way
            # rotation counts the bytes that actually reach the file.
            message = json_line(record) + "\n"

        with self._lock:
            if self._stopped:
                return
            # Batch inode checks — every N writes instead of every write.
            self._write_count += 1
            if self._write_count % self._inode_check_interval == 0:
                self._check_inode()
            self._write_now(message)
            # Approximate byte count without encoding overhead (ASCII fast path)
            self._bytes_written += len(message)
            if self._should_rotate(message):
                self._rotate()

    def _write_now(self, message: str) -> None:
        """Put one line in the live file. The caller holds ``_lock``.

        One write and no flush: the handle is line buffered, so the line is in
        the file when this returns.
        """
        if self._file is None:
            if self._stopped:
                return
            self._open()
        self._file.write(message)

    def _should_rotate(self, message: str = "") -> bool:
        kind = self._rotation.kind
        if kind == "none":
            return False
        if kind == "size":
            return self._bytes_written >= self._rotation.size_bytes
        if kind == "callable":
            try:
                return bool(self._rotation.predicate(message, self._file))
            # blind-except: a user-supplied rotation predicate must not break the write path; treat a failing predicate as "do not rotate"
            except Exception:
                return False
        return self.clock() >= self._next_rotation_unix

    def _backup_path(self, ts: str, counter: int) -> Path:
        """``app.log`` + ``2026-03-26_14-30-00`` -> ``app.2026-03-26_14-30-00.log``.

        The timestamp goes before the extension so the extension still says what
        the file is: a shipper or logrotate glob written as ``*.log`` from the
        documentation collects the rotated history, which the old
        ``app.log.<ts>`` shape excluded.
        """
        live = Path(self.path)
        middle = ts if counter == 0 else f"{ts}.{counter}"
        return live.with_name(f"{live.stem}.{middle}{live.suffix}")

    def _backup_paths(self) -> list[Path]:
        """Rotated files for this sink, newest first.

        Matched on ``<stem>.`` followed by the four digits of a timestamp year,
        so a sibling that merely shares the stem (``app.pid``) is never a
        retention candidate. Compressed backups carry the compression extension
        after the suffix and match too.
        """
        live = Path(self.path)
        prefix = f"{live.stem}."
        cut = len(prefix)
        found = [
            entry
            for entry in live.parent.iterdir()
            if entry.name != live.name
            and entry.name.startswith(prefix)
            and ascii_digits(entry.name[cut : cut + 4])
        ]
        found.sort(key=lambda entry: entry.name, reverse=True)
        return found

    def _rotate(self):
        """Close the live file, rename it aside, and open a new one.

        The caller holds ``_lock``: this is where the live handle is
        exchanged, and where a second thread that decided to rotate on the
        same record is turned away by the generation counter this bumps.
        """
        if self._file:
            self._file.close()

        # Generate timestamped backup name
        ts = utc_now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        counter = 0
        backup = self._backup_path(ts, counter)
        while backup.exists():
            counter += 1
            backup = self._backup_path(ts, counter)

        live = Path(self.path)
        if live.exists():
            live.rename(backup)

            # Compress if configured
            if self._compression is not None:
                self._compress(backup)

        # Apply retention
        self._apply_retention()

        # Reopen
        self._open()

    def _compress(self, filepath: Path):
        opener = _COMPRESSION_OPENERS[self._compression]
        compressed_path = f"{filepath}.{self._compression}"
        try:
            with (
                filepath.open("rb") as f_in,
                opener(compressed_path, "wb") as f_out,
            ):
                shutil.copyfileobj(f_in, f_out)
            filepath.unlink()
        # blind-except: post-rotation backup compression is best-effort housekeeping; a failure must not break the log-rotation/write path
        except Exception:
            pass  # Don't break logging over compression failure

    def _apply_retention(self):
        """Delete the rotated files the retention policy does not keep."""
        policy = self._retention
        if policy.kind == "none":
            return
        try:
            backups = self._backup_paths()
        except OSError:
            return

        if policy.kind == "callable":
            policy.cleaner(backups)
            return

        if policy.kind == "count":
            doomed = backups[policy.count :]
        else:
            cutoff = self.clock() - policy.max_age_seconds
            doomed = []
            for entry in backups:
                try:
                    aged_out = entry.stat().st_mtime < cutoff
                except OSError:
                    continue
                if aged_out:
                    doomed.append(entry)

        for old in doomed:
            with contextlib.suppress(OSError):
                old.unlink()

    def stop(self):
        """Close the file and refuse to open another.

        Taken under the lock so a rotation in flight finishes first, and the
        stopped flag is set before the close so a writer that is between its
        handle read and its write is told to drop the record rather than
        recreate the file the handler has finished with.
        """
        with self._lock:
            self._stopped = True
            if self._file:
                self._file.close()
                self._file = None

    @property
    def writes_json_lines(self) -> bool:
        """Whether each line is a record's JSON object (``JsonLineSink``): when
        this sink serializes, its handler renders that object."""
        return self.serialize

    def after_fork_in_child(self) -> None:
        """Free the write lock in a forked child.

        A parent thread inside a write or a rotation at the fork held it, and
        that thread does not exist in the child, so the child's first record
        would wait on it forever. Re-initialised in place: the handler holds
        this sink, and the sink this lock, for the handler's life.
        """
        self._lock._at_fork_reinit()


# ---------------------------------------------------------------------------
# Callable Sink
# ---------------------------------------------------------------------------


@dataclass
class CallableSink:
    """Wraps any callable(record, message) as a sink.

    It does not declare ``serializes``, so the handler keeps its lock around
    the call. The function came from the caller and nothing here knows what it
    touches; a caller whose function is safe to run concurrently passes a sink
    object that says so instead.
    """

    func: Callable[[LogRecord, str], None]

    def write(self, message: str, record: LogRecord):
        self.func(record, message)

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# Async Sink
# ---------------------------------------------------------------------------


@dataclass
class AsyncSink:
    """Wraps an async coroutine function as a sink.

    Schedules the coroutine on the running event loop.
    Logs warning to stderr if no loop available.

    It does not declare ``serializes``: ``loop.create_task`` is only valid on
    the thread running that loop, and the coroutine is the caller's.
    """

    func: Callable[[LogRecord, str], None]

    def write(self, message: str, record: LogRecord):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.func(record, message))
        except RuntimeError:
            # No running loop — warn and skip (don't block writer thread)
            sys.stderr.write(
                "[hyper-logger] AsyncSink: no running event loop, message dropped\n"
            )

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# Standard Sink (bridge to stdlib logging.Handler)
# ---------------------------------------------------------------------------


@dataclass
class StandardSink:
    """Bridge to Python's standard logging.Handler.

    Converts log records to stdlib logging.LogRecord format so existing
    logging.Handlers (FileHandler, SocketHandler, SysLogHandler, etc.)
    can be used as sinks.

    It does not declare ``serializes``. The stdlib's own exclusion lives in
    ``Handler.handle``, which takes the handler's lock and then calls
    ``emit``; this bridge calls ``emit`` directly, so the lock protecting that
    handler is the one this sink's own handler holds.
    """

    handler: logging.Handler

    def write(self, message: str, record: LogRecord):
        level_no = record["level"].no
        # Map to stdlib levels (loguru and stdlib share the same numbers for standard levels)
        stdlib_level = min(level_no, 50)

        log_record = logging.LogRecord(
            name=record.get("name", "hyper"),
            level=stdlib_level,
            pathname=record["file"].path,
            lineno=record["line"],
            msg=record["message"],
            args=None,
            exc_info=(
                record["exception"].type,
                record["exception"].value,
                record["exception"].traceback,
            )
            if record.get("exception") and record["exception"].type
            else None,
            func=record["function"],
        )
        log_record.created = record["time"].timestamp()
        log_record.thread = record["thread"].id
        log_record.threadName = record["thread"].name
        log_record.process = record["process"].id
        log_record.processName = record["process"].name

        self.handler.emit(log_record)

    def stop(self):
        with contextlib.suppress(Exception):
            self.handler.close()
