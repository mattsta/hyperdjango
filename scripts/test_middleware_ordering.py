#!/usr/bin/env python3
"""Declared middleware ordering, and the bucket collapse it now prevents.

What was wrong. The platform hard-errored on exactly one ordering rule
(compression outside version injection) and every other constraint lived in
prose: a comment in one service, two documentation pages stating OPPOSITE
orders, and nothing anywhere the platform could read. Two of twenty-nine
middleware classes declared any ordering fact at all, and eight of eleven
shipped services installed their rate limiter OUTSIDE ``SessionAuth``.

Why it mattered. A limiter installed outside the middleware that establishes
identity never sees ``request.user``. All eight happened to use the default
``ip_key``, so the wrong order cost them nothing yet — but
``RateLimitMiddleware``'s own docstring advertises ``key_func=user_key`` as the
per-user usage, and following that docstring in any of the eight turns every
signed-in caller into ONE shared bucket that a single client can exhaust for
everybody. Nothing raises, nothing warns, and the application looks rate
limited.

What this proves. Every middleware class declares a ``MiddlewareOrder``, and
``MiddlewareStack.validate()`` — which ``HyperApp._startup()`` calls on every
serving path — refuses the wrong order with a message naming both middlewares
and the fix. The bucket-collapse outcome is exercised directly: with the
limiter INSIDE the establisher two signed-in callers land in two buckets; with
it outside they land in one, and that stack no longer boots. The refusal is
driven through ``_startup()``, not through the validator in isolation, so it is
the real boot path both the native server and the ASGI lifespan take.

Reverting the ``after=frozenset({IdentityEstablisher})`` declaration on
``RateLimitMiddleware`` leaves the collapse reachable and fails the refusal
checks; reverting the loop in ``MiddlewareStack.validate()`` fails all of them.

# hyper-test: unit

Usage:
    uv run hyper-test middleware_ordering
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Response
from hyperdjango.auth.api_keys import APIKeyAuth
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import SessionUser
from hyperdjango.logging.access import AccessLogMiddleware
from hyperdjango.messages import MessageMiddleware
from hyperdjango.metering import MeterEngine, MeteringMiddleware
from hyperdjango.middleware.ordering import (
    BodyEncoder,
    IdentityEstablisher,
    MiddlewareOrder,
    TenantEstablisher,
    declared_order,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.ratelimit import (
    RateLimitMiddleware,
    RuleBasedRateLimitMiddleware,
    TieredRateLimitMiddleware,
    user_key,
)
from hyperdjango.request import Request
from hyperdjango.signing import SigningKey
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    CORSMiddleware,
    MiddlewareStack,
    SecurityHeadersMiddleware,
    TimingMiddleware,
    VersionMiddleware,
)
from hyperdjango.tenancy import TenantMiddleware
from hyperdjango.testkit import check, finish, run_main


class _OrderingKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key model, so OrgAPIKeyAuth can be built to be inspected."""

    class Meta:
        table = "ordering_detector_keys"

    class TokenConfig:
        keys = [SigningKey(secret="ordering-detector-key-secret-0123456789", version=1)]
        key_display_prefix = "sk_order_"

    id: int = Field(primary_key=True, auto=True)


def _none(request) -> None:
    """A tenant resolver that scopes nothing — the stack shape is the subject."""
    return None


@dataclass(slots=True)
class _Login(IdentityEstablisher):
    """A minimal identity establisher: it is what SessionAuth is to the stack.

    Keying off the CAPABILITY rather than off ``SessionAuth`` by name is the
    point of the marker, so the detector uses a class the platform has never
    heard of.
    """

    user: SessionUser

    async def __call__(self, request, call_next):
        request.user = self.user
        return await call_next(request)


@dataclass(slots=True)
class _KeysSeen:
    """The bucket key the limiter computed on each request."""

    keys: list[str] = field(default_factory=list)


def _request(path: str = "/x") -> Request:
    return Request(
        method="GET",
        path=path,
        headers={},
        body=b"",
        query_string="",
        scope={"client": ("10.0.0.7", 51000)},
    )


def _session_user(uid: int, name: str) -> SessionUser:
    return SessionUser(
        {
            "id": uid,
            "username": name,
            "is_authenticated": True,
            "groups": [],
            "permissions": [],
        }
    )


async def _handler(request):
    return Response.json({"ok": True})


def _validate(middlewares: list[object]) -> Exception | None:
    """Run the platform's stack validation; return whatever it raised."""
    stack = MiddlewareStack()
    for mw in middlewares:
        stack.add(mw)
    try:
        stack.validate()
    except RuntimeError as exc:
        return exc
    return None


def _boot(middlewares: list[object]) -> Exception | None:
    """Drive HyperApp._startup() — the one boot sequence every path takes."""
    app = HyperApp(title="ordering-detector")
    for mw in middlewares:
        app.use(mw)

    async def run() -> Exception | None:
        try:
            await app.startup()
        except RuntimeError as exc:
            return exc
        return None

    return asyncio.run(run())


