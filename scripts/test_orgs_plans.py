"""Plans, subscriptions, entitlements and rate tiers.

A plan is code, a subscription is a row, and a metered cap is a metering quota:
these checks pin the seams between those three.

- the registry refuses a duplicate, names what it knows on an unknown plan, and
  resolves a default,
- every rejected limit/plan shape (half-declared meter, unknown period,
  impossible value, duplicate feature) fails at construction, not at enforcement,
- ``set_plan`` opens a new subscription period and projects each metered cap
  onto the organization's meter account, where it binds a MEMBER account's usage
  (the hierarchical-quota guarantee), including unlimited as an infinite quota,
- a plan change re-projects, releases a cap the new plan no longer declares, and
  the plan cache drops on ``subscription_changed``,
- ``current_plan`` degrades to the default plan with no subscription and with a
  status that does not entitle,
- the ``check_limit`` matrix over unlimited/disabled/under/at/over ×
  REJECT/WARN, and ``seats_available``,
- the plan tier resolver reads the API principal and the session user, and
  declines (None) when the request acts inside no organization.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import SessionUser, drop_rbac_tables
from hyperdjango.conf import METERING_BUCKETS
from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    member_account,
    org_account,
)
from hyperdjango.orgs.models import (
    Organization,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
    check_limit,
    current_plan,
    invalidate_plan_cache,
    make_plan_tier_resolver,
    seats_available,
    set_plan,
    subscription_changed,
)
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "plans_meter"


def refuses(build) -> str | None:
    """The message when ``build`` is refused, else None."""
    try:
        build()
    except (ValueError, LookupError) as exc:
        return str(exc)
    return None


def make_registry() -> PlanRegistry:
    """free (default) → pro: one cap kept and widened, one cap dropped."""
    registry = PlanRegistry()
    registry.register(
        Plan(
            name="free",
            seats=2,
            entitlements=frozenset({"api"}),
            limits=(
                Limit("api_calls", 5, meter=METER, dimension="calls"),
                Limit("exports", 1, meter=METER, dimension="exports"),
                Limit("projects", 3),
                Limit("webhooks", 0),
                Limit("notes", -1),
                Limit("drafts", 2, enforcement=Enforcement.WARN),
            ),
            rate_tier="free",
        ),
        default=True,
    )
    registry.register(
        Plan(
            name="pro",
            seats=0,
            entitlements=frozenset({"api", "sso"}),
            limits=(
                Limit("api_calls", 100, meter=METER, dimension="calls"),
                Limit("projects", 50),
            ),
            rate_tier="pro",
        )
    )
    registry.register(
        Plan(name="unmetered", seats=1, entitlements=frozenset(), rate_tier="")
    )
    return registry


async def setup():
    """Connected db, meter engine, org tables, one organization + accounts."""
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)

    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await PermissionChecker(db).ensure_tables()
    await ensure_org_tables(db)

    engine = MeterEngine(db)
    await engine.ensure_tables()
    for table in (
        "hyper_meter_event_values",
        "hyper_meter_events",
        "hyper_meter_aggregates",
        "hyper_meter_quotas",
        "hyper_meter_accounts",
        "hyper_meter_dimensions",
        "hyper_meters",
    ):
        await db.execute(f"DELETE FROM {table}")
    await engine.define_meter(
        METER,
        [
            DimensionSpec("calls", "counter", "calls", "sum"),
            DimensionSpec("exports", "counter", "exports", "sum"),
        ],
    )

    # authority-write: a fixture organization; this file tests plans, not how one is created
    org = await Organization.objects.create(slug="acme", name="Acme")
    member = member_account(1, org.id)
    await db.execute(
        "INSERT INTO hyper_meter_accounts (account_id, display_name, account_type) "
        "VALUES ($1, $2, $3)",
        org_account(org.id),
        "Acme",
        "org",
    )
    await db.execute(
        "INSERT INTO hyper_meter_accounts "
        "(account_id, display_name, account_type, parent_account_id) "
        "VALUES ($1, $2, $3, $4)",
        member,
        "Member 1",
        "user",
        org_account(org.id),
    )
    invalidate_plan_cache()
    return db, engine, org, member


async def teardown(db):
    invalidate_plan_cache()
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await db.disconnect()


def check_registry() -> None:
    registry = make_registry()
    check("registry default is the plan that claimed it", registry.default == "free")
    check("default_plan resolves", registry.default_plan.name == "free")
    check("get returns the registered plan", registry.get("pro").rate_tier == "pro")
    check("len counts registered plans", len(registry) == 3)
    check("contains by name", "pro" in registry and "enterprise" not in registry)
    check(
        "iteration yields every plan",
        {plan.name for plan in registry} == {"free", "pro", "unmetered"},
    )
    message = refuses(lambda: registry.get("enterprise"))
    check(
        "unknown plan names what is registered",
        message is not None and "enterprise" in message and "pro" in message,
        f"got {message!r}",
    )
    check(
        "duplicate registration is refused",
        refuses(lambda: registry.register(Plan("pro", 1, frozenset()))) is not None,
    )

    empty = PlanRegistry()
    check(
        "empty registry says so on lookup",
        "<none registered>" in (refuses(lambda: empty.get("free")) or ""),
    )

    first = PlanRegistry()
    first.register(Plan("a", 1, frozenset()))
    first.register(Plan("b", 1, frozenset()))
    check("first registered plan is the default", first.default == "a")


def check_validation() -> None:
    check(
        "a value below -1 is refused",
        refuses(lambda: Limit("x", -2)) is not None,
    )
    check("an empty feature is refused", refuses(lambda: Limit("", 1)) is not None)
    check(
        "a meter without a dimension is refused",
        refuses(lambda: Limit("x", 1, meter=METER)) is not None,
    )
    check(
        "a dimension without a meter is refused",
        refuses(lambda: Limit("x", 1, dimension="calls")) is not None,
    )
    message = refuses(
        lambda: Limit("x", 1, meter=METER, dimension="c", period="yearly")
    )
    check(
        "a period that is not a metering bucket is refused",
        message is not None and "yearly" in message,
        f"got {message!r}",
    )
    check(
        "every metering bucket is an accepted period",
        all(
            Limit("x", 1, meter=METER, dimension="c", period=p).period == p
            for p in METERING_BUCKETS
        ),
    )
    check(
        "negative seats are refused",
        refuses(lambda: Plan("p", -1, frozenset())) is not None,
    )
    check(
        "a duplicated limit feature is refused",
        refuses(
            lambda: Plan("p", 1, frozenset(), limits=(Limit("x", 1), Limit("x", 2)))
        )
        is not None,
    )
    plan = make_registry().get("free")
    check("limit_for finds a declared cap", plan.limit_for("projects").value == 3)
    check(
        "limit_for returns None for an undeclared cap", plan.limit_for("nope") is None
    )
    check("has reports an entitlement", plan.has("api") and not plan.has("sso"))
    check(
        "metered_limits selects only projected caps",
        {limit.feature for limit in plan.metered_limits} == {"api_calls", "exports"},
    )
    check(
        "enforcement maps onto a metering quota action",
        (
            Limit("a", 1, enforcement=Enforcement.REJECT).quota_action == "reject"
            and Limit("a", 1, enforcement=Enforcement.WARN).quota_action == "warn"
            and Limit("a", 1, enforcement=Enforcement.THROTTLE).quota_action
            == "throttle"
            and Limit("a", 1, enforcement=Enforcement.SOFT).quota_action == "warn"
        ),
    )


async def check_set_plan(db, engine, org, member) -> None:
    registry = make_registry()
    subscription = await set_plan(org.id, "free", registry, engine=engine)
    check("set_plan returns the period it opened", subscription.plan == "free")
    check("seats default to the plan's", subscription.seats == 2)
    rows = await SubscriptionPeriod.objects.filter(org_id=org.id).current().all()
    check("one period holds per organization", len(rows) == 1)

    decision = await engine.check_quota(member, METER, "calls", "monthly")
    check(
        "a metered cap binds a member account through the org",
        decision.limit_value == 5.0 and decision.allowed,
        f"got {decision!r}",
    )
    check(
        "the projected action is the limit's enforcement", decision.action == "reject"
    )

    await engine.record(METER, member, {"calls": 5})
    decision = await engine.check_quota(member, METER, "calls", "monthly")
    check(
        "member usage exhausts the organization's cap",
        not decision.allowed and decision.remaining == 0.0,
        f"got {decision!r}",
    )

    # Re-binding the same plan is a new period, the old one kept as history.
    before = await SubscriptionPeriod.objects.filter(org_id=org.id).count()
    await set_plan(org.id, "free", registry, engine=engine, seats=9)
    rows = await SubscriptionPeriod.objects.filter(org_id=org.id).current().all()
    check(
        "re-binding opens a new holding period with the new seats",
        len(rows) == 1
        and rows[0].seats == 9
        and await SubscriptionPeriod.objects.filter(org_id=org.id).count()
        == before + 1,
    )

    # Plan change: the kept cap widens, the dropped cap is released.
    await set_plan(org.id, "pro", registry, engine=engine)
    calls = await engine.check_quota(member, METER, "calls", "monthly")
    check(
        "a plan change re-projects the kept cap",
        calls.limit_value == 100.0 and calls.allowed,
        f"got {calls!r}",
    )
    exports = await engine.check_quota(member, METER, "exports", "monthly")
    check(
        "a cap the new plan does not declare is released",
        exports.allowed and exports.limit_value == float("inf"),
        f"got {exports!r}",
    )
    check(
        "seats follow the new plan when none are given",
        (await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()).seats
        == 0,
    )

    unlimited = PlanRegistry()
    unlimited.register(
        Plan(
            "boundless",
            0,
            frozenset(),
            limits=(Limit("api_calls", -1, meter=METER, dimension="calls"),),
        )
    )
    await set_plan(org.id, "boundless", unlimited, engine=engine)
    decision = await engine.check_quota(member, METER, "calls", "monthly")
    check(
        "an unlimited metered cap projects as an infinite quota",
        decision.allowed and decision.limit_value == float("inf"),
        f"got {decision!r}",
    )

    message = None
    try:
        await set_plan(org.id, "free", registry, engine=None)
    except ValueError as exc:
        message = str(exc)
    check(
        "a metered plan without an engine is refused, not silently unenforced",
        message is not None and "api_calls" in message,
        f"got {message!r}",
    )

    # A plan naming a meter nothing declared is a configuration error, and the
    # message has to say which plan, which meter, and what declares it —
    # "Meter not found: x" out of the engine leaves the caller guessing.
    undeclared = PlanRegistry()
    undeclared.register(
        Plan(
            "ghost",
            1,
            frozenset(),
            limits=(Limit("api_calls", 10, meter="no_such_meter", dimension="calls"),),
        )
    )
    message = None
    try:
        await set_plan(org.id, "ghost", undeclared, engine=engine)
    except ValueError as exc:
        message = str(exc)
    check(
        "an undeclared meter names the plan, the limit and the meter",
        message is not None
        and "ghost" in message
        and "api_calls" in message
        and "no_such_meter" in message,
        f"got {message!r}",
    )
    check(
        "and it names ensure_org_meters as the way to declare it",
        message is not None and "ensure_org_meters" in message,
        f"got {message!r}",
    )
    check(
        "an unmetered plan needs no engine",
        (await set_plan(org.id, "unmetered", registry, engine=None)).plan
        == "unmetered",
    )


async def check_cache_and_current_plan(db, engine, org) -> None:
    registry = make_registry()
    await set_plan(org.id, "free", registry, engine=engine)
    check(
        "current_plan reads the subscription",
        (await current_plan(org.id, registry)).name == "free",
    )

    # A write that bypasses set_plan is invisible until the signal fires.
    # authority-write: the point of the assertion is what a write that bypasses set_plan
    # does to the cached snapshot
    await db.execute(
        "UPDATE hyper_subscription_periods SET plan = $1 "
        "WHERE org_id = $2 AND ended_at IS NULL",
        "pro",
        org.id,
    )
    check(
        "the plan snapshot is cached across a bypassing write",
        (await current_plan(org.id, registry)).name == "free",
    )
    await subscription_changed.send(org.id)
    check(
        "the signal drops the cache and the change is observed",
        (await current_plan(org.id, registry)).name == "pro",
    )

    # authority-write: the state the plan resolver reads is driven directly, to
    # isolate the resolver from the writer
    await db.execute(
        "UPDATE hyper_subscription_periods SET state = $1 "
        "WHERE org_id = $2 AND ended_at IS NULL",
        "past_due",
        org.id,
    )
    invalidate_plan_cache(org.id)
    check(
        "a state that does not entitle falls back to the default plan",
        (await current_plan(org.id, registry)).name == "free",
    )
    # authority-write: the state the plan resolver reads is driven directly; a
    # trial carries its end, which the table's CHECK demands
    await db.execute(
        "UPDATE hyper_subscription_periods SET state = $1, "
        "valid_until = now() + interval '1 day' "
        "WHERE org_id = $2 AND ended_at IS NULL",
        "trialing",
        org.id,
    )
    invalidate_plan_cache(org.id)
    check(
        "a trialing period entitles its plan while it holds",
        (await current_plan(org.id, registry)).name == "pro",
    )

    unknown_org = org.id + 10_000
    check(
        "an organization with no subscription gets the default plan",
        (await current_plan(unknown_org, registry)).name == "free",
    )


async def check_limits_and_seats(db, engine, org) -> None:
    registry = make_registry()
    await set_plan(org.id, "free", registry, engine=engine)

    matrix = [
        (
            "unlimited is allowed with headroom to spare",
            "notes",
            999,
            True,
            float("inf"),
        ),
        ("a disabled feature is refused at zero usage", "webhooks", 0, False, 0.0),
        ("under the cap is allowed", "projects", 1, True, 2.0),
        ("one below the cap still has headroom", "projects", 2, True, 1.0),
        ("at the cap REJECT denies", "projects", 3, False, 0.0),
        ("over the cap REJECT denies", "projects", 5, False, -2.0),
        ("at the cap WARN allows", "drafts", 2, True, 0.0),
        ("over the cap WARN allows", "drafts", 7, True, -5.0),
        ("an undeclared feature is uncapped", "anything", 10**6, True, float("inf")),
    ]
    for label, feature, current, want_allowed, want_remaining in matrix:
        allowed, remaining, enforcement = await check_limit(
            org.id, feature, current, registry
        )
        check(
            label,
            allowed is want_allowed and remaining == want_remaining,
            f"got allowed={allowed} remaining={remaining} enforcement={enforcement}",
        )

    _, _, enforcement = await check_limit(org.id, "drafts", 0, registry)
    check("check_limit reports the cap's enforcement", enforcement is Enforcement.WARN)
    _, _, enforcement = await check_limit(org.id, "webhooks", 0, registry)
    check(
        "a disabled cap still reports its enforcement",
        enforcement is Enforcement.REJECT,
    )

    check("a free seat is available", await seats_available(org.id, registry, 1))
    check(
        "the last seat closes the organization",
        not await seats_available(org.id, registry, 2),
    )
    check(
        "an over-full organization stays closed",
        not await seats_available(org.id, registry, 5),
    )
    await set_plan(org.id, "pro", registry, engine=engine)
    check(
        "zero seats is unlimited",
        await seats_available(org.id, registry, 10_000),
    )
    await set_plan(org.id, "free", registry, engine=engine, seats=4)
    check(
        "an agreed seat count overrides the plan's",
        await seats_available(org.id, registry, 3)
        and not await seats_available(org.id, registry, 4),
    )
    check(
        "an organization with no subscription uses the default plan's seats",
        await seats_available(org.id + 10_000, registry, 1)
        and not await seats_available(org.id + 10_000, registry, 2),
    )


def make_request(user=None, principal=None) -> Request:
    request = Request(method="GET", path="/", headers={})
    request.user = user
    request.api_principal = principal
    return request


async def check_tier_resolver(db, engine, org) -> None:
    registry = make_registry()
    await set_plan(org.id, "pro", registry, engine=engine)
    resolve = make_plan_tier_resolver(registry)

    session_user = SessionUser(
        {
            "id": 1,
            "username": "m",
            "orgs": [{"id": org.id, "slug": "acme"}],
            "active_org_id": org.id,
        }
    )
    check(
        "the session user's organization resolves its plan tier",
        await resolve(make_request(user=session_user)) == "pro",
    )
    principal = OrgPrincipal(
        org_id=org.id, user_id=1, scopes=frozenset({"read"}), via="api_key"
    )
    check(
        "an API principal resolves its organization's plan tier",
        await resolve(make_request(principal=principal)) == "pro",
    )
    check(
        "no organization means no opinion",
        await resolve(make_request()) is None,
    )
    check(
        "a user with no active organization means no opinion",
        await resolve(make_request(user=SessionUser({"id": 1, "username": "m"})))
        is None,
    )
    await set_plan(org.id, "unmetered", registry, engine=None)
    check(
        "a plan that declares no tier means no opinion",
        await resolve(make_request(user=session_user)) is None,
    )


async def run_db_tests() -> None:
    db, engine, org, member = await setup()
    try:
        await check_set_plan(db, engine, org, member)
        await check_cache_and_current_plan(db, engine, org)
        await check_limits_and_seats(db, engine, org)
        await check_tier_resolver(db, engine, org)
    finally:
        await teardown(db)


def main() -> bool:
    check_registry()
    check_validation()
    asyncio.run(run_db_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
