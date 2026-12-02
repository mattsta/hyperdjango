"""
HyperDjango Logging — production structured logging system.

Loguru-compatible API with non-blocking background writer, structured JSON,
color markup, file rotation/retention/compression, request context propagation,
OTel trace support, custom levels, module enable/disable, and lazy evaluation.

Usage:
    from hyperdjango.logging import logger

    # Basic logging
    logger.info("User logged in", user_id=42)
    logger.warning("Slow query", duration_ms=1500, sql="SELECT ...")

    # Structured JSON output
    logger.add(sys.stderr, serialize=True)

    # File with rotation + retention + compression
    logger.add("app.log", rotation="100 MB", retention=10, compression="gz")

    # Bind context
    log = logger.bind(request_id="abc-123")
    log.info("Processing")

    # Lazy evaluation (only compute if level passes)
    logger.opt(lazy=True).debug("Data: {x}", x=lambda: expensive())

    # Context manager
    with logger.contextualize(task_id=42):
        logger.info("In task")

    # Custom levels
    logger.level("AUDIT", no=35, color="\\033[35m", icon="📋")
    logger.log("AUDIT", "Password changed", user_id=1)

    # Module control
    logger.disable("noisy_lib")

    # Exception with traceback
    try:
        risky()
    except Exception:
        logger.exception("Operation failed")

    # Access log middleware. It lives in a submodule because it names
    # Response, and this package is on the bootstrap import spine that has
    # to work before the native extension exists.
    from hyperdjango.logging.access import AccessLogMiddleware
    app.use(AccessLogMiddleware())
"""

# ruff: noqa: F401  — public API re-exports

import logging as _stdlib_logging
import os
import sys
import threading

from hyperdjango.conf import get_setting
from hyperdjango.logging._colorizer import (
    colorize,
    colorize_format,
    decolorize_format,
    strip_ansi,
    strip_markup,
)
from hyperdjango.logging._core import (
    BUILTIN_LEVELS,
    RESET,
    START_TIME,
    Core,
    Level,
    RequestLogPresence,
    get_core,
    log_context,
    mark_request_log_installed,
    register_request_log_observer,
    request_log_installed,
)
from hyperdjango.logging._handler import Handler, make_dict_filter
from hyperdjango.logging._logger import DEFAULT_FORMAT, PLAIN_FORMAT, Logger, pin_logger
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
    RetentionPolicy,
    RotationPolicy,
    StandardSink,
    json_line,
    parse_compression,
    parse_retention,
    parse_rotation,
)

# ---------------------------------------------------------------------------
# Stdlib logging bridge
# ---------------------------------------------------------------------------


class InterceptHandler(_stdlib_logging.Handler):
    """Redirect Python stdlib ``logging`` records into ``hyperdjango.logging``.

    Framework internals (exceptions.py, rest.py, db, third-party libs) use the
    stdlib ``logging.getLogger(__name__)`` API. Without a bridge those records —
    including 500-error tracebacks — never reach the framework sink and are
    emitted with a different format (or via stdlib's lastResort handler to
    stderr). Installing one instance of this handler on the stdlib root logger
    funnels every stdlib record through the same pipeline/format as the native
    logger, mapping level names and ``exc_info`` faithfully.
    """

    def emit(self, record: _stdlib_logging.LogRecord) -> None:
        # Map the stdlib level to a native level. Prefer the name (INFO/WARNING/
        # …) so custom native levels line up; fall back to the numeric level for
        # non-standard values.
        lvl = logger.level(record.levelname)
        level: str | int = lvl.name if lvl is not None else record.levelno

        # Walk out of the stdlib logging machinery so the reported source frame
        # points at the real caller rather than logging internals. Mirrors the
        # canonical loguru InterceptHandler recipe. Robust: any failure just
        # falls back to depth 0.
        depth = 0
        try:
            frame = sys._getframe(0)  # this emit() frame
            while frame is not None and (
                depth == 0 or frame.f_code.co_filename == _stdlib_logging.__file__
            ):
                frame = frame.f_back
                depth += 1
        except ValueError, AttributeError:
            depth = 0

        # getMessage() applies stdlib %-args; pass the finished string with no
        # further args so native brace-formatting never re-interprets it.
        logger.opt(depth=depth, exception=record.exc_info).log(
            level, record.getMessage()
        )


_intercept_lock = threading.Lock()
# In place in a forked child: a parent thread installing the bridge held it.
os.register_at_fork(after_in_child=_intercept_lock._at_fork_reinit)
_intercept_installed = False


def install_stdlib_intercept(level: str | int | None = None) -> None:
    """Install the stdlib→framework logging bridge on the root logger (once).

    Idempotent and thread-safe under free-threading: the module-level lock plus
    the ``_intercept_installed`` flag guarantee exactly one handler is attached
    even if multiple threads import/init concurrently.
    """
    global _intercept_installed
    with _intercept_lock:
        if _intercept_installed:
            return
        root = _stdlib_logging.getLogger()
        if not any(isinstance(h, InterceptHandler) for h in root.handlers):
            root.addHandler(InterceptHandler())
        # Lower the root threshold so framework/library records actually reach
        # the handler (stdlib default is WARNING). Only apply a recognised
        # numeric level; unknown names (native TRACE/SUCCESS) leave it untouched.
        if level is not None:
            std_level = _stdlib_logging.getLevelName(str(level).upper())
            if isinstance(std_level, int):
                root.setLevel(std_level)
        _intercept_installed = True


# ---------------------------------------------------------------------------
# Global logger singleton (auto-configured with stderr)
# ---------------------------------------------------------------------------

# PINNED with its bound extra and patcher list: every module in a serving
# process logs through this one object, and AccessLogMiddleware reaches it on
# every request.
logger = pin_logger(Logger())

# Auto-add stderr console sink (like loguru's default behavior).
#
# stderr, not stdout: stdout is where a command's PAYLOAD goes — the JSON of
# `hyper doctor --json`, the models of `hyper inspectdb`, the fixture of
# `hyper dumpdata`, the table of `hyper routes`. A diagnostic written there is
# interleaved into that payload, so `hyper doctor --json | jq` failed to parse
# on any run that emitted a warning first, and `hyper inspectdb > models.py`
# wrote its error messages into the generated module. The JSON sink branch
# below has always defaulted to stderr; this is the text branch agreeing
# with it.
#
# Priority: env var > conf.py setting > hardcoded default.
# Sanctioned env boundary: logging bootstraps at import time, before the settings
# system is available, so the HYPERDJANGO_LOG_* env vars are read directly here.
_auto_init = os.environ.get("HYPERDJANGO_LOG_AUTOINIT", "1") != "0"
if _auto_init:
    _default_level = os.environ.get(
        "HYPERDJANGO_LOG_LEVEL",
        get_setting("LOG_LEVEL"),
    )
    _default_format_env = os.environ.get(
        "HYPERDJANGO_LOG_FORMAT",
        get_setting("LOG_FORMAT"),
    )
    if _default_format_env == "json":
        logger.add("json", level=_default_level)
    else:
        # "text" is the setting choice meaning "use default format", not a literal template
        _fmt = (
            None if _default_format_env in (None, "", "text") else _default_format_env
        )
        logger.add(
            sys.stderr,
            level=_default_level,
            format=_fmt,
        )

    # Bridge stdlib logging into the framework pipeline so records emitted via
    # `logging.getLogger(...)` (exceptions.py, rest.py, db, third-party libs)
    # flow through the same sink/format instead of bypassing it.
    install_stdlib_intercept(_default_level)
