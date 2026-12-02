"""Property tests for organization resolution over random memberships × claims.

The resolver's whole security value is that a client-supplied organization claim
can never widen the caller's reach. Two properties encode that over randomly
generated membership sets, random header and path claims, and random policies:

1. Whatever the resolver returns is an organization the caller is a member of
   (or the API principal's own organization) — never an organization it merely
   named.
2. The only exception it ever raises is ``TenantResolutionError``, the
   fail-closed signal the tenant middleware maps to a denial. Anything else
   (a TypeError on a malformed header, an IndexError on a odd path) would
   surface as a 500 and, worse, could escape the middleware's fail-closed
   handling.

# hyper-test: unit
"""

import contextlib

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.auth.user import SessionUser
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.request import Request
from hyperdjango.tenancy import TenantKind, TenantResolutionError
from hyperdjango.testkit import finish, run_main
from hyperdjango.testkit.property import run_property

# Slugs deliberately overlap with id-shaped text so an all-digit slug and a
# numeric id claim are generated against each other.
slugs = st.sampled_from(["acme", "globex", "initech", "42", "7", "", "a b", "ACME"])
org_ids = st.integers(min_value=1, max_value=50)

memberships = st.lists(
    st.tuples(org_ids, slugs, st.booleans()),
    max_size=5,
).map(
    lambda rows: [
        {
            "id": oid,
            "slug": slug,
            "name": slug or f"org-{oid}",
            "default": default,
            "roles": [],
        }
        for oid, slug, default in rows
    ]
)

claims = st.one_of(
    st.none(),
    slugs,
    st.integers(min_value=-5, max_value=60).map(str),
    st.text(max_size=8),
)

policies = st.builds(
    OrgPolicy,
    require_org=st.booleans(),
    allow_switch=st.booleans(),
    path_prefix=st.sampled_from(["", "/o/"]),
)


def build_request(orgs, active, header_claim, path_claim, principal) -> Request:
    headers = {} if header_claim is None else {"x-org-id": header_claim}
    path = "/dash" if path_claim is None else f"/o/{path_claim}/x"
    request = Request(method="GET", path=path, headers=headers)
    request.user = SessionUser(
        {
            "id": 1,
            "username": "u",
            "orgs": orgs,
            "active_org_id": active,
            "org_roles": [],
            "org_permissions": [],
        }
    )
    request.api_principal = principal
    return request


@given(
    orgs=memberships,
    active_index=st.integers(min_value=-1, max_value=4),
    header_claim=claims,
    path_claim=claims,
    policy=policies,
    principal_org=st.one_of(st.none(), org_ids),
)
@settings(max_examples=400)
def property_never_resolves_a_non_member_org(
    orgs, active_index, header_claim, path_claim, policy, principal_org
):
    """A resolved organization is always one the caller actually holds."""
    member_ids = {entry["id"] for entry in orgs}
    active = orgs[active_index]["id"] if 0 <= active_index < len(orgs) else None
    principal = (
        None
        if principal_org is None
        else OrgPrincipal(
            org_id=principal_org, user_id=1, scopes=frozenset(), via="api_key"
        )
    )
    resolve = make_org_resolver(policy)
    request = build_request(orgs, active, header_claim, path_claim, principal)

    try:
        ref = resolve(request)
    except TenantResolutionError:
        return

    if ref is None:
        assert not policy.require_org or principal is None, (
            "require_org must never resolve an authenticated request to None"
        )
        return
    assert ref.kind is TenantKind.ORGANIZATION, (
        f"resolved a non-organization tenant: {ref!r}"
    )
    if principal is not None:
        assert ref.tenant_id == principal_org, (
            f"api principal resolved to {ref.tenant_id}, not its own {principal_org}"
        )
        return
    assert ref.tenant_id in member_ids, (
        f"resolved organization {ref.tenant_id} is not in the membership set "
        f"{sorted(member_ids)} (header={header_claim!r} path={path_claim!r})"
    )


@given(
    orgs=memberships,
    active_index=st.integers(min_value=-1, max_value=4),
    header_claim=claims,
    path_claim=claims,
    policy=policies,
)
@settings(max_examples=400)
def property_only_raises_tenant_resolution_error(
    orgs, active_index, header_claim, path_claim, policy
):
    """Every failure is the fail-closed signal, never an unexpected error."""
    active = orgs[active_index]["id"] if 0 <= active_index < len(orgs) else None
    resolve = make_org_resolver(policy)
    request = build_request(orgs, active, header_claim, path_claim, None)
    with contextlib.suppress(TenantResolutionError):
        resolve(request)


def main() -> bool:
    run_property(property_never_resolves_a_non_member_org)
    run_property(property_only_raises_tenant_resolution_error)
    return finish()


if __name__ == "__main__":
    run_main(main)
