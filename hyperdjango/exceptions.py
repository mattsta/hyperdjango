"""
HTTP exceptions for HyperDjango — the single, unified error hierarchy.

Separated from app.py to avoid circular imports — auth.decorators needs
HTTPException but app.py imports auth.sessions.

``HTTPException`` is the ONE base for every HTTP error the framework raises.
REST's ``APIException`` (and its subclasses) extend it, so a single mapper —
``exception_to_response`` — turns any of them into an identical response shape
no matter where it is raised (plain handler, middleware, serializer, guard, or
viewset). Never import ``hyperdjango.rest`` from here: the dependency runs one
way only (rest → exceptions). ``Response`` is imported at the top of this
module like everything else — the response module names nothing in this one,
so there was never a cycle to defer around, only a per-error-response trip
through ``sys.modules``.

How a status is declared — the whole list
-----------------------------------------
There is ONE way for an exception to say what status it means, and one way for
an application to override the answer for a failure it has named. In the order
the boundary consults them (``HyperApp._resolve_exception``, which is the only
place that walks all four):

  1. A ``@app.exception_handler(Exc)`` registered for the exception's own class
     or for a base narrower than ``Exception``. The application named this
     failure, so the application decides — this is not a status declaration but
     a whole response.
  2. ``HTTPException``/``APIException``: the code raised it to produce a
     specific status, detail, headers and ``errors``. Raise one of these from
     framework and application code alike.
  3. ``register_exception_status(ExcType, status)``, placed next to the class
     definition. This is how a FOREIGN or builtin type — ``PermissionError``,
     a driver's error, ``Model.DoesNotExist`` — declares a status, so a plain
     handler that lets one escape yields a correct 403/404 rather than a
     misleading 500. It is MRO-walked, so registering a base covers every
     subclass, and there is no central isinstance chain and no import cycle.
  4. A catch-all ``@app.exception_handler(Exception)``, which shapes a server
     fault and never downgrades a status declared by (2) or (3).

Anything else is a 500. In particular an ``http_status`` attribute declares
nothing: it used to be read off the class only, never off the instance the
module docstring advertised, and it had no users anywhere in the framework or
the shipped services — so the mechanism that read like a protocol was the one
that silently did not work. ``register_exception_status`` does the same job
from a call site that can be grepped for.

The framework's OWN exception types are the one special case of (3): their
defining modules sit below this one in the import graph, so they are declared
by name in ``_DEFERRED_EXC_STATUS`` here and resolved on first sight. See that
table.

Which status — the one rule
---------------------------
A status code tells the client WHAT TO DO DIFFERENTLY, and that is how the
framework chooses one:

  401  authenticate                 403  obtain permission
  404  address another resource     405  use another method
  406  ask for a representation this operation can produce
  409  resolve the conflicting state, then retry
  415  send the body in a media type this operation can parse
  429  wait, then retry
  400  change the content of the request

Every request whose content the server understood and refused is a **400** — a
body that would not parse, a body that parsed and violated a schema, a
serializer that rejected a field, a query parameter out of range. All of them
ask the client for the same one thing: send something else. Which part to
change is carried by the ``errors`` map (field → messages); a body that never
parsed simply carries no ``errors``.

422 is deliberately not used for any of them. It asks a client for nothing 400
does not, and a second status for one failure class only makes a client's
handling depend on which layer inside the server happened to reject the request
first — the pre-view middleware, the native pre-GIL validator, or a REST
serializer would each have answered differently for the same bad body.
``tests/test_error_contract.py`` holds every layer to this.
"""

import http
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.response import Response, fill_auth_challenge
from hyperdjango.types import JSONValue

# The statuses enumerated by the rule above, each with the description the
# published API document uses for it. ONE list: ``hyperdjango/openapi.py``
# builds every error response in every operation from it, and
# ``tests/test_error_contract.py`` checks the generated document against it, so
# the contract a client reads and the contract the framework answers with
# cannot drift. It declared 400 and 404 while the code answered seven, and a
# generated client treated 401/403/429 as unknown — no re-auth, no back-off.
# 406 and 415 are here for the same reason: content negotiation and body
# parsing refuse on every REST route, and each has a specific remedy (ask for
# another representation, send another media type) that a client can only take
# if the document names the status.
#
# 500 is deliberately absent: it is not something the caller can do anything
# about, so it is not part of the "what must you do differently" enumeration
# even though the same body shape carries it.
ERROR_STATUSES: frozendict[int, str] = frozendict(
    {
        400: (
            "The request content was understood and refused. Change it and retry; "
            "`errors` names the parts that must change."
        ),
        401: "Authentication is required, or the credential presented was not accepted.",
        403: "Authenticated, but not permitted to perform this operation.",
        404: "No resource exists at this address.",
        405: "This method is not allowed on this path.",
        406: (
            "No representation this operation can produce is acceptable to the "
            "request's `Accept` header. Ask for one it can produce."
        ),
        409: "The request conflicts with the current state of the resource. Resolve it and retry.",
        415: (
            "The request body's media type is not one this operation can parse. "
            "Send a supported `Content-Type`."
        ),
        429: "A rate limit or quota was exceeded. Wait, then retry.",
    }
)


