# hyper-test: unit
"""``OrgPolicy.preset(shape, **overrides)``: a product shape, not five knobs.

What was wrong: five services (hyperai, metering_api, multi_tenant, org_saas,
hyperticket) each translated "organization-first or workspaces" into an
``OrgPolicy`` by hand — membership, signup, personal organization,
``require_org``, switching — so the meaning of a shape lived in five places
and a sixth service would copy one of them, including whichever knob that copy
got wrong.

``OrgShape.ORG_FIRST`` and ``OrgShape.WORKSPACES`` now name the two products
and ``OrgPolicy.preset`` builds the policy each means; a service passes only
the fields that are its own decision.

What the test proves:

- each shape's preset carries exactly the policy that product means;
- an override replaces one field and leaves the rest of the shape alone;
- an override the policy forbids (a personal organization under single
  membership) is refused by the policy's own validation, and a name that is
  not a policy field is a TypeError, never silently dropped;
- ``OrgShape.for_membership`` maps a mode or its setting value, and refuses
  an unknown value naming the valid ones;
- the services that adopted it produce, for both of their shapes, the same
  policy they built by hand before.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.orgs import (  # noqa: E402
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    OrgShape,
    SignupMode,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.hyperai.config import HyperAIConfig  # noqa: E402
from services.metering_api.config import MeteringSiteConfig  # noqa: E402


def shapes() -> None:
    print("\n── What each shape means ──")
    first = OrgPolicy.preset(OrgShape.ORG_FIRST)
    check(
        "organization-first: one invited membership, implied, required",
        first
        == OrgPolicy(
            membership=MembershipMode.SINGLE,
            signup=SignupMode.INVITE,
            personal_org=False,
            require_org=True,
            allow_switch=False,
        ),
        repr(first),
    )
    spaces = OrgPolicy.preset(OrgShape.WORKSPACES)
    check(
        "workspaces: open, personal, switchable, none required",
        spaces
        == OrgPolicy(
            membership=MembershipMode.MULTI,
            signup=SignupMode.OPEN,
            personal_org=True,
            require_org=False,
            allow_switch=True,
        ),
        repr(spaces),
    )


def overrides() -> None:
    print("\n── Overrides ──")
    policy = OrgPolicy.preset(
        OrgShape.ORG_FIRST, require_org=False, exempt_paths=("/welcome",)
    )
    check(
        "an override changes its field and nothing else",
        policy.require_org is False
        and policy.exempt_paths == ("/welcome",)
        and policy.membership is MembershipMode.SINGLE
        and policy.allow_switch is False,
        repr(policy),
    )
    try:
        OrgPolicy.preset(OrgShape.ORG_FIRST, personal_org=True)
        refused = ""
    except OrgPolicyError as exc:
        refused = str(exc)
    check(
        "a personal organization under single membership is refused",
        "personal_org" in refused,
        refused,
    )
    try:
        OrgPolicy.preset(OrgShape.WORKSPACES, requires_org=True)
        misspelt = ""
    except TypeError as exc:
        misspelt = str(exc)
    check(
        "a misspelt field is refused, not dropped", "requires_org" in misspelt, misspelt
    )


def membership_mapping() -> None:
    print("\n── OrgShape.for_membership ──")
    check(
        "single is organization-first, multi is workspaces",
        OrgShape.for_membership("single") is OrgShape.ORG_FIRST
        and OrgShape.for_membership(MembershipMode.MULTI) is OrgShape.WORKSPACES,
    )
    try:
        OrgShape.for_membership("several")
        unknown = ""
    except OrgPolicyError as exc:
        unknown = str(exc)
    check(
        "an unknown membership value is refused naming the valid ones",
        "'multi'" in unknown and "'single'" in unknown,
        unknown,
    )


def services_unchanged() -> None:
    print("\n── The adopting services build the policy they built before ──")
    check(
        "hyperai, organization-first",
        HyperAIConfig(membership="single").org_policy()
        == OrgPolicy(
            membership=MembershipMode.SINGLE,
            signup=SignupMode.INVITE,
            personal_org=False,
            require_org=False,
            allow_switch=False,
        ),
    )
    check(
        "hyperai, workspaces",
        HyperAIConfig(membership="multi").org_policy()
        == OrgPolicy(
            membership=MembershipMode.MULTI,
            signup=SignupMode.OPEN,
            personal_org=True,
            require_org=False,
            allow_switch=True,
        ),
    )
    for membership, switch in (("single", False), ("multi", True)):
        check(
            f"metering_api, {membership}",
            MeteringSiteConfig(membership=membership).org_policy()
            == OrgPolicy(
                membership=MembershipMode(membership),
                signup=SignupMode.INVITE,
                personal_org=False,
                require_org=False,
                allow_switch=switch,
            ),
        )


def main() -> bool:
    shapes()
    overrides()
    membership_mapping()
    services_unchanged()
    return finish()


if __name__ == "__main__":
    run_main(main)
