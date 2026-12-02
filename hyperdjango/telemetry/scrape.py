"""One ``/metrics``: ``app.mount_metrics()``, gated by one rule.

A ``/metrics`` body exposes a deployment's metric names and traffic shape, so
every service gates it the same way -- one route, one rule, one answer to a
scraper, whichever service it scrapes:

* ``TELEMETRY_SCRAPE_TOKEN`` (a platform setting) is the scrape's credential:
  a request presenting ``Authorization: Scrape <token>`` is served. Prometheus
  presents it (``authorization: {type: Scrape, credentials: <token>}``), and so
  does ``hyper doctor``'s own probe (``hyperdjango.doctor._scrape``), from the
  same setting. While a token is rotated, ``TELEMETRY_SCRAPE_TOKEN_FALLBACKS``
  names the previous ones, which are served too (``scrape_token_fallbacks``).
* ``permission=`` (an option of the same route) also admits a signed-in caller
  -- a session or an API key, whatever the application's authentication put
  on ``request.user`` -- holding that RBAC permission: an operator reading the
  exposition in a browser, or a scraper with an account.
* ``identities=`` (an option too) also admits a SERVICE identity -- a
  :class:`~hyperdjango.auth.service_identity.ServiceIdentityAuth` caller
  presenting its bearer token or client certificate -- that holds the
  :data:`METRICS_SCOPE` scope (or ``*``): a peer service, or a scraper holding
  a service credential rather than the deployment's scrape token. The check
  is the authority's audited ``gate`` (action ``metrics``), so a refused
  identity writes the service's own ``metrics``/``denied`` access row too.
* With no token configured, the scrape is served only with ``DEBUG`` on (a
  development server needs no credential); with ``DEBUG`` off it is served to
  no one but a permission holder or an admitted identity.
* Anything else is the unified 404: a gated route is not advertised. Every
  refusal, on every service, is recorded the same way: a
  ``SecurityEvent.METRICS_SCRAPE_REFUSED`` row in the platform's security log
  (when the application installed one) and a count in
  ``hyperdjango_telemetry_scrapes_refused_total{reason}``, ``reason`` one of
  :class:`ScrapeRefusal`. A served scrape records nothing -- a poller would
  flood the trail.

``Scrape`` rather than ``Bearer``: an ``Authorization: Bearer`` header is an
API-key credential to the platform's key authentication, which would read the
scrape token as a key and refuse it before the route ran.

Usage::

    telemetry = configure_from_settings(app)
    if telemetry is not None and telemetry.prometheus_sink is not None:
        app.mount_metrics(telemetry.prometheus_sink.handler)
        # or, admitting operators who hold a permission as well:
        app.mount_metrics(handler, permission="telemetry.read")
        # or, admitting a service identity holding the `metrics` scope:
        app.mount_metrics(handler, identities=service_auth)

No service registers ``/metrics`` itself
(``tests/test_services_mount_metrics_through_the_platform.py``).
"""

import inspect
import secrets
import weakref
from collections.abc import Awaitable, Callable
from typing import Final

from hyperdjango.conf import (
    SCRAPE_SCHEME,
    get_setting,
    scrape_authorization,
    scrape_token,
    scrape_token_fallbacks,
)
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.telemetry.metrics import CounterVec
lazy from hyperdjango.app import HyperApp
lazy from hyperdjango.auth.service_identity import ServiceIdentityAuth
lazy from hyperdjango.mtls import resolve_client_cert

# Lazy: the security log imports the telemetry package, which imports this.
lazy from hyperdjango.security import SecurityEvent, arecord_security_event

#: The scope a service identity holds to scrape ``/metrics`` (``identities=``).
METRICS_SCOPE: Final = "metrics"

#: The action a service identity's scrape is gated (and a refusal audited)
#: under in the service's own access log.
METRICS_ACTION: Final = "metrics"


class ScrapeRefusal(StrEnum):
    """Why a ``/metrics`` request was refused: the ``reason`` label of
    ``hyperdjango_telemetry_scrapes_refused_total`` and the detail of the
    security-log row. Bounded: the label never carries request text."""

    #: No ``Authorization`` header and no signed-in caller.
    NO_CREDENTIAL = "no_credential"
    #: ``Authorization: Scrape`` with a token that is neither the configured
    #: one nor a ``TELEMETRY_SCRAPE_TOKEN_FALLBACKS`` entry (or none is
    #: configured).
    WRONG_TOKEN = "wrong_token"
    #: A signed-in caller without the route's ``permission=``.
    NOT_PERMITTED = "not_permitted"
    #: A credential the ``identities=`` authority refused: unknown, revoked,
    #: or an identity without :data:`METRICS_SCOPE`.
    IDENTITY_REFUSED = "identity_refused"
    #: Any other ``Authorization`` value.
    UNKNOWN_CREDENTIAL = "unknown_credential"


_scrapes_refused = CounterVec(
    "hyperdjango_telemetry_scrapes_refused_total",
    "/metrics requests refused by the one scrape rule, by reason.",
    ("reason",),
)


