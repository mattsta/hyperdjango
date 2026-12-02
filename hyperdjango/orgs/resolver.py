"""Membership-verified organization resolution for ``TenantMiddleware``.

The tenancy layer's built-in header resolver trusts whatever organization the
client names. This one does not: every claim is checked against the membership
set materialized in the session at login, so a request can only ever be scoped
to an organization the caller actually belongs to. That check costs one
dictionary lookup, whatever the caller's membership count, and no database
access — except for the one claim the session cannot answer, a membership its
cap left out, which costs one indexed read.

Revocation still reaches it promptly: removing a member bumps the user's auth
epoch, which invalidates the sessions carrying the stale membership set.

Failure is closed and explicit. ``None`` means "explicitly public, no
organization scoping"; anything the caller claimed but may not have raises
:class:`~hyperdjango.tenancy.TenantResolutionError`, which the middleware
already turns into a 403 rather than running the request unscoped.

Usage:
    from hyperdjango.orgs.resolver import make_org_resolver
    from hyperdjango.tenancy import TenantMiddleware

    resolver = make_org_resolver(policy)
    app.use(TenantMiddleware(resolve_tenant=resolver.resolve_or_lookup))
"""

from dataclasses import dataclass

from hyperdjango.conf import get_setting
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.orgs.context import ORG_TENANT_TYPE
from hyperdjango.orgs.policy import OrgPolicy, pin_policy
from hyperdjango.orgs.session import ORG_CLAIM_MAX_LENGTH, lookup_membership
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.tracing import current_span
from hyperdjango.tenancy import TenantRef, TenantResolutionError


def _claim_from_path(path: str, prefix: str) -> str | None:
    """The organization segment of ``/<prefix>/<claim>/...``, or None.

    A request that does not enter the organization-routed prefix makes no
    claim; a request that enters it with an empty segment claims nothing
    resolvable, which the caller treats as a malformed claim.
    """
    if not path.startswith(prefix):
        return None
    return path[len(prefix) :].split("/", 1)[0]


#: The route beneath a claim path that names an organization on purpose rather
#: than acting inside it: switching INTO an organization names one the session
#: is not acting in, so its segment is not a claim.
_UNCLAIMED_TAIL = "switch"


def _claim_from_route(path: str, prefixes: tuple[str, ...]) -> str | None:
    """The organization segment of ``<claim path><slug>[/...]``, or None.

    No segment (the collection route itself) and the switch route claim
    nothing. One ``startswith`` per declared prefix — the installer declares
    one.
    """
    for prefix in prefixes:
        if path.startswith(prefix):
            slug, _, tail = path[len(prefix) :].partition("/")
            if not slug or tail == _UNCLAIMED_TAIL:
                return None
            return slug
    return None


def _explicit_claim(request, policy: OrgPolicy) -> tuple[str | None, bool]:
    """The organization the request explicitly claims, and whether it came
    from a claim path (``policy.claim_paths``) rather than the header or the
    organization-first path prefix.

    The header is authoritative when present, so a switched client does not
    silently keep the organization baked into its URLs. A claim-path request
    that also sends the header is scoped to the header's organization, and the
    route under the claim path refuses a slug that disagrees with it.
    """
    claimed = request.headers.get(policy.header, "")
    if claimed:
        return claimed.strip(), False
    if policy.path_prefix:
        return _claim_from_path(request.path, policy.path_prefix), False
    if policy.claim_paths:
        return _claim_from_route(request.path, policy.claim_paths), True
    return None, False


_resolver_total = _tel_metrics.CounterVec(
    "hyperdjango_org_resolver_total",
    "Organization resolution outcomes by result. 'claim_denied' is a caller "
    "naming an organization they do not belong to — a sweep across slugs shows "
    "here and nowhere else",
    label_names=("result",),
)


def _mark_span(org_id: int) -> None:
    """Put the resolved organization on the request's span.

    This is the seam rather than ``TenantMiddleware`` because this function is
    what DECIDES the organization: it is reached on every path that produces
    one — a key principal, an explicit claim, a session's active organization —
    and it is the only one of those that knows the answer is an organization
    rather than some other tenant kind. Putting it in core tenancy instead
    would mean core branching on an organizations-specific tenant type to name
    an organizations-specific attribute.

    ``org.id=12345`` is about thirteen bytes of the span's 128-byte attribute
    budget, which is what that budget is for; anything longer (the slug, the
    membership set) belongs in the log record, which carries the trace id.
    """
    span = current_span()
    if span is not None and span.handle != 0:
        span.set_attr_int("org.id", org_id)


