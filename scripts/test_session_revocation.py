# hyper-test: db_isolated
"""What a live session does when the user's authorization changes.

A session carries the authorization set it was built with — groups,
permissions, memberships, per-organization roles — so nothing on the request
path queries the database. A change to that set has to reach the sessions
already carrying the old one, and these checks pin what reaching them means,
over real requests through the in-process client.

Two different things used to be one. Granting or revoking a role fired every
registered store's ``invalidate_for_user`` and deleted the user's sessions, so
the answer to "your roles changed" was the answer to "your credential is
finished": sign in again. But a write authority raises this signal for the
people a change AFFECTS rather than the person who made it — the recipient of a
transferred organization, a member somebody else moved between groups — and
none of them has a response in flight to carry a fresh cookie. The next thing
that happened to them was being signed out of something they were using,
because of a change they did not make.

So an authorization change raises the auth epoch and nothing else. Login stamps
the epoch into the session, every request compares it, and a stale stamp
re-materializes the session from the database and serves the request under the
set that is now true. ``end_user_sessions`` is the other verb, for the three
things that really do finish a credential, and it is the only one that fires
the store hooks.

The checks: a role granted or revoked leaves the caller signed in on the same
cookie, carrying the roles they now have; a bare epoch bump does the same; a
deactivated user's stale session is still dropped; ``end_user_sessions`` still
empties every registered store while ``invalidate_user_sessions`` leaves them
alone; and a member removed from an organization keeps their platform session.

Run: uv run hyper-test session_revocation
"""

import asyncio

from hyperdjango import HyperApp, Response
from hyperdjango.auth.permissions import (
    PermissionChecker,
    bump_auth_epoch,
    end_user_sessions,
    invalidate_user_sessions,
    register_session_invalidation_hook,
    unregister_session_invalidation_hook,
)
from hyperdjango.auth.sessions import (
    InMemorySessionStore,
    SessionAuth,
    build_session_data,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    personal_org=False,
    require_org=False,
)

_METERING_TABLES = (
    "hyper_meter_event_values",
    "hyper_meter_events",
    "hyper_meter_aggregates",
    "hyper_meter_quotas",
    "hyper_meter_accounts",
    "hyper_meter_dimensions",
    "hyper_meters",
)


class RecordingStore(InMemorySessionStore):
    """A store that remembers which users it was asked to invalidate.

    Stands in for a second, independently registered store — the admin panel
    registers its own exactly this way — so the checks can tell "the
    application's store was wired" apart from "every store was clobbered".
    """

    def __init__(self) -> None:
        super().__init__()
        self.invalidated: list[int] = []

    def invalidate_for_user(self, user_id):
        self.invalidated.append(user_id)
        super().invalidate_for_user(user_id)


async def _fetch_user(user_id: int) -> User | None:
    """The application's own answer to "who is this user, and are they active"."""
    return await User.objects.filter(id=user_id).first()


def build_app(db) -> tuple[HyperApp, SessionAuth]:
    """An application with a session login and one authentication probe."""
    app = HyperApp(title="session-revocation-fixture", debug=False)
    auth = SessionAuth(
        secret="session-revocation-secret-0123456789",
        store=InMemorySessionStore(),
        # The password-change auth hash is a different revocation mechanism and
        # has its own suite; keeping it off isolates what these checks measure.
        verify_auth_hash=False,
        # How the platform asks whether the principal a session names still
        # exists and is active — the question that decides whether a stale
        # session is rebuilt or ended.
        get_user=_fetch_user,
    )
    app.use(auth)

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        response = Response.json({"user_id": user.id})
        auth.login(response, session, request)
        return response

    @app.get("/whoami")
    async def whoami(request):
        return Response.json(
            {
                "authenticated": request.user.is_authenticated,
                "groups": sorted(request.user.groups),
            }
        )

    return app, auth


def logged_in(client: TestClient, username: str) -> None:
    """Log ``username`` in on ``client`` and assert the session took."""
    resp = client.post("/_login", json={"username": username})
    check(
        f"{username} logged in",
        resp.status == 200,
        f"{resp.status} {resp.text()}",
    )


def authenticated(client: TestClient) -> bool:
    """Whether the client's next request authenticates."""
    return client.get("/whoami").json()["authenticated"]


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def check_role_change(db, checker: PermissionChecker) -> None:
    """A role granted or revoked re-materializes the session, on the same cookie."""
    app, auth = build_app(db)
    user = await make_user("revocation-role")
    await checker.create_group("reviewer")

    try:
        client = TestClient(app)
        logged_in(client, user.username)
        check("the fresh session authenticates", authenticated(client))

        session_count_before = auth.store.count()
        await checker.grant_role(user.id, "reviewer")
        check(
            "granting a role left the session in the store",
            auth.store.count() == session_count_before,
            f"{auth.store.count()} sessions left",
        )
        check(
            "the next request after a role grant is still theirs",
            authenticated(client),
        )
        check(
            "and carries the role they were just given, with no new login",
            client.get("/whoami").json()["groups"] == ["reviewer"],
            str(client.get("/whoami").json()["groups"]),
        )

        await checker.revoke_role(user.id, "reviewer")
        check(
            "the next request after a role revoke is still theirs",
            authenticated(client),
        )
        check(
            "and the revoked role is gone from it",
            client.get("/whoami").json()["groups"] == [],
            str(client.get("/whoami").json()["groups"]),
        )
        check(
            "the session was restamped, not deleted",
            auth.store.count() == session_count_before,
            f"{auth.store.count()} sessions left",
        )
    finally:
        auth.close()


