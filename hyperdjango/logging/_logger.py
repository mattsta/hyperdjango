"""
Logger — the main user-facing interface.

Wraps Core (shared state) with per-instance options (extra, patchers,
exception, depth, lazy, raw, capture). Each bind/opt/patch call returns
a new Logger with modified options, leaving the original unchanged.

This is the loguru-compatible API surface:
- logger.info/debug/warning/error/critical/trace/success/log/exception
- logger.add/remove/level/enable/disable/configure
- logger.bind/opt/contextualize/patch
- logger.complete/shutdown
"""

import functools
import inspect
import io
import logging
import multiprocessing
import sys
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import TracebackType
from typing import TextIO

# Log helpers: native hot-path acceleration when built, identical Python
# fallbacks otherwise (see _native_compat — the bootstrap boundary).
from hyperdjango.immortal_compat import immortal, immortalize_values
from hyperdjango.logging._colorizer import decolorize_format
from hyperdjango.logging._core import (
    START_TIME,
    THREAD_BUFFER_BOUND,
    THREAD_LOG_SLOT,
    Core,
    Level,
    _monotonic_ns,
    get_core,
    log_context,
    thread_log,
)
from hyperdjango.logging._handler import Handler, SinkProtocol, make_dict_filter
from hyperdjango.logging._native_compat import (
    log_basename as _native_basename,
)
from hyperdjango.logging._native_compat import (
    log_module_name as _native_module_name,
)
from hyperdjango.logging._native_compat import pin_class
from hyperdjango.logging._native_compat import (
    thread_slot_get as _thread_slot_get,
)
from hyperdjango.logging._native_compat import (
    utc_now as _utc_now,
)
from hyperdjango.logging._record import (
    NO_EXCEPTION,
    LogRecord,
    RecordException,
    RecordFile,
    RecordLevel,
    RecordProcess,
    RecordThread,
)
from hyperdjango.logging._sinks import (
    AsyncSink,
    CallableSink,
    ConsoleSink,
    FileSink,
    JsonSink,
    StandardSink,
)
from hyperdjango.types import LogExtra

# ---------------------------------------------------------------------------
# Default format
# ---------------------------------------------------------------------------