def check_bucket_collapse() -> None:
    """The outcome the ordering rule exists to prevent, measured both ways."""
    seen = _KeysSeen()

    def spy(request) -> str:
        key = user_key(request)
        seen.keys.append(key)
        return key

    alice = _Login(user=_session_user(7, "alice"))
    bob = _Login(user=_session_user(9, "bob"))

    def keys_for(limiter_first: bool) -> list[str]:
        out: list[str] = []
        for login in (alice, bob):
            limiter = RateLimitMiddleware(
                max_requests=1000, window_seconds=60, key_func=spy
            )
            order = [limiter, login] if limiter_first else [login, limiter]
            stack = MiddlewareStack()
            for mw in order:
                stack.add(mw)
            wrapped = stack.wrap(_handler)
            seen.keys.clear()
            asyncio.run(wrapped(_request()))
            out.append(seen.keys[-1])
        return out

    inside = keys_for(limiter_first=False)
    check(
        "outcome: inside the establisher, two callers get two buckets",
        inside == ["user:7", "user:9"],
        str(inside),
    )

    outside = keys_for(limiter_first=True)
    check(
        "outcome: outside it, both callers collapse into one bucket",
        outside[0] == outside[1] and outside[0].startswith("ip:"),
        str(outside),
    )
    check(
        "outcome: and that stack no longer boots, so the collapse cannot ship",
        isinstance(
            _boot(
                [
                    RateLimitMiddleware(
                        max_requests=1000, window_seconds=60, key_func=spy
                    ),
                    SessionAuth(secret="ordering-detector-secret"),
                ]
            ),
            RuntimeError,
        ),
    )


def check_documented_order() -> None:
    """The one documented chain boots; each documented-wrong order is refused."""
    secret = "ordering-detector-secret-0123456789"

    right = _boot(
        [
            SecurityHeadersMiddleware(hsts=False),
            TimingMiddleware(),
            CORSMiddleware(origins=["*"]),
            SessionAuth(secret=secret),
            RateLimitMiddleware(max_requests=100, window_seconds=60),
        ]
    )
    check(
        "startup: the documented order (auth then rate limit) boots",
        right is None,
        repr(right),
    )

    wrong = _boot(
        [
            RateLimitMiddleware(max_requests=100, window_seconds=60),
            SessionAuth(secret=secret),
        ]
    )
    check(
        "startup: the previously shipped order (rate limit then auth) is refused",
        isinstance(wrong, RuntimeError),
        repr(wrong),
    )
    message = str(wrong) if wrong else ""
    check(
        "startup: the refusal names both middlewares and the capability",
        "RateLimitMiddleware" in message
        and "SessionAuth" in message
        and "IdentityEstablisher" in message,
        message,
    )
    check(
        "startup: the refusal states the fix as the two app.use() calls",
        "app.use(SessionAuth(...)) then app.use(RateLimitMiddleware(...))" in message,
        message,
    )
    check(
        "startup: the refusal explains what breaks, not only that it is wrong",
        "one bucket" in message or "single anonymous bucket" in message,
        message,
    )

    check(
        "startup: an API-key establisher satisfies the same constraint",
        _boot(
            [
                APIKeyAuth(validate_func=_accepts_k),
                RateLimitMiddleware(max_requests=100, window_seconds=60),
            ]
        )
        is None,
    )
    check(
        "startup: a rate limiter with no establisher at all is fine",
        _boot([RateLimitMiddleware(max_requests=100, window_seconds=60)]) is None,
    )
    check(
        "startup: flash messages outside the session store are refused too",
        isinstance(
            _boot([MessageMiddleware(), SessionAuth(secret=secret)]), RuntimeError
        ),
    )
    check(
        "startup: the other two limiters carry the same constraint",
        declared_order(TieredRateLimitMiddleware(tiers={"free": {}})).after
        == frozenset({IdentityEstablisher})
        and declared_order(RuleBasedRateLimitMiddleware(tiers={"free": {}})).after
        == frozenset({IdentityEstablisher}),
    )


async def _accepts_k(key: str) -> bool:
    """The key check an APIKeyAuth is built with."""
    return key == "k"


