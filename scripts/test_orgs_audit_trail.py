# hyper-test: db_isolated
"""Every organization mutation is attributable, announced, and counted.

Three gaps, one subject: nobody could answer "who did this, and when".

The audit trail recorded no actor and only role grants. ``PermissionChecker``
carried no actor, so every row the organization mutations produced had a NULL
``actor_user_id`` — the trail said what changed and to whom, never by whom.
And only the RBAC junction writes were audited at all, as a side effect of
``grant_role``/``revoke_role``: creating an organization, adding a member,
removing one, suspending one, transferring ownership and throwing the kill
switch each wrote no row of their own. "Who made this account an owner of
acme" is the question a post-incident review always asks, and the answer was
not in the database.

``membership_changed`` carried ``org_id``, ``user_id``, ``action`` and
``roles`` and no ``actor_user_id``, while every other organization signal
carried one — so even an application building its own trail from the signals
could not record who added a member. And revoking an API key announced
nothing: minting a credential fired a signal, withdrawing one fired none, so
an application could notify on the half that grants access and not on the half
that takes it away.

The layer emitted no metric series at all. How many members were added or
removed this hour, whether the plan's seat limit is biting, how many
invitations expire unaccepted, whether anything was switched off — every one
of those was unanswerable from a Prometheus scrape.

What this proves: five real mutations through the real service, and every one
produces an audit row naming the actor; the signal payloads name the actor;
a key revocation announces itself; and each class of write moves its own
counter. Reverting any one of the three halves fails its own checks.

Run: uv run hyper-test orgs_audit_trail
"""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    InviteError,
    OrgAuthorizationError,
    OrgService,
    SeatLimitError,
    ensure_org_roles,
)
from hyperdjango.orgs.signals import api_key_revoked, membership_changed
from hyperdjango.signing import SigningKey
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_audit_trail_keys"

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

_counter = 0


class TrailKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-audit-trail-secret-0123456789", version=1)]
        key_display_prefix = "sk_trail_"

    id: int = Field(primary_key=True, auto=True)


def unique(prefix: str) -> str:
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


def _series(name: str, label: str = "action") -> dict[str, float]:
    """Every labelled value of one metric, keyed by its label value."""
    out: dict[str, float] = {}
    marker = f'{label}="'
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if not line.startswith(name) or line.startswith("#"):
            continue
        labels, _, value = line.partition(" ")
        if marker not in labels:
            continue
        key = labels.split(marker, 1)[1].split('"', 1)[0]
        out[key] = out.get(key, 0.0) + float(value)
    return out


def _total(name: str) -> float:
    """The value of an unlabelled counter."""
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        _, _, value = line.partition(" ")
        return float(value)
    return 0.0


