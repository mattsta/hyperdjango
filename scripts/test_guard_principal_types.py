#!/usr/bin/env python3
# hyper-test: unit
"""The guard evaluates the platform's own principals, and says so when it can't.

What was wrong: every requirement in a guard chain reads ``request.user`` and
asks it ``is_authenticated`` / ``in_group`` / ``has_perm`` / ``org_roles``.
Handed something that answers none of those, the chain gave one of two useless
answers depending on which requirement came first: a compiled policy condition
fell to its "no" branch and produced a permanent, silent 403, and a Python
requirement raised ``AttributeError`` from inside itself, which reaches the
application as an opaque 500 naming a line in the guard.

Why it mattered: a denial and a misconfiguration are fixed by opposite actions.
A denial is fixed by granting a role; a misconfiguration is fixed by editing
the application, and no grant to any caller will ever change it. Answering
"forbidden" to the second sends the operator looking for a permission that does
not exist, and answering "internal error" tells them nothing about the wiring
that caused it.

What this proves:

- each principal type the platform produces — ``User``, ``SessionUser``,
  ``AnonymousUser`` and the organizations ``OrgPrincipal`` — is evaluated: an
  authenticated one passes ``Require.authenticated()`` and an anonymous one is
  denied with 401, which is a decision about the caller;
- ``None`` (no auth middleware ran at all) is still a caller the chain
  understands;
- a type the guard does not know raises ``GuardConfigurationError`` — not a
  denial and not an ``AttributeError`` from inside a requirement — and the
  message names that type, so the fault points at the wiring;
- the error is NOT an ``HTTPException``, so it cannot be mistaken for a denial
  by the layer that turns denials into responses;
- an API-key principal reaches the requirements rather than being refused by
  the type check that is supposed to protect them.

Reverting the ``check_principal`` call at the top of ``evaluate_guard`` lets
the unknown-type cases reach the requirements again, where they deny or crash,
and fails this file.

Usage:
    uv run hyper-test guard_principal_types
"""

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.auth.user import AnonymousUser, SessionUser  # noqa: E402
from hyperdjango.exceptions import HTTPException  # noqa: E402
from hyperdjango.guard import Require  # noqa: E402
from hyperdjango.guard.evaluator import evaluate_guard  # noqa: E402
from hyperdjango.guard.principals import (  # noqa: E402
    check_principal,
    known_principal_types,
    register_principal_type,
)
from hyperdjango.guard.types import (  # noqa: E402
    GuardConfigurationError,
    GuardSpec,
    RequirementKind,
)
from hyperdjango.orgs import OrgPrincipal  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

SPEC = GuardSpec(requirements=(Require.authenticated(),))


@dataclass(slots=True)
class FakeRequest:
    """The three attributes every requirement and the denial log line read."""

    user: object
    path: str = "/guarded"
    method: str = "GET"
    path_params: dict[str, str] = field(default_factory=dict)
    api_key_valid: bool = False
    api_principal: OrgPrincipal | None = None


@dataclass(slots=True)
class NotAPrincipal:
    """An application object that answers none of the principal questions."""

    id: int = 1


@dataclass(slots=True)
class Verdict:
    """What one evaluation answered."""

    allowed: bool = False
    status: int = 0
    config_error: str = ""
    crashed: str = ""


def evaluate(user: object) -> Verdict:
    """Run the chain against one ``request.user`` and reduce the outcome."""
    request = FakeRequest(user=user)
    try:
        asyncio.run(evaluate_guard(request, SPEC))
    except HTTPException as exc:
        return Verdict(status=exc.status_code)
    except GuardConfigurationError as exc:
        return Verdict(config_error=str(exc))
    # What an unreadable principal produced before the type check: a
    # requirement reaching for an attribute that is not there, surfacing as a
    # 500 that names a line inside the guard rather than the wiring fault.
    except (AttributeError, TypeError) as exc:
        return Verdict(crashed=f"{type(exc).__name__}: {exc}")
    return Verdict(allowed=True)


