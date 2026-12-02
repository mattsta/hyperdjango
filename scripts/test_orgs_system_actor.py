"""A billing adapter, a job or the operator CLI acts as itself, not as a borrowed person.

What was wrong: every operator verb of ``OrgService`` — the seat override and
contract plan of ``set_plan``, ``set_subscription_state``, moving ownership
away from a departed owner, direct adds, purges — authorized ONLY a person: a
site superuser or a user granted the operator permission site-wide
(``_require_operator``/``_is_operator`` asked ``PermissionChecker.has_perm`` of
a user). A payment webhook therefore had to act as some human account, the
audit trail named that human for every dunning transition, and the
integration broke the day the account was deactivated. The admin's "create an
organization" page had the same gap from the other side: there was no way to
create an organization FOR a customer — ``create_org`` always made the caller
its owner.

The fix: ``SystemActor(name, permissions)`` (``hyperdjango.orgs.principal``)
names a part of the platform. It may hold operator permissions only — an
organization permission is refused at construction — and the service accepts
it wherever an operator permission is asked: ``subscription.admin`` for the
billing verbs, ``organization.operate`` for administering any organization
(as a superuser does). It is a member of nothing: holding only
``subscription.admin`` it is refused every organization verb. It performs no
verb only a person performs (creating an organization for itself). The audit
trail records it as ``system:<name>`` with no user id. ``create_org(owner=)``
lets an operator create an organization owned by a named user;
``hyper orgs <verb> --actor system:<name>`` acts as one.

What this proves: construction refuses organization permissions and bad names;
a billing actor's seat override is applied and audited as ``system:billing``;
the same actor is refused adding a member, and one without
``subscription.admin`` is refused the seat override; an operate actor creates
an organization for a user who becomes its owner and default member, audited
as the actor; a plain user naming another owner is refused; a system actor
cannot create an organization for itself; the CLI resolves ``system:<name>``.

Peak RSS from the run JSON: 161 MB.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.cli import OrgsRequest, _resolve_actor
from hyperdjango.orgs.metering import ensure_org_meters
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.principal import SystemActor
from hyperdjango.orgs.roles import (
    OPERATOR_PERMISSIONS,
    PERM_ORG_OPERATE,
    PERM_SUBSCRIPTION_ADMIN,
)
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI, signup=SignupMode.INVITE, require_org=False
)


async def make_user(name: str, **fields) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x", **fields
    )


async def refused(coro) -> bool:
    try:
        await coro
    except OrgAuthorizationError:
        return True
    return False


def construction_refusal(name: str, permissions: frozenset[str]) -> str:
    try:
        SystemActor(name, permissions)
    except ValueError as exc:
        return str(exc)
    return ""


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_meters(engine)
        invalidate_plan_cache()
        plans = PlanRegistry()
        plans.register(Plan(name="free", seats=3, entitlements=frozenset()))
        service = OrgService(db, POLICY, registry=plans, engine=engine)

        print("\n── Construction ──")
        check(
            "an organization permission is refused at construction",
            "operator permissions"
            in construction_refusal("billing", frozenset({"membership.add"})),
        )
        check(
            "a name that is not a label is refused",
            "SystemActor name"
            in construction_refusal(
                "Billing Bot", frozenset({PERM_SUBSCRIPTION_ADMIN})
            ),
        )
        billing = SystemActor("billing", frozenset({PERM_SUBSCRIPTION_ADMIN}))
        ops = SystemActor("ops", frozenset({PERM_ORG_OPERATE}))
        check("its audit label is system:<name>", billing.username == "system:billing")

        root = await make_user("root", is_superuser=True)
        alice = await make_user("alice")
        bob = await make_user("bob")
        org = await service.create_org(root, "acme", "Acme")

        print("\n── The billing adapter ──")
        await service.set_plan(billing, org, "free", seats=9)
        audit = (
            await ActivityEvent.objects.using(db)
            .filter(verb="set_plan", tenant_id=org.id)
            .order_by("-id")
            .first()
        )
        check(
            "a billing actor's seat override is applied",
            (await service.seat_usage(org)).seats == 9,
        )
        check(
            "…and audited as system:billing with no user id",
            audit is not None
            and audit.actor_username == "system:billing"
            and audit.actor_id is None,
            None if audit is None else (audit.actor_username, audit.actor_id),
        )
        check(
            "holding only subscription.admin, it is a member of nothing",
            await refused(service.add_member(billing, org, alice)),
        )
        check(
            "an actor without subscription.admin may not override seats",
            await refused(service.set_plan(ops, org, "free", seats=1)),
        )

        print("\n── Creating an organization for a customer ──")
        created = await service.create_org(ops, "globex", "Globex", owner=alice)
        membership = (
            await Membership.objects.using(db)
            .filter(org_id=created.id, user_id=alice.id)
            .first()
        )
        check(
            "the named user owns the organization an operator created",
            created.owner_user_id == alice.id
            and membership is not None
            and membership.is_default,
        )
        roles = await service.member_roles(created, [alice.id])
        check("…and holds the owner role there", "owner" in roles[alice.id], roles)
        create_audit = (
            await ActivityEvent.objects.using(db)
            .filter(verb="create_org", tenant_id=created.id)
            .first()
        )
        check(
            "the creation is audited as the operator, not the owner",
            create_audit is not None and create_audit.actor_username == "system:ops",
        )
        check(
            "a plain user naming another owner is refused",
            await refused(service.create_org(bob, "initech", "Initech", owner=alice)),
        )
        check(
            "…and nothing was created",
            await Organization.objects.using(db).filter(slug="initech").first() is None,
        )
        check(
            "a system actor cannot create an organization for itself",
            await refused(service.create_org(ops, "hooli", "Hooli")),
        )

        print("\n── The command line ──")
        resolved = await _resolve_actor(
            OrgsRequest(command="set-plan", actor="system:nightly")
        )
        check(
            "--actor system:<name> acts as a system actor with the operator permissions",
            isinstance(resolved, SystemActor)
            and resolved.username == "system:nightly"
            and resolved.permissions == OPERATOR_PERMISSIONS,
        )
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