def _moved(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {
        k: after.get(k, 0.0) - before.get(k, 0.0)
        for k in set(after) | set(before)
        if after.get(k, 0.0) - before.get(k, 0.0)
    }


async def _rows_since(db: Database, high_water: int) -> list[dict[str, object]]:
    return await db.query(
        "SELECT id, actor_id, actor_username, verb, target_type, target_id, "
        "detail FROM hyper_activity_events WHERE id > $1 ORDER BY id",
        high_water,
    )


# ── The audit trail ──────────────────────────────────────────────────────


async def test_every_mutation_is_recorded_and_attributed(
    db: Database, service: OrgService
) -> None:
    """The five-mutation scenario, and what survives it in the database."""
    owner = await make_user(unique("trailowner"))
    teammate = await make_user(unique("trailmate"))
    high_water = await db.query_val(
        "SELECT COALESCE(MAX(id), 0) FROM hyper_activity_events"
    )

    org = await service.create_org(owner, unique("trailorg"), "Trail Org")
    await service.add_member(owner, org, teammate, roles=("member",))
    await service.set_roles(owner, org, teammate, roles=("admin",))
    await service.suspend_member(owner, org, teammate)
    await service.unsuspend_member(owner, org, teammate)
    await service.transfer_ownership(owner, org, teammate)
    await service.set_org_active(teammate, org, False)
    await service.remove_member(teammate, org, owner)

    rows = await _rows_since(db, high_water)
    anonymous = [r for r in rows if r["actor_id"] is None]
    check(
        "every audit row names the actor who made the change",
        not anonymous,
        f"{len(anonymous)} of {len(rows)} rows have a NULL actor: "
        f"{[(r['verb'], r['target_id']) for r in anonymous[:6]]}",
    )
    check(
        "and the actor is recorded by name as well as by id",
        all(r["actor_username"] for r in rows),
        str([(r["verb"], r["actor_username"]) for r in rows[:6]]),
    )

    actions = {r["verb"] for r in rows}
    for mutation in (
        "create_org",
        "add_member",
        "grant_role",
        "suspend_member",
        "unsuspend_member",
        "transfer_ownership",
        "set_org_active",
        "remove_member",
    ):
        check(
            f"{mutation} wrote an audit row",
            mutation in actions,
            f"actions recorded: {sorted(actions)}",
        )


async def test_the_actor_is_the_administrator_not_the_target(
    db: Database, service: OrgService
) -> None:
    """The distinction the whole finding turns on: who did it, not who it hit."""
    owner = await make_user(unique("actorowner"))
    newcomer = await make_user(unique("actortarget"))
    org = await service.create_org(owner, unique("actororg"), "Actor Org")

    high_water = await db.query_val(
        "SELECT COALESCE(MAX(id), 0) FROM hyper_activity_events"
    )
    await service.add_member(owner, org, newcomer, roles=("member",))
    rows = await _rows_since(db, high_water)

    joins = [r for r in rows if r["verb"] == "add_member"]
    check("the join is recorded once", len(joins) == 1, str(rows))
    check(
        "the row names the administrator who added the member",
        joins and joins[0]["actor_id"] == owner.id,
        f"actor={joins[0]['actor_id'] if joins else None} owner={owner.id}",
    )
    check(
        "and the member it happened to is the target, not the actor",
        joins and joins[0]["target_id"] == str(newcomer.id),
        f"target={joins[0]['target_id'] if joins else None} user={newcomer.id}",
    )


async def test_the_trail_rolls_back_with_the_write(
    db: Database, service: OrgService
) -> None:
    """A row for a change that did not happen is worse than no row."""
    owner = await make_user(unique("rbowner"))
    stranger = await make_user(unique("rbstranger"))
    org = await service.create_org(owner, unique("rborg"), "Rollback Org")

    high_water = await db.query_val(
        "SELECT COALESCE(MAX(id), 0) FROM hyper_activity_events"
    )
    refused = False
    try:
        # Not a member of the organization, so the mutation is refused after
        # the transaction has opened.
        await service.add_member(stranger, org, await make_user(unique("rbtarget")))
    except OrgAuthorizationError:
        refused = True
    check("the unauthorized mutation is refused", refused)
    check(
        "and it left no audit row behind",
        not await _rows_since(db, high_water),
        str(await _rows_since(db, high_water)),
    )


# ── The signals ──────────────────────────────────────────────────────────


async def test_membership_changed_names_who_made_the_change(
    db: Database, service: OrgService
) -> None:
    """A receiver building its own trail can record the actor."""
    seen: list[dict[str, object]] = []

    async def collect(sender, **kwargs) -> None:
        seen.append(kwargs)

    membership_changed.connect(collect, dispatch_uid="orgs_audit_trail_collect")
    try:
        owner = await make_user(unique("sigowner"))
        member = await make_user(unique("sigmember"))
        org = await service.create_org(owner, unique("sigorg"), "Signal Org")
        await service.add_member(owner, org, member, roles=("member",))
        await service.set_roles(owner, org, member, roles=("admin",))
        await service.suspend_member(owner, org, member)
        await service.remove_member(owner, org, member)
    finally:
        membership_changed.disconnect(dispatch_uid="orgs_audit_trail_collect")

    check(
        "every membership_changed payload carries an actor",
        all("actor_user_id" in kwargs for kwargs in seen),
        str([sorted(k) for k in seen[:3]]),
    )
    by_action = {kwargs["action"]: kwargs for kwargs in seen}
    for action in ("added", "roles_changed", "suspended", "removed"):
        check(
            f"the {action!r} payload names the administrator",
            by_action.get(action, {}).get("actor_user_id") == owner.id,
            f"{action}: {by_action.get(action)}",
        )
    check(
        "and the payload still names who it happened to, separately",
        by_action.get("removed", {}).get("user_id") == member.id,
        str(by_action.get("removed")),
    )


async def test_a_revoked_key_announces_itself(
    db: Database, service: OrgService
) -> None:
    """Minting was announced; withdrawing was not."""
    seen: list[dict[str, object]] = []

    async def collect(sender, **kwargs) -> None:
        seen.append(kwargs)

    api_key_revoked.connect(collect, dispatch_uid="orgs_audit_trail_keys")
    try:
        owner = await make_user(unique("keyowner"))
        member = await make_user(unique("keymember"))
        org = await service.create_org(owner, unique("keyorg"), "Key Org")
        await service.add_member(owner, org, member, roles=("member",))

        direct = await service.create_api_key(member, org, name=unique("direct"))
        await TrailKey.deactivate(direct[0].id, db=db)
        check(
            "revoking one key announces it",
            len(seen) == 1,
            f"{len(seen)} events: {seen}",
        )
        check(
            "and the announcement names the key and its organization",
            seen
            and seen[0]["key_id"] == direct[0].id
            and seen[0]["org_id"] == org.id
            and seen[0]["reason"] == "revoked",
            str(seen[:1]),
        )
        check(
            "and never the secret itself",
            seen and "raw_key" not in seen[0] and "key_hash" not in seen[0],
            str(sorted(seen[0])) if seen else "no event",
        )

        seen.clear()
        await service.create_api_key(member, org, name=unique("sweep"))
        await service.remove_member(owner, org, member)
        check(
            "removing a member announces the keys it revoked",
            len(seen) == 1 and seen[0]["reason"] == "member_removed",
            f"{len(seen)} events: {seen}",
        )
        check(
            "and reports how many were cut",
            seen and seen[0]["count"] == 1,
            str(seen[:1]),
        )
    finally:
        api_key_revoked.disconnect(dispatch_uid="orgs_audit_trail_keys")


# ── The metrics ──────────────────────────────────────────────────────────


async def test_membership_writes_are_counted(db: Database, service: OrgService) -> None:
    """Six kinds of membership write, six labels."""
    tel_metrics.enable()
    before = _series("hyperdjango_org_membership_writes_total")

    owner = await make_user(unique("mwowner"))
    member = await make_user(unique("mwmember"))
    org = await service.create_org(owner, unique("mworg"), "Metric Org")
    await service.add_member(owner, org, member, roles=("member",))
    await service.set_roles(owner, org, member, roles=("admin",))
    await service.suspend_member(owner, org, member)
    await service.unsuspend_member(owner, org, member)
    await service.transfer_ownership(owner, org, member)
    await service.remove_member(member, org, owner)

    moved = _moved(before, _series("hyperdjango_org_membership_writes_total"))
    for action in (
        "added",
        "removed",
        "roles_changed",
        "suspended",
        "unsuspended",
        "ownership_transferred",
    ):
        check(
            f"a {action!r} write is counted under its own label",
            moved.get(action, 0.0) >= 1.0,
            f"deltas={moved}",
        )


async def test_a_seat_refusal_is_counted(db: Database, engine: MeterEngine) -> None:
    """A plan limit biting looks exactly like nobody trying, without this."""
    tel_metrics.enable()
    registry = PlanRegistry()
    registry.register(Plan(name="solo", seats=1, entitlements=frozenset()))
    seated = OrgService(db, POLICY, registry=registry, engine=engine)
    owner = await make_user(unique("seatowner"))
    crowd = await make_user(unique("seatcrowd"))
    org = await seated.create_org(owner, unique("seatorg"), "Seat Org")
    invalidate_plan_cache()

    before = _total("hyperdjango_org_seat_rejections_total")
    refused = False
    try:
        await seated.add_member(owner, org, crowd)
    except SeatLimitError:
        refused = True
    check("the second member is refused a seat", refused)
    check(
        "and the refusal is counted",
        _total("hyperdjango_org_seat_rejections_total") - before >= 1.0,
        f"before={before} after={_total('hyperdjango_org_seat_rejections_total')}",
    )


async def test_invitation_outcomes_are_counted(
    db: Database, service: OrgService
) -> None:
    """An invitation issued and never accepted is otherwise invisible."""
    tel_metrics.enable()
    before = _series("hyperdjango_org_invites_total", label="result")

    owner = await make_user(unique("invowner"))
    org = await service.create_org(owner, unique("invorg"), "Invite Org")
    invitee = await make_user(unique("invitee"))

    accepted, token = await service.invite(owner, org, invitee.email)
    await service.accept_invite(invitee, token)

    # Used: the same token again.
    with contextlib.suppress(InviteError):
        await service.accept_invite(invitee, token)

    # Wrong email: issued to somebody else.
    _, other_token = await service.invite(owner, org, "nobody@example.test")
    with contextlib.suppress(InviteError):
        await service.accept_invite(await make_user(unique("wrongone")), other_token)

    # Expired: backdate the row the token resolves to.
    expiring, expired_token = await service.invite(
        owner, org, f"{unique('late')}@example.test"
    )
    # authority-write: the service has no "expire now" verb; the clock is the fixture
    await db.execute(
        "UPDATE hyper_org_invites SET expires_at = $1 WHERE id = $2",
        datetime.now(UTC) - timedelta(days=1),
        expiring.id,
    )
    late = await User.objects.create(
        username=unique("lateuser"), email=expiring.email, password_hash="x"
    )
    with contextlib.suppress(InviteError):
        await service.accept_invite(late, expired_token)

    # Withdrawn, then tried: the administrator's withdrawal is one 'revoked',
    # and the refused acceptance is a 'withdrawn' — not a second 'revoked'.
    withdrawn, withdrawn_token = await service.invite(
        owner, org, f"{unique('gone')}@example.test"
    )
    await service.revoke_invite(owner, org, withdrawn.id)
    gone = await User.objects.create(
        username=unique("goneuser"), email=withdrawn.email, password_hash="x"
    )
    with contextlib.suppress(InviteError):
        await service.accept_invite(gone, withdrawn_token)

    check("the accepted invitation produced a membership", accepted is not None)
    moved = _moved(before, _series("hyperdjango_org_invites_total", label="result"))
    for result in ("created", "accepted", "used", "wrong_email", "expired"):
        check(
            f"the {result!r} outcome is counted",
            moved.get(result, 0.0) >= 1.0,
            f"deltas={moved}",
        )
    check(
        "one withdrawal counts one 'revoked', however often the token is tried",
        moved.get("revoked", 0.0) == 1.0,
        f"deltas={moved}",
    )
    check(
        "a refused acceptance of a withdrawn invitation counts as 'withdrawn'",
        moved.get("withdrawn", 0.0) == 1.0,
        f"deltas={moved}",
    )


async def test_the_kill_switch_is_counted(db: Database, service: OrgService) -> None:
    """'How many tenants exist and are reachable' is asked of one scrape.

    Creation, deactivation and reactivation are one series with three actions
    rather than two series: an operator asking whether anything was switched
    off in a window is asking the same question as one asking how the tenant
    count moved, and splitting them makes the second question a join.
    """
    tel_metrics.enable()
    owner = await make_user(unique("killowner"))

    before = _series("hyperdjango_org_lifecycle_total")
    org = await service.create_org(owner, unique("killorg"), "Kill Org")
    await service.set_org_active(owner, org, False)
    await service.set_org_active(owner, org, True)
    moved = _moved(before, _series("hyperdjango_org_lifecycle_total"))

    check(
        "an organization coming into existence is counted",
        moved.get("created", 0.0) >= 1.0,
        str(moved),
    )
    check("a deactivation is counted", moved.get("deactivated", 0.0) >= 1.0, str(moved))
    check(
        "and a reactivation separately",
        moved.get("reactivated", 0.0) >= 1.0,
        str(moved),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(TrailKey, db=db)
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine, api_key_model=TrailKey)

        print("\n── the audit trail ──")
        await test_every_mutation_is_recorded_and_attributed(db, service)
        await test_the_actor_is_the_administrator_not_the_target(db, service)
        await test_the_trail_rolls_back_with_the_write(db, service)

        print("\n── the signals ──")
        await test_membership_changed_names_who_made_the_change(db, service)
        await test_a_revoked_key_announces_itself(db, service)

        print("\n── the metrics ──")
        await test_membership_writes_are_counted(db, service)
        await test_a_seat_refusal_is_counted(db, engine)
        await test_invitation_outcomes_are_counted(db, service)
        await test_the_kill_switch_is_counted(db, service)

        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