DEFAULT_FORMAT = (
    "<green>{time:%Y-%m-%d %H:%M:%S.%f}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)

# Plain (no color markup) for non-tty or for fallback
PLAIN_FORMAT = (
    "{time:%Y-%m-%d %H:%M:%S.%f} | {level: <8} | {name}:{function}:{line} - {message}"
)

#: What ``add()`` accepts as its destination: either a DESTINATION it builds a
#: sink around, or a SINK INSTANCE it installs as given.
SinkArgument = (
    TextIO
    | str
    | SinkProtocol
    | logging.Handler
    | Callable[[LogRecord, str], None]
    | None
)

# ---------------------------------------------------------------------------
# File policy arguments — rotation, retention, compression
# ---------------------------------------------------------------------------

#: The ``add()`` arguments that describe a FILE's lifecycle. ``add()`` can only
#: honour them by constructing the FileSink itself, which it does for exactly
#: one sink form: a path. Every other form — a stream, a sink instance, a
#: callable, a stdlib handler — has no file for them to name.
FILE_POLICY_ARGUMENTS: tuple[str, str, str] = ("rotation", "retention", "compression")


def _activation_order(rule: tuple[str, bool]) -> int:
    """Sort key for module activation rules: the longest prefix first, so the
    most specific rule is the one a module name meets first."""
    return -len(rule[0])


def describe_sink_form(sink: SinkArgument) -> str:
    """Name the sink form ``add()`` resolves ``sink`` to, for error messages.

    The description is the SHAPE of the argument, not its value, because the
    refusal it appears in is about what that shape can carry: a stream has no
    file to rotate whatever stream it is.
    """
    if isinstance(sink, SinkProtocol):
        return f"the sink instance {type(sink).__name__}"
    if sink == "json":
        return 'the JSON sink add() builds for "json"'
    if sink is None or sink is sys.stderr or sink is sys.stdout:
        return "the console sink add() builds for a stream"
    if isinstance(sink, logging.Handler):
        return f"the stdlib handler bridge for {type(sink).__name__}"
    if callable(sink):
        return "the callable sink add() builds for a function"
    return "the console sink add() builds for a file-like object"


# The process object every record reads its pid and name from. Pinned so that
# read is not a reference count every logging thread shares; it is the
# process's own object and lives exactly as long. A multiprocessing child that
# replaces it after this import reads an ordinary one — correct, only slower.
immortal(multiprocessing.current_process())


# ---------------------------------------------------------------------------
# Catcher — what logger.catch returns
# ---------------------------------------------------------------------------


@dataclass(slots=True, init=False)
class Catcher:
    """One rule for a raised exception: log it, then decide what the caller sees.

    ``logger.catch`` returns one of these, and the same object answers all
    three spellings the API offers — ``@logger.catch``, ``@logger.catch(...)``
    and ``with logger.catch(...):`` — because a decorator that wraps a call in
    ``with self:`` and a bare ``with`` block are the same statement. That is
    also why the decision lives in :meth:`__exit__` alone: there is exactly one
    place that chooses between swallowing and re-raising, so the two forms can
    never answer differently.

    ``reraise=True`` logs and then lets the exception through; ``default`` is
    what a decorated call returns when one was swallowed; ``exclude`` names
    exception types that pass through untouched and unlogged; ``onerror`` is
    handed the exception after it is logged and before it is re-raised.
    """

    logger: Logger
    exception: type[BaseException] | tuple[type[BaseException], ...]
    level: str
    message: str
    reraise: bool
    onerror: Callable[[BaseException], None] | None
    exclude: type[BaseException] | tuple[type[BaseException], ...] | None
    # The value a decorated call returns when the exception was swallowed. It
    # stands in for whatever the wrapped function returns, which this class
    # cannot know, so there is no type narrower than "the object the caller
    # chose" to give it.
    default: object
    #: Frames between the emitting call and the site the record should name.
    #: 1 reaches the frame holding a ``with`` block; the decorator raises it by
    #: one to step over its own wrapper and reach the call site.
    frame_depth: int

    def __init__(
        self,
        logger: Logger,
        exception: type[BaseException] | tuple[type[BaseException], ...] = Exception,
        level: str = "ERROR",
        message: str = "An error occurred",
        reraise: bool = False,
        onerror: Callable[[BaseException], None] | None = None,
        exclude: type[BaseException] | tuple[type[BaseException], ...] | None = None,
        default: object = None,
        frame_depth: int = 1,
    ) -> None:
        # Written out (``init=False``): ``with logger.catch():`` builds one per
        # entry, and a generated constructor reads every default through a
        # closure cell shared by every thread that enters one.
        self.logger = logger
        self.exception = exception
        self.level = level
        self.message = message
        self.reraise = reraise
        self.onerror = onerror
        self.exclude = exclude
        self.default = default
        self.frame_depth = frame_depth

    def _emit(self, exc: BaseException) -> None:
        """Log *exc* at this catcher's level, traceback attached.

        The exception is passed by value rather than read from
        ``sys.exc_info()`` so the record carries the exception this catcher
        decided about, whatever else is in flight on the thread.
        """
        name = self.level.upper()
        level = self.logger._core.levels.get(name)
        self.logger.opt(exception=exc, depth=self.frame_depth)._log(
            name,
            level.no if level is not None else 40,
            self.message,
            (),
            {},
        )

    def __enter__(self) -> Catcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> bool:
        if exc_type is None:
            return False
        if not issubclass(exc_type, self.exception):
            return False
        if self.exclude is not None and issubclass(exc_type, self.exclude):
            return False

        self._emit(exc_value)

        if self.onerror is not None:
            self.onerror(exc_value)

        return not self.reraise

    def __call__(self, func: Callable[..., object]) -> Callable[..., object]:
        """Wrap *func* so a call to it runs under this catcher."""
        # One frame deeper than the ``with`` form: the record should name the
        # site that called the decorated function, not the wrapper.
        catcher = replace(self, frame_depth=self.frame_depth + 1)

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                with catcher:
                    return await func(*args, **kwargs)
                # Reached only when __exit__ swallowed the exception.
                return catcher.default

            return async_wrapper

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            with catcher:
                return func(*args, **kwargs)
            # Reached only when __exit__ swallowed the exception.
            return catcher.default

        return sync_wrapper


# ---------------------------------------------------------------------------
# Logger
# ---------------------------------------------------------------------------


#: What ``opt(exception=...)`` accepts and a Logger carries until a record
#: resolves it.
ExceptionOption = (
    bool | BaseException | tuple[type[BaseException] | None, BaseException | None, None]
)


@dataclass(init=False)
class Logger:
    """Production structured logger with loguru-compatible API.

    Non-blocking: records queued to background writer thread (configurable).
    Thread-safe: shared Core protected by lock, per-handler reentrancy guard.
    Async-safe: contextvars for request-scoped data.
    Immutable options: bind/opt/patch return new Logger, never mutate.

    ``bind()`` builds one of these per call, and a handler that binds a
    request id does so per request, so the constructor is written out
    (``init=False``): a generated one reads each ``default_factory`` through a
    closure cell of the function that compiled it, one cell per class shared
    by every thread that binds. Neither the bound extra nor the patchers are
    ever mutated after construction — ``bind``/``opt``/``patch`` build new
    ones — so a derived logger shares its parent's rather than copying them,
    and the patchers are a tuple.
    """

    _core: Core
    _extra: LogExtra
    _patchers: tuple[Callable[[LogRecord], None], ...]
    _exception: ExceptionOption | None
    _depth: int
    _lazy: bool
    _raw: bool
    _capture: bool

    def __init__(
        self,
        _core: Core | None = None,
        _extra: LogExtra | None = None,
        _patchers: tuple[Callable[[LogRecord], None], ...] = (),
        _exception: ExceptionOption | None = None,
        _depth: int = 0,
        _lazy: bool = False,
        _raw: bool = False,
        _capture: bool = True,
    ) -> None:
        self._core = get_core() if _core is None else _core
        self._extra = {} if _extra is None else _extra
        self._patchers = _patchers
        self._exception = _exception
        self._depth = _depth
        self._lazy = _lazy
        self._raw = _raw
        self._capture = _capture

    # --- Sink management ---

    def add(
        self,
        sink: SinkArgument = None,
        *,
        level: str | int = "DEBUG",
        format: str | Callable[[LogRecord], str] = "",
        filter: Callable[[LogRecord], bool] | dict[str, str | int | bool] | None = None,
        colorize: bool | None = None,
        serialize: bool = False,
        enqueue: bool = True,
        rotation: str | int | Callable[[str, io.TextIOWrapper], bool] | None = None,
        retention: str | int | None = None,
        compression: str | None = None,
    ) -> int:
        """Add a logging sink.

        Args:
            sink: Output destination, or a sink that already has one:
                - None or sys.stderr: Console (default)
                - sys.stdout: Console to stdout
                - str: File path
                - callable: func(record, message)
                - async callable: coroutine(record, message)
                - "json": Structured JSON to stderr
                - logging.Handler: Stdlib handler bridge
                - a sink instance (ConsoleSink/JsonSink/FileSink or any other
                  SinkProtocol implementer): installed as the handler's sink,
                  never wrapped.
            level: Minimum level (name or int).
            format: Format template or callable(record) -> str.
                Default uses color markup for tty, plain otherwise.
            filter: callable(record)->bool, or dict {"module": "LEVEL"}.
            colorize: Force color on/off (None=auto-detect).
            serialize: Output as structured JSON. With a path it makes the file
                sink write JSON lines, so rotation/retention/compression still
                apply. With a sink instance it is only accepted for a JsonSink,
                which already writes them; any other sink instance is refused
                rather than wrapped in a second writer.
            enqueue: Hand this handler's records to the background writer
                (default True): the caller pays only the record and an append.
                False writes them on the calling thread before the call
                returns — for a sink read straight after logging, such as a
                test's capture list — while every other handler stays queued.
            rotation: File rotation: "100 MB", "daily", int (bytes), callable.
                Only for a path sink — refused for every other sink form.
            retention: File retention: int (count) or "7 days". Path sinks only.
            compression: Compress rotated: "gz", "bz2", "xz". Path sinks only.

        Returns:
            Handler ID for removal via remove().

        Raises:
            ValueError: serialize=True with a sink instance that is not a
                JsonSink, which no shape of this call can honour; or
                rotation/retention/compression with a sink form that is not a
                path, for which there is no file to apply them to.
        """
        core = self._core

        # rotation/retention/compression reach a sink at exactly one place: the
        # FileSink add() constructs from a path. Passing them with any other
        # sink form used to be accepted and then dropped on the floor, so a
        # process asking for a 10 MB cap wrote until the disk filled and said
        # nothing. Refuse before anything is resolved or registered.
        if rotation is not None or retention is not None or compression is not None:
            builds_file_sink = isinstance(sink, str) and sink != "json"
            if not builds_file_sink:
                named = ", ".join(
                    name
                    for name, value in zip(
                        FILE_POLICY_ARGUMENTS,
                        (rotation, retention, compression),
                        strict=True,
                    )
                    if value is not None
                )
                raise ValueError(
                    f"{named} describes a file's lifecycle and add() can only "
                    f"apply it by building the file sink itself, which it does "
                    f"for a path. The sink here is {describe_sink_form(sink)}, "
                    f"which owns no file add() rotates. Pass a path — "
                    f'logger.add("app.log", {named.split(", ")[0]}=...) — or, '
                    f"for a FileSink instance, give the policy to the "
                    f"FileSink(...) constructor, which applies it."
                )

        # Resolve level
        if isinstance(level, str):
            lvl = core.levels.get(level.upper())
            level_no = lvl.no if lvl else 0
        else:
            level_no = level

        # Resolve filter
        filter_fn = None
        if callable(filter) and not isinstance(filter, dict):
            filter_fn = filter
        elif isinstance(filter, dict):
            filter_fn = make_dict_filter(filter, core)

        # Resolve format
        format_str = ""
        format_fn = None
        if callable(format):
            format_fn = format
        elif isinstance(format, str) and format:
            format_str = format
        # else: use default based on colorize detection

        # Resolve sink + determine if colorize
        is_json = serialize or sink == "json"
        sink_name = repr(sink)
        auto_colorize = False

        if isinstance(sink, SinkProtocol):
            # A sink INSTANCE is the writer for its destination, already
            # constructed and already owning whatever it writes to. It is
            # installed as-is and never wrapped: a second sink over the same
            # destination is two writers on one file or stream.
            if serialize and not isinstance(sink, JsonSink):
                raise ValueError(
                    f"serialize=True cannot be honoured for the sink instance "
                    f"{sink!r}: a sink instance is the one writer for its "
                    "destination and add() will not wrap it. Pass "
                    "JsonSink(stream=...), which already writes JSON lines; or "
                    "pass the destination itself — a path or a stream — and let "
                    "add() build the sink."
                )
            # A JsonSink builds its line from the record and ignores the
            # message, so the handler is told not to format one whether or not
            # serialize= was also passed. The two spellings are the same
            # request, and neither adds a second writer.
            is_json = isinstance(sink, JsonSink)
            actual_sink = sink
            sink_name = type(sink).__name__
            if not format_str and not format_fn:
                format_str = DEFAULT_FORMAT if colorize else PLAIN_FORMAT
        elif isinstance(sink, str) and sink != "json":
            actual_sink = FileSink(
                path=sink,
                rotation=rotation,
                retention=retention,
                compression=compression,
                serialize=is_json,
            )
            sink_name = sink
            if not format_str and not format_fn:
                format_str = PLAIN_FORMAT
        elif is_json:
            stream = sys.stderr if sink in (None, "json") else sink
            actual_sink = JsonSink(stream=stream)
            sink_name = "json"
        elif sink is None or sink is sys.stderr or sink is sys.stdout:
            stream = sink if sink in (sys.stderr, sys.stdout) else sys.stderr
            auto_colorize = hasattr(stream, "isatty") and stream.isatty()
            do_colorize = colorize if colorize is not None else auto_colorize
            actual_sink = ConsoleSink(stream=stream, colorize=do_colorize)
            sink_name = "stderr" if stream is sys.stderr else "stdout"
            if not format_str and not format_fn:
                format_str = DEFAULT_FORMAT if do_colorize else PLAIN_FORMAT
        elif hasattr(sink, "emit") and hasattr(sink, "handle"):
            # stdlib logging.Handler
            if isinstance(sink, logging.Handler):
                actual_sink = StandardSink(handler=sink)
                sink_name = f"stdlib:{type(sink).__name__}"
                if not format_str and not format_fn:
                    format_str = "{message}"  # Handler does its own formatting
        elif inspect.iscoroutinefunction(sink):
            actual_sink = AsyncSink(func=sink)
            # dynamic-attr: sink is an arbitrary user-supplied callable (function, partial, or callable object) — __name__ is not guaranteed
            sink_name = f"async:{getattr(sink, '__name__', '?')}"
            if not format_str and not format_fn:
                format_str = PLAIN_FORMAT
        elif callable(sink):
            actual_sink = CallableSink(func=sink)
            # dynamic-attr: sink is an arbitrary user-supplied callable (function, partial, or callable object) — __name__ is not guaranteed
            sink_name = f"callable:{getattr(sink, '__name__', '?')}"
            if not format_str and not format_fn:
                format_str = PLAIN_FORMAT
        else:
            # Assume file-like object
            actual_sink = ConsoleSink(stream=sink, colorize=colorize or False)
            sink_name = repr(sink)
            if not format_str and not format_fn:
                format_str = PLAIN_FORMAT

        # Strip color markup from format if not colorizing
        if format_str and not (colorize or auto_colorize):
            format_str = decolorize_format(format_str)

        handler = Handler(
            sink=actual_sink,
            level_no=level_no,
            format_str=format_str,
            format_fn=format_fn,
            is_json=is_json,
            serialize=serialize,
            filter_fn=filter_fn,
            name=sink_name,
            colorize=colorize or auto_colorize,
            enqueue=enqueue,
        )

        with core.lock:
            core.handlers[handler.id] = handler
            core.publish_handlers()

        if enqueue:
            core.ensure_writer()

        return handler.id

    def remove(self, handler_id: int = None):
        """Remove handler by ID. If no ID, remove ALL handlers."""
        core = self._core
        with core.lock:
            if handler_id is None:
                for h in core.handlers.values():
                    h.stop()
                core.handlers.clear()
            else:
                handler = core.handlers.pop(handler_id, None)
                if handler:
                    handler.stop()
            core.publish_handlers()

    # --- Level management ---

    def level(
        self, name: str, no: int = None, color: str = "", icon: str = " "
    ) -> Level | None:
        """Add/update/get a custom log level.

        Add:    logger.level("AUDIT", no=35, color="\\033[35m", icon="📋")
        Get:    logger.level("INFO")
        Update: logger.level("WARNING", no=30, icon="⚠")
        """
        core = self._core
        if no is not None:
            lvl = Level(name, no, color, icon)
            with core.lock:
                core.levels[name] = lvl
                core._rebuild_levels_lookup()
            return lvl
        return core.levels.get(name)

    # --- Module activation ---

    def enable(self, name: str):
        """Enable logging for a module and its children."""
        self._set_activation(name, True)

    def disable(self, name: str):
        """Disable logging for a module and its children."""
        self._set_activation(name, False)

    def _set_activation(self, name: str, enabled: bool) -> None:
        """Make ``name`` and its children enabled or disabled.

        The rule list is rebuilt aside and then written into the core's own
        list in one slice assignment. The list object is the one ``pin()``
        pinned and the one every reader iterates; rebinding the attribute
        instead would leave the pinned object stale and put an ordinary list
        on the read every uncached module decision makes. A reader iterating
        while the slice is replaced may compute a decision from a mix of the
        two lists, but it stamps that decision with the cache version it read
        first, and the ``clear()`` after the replacement retires that version,
        so the decision is never trusted.
        """
        core = self._core
        prefix = name + "."
        with core.lock:
            rules = [entry for entry in core.activation_list if entry[0] != prefix]
            rules.insert(0, (prefix, enabled))
            rules.sort(key=_activation_order)
            core.activation_list[:] = rules
            core.enabled_cache.clear()

    # --- Bulk configuration ---

    def configure(
        self,
        *,
        handlers: list[dict[str, str | int | bool]] = None,
        levels: list[dict[str, str | int]] = None,
        extra: LogExtra = None,
        patcher: Callable[[LogRecord], None] = None,
        activation: list[tuple[str, bool]] = None,
    ) -> list[int]:
        """Bulk configure the logger. Returns list of handler IDs."""
        core = self._core
        ids = []

        if extra is not None:
            # In place: the table is pinned and every record reads it off the
            # core, so rebinding the attribute would put an ordinary dict on
            # that read. The values are pinned with it — they are the global
            # extra every record is built from, set by configuration.
            with core.lock:
                core.extra.clear()
                core.extra.update(extra)
                immortalize_values(core.extra)
        if patcher is not None:
            core.patcher = patcher
        if levels:
            for lvl_dict in levels:
                self.level(**lvl_dict)
        if activation:
            for name, status in activation:
                if status:
                    self.enable(name)
                else:
                    self.disable(name)
        if handlers is not None:
            self.remove()  # Remove existing
            for h_dict in handlers:
                hid = self.add(**h_dict)
                ids.append(hid)

        return ids

    # --- Binding, context, patching ---

    def bind(self, **kwargs) -> Logger:
        """Return new Logger with extra context fields merged in.

        The call's own keyword dict becomes the new logger's extra when this
        logger has none — the common case, binding off the module logger — so
        nothing is copied; a non-empty extra is copied once and the new fields
        written over it. Everything else is shared with this logger: none of
        it is ever mutated.
        """
        extra = self._extra
        if extra:
            merged = dict(extra)
            merged.update(kwargs)
        else:
            merged = kwargs
        return Logger(
            self._core,
            merged,
            self._patchers,
            self._exception,
            self._depth,
            self._lazy,
            self._raw,
            self._capture,
        )

    def opt(
        self,
        *,
        exception: ExceptionOption | None = None,
        depth: int = 0,
        lazy: bool = False,
        raw: bool = False,
        capture: bool = True,
    ) -> Logger:
        """Return new Logger with modified options.

        Args:
            exception: True (capture current), BaseException, tuple, or False.
            depth: Extra frames to skip for caller detection (wrapper functions).
            lazy: Only evaluate callable args/kwargs if message will be logged.
            raw: Bypass format template, send message directly to sink.
            capture: If False, don't add kwargs to extra dict.
        """
        return Logger(
            self._core,
            self._extra,
            self._patchers,
            exception,
            depth,
            lazy,
            raw,
            capture,
        )

    @contextmanager
    def contextualize(self, **kwargs):
        """Context manager to add extra fields for the scope of a block.

        Thread/async-safe via contextvars. Automatically restored on exit.

        Usage:
            with logger.contextualize(task_id=123, user="alice"):
                logger.info("In context")  # extra has task_id and user
        """
        old = log_context.get() or {}
        merged = {**old, **kwargs}
        token = log_context.set(merged)
        try:
            yield
        finally:
            log_context.reset(token)

    def patch(self, patcher: Callable[[LogRecord], None]) -> Logger:
        """Return new Logger that applies patcher to every record.

        The patcher modifies the record dict in-place before emission:
            logger.patch(lambda r: r["extra"].update(host="server1"))
        """
        return Logger(
            self._core,
            self._extra,
            (*self._patchers, patcher),
            self._exception,
            self._depth,
            self._lazy,
            self._raw,
            self._capture,
        )

    # --- Core log method (HOT PATH) ---

    def _log(
        self,
        level_name: str,
        level_no: int,
        message: str,
        args: tuple[str | int | float, ...],
        kwargs: LogExtra,
        depth_offset: int = 0,
    ):
        """Build a log record and dispatch to handlers.

        This is the critical hot path. Every logger.info() etc. calls this.
        Optimized order: fast exits first, frame capture, record build, dispatch.
        """
        core = self._core

        # ── Fast exit 1: min level check (no lock, int comparison) ──
        if level_no < core.min_level:
            return

        # ── Fast exit 2: no handlers ──
        # The pinned snapshot, read once: it is also what this record is
        # dispatched to. Copying `core.handlers.values()` per record took the
        # shared dict's lock on every thread that logged.
        handlers = core.dispatch
        direct = core.direct
        if not handlers and not direct:
            return

        # ── Frame capture ──
        try:
            frame = sys._getframe(2 + self._depth + depth_offset)
            f_globals = frame.f_globals
            f_lineno = frame.f_lineno
            code = frame.f_code
            co_name = code.co_name
            co_filename = code.co_filename
        except ValueError:
            f_globals = {}
            f_lineno = 0
            co_name = "<unknown>"
            co_filename = "<unknown>"

        # ── Module name + activation check ──
        name = f_globals.get("__name__")
        if not core.is_module_enabled(name):
            return

        # ── Timestamp + elapsed (single clock read) ──
        # The native UTC clock, not `datetime.now(UTC)`: identical value, but
        # without libc's process-global calendar mutex, which every worker
        # thread emitting a record would otherwise queue behind.
        now = _utc_now()
        elapsed = now - START_TIME

        # ── Thread / process ──
        # This thread's Thread object comes out of its own native slot, found
        # once per thread: `threading.current_thread()` looks it up in the one
        # module-level table of every live thread, which every logging thread
        # read per record. Its name and ident are read off it fresh each time,
        # so a renamed thread is reported by its new name. The process object
        # is pinned at import, so `current_process()` is one shared read that
        # costs nothing.
        tl = _thread_slot_get(THREAD_LOG_SLOT)
        if tl is None:
            tl = thread_log()
        ct = tl.thread
        cp = multiprocessing.current_process()

        # ── Exception handling (atomic capture) ──
        exception = self._exception
        if exception is True:
            ei = sys.exc_info()
            exception = RecordException(ei[0], ei[1], ei[2])
        elif isinstance(exception, BaseException):
            exception = RecordException(
                type(exception), exception, exception.__traceback__
            )
        elif isinstance(exception, tuple) and len(exception) == 3:
            exception = RecordException(exception[0], exception[1], exception[2])
        elif exception:
            ei = sys.exc_info()
            exception = RecordException(ei[0], ei[1], ei[2])
        else:
            exception = NO_EXCEPTION

        # ── Lazy evaluation (before any use of args/kwargs) ──
        if self._lazy:
            args = tuple(a() if callable(a) else a for a in args)
            kwargs = {k: v() if callable(v) else v for k, v in kwargs.items()}

        # ── Merge extra: global < context < bound < call kwargs ──
        # A shared table is merged only when it holds something: unpacking a
        # dict — empty or not — takes that dict's lock, and the global extra
        # and a shared logger's bound extra are read by every thread that
        # logs. Their emptiness is a length read, which takes nothing.
        merged_extra = {}
        core_extra = core.extra
        if core_extra:
            merged_extra.update(core_extra)
        ctx = log_context.get()
        if ctx:
            merged_extra.update(ctx)
        bound = self._extra
        if bound:
            merged_extra.update(bound)
        if self._capture and kwargs:
            merged_extra.update(kwargs)

        # ── Format message ──
        if self._raw:
            msg = str(message)
        elif args or kwargs:
            try:
                msg = message.format(*args, **kwargs)
            except IndexError, KeyError, ValueError, AttributeError:
                msg = str(message)
        else:
            msg = str(message)

        # ── Resolve level info (single lookup) ──
        # A level the core defines carries its one pinned RecordLevel; only a
        # name or number the core does not know builds one.
        lookup = core.levels_lookup.get(level_name)
        if lookup is not None and lookup[1] == level_no and lookup[0] == level_name:
            record_level = lookup[3]
        else:
            record_level = RecordLevel(
                level_name, level_no, lookup[2] if lookup is not None else " "
            )

        # ── The thread's own record parts, rebuilt only when they change ──
        # (native Zig basename + module extraction, once per source file).
        files = tl.files
        file_entry = files.get(co_filename)
        if file_entry is None:
            file_name = _native_basename(co_filename)
            file_entry = (
                RecordFile(file_name, co_filename),
                _native_module_name(file_name),
            )
            files[co_filename] = file_entry
        thread_name = ct.name
        record_thread = tl.record_thread
        if record_thread is None or record_thread.name is not thread_name:
            record_thread = RecordThread(ct.ident, thread_name)
            tl.record_thread = record_thread
        pid = cp.pid
        process_name = cp.name
        record_process = tl.record_process
        if (
            record_process is None
            or record_process.id != pid
            or record_process.name is not process_name
        ):
            record_process = RecordProcess(pid, process_name)
            tl.record_process = record_process

        record = {
            "elapsed": elapsed,
            "exception": exception,
            "extra": merged_extra,
            "file": file_entry[0],
            "function": co_name,
            "level": record_level,
            "line": f_lineno,
            "message": msg,
            "module": file_entry[1],
            "name": name or "",
            "process": record_process,
            "thread": record_thread,
            "time": now,
            "_raw": self._raw,
        }

        # ── Apply patchers (with error protection) ──
        if core.patcher:
            try:
                core.patcher(record)
            # blind-except: a user-supplied core patcher must not abort record dispatch; error goes to stderr and dispatch continues
            except Exception as e:
                sys.stderr.write(f"[hyper-logger] Core patcher error: {e}\n")
        patchers = self._patchers
        if patchers:
            for patcher in patchers:
                try:
                    patcher(record)
                # blind-except: a user-supplied per-logger patcher must not abort record dispatch; error goes to stderr and dispatch continues
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Patcher error: {e}\n")

        # ── Dispatch to handlers ──
        # A handler added with enqueue=False is written here, on this thread,
        # before this call returns, whatever the other handlers do.
        if direct:
            for handler in direct:
                try:
                    handler.emit(record)
                # blind-except: a handler/sink emit failure must not propagate into the caller's request path; error is written to stderr and remaining handlers still run
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Emit error: {e}\n")
            if not handlers:
                return
        # One flag says whether a writer is draining the buffers; the writer
        # clears it as it exits and a forked child clears it at the fork, so
        # it never names a thread that is gone.
        if core.writer_started:
            # Who renders. Rendering — filter, template, colour, traceback,
            # a JSON object — is most of what a line costs. While the writer
            # keeps up, it renders, off this call: the caller pays only the
            # record and the append. While it is saturated — every drain a
            # full batch or more — one thread rendering for every thread is
            # the cap on all of them, so this thread renders its own line
            # here and the writer only writes it; rendering then runs on as
            # many threads as are logging. A handler that takes nothing from
            # this record (below its level, filtered, or re-entered from its
            # own filter) is left out.
            if not core.writer_saturated:
                entry = (_monotonic_ns(), record, handlers)
            elif len(handlers) == 1:
                handler = handlers[0]
                try:
                    line = handler.prepare(record)
                # blind-except: a handler's filter or format callable must not propagate into the caller's request path; error is written to stderr, as the in-place emit reports it
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Emit error: {e}\n")
                    line = None
                if line is None:
                    return
                entry = (_monotonic_ns(), record, handler, line)
            else:
                parts: list[int | LogRecord | Handler | str] = [0, record]
                for handler in handlers:
                    try:
                        line = handler.prepare(record)
                    # blind-except: a handler's filter or format callable must not propagate into the caller's request path or stop the other handlers; error is written to stderr
                    except Exception as e:
                        sys.stderr.write(f"[hyper-logger] Emit error: {e}\n")
                        continue
                    if line is not None:
                        parts.append(handler)
                        parts.append(line)
                if len(parts) == 2:
                    return
                parts[0] = _monotonic_ns()
                # bounded: two members per handler in the core's dispatch snapshot, which add() and remove() set — configuration, never request data
                entry = tuple(parts)
            # Appended to THIS thread's own buffer for this core, stamped with
            # the monotonic time of the append. Nothing here is an object
            # another producer touches; the writer takes from the left of the
            # buffer and merges every thread's by that stamp. The append
            # completes before this call returns, so before this thread can
            # signal another — which is what keeps a cause ahead of its effect
            # in the output.
            buffer = tl.buffers.get(core)
            if buffer is None:
                buffer = core.register_buffer(tl)
            buffer.append(entry)
            if len(buffer) >= THREAD_BUFFER_BOUND and not tl.draining:
                # Back-pressure. The writer is behind this thread by a whole
                # buffer, so this thread writes — every thread's records, in
                # the one merged order, through the same serialized drain the
                # writer runs — rather than let the backlog, and the memory
                # and collector work it holds, grow without end. It waits
                # only on the drain lock, which its holder gives up when its
                # writes return; no record is dropped, an ERROR or any other.
                core.drain_behind()
            if core.writer_idle:
                # The writer is asleep with nothing to do; it is woken only
                # then, so a busy writer is never signalled per record.
                core.wake_writer()
            if not core.writer_started and not tl.draining:
                # The writer exited between the check and the append, after
                # its last drain: nothing will take this record unless the
                # thread that appended it does. A thread already inside a
                # drain (a sink that logs) holds the drain lock and must not
                # take it again; its record is left for the next drain.
                core.drain_stranded()
        else:
            # No writer running (none started, or it was stopped): the queued
            # handlers are written here too.
            for handler in handlers:
                try:
                    handler.emit(record)
                # blind-except: a handler/sink emit failure must not propagate into the caller's request path; error is written to stderr and remaining handlers still run
                except Exception as e:
                    sys.stderr.write(f"[hyper-logger] Emit error: {e}\n")

    # --- Level convenience methods ---

    def trace(self, message: str, *args, **kwargs):
        """Log at TRACE level (5)."""
        self._log("TRACE", 5, message, args, kwargs)

    def debug(self, message: str, *args, **kwargs):
        """Log at DEBUG level (10)."""
        self._log("DEBUG", 10, message, args, kwargs)

    def info(self, message: str, *args, **kwargs):
        """Log at INFO level (20)."""
        self._log("INFO", 20, message, args, kwargs)

    def success(self, message: str, *args, **kwargs):
        """Log at SUCCESS level (25)."""
        self._log("SUCCESS", 25, message, args, kwargs)

    def warning(self, message: str, *args, **kwargs):
        """Log at WARNING level (30)."""
        self._log("WARNING", 30, message, args, kwargs)

    def error(self, message: str, *args, **kwargs):
        """Log at ERROR level (40)."""
        self._log("ERROR", 40, message, args, kwargs)

    def critical(self, message: str, *args, **kwargs):
        """Log at CRITICAL level (50)."""
        self._log("CRITICAL", 50, message, args, kwargs)

    def log(self, level: str | int, message: str, *args, **kwargs):
        """Log at an arbitrary level (by name or number)."""
        core = self._core
        if isinstance(level, str):
            info = core.levels_lookup.get(level.upper())
            if info:
                self._log(info[0], info[1], message, args, kwargs)
            else:
                self._log(level, 20, message, args, kwargs)
        else:
            info = core.levels_lookup.get(level)
            if info:
                self._log(info[0], info[1], message, args, kwargs)
            else:
                self._log(f"Level {level}", level, message, args, kwargs)

    def exception(self, message: str, *args, **kwargs):
        """Log at ERROR with current exception traceback attached."""
        self.opt(exception=True)._log("ERROR", 40, message, args, kwargs)

    def catch(
        self,
        exception: type[BaseException]
        | tuple[type[BaseException], ...]
        | Callable[..., object] = Exception,
        *,
        level: str = "ERROR",
        message: str = "An error occurred",
        reraise: bool = False,
        onerror: Callable[[BaseException], None] | None = None,
        exclude: type[BaseException] | tuple[type[BaseException], ...] | None = None,
        default: object = None,
    ) -> Catcher | Callable[..., object]:
        """Log any exception raised inside the call, block or function.

        Usage:
            @logger.catch
            def risky():
                1 / 0

            @logger.catch(level="CRITICAL", message="Task failed", default=[])
            async def task():
                ...

            with logger.catch(reraise=True):
                risky()

        Args:
            exception: The exception type, or tuple of types, to act on.
                Anything else propagates untouched. Applying the method
                directly as ``@logger.catch`` passes the decorated function
                here, which is recognised and decorated with the defaults.
            level: Level the caught exception is logged at.
            message: Message logged with it; the traceback is attached the way
                ``logger.exception`` attaches one.
            reraise: Re-raise after logging instead of swallowing.
            onerror: Called with the exception after it is logged, and before
                it is re-raised.
            exclude: Exception types to let through without logging, checked
                after ``exception`` matches.
            default: What a decorated call returns when an exception was
                swallowed.

        Returns:
            A :class:`Catcher` — a decorator and a context manager — or, for
            the bare ``@logger.catch`` form, the decorated function.
        """
        if callable(exception) and not (
            isinstance(exception, type) and issubclass(exception, BaseException)
        ):
            # Bare ``@logger.catch``: the decorated function arrived in the slot
            # the exception type occupies. It used to be taken as the log LEVEL
            # and formatted into every record as one.
            return Catcher(
                logger=self,
                level=level,
                message=message,
                reraise=reraise,
                onerror=onerror,
                exclude=exclude,
                default=default,
            )(exception)

        return Catcher(
            logger=self,
            exception=exception,
            level=level,
            message=message,
            reraise=reraise,
            onerror=onerror,
            exclude=exclude,
            default=default,
        )

    def stats(self) -> dict[str, int | bool]:
        """Return logging system metrics."""
        return self._core.stats

    # --- Lifecycle ---

    def complete(self):
        """Block until everything logged before this call has been written.

        A barrier across threads: every record whose ``logger`` call returned
        before this one was made — on this thread, or on any other — has
        reached every destination when this returns. The waiter is queued for
        the writer, which takes it before reading its drain cut, so all such
        records fall at or before that cut and are written by the drain that
        follows; only then is the waiter released.

        Called from inside a sink — on the writer thread, or on a thread
        draining for itself — it returns at once. That thread holds the drain
        lock, and every drain after the one it is inside waits for it, so a
        wait here would be a wait on itself: the records the sink is being
        handed are written when its write returns, and the ones logged from
        inside it by the next drain.
        """
        core = self._core
        if not core.writer_started:
            return
        tl = _thread_slot_get(THREAD_LOG_SLOT)
        if tl is not None and tl.draining:
            return
        done = threading.Event()
        core.completions.put(done)
        core.wake_writer()
        if not core.writer_started:
            # The writer exited after the check above; whatever is buffered is
            # this thread's to write, and this waiter is released by it.
            core.drain_stranded()
        done.wait(timeout=10.0)

    def shutdown(self):
        """Flush all pending records and stop the background writer."""
        self.complete()
        self._core.stop_writer()


# PINNED with its MRO and descriptors: every `logger.info(...)` anywhere in a
# serving process reaches this class for its methods, and a `bind()` per
# request allocates one — which takes a reference on the class. The same for
# the catcher a `with logger.catch():` builds on every entry.
pin_class(Logger)
pin_class(Catcher)


def pin_logger(log: Logger) -> Logger:
    """Pin a process-lifetime logger and the tables `_log` reads off it.

    For a logger that lives as long as the process does — the module-level
    one, or one a long-lived middleware holds — and is read by every serving
    thread. `_log` reads the instance, its bound ``extra`` and its patcher
    list on every record; each of those is a reference count all of those
    threads share while it is an ordinary object. The bound extra's values are
    pinned with it: they were bound once, at the logger's creation, and live
    as long as it does.

    Never for a logger made per request (``logger.bind(request_id=...)`` in a
    handler): pinning one of those would keep it forever.
    """
    immortal(log)
    immortal(log._extra)
    immortalize_values(log._extra)
    immortal(log._patchers)
    log._core.pin()
    return log