def main() -> bool:
    print("=" * 64)
    print("Guard principal types")
    print("=" * 64)

    # ── Every platform principal is evaluated, not refused by type ──────────
    session = SessionUser(_data={"id": 7, "username": "member"})
    verdict = evaluate(session)
    check(
        "a SessionUser is evaluated and passes an authenticated chain",
        verdict.allowed,
        f"status={verdict.status} err={verdict.config_error[:60]}",
    )

    anon = evaluate(AnonymousUser())
    check(
        "an AnonymousUser is evaluated and denied 401 — a decision, not a fault",
        anon.status == 401 and not anon.config_error,
        f"status={anon.status} err={anon.config_error[:60]}",
    )

    nobody = evaluate(None)
    check(
        "None is a caller the chain understands: denied, not a fault",
        nobody.status == 401 and not nobody.config_error,
        f"status={nobody.status} err={nobody.config_error[:60]}",
    )

    principal = OrgPrincipal(
        org_id=4,
        user_id=11,
        scopes=frozenset({"read"}),
        via="api_key",
        org_roles=frozenset({"owner"}),
    )
    key_verdict = evaluate(principal)
    check(
        "an organization API-key principal is evaluated and passes",
        key_verdict.allowed,
        f"status={key_verdict.status} err={key_verdict.config_error[:60]}",
    )

    # ── A type the guard does not know is a configuration fault ─────────────
    for label, value in (
        ("a raw session dict", {"id": 1, "username": "x"}),
        ("an application object", NotAPrincipal()),
        ("a bare string", "member"),
        ("an integer", 7),
    ):
        fault = evaluate(value)
        check(
            f"{label} raises a configuration error, not a denial or a crash",
            bool(fault.config_error) and fault.status == 0 and not fault.crashed,
            f"status={fault.status} crash={fault.crashed[:60]}",
        )
        check(
            f"{label} is named in the error",
            type(value).__qualname__ in fault.config_error,
            fault.config_error[:100],
        )

    # ── The fault is not a denial, at the type level ────────────────────────
    check(
        "GuardConfigurationError is not an HTTPException",
        not issubclass(GuardConfigurationError, HTTPException),
    )

    # ── The registry is the authority, and it is complete ───────────────────
    known = known_principal_types()
    check(
        "every platform principal type is registered",
        {SessionUser, AnonymousUser, OrgPrincipal}.issubset(set(known)),
        str([c.__name__ for c in known]),
    )
    check(
        "re-registering the same type with the same meaning is a no-op",
        register_principal_type(OrgPrincipal, "an organization API-key principal")
        is OrgPrincipal
        and len(known_principal_types()) == len(known),
    )

    conflict = ""
    try:
        register_principal_type(OrgPrincipal, "something else entirely")
    except ValueError as exc:
        conflict = str(exc)
    check(
        "rebinding a registered type to a different meaning is refused",
        "OrgPrincipal" in conflict,
        conflict[:100],
    )

    # ── A newly declared principal is evaluated from then on ────────────────
    @dataclass(slots=True)
    class AppPrincipal:
        """An application's own principal, implementing the surface."""

        id: int = 3
        username: str = "svc"
        is_authenticated: bool = True

        def in_group(self, group_name: str) -> bool:
            return False

        def has_perm(self, perm: str) -> bool:
            return False

    before = evaluate(AppPrincipal())
    check(
        "an undeclared application principal is a configuration fault",
        bool(before.config_error) and not before.crashed,
        f"crash={before.crashed[:60]}",
    )
    register_principal_type(AppPrincipal, "an application principal")
    after = evaluate(AppPrincipal())
    check(
        "declaring it makes the guard evaluate it",
        after.allowed,
        f"status={after.status} err={after.config_error[:60]}",
    )

    # ── check_principal is callable on its own, for wiring diagnostics ──────
    direct = ""
    try:
        check_principal(object())
    except GuardConfigurationError as exc:
        direct = str(exc)
    check(
        "check_principal names the offending module and class",
        "builtins.object" in direct,
        direct[:100],
    )

    check(
        "the requirement kind surface is untouched",
        Require.authenticated().kind is RequirementKind.PRECONDITION,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