def _reason(status: int) -> str:
    """The standard HTTP reason phrase for ``status`` (the SAFE generic detail
    used when a mapped exception's own message must not be surfaced)."""
    try:
        return http.HTTPStatus(status).phrase
    except ValueError:
        return "Error"


class HTTPException(Exception):
    """HTTP exception that produces an error response.

    The single base for all HTTP errors (REST's ``APIException`` subclasses
    this). Carries the status code, human-readable detail, optional response
    ``headers`` (e.g. ``Retry-After`` on a 429), and optional structured
    ``errors`` (field → messages, used by validation failures).
    """

    def __init__(self, status_code, detail="", headers=None, errors=None):
        self.status_code = status_code
        self.detail = detail
        self.headers = headers or {}
        self.errors = errors
        # ``Exception`` is named rather than reached through a zero-argument
        # ``super()``: that compiles to a ``__class__`` free variable, so every
        # construction loads a closure cell — one object every thread in the
        # process shares. One of these is built for every error response the
        # platform sends, and this is a builtin base with nothing between it
        # and this class on any MRO that can reach here.
        Exception.__init__(self, detail)


# ── Exception → HTTP status registry (the ONE mapping authority) ──────────────
# Maps a NON-HTTPException type to (status, safe_detail, errors_of).
# ``safe_detail=True`` means the exception's own ``str()`` is safe to surface to
# the client (e.g. a validation or not-found message); otherwise the standard
# HTTP reason phrase (via ``_reason``) is used and the specifics go only to the
# log. ``errors_of``, when given, reads the exception's field → messages map for
# the body's ``errors`` key — a validation failure says WHICH parts of the
# request to change, which is what a 400 promises. MRO-walked, so a base
# registration (e.g. ``Model.DoesNotExist``) covers every subclass.
type ErrorsOf = Callable[[BaseException], dict[str, list[str]]]
type ExcStatus = tuple[int, bool, ErrorsOf | None]
_EXC_STATUS: Registry[type, ExcStatus] = Registry(
    subject="exception type", call="register_exception_status"
)


#: What a route captures from its path: the value its converter produced.
PathParamValue = str | int | float | bool


class MissingPathParameterError(LookupError):
    """A handler read a path parameter the route that dispatched it did not capture.

    Every such read names a parameter the handler was written against: the
    lookup kwarg of a detail view, the parent key of a nested one, the id an
    admin page edits. The route that dispatched the request is what supplies
    it, so a request without it is not a request for a missing row — it is a
    handler mounted on a route that does not say what it needs, or a dispatch
    path that dropped a capture on the way. Reading it as ``None`` turned both
    into a quiet wrong answer: a detail route that 404s forever, a nested list
    that filters ``parent_id IS NULL`` and returns nothing. This is raised
    instead, naming the reader, the parameter and what the route did capture,
    and it reaches the client as the server fault it is (500).
    """

    def __init__(self, reader: str, name: str, captured: list[str]) -> None:
        LookupError.__init__(
            self,
            f"{reader} reads the path parameter {name!r}, which the route that "
            f"dispatched it does not capture (captured: {captured})",
        )
        self.reader = reader
        self.name = name
        self.captured = captured


def require_path_param(
    reader: str, captured: dict[str, PathParamValue], name: str
) -> PathParamValue:
    """The value ``name`` captured, or :class:`MissingPathParameterError` naming ``reader``."""
    if name not in captured:
        # bounded: one entry per parameter the matched route's pattern declares,
        # and a pattern declaring more than MAX_ROUTE_PARAMS (zig/src/router.zig)
        # is refused at registration — the request chooses values, not names
        raise MissingPathParameterError(reader, name, sorted(captured))
    return captured[name]


