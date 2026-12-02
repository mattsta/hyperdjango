#!/usr/bin/env python3
"""cProfile of one guarded organization request, in-process, by self time.

Not part of the test suite — the runner discovers ``scripts/test_*.py``.

Two request shapes, each profiled on its own so the top-15 of one is not
diluted by the other:

``session``
    A session request acting in the LAST of fifty memberships (a claimed
    organization, so the lookup pays whatever a walk of the membership list
    costs), through the ``Require.org_member()`` + ``Require.org_role("admin")``
    chain, then ``current_principal(request)`` as a handler reads it. Then the
    same chain plus ``Require.org_permission`` on a one-membership session's
    ACTIVE organization.

``api_key``
    ``OrgAPIKeyAuth`` answering a key from its warm caches, handing the
    principal to a ``call_next`` that runs the full guard chain against it —
    what a machine caller's request costs before its handler.

``guarded_route``
    What ``TenantMiddleware`` and the route do for a session request: the
    organization resolver answers the session's active organization, the
    tenant is set, and the handler ``@guard(...)`` returned is called with the
    member/role/permission chain plus ``Require.entitlement`` on a warm plan
    entry — the decorator, the evaluator, the resolver and the plan read in
    one request.

The fixtures are the scaling harness's own (``benchmarks/scaling/workloads/
_orgs_fixtures.py``), so what is profiled here is what the scaling rows
measure at width.

Usage:
    uv run python scripts/profile_org_request_cprofile.py --label before
    uv run python scripts/profile_org_request_cprofile.py --label after

Output:
    logs/profile_org_request_<label>.txt
"""

import argparse
import cProfile
import io
import pstats
import time
from collections.abc import Callable
from pathlib import Path

from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine
from benchmarks.scaling.workloads._orgs_fixtures import (
    ENTITLED_FEATURE,
    ORG_PERMISSION,
    PLANS,
    org_request,
    session_user,
    warm_api_key,
    warm_plan_for,
)
from hyperdjango.guard.decorator import guard
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardSpec
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.context import current_principal
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.tenancy import ORG_TENANT_TYPE, set_tenant

#: Requests per profiled shape: enough for the profile to run for seconds, so
#: the self-time ranking is not the profiler's own start-up.
ITERATIONS = 200_000

#: The claimed organization is the last of this many memberships.
WIDE = 50

TOP = 15

register_org_requirements()

_FULL_CHAIN = GuardSpec(
    requirements=(
        Require.org_member(),
        Require.org_role("admin"),
        Require.org_permission(ORG_PERMISSION),
    ),
    route_name="profile_org_full",
)
_CLAIMED_CHAIN = GuardSpec(
    requirements=(Require.org_member(), Require.org_role("admin")),
    route_name="profile_org_claimed",
)


def session_shape() -> Callable[[], None]:
    wide = org_request(session_user(WIDE))
    narrow = org_request(session_user(1))

    def one() -> None:
        set_tenant(WIDE, kind=ORG_TENANT_TYPE)
        drive_ready_coroutine(evaluate_guard(wide, _CLAIMED_CHAIN))
        current_principal(wide)
        set_tenant(1, kind=ORG_TENANT_TYPE)
        drive_ready_coroutine(evaluate_guard(narrow, _FULL_CHAIN))
        current_principal(narrow)

    return one


def api_key_shape() -> Callable[[], None]:
    middleware = OrgAPIKeyAuth(
        model=OrgAPIKeyMixin, cache_ttl_seconds=3600.0, roles_ttl_seconds=3600.0
    )
    raw = "hk_org_profile_0123456789abcdefghijklmnopqrstuvwxyz"
    warm_api_key(middleware, raw, "ref-profile", 1)
    request = org_request(None, {"authorization": f"Bearer {raw}"})
    response = Response(body=b'{"ok":true}', status=200)

    async def call_next(req: Request) -> Response:
        await evaluate_guard(req, _FULL_CHAIN)
        current_principal(req)
        return response

    def one() -> None:
        set_tenant(1, kind=ORG_TENANT_TYPE)
        request.api_principal = None
        drive_ready_coroutine(middleware(request, call_next))

    return one


_ROUTE_RESPONSE = Response(body=b'{"ok":true}', status=200)


@guard(
    Require.org_member(),
    Require.org_role("admin"),
    Require.org_permission(ORG_PERMISSION),
    Require.entitlement(ENTITLED_FEATURE, registry=PLANS),
)
async def _guarded_route(request: Request) -> Response:
    return _ROUTE_RESPONSE


def guarded_route_shape() -> Callable[[], None]:
    resolver = make_org_resolver(OrgPolicy())
    request = org_request(session_user(1))
    handler = _guarded_route
    # The plan entry lives for the cache's TTL; each profiled pass is well
    # inside it, and the warm-up below re-reads it rather than a stale one.
    warm_plan_for(1)

    def one() -> None:
        ref = resolver(request)
        set_tenant(ref.tenant_id, kind=ORG_TENANT_TYPE)
        drive_ready_coroutine(handler(request))

    return one


def profile(name: str, one: Callable[[], None], out: io.StringIO) -> None:
    for _ in range(2_000):
        one()
    started = time.perf_counter_ns()
    for _ in range(ITERATIONS):
        one()
    plain_ns = (time.perf_counter_ns() - started) / ITERATIONS
    profiler = cProfile.Profile()
    profiler.enable()
    for _ in range(ITERATIONS):
        one()
    profiler.disable()
    out.write(
        f"== {name}: {ITERATIONS} requests, {plain_ns:,.0f} ns/request unprofiled\n"
    )
    stats = pstats.Stats(profiler, stream=out)
    stats.sort_stats("tottime").print_stats(TOP)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    args = parser.parse_args()
    out = io.StringIO()
    # evaluate_guard raises on a refusal, so a profile that completes measured
    # the allowed path the rows are about.
    profile("session (claimed of 50 + active of 1)", session_shape(), out)
    profile("api_key (cached hit + full chain)", api_key_shape(), out)
    profile(
        "guarded_route (resolver + @guard chain + entitlement)",
        guarded_route_shape(),
        out,
    )
    path = Path("logs") / f"profile_org_request_{args.label}.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text(out.getvalue())
    print(f"→ {path}")


if __name__ == "__main__":
    main()
