"""Declared middleware ordering facts — the one place a stack rule is stated.

A middleware whose correctness depends on WHERE it sits relative to the rest of
the stack says so here, as a ``middleware_order`` class attribute the platform
reads at startup (:meth:`hyperdjango.standalone_middleware.MiddlewareStack.validate`,
called from the one startup sequence every serving path shares).

This module deliberately imports nothing from the framework: the middlewares
that declare facts include ones :mod:`hyperdjango.standalone_middleware` itself
imports (the logger, the telemetry facade), so the declaration vocabulary has to
be reachable from every layer without a cycle.
"""

from dataclasses import dataclass


@dataclass(slots=True, eq=False)
class BodyEncoder:
    """Capability marker: this middleware rewrites the response body into an
    encoded form.

    Gzip compression is the case that exists today; anything that re-encodes
    the bytes (brotli, encryption, a framing layer) belongs here too. Subclass
    it so middlewares that must operate on the DECODED body — HTML injectors,
    body-hashing ETag writers, anything that does a byte scan — can state the
    ordering requirement against the CAPABILITY instead of against a specific
    plugin class.

    Ordering, given how :class:`MiddlewareStack` composes: the first-registered
    middleware is the OUTERMOST, so on the way out responses unwind
    innermost-first and the LAST-registered middleware touches the body FIRST.
    A ``BodyEncoder`` must therefore be registered BEFORE (outside) anything
    that needs the decoded body.

    Empty by design: it declares a property of the middleware, not an interface
    to call. ``eq=False`` keeps identity equality: a capability marker has no
    value to compare, and the stack validator locates itself by identity.
    """


@dataclass(slots=True, eq=False)
class IdentityEstablisher:
    """Capability marker: this middleware decides WHO the caller is.

    ``SessionAuth`` and ``APIKeyAuth`` are the cases that ship today; anything
    that resolves a credential into ``request.user`` — a bearer-token reader, an
    mTLS principal resolver, an SSO header trust boundary — belongs here too.
    Subclass it so middlewares whose behaviour depends on knowing the caller —
    a rate limiter keyed per user, a quota meter, a flash-message store on the
    session — can state their ordering requirement against the CAPABILITY
    rather than against one concrete class.

    Ordering, given how :class:`MiddlewareStack` composes: the first-registered
    middleware is the OUTERMOST, so requests are seen in registration order. An
    ``IdentityEstablisher`` must therefore be registered BEFORE anything that
    reads the identity it establishes.

    Empty by design: it declares a property of the middleware, not an interface
    to call. ``eq=False`` keeps identity equality.
    """


@dataclass(slots=True, eq=False)
class TenantEstablisher:
    """Capability marker: this middleware decides WHICH TENANT the request acts in.

    ``TenantMiddleware`` is the case that ships today, whichever resolver it is
    given — a header reader, a subdomain lookup, the organizations layer's
    membership-verified resolver. Anything else that scopes a request to a
    tenant before the handler runs belongs here too. Subclass it so middlewares
    whose behaviour depends on knowing the tenant — a meter that bills an
    account, a limiter keyed per organization, a cache partitioned by tenant —
    can state their ordering requirement against the CAPABILITY rather than
    against one concrete class.

    Ordering, given how :class:`MiddlewareStack` composes: the first-registered
    middleware is the OUTERMOST, so requests are seen in registration order. A
    ``TenantEstablisher`` must therefore be registered BEFORE anything that
    reads the tenant it establishes — and AFTER any
    :class:`IdentityEstablisher` whose session it resolves the tenant from.

    Empty by design: it declares a property of the middleware, not an interface
    to call. ``eq=False`` keeps identity equality.
    """


@dataclass(frozen=True, slots=True)
class MiddlewareOrder:
    """One middleware class's declared position relative to the rest of a stack.

    Every middleware class in the framework declares one of these as a
    ``middleware_order`` class attribute — including the classes with nothing
    to require, for which ``MiddlewareOrder(reason="...")`` with both sets empty
    is the positive statement "my behaviour does not depend on where I sit, and
    here is why". An ordering rule that lives only in a comment, a doc page or a
    reviewer's memory is a rule the platform cannot check, which is how eight of
    eleven shipped services came to install a rate limiter outside the
    authentication that names its buckets.

    ``after`` — types (capability markers, or concrete classes) that must ALL be
    registered before this middleware. ``before`` — types that must all be
    registered after it. Presence is never required: a constraint says where a
    middleware goes RELATIVE to another when both are installed, so a stack with
    no identity establisher at all satisfies ``after={IdentityEstablisher}``
    vacuously.

    ``reason`` is appended to the startup refusal, so an operator reading the
    traceback learns what breaks in the wrong order rather than only that it is
    wrong.
    """

    after: frozenset[type] = frozenset()
    before: frozenset[type] = frozenset()
    reason: str = ""


_UNDECLARED_ORDER = MiddlewareOrder()


def declared_order(middleware: object) -> MiddlewareOrder:
    """The ordering fact ``middleware``'s class declares, or an empty one.

    Resolved by walking the MRO for a class body that defines
    ``middleware_order``, so a subclass inherits its parent's constraint and may
    override it. A plain async function, or any third-party middleware that
    declares nothing, carries no constraint and is never rejected — the platform
    can only enforce what a class chose to state.
    """
    for klass in type(middleware).__mro__:
        declared = klass.__dict__.get("middleware_order")
        if declared is not None:
            return declared
    return _UNDECLARED_ORDER


def order_refusal(
    owner: object,
    required: type,
    offender: object,
    reason: str,
    *,
    owner_first: bool,
) -> str:
    """Build the startup refusal for one violated ordering constraint."""
    own_name = type(owner).__name__
    off_name = type(offender).__name__
    req_name = required.__name__
    if owner_first:
        fix = f"app.use({own_name}(...)) then app.use({off_name}(...))"
        stated = f"must be registered BEFORE every {req_name}"
        found = f"{off_name} is registered before it"
    else:
        fix = f"app.use({off_name}(...)) then app.use({own_name}(...))"
        stated = f"must be registered AFTER every {req_name}"
        found = f"{off_name} is registered after it"
    tail = f" {reason}" if reason else ""
    return (
        f"Middleware order: {own_name} declares that it {stated}, but "
        f"{found}. Registration order is request order — the first-registered "
        f"middleware is the outermost — so build the stack as: {fix}.{tail}"
    )
