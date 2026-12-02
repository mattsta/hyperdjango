"""The access log middleware: one record per HTTP request.

This is a submodule rather than part of ``hyperdjango.logging`` itself
because of what it has to name. Reading the status off the object the
middleware chain returned means naming ``Response``, and
``hyperdjango.response`` hard-requires the compiled extension, while the
logging package sits on the bootstrap spine that ``hyper-build``, the test
runner and the source gates import before any extension exists. Holding the
middleware here keeps the spine free of that requirement and lets the import
sit at the top of the module, where every import belongs: the middleware runs
on every request, and an import statement inside ``__call__`` is a trip
through ``sys.modules`` and the import lock on each one.

Usage::

    from hyperdjango.logging.access import AccessLogMiddleware

    app.use(AccessLogMiddleware())
    app.use(AccessLogMiddleware(level="WARNING"))
"""

import time
from typing import ClassVar

from hyperdjango.immortal_compat import immortal
from hyperdjango.logging import logger
from hyperdjango.logging._core import log_context, mark_request_log_installed
from hyperdjango.logging._logger import Logger, pin_logger
from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.response import Response


class AccessLogMiddleware:
    """Log every HTTP request with method, path, status, and duration.

    Automatically injects request context (request_id, path, method, client_ip,
    user_id) into log_context for all log calls during the request.

    ``level`` is the level a request's line is emitted at. A request that ended
    in a server error — a 5xx status, or a result that was not a ``Response``
    so no status could be read (logged as -1) — is emitted at ERROR instead,
    or at ``level`` when that is higher. Which lines reach a destination is
    then the sink's own level: ``AccessLogMiddleware(level="DEBUG")`` with a
    sink added at ``level="WARNING"`` keeps only the failed requests.

    Usage:
        app.use(AccessLogMiddleware())
        app.use(AccessLogMiddleware(level="DEBUG"))  # successes at DEBUG, 5xx at ERROR

    Raises:
        ValueError: ``level`` names no level the logger defines.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it logs method, path, status and duration. "
            "Register it outermost to have it see responses an inner "
            "middleware rejected."
        )
    )

    def __init__(self, logger_instance: Logger = None, level: str | int = "INFO"):
        # Resolved once, here, rather than per request: the middleware lives
        # as long as the application that installed it, so the logger it
        # writes through does too, and it is pinned — every serving thread
        # reads it, and its tables, once per request. So is the middleware
        # itself, which every request reaches for ``_logger``.
        log = logger if logger_instance is None else pin_logger(logger_instance)
        self._logger = log
        # Both levels resolved to (name, number) here, so a request pays no
        # lookup, and a misspelled level is refused at construction instead
        # of every line going out at whatever a failed lookup defaults to.
        lookup = log._core.levels_lookup
        resolved = lookup.get(level.upper() if isinstance(level, str) else level)
        if resolved is None:
            raise ValueError(
                f"AccessLogMiddleware(level={level!r}): the logger defines no "
                f"such level. Use one of "
                f"{', '.join(sorted(log._core.levels))}, or add it first with "
                f"logger.level(name, no=...)."
            )
        self._level_name, self._level_no = resolved[0], resolved[1]
        error = lookup["ERROR"]
        if error[1] > self._level_no:
            self._error_name, self._error_no = error[0], error[1]
        else:
            self._error_name, self._error_no = self._level_name, self._level_no
        immortal(self)
        # Constructing one is the act that gives this process a per-request
        # record. Announcing it here rather than on first request means the
        # observability layer can report "no request logger" before any
        # traffic arrives, which is when it is still worth acting on.
        mark_request_log_installed()

    async def __call__(self, request, call_next):
        log = self._logger

        start = time.perf_counter()

        ctx = {
            # request_id is now a declared Request field minted at the dispatch
            # boundary (falls back to id(request) if this middleware runs before
            # the id is assigned, or on a bare test Request).
            "request_id": request.request_id or id(request),
            # Strip CR/LF from the (user-controlled, percent-decoded) path so a
            # `/foo%0d%0a...` request can't forge a log line on the console/file
            # sink (the JSON sink escapes control chars itself; this makes the
            # field safe for every sink). A bare newline is the log-injection
            # vector; legitimate multi-line log messages (tracebacks) are
            # unaffected because we sanitize the FIELD, not the whole message.
            "path": request.path.replace("\r", "").replace("\n", ""),
            "method": request.method,
            "client_ip": request.client_ip,
        }

        user = request.user
        if user is not None:
            # A user object (User / SessionUser / AnonymousUser) exposes .id
            # and .pk: id first, pk fallback; anonymous users carry
            # id == pk == None, so user_id stays None. A mapping (a raw session
            # payload) has keys, not attributes, and is read by key.
            #
            # Attributes are tried FIRST and the mapping shape recognised by
            # the attribute being absent, not by `isinstance(user, Mapping)`:
            # that check goes through the ABC's instance-check caches — shared
            # weak sets every thread consults — and answering it for every
            # request ran the whole middleware at a few per cent of the
            # machine's control.
            try:
                user_id = user.id
                ctx["user_id"] = user_id if user_id is not None else user.pk
            except AttributeError:
                ctx["user_id"] = user.get("id", user.get("pk"))

        token = log_context.set(ctx)
        try:
            response = await call_next(request)
        finally:
            log_context.reset(token)

        duration_ms = (time.perf_counter() - start) * 1000
        # Response is a known dataclass whose status field is `status` (NOT
        # `status_code`), so the old getattr default fired for every request and
        # logged status 0 for 200/404/500 alike. call_next returns a Response on
        # every normal path; the only way a non-Response reaches here is a custom
        # exception handler returning one (app.handle guards the same way).
        # -1 is an explicit "unknown status" marker — never silently record
        # 0/200 for a non-Response that escaped a custom exception handler.
        status = response.status if isinstance(response, Response) else -1

        if status >= 500 or status < 0:
            level_name, level_no = self._error_name, self._error_no
        else:
            level_name, level_no = self._level_name, self._level_no
        # `_log` directly, one frame shallower than `log.info` would be — the
        # depth offset keeps the record naming this method as its call site —
        # because the level is chosen per request and `log.log(level, ...)`
        # would look it up again on every one.
        log._log(
            level_name,
            level_no,
            "{} {} {} {:.1f}ms",
            (request.method, request.path, status, duration_ms),
            {"status": status, "duration_ms": duration_ms},
            -1,
        )

        return response
