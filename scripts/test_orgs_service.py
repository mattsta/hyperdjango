"""The organization write authority against a real database.

OrgService is the only writer for membership, roles, invitations, ownership and
plan binding, so these checks pin the guarantees every other subsystem then
depends on:

- each method's happy path, including the role grants, meter accounts and
  subscription a new organization gets,
- the MULTI/SINGLE matrix: a second active membership is refused under SINGLE
  and allowed under MULTI, on every path that creates one,
- invite-only signup gating organization creation, and per-organization RBAC
  gating every member mutation,
- seat limits refusing an extra active member on a one-seat plan,
- the owner invariants: the last owner cannot be removed, suspended or stripped
  of the role, and ownership transfers to an active member,
- the invitation flow end to end: single use, expiry, wrong email, role applied,
- atomicity: a failure injected mid ``add_member`` leaves NO membership row, no
  auth-epoch bump and no signal,
- API-key minting: the `apikey.create` permission, the raw key returned once,
  the row that keeps only a hash, and a service built without a key model,
- the auth epoch bumping so a live session re-materializes membership,
- every signal firing after commit with the documented kwargs,
- the personal-organization hook on user creation.

# hyper-test: db_isolated
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.permissions import (
    PermissionChecker,
    get_auth_epoch,
    org_generation,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    MeterAccount,
    MeterEngine,
    member_account,
    org_account,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.metering import member_account, org_account
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.roles import roles_in_org
from hyperdjango.orgs.service import (
    InviteError,
    OrgAuthorizationError,
    OrgService,
    SeatLimitError,
    ensure_org_roles,
    install_personal_org_hook,
    normalize_slug,
    uninstall_personal_org_hook,
)
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.orgs.signals import (
    api_key_created,
    invite_accepted,
    invite_created,
    membership_changed,
    org_changed,
    org_created,
    org_switched,
    ownership_transferred,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

MULTI_OPEN = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)
MULTI_INVITE = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.INVITE
)
SINGLE_INVITE = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.SINGLE,
    signup=SignupMode.INVITE,
    allow_switch=False,
)
PERSONAL = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    personal_org=True,
)

KEY_TABLE = "orgs_service_test_keys"


class ServiceKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-service-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_svc_"

    id: int = Field(primary_key=True, auto=True)


_counter = 0


def unique(prefix: str) -> str:
    """A name no other check in this file uses, so rows never collide."""
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str, **fields) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
        **fields,
    )


def plan_registry(seats: int) -> PlanRegistry:
    registry = PlanRegistry()
    registry.register(Plan(name="team", seats=seats, entitlements=frozenset()))
    return registry


class SignalLog:
    """Collects one signal's sends so a check can assert on its kwargs."""

    def __init__(self, signal):
        self.signal = signal
        self.sends: list[tuple[object, dict[str, object]]] = []
        signal.connect(self._receive)

    async def _receive(self, sender, **kwargs) -> None:
        self.sends.append((sender, kwargs))

    def close(self) -> None:
        self.signal.disconnect(self._receive)

    def actions(self) -> list[str]:
        return [kwargs["action"] for _sender, kwargs in self.sends]

    def last(self) -> dict[str, object]:
        return self.sends[-1][1]