def presents_scrape_token(presented: str, token: str) -> bool:
    """Whether the ``Authorization`` value ``presented`` carries ``token``.

    Constant time, compared as bytes: a header can carry any character, and
    :func:`secrets.compare_digest` refuses a non-ASCII ``str`` with a
    ``TypeError`` — a 500 for a hostile header instead of a refusal.
    """
    if not token:
        return False
    return secrets.compare_digest(
        presented.encode("utf-8", "surrogatepass"),
        scrape_authorization(token).encode("ascii"),
    )


def admits_scrape(request: Request, permission: str | None = None) -> bool:
    """Whether the one ``/metrics`` rule (module docstring) serves
    ``request`` without asking an identity authority: the configured scrape
    token presented, else (``permission`` given) a signed-in holder of that
    permission, else -- no token configured -- ``DEBUG`` on."""
    token = scrape_token()
    if token:
        presented = request.headers.get("authorization", "")
        # Every candidate is compared (no early exit on the first): how many
        # tokens were tried before a match is not something to time.
        matched = False
        for candidate in (token, *scrape_token_fallbacks()):
            matched = presents_scrape_token(presented, candidate) or matched
        if matched:
            return True
    if permission is not None:
        user = request.user
        if user is not None and user.is_authenticated and user.has_perm(permission):
            return True
    return not token and bool(get_setting("DEBUG"))


def presents_identity_credential(request: Request) -> bool:
    """Whether ``request`` carries a service identity's credential: a bearer
    token, or a client certificate the platform attested -- the two legs
    :func:`hyperdjango.identity.resolve_identity` reads."""
    presented = request.headers.get("authorization", "")
    if presented[:7].lower() == "bearer ":
        return True
    return resolve_client_cert(request) is not None


def refusal_reason(
    request: Request, permission: str | None, identity_refused: bool
) -> ScrapeRefusal:
    """Why the rule refused ``request`` (one :class:`ScrapeRefusal`)."""
    if identity_refused:
        return ScrapeRefusal.IDENTITY_REFUSED
    presented = request.headers.get("authorization", "")
    if presented[: len(SCRAPE_SCHEME) + 1].lower() == f"{SCRAPE_SCHEME.lower()} ":
        return ScrapeRefusal.WRONG_TOKEN
    user = request.user
    if permission is not None and user is not None and user.is_authenticated:
        return ScrapeRefusal.NOT_PERMITTED
    if presented:
        return ScrapeRefusal.UNKNOWN_CREDENTIAL
    return ScrapeRefusal.NO_CREDENTIAL


async def refuse_scrape(request: Request, reason: ScrapeRefusal) -> None:
    """Record one refused scrape the platform's way: the counter, then the
    security-log row (nothing when no log is installed; a failed write is
    warned and swallowed by the log, never raised into the refusal)."""
    _scrapes_refused.inc_tuple((reason.value,))
    await arecord_security_event(
        SecurityEvent.METRICS_SCRAPE_REFUSED, request, detail=f"reason={reason.value}"
    )


#: Every route handler :func:`mount_metrics` registered: the gated scrapes.
#: Held weakly -- a handler lives as long as its route -- and read by the
#: doctor's ``security/metrics_ungated`` to tell a ``/metrics`` route that
#: went through the gate from one an application registered by hand.
_GATED_HANDLERS: weakref.WeakSet[Callable[[Request], Awaitable[Response]]] = (
    weakref.WeakSet()
)


def is_gated_scrape(handler: Callable[..., Awaitable[Response]]) -> bool:
    """Whether ``handler`` (or what it wraps) is a scrape route
    :func:`mount_metrics` registered, behind the one rule."""
    return inspect.unwrap(handler, stop=_GATED_HANDLERS.__contains__) in _GATED_HANDLERS


def mount_metrics(
    app: HyperApp,
    handler: Callable[[Request], Awaitable[Response]],
    *,
    permission: str | None = None,
    identities: ServiceIdentityAuth | None = None,
    path: str = "/metrics",
) -> None:
    """Register ``app``'s ``/metrics`` (``path``): ``handler``'s exposition
    for a scrape the one rule admits (module docstring), the unified 404 --
    recorded by :func:`refuse_scrape` -- for any other.
    ``HyperApp.mount_metrics`` is this."""

    async def metrics(request: Request) -> Response:
        if admits_scrape(request, permission):
            return await handler(request)
        identity_refused = False
        if identities is not None:
            # Every request the rule did not admit goes through the
            # authority's audited gate, so the service's own access log keeps
            # its metrics/denied row for an anonymous scrape as well.
            try:
                await identities.gate(
                    request, action=METRICS_ACTION, scope=METRICS_SCOPE
                )
            except HTTPException:
                identity_refused = presents_identity_credential(request)
            else:
                return await handler(request)
        await refuse_scrape(
            request, refusal_reason(request, permission, identity_refused)
        )
        raise HTTPException(404, "Not Found")

    _GATED_HANDLERS.add(metrics)
    app.get(path)(metrics)


__all__ = [
    "METRICS_ACTION",
    "METRICS_SCOPE",
    "SCRAPE_SCHEME",
    "ScrapeRefusal",
    "admits_scrape",
    "is_gated_scrape",
    "mount_metrics",
    "presents_identity_credential",
    "presents_scrape_token",
    "refusal_reason",
    "refuse_scrape",
    "scrape_authorization",
    "scrape_token",
]
