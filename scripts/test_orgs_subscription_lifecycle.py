# hyper-test: db_isolated
"""A subscription has a life: periods in three states, a provider ref, an end.

``Subscription`` was one row per organization whose ``status`` said what was
true now and whose period columns nothing read: a trial never ended, a
cancellation was a label on a row that went on existing, and the history of
what an organization had been on was overwritten by every change. It is now a
ledger of ``SubscriptionPeriod`` rows, each ``[valid_from, valid_until)``, and
what the organization acts under is the period holding now.

The layer also emits what it does: which plans organizations move to, how many
tenants came into existence, whether a dunning wave or a cancellation spike is
under way — each counted after the write commits.

What this proves, against a real database:

- creating an organization opens its first period, open-ended and ACTIVE;
- ``set_subscription_state`` closes the holding period and opens the next in
  the new state, carrying plan and seats, writing the provider reference, and
  the period it replaced records its end, who ended it and why;
- the plan follows the holding period: a past-due one degrades to the default
  plan and the entitlement guard refuses the paid feature with no separate
  check; a recovery restores it;
- ``cancel_subscription`` closes the period — nothing holds, the default plan
  applies — and the closed period keeps its plan, state and reason; moving the
  state of a subscription with nothing holding is refused by name;
- ``start_trial`` opens a TRIALING period with its end on it, and a TRIALING
  state with no end is refused;
- the history reads newest first, each replaced period ending where its
  successor begins;
- a state outside the enum is refused at the call rather than stored;
- a plan change, an organization's creation, a state move and a cancellation
  each move their own counter under their own label.

Peak RSS from the run JSON: 150 MB.

Run: uv run hyper-test orgs_subscription_lifecycle
"""

import asyncio
from datetime import timedelta

from hyperdjango.auth.user import (
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardSpec
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import (
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
    current_plan,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.request import Request
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)

PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="free",
        seats=2,
        entitlements=frozenset({"api"}),
        limits=(Limit("projects", 3, enforcement=Enforcement.REJECT),),
    ),
    default=True,
)
PLANS.register(
    Plan(
        name="team",
        seats=10,
        entitlements=frozenset({"api", "priority_support"}),
        limits=(Limit("projects", 50, enforcement=Enforcement.REJECT),),
    )
)

_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str, **fields: bool) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
        **fields,
    )


def _series(name: str, label: str) -> dict[str, float]:
    """Every labelled value of one metric, keyed by its label value."""
    out: dict[str, float] = {}
    marker = f'{label}="'
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        labels, _, value = line.partition(" ")
        if marker not in labels:
            continue
        key = labels.split(marker, 1)[1].split('"', 1)[0]
        out[key] = out.get(key, 0.0) + float(value)
    return out


def _moved(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {k: after.get(k, 0.0) - before.get(k, 0.0) for k in set(after) | set(before)}


def _member(user_id: int, org_id: int) -> SessionUser:
    return SessionUser(
        {
            "id": user_id,
            "username": f"u{user_id}",
            "groups": [],
            "permissions": [],
            "orgs": [
                {
                    "id": org_id,
                    "slug": "acme",
                    "name": "Acme",
                    "default": True,
                    "roles": ["owner"],
                }
            ],
            "active_org_id": org_id,
            "org_roles": ["owner"],
            "org_permissions": [],
        }
    )


async def _entitlement_status(user, org_id: int, feature: str) -> int:
    """What the entitlement guard answers for ``feature`` right now."""
    request = Request(method="POST", path="/api/support")
    request.user = user
    request.api_principal = None
    spec = GuardSpec(
        requirements=(Require.entitlement(feature),), route_name="lifecycle"
    )
    with org_context(org_id):
        try:
            await evaluate_guard(request, spec)
        except HTTPException as exc:
            return exc.status_code
    return 200


async def holding(db: Database, org_id: int) -> SubscriptionPeriod | None:
    return (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org_id)
        .current()
        .first()
    )