async def roles_in(db, user_id: int, org_id: int) -> list[str]:
    checker = PermissionChecker(db)
    names = await roles_in_org(checker, user_id, org_id)
    globals_ = await checker.get_user_group_names(user_id, tenant=None)
    return sorted(names - set(globals_))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()

        roles = await ensure_org_roles(db)
        again = await ensure_org_roles(db)
        check(
            "ensure_org_roles seeds the four role templates",
            sorted(roles) == ["admin", "billing", "member", "owner"],
            str(sorted(roles)),
        )
        check(
            "ensure_org_roles is idempotent (same group ids)",
            {n: g.id for n, g in roles.items()} == {n: g.id for n, g in again.items()},
        )

        checker = PermissionChecker(db)

        print("\n── create_org ──")
        service = OrgService(db, MULTI_OPEN, registry=plan_registry(0), engine=engine)
        created_log = SignalLog(org_created)
        membership_log = SignalLog(membership_changed)

        founder = await make_user(unique("founder"))
        org = await service.create_org(founder, "Acme Inc!", "Acme Inc")
        check("slug is normalized to [a-z0-9-]", org.slug == "acme-inc", org.slug)
        check("the creator owns the organization", org.owner_user_id == founder.id)

        membership = await Membership.objects.filter(
            user_id=founder.id, org_id=org.id
        ).first()
        check(
            "the creator gets an active default membership",
            membership is not None
            and membership.state is MembershipState.ACTIVE
            and membership.is_default,
        )
        check(
            "the creator holds the owner role in the organization",
            await roles_in(db, founder.id, org.id) == ["owner"],
        )
        subscription = (
            await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()
        )
        check(
            "the organization is put on the registry's default plan",
            subscription is not None and subscription.plan == "team",
        )
        org_acct = await MeterAccount.objects.filter(
            account_id=org_account(org.id)
        ).first()
        member_acct = await MeterAccount.objects.filter(
            account_id=member_account(founder.id, org.id)
        ).first()
        check(
            "meter accounts are provisioned for the organization and its owner",
            org_acct is not None and member_acct is not None,
        )
        check(
            "org_created fires with the organization's id as sender",
            created_log.sends
            and created_log.sends[-1][0] == org.id
            and created_log.last()["org_id"] == org.id
            and created_log.last()["actor_user_id"] == founder.id,
        )
        check(
            "membership_changed fires added with the owner role",
            membership_log.last()["action"] == "added"
            and membership_log.last()["roles"] == ["owner"],
            str(membership_log.last()),
        )

        taken = None
        try:
            await service.create_org(founder, "acme-inc", "Duplicate")
        except OrgPolicyError as exc:
            taken = str(exc)
        check("a taken slug is refused", taken is not None, taken)

        empty = None
        try:
            normalize_slug("...")
        except OrgPolicyError as exc:
            empty = str(exc)
        check("a slug with no usable character is refused", empty is not None)

        print("\n── Invite-only signup gates organization creation ──")
        gated = OrgService(db, MULTI_INVITE)
        outsider = await make_user(unique("outsider"))
        refused = None
        try:
            await gated.create_org(outsider, unique("nope"), "Nope")
        except OrgAuthorizationError as exc:
            refused = str(exc)
        check("invite-only signup refuses an unprivileged actor", refused is not None)

        # is_staff is not an authorization authority. It used to short-circuit
        # this check, which let a boolean column disagree with the permission
        # beside it about the same user.
        staff = await make_user(unique("staff"), is_staff=True)
        staff_refused = None
        try:
            await gated.create_org(staff, unique("staffco"), "Staff Co")
        except OrgAuthorizationError as exc:
            staff_refused = str(exc)
        check(
            "the is_staff flag alone does not authorize creation",
            staff_refused is not None,
            "a boolean column is acting as a second authorization authority",
        )
        check(
            "and the refusal names the permission to grant",
            staff_refused is not None and "organization.create" in staff_refused,
            str(staff_refused),
        )

        await checker.grant_user_perm(staff.id, "create", "organization")
        staff_org = await gated.create_org(staff, unique("staffco"), "Staff Co")
        check(
            "granting the permission is what lets them create",
            staff_org.id is not None,
        )

        await checker.grant_user_perm(outsider.id, "create", "organization")
        permitted = await gated.create_org(outsider, unique("permitted"), "Permitted")
        check(
            "organization.create lets a non-staff actor create one",
            permitted.id is not None,
        )

        print("\n── add_member, roles and authorization ──")
        teammate = await make_user(unique("teammate"))
        before = get_auth_epoch(teammate.id)
        await service.add_member(founder, org, teammate, roles=("admin",))
        check(
            "the new member holds the granted role",
            await roles_in(db, teammate.id, org.id) == ["admin"],
        )
        check(
            "the member's auth epoch is bumped so live sessions re-materialize",
            get_auth_epoch(teammate.id) > before,
        )
        check(
            "membership_changed fires added for the new member",
            membership_log.last()["user_id"] == teammate.id
            and membership_log.last()["action"] == "added",
        )
        member_acct = await MeterAccount.objects.filter(
            account_id=member_account(teammate.id, org.id)
        ).first()
        check("the member gets a meter account", member_acct is not None)

        dup = None
        try:
            await service.add_member(founder, org, teammate)
        except OrgPolicyError as exc:
            dup = str(exc)
        check("adding an existing active member is refused", dup is not None)

        plain = await make_user(unique("plain"))
        await service.add_member(founder, org, plain, roles=("member",))
        unauthorized = None
        try:
            await service.add_member(plain, org, await make_user(unique("x")))
        except OrgAuthorizationError as exc:
            unauthorized = str(exc)
        check(
            "a plain member may not add members (membership.add)",
            unauthorized is not None,
        )
        allowed = await service.add_member(
            teammate, org, await make_user(unique("byadmin"))
        )
        check("an admin may add members", allowed.id is not None)

        print("\n── set_roles ──")
        after_roles = await service.set_roles(founder, org, plain, ("billing",))
        check(
            "set_roles replaces the organization-scoped roles",
            after_roles == ["billing"]
            and await roles_in(db, plain.id, org.id) == ["billing"],
        )
        check(
            "membership_changed fires roles_changed",
            membership_log.last()["action"] == "roles_changed",
        )

        print("\n── suspend / reactivate ──")
        await service.suspend_member(founder, org, plain)
        suspended = await Membership.objects.filter(
            user_id=plain.id, org_id=org.id
        ).first()
        check(
            "a suspended membership keeps the row and loses default status",
            suspended.state is MembershipState.SUSPENDED and not suspended.is_default,
        )
        check(
            "membership_changed fires suspended",
            membership_log.last()["action"] == "suspended",
        )
        await service.unsuspend_member(founder, org, plain)
        reactivated = await Membership.objects.filter(
            user_id=plain.id, org_id=org.id
        ).first()
        check(
            "reactivation returns the member to active",
            reactivated.state is MembershipState.ACTIVE
            and membership_log.last()["action"] == "unsuspended",
        )

        print("\n── set_default ──")
        second = await service.create_org(founder, unique("second"), "Second")
        await service.set_default(founder, second)
        defaults = await Membership.objects.filter(
            user_id=founder.id, is_default=True
        ).all()
        check(
            "exactly one membership is the default, and it is the new one",
            len(defaults) == 1 and defaults[0].org_id == second.id,
            str([(m.org_id, m.is_default) for m in defaults]),
        )
        check(
            "membership_changed fires default_changed",
            membership_log.last()["action"] == "default_changed",
        )

        print("\n── Last-owner protection ──")
        last_owner = None
        try:
            await service.remove_member(founder, org, founder)
        except OrgPolicyError as exc:
            last_owner = str(exc)
        check("the last owner cannot be removed", last_owner is not None, last_owner)

        stripped = None
        try:
            await service.set_roles(founder, org, founder, ("admin",))
        except OrgPolicyError as exc:
            stripped = str(exc)
        check(
            "the last owner cannot be stripped of the owner role", stripped is not None
        )

        locked = None
        try:
            await service.suspend_member(founder, org, founder)
        except OrgPolicyError as exc:
            locked = str(exc)
        check("the last owner cannot be suspended", locked is not None)

        print("\n── transfer_ownership ──")
        transfer_log = SignalLog(ownership_transferred)
        not_owner = None
        try:
            await service.transfer_ownership(teammate, org, plain)
        except OrgAuthorizationError as exc:
            not_owner = str(exc)
        check("an admin may not transfer ownership", not_owner is not None)

        non_member = await make_user(unique("stranger"))
        bad_target = None
        try:
            await service.transfer_ownership(founder, org, non_member)
        except OrgPolicyError as exc:
            bad_target = str(exc)
        check("ownership cannot go to a non-member", bad_target is not None)

        moved = await service.transfer_ownership(founder, org, teammate)
        check(
            "the owner role moves and owner_user_id follows",
            moved.owner_user_id == teammate.id
            and "owner" in await roles_in(db, teammate.id, org.id)
            and "owner" not in await roles_in(db, founder.id, org.id),
        )
        check(
            "ownership_transferred fires with both users",
            transfer_log.last()["from_user_id"] == founder.id
            and transfer_log.last()["to_user_id"] == teammate.id,
        )
        transfer_log.close()

        print("\n── set_org_active ──")
        # A dedicated organization: this is the kill switch, and flipping it on
        # the shared fixture would change what every later section resolves.
        switch_owner = await make_user(unique("killowner"))
        switch_member = await make_user(unique("killmember"))
        kill_org = await service.create_org(switch_owner, unique("kill"), "Kill Switch")
        await service.add_member(
            switch_owner, kill_org, switch_member, roles=("admin",)
        )
        changed_log = SignalLog(org_changed)

        refused = None
        try:
            await service.set_org_active(switch_member, kill_org, False)
        except OrgAuthorizationError as exc:
            refused = str(exc)
        check(
            "an admin may not deactivate the organization",
            refused is not None,
            str(refused),
        )
        check(
            "and it is still in service",
            await in_service(db, kill_org.id),
        )

        generation = org_generation(kill_org.id)
        await service.set_org_active(switch_owner, kill_org, False)
        check(
            "an owner deactivates it",
            not await in_service(db, kill_org.id),
        )
        check(
            "the organization's generation moves once, so live sessions re-materialize",
            org_generation(kill_org.id) == generation + 1,
        )
        check(
            "org_changed fires with the organization as sender",
            changed_log.actions() == ["deactivated"]
            and changed_log.sends[-1][0] == kill_org.id
            and changed_log.last()["actor_user_id"] == switch_owner.id,
            str(changed_log.sends),
        )

        settled = org_generation(kill_org.id)
        await service.set_org_active(switch_owner, kill_org, False)
        check(
            "deactivating an already inactive organization changes nothing",
            changed_log.actions() == ["deactivated"]
            and org_generation(kill_org.id) == settled,
            str(changed_log.actions()),
        )

        await service.set_org_active(switch_owner, kill_org, True)
        check(
            "an owner returns it to service",
            await in_service(db, kill_org.id),
        )
        check(
            "org_changed reports the reactivation",
            changed_log.actions() == ["deactivated", "reactivated"],
            str(changed_log.actions()),
        )
        check(
            "reactivating moves the generation again, so access comes back promptly",
            org_generation(kill_org.id) == settled + 1,
        )

        missing = None
        try:
            await service.set_org_active(switch_owner, 10_000_000, False)
        except (OrgPolicyError, OrgAuthorizationError) as exc:
            missing = str(exc)
        check(
            "a nonexistent organization is refused, not silently created",
            missing is not None,
        )
        changed_log.close()

        print("\n── remove_member ──")
        await service.remove_member(teammate, org, founder)
        gone = await Membership.objects.filter(
            user_id=founder.id, org_id=org.id
        ).first()
        check(
            "the membership row and its organization roles are gone",
            gone is None and await roles_in(db, founder.id, org.id) == [],
        )
        check(
            "membership_changed fires removed with no roles",
            membership_log.last()["action"] == "removed"
            and membership_log.last()["roles"] == [],
        )
        check(
            "the former member's meter account is deactivated",
            not (
                await MeterAccount.objects.filter(
                    account_id=member_account(founder.id, org.id)
                ).first()
            ).is_active,
        )

        print("\n── Seat limits ──")
        seated = OrgService(db, MULTI_OPEN, registry=plan_registry(1), engine=engine)
        solo_owner = await make_user(unique("solo"))
        solo = await seated.create_org(solo_owner, unique("solo"), "Solo")
        invalidate_plan_cache(solo.id)
        seat_error = None
        try:
            await seated.add_member(solo_owner, solo, await make_user(unique("extra")))
        except SeatLimitError as exc:
            seat_error = str(exc)
        check("a one-seat plan refuses a second active member", seat_error is not None)
        # An invitation is an OrgInvite, not a membership state, and it takes
        # no seat unless the policy reserves seats for invitations.
        pending_invite, _token = await seated.invite(
            solo_owner, solo, f"{unique('pending')}@example.test"
        )
        check("an invitation takes no seat", pending_invite.accepted_at is None)

        print("\n── MULTI vs SINGLE ──")
        multi_user = await make_user(unique("multi"))
        await service.add_member(teammate, org, multi_user)
        other = await service.create_org(staff, unique("otherco"), "Other Co")
        await service.add_member(staff, other, multi_user)
        check(
            "MULTI allows a second active membership",
            await Membership.objects.filter(
                user_id=multi_user.id, state=MembershipState.ACTIVE
            ).count()
            == 2,
        )

        single = OrgService(db, SINGLE_INVITE)
        # Under SINGLE the founder of each organization is itself a membership,
        # so the two organizations need two founders.
        founder_a = await make_user(unique("singlefounder"))
        founder_b = await make_user(unique("singlefounder"))
        # Invite-only signup: creation takes the permission, not a flag.
        await checker.grant_user_perm(founder_a.id, "create", "organization")
        await checker.grant_user_perm(founder_b.id, "create", "organization")
        single_org = await single.create_org(founder_a, unique("singleco"), "Single Co")
        single_user = await make_user(unique("single"))
        await single.add_member(founder_a, single_org, single_user)
        single_other = await single.create_org(
            founder_b, unique("singleco2"), "Single Co 2"
        )
        refused_second = None
        try:
            await single.add_member(founder_b, single_other, single_user)
        except OrgPolicyError as exc:
            refused_second = str(exc)
        check(
            "SINGLE refuses a second active membership",
            refused_second is not None,
            refused_second,
        )
        check(
            "the refused membership left no row",
            await Membership.objects.filter(
                user_id=single_user.id, org_id=single_other.id
            ).first()
            is None,
        )

        print("\n── Invitations ──")
        invite_created_log = SignalLog(invite_created)
        invite_accepted_log = SignalLog(invite_accepted)
        invitee = await make_user(unique("invitee"))
        invite, raw = await service.invite(
            teammate, org, invitee.email, roles=("billing",)
        )
        check("the invite stores a hash, never the token", invite.token_hash != raw)
        check(
            "invite_created fires with the email and role",
            invite_created_log.last()["email"] == invitee.email
            and invite_created_log.last()["roles"] == ["billing"],
        )

        multi_role = None
        try:
            await service.invite(teammate, org, "x@example.test", roles=("a", "b"))
        except OrgPolicyError as exc:
            multi_role = str(exc)
        check("an invitation carries exactly one role", multi_role is not None)

        wrong_user = await make_user(unique("wrong"))
        wrong_email = None
        try:
            await service.accept_invite(wrong_user, raw)
        except InviteError as exc:
            wrong_email = str(exc)
        check("an invitation is refused for a different email", wrong_email is not None)

        accepted = await service.accept_invite(invitee, raw)
        check(
            "acceptance creates an active membership with the invited role",
            accepted.state is MembershipState.ACTIVE
            and await roles_in(db, invitee.id, org.id) == ["billing"],
        )
        check(
            "invite_accepted fires with the organization and user",
            invite_accepted_log.last()["user_id"] == invitee.id
            and invite_accepted_log.last()["org_id"] == org.id,
        )

        reused = None
        try:
            await service.accept_invite(invitee, raw)
        except InviteError as exc:
            reused = str(exc)
        check("an invitation is single use", reused is not None)

        unknown = None
        try:
            await service.accept_invite(invitee, "not-a-token")
        except InviteError as exc:
            unknown = str(exc)
        check("an unknown token is refused", unknown is not None)

        expiring = OrgService(db, MULTI_OPEN, invite_ttl=timedelta(seconds=-1))
        latecomer = await make_user(unique("late"))
        _expired, expired_raw = await expiring.invite(teammate, org, latecomer.email)
        expired = None
        try:
            await expiring.accept_invite(latecomer, expired_raw)
        except InviteError as exc:
            expired = str(exc)
        check("an expired invitation is refused", expired is not None)
        invite_created_log.close()
        invite_accepted_log.close()

        print("\n── Atomicity under an injected failure ──")
        victim = await make_user(unique("victim"))
        epoch_before = get_auth_epoch(victim.id)
        signals_before = len(membership_log.sends)
        original_grant = PermissionChecker.grant_roles

        async def exploding_grant(self, user_id, groups, tenant=None):
            raise RuntimeError("injected failure mid add_member")

        PermissionChecker.grant_roles = exploding_grant
        injected = None
        try:
            await service.add_member(teammate, org, victim)
        except RuntimeError as exc:
            injected = str(exc)
        finally:
            PermissionChecker.grant_roles = original_grant
        check("the injected failure propagates", injected is not None)
        check(
            "the rolled-back add_member left NO membership row",
            await Membership.objects.filter(user_id=victim.id, org_id=org.id).first()
            is None,
        )
        check(
            "a rolled-back mutation bumps no auth epoch",
            get_auth_epoch(victim.id) == epoch_before,
        )
        check(
            "a rolled-back mutation fires no signal",
            len(membership_log.sends) == signals_before,
        )

        print("\n── set_plan ──")
        billing_user = await make_user(unique("billing"))
        await service.add_member(teammate, org, billing_user, roles=("billing",))
        subscription = await service.set_plan(billing_user, org, "team")
        check(
            "a billing role may choose a self-serve plan",
            subscription.plan == "team",
        )
        # A seat override is the operator's write (subscription.admin), not the
        # customer's: an organization's own billing role setting seats=0 made
        # its seats unlimited.
        seats_refused = None
        try:
            await service.set_plan(billing_user, org, "team", seats=9)
        except OrgAuthorizationError as exc:
            seats_refused = str(exc)
        check("a billing role may not override seats", seats_refused is not None)
        operator = await make_user(unique("operator"), is_superuser=True)
        subscription = await service.set_plan(operator, org, "team", seats=9)
        check(
            "the operator overrides seats",
            subscription.plan == "team" and subscription.seats == 9,
        )
        plan_refused = None
        try:
            await service.set_plan(multi_user, org, "team")
        except OrgAuthorizationError as exc:
            plan_refused = str(exc)
        check(
            "an actor without subscription.change may not set the plan",
            plan_refused is not None,
        )

        print("\n── create_api_key ──")
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE}")
        await create_table_for_model(ServiceKey, db=db)
        keyed = OrgService(db, MULTI_OPEN, engine=engine, api_key_model=ServiceKey)
        key_log = SignalLog(api_key_created)
        key, raw_key = await keyed.create_api_key(teammate, org, name="ci")
        check(
            "the raw key is returned once, prefixed by the model's config",
            raw_key.startswith("sk_svc_") and key.id is not None,
            raw_key[:12],
        )
        check(
            "the row records the organization and the member who minted it",
            key.org_id == org.id and key.created_by_user_id == teammate.id,
        )
        check(
            "the row keeps a hash, never the key",
            key.key_hash and key.key_hash not in raw_key,
        )
        check(
            "api_key_created fires with the organization as sender",
            len(key_log.sends) == 1 and key_log.sends[0][0] == org.id,
            str(key_log.sends[:1]),
        )
        check(
            "the signal names the key without carrying the secret",
            key_log.last()["api_key"].id == key.id
            and key_log.last()["actor_user_id"] == teammate.id
            and key_log.last()["name"] == "ci"
            and raw_key not in str(key_log.last()),
        )

        scoped, _raw = await keyed.create_api_key(
            teammate, org, name="scoped", scopes="read"
        )
        check("scopes are stored as given", scoped.scopes == "read")
        expiring_key, _raw = await keyed.create_api_key(
            teammate, org, name="expiring", expires_at=datetime(2030, 1, 1, tzinfo=UTC)
        )
        check(
            "an expiry is stored as the instant it names",
            expiring_key.expires_at == datetime(2030, 1, 1, tzinfo=UTC),
            str(expiring_key.expires_at),
        )

        minter = await make_user(unique("minter"))
        await service.add_member(teammate, org, minter, roles=("member",))
        member_key, _raw = await keyed.create_api_key(minter, org, name="member-key")
        check(
            "a plain member may mint their own key (apikey.create)",
            member_key.created_by_user_id == minter.id,
        )

        stranger = await make_user(unique("keystranger"))
        refused = None
        try:
            await keyed.create_api_key(stranger, org, name="nope")
        except OrgAuthorizationError as exc:
            refused = str(exc)
        check("a non-member may not mint a key", refused is not None, refused)

        unnamed = None
        try:
            await keyed.create_api_key(teammate, org, name="  ")
        except OrgPolicyError as exc:
            unnamed = str(exc)
        check("a key with no name is refused", unnamed is not None)

        modelless = None
        try:
            await service.create_api_key(teammate, org, name="nomodel")
        except OrgPolicyError as exc:
            modelless = str(exc)
        check(
            "a service built without an api_key_model refuses to mint",
            modelless is not None,
            modelless,
        )
        key_log.close()

        print("\n── switch ──")
        install_session_enrichment(MULTI_OPEN)
        switch_log = SignalLog(org_switched)
        session = await service.switch(
            multi_user.id, other.id, id=multi_user.id, username=multi_user.username
        )
        check(
            "switch rebuilds the session with the new active organization",
            session["active_org_id"] == other.id,
        )
        check(
            "org_switched fires for the switching user",
            switch_log.last()["user_id"] == multi_user.id
            and switch_log.last()["org_id"] == other.id,
        )
        switch_log.close()
        uninstall_session_enrichment()

        print("\n── Personal organizations ──")
        personal_service = OrgService(db, PERSONAL)
        install_personal_org_hook(personal_service)
        try:
            newcomer = await make_user("personal_alice")
            personal = await Organization.objects.filter(
                owner_user_id=newcomer.id
            ).first()
            check(
                "a new user gets a personal organization named after them",
                personal is not None
                and personal.is_personal
                and personal.slug == "personal-alice",
                None if personal is None else personal.slug,
            )
            check(
                "the personal organization's owner is a member",
                await Membership.objects.filter(
                    user_id=newcomer.id, org_id=personal.id
                ).first()
                is not None,
            )
            twin = await User.objects.create(
                username="personal-alice", email="twin@example.test", password_hash="x"
            )
            twin_org = await Organization.objects.filter(owner_user_id=twin.id).first()
            check(
                "a colliding username gets a de-duplicated slug",
                twin_org is not None and twin_org.slug == "personal-alice-2",
                None if twin_org is None else twin_org.slug,
            )
        finally:
            uninstall_personal_org_hook()
        after_uninstall = await make_user(unique("nohook"))
        check(
            "uninstalling the hook stops personal organization creation",
            await Organization.objects.filter(owner_user_id=after_uninstall.id).first()
            is None,
        )

        created_log.close()
        membership_log.close()
    finally:
        uninstall_personal_org_hook()
        uninstall_session_enrichment()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE}")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