async def check_epoch_only(db) -> None:
    """With no store hook, the stamped auth epoch re-materializes (lazy leg).

    The two legs answer two different questions. The store hook answers "this
    credential is finished": the rows are deleted and the caller signs in
    again. A bare epoch bump answers "this user's authorization moved", which
    is what a write authority raises for the people a change AFFECTS rather
    than the person who made it — and none of them have a response in flight to
    carry a fresh cookie. Ending their session would sign them out of a product
    they were using because of a change they did not make, so the session is
    rebuilt from the database instead and the request carries on under the set
    that is now true.
    """
    app, auth = build_app(db)
    user = await make_user("revocation-epoch")
    # Unregister the store hook so nothing but the epoch is in play: this is
    # the store-independent leg on its own.
    auth.close()

    client = TestClient(app)
    logged_in(client, user.username)
    check("the session authenticates before the bump", authenticated(client))

    checker = PermissionChecker(db, defer_invalidation=lambda user_id: None)
    await checker.create_group("late-arrival")
    await checker.add_user_to_group(
        user.id, (await checker.get_group_by_name("late-arrival")).id
    )
    bump_auth_epoch(user.id)
    check("the store still holds the session", auth.store.count() == 1)
    check(
        "a bare epoch bump rebuilds the session rather than ending it",
        authenticated(client),
    )
    check(
        "and the rebuilt session carries the authorization that changed",
        client.get("/whoami").json()["groups"] == ["late-arrival"],
        str(client.get("/whoami").json()["groups"]),
    )
    check(
        "the store still holds it, restamped rather than dropped",
        auth.store.count() == 1,
    )

    logged_in(client, user.username)
    check(
        "a session created after the bump stamps the new epoch and survives",
        authenticated(client),
    )

    # The one case where a stale stamp still ends the session: there is nothing
    # left to rebuild for.
    # Through the one writer of is_active, with its announcement sunk: the
    # epoch bump below is the only invalidation in play, as above.
    await checker.set_active(user.id, False)
    bump_auth_epoch(user.id)
    check(
        "a deactivated user's stale session is dropped, not rebuilt",
        not authenticated(client),
    )
    check("and it is gone from the store", auth.store.count() == 0)
    auth.close()


async def check_independent_store(db) -> None:
    """Which verb reaches a separately registered store, and which does not."""
    app, auth = build_app(db)
    admin_like = RecordingStore()
    register_session_invalidation_hook(
        admin_like.invalidate_for_user, ends_session=True
    )
    user = await make_user("revocation-two-stores")

    try:
        client = TestClient(app)
        logged_in(client, user.username)
        admin_like.create({"id": user.id, "username": user.username})

        await invalidate_user_sessions(user.id)
        check(
            "an authorization change asks no store to drop anything",
            admin_like.invalidated == [],
            str(admin_like.invalidated),
        )
        check("so the second store still holds its session", admin_like.count() == 1)
        check(
            "and the application's session re-materialized instead of ending",
            authenticated(client),
        )

        await end_user_sessions(user.id)
        check(
            "ending the sessions reaches every registered store",
            admin_like.invalidated == [user.id],
            str(admin_like.invalidated),
        )
        check("the second store's session is gone", admin_like.count() == 0)
        check(
            "and so is the application's, so its next request is anonymous",
            not authenticated(client),
        )
    finally:
        unregister_session_invalidation_hook(admin_like.invalidate_for_user)
        auth.close()


async def check_remove_member(db) -> None:
    """Losing a membership is not losing the account it belongs to."""
    app, auth = build_app(db)
    owner = await make_user("revocation-owner")
    member = await make_user("revocation-member")
    service = OrgService(db, POLICY)

    try:
        org = await service.create_org(owner, "revocation-org", "Revocation Org")
        await service.add_member(owner, org, member)

        member_client = TestClient(app)
        owner_client = TestClient(app)
        logged_in(member_client, member.username)
        logged_in(owner_client, owner.username)
        check("the member's session authenticates", authenticated(member_client))

        await service.remove_member(owner, org, member)
        check(
            "the removed member keeps the platform session they signed into",
            authenticated(member_client),
        )
        check(
            "the owner, whose membership did not change, stays logged in",
            authenticated(owner_client),
        )
    finally:
        auth.close()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        # create_org provisions meter accounts, so the metering tables have to
        # exist even though these checks record no usage.
        await MeterEngine(db).ensure_tables()

        checker = PermissionChecker(db)

        print("\n── Role change ──")
        await check_role_change(db, checker)

        print("\n── Auth epoch alone ──")
        await check_epoch_only(db)

        print("\n── A second registered store ──")
        await check_independent_store(db)

        print("\n── Organization membership ──")
        await check_remove_member(db)
    finally:
        for table in _METERING_TABLES:
            await db.execute(f"DELETE FROM {table}")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