def register_exception_status(
    exc_type, status, *, safe_detail=False, errors=None, replace=False
):
    """Declare the HTTP status a (non-HTTPException) exception type maps to.

    Call this next to the exception's class definition. ``errors`` is a
    callable that reads the exception's ``{field: [messages]}`` map, carried as
    the response body's ``errors`` key.

    Duplicate policy: declaring the same status again for the same type is a
    no-op, and declaring a DIFFERENT one raises unless ``replace=True`` — the
    old docstring said "Idempotent", which was true only for identical
    arguments and so read as a promise exactly where it did not hold: a second
    library registering the same type with another status changed the answer
    for every handler in the process, silently.
    """
    _EXC_STATUS.register(
        exc_type, (int(status), bool(safe_detail), errors), replace=bool(replace)
    )


# ── Deferred registrations (the framework's own exception types) ──────────────
# A framework exception whose defining module sits BELOW this one in the import
# graph — tasks, tenancy, conf, the query compiler, the service client — cannot
# carry a push-registration next to its class without this module importing it,
# and this module is imported by almost everything (auth.decorators, app, rest),
# so that import would close a cycle and make every request path drag the task
# queue and the outbound HTTP client in with it.
#
# So the framework's own types declare their status HERE, by name, and are
# resolved the first time one is actually seen: no import happens, and the entry
# is promoted into ``_EXC_STATUS`` on first resolution so every later occurrence
# takes the same dict lookup as a pushed registration. Third-party and
# application types keep using ``register_exception_status`` — this table is not
# a public extension point, it is the framework declaring its own.
#
# The status answers "what must the caller do differently": 400 send different
# content, 429 wait, 500 nothing (we are broken), 502/503 nothing (a dependency
# is). A registration is ``safe_detail`` only when the exception's own message
# is written FOR the caller — a password policy message is, a DNS resolution
# result naming an internal address is not.
# The key is (module, class name) rather than the type because resolving it to
# a type is exactly what must not happen at import time — see above. The first
# sighting of a type promotes its entry into `_EXC_STATUS`, and every later one
# takes that lookup, so this table is read at most once per exception type.
# not-request-path: read once per exception type, then promoted into _EXC_STATUS
_DEFERRED_EXC_STATUS: frozendict[tuple[str, str], tuple[int, bool]] = frozendict(
    {
        # The caller asked for more work than its quota allows: wait and retry.
        ("hyperdjango.tasks", "TaskOwnerLimitExceeded"): (429, True),
        # The task type's circuit breaker is open — the queue is refusing this kind
        # of work for now, which is the server being unavailable, not the caller
        # being wrong.
        ("hyperdjango.tasks", "TaskCircuitOpenError"): (503, False),
        # The request NAMED a tenant that could not be resolved (an unparseable
        # header, an unknown slug). "No tenant" is None, not this — so this is
        # always a request that must be sent differently. The resolver's message
        # names internals, so the caller gets the reason phrase.
        ("hyperdjango.tenancy", "TenantResolutionError"): (400, False),
        # The request is operating inside one kind of tenant and something asked it
        # for another — an organization id from a request scoped to a team, a query
        # on an organization-scoped model under a plain tenant context. Two scopes
        # are in play and the server refuses to choose between them: settle which
        # one the request means, then send it again. The message names only the two
        # kinds, which is what makes the refusal actionable and reveals nothing the
        # caller did not already supply.
        ("hyperdjango.tenancy", "TenantKindMismatch"): (409, True),
        # A tenant re-parenting that would make a tenant its own ancestor, or a
        # chain past the depth bound. The write conflicts with the hierarchy as it
        # stands; the message names only tenant ids the caller supplied or can
        # already see, and the level bound.
        ("hyperdjango.tenancy", "TenantHierarchyError"): (409, True),
        # A write refused by a declared hierarchy (``Meta.acyclic_parent``): the
        # row would be its own ancestor, or its chain would pass the depth bound.
        # It conflicts with the hierarchy as it stands. The database's message
        # names the table and the column, so the caller gets the reason phrase.
        ("hyperdjango.db.pgzig_connection", "HierarchyError"): (409, False),
        # The server cancelled a statement: its statement_timeout passed, or an
        # operator cancelled it. The work did not finish in the time this server
        # allows, which is the server being unable to serve right now, not the
        # caller being wrong; a retry may succeed. The message can quote the
        # statement's context, so the caller gets the reason phrase only.
        ("hyperdjango.db.pgzig_connection", "QueryCanceled"): (503, False),
        # The connection a transaction was open on failed or was ended by the
        # server (a restart, a failover, a terminated backend): the transaction
        # rolled back and its remaining statements were refused unsent. The
        # server could not serve the work right now; a retry of the whole
        # request may succeed on a fresh connection. Reason phrase only.
        ("hyperdjango.db.pgzig_connection", "TransactionConnectionLost"): (503, False),
        # A handler read a column its own only()/defer() query did not load. The
        # caller cannot fix that; it is a server-side bug, and 500 is the honest
        # answer rather than an accident of being unregistered.
        ("hyperdjango.query", "DeferredFieldError"): (500, False),
        # An unpaginated listing matched more rows than one read may hold. The
        # caller cannot page a listing that has no pages: the view must be
        # paginated or narrowed, which is the server's to fix.
        ("hyperdjango.query", "ListingTooLargeError"): (500, False),
        # A get_or_create/update_or_create whose lookup no unique key covers. The
        # handler's data model is the thing to fix, not the request.
        ("hyperdjango.query", "RaceUnsafeLookupError"): (500, False),
        # A save aimed at a row that was deleted, or a versioned edit made from a
        # version that is no longer current. The write conflicts with the row as it
        # stands: re-read it and decide again. The message names only the model.
        ("hyperdjango.query", "StaleObjectError"): (409, True),
        # The password was refused by the configured policy. Its messages ARE the
        # policy text, written for the person who typed the password.
        ("hyperdjango.auth.validators", "PasswordValidationError"): (400, True),
        # A user-supplied ordering/field/table name failed the SQL identifier
        # allowlist: change the parameter.
        ("hyperdjango.sqlident", "IdentifierError"): (400, False),
        # Certificate issuance or mTLS configuration failed — deployment-side.
        ("hyperdjango.mtls", "MTLSError"): (500, False),
        # A security-critical setting was left at its default. The deployment is
        # broken; naming WHICH setting to an HTTP caller is not useful to them and
        # is useful to an attacker.
        ("hyperdjango.conf", "SettingNotConfigured"): (500, False),
        # A .guard file the application ships has a syntax error.
        ("hyperdjango.guard.parser", "ParseError"): (500, False),
        # An outbound dependency answered with an error or an unusable body. From
        # this server's clients that is a bad gateway. Registered on the BASE, so
        # AuthError / RequestError / ServerError / ResponseError all resolve through
        # the MRO walk below without needing an entry each.
        ("hyperdjango.serviceclient", "ServiceError"): (502, False),
        # ...except an unreachable dependency, which is this server being unable to
        # serve rather than a dependency answering badly.
        ("hyperdjango.serviceclient", "ServiceUnavailable"): (503, False),
    }
)


