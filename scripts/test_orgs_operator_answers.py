#!/usr/bin/env python3
"""Two "not configured" refusals now name the argument that configures them.

``OrgService`` refuses to mint, list or revoke an API key without an
``api_key_model``, and to set a plan or check a metered limit without a
``PlanRegistry``. Both refusals said what was absent and neither said where it
comes from, which leaves an operator holding a correct sentence they cannot act
on: "no api_key_model is configured" is true, and the next question — configured
WHERE — was answered by reading the installer's signature.

Every other message in the layer names the fix. ``_role_group`` says to call
``ensure_org_roles(db)`` once at startup, ``_refuse_last_owner`` says to
transfer ownership first, the installer's refusals spell out the order and the
call to make. These two were the outliers, and they are the two an application
hits at the moment it first tries to use a feature it did not wire.

This asserts the OUTCOME an operator gets: the refusal that arrives names the
argument and the call that takes it, on every path that raises it.

# hyper-test: unit
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import OrgPolicy, OrgPolicyError
from hyperdjango.orgs.service import OrgService
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True, frozen=True)
class Refusal:
    """What one unconfigured call answered with."""

    label: str
    message: str


async def _refusals() -> list[Refusal]:
    """Every "not configured" refusal, from a service wired with neither."""
    bare = OrgService(None, OrgPolicy())
    org = 1

    async def _capture(label: str, coro) -> Refusal:
        try:
            await coro
        except OrgPolicyError as exc:
            return Refusal(label, str(exc))
        return Refusal(label, "")

    return [
        await _capture("create_api_key", bare.create_api_key(None, org, name="ci")),
        await _capture("list_api_keys", bare.list_api_keys(None, org)),
        await _capture("revoke_api_key", bare.revoke_api_key(None, org, 1)),
        await _capture("set_plan", bare.set_plan(None, org, "pro")),
        await _capture("check_limit", bare.check_limit(org, "calls", 1.0)),
    ]


def main() -> bool:
    refusals = asyncio.run(_refusals())

    print("\n── Every unconfigured path refuses ──")
    for refusal in refusals:
        check(
            f"{refusal.label} refuses rather than proceeding",
            refusal.message != "",
            "it returned instead of raising",
        )

    print("\n── And names where the missing thing comes from ──")
    keys = [r for r in refusals if "api_key_model" in r.message]
    check("three key paths name the missing model", len(keys) == 3, str(len(keys)))
    for refusal in keys:
        check(
            f"{refusal.label} names the install argument",
            "api_key_model=" in refusal.message
            and "install_organizations()" in refusal.message,
            refusal.message,
        )
        check(
            f"{refusal.label} also names the direct constructor",
            "OrgService()" in refusal.message,
            refusal.message,
        )

    plans = [r for r in refusals if "PlanRegistry" in r.message]
    check("two plan paths name the missing registry", len(plans) == 2, str(len(plans)))
    for refusal in plans:
        check(
            f"{refusal.label} names the install argument",
            "plans=" in refusal.message
            and "install_organizations()" in refusal.message,
            refusal.message,
        )
        check(
            f"{refusal.label} also names the direct constructor",
            "registry=" in refusal.message and "OrgService()" in refusal.message,
            refusal.message,
        )

    print("\n── A configured service does not refuse for that reason ──")
    registry = PlanRegistry()
    registry.register(
        Plan(name="free", seats=1, entitlements=frozenset()), default=True
    )
    wired = OrgService(None, OrgPolicy(), registry=registry)
    check(
        "a service with a registry gets past the registry check",
        "PlanRegistry" not in _sync_refusal(wired),
        _sync_refusal(wired),
    )
    return finish()


def _sync_refusal(service: OrgService) -> str:
    """What ``set_plan`` refuses with on ``service``, whatever the reason."""

    async def run() -> str:
        try:
            await service.set_plan(None, 1, "free")
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"
        return ""

    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
