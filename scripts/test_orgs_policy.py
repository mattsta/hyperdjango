"""Tests for hyperdjango.orgs.policy — the organizational product-shape policy.

Proves:
  1. OrgPolicy.from_settings() reflects the shipped ORG_* defaults
  2. from_settings() honors overridden settings, including both enum modes
  3. An unknown ORG_MEMBERSHIP / ORG_SIGNUP value raises OrgPolicyError
  4. Each construction-time validation rule rejects its bad input
  5. The dataclass is frozen and slotted (no mutation, no stray attributes)
  6. Both documented product shapes construct cleanly
  7. exempt_paths parse from ORG_EXEMPT_PATHS, validate, match by prefix, and
     extend without mutating the policy the application wrote

Run: uv run python scripts/test_orgs_policy.py
"""

# hyper-test: unit

from unittest.mock import patch

from hyperdjango.conf import DEFAULTS
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.testkit import check, finish, run_main


def _raises(fn) -> OrgPolicyError | None:
    """Run ``fn`` and return the OrgPolicyError it raised, or None."""
    try:
        fn()
    except OrgPolicyError as exc:
        return exc
    return None


def main() -> bool:
    print("\n── Defaults from settings ──")
    policy = OrgPolicy.from_settings()
    check("default membership is MULTI", policy.membership is MembershipMode.MULTI)
    check("default signup is OPEN", policy.signup is SignupMode.OPEN)
    check("default personal_org False", policy.personal_org is False)
    check("default require_org True", policy.require_org is True)
    check("default allow_switch True", policy.allow_switch is True)
    check("default header x-org-id", policy.header == "x-org-id")
    check("default path_prefix empty", policy.path_prefix == "")
    check("default exempt_paths empty", policy.exempt_paths == ())
    check("from_settings matches explicit default OrgPolicy", policy == OrgPolicy())

    print("\n── Overridden settings ──")
    overrides = {
        "ORG_MEMBERSHIP": "single",
        "ORG_SIGNUP": "invite",
        "ORG_PERSONAL": False,
        "ORG_REQUIRE": False,
        "ORG_ALLOW_SWITCH": False,
        "ORG_HEADER": "x-tenant",
        "ORG_PATH_PREFIX": "/o/",
        "ORG_EXEMPT_PATHS": "/onboarding, /api/invites/ ,",
    }
    with patch.dict(DEFAULTS, overrides):
        p = OrgPolicy.from_settings()
    check("override membership SINGLE", p.membership is MembershipMode.SINGLE)
    check("override signup INVITE", p.signup is SignupMode.INVITE)
    check("override require_org False", p.require_org is False)
    check("override allow_switch False", p.allow_switch is False)
    check("override header", p.header == "x-tenant")
    check("override path_prefix", p.path_prefix == "/o/")
    check(
        "ORG_EXEMPT_PATHS splits on commas, strips, and drops blanks",
        p.exempt_paths == ("/onboarding", "/api/invites/"),
        str(p.exempt_paths),
    )
    with patch.dict(DEFAULTS, {"ORG_EXEMPT_PATHS": ""}):
        check(
            "an empty ORG_EXEMPT_PATHS exempts nothing",
            OrgPolicy.from_settings().exempt_paths == (),
        )
    with patch.dict(DEFAULTS, {"ORG_EXEMPT_PATHS": "onboarding"}):
        check(
            "a relative ORG_EXEMPT_PATHS entry is rejected, not silently dead",
            _raises(OrgPolicy.from_settings) is not None,
        )

    print("\n── Invalid enum settings ──")
    with patch.dict(DEFAULTS, {"ORG_MEMBERSHIP": "many"}):
        exc = _raises(OrgPolicy.from_settings)
    check("bad ORG_MEMBERSHIP raises OrgPolicyError", exc is not None)
    check(
        "bad ORG_MEMBERSHIP names the setting and valid values",
        exc is not None and "ORG_MEMBERSHIP" in str(exc) and "'multi'" in str(exc),
        str(exc),
    )
    with patch.dict(DEFAULTS, {"ORG_SIGNUP": "closed"}):
        exc = _raises(OrgPolicy.from_settings)
    check("bad ORG_SIGNUP raises OrgPolicyError", exc is not None)

    print("\n── Construction validation ──")
    exc = _raises(
        lambda: OrgPolicy(membership=MembershipMode.SINGLE, personal_org=True)
    )
    check("personal_org + SINGLE rejected", exc is not None)
    check(
        "personal_org error explains the conflict",
        exc is not None and "personal_org" in str(exc),
        str(exc),
    )
    check(
        "personal_org + MULTI accepted",
        OrgPolicy(membership=MembershipMode.MULTI, personal_org=True).personal_org,
    )

    check("uppercase header rejected", _raises(lambda: OrgPolicy(header="X-Org-Id")))
    check("empty header rejected", _raises(lambda: OrgPolicy(header="")))
    check("lowercase header accepted", OrgPolicy(header="x-org").header == "x-org")

    check(
        "path_prefix without leading / rejected",
        _raises(lambda: OrgPolicy(path_prefix="o/")),
    )
    check(
        "path_prefix without trailing / rejected",
        _raises(lambda: OrgPolicy(path_prefix="/o")),
    )
    check("path_prefix bare rejected", _raises(lambda: OrgPolicy(path_prefix="o")))
    check(
        "well-formed path_prefix accepted",
        OrgPolicy(path_prefix="/o/").path_prefix == "/o/",
    )
    check("root path_prefix accepted", OrgPolicy(path_prefix="/").path_prefix == "/")

    check(
        "a relative exempt path is rejected",
        _raises(lambda: OrgPolicy(exempt_paths=("onboarding",))),
    )
    check(
        "exempt path error names the offending entry",
        "onboarding"
        in str(_raises(lambda: OrgPolicy(exempt_paths=("/ok/", "onboarding")))),
    )

    print("\n── Exempt-path matching and extension ──")
    exempting = OrgPolicy(exempt_paths=("/onboarding", "/api/invites/"))
    check("is_exempt matches the prefix itself", exempting.is_exempt("/onboarding"))
    check("is_exempt matches beneath it", exempting.is_exempt("/api/invites/accept"))
    check("is_exempt refuses a near miss", not exempting.is_exempt("/api/invite"))
    check("is_exempt refuses an unrelated path", not exempting.is_exempt("/projects"))
    check("no exempt paths exempts nothing", not OrgPolicy().is_exempt("/anything"))

    # The match is anchored at a path-segment boundary. A character-offset
    # prefix test opens every route whose path merely BEGINS with an exempt
    # one — a sibling the operator never exempted, reachable without an
    # organization, named so it sorts beside the route they did open.
    check(
        "an exempt prefix does not open a longer sibling segment",
        not exempting.is_exempt("/onboarding-backdoor"),
    )
    check(
        "nor one that only shares the prefix's first characters",
        not exempting.is_exempt("/onboardingXYZ"),
    )
    check(
        "nor a sibling of a trailing-slash entry",
        not exempting.is_exempt("/api/invites-backdoor"),
    )
    check(
        "while the route under the entry stays open",
        exempting.is_exempt("/onboarding/step-2")
        and exempting.is_exempt("/api/invites/")
        and exempting.is_exempt("/api/invites/accept/abc"),
    )
    check(
        "and an entry with no trailing slash still matches itself exactly",
        OrgPolicy(exempt_paths=("/health",)).is_exempt("/health"),
    )

    extended = exempting.with_exempt_paths("/api/orgs/", "/onboarding")
    check(
        "with_exempt_paths appends and deduplicates",
        extended.exempt_paths == ("/onboarding", "/api/invites/", "/api/orgs/"),
        str(extended.exempt_paths),
    )
    check(
        "with_exempt_paths leaves the original policy untouched",
        exempting.exempt_paths == ("/onboarding", "/api/invites/"),
    )
    check(
        "with_exempt_paths preserves every other field",
        extended.membership is exempting.membership
        and extended.require_org == exempting.require_org
        and extended.header == exempting.header,
    )

    print("\n── Immutability ──")
    p = OrgPolicy()
    frozen = False
    try:
        p.require_org = False
    except Exception:
        frozen = True
    check("assignment to a field is refused", frozen)
    check(
        "slots declared for every field",
        set(OrgPolicy.__slots__)
        == {
            "membership",
            "signup",
            "personal_org",
            "require_org",
            "allow_switch",
            "header",
            "path_prefix",
            "exempt_paths",
            "direct_add",
            "invites_reserve_seats",
            "claim_paths",
        },
        str(OrgPolicy.__slots__),
    )
    check("hashable (frozen)", isinstance(hash(OrgPolicy()), int))

    print("\n── Documented product shapes ──")
    github = OrgPolicy(
        membership=MembershipMode.MULTI,
        signup=SignupMode.OPEN,
        personal_org=True,
        require_org=False,
    )
    check(
        "multi-membership shape constructs",
        github.personal_org and not github.require_org,
    )
    saas = OrgPolicy(
        membership=MembershipMode.SINGLE,
        signup=SignupMode.INVITE,
        personal_org=False,
        require_org=True,
        allow_switch=False,
    )
    check(
        "organization-first shape constructs",
        saas.membership is MembershipMode.SINGLE and not saas.allow_switch,
    )
    marketplace = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.INVITE)
    check("marketplace shape constructs", marketplace.signup is SignupMode.INVITE)

    print(f"\n{'=' * 50}")
    return finish()


if __name__ == "__main__":
    run_main(main)