def _password_field_errors(exc: BaseException) -> dict[str, list[str]]:
    """A refused password's messages as the body's ``errors`` map.

    The messages all concern the one field, so a form renders them beside it.
    The deferred type is resolved by name and never imported here; every
    instance carries the policy's messages as ``messages``.
    """
    return {"password": list(exc.messages)}


# The ``errors`` readers of the deferred types that carry a field map, keyed
# like the table above and promoted with it.
# not-request-path: read once per exception type, then promoted into _EXC_STATUS
_DEFERRED_ERRORS_OF: frozendict[tuple[str, str], ErrorsOf] = frozendict(
    {
        ("hyperdjango.auth.validators", "PasswordValidationError"): (
            _password_field_errors
        ),
    }
)


def _deferred_entry(klass):
    """The declared (status, safe_detail, errors_of) for a framework type, or None.

    Promotes a hit into ``_EXC_STATUS`` so only the first occurrence of a given
    type pays the tuple-key lookup.
    """
    key = (klass.__module__, klass.__qualname__)
    declared = _DEFERRED_EXC_STATUS.get(key)
    if declared is None:
        return None
    entry = (declared[0], declared[1], _DEFERRED_ERRORS_OF.get(key))
    # replace=True because this is the promotion of a declaration the framework
    # already made, not a second one: the caller only reaches here on a miss,
    # so there is nothing bound to conflict with, and an application that DID
    # bind this type first is answered from the registry before we are called.
    _EXC_STATUS.register(klass, entry, replace=True)
    return entry


