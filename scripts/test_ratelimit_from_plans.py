# hyper-test: unit
"""A plan carries its request budget; the tiered limiter is built from the plans.

What was wrong: ``Plan.rate_tier`` named a bucket, but the bucket's numbers
lived elsewhere — hyperai, org_saas and hyperticket each wrote a
``TieredRateLimitMiddleware(tiers={...})`` dict from their configuration, a
second table keyed by the same tier names, plus the default tier and the plan
resolver, by hand. Nothing tied the two tables together: a plan naming a tier
the dict lacked was limited as the default tier without a word, and two plans
sharing a tier could not say whether they meant the same budget.

``Plan(rate_tier=..., rate_limit=RateLimit(max_requests, window))`` now states
the budget where the tier is granted, and
``TieredRateLimitMiddleware.from_plans(PLANS)`` takes the tiers, the default
tier and the resolver from the registry.

What the test proves:

- ``from_plans`` builds exactly the tiers the plans declare, defaults to the
  default plan's tier, and resolves through the plans;
- the built limiter enforces the default plan's budget on a request outside
  any organization: the budget's last request passes, the next is a 429
  naming the tier;
- every inconsistency is refused where it is declared or built, naming the
  plan: a ``rate_limit`` without a ``rate_tier``, a tier with no budget, two
  plans granting one tier different budgets, a default plan with no tier, and
  a non-positive budget.
"""

from hyperdjango import HyperApp
from hyperdjango.orgs import Plan, PlanRegistry
from hyperdjango.ratelimit import (
    InMemoryRateLimitBackend,
    RateLimit,
    TieredRateLimitMiddleware,
)
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main

FREE = RateLimit(2, 60)
PRO = RateLimit(50, 60)


def _plan(name: str, tier: str = "", limit: RateLimit | None = None) -> Plan:
    return Plan(
        name=name,
        seats=0,
        entitlements=frozenset(),
        rate_tier=tier,
        rate_limit=limit,
    )


def _registry(*plans: Plan) -> PlanRegistry:
    registry = PlanRegistry()
    for plan in plans:
        registry.register(plan)
    return registry


def _refusal(build) -> str:
    try:
        build()
    except ValueError as exc:
        return str(exc)
    return ""


def built_from_plans() -> None:
    print("\n── The limiter the plans describe ──")
    plans = _registry(
        _plan("trial", "free", FREE),
        _plan("free", "free", FREE),
        _plan("pro", "pro", PRO),
        _plan("unlimited"),
    )
    limiter = TieredRateLimitMiddleware.from_plans(
        plans, backend=InMemoryRateLimitBackend()
    )
    check(
        "its tiers are the plans' budgets, one per tier",
        limiter.tiers
        == {
            "free": {"max_requests": 2, "window": 60},
            "pro": {"max_requests": 50, "window": 60},
        },
        repr(limiter.tiers),
    )
    check(
        "its default is the default plan's tier",
        limiter.default_tier == "free",
        limiter.default_tier,
    )
    check("it resolves through the plans", limiter.tier_resolver is not None)

    app = HyperApp(title="from-plans", debug=False)
    app.use(limiter)

    @app.get("/ping")
    async def ping(request):
        return Response.json({"ok": True})

    client = TestClient(app)
    statuses = [client.get("/ping").status for _ in range(3)]
    last = client.get("/ping")
    check(
        "outside any organization the default plan's budget holds",
        statuses == [200, 200, 429] and last.status == 429,
        str(statuses),
    )
    check(
        "and the refusal names the tier",
        {k.lower(): v for k, v in last.headers.items()}.get("x-ratelimit-tier")
        == "free",
        str(dict(last.headers)),
    )


def refusals() -> None:
    print("\n── Inconsistencies are refused, naming the plan ──")
    no_tier = _refusal(lambda: _plan("solo", "", FREE))
    check("a budget with no tier to fill", "'solo'" in no_tier, no_tier)

    no_budget = _refusal(
        lambda: _registry(
            _plan("free", "free", FREE), _plan("pro", "pro")
        ).rate_limits()
    )
    check(
        "a tier with no budget",
        "'pro'" in no_budget and "no rate_limit" in no_budget,
        no_budget,
    )

    disagree = _refusal(
        lambda: _registry(
            _plan("trial", "free", FREE), _plan("free", "free", RateLimit(3, 60))
        ).rate_limits()
    )
    check(
        "two plans granting one tier different budgets",
        "'trial'" in disagree and "'free'" in disagree,
        disagree,
    )

    no_default = _refusal(
        lambda: TieredRateLimitMiddleware.from_plans(
            _registry(_plan("basic"), _plan("pro", "pro", PRO))
        )
    )
    check(
        "a default plan with no tier to fall back to",
        "'basic'" in no_default,
        no_default,
    )

    for bad in ((0, 60), (10, 0), (True, 60)):
        refused = _refusal(lambda bad=bad: RateLimit(*bad))
        check(f"a budget of {bad} is refused", "positive integer" in refused, refused)


def main() -> bool:
    built_from_plans()
    refusals()
    return finish()


if __name__ == "__main__":
    run_main(main)
