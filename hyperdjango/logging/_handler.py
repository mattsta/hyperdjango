"""
Log handler — wraps a sink with level filtering, formatting, and thread-safe emission.

Features:
- Level threshold filtering
- Static or dynamic (callable) format strings
- Dict-based per-module filter support
- Reentrancy detection (prevents deadlock when logging from within a sink)
- Per-handler lock around the sink write, for a sink that does not serialize
  itself; a sink that does declares ``serializes = True`` and is written
  straight through
- Error interception (sink errors go to stderr, never crash the app)
- Stopped state tracking
- Format caching for precompiled templates
"""

import contextlib
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from string import Formatter
from typing import Protocol, runtime_checkable

from hyperdjango.immortal_compat import immortal, immortalize_values
from hyperdjango.logging._colorizer import colorize as _colorize_markup
from hyperdjango.logging._core import BUILTIN_LEVELS, Core, get_core
from hyperdjango.logging._jsonline import json_line
from hyperdjango.logging._native_compat import (
    allocate_thread_flag,
    log_format_time,
    release_thread_flag,
    thread_flag_enter,
    thread_flag_exit,
)
from hyperdjango.logging._record import NO_EXCEPTION, LogRecord

# ---------------------------------------------------------------------------
# Sink Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class SinkProtocol(Protocol):
    """Protocol for log sinks -- must implement write() and stop().

    Runtime-checkable so ``logger.add()`` can tell a SINK from a DESTINATION.
    Both answer ``write``; only a sink answers ``stop`` as well, and that pair
    is what separates ``logger.add(JsonSink(stream=f))`` — install this object
    — from ``logger.add(f)`` — build a sink around this stream. Before the
    distinction existed every sink instance fell through to the stream branch
    and was wrapped as one, which raised on the first record written.

    A sink MAY additionally declare ``serializes = True`` — see
    :class:`SelfSerialisingSink` — to say that its ``write`` is safe to call
    from several threads at once. That declaration is deliberately NOT one of
    the members required here: these two are what ``isinstance`` tests, and
    requiring a third would stop every sink written before it existed from
    being recognised as a sink at all.
    """

    def write(self, message: str, record: LogRecord) -> None: ...

    def stop(self) -> None: ...


@runtime_checkable
class SelfSerialisingSink(Protocol):
    """A sink that declares its own ``write`` safe to call concurrently.

    The handler holds one lock and takes it around every sink write, which
    makes emission a serialized critical section shared by every thread that
    logs: with twenty-four threads on one handler ``Handler.emit`` ran at
    twelve per cent of the machine's no-shared-state control, and the empty
    lock on its own measured 1.06x against a 5.43x control. The lock is there
    because a sink is a destination and two threads writing one destination
    can interleave a line.

    Whether they can is a property of the DESTINATION, not of the handler, and
    only the sink knows it. A sink whose write lands in one atomic call — one
    ``TextIOWrapper.write``, one ``list.append`` — or which takes whatever
    exclusion it needs itself, says so::

        class MySink:
            serializes = True

    and the handler stops wrapping that write in a lock nothing needs. A sink
    that does not say so keeps the lock, which is the safe default and what
    every sink written before this contract existed gets.

    Saying it promises three things, all of which the shipped sinks keep: a
    record arrives WHOLE, never interleaved with another thread's; it arrives
    EXACTLY ONCE; and whatever bookkeeping the sink does around the write —
    byte totals, rotation, reopening a file — is correct under the same
    concurrency. Neither shape promises anything about ORDER BETWEEN threads:
    two threads' records reach one destination in whichever order the two
    writes land, lock or no lock. Order within one thread is preserved by
    both, because that thread is inside ``emit`` for one record at a time.
    """

    serializes: bool


class BatchNotWritten(Exception):
    """A batch write failed before any of it reached the destination."""


@runtime_checkable
class BatchWritingSink(Protocol):
    """A sink that can take several rendered records in one call.

    The background writer drains what is queued in batches and hands each
    destination its share at once. A sink that answers ``write_many`` writes
    them the way one write of their joined text would — one stream write and
    one flush — where the record-at-a-time path costs a write(2) per record
    on a descriptor every record shares. The records arrive in the order they
    were logged, and the sink must keep that order. A sink without the method
    is written one record at a time, exactly as before.

    A sink that fails BEFORE writing any of the batch — a line it cannot
    encode or serialize — raises :class:`BatchNotWritten`, and the handler
    retries the lines one ``write`` at a time, so only the record that cannot
    be written is lost, as on the one-at-a-time path. Any other exception is
    reported once for the batch.
    """

    def write_many(self, lines: list[tuple[str, LogRecord]]) -> None: ...


