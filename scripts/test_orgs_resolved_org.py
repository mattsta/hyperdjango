"""Every request-path resolver names the SAME organization the request resolved to.

The multi-membership shape offers one way to act inside a non-active membership
without switching session: claim it on the request. The resolver verifies the
claim against the caller's own memberships and establishes it as the tenant
context, so rows, roles and keys all follow it.

Four other resolvers used to answer the same question for themselves, each with
the same precedence and the same omission — API-key principal, then the
SESSION's active organization, skipping the resolved one entirely. A claimed
request therefore read one organization's rows while being rate-limited,
plan-tiered, metered and attributed against another. One organization's plan
could throttle work done in a second, and the second's paid tier was
unreachable without a session switch.

These checks drive both shapes — no claim, and a claim — and assert that every
consumer agrees with the resolver. Disagreement is the defect, so the
assertions compare the answers to each other rather than to a constant.

Run: uv run hyper-test orgs_resolved_org
"""

# hyper-test: unit

from hyperdjango.auth.user import SessionUser
from hyperdjango.metering import member_account, resolve_account
from hyperdjango.orgs.context import current_principal
from hyperdjango.orgs.plans import request_org_id
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.ratelimit import org_key
from hyperdjango.tenancy import (
    ORG_TENANT_TYPE,
    TenantKind,
    TenantKindMismatch,
    tenant_context,
)
from hyperdjango.testkit import check, finish, run_main

ACME_ID = 11
GLOBEX_ID = 22
USER_ID = 7

ORGS = [
    {
        "id": ACME_ID,
        "slug": "acme",
        "name": "Acme",
        "default": True,
        "roles": ["admin"],
    },
    {
        "id": GLOBEX_ID,
        "slug": "globex",
        "name": "Globex",
        "default": False,
        "roles": ["member"],
    },
]


class _Request:
    """A request carrying only the typed attributes every resolver reads."""

    api_principal = None

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.path = "/api/projects"
        self.user = SessionUser(
            {
                "user_id": USER_ID,
                "id": USER_ID,
                "username": "member",
                "orgs": ORGS,
                "active_org_id": ACME_ID,
                "org_roles": ["admin"],
                "org_permissions": [],
            }
        )


def _answers(request) -> dict[str, object]:
    """What each consumer believes, inside the resolved context."""
    return {
        "request_org_id": request_org_id(request),
        "org_key": org_key(request),
        "resolve_account": resolve_account(request),
        "principal_org_id": current_principal(request).org_id,
        "principal_roles": current_principal(request).org_roles,
    }


def _resolve_and_ask(headers: dict[str, str]) -> tuple[int, dict[str, object]]:
    """Resolve the request the way the middleware does, then ask every consumer.

    The resolver returns the reference; the middleware is what installs it as
    the context. This mirrors that so the consumers are asked under the same
    conditions a real request gives them.
    """
    resolve = make_org_resolver(OrgPolicy())
    request = _Request(headers)
    ref = resolve(request)
    with tenant_context(ref.tenant_id, kind=ORG_TENANT_TYPE):
        return ref.tenant_id, _answers(request)


def test_no_claim_resolves_to_the_active_organization() -> None:
    """The ordinary request: everything names the session's active org."""
    resolved, answers = _resolve_and_ask({})
    check("the resolver picks the active organization", resolved == ACME_ID)
    # account-id-format: the rate-limit bucket key, which shares the prefix and is not
    # an account id; spelled out so a change to either is visible here
    check(
        "every consumer agrees with the resolver",
        answers["request_org_id"] == resolved
        and answers["org_key"] == f"org:{resolved}"
        and answers["resolve_account"] == member_account(USER_ID, resolved)
        and answers["principal_org_id"] == resolved,
        str(answers),
    )


def test_a_claim_moves_every_consumer_with_it() -> None:
    """The claimed request: the whole request acts inside the claimed org."""
    resolved, answers = _resolve_and_ask({"x-org-id": "globex"})
    check(
        "the resolver honours the verified claim",
        resolved == GLOBEX_ID,
        f"resolved={resolved}",
    )
    check(
        "the plan tier reads the claimed organization",
        answers["request_org_id"] == GLOBEX_ID,
        f"got {answers['request_org_id']} — one org's plan can throttle another's work",
    )
    # account-id-format: the rate-limit bucket key, which shares the prefix and is not
    # an account id; spelled out so a change to either is visible here
    check(
        "the rate-limit bucket is the claimed organization's",
        answers["org_key"] == f"org:{GLOBEX_ID}",
        f"got {answers['org_key']}",
    )
    check(
        "usage meters against the claimed organization",
        answers["resolve_account"] == member_account(USER_ID, GLOBEX_ID),
        f"got {answers['resolve_account']} — usage is billed to the wrong tenant",
    )
    check(
        "the principal names the claimed organization",
        answers["principal_org_id"] == GLOBEX_ID,
        f"got {answers['principal_org_id']} — a write attributed here lands "
        "in the wrong organization while every guard passes",
    )


def test_the_principal_carries_the_claimed_organizations_roles() -> None:
    """Roles must move with the organization, or the principal contradicts itself."""
    _resolved, answers = _resolve_and_ask({"x-org-id": "globex"})
    check(
        "the principal reports the roles held in the claimed organization",
        answers["principal_roles"] == frozenset({"member"}),
        f"got {set(answers['principal_roles'])} — these are the OTHER "
        "organization's roles, and they are more privileged",
    )
    check(
        "and not the active organization's roles",
        "admin" not in answers["principal_roles"],
    )


def test_a_context_of_another_kind_is_refused_not_guessed() -> None:
    """A team context is not an organization, and not a reason to name one.

    The id itself must never be read as an organization id — it comes from
    another table. Nor may the session's active organization stand in for it:
    the rows this request reads come from team 999, so billing, throttling and
    attribution against Acme would describe work that did not happen there.
    Two scopes, two different answers, so the request is refused.
    """
    request = _Request({})
    with tenant_context(999, kind=TenantKind.TEAM):
        raised = None
        try:
            request_org_id(request)
        except TenantKindMismatch as exc:
            raised = exc
        check(
            "a team context is refused rather than answered",
            raised is not None,
            "a differently-kinded tenant produced an organization id",
        )
        check(
            "the refusal names both kinds",
            raised is not None
            and raised.expected is TenantKind.ORGANIZATION
            and raised.actual is TenantKind.TEAM,
            repr(raised),
        )
        check(
            "and the team id is not the id it refused with",
            raised is not None and str(999) not in str(raised),
        )


def main() -> bool:
    print("\n── no claim ──")
    test_no_claim_resolves_to_the_active_organization()
    print("\n── with a verified claim ──")
    test_a_claim_moves_every_consumer_with_it()
    test_the_principal_carries_the_claimed_organizations_roles()
    print("\n── tenant kind is respected ──")
    test_a_context_of_another_kind_is_refused_not_guessed()
    return finish()


if __name__ == "__main__":
    run_main(main)
