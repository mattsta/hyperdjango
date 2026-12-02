"""Organization tenant resolution: every branch of the membership-verified matrix.

The resolver is the layer's headline security argument: an organization claim
is honored ONLY when the session's materialized membership set contains it, and
a claim that cannot be honored denies the request instead of quietly serving the
caller's own organization. These checks pin that matrix:

- no user (public) and no active organization under both ``require_org`` values,
- a member with no claim resolving to the session's active organization,
- a header claim by slug and by numeric id, including a claim on a membership
  that is NOT the active one,
- a non-member claim, a malformed/empty claim, and a claim while switching is
  disabled, all raising ``TenantResolutionError``,
- the path-prefix claim form,
- the ``exempt_paths`` matrix: with and without membership, on and off an
  exempt prefix, so onboarding stays reachable and everything else fail-closed,
- an API-key principal taking precedence over the session.

# hyper-test: unit
"""

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.request import Request
from hyperdjango.tenancy import TenantKind, TenantResolutionError
from hyperdjango.testkit import check, finish, run_main

ACME = {"id": 7, "slug": "acme", "name": "Acme", "default": True, "roles": ["admin"]}
GLOBEX = {
    "id": 9,
    "slug": "globex",
    "name": "Globex",
    "default": False,
    "roles": ["member"],
}


def member_user(active: int | None = 7, orgs=(ACME, GLOBEX)) -> SessionUser:
    """A session user with materialized memberships."""
    return SessionUser(
        {
            "id": 1,
            "username": "m",
            "orgs": list(orgs),
            "active_org_id": active,
            "org_roles": ["admin"],
            "org_permissions": [],
        }
    )


def make_request(
    user=None,
    headers: dict[str, str] | None = None,
    path: str = "/",
    principal=None,
) -> Request:
    """A request carrying the state the resolver reads — and nothing else."""
    request = Request(method="GET", path=path, headers=headers or {})
    request.user = user
    request.api_principal = principal
    return request


def denies(resolve, request) -> str | None:
    """The denial message when resolution fails closed, else None."""
    try:
        resolve(request)
    except TenantResolutionError as exc:
        return str(exc)
    return None