@runtime_checkable
class JsonLineSink(Protocol):
    """A sink that writes each record as one JSON object per line.

    It says so with ``writes_json_lines`` (``JsonSink`` always, ``FileSink``
    when it serializes), and the handler over it renders that line — the one
    shape in :mod:`hyperdjango.logging._jsonline` — on the thread that logged,
    the way it renders a text line, instead of leaving the sink to build it on
    the writer thread. The sink writes the line it is handed.
    """

    writes_json_lines: bool


@runtime_checkable
class ForkAwareSink(Protocol):
    """A sink that owns a lock, and puts it right in a forked child.

    A thread of the parent that was inside this sink's write at the fork held
    its lock, and that thread does not exist in the child; the child's first
    write would wait on the lock forever. The handler asks every sink it holds
    once, in the child, before the child runs anything else.
    """

    def after_fork_in_child(self) -> None: ...


# ---------------------------------------------------------------------------
# Format templates with a time field
# ---------------------------------------------------------------------------

#: The native time formatter, PINNED: a handler whose template names the time
#: field calls it once per record, from whichever thread renders.
_format_time = immortal(log_format_time)

#: Kinds of piece a compiled template is made of.
_LITERAL = 0
_FIELDS = 1
_TIME = 2

#: One piece of a compiled template: its kind and its text — the literal
#: itself, a template of other fields for ``format_map``, or a time spec.
TemplatePiece = tuple[int, str]


def compile_time_fields(template: str) -> tuple[TemplatePiece, ...] | None:
    """Split ``template`` at every ``{time:SPEC}`` field, or None if it has none.

    ``format_map`` renders ``{time:%Y-%m-%d %H:%M:%S.%f}`` by calling the
    datetime's ``__format__``, which is ``strftime``: a time tuple built, the
    ``time`` module's function looked up through the import system and libc's
    ``strftime`` run, per record. That was most of what a line in the default
    format cost to render (1.9 of 2.5 us), and on twenty-four threads rendering
    at once it ran at 3 % of the machine's control. So a template that names
    the time field with a spec is cut into pieces once, here: the time fields,
    rendered by the native formatter where it can (:func:`render_template`),
    and the text between them, which is still ``format_map``'d as it was. A
    field with a conversion (``{time!r}``) or a nested spec is left inside the
    text. Returns None — render the template whole — when there is no such
    field, or when the template does not parse, so it fails at render exactly
    as ``format_map`` always made it fail.
    """
    try:
        parsed = list(Formatter().parse(template))
    except ValueError:
        return None
    pieces: list[TemplatePiece] = []
    pending: list[str] = []
    pending_has_field = False
    found = False
    for literal, name, spec, conversion in parsed:
        pending.append(literal.replace("{", "{{").replace("}", "}}"))
        if name is None:
            continue
        if name == "time" and spec and conversion is None and "{" not in spec:
            text = "".join(pending)
            if text:
                pieces.append((_FIELDS if pending_has_field else _LITERAL, text))
            pieces.append((_TIME, spec))
            pending = []
            pending_has_field = False
            found = True
            continue
        field_text = "{" + name
        if conversion:
            field_text += "!" + conversion
        if spec:
            field_text += ":" + spec
        pending.append(field_text + "}")
        pending_has_field = True
    if not found:
        return None
    text = "".join(pending)
    if text:
        pieces.append((_FIELDS if pending_has_field else _LITERAL, text))
    # A literal piece holds the ESCAPED text a format_map would have unescaped;
    # store what it renders to.
    return tuple(
        (kind, text.replace("{{", "{").replace("}}", "}") if kind == _LITERAL else text)
        for kind, text in pieces
    )


def render_template(pieces: tuple[TemplatePiece, ...], record: LogRecord) -> str:
    """The line a compiled template renders for ``record``.

    Byte for byte what ``template.format_map(record)`` writes: the time field
    comes from the native formatter, or from ``format(time, spec)`` for a
    value or spec it declines; everything else is ``format_map``. It raises
    what ``format_map`` would — a missing ``time`` is the same KeyError.
    """
    out: list[str] = []
    for kind, text in pieces:
        if kind == _LITERAL:
            out.append(text)
        elif kind == _FIELDS:
            out.append(text.format_map(record))
        else:
            when = record["time"]
            rendered = _format_time(when, text)
            out.append(format(when, text) if rendered is None else rendered)
    return "".join(out)