async def test_create_opens_the_first_period(db: Database, service: OrgService) -> None:
    """Binding a plan is a period, and the first one holds until replaced."""
    owner = await make_user(unique("periodowner"))
    org = await service.create_org(owner, unique("periodorg"), "Period Org")

    history = (
        await SubscriptionPeriod.objects.using(db).filter(org_id=org.id).history().all()
    )
    check(
        "creating an organization opens exactly one period",
        len(history) == 1,
        str(len(history)),
    )
    first = history[0]
    check(
        "on the default plan, ACTIVE, holding from creation with no end",
        first.plan == "free"
        and first.state is SubscriptionState.ACTIVE
        and first.valid_from is not None
        and first.valid_until is None
        and first.ended_at is None,
        f"{first.plan} {first.state} {first.valid_from} {first.valid_until}",
    )


async def test_the_subscription_moves_through_its_states(
    db: Database, service: OrgService
) -> None:
    """Three states, a provider reference, a cancellation and a trial — the
    operator's; the customer chooses the plan."""
    owner = await make_user(unique("lifeowner"))
    # The state is the vendor's record of payment, written with
    # subscription.admin, which no organization role carries; a superuser holds
    # it, as does the system actor a billing adapter acts as.
    operator = await make_user(unique("lifeoperator"), is_superuser=True)
    org = await service.create_org(owner, unique("lifeorg"), "Life Org")
    await service.set_plan(owner, org, "team")
    user = _member(owner.id, org.id)

    check(
        "the organization acts under its plan while active",
        (await current_plan(org.id, PLANS, db=db)).name == "team",
    )
    check(
        "and the entitlement guard lets its paid feature through",
        await _entitlement_status(user, org.id, "priority_support") == 200,
    )

    past_due = await service.set_subscription_state(
        operator,
        org,
        SubscriptionState.PAST_DUE,
        external_ref="sub_abc123",
        reason="card declined",
    )
    check(
        "the new period holds the state that was set, on the same plan",
        past_due.state is SubscriptionState.PAST_DUE and past_due.plan == "team",
        f"{past_due.state} {past_due.plan}",
    )
    check(
        "the provider's reference is stored verbatim",
        past_due.external_ref == "sub_abc123",
        past_due.external_ref,
    )
    check(
        "a past-due subscription falls back to the default plan",
        (await current_plan(org.id, PLANS, db=db)).name == "free",
    )
    check(
        "so the paid feature is refused with no separate check",
        await _entitlement_status(user, org.id, "priority_support") == 403,
    )
    replaced = (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org.id, plan="team", state=SubscriptionState.ACTIVE)
        .history()
        .first()
    )
    check(
        "the period it replaced ended where the new one began, and says why",
        replaced is not None
        and replaced.valid_until == past_due.valid_from
        and replaced.ended_at is not None
        and replaced.reason == "card declined"
        and replaced.ended_by == operator.id,
        None
        if replaced is None
        else f"{replaced.valid_until} {past_due.valid_from} {replaced.reason!r}",
    )

    await service.set_subscription_state(operator, org, SubscriptionState.ACTIVE)
    check(
        "a recovery entitles the plan again",
        (await current_plan(org.id, PLANS, db=db)).name == "team",
    )
    check(
        "and the guard opens the route again",
        await _entitlement_status(user, org.id, "priority_support") == 200,
    )

    closed = await service.cancel_subscription(operator, org, reason="churned")
    check(
        "a cancellation closes the holding period, keeping its plan and state",
        closed is not None
        and closed.plan == "team"
        and closed.state is SubscriptionState.ACTIVE
        and closed.ended_at is not None
        and closed.reason == "churned",
    )
    check(
        "nothing holds now, and the default plan applies",
        await holding(db, org.id) is None
        and (await current_plan(org.id, PLANS, db=db)).name == "free",
    )
    moved: str | None = None
    try:
        await service.set_subscription_state(operator, org, SubscriptionState.ACTIVE)
    except LookupError as exc:
        moved = str(exc)
    check(
        "a state move with nothing holding is refused by name",
        moved is not None and "set_plan" in moved,
        str(moved),
    )

    trial = await service.start_trial(
        operator, org, "team", length=timedelta(days=14), reason="win-back"
    )
    check(
        "a trial is a TRIALING period with its end on it",
        trial.state is SubscriptionState.TRIALING and trial.valid_until is not None,
    )
    check(
        "and entitles its plan while it holds",
        (await current_plan(org.id, PLANS, db=db)).name == "team",
    )
    endless: str | None = None
    try:
        await service.set_subscription_state(
            operator, org, SubscriptionState.TRIALING, valid_until=None
        )
    except ValueError as exc:
        endless = str(exc)
    check(
        "a TRIALING period with no end is refused",
        endless is not None and "must end" in endless,
        str(endless),
    )

    history = await service.subscription_history(owner, org)
    handoffs = [
        (older.valid_until, newer.valid_from)
        for newer, older in zip(history[:-1], history[1:], strict=True)
        if older.reason != "churned"
    ]
    check(
        "the history reads newest first, each replaced period ending where "
        "its successor begins",
        history[0].id == trial.id and all(end == start for end, start in handoffs),
        [(p.plan, p.state.value, p.valid_from, p.valid_until) for p in history],
    )

    bad = None
    try:
        await service.set_subscription_state(operator, org, "past_due")
    except TypeError as exc:
        bad = str(exc)
    check("a state outside the enum is refused", bad is not None, str(bad))


