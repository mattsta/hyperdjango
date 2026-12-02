"""The standard middleware stack, installed by one call.

Every bundled service wrote its stack out by hand, and the copies drifted: a
compression middleware in none of them though the platform prescribes
Compression before Version, a version middleware in four, CSRF missing from
services that serve cookie-authenticated pages, timing in seventeen, security
headers with HSTS forced off in production in most. The layers and their order
are the platform's decision — the ordering declarations in
:mod:`hyperdjango.middleware.ordering` already refuse a wrong order at startup
— so the platform installs them, and a service writes only what is its own:
which clients it serves, its session, its CORS policy, its CSRF exemptions, a
content-security policy, a rate limit.

Usage::

    from hyperdjango.auth.sessions import SessionAuth
    from hyperdjango.web_stack import WebProfile, use_web_stack

    auth = SessionAuth.from_settings()
    use_web_stack(app, WebProfile.BROWSER, session=auth, rate_limit=True)

The stack, outermost first:

- ``TimingMiddleware`` — the response time of everything inside it.
- ``CompressionMiddleware`` then ``VersionMiddleware`` (BROWSER only) — the
  encoder outside the HTML injector, as the injector declares it must be.
- ``SecurityHeadersMiddleware`` — ``hsts`` on whenever the application is not
  in DEBUG, unless a service passes its own.
- ``CORSMiddleware`` — when a service passes one.
- ``CSRFMiddleware`` — whenever there is a session, because CSRF protects the
  ambient credential and the session cookie is that credential. Under BROWSER
  every unsafe request carries the token; under API only the unsafe requests
  that carry the session cookie do (a machine client presenting its own
  credential has nothing a cross-site page could ride). A HyperAdmin checks
  its own token and declares its prefix CSRF-owned (``Router.mark_csrf_owned``),
  so the layer stands aside there whatever the exemptions say.
- the session, then any further identity establishers (an API-key reader).
- the rate limiter, when asked for — inside every identity establisher, so a
  per-caller key sees the caller.

A service with no session (callers that present a service identity or nothing
at all) passes none: it gets timing, security headers, its CORS policy and its
limiter, and no CSRF layer, since there is no ambient credential to protect.
"""

from dataclasses import dataclass

from hyperdjango.app import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.enums import StrEnum
from hyperdjango.middleware.ordering import IdentityEstablisher
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    CORSMiddleware,
    CSRFMiddleware,
    SecurityHeadersMiddleware,
    TimingMiddleware,
    VersionMiddleware,
)


class WebProfile(StrEnum):
    """Which clients an application's requests come from.

    ``BROWSER`` — a browser that holds the session cookie: every unsafe
    request needs CSRF protection (a cross-site form would otherwise post as
    whoever is signed in), its pages are worth compressing, and it runs the
    version cohort script. ``API`` — machine clients that authenticate each
    request with a credential they present (an API key, a bearer token); when
    such an application also signs people in with a session cookie, the
    requests that carry that cookie are CSRF-checked exactly as a browser's.
    """

    BROWSER = "browser"
    API = "api"


#: One layer of the stack: a middleware class this module installs, or an
#: identity establisher the application hands it.
type Layer = (
    TimingMiddleware
    | CompressionMiddleware
    | VersionMiddleware
    | SecurityHeadersMiddleware
    | CORSMiddleware
    | CSRFMiddleware
    | IdentityEstablisher
    | RateLimitMiddleware
)


@dataclass(frozen=True, slots=True)
class WebStack:
    """What :func:`use_web_stack` installed, outermost first."""

    profile: WebProfile
    layers: tuple[str, ...]


def use_web_stack(
    app: HyperApp,
    profile: WebProfile,
    *,
    session: SessionAuth | None = None,
    identities: tuple[IdentityEstablisher, ...] = (),
    security: SecurityHeadersMiddleware | None = None,
    csp: str | None = None,
    cors: CORSMiddleware | None = None,
    csrf_exempt_prefixes: frozenset[str] = frozenset(),
    csrf_exempt_paths: frozenset[str] = frozenset(),
    rate_limit: bool | RateLimitMiddleware = False,
) -> WebStack:
    """Install the standard middleware stack for ``profile`` on ``app``.

    ``session`` is the application's session authentication
    (``SessionAuth.from_settings()``), or ``None`` for an application nobody
    signs in to with a cookie; ``identities`` are further identity
    establishers registered after it. ``csp`` is the service's own
    content-security policy, set on the default
    ``SecurityHeadersMiddleware(hsts=not app.debug)`` — HSTS stays the
    stack's decision and the other headers stay the settings'
    (``SECURE_*``, ``X_FRAME_OPTIONS``). ``security`` replaces the default
    whole, for a service whose headers no setting expresses. The CSRF layer is
    installed whenever there is a session (see the module docstring for what
    each profile checks); its exemptions are ``csrf_exempt_prefixes`` and
    ``csrf_exempt_paths`` (a HyperAdmin needs none: it declares its own
    prefix CSRF-owned on the router). A request whose only credential is an API key it
    presents (no session cookie) is never CSRF-checked — a cross-site forger
    cannot set that header. ``rate_limit=True`` installs
    ``RateLimitMiddleware()``, which reads ``RATE_LIMIT_REQUESTS`` and
    ``RATE_LIMIT_WINDOW_SECONDS``; a configured limiter is installed in the same
    place.

    Call it before any other ``app.use``: what a service adds afterwards sits
    inside this stack, and the ordering declarations still refuse, at startup,
    anything registered in the wrong place.
    """
    installed: list[Layer] = [TimingMiddleware()]
    if profile is WebProfile.BROWSER:
        installed += [CompressionMiddleware(), VersionMiddleware()]
    installed.append(
        security
        if security is not None
        else SecurityHeadersMiddleware(hsts=not app.debug, csp=csp)
    )
    if cors is not None:
        installed.append(cors)
    if session is not None:
        installed.append(
            CSRFMiddleware(
                exempt_prefixes=set(csrf_exempt_prefixes),
                exempt_paths=set(csrf_exempt_paths),
                session_cookies=frozenset({session.cookie_name}),
                ambient_only=profile is WebProfile.API,
            )
        )
        installed.append(session)
    installed.extend(identities)
    if isinstance(rate_limit, RateLimitMiddleware):
        installed.append(rate_limit)
    elif rate_limit:
        installed.append(RateLimitMiddleware())
    for middleware in installed:
        app.use(middleware)
    return WebStack(
        profile=profile,
        layers=tuple(type(middleware).__name__ for middleware in installed),
    )