# ---------------------------------------------------------------------------
# Handler ID generation
# ---------------------------------------------------------------------------

_handler_id_counter = 0
_handler_id_lock = threading.Lock()
# In place in a forked child: a parent thread building a handler held it.
os.register_at_fork(after_in_child=_handler_id_lock._at_fork_reinit)


def _next_handler_id() -> int:
    global _handler_id_counter
    with _handler_id_lock:
        _handler_id_counter += 1
        return _handler_id_counter


# ---------------------------------------------------------------------------
# Per-thread emit state
# ---------------------------------------------------------------------------
#
# A handler is SHARED by every thread that logs, but its re-entrancy guard —
# "am I already inside this handler's emit, on THIS thread?" — is per (thread,
# handler), and it is read and written on every record. ``AccessLogMiddleware``
# emits one per request, so this is a per-request path in any served process.
#
# Every Python-level answer to "find this thread's entry through a shared
# object" reaches a shared CONTAINER, and on the free-threaded build that
# shared touch is the whole cost. Both candidates were measured on
# ``Handler.emit`` through one shared handler
# (``scripts/bench_thread_owned_state_scaling.py``, ``logger_emit_shared``): a
# ``get_ident()``-keyed table on the handler lost in every one of four
# interleaved rounds (-6.0% at one thread, -8.0% at eight, -11.7% at
# twenty-four) against a ``threading.local``, because the local's storage is
# per thread and only its handle is shared.
#
# Neither is what runs now. ``allocate_thread_flag`` hands out an index into a
# Zig ``threadlocal`` array — the calling thread's own storage, reached from
# the thread pointer, with no Python object and no reference count anywhere on
# the path — and ``thread_flag_enter`` TESTS AND TAKES it in one C call, so
# there is no window between asking and holding for a re-entrant record to slip
# through. Across eight threads the primitives bench measures that pair at 99M
# enter/exit per second, 6.01x, against 13M and 0.80x for the
# ``threading.local`` attribute read it replaces. One flag per handler is what
# keeps a sink that logs during its own write from being suppressed anywhere
# but on the handler it is writing to.


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