def check_declarations() -> None:
    """Every fact is declared, including the "no requirement" ones."""
    cases: list[tuple[str, object]] = [
        ("SessionAuth", SessionAuth(secret="x" * 32)),
        ("APIKeyAuth", APIKeyAuth(validate_func=_accepts_k)),
        ("CORSMiddleware", CORSMiddleware()),
        ("TimingMiddleware", TimingMiddleware()),
        ("SecurityHeadersMiddleware", SecurityHeadersMiddleware(hsts=False)),
        ("CompressionMiddleware", CompressionMiddleware()),
        ("AccessLogMiddleware", AccessLogMiddleware()),
        ("MessageMiddleware", MessageMiddleware()),
        ("RateLimitMiddleware", RateLimitMiddleware(max_requests=1, window_seconds=1)),
        ("VersionMiddleware", VersionMiddleware()),
    ]
    for name, mw in cases:
        order = declared_order(mw)
        check(
            f"declaration: {name} states a fact with a reason",
            isinstance(order, MiddlewareOrder) and bool(order.reason),
            repr(order),
        )

    check(
        "declaration: SessionAuth carries the IdentityEstablisher capability",
        isinstance(SessionAuth(secret="x" * 32), IdentityEstablisher),
    )
    check(
        "declaration: APIKeyAuth carries it too",
        isinstance(APIKeyAuth(validate_func=_accepts_k), IdentityEstablisher),
    )
    check(
        "declaration: CompressionMiddleware is a BodyEncoder, not an establisher",
        isinstance(CompressionMiddleware(), BodyEncoder)
        and not isinstance(CompressionMiddleware(), IdentityEstablisher),
    )

    async def plain(request, call_next):
        return await call_next(request)

    check(
        "declaration: an undeclared third-party middleware is never rejected",
        _validate([plain, RateLimitMiddleware(max_requests=1, window_seconds=1)])
        is None
        and not declared_order(plain).after,
    )

    @dataclass(slots=True)
    class _StricterLimiter(RateLimitMiddleware):
        """A subclass inherits the parent's constraint."""

    check(
        "declaration: a subclass inherits its parent's fact",
        declared_order(_StricterLimiter(max_requests=1, window_seconds=1)).after
        == frozenset({IdentityEstablisher}),
    )


def check_tenant_and_metering() -> None:
    """The three facts the organizational stack rested on prose for.

    ``install_organizations`` used to hand-roll one of them — a backwards scan
    for ``SessionAuth`` — which caught a tenant resolver installed before the
    session and could not catch a session installed after it. The other two
    were stated nowhere: a usage meter reads the tenant the resolver
    established, and nothing said so.
    """
    secret = "ordering-detector-secret-0123456789"

    tenant = TenantMiddleware(resolve_tenant=lambda request: None)
    meter = MeteringMiddleware(engine=MeterEngine(None))
    key_auth = OrgAPIKeyAuth(model=_OrderingKey)

    check(
        "declaration: TenantMiddleware carries the TenantEstablisher capability",
        isinstance(tenant, TenantEstablisher),
    )
    check(
        "declaration: and states that it sits inside an identity establisher",
        declared_order(tenant).after == frozenset({IdentityEstablisher})
        and bool(declared_order(tenant).reason),
        repr(declared_order(tenant)),
    )
    check(
        "declaration: MeteringMiddleware sits inside both",
        declared_order(meter).after
        == frozenset({IdentityEstablisher, TenantEstablisher})
        and bool(declared_order(meter).reason),
        repr(declared_order(meter)),
    )
    check(
        "declaration: OrgAPIKeyAuth carries IdentityEstablisher, with a reason",
        isinstance(key_auth, IdentityEstablisher)
        and bool(declared_order(key_auth).reason),
        repr(declared_order(key_auth)),
    )

    check(
        "startup: session then tenant boots",
        _boot([SessionAuth(secret=secret), TenantMiddleware(resolve_tenant=_none)])
        is None,
    )
    refused = _boot(
        [TenantMiddleware(resolve_tenant=_none), SessionAuth(secret=secret)]
    )
    check(
        "startup: tenant before the session is refused",
        isinstance(refused, RuntimeError),
        repr(refused),
    )
    message = str(refused) if refused else ""
    check(
        "startup: naming both middlewares and the capability",
        "TenantMiddleware" in message
        and "SessionAuth" in message
        and "IdentityEstablisher" in message,
        message,
    )
    check(
        "startup: an API-key establisher satisfies the tenant constraint too",
        _boot(
            [OrgAPIKeyAuth(model=_OrderingKey), TenantMiddleware(resolve_tenant=_none)]
        )
        is None,
    )
    check(
        "startup: a tenant middleware with no establisher at all is fine",
        _boot([TenantMiddleware(resolve_tenant=_none)]) is None,
    )

    check(
        "startup: tenant then meter boots",
        _boot(
            [
                SessionAuth(secret=secret),
                TenantMiddleware(resolve_tenant=_none),
                MeteringMiddleware(engine=MeterEngine(None)),
            ]
        )
        is None,
    )
    metered_first = _boot(
        [
            SessionAuth(secret=secret),
            MeteringMiddleware(engine=MeterEngine(None)),
            TenantMiddleware(resolve_tenant=_none),
        ]
    )
    check(
        "startup: a meter outside the tenant it bills is refused",
        isinstance(metered_first, RuntimeError),
        repr(metered_first),
    )
    check(
        "startup: and the refusal says what it bills wrong",
        "account" in str(metered_first or ""),
        str(metered_first),
    )


def main() -> int:
    check_declarations()
    check_documented_order()
    check_tenant_and_metering()
    check_bucket_collapse()
    return finish()


if __name__ == "__main__":
    run_main(main)
