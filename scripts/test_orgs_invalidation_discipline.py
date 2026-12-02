# hyper-test: db_isolated
"""A role change is announced when it commits, and never when it does not.

Two objects announced the same event with opposite transaction discipline, and
one method called both. ``_PendingEffects`` holds signals and auth-epoch bumps
until COMMIT, and its own docstring says why: announcing either beforehand lets
a receiver — or the user's very next request — act on a change a rollback then
erases. ``PermissionChecker._after_authorization_change`` did the opposite: it
bumped the epoch AND fired every registered session-invalidation hook
synchronously, from inside ``grant_role`` and ``revoke_role``.

``OrgService.set_roles`` used both in one transaction. So the sequence for
replacing a member's roles was: BEGIN, delete the role rows (uncommitted), fire
every hook and bump the epoch against state nothing else could see, then
COMMIT. Two consequences, both real:

On commit, every cache that dropped itself when the hook fired re-filled from
another connection reading the UNCHANGED rows, and nothing fired again
afterwards — so a revoked organization role kept authorizing API-key requests
for a full cache lifetime after the transaction that removed it. On rollback,
the epoch had already advanced and every session store had already been told to
drop the user, for a write that never happened: a member was signed out of every
device because a seat check failed three lines later.

The fix gives the checker a sink to hand its announcements to, and the service
binds that sink to the same pending-effects object that already owns the
post-commit story. One announcement, after COMMIT, or none at all.

What this proves: a refused role change leaves the epoch where it was and drops
nobody's cache; a successful one raises the epoch exactly once; and an observer
that reads the database from ANOTHER connection at the moment the epoch is
raised sees the committed roles, which is only possible if the announcement
happened after COMMIT.

The observer is the epoch authority itself, swapped for one that records, since
that is where a role change is announced: the change re-materializes a session
rather than ending one, so the hooks that DESTROY sessions are deliberately not
called. The hooks that merely drop a cache are, and that is asserted too — an
API-key middleware holding a role map has to hear about a revoked role.

Run: uv run hyper-test orgs_invalidation_discipline
"""

import asyncio
import contextlib