def _resolve_status(exc):
    """Resolve (status, detail, errors, headers) for any exception, or None to
    fall through to the generic 500."""
    # (1) HTTPException / APIException — the intentional-result fast path.
    if isinstance(exc, HTTPException):
        return exc.status_code, exc.detail, exc.errors, (exc.headers or None)

    # (2) Registry (MRO-walked): the first registered base wins. A pushed
    # registration is consulted first, then the framework's own declarations —
    # so an application may override a framework status for its own subclass.
    for klass in type(exc).__mro__:
        entry = _EXC_STATUS.get(klass)
        if entry is None:
            entry = _deferred_entry(klass)
        if entry is not None:
            status, safe_detail, errors_of = entry
            detail = str(exc) if (safe_detail and str(exc)) else _reason(status)
            errors = errors_of(exc) if errors_of is not None else None
            return status, detail, errors, None

    return None


def exception_to_response(exc):
    """Map any exception to a ``Response`` — the ONE error-response policy.

    Resolution order: ``HTTPException``/``APIException`` status → the
    ``register_exception_status`` registry (MRO-walked) → generic 500. Body is
    always ``{"detail","status"}`` (+ ``errors`` when carried); ``headers``
    (e.g. ``Retry-After``) are forwarded.

    A registry-mapped exception's own message is surfaced as ``detail`` only
    when the registration marked it ``safe_detail`` (validation/not-found); an
    unmapped exception NEVER leaks internals (message/type/traceback) — its
    generic 500 detail is deterministic regardless of ``DEBUG``. Rich debug
    output is surfaced separately by the ASGI dispatch's HTML debug page
    (gated on the app's ``debug`` flag).
    """
    resolved = _resolve_status(exc)
    if resolved is not None:
        status, detail, errors, headers = resolved
        body = {"detail": detail, "status": status}
        if errors is not None:
            body["errors"] = errors
        # RFC 9110 §15.5.2 — a 401 the raiser did not give a challenge still
        # has to say how to authenticate. Every 401 raised as an exception
        # lands here, so this is where the MUST holds for all of them.
        if status == 401:
            headers = dict(headers or {})
            fill_auth_challenge(status, headers)
        # A 5xx is logged for the operator (the client only sees the safe
        # body). One a handler raised as an HTTPException chose its status —
        # a gateway timeout, a loop refused — and is not an unhandled error:
        # one warning naming it. A registry-mapped exception carried a real
        # cause (a database failure …): its traceback.
        if status >= 500:
            if isinstance(exc, HTTPException):
                logger.warning(
                    "handler answered {status}: {detail}", status=status, detail=detail
                )
            else:
                logger.exception("Unhandled error in handler")
        return Response.json(body, status=status, headers=headers)

    logger.exception("Unhandled error in handler")
    return Response.json({"detail": "Internal Server Error", "status": 500}, status=500)


@dataclass(frozen=True, slots=True)
class Refusal:
    """What the one error-response policy tells the caller about a refusal:
    its status, the detail it may read, the per-field messages the JSON body
    carries as ``errors`` (None when the refusal names no field) and the
    headers the response carries (``Retry-After`` on a 429, a 401's
    challenge) — everything :func:`exception_to_response` would send."""

    status: int
    detail: str
    errors: JSONValue = None
    headers: dict[str, str] = field(default_factory=dict)


def refusal_of(exc: BaseException) -> Refusal | None:
    """The status, caller-safe detail, field errors and headers
    :func:`exception_to_response` would answer for ``exc`` — for a handler
    that shows a refusal itself (a page re-rendered with it and its
    per-field messages, a form's flash message, a page that must still send
    ``Retry-After``) instead of answering it — or None when ``exc`` is a
    server fault (5xx, or mapped by nothing), which the caller raises on. The
    same resolution, so a page and the JSON route can never disagree about
    what a refusal says."""
    resolved = _resolve_status(exc)
    if resolved is None:
        return None
    status, detail, errors, headers = resolved
    if status >= 500:
        return None
    sent = dict(headers or {})
    if status == 401:
        fill_auth_challenge(status, sent)
    return Refusal(status, str(detail), errors, sent)


# The builtin PermissionError is a 403 wherever it escapes to the boundary.
register_exception_status(PermissionError, 403)

# Every error response begins as one of these, and every REST error reaches this
# constructor by name from `APIException.__init__`. A class named on a
# per-request path is a shared object whose reference count is written by each
# thread that loads it; this one lives for the process.
pin_class(HTTPException)