def run_tests() -> None:
    policy = OrgPolicy()
    resolve = make_org_resolver(policy)

    # ── No user ──────────────────────────────────────────────────────────
    check("no user resolves public", resolve(make_request(None)) is None)
    check(
        "anonymous user resolves public",
        resolve(make_request(AnonymousUser())) is None,
    )

    # ── Member, no claim ─────────────────────────────────────────────────
    ref = resolve(make_request(member_user()))
    check(
        "member with no claim gets the active organization",
        ref is not None and ref.tenant_id == 7 and ref.kind is TenantKind.ORGANIZATION,
        f"got {ref!r}",
    )

    # ── Member, explicit claims ──────────────────────────────────────────
    ref = resolve(make_request(member_user(), headers={"x-org-id": "globex"}))
    check(
        "slug claim on a non-active membership scopes that request",
        ref is not None and ref.tenant_id == 9,
        f"got {ref!r}",
    )
    ref = resolve(make_request(member_user(), headers={"x-org-id": "9"}))
    check("numeric id claim resolves", ref is not None and ref.tenant_id == 9)
    ref = resolve(make_request(member_user(), headers={"X-Org-Id": "acme"}))
    check(
        "header lookup is case-insensitive",
        ref is not None and ref.tenant_id == 7,
    )

    # ── Refused claims ───────────────────────────────────────────────────
    check(
        "non-member slug claim denies",
        denies(resolve, make_request(member_user(), headers={"x-org-id": "initech"}))
        is not None,
    )
    check(
        "non-member id claim denies",
        denies(resolve, make_request(member_user(), headers={"x-org-id": "12345"}))
        is not None,
    )
    check(
        "malformed claim denies rather than falling back to the active org",
        denies(resolve, make_request(member_user(), headers={"x-org-id": "!!!"}))
        is not None,
    )
    check(
        "a Unicode-digit claim denies rather than raising past the resolver",
        denies(resolve, make_request(member_user(), headers={"x-org-id": "²"}))
        is not None,
    )
    check(
        "whitespace-only claim denies",
        denies(resolve, make_request(member_user(), headers={"x-org-id": "   "}))
        is not None,
    )
    # An id-shaped slug must not be read as another organization's id.
    digit_slug = {
        "id": 3,
        "slug": "42",
        "name": "Digits",
        "default": True,
        "roles": [],
    }
    numeric_user = member_user(active=3, orgs=(digit_slug,))
    ref = resolve(make_request(numeric_user, headers={"x-org-id": "42"}))
    check(
        "an all-digit slug matches its own membership, not organization 42",
        ref is not None and ref.tenant_id == 3,
        f"got {ref!r}",
    )

    # ── Switching disabled ───────────────────────────────────────────────
    no_switch = make_org_resolver(OrgPolicy(allow_switch=False))
    check(
        "claim with switching disabled denies",
        denies(no_switch, make_request(member_user(), headers={"x-org-id": "globex"}))
        is not None,
    )
    ref = no_switch(make_request(member_user()))
    check(
        "no claim with switching disabled still resolves the active org",
        ref is not None and ref.tenant_id == 7,
    )

    # ── No active organization ───────────────────────────────────────────
    no_org_user = member_user(active=None, orgs=())
    check(
        "require_org denies a member-less authenticated request",
        denies(resolve, make_request(no_org_user)) is not None,
    )
    optional = make_org_resolver(OrgPolicy(require_org=False))
    check(
        "require_org=False serves a member-less request unscoped",
        optional(make_request(no_org_user)) is None,
    )

    # ── Exempt paths: the onboarding door, and only that door ────────────
    # The matrix that matters: {exempt, non-exempt} × {no membership, member}.
    exempting = make_org_resolver(
        OrgPolicy(exempt_paths=("/onboarding", "/api/invites/"))
    )
    check(
        "a member-less request on an exempt path resolves public, not denied",
        exempting(make_request(no_org_user, path="/onboarding")) is None,
    )
    check(
        "the exemption is a prefix, covering routes beneath it",
        exempting(make_request(no_org_user, path="/api/invites/accept")) is None,
    )
    check(
        "a member-less request off the exempt paths is still denied",
        denies(exempting, make_request(no_org_user, path="/api/projects")) is not None,
    )
    check(
        "a near-miss path does not inherit the exemption",
        denies(exempting, make_request(no_org_user, path="/api/invite")) is not None,
    )
    ref = exempting(make_request(member_user(), path="/onboarding"))
    check(
        "a member on an exempt path still gets their active organization",
        ref is not None and ref.tenant_id == 7,
        f"got {ref!r}",
    )
    ref = exempting(make_request(member_user(), path="/api/projects"))
    check(
        "a member off the exempt paths is unaffected",
        ref is not None and ref.tenant_id == 7,
    )
    # An exempt path opens the route; it never honors a claim the caller has
    # no membership for.
    check(
        "an unowned claim on an exempt path is still refused",
        denies(
            exempting,
            make_request(no_org_user, headers={"x-org-id": "acme"}, path="/onboarding"),
        )
        is not None,
    )

    # ── Path prefix ──────────────────────────────────────────────────────
    path_policy = OrgPolicy(path_prefix="/o/")
    path_resolve = make_org_resolver(path_policy)
    ref = path_resolve(make_request(member_user(), path="/o/globex/projects"))
    check(
        "path prefix claim resolves",
        ref is not None and ref.tenant_id == 9,
        f"got {ref!r}",
    )
    ref = path_resolve(make_request(member_user(), path="/dashboard"))
    check(
        "a path outside the prefix makes no claim",
        ref is not None and ref.tenant_id == 7,
    )
    check(
        "empty path segment under the prefix denies",
        denies(path_resolve, make_request(member_user(), path="/o//projects"))
        is not None,
    )
    check(
        "non-member path claim denies",
        denies(path_resolve, make_request(member_user(), path="/o/initech/x"))
        is not None,
    )
    ref = path_resolve(
        make_request(member_user(), headers={"x-org-id": "acme"}, path="/o/globex/x")
    )
    check(
        "header wins over a stale path claim",
        ref is not None and ref.tenant_id == 7,
    )

    # ── API-key principal ────────────────────────────────────────────────
    principal = OrgPrincipal(
        org_id=99, user_id=1, scopes=frozenset({"read"}), via="api_key"
    )
    ref = resolve(make_request(member_user(), principal=principal))
    check(
        "api principal takes precedence over the session's active org",
        ref is not None and ref.tenant_id == 99 and ref.kind is TenantKind.ORGANIZATION,
        f"got {ref!r}",
    )
    ref = resolve(
        make_request(member_user(), headers={"x-org-id": "globex"}, principal=principal)
    )
    check(
        "api principal ignores a client header claim",
        ref is not None and ref.tenant_id == 99,
    )
    ref = resolve(make_request(None, principal=principal))
    check(
        "api principal resolves without any session user",
        ref is not None and ref.tenant_id == 99,
    )


def main() -> bool:
    run_tests()
    return finish()


if __name__ == "__main__":
    run_main(main)