@dataclass
class Handler:
    """Wraps a sink with level filtering, formatting, and thread-safe emission.

    The emit() method is the hot path — called for every log record that
    passes the level check. Optimized for minimal overhead.
    """

    sink: SinkProtocol
    level_no: int
    format_str: str = ""
    format_fn: Callable[[LogRecord], str] | None = (
        None  # Dynamic format: callable(record) -> str
    )
    is_json: bool = False
    serialize: bool = False
    filter_fn: Callable[[LogRecord], bool] | None = None
    name: str = ""
    colorize: bool = False
    #: Whether this handler's records go to the background writer (True) or
    #: are written on the thread that logs them, before its call returns
    #: (False). Per handler: a synchronous handler stays synchronous while
    #: other handlers on the same core are queued.
    enqueue: bool = True
    id: int = field(default_factory=_next_handler_id)

    # Internal state (not constructor args for external use)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: This handler's re-entrancy flag, filled in by __post_init__ and handed
    #: back in stop(). Never passed in: an index two handlers shared would make
    #: each one's write suppress the other's.
    _emit_flag: int = field(default=-1, repr=False)
    _stopped: bool = field(default=False, repr=False)
    #: Whether this handler's lock goes around the sink write, decided once
    #: from the sink's own declaration in __post_init__ and read per record.
    #: Not a constructor argument: the answer belongs to the sink, and a
    #: handler that could be told otherwise would be a way to unlock a sink
    #: that never claimed to be safe.
    _write_needs_lock: bool = field(default=True, init=False, repr=False)
    #: Whether the sink takes a batch in one call (:class:`BatchWritingSink`),
    #: decided once in __post_init__ from what the sink answers.
    _writes_many: bool = field(default=False, init=False, repr=False)
    #: ``format_str`` cut at its time fields (:func:`compile_time_fields`), or
    #: None when it has none and is rendered whole. Decided once, here.
    _template: tuple[TemplatePiece, ...] | None = field(
        default=None, init=False, repr=False
    )
    #: Whether this handler's line is the record as JSON (:func:`json_line`):
    #: asked for (``is_json``/``serialize``) or declared by the sink
    #: (:class:`JsonLineSink`). Decided once, here.
    _renders_json: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        # Handler ids are handed out by a counter that never reuses one, so the
        # registry that owns the flag array sees a name it has not bound before
        # for every handler this process builds, and refuses a collision rather
        # than quietly giving two handlers one flag.
        self._emit_flag = allocate_thread_flag(f"logging.handler.{self.id}")
        # PINNED: one handler is shared by every thread that logs, and `emit`
        # reads the same three objects off it for every record — the handler
        # itself, its sink and its lock. On the free-threaded build each of
        # those is a reference count all of those threads share, and that is
        # what emission costs at width: one such read measures 24 M ops/sec on
        # one thread and 2.6 M across twenty-four, which is exactly where
        # `emit` lands. Taking the lock — a genuinely serialized section — is
        # three times CHEAPER than reading the attribute that names it.
        #
        # A handler is process-lifetime by construction: `add()` builds one and
        # it serves until `remove()`, so the pinned set is bounded by the number
        # of adds a process makes, which is a startup decision. What is never
        # freed is the Python object. The file, socket or thread a sink owns is
        # released by `stop()` when the handler is removed — deterministically,
        # regardless of when the object itself would have been collected — so
        # what a removed handler holds is a few hundred bytes and no external
        # resource.
        immortal(self)
        immortal(self.sink)
        immortal(self._lock)
        # The sink's own answer to "can two threads be inside my write at
        # once", asked ONCE here rather than per record. `isinstance` against
        # a data-member protocol is a presence test, so a sink that never
        # heard of the declaration answers False and keeps the lock; a sink
        # that declares it False keeps it too, which is why the value is read
        # and not merely the attribute's presence.
        self._write_needs_lock = not (
            isinstance(self.sink, SelfSerialisingSink) and self.sink.serializes is True
        )
        # Asked once for the same reason: whether a batch from the writer
        # reaches this sink as one call or as one call per record.
        self._writes_many = isinstance(self.sink, BatchWritingSink)
        self._renders_json = (
            self.is_json
            or self.serialize
            or (
                isinstance(self.sink, JsonLineSink)
                and self.sink.writes_json_lines is True
            )
        )
        if self.format_str:
            self._template = compile_time_fields(self.format_str)
            # Pinned with its pieces and their text: read per record, from
            # every thread that renders through this handler.
            immortalize_values({"template": self._template})

    def _get_level_color(self, record: LogRecord) -> str:
        """Get the ANSI color escape for the record's log level."""
        level_name = record["level"].name
        core = get_core()
        lvl = core.levels.get(level_name) or BUILTIN_LEVELS.get(level_name)
        return lvl.color if lvl else ""

    def emit(self, record: LogRecord):
        """Emit a log record to this handler's sink.

        Checks level, applies filter, formats message, appends exception
        traceback, and writes to sink with reentrancy protection.
        """
        # Level check (fast path — no lock needed for int comparison)
        if record["level"].no < self.level_no:
            return

        # Reentrancy guard: one native call that TESTS and TAKES this thread's
        # flag for this handler. False means this thread is already inside —
        # a sink (or a filter, or a format callable) that logs while this
        # handler is writing — so the record is dropped HERE and nowhere else:
        # every other handler has its own flag and still receives it.
        if not thread_flag_enter(self._emit_flag):
            return
        try:
            message = self._render(record)
            if message is None:
                return

            # A sink that serializes itself is written straight through: the
            # handler's lock would add a second serialized section in front of
            # the one the destination already has, and that one is shared by
            # every thread that logs to this handler. `_stopped` is read
            # either way — a record whose message was built before `stop()`
            # ran must not reach a sink that has closed its file.
            if self._write_needs_lock:
                with self._lock:
                    if self._stopped:
                        return
                    try:
                        self.sink.write(message, record)
                    # blind-except: a sink write failure (disk full, broken pipe, etc.) must not propagate out of emit and break the caller; error is reported to stderr
                    except Exception as e:
                        sys.stderr.write(
                            f"[hyper-logger] Sink error in '{self.name}': {e}\n"
                        )
            elif not self._stopped:
                try:
                    self.sink.write(message, record)
                # blind-except: a sink write failure (disk full, broken pipe, etc.) must not propagate out of emit and break the caller; error is reported to stderr
                except Exception as e:
                    sys.stderr.write(
                        f"[hyper-logger] Sink error in '{self.name}': {e}\n"
                    )
        finally:
            thread_flag_exit(self._emit_flag)

    def prepare(self, record: LogRecord) -> str | None:
        """The line this handler will write for ``record``, rendered now.

        The first half of :meth:`emit`, on the thread that renders — the one
        that logged while the writer is saturated, the draining one otherwise:
        level, re-entrancy guard, filter, format, colour, traceback or JSON
        object. None when this handler takes nothing from the record — below
        its level, filtered, stopped, or re-entered from its own filter or
        format callable on this thread. The line is written later by
        :meth:`write_prepared`.
        """
        if record["level"].no < self.level_no or self._stopped:
            return None
        if not thread_flag_enter(self._emit_flag):
            return None
        try:
            return self._render(record)
        finally:
            thread_flag_exit(self._emit_flag)

    def write_prepared(self, lines: list[tuple[str, LogRecord]]) -> None:
        """Write lines :meth:`prepare` rendered, in order, as one write where
        the sink allows.

        The background writer's half of :meth:`emit`: the sink's
        ``write_many`` for a :class:`BatchWritingSink`, one ``write`` per line
        otherwise, under this handler's lock when the sink needs it, and
        nothing once the handler is stopped. The re-entrancy guard is not
        taken: nothing is rendered here, and a sink that logs while writing
        only queues a record for a later drain — which the guard would have
        dropped for this handler.
        """
        if self._write_needs_lock:
            with self._lock:
                if not self._stopped:
                    self._write_lines(lines)
        elif not self._stopped:
            self._write_lines(lines)

    def emit_many(self, records: list[LogRecord]) -> None:
        """Emit several records, in order, as one write where the sink allows.

        The background writer's path: it hands each destination its share of
        a drained batch. Every record is judged, filtered and rendered exactly
        as :meth:`emit` would; what differs is only the write. A
        :class:`BatchWritingSink` gets the rendered lines in one call — one
        stream write and one flush for the batch — and any other sink gets
        them one ``write`` at a time, which is what :meth:`emit` would have
        done record by record. The re-entrancy guard and the handler's lock,
        where the sink needs it, are taken once around the whole batch.
        """
        if not thread_flag_enter(self._emit_flag):
            return
        try:
            lines: list[tuple[str, LogRecord]] = []
            level_no = self.level_no
            for record in records:
                if record["level"].no < level_no:
                    continue
                message = self._render(record)
                if message is not None:
                    lines.append((message, record))
            if not lines:
                return
            if self._write_needs_lock:
                with self._lock:
                    if not self._stopped:
                        self._write_lines(lines)
            elif not self._stopped:
                self._write_lines(lines)
        finally:
            thread_flag_exit(self._emit_flag)

    def _write_lines(self, lines: list[tuple[str, LogRecord]]) -> None:
        """Write rendered lines to the sink: at once if it can, else one by one.

        A batch the sink refused before writing any of it
        (:class:`BatchNotWritten`) is retried one line at a time, so only the
        record that cannot be written is reported and lost, as it would have
        been on the one-at-a-time path. Any other failure is reported once for
        the batch.
        """
        sink = self.sink
        if self._writes_many:
            try:
                sink.write_many(lines)
                return
            except BatchNotWritten:
                pass
            # blind-except: a sink write failure (disk full, broken pipe, etc.) must not propagate out of the writer thread; error is reported to stderr
            except Exception as e:
                sys.stderr.write(f"[hyper-logger] Sink error in '{self.name}': {e}\n")
                return
        for message, record in lines:
            try:
                sink.write(message, record)
            # blind-except: a sink write failure (disk full, broken pipe, etc.) must not stop the rest of the batch; error is reported to stderr
            except Exception as e:
                sys.stderr.write(f"[hyper-logger] Sink error in '{self.name}': {e}\n")

    def _render(self, record: LogRecord) -> str | None:
        """The line this handler writes for ``record``, or None if filtered.

        Filter, format (raw, JSON, callable or template), colorize, attach the
        traceback, end with a newline. The caller holds this handler's
        re-entrancy flag: a filter or format callable that logs is inside it.
        """
        if self.filter_fn is not None and not self.filter_fn(record):
            return None

        # A JSON handler's line is the record as one JSON object — raw or not,
        # with no colour and with any traceback inside the object — rendered
        # here like a text line rather than left to its sink on the writer.
        if self._renders_json:
            return json_line(record) + "\n"

        # Format the message
        if record.get("_raw"):
            message = record["message"]
        elif self.format_fn is not None:
            try:
                fmt = self.format_fn(record)
                message = fmt.format_map(record)
            # blind-except: a user-supplied format_fn must not break emission; fall back to a plain message and report the error to stderr
            except Exception as e:
                message = f"[{record['level'].name}] {record['message']}"
                sys.stderr.write(f"[hyper-logger] Format error: {e}\n")
        else:
            template = self._template
            try:
                if template is None:
                    message = self.format_str.format_map(record)
                else:
                    message = render_template(template, record)
            except KeyError, IndexError, ValueError, AttributeError:
                message = f"[{record['level'].name}] {record['message']}"

        # Convert color markup tags (<green>, <level>, etc.) to ANSI codes
        if self.colorize and message:
            level_color = self._get_level_color(record)
            message = _colorize_markup(message, level_color)

        # Append exception traceback if present
        exc = record.get("exception")
        # `exc is not NO_EXCEPTION` first: the record of every line that carries
        # no exception holds that one pinned object, and asking it `bool()`
        # runs RecordException.__bool__, a Python call per record.
        if exc is not None and exc is not NO_EXCEPTION and exc.type is not None:
            try:
                tb_str = str(exc)
                if tb_str:
                    message = message.rstrip("\n") + "\n" + tb_str
            # blind-except: rendering a captured exception's traceback must not break emission of the log line itself; message is emitted without the traceback
            except Exception:
                pass  # Don't let traceback formatting break logging

        # Ensure trailing newline
        if not message.endswith("\n"):
            message += "\n"
        return message

    def after_fork_in_child(self) -> None:
        """Free, in a forked child, the locks a parent thread held at the fork.

        The handler's own lock is re-initialised in place (it is pinned), and
        a sink that owns a lock of its own is asked to do the same. Called by
        the core, for every handler it holds, before the child runs anything.
        """
        self._lock._at_fork_reinit()
        if isinstance(self.sink, ForkAwareSink):
            self.sink.after_fork_in_child()

    def stop(self):
        """Stop this handler and clean up the sink, and hand back its flag.

        Idempotent, and it has to be: the flag array is bounded and shared with
        every other consumer in the process, so releasing one index twice would
        eventually hand the same flag to two live handlers. Every path that
        reaches here — ``logger.remove(id)``, ``logger.remove()``,
        ``logger.configure(handlers=...)`` — holds the core lock while it does,
        so the check and the set below are not racing another remover.

        The lock this handler may take around a sink write is deliberately NOT
        taken here: ``remove()`` must not block behind a sink that is slow or
        parked, and a record already past the guard has its message built and
        will find ``_stopped`` set before it writes. A sink that serializes
        itself is written without that lock at all, so that same ``_stopped``
        read is the whole of what stands between a record in flight and a
        destination this call is closing — which is why a sink that can reopen
        its destination must refuse to reopen it once stopped.
        """
        if self._stopped:
            return
        self._stopped = True
        with contextlib.suppress(Exception):
            self.sink.stop()
        release_thread_flag(self._emit_flag)


# ---------------------------------------------------------------------------
# Dict-based filter factory
# ---------------------------------------------------------------------------


def make_dict_filter(
    filter_dict: dict[str, str | int | bool], core: Core
) -> Callable[[LogRecord], bool]:
    """Convert a dict filter to a callable.

    Dict maps module names to minimum levels:
        {"": "DEBUG", "noisy_lib": "WARNING", "secret": False}

    Empty string "" is the default. False disables entirely.
    """
    resolved: dict[str, int] = {}
    for module, level in filter_dict.items():
        if isinstance(level, bool):
            resolved[module] = 0 if level else 999
        elif isinstance(level, str):
            lvl = core.levels.get(level.upper())
            resolved[module] = lvl.no if lvl else 0
        elif isinstance(level, int):
            resolved[module] = level
        else:
            resolved[module] = 0

    default_level = resolved.get("", 0)

    def _filter(record: LogRecord) -> bool:
        name = record.get("name", "") or ""
        # Find most specific module match
        best_match_len = 0
        threshold = default_level
        for mod, lvl in resolved.items():
            if mod and name.startswith(mod) and len(mod) > best_match_len:
                best_match_len = len(mod)
                threshold = lvl
        return record["level"].no >= threshold

    return _filter