async def test_the_lifecycle_is_counted(db: Database, service: OrgService) -> None:
    """Which plans organizations move to, and how many tenants exist."""
    tel_metrics.enable()
    owner = await make_user(unique("countowner"))
    operator = await make_user(unique("countoperator"), is_superuser=True)

    before_plans = _series("hyperdjango_org_plan_changes_total", "plan")
    before_life = _series("hyperdjango_org_lifecycle_total", "action")
    org = await service.create_org(owner, unique("countorg"), "Counted Org")
    await service.set_plan(owner, org, "team")
    moved_plans = _moved(
        before_plans, _series("hyperdjango_org_plan_changes_total", "plan")
    )
    moved_life = _moved(
        before_life, _series("hyperdjango_org_lifecycle_total", "action")
    )

    check(
        "the plan bound is counted under its own name",
        moved_plans.get("team", 0.0) >= 1.0,
        str(moved_plans),
    )
    check(
        "creating an organization is counted",
        moved_life.get("created", 0.0) >= 1.0,
        str(moved_life),
    )

    await service.set_org_active(owner, org, False)
    await service.set_org_active(owner, org, True)
    moved_life = _moved(
        before_life, _series("hyperdjango_org_lifecycle_total", "action")
    )
    check(
        "and the kill switch shares that one series",
        moved_life.get("deactivated", 0.0) >= 1.0
        and moved_life.get("reactivated", 0.0) >= 1.0,
        str(moved_life),
    )

    before_states = _series("hyperdjango_org_subscription_states_total", "state")
    await service.set_subscription_state(operator, org, SubscriptionState.PAST_DUE)
    await service.cancel_subscription(operator, org)
    moved_states = _moved(
        before_states, _series("hyperdjango_org_subscription_states_total", "state")
    )
    check(
        "a state move is counted under the state it moved to",
        moved_states.get("past_due", 0.0) >= 1.0,
        str(moved_states),
    )
    check(
        "and a cancellation under its own label",
        moved_states.get("canceled", 0.0) >= 1.0,
        str(moved_states),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    register_org_requirements()
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, registry=PLANS, engine=engine)

        print("\n── the subscription lifecycle ──")
        await test_create_opens_the_first_period(db, service)
        await test_the_subscription_moves_through_its_states(db, service)
        await test_the_lifecycle_is_counted(db, service)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