from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.permissions import (
    LocalAuthEpochs,
    get_auth_epoch,
    register_session_invalidation_hook,
    unregister_session_invalidation_hook,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import (
    MembershipMode,
    OrgPolicy,
    OrgPolicyError,
    SignupMode,
)
from hyperdjango.orgs.roles import display_role
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


class RecordingEpochs:
    """The process's epoch authority, wrapped so each bump can be observed.

    A role change announces itself by raising the epoch, so this is where the
    announcement is: ``on_bump`` runs at the moment it happens, on whatever
    connection the caller gives it, which is what makes "before or after
    COMMIT" a question the database can answer.
    """

    def __init__(self, on_bump=None) -> None:
        self.inner = LocalAuthEpochs()
        self.bumps: list[int] = []
        self.on_bump = on_bump

    @property
    def is_shared(self) -> bool:
        return False

    def peek(self, user_id) -> int:
        return self.inner.peek(user_id)

    async def read(self, user_id) -> int:
        return self.inner.peek(user_id)

    async def bump(self, user_id) -> int:
        value = self.inner.bump_local(user_id)
        self.bumps.append(user_id)
        if self.on_bump is not None:
            await self.on_bump(user_id)
        return value

    def bump_local(self, user_id) -> int:
        value = self.inner.bump_local(user_id)
        self.bumps.append(user_id)
        return value


@contextlib.contextmanager
def watching_epochs(on_bump=None):
    """Install a recording epoch authority for the duration of the block."""
    recorder = RecordingEpochs(on_bump)
    previous = _permissions._auth_epochs
    _permissions._auth_epochs = recorder
    try:
        yield recorder
    finally:
        _permissions._auth_epochs = previous


async def role_names(db: Database, user_id: int, org_id: int) -> set[str]:
    """The user's role names in one organization, read as plain SQL so the
    answer cannot come from any ORM or permission cache."""
    rows = await db.query(
        "SELECT g.name FROM hyper_user_groups ug "
        "JOIN hyper_groups g ON g.id = ug.group_id "
        "WHERE ug.user_id = $1 AND ug.tenant_id = $2",
        user_id,
        org_id,
    )
    return {display_role(row["name"]) for row in rows}


async def test_a_refused_role_change_announces_nothing(
    service: OrgService, db: Database, owner: User, member: User, org
) -> None:
    """The rollback half: nothing may act on a write that did not happen."""
    fired: list[int] = []

    def hook(user_id) -> None:
        fired.append(user_id)

    register_session_invalidation_hook(hook)
    roles_before = await role_names(db, member.id, org.id)
    refused = ""
    with watching_epochs() as epochs:
        try:
            # The revoke lands first and the grant then fails on a role name
            # that does not exist, so the transaction rolls back with role rows
            # already deleted inside it.
            await service.set_roles(owner, org, member, roles=("no-such-role",))
        except OrgPolicyError as exc:
            refused = str(exc)
        finally:
            unregister_session_invalidation_hook(hook)
        epoch_after = get_auth_epoch(member.id)

    check("the role change is refused", bool(refused), refused)
    check(
        "the role rows are unchanged, so the write really did roll back",
        await role_names(db, member.id, org.id) == roles_before,
        f"before={sorted(roles_before)} "
        f"after={sorted(await role_names(db, member.id, org.id))}",
    )
    check(
        "nobody was told to drop anything about the member",
        not fired,
        f"hook fired for {fired} — a cache was dropped, and every live session "
        f"of a user whose roles did not change may have gone with it",
    )
    check(
        "and the auth epoch did not move",
        epochs.bumps == [] and epoch_after == 0,
        f"bumps={epochs.bumps} epoch={epoch_after}",
    )


async def test_a_committed_role_change_announces_once(
    service: OrgService, db: Database, owner: User, member: User, org
) -> None:
    """The commit half: exactly one announcement, not none and not two."""
    fired: list[int] = []

    def hook(user_id) -> None:
        fired.append(user_id)

    register_session_invalidation_hook(hook)
    with watching_epochs() as epochs:
        try:
            await service.set_roles(owner, org, member, roles=("admin",))
        finally:
            unregister_session_invalidation_hook(hook)
        epoch_after = get_auth_epoch(member.id)

    check(
        "the role change landed",
        await role_names(db, member.id, org.id) == {"admin"},
        str(sorted(await role_names(db, member.id, org.id))),
    )
    check(
        "the caches holding the member's authorization were told exactly once",
        fired == [member.id],
        f"hook fired {fired}",
    )
    check(
        "and the auth epoch advanced exactly once",
        epochs.bumps == [member.id] and epoch_after == 1,
        f"bumps={epochs.bumps} epoch={epoch_after}",
    )


async def test_the_announcement_arrives_after_the_write_is_visible(
    service: OrgService, reader: Database, owner: User, member: User, org
) -> None:
    """The point of deferring: a cache that refills when it hears must be able
    to read the NEW rows, or it refills with the old ones.

    Both observers read the role rows from a SEPARATE connection at the moment
    they are called — the epoch bump, which is the announcement, and a
    cache-dropping hook. That connection genuinely cannot see the service's
    transaction, so what it returns says which side of COMMIT each happened on.
    """
    at_bump: list[set[str]] = []
    at_hook: list[set[str]] = []

    async def on_bump(user_id) -> None:
        at_bump.append(await role_names(reader, user_id, org.id))

    async def hook(user_id) -> None:
        at_hook.append(await role_names(reader, user_id, org.id))

    register_session_invalidation_hook(hook)
    with watching_epochs(on_bump):
        try:
            await service.set_roles(owner, org, member, roles=("billing",))
        finally:
            unregister_session_invalidation_hook(hook)

    check("the epoch was raised once", len(at_bump) == 1, f"{len(at_bump)} bumps")
    check(
        "and another connection could already see the committed roles",
        at_bump and at_bump[0] == {"billing"},
        f"a reader on its own connection saw {sorted(at_bump[0]) if at_bump else []}"
        f" — announcing before COMMIT is what lets a cache refill with the "
        f"roles the write was replacing",
    )
    check("the cache-dropping hook fired once", len(at_hook) == 1, f"{len(at_hook)}")
    check(
        "after the commit as well",
        at_hook and at_hook[0] == {"billing"},
        f"a reader saw {sorted(at_hook[0]) if at_hook else []}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    reader = Database(DB_URL, max_size=2)
    await reader.connect()
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine)
        owner = await make_user(unique("invowner"))
        member = await make_user(unique("invmember"))
        org = await service.create_org(owner, unique("invorg"), "Invalidation Org")
        await service.add_member(owner, org, member, roles=("member",))

        print("\n── a refused change ──")
        await test_a_refused_role_change_announces_nothing(
            service, db, owner, member, org
        )

        print("\n── a committed change ──")
        await test_a_committed_role_change_announces_once(
            service, db, owner, member, org
        )
        await test_the_announcement_arrives_after_the_write_is_visible(
            service, reader, owner, member, org
        )
    finally:
        await reader.disconnect()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