@dataclass(slots=True, frozen=True)
class OrgResolver:
    """The tenant resolver ``TenantMiddleware`` runs, enforcing one policy.

    Two entry points, because the question has two costs.

    :meth:`__call__` answers from the session alone — no database access, on
    any path — and is what a caller drives synchronously.

    :meth:`resolve_or_lookup` is what the middleware runs. It is the same
    answer, except for the ONE case the session cannot answer: a claim naming a
    membership the session's cap left out. Then, and only then, it asks the
    database for that one membership.

    Resolution order:

    1. An API-key principal scopes the request to its own organization — the
       key middleware already verified the key belongs there.
    2. An unauthenticated request resolves to None (public); authentication is
       a route's concern, not the resolver's.
    3. An explicit claim (header, else path prefix) is honored when it names
       one of the caller's memberships, and — unless it names the session's
       ACTIVE organization, which selects nothing and is therefore not a
       switch — when the policy allows switching. Otherwise it is refused,
       never downgraded to the active organization: silently serving a
       different organization than the one named is how cross-organization
       writes happen.
    4. With no claim, the session's active organization applies.
    5. With no active organization, ``require_org`` decides between a denial
       and an unscoped public request — except on a path the policy exempts,
       which resolves to None so a user who belongs to nothing yet can still
       reach the route that gives them an organization (accept an invitation,
       create the first one). The exemption is a door, not a grant: it hands
       back no organization at all, so a ``TenantMixin`` query on that request
       is unscoped and under ``TENANT_STRICT`` returns nothing.
    """

    policy: OrgPolicy

    def __post_init__(self) -> None:
        # A resolver is built once, at installation, and called by
        # TenantMiddleware on every request; it and the policy strings it
        # reads per call are pinned so no serving thread counts references on
        # them. See ``pin_policy``.
        pin_policy(self.policy)
        immortal(self)

    def __call__(self, request) -> TenantRef | None:
        """The organization this request is scoped to, from the session alone."""
        policy = self.policy
        principal = request.api_principal
        if principal is not None:
            _resolver_total.inc_tuple(("api_key",))
            _mark_span(principal.org_id)
            return TenantRef(tenant_id=principal.org_id, kind=ORG_TENANT_TYPE)

        user = request.user
        if user is None or not user.is_authenticated:
            _resolver_total.inc_tuple(("anonymous",))
            return None

        claimed, routed = _explicit_claim(request, policy)
        if claimed is not None:
            # The caller's own identity resolves the claim, out of the index
            # it built when its membership set was decoded. Walking the list
            # here made a claim cost time proportional to how many
            # organizations the caller belongs to — and the shape that walked
            # it twice, a claim by id that matched no slug, cost the most.
            #
            # A claim longer than any slug names nothing, and is not handed on:
            # the id form reaches int(), which raises past the interpreter's
            # digit limit, so a 5000-digit header used to be a 500 on every
            # organization-scoped route. One length comparison.
            match = (
                user.find_org(claimed)
                if claimed and len(claimed) <= ORG_CLAIM_MAX_LENGTH
                else None
            )
            if match is None and routed:
                # A URL naming an organization the caller does not belong to
                # selects nothing, so the request resolves below as if it named
                # none — the session's active organization, or none — and the
                # route under the claim path, which requires its slug to BE the
                # resolved organization, answers it with its 404: the same for
                # an organization that exists and one that does not. Refusing
                # it here would answer 403 instead, which tells a stranger the
                # slug was worth refusing.
                _resolver_total.inc_tuple(("claim_denied",))
            else:
                # allow_switch governs SWITCHING — selecting a membership other
                # than the one the session is already acting in. A claim that
                # names the active organization selects nothing, so it is
                # honored here whatever the policy says. Refusing it made the
                # organization-first shape unconfigurable: with a path_prefix
                # set, every request under the prefix carries a claim, so
                # allow_switch=False refused the caller's own organization on
                # its own URL and nothing under the prefix could be reached.
                if not policy.allow_switch and (
                    match is None or match.id != user.org_id
                ):
                    _resolver_total.inc_tuple(("switch_disabled",))
                    raise TenantResolutionError(
                        "Organization switching is disabled; this request "
                        "selects an organization other than the session's "
                        "active one."
                    )
                if not claimed:
                    _resolver_total.inc_tuple(("empty_claim",))
                    raise TenantResolutionError("Empty organization claim.")
                if match is None:
                    # The one branch that is an ATTEMPT rather than a state: a
                    # caller naming an organization they are not in. Recorded
                    # durably, because this is the event that proves the
                    # membership-verified resolver did its job.
                    _resolver_total.inc_tuple(("claim_denied",))
                    span = current_span()
                    if span is not None and span.handle != 0:
                        span.add_event("org.claim_denied")
                    raise TenantResolutionError(
                        f"Not a member of organization {claimed!r}."
                    )
                _resolver_total.inc_tuple(("claim_allowed",))
                _mark_span(match.id)
                return TenantRef(tenant_id=match.id, kind=ORG_TENANT_TYPE)

        active = user.org_id
        if active is None:
            if policy.require_org and not policy.is_exempt(request.path):
                _resolver_total.inc_tuple(("no_membership",))
                raise TenantResolutionError("No organization membership.")
            _resolver_total.inc_tuple(("no_org",))
            return None
        _resolver_total.inc_tuple(("active",))
        _mark_span(active)
        return TenantRef(tenant_id=active, kind=ORG_TENANT_TYPE)

    async def resolve_or_lookup(self, request) -> TenantRef | None:
        """The same answer, plus the one the session cannot give on its own.

        A session carries at most ``ORG_SESSION_MAX_MEMBERSHIPS`` entries, so a
        user in more organizations than that has memberships their session
        cannot speak for. Answering from the session alone refused those
        requests as "not a member", which is the wrong answer to a true claim:
        the membership exists, and the only reason the request failed is that
        the session was capped.

        So a claim that misses the session falls through to ONE database read —
        under three conditions that together keep this off every other request.
        The session must be AT the cap, because only then can it have left a
        membership out; the policy must allow switching, since otherwise the
        claim is refused for a different reason before membership is even
        asked; and the caller must have presented a session rather than a key,
        whose organization is already decided. A caller sweeping slugs they do
        not hold therefore buys no database traffic unless they are themselves
        in enough organizations to fill the cap, and then one indexed read that
        returns nothing.
        """
        policy = self.policy
        if policy.allow_switch and request.api_principal is None:
            user = request.user
            if user is not None and user.is_authenticated:
                claimed, _routed = _explicit_claim(request, policy)
                if (
                    claimed
                    and len(claimed) <= ORG_CLAIM_MAX_LENGTH
                    and user.find_org(claimed) is None
                    and _at_cap(user)
                ):
                    entry = await lookup_membership(user.id, claimed)
                    if entry is not None:
                        _resolver_total.inc_tuple(("claim_looked_up",))
                        _mark_span(entry.id)
                        return TenantRef(tenant_id=entry.id, kind=ORG_TENANT_TYPE)
        return self(request)


def _at_cap(user) -> bool:
    """Whether this session's membership list could have left one out.

    The materializer caps the list and keeps the active organization in it, so
    a session holding fewer entries than the cap holds ALL of the caller's
    memberships and there is nothing a database read could add. ``None``
    (``none``) disables the cap entirely, and then nothing was ever omitted.
    """
    cap = get_setting("ORG_SESSION_MAX_MEMBERSHIPS")
    return cap is not None and len(user.orgs) >= cap


def make_org_resolver(policy: OrgPolicy) -> OrgResolver:
    """Build the tenant resolver enforcing ``policy``.

    Hand ``resolver.resolve_or_lookup`` to ``TenantMiddleware`` — that is what
    :func:`~hyperdjango.orgs.install_organizations` does — so a claim on a
    membership the session's cap omitted still resolves. The object itself is
    callable and synchronous, and answers from the session alone.
    """
    return OrgResolver(policy)


# TenantMiddleware calls the resolver on every request, and it reads its
# policy's fields on every call.
pin_class(OrgResolver)


__all__ = ["OrgResolver", "make_org_resolver"]
