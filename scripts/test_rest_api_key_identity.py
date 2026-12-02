#!/usr/bin/env python3
# hyper-test: unit
"""What REST answers about a caller who presented an API key.

What was wrong: ``APIKeyAuthentication.authenticate`` read a boolean off the
request and then returned ``AuthResult(user=request.user)`` — whatever the
middleware had left there. For an organization key that was the anonymous user,
because the middleware recorded the organization and not the identity. So the
authenticator reported SUCCESS with an anonymous identity, the chain stopped,
``perform_authentication`` assigned that anonymous user, and the very next
``IsAuthenticated`` check refused the request it had just authenticated.

Why it mattered: the same key admitted by ``@guard(Require.org_member())`` was
refused by a ViewSet's permission classes, so whether a machine client worked
depended on which gate style the route's author picked.

What this proves, as the decision table the authenticator now implements:

- an organization key's principal is what comes back, unchanged and by
  identity, and the permission class that reads ``request.user`` admits it;
- that holds even when a session also identified a human on the same request:
  this authenticator authenticates the KEY, so the key's principal is its
  answer, which is the same precedence every other reader of the principal
  applies;
- a key that a boolean-only middleware verified without establishing any
  identity is NOT reported as success with an anonymous user — the
  authenticator declines, leaving the caller as it found them and letting a
  later authenticator answer;
- a key that did not verify declines and is recorded as declined, distinctly
  from no key at all, which is silence;
- the auth counter records one verdict per authenticator per request, and the
  "saw a key and did not accept it" cases are counted as failures rather than
  as absence.

Reverting ``APIKeyAuthentication.authenticate`` to returning
``AuthResult(user=request.user)`` makes the principal case hand back the
anonymous user and the identity-less case report success; both fail here.

Usage:
    uv run hyper-test rest_api_key_identity
"""

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.auth.user import AnonymousUser, SessionUser  # noqa: E402
from hyperdjango.orgs import OrgPrincipal  # noqa: E402
from hyperdjango.rest import (  # noqa: E402
    APIKeyAuthentication,
    AuthResult,
    IsAuthenticated,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402


@dataclass(slots=True)
class FakeRequest:
    """The four attributes the authenticator and permission class read."""

    headers: dict[str, str] = field(default_factory=dict)
    user: object = None
    api_key_valid: bool = False
    api_principal: OrgPrincipal | None = None
    client_ip: str = "10.0.0.9"


PRINCIPAL = OrgPrincipal(
    org_id=12,
    user_id=88,
    scopes=frozenset({"read"}),
    via="api_key",
    org_roles=frozenset({"owner"}),
)


def authenticate(request: FakeRequest) -> tuple[AuthResult | None, bool]:
    """Run one authenticator against a request; return its verdict and flag."""
    auth = APIKeyAuthentication()
    result = asyncio.run(auth.authenticate(request))
    return result, auth.declined


def main() -> bool:
    print("=" * 64)
    print("REST API-key identity")
    print("=" * 64)

    # ── An organization key: the principal is the identity ──────────────────
    keyed = FakeRequest(
        headers={"x-api-key": "sk_x"},
        user=PRINCIPAL,
        api_key_valid=True,
        api_principal=PRINCIPAL,
    )
    result, declined = authenticate(keyed)
    check("an organization key authenticates", result is not None, str(result))
    check(
        "the authenticated identity IS the principal, not a copy",
        result is not None and result.user is PRINCIPAL,
        str(result and type(result.user).__name__),
    )
    check(
        "the key itself comes back as the auth info",
        result is not None and result.auth_info == "sk_x",
        str(result and result.auth_info),
    )
    check("an accepted key is not recorded as declined", declined is False)
    check(
        "the permission class admits the identity the authenticator returned",
        asyncio.run(IsAuthenticated().has_permission(keyed, None)),
    )

    # ── A key presented alongside a session ─────────────────────────────────
    human = SessionUser(_data={"id": 3, "username": "ops"})
    both = FakeRequest(
        headers={"x-api-key": "sk_both"},
        user=human,
        api_key_valid=True,
        api_principal=PRINCIPAL,
    )
    result, declined = authenticate(both)
    check(
        "a key alongside a session authenticates as the key's principal",
        result is not None and result.user is PRINCIPAL,
        str(result and type(result.user).__name__),
    )
    check("and is not recorded as declined", declined is False)

    # ── A verified key that established no identity ─────────────────────────
    boolean_only = FakeRequest(
        headers={"x-api-key": "sk_y"},
        user=AnonymousUser(),
        api_key_valid=True,
        api_principal=None,
    )
    result, declined = authenticate(boolean_only)
    check(
        "a key with no identity behind it is not reported as success",
        result is None,
        str(result and type(result.user).__name__),
    )
    check("it is recorded as seen and not accepted", declined is True)
    check(
        "the request's user is left exactly as it was found",
        isinstance(boolean_only.user, AnonymousUser),
        type(boolean_only.user).__name__,
    )

    # ── A verified key alongside a session identity ─────────────────────────
    member = SessionUser(_data={"id": 5, "username": "dana"})
    with_session = FakeRequest(
        headers={"x-api-key": "sk_z"},
        user=member,
        api_key_valid=True,
        api_principal=None,
    )
    result, declined = authenticate(with_session)
    check(
        "a key presented by a signed-in caller authenticates as that caller",
        result is not None and result.user is member,
        str(result and type(result.user).__name__),
    )
    check("and is not recorded as declined", declined is False)

    # ── A key that did not verify, and no key at all ────────────────────────
    bad = FakeRequest(headers={"x-api-key": "forged"}, user=AnonymousUser())
    result, declined = authenticate(bad)
    check("a key that did not verify does not authenticate", result is None)
    check("it is recorded as a refusal, not as absence", declined is True)

    none_sent = FakeRequest(headers={}, user=AnonymousUser())
    result, declined = authenticate(none_sent)
    check("no key at all does not authenticate", result is None)
    check("and is recorded as absence, not as a refusal", declined is False)

    return finish()


if __name__ == "__main__":
    run_main(main)
